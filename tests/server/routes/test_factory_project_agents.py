"""A Factory project's agents: fork and promote, which agents identities run, and
refusing agents that opt into skipping approval."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import pytest

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.identity_store import LEAD_IDENTITY_UUID, SqlAlchemyProjectIdentityStore
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.server.auth import LEVEL_MANAGE, LEVEL_READ, RESERVED_USER_LOCAL
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.session import bundle_files
from tests.server.routes.test_factory_identity_sessions import (  # noqa: F401
    ALICE,
    BYPASS_AGENT_ID,
    HEADERS,
    IDENTITY_AGENT_ID,
    NATIVE_AGENT_ID,
    PROJECT_AGENT_ID,
    YOLO_AGENT_ID,
    _project_with_identity,
    _start,
    client_for,
)
from tests.server.routes.test_factory_routes import AS_BOB, BOB, _from_agent, _share, _token_only

pytestmark = pytest.mark.asyncio


def _user_agent(
    db_uri: str,
    tmp_path: Path,
    owner: str,
    name: str,
    executor: str,
    *,
    project_id: str | None = None,
) -> str:
    """An agent *owner* owns, with a real bundle stored under its own id, as installs
    and forks store theirs. With *project_id*, it is one of that project's agents."""
    agent_id = uuid.uuid4().hex
    location = f"{agent_id}/bundle"
    spec = f"spec_version: 1\nname: {name}\nexecutor:\n  config:\n    {executor}\n"
    LocalArtifactStore(str(tmp_path / "artifacts")).put(
        location, bundle_files({"config.yaml": spec.encode()})
    )
    agents = SqlAlchemyAgentStore(db_uri)
    if project_id is None:
        agents.create_user_agent(agent_id, name, location, owner=owner)
    else:
        agents.create_project_agent(agent_id, name, location, owner=owner, project_id=project_id)
    return agent_id


def _legacy_copy(db_uri: str, source_id: str, owner: str) -> str:
    """A fork or switch copy that older servers made for a session: a row that stores
    *source_id*'s bundle rather than one of its own, which the agent lists skip."""
    agents = SqlAlchemyAgentStore(db_uri)
    source = agents.get(source_id)
    assert source is not None
    agent_id = uuid.uuid4().hex
    name = f"{source.name} (fork)"
    agents.create_user_agent(agent_id, name, source.bundle_location, owner=owner)
    return agent_id


async def _used_by_a_session(
    client: Any, db_uri: str, agent_id: str, headers: dict[str, str] = HEADERS
) -> None:
    """Start a plain session on *agent_id*, so a conversation references it."""
    created = await client.post("/v1/sessions", json={"agent_id": agent_id}, headers=headers)
    assert created.status_code == 201, created.text
    assert created.json()["agent_id"] == agent_id
    agent = SqlAlchemyAgentStore(db_uri).get(agent_id)
    assert agent is not None and agent.session_id is not None


