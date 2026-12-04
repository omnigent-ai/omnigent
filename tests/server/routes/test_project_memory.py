"""``/v1/projects/{id}/memory``: project-owned memory, a shared area and one area per role."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.memory_availability import MEMORY_HEADER, PROJECT_MEMORY_HEADER
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import (
    LEVEL_EDIT,
    LEVEL_OWNER,
    LEVEL_READ,
    SharingMode,
    UnifiedAuthProvider,
)
from omnigent.server.feature_flags import FEATURES_ENV_VAR, resolve_feature_flags
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.memory_store.hindsight_store import HindsightMemoryStore
from omnigent.stores.memory_store.sqlalchemy_store import SqlAlchemyMemoryStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests.server.integration.test_sessions_attribution import _bind_runner_with_credential
from tests.server.routes.test_project_intake import _agent_headers
from tests.server.routes.test_projects_crud import ALICE, BOB, _as_user
from tests.server.routes.test_projects_crud import project_agents as project_agents
from tests.stores.fake_hindsight import FakeHindsight

CAROL = "carol@example.com"


def _memory_app(
    db_uri: str, tmp_path: Path, project_agents: SqlAlchemyAgentStore, store: str, features: str
) -> FastAPI:
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    memory_store = (
        HindsightMemoryStore(FakeHindsight())
        if store == "hindsight"
        else SqlAlchemyMemoryStore(db_uri)
    )
    return create_app(
        agent_store=project_agents,
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        project_store=SqlAlchemyProjectStore(db_uri),
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        permission_store=SqlAlchemyPermissionStore(db_uri),
        memory_store=memory_store,
        feature_flags=resolve_feature_flags({FEATURES_ENV_VAR: features}),
    )


@pytest.fixture(params=["sqlalchemy", "hindsight"])
def memory_app(
    request: pytest.FixtureRequest,
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    project_agents: SqlAlchemyAgentStore,
) -> FastAPI:
    return _memory_app(db_uri, tmp_path, project_agents, request.param, "memory")


@pytest_asyncio.fixture()
async def client(memory_app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=memory_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def _session_headers(db_uri: str, session_id: str, user: str) -> dict[str, str]:
    """Headers for a tool call from *session_id* on its bound runner."""
    return {
        **_as_user(user),
        **_bind_runner_with_credential(db_uri, session_id),
        ORCHESTRATION_SOURCE_HEADER: session_id,
    }


async def test_roles_write_their_own_and_the_shared_area_and_read_everything(client, db_uri):
    project = (
        await client.post("/v1/projects", json={"name": "Mem"}, headers=_as_user(ALICE))
    ).json()
    base = f"/v1/projects/{project['id']}/memory"
    await client.post(
        f"/v1/projects/{project['id']}/shares", json={"user_id": BOB}, headers=_as_user(ALICE)
    )
    identities = f"/v1/projects/{project['id']}/identities"
    pm = (
        await client.post(
            identities, json={"name": "PM", "instructions": "Plan."}, headers=_as_user(ALICE)
        )
    ).json()
    designer = (
        await client.post(
            identities, json={"name": "Designer", "instructions": "Draw."}, headers=_as_user(ALICE)
        )
    ).json()
    pm_agent = _session_headers(db_uri, pm["active_session_id"], ALICE)
    lead = _session_headers(db_uri, project["main_session_id"], ALICE)

    def put(headers, path, **body):
        return client.put(
            f"{base}/entry", json={"path": path, "content": "x", **body}, headers=headers
        )

    access = (await client.get(base, headers=pm_agent)).json()
    assert access == {
        "project_id": project["id"],
        "identity_id": pm["id"],
        "writable_areas": ["/project", f"/identities/{pm['id']}"],
    }
    assert (await client.get(base, headers=lead)).json()["identity_id"] == "orchestrator"

    # A role writes the shared area and its own; never another role's or outside the layout.
    assert (await put(pm_agent, "/project/stack")).status_code == 200
    assert (await put(pm_agent, f"/identities/{pm['id']}/plan")).status_code == 200
    refused = await put(pm_agent, f"/identities/{designer['id']}/plan")
    assert refused.status_code == 403, refused.text
    assert (await put(pm_agent, "/user/preferences")).status_code == 400
    delete = await client.delete(
        f"{base}/entry", params={"path": "/identities/orchestrator/x"}, headers=pm_agent
    )
    assert delete.status_code == 403
    assert (await put(lead, "/identities/orchestrator/notes")).status_code == 200
    # The body can't name a project or role.
    for extra in ({"identity_id": designer["id"]}, {"project_id": project["id"]}):
        assert (await put(pm_agent, f"/identities/{designer['id']}/x", **extra)).status_code == 422

    # A runner's own call without its session (say, an agent's shell curl) can't pass
    # as a person to write another role's area.
    token_only = {k: v for k, v in pm_agent.items() if k != ORCHESTRATION_SOURCE_HEADER}
    assert (await put(token_only, f"/identities/{designer['id']}/x")).status_code == 403

    # People on the project write anywhere in the layout and see the same memory.
    assert (await put(_as_user(BOB), f"/identities/{designer['id']}/brief")).status_code == 200
    listed = (await client.get(f"{base}/entries", headers=lead)).json()
    assert sorted(entry["path"] for entry in listed["entries"]) == sorted(
        [
            f"/identities/{designer['id']}/brief",
            "/identities/orchestrator/notes",
            f"/identities/{pm['id']}/plan",
            "/project/stack",
        ]
    )
    read = await client.get(f"{base}/entry", params={"path": "/project/stack"}, headers=pm_agent)
    assert read.status_code == 200 and read.json()["content"] == "x"

    # A worker session in the project reads but holds no role, so it can't write.
    worker = _agent_headers(db_uri, project["id"], ALICE)
    assert (await client.get(f"{base}/entries", headers=worker)).status_code == 200
    assert (await put(worker, "/project/stack")).status_code == 403
    # Strangers, sessions of another project and unbound runners are refused.
    assert (await client.get(f"{base}/entries", headers=_as_user(CAROL))).status_code == 404
    other = (
        await client.post("/v1/projects", json={"name": "Other"}, headers=_as_user(ALICE))
    ).json()
    outsider = _session_headers(db_uri, other["main_session_id"], ALICE)
    assert (await client.get(f"{base}/entries", headers=outsider)).status_code == 403
    unbound = {**_as_user(ALICE), ORCHESTRATION_SOURCE_HEADER: pm["active_session_id"]}
    assert (await put(unbound, "/project/stack")).status_code == 403

    # Personal memory stays apart: the owner's own /v1/memory doesn't see project entries.
    mine = (await client.get("/v1/memory/entries", headers=_as_user(ALICE))).json()
    assert mine["entries"] == []


async def test_a_project_sessions_memory_tools_use_the_projects_memory(client, db_uri):
    project = (
        await client.post("/v1/projects", json={"name": "Mem"}, headers=_as_user(ALICE))
    ).json()
    identities = f"/v1/projects/{project['id']}/identities"
    pm = (
        await client.post(
            identities, json={"name": "PM", "instructions": "Plan."}, headers=_as_user(ALICE)
        )
    ).json()
    designer = (
        await client.post(
            identities, json={"name": "Designer", "instructions": "Draw."}, headers=_as_user(ALICE)
        )
    ).json()
    pm_agent = _session_headers(db_uri, pm["active_session_id"], ALICE)
    # The owner's personal memory, which no project session may see.
    personal = {"path": "/user/me", "content": "private"}
    assert (
        await client.put("/v1/memory/entry", json=personal, headers=_as_user(ALICE))
    ).status_code == 200

    def put(headers, path):
        return client.put("/v1/memory/entry", json={"path": path, "content": "x"}, headers=headers)

    scope = (await client.get("/v1/memory/scope", headers=pm_agent)).json()
    assert scope == {
        "owner": "project",
        "project_id": project["id"],
        "identity_id": pm["id"],
        "writable_areas": ["/project", f"/identities/{pm['id']}"],
        "working_state_path": f"/identities/{pm['id']}/working-state",
        "branch_of": None,
    }
    # A path outside the layout lands in the role's own area; the layout is kept as is.
    written = await put(pm_agent, "/notes/plan")
    assert written.status_code == 200
    assert written.json()["path"] == f"/identities/{pm['id']}/notes/plan"
    assert (await put(pm_agent, "/project/stack")).status_code == 200
    assert (await put(pm_agent, f"/identities/{designer['id']}/x")).status_code == 403
    # A relative path is read from the root, so it also lands in the role's own area.
    relative = await put(pm_agent, "handoff")
    assert relative.status_code == 200
    assert relative.json()["path"] == f"/identities/{pm['id']}/handoff"
    got = await client.get("/v1/memory/entry", params={"path": "/notes/plan"}, headers=pm_agent)
    assert got.status_code == 200 and got.json()["path"].endswith("/notes/plan")

    listed = (await client.get("/v1/memory/entries", headers=pm_agent)).json()["entries"]
    assert sorted(entry["path"] for entry in listed) == sorted(
        [f"/identities/{pm['id']}/handoff", f"/identities/{pm['id']}/notes/plan", "/project/stack"]
    )
    # It's the same memory people see through the project routes; personal memory stays out.
    base = f"/v1/projects/{project['id']}/memory"
    shared = (await client.get(f"{base}/entries", headers=_as_user(ALICE))).json()["entries"]
    assert len(shared) == 3
    mine = (await client.get("/v1/memory/entries", headers=_as_user(ALICE))).json()["entries"]
    assert [entry["path"] for entry in mine] == ["/user/me"]

    # A session shared with an editor still uses project memory: the project owns it.
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(BOB)
    permissions.grant(BOB, pm["active_session_id"], LEVEL_EDIT)
    assert (await put(pm_agent, "/project/shared")).status_code == 200
    assert (await client.get(f"{base}/entries", headers=pm_agent)).status_code == 200

    # A project session without a role reads project memory but doesn't write it.
    worker = _agent_headers(db_uri, project["id"], ALICE)
    assert (await client.get("/v1/memory/scope", headers=worker)).json()["identity_id"] is None
    assert (await put(worker, "/project/stack")).status_code == 403
    assert len((await client.get("/v1/memory/entries", headers=worker)).json()["entries"]) == 4


async def test_a_role_sessions_sub_agent_uses_project_memory_not_personal(client, db_uri):
    project = (
        await client.post("/v1/projects", json={"name": "Mem"}, headers=_as_user(ALICE))
    ).json()
    pm = (
        await client.post(
            f"/v1/projects/{project['id']}/identities",
            json={"name": "PM", "instructions": "Plan."},
            headers=_as_user(ALICE),
        )
    ).json()
    personal = {"path": "/user/me", "content": "private"}
    await client.put("/v1/memory/entry", json=personal, headers=_as_user(ALICE))
    # A Task agent under the PM session: created without a project of its own.
    child = SqlAlchemyConversationStore(db_uri).create_conversation(
        parent_conversation_id=pm["active_session_id"]
    )
    SqlAlchemyPermissionStore(db_uri).grant(ALICE, child.id, LEVEL_OWNER)
    sub_agent = _session_headers(db_uri, child.id, ALICE)

    scope = (await client.get("/v1/memory/scope", headers=sub_agent)).json()
    assert (scope["owner"], scope["identity_id"]) == ("project", pm["id"])
    assert (
        await client.get("/v1/memory/entry", params={"path": "/user/me"}, headers=sub_agent)
    ).status_code == 404
    written = await client.put(
        "/v1/memory/entry", json={"path": "/notes/x", "content": "x"}, headers=sub_agent
    )
    assert written.json()["path"] == f"/identities/{pm['id']}/notes/x"
    base = f"/v1/projects/{project['id']}/memory"
    assert (await client.get(f"{base}/entries", headers=sub_agent)).status_code == 200


async def test_a_runner_call_without_its_session_never_reaches_personal_memory(client, db_uri):
    project = (
        await client.post("/v1/projects", json={"name": "Mem"}, headers=_as_user(ALICE))
    ).json()
    token_only = {
        key: value
        for key, value in _session_headers(db_uri, project["main_session_id"], ALICE).items()
        if key != ORCHESTRATION_SOURCE_HEADER
    }
    assert (await client.get("/v1/memory/entries", headers=token_only)).status_code == 403
    # A person's own call, with no runner involved, still reaches their memory.
    assert (await client.get("/v1/memory/entries", headers=_as_user(ALICE))).status_code == 200


async def test_only_the_roles_own_session_updates_its_working_state(client, db_uri):
    project = (
        await client.post("/v1/projects", json={"name": "Mem"}, headers=_as_user(ALICE))
    ).json()
    pm = (
        await client.post(
            f"/v1/projects/{project['id']}/identities",
            json={"name": "PM", "instructions": "Plan."},
            headers=_as_user(ALICE),
        )
    ).json()
    pm_agent = _session_headers(db_uri, pm["active_session_id"], ALICE)
    child = SqlAlchemyConversationStore(db_uri).create_conversation(
        parent_conversation_id=pm["active_session_id"]
    )
    SqlAlchemyPermissionStore(db_uri).grant(ALICE, child.id, LEVEL_OWNER)
    sub_agent = _session_headers(db_uri, child.id, ALICE)
    state = f"/identities/{pm['id']}/working-state"

    def put(headers, path):
        return client.put(
            "/v1/memory/entry", json={"path": path, "content": "Focus: launch"}, headers=headers
        )

    assert (await put(pm_agent, "/working-state")).json()["path"] == state
    # A sub-agent reads it and writes the role's other notes, but doesn't rewrite it.
    assert (await put(sub_agent, state)).status_code == 403
    assert (await put(sub_agent, "/notes/x")).status_code == 200
    got = await client.get("/v1/memory/entry", params={"path": state}, headers=sub_agent)
    assert got.json()["content"] == "Focus: launch"


async def test_a_roles_branch_keeps_its_own_working_state(client, db_uri):
    project = (
        await client.post("/v1/projects", json={"name": "Mem"}, headers=_as_user(ALICE))
    ).json()
    pm = (
        await client.post(
            f"/v1/projects/{project['id']}/identities",
            json={"name": "PM", "instructions": "Plan."},
            headers=_as_user(ALICE),
        )
    ).json()
    main = pm["active_session_id"]
    pm_agent = _session_headers(db_uri, main, ALICE)
    store = SqlAlchemyConversationStore(db_uri)
    # A branch: a side chat of the role's main session, filed in the project.
    branch = store.create_conversation(project_id=project["id"], side_chat_parent_id=main)
    SqlAlchemyPermissionStore(db_uri).grant(ALICE, branch.id, LEVEL_OWNER)
    branch_agent = _session_headers(db_uri, branch.id, ALICE)
    other = store.create_conversation(project_id=project["id"], side_chat_parent_id=main)
    own = f"/identities/{pm['id']}/branches/{branch.id}/working-state"

    def put(headers, path, content="x"):
        return client.put(
            "/v1/memory/entry", json={"path": path, "content": content}, headers=headers
        )

    assert (await put(pm_agent, "/working-state", "main focus")).status_code == 200
    scope = (await client.get("/v1/memory/scope", headers=branch_agent)).json()
    assert (scope["identity_id"], scope["working_state_path"]) == (pm["id"], own)
    assert scope["branch_of"] == main
    # The branch's /working-state is its own copy; the role's stays the main session's.
    assert (await put(branch_agent, "/working-state", "branch focus")).json()["path"] == own
    main_state = f"/identities/{pm['id']}/working-state"
    assert (await put(branch_agent, main_state)).status_code == 403
    assert (
        await put(branch_agent, f"/identities/{pm['id']}/branches/{other.id}/working-state")
    ).status_code == 403
    # It writes the role's other notes and reads the main document.
    assert (await put(branch_agent, "/notes/thread")).status_code == 200
    # Its sub-agents read the copy but leave it to the branch, as the main session's do.
    helper = store.create_conversation(parent_conversation_id=branch.id)
    SqlAlchemyPermissionStore(db_uri).grant(ALICE, helper.id, LEVEL_OWNER)
    helper_agent = _session_headers(db_uri, helper.id, ALICE)
    refused = await put(helper_agent, "/working-state", "helper rewrite")
    assert refused.status_code == 403 and "branch itself" in refused.text
    assert (await put(helper_agent, "/notes/helper")).status_code == 200
    got = await client.get("/v1/memory/entry", params={"path": main_state}, headers=branch_agent)
    assert got.json()["content"] == "main focus"
    # The main session leaves branches alone.
    assert (await put(pm_agent, own)).status_code == 403
    # Only the main session records a branch's merge decision, so none decides its own.
    decision = f"/identities/{pm['id']}/merges/{branch.id}"
    assert (await put(branch_agent, decision)).status_code == 403
    assert (await put(pm_agent, decision)).status_code == 200


async def test_branching_a_role_starts_a_side_chat_with_a_copy_of_its_working_state(
    client, db_uri
):
    project = (
        await client.post("/v1/projects", json={"name": "Mem"}, headers=_as_user(ALICE))
    ).json()
    identities = f"/v1/projects/{project['id']}/identities"
    pm = (
        await client.post(
            identities, json={"name": "PM", "instructions": "Plan."}, headers=_as_user(ALICE)
        )
    ).json()
    main = pm["active_session_id"]
    pm_agent = _session_headers(db_uri, main, ALICE)
    written = await client.put(
        "/v1/memory/entry",
        json={"path": "/working-state", "content": "Focus: launch plan"},
        headers=pm_agent,
    )
    assert written.status_code == 200

    branched = await client.post(
        f"{identities}/{pm['id']}/branches",
        json={"title": "PM · Kasey's export"},
        headers=_as_user(ALICE),
    )
    assert branched.status_code == 200, branched.text
    body = branched.json()
    assert body["main_session_id"] == main and body["identity_id"] == pm["id"]
    assert body["working_state_copied"] is True
    session = SqlAlchemyConversationStore(db_uri).get_conversation(body["session_id"])
    # A side chat of the main session, in the project, with none of its history.
    assert session.side_chat_parent_id == main and session.project_id == project["id"]
    copy = await client.get(
        f"/v1/projects/{project['id']}/memory/entry",
        params={"path": f"/identities/{pm['id']}/branches/{body['session_id']}/working-state"},
        headers=_as_user(ALICE),
    )
    assert copy.json()["content"] == "Focus: launch plan"
    # The role stays on its main session, and lists its branches by number.
    second = await client.post(
        f"{identities}/{pm['id']}/branches", json={}, headers=_as_user(ALICE)
    )
    listed = (await client.get(identities, headers=_as_user(ALICE))).json()["data"]
    role = next(role for role in listed if role["id"] == pm["id"])
    assert role["active_session_id"] == main
    assert [(b["session_id"], b["number"], b["title"]) for b in role["branches"]] == [
        (body["session_id"], 1, "PM · Kasey's export"),
        (second.json()["session_id"], 2, "PM · branch"),
    ]
    # Branch labels decide what the server archives and deletes, so no client sets them.
    for target in (body["session_id"], main):
        forged = await client.patch(
            f"/v1/sessions/{target}",
            json={"labels": {"omnigent.project_branch_retired": "1"}},
            headers=_as_user(ALICE),
        )
        assert forged.status_code == 400, forged.text
    # A stranger can't branch someone else's role.
    stranger = await client.post(
        f"{identities}/{pm['id']}/branches", json={}, headers=_as_user(CAROL)
    )
    assert stranger.status_code == 404


async def test_the_team_reads_every_roles_branches_in_one_batch(client, db_uri, memory_app):
    """Roles with branches add no statements to the listing, and it is unchanged."""
    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    from omnigent.db.utils import _SESSION_SETUP_OPTION
    from omnigent.server.project_branches import BRANCH_RETIRED_LABEL
    from omnigent.server.project_memory import merge_proposal_path, project_memory_actor
    from omnigent.stores.conversation_store import SIDE_CHAT_SOURCE_LABEL_KEY

    project = (
        await client.post("/v1/projects", json={"name": "Mem"}, headers=_as_user(ALICE))
    ).json()
    identities = f"/v1/projects/{project['id']}/identities"
    conversations = SqlAlchemyConversationStore(db_uri)
    roles: list[tuple[dict, list[str]]] = []

    async def add_role() -> None:
        name = f"Role {len(roles)}"
        role = (
            await client.post(
                identities, json={"name": name, "instructions": "Plan."}, headers=_as_user(ALICE)
            )
        ).json()
        branched = []
        for _ in range(2):
            made = await client.post(
                f"{identities}/{role['id']}/branches", json={}, headers=_as_user(ALICE)
            )
            assert made.status_code == 200, made.text
            branched.append(made.json()["session_id"])
        roles.append((role, branched))

    statements: list[str] = []

    def count_statement(conn, cursor, statement, params, context, executemany):  # type: ignore[no-untyped-def]
        if context is not None and not context.execution_options.get(_SESSION_SETUP_OPTION):
            statements.append(statement)

    async def listing() -> tuple[int, dict[str, list[dict]]]:
        # The first read after new roles may heal their sessions; count the next one.
        assert (await client.get(identities, headers=_as_user(ALICE))).status_code == 200
        statements.clear()
        event.listen(Engine, "before_cursor_execute", count_statement)
        try:
            listed = await client.get(identities, headers=_as_user(ALICE))
        finally:
            event.remove(Engine, "before_cursor_execute", count_statement)
        assert listed.status_code == 200, listed.text
        return len(statements), {role["id"]: role["branches"] for role in listed.json()["data"]}

    for _ in range(2):
        await add_role()
    first, (retired, proposed) = roles[0]
    # A retired branch isn't listed, one that proposed a merge shows as merging, and a
    # plain side chat of the role's main session is no branch.
    conversations.set_labels(retired, {BRANCH_RETIRED_LABEL: "1"})
    memory_app.state.memory_store.write(
        project_memory_actor(project["id"]),
        merge_proposal_path(first["id"], proposed),
        "Take the launch date.",
    )
    conversations.create_conversation(
        title="A side question",
        project_id=project["id"],
        side_chat_parent_id=first["active_session_id"],
        labels={SIDE_CHAT_SOURCE_LABEL_KEY: first["active_session_id"]},
    )
    with_two, _ = await listing()
    for _ in range(4):
        await add_role()
    with_six, branches = await listing()

    def shown(role_id: str) -> list[tuple]:
        return [
            (b["session_id"], b["number"], b["title"], b["merging"]) for b in branches[role_id]
        ]

    assert shown(first["id"]) == [(proposed, 2, "Role 0 · branch", True)]
    for role, (one, two) in roles[1:]:
        assert shown(role["id"]) == [
            (one, 1, f"{role['name']} · branch", False),
            (two, 2, f"{role['name']} · branch", False),
        ]
    assert branches["orchestrator"] == []
    # More roles cost nothing more: their access checks and proposal reads are batched.
    assert with_six == with_two, (with_two, with_six)


@pytest.mark.parametrize(
    ("features", "personal"),
    [("memory", True), ("", False), ("-memory", False)],
    ids=["flag-on", "no-flag", "kill-switch"],
)
async def test_each_project_can_turn_its_own_agent_memory_off(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    project_agents: SqlAlchemyAgentStore,
    features: str,
    personal: bool,
):
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    app = create_app(
        agent_store=project_agents,
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        project_store=SqlAlchemyProjectStore(db_uri),
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        permission_store=SqlAlchemyPermissionStore(db_uri),
        memory_store=SqlAlchemyMemoryStore(db_uri),
        feature_flags=resolve_feature_flags({FEATURES_ENV_VAR: features} if features else {}),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        projects = []
        for name in ("Mem", "Other"):
            created = await client.post(
                "/v1/projects", json={"name": name}, headers=_as_user(ALICE)
            )
            projects.append(created.json())
        project, other = projects
        identities = f"/v1/projects/{project['id']}/identities"
        pm = (
            await client.post(
                identities, json={"name": "PM", "instructions": "Plan."}, headers=_as_user(ALICE)
            )
        ).json()
        pm_agent = _session_headers(db_uri, pm["active_session_id"], ALICE)
        base = f"/v1/projects/{project['id']}/memory"

        def write(headers):
            return client.put(
                "/v1/memory/entry",
                json={"path": "/working-state", "content": "Focus: launch"},
                headers=headers,
            )

        async def switch(on: bool, headers=None):
            config = {**project.get("config", {}), "memory": {"enabled": on}}
            return await client.patch(
                f"/v1/projects/{project['id']}",
                json={"config": config},
                headers=headers or _as_user(ALICE),
            )

        async def tool_headers() -> tuple[str, str]:
            bundle = await client.get(
                f"/v1/sessions/{pm['active_session_id']}/agent/contents", headers=_as_user(ALICE)
            )
            assert bundle.status_code == 200, bundle.text
            return bundle.headers[MEMORY_HEADER], bundle.headers[PROJECT_MEMORY_HEADER]

        info = (await client.get("/v1/info")).json()
        # Project memory ignores the deployment flag, even -memory.
        assert (info["memory"], info["project_memory"]) == (personal, True)
        # Personal memory keeps the deployment flag.
        mine = await client.get("/v1/memory/entries", headers=_as_user(ALICE))
        assert mine.status_code == (200 if personal else 404)

        # On by default, for a project that never touched the switch.
        assert (await write(pm_agent)).status_code == 200
        assert await tool_headers() == ("1", "1")
        branched = await client.post(
            f"{identities}/{pm['id']}/branches", json={}, headers=_as_user(ALICE)
        )
        assert branched.status_code == 200 and branched.json()["working_state_copied"] is True
        listed = (await client.get(identities, headers=_as_user(ALICE))).json()["data"]
        assert len(next(r for r in listed if r["id"] == pm["id"])["branches"]) == 1

        # Agents can't turn it off; a person can, with no restart.
        assert (await switch(False, pm_agent)).status_code == 403
        assert (await switch(False)).status_code == 200
        off = await write(pm_agent)
        assert off.status_code == 403 and "Project settings" in off.text
        assert (await client.get(f"{base}/entries", headers=_as_user(ALICE))).status_code == 403
        branched = await client.post(
            f"{identities}/{pm['id']}/branches", json={}, headers=_as_user(ALICE)
        )
        assert branched.status_code == 403
        # The role's runner is told to leave out the memory, branch and merge tools.
        assert await tool_headers() == ("0", "0")
        listed = (await client.get(identities, headers=_as_user(ALICE))).json()["data"]
        assert next(r for r in listed if r["id"] == pm["id"])["branches"] == []
        # The other project keeps its memory.
        other_entries = f"/v1/projects/{other['id']}/memory/entries"
        assert (await client.get(other_entries, headers=_as_user(ALICE))).status_code == 200

        # Back on: the memories and the branch were kept.
        assert (await switch(True)).status_code == 200
        kept = (await client.get(f"{base}/entries", headers=_as_user(ALICE))).json()["entries"]
        assert f"/identities/{pm['id']}/working-state" in [entry["path"] for entry in kept]
        listed = (await client.get(identities, headers=_as_user(ALICE))).json()["data"]
        assert len(next(r for r in listed if r["id"] == pm["id"])["branches"]) == 1


async def test_a_slack_responder_reads_only_the_shared_area_and_its_roles(client, db_uri):
    """A Slack thread's responder reads the shared notes and its role's, never another role's."""
    from omnigent.stores.conversation_store import (
        SLACK_RESPONDER_LABEL_KEY,
        SLACK_RESPONDER_ROLE_LABEL_KEY,
    )

    project = (
        await client.post("/v1/projects", json={"name": "Mem"}, headers=_as_user(ALICE))
    ).json()
    identities = f"/v1/projects/{project['id']}/identities"
    pm, designer = [
        (
            await client.post(
                identities, json={"name": name, "instructions": "x"}, headers=_as_user(ALICE)
            )
        ).json()
        for name in ("PM", "Designer")
    ]
    base = f"/v1/projects/{project['id']}/memory"
    for path in (
        "/project/stack",
        f"/identities/{pm['id']}/plan",
        f"/identities/{designer['id']}/x",
    ):
        written = await client.put(
            f"{base}/entry", json={"path": path, "content": "x"}, headers=_as_user(ALICE)
        )
        assert written.status_code == 200, written.text

    # A real link: a responder whose link can't be found reads nothing.
    link = await client.put(
        f"/v1/projects/{project['id']}/slack",
        json={"channel_link": "https://app.slack.com/client/T0ZZMEM1/C0ZZMEM1"},
        headers=_as_user(ALICE),
    )
    assert link.status_code == 200, link.text
    binding_id = link.json()["id"]

    def responder(role: str | None) -> dict[str, str]:
        labels = {SLACK_RESPONDER_LABEL_KEY: f"{binding_id}:1790000001.000100"}
        if role is not None:
            labels[SLACK_RESPONDER_ROLE_LABEL_KEY] = role
        session = SqlAlchemyConversationStore(db_uri).create_conversation(
            project_id=project["id"], labels=labels
        )
        SqlAlchemyPermissionStore(db_uri).grant(ALICE, session.id, LEVEL_OWNER)
        return _session_headers(db_uri, session.id, ALICE)

    answering = responder(pm["id"])

    async def get(path: str, headers=answering, route="/v1/memory/entry"):
        return await client.get(route, params={"path": path}, headers=headers)

    assert (await get("/project/stack")).status_code == 200
    assert (await get(f"/identities/{pm['id']}/plan")).status_code == 200
    assert (await get(f"/identities/{designer['id']}/x")).status_code == 403
    assert (await get(f"/identities/{designer['id']}/x", route=f"{base}/entry")).status_code == 403
    # Path tricks can't climb out of the allowed areas.
    sneaky = await get(f"/project/../identities/{designer['id']}/x")
    assert sneaky.status_code in (400, 422), sneaky.text
    # Listing needs a prefix inside its scope; the shared area lists alone.
    assert (await client.get("/v1/memory/entries", headers=answering)).status_code == 403
    listed = await client.get(
        "/v1/memory/entries", params={"prefix": "/project"}, headers=answering
    )
    assert [entry["path"] for entry in listed.json()["entries"]] == ["/project/stack"]
    other = await client.get(
        f"{base}/entries", params={"prefix": f"/identities/{designer['id']}"}, headers=answering
    )
    assert other.status_code == 403
    searched = await client.post(
        "/v1/memory/search",
        json={"query": "x", "path_prefix": f"/identities/{designer['id']}"},
        headers=answering,
    )
    assert searched.status_code == 403
    # It writes nothing, and a responder whose role is unknown reads nothing.
    wrote = await client.put(
        "/v1/memory/entry", json={"path": "/project/y", "content": "x"}, headers=answering
    )
    assert wrote.status_code == 403
    assert (await get("/project/stack", headers=responder(None))).status_code == 403
    # Once the channel is marked as including outsiders, the responder reads no memory.
    opened = await client.put(
        f"/v1/projects/{project['id']}/slack/audience",
        json={"members_only": False},
        headers=_as_user(ALICE),
    )
    assert opened.status_code == 200, opened.text
    assert (await get("/project/stack")).status_code == 403


