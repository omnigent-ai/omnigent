"""A Factory project's agents: fork and promote, which agents identities run, and
refusing agents that opt into skipping approval."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import pytest

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.identity_store import LEAD_IDENTITY_UUID, SqlAlchemyProjectIdentityStore
from omnigent.server.auth import LEVEL_MANAGE, LEVEL_READ
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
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


def _user_agent(db_uri: str, tmp_path: Path, owner: str, name: str, executor: str) -> str:
    """An agent *owner* owns, with a real bundle."""
    agent_id = uuid.uuid4().hex
    location = f"{agent_id}/bundle"
    spec = f"spec_version: 1\nname: {name}\nexecutor:\n  config:\n    {executor}\n"
    LocalArtifactStore(str(tmp_path / "artifacts")).put(
        location, bundle_files({"config.yaml": spec.encode()})
    )
    SqlAlchemyAgentStore(db_uri).create_user_agent(agent_id, name, location, owner=owner)
    return agent_id


async def test_an_agent_that_skips_approval_is_refused_when_set_and_when_a_session_starts(
    client_for: Any,  # noqa: F811
    db_uri: str,
) -> None:
    client = client_for("factory")
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    identities = f"/v1/projects/{project_id}/identities"
    for agent_id in (BYPASS_AGENT_ID, YOLO_AGENT_ID):
        overrides = {"session_overrides": {"agent_id": agent_id}}
        patched = await client.patch(
            f"{identities}/{identity_id}", json=overrides, headers=HEADERS
        )
        assert patched.status_code == 400 and "skipping approval" in patched.text
        made = await client.post(identities, json={"name": "New", **overrides}, headers=HEADERS)
        assert made.status_code == 400 and "skipping approval" in made.text

    # An agent whose spec can't be read is refused too.
    unreadable = uuid.uuid4().hex
    SqlAlchemyAgentStore(db_uri).create(unreadable, "unreadable", f"{unreadable}/missing")
    overrides = {"session_overrides": {"agent_id": unreadable}}
    patched = await client.patch(f"{identities}/{identity_id}", json=overrides, headers=HEADERS)
    assert patched.status_code == 400 and "Couldn't read" in patched.text

    # One set before its spec changed is refused when its session starts, by either path.
    store = SqlAlchemyProjectIdentityStore(db_uri)
    store.update_identity(
        project_id, identity_id, actor_user_id=ALICE, session_overrides={"agent_id": YOLO_AGENT_ID}
    )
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
        json={"config": {"agent_id": BYPASS_AGENT_ID}},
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
    personal = _user_agent(db_uri, tmp_path, ALICE, "mine", "harness: claude-sdk")
    agents = SqlAlchemyAgentStore(db_uri)
    mine = agents.get(personal)
    assert mine is not None
    here, elsewhere = uuid.uuid4().hex, uuid.uuid4().hex
    for agent_id, project in ((here, project_id), (elsewhere, uuid.uuid4().hex)):
        agents.create_project_agent(
            agent_id, "copy", mine.bundle_location, owner=ALICE, project_id=project
        )
    bobs = _user_agent(db_uri, tmp_path, "bob@example.com", "bobs", "harness: claude-sdk")
    store = SqlAlchemyProjectIdentityStore(db_uri)
    project = factory.project(project_id)

    def runs(agent_id: str) -> str:
        overrides = {"agent_id": agent_id, "workspace": "/work/reviewer"}
        store.update_identity(
            project_id, identity_id, actor_user_id=ALICE, session_overrides=overrides
        )
        start = factory.identity_session_fields(project, identity_id, explicit=set())
        return start.fields.get("agent_id", "inherits")

    for usable in (personal, here, IDENTITY_AGENT_ID):
        assert runs(usable) == usable
    for unusable in (elsewhere, bobs, uuid.uuid4().hex, "not-an-agent-id"):
        refused = await client.patch(
            f"/v1/projects/{project_id}/identities/{identity_id}",
            json={"session_overrides": {"agent_id": unusable}},
            headers=HEADERS,
        )
        assert refused.status_code == 400, refused.text
        assert runs(unusable) == "inherits"
    # Inheriting, the session runs the project's agent.
    started = await _start(client, project_id, identity_id)
    assert started.status_code == 200, started.text
    session = await client.get(f"/v1/sessions/{started.json()['session_id']}", headers=HEADERS)
    assert session.json()["agent_id"] == PROJECT_AGENT_ID


async def test_the_owner_forks_agents_in_and_promotes_them_out_in_person(
    client_for: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
) -> None:
    client = client_for("factory")
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    agents_url = f"/v1/projects/{project_id}/agents"
    personal = _user_agent(db_uri, tmp_path, ALICE, "mine", "harness: claude-sdk")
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
    personal_list = SqlAlchemyAgentStore(db_uri).list_user_agents(ALICE).data
    assert {agent.id for agent in personal_list} == {personal, copy["id"]}
    used = await client.patch(
        f"/v1/projects/{project_id}/identities/{identity_id}",
        json={"session_overrides": {"agent_id": copy["id"]}},
        headers=HEADERS,
    )
    assert used.status_code == 200, used.text

    # Only the owner's own agents fork in; a server agent or another user's doesn't.
    bobs = _user_agent(db_uri, tmp_path, "bob@example.com", "bobs", "harness: claude-sdk")
    for source in (bobs, IDENTITY_AGENT_ID, uuid.uuid4().hex):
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
    assert {agent.id for agent in SqlAlchemyAgentStore(db_uri).list_user_agents(ALICE).data} == {
        personal,
        copy["id"],
    }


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