async def test_an_agent_that_skips_approval_is_refused_when_set_and_when_a_session_starts(
    client_for: Any,  # noqa: F811
    db_uri: str,
) -> None:
    client = client_for("factory")
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    identities = f"/v1/projects/{project_id}/identities"
    for agent_id in (BYPASS_AGENT_ID, YOLO_AGENT_ID):
        overrides = {"agent_id": agent_id}
        patched = await client.patch(
            f"{identities}/{identity_id}", json=overrides, headers=HEADERS
        )
        assert patched.status_code == 400 and "skipping approval" in patched.text
        made = await client.post(identities, json={"name": "New", **overrides}, headers=HEADERS)
        assert made.status_code == 400 and "skipping approval" in made.text

    # An agent whose spec can't be read is refused too.
    unreadable = uuid.uuid4().hex
    SqlAlchemyAgentStore(db_uri).create(unreadable, "unreadable", f"{unreadable}/missing")
    overrides = {"agent_id": unreadable}
    patched = await client.patch(f"{identities}/{identity_id}", json=overrides, headers=HEADERS)
    assert patched.status_code == 400 and "agent can't be read" in patched.text

    # One set before its spec changed is refused when its session starts, by either path.
    store = SqlAlchemyProjectIdentityStore(db_uri)
    store.update_identity(project_id, identity_id, actor_user_id=ALICE, agent_id=YOLO_AGENT_ID)
    assert (await _start(client, project_id, identity_id)).status_code == 400
    as_identity = {"project_id": project_id, "project_identity_id": identity_id}
    created = await client.post("/v1/sessions", json=as_identity, headers=HEADERS)
    assert created.status_code == 400 and "skipping approval" in created.text
    # A request that names its own agent runs that one.
    explicit = {**as_identity, "agent_id": NATIVE_AGENT_ID}
    assert (await client.post("/v1/sessions", json=explicit, headers=HEADERS)).status_code == 201

    # So is a project agent the Lead inherits.
    patched = await client.patch(
        f"/v1/projects/{project_id}",
        json={"config": {"agent_id": BYPASS_AGENT_ID, "workspace": "/work/p"}},
        headers=HEADERS,
    )
    assert patched.status_code == 200, patched.text
    refused = await _start(client, project_id, "orchestrator")
    assert refused.status_code == 400 and "skipping approval" in refused.text
    lead = store.get_identity(project_id, LEAD_IDENTITY_UUID)
    assert lead is not None and lead.active_session_id is None


async def test_identities_run_personal_project_and_server_agents_and_inherit_otherwise(
    client_for: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
) -> None:
    client = client_for("factory")
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    factory = client._transport.app.state.factory
    sdk = "harness: claude-sdk\n    permission_mode: default"
    personal = _user_agent(db_uri, tmp_path, ALICE, "mine", sdk)
    here = _user_agent(db_uri, tmp_path, ALICE, "here", sdk, project_id=project_id)
    elsewhere = _user_agent(
        db_uri, tmp_path, ALICE, "there", sdk, project_id=_other_project(db_uri)
    )
    bobs = _user_agent(db_uri, tmp_path, BOB, "bobs", sdk)
    # A conversation using one of the owner's agents doesn't make it a session's private
    # copy, so the agent stays usable. Bob's agent, used by his own session, stays his.
    used = _user_agent(db_uri, tmp_path, ALICE, "used", sdk)
    for agent_id in (used, here):
        await _used_by_a_session(client, db_uri, agent_id)
    await _used_by_a_session(client, db_uri, bobs, AS_BOB)
    # A copy that stores another agent's bundle belongs to a session, so it's refused.
    copy = _legacy_copy(db_uri, personal, ALICE)
    store = SqlAlchemyProjectIdentityStore(db_uri)
    project = factory.project(project_id)

    def runs(agent_id: str) -> str:
        overrides = {"workspace": "/work/reviewer"}
        store.update_identity(
            project_id,
            identity_id,
            actor_user_id=ALICE,
            agent_id=agent_id,
            session_overrides=overrides,
        )
        start = factory.identity_session_fields(project, identity_id, explicit=set())
        return start.fields.get("agent_id", "inherits")

    for usable in (personal, used, here, IDENTITY_AGENT_ID):
        assert runs(usable) == usable
    for unusable in (elsewhere, bobs, copy, uuid.uuid4().hex, "not-an-agent-id"):
        refused = await client.patch(
            f"/v1/projects/{project_id}/identities/{identity_id}",
            json={"agent_id": unusable},
            headers=HEADERS,
        )
        assert refused.status_code == 400, refused.text
        if unusable != "not-an-agent-id":
            assert runs(unusable) == "inherits"
    # Inheriting, the session runs the project's agent.
    started = await _start(client, project_id, identity_id)
    assert started.status_code == 200, started.text
    session = await client.get(f"/v1/sessions/{started.json()['session_id']}", headers=HEADERS)
    assert session.json()["agent_id"] == PROJECT_AGENT_ID

    # A fresh role session runs the agent its identity names, not the project's, even
    # though other sessions already use that agent.
    made = await client.post(
        f"/v1/projects/{project_id}/identities",
        json={"name": "Tester", "agent_id": used},
        headers=HEADERS,
    )
    assert made.status_code == 200, made.text
    started = await _start(client, project_id, made.json()["id"])
    assert started.status_code == 200, started.text
    session = await client.get(f"/v1/sessions/{started.json()['session_id']}", headers=HEADERS)
    assert session.json()["agent_id"] == used

    # Only a role's own copy reads as one: a project fork chosen explicitly is
    # a real choice, and so is another role's copy — no agent scoped to the
    # project masquerades as the default it came from.
    forked = await client.post(
        f"/v1/projects/{project_id}/agents/fork",
        json={"agent_id": personal},
        headers=HEADERS,
    )
    assert forked.status_code == 200, forked.text
    chose_fork = await client.post(
        f"/v1/projects/{project_id}/identities",
        json={"name": "Fork runner", "agent_id": forked.json()["id"]},
        headers=HEADERS,
    )
    assert chose_fork.status_code == 200, chose_fork.text
    assert chose_fork.json()["agent_is_role_copy"] is False
    minted_role = await client.post(
        f"/v1/projects/{project_id}/identities", json={"name": "Minted"}, headers=HEADERS
    )
    assert minted_role.status_code == 200, minted_role.text
    assert minted_role.json()["agent_is_role_copy"] is True
    chose_copy = await client.post(
        f"/v1/projects/{project_id}/identities",
        json={"name": "Copy runner", "agent_id": minted_role.json()["agent_id"]},
        headers=HEADERS,
    )
    assert chose_copy.status_code == 200, chose_copy.text
    assert chose_copy.json()["agent_is_role_copy"] is False

    # "Project default" returns a role to its own copy: the choice clears,
    # the copy the role derives is minted back, and it reads as the default
    # again — a role that ever had one keeps having one.
    reset = await client.patch(
        f"/v1/projects/{project_id}/identities/{chose_fork.json()['id']}",
        json={"agent_id": None},
        headers=HEADERS,
    )
    assert reset.status_code == 200, reset.text
    assert reset.json()["agent_id"] is not None
    assert reset.json()["agent_is_role_copy"] is True
    project_agents = await client.get(f"/v1/projects/{project_id}/agents", headers=HEADERS)
    assert reset.json()["agent_id"] in {agent["id"] for agent in project_agents.json()["data"]}