def _share_to_bob(db_uri: str, project_id: str, level: int) -> None:
    project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE)
    assert project is not None
    SqlProjectShareProvider(db_uri).grant(project, BOB, level, actor=ALICE)


async def _memory_board(client: httpx.AsyncClient, db_uri: str, *, factory_on: bool) -> str:
    """Alice's project, with Factory on for it when *factory_on*, and one shared note."""
    created = await client.post(
        "/v1/projects", json={"name": "Memory board"}, headers=_as_user(ALICE)
    )
    project_id = created.json()["id"]
    if factory_on:
        SqlAlchemyFactorySettingsStore(db_uri).update(
            project_id, actor_user_id=ALICE, changes={"enabled": True}
        )
    note = await client.put(
        f"/v1/projects/{project_id}/memory/entry",
        json={"path": "/project/notes.md", "content": "Alice's notes"},
        headers=_as_user(ALICE),
    )
    assert note.status_code == 200, note.text
    return project_id


@pytest.mark.asyncio
@pytest.mark.parametrize("store", ["sqlalchemy", "hindsight"])
@pytest.mark.parametrize("factory_on", [False, True], ids=["factory-off", "factory-on"])
async def test_a_viewer_reads_project_memory_and_writes_none(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    project_agents: SqlAlchemyAgentStore,
    store: str,
    factory_on: bool,
) -> None:
    app = _memory_app(
        db_uri, tmp_path, project_agents, store, "memory,factory" if factory_on else "memory"
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        project_id = await _memory_board(client, db_uri, factory_on=factory_on)
        base = f"/v1/projects/{project_id}/memory"
        _share_to_bob(db_uri, project_id, LEVEL_READ)

        read = await client.get(
            f"{base}/entry", params={"path": "/project/notes.md"}, headers=_as_user(BOB)
        )
        assert read.status_code == 200 and read.json()["content"] == "Alice's notes"
        # A search reads, so a viewer isn't refused; the SQL backend has no search at all.
        searched = await client.post(
            f"{base}/search", json={"query": "notes"}, headers=_as_user(BOB)
        )
        assert searched.status_code == (200 if store == "hindsight" else 404), searched.text
        for path in ("/project/notes.md", "/identities/orchestrator/working-state.md"):
            written = await client.put(
                f"{base}/entry",
                json={"path": path, "content": "Bob was here"},
                headers=_as_user(BOB),
            )
            assert written.status_code == 403, written.text
        deleted = await client.delete(
            f"{base}/entry", params={"path": "/project/notes.md"}, headers=_as_user(BOB)
        )
        assert deleted.status_code == 403, deleted.text

        kept = await client.get(
            f"{base}/entry", params={"path": "/project/notes.md"}, headers=_as_user(ALICE)
        )
        assert kept.json()["content"] == "Alice's notes"


@pytest.mark.asyncio
@pytest.mark.parametrize("store", ["sqlalchemy", "hindsight"])
@pytest.mark.parametrize("factory_on", [False, True], ids=["factory-off", "factory-on"])
async def test_an_editor_writes_and_deletes_project_memory(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    project_agents: SqlAlchemyAgentStore,
    store: str,
    factory_on: bool,
) -> None:
    app = _memory_app(
        db_uri, tmp_path, project_agents, store, "memory,factory" if factory_on else "memory"
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        project_id = await _memory_board(client, db_uri, factory_on=factory_on)
        base = f"/v1/projects/{project_id}/memory"
        _share_to_bob(db_uri, project_id, LEVEL_EDIT)

        written = await client.put(
            f"{base}/entry",
            json={"path": "/project/notes.md", "content": "Bob's edit"},
            headers=_as_user(BOB),
        )
        assert written.status_code == 200, written.text
        deleted = await client.delete(
            f"{base}/entry", params={"path": "/project/notes.md"}, headers=_as_user(BOB)
        )
        assert deleted.status_code == 200 and deleted.json()["deleted"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("store", ["sqlalchemy", "hindsight"])
async def test_a_read_only_sharing_mode_refuses_an_editors_memory_writes_on_a_factory_board(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    project_agents: SqlAlchemyAgentStore,
    store: str,
) -> None:
    app = _memory_app(db_uri, tmp_path, project_agents, store, "memory,factory")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        project_id = await _memory_board(client, db_uri, factory_on=True)
        base = f"/v1/projects/{project_id}/memory"
        _share_to_bob(db_uri, project_id, LEVEL_EDIT)
        written = await client.put(
            f"{base}/entry",
            json={"path": "/project/notes.md", "content": "Bob's edit"},
            headers=_as_user(BOB),
        )
        assert written.status_code == 200, written.text

        # Read-only caps Bob's EDIT share to READ on Factory's side, so his writes stop.
        app.state.factory_sharing_mode = lambda: SharingMode.READ_ONLY
        refused = await client.put(
            f"{base}/entry",
            json={"path": "/project/notes.md", "content": "Again"},
            headers=_as_user(BOB),
        )
        assert refused.status_code == 403, refused.text
        read = await client.get(
            f"{base}/entry", params={"path": "/project/notes.md"}, headers=_as_user(BOB)
        )
        assert read.status_code == 200 and read.json()["content"] == "Bob's edit"
