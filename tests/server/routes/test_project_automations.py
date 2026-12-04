"""A project's automations list: who may read it, what it shows and its health."""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import LEVEL_OWNER, RESERVED_USER_LOCAL, UnifiedAuthProvider
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from tests.server.routes.test_project_intake import _project
from tests.server.routes.test_projects_crud import ALICE, BOB, _as_user
from tests.server.routes.test_projects_crud import project_agents as project_agents

CAROL = "carol@example.com"
DAILY = "FREQ=DAILY;BYHOUR=9;BYMINUTE=0"


def _automations_app(
    db_uri: str, tmp_path: Path, agents: SqlAlchemyAgentStore, *, local_single_user: bool = False
) -> FastAPI:
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=agents,
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        project_store=SqlAlchemyProjectStore(db_uri),
        scheduled_task_store=SqlAlchemyScheduledTaskStore(db_uri),
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=local_single_user),
        permission_store=SqlAlchemyPermissionStore(db_uri),
    )


@pytest.fixture()
def automations_app(
    runtime_init: None, db_uri: str, tmp_path: Path, project_agents: SqlAlchemyAgentStore
) -> FastAPI:
    return _automations_app(db_uri, tmp_path, project_agents)


@pytest_asyncio.fixture()
async def client(automations_app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=automations_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        yield http


def _task(store, project_id: str | None, owner: str, name: str, **fields):
    return store.create(
        scheduled_task_id=uuid.uuid4().hex,
        name=name,
        prompt=f"secret instructions for {name}",
        rrule=DAILY,
        user_id=owner,
        agent_id=uuid.uuid4().hex,
        timezone="UTC",
        workspace="/private/repo",
        host_id=uuid.uuid4().hex,
        project_id=project_id,
        max_cost_usd=3.0,
        **fields,
    )


async def test_project_members_see_its_automations_and_their_health(
    automations_app: FastAPI, client: httpx.AsyncClient
) -> None:
    store = automations_app.state.scheduled_task_store
    project = await _project(client, ALICE, "zz-automations (throwaway)")
    other = await _project(client, ALICE, "zz-automations-other (throwaway)")
    shares = f"/v1/projects/{project['id']}/shares"
    assert (await client.post(shares, json={"user_id": BOB}, headers=_as_user(ALICE))).is_success

    daily = _task(store, project["id"], ALICE, "Daily report")
    _task(store, other["id"], ALICE, "Elsewhere")
    now = int(time.time())
    for offset, status in ((3, "succeeded"), (2, "failed"), (1, "failed")):
        store.create_run(
            uuid.uuid4().hex,
            daily.id,
            status,
            now - offset * 86400,
            fired_at=now - offset * 86400,
            finished_at=now - offset * 86400 + 60,
            error_code="host_offline" if status == "failed" else None,
        )

    url = f"/v1/projects/{project['id']}/automations"
    owner_view = (await client.get(url, headers=_as_user(ALICE))).json()["data"]
    member_view = (await client.get(url, headers=_as_user(BOB))).json()["data"]

    assert [row["name"] for row in owner_view] == ["Daily report"]  # not other projects' tasks
    row = owner_view[0]
    assert row["last_run_status"] == "failed"
    assert row["last_run_error_code"] == "host_offline"
    assert row["failure_streak"] == 2
    assert row["overdue"] is True  # last success 3 days ago on a daily schedule
    assert row["can_manage"] is True
    # Members read the same health, but no prompt, workspace, host, session or cap.
    assert [r["can_manage"] for r in member_view] == [False]
    for hidden in ("prompt", "workspace", "host_id", "session_id", "max_cost_usd"):
        assert hidden not in member_view[0]
    assert member_view[0]["failure_streak"] == 2


async def test_strangers_and_other_projects_agents_get_nothing(
    automations_app: FastAPI, client: httpx.AsyncClient, db_uri: str
) -> None:
    store = automations_app.state.scheduled_task_store
    project = await _project(client, ALICE, "zz-automations-private (throwaway)")
    other = await _project(client, ALICE, "zz-automations-agent (throwaway)")
    _task(store, project["id"], ALICE, "Daily report")
    url = f"/v1/projects/{project['id']}/automations"

    assert (await client.get(url, headers=_as_user(CAROL))).status_code == 404
    elsewhere = {**_as_user(ALICE), ORCHESTRATION_SOURCE_HEADER: other["main_session_id"]}
    assert (await client.get(url, headers=elsewhere)).status_code == 403
    # The project's agent must verify through its bound runner, as an honest agent does.
    token = f"runner-{uuid.uuid4().hex}"
    SqlAlchemyConversationStore(db_uri).set_runner_id(
        project["main_session_id"], token_bound_runner_id(token)
    )
    here = {
        **_as_user(ALICE),
        ORCHESTRATION_SOURCE_HEADER: project["main_session_id"],
        RUNNER_TUNNEL_TOKEN_HEADER: token,
    }
    assert [r["name"] for r in (await client.get(url, headers=here)).json()["data"]] == [
        "Daily report"
    ]


async def test_an_unverified_source_lists_no_project_automations(
    automations_app: FastAPI, client: httpx.AsyncClient, db_uri: str
) -> None:
    """A source naming a session in the project, with a runner token whose only session is
    unfiled, verifies to nothing, so the listing shows no project automations."""
    store = automations_app.state.scheduled_task_store
    project = await _project(client, ALICE, "zz-automations-unverified (throwaway)")
    _task(store, project["id"], ALICE, "Daily report")
    conversations = SqlAlchemyConversationStore(db_uri)
    token = f"runner-{uuid.uuid4().hex}"
    unfiled = conversations.create_conversation()
    SqlAlchemyPermissionStore(db_uri).grant(ALICE, unfiled.id, LEVEL_OWNER)
    conversations.set_runner_id(unfiled.id, token_bound_runner_id(token))
    headers = {
        **_as_user(ALICE),
        ORCHESTRATION_SOURCE_HEADER: project["main_session_id"],
        RUNNER_TUNNEL_TOKEN_HEADER: token,
    }

    response = await client.get(f"/v1/projects/{project['id']}/automations", headers=headers)
    assert response.status_code == 404, response.text


async def test_an_automation_bound_to_a_role_lists_it_and_can_be_unbound(
    automations_app: FastAPI, client: httpx.AsyncClient, db_uri: str
) -> None:
    store = automations_app.state.scheduled_task_store
    projects = SqlAlchemyProjectStore(db_uri)
    project = await _project(client, ALICE, "zz-automations-role (throwaway)")
    identity = projects.create_identity(
        project["id"], uuid.uuid4().hex, name="Monitor", instructions="Watch.", user_id=ALICE
    )
    task = _task(store, project["id"], ALICE, "Daily summary", project_identity_id=identity.id)
    url = f"/v1/projects/{project['id']}/automations"

    row = (await client.get(url, headers=_as_user(ALICE))).json()["data"][0]
    assert (row["role"], row["runs_as_role"]) == ("Monitor", True)

    task_url = f"/v1/scheduled-tasks/{task.id}"
    unknown = await client.patch(task_url, json={"run_as_role": "Nobody"}, headers=_as_user(ALICE))
    assert unknown.status_code == 404
    # A role with no session yet can't take it on.
    idle = await client.patch(task_url, json={"run_as_role": "Monitor"}, headers=_as_user(ALICE))
    assert idle.status_code == 409
    unbound = await client.patch(task_url, json={"run_as_role": None}, headers=_as_user(ALICE))
    assert unbound.status_code == 200, unbound.text
    assert unbound.json()["project_identity_id"] is None
    assert store.get(task.id).project_identity_id is None


async def test_two_capped_automations_for_one_role_both_keep_their_caps(
    automations_app: FastAPI, client: httpx.AsyncClient, db_uri: str
) -> None:
    store = automations_app.state.scheduled_task_store
    project = await _project(client, ALICE, "zz-automations-caps (throwaway)")
    identity = SqlAlchemyProjectStore(db_uri).create_identity(
        project["id"], uuid.uuid4().hex, name="Monitor", instructions="Watch.", user_id=ALICE
    )
    role_session = uuid.uuid4().hex
    first, second = (
        _task(
            store,
            project["id"],
            ALICE,
            name,
            project_identity_id=identity.id,
            session_mode="continue",
            session_id=role_session,
        )
        for name in ("Check A", "Check B")
    )
    # Each run is its own side chat, so the role's session never carries either cap.
    capped = await client.patch(
        f"/v1/scheduled-tasks/{second.id}", json={"max_cost_usd": 2.0}, headers=_as_user(ALICE)
    )
    assert capped.status_code == 200, capped.text
    assert (store.get(first.id).max_cost_usd, store.get(second.id).max_cost_usd) == (3.0, 2.0)


async def test_unbinding_a_roles_second_capped_automation_is_refused(
    automations_app: FastAPI, client: httpx.AsyncClient, db_uri: str
) -> None:
    store = automations_app.state.scheduled_task_store
    project = await _project(client, ALICE, "zz-automations-unbind (throwaway)")
    identity = SqlAlchemyProjectStore(db_uri).create_identity(
        project["id"], uuid.uuid4().hex, name="Monitor", instructions="Watch.", user_id=ALICE
    )
    role_session = uuid.uuid4().hex
    first, second = (
        _task(
            store,
            project["id"],
            ALICE,
            name,
            project_identity_id=identity.id,
            session_mode="continue",
            session_id=role_session,
        )
        for name in ("Check A", "Check B")
    )
    unbound = await client.patch(
        f"/v1/scheduled-tasks/{first.id}", json={"run_as_role": None}, headers=_as_user(ALICE)
    )
    assert unbound.status_code == 200, unbound.text
    # Unbound, both would continue the role's session with a cap each.
    refused = await client.patch(
        f"/v1/scheduled-tasks/{second.id}", json={"run_as_role": None}, headers=_as_user(ALICE)
    )
    assert refused.status_code == 400
    assert "already continues this session" in refused.json()["error"]["message"]
    assert store.get(second.id).project_identity_id == identity.id


async def test_a_single_user_server_finds_the_project_of_a_role_binding(
    runtime_init: None, db_uri: str, tmp_path: Path, project_agents: SqlAlchemyAgentStore
) -> None:
    app = _automations_app(db_uri, tmp_path, project_agents, local_single_user=True)
    store = app.state.scheduled_task_store
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        created = await client.post("/v1/projects", json={"name": "zz-local-role (throwaway)"})
        assert created.status_code in (200, 201), created.text
        project = created.json()
        SqlAlchemyProjectStore(db_uri).create_identity(
            project["id"],
            uuid.uuid4().hex,
            name="Monitor",
            instructions="Watch.",
            user_id=RESERVED_USER_LOCAL,
        )
        task = _task(store, project["id"], None, "Daily summary")
        url = f"/v1/scheduled-tasks/{task.id}"
        unknown = await client.patch(url, json={"run_as_role": "Nobody"})
        idle = await client.patch(url, json={"run_as_role": "Monitor"})
    # The local user's project is found, so the role is what's checked.
    assert unknown.status_code == 404
    assert "no role named" in unknown.json()["error"]["message"]
    assert idle.status_code == 409, idle.text


async def test_a_single_user_server_lists_its_project_automations(
    runtime_init: None, db_uri: str, tmp_path: Path, project_agents: SqlAlchemyAgentStore
) -> None:
    app = _automations_app(db_uri, tmp_path, project_agents, local_single_user=True)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        created = await client.post("/v1/projects", json={"name": "zz-local-list (throwaway)"})
        assert created.status_code in (200, 201), created.text
        project = created.json()
        _task(app.state.scheduled_task_store, project["id"], None, "Daily summary")
        listed = await client.get(f"/v1/projects/{project['id']}/automations")
    assert listed.status_code == 200, listed.text
    [row] = listed.json()["data"]
    assert (row["name"], row["can_manage"]) == ("Daily summary", True)


async def test_an_automation_opts_into_catching_up_missed_runs(
    automations_app: FastAPI, client: httpx.AsyncClient
) -> None:
    store = automations_app.state.scheduled_task_store
    task = _task(store, None, ALICE, "Weekly refresh")
    url = f"/v1/scheduled-tasks/{task.id}"
    saved = await client.get(url, headers=_as_user(ALICE))
    assert saved.json()["catch_up_window_seconds"] is None

    on = await client.patch(url, json={"catch_up_window_seconds": 43200}, headers=_as_user(ALICE))
    assert on.status_code == 200, on.text
    assert on.json()["catch_up_window_seconds"] == 43200
    assert store.get(task.id).catch_up_window_seconds == 43200
    too_short = await client.patch(
        url, json={"catch_up_window_seconds": 60}, headers=_as_user(ALICE)
    )
    assert too_short.status_code == 422
    off = await client.patch(url, json={"catch_up_window_seconds": None}, headers=_as_user(ALICE))
    assert off.status_code == 200, off.text
    assert store.get(task.id).catch_up_window_seconds is None