async def test_a_scanner_sensitive_role_name_never_reaches_the_projects_agents(
    client_for: Any,  # noqa: F811
    db_uri: str,
) -> None:
    """An agent-created role's name is redacted on the role, and its minted agent
    carries only a fixed marker, so no project reader's listing holds the value."""
    client = client_for("factory")
    project_id, _identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    sensitive = "Deploy dapiAbCdEfGhIjKlMnOp"  # a token shape the scanner redacts
    made = await client.post(
        f"/v1/projects/{project_id}/identities",
        json={"name": sensitive},
        headers=_from_agent(db_uri, ALICE),
    )
    assert made.status_code == 200, made.text
    role = made.json()
    assert role["agent_id"] is not None and sensitive not in made.text
    # The role row itself stores the redacted name, never the source value.
    stored = SqlAlchemyProjectIdentityStore(db_uri).get_identity(project_id, role["id"])
    assert stored is not None and "[REDACTED]" in stored.name and sensitive not in stored.name
    # The agent row its create minted carries the source's own description — a
    # copy like a fork's, never role text — and every persisted description of
    # the project's agents is free of the value.
    agents = SqlAlchemyAgentStore(db_uri)
    minted = agents.get_for_factory(role["agent_id"])
    assert minted is not None and minted.project_id == project_id
    assert sensitive not in (minted.description or "")
    for agent in agents.list_project_agents(ALICE, project_id).data:
        assert sensitive not in (agent.description or "")
    # So does the listing a project reader reads.
    _share(db_uri, project_id, LEVEL_READ)
    listed = await client.get(f"/v1/projects/{project_id}/agents", headers=AS_BOB)
    assert listed.status_code == 200, listed.text
    assert sensitive not in listed.text


def _other_project(db_uri: str) -> str:
    """A second real project, for agents that belong to a different project."""
    return SqlAlchemyProjectStore(db_uri).create(uuid.uuid4().hex, uuid.uuid4().hex, ALICE).id


async def test_deleting_a_project_returns_its_agents_to_their_owner(
    client_for: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
) -> None:
    """A deleted project's agents — one forked in, one minted for a role —
    become their owner's personal ones: listed again, usable by id, with its
    session history retained."""
    client = client_for("factory")
    project_id, _identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    sdk = "harness: claude-sdk\n    permission_mode: default"
    personal = _user_agent(db_uri, tmp_path, ALICE, "mine", sdk)
    forked = await client.post(
        f"/v1/projects/{project_id}/agents/fork",
        json={"agent_id": personal},
        headers=HEADERS,
    )
    assert forked.status_code == 200, forked.text
    fork_id = forked.json()["id"]
    made = await client.post(
        f"/v1/projects/{project_id}/identities",
        json={"name": "PM"},
        headers=HEADERS,
    )
    assert made.status_code == 200, made.text
    minted = made.json()["agent_id"]
    assert minted is not None
    # The project copied this agent for the role — the id the role itself
    # derives — so the board reads it as the default it came from, not as a
    # choice.
    assert made.json()["agent_is_role_copy"] is True
    # A session of the role's agent, running when the project goes.
    session = SqlAlchemyConversationStore(db_uri).create_conversation(
        agent_id=minted, project_id=project_id
    )

    cleaned = await client.post(f"/v1/projects/{project_id}/sessions:cleanup", headers=HEADERS)
    assert cleaned.status_code == 200 and cleaned.json() == {"remaining": False}, cleaned.text
    deleted = await client.delete(f"/v1/projects/{project_id}", headers=HEADERS)
    assert deleted.status_code == 200, deleted.text

    # Both agents are the owner's own again: the personal listing shows them,
    # the project's is gone with the project.
    mine = await client.get("/v1/agents", params={"scope": "user"}, headers=HEADERS)
    assert mine.status_code == 200, mine.text
    listed = {agent["id"] for agent in mine.json()["data"]}
    assert {fork_id, minted} <= listed
    project_list = await client.get(f"/v1/projects/{project_id}/agents", headers=HEADERS)
    assert project_list.status_code == 404
    # Usable by id, with its session history retained.
    for agent_id in (fork_id, minted):
        detail = await client.get(f"/v1/agents/{agent_id}", headers=HEADERS)
        assert detail.status_code == 200, detail.text
    kept = SqlAlchemyConversationStore(db_uri).get_conversation(session.id)
    assert (
        kept is not None and kept.agent_id == minted and kept.archived and kept.project_id is None
    )

    # A project without an owner, on a single-user local server: creation
    # names the reserved local user, so deletion returns its agent there —
    # not to nobody, where detachment would never find it.
    local_client = client_for("factory", authenticated=False)
    unowned = await local_client.post(
        "/v1/projects",
        json={"name": "Unowned", "config": {"agent_id": PROJECT_AGENT_ID, "workspace": "/work/p"}},
    )
    assert unowned.status_code == 200, unowned.text
    unowned_id = unowned.json()["id"]
    SqlAlchemyFactorySettingsStore(db_uri).update(
        unowned_id, actor_user_id=None, changes={"enabled": True}
    )
    unowned_made = await local_client.post(
        f"/v1/projects/{unowned_id}/identities", json={"name": "PM"}
    )
    assert unowned_made.status_code == 200, unowned_made.text
    unowned_minted = unowned_made.json()["agent_id"]
    assert unowned_minted is not None
    # Creation scoped it under the local user, so that is who it belongs to.
    unowned_store = SqlAlchemyAgentStore(db_uri)
    assert unowned_minted in {
        agent.id
        for agent in unowned_store.list_project_agents(RESERVED_USER_LOCAL, unowned_id).data
    }
    # A session of the role's agent, running when the project goes.
    unowned_session = SqlAlchemyConversationStore(db_uri).create_conversation(
        agent_id=unowned_minted, project_id=unowned_id
    )

    unowned_cleaned = await local_client.post(f"/v1/projects/{unowned_id}/sessions:cleanup")
    assert unowned_cleaned.status_code == 200 and unowned_cleaned.json() == {"remaining": False}, (
        unowned_cleaned.text
    )
    unowned_deleted = await local_client.delete(f"/v1/projects/{unowned_id}")
    assert unowned_deleted.status_code == 200, unowned_deleted.text

    # Detached to the same person creation named, not left on the deleted
    # project: usable by id, in the local user's own listing, with its history retained.
    returned = unowned_store.get_for_factory(unowned_minted)
    assert returned is not None and returned.project_id is None
    assert unowned_minted in {
        agent.id for agent in unowned_store.list_user_agents(RESERVED_USER_LOCAL).data
    }
    unowned_kept = SqlAlchemyConversationStore(db_uri).get_conversation(unowned_session.id)
    assert (
        unowned_kept is not None
        and unowned_kept.agent_id == unowned_minted
        and unowned_kept.archived
        and unowned_kept.project_id is None
    )


async def test_a_reset_without_a_default_stays_plain_inheritance(
    client_for: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
) -> None:
    """ "Project default" with nothing to copy keeps its old meaning: the role
    inherits, holding no agent of its own."""
    client = client_for("factory")
    bare = await client.post(
        "/v1/projects",
        json={"name": "Bare", "config": {"host_type": "managed"}},
        headers=HEADERS,
    )
    assert bare.status_code == 200, bare.text
    project_id = bare.json()["id"]
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project_id, actor_user_id=ALICE, changes={"enabled": True}
    )
    created = await client.post(
        f"/v1/projects/{project_id}/identities", json={"name": "Planner"}, headers=HEADERS
    )
    assert created.status_code == 200, created.text
    assert created.json()["agent_id"] is None  # no default, nothing to copy
    sdk = "harness: claude-sdk\n    permission_mode: default"
    personal = _user_agent(db_uri, tmp_path, ALICE, "mine", sdk)
    chooser = await client.post(
        f"/v1/projects/{project_id}/identities",
        json={"name": "Chooser", "agent_id": personal},
        headers=HEADERS,
    )
    assert chooser.status_code == 200, chooser.text
    assert chooser.json()["agent_id"] == personal

    reset = await client.patch(
        f"/v1/projects/{project_id}/identities/{chooser.json()['id']}",
        json={"agent_id": None},
        headers=HEADERS,
    )
    assert reset.status_code == 200, reset.text
    assert reset.json()["agent_id"] is None
    assert reset.json()["agent_is_role_copy"] is False


async def test_an_edited_role_agent_stays_out_of_the_owners_own_list(
    client_for: Any,  # noqa: F811
    db_uri: str,
) -> None:
    """Editing a role's agent through the agents route changes its description,
    never its project: the personal listing keeps it out."""
    client = client_for("factory")
    project_id, _identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    made = await client.post(
        f"/v1/projects/{project_id}/identities",
        json={"name": "PM"},
        headers=HEADERS,
    )
    assert made.status_code == 200, made.text
    agent_id = made.json()["agent_id"]
    assert agent_id is not None
    patched = await client.patch(
        f"/v1/agents/{agent_id}",
        json={"description": "the owner's own text"},
        headers=HEADERS,
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["description"] == "the owner's own text"
    # The edit left the agent in its project, so the owner's own list keeps
    # it out and the project's list keeps showing it.
    mine = await client.get("/v1/agents", params={"scope": "user"}, headers=HEADERS)
    assert mine.status_code == 200, mine.text
    assert agent_id not in [agent["id"] for agent in mine.json()["data"]]
    project = await client.get(f"/v1/projects/{project_id}/agents", headers=HEADERS)
    assert project.status_code == 200, project.text
    assert agent_id in [agent["id"] for agent in project.json()["data"]]


async def test_the_owner_forks_agents_in_and_promotes_them_out_in_person(
    client_for: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
) -> None:
    client = client_for("factory")
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    agents_url = f"/v1/projects/{project_id}/agents"
    personal = _user_agent(
        db_uri, tmp_path, ALICE, "mine", "harness: claude-sdk\n    permission_mode: default"
    )
    forked = await client.post(
        f"{agents_url}/fork",
        json={"agent_id": personal, "name": "Reviewer agent"},
        headers=HEADERS,
    )
    assert forked.status_code == 200, forked.text
    copy = forked.json()
    assert (copy["name"], copy["project_id"]) == ("Reviewer agent", project_id)
    assert copy["id"] != personal
    stored = SqlAlchemyAgentStore(db_uri).get(copy["id"])
    assert stored is not None and stored.created_by == ALICE
    assert LocalArtifactStore(str(tmp_path / "artifacts")).exists(stored.bundle_location)
    assert [
        agent["id"] for agent in (await client.get(agents_url, headers=HEADERS)).json()["data"]
    ] == [copy["id"]]
    # The fork is a project agent, out of the owner's personal list until
    # promoted, whatever its description says.
    store = SqlAlchemyAgentStore(db_uri)
    store.set_factory_available(lambda owner: True)  # as the server registers it
    assert {agent.id for agent in store.list_user_agents(ALICE).data} == {personal}
    used = await client.patch(
        f"/v1/projects/{project_id}/identities/{identity_id}",
        json={"agent_id": copy["id"]},
        headers=HEADERS,
    )
    assert used.status_code == 200, used.text

    # Only the owner's own agents fork in; a server agent, another user's agent, even
    # one his session uses, or a copy that stores another agent's bundle doesn't.
    bobs = _user_agent(
        db_uri, tmp_path, BOB, "bobs", "harness: claude-sdk\n    permission_mode: default"
    )
    await _used_by_a_session(client, db_uri, bobs, AS_BOB)
    legacy = _legacy_copy(db_uri, personal, ALICE)
    for source in (bobs, legacy, IDENTITY_AGENT_ID, uuid.uuid4().hex):
        refused = await client.post(
            f"{agents_url}/fork", json={"agent_id": source}, headers=HEADERS
        )
        assert refused.status_code == 404, (source, refused.text)

    # Readers list them; forking and promoting take the owner in person. A Manager's
    # agents act as that Manager, so they're refused too.
    _share(db_uri, project_id, LEVEL_READ)
    assert (await client.get(agents_url, headers=AS_BOB)).status_code == 200
    _share(db_uri, project_id, LEVEL_MANAGE)
    for headers in (
        AS_BOB,
        _from_agent(db_uri, BOB),
        _from_agent(db_uri, ALICE),
        _token_only(ALICE),
    ):
        fork = await client.post(
            f"{agents_url}/fork", json={"agent_id": personal}, headers=headers
        )
        assert fork.status_code == 403, fork.text
        promote = await client.post(f"{agents_url}/{copy['id']}/promote", headers=headers)
        assert promote.status_code == 403, promote.text

    promoted = await client.post(f"{agents_url}/{copy['id']}/promote", headers=HEADERS)
    assert promoted.status_code == 200 and promoted.json()["project_id"] is None
    assert (await client.get(agents_url, headers=HEADERS)).json()["data"] == []
    again = await client.post(f"{agents_url}/{copy['id']}/promote", headers=HEADERS)
    assert again.status_code == 404
    assert {agent.id for agent in store.list_user_agents(ALICE).data} == {
        personal,
        copy["id"],
    }

    # The owner's agent still forks in once a session has used it.
    await _used_by_a_session(client, db_uri, personal)
    forked = await client.post(f"{agents_url}/fork", json={"agent_id": personal}, headers=HEADERS)
    assert forked.status_code == 200, forked.text
    assert forked.json()["id"] not in (personal, copy["id"])
    assert forked.json()["project_id"] == project_id


async def test_identity_sessions_need_a_server_that_can_check_their_agents(
    client_for: Any,  # noqa: F811
    db_uri: str,
) -> None:
    client = client_for("factory")
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    factory = client._transport.app.state.factory
    factory.agent_store = None
    with pytest.raises(OmnigentError) as refused:
        factory.identity_session_fields(factory.project(project_id), identity_id, explicit=set())
    assert refused.value.code == ErrorCode.INVALID_INPUT
