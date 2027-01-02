"""Integration tests for the scheduled-tasks CRUD routes.

Uses a real ``SqlAlchemyScheduledTaskStore`` + ``SqlAlchemyPermissionStore`` so
the full request → store → response pipeline is exercised, including RRULE
validation (400s) and live-scheduler sync on every mutation.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import threading
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from omnigent.automations_availability import AUTOMATIONS_HEADER
from omnigent.db.utils import builtin_agent_id
from omnigent.entities.scheduled_task import ScheduledTaskPolicy
from omnigent.factory.managed_tasks import manager_mutation_guard
from omnigent.native.native_coding_agents import CLAUDE_NATIVE_AGENT_NAME, CODEX_NATIVE_AGENT_NAME
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.agent_session_scope import SESSION_SCOPE_LABEL_KEYS
from omnigent.server.app import create_app
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_OWNER, LEVEL_READ, SharingMode
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.server.managed_hosts import ManagedSandboxConfig, ManagedSandboxDeployment
from omnigent.server.routes import scheduled_tasks as scheduled_tasks_routes
from omnigent.server.routes._sessions.common import _TURN_LEVEL_CAP_LABEL
from omnigent.server.routes.sessions import routes_events
from omnigent.server.scheduled import harness_settings
from omnigent.server.scheduled.dispatch_scheduler import (
    PersistentTaskScheduler,
    ScheduledTaskDispatchHooks,
)
from omnigent.server.scheduled.task_policies import (
    launch_policies,
    resolve_launch_tree,
    sync_task_policies,
)
from omnigent.server.scheduled.workflow_automations import (
    CONTINUED_SESSION_MESSAGE,
    TASK_SESSION_MESSAGE,
)
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store import (
    LOOP_TIMER_LABEL_KEY,
    LOOP_TIMER_SUPERSEDED_LABEL_KEY,
    SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY,
    SCHEDULED_TASK_OUTCOME_LABEL_KEY,
    SCHEDULED_TASK_POLICIES_CLEARED,
    SCHEDULED_TASK_POLICIES_LABEL_KEY,
    SCHEDULED_TASK_RUN_LABEL_KEY,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.policy_store.sqlalchemy_store import SqlAlchemyPolicyStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import (
    SqlAlchemyScheduledTaskStore,
)
from tests._helpers.statements import recorded_statements
from tests.budgets import budget
from tests.debug_log_helpers import capture_debug_rows
from tests.server import test_factory_connection_rule_ownership as connection_rule_ownership
from tests.server.conftest import ControllableMockClient
from tests.server.helpers import FakeSandboxLauncher

factory_connections = connection_rule_ownership.connections

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("frozen_recurrence_clock")]


def _sandbox_deployment(
    *, manages_profiles: bool = False, mcp_selection: object | None = None
) -> ManagedSandboxDeployment:
    launcher = FakeSandboxLauncher()
    launcher.manages_profiles = manages_profiles
    return ManagedSandboxDeployment.single(
        ManagedSandboxConfig(
            provider="company",
            server_url="https://test.example",
            token_ttl_s=100,
            launcher_factory=lambda: launcher,
            manages_profiles=manages_profiles,
            mcp_selection=mcp_selection,  # type: ignore[arg-type]
        )
    )


@pytest.fixture(autouse=True)
def _stub_host_workspace_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _validate_workspace(**kwargs: object) -> str:
        workspace = kwargs["workspace"]
        if not isinstance(workspace, str) or not workspace.startswith("/"):
            from omnigent.errors import ErrorCode, OmnigentError

            raise OmnigentError(
                "workspace must be an absolute path starting with /",
                code=ErrorCode.INVALID_INPUT,
            )
        return workspace

    monkeypatch.setattr(
        scheduled_tasks_routes,
        "validate_existing_host_workspace",
        _validate_workspace,
    )


def _build_app(
    db_uri: str,
    tmp_path: Path,
    *,
    persistent: bool = False,
    one_time: bool = False,
    retries: bool = False,
    overlap: bool = False,
    queue: bool = False,
    timers: bool = False,
    loops: bool = False,
    local_single_user: bool = False,
    projects: bool = True,
    automations: bool | Callable[[], bool] | None = None,
    automations_feature: bool = True,
    workflows: bool = False,
    policies: bool = False,
    policy_store: bool | None = None,
    sandbox_config: ManagedSandboxDeployment | None = None,
) -> FastAPI:
    from omnigent.server.auth import UnifiedAuthProvider
    from omnigent.stores.host_store import HostStore

    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        sandbox_config=sandbox_config,
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        permission_store=SqlAlchemyPermissionStore(db_uri),
        scheduled_task_store=SqlAlchemyScheduledTaskStore(db_uri),
        # A real host store so pinned-host create authorization (existence +
        # ownership) resolves against actual host rows. Without it,
        # ``app.state.host_store`` is None and the route skips the check.
        host_store=HostStore(db_uri),
        project_store=SqlAlchemyProjectStore(db_uri) if projects else None,
        # A store without the release feature shows the feature gates on its own.
        policy_store=(
            SqlAlchemyPolicyStore(db_uri)
            if (policies if policy_store is None else policy_store)
            else None
        ),
        automations=automations,
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=local_single_user),
        feature_flags=resolve_feature_flags(
            {
                "OMNIGENT_FEATURES": (
                    ("automations_v2" if persistent else "-automations_v2")
                    + ("" if automations_feature else ",-automations")
                    + (",one_time_automations" if one_time else "")
                    + (",automation_retries" if retries else "")
                    + (",automation_overlap_mode" if overlap else "")
                    + (",automation_overlap_queue" if queue else "")
                    + (",session_timers" if timers else "")
                    + (",session_loops" if loops else "")
                    + (",workflows" if workflows else ",-workflows")
                    + (",automation_policies" if policies else "")
                )
            }
        ),
        server_config={"scheduled_task_scheduler": {"startup_retry_seconds": 0.01}},
        scheduled_task_dispatch=(
            ScheduledTaskDispatchHooks(AsyncMock(), AsyncMock(return_value=None))
            if persistent
            else None
        ),
    )


@pytest.fixture()
def auth_app(
    runtime_init: None, db_uri: str, tmp_path: Path, request: pytest.FixtureRequest
) -> FastAPI:
    # ``True`` turns on the database scheduler, with timers; ``"one_time"`` also
    # enables one-time automations on it; ``"one_time_without_dispatch"`` enables
    # only that release feature, which needs the database scheduler to take effect.
    # ``"retries"`` and ``"retries_without_dispatch"`` do the same for retries, and
    # ``"overlap"`` and ``"overlap_without_dispatch"`` for overlap modes. ``"queue"``
    # adds queuing to them, and ``"queue_without_overlap"`` enables only its feature.
    param = getattr(request, "param", False)
    app = _build_app(
        db_uri,
        tmp_path,
        sandbox_config=dataclasses.replace(_sandbox_deployment(), factory_allowed_providers=())
        if param == "factory-provider"
        else None,
        persistent=param
        in (
            True,
            "one_time",
            "retries",
            "overlap",
            "retries_and_overlap",
            "queue",
            "queue_without_overlap",
            "policies",
            "policy_store_without_feature",
        ),
        one_time=param in ("one_time", "one_time_without_dispatch"),
        retries=param in ("retries", "retries_without_dispatch", "retries_and_overlap"),
        overlap=param in ("overlap", "overlap_without_dispatch", "retries_and_overlap", "queue"),
        queue=param in ("queue", "queue_without_overlap"),
        timers=param in (True, "one_time"),
        loops=param in (True, "one_time"),
        policies=param == "policies",
        policy_store=param in ("policies", "policy_store_without_feature"),
    )
    _make_user(db_uri)
    _register_host(app, "4b653f6031f35d168cc0b37caa1306d1", "alice@example.com")
    return app


def _register_host(app: FastAPI, host_id: str, owner: str) -> None:
    """Persist a host owned by ``owner`` so the pinned-host owner check resolves.

    A local store row is all the create-time authorization needs — it never
    contacts the host (no ``host.stat`` / workspace RPC in the no-workspace
    path), so the host does not need to be online in the registry.
    """
    app.state.host_store.upsert_on_connect(host_id, f"{owner}-laptop", owner)


@asynccontextmanager
async def _serve(
    app: FastAPI, mock_llm: ControllableMockClient, tmp_path: Path
) -> AsyncIterator[httpx.AsyncClient]:
    from omnigent.runtime import set_harness_process_manager
    from omnigent.runtime.harnesses.process_manager import HarnessProcessManager

    pm = HarnessProcessManager(tmp_parent=tmp_path / "harness_pm")
    await pm.start()
    set_harness_process_manager(pm)

    # Enter the lifespan so app.state.scheduled_task_scheduler exists and the
    # routes can sync to it.
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            yield c

    mock_llm.release_all()
    set_harness_process_manager(None)
    await pm.shutdown()


@pytest_asyncio.fixture()
async def auth_client(
    auth_app: FastAPI,
    mock_llm: ControllableMockClient,
    tmp_path: Path,
) -> AsyncIterator[httpx.AsyncClient]:
    async with _serve(auth_app, mock_llm, tmp_path) as client:
        yield client


def _headers(email: str = "alice@example.com") -> dict[str, str]:
    return {"X-Forwarded-Email": email}


def _make_user(db_uri: str, email: str = "alice@example.com") -> None:
    SqlAlchemyPermissionStore(db_uri).ensure_user(email, is_admin=False)


_VALID_RRULE = "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR=9;BYMINUTE=0"


def _create_body(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "name": "nightly triage",
        "prompt": "triage the queue",
        "rrule": _VALID_RRULE,
        "agent_id": builtin_agent_id(CLAUDE_NATIVE_AGENT_NAME),
        "timezone": "America/Los_Angeles",
        "workspace": "/repo",
        "host_id": "4b653f6031f35d168cc0b37caa1306d1",
    }
    body.update(overrides)
    return body


@pytest.mark.parametrize("operation", ["create", "update"])
async def test_schedule_validation_keeps_requests_responsive(
    auth_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    import asyncio
    import threading

    url = "/v1/scheduled-tasks"
    method = "POST"
    body = _create_body(rrule="FREQ=DAILY")
    if operation == "update":
        created = await auth_client.post(url, json=body, headers=_headers())
        assert created.status_code == 200, created.text
        url += "/" + created.json()["id"]
        method = "PATCH"
        body = {"rrule": "FREQ=WEEKLY"}

    entered = threading.Event()
    release = threading.Event()

    def recurrence_clock() -> float:
        # Hold the clock boundary to check concurrent HTTP service, then expire
        # the real iterator's deadline without an expensive recurrence.
        if not entered.is_set():
            entered.set()
            assert release.wait(budget(5)), "recurrence validation blocked the event loop"
            return 0
        return 1

    monkeypatch.setattr("omnigent.server.scheduled._bounded_rrule.thread_time", recurrence_clock)
    pending = asyncio.create_task(auth_client.request(method, url, json=body, headers=_headers()))
    try:
        assert await asyncio.to_thread(entered.wait, budget(2))
        # The GET must answer while validation is still parked; the timeout only guards a hang.
        response = await asyncio.wait_for(
            auth_client.get("/v1/scheduled-tasks", headers=_headers()), timeout=budget(10)
        )
        assert response.status_code == 200, response.text
        assert not pending.done()
    finally:
        release.set()
        result = await pending
    assert result.status_code == 400, result.text
    assert "time limit" in result.text


async def test_create_lists_and_gets(
    auth_client: httpx.AsyncClient, auth_app: FastAPI, db_uri: str, factory_connections: Any
) -> None:
    _make_user(db_uri)
    headers = {
        **_headers(),
        "x-omnigent-automation-source": "ui",
        "x-omnigent-automation-template": "jira",
    }
    with capture_debug_rows("server") as rows:
        resp = await auth_client.post(
            "/v1/scheduled-tasks",
            json=_create_body(name="private-name", prompt="private-prompt", max_cost_usd=2.5),
            headers=headers,
        )
    assert resp.status_code == 200, resp.text
    [event] = [row for row in rows if row["event_name"] == "scheduled_task_created"]
    assert event["user_id"] == "alice@example.com"
    assert event["attributes"]["task_id"] == resp.json()["id"]
    assert event["attributes"]["creation_source"] == "ui"
    assert event["attributes"]["template_id"] == "jira"
    assert "private-name" not in json.dumps(event)
    assert "private-prompt" not in json.dumps(event)
    created = resp.json()
    assert created["name"] == "private-name"
    assert created["rrule"] == _VALID_RRULE
    assert created["owner_user_id"] == "alice@example.com"
    assert created["workspace"] == "/repo"
    assert created["host_id"] == "4b653f6031f35d168cc0b37caa1306d1"
    assert created["max_cost_usd"] == 2.5
    assert created["base_branch"] is None
    assert created["notifications"] is True
    assert created["execution_target"] == "connected_host"
    task_id = created["id"]

    listed = await auth_client.get("/v1/scheduled-tasks", headers=_headers())
    assert listed.status_code == 200
    ids = [t["id"] for t in listed.json()["scheduled_tasks"]]
    assert task_id in ids

    got = await auth_client.get(f"/v1/scheduled-tasks/{task_id}", headers=_headers())
    assert got.status_code == 200
    assert got.json()["id"] == task_id
    assert got.json()["max_cost_usd"] == 2.5
    assert got.json()["managed_by"] is None
    factory_request, _, _, _, _ = factory_connections
    watcher, expected = connection_rule_ownership._owned(
        factory_connections, "jira", "current", owner="alice@example.com"
    )
    previous_factory = auth_app.state.factory
    auth_app.state.factory = factory_request.app.state.factory
    try:
        listed = await auth_client.get("/v1/scheduled-tasks", headers=_headers())
        assert listed.status_code == 200, listed.text
        by_id = {task["id"]: task for task in listed.json()["scheduled_tasks"]}
        assert set(by_id) == {task_id, watcher.id}
        assert by_id[task_id]["managed_by"] is None
        assert by_id[watcher.id]["managed_by"] == expected
        detail = await auth_client.get(f"/v1/scheduled-tasks/{watcher.id}", headers=_headers())
        assert detail.status_code == 200, detail.text
        assert detail.json()["managed_by"] == expected
        # A present rule that can't be parsed leaves ownership unverified; a copy is personal.
        _, _, beta, tasks, _ = factory_connections
        malformed, broken = connection_rule_ownership._owned(
            factory_connections, "github", "current", owner="alice@example.com"
        )
        stored = beta.get_doc_after_gate(
            broken["project_id"], "connection_rule", broken["connection_id"]
        )
        assert beta.put_doc(
            broken["project_id"],
            "connection_rule",
            broken["connection_id"],
            {**stored.payload, "events": None},
        )
        personal = connection_rule_ownership._task(
            tasks, watcher.prompt, owner="alice@example.com"
        )
        listed = await auth_client.get("/v1/scheduled-tasks", headers=_headers())
        assert listed.status_code == 200, listed.text
        by_id = {task["id"]: task for task in listed.json()["scheduled_tasks"]}
        unverified = connection_rule_ownership.UNVERIFIED_OWNER
        for task, managed_by in ((malformed, unverified), (personal, None)):
            assert by_id[task.id]["managed_by"] == managed_by
            detail = await auth_client.get(f"/v1/scheduled-tasks/{task.id}", headers=_headers())
            assert detail.status_code == 200, detail.text
            assert detail.json()["managed_by"] == managed_by
        refused = await auth_client.patch(
            f"/v1/scheduled-tasks/{malformed.id}", json={"name": "renamed"}, headers=_headers()
        )
        assert refused.status_code == 409, refused.text
        assert tasks.get(malformed.id) == malformed
        renamed = await auth_client.patch(
            f"/v1/scheduled-tasks/{personal.id}", json={"name": "renamed"}, headers=_headers()
        )
        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["managed_by"] is None
    finally:
        auth_app.state.factory = previous_factory


@pytest.mark.parametrize("flag_on", [True, False], ids=["flag_on", "flag_off"])
@pytest.mark.parametrize("operation", ["create", "update"])
async def test_a_full_host_refuses_another_pin_while_rotation_moves_tasks(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    flag_on: bool,
) -> None:
    """With the rotation flag on, a host at its pinned-task limit refuses one more pin."""
    from omnigent.server.feature_flags import Feature
    from tests._helpers.import_host_harness import serving_features

    _make_user(db_uri)
    monkeypatch.setattr("omnigent.stores.host_store.HOST_PINNED_TASK_LIMIT", 1)
    full_host = "4b653f6031f35d168cc0b37caa1306d1"
    other_host = uuid.uuid4().hex
    # A second machine: another name, so it doesn't read as the first host rotating.
    auth_app.state.host_store.upsert_on_connect(other_host, "alice-desktop", "alice@example.com")
    url = "/v1/scheduled-tasks"
    with serving_features({Feature.ROTATION_MOVES_SCHEDULED_TASKS} if flag_on else set()):
        first = await auth_client.post(url, json=_create_body(), headers=_headers())
        assert first.status_code == 200, first.text
        if operation == "create":
            response = await auth_client.post(url, json=_create_body(), headers=_headers())
        else:
            elsewhere = await auth_client.post(
                url, json=_create_body(host_id=other_host), headers=_headers()
            )
            assert elsewhere.status_code == 200, elsewhere.text
            task_id = elsewhere.json()["id"]
            response = await auth_client.patch(
                f"{url}/{task_id}", json={"host_id": full_host}, headers=_headers()
            )

    if not flag_on:
        assert response.status_code == 200, response.text
        assert response.json()["host_id"] == full_host
        return
    assert response.status_code == 409, response.text
    assert response.json()["error"]["message"] == (
        "This host already has the maximum of 1 scheduled tasks pinned to it"
    )
    listed = await auth_client.get(url, headers=_headers())
    hosts = sorted(task["host_id"] for task in listed.json()["scheduled_tasks"])
    expected = [full_host] if operation == "create" else sorted([full_host, other_host])
    assert hosts == expected


@pytest.mark.parametrize(
    ("method", "suffix", "expected_calls"),
    [
        (
            "GET",
            "",
            {
                "list_owner_page",
                "list_stale_running_runs_for_tasks",
                "update_run",
                "list_latest_runs_for_tasks",
            },
        ),
        (
            "GET",
            "/{id}",
            {
                "get",
                "list_stale_running_runs_for_tasks",
                "update_run",
                "list_latest_runs_for_tasks",
            },
        ),
        ("GET", "/{id}/runs", {"get", "list_runs", "update_run", "get_session_activity"}),
        ("GET", "/{id}/run-steps", {"get", "list_runs"}),
        ("GET", "/inbox", {"list_inbox_failures"}),
        ("GET", "/{id}/run-stats", {"get", "list_run_statuses"}),
        ("GET", "/{id}/run-pull-requests", {"get", "list_runs"}),
        ("PATCH", "/{id}", {"get", "update", "list_latest_runs_for_tasks"}),
        ("DELETE", "/{id}", {"get", "delete"}),
        ("POST", "", {"create"}),
    ],
)
async def test_route_store_calls_leave_the_event_loop(
    auth_client, auth_app, db_uri, monkeypatch, method, suffix, expected_calls
):
    from omnigent.server.scheduled.run_reconciler import STALE_RUN_MAX_AGE_SECONDS

    created = await auth_client.post(
        "/v1/scheduled-tasks", json=_create_body(), headers=_headers()
    )
    assert created.status_code == 200, created.text
    task_id = created.json()["id"]
    auth_app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "workflows"})
    conversations = SqlAlchemyConversationStore(db_uri)
    session = conversations.create_conversation(conversation_id=uuid.uuid4().hex)
    _seed_run(
        db_uri,
        task_id,
        uuid.uuid4().hex,
        status="running",
        scheduled_at=int(time.time()) - STALE_RUN_MAX_AGE_SECONDS - 60,
        conversation_id=session.id,
    )
    loop_thread = threading.get_ident()
    calls = set()

    def checked(operation):
        def invoke(*args, **kwargs):
            assert threading.get_ident() != loop_thread, operation.__name__
            calls.add(operation.__name__)
            return operation(*args, **kwargs)

        return invoke

    store = auth_app.state.scheduled_task_store
    for name in (
        "get",
        "list_owner_page",
        "create",
        "update",
        "delete",
        "list_runs",
        "update_run",
        "list_stale_running_runs_for_tasks",
        "list_latest_runs_for_tasks",
        "list_inbox_failures",
        "list_run_statuses",
    ):
        monkeypatch.setattr(store, name, checked(getattr(store, name)))
    monkeypatch.setattr(
        SqlAlchemyConversationStore,
        "get_session_activity",
        checked(SqlAlchemyConversationStore.get_session_activity),
    )
    body = _create_body() if method == "POST" else {"name": "renamed"}
    response = await auth_client.request(
        method,
        "/v1/scheduled-tasks" + suffix.format(id=task_id),
        json=body if method in {"POST", "PATCH"} else None,
        headers=_headers(),
    )
    assert response.status_code == 200, response.text
    assert expected_calls <= calls


async def test_task_list_pages_on_request_and_lists_everything_by_default(
    auth_client, monkeypatch
):
    # Unpaged reads walk the store in batches; three tasks take two.
    monkeypatch.setattr(scheduled_tasks_routes, "_TASK_LIST_READ_BATCH_SIZE", 2)
    created = []
    for index in range(3):
        resp = await auth_client.post(
            "/v1/scheduled-tasks", json=_create_body(name=f"task {index}"), headers=_headers()
        )
        assert resp.status_code == 200, resp.text
        created.append(resp.json()["id"])

    unpaged = await auth_client.get("/v1/scheduled-tasks", headers=_headers())
    assert unpaged.status_code == 200, unpaged.text
    assert sorted(t["id"] for t in unpaged.json()["scheduled_tasks"]) == sorted(created)
    assert unpaged.json()["next_cursor"] is None
    paged, cursor = [], None
    while True:
        params: dict[str, object] = {"limit": 2}
        if cursor is not None:
            params["after"] = cursor
        page = await auth_client.get("/v1/scheduled-tasks", params=params, headers=_headers())
        assert page.status_code == 200, page.text
        assert len(page.json()["scheduled_tasks"]) <= 2
        paged += [t["id"] for t in page.json()["scheduled_tasks"]]
        cursor = page.json()["next_cursor"]
        if cursor is None:
            break
    assert paged == [t["id"] for t in unpaged.json()["scheduled_tasks"]]
    for params in ({"after": "not-a-cursor"}, {"limit": 0}, {"limit": 201}):
        refused = await auth_client.get("/v1/scheduled-tasks", params=params, headers=_headers())
        assert refused.status_code == 422, params


async def test_slow_task_list_keeps_requests_responsive(auth_client, auth_app, monkeypatch):
    store = auth_app.state.scheduled_task_store
    original = store.list_owner_page
    entered, release = threading.Event(), threading.Event()

    def blocked_list(*args, **kwargs):
        entered.set()
        assert release.wait(budget(5)), "task listing blocked the event loop"
        return original(*args, **kwargs)

    monkeypatch.setattr(store, "list_owner_page", blocked_list)
    pending = asyncio.create_task(auth_client.get("/v1/scheduled-tasks", headers=_headers()))
    try:
        assert await asyncio.to_thread(entered.wait, budget(2))
        # Health must answer while the list is parked; the timeouts only guard a hang.
        response = await asyncio.wait_for(auth_client.get("/health"), timeout=budget(2))
        assert response.status_code == 200, response.text
        assert not pending.done()
    finally:
        release.set()
        result = await pending
    assert result.status_code == 200, result.text


async def test_failed_create_joins_queued_agent_cleanup(auth_client, auth_app, monkeypatch):
    copy_id = uuid.uuid4().hex
    deleted_agents, released_ids = [], []
    queued = asyncio.Event()
    release = threading.Event()
    store = auth_app.state.scheduled_task_store

    def fail_create(**fields):
        raise RuntimeError("save failed")

    def delete_copy(self, agent_id):
        deleted_agents.append(agent_id)

    monkeypatch.setattr(
        scheduled_tasks_routes, "agent_for_user", lambda *args: SimpleNamespace(id=copy_id)
    )
    monkeypatch.setattr(SqlAlchemyAgentStore, "delete", delete_copy)
    monkeypatch.setattr(store, "create", fail_create)
    monkeypatch.setattr(store, "release_scheduled_task_id", released_ids.append)
    with ThreadPoolExecutor(max_workers=1) as executor:
        # Occupy only the cleanup executor; other request/store calls can proceed.
        executor.submit(release.wait, 15)

        async def route_to_thread(func, *args, **kwargs):
            if getattr(func, "__func__", None) is delete_copy:
                deleting = asyncio.get_running_loop().run_in_executor(executor, func, *args)
                queued.set()
                return await deleting
            return await asyncio.to_thread(func, *args, **kwargs)

        route_asyncio = SimpleNamespace(**vars(asyncio))
        route_asyncio.to_thread = route_to_thread
        monkeypatch.setattr(scheduled_tasks_routes, "asyncio", route_asyncio)
        pending = asyncio.create_task(
            auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
        )
        try:
            await asyncio.wait_for(queued.wait(), timeout=5)
            pending.cancel()
            await asyncio.wait([pending], timeout=0.1)
            assert not pending.done()
            assert deleted_agents == released_ids == []
        finally:
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await pending
    assert deleted_agents == [copy_id]
    assert len(released_ids) == 1
    assert store.get(released_ids[0]) is None


@pytest.mark.parametrize("save_fails", [False, True, "add fails"])
async def test_cancelled_create_settles_before_releasing_its_id(
    auth_client, auth_app, monkeypatch, save_fails
):
    store = auth_app.state.scheduled_task_store
    original = store.create
    entered, release = threading.Event(), threading.Event()
    saved_ids, released_ids = [], []
    add_fails = save_fails == "add fails"

    def blocked_create(**fields):
        if add_fails:
            # Park after the commit, so the cancellation lands on finalization.
            saved = original(**fields)
            saved_ids.append(saved.id)
            entered.set()
            assert release.wait(5), "the create never resumed after its commit"
            return saved
        entered.set()
        assert release.wait(5)
        if save_fails:
            raise RuntimeError("save failed")
        saved = original(**fields)
        saved_ids.append(saved.id)
        return saved

    def failing_add(task: Any) -> None:
        raise RuntimeError("scheduler unavailable")

    if add_fails:
        monkeypatch.setattr(auth_app.state.scheduled_task_scheduler, "add", failing_add)
    monkeypatch.setattr(store, "create", blocked_create)
    monkeypatch.setattr(store, "release_scheduled_task_id", released_ids.append)
    pending = asyncio.create_task(
        auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    )
    try:
        # This only guards against a hang: the save runs on a worker after the route's awaits.
        assert await asyncio.to_thread(entered.wait, budget(2))
        pending.cancel()
        await asyncio.wait([pending], timeout=0.1)
        assert not pending.done()
        pending.cancel()
        await asyncio.wait([pending], timeout=0.1)
        assert not pending.done()
        assert released_ids == []
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await pending
    if save_fails is True:
        assert saved_ids == []
        assert len(released_ids) == 1
        assert store.get(released_ids[0]) is None
        return
    assert len(saved_ids) == 1
    assert store.get(saved_ids[0]) is not None
    assert released_ids == []
    if add_fails:
        # The registration failed, so the settled task is unarmed; its row and
        # ID survive, and the caller's cancellation outranked the failure.
        assert auth_app.state.scheduled_task_scheduler.next_run_at(saved_ids[0]) is None
        return
    assert auth_app.state.scheduled_task_scheduler.next_run_at(saved_ids[0]) is not None


async def test_create_after_its_save_keeps_a_newer_edited_schedule_armed(
    auth_client, auth_app, monkeypatch
):
    """A create finalizing after its commit cannot overwrite a newer edit.

    The save settles on a worker, so the create's registration can be parked
    after its commit while a schedule edit of the new row runs. The route holds
    the task's registration lock across its save and scheduler sync, and the
    edit holds it across its own, so the edit's newer schedule is the one that
    stays armed instead of being replaced by the create's snapshot (``add``
    drops any existing job for the task first). The default ``auth_app``
    selects the legacy scheduler (no dispatch hooks).
    """
    store = auth_app.state.scheduled_task_store
    original_create, original_get, original_update = store.create, store.get, store.update
    entered, release, edit_arrived = threading.Event(), threading.Event(), threading.Event()
    saved_ids: list[str] = []
    edits_written: list[str] = []

    def create_then_park(**fields):
        # Park the create after its commit, before its worker returns.
        saved = original_create(**fields)
        saved_ids.append(saved.id)
        entered.set()
        assert release.wait(10), "the create's save never resumed after its commit"
        return saved

    def recording_get(scheduled_task_id, **kwargs):
        if saved_ids and scheduled_task_id == saved_ids[0]:
            # The edit has read the task and is on its way to the task's lock.
            edit_arrived.set()
        return original_get(scheduled_task_id, **kwargs)

    def recording_update(scheduled_task_id, **kwargs):
        edits_written.append(scheduled_task_id)
        return original_update(scheduled_task_id, **kwargs)

    monkeypatch.setattr(store, "create", create_then_park)
    monkeypatch.setattr(store, "get", recording_get)
    monkeypatch.setattr(store, "update", recording_update)
    pending = asyncio.create_task(
        auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    )
    try:
        # This only guards against a hang: the save runs on a worker after the route's awaits.
        assert await asyncio.to_thread(entered.wait, budget(2))
        task_id = saved_ids[0]
        # The create has committed and is parked; a schedule edit runs while it
        # stays parked, and can only register once the create has finished.
        pending_edit = asyncio.create_task(
            auth_client.patch(
                f"/v1/scheduled-tasks/{task_id}",
                json={"rrule": "FREQ=DAILY;BYHOUR=23;BYMINUTE=45"},
                headers=_headers(),
            )
        )
        # Wait until the edit has read the task and run its checks: it is now
        # waiting for the task's registration lock, not still starting up.
        assert await asyncio.to_thread(edit_arrived.wait, 2)
        for _ in range(50):
            await asyncio.sleep(0)
        await asyncio.sleep(0.1)
        assert not pending.done()
        assert not pending_edit.done()
        assert edits_written == []
    finally:
        release.set()
    created = await pending
    assert created.status_code == 200, created.text
    assert created.json()["id"] == task_id
    edited = await pending_edit
    assert edited.status_code == 200, edited.text
    # The edited schedule stays armed, instead of the snapshot the create took
    # before its save (weekdays at 09:00, never 23:45).
    scheduler = auth_app.state.scheduled_task_scheduler
    armed_at = datetime.fromisoformat(scheduler.next_run_at(task_id))
    assert (armed_at.hour, armed_at.minute) == (23, 45)


async def test_a_cancelled_create_after_its_commit_still_arms_the_task(
    auth_client, auth_app, monkeypatch
):
    """A caller cancelled after the save's commit still leaves the task armed.

    The save settles on a worker, so a cancellation can land after the row has
    committed but before the route registers it. The route settles the save,
    arms the committed task, and only then re-raises the cancellation, so an
    active task is never left without a scheduled job.
    """
    store = auth_app.state.scheduled_task_store
    original_create = store.create
    entered, release = threading.Event(), threading.Event()
    saved_ids: list[str] = []

    def create_then_park(**fields):
        saved = original_create(**fields)
        saved_ids.append(saved.id)
        entered.set()
        assert release.wait(10), "the create's save never resumed after its commit"
        return saved

    monkeypatch.setattr(store, "create", create_then_park)
    pending = asyncio.create_task(
        auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    )
    try:
        # This only guards against a hang: the save runs on a worker after the route's awaits.
        assert await asyncio.to_thread(entered.wait, budget(2))
        task_id = saved_ids[0]
        # The row is committed; the caller's cancellation lands on the parked
        # create without changing what the route owes the committed task.
        pending.cancel()
        await asyncio.wait([pending], timeout=0.1)
        assert not pending.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert store.get(task_id) is not None
    assert auth_app.state.scheduled_task_scheduler.next_run_at(task_id) is not None


async def _scheduled_task_mcp(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    token: str,
    operation: str,
    arguments: dict[str, Any],
    *,
    use_proxy: bool = False,
    legacy: bool = False,
    sdk_preapproved: bool = False,
    before_accept: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Only the runner tunnel is substituted. The real runner calls the authenticated server."""
    from omnigent.server.routes import sessions
    from omnigent.spec.types import AgentSpec
    from tests.runner.test_mcp_routes import Harness

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=auth_app, client=("192.0.2.10", 12345)),
        base_url="http://test",
        headers={**_headers(), RUNNER_TUNNEL_TOKEN_HEADER: token},
    ) as server:
        runner = Harness(server_client=server)
        runner.spec_cache[source] = AgentSpec(spec_version=1, name="triage")
        async with runner.client() as tunnel:
            get_runner = AsyncMock(return_value=tunnel)
            monkeypatch.setattr(sessions, "_get_runner_client", get_runner)
            if use_proxy:
                from omnigent.runner.proxy_mcp_manager import ProxyMcpManager

                result: dict[str, Any] = {}

                async def check_no_prompt(response: httpx.Response) -> None:
                    if response.request.url.path.endswith("/mcp"):
                        await response.aread()
                        result.update(response.json()["result"])
                        assert "requestState" not in result, response.text

                server.event_hooks["response"].append(check_no_prompt)
                proxy = ProxyMcpManager(
                    source,
                    server,
                    execution_registry=runner.registry,
                    claude_sdk_preapproved=lambda: sdk_preapproved,
                )
                await proxy.call_tool(
                    runner.spec_cache[source], f"sys_scheduled_task_{operation}", arguments
                )
                return result
            headers = {
                **_headers(),
                ORCHESTRATION_SOURCE_HEADER: source,
                RUNNER_TUNNEL_TOKEN_HEADER: token,
            }
            if legacy:
                headers.pop(ORCHESTRATION_SOURCE_HEADER)
            else:
                headers["X-Omnigent-Guarded-Task-Change"] = "1"
            params: dict[str, Any] = {
                "name": f"sys_scheduled_task_{operation}",
                "arguments": arguments,
            }

            async def call(request_id: int) -> dict[str, Any]:
                response = await auth_client.post(
                    f"/v1/sessions/{source}/mcp",
                    headers=headers,
                    json={
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "method": "tools/call",
                        "params": params,
                    },
                )
                assert response.status_code == 200, response.text
                reply = response.json()
                if before_accept and request_id == 2:
                    get_runner.assert_not_awaited()
                    return reply["error"]
                assert "result" in reply, reply
                return reply["result"]

            if legacy:
                # The installed handler reads only arguments. Fail if the new envelope
                # ever reaches it, even if the test runner would understand it.
                async def require_original_request(request: httpx.Request) -> None:
                    execution = json.loads(request.content)["params"]
                    assert execution["arguments"] == arguments
                    assert "guardedTaskChange" not in execution

                tunnel.event_hooks["request"].append(require_original_request)
            if legacy or before_accept:
                review = await call(1)
                if before_accept:
                    assert "Required review" in str(review), review
                    assert "__check_scheduled_task_change" not in str(review), review
                    before_accept()
                else:
                    assert "__check_scheduled_task_change" in str(review), review
                state = review["requestState"]
                params["requestState"] = state
                params["inputResponses"] = {
                    json.loads(state)["elicitation_id"]: {"action": "accept"}
                }
                return await call(2)
            return await call(1)


@pytest.mark.parametrize("case", ["unbound", "strict", "agent"])
async def test_sdk_schedule_review_requires_the_live_trusted_runner(
    auth_client: httpx.AsyncClient, db_uri: str, case: str
) -> None:
    from omnigent.stores.conversation_store import CREATED_BY_SESSION_LABEL_KEY

    source = _owned_session(db_uri, harness_override="claude-sdk")
    token = "scheduled-sdk-token"
    store = SqlAlchemyConversationStore(db_uri)
    store.set_runner_id(source, token_bound_runner_id(token))
    if case == "agent":
        store.set_labels(source, {CREATED_BY_SESSION_LABEL_KEY: "other"})
    response = await auth_client.post(
        f"/v1/sessions/{source}/mcp",
        headers={
            **_headers(),
            ORCHESTRATION_SOURCE_HEADER: source,
            RUNNER_TUNNEL_TOKEN_HEADER: "unbound" if case == "unbound" else token,
            "X-Omnigent-Guarded-Task-Change": "1"
            if case == "strict"
            else "1;claude-sdk-preapproved",
        },
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "sys_scheduled_task_create",
                "claude_sdk_preapproved": True,
                "arguments": _create_body(permission_mode=None),
            },
        },
    )
    assert "requestState" in response.json()["result"], response.text


@pytest.mark.parametrize("auth_app", [True], indirect=True)
@pytest.mark.parametrize(
    "caller_mode,operation,one_time",
    [
        (mode, operation, False)
        for mode in ("auto", "bypassPermissions", "approve-for-me", "sdk")
        for operation in ("create", "update", "partial")
    ]
    + [pytest.param("auto", "create", True, id="one-time-create")],
)
async def test_guarded_project_continuation(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    caller_mode: str,
    one_time: bool,
) -> None:
    """A project manager can schedule a different owned session and edit its effort."""
    from omnigent.native.permission_modes import PERMISSION_LAUNCH_ARGS
    from omnigent.server.routes._sessions.common import (
        _CLAUDE_NATIVE_LAUNCH_PERMISSION_MODE_LABEL_KEY as CLAUDE_LAUNCH_MODE_LABEL,
    )

    project = await _make_project(auth_client, "Triage")
    _turn_factory_on(db_uri, project)
    auth_app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "factory,automations_v2"}
    )
    harness = "codex-native" if caller_mode == "approve-for-me" else "claude-native"
    source = _owned_session(
        db_uri,
        project_id=project,
        harness_override="claude-sdk" if caller_mode == "sdk" else harness,
        terminal_launch_args=None
        if caller_mode == "sdk"
        else PERMISSION_LAUNCH_ARGS[harness][caller_mode],
        # An approval-skipping mode runs only when the owner chose it, which leaves memory.
        labels={CLAUDE_LAUNCH_MODE_LABEL: caller_mode}
        if caller_mode == "bypassPermissions"
        else {},
    )
    token = "scheduled-project-token"
    SqlAlchemyConversationStore(db_uri).set_runner_id(source, token_bound_runner_id(token))
    agent_id = builtin_agent_id(
        CODEX_NATIVE_AGENT_NAME if harness == "codex-native" else CLAUDE_NATIVE_AGENT_NAME
    )
    peer = _owned_session(
        db_uri,
        project_id=project,
        agent_id=agent_id,
        harness_override=harness,
        terminal_launch_args=PERMISSION_LAUNCH_ARGS[harness][
            "approve-for-me" if harness == "codex-native" else "auto"
        ],
    )
    initial = _create_body(
        session_mode="continue",
        session_id=peer,
        agent_id=agent_id,
        permission_mode=None if caller_mode == "approve-for-me" else "auto",
        project_id=None if caller_mode == "bypassPermissions" else project,
    )
    if one_time:
        auth_app.state.one_time_automations_enabled = True
        rule, fire_at = _one_time_rule_in(hours=2)
        initial.update(rrule=rule, first_run_at=fire_at)
    if operation == "create":
        arguments = {**initial, "reasoning_effort": "medium"}
        unbound = await auth_client.post(
            "/v1/scheduled-tasks/guarded", json=arguments, headers=_headers()
        )
        assert unbound.status_code == 403
    else:
        created = await auth_client.post("/v1/scheduled-tasks", json=initial, headers=_headers())
        assert created.status_code == 200, created.text
        arguments = {"scheduled_task_id": created.json()["id"], "reasoning_effort": "medium"}
        if operation == "update":
            arguments.update(prompt=initial["prompt"], permission_mode=initial["permission_mode"])

    from omnigent.server.routes._sessions.common import (
        _CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY,
        _CODEX_NATIVE_APPROVAL_MODE_LABEL_KEY,
    )
    from omnigent.stores.conversation_store import (
        CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY,
        SIDE_CHAT_LABEL_KEY,
        SIDE_CHAT_SOURCE_LABEL_KEY,
    )
    from omnigent.util.session_lifecycle import CLOSED_LABEL_KEY

    projection = {
        _CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY,
        _CODEX_NATIVE_APPROVAL_MODE_LABEL_KEY,
        CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY,
        CLOSED_LABEL_KEY,
        SIDE_CHAT_LABEL_KEY,
        SIDE_CHAT_SOURCE_LABEL_KEY,
    }
    reads: list[str] = []
    eligibility_target_reads: list[str] = []
    get_conversation = SqlAlchemyConversationStore.get_conversation

    def record_read(self, conversation_id, *, label_keys=None):
        if conversation_id == peer and label_keys == SESSION_SCOPE_LABEL_KEYS and not reads:
            with recorded_statements(db_uri) as statements:
                conversation = get_conversation(self, conversation_id, label_keys=label_keys)
            eligibility_target_reads.extend(
                sql for sql in statements if "FROM conversations" in sql
            )
            return conversation
        if label_keys and set(label_keys) == projection:
            reads.append(conversation_id)
        return get_conversation(self, conversation_id, label_keys=label_keys)

    monkeypatch.setattr(SqlAlchemyConversationStore, "get_conversation", record_read)
    reply = await _scheduled_task_mcp(
        auth_app,
        auth_client,
        monkeypatch,
        source,
        token,
        "create" if operation == "create" else "update",
        arguments,
        use_proxy=True,
        sdk_preapproved=caller_mode == "sdk",
    )
    # Scope and Manager eligibility share the target snapshot.
    assert len(eligibility_target_reads) == 1
    # Only eligibility reuses the caller. Updates also recheck both sessions under lock.
    assert reads == [peer] + [source, peer] * (1 if operation == "create" else 2)
    assert "content" in reply and "requestState" not in reply, reply
    result = json.loads(reply["content"][0]["text"])
    assert "error" not in result, result
    if operation != "create":
        assert result["id"] == arguments["scheduled_task_id"]
    saved = (
        await auth_client.get(f"/v1/scheduled-tasks/{result['id']}", headers=_headers())
    ).json()
    assert saved["reasoning_effort"] == "medium"
    for field in ("session_mode", "session_id", "prompt", "permission_mode", "project_id"):
        assert saved[field] == initial[field]


@pytest.mark.parametrize("auth_app", [True], indirect=True)
async def test_a_project_continuation_into_a_pi_ask_session_keeps_its_review(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the server makes Pi ask, so an automatic caller's continuation into Pi still asks."""
    from omnigent.native.native_coding_agents import PI_NATIVE_AGENT_NAME
    from omnigent.native.permission_modes import PERMISSION_LAUNCH_ARGS

    project = await _make_project(auth_client, "Triage")
    _turn_factory_on(db_uri, project)
    auth_app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "factory,automations_v2"}
    )
    source = _owned_session(
        db_uri,
        project_id=project,
        harness_override="claude-native",
        terminal_launch_args=PERMISSION_LAUNCH_ARGS["claude-native"]["auto"],
    )
    token = "scheduled-project-token"
    SqlAlchemyConversationStore(db_uri).set_runner_id(source, token_bound_runner_id(token))
    agent_id = builtin_agent_id(PI_NATIVE_AGENT_NAME)
    peer = _owned_session(
        db_uri,
        project_id=project,
        agent_id=agent_id,
        harness_override="pi-native",
        terminal_launch_args=PERMISSION_LAUNCH_ARGS["pi-native"]["ask"],
    )
    arguments = {
        **_create_body(
            session_mode="continue",
            session_id=peer,
            agent_id=agent_id,
            permission_mode=None,
            project_id=project,
        ),
        "reasoning_effort": "medium",
    }
    review = await _scheduled_task_mcp(
        auth_app, auth_client, monkeypatch, source, token, "create", arguments
    )
    assert "requestState" in review, review
    assert "__check_scheduled_task_change" in str(review), review
    listed = await auth_client.get("/v1/scheduled-tasks", headers=_headers())
    assert listed.json()["scheduled_tasks"] == []


def _write_before_task_lock(monkeypatch: pytest.MonkeyPatch, write: Callable[[], object]) -> None:
    """Let another transaction commit after validation and before the guarded write."""
    from omnigent.server.routes import scheduled_tasks

    check = scheduled_tasks.require_agent_keeps_shared_target

    async def check_then_write(*args, **kwargs):
        await check(*args, **kwargs)
        await asyncio.to_thread(write)

    monkeypatch.setattr(scheduled_tasks, "require_agent_keeps_shared_target", check_then_write)


@pytest.mark.parametrize("auth_app", [True], indirect=True)
@pytest.mark.parametrize(
    "case",
    [
        "project",
        "editor",
        "unknown",
        "elevated",
        "scope",
        "race",
        "task_owner",
        "retry",
        "actor",
        "task_project",
    ],
)
async def test_guarded_project_continuation_rechecks_authority(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    from omnigent.server.routes._sessions.common import (
        _CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY,
        _TURN_ACTOR_LABEL,
    )

    project = await _make_project(auth_client, "Inbox")
    source = _owned_session(
        db_uri,
        project_id=project,
        harness_override="claude-native",
        terminal_launch_args=["--permission-mode", "auto"],
    )
    token = "scheduled-peer-token"
    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.set_runner_id(source, token_bound_runner_id(token))
    peer = _owned_session(
        db_uri,
        owner="bob@example.com" if case == "editor" else "alice@example.com",
        project_id=await _make_project(auth_client, "Elsewhere") if case == "project" else project,
        harness_override="claude-native",
        terminal_launch_args=None
        if case == "unknown"
        else ["--permission-mode", "bypassPermissions" if case == "elevated" else "auto"],
    )
    if case == "actor":
        conversations.set_labels(source, {_TURN_ACTOR_LABEL: "bob@example.com"})
    if case == "editor":
        SqlAlchemyPermissionStore(db_uri).grant("alice@example.com", peer, LEVEL_EDIT)
    if case in {"unknown", "elevated"}:
        conversations.set_labels(peer, {_CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY: "auto"})
    operation = "create"
    arguments = _create_body(
        session_mode="continue", session_id=peer, permission_mode=None, reasoning_effort="medium"
    )
    if case in {"scope", "race", "task_owner", "task_project", "retry"}:
        operation = "update"
        owner = "bob@example.com" if case == "task_owner" else "alice@example.com"
        if case == "task_owner":
            _make_user(db_uri, owner)
        created = await auth_client.post(
            "/v1/scheduled-tasks",
            json=_create_body(host_id=None, workspace=None)
            if case == "task_owner"
            else _create_body(
                session_id=peer,
                session_mode="continue",
                project_id=await _make_project(auth_client, "Other")
                if case == "task_project"
                else None,
            ),
            headers=_headers(owner),
        )
        assert created.status_code == 200, created.text
        task_id = created.json()["id"]
        arguments = {
            "scheduled_task_id": task_id,
            "prompt": created.json()["prompt"],
            "permission_mode": None,
            "reasoning_effort": "medium",
        }
        if case == "scope":
            # Editor authority cannot change a recurring rule even on an owned session.
            _turn_factory_on(db_uri, project)
            auth_app.state.feature_flags = resolve_feature_flags(
                {"OMNIGENT_FEATURES": "factory,automations_v2"}
            )
            conversations.set_labels(source, {_TURN_LEVEL_CAP_LABEL: str(LEVEL_EDIT)})
        if case == "race":
            _write_before_task_lock(
                monkeypatch, lambda: conversations.set_conversation_project(peer, None)
            )
        if case == "retry":
            from omnigent.runtime import get_caps
            from tests.runtime.policies.conftest import make_fixed_function_policy_spec

            admin = make_fixed_function_policy_spec(
                "admin",
                fn_path="tests.runtime.policies.test_scheduled_task_approval_gate._admin_approval",
            )
            monkeypatch.setattr(get_caps(), "default_policies", [admin])
    reply = await _scheduled_task_mcp(
        auth_app,
        auth_client,
        monkeypatch,
        source,
        token,
        operation,
        arguments,
        before_accept=(lambda: conversations.set_conversation_project(peer, None))
        if case == "retry"
        else None,
    )
    if case == "race":
        assert json.loads(reply["content"][0]["text"])["error"] == "server returned 409", reply
    elif case == "retry":
        assert "Retry for review" in reply["message"], reply
    else:
        assert "requestState" in reply and "__check_scheduled_task_change" in str(reply), reply
    if operation == "update":
        assert auth_app.state.scheduled_task_store.get(task_id).reasoning_effort is None


@pytest.mark.parametrize(
    "target",
    [
        "new",
        "caller",
        "other",
        "skip",
        "race",
        "pause",
        "pause_skip",
        "pause_race",
        "pause_legacy",
    ],
)
async def test_guarded_partial_update_checks_the_stored_target(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    target: str,
) -> None:
    """An omitted target is checked under the same lock that commits the PATCH."""
    source = _owned_session(
        db_uri,
        harness_override="claude-native",
        terminal_launch_args=["--permission-mode", "auto"],
    )
    token = "scheduled-update-token"
    SqlAlchemyConversationStore(db_uri).set_runner_id(source, token_bound_runner_id(token))
    other = _owned_session(db_uri)
    initial = _create_body(
        session_mode="new"
        if target in {"new", "skip"} or target.startswith("pause")
        else "continue",
        session_id={"caller": source, "other": other}.get(target),
        permission_mode="bypassPermissions"
        if target in {"skip", "pause_skip", "pause_race"}
        else None,
    )
    created = await auth_client.post("/v1/scheduled-tasks", json=initial, headers=_headers())
    assert created.status_code == 200, created.text
    task_id = created.json()["id"]
    url = f"/v1/scheduled-tasks/{task_id}"
    unbound = await auth_client.patch(
        url + "/guarded", json={"state": "paused"}, headers=_headers()
    )
    assert unbound.status_code == 403
    arguments = {"scheduled_task_id": task_id, "prompt": "Summarize the queue."}
    if target.startswith("pause"):
        # Older clients require both review fields even for a pause. They omit the target.
        arguments.update(
            state="paused", prompt=initial["prompt"], permission_mode=initial["permission_mode"]
        )
    if target in {"race", "pause_race"}:
        # Another writer changes the target or prompt between validation and the row lock.
        writer = SqlAlchemyScheduledTaskStore(db_uri)
        edit = (
            {"session_id": other}
            if target == "race"
            else {"prompt": "Another writer's instructions."}
        )
        _write_before_task_lock(monkeypatch, lambda: writer.update(task_id, **edit))
    reply = await _scheduled_task_mcp(
        auth_app,
        auth_client,
        monkeypatch,
        source,
        token,
        "update",
        arguments,
        legacy=target == "pause_legacy",
    )
    if target in {"other", "skip"}:
        assert "requestState" in reply, reply
        assert "__check_scheduled_task_change" in str(reply)
        result = {}
    else:
        assert "content" in reply, reply
        result = json.loads(reply["content"][0]["text"])
    saved = (await auth_client.get(url, headers=_headers())).json()
    if target in {"new", "caller", "pause", "pause_skip", "pause_legacy"}:
        assert "error" not in result, result
        assert saved["prompt"] == arguments["prompt"]
        assert saved["state"] == arguments.get("state", "active")
    else:
        if target in {"race", "pause_race"}:
            assert result["error"] == "server returned 409", result
        assert saved["prompt"] == (
            "Another writer's instructions." if target == "pause_race" else initial["prompt"]
        )
        assert saved["state"] == "active"
    assert saved["permission_mode"] == initial["permission_mode"]
    assert saved["session_id"] == (other if target == "race" else initial["session_id"])


@pytest.mark.parametrize(
    ("mode", "expected_status"),
    [
        ("bound-token", 200),
        ("legacy-token-only", 200),
        ("allow-listed", 200),
        ("loopback", 200),
        ("wrong-token", 403),
        ("unowned-source", 403),
        ("unbound-source", 403),
        ("missing-source", 403),
        ("empty-source", 403),
        ("missing-token", 403),
        ("loopback-missing-bound-token", 403),
        ("invalid-allow-listed-token", 403),
    ],
)
async def test_agent_mutations_validate_origin_at_http_boundary(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    db_uri: str,
    mode: str,
    expected_status: int,
) -> None:
    token = "scheduled-approval-token"
    conversations = SqlAlchemyConversationStore(db_uri)
    source = conversations.create_conversation()
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.grant("alice@example.com", source.id, 1 if mode == "unowned-source" else 4)
    runner_id = (
        "stable-runner"
        if mode in {"allow-listed", "loopback", "invalid-allow-listed-token"}
        else token_bound_runner_id(token)
    )
    if mode != "unbound-source":
        conversations.set_runner_id(source.id, runner_id)
    headers = {
        **_headers(),
        ORCHESTRATION_SOURCE_HEADER: source.id,
        RUNNER_TUNNEL_TOKEN_HEADER: token,
    }
    if mode == "legacy-token-only":
        headers.pop(ORCHESTRATION_SOURCE_HEADER)
    elif mode == "empty-source":
        headers[ORCHESTRATION_SOURCE_HEADER] = ""
    elif mode == "missing-source":
        headers[ORCHESTRATION_SOURCE_HEADER] = uuid.uuid4().hex
    elif mode == "wrong-token":
        headers[RUNNER_TUNNEL_TOKEN_HEADER] = "different-token"
    elif mode in {"loopback", "missing-token", "loopback-missing-bound-token"}:
        headers.pop(RUNNER_TUNNEL_TOKEN_HEADER)
    if mode in {"allow-listed", "invalid-allow-listed-token"}:
        auth_app.state.runner_tunnel_tokens = frozenset(
            {token if mode == "allow-listed" else "another-token"}
        )
    peer = "127.0.0.1" if mode.startswith("loopback") else "192.0.2.10"
    transport = httpx.ASGITransport(app=auth_app, client=(peer, 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        created = await client.post("/v1/scheduled-tasks", json=_create_body(), headers=headers)
        assert created.status_code == expected_status, created.text
        if expected_status == 403:
            listed = await auth_client.get("/v1/scheduled-tasks", headers=_headers())
            assert listed.json()["scheduled_tasks"] == []
            created = await auth_client.post(
                "/v1/scheduled-tasks", json=_create_body(), headers=_headers()
            )
            assert created.status_code == 200, created.text
        task_id = created.json()["id"]
        updated = await client.patch(
            f"/v1/scheduled-tasks/{task_id}", json={"state": "paused"}, headers=headers
        )
        assert updated.status_code == expected_status, updated.text
        stored = await auth_client.get(f"/v1/scheduled-tasks/{task_id}", headers=_headers())
        assert stored.json()["state"] == ("paused" if expected_status == 200 else "active")


@pytest.mark.parametrize(
    ("operation", "factory_on", "expected_status"),
    [
        ("create", True, 400),
        ("update", True, 400),
        # Outside a Factory project an agent's skip-mode automation is accepted, as on main.
        ("create", False, 200),
        ("update", False, 200),
    ],
)
def _factory_project_agent(
    auth_app: FastAPI, db_uri: str, project_id: str
) -> tuple[str, dict[str, str]]:
    """A session in *project_id* that an agent may continue, with its agent headers."""
    source = _owned_session(
        db_uri, project_id=project_id, terminal_launch_args=["--permission-mode", "default"]
    )
    token = "scheduled-agent-skip-token"
    SqlAlchemyConversationStore(db_uri).set_runner_id(source, token_bound_runner_id(token))
    from tests.server.routes.test_factory_identity_sessions import HEADERS

    return source, {
        **HEADERS,
        ORCHESTRATION_SOURCE_HEADER: source,
        RUNNER_TUNNEL_TOKEN_HEADER: token,
    }


def _continuing_one_time_automation(session_id: str) -> dict[str, object]:
    """A one-time automation that continues *session_id* with the session's own agent."""
    rule, _ = _one_time_rule_in(hours=2)
    return {
        "name": "Check CI",
        "prompt": "Check CI",
        "rrule": rule,
        "timezone": "UTC",
        "agent_id": builtin_agent_id(CLAUDE_NATIVE_AGENT_NAME),
        "session_mode": "continue",
        "session_id": session_id,
        "kind": "reminder",
    }


@pytest.mark.parametrize(
    ("inherited", "operation", "factory_on", "expected_status"),
    [
        (False, "create", True, 400),
        (False, "update", True, 400),
        (False, "create", False, 200),
        (False, "update", False, 200),
        (True, "create", True, 200),
        (True, "update", True, 400),
        (True, "create", False, 200),
        (True, "update", False, 200),
        (False, "unresolved_lineage_create", True, 400),
        (False, "unresolved_lineage_update", True, 400),
        (False, "child_create", True, 400),
        (False, "child_update", True, 400),
        (False, "owner_flag_off_create", True, 400),
        (False, "owner_flag_off_update", True, 400),
        (False, "no_lead_create", True, 400),
        (False, "child_no_lead_create", True, 400),
        (False, "missing_project_create", True, 400),
    ],
)
async def test_agent_made_automation_skip_mode_follows_its_projects_factory(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    db_uri: str,
    operation: str,
    factory_on: bool,
    expected_status: int,
    inherited: bool,
    tmp_path: Path,
) -> None:
    """An agent's automation can't select a skip mode only in a Factory project."""
    from tests.server.routes.test_factory_identity_sessions import HEADERS, _project_with_identity

    auth_app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "automations_v2,factory"}
    )
    auth_app.state.one_time_automations_enabled = True
    project_id, _ = await _project_with_identity(auth_client, db_uri, factory_on=factory_on)
    factory = auth_app.state.factory
    assert factory.project_active(factory.project(project_id)) is factory_on
    source, agent_headers = _factory_project_agent(auth_app, db_uri, project_id)
    automation = _continuing_one_time_automation(source)
    conversations = SqlAlchemyConversationStore(db_uri)
    if operation.startswith("child_"):
        source = _owned_session(
            db_uri,
            parent_conversation_id=source,
            terminal_launch_args=["--permission-mode", "default"],
        )
        conversations.set_runner_id(
            source, token_bound_runner_id(agent_headers[RUNNER_TUNNEL_TOKEN_HEADER])
        )
        agent_headers[ORCHESTRATION_SOURCE_HEADER] = source
        assert conversations.get_conversation(source).project_id is None
    if operation.startswith("unresolved_lineage_"):
        from omnigent.stores.conversation_store import SIDE_CHAT_SOURCE_LABEL_KEY

        conversations.set_conversation_project(source, None)
        conversations.set_labels(source, {SIDE_CHAT_SOURCE_LABEL_KEY: uuid.uuid4().hex})
    if operation.startswith("owner_flag_off_"):
        from omnigent.server.feature_flags import Feature, FeatureFlags

        # Per-user flags come from the deployment's provider; this one turns Factory off
        # for the project owner only.
        class OwnerFlags(FeatureFlags):
            def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
                if feature == Feature.FACTORY:
                    return user_id != "alice@example.com"
                return super().enabled_for(feature, user_id)

        auth_app.state.feature_flags = OwnerFlags(auth_app.state.feature_flags.enabled_features)
        assert factory.may_be_enabled()
        assert not factory.enabled_for("alice@example.com")
    if operation.endswith("no_lead_create"):
        factory.identities.delete_project_identities(project_id)
        assert not factory.settings.lead_exists(project_id)
    if operation.startswith("owner_flag_off_") or operation.endswith("no_lead_create"):
        assert not factory.project_active(factory.project(project_id, refresh_gate=False))
    if operation == "missing_project_create":
        # Sessions keep their filing when the project row goes.
        assert SqlAlchemyProjectStore(db_uri).delete(project_id, user_id="alice@example.com")
        assert factory.project(project_id, refresh_gate=False) is None
        assert conversations.get_conversation(source).project_id == project_id
    if inherited:
        SqlAlchemyConversationStore(db_uri).set_labels(
            source, {"omnigent.claude_native.permission_mode": "bypassPermissions"}
        )
        if operation == "update":
            from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
            from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY

            SqlAlchemyConversationStore(db_uri).set_labels(
                source, {PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID}
            )
    mode = None if inherited else "bypassPermissions"
    agents = SqlAlchemyAgentStore(db_uri)
    if operation == "create" and not inherited and factory_on:
        from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
        from omnigent.server.bundles import bundle_location
        from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
        from tests._helpers.session import bundle_files

        SqlAlchemyConversationStore(db_uri).set_labels(
            source, {PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID}
        )
        assert factory.identities.set_active_session(project_id, LEAD_IDENTITY_UUID, source)
        bundle = bundle_files(
            {
                "config.yaml": b"spec_version: 1\nname: scheduler\nexecutor:\n"
                b"  type: omnigent\n  config:\n    harness: claude-native\n"
            }
        )
        agent_id = uuid.uuid4().hex
        location = bundle_location(agent_id, bundle)
        LocalArtifactStore(str(tmp_path / "artifacts")).put(location, bundle)
        agents.create_user_agent(agent_id, "scheduler", location, owner="other@example.com")
        _owned_session(db_uri, agent_id=agent_id)
        automation = _create_body(agent_id=agent_id, project_id=project_id)
    before_agents = {agent.id for agent in agents.list_user_agents("alice@example.com").data}
    tasks = auth_app.state.scheduled_task_store
    updating = operation.endswith("update")
    transport = httpx.ASGITransport(app=auth_app, client=("192.0.2.10", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as agent:
        if not updating:
            response = await agent.post(
                "/v1/scheduled-tasks",
                json={**automation, "permission_mode": mode},
                headers=agent_headers,
            )
        else:
            created = await auth_client.post(
                "/v1/scheduled-tasks", json=automation, headers=HEADERS
            )
            assert created.status_code == 200, created.text
            before = tasks.get(created.json()["id"])
            response = await agent.patch(
                f"/v1/scheduled-tasks/{created.json()['id']}",
                json={"permission_mode": mode},
                headers=agent_headers,
            )
    assert response.status_code == expected_status, response.text
    if expected_status == 400:
        assert "An agent can't set an automation to a mode that skips approval" in response.text
        assert {
            agent.id for agent in agents.list_user_agents("alice@example.com").data
        } == before_agents
        if updating:
            assert tasks.get(created.json()["id"]) == before
        else:
            assert tasks.list(owner_user_id="alice@example.com") == []
    else:
        saved = tasks.get(response.json()["id"])
        assert saved is not None and saved.permission_mode == mode


async def test_a_skip_mode_from_a_deleted_project_is_refused_without_reading_it_again(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    """A project the request already found missing is refused without reading it again."""
    import re

    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    from tests.server.routes.test_factory_identity_sessions import _project_with_identity

    auth_app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "automations_v2,factory"}
    )
    auth_app.state.one_time_automations_enabled = True
    project_id, _ = await _project_with_identity(auth_client, db_uri, factory_on=True)
    source, agent_headers = _factory_project_agent(auth_app, db_uri, project_id)
    assert SqlAlchemyProjectStore(db_uri).delete(project_id, user_id="alice@example.com")
    project_key = bytes.fromhex(project_id)
    project_reads: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, parameters: Any, *_: Any) -> None:
        # Ids bind as raw bytes (a memoryview on SQLite). psycopg passes named parameters.
        values = parameters.values() if isinstance(parameters, Mapping) else parameters
        named = any(isinstance(p, (bytes, memoryview)) and bytes(p) == project_key for p in values)
        if re.search(r"\bFROM projects\b", statement) and named:
            project_reads.append(statement)

    transport = httpx.ASGITransport(app=auth_app, client=("192.0.2.10", 12345))
    event.listen(Engine, "before_cursor_execute", record)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as agent:
            response = await agent.post(
                "/v1/scheduled-tasks",
                json={
                    **_continuing_one_time_automation(source),
                    "permission_mode": "bypassPermissions",
                },
                headers=agent_headers,
            )
    finally:
        event.remove(Engine, "before_cursor_execute", record)
    assert response.status_code == 400, response.text
    assert "An agent can't set an automation to a mode that skips approval" in response.text
    assert auth_app.state.scheduled_task_store.list(owner_user_id="alice@example.com") == []
    # The agent scope reads it twice before the route; the skip check adds none.
    assert len(project_reads) == 2, project_reads


async def test_a_project_turning_factory_on_mid_update_refuses_the_skip_mode(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The check under the task's lock reads the project again, so a Factory config the owner
    turned on after the first check refuses the skip mode."""
    from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
    from tests.server.routes.test_factory_identity_sessions import HEADERS, _project_with_identity

    auth_app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "automations_v2,factory"}
    )
    auth_app.state.one_time_automations_enabled = True
    project_id, _ = await _project_with_identity(auth_client, db_uri, factory_on=False)
    source, agent_headers = _factory_project_agent(auth_app, db_uri, project_id)
    tasks = auth_app.state.scheduled_task_store
    created = await auth_client.post(
        "/v1/scheduled-tasks", json=_continuing_one_time_automation(source), headers=HEADERS
    )
    assert created.status_code == 200, created.text
    task_id = created.json()["id"]
    before = tasks.get(task_id)

    # Runs after the first mode check and before the task's lock.
    real_guard = scheduled_tasks_routes.agent_shared_target_guard
    turned_on: list[bool] = []

    def turn_factory_on_first(*args: Any, **kwargs: Any) -> Any:
        if not turned_on:
            turned_on.append(True)
            SqlAlchemyFactorySettingsStore(db_uri).update(
                project_id, actor_user_id="alice@example.com", changes={"enabled": True}
            )
        return real_guard(*args, **kwargs)

    monkeypatch.setattr(scheduled_tasks_routes, "agent_shared_target_guard", turn_factory_on_first)
    transport = httpx.ASGITransport(app=auth_app, client=("192.0.2.10", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as agent:
        response = await agent.patch(
            f"/v1/scheduled-tasks/{task_id}",
            json={"permission_mode": "bypassPermissions"},
            headers=agent_headers,
        )
    assert turned_on == [True]
    assert response.status_code == 400, response.text
    assert "An agent can't set an automation to a mode that skips approval" in response.text
    assert tasks.get(task_id) == before


@pytest.mark.parametrize("auth_app", ["policies"], indirect=True)
@pytest.mark.parametrize(
    "caller,resend_mode,collections,expected_status",
    [
        ("lead", False, "none", 400),
        ("role", True, "none", 400),
        ("non_role", True, "none", 200),
        ("person", True, "none", 200),
        ("flag_off", True, "none", 200),
        ("project_off", True, "none", 200),
        ("unresolved", True, "none", 200),
        *[
            ("role", True, value, 400)
            for value in ("empty", "nonempty", "changed_services", "changed_policies")
        ],
        ("lead", False, "missing_source", 400),
        ("lead", False, "peer_continue", 400),
        ("role", False, "codex_default", 400),
        ("lead", False, "unavailable_bundle", 200),
        ("lead", True, "unavailable_bundle", 400),
        ("flag_off", True, "unavailable_bundle", 400),
    ],
)
async def test_agent_updates_a_persons_stored_skip_mode_with_role_scoped_refusal(
    auth_app, auth_client, db_uri, caller, resend_mode, collections, expected_status
):
    from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
    from omnigent.policies.types import EvaluationContext
    from omnigent.runtime.policies.builder import build_policy_engine
    from omnigent.spec.types import Phase, PolicyAction
    from omnigent.stores.conversation_store import (
        PROJECT_IDENTITY_LABEL_KEY,
        SIDE_CHAT_SOURCE_LABEL_KEY,
    )
    from tests.server.routes.test_factory_identity_sessions import HEADERS, _project_with_identity

    auth_app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "automations_v2,factory,automation_policies"}
    )
    auth_app.state.one_time_automations_enabled = True
    project, _ = await _project_with_identity(
        auth_client, db_uri, factory_on=caller != "project_off"
    )
    source, agent_headers = _factory_project_agent(auth_app, db_uri, project)
    conversations = SqlAlchemyConversationStore(db_uri)
    factory, tasks = auth_app.state.factory, auth_app.state.scheduled_task_store
    if caller != "non_role":
        role = (
            factory.identities.create_identity(
                project,
                actor_user_id="alice@example.com",
                name="Worker",
                agent_id=conversations.get_conversation(source).agent_id,
            ).id
            if caller == "role"
            else LEAD_IDENTITY_UUID
        )
        conversations.set_labels(source, {PROJECT_IDENTITY_LABEL_KEY: role})
        if caller != "project_off":
            assert factory.identities.set_active_session(project, role, source)
    nonempty = collections in {"nonempty", "changed_services", "changed_policies"}
    services, policies = (["github"], [_ASK_POLICY]) if nonempty else ([], [])
    if collections != "none":
        from omnigent.server.session_mcp_selection import mcp_selection_for

        _mcp_registry(auth_app)
        conversations.set_labels(source, mcp_selection_for(None).session_labels(services))
    target = (
        _owned_session(
            db_uri, project_id=project, terminal_launch_args=["--permission-mode", "default"]
        )
        if collections == "peer_continue"
        else source
    )
    mode = (
        "default"
        if collections in {"codex_default", "unavailable_bundle"}
        else "bypassPermissions"
    )
    if collections in {"codex_default", "unavailable_bundle"}:
        conversations.update_conversation(
            source,
            harness_override="codex-native" if collections == "codex_default" else "claude-native",
            terminal_launch_args=[]
            if collections == "codex_default"
            else ["--permission-mode", "default"],
        )
    body = {
        **_continuing_one_time_automation(target),
        "permission_mode": mode,
        "mcp_services": services,
        "policies": policies,
    }
    if collections == "unavailable_bundle":
        body.update(rrule="FREQ=HOURLY", kind="automation")
    if collections == "missing_source":
        copied = _owned_session(
            db_uri, project_id=project, terminal_launch_args=["--permission-mode", "default"]
        )
        conversations.append(copied, [_message("assistant", "finished", "Ready")])
        body.update(
            session_mode="new",
            session_id=None,
            source_session_id=copied,
            kind="automation",
            project_id=project,
        )
    created = await auth_client.post("/v1/scheduled-tasks", json=body, headers=HEADERS)
    assert created.status_code == 200, created.text
    task_id = created.json()["id"]
    url = f"/v1/scheduled-tasks/{task_id}"
    if collections != "unavailable_bundle" or not resend_mode:
        paused = await auth_client.patch(url, json={"state": "paused"}, headers=HEADERS)
        assert paused.status_code == 200, paused.text
    else:
        assert tasks.get(task_id).state == "active"
    if collections == "unavailable_bundle":
        agent = auth_app.state.agent_store.get(conversations.get_conversation(source).agent_id)
        factory.agent_cache.evict(agent.id)
        factory.artifact_store.delete(agent.bundle_location)
        assert not factory.artifact_store.exists(agent.bundle_location)
    if caller == "unresolved":
        conversations.set_conversation_project(source, None)
        conversations.set_labels(source, {SIDE_CHAT_SOURCE_LABEL_KEY: uuid.uuid4().hex})
    if caller == "flag_off":
        auth_app.state.feature_flags = resolve_feature_flags(
            {"OMNIGENT_FEATURES": "automations_v2,automation_policies"}
        )
    engine = None
    if collections not in {"none", "unavailable_bundle"}:
        agent = factory.agent_store.get(conversations.get_conversation(source).agent_id)
        spec = factory.agent_cache.load_spec(
            agent.id, agent.bundle_location, expand_env=agent.operator_authored
        )
        engine = build_policy_engine(
            spec=spec,
            conversation_id=source,
            conversation_store=conversations,
            automation_factory=factory,
            automation_owner="alice@example.com",
        )
    edit = {"state": "active", "prompt": "Check the latest CI results"}
    if resend_mode:
        edit["permission_mode"] = mode
    pause = {"state": "paused"}
    if resend_mode:
        pause.update(prompt=tasks.get(task_id).prompt, permission_mode=mode)
    if collections not in {"none", "unavailable_bundle"}:
        pause.update(mcp_services=services, policies=policies)
    steps = [("edit", edit, expected_status, "DENY")]
    if collections == "codex_default":
        steps.extend(
            ("edit", change, 400, "DENY")
            for change in ({"state": "active"}, {"prompt": "Review the queue"})
        )
    if collections.startswith("changed"):
        changed = {
            **pause,
            "mcp_services" if collections == "changed_services" else "policies": [],
        }
        steps.append(("edit", changed, 403 if collections == "changed_services" else 400, "DENY"))
    pause_status = 400 if caller == "flag_off" and collections == "unavailable_bundle" else 200
    steps.append(("pause", pause, pause_status, "ALLOW"))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=auth_app, client=("192.0.2.10", 12345)),
        base_url="http://test",
    ) as client:
        for phase, change, status, verdict in steps:
            if phase == "pause" and collections == "missing_source":
                tasks.update(task_id, state="active")
                copied_id = tasks.get(task_id).source_session_id
                assert copied_id is not None
                await conversations.delete_conversation(copied_id)
                assert conversations.get_conversation(copied_id) is None
                assert tasks.get(task_id).state == "active"
            if phase == "pause" and resend_mode:
                change.update(prompt=tasks.get(task_id).prompt, permission_mode=mode)
            before = tasks.get(task_id)
            if engine is not None:
                result = await engine.evaluate(
                    EvaluationContext(
                        phase=Phase.TOOL_CALL,
                        tool_name="sys_scheduled_task_update",
                        content={
                            "name": "sys_scheduled_task_update",
                            "arguments": {"scheduled_task_id": task_id, **change},
                        },
                    )
                )
                assert result.action == PolicyAction[verdict], result.reason
            response = await client.patch(
                url, json=change, headers=HEADERS if caller == "person" else agent_headers
            )
            assert response.status_code == status, response.text
            saved = tasks.get(task_id)
            if status != 200:
                assert saved == before
                if change is edit:
                    reason = (
                        "Cannot resolve the agent's harness"
                        if collections == "unavailable_bundle"
                        else "skips approval"
                    )
                    assert reason in response.text
            else:
                assert saved.state == change["state"]
                assert saved.permission_mode == mode
                if phase == "edit":
                    assert saved.prompt == edit["prompt"]
        if collections == "codex_default":
            result = await engine.evaluate(
                EvaluationContext(
                    phase=Phase.TOOL_CALL,
                    tool_name="sys_scheduled_task_delete",
                    content={
                        "name": "sys_scheduled_task_delete",
                        "arguments": {"scheduled_task_id": task_id},
                    },
                )
            )
            assert result.action == PolicyAction.ALLOW, result.reason
            deleted = await client.delete(url, headers=agent_headers)
            assert deleted.status_code == 200, deleted.text
            assert tasks.get(task_id) is None


@pytest.mark.parametrize("operation", ["create", "update"])
async def test_project_owner_flag_keeps_the_collaborators_unsafe_mode_refusal(
    auth_app, auth_client, db_uri, operation
):
    from omnigent.server.feature_flags import Feature, FeatureFlags

    owner, caller = "alice@example.com", "bob@example.com"
    project = await _make_project(auth_client, "Shared project")
    _turn_factory_on(db_uri, project)
    _make_user(db_uri, caller)
    SqlAlchemyPermissionStore(db_uri).grant(caller, project, LEVEL_EDIT)
    host_id = uuid.uuid4().hex
    _register_host(auth_app, host_id, caller)
    source = _owned_session(
        db_uri,
        owner=caller,
        project_id=project,
        host_id=host_id,
        terminal_launch_args=["--permission-mode", "default"],
    )
    token = "collaborator-runner-token"
    SqlAlchemyConversationStore(db_uri).set_runner_id(source, token_bound_runner_id(token))
    auth_app.state.one_time_automations_enabled = True
    automation = _continuing_one_time_automation(source)
    caller_headers = {"X-Forwarded-Email": caller}
    if operation == "update":
        created = await auth_client.post(
            "/v1/scheduled-tasks", json=automation, headers=caller_headers
        )
        assert created.status_code == 200, created.text

    class OwnerFlags(FeatureFlags):
        def enabled_for(self, feature, user_id):
            if feature == Feature.FACTORY:
                return user_id == owner
            return super().enabled_for(feature, user_id)

    flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory,automations_v2"})
    auth_app.state.feature_flags = OwnerFlags(flags.enabled_features)
    assert auth_app.state.factory.enabled_for(owner)
    assert not auth_app.state.factory.enabled_for(caller)
    headers = {
        **caller_headers,
        ORCHESTRATION_SOURCE_HEADER: source,
        RUNNER_TUNNEL_TOKEN_HEADER: token,
    }
    transport = httpx.ASGITransport(app=auth_app, client=("192.0.2.10", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as agent:
        if operation == "create":
            response = await agent.post(
                "/v1/scheduled-tasks",
                headers=headers,
                json={**automation, "permission_mode": "bypassPermissions"},
            )
        else:
            response = await agent.patch(
                f"/v1/scheduled-tasks/{created.json()['id']}",
                headers=headers,
                json={"permission_mode": "bypassPermissions"},
            )
    assert response.status_code == 400, response.text
    assert "skips approval" in response.text


@pytest.mark.parametrize(
    "boundary,change",
    [("policy", "retarget"), ("route", "retarget"), ("route", "edit"), ("route", "unfiled_lead")],
)
async def test_role_cannot_retarget_a_peer_automation_without_approval(
    auth_app, auth_client, db_uri, boundary, change, request
):
    from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
    from omnigent.policies.types import EvaluationContext
    from omnigent.runner import create_runner_app
    from omnigent.runtime import get_runner_client, set_runner_client
    from omnigent.runtime.policies.builder import build_policy_engine
    from omnigent.spec.types import Phase, PolicyAction
    from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY

    project = await _make_project(auth_client, "Automation project")
    _turn_factory_on(db_uri, project)
    auth_app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "factory,automations_v2"}
    )
    auth_app.state.one_time_automations_enabled = True
    source, headers = _factory_project_agent(auth_app, db_uri, project)
    conversations = SqlAlchemyConversationStore(db_uri)
    source_conv = conversations.get_conversation(source)
    factory = auth_app.state.factory
    role = (
        LEAD_IDENTITY_UUID
        if change == "unfiled_lead"
        else factory.identities.create_identity(
            project,
            actor_user_id="alice@example.com",
            name="Worker",
            agent_id=source_conv.agent_id,
        ).id
    )
    conversations.set_labels(source, {PROJECT_IDENTITY_LABEL_KEY: role})
    assert factory.identities.set_active_session(project, role, source)
    peer = _owned_session(
        db_uri,
        project_id=None if change == "unfiled_lead" else project,
        side_chat_parent_id=source if change == "unfiled_lead" else None,
        terminal_launch_args=["--permission-mode", "default"],
    )
    created = await auth_client.post(
        "/v1/scheduled-tasks",
        headers=_headers(),
        json={
            **_continuing_one_time_automation(peer),
            "project_id": None if change == "unfiled_lead" else project,
            "permission_mode": "default",
        },
    )
    assert created.status_code == 200, created.text
    task_id = created.json()["id"]
    proposed = {
        "scheduled_task_id": task_id,
        "permission_mode": "default",
        "prompt": "Review the queue.",
    }
    if change == "retarget":
        proposed.update(
            session_id=source,
            session_mode="continue",
            agent_id=source_conv.agent_id,
            project_id=project,
        )

    async def resolve_spec(agent_id, _session_id):
        agent = factory.agent_store.get(agent_id)
        return factory.agent_cache.load_spec(
            agent.id, agent.bundle_location, expand_env=agent.operator_authored
        )

    tasks = SqlAlchemyScheduledTaskStore(db_uri)
    before = tasks.get(task_id)
    if boundary == "policy":
        engine = build_policy_engine(
            spec=await resolve_spec(source_conv.agent_id, source),
            conversation_id=source,
            conversation_store=conversations,
            automation_factory=factory,
            automation_owner="alice@example.com",
        )
        verdict = await engine.evaluate(
            EvaluationContext(
                phase=Phase.TOOL_CALL,
                tool_name="sys_scheduled_task_update",
                content={"name": "sys_scheduled_task_update", "arguments": proposed},
            )
        )
        assert verdict.action == PolicyAction.ASK, verdict.reason
        assert tasks.get(task_id) == before
        return

    mutations = []
    target_reads = []
    in_mutation = False
    locked = False

    async def start_mutation(request):
        nonlocal in_mutation, locked
        if request.method == "PATCH" and request.url.path == f"/v1/scheduled-tasks/{task_id}":
            in_mutation, locked = True, False

    def record_target_read(_conn, _cursor, statement, _parameters, context, *_args):
        nonlocal locked
        from omnigent.db.query_context import current_query_name

        if not in_mutation:
            return
        if (
            current_query_name() == "omnigent.scheduled_task_store.update_task"
            and "FROM scheduled_tasks" in statement
        ):
            locked = True
        if "FROM conversation_labels" in statement and any(
            params.get("conversation_id") == peer for params in context.compiled_parameters
        ):
            target_reads.append(locked)

    async def record_mutation(response):
        nonlocal in_mutation
        if (
            response.request.method == "PATCH"
            and response.request.url.path == f"/v1/scheduled-tasks/{task_id}"
        ):
            mutations.append(response.status_code)
            in_mutation = False

    from sqlalchemy import event

    from omnigent.db.utils import get_or_create_engine

    database = get_or_create_engine(db_uri)
    if change == "unfiled_lead":
        event.listen(database, "before_cursor_execute", record_target_read)
        request.addfinalizer(
            lambda: event.remove(database, "before_cursor_execute", record_target_read)
        )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=auth_app),
        base_url="http://test",
        headers=headers,
        event_hooks={"request": [start_mutation], "response": [record_mutation]},
    ) as server_client:
        runner = create_runner_app(server_client=server_client, spec_resolver=resolve_spec)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=runner), base_url="http://runner"
        ) as runner_client:
            previous = get_runner_client()
            set_runner_client(runner_client)
            try:
                params = {"name": "sys_scheduled_task_update", "arguments": proposed}
                url = f"/v1/sessions/{source}/mcp"
                unapproved = await auth_client.post(
                    url,
                    headers=headers,
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params},
                )
                assert unapproved.status_code == 200, unapproved.text
                review = unapproved.json()["result"]
                assert review["resultType"] == "input_required", unapproved.text
                assert mutations == []
                assert tasks.get(task_id) == before
                approved = await auth_client.post(
                    url,
                    headers=headers,
                    json={
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {
                            **params,
                            "requestState": review["requestState"],
                            "inputResponses": {
                                key: {"action": "accept"} for key in review["inputRequests"]
                            },
                        },
                    },
                )
                assert approved.status_code == 200, approved.text
                assert mutations == [200], approved.text
                output = json.loads(approved.json()["result"]["content"][0]["text"])
                assert output["id"] == task_id, output
            finally:
                set_runner_client(previous)
    saved = tasks.get(task_id)
    assert saved.prompt == proposed["prompt"]
    assert saved.session_id == (source if change == "retarget" else peer)
    if change == "unfiled_lead":
        assert saved.project_id is None
        # Scope and mode compatibility share a row, with a fresh row under the lock.
        counts = target_reads.count(False), target_reads.count(True)
        assert counts == (1, 1), counts


async def test_an_agent_resending_a_mode_a_person_cleared_conflicts_and_saves_nothing(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mode cleared after the agent read the task is not written back by its resend."""
    from omnigent.server.routes import scheduled_tasks as scheduled_tasks_routes
    from tests.server.routes.test_factory_identity_sessions import HEADERS

    auth_app.state.one_time_automations_enabled = True
    source = _owned_session(db_uri)
    token = "scheduled-agent-skip-token"
    SqlAlchemyConversationStore(db_uri).set_runner_id(source, token_bound_runner_id(token))
    agent_headers = {
        **HEADERS,
        ORCHESTRATION_SOURCE_HEADER: source,
        RUNNER_TUNNEL_TOKEN_HEADER: token,
    }
    created = await auth_client.post(
        "/v1/scheduled-tasks",
        json={**_continuing_one_time_automation(source), "permission_mode": "bypassPermissions"},
        headers=HEADERS,
    )
    assert created.status_code == 200, created.text
    task_id = created.json()["id"]
    store = SqlAlchemyScheduledTaskStore(db_uri)

    # The person clears the mode after the agent's request has read the task, before it writes.
    real_permission_check = scheduled_tasks_routes.validate_scheduled_permission_support
    cleared: list[bool] = []

    async def clear_after_the_agent_reads(**kwargs: Any) -> str | None:
        harness = await real_permission_check(**kwargs)
        if not cleared:
            cleared.append(True)
            store.update(task_id, permission_mode=None)
        return harness

    monkeypatch.setattr(
        scheduled_tasks_routes,
        "validate_scheduled_permission_support",
        clear_after_the_agent_reads,
    )
    transport = httpx.ASGITransport(app=auth_app, client=("192.0.2.10", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as agent:
        response = await agent.patch(
            f"/v1/scheduled-tasks/{task_id}",
            json={"permission_mode": "bypassPermissions"},
            headers=agent_headers,
        )
    assert cleared == [True]
    assert response.status_code == 409, response.text
    assert "Reload and try again" in response.text
    saved = store.get(task_id)
    assert saved is not None and saved.permission_mode is None


async def test_factory_off_agent_skip_mode_check_makes_no_project_read(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """With Factory off on the deployment, an agent's skip-mode change reads no project."""
    import uuid

    from tests.server.routes.test_factory_identity_sessions import HEADERS

    auth_app.state.one_time_automations_enabled = True
    # A project-backed source, so only the Factory gate can keep the project unread.
    project_id = uuid.uuid4().hex
    SqlAlchemyProjectStore(db_uri).create(project_id, "Board", "alice@example.com")
    source = _owned_session(db_uri, project_id=project_id)
    token = "scheduled-agent-skip-token"
    SqlAlchemyConversationStore(db_uri).set_runner_id(source, token_bound_runner_id(token))
    agent_headers = {
        **HEADERS,
        ORCHESTRATION_SOURCE_HEADER: source,
        RUNNER_TUNNEL_TOKEN_HEADER: token,
    }
    created = await auth_client.post(
        "/v1/scheduled-tasks", json=_continuing_one_time_automation(source), headers=HEADERS
    )
    assert created.status_code == 200, created.text
    transport = httpx.ASGITransport(app=auth_app, client=("192.0.2.10", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as agent:
        with recorded_statements(db_uri) as statements:
            response = await agent.patch(
                f"/v1/scheduled-tasks/{created.json()['id']}",
                json={"permission_mode": "bypassPermissions"},
                headers=agent_headers,
            )
    assert response.status_code == 200, response.text
    assert statements, "the recorder must see the request's statements"
    project_reads = [
        statement
        for statement in statements
        if statement.lstrip().upper().startswith("SELECT") and "FROM projects" in statement
    ]
    assert project_reads == []


async def test_automations_gate_is_checked_per_request(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    mock_llm: ControllableMockClient,
) -> None:
    gate = {"state": "on"}

    def automations() -> bool:
        if gate["state"] == "broken":
            raise RuntimeError("gate unavailable")
        return gate["state"] == "on"

    app = _build_app(db_uri, tmp_path, automations=automations)
    _make_user(db_uri)
    _register_host(app, "4b653f6031f35d168cc0b37caa1306d1", "alice@example.com")

    session_id = _owned_session(db_uri)

    async with _serve(app, mock_llm, tmp_path) as client:

        async def enabled_in_info() -> bool:
            info = (await client.get("/v1/info", headers=_headers())).json()
            assert info["scheduled_task_inbox"] == info["automations_enabled"]
            assert info["scheduled_task_projects"] == info["automations_enabled"]
            # The runner reads the same gate off its bundle download to hide the tools.
            bundle = await client.get(
                f"/v1/sessions/{session_id}/agent/contents", headers=_headers()
            )
            assert bundle.status_code == 200, bundle.text
            expected = "1" if info["automations_enabled"] else "0"
            assert bundle.headers[AUTOMATIONS_HEADER] == expected
            return info["automations_enabled"]

        created = await client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
        assert created.status_code == 200, created.text
        task_url = f"/v1/scheduled-tasks/{created.json()['id']}"
        assert await enabled_in_info() is True

        # A failing gate is off too, so a broken deployment flag hides automations.
        for state in ("off", "broken"):
            gate["state"] = state
            for method, url in (
                ("GET", "/v1/scheduled-tasks"),
                ("GET", "/v1/scheduled-tasks/inbox"),
                ("POST", "/v1/scheduled-tasks"),
                ("GET", task_url),
                ("PATCH", task_url),
                ("POST", f"{task_url}/run"),
                ("GET", f"{task_url}/runs"),
                ("DELETE", task_url),
            ):
                body = _create_body() if method == "POST" else {} if method == "PATCH" else None
                response = await client.request(method, url, json=body, headers=_headers())
                assert response.status_code == 404, (state, method, url, response.text)
            assert await enabled_in_info() is False

        gate["state"] = "on"
        got = await client.get(task_url, headers=_headers())
        assert got.status_code == 200, got.text
        assert await enabled_in_info() is True


@pytest.mark.parametrize("persistent", [False, True])
@pytest.mark.parametrize("automations", [True, lambda: True], ids=["static", "callable"])
async def test_automations_feature_disables_access_and_scheduling(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    mock_llm: ControllableMockClient,
    persistent: bool,
    automations: bool | Callable[[], bool],
) -> None:
    app = _build_app(
        db_uri,
        tmp_path,
        persistent=persistent,
        automations=automations,
        automations_feature=False,
    )
    _make_user(db_uri)
    session_id = _owned_session(db_uri)
    store = app.state.scheduled_task_store
    task = store.create(
        scheduled_task_id=uuid.uuid4().hex, user_id="alice@example.com", **_create_body()
    )
    task_url = f"/v1/scheduled-tasks/{task.id}"

    async with _serve(app, mock_llm, tmp_path) as client:
        assert getattr(app.state, "scheduled_task_scheduler", None) is None
        info = (await client.get("/v1/info", headers=_headers())).json()
        assert info["automations_enabled"] is False
        assert info["scheduled_task_projects"] is False
        assert info["scheduled_task_inbox"] is False
        assert info["scheduled_task_one_time"] is False
        bundle = await client.get(f"/v1/sessions/{session_id}/agent/contents", headers=_headers())
        assert bundle.status_code == 200, bundle.text
        assert bundle.headers[AUTOMATIONS_HEADER] == "0"

        for method, url in (
            ("GET", "/v1/scheduled-tasks"),
            ("GET", "/v1/scheduled-tasks/inbox"),
            ("POST", "/v1/scheduled-tasks"),
            ("GET", task_url),
            ("PATCH", task_url),
            ("POST", f"{task_url}/run"),
            ("GET", f"{task_url}/runs"),
            ("DELETE", task_url),
        ):
            body = _create_body() if method == "POST" else {} if method == "PATCH" else None
            response = await client.request(method, url, json=body, headers=_headers())
            assert response.status_code == 404, (method, url, response.text)

    assert store.get(task.id) == task
    enabled_app = _build_app(db_uri, tmp_path, persistent=persistent, automations=automations)
    async with _serve(enabled_app, mock_llm, tmp_path) as client:
        assert enabled_app.state.scheduled_task_scheduler.is_started
        restored = await client.get(task_url, headers=_headers())
        assert restored.status_code == 200, restored.text
        assert restored.json()["state"] == "active"


async def test_create_no_workspace_task_persists_null_host_and_workspace(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    """A task that does no code work omits workspace + host_id; the row persists
    both as null and the connected-host workspace validation is skipped."""
    _make_user(db_uri)
    body = _create_body()
    del body["workspace"]
    del body["host_id"]
    resp = await auth_client.post("/v1/scheduled-tasks", json=body, headers=_headers())
    assert resp.status_code == 200, resp.text
    created = resp.json()
    assert created["workspace"] is None
    assert created["host_id"] is None
    task_id = created["id"]

    # The null binding survives a round-trip read.
    got = await auth_client.get(f"/v1/scheduled-tasks/{task_id}", headers=_headers())
    assert got.status_code == 200
    assert got.json()["workspace"] is None
    assert got.json()["host_id"] is None


async def test_create_rejects_workspace_without_host(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    """A workspace with no host is a broken binding, not a no-workspace task."""
    _make_user(db_uri)
    body = _create_body()
    del body["host_id"]
    resp = await auth_client.post("/v1/scheduled-tasks", json=body, headers=_headers())
    assert resp.status_code == 400, resp.text


async def test_create_managed_sandbox_rejects_pinned_host(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    """A managed_sandbox task runs in a fresh sandbox; a pinned host/workspace is a 422."""
    _make_user(db_uri)
    # _create_body pins host_id + workspace by default — invalid with a sandbox.
    body = _create_body(execution_target="managed_sandbox")
    resp = await auth_client.post("/v1/scheduled-tasks", json=body, headers=_headers())
    assert resp.status_code == 422, resp.text


async def test_create_managed_sandbox_requires_configured_sandboxes(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    """managed_sandbox is rejected (400) when the server has no sandbox config."""
    _make_user(db_uri)
    body = _create_body(execution_target="managed_sandbox")
    del body["host_id"]
    del body["workspace"]
    resp = await auth_client.post("/v1/scheduled-tasks", json=body, headers=_headers())
    assert resp.status_code == 400, resp.text


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("managed", [False, True, "factory"])
@pytest.mark.parametrize("operation", ["create", "patch"])
async def test_profile_schedules_are_rejected_before_persistence(
    auth_app, auth_client, db_uri, enabled, managed, operation
):
    from omnigent.server.sandbox_profiles import SandboxProfileCatalog

    _make_user(db_uri)
    deployment = _sandbox_deployment(manages_profiles=managed)
    factory = Mock(side_effect=AssertionError("Schedule validation must not construct providers"))
    deployment.default.launcher_factory = factory
    project_id = None
    if managed == "factory":
        # Guards effective schedule placement; missed because admission checked the default.
        from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore

        auth_app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory"})
        project = SqlAlchemyProjectStore(db_uri).create(
            uuid.uuid4().hex, "Schedule project", "alice@example.com"
        )
        project_id = project.id
        SqlAlchemyFactorySettingsStore(db_uri).update(
            project_id, actor_user_id="alice@example.com", changes={"enabled": True}
        )
        project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id="alice@example.com")
        deployment = dataclasses.replace(
            deployment,
            configs=(
                dataclasses.replace(deployment.default, provider="provider-b"),
                dataclasses.replace(
                    deployment.default,
                    provider="provider-a",
                    manages_profiles=False,
                    launcher_factory=FakeSandboxLauncher,
                ),
            ),
            factory_allowed_providers=("provider-a",),
            factory_project_enabled=lambda identifier: (
                identifier == project_id and auth_app.state.factory.project_active(project)
            ),
        )
    auth_app.state.sandbox_config = deployment
    auth_app.state.sandbox_profiles = (
        None
        if not enabled
        else SandboxProfileCatalog(SqlAlchemyConversationStore(db_uri), deployment)
    )
    if operation == "patch":
        created = await auth_client.post(
            "/v1/scheduled-tasks", json=_create_body(project_id=project_id), headers=_headers()
        )
        assert created.status_code == 200, created.text
        task_id = created.json()["id"]
        response = await auth_client.patch(
            f"/v1/scheduled-tasks/{task_id}",
            json={"execution_target": "managed_sandbox"},
            headers=_headers(),
        )
    else:
        body = _create_body(execution_target="managed_sandbox", project_id=project_id)
        del body["host_id"], body["workspace"]
        response = await auth_client.post("/v1/scheduled-tasks", json=body, headers=_headers())
    assert response.status_code == (400 if managed is True else 200), response.text
    factory.assert_not_called()
    if managed is True:
        assert "cannot select a profile yet" in response.text
        tasks = (await auth_client.get("/v1/scheduled-tasks", headers=_headers())).json()[
            "scheduled_tasks"
        ]
        if operation == "create":
            assert tasks == []
        else:
            assert tasks[0]["execution_target"] == "connected_host"


@pytest.mark.parametrize("auth_app", ["factory-provider"], indirect=True)
@pytest.mark.parametrize("operation", ["create", "patch"])
async def test_factory_schedule_project_authorization(
    auth_app, auth_client, db_uri, operation, monkeypatch
):
    # Guards project privacy; missed because policy ran before ownership authorization.
    from omnigent.factory.board_scan import BoardScan
    from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore

    async def no_board_scan(*_args, **_kwargs):
        return None

    # The background board scan reads every project, which would blur the read count below.
    monkeypatch.setattr(BoardScan, "maybe_scan", no_board_scan)

    auth_app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory"})
    _make_user(db_uri, "other@example.test")
    projects = SqlAlchemyProjectStore(db_uri)
    foreign = projects.create(uuid.uuid4().hex, "Private project", "other@example.test")
    SqlAlchemyFactorySettingsStore(db_uri).update(
        foreign.id, actor_user_id="other@example.test", changes={"enabled": True}
    )
    assert auth_app.state.sandbox_config.factory_project_enabled is not None
    body = _create_body(execution_target="managed_sandbox")
    del body["host_id"], body["workspace"]
    if operation == "patch":
        created = await auth_client.post("/v1/scheduled-tasks", json=body, headers=_headers())
        assert created.status_code == 200, created.text
        task_id = created.json()["id"]
    before = auth_app.state.scheduled_task_store.list(owner_user_id="alice@example.com")
    responses = []
    for project_id in (uuid.uuid4().hex, foreign.id):
        if operation == "create":
            response = await auth_client.post(
                "/v1/scheduled-tasks", json={**body, "project_id": project_id}, headers=_headers()
            )
        else:
            response = await auth_client.patch(
                f"/v1/scheduled-tasks/{task_id}",
                json={"project_id": project_id},
                headers=_headers(),
            )
        responses.append((response.status_code, response.json()))
        assert response.status_code == 404, response.text
        assert (
            auth_app.state.scheduled_task_store.list(owner_user_id="alice@example.com") == before
        )
    assert responses[0] == responses[1]
    owned = projects.create(uuid.uuid4().hex, "Owned project", "alice@example.com")
    with recorded_statements(db_uri) as statements:
        if operation == "create":
            response = await auth_client.post(
                "/v1/scheduled-tasks", json={**body, "project_id": owned.id}, headers=_headers()
            )
        else:
            response = await auth_client.patch(
                f"/v1/scheduled-tasks/{task_id}", json={"project_id": owned.id}, headers=_headers()
            )
    assert response.status_code == 200, response.text
    project_reads = [sql for sql in statements if "from projects" in sql.lower()]
    assert len(project_reads) == 1, project_reads
    if operation == "patch":
        # A task whose project was deleted stays editable when the edit leaves its project alone.
        assert projects.delete(owned.id, user_id="alice@example.com")
        response = await auth_client.patch(
            f"/v1/scheduled-tasks/{task_id}",
            json={"execution_target": "managed_sandbox", "model_override": "example-model"},
            headers=_headers(),
        )
        assert response.status_code == 200, response.text
        assert response.json()["model_override"] == "example-model"


async def test_profile_schedules_with_a_default_profile_are_saved(auth_app, auth_client, db_uri):
    import dataclasses

    from omnigent.server.sandbox_profiles import SandboxProfileCatalog

    _make_user(db_uri)
    deployment = _sandbox_deployment(manages_profiles=True)
    factory = Mock(side_effect=AssertionError("Schedule validation must not construct providers"))
    deployment = ManagedSandboxDeployment.single(
        dataclasses.replace(
            deployment.default, launcher_factory=factory, default_profile_id="build"
        )
    )
    auth_app.state.sandbox_config = deployment
    auth_app.state.sandbox_profiles = SandboxProfileCatalog(
        SqlAlchemyConversationStore(db_uri), deployment
    )
    body = _create_body(execution_target="managed_sandbox")
    del body["host_id"], body["workspace"]
    response = await auth_client.post("/v1/scheduled-tasks", json=body, headers=_headers())
    assert response.status_code == 200, response.text
    assert response.json()["execution_target"] == "managed_sandbox"
    factory.assert_not_called()


async def test_patch_execution_target_roundtrip_clears_host_and_workspace(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    """A pinned task can switch to managed_sandbox and back without a 400.

    Regression for the round-trip bug: switching to managed_sandbox must clear
    BOTH host_id and workspace (via the store's explicit-null), otherwise a
    retained workspace makes the switch back to connected_host fail validation
    with "host_id required when workspace is set".
    """
    _make_user(db_uri)

    auth_app.state.sandbox_config = _sandbox_deployment()
    try:
        created = (
            await auth_client.post(
                "/v1/scheduled-tasks", json=_create_body(base_branch="HEAD"), headers=_headers()
            )
        ).json()
        tid = created["id"]
        assert created["host_id"] is not None and created["workspace"] is not None

        to_managed = await auth_client.patch(
            f"/v1/scheduled-tasks/{tid}",
            json={"execution_target": "managed_sandbox"},
            headers=_headers(),
        )
        assert to_managed.status_code == 200, to_managed.text
        b = to_managed.json()
        assert b["execution_target"] == "managed_sandbox"
        assert b["host_id"] is None and b["workspace"] is None
        assert b["base_branch"] is None

        back = await auth_client.patch(
            f"/v1/scheduled-tasks/{tid}",
            json={"execution_target": "connected_host"},
            headers=_headers(),
        )
        assert back.status_code == 200, back.text
        assert back.json()["execution_target"] == "connected_host"
    finally:
        auth_app.state.sandbox_config = None


@pytest.mark.parametrize("workspace", ["https://github.com/example/runtime", "/repo", "bad-url"])
async def test_sandbox_repository_create_edit_and_target_switch(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, db_uri: str, workspace: str
) -> None:
    _make_user(db_uri)
    auth_app.state.sandbox_config = _sandbox_deployment()
    try:
        response = await auth_client.post(
            "/v1/scheduled-tasks",
            json=_create_body(
                execution_target="managed_sandbox", host_id=None, workspace=workspace
            ),
            headers=_headers(),
        )
        if not workspace.startswith("https://"):
            assert response.status_code == 400, response.text
            return
        assert response.status_code == 200, response.text
        task = response.json()
        assert task["workspace"] == workspace
        assert task["host_id"] is None
        path = f"/v1/scheduled-tasks/{task['id']}"
        renamed = await auth_client.patch(path, json={"name": "Renamed"}, headers=_headers())
        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["workspace"] == workspace
        changed = await auth_client.patch(
            path, json={"workspace": "https://github.com/example/universe"}, headers=_headers()
        )
        assert changed.status_code == 200, changed.text
        assert changed.json()["workspace"] == "https://github.com/example/universe"
        without_directory = await auth_client.patch(
            path,
            json={
                "execution_target": "connected_host",
                "host_id": _HOST_ID,
                "base_branch": "HEAD",
            },
            headers=_headers(),
        )
        assert without_directory.status_code == 400, without_directory.text
        assert "random worktree requires" in without_directory.text
        cleared = await auth_client.patch(path, json={"workspace": None}, headers=_headers())
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["workspace"] is None
        invalid = await auth_client.patch(path, json={"workspace": "/repo"}, headers=_headers())
        assert invalid.status_code == 400, invalid.text
        back = await auth_client.patch(
            path,
            json={"execution_target": "connected_host", "host_id": _HOST_ID},
            headers=_headers(),
        )
        assert back.status_code == 200, back.text
        assert back.json()["workspace"] is None
        invalid_clear = await auth_client.patch(path, json={"workspace": None}, headers=_headers())
        assert invalid_clear.status_code == 422, invalid_clear.text
        assert invalid_clear.json() == {
            "detail": [
                {
                    "type": "value_error",
                    "loc": ["body"],
                    "msg": "Value error, workspace cannot be null",
                    "input": {"workspace": None},
                    "ctx": {"error": {}},
                }
            ]
        }
        sandbox = await auth_client.patch(
            path,
            json={"execution_target": "managed_sandbox", "workspace": workspace},
            headers=_headers(),
        )
        assert sandbox.status_code == 200, sandbox.text
        assert sandbox.json()["workspace"] == workspace
        assert sandbox.json()["host_id"] is None
    finally:
        auth_app.state.sandbox_config = None


@pytest.mark.parametrize(
    "edit", ["rename", "agent", "clear", "invalid", "repository", "shared_agent_rename"]
)
async def test_edit_legacy_sandbox_workspace(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, db_uri: str, edit: str
) -> None:
    _make_user(db_uri)
    auth_app.state.sandbox_config = _sandbox_deployment()
    try:
        response = await auth_client.post(
            "/v1/scheduled-tasks",
            json=_create_body(execution_target="managed_sandbox", host_id=None, workspace=None),
            headers=_headers(),
        )
        assert response.status_code == 200, response.text
        task_id = response.json()["id"]
        store = SqlAlchemyScheduledTaskStore(db_uri)
        session_id = uuid.uuid4().hex
        store.update(task_id, workspace="/home/me", session_mode="continue", session_id=session_id)
        changes = {
            "rename": {"name": "Renamed"},
            "agent": {"agent_id": builtin_agent_id(CODEX_NATIVE_AGENT_NAME)},
            "clear": {"workspace": None},
            "invalid": {"workspace": "/another/directory"},
            "repository": {"workspace": "https://github.com/example/runtime"},
            # The cleared pin isn't a move, so an agent may rename a shared automation.
            "shared_agent_rename": {"name": "Renamed"},
        }
        if edit == "shared_agent_rename":
            permissions = SqlAlchemyPermissionStore(db_uri)
            permissions.ensure_user("bob@example.com")
            permissions.grant_for_scheduled_task("bob@example.com", task_id, 1)
            transport = httpx.ASGITransport(app=auth_app, client=("192.0.2.10", 12345))
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as agent:
                updated = await agent.patch(
                    f"/v1/scheduled-tasks/{task_id}",
                    json=changes[edit],
                    headers=_agent_headers(db_uri),
                )
        else:
            updated = await auth_client.patch(
                f"/v1/scheduled-tasks/{task_id}", json=changes[edit], headers=_headers()
            )
        if edit == "invalid":
            assert updated.status_code == 400, updated.text
            assert store.get(task_id).workspace == "/home/me"
        else:
            assert updated.status_code == 200, updated.text
            expected_workspace = changes[edit].get("workspace")
            assert updated.json()["workspace"] == expected_workspace
            assert store.get(task_id).workspace == expected_workspace
            expected_session = None if edit in {"agent", "repository"} else session_id
            assert updated.json()["session_id"] == expected_session
            assert store.get(task_id).session_id == expected_session
    finally:
        auth_app.state.sandbox_config = None


async def test_create_rejects_invalid_rrule(auth_client: httpx.AsyncClient, db_uri: str) -> None:
    _make_user(db_uri)
    # FREQ=SECONDLY fires far below the 1-hour floor.
    with capture_debug_rows("server") as rows:
        resp = await auth_client.post(
            "/v1/scheduled-tasks",
            json=_create_body(rrule="FREQ=SECONDLY"),
            headers=_headers(),
        )
    assert resp.status_code == 400, resp.text

    assert not [row for row in rows if row["event_name"] == "scheduled_task_created"]


def _one_time_rule_in(hours: int) -> tuple[str, int]:
    """A reminder's one-time rule for whole-minute UTC time *hours* from now."""
    from datetime import UTC, datetime, timedelta

    from omnigent.tools.builtins.scheduled_tasks import reminder_rrule

    when = (datetime.now(UTC) + timedelta(hours=hours)).replace(second=0, microsecond=0)
    return reminder_rrule(when), int(when.timestamp())


@pytest.mark.parametrize("auth_app", ["one_time"], indirect=True)
async def test_database_scheduler_accepts_a_one_time_rule(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    # Its single run and completion are covered by the dispatcher's exhaustion test.
    info = (await auth_client.get("/v1/info", headers=_headers())).json()
    assert info["scheduled_task_one_time"] is True
    rule, fire_at = _one_time_rule_in(hours=2)
    created = await auth_client.post(
        "/v1/scheduled-tasks",
        json=_create_body(rrule=rule, timezone="UTC", first_run_at=fire_at),
        headers=_headers(),
    )
    assert created.status_code == 200, created.text
    task = SqlAlchemyScheduledTaskStore(db_uri).get(created.json()["id"])
    assert task is not None
    assert (task.state, task.next_run_at) == ("active", fire_at)

    # An edit that keeps the rule is revalidated with the same allowance.
    renamed = await auth_client.patch(
        f"/v1/scheduled-tasks/{task.id}",
        json={"name": "renamed", "session_mode": "new"},
        headers=_headers(),
    )
    assert renamed.status_code == 200, renamed.text


@pytest.mark.parametrize("auth_app", ["one_time"], indirect=True)
async def test_the_reminder_tools_request_continues_its_session(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    from datetime import UTC, datetime

    from omnigent.tools.builtins.scheduled_tasks import reminder_name, reminder_prompt

    session_id = _owned_session(db_uri)
    rule, fire_at = _one_time_rule_in(hours=2)
    when = datetime.fromtimestamp(fire_at, UTC)
    # The request body sys_reminder_set sends: no host or workspace, the session's own
    # agent, no permission override, and the first run pinned to the reminder's minute.
    resp = await auth_client.post(
        "/v1/scheduled-tasks",
        json={
            "name": reminder_name("Check CI"),
            "prompt": reminder_prompt("Check CI", when),
            "rrule": rule,
            "timezone": "UTC",
            "agent_id": builtin_agent_id(CLAUDE_NATIVE_AGENT_NAME),
            "permission_mode": None,
            "session_mode": "continue",
            "session_id": session_id,
            "kind": "reminder",
            "first_run_at": fire_at,
        },
        headers={**_headers(), "x-omnigent-automation-source": "agent"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["kind"] == "reminder"
    task = SqlAlchemyScheduledTaskStore(db_uri).get(resp.json()["id"])
    assert task is not None
    assert (task.session_mode, task.session_id, task.kind) == ("continue", session_id, "reminder")
    assert task.agent_id == builtin_agent_id(CLAUDE_NATIVE_AGENT_NAME)
    assert (task.permission_mode, task.state, task.next_run_at) == (None, "active", fire_at)
    # A session on a connected host keeps the reminder there.
    assert (task.execution_target, task.host_id) == ("connected_host", _HOST_ID)


_SANDBOX_HOST = "5f0c4a3e2d1b4c6a8e9f0a1b2c3d4e5f"


async def _create_sandbox_reminder(
    client: httpx.AsyncClient,
    db_uri: str,
    *,
    provider: str = "company",
    labels: dict[str, str] | None = None,
    **fields: object,
) -> tuple[str, str]:
    """Create the reminder sys_reminder_set asks for in a session in a sandbox.

    :param provider: The sandbox's provider.
    :param labels: The session's labels, e.g. the MCP services it runs.
    :param fields: Fields to add to the request, e.g. ``execution_target``.
    :returns: The reminder's id and its session's.
    """
    from omnigent.stores.host_store import HostStore

    HostStore(db_uri).reserve_sandbox_host(
        host_id=_SANDBOX_HOST, name="sandbox", user_id="alice@example.com", provider=provider
    )
    session_id = _owned_session(
        db_uri, host_id=_SANDBOX_HOST, workspace="/sandbox/ws", labels=labels or {}
    )
    rule, fire_at = _one_time_rule_in(hours=2)
    resp = await client.post(
        "/v1/scheduled-tasks",
        json={
            "name": "Reminder: check CI",
            "prompt": "check CI",
            "rrule": rule,
            "timezone": "UTC",
            "agent_id": builtin_agent_id(CLAUDE_NATIVE_AGENT_NAME),
            "session_mode": "continue",
            "session_id": session_id,
            "kind": "reminder",
            "first_run_at": fire_at,
            **fields,
        },
        headers=_headers(),
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["id"], session_id


def _assert_runs_in_the_sandbox(db_uri: str, task_id: str, session_id: str) -> None:
    from omnigent.server.scheduled.schedule import occurrence_host_id, scheduled_trigger_key

    task = SqlAlchemyScheduledTaskStore(db_uri).get(task_id)
    assert task is not None and task.next_run_at is not None
    assert (task.kind, task.session_id) == ("reminder", session_id)
    assert (task.execution_target, task.host_id) == ("managed_sandbox", _SANDBOX_HOST)
    # Its run goes to the replica holding the session's sandbox.
    assert occurrence_host_id(task, scheduled_trigger_key(task.next_run_at)) == _SANDBOX_HOST


@pytest.mark.parametrize("auth_app", ["one_time"], indirect=True)
@pytest.mark.parametrize("execution_target", [None, "managed_sandbox"])
async def test_a_reminder_in_a_sandbox_session_runs_in_that_sandbox(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, db_uri: str, execution_target: str | None
) -> None:
    # A task that starts a sandbox needs a default profile here; a reminder starts none.
    auth_app.state.sandbox_config = _sandbox_deployment(manages_profiles=True)
    # sys_reminder_set leaves the target out.
    target = {} if execution_target is None else {"execution_target": execution_target}
    task_id, session_id = await _create_sandbox_reminder(auth_client, db_uri, **target)
    _assert_runs_in_the_sandbox(db_uri, task_id, session_id)


@pytest.mark.parametrize("auth_app", ["one_time"], indirect=True)
@pytest.mark.parametrize("keyed", [True, False])
async def test_a_sharded_server_takes_reminders_only_in_sandboxes_keyed_by_their_host(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    keyed: bool,
) -> None:
    """The run is claimed by the replica owning the host's id, which only a keyed
    sandbox is sure to connect to."""
    from omnigent.server.managed_hosts import REQUESTED_HOST_ID_LABEL_KEY
    from omnigent.server.routes import _host_launch
    from omnigent.stores.host_store import HostStore

    monkeypatch.setattr(_host_launch, "_host_sharded", True)
    auth_app.state.sandbox_config = _sandbox_deployment()
    HostStore(db_uri).reserve_sandbox_host(
        host_id=_SANDBOX_HOST, name="sandbox", user_id="alice@example.com", provider="company"
    )
    labels = {REQUESTED_HOST_ID_LABEL_KEY: _SANDBOX_HOST} if keyed else {}
    session_id = _owned_session(
        db_uri, host_id=_SANDBOX_HOST, workspace="/sandbox/ws", labels=labels
    )
    rule, fire_at = _one_time_rule_in(hours=2)

    resp = await auth_client.post(
        "/v1/scheduled-tasks",
        json={
            "name": "Reminder: check CI",
            "prompt": "check CI",
            "rrule": rule,
            "timezone": "UTC",
            "agent_id": builtin_agent_id(CLAUDE_NATIVE_AGENT_NAME),
            "session_mode": "continue",
            "session_id": session_id,
            "kind": "reminder",
            "first_run_at": fire_at,
        },
        headers=_headers(),
    )

    if keyed:
        assert resp.status_code == 200, resp.text
        _assert_runs_in_the_sandbox(db_uri, resp.json()["id"], session_id)
    else:
        assert resp.status_code == 400, resp.text
        assert "doesn't route by its own host" in resp.text
        assert SqlAlchemyScheduledTaskStore(db_uri).list(kinds=("reminder",)) == []


@pytest.mark.parametrize("auth_app", ["one_time"], indirect=True)
@pytest.mark.parametrize(
    "patch",
    [
        {"name": "Reminder: check the deploy"},
        {"execution_target": "managed_sandbox"},
        {"execution_target": "managed_sandbox", "workspace": None},
    ],
)
async def test_an_update_keeps_a_reminder_in_its_sessions_sandbox(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, db_uri: str, patch: dict[str, object]
) -> None:
    """Resending where the reminder runs doesn't move it or start a sandbox."""
    # A task that starts a sandbox needs a default profile here.
    auth_app.state.sandbox_config = _sandbox_deployment(manages_profiles=True)
    task_id, session_id = await _create_sandbox_reminder(auth_client, db_uri)

    updated = await auth_client.patch(
        f"/v1/scheduled-tasks/{task_id}", json=patch, headers=_headers()
    )

    assert updated.status_code == 200, updated.text
    _assert_runs_in_the_sandbox(db_uri, task_id, session_id)


@pytest.mark.parametrize("auth_app", ["one_time"], indirect=True)
@pytest.mark.parametrize(
    "patch",
    [
        {"rrule": _VALID_RRULE},
        {"session_mode": "new"},
        {"session_id": None},
        {"agent_id": builtin_agent_id(CODEX_NATIVE_AGENT_NAME)},
    ],
)
async def test_an_update_cannot_keep_a_reminder_in_a_sandbox_without_its_session(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, db_uri: str, patch: dict[str, object]
) -> None:
    """As an automation, it couldn't continue the session, so it would fail every run."""
    auth_app.state.sandbox_config = _sandbox_deployment()
    task_id, session_id = await _create_sandbox_reminder(auth_client, db_uri)

    refused = await auth_client.patch(
        f"/v1/scheduled-tasks/{task_id}", json=patch, headers=_headers()
    )

    assert refused.status_code == 400, refused.text
    assert "must stay a one-time reminder for that session" in refused.text
    _assert_runs_in_the_sandbox(db_uri, task_id, session_id)


@pytest.mark.parametrize("auth_app", ["one_time"], indirect=True)
async def test_a_refused_reminder_update_deletes_the_agent_copy_it_took(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The new agent is copied before the update is refused, so the copy goes too."""
    auth_app.state.sandbox_config = _sandbox_deployment()
    task_id, session_id = await _create_sandbox_reminder(auth_client, db_uri)
    copy_id = uuid.uuid4().hex
    copied: list[str] = []

    def _copy(
        agent_store: object, artifact_store: object, agent: SimpleNamespace, user_id: object
    ) -> SimpleNamespace:
        # Stands in for an agent shared by another user, which binding copies;
        # this app has no fixture for one.
        copied.append(agent.id)
        return SimpleNamespace(id=copy_id)

    monkeypatch.setattr(scheduled_tasks_routes, "agent_for_user", _copy)
    deleted: list[str] = []
    monkeypatch.setattr(auth_app.state.agent_store, "delete", deleted.append)
    codex = builtin_agent_id(CODEX_NATIVE_AGENT_NAME)

    refused = await auth_client.patch(
        f"/v1/scheduled-tasks/{task_id}", json={"agent_id": codex}, headers=_headers()
    )

    assert refused.status_code == 400, refused.text
    assert (copied, deleted) == ([codex], [copy_id])
    _assert_runs_in_the_sandbox(db_uri, task_id, session_id)


@pytest.mark.parametrize("auth_app", ["one_time"], indirect=True)
async def test_moving_a_reminder_off_its_sessions_sandbox_leaves_the_sandbox_host(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    auth_app.state.sandbox_config = _sandbox_deployment()
    task_id, _ = await _create_sandbox_reminder(auth_client, db_uri)

    moved = await auth_client.patch(
        f"/v1/scheduled-tasks/{task_id}",
        json={"execution_target": "connected_host"},
        headers=_headers(),
    )

    assert moved.status_code == 200, moved.text
    task = SqlAlchemyScheduledTaskStore(db_uri).get(task_id)
    assert task is not None
    # The session can't follow it, so its run starts a new one on the owner's live host.
    assert (task.execution_target, task.host_id, task.session_id) == ("connected_host", None, None)
    assert task.kind == "automation"


@pytest.mark.parametrize("auth_app", ["one_time"], indirect=True)
async def test_the_list_leaves_reminders_out_until_an_edit_makes_one_an_automation(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    session_id = _owned_session(db_uri)
    rule, fire_at = _one_time_rule_in(hours=2)
    reminder = await auth_client.post(
        "/v1/scheduled-tasks",
        json={
            "name": "Reminder: check CI",
            "prompt": "check CI",
            "rrule": rule,
            "timezone": "UTC",
            "agent_id": builtin_agent_id(CLAUDE_NATIVE_AGENT_NAME),
            "session_mode": "continue",
            "session_id": session_id,
            "kind": "reminder",
            "first_run_at": fire_at,
        },
        headers=_headers(),
    )
    assert reminder.status_code == 200, reminder.text
    automation = await auth_client.post(
        "/v1/scheduled-tasks", json=_create_body(), headers=_headers()
    )
    assert automation.status_code == 200, automation.text

    async def listed(params: dict[str, str]) -> list[str]:
        resp = await auth_client.get("/v1/scheduled-tasks", params=params, headers=_headers())
        assert resp.status_code == 200, resp.text
        return sorted(t["id"] for t in resp.json()["scheduled_tasks"])

    reminder_id, automation_id = reminder.json()["id"], automation.json()["id"]
    assert await listed({}) == [automation_id]
    assert await listed({"kind": "automation"}) == [automation_id]
    assert await listed({"kind": "all"}) == sorted([reminder_id, automation_id])
    # A reminder left off the list still opens by id, for example from the Inbox.
    opened = await auth_client.get(f"/v1/scheduled-tasks/{reminder_id}", headers=_headers())
    assert opened.status_code == 200, opened.text
    # No reminders-only view: the list reads every task, so a selective filter would
    # need an indexed, paginated query.
    for kind in ("reminder", "trigger"):
        bad = await auth_client.get(
            "/v1/scheduled-tasks", params={"kind": kind}, headers=_headers()
        )
        assert bad.status_code == 422, bad.text

    renamed = await auth_client.patch(
        f"/v1/scheduled-tasks/{reminder_id}", json={"name": "renamed"}, headers=_headers()
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["kind"] == "reminder"
    assert await listed({}) == [automation_id]

    # The store tests cover every edit that demotes a reminder; this checks the route.
    edited = await auth_client.patch(
        f"/v1/scheduled-tasks/{reminder_id}",
        json={"rrule": "FREQ=DAILY;BYHOUR=9;BYMINUTE=0"},
        headers=_headers(),
    )
    assert edited.status_code == 200, edited.text
    # The marker can't keep a recurring automation off the list.
    assert edited.json()["kind"] == "automation"
    assert SqlAlchemyScheduledTaskStore(db_uri).get(reminder_id).kind == "automation"
    assert await listed({}) == sorted([reminder_id, automation_id])


@pytest.mark.parametrize("auth_app", ["one_time"], indirect=True)
async def test_late_create_refuses_a_one_time_rule_instead_of_moving_it_a_year(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The store tests cover each schedule outcome; this checks the route's 400.
    from omnigent.stores.scheduled_task_store import sqlalchemy_store

    rule, fire_at = _one_time_rule_in(hours=2)
    # The request reaches the store a second after the requested minute, so the
    # rule's next match would be the same minute a year later.
    monkeypatch.setattr(sqlalchemy_store, "now_epoch", lambda: fire_at + 1)
    resp = await auth_client.post(
        "/v1/scheduled-tasks",
        json=_create_body(rrule=rule, timezone="UTC", first_run_at=fire_at),
        headers=_headers(),
    )
    assert resp.status_code == 400, resp.text
    assert "The task was not created." in resp.text
    assert "may have arrived after that time" in resp.text
    assert SqlAlchemyScheduledTaskStore(db_uri).list() == []


# The legacy timer re-anchors COUNT at each re-arm, so it would fire a one-time rule
# again. The database scheduler accepts one-time rules but doesn't create them
# without one_time_automations, so a reminder can't reach an older scheduler that
# would pause it.
@pytest.mark.parametrize(
    "auth_app",
    [False, True, "one_time_without_dispatch"],
    indirect=True,
    ids=["legacy_timer", "no_release_feature", "release_feature_without_dispatch"],
)
async def test_servers_without_one_time_automations_refuse_them(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    info = (await auth_client.get("/v1/info", headers=_headers())).json()
    assert info["scheduled_task_one_time"] is False
    rule, fire_at = _one_time_rule_in(hours=2)
    one_time = await auth_client.post(
        "/v1/scheduled-tasks", json=_create_body(rrule=rule, timezone="UTC"), headers=_headers()
    )
    assert one_time.status_code == 400, one_time.text
    assert "fires only once" in one_time.text
    # A recurring rule passes RRULE validation, so this reaches the first_run_at gate.
    guarded = await auth_client.post(
        "/v1/scheduled-tasks", json=_create_body(first_run_at=fire_at), headers=_headers()
    )
    assert guarded.status_code == 400, guarded.text
    assert "first_run_at needs one-time automations" in guarded.text
    assert SqlAlchemyScheduledTaskStore(db_uri).list() == []
    # An edit can't turn an existing task into a one-time one either.
    created = await auth_client.post(
        "/v1/scheduled-tasks", json=_create_body(), headers=_headers()
    )
    assert created.status_code == 200, created.text
    edited = await auth_client.patch(
        f"/v1/scheduled-tasks/{created.json()['id']}", json={"rrule": rule}, headers=_headers()
    )
    assert edited.status_code == 400, edited.text
    assert "fires only once" in edited.text
    assert SqlAlchemyScheduledTaskStore(db_uri).get(created.json()["id"]).rrule == _VALID_RRULE


async def test_create_rejects_unknown_agent(auth_client: httpx.AsyncClient, db_uri: str) -> None:
    _make_user(db_uri)
    resp = await auth_client.post(
        "/v1/scheduled-tasks",
        json=_create_body(agent_id="missing_agent"),
        headers=_headers(),
    )
    assert resp.status_code == 404, resp.text


@pytest.mark.parametrize("model_override", ["--danger", "bad model"])
async def test_create_rejects_invalid_model_override(
    auth_client: httpx.AsyncClient, db_uri: str, model_override: str
) -> None:
    _make_user(db_uri)
    resp = await auth_client.post(
        "/v1/scheduled-tasks",
        json=_create_body(model_override=model_override),
        headers=_headers(),
    )
    assert resp.status_code == 400, resp.text


async def test_create_rejects_invalid_reasoning_effort(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    _make_user(db_uri)
    resp = await auth_client.post(
        "/v1/scheduled-tasks",
        json=_create_body(reasoning_effort="extreme"),
        headers=_headers(),
    )
    assert resp.status_code == 400, resp.text


@pytest.mark.parametrize(
    ("agent_name", "mode", "project_harness", "scenario", "session_harness"),
    [
        (CLAUDE_NATIVE_AGENT_NAME, "acceptEdits", None, "new", None),
        pytest.param(
            CLAUDE_NATIVE_AGENT_NAME,
            "acceptEdits",
            "codex-native",
            "new",
            None,
            id="agent-mode-despite-project",
        ),
        pytest.param(
            CLAUDE_NATIVE_AGENT_NAME,
            "read-only",
            "codex-native",
            "new",
            None,
            id="project-only-mode-refused",
        ),
        pytest.param(
            CLAUDE_NATIVE_AGENT_NAME,
            "default",
            "codex-native",
            "new",
            None,
            id="project-accepted",
        ),
        pytest.param(
            CLAUDE_NATIVE_AGENT_NAME,
            "acceptEdits",
            "claude-native",
            "source",
            "codex-native",
            id="agent-mode-despite-source",
        ),
        pytest.param(
            CLAUDE_NATIVE_AGENT_NAME,
            "default",
            "claude-native",
            "source",
            "codex-native",
            id="saved-source-override",
        ),
        pytest.param(
            CODEX_NATIVE_AGENT_NAME,
            "acceptEdits",
            "codex-native",
            "continue",
            "claude-native",
            id="continuation-override",
        ),
        pytest.param(
            CLAUDE_NATIVE_AGENT_NAME,
            "acceptEdits",
            "codex-native",
            "continue",
            None,
            id="continuation-agent-default",
        ),
        pytest.param(
            CLAUDE_NATIVE_AGENT_NAME,
            "acceptEdits",
            "claude-native",
            "changed-project",
            None,
            id="changed-project",
        ),
        pytest.param(
            CLAUDE_NATIVE_AGENT_NAME,
            None,
            None,
            "changed-project",
            None,
            id="factory-off-project-change",
        ),
    ]
    + [
        (CODEX_NATIVE_AGENT_NAME, mode, None, "new", None)
        for mode in (
            "default",
            "ask-for-approval",
            "approve-for-me",
            "full-access",
            "read-only",
            "bypass",
        )
    ],
)
async def test_create_persists_permission_mode(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    db_uri: str,
    tmp_path: Path,
    agent_name: str,
    mode: str | None,
    project_harness: str | None,
    scenario: str,
    session_harness: str | None,
) -> None:
    """Save and fire agree on which harness interprets a task's permission mode."""
    from omnigent.server.scheduled import fire
    from omnigent.stores.conversation_store import CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY

    _make_user(db_uri)
    store = auth_app.state.scheduled_task_store
    projects = SqlAlchemyProjectStore(db_uri)
    body = _create_body(agent_id=builtin_agent_id(agent_name), permission_mode=mode)
    if project_harness or scenario == "changed-project":
        body["project_id"] = projects.create(
            uuid.uuid4().hex,
            "Automation",
            "alice@example.com",
            config={"harness": project_harness} if project_harness else {},
        ).id
    if scenario == "source":
        body["source_session_id"] = _session_with_history(db_uri, harness_override=session_harness)
    elif scenario == "continue":
        auth_app.state.one_time_automations_enabled = True
        session_id = _owned_session(
            db_uri,
            agent_id=body["agent_id"],
            project_id=body["project_id"],
            harness_override=session_harness,
        )
        body.update(session_mode="continue", session_id=session_id, rrule="FREQ=DAILY;COUNT=1")
    resp = await auth_client.post("/v1/scheduled-tasks", json=body, headers=_headers())
    if agent_name == CLAUDE_NATIVE_AGENT_NAME and mode == "read-only":
        assert resp.status_code == 400 and "claude-native" in resp.text, resp.text
        assert store.list() == []
        return
    assert resp.status_code == 200, resp.text
    created = resp.json()
    assert created["permission_mode"] == mode
    task_id = created["id"]

    got = await auth_client.get(f"/v1/scheduled-tasks/{task_id}", headers=_headers())
    assert got.status_code == 200
    assert got.json()["permission_mode"] == mode
    if scenario == "continue":
        updated = await auth_client.patch(
            f"/v1/scheduled-tasks/{task_id}", json={"permission_mode": "plan"}, headers=_headers()
        )
        assert updated.status_code == 200, updated.text
        # A recurring task may need a replacement session on its saved agent.
        recurring = await auth_client.patch(
            f"/v1/scheduled-tasks/{task_id}", json={"rrule": "FREQ=DAILY"}, headers=_headers()
        )
        if agent_name == CLAUDE_NATIVE_AGENT_NAME:
            assert recurring.status_code == 200, recurring.text
            assert store.get(task_id).rrule == "FREQ=DAILY"
            return
        assert recurring.status_code == 400 and "codex-native" in recurring.text
        saved = store.get(task_id)
        assert (saved.session_id, saved.permission_mode, saved.rrule) == (
            body["session_id"],
            "plan",
            body["rrule"],
        )
        return
    if project_harness or scenario == "changed-project":
        if scenario == "changed-project":
            assert not auth_app.state.factory.may_be_enabled()
            projects.update(
                created["project_id"],
                user_id="alice@example.com",
                config={"harness": "codex-native"},
            )
        conversations = SqlAlchemyConversationStore(db_uri)
        if scenario == "source":
            conversations.set_labels(
                created["source_session_id"], {CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY: "1"}
            )
        artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
        deps = fire.FireDeps(
            scheduled_task_store=store,
            agent_store=auth_app.state.agent_store,
            conversation_store=conversations,
            permission_store=auth_app.state.permission_store,
            host_store=auth_app.state.host_store,
            host_registry=auth_app.state.host_registry,
            project_store=projects,
            agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
            file_store=SqlAlchemyFileStore(db_uri),
            artifact_store=artifacts,
        )
        launch = AsyncMock()
        await fire._run_fire(deps, 0, task_id, fire._build_fire_dispatch(deps, launch))
        launch.assert_awaited_once()
        session = conversations.get_conversation(launch.await_args.args[0].id)
        assert session is not None
        assert session.harness_override is None
        assert session.labels["omnigent.wrapper"] == "claude-code-native-ui"
        assert session.terminal_launch_args == (["--permission-mode", mode] if mode else None)
        assert CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY not in session.labels
        assert fire.session_approval_skipping_mode(session) is None
        for updated_mode, status in (("read-only", 400), ("plan", 200), ("default", 200)):
            updated = await auth_client.patch(
                f"/v1/scheduled-tasks/{task_id}",
                json={"permission_mode": updated_mode},
                headers=_headers(),
            )
            assert updated.status_code == status, updated.text
            saved = store.get(task_id)
            assert saved.permission_mode == (mode if status == 400 else updated_mode)
            assert saved.project_id == created["project_id"]
        if scenario == "new":
            unfiled = await auth_client.patch(
                f"/v1/scheduled-tasks/{task_id}", json={"project_id": None}, headers=_headers()
            )
            assert unfiled.status_code == 200, unfiled.text
            saved = store.get(task_id)
            assert (saved.project_id, saved.permission_mode) == (None, "default")
    if mode == "full-access":
        # Patch out of and back into modes that skip approval; read-backs prove each saved.
        for patched_mode in ("read-only", "bypass"):
            changed = await auth_client.patch(
                f"/v1/scheduled-tasks/{task_id}",
                json={"permission_mode": patched_mode},
                headers=_headers(),
            )
            assert changed.status_code == 200, changed.text
            assert changed.json()["permission_mode"] == patched_mode
            reread = await auth_client.get(f"/v1/scheduled-tasks/{task_id}", headers=_headers())
            assert reread.json()["permission_mode"] == patched_mode


def _mcp_registry(app: FastAPI) -> None:
    from omnigent.server.mcp_registry import McpRegistry, McpRegistryConfig, McpService

    app.state.mcp_registry = McpRegistry(
        McpRegistryConfig(
            services=[
                McpService(
                    id=name,
                    title=name,
                    url="https://example.test/mcp",
                    auth="none",
                    tools=["read_ticket"],
                    allowed_users=[] if name == "restricted" else None,
                )
                for name in ("github", "linear", "restricted")
            ]
        ),
        None,
    )


async def test_mcp_services_round_trip_on_create_and_update(
    auth_app: FastAPI, auth_client: httpx.AsyncClient
) -> None:
    _mcp_registry(auth_app)
    created = await auth_client.post(
        "/v1/scheduled-tasks",
        json=_create_body(mcp_services=["github", "github", "linear"]),
        headers=_headers(),
    )
    assert created.status_code == 200, created.text
    assert created.json()["mcp_services"] == ["github", "linear"]
    task_url = f"/v1/scheduled-tasks/{created.json()['id']}"

    renamed = await auth_client.patch(task_url, json={"name": "renamed"}, headers=_headers())
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["mcp_services"] == ["github", "linear"]
    replaced = await auth_client.patch(
        task_url, json={"mcp_services": ["linear"]}, headers=_headers()
    )
    assert replaced.status_code == 200, replaced.text
    assert replaced.json()["mcp_services"] == ["linear"]
    cleared = await auth_client.patch(task_url, json={"mcp_services": []}, headers=_headers())
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["mcp_services"] == []


@pytest.mark.parametrize(
    ("service", "status"), [("missing", 403), ("restricted", 403), ("../bad", 400)]
)
async def test_mcp_services_the_owner_cannot_use_are_rejected(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, service: str, status: int
) -> None:
    _mcp_registry(auth_app)
    created = await auth_client.post(
        "/v1/scheduled-tasks", json=_create_body(mcp_services=[service]), headers=_headers()
    )
    assert created.status_code == status, created.text
    listed = await auth_client.get("/v1/scheduled-tasks", headers=_headers())
    assert listed.json()["scheduled_tasks"] == []

    saved = await auth_client.post(
        "/v1/scheduled-tasks", json=_create_body(mcp_services=["github"]), headers=_headers()
    )
    task_url = f"/v1/scheduled-tasks/{saved.json()['id']}"
    patched = await auth_client.patch(
        task_url, json={"mcp_services": [service]}, headers=_headers()
    )
    assert patched.status_code == status, patched.text
    kept = await auth_client.get(task_url, headers=_headers())
    assert kept.json()["mcp_services"] == ["github"]


class _ProviderSelection:
    """A sandbox provider that records its own system.ai.* services, accepting any."""

    def __init__(self) -> None:
        self.checked: list[tuple[tuple[str, ...], str | None]] = []

    def validate(self, request, services, *, spec, user_id):
        self.checked.append((tuple(services), user_id))
        return tuple(services)

    def session_labels(self, services):
        return {}

    def selected_services(self, labels):
        return ()


def _sandbox_body(**overrides: object) -> dict[str, object]:
    body = _create_body(execution_target="managed_sandbox", **overrides)
    del body["host_id"], body["workspace"]
    return body


async def test_mcp_services_use_the_selection_of_where_the_task_runs(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    _make_user(db_uri)
    selection = _ProviderSelection()
    auth_app.state.sandbox_config = _sandbox_deployment(mcp_selection=selection)

    in_sandbox = await auth_client.post(
        "/v1/scheduled-tasks",
        json=_sandbox_body(mcp_services=["system.ai.github"]),
        headers=_headers(),
    )
    assert in_sandbox.status_code == 200, in_sandbox.text
    assert in_sandbox.json()["mcp_services"] == ["system.ai.github"]
    assert selection.checked == [(("system.ai.github",), "alice@example.com")]

    # A connected host uses the registry, which this server doesn't run.
    on_host = await auth_client.post(
        "/v1/scheduled-tasks",
        json=_create_body(mcp_services=["system.ai.github"]),
        headers=_headers(),
    )
    assert on_host.status_code == 400, on_host.text
    assert "Invalid MCP service id" in on_host.text
    assert len(selection.checked) == 1

    # Moving the task onto a host re-checks the services it keeps there.
    task_url = f"/v1/scheduled-tasks/{in_sandbox.json()['id']}"
    moved = await auth_client.patch(
        task_url,
        json={
            "execution_target": "connected_host",
            "host_id": "4b653f6031f35d168cc0b37caa1306d1",
            "workspace": "/repo",
        },
        headers=_headers(),
    )
    assert moved.status_code == 400, moved.text
    assert "Invalid MCP service id" in moved.text
    kept = await auth_client.get(task_url, headers=_headers())
    assert kept.json()["execution_target"] == "managed_sandbox"
    assert kept.json()["mcp_services"] == ["system.ai.github"]

    info = await auth_client.get("/v1/info")
    assert info.json()["scheduled_task_mcp_services"] is True


class _RejectAll(_ProviderSelection):
    def validate(self, request, services, *, spec, user_id):
        from omnigent.errors import ErrorCode, OmnigentError

        raise OmnigentError("not offered here", code=ErrorCode.INVALID_INPUT)


@pytest.mark.parametrize("edit", ["unchanged-services", "new-agent", "new-session-each-run"])
async def test_a_continuing_sandbox_task_is_checked_against_the_sandbox_it_keeps(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, db_uri: str, edit: str
) -> None:
    import dataclasses

    from omnigent.server.scheduled.schedule import continued_sandbox_host_id
    from omnigent.stores.host_store import HostStore

    _make_user(db_uri)
    older = _ProviderSelection()
    older_provider = dataclasses.replace(
        _sandbox_deployment().default, provider="older", mcp_selection=older
    )
    auth_app.state.sandbox_config = ManagedSandboxDeployment(configs=(older_provider,))
    created = await auth_client.post(
        "/v1/scheduled-tasks",
        json=_sandbox_body(session_mode="continue", mcp_services=["system.ai.github"]),
        headers=_headers(),
    )
    assert created.status_code == 200, created.text
    task_id = created.json()["id"]
    task = SqlAlchemyScheduledTaskStore(db_uri).get(task_id)
    assert task is not None
    # The task's sandbox runs on "older"; the default has since moved to a provider
    # that doesn't offer these services.
    HostStore(db_uri).reserve_sandbox_host(
        host_id=continued_sandbox_host_id(task_id, task.workspace_id),
        name="automation-sandbox",
        user_id="alice@example.com",
        provider="older",
    )
    newer_provider = dataclasses.replace(
        _sandbox_deployment().default, provider="newer", mcp_selection=_RejectAll()
    )
    auth_app.state.sandbox_config = ManagedSandboxDeployment(
        configs=(newer_provider, older_provider)
    )

    # Resending the services, or changing the agent, revalidates the ones the task keeps.
    patch = {
        "unchanged-services": {"mcp_services": ["system.ai.github"]},
        "new-agent": {"agent_id": builtin_agent_id(CODEX_NATIVE_AGENT_NAME)},
        "new-session-each-run": {"session_mode": "new"},
    }[edit]
    task_url = f"/v1/scheduled-tasks/{task_id}"
    updated = await auth_client.patch(task_url, json=patch, headers=_headers())
    if edit == "new-session-each-run":
        # Each run would start a new sandbox on the default, which doesn't offer them.
        assert updated.status_code == 400, updated.text
        kept = (await auth_client.get(task_url, headers=_headers())).json()
        assert (kept["session_mode"], kept["mcp_services"]) == ("continue", ["system.ai.github"])
        return
    assert updated.status_code == 200, updated.text
    assert updated.json()["mcp_services"] == ["system.ai.github"]
    assert len(older.checked) == 2


class _LabeledSelection(_ProviderSelection):
    """A provider whose sessions record the services they run in their labels."""

    def session_labels(self, services):
        return {f"test.mcp.{service}": "1" for service in services}

    def selected_services(self, labels):
        prefix = "test.mcp."
        return tuple(key.removeprefix(prefix) for key in labels if key.startswith(prefix))


@pytest.mark.parametrize("auth_app", ["one_time"], indirect=True)
async def test_a_reminders_services_are_checked_against_its_sessions_sandbox(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    """Not against the default provider, where the reminder would never run."""
    import dataclasses

    session_provider = _LabeledSelection()
    older = dataclasses.replace(
        _sandbox_deployment().default, provider="older", mcp_selection=session_provider
    )
    newer = dataclasses.replace(
        _sandbox_deployment().default, provider="newer", mcp_selection=_RejectAll()
    )
    auth_app.state.sandbox_config = ManagedSandboxDeployment(configs=(newer, older))
    services = ["system.ai.github"]
    # The session already runs the services the reminder asks for.
    task_id, session_id = await _create_sandbox_reminder(
        auth_client,
        db_uri,
        provider="older",
        labels=session_provider.session_labels(services),
        mcp_services=services,
    )

    updated = await auth_client.patch(
        f"/v1/scheduled-tasks/{task_id}", json={"mcp_services": services}, headers=_headers()
    )

    assert updated.status_code == 200, updated.text
    assert updated.json()["mcp_services"] == services
    # Checked at create and again on the update.
    assert session_provider.checked == [(tuple(services), "alice@example.com")] * 2
    # A change of services drops the session, which this reminder can't do.
    cleared = await auth_client.patch(
        f"/v1/scheduled-tasks/{task_id}", json={"mcp_services": []}, headers=_headers()
    )
    assert cleared.status_code == 400, cleared.text
    task = SqlAlchemyScheduledTaskStore(db_uri).get(task_id)
    assert task is not None and task.mcp_services == tuple(services)
    _assert_runs_in_the_sandbox(db_uri, task_id, session_id)


async def test_mcp_services_that_do_not_fit_the_column_are_rejected(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    _make_user(db_uri)
    auth_app.state.sandbox_config = _sandbox_deployment(mcp_selection=_ProviderSelection())
    long_names = [f"system.ai.{'x' * 100}{i:02d}" for i in range(40)]
    rejected = await auth_client.post(
        "/v1/scheduled-tasks", json=_sandbox_body(mcp_services=long_names), headers=_headers()
    )
    assert rejected.status_code == 400, rejected.text
    assert "Too many MCP services" in rejected.text


@pytest.mark.parametrize("operation", ["create", "update"])
async def test_permission_save_requires_resolved_harness(
    auth_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    created = await auth_client.post(
        "/v1/scheduled-tasks",
        json=_create_body(permission_mode="acceptEdits"),
        headers=_headers(),
    )
    assert created.status_code == 200, created.text
    task_url = f"/v1/scheduled-tasks/{created.json()['id']}"
    monkeypatch.setattr(
        AgentCache,
        "load",
        Mock(side_effect=PermissionError("agent cache directory is inaccessible")),
    )

    if operation == "create":
        response = await auth_client.post(
            "/v1/scheduled-tasks", json=_create_body(permission_mode="plan"), headers=_headers()
        )
    else:
        response = await auth_client.patch(
            task_url, json={"permission_mode": "plan"}, headers=_headers()
        )
    assert response.status_code == 400, response.text
    assert "Cannot resolve the agent's harness" in response.text
    saved = await auth_client.get(task_url, headers=_headers())
    assert saved.status_code == 200, saved.text
    assert saved.json()["permission_mode"] == "acceptEdits"

    cleared = await auth_client.patch(task_url, json={"permission_mode": None}, headers=_headers())
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["permission_mode"] is None


@pytest.mark.parametrize("permission_mode", ["unknown-permission-mode", "--danger", "Auto"])
async def test_create_rejects_invalid_permission_mode(
    auth_client: httpx.AsyncClient, db_uri: str, permission_mode: str
) -> None:
    _make_user(db_uri)
    resp = await auth_client.post(
        "/v1/scheduled-tasks",
        json=_create_body(permission_mode=permission_mode),
        headers=_headers(),
    )
    assert resp.status_code == 400, resp.text
    assert "Unsupported permission_mode" in resp.text
    assert "JSON null (not the string 'null') for the agent default" in resp.text


async def test_create_rejects_relative_workspace(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    _make_user(db_uri)
    resp = await auth_client.post(
        "/v1/scheduled-tasks",
        json=_create_body(workspace="relative/path"),
        headers=_headers(),
    )
    assert resp.status_code == 400, resp.text


async def test_create_pinned_host_without_workspace_persists_null_workspace(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    """A pinned host with NO workspace is allowed (e.g. an MCP-only task) WHEN
    the caller owns the host: the row persists the host and a null workspace, and
    the connected-host workspace RPC is skipped. The fire path defaults the
    workspace to host HOME. Ownership is still authorized at create (local read),
    so an owned/existing host is required — see the rejection tests below."""
    _make_user(db_uri)
    _register_host(auth_app, "4b653f6031f35d168cc0b37caa1306d1", "alice@example.com")
    body = _create_body()
    del body["workspace"]
    resp = await auth_client.post("/v1/scheduled-tasks", json=body, headers=_headers())
    assert resp.status_code == 200, resp.text
    created = resp.json()
    assert created["host_id"] == "4b653f6031f35d168cc0b37caa1306d1"
    assert created["workspace"] is None

    got = await auth_client.get(f"/v1/scheduled-tasks/{created['id']}", headers=_headers())
    assert got.status_code == 200
    assert got.json()["host_id"] == "4b653f6031f35d168cc0b37caa1306d1"
    assert got.json()["workspace"] is None


async def test_create_pinned_host_without_workspace_rejects_nonexistent_host(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    """A pinned host with NO workspace that references a NONEXISTENT host is
    rejected at create (404) instead of persisting an unvalidated host that only
    fails at fire time."""
    _make_user(db_uri)
    body = _create_body(host_id="dead1111beef2222dead3333beef4444")
    del body["workspace"]  # host_id set, no workspace → the fixed authz gap
    resp = await auth_client.post("/v1/scheduled-tasks", json=body, headers=_headers())
    assert resp.status_code == 404, resp.text


async def test_create_pinned_host_without_workspace_rejects_nonowned_host(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    """A pinned host with NO workspace owned by ANOTHER user is rejected at
    create (403) — create-time authorization mirrors the fire-path owner check so
    a caller cannot persist a reference to a host they do not own."""
    _make_user(db_uri, email="alice@example.com")
    _make_user(db_uri, email="bob@example.com")
    # The host belongs to bob; alice pins it with no workspace.
    _register_host(auth_app, "eeee5555ffff6666aaaa7777bbbb8888", "bob@example.com")
    body = _create_body(host_id="eeee5555ffff6666aaaa7777bbbb8888")
    del body["workspace"]
    resp = await auth_client.post(
        "/v1/scheduled-tasks", json=body, headers=_headers("alice@example.com")
    )
    assert resp.status_code == 403, resp.text


async def test_patch_add_host_without_workspace_authorizes_owner(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    """PATCH shares ``_validate_launch_inputs``: adding a host_id with no
    workspace authorizes the pin. An owned host succeeds; a non-owned host is
    rejected (403)."""
    _make_user(db_uri, email="alice@example.com")
    _make_user(db_uri, email="bob@example.com")
    # Start from a no-host, no-workspace task (a valid MCP-only task).
    body = _create_body()
    del body["workspace"]
    del body["host_id"]
    created = (await auth_client.post("/v1/scheduled-tasks", json=body, headers=_headers())).json()
    task_id = created["id"]

    # PATCH in a host alice owns, still no workspace → 200.
    _register_host(auth_app, "aaaa1111bbbb2222cccc3333dddd4444", "alice@example.com")
    ok = await auth_client.patch(
        f"/v1/scheduled-tasks/{task_id}",
        json={"host_id": "aaaa1111bbbb2222cccc3333dddd4444"},
        headers=_headers(),
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["host_id"] == "aaaa1111bbbb2222cccc3333dddd4444"
    assert ok.json()["workspace"] is None

    # PATCH in a host bob owns → 403 (not authorized), no drift from the fire path.
    _register_host(auth_app, "eeee5555ffff6666aaaa7777bbbb8888", "bob@example.com")
    denied = await auth_client.patch(
        f"/v1/scheduled-tasks/{task_id}",
        json={"host_id": "eeee5555ffff6666aaaa7777bbbb8888"},
        headers=_headers("alice@example.com"),
    )
    assert denied.status_code == 403, denied.text


@pytest.mark.parametrize("method", ["create", "patch"])
@pytest.mark.parametrize("workspace", [None, "/repo"])
@pytest.mark.parametrize("detached", [False, True])
async def test_rejects_existing_sandbox_before_workspace_rpc(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    workspace: str | None,
    detached: bool,
) -> None:
    """Managed host pins are invalid even after their sandbox has been detached."""
    host = auth_app.state.host_store.register_managed_host(
        host_id="aaaa1111bbbb2222cccc3333dddd4444",
        name="existing-sandbox",
        user_id="alice@example.com",
        token="test-launch-token",
        provider="agent_sandbox",
        sandbox_id="sandbox-existing",
        token_expires_at=2_000_000_000,
    )
    if detached:
        assert auth_app.state.host_store.detach_stale_managed_sandbox(
            host.host_id,
            sandbox_id=host.sandbox_id,
            expected_updated_at=host.updated_at,
        )
    workspace_probe = AsyncMock(side_effect=AssertionError("must reject before host RPC"))
    monkeypatch.setattr(
        scheduled_tasks_routes, "validate_existing_host_workspace", workspace_probe
    )

    if method == "create":
        response = await auth_client.post(
            "/v1/scheduled-tasks",
            json=_create_body(host_id=host.host_id, workspace=workspace),
            headers=_headers(),
        )
    else:
        created = await auth_client.post(
            "/v1/scheduled-tasks",
            json=_create_body(host_id=None, workspace=None),
            headers=_headers(),
        )
        assert created.status_code == 200, created.text
        response = await auth_client.patch(
            f"/v1/scheduled-tasks/{created.json()['id']}",
            json={
                "host_id": host.host_id,
                **({"workspace": workspace} if workspace is not None else {}),
            },
            headers=_headers(),
        )
        unchanged = await auth_client.get(
            f"/v1/scheduled-tasks/{created.json()['id']}", headers=_headers()
        )
        assert unchanged.json()["host_id"] is None
        assert unchanged.json()["workspace"] is None

    assert response.status_code == 400, response.text
    assert "select a new sandbox for each run" in response.text
    workspace_probe.assert_not_awaited()


@pytest.mark.parametrize("workspace", [None, "/repo"])
async def test_existing_sandbox_pin_checks_ownership_first(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    db_uri: str,
    workspace: str | None,
) -> None:
    _make_user(db_uri, email="bob@example.com")
    host = auth_app.state.host_store.register_managed_host(
        host_id="aaaa1111bbbb2222cccc3333dddd4444",
        name="bobs-sandbox",
        user_id="bob@example.com",
        token="test-launch-token",
        provider="agent_sandbox",
        sandbox_id="sandbox-bob",
        token_expires_at=2_000_000_000,
    )
    response = await auth_client.post(
        "/v1/scheduled-tasks",
        json=_create_body(host_id=host.host_id, workspace=workspace),
        headers=_headers(),
    )
    assert response.status_code == 403, response.text


async def _make_project(
    client: httpx.AsyncClient, name: str, owner: str = "alice@example.com"
) -> str:
    resp = await client.post("/v1/projects", json={"name": name}, headers=_headers(owner))
    assert resp.status_code == 200, resp.text
    return resp.json()["id"]


async def test_create_files_runs_into_an_owned_project(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    _make_user(db_uri)
    _make_user(db_uri, "bob@example.com")
    info = (await auth_client.get("/v1/info", headers=_headers())).json()
    assert info["scheduled_task_projects"] is True
    mine = await _make_project(auth_client, "mine")
    bobs = await _make_project(auth_client, "bob's", owner="bob@example.com")

    for project_id in (bobs, "not-a-project-id", ""):
        resp = await auth_client.post(
            "/v1/scheduled-tasks", json=_create_body(project_id=project_id), headers=_headers()
        )
        assert resp.status_code == 404, resp.text
    # Sharing a Factory board does not authorize attaching the owner's source automation.
    from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
    from omnigent.factory.share_provider import SqlProjectShareProvider

    SqlAlchemyFactorySettingsStore(db_uri).update(
        bobs, actor_user_id="bob@example.com", changes={"enabled": True}
    )
    project = SqlAlchemyProjectStore(db_uri).get(bobs, user_id="bob@example.com")
    assert project is not None
    shares = SqlProjectShareProvider(db_uri)
    shares.grant(project, "alice@example.com", LEVEL_MANAGE, actor="bob@example.com")
    assert shares.level(project, "alice@example.com") == LEVEL_MANAGE
    shared = await auth_client.post(
        "/v1/scheduled-tasks", json=_create_body(project_id=bobs), headers=_headers()
    )
    assert shared.status_code == 404, shared.text
    # Names are resolved by the client through the projects API, not here.
    by_name = await auth_client.post(
        "/v1/scheduled-tasks", json=_create_body(project_name="mine"), headers=_headers()
    )
    assert by_name.status_code == 422, by_name.text

    created = await auth_client.post(
        "/v1/scheduled-tasks", json=_create_body(project_id=mine), headers=_headers()
    )
    assert created.status_code == 200, created.text
    assert created.json()["project_id"] == mine
    # Stored by id, so renaming the project keeps the task filed in it.
    renamed = await auth_client.patch(
        f"/v1/projects/{mine}", json={"name": "renamed"}, headers=_headers()
    )
    assert renamed.status_code == 200, renamed.text
    got = await auth_client.get(f"/v1/scheduled-tasks/{created.json()['id']}", headers=_headers())
    assert got.json()["project_id"] == mine


async def test_update_moves_and_clears_the_task_project(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    _make_user(db_uri)
    _make_user(db_uri, "bob@example.com")
    first = await _make_project(auth_client, "first")
    second = await _make_project(auth_client, "second")
    bobs = await _make_project(auth_client, "bob's", owner="bob@example.com")
    created = (
        await auth_client.post(
            "/v1/scheduled-tasks", json=_create_body(project_id=first), headers=_headers()
        )
    ).json()
    task_url = f"/v1/scheduled-tasks/{created['id']}"

    moved = await auth_client.patch(task_url, json={"project_id": second}, headers=_headers())
    assert moved.status_code == 200, moved.text
    assert moved.json()["project_id"] == second
    renamed = await auth_client.patch(task_url, json={"name": "renamed"}, headers=_headers())
    assert renamed.json()["project_id"] == second

    for rejected_id in (bobs, ""):
        rejected = await auth_client.patch(
            task_url, json={"project_id": rejected_id}, headers=_headers()
        )
        assert rejected.status_code == 404, rejected.text
    assert (await auth_client.get(task_url, headers=_headers())).json()["project_id"] == second

    cleared = await auth_client.patch(task_url, json={"project_id": None}, headers=_headers())
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["project_id"] is None


async def test_task_projects_are_refused_without_a_project_store(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    mock_llm: ControllableMockClient,
) -> None:
    app = _build_app(db_uri, tmp_path, projects=False)
    _make_user(db_uri)
    _register_host(app, "4b653f6031f35d168cc0b37caa1306d1", "alice@example.com")
    async with _serve(app, mock_llm, tmp_path) as client:
        info = (await client.get("/v1/info", headers=_headers())).json()
        assert info["scheduled_task_projects"] is False
        filed = await client.post(
            "/v1/scheduled-tasks", json=_create_body(project_id="p" * 32), headers=_headers()
        )
        assert filed.status_code == 404, filed.text
        created = await client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
        assert created.status_code == 200, created.text
        task_url = f"/v1/scheduled-tasks/{created.json()['id']}"
        moved = await client.patch(task_url, json={"project_id": "p" * 32}, headers=_headers())
        assert moved.status_code == 404, moved.text


@pytest.mark.parametrize("factory_enabled", [False, True])
@pytest.mark.parametrize("route", ["list", "get", "inbox"])
async def test_single_user_task_projects_are_the_projects_api_projects(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    mock_llm: ControllableMockClient,
    factory_enabled: bool,
    route: str,
) -> None:
    """The local runtime's projects belong to "local", though its tasks store no owner."""
    app = _build_app(db_uri, tmp_path, local_single_user=True)
    body = _create_body()
    del body["workspace"]
    del body["host_id"]
    async with _serve(app, mock_llm, tmp_path) as client:
        existing = (await client.post("/v1/projects", json={"name": "existing"})).json()
        by_id = await client.post(
            "/v1/scheduled-tasks", json={**body, "project_id": existing["id"]}
        )
        assert by_id.status_code == 200, by_id.text
        assert by_id.json()["project_id"] == existing["id"]
        assert SqlAlchemyProjectStore(db_uri).get(existing["id"], user_id="local") is not None
        task_id = by_id.json()["id"]
        SqlAlchemyScheduledTaskStore(db_uri).create_run(
            run_id=uuid.uuid4().hex,
            scheduled_task_id=task_id,
            status="failed",
            scheduled_at=100,
            error_code="host_offline",
        )
        if factory_enabled:
            _turn_factory_on(db_uri, existing["id"], owner="local")
        app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory"})
        base = "/v1/scheduled-tasks"
        path = base if route == "list" else f"{base}/{task_id if route == 'get' else 'inbox'}"
        response = await client.get(
            path, headers={RUNNER_TUNNEL_TOKEN_HEADER: "older-runner-token"}
        )
        assert response.status_code == (
            {"list": 200, "get": 404, "inbox": 403}[route] if factory_enabled else 200
        ), response.text
        if route == "list":
            assert [task["id"] for task in response.json()["scheduled_tasks"]] == (
                [] if factory_enabled else [task_id]
            )
        elif not factory_enabled:
            if route == "get":
                assert response.json()["id"] == task_id
            else:
                assert [item["task_id"] for item in response.json()["data"]] == [task_id]


async def test_create_rejects_unsupported_public_fields(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    _make_user(db_uri)
    resp = await auth_client.post(
        "/v1/scheduled-tasks",
        json=_create_body(base_branch="main", execution_target="managed_sandbox"),
        headers=_headers(),
    )
    assert resp.status_code == 422, resp.text


async def test_update_changes_fields_and_validates_rrule(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    _make_user(db_uri)
    created = (
        await auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    ).json()
    task_id = created["id"]

    # Valid partial update.
    patched = await auth_client.patch(
        f"/v1/scheduled-tasks/{task_id}",
        json={"name": "renamed", "state": "paused", "notifications": False},
        headers=_headers(),
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["name"] == "renamed"
    assert patched.json()["state"] == "paused"
    assert patched.json()["notifications"] is False

    # Invalid rrule on update is a 400.
    bad = await auth_client.patch(
        f"/v1/scheduled-tasks/{task_id}",
        json={"rrule": "FREQ=SECONDLY"},
        headers=_headers(),
    )
    assert bad.status_code == 400, bad.text

    # Deletion is a DELETE operation, not an arbitrary PATCH state.
    deleted_state = await auth_client.patch(
        f"/v1/scheduled-tasks/{task_id}",
        json={"state": "deleted"},
        headers=_headers(),
    )
    assert deleted_state.status_code == 422, deleted_state.text


async def test_update_switches_the_bound_agent(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    """PATCH ``agent_id`` rebinds a task to a different harness.

    An existing automation must be switchable in place — the alternative is
    recreating it, which loses the task id and its run history.
    """
    from omnigent.native.native_coding_agents import CODEX_NATIVE_AGENT_NAME

    _make_user(db_uri)
    created = (
        await auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    ).json()
    task_id = created["id"]
    assert created["agent_id"] == builtin_agent_id(CLAUDE_NATIVE_AGENT_NAME)

    target = builtin_agent_id(CODEX_NATIVE_AGENT_NAME)
    patched = await auth_client.patch(
        f"/v1/scheduled-tasks/{task_id}",
        json={"agent_id": target},
        headers=_headers(),
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["agent_id"] == target
    # Same task row, not a recreate.
    assert patched.json()["id"] == task_id

    got = await auth_client.get(f"/v1/scheduled-tasks/{task_id}", headers=_headers())
    assert got.json()["agent_id"] == target


async def test_update_agent_switch_clears_the_old_harnesss_settings(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    """A switch drops per-agent settings the new harness can't use.

    ``permission_mode`` is a Claude-only flag and a model id is provider-bound,
    so carrying them onto a codex task would break the fire with an unknown
    ``--permission-mode`` / a model its CLI has never heard of.
    """
    from omnigent.native.native_coding_agents import CODEX_NATIVE_AGENT_NAME

    _make_user(db_uri)
    created = (
        await auth_client.post(
            "/v1/scheduled-tasks",
            json=_create_body(
                permission_mode="bypassPermissions",
                model_override="databricks-claude-sonnet-4-6",
                reasoning_effort="high",
            ),
            headers=_headers(),
        )
    ).json()
    task_id = created["id"]
    assert created["permission_mode"] == "bypassPermissions"

    patched = await auth_client.patch(
        f"/v1/scheduled-tasks/{task_id}",
        json={"agent_id": builtin_agent_id(CODEX_NATIVE_AGENT_NAME)},
        headers=_headers(),
    )
    assert patched.status_code == 200, patched.text
    got = (await auth_client.get(f"/v1/scheduled-tasks/{task_id}", headers=_headers())).json()
    assert got["permission_mode"] is None
    assert got["model_override"] is None
    assert got["reasoning_effort"] is None


async def test_update_agent_switch_revalidates_workspace_against_the_new_agent(
    auth_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A switch re-checks the pinned workspace against the TARGET agent.

    The ``os_env`` boundary is per-agent, so a workspace validated for the old
    harness proves nothing about the new one. The autouse fixture stubs the
    validator, so capture the agent it receives to pin down WHICH agent the
    boundary check runs against — asserting a 200 alone would pass even if the
    route kept checking the old agent.
    """
    from omnigent.native.native_coding_agents import CODEX_NATIVE_AGENT_NAME

    _make_user(db_uri)
    created = (
        await auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    ).json()

    seen: list[str] = []

    async def _recording_validate(**kwargs: object) -> str:
        agent = kwargs["agent"]
        seen.append(getattr(agent, "id", ""))
        workspace = kwargs["workspace"]
        assert isinstance(workspace, str)
        return workspace

    monkeypatch.setattr(
        scheduled_tasks_routes, "validate_existing_host_workspace", _recording_validate
    )

    target = builtin_agent_id(CODEX_NATIVE_AGENT_NAME)
    patched = await auth_client.patch(
        f"/v1/scheduled-tasks/{created['id']}",
        json={"agent_id": target},
        headers=_headers(),
    )
    assert patched.status_code == 200, patched.text
    # Ran once, against the agent being switched TO — not the one being left.
    assert seen == [target], seen


async def test_update_agent_switch_keeps_settings_resent_in_the_same_patch(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    """Settings sent alongside a switch are kept and gated on the NEW agent."""
    from omnigent.native.native_coding_agents import CODEX_NATIVE_AGENT_NAME

    _make_user(db_uri)
    created = (
        await auth_client.post(
            "/v1/scheduled-tasks",
            json=_create_body(agent_id=builtin_agent_id(CODEX_NATIVE_AGENT_NAME)),
            headers=_headers(),
        )
    ).json()

    patched = await auth_client.patch(
        f"/v1/scheduled-tasks/{created['id']}",
        json={
            "agent_id": builtin_agent_id(CLAUDE_NATIVE_AGENT_NAME),
            "permission_mode": "acceptEdits",
        },
        headers=_headers(),
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["permission_mode"] == "acceptEdits"


async def test_update_agent_switch_gates_permission_mode_on_the_new_agent(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    """A Claude-only mode sent with a switch to codex is rejected, not persisted."""
    from omnigent.native.native_coding_agents import CODEX_NATIVE_AGENT_NAME

    _make_user(db_uri)
    created = (
        await auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    ).json()

    resp = await auth_client.patch(
        f"/v1/scheduled-tasks/{created['id']}",
        json={
            "agent_id": builtin_agent_id(CODEX_NATIVE_AGENT_NAME),
            "permission_mode": "acceptEdits",
        },
        headers=_headers(),
    )
    assert resp.status_code == 400, resp.text
    assert "permission_mode" in resp.text
    # Rejected before any write: the task keeps its original agent.
    got = await auth_client.get(f"/v1/scheduled-tasks/{created['id']}", headers=_headers())
    assert got.json()["agent_id"] == builtin_agent_id(CLAUDE_NATIVE_AGENT_NAME)


async def test_update_rejects_unknown_agent(auth_client: httpx.AsyncClient, db_uri: str) -> None:
    """Switching to a nonexistent agent 404s instead of persisting a dead binding."""
    _make_user(db_uri)
    created = (
        await auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    ).json()

    resp = await auth_client.patch(
        f"/v1/scheduled-tasks/{created['id']}",
        json={"agent_id": "ag_does_not_exist"},
        headers=_headers(),
    )
    assert resp.status_code == 404, resp.text


async def test_update_rejects_null_agent(auth_client: httpx.AsyncClient, db_uri: str) -> None:
    """A task must always have an agent — an explicit null is a 422, not a no-op."""
    _make_user(db_uri)
    created = (
        await auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    ).json()

    resp = await auth_client.patch(
        f"/v1/scheduled-tasks/{created['id']}",
        json={"agent_id": None},
        headers=_headers(),
    )
    assert resp.status_code == 422, resp.text


async def test_create_rejects_permission_mode_for_non_claude_agent(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    """Claude's permission vocabulary cannot be saved on a Codex agent."""
    from omnigent.native.native_coding_agents import CODEX_NATIVE_AGENT_NAME

    _make_user(db_uri)
    resp = await auth_client.post(
        "/v1/scheduled-tasks",
        json=_create_body(
            agent_id=builtin_agent_id(CODEX_NATIVE_AGENT_NAME),
            permission_mode="acceptEdits",
        ),
        headers=_headers(),
    )
    assert resp.status_code == 400, resp.text
    assert "permission_mode" in resp.text


async def test_update_clears_permission_mode_with_explicit_null(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    """PATCH ``permission_mode: null`` clears a previously-set mode end-to-end.

    The edit dialog resets the control to Default by sending an explicit null,
    so a task launched with ``bypassPermissions`` must actually revert to the
    agent default (not silently keep the dangerous mode). Asserts the PERSISTED
    value via a read-back, not just the response.
    """
    _make_user(db_uri)
    created = (
        await auth_client.post(
            "/v1/scheduled-tasks",
            json=_create_body(permission_mode="bypassPermissions"),
            headers=_headers(),
        )
    ).json()
    task_id = created["id"]
    assert created["permission_mode"] == "bypassPermissions"

    patched = await auth_client.patch(
        f"/v1/scheduled-tasks/{task_id}",
        json={"permission_mode": None},
        headers=_headers(),
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["permission_mode"] is None

    got = await auth_client.get(f"/v1/scheduled-tasks/{task_id}", headers=_headers())
    assert got.json()["permission_mode"] is None


@pytest.mark.parametrize("include_agent_id", [False, True], ids=["omitted-agent", "same-agent"])
async def test_update_omitting_permission_mode_leaves_it_unchanged(
    auth_client: httpx.AsyncClient, db_uri: str, include_agent_id: bool
) -> None:
    """Omitting permission_mode retains the override when the agent does not change."""
    _make_user(db_uri)
    created = (
        await auth_client.post(
            "/v1/scheduled-tasks",
            json=_create_body(permission_mode="acceptEdits"),
            headers=_headers(),
        )
    ).json()
    task_id = created["id"]

    fields = {"name": "renamed"}
    if include_agent_id:
        fields["agent_id"] = created["agent_id"]
    patched = await auth_client.patch(
        f"/v1/scheduled-tasks/{task_id}",
        json=fields,
        headers=_headers(),
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["permission_mode"] == "acceptEdits"
    got = await auth_client.get(f"/v1/scheduled-tasks/{task_id}", headers=_headers())
    assert got.json()["agent_id"] == created["agent_id"]
    assert got.json()["permission_mode"] == "acceptEdits"


async def test_update_rejects_invalid_model_override(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    _make_user(db_uri)
    created = (
        await auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    ).json()

    bad = await auth_client.patch(
        f"/v1/scheduled-tasks/{created['id']}",
        json={"model_override": "--danger"},
        headers=_headers(),
    )
    assert bad.status_code == 400, bad.text


async def test_update_rejects_invalid_reasoning_effort(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    _make_user(db_uri)
    created = (
        await auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    ).json()

    bad = await auth_client.patch(
        f"/v1/scheduled-tasks/{created['id']}",
        json={"reasoning_effort": "extreme"},
        headers=_headers(),
    )
    assert bad.status_code == 400, bad.text


@pytest.mark.parametrize("claimed", [False, True])
@pytest.mark.parametrize("shared", [False, True])
async def test_delete_removes_task(
    auth_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    claimed: bool,
    shared: bool,
) -> None:
    from omnigent.db.db_models import current_workspace_id
    from omnigent.server.auth import LEVEL_READ
    from omnigent.server.scheduled.schedule import continued_sandbox_host_id
    from omnigent.stores.conversation_store import SCHEDULED_TASK_ORIGIN_LABEL_KEY
    from omnigent.stores.host_store import HostStore

    _make_user(db_uri)
    created = (
        await auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    ).json()
    task_id = created["id"]
    store = SqlAlchemyScheduledTaskStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    _make_user(db_uri, "bob@example.com")
    permissions.grant_for_scheduled_task("bob@example.com", task_id, LEVEL_READ)
    if claimed:
        task = store.get(task_id)
        from omnigent.server.scheduled.schedule import next_scheduled_time

        assert store.initialize_next_run_at(task, next_scheduled_time(task, task.created_at))
        task = store.get(task_id)
        assert task is not None and task.next_run_at is not None
        assert (
            store.claim_scheduled_run(
                task,
                now=task.next_run_at,
                next_run_at=task.next_run_at + 3600,
                host_id=task.host_id,
                lease_seconds=120,
            )
            is not None
        )

    hosts = HostStore(db_uri)
    host_id = continued_sandbox_host_id(task_id, current_workspace_id())
    hosts.register_managed_host(
        host_id=host_id,
        name="automation",
        user_id="alice@example.com",
        token="retained",
        provider="modal",
        sandbox_id="retained",
        token_expires_at=2_000_000_000,
    )
    hosts.upsert_on_connect(host_id=host_id, name="automation", user_id="alice@example.com")
    conversations = SqlAlchemyConversationStore(db_uri)
    session = conversations.create_conversation(
        host_id=host_id, workspace="/work", labels={SCHEDULED_TASK_ORIGIN_LABEL_KEY: task_id}
    )
    if shared:
        peer = conversations.create_conversation(host_id=host_id, workspace="/work")
        conversations.update_conversation(peer.id, archived=True)
    assert await conversations.delete_conversation(session.id)
    assert hosts.get_host(host_id).status == "online"

    delete_grants = SqlAlchemyPermissionStore.delete_for_scheduled_task
    task_at_grant_delete: list[Any] = []

    def record_task_then_delete(self: SqlAlchemyPermissionStore, scheduled_task_id: str) -> int:
        task_at_grant_delete.append(store.get(scheduled_task_id))
        return delete_grants(self, scheduled_task_id)

    monkeypatch.setattr(
        SqlAlchemyPermissionStore, "delete_for_scheduled_task", record_task_then_delete
    )
    store.update(task_id, session_mode="continue", session_id=session.id)
    auth_client._transport.app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "factory"}
    )
    deleted = await auth_client.delete(
        f"/v1/scheduled-tasks/{task_id}", headers=_agent_headers(db_uri)
    )
    assert deleted.status_code == 200, deleted.text
    # The grants go only once the task is deleted, so a racing grant is refused.
    [task_then] = task_at_grant_delete
    assert task_then is None or task_then.state == "deleted"
    assert permissions.list_for_scheduled_task(task_id) == ([], None)
    retained_host = hosts.get_host(host_id, include_deleted=True)
    assert retained_host is not None
    assert (retained_host.deleted_at is None) is shared
    if shared:
        assert retained_host.status == "online"
        assert conversations.get_conversation(peer.id).host_id == host_id
    else:
        assert retained_host.sandbox_id == "retained"
        assert hosts.resolve_launch_token(host_id, "retained") is None

    got = await auth_client.get(f"/v1/scheduled-tasks/{task_id}", headers=_headers())
    assert got.status_code == 404
    listed = await auth_client.get("/v1/scheduled-tasks", headers=_headers())
    assert listed.json()["scheduled_tasks"] == []
    if claimed:
        assert store.get(task_id).state == "deleted"
        assert len(store.list_runs(task_id)[0]) == 1
        for method, suffix, body in [
            ("get", "/runs", None),
            ("post", "/run", None),
            ("patch", "", {"state": "active"}),
            ("delete", "", None),
        ]:
            response = await auth_client.request(
                method,
                f"/v1/scheduled-tasks/{task_id}{suffix}",
                headers=_headers(),
                json=body,
            )
            assert response.status_code == 404


async def test_delete_cleanup_failure_still_returns_success_off_event_loop(
    auth_client,
    auth_app,
    db_uri,
    monkeypatch,
):
    import threading

    created = (
        await auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    ).json()
    request_thread = threading.get_ident()
    cleanup_threads = []

    def fail_cleanup(self, task_id, *, after=None):
        cleanup_threads.append(threading.get_ident())
        raise RuntimeError("cleanup interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(SqlAlchemyScheduledTaskStore, "_purge_deleted_task_page", fail_cleanup)
        response = await auth_client.delete(
            f"/v1/scheduled-tasks/{created['id']}", headers=_headers()
        )
    assert response.status_code == 200, response.text
    assert cleanup_threads and request_thread not in cleanup_threads
    assert auth_app.state.scheduled_task_scheduler.job_count == 0
    assert (
        await auth_client.get(f"/v1/scheduled-tasks/{created['id']}", headers=_headers())
    ).status_code == 404
    store = SqlAlchemyScheduledTaskStore(db_uri)
    assert store.get(created["id"]).state == "deleted"
    store.purge_deleted_tasks()
    assert store.get(created["id"]) is None


@pytest.mark.parametrize("task_deleted", [False, True])
@pytest.mark.parametrize("cancelled", [False, True])
async def test_update_writes_off_the_event_loop_and_a_cancel_waits_for_it(
    auth_client, auth_app, db_uri, monkeypatch, cancelled, task_deleted
):
    import threading

    created = (
        await auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    ).json()
    scheduler = auth_app.state.scheduled_task_scheduler
    assert scheduler.next_run_at(created["id"]) is not None
    request_thread = threading.get_ident()
    update = SqlAlchemyScheduledTaskStore.update
    writing, release = threading.Event(), threading.Event()
    write_threads: list[int] = []

    def slow_update(self, scheduled_task_id, **kwargs):
        write_threads.append(threading.get_ident())
        writing.set()
        assert release.wait(15)
        if task_deleted:
            # Deleted while the request switched its agent, so the update finds no task.
            self.delete(scheduled_task_id)
        return update(self, scheduled_task_id, **kwargs)

    copy_id = uuid.uuid4().hex
    deleted_agents: list[str] = []
    deleting, finish_delete = threading.Event(), threading.Event()

    def delete_copy(self, agent_id):
        if cancelled:
            deleting.set()
            assert finish_delete.wait(15)
        deleted_agents.append(agent_id)

    # Stands in for another user's agent, which binding copies for the task.
    monkeypatch.setattr(
        scheduled_tasks_routes, "agent_for_user", lambda *args: SimpleNamespace(id=copy_id)
    )
    monkeypatch.setattr(SqlAlchemyAgentStore, "delete", delete_copy)
    monkeypatch.setattr(SqlAlchemyScheduledTaskStore, "update", slow_update)
    pending = asyncio.ensure_future(
        auth_client.patch(
            f"/v1/scheduled-tasks/{created['id']}",
            json={"agent_id": builtin_agent_id(CODEX_NATIVE_AGENT_NAME), "state": "paused"},
            headers=_headers(),
        )
    )
    try:
        assert await asyncio.to_thread(writing.wait, 15)
        if cancelled:
            # As when the client disconnects: the request waits for the write.
            pending.cancel()
            await asyncio.wait([pending], timeout=0.5)
            assert not pending.done()
    finally:
        release.set()
    if cancelled:
        try:
            if task_deleted:
                assert await asyncio.to_thread(deleting.wait, 15)
                pending.cancel()
                await asyncio.wait([pending], timeout=0.1)
                assert not pending.done()
        finally:
            finish_delete.set()
        with pytest.raises(asyncio.CancelledError):
            await pending
    else:
        assert (await pending).status_code == (404 if task_deleted else 200)
    assert write_threads and request_thread not in write_threads
    # A cancelled request still finishes what follows the write.
    saved = SqlAlchemyScheduledTaskStore(db_uri).get(created["id"])
    if task_deleted:
        assert saved is None
        assert deleted_agents == [copy_id]
    else:
        assert (saved.agent_id, saved.state) == (copy_id, "paused")
        assert deleted_agents == []
        assert scheduler.next_run_at(created["id"]) is None


async def test_cancelling_an_update_waiting_for_the_registration_lock_keeps_no_copy(
    auth_client, auth_app, monkeypatch
):
    """A cancellation while an update waits for the task lock releases its copy.

    An agent-switching update binds its owned agent copy before it waits for
    the task's registration lock, which a concurrent mutation can hold. The
    waiting update's cancellation must not leak that copy; the copy of an
    update that succeeds is kept.
    """
    created = (
        await auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    ).json()
    store = auth_app.state.scheduled_task_store
    original_update = store.update
    writing, release = threading.Event(), threading.Event()
    bound = threading.Event()
    copy_ids: list[str] = []
    deleted_agents: list[str] = []

    def slow_update(scheduled_task_id, **kwargs):
        writing.set()
        assert release.wait(15)
        return original_update(scheduled_task_id, **kwargs)

    def fake_agent_for_user(*args):
        copy_ids.append(uuid.uuid4().hex)
        bound.set()
        return SimpleNamespace(id=copy_ids[-1])

    def delete_copy(self, agent_id):
        deleted_agents.append(agent_id)

    monkeypatch.setattr(scheduled_tasks_routes, "agent_for_user", fake_agent_for_user)
    monkeypatch.setattr(SqlAlchemyAgentStore, "delete", delete_copy)
    monkeypatch.setattr(store, "update", slow_update)
    # A first edit holds the task's registration lock inside its parked write.
    holder = asyncio.ensure_future(
        auth_client.patch(
            f"/v1/scheduled-tasks/{created['id']}",
            json={"state": "paused"},
            headers=_headers(),
        )
    )
    try:
        assert await asyncio.to_thread(writing.wait, 15)
        # The agent-switching edit binds its copy, then waits for the lock.
        waiting = asyncio.ensure_future(
            auth_client.patch(
                f"/v1/scheduled-tasks/{created['id']}",
                json={"agent_id": builtin_agent_id(CODEX_NATIVE_AGENT_NAME)},
                headers=_headers(),
            )
        )
        assert await asyncio.to_thread(bound.wait, 15)
        for _ in range(50):
            await asyncio.sleep(0)
        assert not waiting.done()
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
    finally:
        release.set()
    assert (await holder).status_code == 200, (await holder).text
    # The cancelled edit's bound copy was released; the task kept its agent.
    assert deleted_agents == copy_ids
    saved = store.get(created["id"])
    assert saved.agent_id not in copy_ids
    assert saved.state == "paused"


@pytest.mark.parametrize("operation", ["create", "update"])
async def test_schedule_search_failure_returns_400_and_rolls_back(
    auth_client,
    auth_app,
    db_uri,
    monkeypatch,
    operation,
):
    from omnigent.server.scheduled.rrule import RRuleSearchError
    from omnigent.stores.scheduled_task_store import sqlalchemy_store

    store = auth_app.state.scheduled_task_scheduler._store
    store.configure_dispatch(True)
    existing = None
    if operation == "update":
        created = (
            await auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
        ).json()
        existing = store.get(created["id"])

    def fail_actual_schedule(*args):
        raise RRuleSearchError("search budget exceeded")

    monkeypatch.setattr(sqlalchemy_store, "next_scheduled_time", fail_actual_schedule)
    with capture_debug_rows("server") as rows:
        if operation == "create":
            response = await auth_client.post(
                "/v1/scheduled-tasks", json=_create_body(), headers=_headers()
            )
        else:
            response = await auth_client.patch(
                f"/v1/scheduled-tasks/{existing.id}",
                json={"rrule": "FREQ=DAILY;BYHOUR=12"},
                headers=_headers(),
            )
    assert not any(row["event_name"] == "scheduled_task_created" for row in rows)
    assert response.status_code == 400, response.text
    assert "Could not calculate the next run time for this schedule." in response.text
    expected_outcome = (
        "The task was not created." if operation == "create" else "Your changes were not saved."
    )
    assert expected_outcome in response.text
    if existing is None:
        assert store.list() == []
    else:
        assert store.get(existing.id) == existing


async def test_other_users_task_is_not_visible(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    _make_user(db_uri, "alice@example.com")
    _make_user(db_uri, "bob@example.com")
    created = (
        await auth_client.post(
            "/v1/scheduled-tasks", json=_create_body(), headers=_headers("alice@example.com")
        )
    ).json()
    task_id = created["id"]

    # Bob cannot see or fetch Alice's task.
    got = await auth_client.get(
        f"/v1/scheduled-tasks/{task_id}", headers=_headers("bob@example.com")
    )
    assert got.status_code == 404
    listed = await auth_client.get("/v1/scheduled-tasks", headers=_headers("bob@example.com"))
    assert listed.json()["scheduled_tasks"] == []

    # A team's task is no person's, its creator's included.
    import sqlalchemy as sa

    from omnigent.db.db_models import SqlScheduledTask
    from omnigent.db.utils import get_or_create_engine

    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            sa.update(SqlScheduledTask)
            .where(SqlScheduledTask.id == task_id)
            .values(owner_team="team")
        )
    path = f"/v1/scheduled-tasks/{task_id}"
    for user in ("alice@example.com", "bob@example.com"):
        for method, route in (("GET", path), ("GET", f"{path}/runs"), ("POST", f"{path}/run")):
            response = await auth_client.request(method, route, headers=_headers(user))
            assert response.status_code == 404, (user, route, response.text)
        listed = await auth_client.get("/v1/scheduled-tasks", headers=_headers(user))
        assert listed.json()["scheduled_tasks"] == []


_INVALID_TIMEZONES = ["Not/A_Timezone", "", "../UTC", "America"]


@pytest.mark.parametrize("tz", _INVALID_TIMEZONES)
async def test_create_rejects_invalid_timezone(
    auth_client: httpx.AsyncClient, db_uri: str, tz: str
) -> None:
    _make_user(db_uri)
    resp = await auth_client.post(
        "/v1/scheduled-tasks",
        json=_create_body(timezone=tz),
        headers=_headers(),
    )
    assert resp.status_code == 400, resp.text


@pytest.mark.parametrize("tz", _INVALID_TIMEZONES)
async def test_update_rejects_invalid_timezone(
    auth_client: httpx.AsyncClient, db_uri: str, tz: str
) -> None:
    _make_user(db_uri)
    created = (
        await auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    ).json()
    task_id = created["id"]

    bad = await auth_client.patch(
        f"/v1/scheduled-tasks/{task_id}",
        json={"timezone": tz},
        headers=_headers(),
    )
    assert bad.status_code == 400, bad.text


async def test_create_keeps_utc_unless_the_owners_recorded_zone_is_requested(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    _make_user(db_uri, "alice@example.com")
    _make_user(db_uri, "bob@example.com")
    unzoned = {
        key: value
        for key, value in _create_body().items()
        if key not in ("timezone", "host_id", "workspace")
    }

    async def create(email: str, body: dict[str, object]) -> dict[str, object]:
        resp = await auth_client.post("/v1/scheduled-tasks", json=body, headers=_headers(email))
        assert resp.status_code == 200, resp.text
        return resp.json()

    assert (await create("alice@example.com", unzoned))["timezone"] == "UTC"
    recorded = await auth_client.put(
        "/v1/scheduled-tasks/default-timezone",
        json={"timezone": "America/Chicago"},
        headers=_headers("alice@example.com"),
    )
    assert recorded.status_code == 200, recorded.text
    assert recorded.json() == {"timezone": "America/Chicago"}

    assert (await create("alice@example.com", unzoned))["timezone"] == "UTC"
    task = await create("alice@example.com", {**unzoned, "timezone": None})
    assert task["timezone"] == "America/Chicago"
    next_run = datetime.fromisoformat(str(task["next_run_at"]))
    assert next_run.astimezone(ZoneInfo("America/Chicago")).hour == 9
    assert (await create("bob@example.com", unzoned))["timezone"] == "UTC"
    assert (await create("bob@example.com", {**unzoned, "timezone": None}))["timezone"] == "UTC"

    changed = await auth_client.put(
        "/v1/scheduled-tasks/default-timezone",
        json={"timezone": "Asia/Tokyo"},
        headers=_headers("alice@example.com"),
    )
    assert changed.status_code == 200, changed.text
    retained = await auth_client.get(
        f"/v1/scheduled-tasks/{task['id']}", headers=_headers("alice@example.com")
    )
    assert retained.status_code == 200, retained.text
    assert retained.json()["timezone"] == "America/Chicago"
    assert retained.json()["next_run_at"] == task["next_run_at"]


async def test_set_default_timezone_reports_unsupported_store(
    auth_client: httpx.AsyncClient,
    auth_app: FastAPI,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _make_user(db_uri)
    monkeypatch.setattr(
        auth_app.state.scheduled_task_store,
        "set_default_timezone",
        Mock(side_effect=NotImplementedError("preferences unsupported")),
    )

    response = await auth_client.put(
        "/v1/scheduled-tasks/default-timezone",
        json={"timezone": "America/Chicago"},
        headers=_headers(),
    )

    assert response.status_code == 501, response.text
    assert response.json() == {"detail": "default timezone is not supported"}


@pytest.mark.parametrize("tz", _INVALID_TIMEZONES)
async def test_set_default_timezone_rejects_invalid_timezone(
    auth_client: httpx.AsyncClient, db_uri: str, tz: str
) -> None:
    _make_user(db_uri)
    resp = await auth_client.put(
        "/v1/scheduled-tasks/default-timezone",
        json={"timezone": tz},
        headers=_headers(),
    )
    assert resp.status_code == 400, resp.text


async def test_scheduler_synced_on_create_and_delete(
    auth_client: httpx.AsyncClient, auth_app: FastAPI, db_uri: str
) -> None:
    _make_user(db_uri)
    scheduler = auth_app.state.scheduled_task_scheduler
    before = scheduler.job_count

    created = (
        await auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    ).json()
    assert scheduler.job_count == before + 1

    await auth_client.delete(f"/v1/scheduled-tasks/{created['id']}", headers=_headers())
    assert scheduler.job_count == before


# ── GET /v1/scheduled-tasks/{id}/runs (run history) ──────────────────────────


def _seed_run(db_uri: str, task_id: str, run_id: str, **overrides: object) -> None:
    """Seed a run row directly (the sweep/fire path writes these in prod).

    Tests run at the default workspace (no tenant middleware), matching the
    route's read scope.
    """
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import (
        SqlAlchemyScheduledTaskStore,
    )

    store = SqlAlchemyScheduledTaskStore(db_uri)
    kwargs: dict[str, object] = {
        "run_id": run_id,
        "scheduled_task_id": task_id,
        "status": "succeeded",
        "scheduled_at": 1000,
        "conversation_id": "conv_seed",
        "fired_at": 1001,
        "finished_at": 1002,
    }
    kwargs.update(overrides)
    store.create_run(**kwargs)  # type: ignore[arg-type]


async def test_list_runs_returns_history_for_owned_task(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    """An owned task's run history comes back most-recent-first with run fields."""
    _make_user(db_uri)
    created = (
        await auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    ).json()
    task_id = created["id"]

    import uuid

    older_id = uuid.uuid4().hex
    newer_id = uuid.uuid4().hex
    conv_id = uuid.uuid4().hex
    _seed_run(
        db_uri, task_id, older_id, scheduled_at=1000, status="succeeded", conversation_id=conv_id
    )
    _seed_run(
        db_uri,
        task_id,
        newer_id,
        scheduled_at=2000,
        status="failed",
        error="the sandbox did not register within 720 seconds — " + "x" * 2000,
        error_code="incomplete",
        finished_at=2002,
        conversation_id=conv_id,
    )

    resp = await auth_client.get(f"/v1/scheduled-tasks/{task_id}/runs", headers=_headers())
    assert resp.status_code == 200, resp.text
    runs = resp.json()["runs"]
    assert [r["id"] for r in runs] == [newer_id, older_id]  # scheduled_at DESC
    newest = runs[0]
    assert newest["status"] == "failed"
    assert newest["error_code"] == "incomplete"
    assert newest["retry_attempt"] == 0
    assert newest["finished_at"] == 2002
    assert newest["conversation_id"] == conv_id
    assert newest["scheduled_task_id"] == task_id
    # The free-text error reaches the run list only as a capped detail.
    assert "error" not in newest
    detail = newest["error_detail"]
    assert detail.startswith("the sandbox did not register within 720 seconds — ")
    assert len(detail) == 1000
    assert runs[1]["error_detail"] is None
    # The run's session doesn't exist, so it carries no session read state.
    assert newest["conversation_updated_at"] is None
    assert newest["conversation_status"] is None
    assert newest["viewer_last_seen"] is None
    assert newest["viewer_unread"] is None


@pytest.fixture()
def clean_session_read_state() -> Iterator[None]:
    """Clear the module-level session read-state cache around a test."""
    from omnigent.server.routes._sessions import helpers

    helpers._read_last_seen.clear()
    helpers._read_explicit_unread.clear()
    yield
    helpers._read_last_seen.clear()
    helpers._read_explicit_unread.clear()


@pytest.mark.usefixtures("clean_session_read_state")
async def test_list_runs_includes_conversation_read_state_fields(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    """Run rows include batched conversation read-state fields; skipped runs get nulls.

    The ``/runs`` endpoint enriches each run that has a ``conversation_id`` with
    ``conversation_updated_at``, ``conversation_status``, and ``viewer_unread``
    so the frontend can compute the unread dot without per-row session GETs.
    Runs with no conversation (skipped/failed host-less) get null for all three.
    """
    import time
    import uuid

    from omnigent.runtime import pending_elicitations
    from omnigent.stores.conversation_store import (
        RUNNER_LIVENESS_TTL_S,
        SCHEDULED_TASK_RUN_LABEL_KEY,
    )
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    _make_user(db_uri)
    created = (
        await auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    ).json()
    task_id = created["id"]

    from omnigent.server.routes._sessions.helpers import _set_read_state

    # Create a real conversation in the store so the batch-fetch can hydrate it.
    conv_store = SqlAlchemyConversationStore(db_uri)
    conv = conv_store.create_conversation(conversation_id=uuid.uuid4().hex)
    conv_store.set_session_live_status(conv.id, "idle")
    conv_store.set_session_usage(conv.id, {"total_cost_usd": 1.234})
    _set_read_state("alice@example.com", conv.id, conv.updated_at - 1, True)
    # A known session the viewer saw but never flagged, waiting on its harness.
    waiting = conv_store.create_conversation(conversation_id=uuid.uuid4().hex)
    conv_store.set_session_live_status(waiting.id, "waiting")
    conv_store.set_pending_elicitation_count(waiting.id, 2)
    runner_id = f"runner_{uuid.uuid4().hex}"
    conv_store.set_runner_id(waiting.id, runner_id)
    conv_store.touch_runner_liveness([runner_id], now=int(time.time()))
    _set_read_state("alice@example.com", waiting.id, 1_700_000_100, False)

    in_process = conv_store.create_conversation(conversation_id=uuid.uuid4().hex)
    elicitation_id = uuid.uuid4().hex
    pending_elicitations.record_publish(
        in_process.id,
        {"type": "response.elicitation_request", "elicitation_id": elicitation_id},
    )
    in_process_run_id = uuid.uuid4().hex
    _seed_run(
        db_uri,
        task_id,
        in_process_run_id,
        scheduled_at=1600,
        status="running",
        conversation_id=in_process.id,
    )

    succeeded_id = uuid.uuid4().hex
    running_id = uuid.uuid4().hex
    skipped_id = uuid.uuid4().hex
    _seed_run(
        db_uri,
        task_id,
        succeeded_id,
        scheduled_at=1000,
        status="succeeded",
        conversation_id=conv.id,
    )
    _seed_run(
        db_uri,
        task_id,
        running_id,
        scheduled_at=1500,
        status="running",
        conversation_id=waiting.id,
    )
    _seed_run(
        db_uri,
        task_id,
        skipped_id,
        scheduled_at=2000,
        status="skipped",
        error_code="no_online_host",
        conversation_id=None,
    )

    resp = await auth_client.get(f"/v1/scheduled-tasks/{task_id}/runs", headers=_headers())
    assert resp.status_code == 200, resp.text
    runs = {r["id"]: r for r in resp.json()["runs"]}

    # The succeeded run with a real conversation gets enriched fields.
    succ = runs[succeeded_id]
    assert succ["conversation_updated_at"] == conv_store.get_conversation(conv.id).updated_at
    assert succ["conversation_status"] == "idle"
    assert succ["viewer_last_seen"] == conv.updated_at - 1
    assert succ["viewer_unread"] is True
    assert succ["session_cost_usd"] == 1.234
    assert succ["conversation_pending_approvals"] == 0

    # Status reads as the sessions list reports it ("waiting" is "running"), and
    # an unflagged session is explicitly not unread rather than unknown.
    running = runs[running_id]
    assert running["conversation_status"] == "running"
    assert running["viewer_last_seen"] == 1_700_000_100
    assert running["viewer_unread"] is False
    assert running["session_cost_usd"] is None
    assert running["conversation_pending_approvals"] == 2
    assert runs[in_process_run_id]["conversation_pending_approvals"] == 1
    pending_elicitations.resolve(in_process.id, elicitation_id)

    # The skipped run (no conversation_id) gets null for all three fields.
    skip = runs[skipped_id]
    assert skip["conversation_updated_at"] is None
    assert skip["conversation_status"] is None
    assert skip["viewer_last_seen"] is None
    assert skip["viewer_unread"] is None
    assert skip["session_cost_usd"] is None
    assert skip["conversation_pending_approvals"] == 0

    # Another replica's fresh runner remains actionable; stale/disconnected runners do not.
    now = int(time.time())
    for last_seen, pending in (
        (now - 5, 2),
        (now - RUNNER_LIVENESS_TTL_S - 5, 0),
        (None, 0),
        (now, 2),
    ):
        if last_seen is None:
            conv_store.clear_runner_liveness(runner_id)
        else:
            conv_store.touch_runner_liveness([runner_id], now=last_seen)
        resp = await auth_client.get(f"/v1/scheduled-tasks/{task_id}/runs", headers=_headers())
        assert resp.status_code == 200
        waiting_run = next(row for row in resp.json()["runs"] if row["id"] == running_id)
        assert waiting_run["conversation_pending_approvals"] == pending
        assert (
            conv_store.get_session_activity([waiting.id])[waiting.id].pending_elicitation_count
            == 2
        )

    conv_store.clear_runner_id(waiting.id)
    assert pending_elicitations.count_for(waiting.id) == 0
    resp = await auth_client.get(f"/v1/scheduled-tasks/{task_id}/runs", headers=_headers())
    assert resp.status_code == 200
    waiting_run = next(row for row in resp.json()["runs"] if row["id"] == running_id)
    assert waiting_run["conversation_pending_approvals"] == 0
    assert conv_store.get_session_activity([waiting.id])[waiting.id].pending_elicitation_count == 2

    # Continuing the same session reports its current total on every run, but its
    # live status only on the run the session is attributed to now.
    continued_id = uuid.uuid4().hex
    _seed_run(
        db_uri,
        task_id,
        continued_id,
        scheduled_at=2500,
        status="succeeded",
        conversation_id=conv.id,
    )
    conv_store.set_session_usage(conv.id, {"total_cost_usd": 2.5})
    conv_store.set_session_live_status(conv.id, "running")
    conv_store.set_labels(conv.id, {SCHEDULED_TASK_RUN_LABEL_KEY: continued_id})
    shared_elicitation_id = uuid.uuid4().hex
    pending_elicitations.record_publish(
        conv.id,
        {"type": "response.elicitation_request", "elicitation_id": shared_elicitation_id},
    )
    resp = await auth_client.get(f"/v1/scheduled-tasks/{task_id}/runs", headers=_headers())
    assert resp.status_code == 200
    shared = {row["id"]: row for row in resp.json()["runs"] if row["conversation_id"] == conv.id}
    assert len(shared) == 2
    assert all(row["session_cost_usd"] == 2.5 for row in shared.values())
    assert shared[continued_id]["conversation_status"] == "running"
    assert shared[succeeded_id]["conversation_status"] is None
    assert shared[succeeded_id]["status"] == "succeeded"
    assert shared[continued_id]["conversation_pending_approvals"] == 1
    assert shared[succeeded_id]["conversation_pending_approvals"] == 0
    pending_elicitations.resolve(conv.id, shared_elicitation_id)


@pytest.mark.usefixtures("clean_session_read_state")
async def test_list_runs_reads_the_local_users_read_state(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    mock_llm: ControllableMockClient,
) -> None:
    """On the single-user local runtime, ``viewer_unread`` matches the session list's.

    Session read state is keyed by the raw "local" identity; ``/runs`` must read
    the same key rather than the ``None`` the task-ownership check uses.
    """
    import uuid

    from omnigent.server.routes._sessions.helpers import _set_read_state

    app = _build_app(db_uri, tmp_path, local_single_user=True)
    async with _serve(app, mock_llm, tmp_path) as client:
        created = await client.post(
            "/v1/scheduled-tasks", json=_create_body(host_id=None, workspace=None)
        )
        assert created.status_code == 200, created.text
        task_id = created.json()["id"]
        conv_store = SqlAlchemyConversationStore(db_uri)
        conv = conv_store.create_conversation(conversation_id=uuid.uuid4().hex)
        _seed_run(db_uri, task_id, uuid.uuid4().hex, conversation_id=conv.id)
        _set_read_state("local", conv.id, conv.updated_at - 1, True)

        resp = await client.get(f"/v1/scheduled-tasks/{task_id}/runs")
        assert resp.status_code == 200, resp.text
        assert resp.json()["runs"][0]["viewer_unread"] is True


async def test_list_runs_empty_for_task_with_no_runs(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    """A task that has never fired returns an empty run list (not a 404)."""
    _make_user(db_uri)
    created = (
        await auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    ).json()
    resp = await auth_client.get(f"/v1/scheduled-tasks/{created['id']}/runs", headers=_headers())
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["runs"] == []
    assert body["next_cursor"] is None


async def test_list_runs_cursor_pagination(auth_client: httpx.AsyncClient, db_uri: str) -> None:
    """Paging through runs via ``limit`` + ``after`` yields every run once, in
    order, with a null cursor on the final page."""
    import uuid

    _make_user(db_uri)
    created = (
        await auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    ).json()
    task_id = created["id"]

    total = 25
    # scheduled_at ascending with i so newest-first order is deterministic.
    seeded_newest_first: list[str] = []
    for i in range(total):
        rid = uuid.uuid4().hex
        _seed_run(db_uri, task_id, rid, scheduled_at=1000 + i, conversation_id=uuid.uuid4().hex)
        seeded_newest_first.insert(0, rid)

    collected: list[str] = []
    after: str | None = None
    pages = 0
    while True:
        params = {"limit": 10}
        if after is not None:
            params["after"] = after
        resp = await auth_client.get(
            f"/v1/scheduled-tasks/{task_id}/runs", params=params, headers=_headers()
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        collected.extend(r["id"] for r in body["runs"])
        pages += 1
        after = body["next_cursor"]
        if after is None:
            break
        assert pages < 10, "pagination did not terminate"

    # No gaps, no dupes, correct newest-first order across pages.
    assert collected == seeded_newest_first
    assert len(collected) == total


async def test_list_runs_404_for_nonexistent_task(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    """Runs for an unknown task id 404 (owner-scoped, not enumerable)."""
    _make_user(db_uri)
    resp = await auth_client.get(
        "/v1/scheduled-tasks/ffffffffffffffffffffffffffffffff/runs", headers=_headers()
    )
    assert resp.status_code == 404, resp.text


async def test_list_runs_404_for_nonowned_task(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    """A task owned by another user 404s its runs (no cross-user enumeration)."""
    _make_user(db_uri, "alice@example.com")
    _make_user(db_uri, "bob@example.com")
    created = (
        await auth_client.post(
            "/v1/scheduled-tasks", json=_create_body(), headers=_headers("alice@example.com")
        )
    ).json()
    # Bob asks for Alice's task runs → 404.
    resp = await auth_client.get(
        f"/v1/scheduled-tasks/{created['id']}/runs", headers=_headers("bob@example.com")
    )
    assert resp.status_code == 404, resp.text


def _run_stats_totals(stats: dict[str, Any]) -> dict[str, int]:
    """Each outcome's runs over every day of a run-stats response."""
    return {
        outcome: sum(day[outcome] for day in stats["days"])
        for outcome in ("succeeded", "failed", "skipped", "in_progress")
    }


async def test_run_stats_count_a_range_of_runs_per_day_and_outcome(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    """Every run scheduled in the range counts once, under its outcome, on one day."""
    from datetime import date, timedelta
    from itertools import pairwise

    _make_user(db_uri)
    created = (
        await auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    ).json()
    url = f"/v1/scheduled-tasks/{created['id']}/run-stats"
    now = int(time.time())
    day = 86400
    seeded = [
        (now - 60, "succeeded"),
        (now - 120, "failed"),
        (now - 180, "running"),
        (now - 240, "starting"),
        (now - 300, "scheduled"),
        (now - 3 * day, "skipped"),
        # Before the default 28 days.
        (now - 40 * day, "succeeded"),
    ]
    for scheduled_at, status in seeded:
        _seed_run(
            db_uri,
            created["id"],
            uuid.uuid4().hex,
            scheduled_at=scheduled_at,
            status=status,
            conversation_id=None,
        )

    resp = await auth_client.get(url, params={"timezone": "Asia/Tokyo"}, headers=_headers())
    assert resp.status_code == 200, resp.text
    stats = resp.json()
    assert (stats["timezone"], stats["truncated"]) == ("Asia/Tokyo", False)
    assert _run_stats_totals(stats) == {
        "succeeded": 1,
        "failed": 1,
        "skipped": 1,
        "in_progress": 3,
    }
    # One entry per day, oldest first, with the days that had no runs.
    dates = [date.fromisoformat(day["date"]) for day in stats["days"]]
    assert len(dates) == 28
    assert all(later - earlier == timedelta(days=1) for earlier, later in pairwise(dates))

    # Without a timezone the days are the automation's, and a shorter range drops older runs.
    recent = await auth_client.get(url, params={"days": 2}, headers=_headers())
    assert recent.status_code == 200, recent.text
    assert recent.json()["timezone"] == created["timezone"]
    assert len(recent.json()["days"]) == 2
    assert _run_stats_totals(recent.json()) == {
        "succeeded": 1,
        "failed": 1,
        "skipped": 0,
        "in_progress": 3,
    }
    longest = await auth_client.get(url, params={"days": 90}, headers=_headers())
    assert _run_stats_totals(longest.json())["succeeded"] == 2


async def test_run_stats_count_the_newest_runs_of_a_range_that_holds_more(
    auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A range with more runs than one read counts says so and starts where the counting does."""
    from datetime import UTC

    _make_user(db_uri)
    created = (
        await auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    ).json()
    monkeypatch.setattr(scheduled_tasks_routes, "MAX_RUN_STATS_RUNS", 3)
    now = int(time.time())
    day = 86400
    # The read counts the first three; the fourth and the run five days back are left out.
    seeded = [
        (now - 60, "succeeded"),
        (now - 120, "failed"),
        (now - 2 * day, "succeeded"),
        (now - 2 * day - 60, "failed"),
        (now - 5 * day, "succeeded"),
    ]
    for scheduled_at, status in seeded:
        _seed_run(
            db_uri,
            created["id"],
            uuid.uuid4().hex,
            scheduled_at=scheduled_at,
            status=status,
            conversation_id=None,
        )

    resp = await auth_client.get(
        f"/v1/scheduled-tasks/{created['id']}/run-stats",
        params={"days": 7, "timezone": "UTC"},
        headers=_headers(),
    )

    assert resp.status_code == 200, resp.text
    stats = resp.json()
    assert stats["truncated"] is True
    assert _run_stats_totals(stats) == {
        "succeeded": 2,
        "failed": 1,
        "skipped": 0,
        "in_progress": 0,
    }
    # The days before the oldest run counted are left out, not reported as empty.
    oldest_counted = datetime.fromtimestamp(now - 2 * day, UTC).date()
    assert stats["days"][0]["date"] == oldest_counted.isoformat()


async def test_run_stats_report_a_store_that_does_not_serve_them(
    auth_client: httpx.AsyncClient,
    auth_app: FastAPI,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _make_user(db_uri)
    created = (
        await auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    ).json()
    monkeypatch.setattr(
        auth_app.state.scheduled_task_store,
        "list_run_statuses",
        Mock(side_effect=NotImplementedError),
    )

    resp = await auth_client.get(
        f"/v1/scheduled-tasks/{created['id']}/run-stats", headers=_headers()
    )

    assert resp.status_code == 501, resp.text
    assert resp.json() == {"detail": "run statistics are not supported"}


async def test_run_stats_reject_a_bad_range_or_timezone(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    _make_user(db_uri)
    created = (
        await auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    ).json()
    url = f"/v1/scheduled-tasks/{created['id']}/run-stats"

    for days in (0, 91):
        resp = await auth_client.get(url, params={"days": days}, headers=_headers())
        assert resp.status_code == 422, resp.text
    resp = await auth_client.get(url, params={"timezone": "Mars/Olympus"}, headers=_headers())
    assert resp.status_code == 400, resp.text
    assert "invalid timezone" in resp.text


# ── lazy-on-read orphan backstop ─────────────────────────────────────────────


async def test_list_runs_force_fails_stale_running_run(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    """Reading history force-fails a run left ``running`` past the 6h max age.

    The lazy-on-read backstop for a genuine orphan (terminal event never
    fired). ``scheduled_at`` is set well beyond the max age, so the read
    transitions it to ``failed(incomplete)`` with ``finished_at`` stamped.
    """
    import time
    import uuid

    from omnigent.server.scheduled.run_reconciler import STALE_RUN_MAX_AGE_SECONDS

    _make_user(db_uri)
    created = (
        await auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    ).json()
    task_id = created["id"]
    run_id = uuid.uuid4().hex
    stale_scheduled_at = int(time.time()) - STALE_RUN_MAX_AGE_SECONDS - 60
    _seed_run(
        db_uri,
        task_id,
        run_id,
        status="running",
        scheduled_at=stale_scheduled_at,
        fired_at=stale_scheduled_at + 1,
        finished_at=None,
        conversation_id=uuid.uuid4().hex,
    )

    resp = await auth_client.get(f"/v1/scheduled-tasks/{task_id}/runs", headers=_headers())
    assert resp.status_code == 200, resp.text
    run = resp.json()["runs"][0]
    assert run["status"] == "failed"
    assert run["error_code"] == "incomplete"
    assert run["finished_at"] is not None


async def test_list_runs_leaves_young_running_run_untouched(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    """A recently-fired ``running`` run is NOT force-failed on read.

    Only runs past the max age are reaped; a young in-flight run is left for
    the event hook to complete normally.
    """
    import time
    import uuid

    _make_user(db_uri)
    created = (
        await auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    ).json()
    task_id = created["id"]
    run_id = uuid.uuid4().hex
    recent = int(time.time()) - 30  # 30s ago, well within the max age
    _seed_run(
        db_uri,
        task_id,
        run_id,
        status="running",
        scheduled_at=recent,
        fired_at=recent + 1,
        finished_at=None,
        conversation_id=uuid.uuid4().hex,
    )

    resp = await auth_client.get(f"/v1/scheduled-tasks/{task_id}/runs", headers=_headers())
    assert resp.status_code == 200, resp.text
    run = resp.json()["runs"][0]
    assert run["status"] == "running"
    assert run["finished_at"] is None


async def test_list_tasks_force_fails_stale_running_run(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    """The LIST endpoint also force-fails a stale ``running`` run (no conv read).

    Reading GET /v1/scheduled-tasks reaps the owner's stale orphans so a
    Tasks-list badge never shows one as ``running``. Verified via the detail
    endpoint afterward (the list response itself carries no run rows yet).
    """
    import time
    import uuid

    from omnigent.server.scheduled.run_reconciler import STALE_RUN_MAX_AGE_SECONDS

    _make_user(db_uri)
    created = (
        await auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    ).json()
    task_id = created["id"]
    run_id = uuid.uuid4().hex
    stale_at = int(time.time()) - STALE_RUN_MAX_AGE_SECONDS - 60
    _seed_run(
        db_uri,
        task_id,
        run_id,
        status="running",
        scheduled_at=stale_at,
        fired_at=stale_at + 1,
        finished_at=None,
        conversation_id=uuid.uuid4().hex,
    )

    # Hitting the LIST endpoint triggers the lazy stale backstop.
    list_resp = await auth_client.get("/v1/scheduled-tasks", headers=_headers())
    assert list_resp.status_code == 200, list_resp.text

    # The run was force-failed as a side effect of the list read.
    detail = await auth_client.get(f"/v1/scheduled-tasks/{task_id}/runs", headers=_headers())
    run = detail.json()["runs"][0]
    assert run["status"] == "failed"
    assert run["error_code"] == "incomplete"
    assert run["finished_at"] is not None


async def test_list_tasks_leaves_young_running_run_untouched(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    """The LIST endpoint does NOT reap a young in-flight run."""
    import time
    import uuid

    _make_user(db_uri)
    created = (
        await auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    ).json()
    task_id = created["id"]
    run_id = uuid.uuid4().hex
    recent = int(time.time()) - 30
    _seed_run(
        db_uri,
        task_id,
        run_id,
        status="running",
        scheduled_at=recent,
        fired_at=recent + 1,
        finished_at=None,
        conversation_id=uuid.uuid4().hex,
    )

    list_resp = await auth_client.get("/v1/scheduled-tasks", headers=_headers())
    assert list_resp.status_code == 200, list_resp.text

    detail = await auth_client.get(f"/v1/scheduled-tasks/{task_id}/runs", headers=_headers())
    run = detail.json()["runs"][0]
    assert run["status"] == "running"
    assert run["finished_at"] is None


# ── event-hook wiring: _publish_status -> persist_scheduled_run_completion ────
#
# These lock the PRIMARY completion mechanism at the _publish_status seam (not
# by re-calling the hook directly): a real terminal edge published the way the
# SSE relay publishes it must reach the hook and transition the run, resolving
# under the run's workspace_scope via the shared session_live_state executor.
# Layer exercised: the sync _publish_status(...) call (its no-subscriber
# session_stream.publish is a no-op) → session_live_state.persist_scheduled_run_
# completion → the ThreadPoolExecutor(max_workers=1) worker → store.update_run.
# A full runner/relay round-trip is covered by the live E2E; this covers the
# server-side wiring so a future _publish_status refactor can't silently break
# scheduled-run completion.


def _seed_running_run_for_conv(
    db_uri: str, conversation_id: str, *, agent_replied: bool = True
) -> tuple[str, str]:
    """Create a task + a ``running`` run bound to ``conversation_id``.

    The session holds the run's prompt and, by default, its agent's reply.

    :returns: ``(task_id, run_id)``.
    """
    import uuid

    from omnigent.stores.conversation_store import SCHEDULED_TASK_RUN_LABEL_KEY
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import (
        SqlAlchemyScheduledTaskStore,
    )

    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.create_conversation(conversation_id=conversation_id)
    store = SqlAlchemyScheduledTaskStore(db_uri)
    task_id = uuid.uuid4().hex
    store.create(
        scheduled_task_id=task_id,
        name="hook-wiring",
        prompt="p",
        rrule="FREQ=HOURLY;BYMINUTE=0",
        user_id=None,
        agent_id=uuid.uuid4().hex,
        timezone="UTC",
    )
    run_id = uuid.uuid4().hex
    store.create_run(
        run_id=run_id,
        scheduled_task_id=task_id,
        status="running",
        scheduled_at=1000,
        conversation_id=conversation_id,
        fired_at=1001,
    )
    conversations.set_labels(conversation_id, {SCHEDULED_TASK_RUN_LABEL_KEY: run_id})
    messages = [_message("user", "resp_1", "p")]
    if agent_replied:
        messages.append(_message("assistant", "resp_1", "done"))
    conversations.append(conversation_id, messages)
    return task_id, run_id


def _wait_for_run_status(
    db_uri: str, task_id: str, run_id: str, want: str, timeout_s: float = 10.0
):  # type: ignore[no-untyped-def]
    """Poll the store until ``run_id`` reaches ``want`` (or timeout).

    The hook write lands on session_live_state's background single-worker
    executor, so the assertion must wait for that thread rather than read
    synchronously.
    """
    import time

    from omnigent.stores.scheduled_task_store.sqlalchemy_store import (
        SqlAlchemyScheduledTaskStore,
    )

    store = SqlAlchemyScheduledTaskStore(db_uri)
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        for r in store.list_runs(task_id)[0]:
            if r.id == run_id and r.status == want:
                return r
        time.sleep(0.02)
    # Return the current row (whatever status) so the caller's assert reports it.
    for r in store.list_runs(task_id):
        if r.id == run_id:
            return r
    return None


@pytest.mark.parametrize(
    "agent_replied", [True, False], ids=["reply-mirrored", "stop-before-reply"]
)
async def test_publish_status_idle_edge_transitions_scheduled_run_to_succeeded(
    db_uri: str,
    agent_replied: bool,
) -> None:
    """A completed-turn edge through _publish_status flips the run to succeeded.

    Drives the real _publish_status(conversation_id, "idle") the relay emits and
    asserts the run transitions running -> succeeded with finished_at set, via
    the hook + executor path (workspace_scope contract exercised, not bypassed).

    Async to satisfy the module's ``pytestmark = pytest.mark.asyncio``; the body
    is synchronous (the hook write lands on session_live_state's background
    executor, polled below) — no awaits needed.
    """
    import uuid

    from omnigent.server import session_live_state
    from omnigent.server.routes.sessions import _publish_status, _session_status_cache
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import (
        SqlAlchemyScheduledTaskStore,
    )

    conv_id = uuid.uuid4().hex
    task_id, run_id = _seed_running_run_for_conv(db_uri, conv_id, agent_replied=agent_replied)

    session_live_state.configure(
        SqlAlchemyConversationStore(db_uri), SqlAlchemyScheduledTaskStore(db_uri)
    )
    try:
        _publish_status(conv_id, "running")
        _publish_status(conv_id, "idle", turn_completed=not agent_replied)
        row = _wait_for_run_status(db_uri, task_id, run_id, "succeeded")
    finally:
        session_live_state.configure(None)
        _session_status_cache.pop(conv_id, None)

    assert row is not None
    assert row.status == "succeeded"
    assert row.finished_at is not None
    assert row.error_code is None


async def test_publish_status_idle_after_cache_loss_completes_run(
    db_uri: str,
) -> None:
    """Run completion still works after a restart loses cached session status."""
    import uuid

    from omnigent.server import session_live_state
    from omnigent.server.routes.sessions import _publish_status, _session_status_cache
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import (
        SqlAlchemyScheduledTaskStore,
    )

    conv_id = uuid.uuid4().hex
    task_id, run_id = _seed_running_run_for_conv(db_uri, conv_id)
    session_live_state.configure(
        SqlAlchemyConversationStore(db_uri), SqlAlchemyScheduledTaskStore(db_uri)
    )
    try:
        _session_status_cache.pop(conv_id, None)
        _publish_status(conv_id, "idle")
        run = _wait_for_run_status(db_uri, task_id, run_id, "succeeded")
    finally:
        session_live_state.configure(None)
        _session_status_cache.pop(conv_id, None)

    assert run is not None
    assert run.status == "succeeded"


async def test_publish_status_idle_after_waiting_completes_run(db_uri: str) -> None:
    """An idle that follows ``waiting`` (e.g. Stop while parked) completes the run."""
    import uuid

    from omnigent.server import session_live_state
    from omnigent.server.routes.sessions import _publish_status, _session_status_cache
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import (
        SqlAlchemyScheduledTaskStore,
    )

    conv_id = uuid.uuid4().hex
    task_id, run_id = _seed_running_run_for_conv(db_uri, conv_id)
    session_live_state.configure(
        SqlAlchemyConversationStore(db_uri), SqlAlchemyScheduledTaskStore(db_uri)
    )
    try:
        _publish_status(conv_id, "waiting")
        _publish_status(conv_id, "idle")
        row = _wait_for_run_status(db_uri, task_id, run_id, "succeeded")
    finally:
        session_live_state.configure(None)
        _session_status_cache.pop(conv_id, None)

    assert row is not None
    assert row.status == "succeeded"


@pytest.mark.parametrize(
    "patch", [{"host_id": "4b653f6031f35d168cc0b37caa1306d1"}, {"base_branch": "HEAD"}]
)
async def test_patch_pinning_host_on_managed_task_is_rejected(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, db_uri: str, patch: dict[str, str]
) -> None:
    """Pinning host_id on an already-managed task is rejected, not silently dropped."""
    _make_user(db_uri)

    auth_app.state.sandbox_config = _sandbox_deployment()
    try:
        body = _create_body(execution_target="managed_sandbox")
        del body["host_id"]
        del body["workspace"]
        created = (
            await auth_client.post("/v1/scheduled-tasks", json=body, headers=_headers())
        ).json()
        tid = created["id"]

        # No execution_target in the PATCH, so the request model can't catch it;
        # the handler must reject against the effective (managed) target.
        resp = await auth_client.patch(
            f"/v1/scheduled-tasks/{tid}",
            json=patch,
            headers=_headers(),
        )
        assert resp.status_code == 400, resp.text
    finally:
        auth_app.state.sandbox_config = None


async def test_publish_status_failed_edge_transitions_scheduled_run_to_failed(
    db_uri: str,
) -> None:
    """A failed-turn edge through _publish_status flips the run to failed+code.

    Async for the module ``pytestmark`` (see the idle-edge test); body is sync.
    """
    import uuid

    from omnigent.server import session_live_state
    from omnigent.server.routes.sessions import _publish_status, _session_status_cache
    from omnigent.server.schemas import ErrorDetail
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import (
        SqlAlchemyScheduledTaskStore,
    )

    conv_id = uuid.uuid4().hex
    task_id, run_id = _seed_running_run_for_conv(db_uri, conv_id)

    session_live_state.configure(
        SqlAlchemyConversationStore(db_uri), SqlAlchemyScheduledTaskStore(db_uri)
    )
    try:
        _publish_status(
            conv_id, "failed", ErrorDetail(code="runner_disconnected", message="dropped")
        )
        row = _wait_for_run_status(db_uri, task_id, run_id, "failed")
    finally:
        session_live_state.configure(None)
        _session_status_cache.pop(conv_id, None)

    assert row is not None
    assert row.status == "failed"
    assert row.finished_at is not None
    assert row.error_code == "runner_disconnected"


# ── serializer fields: last_run_status + next_run_at ─────────────────────────


async def test_list_and_get_carry_last_run_status_and_next_run_at(
    auth_client: httpx.AsyncClient, auth_app: FastAPI, db_uri: str
) -> None:
    """LIST + GET surface the latest run's status and the scheduler's next fire.

    ``last_run_status`` comes from the windowed store query (the most-recent run
    by scheduled_at DESC); ``next_run_at`` comes from the live scheduler, so an
    armed active task reports a non-null ISO timestamp.
    """
    import uuid

    _make_user(db_uri)
    created = (
        await auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    ).json()
    task_id = created["id"]
    # A freshly created task has never run.
    assert (created["last_run_status"], created["last_run_error_code"]) == (None, None)
    # It is armed on the scheduler, so next_run_at is a non-null ISO string.
    assert isinstance(created["next_run_at"], str)

    # Seed two runs; the newer (failed) one is the reported status.
    _seed_run(
        db_uri,
        task_id,
        uuid.uuid4().hex,
        scheduled_at=1000,
        status="succeeded",
        conversation_id=uuid.uuid4().hex,
    )
    _seed_run(
        db_uri,
        task_id,
        uuid.uuid4().hex,
        scheduled_at=2000,
        status="failed",
        finished_at=2002,
        conversation_id=uuid.uuid4().hex,
    )

    list_body = (await auth_client.get("/v1/scheduled-tasks", headers=_headers())).json()
    row = next(t for t in list_body["scheduled_tasks"] if t["id"] == task_id)
    assert row["last_run_status"] == "failed"
    assert isinstance(row["next_run_at"], str)

    get_body = (await auth_client.get(f"/v1/scheduled-tasks/{task_id}", headers=_headers())).json()
    assert get_body["last_run_status"] == "failed"
    assert get_body["last_run_error_code"] is None
    assert isinstance(get_body["next_run_at"], str)

    # A run skipped while the host was offline carries its code, for the card's label.
    _seed_run(
        db_uri,
        task_id,
        uuid.uuid4().hex,
        scheduled_at=3000,
        status="skipped",
        error_code="host_offline",
        conversation_id=None,
    )
    list_body = (await auth_client.get("/v1/scheduled-tasks", headers=_headers())).json()
    row = next(t for t in list_body["scheduled_tasks"] if t["id"] == task_id)
    get_body = (await auth_client.get(f"/v1/scheduled-tasks/{task_id}", headers=_headers())).json()
    for body in (row, get_body):
        assert (body["last_run_status"], body["last_run_error_code"]) == (
            "skipped",
            "host_offline",
        )


async def test_paused_task_has_null_next_run_at(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    """A paused task is not armed, so next_run_at is null."""
    _make_user(db_uri)
    created = (
        await auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    ).json()
    task_id = created["id"]
    patched = (
        await auth_client.patch(
            f"/v1/scheduled-tasks/{task_id}", json={"state": "paused"}, headers=_headers()
        )
    ).json()
    assert patched["state"] == "paused"
    assert patched["next_run_at"] is None


# ── POST /v1/scheduled-tasks/{id}/run (run now) ──────────────────────────────


async def test_run_now_triggers_and_records_a_run(
    auth_client: httpx.AsyncClient, auth_app: FastAPI, db_uri: str
) -> None:
    """POST /run returns 202 and drives the wired run-now trigger for the task.

    The route delegates to ``app.state.scheduled_task_run_now`` (built over the
    shared fire path). Here we stub that trigger with a recorder that writes a
    ``running`` run row, then assert the row appears in the task's history and as
    ``last_run_status`` — the integration contract the real trigger fulfills.
    """
    import time
    import uuid

    from omnigent.stores.scheduled_task_store.sqlalchemy_store import (
        SqlAlchemyScheduledTaskStore,
    )

    _make_user(db_uri)
    created = (
        await auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    ).json()
    task_id = created["id"]

    calls: list[tuple[int, str]] = []
    now = int(time.time())

    async def _fake_run_now(workspace_id: int, scheduled_task_id: str) -> bool:
        calls.append((workspace_id, scheduled_task_id))
        # Use a current-time fire so the LIST endpoint's stale backstop (6h age
        # from fired_at) does NOT reap this fresh in-flight run to ``failed``.
        SqlAlchemyScheduledTaskStore(db_uri).create_run(
            run_id=uuid.uuid4().hex,
            scheduled_task_id=scheduled_task_id,
            status="running",
            scheduled_at=now,
            conversation_id=uuid.uuid4().hex,
            fired_at=now,
        )
        return True

    auth_app.state.scheduled_task_run_now = _fake_run_now

    resp = await auth_client.post(f"/v1/scheduled-tasks/{task_id}/run", headers=_headers())
    assert resp.status_code == 202, resp.text
    assert resp.json() == {"triggered": True, "id": task_id}
    # The trigger was invoked with the task's workspace + id.
    assert calls == [(0, task_id)]

    runs = (
        await auth_client.get(f"/v1/scheduled-tasks/{task_id}/runs", headers=_headers())
    ).json()["runs"]
    assert len(runs) == 1
    assert runs[0]["status"] == "running"
    # And the completion badge source now reports it.
    list_body = (await auth_client.get("/v1/scheduled-tasks", headers=_headers())).json()
    row = next(t for t in list_body["scheduled_tasks"] if t["id"] == task_id)
    assert row["last_run_status"] == "running"


@pytest.mark.parametrize("auth_app", [True], indirect=True)
async def test_database_scheduler_run_now_returns_recorded_run_id(
    auth_client: httpx.AsyncClient,
) -> None:
    created = await auth_client.post(
        "/v1/scheduled-tasks", json=_create_body(), headers=_headers()
    )
    task_id = created.json()["id"]
    response = await auth_client.post(f"/v1/scheduled-tasks/{task_id}/run", headers=_headers())
    assert response.status_code == 202, response.text
    runs = (
        await auth_client.get(f"/v1/scheduled-tasks/{task_id}/runs", headers=_headers())
    ).json()["runs"]
    assert len(runs) == 1
    assert response.json() == {"triggered": True, "id": task_id, "run_id": runs[0]["id"]}


async def test_run_now_allows_paused_task(
    auth_client: httpx.AsyncClient, auth_app: FastAPI, db_uri: str
) -> None:
    """Run-now is a manual override — a paused task is still triggerable (202)."""
    _make_user(db_uri)
    created = (
        await auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    ).json()
    task_id = created["id"]
    await auth_client.patch(
        f"/v1/scheduled-tasks/{task_id}", json={"state": "paused"}, headers=_headers()
    )

    triggered: list[str] = []

    async def _fake_run_now(workspace_id: int, scheduled_task_id: str) -> bool:
        triggered.append(scheduled_task_id)
        return True

    auth_app.state.scheduled_task_run_now = _fake_run_now
    resp = await auth_client.post(f"/v1/scheduled-tasks/{task_id}/run", headers=_headers())
    assert resp.status_code == 202, resp.text
    assert triggered == [task_id]


async def test_run_now_conflict_when_already_in_flight(
    auth_client: httpx.AsyncClient, auth_app: FastAPI, db_uri: str
) -> None:
    """A trigger that reports it was skipped (already in flight) surfaces as 409."""
    _make_user(db_uri)
    created = (
        await auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    ).json()
    task_id = created["id"]

    async def _fake_run_now(workspace_id: int, scheduled_task_id: str) -> bool:
        return False  # already in flight

    auth_app.state.scheduled_task_run_now = _fake_run_now
    resp = await auth_client.post(f"/v1/scheduled-tasks/{task_id}/run", headers=_headers())
    assert resp.status_code == 409, resp.text


@pytest.mark.parametrize("managed", [False, True], ids=["personal", "managed"])
async def test_run_now_404_for_nonowned_task(
    auth_client: httpx.AsyncClient,
    auth_app: FastAPI,
    db_uri: str,
    factory_connections: Any,
    managed: bool,
) -> None:
    """Running another user's task 404s and never creates a run, including managed watchers."""
    owner, other = "alice@example.com", "bob@example.com"
    _make_user(db_uri, owner)
    _make_user(db_uri, other)
    previous_factory = auth_app.state.factory
    if managed:
        factory_request, _, _, store, _ = factory_connections
        task, _ = connection_rule_ownership._owned(
            factory_connections, "jira", "current", owner=owner
        )
        guard = manager_mutation_guard(factory_request, task, "run")
        assert guard is not None
        guard(task)
        task_id = task.id
        auth_app.state.factory = factory_request.app.state.factory
    else:
        created = (
            await auth_client.post(
                "/v1/scheduled-tasks", json=_create_body(), headers=_headers(owner)
            )
        ).json()
        task_id = created["id"]
        store = auth_app.state.scheduled_task_store

    async def _fake_run_now(workspace_id: int, scheduled_task_id: str) -> bool:
        raise AssertionError("run_now must not be reached for a non-owned task")

    auth_app.state.scheduled_task_run_now = _fake_run_now
    try:
        resp = await auth_client.post(
            f"/v1/scheduled-tasks/{task_id}/run", headers=_headers(other)
        )
        assert resp.status_code == 404, resp.text
        assert store.list_runs(task_id)[0] == []
    finally:
        auth_app.state.factory = previous_factory


async def test_run_now_503_when_scheduler_not_running(
    auth_client: httpx.AsyncClient, auth_app: FastAPI, db_uri: str
) -> None:
    """With no run-now trigger wired, the endpoint reports the subsystem is down."""
    _make_user(db_uri)
    created = (
        await auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    ).json()
    auth_app.state.scheduled_task_run_now = None
    resp = await auth_client.post(f"/v1/scheduled-tasks/{created['id']}/run", headers=_headers())
    assert resp.status_code == 503, resp.text


@pytest.mark.parametrize("owner_deleted", [False, True], ids=["live-owner", "deleted-owner"])
async def test_run_now_checks_external_owner_and_updates_timer(
    auth_client: httpx.AsyncClient, auth_app: FastAPI, db_uri: str, owner_deleted: bool
) -> None:
    from sqlalchemy import update

    from omnigent.db.db_models import SqlUser
    from omnigent.db.utils import get_or_create_engine
    from tests._helpers.polling import poll_until_async

    engine = get_or_create_engine(db_uri)
    with engine.begin() as connection:
        connection.execute(
            update(SqlUser)
            .where(SqlUser.id == "alice@example.com")
            .values(account_generation="owner-generation")
        )
    created = await auth_client.post(
        "/v1/scheduled-tasks", json=_create_body(), headers=_headers()
    )
    assert created.status_code == 200, created.text
    task_id = created.json()["id"]
    store = SqlAlchemyScheduledTaskStore(db_uri)
    assert store.get(task_id).account_generation is None
    scheduler = auth_app.state.scheduled_task_scheduler
    assert scheduler.next_run_at(task_id) is not None
    if owner_deleted:
        # Leave the task active to model deletion racing a fire's initial task read.
        with engine.begin() as connection:
            connection.execute(
                update(SqlUser).where(SqlUser.id == "alice@example.com").values(deleted_at=1)
            )

    response = await auth_client.post(f"/v1/scheduled-tasks/{task_id}/run", headers=_headers())
    assert response.status_code == 202, response.text
    await poll_until_async(lambda: store.list_runs(task_id)[0])
    run = store.list_runs(task_id)[0][0]

    assert run.error_code == ("owner_deleted" if owner_deleted else "host_offline"), run.error
    assert run.status == "failed"
    assert run.conversation_id is None
    assert store.get(task_id).state == ("deleted" if owner_deleted else "active")
    assert (scheduler.next_run_at(task_id) is None) is owner_deleted


@pytest.mark.parametrize("auth_app", [True], indirect=True)
async def test_database_scheduler_run_now_404_for_nonowned_task(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    _make_user(db_uri, "bob@example.com")
    created = (
        await auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    ).json()
    resp = await auth_client.post(
        f"/v1/scheduled-tasks/{created['id']}/run", headers=_headers("bob@example.com")
    )
    assert resp.status_code == 404, resp.text
    assert SqlAlchemyScheduledTaskStore(db_uri).list_pending_runs() == []


@pytest.mark.parametrize("auth_app", [True], indirect=True)
async def test_database_scheduler_run_now_503_when_scheduler_not_running(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created = (
        await auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    ).json()
    await auth_app.state.scheduled_task_scheduler.stop()
    monkeypatch.setattr(auth_app.state, "scheduled_task_scheduler", None)
    resp = await auth_client.post(f"/v1/scheduled-tasks/{created['id']}/run", headers=_headers())
    assert resp.status_code == 503, resp.text
    assert SqlAlchemyScheduledTaskStore(db_uri).list_pending_runs() == []


@pytest.mark.parametrize("auth_app", [True], indirect=True)
@pytest.mark.parametrize("scheduler_available", [True, False])
async def test_database_scheduler_crud_uses_persisted_next_run(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    db_uri: str,
    scheduler_available: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import datetime

    # The opt-in scheduler has no per-task timers to update; each request persists
    # its schedule and renders that same value without another scheduler lookup.
    assert isinstance(auth_app.state.scheduled_task_scheduler, PersistentTaskScheduler)
    assert auth_app.state.scheduled_task_scheduler.is_started
    store = SqlAlchemyScheduledTaskStore(db_uri)
    if not scheduler_available:
        await auth_app.state.scheduled_task_scheduler.stop()
        monkeypatch.setattr(auth_app.state, "scheduled_task_scheduler", None)
    created = await auth_client.post(
        "/v1/scheduled-tasks", json=_create_body(), headers=_headers()
    )
    assert created.status_code == 200, created.text
    task = created.json()
    assert (
        datetime.fromisoformat(task["next_run_at"]).timestamp()
        == store.get(task["id"]).next_run_at
    )
    url = f"/v1/scheduled-tasks/{task['id']}"
    fetched = await auth_client.get(url, headers=_headers())
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["next_run_at"] == task["next_run_at"]
    listed = await auth_client.get("/v1/scheduled-tasks", headers=_headers())
    assert listed.status_code == 200, listed.text
    assert listed.json()["scheduled_tasks"][0]["next_run_at"] == task["next_run_at"]
    for edit in ({"rrule": "FREQ=DAILY;BYHOUR=17"}, {"timezone": "Asia/Tokyo"}):
        changed = await auth_client.patch(url, json=edit, headers=_headers())
        assert changed.status_code == 200, changed.text
        assert all(changed.json()[key] == value for key, value in edit.items())
        assert changed.json()["next_run_at"] != fetched.json()["next_run_at"]
        assert (
            datetime.fromisoformat(changed.json()["next_run_at"]).timestamp()
            == store.get(task["id"]).next_run_at
        )
        fetched = changed
    paused = await auth_client.patch(url, json={"state": "paused"}, headers=_headers())
    assert paused.status_code == 200, paused.text
    assert paused.json()["next_run_at"] is None
    resumed = await auth_client.patch(url, json={"state": "active"}, headers=_headers())
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["next_run_at"] is not None
    deleted = await auth_client.delete(url, headers=_headers())
    assert deleted.status_code == 200, deleted.text
    assert store.get(task["id"]) is None


@pytest.mark.parametrize("load_fails", [False, True])
async def test_legacy_retry_keeps_tasks_created_and_edited_during_load(
    auth_app, db_uri, monkeypatch, load_fails
):
    import asyncio
    from threading import Event

    from tests._helpers.polling import poll_until_async

    store = SqlAlchemyScheduledTaskStore(db_uri)
    existing = store.create(
        "0123456789abcdef0123456789abcdef",
        "existing",
        "prompt",
        "FREQ=DAILY;BYHOUR=9",
        "alice@example.com",
        builtin_agent_id(CLAUDE_NATIVE_AGENT_NAME),
        "UTC",
    )
    entered, release = asyncio.Event(), Event()
    loop = asyncio.get_running_loop()
    load = SqlAlchemyScheduledTaskStore.list_active_all_workspaces
    attempts = 0

    def fail_then_snapshot(self):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("temporary database outage")
        snapshot = load(self)
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(10), "Startup snapshot was never released"
        if load_fails and attempts == 2:
            raise RuntimeError("database read failed after route mutations")
        return snapshot

    monkeypatch.setattr(
        SqlAlchemyScheduledTaskStore, "list_active_all_workspaces", fail_then_snapshot
    )
    async with auth_app.router.lifespan_context(auth_app):
        assert auth_app.state.scheduled_task_scheduler is None
        try:
            await asyncio.wait_for(entered.wait(), 10)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=auth_app), base_url="http://test"
            ) as client:
                created = await client.post(
                    "/v1/scheduled-tasks", json=_create_body(), headers=_headers()
                )
                assert created.status_code == 200, created.text
                edited = await client.patch(
                    f"/v1/scheduled-tasks/{existing.id}",
                    json={"rrule": "FREQ=DAILY;BYHOUR=17", "timezone": "Asia/Tokyo"},
                    headers=_headers(),
                )
                assert edited.status_code == 200, edited.text
                assert created.json()["next_run_at"] is not None
                assert edited.json()["next_run_at"] is not None
        finally:
            release.set()
        await poll_until_async(
            lambda: (
                auth_app.state.scheduled_task_scheduler is not None
                and auth_app.state.scheduled_task_scheduler.is_started
            ),
            timeout_s=10,
        )
        scheduler = auth_app.state.scheduled_task_scheduler
        assert scheduler.job_count == 2
        assert scheduler.next_run_at(created.json()["id"]) == created.json()["next_run_at"]
        assert scheduler.next_run_at(existing.id) == edited.json()["next_run_at"]


_HOST_ID = "4b653f6031f35d168cc0b37caa1306d1"


def _owned_session(
    db_uri: str, owner: str = "alice@example.com", *, archived: bool = False, **fields: object
) -> str:
    """A top-level session on the test host, with an owner grant for *owner*."""
    from omnigent.server.auth import LEVEL_OWNER

    conversations = SqlAlchemyConversationStore(db_uri)
    values: dict[str, object] = {
        "agent_id": builtin_agent_id(CLAUDE_NATIVE_AGENT_NAME),
        "host_id": _HOST_ID,
        "workspace": "/repo",
    }
    values.update(fields)
    conv = conversations.create_conversation(**values)  # type: ignore[arg-type]
    if archived:
        conversations.update_conversation(conv.id, archived=True)
    SqlAlchemyPermissionStore(db_uri).grant(owner, conv.id, LEVEL_OWNER)
    return conv.id


async def test_picking_a_session_pins_the_host_it_runs_on(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    """The session cannot move, so an unpinned task routes every run to its host."""
    session_id = _owned_session(db_uri)
    created = await auth_client.post(
        "/v1/scheduled-tasks",
        json=_create_body(
            session_mode="continue", session_id=session_id, host_id=None, workspace=None
        ),
        headers=_headers(),
    )
    assert created.status_code == 200, created.text
    assert created.json()["host_id"] == _HOST_ID

    unpinned = (
        await auth_client.post(
            "/v1/scheduled-tasks",
            json=_create_body(session_mode="continue", host_id=None, workspace=None),
            headers=_headers(),
        )
    ).json()
    assert unpinned["host_id"] is None
    picked = await auth_client.patch(
        f"/v1/scheduled-tasks/{unpinned['id']}",
        json={"session_id": _owned_session(db_uri)},
        headers=_headers(),
    )
    assert picked.status_code == 200, picked.text
    assert picked.json()["host_id"] == _HOST_ID


async def test_session_mode_round_trips_and_a_null_session_starts_a_new_one(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    """``continue`` keeps the first run's session until a PATCH clears it or picks ``new``."""
    default = (
        await auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    ).json()
    assert (default["session_mode"], default["session_id"]) == ("new", None)

    created = (
        await auth_client.post(
            "/v1/scheduled-tasks",
            json=_create_body(session_mode="continue"),
            headers=_headers(),
        )
    ).json()
    assert (created["session_mode"], created["session_id"]) == ("continue", None)
    task_id = created["id"]
    first_session = _owned_session(db_uri)
    schedules = SqlAlchemyScheduledTaskStore(db_uri)
    snapshot = schedules.get(task_id)
    assert schedules.adopt_session(task_id, first_session, snapshot=snapshot) == "adopted"

    renamed = await auth_client.patch(
        f"/v1/scheduled-tasks/{task_id}", json={"name": "renamed"}, headers=_headers()
    )
    assert renamed.json()["session_id"] == first_session

    cleared = await auth_client.patch(
        f"/v1/scheduled-tasks/{task_id}", json={"session_id": None}, headers=_headers()
    )
    assert cleared.status_code == 200, cleared.text
    assert (cleared.json()["session_mode"], cleared.json()["session_id"]) == ("continue", None)

    picked = await auth_client.patch(
        f"/v1/scheduled-tasks/{task_id}", json={"session_id": first_session}, headers=_headers()
    )
    assert picked.status_code == 200, picked.text
    assert picked.json()["session_id"] == first_session

    to_new = await auth_client.patch(
        f"/v1/scheduled-tasks/{task_id}", json={"session_mode": "new"}, headers=_headers()
    )
    assert (to_new.json()["session_mode"], to_new.json()["session_id"]) == ("new", None)


async def test_create_can_continue_a_session_the_owner_picked(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    auth_app.state.one_time_automations_enabled = True
    project = await _make_project(auth_client, "Agent project")
    _turn_factory_on(db_uri, project)
    session_id = _owned_session(
        db_uri, project_id=project, terminal_launch_args=["--permission-mode", "default"]
    )
    headers = _agent_headers(db_uri)
    SqlAlchemyConversationStore(db_uri).set_conversation_project(
        headers[ORCHESTRATION_SOURCE_HEADER], project
    )
    auth_app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory"})

    resp = await auth_client.post(
        "/v1/scheduled-tasks",
        json=_create_body(
            session_mode="continue", session_id=session_id, rrule="FREQ=DAILY;COUNT=1"
        ),
        headers=headers,
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["session_mode"], body["session_id"]) == ("continue", session_id)
    other = await _make_project(auth_client, "Other project")
    refused = await auth_client.post(
        "/v1/scheduled-tasks",
        json=_create_body(
            session_mode="continue",
            session_id=session_id,
            project_id=other,
            rrule="FREQ=DAILY;COUNT=1",
        ),
        headers=headers,
    )
    assert refused.status_code == 403, refused.text
    # The project's owner is its Manager, so a recurring rule on its own session is allowed.
    recurring = await auth_client.post(
        "/v1/scheduled-tasks",
        json=_create_body(session_mode="continue", session_id=session_id, rrule="FREQ=DAILY"),
        headers=headers,
    )
    assert recurring.status_code == 200, recurring.text
    refused = await auth_client.patch(
        f"/v1/scheduled-tasks/{body['id']}", json={"project_id": other}, headers=headers
    )
    assert refused.status_code == 403, refused.text
    assert (
        await auth_client.get(f"/v1/scheduled-tasks/{body['id']}", headers=_headers())
    ).json() == body
    # The task runs the session's own agent rather than taking a copy.
    assert body["agent_id"] == builtin_agent_id(CLAUDE_NATIVE_AGENT_NAME)

    # A session that skips approval takes a task without a mode, which wakes it in that
    # mode, or one selecting such a mode; a task asking for approval is refused.
    bypassing = _owned_session(
        db_uri, labels={"omnigent.claude_native.permission_mode": "bypassPermissions"}
    )
    for permission_mode, status in ((None, 200), ("auto", 400), ("bypassPermissions", 200)):
        picked = await auth_client.post(
            "/v1/scheduled-tasks",
            json=_create_body(
                session_mode="continue", session_id=bypassing, permission_mode=permission_mode
            ),
            headers=_headers(),
        )
        assert picked.status_code == status, (permission_mode, picked.text)
        if status == 400:
            assert "which skips approval" in picked.json()["error"]["message"]


async def test_only_a_task_without_a_session_inherits_its_agents_mode(
    auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A new session would run in the spec's mode unseen; a picked one keeps its own."""
    # This suite's agents are native, whose specs set no mode: stand in an SDK agent's
    # spec that skips approval.
    spec_mode = AsyncMock(return_value="bypassPermissions")
    monkeypatch.setattr(harness_settings, "scheduled_agent_default_permission_mode", spec_mode)
    session_id = _owned_session(db_uri)
    for body, status in (
        (_create_body(), 400),
        # Without a picked session, its first run starts one in the spec's mode.
        (_create_body(session_mode="continue"), 400),
        (_create_body(session_mode="continue", session_id=session_id), 200),
    ):
        created = await auth_client.post("/v1/scheduled-tasks", json=body, headers=_headers())
        assert created.status_code == status, (body, created.text)
        if status == 400:
            assert "cannot inherit it" in created.json()["error"]["message"]
    # Saving it again without a mode keeps waking the session in the session's own mode.
    cleared = await auth_client.patch(
        f"/v1/scheduled-tasks/{created.json()['id']}",
        json={"permission_mode": None},
        headers=_headers(),
    )
    assert cleared.status_code == 200, cleared.text


async def test_a_picked_session_must_run_the_saved_mcp_services(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    # Continuing reuses the session as it is, so a run could not add services to it.
    _mcp_registry(auth_app)
    plain = _owned_session(db_uri)
    with_github = _owned_session(db_uri, labels={"omnigent.mcp_service.github": "1"})
    for session_id, services, status in (
        (plain, ["github"], 400),
        (with_github, ["github", "linear"], 400),
        (with_github, ["github"], 200),
        (plain, [], 200),
        (with_github, [], 200),
    ):
        resp = await auth_client.post(
            "/v1/scheduled-tasks",
            json=_create_body(
                session_mode="continue", session_id=session_id, mcp_services=services
            ),
            headers=_headers(),
        )
        assert resp.status_code == status, (session_id, services, resp.text)
        if status == 400:
            assert "runs different MCP services" in resp.json()["error"]["message"]

    task = (
        await auth_client.post(
            "/v1/scheduled-tasks",
            json=_create_body(
                session_mode="continue", session_id=with_github, mcp_services=["github"]
            ),
            headers=_headers(),
        )
    ).json()
    url = f"/v1/scheduled-tasks/{task['id']}"
    # Naming a session alongside new services skips the reset that drops a stale one.
    for edit in (
        {"session_id": plain},
        {"session_id": with_github, "mcp_services": ["linear"]},
    ):
        rejected = await auth_client.patch(url, json=edit, headers=_headers())
        assert rejected.status_code == 400, (edit, rejected.text)
        kept = (await auth_client.get(url, headers=_headers())).json()
        assert (kept["session_id"], kept["mcp_services"]) == (with_github, ["github"])

    moved = await auth_client.patch(
        url, json={"session_id": plain, "mcp_services": []}, headers=_headers()
    )
    assert moved.status_code == 200, moved.text
    assert (moved.json()["session_id"], moved.json()["mcp_services"]) == (plain, [])


async def test_a_picked_session_must_be_the_owners_and_fit_the_task(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    _make_user(db_uri, "bob@example.com")
    bobs = _owned_session(db_uri, "bob@example.com")
    cases = {
        "someone else's": (bobs, 404),
        # Nothing else about a session the caller can't see is told.
        "someone else's archived": (_owned_session(db_uri, "bob@example.com", archived=True), 404),
        "someone else's sub-agent": (
            _owned_session(db_uri, "bob@example.com", parent_conversation_id=bobs),
            404,
        ),
        "missing": ("cd" * 16, 404),
        "archived": (_owned_session(db_uri, archived=True), 400),
        "on another workspace": (_owned_session(db_uri, workspace="/elsewhere"), 400),
    }
    for label, (session_id, status) in cases.items():
        resp = await auth_client.post(
            "/v1/scheduled-tasks",
            json=_create_body(session_mode="continue", session_id=session_id),
            headers=_headers(),
        )
        assert resp.status_code == status, (label, resp.text)

    new_mode = await auth_client.post(
        "/v1/scheduled-tasks",
        json=_create_body(session_id=_owned_session(db_uri)),
        headers=_headers(),
    )
    assert new_mode.status_code == 422, new_mode.text


def _session_with_history(
    db_uri: str, owner: str = "alice@example.com", *, finished: bool = True, **fields: object
) -> str:
    """An owned session with one finished exchange and a turn still in progress.

    The turn in progress has sent progress text, a completed message like a
    reply, and waits on its tool call. With ``finished=False`` the session holds
    only the first turn's message, with no reply yet.
    """
    from omnigent.entities import FunctionCallData, NewConversationItem

    session_id = _owned_session(db_uri, owner, **fields)
    items = [_message("user", "resp_1", "summarize the alerts")]
    if finished:
        items += [
            _message("assistant", "resp_1", "three alerts"),
            _message("user", "resp_2", "and the next turn"),
            _message("assistant", "resp_2", "checking the next one"),
            NewConversationItem(
                type="function_call",
                response_id="resp_2",
                data=FunctionCallData(
                    agent="claude-native", name="Bash", arguments="{}", call_id="call_1"
                ),
            ),
        ]
    SqlAlchemyConversationStore(db_uri).append(session_id, items)
    return session_id


def _message(role: str, response_id: str, text: str) -> Any:
    from omnigent.entities import MessageData, NewConversationItem

    part = "input_text" if role == "user" else "output_text"
    return NewConversationItem(
        type="message",
        response_id=response_id,
        data=MessageData(
            role=role,
            content=[{"type": part, "text": text}],
            agent=None if role == "user" else "claude-native",
        ),
    )


def _item_texts(db_uri: str, session_id: str) -> list[str]:
    """Each message's text, and the type of any other item."""
    texts = []
    for item in SqlAlchemyConversationStore(db_uri).list_items(session_id).data:
        if item.type != "message":
            texts.append(item.type)
            continue
        part = item.data.content[0]
        texts.append(part["text"] if isinstance(part, dict) else part.text)
    return texts


@pytest.mark.parametrize(
    ("source_mode", "header", "expected"),
    [("on", None, None), ("on", "trusted", "trusted"), (None, "on", "on")],
)
async def test_source_copy_takes_the_browser_tools_mode_from_the_create_request(
    auth_client: httpx.AsyncClient,
    db_uri: str,
    source_mode: str | None,
    header: str | None,
    expected: str | None,
) -> None:
    source_id = _session_with_history(db_uri)
    store = SqlAlchemyConversationStore(db_uri)
    if source_mode is not None:
        store.set_labels(source_id, {"omnigent.browser_agent_tools": source_mode})
    headers = _headers()
    if header is not None:
        headers["X-Omnigent-Browser-Agent-Tools"] = header

    resp = await auth_client.post(
        "/v1/scheduled-tasks", json=_create_body(source_session_id=source_id), headers=headers
    )

    assert resp.status_code == 200, resp.text
    source_copy = store.get_conversation(resp.json()["source_session_id"])
    assert source_copy is not None
    assert source_copy.labels.get("omnigent.browser_agent_tools") == expected


@pytest.mark.parametrize(
    ("role", "mode", "source_harness", "source_mode"),
    [
        (False, None, "claude-native", None),
        (False, "bypassPermissions", "claude-native", None),
        (True, None, "claude-native", None),
        (True, "default", "claude-native", None),
        (True, "bypassPermissions", "claude-native", None),
        (True, "default", "claude-native", "plan"),
        (True, "ask-for-approval", "codex-native", "read-only"),
        (True, "ask", "cursor-native", "ask"),
    ],
)
async def test_create_from_a_session_copies_it_for_the_runs(
    auth_client: httpx.AsyncClient,
    db_uri: str,
    role: bool,
    mode: str | None,
    source_harness: str,
    source_mode: str | None,
) -> None:
    from omnigent.factory.role_launch import role_permission_args
    from omnigent.native.native_coding_agents import native_coding_agent_for_harness
    from omnigent.server.auth import LEVEL_OWNER
    from omnigent.stores.conversation_store import (
        ROLE_APPROVAL_REQUIRED_LABEL_KEY,
        SCHEDULED_TASK_SOURCE_LABEL_KEY,
    )

    labels = {ROLE_APPROVAL_REQUIRED_LABEL_KEY: "1"} if role else {}
    native = native_coding_agent_for_harness(source_harness)
    assert native is not None
    agent_id = builtin_agent_id(native.agent_name)
    source_args = role_permission_args(source_harness, source_mode) if source_mode else None
    source_id = _session_with_history(
        db_uri, labels=labels, agent_id=agent_id, terminal_launch_args=source_args
    )

    resp = await auth_client.post(
        "/v1/scheduled-tasks",
        json=_create_body(
            source_session_id=source_id, prompt="", permission_mode=mode, agent_id=agent_id
        ),
        headers=_headers(),
    )

    if role and mode == "bypassPermissions":
        assert resp.status_code == 400, resp.text
        assert "skip" in resp.text
        tasks = await auth_client.get("/v1/scheduled-tasks", headers=_headers())
        assert tasks.json()["scheduled_tasks"] == []
        conversations = SqlAlchemyConversationStore(db_uri).list_conversations(limit=100)
        assert [conv.id for conv in conversations.data] == [source_id]
        return
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["session_mode"], body["prompt"]) == ("new", "")
    source_copy_id = body["source_session_id"]
    assert source_copy_id not in (None, source_id)
    source_copy = SqlAlchemyConversationStore(db_uri).get_conversation(source_copy_id)
    assert source_copy is not None
    if role:
        assert source_copy.labels[ROLE_APPROVAL_REQUIRED_LABEL_KEY] == "1"
        assert source_copy.terminal_launch_args == role_permission_args(
            source_harness, source_mode
        )
        rejected = await auth_client.patch(
            f"/v1/scheduled-tasks/{body['id']}",
            json={"permission_mode": "bypassPermissions"},
            headers=_headers(),
        )
        assert rejected.status_code == 400, rejected.text
        kept = await auth_client.get(f"/v1/scheduled-tasks/{body['id']}", headers=_headers())
        assert kept.json()["permission_mode"] == mode
    assert source_copy.title == "nightly triage"
    assert source_copy.labels[SCHEDULED_TASK_SOURCE_LABEL_KEY] == body["id"]
    # Copied through the last finished reply; the turn in progress stays behind.
    assert _item_texts(db_uri, source_copy_id) == ["summarize the alerts", "three alerts"]
    assert _item_texts(db_uri, source_id)[2:] == [
        "and the next turn",
        "checking the next one",
        "function_call",
    ]
    assert SqlAlchemyPermissionStore(db_uri).check_access(
        "alice@example.com", source_copy_id, LEVEL_OWNER
    )
    fetched = await auth_client.get(f"/v1/scheduled-tasks/{body['id']}", headers=_headers())
    assert fetched.json()["source_session_id"] == source_copy_id


@pytest.mark.parametrize(
    ("live_status", "last_copied"), [("idle", "all fixed"), ("running", "three alerts")]
)
async def test_a_running_sessions_newest_reply_stays_out_of_the_copy(
    auth_client: httpx.AsyncClient, db_uri: str, live_status: str, last_copied: str
) -> None:
    from omnigent.entities import FunctionCallOutputData, NewConversationItem

    source_id = _session_with_history(db_uri)
    store = SqlAlchemyConversationStore(db_uri)
    # The tool call returns and the turn replies, which ends the turn only once it goes idle.
    output = FunctionCallOutputData(call_id="call_1", output="ok")
    store.append(
        source_id,
        [
            NewConversationItem(type="function_call_output", response_id="resp_2", data=output),
            _message("assistant", "resp_2", "all fixed"),
        ],
    )
    store.set_session_live_status(source_id, live_status)

    resp = await auth_client.post(
        "/v1/scheduled-tasks", json=_create_body(source_session_id=source_id), headers=_headers()
    )

    assert resp.status_code == 200, resp.text
    assert _item_texts(db_uri, resp.json()["source_session_id"])[-1] == last_copied


async def test_a_source_session_must_be_the_owners_top_level_session(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    _make_user(db_uri, "bob@example.com")
    parent = _owned_session(db_uri)
    existing = await auth_client.post(
        "/v1/scheduled-tasks",
        json=_create_body(source_session_id=_session_with_history(db_uri)),
        headers=_headers(),
    )
    assert existing.status_code == 200, existing.text
    cases = {
        "someone else's": (_owned_session(db_uri, "bob@example.com"), 404),
        "missing": ("cd" * 16, 404),
        "a sub-agent's": (_owned_session(db_uri, parent_conversation_id=parent), 400),
        "an automation's copy": (existing.json()["source_session_id"], 400),
        "one with no finished reply yet": (_session_with_history(db_uri, finished=False), 400),
    }
    for label, (session_id, status) in cases.items():
        resp = await auth_client.post(
            "/v1/scheduled-tasks",
            json=_create_body(source_session_id=session_id),
            headers=_headers(),
        )
        assert resp.status_code == status, (label, resp.text)

    continuing = await auth_client.post(
        "/v1/scheduled-tasks",
        json=_create_body(source_session_id=parent, session_mode="continue"),
        headers=_headers(),
    )
    assert continuing.status_code == 422, continuing.text


@pytest.mark.parametrize("mode_case", ["person", "omitted", "default", "ask-for-approval"])
async def test_a_task_that_starts_from_a_session_can_switch_agents_but_not_continue(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, db_uri: str, mode_case: str
) -> None:
    codex = builtin_agent_id(CODEX_NATIVE_AGENT_NAME)
    claude = builtin_agent_id(CLAUDE_NATIVE_AGENT_NAME)
    source_id = _session_with_history(
        db_uri,
        harness_override="claude-native",
        terminal_launch_args=["--permission-mode", "default"],
    )
    request_body = _create_body(source_session_id=source_id, agent_id=codex)
    headers = _headers()
    if mode_case != "person":
        from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
        from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY

        project = await _make_project(auth_client, "Automation project")
        _turn_factory_on(db_uri, project)
        lead, headers = _factory_project_agent(auth_app, db_uri, project)
        assert auth_app.state.factory.identities.set_active_session(
            project, LEAD_IDENTITY_UUID, lead
        )
        conversations = SqlAlchemyConversationStore(db_uri)
        conversations.set_labels(lead, {PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID})
        conversations.set_conversation_project(source_id, project)
        request_body["project_id"] = project
        if mode_case != "omitted":
            request_body["permission_mode"] = mode_case
        auth_app.state.feature_flags = resolve_feature_flags(
            {"OMNIGENT_FEATURES": "automations_v2,factory"}
        )
    # Runs can use another agent than the copied session's; the copy keeps its own.
    response = await auth_client.post("/v1/scheduled-tasks", json=request_body, headers=headers)
    if mode_case in {"omitted", "default"}:
        assert response.status_code == 400, response.text
        assert response.json()["error"]["message"] == (
            "An agent can't set an automation to a mode that skips approval"
        )
        assert auth_app.state.scheduled_task_store.list(owner_user_id="alice@example.com") == []
        return
    assert response.status_code == 200, response.text
    created = response.json()
    assert created["agent_id"] == codex
    copy = SqlAlchemyConversationStore(db_uri).get_conversation(created["source_session_id"])
    assert copy is not None and copy.agent_id == claude
    url = f"/v1/scheduled-tasks/{created['id']}"

    switched = await auth_client.patch(url, json={"agent_id": claude}, headers=_headers())
    assert switched.status_code == 200, switched.text
    assert switched.json()["agent_id"] == claude
    continuing = await auth_client.patch(
        url, json={"session_mode": "continue"}, headers=_headers()
    )
    assert continuing.status_code == 400, continuing.text
    cleared = await auth_client.patch(url, json={"prompt": ""}, headers=_headers())
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["source_session_id"] == created["source_session_id"]


def _workflow_run_prompt(workflow_id: str) -> str:
    """The prompt New automation saves to run the saved workflow *workflow_id*."""
    return f'/workflow Run the saved workflow "Triage" (ID {workflow_id}).'


async def _save_workflow(
    client: httpx.AsyncClient,
    *,
    name: str = "Triage",
    email: str = "alice@example.com",
    steps: bool = True,
) -> str:
    """Save a workflow as *email*, a draft unless *steps*, and return its ID."""
    created = await client.post(
        "/v1/workflows",
        json={
            "name": name,
            "description": "Triage the queue",
            "steps": [{"id": "explore", "name": "Explore"}] if steps else [],
        },
        headers=_headers(email),
    )
    assert created.status_code == 200, created.text
    return created.json()["id"]


@pytest_asyncio.fixture()
async def workflow_prompt(workflows_client: httpx.AsyncClient) -> str:
    """The prompt that runs a workflow Alice saved."""
    return _workflow_run_prompt(await _save_workflow(workflows_client))


async def test_a_schedule_runs_only_a_workflow_its_owner_can_run(
    workflows_client: httpx.AsyncClient, workflow_prompt: str, db_uri: str
) -> None:
    client = workflows_client
    _make_user(db_uri, "bob@example.com")
    draft = await _save_workflow(client, name="Draft", steps=False)
    bobs = await _save_workflow(client, email="bob@example.com")
    refused = {
        uuid.uuid4().hex: "workflow_not_found",
        draft: "workflow_is_draft",
        # Not shared with Alice.
        bobs: "workflow_not_found",
    }
    for workflow_id, reason in refused.items():
        for body in (
            _create_body(prompt=_workflow_run_prompt(workflow_id)),
            _workflow_create_body(workflow_id),
        ):
            created = await client.post("/v1/scheduled-tasks", json=body, headers=_headers())
            assert created.status_code == 400, created.text
            assert created.json()["error"]["message"].startswith(reason)
    created = await client.post(
        "/v1/scheduled-tasks", json=_create_body(prompt=workflow_prompt), headers=_headers()
    )
    assert created.status_code == 200, created.text
    url = f"/v1/scheduled-tasks/{created.json()['id']}"
    for workflow_id, reason in refused.items():
        switched = await client.patch(url, json={"workflow_id": workflow_id}, headers=_headers())
        assert switched.status_code == 400, switched.text
        assert switched.json()["error"]["message"].startswith(reason)
    switched = await client.patch(
        url, json={"prompt": _workflow_run_prompt(bobs)}, headers=_headers()
    )
    assert switched.status_code == 400, switched.text
    # A deleted workflow fails the next run rather than blocking other edits.
    workflow_id = workflow_prompt.split("(ID ")[1][:32]
    deleted = await client.delete(f"/v1/workflows/{workflow_id}", headers=_headers())
    assert deleted.status_code == 200, deleted.text
    renamed = await client.patch(
        url, json={"name": "renamed", "prompt": workflow_prompt}, headers=_headers()
    )
    assert renamed.status_code == 200, renamed.text


async def test_a_clone_runs_only_a_workflow_its_owner_can_still_run(
    workflows_client: httpx.AsyncClient, workflow_prompt: str
) -> None:
    created = await workflows_client.post(
        "/v1/scheduled-tasks", json=_create_body(prompt=workflow_prompt), headers=_headers()
    )
    assert created.status_code == 200, created.text
    clone_url = f"/v1/scheduled-tasks/{created.json()['id']}/clone"
    cloned = await workflows_client.post(clone_url, headers=_headers())
    assert cloned.status_code == 200, cloned.text
    assert cloned.json()["prompt"] == workflow_prompt
    workflow_id = workflow_prompt.split("(ID ")[1][:32]
    deleted = await workflows_client.delete(f"/v1/workflows/{workflow_id}", headers=_headers())
    assert deleted.status_code == 200, deleted.text
    refused = await workflows_client.post(clone_url, headers=_headers())
    assert refused.status_code == 400, refused.text
    assert refused.json()["error"]["message"].startswith("workflow_not_found")


async def test_a_schedule_cant_run_a_workflow_on_a_server_without_workflows(
    auth_client: httpx.AsyncClient,
) -> None:
    created = await auth_client.post(
        "/v1/scheduled-tasks",
        json=_create_body(prompt=_workflow_run_prompt(uuid.uuid4().hex)),
        headers=_headers(),
    )
    assert created.status_code == 404, created.text
    assert created.json()["error"]["message"] == "Workflows are disabled on this server"


async def test_a_workflow_automation_starts_each_run_in_a_new_session(
    workflows_client: httpx.AsyncClient, workflow_prompt: str
) -> None:
    refused = await workflows_client.post(
        "/v1/scheduled-tasks",
        json=_create_body(prompt=workflow_prompt, session_mode="continue"),
        headers=_headers(),
    )
    assert refused.status_code == 400, refused.text
    assert refused.json()["error"]["message"] == CONTINUED_SESSION_MESSAGE
    created = await workflows_client.post(
        "/v1/scheduled-tasks", json=_create_body(prompt=workflow_prompt), headers=_headers()
    )
    assert created.status_code == 200, created.text
    continuing = await workflows_client.patch(
        f"/v1/scheduled-tasks/{created.json()['id']}",
        json={"session_mode": "continue"},
        headers=_headers(),
    )
    assert continuing.status_code == 400, continuing.text

    plain = await workflows_client.post(
        "/v1/scheduled-tasks", json=_create_body(session_mode="continue"), headers=_headers()
    )
    plain_url = f"/v1/scheduled-tasks/{plain.json()['id']}"
    to_workflow = await workflows_client.patch(
        plain_url, json={"prompt": workflow_prompt}, headers=_headers()
    )
    assert to_workflow.status_code == 400, to_workflow.text
    switched = await workflows_client.patch(
        plain_url, json={"prompt": workflow_prompt, "session_mode": "new"}, headers=_headers()
    )
    assert switched.status_code == 200, switched.text
    assert switched.json()["session_mode"] == "new"


async def test_a_workflow_trigger_starts_a_session_for_each_match(
    auth_client: httpx.AsyncClient,
) -> None:
    prompts = json.loads(
        (
            Path(__file__).parents[1] / "scheduled" / "fixtures" / "workflow_trigger_prompts.json"
        ).read_text()
    )
    for session_mode in ("continue", "new"):
        refused = await auth_client.post(
            "/v1/scheduled-tasks",
            json=_create_body(prompt=prompts["jira_task_session"], session_mode=session_mode),
            headers=_headers(),
        )
        assert refused.status_code == 400, refused.text
        assert refused.json()["error"]["message"] == TASK_SESSION_MESSAGE
    # The polling session continues; each match gets its own session.
    created = await auth_client.post(
        "/v1/scheduled-tasks",
        json=_create_body(prompt=prompts["jira_per_match"], session_mode="continue"),
        headers=_headers(),
    )
    assert created.status_code == 200, created.text


async def test_a_workflow_automation_saved_continuing_a_session_runs_until_edited(
    workflows_client: httpx.AsyncClient, workflow_prompt: str, db_uri: str
) -> None:
    """Pausing, renaming or rescheduling it keeps its session; changing what it runs doesn't."""
    task = SqlAlchemyScheduledTaskStore(db_uri).create(
        scheduled_task_id=uuid.uuid4().hex,
        user_id="alice@example.com",
        **_create_body(prompt=workflow_prompt, session_mode="continue"),
    )
    url = f"/v1/scheduled-tasks/{task.id}"
    for change in (
        {"state": "paused"},
        # The agent tool resends the prompt with every update.
        {"name": "renamed", "prompt": workflow_prompt},
        {"rrule": "FREQ=DAILY;BYHOUR=9"},
    ):
        kept = await workflows_client.patch(url, json=change, headers=_headers())
        assert kept.status_code == 200, kept.text
        assert kept.json()["session_mode"] == "continue"
    edited_prompt = f"{workflow_prompt}\n\nOnly bugs"
    for change in ({"prompt": edited_prompt}, {"session_id": _owned_session(db_uri)}):
        refused = await workflows_client.patch(url, json=change, headers=_headers())
        assert refused.status_code == 400, refused.text
        assert refused.json()["error"]["message"] == CONTINUED_SESSION_MESSAGE
    switched = await workflows_client.patch(
        url, json={"prompt": edited_prompt, "session_mode": "new"}, headers=_headers()
    )
    assert switched.status_code == 200, switched.text
    assert (switched.json()["prompt"], switched.json()["session_mode"]) == (edited_prompt, "new")


async def test_an_agent_switch_rewrites_a_continued_workflow_prompt_only_for_a_new_prefix(
    workflows_client: httpx.AsyncClient, workflow_prompt: str, db_uri: str
) -> None:
    """Saved before workflows needed new sessions, the task keeps running as long as an
    agent switch leaves its prompt as it is."""
    from omnigent.native.native_coding_agents import PI_NATIVE_AGENT_NAME

    prompt = f"  {workflow_prompt}\n"
    task = SqlAlchemyScheduledTaskStore(db_uri).create(
        scheduled_task_id=uuid.uuid4().hex,
        user_id="alice@example.com",
        **_create_body(prompt=prompt, session_mode="continue"),
    )
    url = f"/v1/scheduled-tasks/{task.id}"
    for change in (
        {"agent_id": builtin_agent_id(PI_NATIVE_AGENT_NAME)},
        {"agent_id": builtin_agent_id(CLAUDE_NATIVE_AGENT_NAME), "prompt": prompt},
    ):
        kept = await workflows_client.patch(url, json=change, headers=_headers())
        assert kept.status_code == 200, kept.text
        assert (kept.json()["prompt"], kept.json()["session_mode"]) == (prompt, "continue")
    # Native Codex invokes the skill with $, which changes what each run sends.
    rewritten = await workflows_client.patch(
        url, json={"agent_id": builtin_agent_id(CODEX_NATIVE_AGENT_NAME)}, headers=_headers()
    )
    assert rewritten.status_code == 400, rewritten.text
    assert rewritten.json()["error"]["message"] == CONTINUED_SESSION_MESSAGE


async def test_concurrent_edits_cant_combine_a_workflow_with_a_continued_session(
    workflows_client: httpx.AsyncClient, workflow_prompt: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each edit passes on its own snapshot; the locked row refuses the one that lands second."""
    created = await workflows_client.post(
        "/v1/scheduled-tasks", json=_create_body(), headers=_headers()
    )
    assert created.status_code == 200, created.text
    url = f"/v1/scheduled-tasks/{created.json()['id']}"
    check = scheduled_tasks_routes._workflow_reuse_problem
    checked = asyncio.Barrier(2)
    workflow_saved = asyncio.Event()

    async def check_together(
        prompt: str, session_mode: str, workflow_id: str | None = None
    ) -> str | None:
        problem = await check(prompt, session_mode, workflow_id)
        await checked.wait()
        if session_mode == "continue":
            await workflow_saved.wait()
        return problem

    async def add_workflow() -> httpx.Response:
        try:
            return await workflows_client.patch(
                url, json={"prompt": workflow_prompt}, headers=_headers()
            )
        finally:
            workflow_saved.set()

    monkeypatch.setattr(scheduled_tasks_routes, "_workflow_reuse_problem", check_together)
    async with asyncio.timeout(10):
        added, continued = await asyncio.gather(
            add_workflow(),
            workflows_client.patch(url, json={"session_mode": "continue"}, headers=_headers()),
        )
    assert added.status_code == 200, added.text
    assert continued.status_code == 400, continued.text
    assert continued.json()["error"]["message"] == CONTINUED_SESSION_MESSAGE
    saved = (await workflows_client.get(url, headers=_headers())).json()
    assert (saved["prompt"], saved["session_mode"]) == (workflow_prompt, "new")


def _workflow_create_body(workflow_id: str, **overrides: object) -> dict[str, object]:
    """A create body that names a saved workflow to run instead of a prompt."""
    body = {key: value for key, value in _create_body(**overrides).items() if key != "prompt"}
    return {**body, "workflow_id": workflow_id}


async def test_a_schedule_saved_with_a_workflow_starts_every_run_in_a_new_session(
    workflows_client: httpx.AsyncClient,
) -> None:
    """The server writes the prompt that runs the workflow, whatever an update says it is."""
    client = workflows_client
    workflow_id = await _save_workflow(client)
    refused = await client.post(
        "/v1/scheduled-tasks",
        json=_workflow_create_body(workflow_id, session_mode="continue"),
        headers=_headers(),
    )
    assert refused.status_code == 400, refused.text
    assert refused.json()["error"]["message"] == CONTINUED_SESSION_MESSAGE
    created = await client.post(
        "/v1/scheduled-tasks",
        json={**_workflow_create_body(workflow_id), "workflow_details": "Only bugs"},
        headers=_headers(),
    )
    assert created.status_code == 200, created.text
    task = created.json()
    assert task["prompt"] == f"{_workflow_run_prompt(workflow_id)}\n\nOnly bugs"
    assert (task["workflow_id"], task["workflow_details"]) == (workflow_id, "Only bugs")
    url = f"/v1/scheduled-tasks/{task['id']}"
    continuing = await client.patch(url, json={"session_mode": "continue"}, headers=_headers())
    assert continuing.status_code == 400, continuing.text
    assert continuing.json()["error"]["message"] == CONTINUED_SESSION_MESSAGE
    # A prompt an agent rewords can't make it something that may continue a session.
    reworded = await client.patch(
        url,
        json={"session_mode": "continue", "prompt": "Run my saved workflow Triage"},
        headers=_headers(),
    )
    assert reworded.status_code == 400, reworded.text
    assert reworded.json()["error"]["message"] == scheduled_tasks_routes._WORKFLOW_PROMPT_OWNED_MSG
    saved = (await client.get(url, headers=_headers())).json()
    assert (saved["prompt"], saved["session_mode"]) == (task["prompt"], "new")


async def test_only_an_explicit_null_stops_a_schedule_running_its_workflow(
    workflows_client: httpx.AsyncClient,
) -> None:
    client = workflows_client
    workflow_id = await _save_workflow(client)
    created = await client.post(
        "/v1/scheduled-tasks", json=_workflow_create_body(workflow_id), headers=_headers()
    )
    assert created.status_code == 200, created.text
    task = created.json()
    url = f"/v1/scheduled-tasks/{task['id']}"
    # The agent tool resends the saved prompt with every update.
    renamed = await client.patch(
        url, json={"name": "renamed", "prompt": task["prompt"]}, headers=_headers()
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["workflow_id"] == workflow_id
    detailed = await client.patch(url, json={"workflow_details": "Only bugs"}, headers=_headers())
    assert detailed.status_code == 200, detailed.text
    assert detailed.json()["prompt"] == f"{_workflow_run_prompt(workflow_id)}\n\nOnly bugs"
    assert detailed.json()["workflow_details"] == "Only bugs"
    other_id = await _save_workflow(client, name="Other")
    replaced = await client.patch(url, json={"workflow_id": other_id}, headers=_headers())
    assert replaced.status_code == 200, replaced.text
    assert replaced.json()["prompt"] == (
        f'/workflow Run the saved workflow "Other" (ID {other_id}).\n\nOnly bugs'
    )
    restored = await client.patch(url, json={"workflow_id": workflow_id}, headers=_headers())
    assert restored.status_code == 200, restored.text
    cleared = await client.patch(url, json={"workflow_details": None}, headers=_headers())
    assert cleared.status_code == 200, cleared.text
    assert (cleared.json()["prompt"], cleared.json()["workflow_id"]) == (
        _workflow_run_prompt(workflow_id),
        workflow_id,
    )
    assert cleared.json()["workflow_details"] == ""
    reworded = await client.patch(
        url, json={"prompt": "Summarize overnight activity"}, headers=_headers()
    )
    assert reworded.status_code == 400, reworded.text
    assert reworded.json()["error"]["message"] == scheduled_tasks_routes._WORKFLOW_PROMPT_OWNED_MSG
    for change in (
        {"workflow_id": None},
        {"workflow_id": None, "prompt": _workflow_run_prompt(workflow_id)},
    ):
        refused = await client.patch(url, json=change, headers=_headers())
        assert refused.status_code == 400, refused.text
        assert (
            refused.json()["error"]["message"]
            == scheduled_tasks_routes._STOP_WORKFLOW_NEEDS_PROMPT_MSG
        )
    stopped = await client.patch(
        url,
        json={"workflow_id": None, "prompt": "Summarize overnight activity"},
        headers=_headers(),
    )
    assert stopped.status_code == 200, stopped.text
    assert (stopped.json()["workflow_id"], stopped.json()["workflow_details"]) == (None, None)
    contradicts = await client.patch(
        url,
        json={"workflow_id": None, "prompt": _workflow_run_prompt(workflow_id)},
        headers=_headers(),
    )
    assert contradicts.status_code == 400, contradicts.text
    continuing = await client.patch(url, json={"session_mode": "continue"}, headers=_headers())
    assert continuing.status_code == 200, continuing.text


async def test_a_prompt_in_the_exact_form_saves_the_workflow_it_runs(
    workflows_client: httpx.AsyncClient, workflow_prompt: str, db_uri: str
) -> None:
    """Older clients write the run message themselves, and older servers stored nothing else."""
    client = workflows_client
    workflow_id = workflow_prompt.split("(ID ")[1][:32]
    created = await client.post(
        "/v1/scheduled-tasks",
        json=_create_body(prompt=f"{workflow_prompt}\n\nOnly bugs"),
        headers=_headers(),
    )
    assert created.status_code == 200, created.text
    assert (created.json()["workflow_id"], created.json()["workflow_details"]) == (
        workflow_id,
        "Only bugs",
    )
    store = SqlAlchemyScheduledTaskStore(db_uri)
    assert store.get(created.json()["id"]).workflow_id == workflow_id
    legacy = store.create(
        scheduled_task_id=uuid.uuid4().hex,
        user_id="alice@example.com",
        **_create_body(prompt=workflow_prompt),
    )
    assert legacy.workflow_id is None
    url = f"/v1/scheduled-tasks/{legacy.id}"
    assert (await client.get(url, headers=_headers())).json()["workflow_id"] == workflow_id
    continuing = await client.patch(url, json={"session_mode": "continue"}, headers=_headers())
    assert continuing.status_code == 400, continuing.text
    detailed = await client.patch(
        url, json={"workflow_details": "Only flakes"}, headers=_headers()
    )
    assert detailed.status_code == 200, detailed.text
    assert store.get(legacy.id).workflow_id == workflow_id


async def test_an_unchanged_workflow_doesnt_block_other_edits_once_it_is_gone(
    workflows_client: httpx.AsyncClient,
) -> None:
    client = workflows_client
    workflow_id = await _save_workflow(client)
    created = await client.post(
        "/v1/scheduled-tasks",
        json={**_workflow_create_body(workflow_id), "workflow_details": "Only bugs"},
        headers=_headers(),
    )
    assert created.status_code == 200, created.text
    task = created.json()
    url = f"/v1/scheduled-tasks/{task['id']}"
    deleted = await client.delete(f"/v1/workflows/{workflow_id}", headers=_headers())
    assert deleted.status_code == 200, deleted.text
    # Resending the workflow and details it runs, however they're trimmed, leaves them be.
    renamed = await client.patch(
        url,
        json={"name": "renamed", "workflow_id": workflow_id, "workflow_details": " Only bugs\n"},
        headers=_headers(),
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["prompt"] == task["prompt"]
    # Another agent's harness invokes the workflow skill its own way.
    switched = await client.patch(
        url, json={"agent_id": builtin_agent_id(CODEX_NATIVE_AGENT_NAME)}, headers=_headers()
    )
    assert switched.status_code == 200, switched.text
    assert switched.json()["prompt"] == f"${task['prompt'][1:]}"
    # Changing what it runs needs a workflow its owner can run.
    detailed = await client.patch(
        url, json={"workflow_details": "Only flakes"}, headers=_headers()
    )
    assert detailed.status_code == 400, detailed.text
    assert detailed.json()["error"]["message"].startswith("workflow_not_found")


async def test_a_prompt_an_older_server_rewrote_decides_what_the_task_runs(
    workflows_client: httpx.AsyncClient, db_uri: str
) -> None:
    """Its later edit leaves the stored workflow behind; edits still save and realign it."""
    client = workflows_client
    workflow_id = await _save_workflow(client)
    created = await client.post(
        "/v1/scheduled-tasks", json=_workflow_create_body(workflow_id), headers=_headers()
    )
    assert created.status_code == 200, created.text
    task_id = created.json()["id"]
    store = SqlAlchemyScheduledTaskStore(db_uri)
    # A server that doesn't store workflows writes only the prompt.
    store.update(task_id, prompt="Summarize overnight activity")
    assert store.get(task_id).workflow_id == workflow_id
    url = f"/v1/scheduled-tasks/{task_id}"
    assert (await client.get(url, headers=_headers())).json()["workflow_id"] is None
    paused = await client.patch(url, json={"state": "paused"}, headers=_headers())
    assert paused.status_code == 200, paused.text
    assert store.get(task_id).workflow_id is None
    continuing = await client.patch(url, json={"session_mode": "continue"}, headers=_headers())
    assert continuing.status_code == 200, continuing.text


async def test_a_run_message_inside_other_text_keeps_it(
    workflows_client: httpx.AsyncClient, workflow_prompt: str, db_uri: str
) -> None:
    """The server rewrites only a bare run message, so it never drops a header around one."""
    client = workflows_client
    prompt = f"<!-- omnigent-trigger v1 {{}} -->\n{workflow_prompt}"
    task = SqlAlchemyScheduledTaskStore(db_uri).create(
        scheduled_task_id=uuid.uuid4().hex,
        user_id="alice@example.com",
        **_create_body(prompt=prompt),
    )
    url = f"/v1/scheduled-tasks/{task.id}"
    other_id = await _save_workflow(client, name="Other")
    for change in ({"workflow_details": "Only bugs"}, {"workflow_id": other_id}):
        refused = await client.patch(url, json=change, headers=_headers())
        assert refused.status_code == 400, refused.text
        assert (
            refused.json()["error"]["message"]
            == scheduled_tasks_routes._WORKFLOW_PROMPT_WRAPPED_MSG
        )
    switched = await client.patch(
        url, json={"agent_id": builtin_agent_id(CODEX_NATIVE_AGENT_NAME)}, headers=_headers()
    )
    assert switched.status_code == 200, switched.text
    assert switched.json()["prompt"] == prompt


async def test_a_workflow_runs_with_its_agents_skill_prefix(
    workflows_client: httpx.AsyncClient,
) -> None:
    workflow_id = await _save_workflow(workflows_client)
    created = await workflows_client.post(
        "/v1/scheduled-tasks",
        json=_workflow_create_body(
            workflow_id, agent_id=builtin_agent_id(CODEX_NATIVE_AGENT_NAME)
        ),
        headers=_headers(),
    )
    assert created.status_code == 200, created.text
    assert created.json()["prompt"] == f"${_workflow_run_prompt(workflow_id)[1:]}"


async def test_an_edit_checked_before_a_concurrent_attach_cant_replace_its_prompt(
    workflows_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The edit checked while the task ran no workflow lands second, and is refused."""
    client = workflows_client
    workflow_id = await _save_workflow(client)
    created = await client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    assert created.status_code == 200, created.text
    url = f"/v1/scheduled-tasks/{created.json()['id']}"
    check = scheduled_tasks_routes._workflow_reuse_problem
    checked = asyncio.Barrier(2)
    workflow_saved = asyncio.Event()

    async def check_together(
        prompt: str, session_mode: str, workflow_id: str | None = None
    ) -> str | None:
        problem = await check(prompt, session_mode, workflow_id)
        await checked.wait()
        if workflow_id is None:
            await workflow_saved.wait()
        return problem

    async def attach_workflow() -> httpx.Response:
        try:
            return await client.patch(url, json={"workflow_id": workflow_id}, headers=_headers())
        finally:
            workflow_saved.set()

    monkeypatch.setattr(scheduled_tasks_routes, "_workflow_reuse_problem", check_together)
    async with asyncio.timeout(10):
        attached, reworded = await asyncio.gather(
            attach_workflow(),
            client.patch(url, json={"prompt": "Summarize overnight activity"}, headers=_headers()),
        )
    assert attached.status_code == 200, attached.text
    assert reworded.status_code == 409, reworded.text
    assert reworded.json()["error"]["message"] == scheduled_tasks_routes._WORKFLOW_CHANGED_MSG
    saved = (await client.get(url, headers=_headers())).json()
    assert (saved["prompt"], saved["workflow_id"]) == (
        _workflow_run_prompt(workflow_id),
        workflow_id,
    )


@pytest.mark.parametrize(
    "change",
    [{"agent_id": builtin_agent_id(CODEX_NATIVE_AGENT_NAME)}, {"workflow_details": "Only flakes"}],
    ids=["agent-only", "details-only"],
)
async def test_an_edit_derived_before_a_concurrent_detach_cant_restore_the_workflow(
    workflows_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    change: dict[str, object],
) -> None:
    """An edit whose run message came from the snapshot lands after a detach, and is refused."""
    client = workflows_client
    workflow_id = await _save_workflow(client)
    created = await client.post(
        "/v1/scheduled-tasks",
        json={**_workflow_create_body(workflow_id), "workflow_details": "Only bugs"},
        headers=_headers(),
    )
    assert created.status_code == 200, created.text
    url = f"/v1/scheduled-tasks/{created.json()['id']}"
    check = scheduled_tasks_routes._workflow_reuse_problem
    checked = asyncio.Barrier(2)
    detached = asyncio.Event()

    async def check_together(
        prompt: str, session_mode: str, workflow_id: str | None = None
    ) -> str | None:
        problem = await check(prompt, session_mode, workflow_id)
        await checked.wait()
        if workflow_id is not None:
            await detached.wait()
        return problem

    async def detach() -> httpx.Response:
        try:
            return await client.patch(
                url,
                json={"workflow_id": None, "prompt": "Summarize overnight activity"},
                headers=_headers(),
            )
        finally:
            detached.set()

    monkeypatch.setattr(scheduled_tasks_routes, "_workflow_reuse_problem", check_together)
    async with asyncio.timeout(10):
        stopped, stale = await asyncio.gather(
            detach(), client.patch(url, json=change, headers=_headers())
        )
    assert stopped.status_code == 200, stopped.text
    assert stale.status_code == 409, stale.text
    assert stale.json()["error"]["message"] == scheduled_tasks_routes._WORKFLOW_CHANGED_MSG
    saved = (await client.get(url, headers=_headers())).json()
    assert (saved["prompt"], saved["workflow_id"]) == ("Summarize overnight activity", None)


async def test_a_resent_prompt_cant_undo_a_detach_that_lands_first(
    workflows_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The agent tool resends the current prompt with a rename; it saves nothing new."""
    client = workflows_client
    workflow_id = await _save_workflow(client)
    created = await client.post(
        "/v1/scheduled-tasks", json=_workflow_create_body(workflow_id), headers=_headers()
    )
    assert created.status_code == 200, created.text
    task = created.json()
    url = f"/v1/scheduled-tasks/{task['id']}"
    align = scheduled_tasks_routes._align_stored_workflow
    read = threading.Event()
    detached = threading.Event()

    def align_after_detach(existing: Any, fields: dict[str, Any]) -> bool:
        # Runs in a worker thread, so waiting here leaves the detach free to land.
        if fields.get("name") == "renamed":
            read.set()
            assert detached.wait(timeout=10)
        return align(existing, fields)

    async def detach() -> httpx.Response:
        await asyncio.to_thread(read.wait, 10)
        try:
            return await client.patch(
                url,
                json={"workflow_id": None, "prompt": "Summarize overnight activity"},
                headers=_headers(),
            )
        finally:
            detached.set()

    monkeypatch.setattr(scheduled_tasks_routes, "_align_stored_workflow", align_after_detach)
    async with asyncio.timeout(15):
        renamed, stopped = await asyncio.gather(
            client.patch(
                url, json={"name": "renamed", "prompt": task["prompt"]}, headers=_headers()
            ),
            detach(),
        )
    assert stopped.status_code == 200, stopped.text
    assert renamed.status_code == 200, renamed.text
    saved = (await client.get(url, headers=_headers())).json()
    assert (saved["name"], saved["prompt"], saved["workflow_id"]) == (
        "renamed",
        "Summarize overnight activity",
        None,
    )


async def test_an_agent_switch_read_before_a_concurrent_attach_conflicts(
    workflows_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whether the new agent needs another skill prefix was decided without the workflow."""
    client = workflows_client
    workflow_id = await _save_workflow(client)
    created = await client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    assert created.status_code == 200, created.text
    url = f"/v1/scheduled-tasks/{created.json()['id']}"
    codex = builtin_agent_id(CODEX_NATIVE_AGENT_NAME)
    align = scheduled_tasks_routes._align_stored_workflow
    read = threading.Event()
    attached = threading.Event()

    def align_after_attach(existing: Any, fields: dict[str, Any]) -> bool:
        # Runs in a worker thread, so waiting here leaves the attach free to land.
        if fields.get("agent_id") == codex:
            read.set()
            assert attached.wait(timeout=10)
        return align(existing, fields)

    async def attach() -> httpx.Response:
        await asyncio.to_thread(read.wait, 10)
        try:
            return await client.patch(url, json={"workflow_id": workflow_id}, headers=_headers())
        finally:
            attached.set()

    monkeypatch.setattr(scheduled_tasks_routes, "_align_stored_workflow", align_after_attach)
    async with asyncio.timeout(15):
        switched, attaching = await asyncio.gather(
            client.patch(url, json={"agent_id": codex}, headers=_headers()), attach()
        )
    assert attaching.status_code == 200, attaching.text
    assert switched.status_code == 409, switched.text
    assert switched.json()["error"]["message"] == scheduled_tasks_routes._WORKFLOW_CHANGED_MSG
    saved = (await client.get(url, headers=_headers())).json()
    # The run message still matches the agent the task runs.
    assert (saved["agent_id"], saved["prompt"]) == (
        builtin_agent_id(CLAUDE_NATIVE_AGENT_NAME),
        _workflow_run_prompt(workflow_id),
    )


async def test_the_copy_carries_history_for_its_own_agent_not_the_tasks(
    auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server.scheduled import source_session
    from omnigent.stores.conversation_store import FORK_CARRY_HISTORY_LABEL_KEY

    claude = builtin_agent_id(CLAUDE_NATIVE_AGENT_NAME)
    # Only the session's agent rebuilds a copied transcript; the task's doesn't.
    monkeypatch.setattr(
        source_session, "carries_native_history", lambda harness: harness == "claude-native"
    )
    created = await auth_client.post(
        "/v1/scheduled-tasks",
        json=_create_body(
            source_session_id=_session_with_history(db_uri),
            agent_id=builtin_agent_id(CODEX_NATIVE_AGENT_NAME),
        ),
        headers=_headers(),
    )
    assert created.status_code == 200, created.text

    copy = SqlAlchemyConversationStore(db_uri).get_conversation(
        created.json()["source_session_id"]
    )
    assert copy is not None and copy.agent_id == claude
    assert copy.labels.get(FORK_CARRY_HISTORY_LABEL_KEY) == "1"


@pytest.mark.parametrize(
    "codex_hint", [False, True], ids=["project-patch", "cursor-with-codex-hint"]
)
async def test_runs_need_an_agent_that_can_open_the_sessions_file_attachments(
    auth_client: httpx.AsyncClient, db_uri: str, codex_hint: bool
) -> None:
    from omnigent.entities import MessageData, NewConversationItem
    from omnigent.native.native_coding_agents import CURSOR_NATIVE_AGENT_NAME, PI_NATIVE_AGENT_NAME

    source_id = _owned_session(db_uri)
    stored = SqlAlchemyFileStore(db_uri).create(
        filename="sample.zip", bytes=4, session_id=source_id
    )
    SqlAlchemyConversationStore(db_uri).append(
        source_id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_1",
                data=MessageData(
                    role="user",
                    content=[
                        {"type": "input_text", "text": "summarize this"},
                        {"type": "input_file", "file_id": stored.id, "filename": "sample.zip"},
                    ],
                ),
            ),
            NewConversationItem(
                type="message",
                response_id="resp_1",
                data=MessageData(
                    role="assistant",
                    content=[{"type": "output_text", "text": "done"}],
                    agent="claude-native",
                ),
            ),
        ],
    )
    agent = builtin_agent_id(CURSOR_NATIVE_AGENT_NAME if codex_hint else PI_NATIVE_AGENT_NAME)
    projects = SqlAlchemyProjectStore(db_uri)
    codex_project = projects.create(
        uuid.uuid4().hex, "Other harness", "alice@example.com", config={"harness": "codex-native"}
    )
    body = _create_body(source_session_id=source_id, agent_id=agent)
    if codex_hint:
        body.update(project_id=codex_project.id, permission_mode="default")
    rejected = await auth_client.post("/v1/scheduled-tasks", json=body, headers=_headers())
    assert rejected.status_code == 400, rejected.text
    assert "sample.zip" in rejected.json()["error"]["message"]
    if codex_hint:
        return

    created = await auth_client.post(
        "/v1/scheduled-tasks", json=_create_body(source_session_id=source_id), headers=_headers()
    )
    assert created.status_code == 200, created.text
    url = f"/v1/scheduled-tasks/{created.json()['id']}"
    switched = await auth_client.patch(url, json={"agent_id": agent}, headers=_headers())
    assert switched.status_code == 400, switched.text
    assert "sample.zip" in switched.json()["error"]["message"]

    SqlAlchemyConversationStore(db_uri).append(
        created.json()["source_session_id"],
        [_message("assistant", "resp_2", "later") for _ in range(1000)],
    )
    claude_project = projects.create(
        uuid.uuid4().hex, "Same harness", "alice@example.com", config={"harness": "claude-native"}
    )
    for patch in (
        {"permission_mode": "default"},
        {"project_id": claude_project.id},
        {"project_id": codex_project.id},
    ):
        with recorded_statements(db_uri, own_work_only=True) as statements:
            changed = await auth_client.patch(url, json=patch, headers=_headers())
        assert changed.status_code == 200, changed.text
        assert statements
        file_reads = sum("from files" in sql.lower() for sql in statements)
        transcript_reads = sum("from conversation_items" in sql.lower() for sql in statements)
        assert (file_reads, transcript_reads) == (0, 0)


@pytest.mark.parametrize("source_drops_its_file", [False, True])
async def test_a_failed_create_deletes_the_copy_with_its_file_rows(
    auth_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    source_drops_its_file: bool,
) -> None:
    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.server.scheduled import source_session

    source_id = _session_with_history(db_uri)
    files = SqlAlchemyFileStore(db_uri)
    files.create(filename="notes.txt", bytes=5, session_id=source_id)
    copies: list[tuple[str, list[str]]] = []
    copy_session = source_session.copy_session

    def _recording_copy(**kwargs: Any) -> Any:
        conv = copy_session(**kwargs)
        copies.append((conv.id, [stored.filename for stored in files.list(conv.id).data]))
        return conv

    def _failing_create(*args: Any, **kwargs: Any) -> None:
        if source_drops_its_file:
            # The copy then holds the blob's last row, and the blob won't delete.
            files.delete_all_for_session(source_id)
        raise OmnigentError("store unavailable", code=ErrorCode.INVALID_INPUT)

    def _failing_blob_delete(self: Any, key: str) -> None:
        raise OSError("storage unavailable")

    monkeypatch.setattr(source_session, "copy_session", _recording_copy)
    monkeypatch.setattr(SqlAlchemyScheduledTaskStore, "create", _failing_create)
    monkeypatch.setattr(LocalArtifactStore, "delete", _failing_blob_delete)
    resp = await auth_client.post(
        "/v1/scheduled-tasks", json=_create_body(source_session_id=source_id), headers=_headers()
    )
    assert resp.status_code == 400, resp.text

    # The copy and the file row it had are gone; the source keeps its own file.
    ((copy_id, copied_files),) = copies
    assert copied_files == ["notes.txt"]
    assert SqlAlchemyConversationStore(db_uri).get_conversation(copy_id) is None
    assert files.list(copy_id).data == []
    kept = [] if source_drops_its_file else ["notes.txt"]
    assert [stored.filename for stored in files.list(source_id).data] == kept


@pytest.mark.parametrize("failure", [None, "missing source", "store create", "scheduler add"])
async def test_create_saves_the_store_allocated_id_and_releases_an_unsaved_one(
    auth_client: httpx.AsyncClient,
    auth_app: FastAPI,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    failure: str | None,
) -> None:
    import threading

    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.stores.conversation_store import SCHEDULED_TASK_SOURCE_LABEL_KEY

    # A deployment's own ID, in the UUID form the SQL store's columns hold.
    allocated = uuid.uuid5(uuid.NAMESPACE_URL, "https://example.com/automations/1").hex
    calls: list[tuple[str, object]] = []
    # Both may reach an external service, so they run off the event loop.
    threads: set[int] = set()

    def _allocate(self: Any, *, user_id: str | None, name: str) -> str:
        threads.add(threading.get_ident())
        calls.append(("allocate", (user_id, name)))
        return allocated

    def _release(self: Any, scheduled_task_id: str) -> None:
        threads.add(threading.get_ident())
        calls.append(("release", scheduled_task_id))
        # Best-effort: the client still gets the original error.
        raise RuntimeError("release unavailable")

    def _failing_create(*args: Any, **kwargs: Any) -> None:
        raise OmnigentError("store unavailable", code=ErrorCode.INVALID_INPUT)

    monkeypatch.setattr(SqlAlchemyScheduledTaskStore, "allocate_scheduled_task_id", _allocate)
    monkeypatch.setattr(SqlAlchemyScheduledTaskStore, "release_scheduled_task_id", _release)
    if failure == "store create":
        monkeypatch.setattr(SqlAlchemyScheduledTaskStore, "create", _failing_create)
    if failure == "scheduler add":

        def _failing_add(task: Any) -> None:
            raise RuntimeError("scheduler unavailable")

        monkeypatch.setattr(auth_app.state.scheduled_task_scheduler, "add", _failing_add)
    source_id = uuid.uuid4().hex if failure == "missing source" else _session_with_history(db_uri)

    if failure == "scheduler add":
        # The save persisted the row; a registration failure afterwards must
        # not release its ID, and the task must survive for a retry.
        with pytest.raises(RuntimeError, match="scheduler unavailable"):
            await auth_client.post(
                "/v1/scheduled-tasks",
                json=_create_body(source_session_id=source_id),
                headers=_headers(),
            )
        assert calls == [("allocate", ("alice@example.com", "nightly triage"))]
        assert SqlAlchemyScheduledTaskStore(db_uri).get(allocated) is not None
        return

    resp = await auth_client.post(
        "/v1/scheduled-tasks", json=_create_body(source_session_id=source_id), headers=_headers()
    )

    allocation = ("allocate", ("alice@example.com", "nightly triage"))
    assert threads and threading.get_ident() not in threads
    if failure is not None:
        assert resp.status_code == (404 if failure == "missing source" else 400), resp.text
        assert calls == [allocation, ("release", allocated)]
        return
    assert resp.status_code == 200, resp.text
    assert resp.json()["id"] == allocated
    copy = SqlAlchemyConversationStore(db_uri).get_conversation(resp.json()["source_session_id"])
    assert copy is not None and copy.labels[SCHEDULED_TASK_SOURCE_LABEL_KEY] == allocated
    assert calls == [allocation]


@pytest.mark.parametrize("stage", ["allocate", "release"])
async def test_a_cancelled_create_waits_to_release_its_id(
    auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    import threading

    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    unblock = threading.Event()
    allocated = uuid.uuid5(uuid.NAMESPACE_URL, "https://example.com/automations/2").hex
    released: list[str] = []

    def _hold() -> None:
        loop.call_soon_threadsafe(entered.set)
        assert unblock.wait(5)

    def _allocate(self: Any, *, user_id: str | None, name: str) -> str:
        if stage == "allocate":
            _hold()
        return allocated

    def _release(self: Any, scheduled_task_id: str) -> None:
        if stage == "release":
            _hold()
        released.append(scheduled_task_id)

    monkeypatch.setattr(SqlAlchemyScheduledTaskStore, "allocate_scheduled_task_id", _allocate)
    monkeypatch.setattr(SqlAlchemyScheduledTaskStore, "release_scheduled_task_id", _release)
    # A missing source fails the create after allocation, so its release runs.
    source_id = uuid.uuid4().hex if stage == "release" else _session_with_history(db_uri)
    pending = asyncio.create_task(
        auth_client.post(
            "/v1/scheduled-tasks",
            json=_create_body(source_session_id=source_id),
            headers=_headers(),
        )
    )
    await asyncio.wait_for(entered.wait(), 5)
    # A second cancellation must not interrupt the wait either.
    for _ in range(2):
        pending.cancel()
        await asyncio.sleep(0)
    done, _ = await asyncio.wait({pending}, timeout=0.2)
    assert not done
    unblock.set()
    with contextlib.suppress(asyncio.CancelledError):
        await asyncio.wait_for(pending, 5)

    assert released == [allocated]
    assert SqlAlchemyScheduledTaskStore(db_uri).get(allocated) is None


async def test_a_copy_that_cannot_take_every_file_is_deleted(
    auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_id = _session_with_history(db_uri)
    files = SqlAlchemyFileStore(db_uri)
    for filename in ("notes.txt", "more.txt"):
        files.create(filename=filename, bytes=5, session_id=source_id)
    conversations = SqlAlchemyConversationStore(db_uri)
    before = {conv.id for conv in conversations.list_conversations(limit=100).data}
    create = SqlAlchemyFileStore.create
    copy_rows: list[str] = []

    def _second_copy_row_fails(self: Any, *args: Any, **kwargs: Any) -> Any:
        if kwargs.get("session_id") != source_id:
            copy_rows.append(kwargs["session_id"])
            if len(copy_rows) == 2:
                raise RuntimeError("database unavailable")
        return create(self, *args, **kwargs)

    monkeypatch.setattr(SqlAlchemyFileStore, "create", _second_copy_row_fails)
    resp = await auth_client.post(
        "/v1/scheduled-tasks", json=_create_body(source_session_id=source_id), headers=_headers()
    )

    assert resp.status_code == 500, resp.text
    # The partial copy and the row it did get are gone; the source keeps its files.
    assert {conv.id for conv in conversations.list_conversations(limit=100).data} == before
    assert files.list(copy_rows[0]).data == []
    assert sorted(stored.filename for stored in files.list(source_id).data) == [
        "more.txt",
        "notes.txt",
    ]


@pytest.mark.parametrize("stage", ["copy", "user", "grant"])
async def test_a_cancelled_create_deletes_the_copy_once_its_writes_settle(
    auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    import threading

    from omnigent.server.scheduled import source_session

    source_id = _session_with_history(db_uri)
    conversations = SqlAlchemyConversationStore(db_uri)
    before = {conv.id for conv in conversations.list_conversations(limit=100).data}
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()

    def _held(call: Callable[..., Any]) -> Callable[..., Any]:
        # The write commits, then its thread waits past the cancellation.
        def held(*args: Any, **kwargs: Any) -> Any:
            result = call(*args, **kwargs)
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            return result

        return held

    released: list[str] = []
    monkeypatch.setattr(
        SqlAlchemyScheduledTaskStore,
        "release_scheduled_task_id",
        lambda self, scheduled_task_id: released.append(scheduled_task_id),
    )
    if stage == "copy":
        monkeypatch.setattr(source_session, "copy_session", _held(source_session.copy_session))
    else:
        name = "ensure_user" if stage == "user" else "grant"
        monkeypatch.setattr(
            SqlAlchemyPermissionStore, name, _held(getattr(SqlAlchemyPermissionStore, name))
        )
    pending = asyncio.create_task(
        auth_client.post(
            "/v1/scheduled-tasks",
            json=_create_body(source_session_id=source_id),
            headers=_headers(),
        )
    )
    # CI can stall the event loop for several seconds, so the waits scale with CI's budget.
    await asyncio.wait_for(entered.wait(), budget(5))
    pending.cancel()
    await asyncio.sleep(0)
    # A second cancellation must not interrupt the cleanup.
    pending.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(pending, budget(5))

    assert {conv.id for conv in conversations.list_conversations(limit=100).data} == before
    assert len(released) == 1


async def test_a_copy_takes_only_attachments_the_deployment_accepts(
    auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_id = _session_with_history(db_uri)
    SqlAlchemyFileStore(db_uri).create(filename="bundle.zip", bytes=5, session_id=source_id)
    conversations = SqlAlchemyConversationStore(db_uri)
    before = {conv.id for conv in conversations.list_conversations(limit=100).data}
    monkeypatch.setattr(
        "omnigent.server.server_config.load_server_config",
        lambda: {"filesystem_attachment_denied_extensions": ["zip"]},
    )

    resp = await auth_client.post(
        "/v1/scheduled-tasks", json=_create_body(source_session_id=source_id), headers=_headers()
    )

    assert resp.status_code == 415, resp.text
    # Refused before anything is copied.
    assert {conv.id for conv in conversations.list_conversations(limit=100).data} == before


@pytest.mark.parametrize("failing", ["label clear", "task delete"])
async def test_deleting_the_automation_keeps_its_copy_as_an_ordinary_session(
    auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    from omnigent.stores.conversation_store import SCHEDULED_TASK_SOURCE_LABEL_KEY

    source_id = _session_with_history(db_uri, title="Daily alerts")
    created = (
        await auth_client.post(
            "/v1/scheduled-tasks",
            json=_create_body(source_session_id=source_id),
            headers=_headers(),
        )
    ).json()
    copy_id = created["source_session_id"]
    conversations = SqlAlchemyConversationStore(db_uri)
    copy = conversations.get_conversation(copy_id)
    assert copy is not None and copy.title == "Daily alerts"

    # Either step failing fails the delete with the automation and its label kept,
    # so a retry can finish.
    def _unavailable(self: Any, *args: Any, **kwargs: Any) -> None:
        raise RuntimeError("database unavailable")

    with monkeypatch.context() as broken:
        if failing == "label clear":
            broken.setattr(SqlAlchemyConversationStore, "delete_label", _unavailable)
        else:
            broken.setattr(SqlAlchemyScheduledTaskStore, "delete", _unavailable)
        with pytest.raises(RuntimeError):
            await auth_client.delete(f"/v1/scheduled-tasks/{created['id']}", headers=_headers())
    still = await auth_client.get(f"/v1/scheduled-tasks/{created['id']}", headers=_headers())
    assert still.status_code == 200, still.text
    labelled = conversations.get_conversation(copy_id)
    assert labelled is not None
    assert labelled.labels[SCHEDULED_TASK_SOURCE_LABEL_KEY] == created["id"]

    deleted = await auth_client.delete(f"/v1/scheduled-tasks/{created['id']}", headers=_headers())

    assert deleted.status_code == 200, deleted.text
    kept = conversations.get_conversation(copy_id)
    assert kept is not None
    assert SCHEDULED_TASK_SOURCE_LABEL_KEY not in kept.labels


async def test_cancelling_a_delete_waiting_for_the_registration_lock_keeps_the_label(
    auth_client: httpx.AsyncClient,
    auth_app: FastAPI,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancellation while a delete waits for the task lock keeps the label.

    The delete takes the task's registration lock before it clears the source
    session's automation label, so a cancellation while a concurrent mutation
    holds the lock leaves the automation and its source exactly as they were.
    """
    from omnigent.stores.conversation_store import SCHEDULED_TASK_SOURCE_LABEL_KEY

    source_id = _session_with_history(db_uri, title="Daily alerts")
    created = (
        await auth_client.post(
            "/v1/scheduled-tasks",
            json=_create_body(source_session_id=source_id),
            headers=_headers(),
        )
    ).json()
    copy_id = created["source_session_id"]
    conversations = SqlAlchemyConversationStore(db_uri)
    store = auth_app.state.scheduled_task_store
    original_update = store.update
    writing, release = threading.Event(), threading.Event()

    def slow_update(scheduled_task_id, **kwargs):
        writing.set()
        assert release.wait(15)
        return original_update(scheduled_task_id, **kwargs)

    monkeypatch.setattr(store, "update", slow_update)
    # A concurrent edit holds the task's registration lock inside its write.
    holder = asyncio.ensure_future(
        auth_client.patch(
            f"/v1/scheduled-tasks/{created['id']}",
            json={"state": "paused"},
            headers=_headers(),
        )
    )
    try:
        assert await asyncio.to_thread(writing.wait, 15)
        # The delete waits for the lock before touching the source's label.
        deleting = asyncio.ensure_future(
            auth_client.delete(f"/v1/scheduled-tasks/{created['id']}", headers=_headers())
        )
        for _ in range(50):
            await asyncio.sleep(0)
        await asyncio.sleep(0.1)
        assert not deleting.done()
        deleting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await deleting
    finally:
        release.set()
    assert (await holder).status_code == 200
    # The undeleted automation keeps its source label and its task.
    still = conversations.get_conversation(copy_id)
    assert still is not None
    assert still.labels[SCHEDULED_TASK_SOURCE_LABEL_KEY] == created["id"]
    assert store.get(created["id"]) is not None


async def test_a_patch_that_picks_a_session_takes_no_agent_copy(
    auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A picked session keeps the agent it runs, so switching to it copies nothing."""
    from omnigent.native.native_coding_agents import CODEX_NATIVE_AGENT_NAME

    created = (
        await auth_client.post(
            "/v1/scheduled-tasks", json=_create_body(session_mode="continue"), headers=_headers()
        )
    ).json()
    copies: list[str] = []

    def _copy(
        agent_store: object, artifact_store: object, agent: SimpleNamespace, user_id: object
    ) -> SimpleNamespace:
        # Stands in for an agent shared by another user, which binding copies;
        # this app has no fixture for one.
        copies.append(agent.id)
        return SimpleNamespace(id=uuid.uuid4().hex)

    monkeypatch.setattr(scheduled_tasks_routes, "agent_for_user", _copy)
    codex = builtin_agent_id(CODEX_NATIVE_AGENT_NAME)
    session_id = _owned_session(db_uri, agent_id=codex)

    patched = await auth_client.patch(
        f"/v1/scheduled-tasks/{created['id']}",
        json={"agent_id": codex, "session_id": session_id},
        headers=_headers(),
    )

    assert patched.status_code == 200, patched.text
    assert (patched.json()["agent_id"], patched.json()["session_id"]) == (codex, session_id)

    # Picking a session that skips approval checks the requested mode, else the stored one.
    full_access = _owned_session(
        db_uri,
        agent_id=codex,
        terminal_launch_args=["--sandbox", "danger-full-access", "--ask-for-approval", "never"],
    )
    for update, status in (
        ({"permission_mode": "full-access"}, 200),
        ({}, 200),
        ({"permission_mode": "approve-for-me"}, 400),
        # Without a mode, the task wakes the session in its own mode.
        ({"permission_mode": None}, 200),
    ):
        picked = await auth_client.patch(
            f"/v1/scheduled-tasks/{created['id']}",
            json={"session_id": full_access, **update},
            headers=_headers(),
        )
        assert picked.status_code == status, (update, picked.text)
        if status == 400:
            assert "which skips approval" in picked.json()["error"]["message"]
    # Changing only the mode is checked against the session the task continues.
    for permission_mode, status in (("approve-for-me", 400), (None, 200), ("bypass", 200)):
        changed = await auth_client.patch(
            f"/v1/scheduled-tasks/{created['id']}",
            json={"permission_mode": permission_mode},
            headers=_headers(),
        )
        assert changed.status_code == status, (permission_mode, changed.text)
        if status == 400:
            assert "which skips approval" in changed.json()["error"]["message"]
    assert copies == []


@pytest.mark.parametrize(
    "edit", [{"workspace": "/other"}, {"mcp_services": ["github"]}], ids=["pin", "mcp"]
)
async def test_changing_where_a_task_runs_starts_a_new_session(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, db_uri: str, edit: dict[str, object]
) -> None:
    """A continued session cannot follow a new pin or MCP selection, so the next run starts
    a new one."""
    _mcp_registry(auth_app)
    session_id = _owned_session(db_uri)
    created = (
        await auth_client.post(
            "/v1/scheduled-tasks",
            json=_create_body(session_mode="continue", session_id=session_id),
            headers=_headers(),
        )
    ).json()

    resent = await auth_client.patch(
        f"/v1/scheduled-tasks/{created['id']}",
        json={"name": "renamed", "host_id": _HOST_ID, "workspace": "/repo"},
        headers=_headers(),
    )
    assert resent.json()["session_id"] == session_id

    moved = await auth_client.patch(
        f"/v1/scheduled-tasks/{created['id']}", json=edit, headers=_headers()
    )

    assert moved.status_code == 200, moved.text
    assert (moved.json()["session_mode"], moved.json()["session_id"]) == ("continue", None)


async def test_a_run_its_agent_reports_shows_in_the_inbox_with_its_reason(auth_client, db_uri):
    created = await auth_client.post(
        "/v1/scheduled-tasks", json=_create_body(), headers=_headers()
    )
    task_id = created.json()["id"]
    session_id = _owned_session(db_uri)
    url = f"/v1/sessions/{session_id}/scheduled-run-outcome"
    body = {"outcome": "blocked", "reason": "No read access to the tracker"}
    # Outside a running scheduled run nothing is recorded.
    idle = await auth_client.post(url, json=body, headers=_headers())
    assert idle.json() == {"recorded": False, "reason": "no_running_run"}
    store = SqlAlchemyScheduledTaskStore(db_uri)
    run_id = uuid.uuid4().hex
    store.create_run(
        run_id=run_id,
        scheduled_task_id=task_id,
        status="running",
        scheduled_at=100,
        conversation_id=session_id,
    )
    assert (
        await auth_client.post(url, json=body, headers=_headers("bob@example.com"))
    ).status_code in (403, 404)
    for bad in ({**body, "reason": "two\nlines"}, {**body, "outcome": "done"}):
        assert (await auth_client.post(url, json=bad, headers=_headers())).status_code == 422
    recorded = await auth_client.post(url, json=body, headers=_headers())
    assert recorded.json() == {"recorded": True, "run_id": run_id}
    labels = SqlAlchemyConversationStore(db_uri).get_conversation(session_id).labels
    assert labels[SCHEDULED_TASK_OUTCOME_LABEL_KEY] == f"{run_id} blocked {body['reason']}"
    # The run's end saves it as the completion hook does; a session no longer hides it.
    store.update_run(
        run_id,
        status="failed",
        finished_at=101,
        error=body["reason"],
        error_code="agent_reported_blocked",
    )
    inbox = await auth_client.get("/v1/scheduled-tasks/inbox", headers=_headers())
    assert [(item["run_id"], item["reason"]) for item in inbox.json()["data"]] == [
        (run_id, body["reason"])
    ]


@pytest.mark.parametrize(
    ("run_status", "created_the_session", "expected"),
    [
        # The run sent its prompt into the session an earlier run created.
        ("running", False, {"recorded": False, "reason": "continued_session_not_supported"}),
        ("succeeded", False, {"recorded": False, "reason": "continued_session_not_supported"}),
        # The run that created the session ends with its turn, like any new session's.
        ("running", True, {"recorded": True}),
        ("succeeded", True, {"recorded": False, "reason": "no_running_run"}),
    ],
)
async def test_a_run_that_continues_a_session_cannot_report_its_outcome(
    auth_client, db_uri, run_status: str, created_the_session: bool, expected: dict[str, object]
):
    created = await auth_client.post(
        "/v1/scheduled-tasks", json=_create_body(), headers=_headers()
    )
    task_id = created.json()["id"]
    session_id = _owned_session(db_uri)
    store = SqlAlchemyScheduledTaskStore(db_uri)
    store.update(task_id, session_mode="continue", session_id=session_id)
    run_id = uuid.uuid4().hex
    store.create_run(
        run_id=run_id,
        scheduled_task_id=task_id,
        status=run_status,
        scheduled_at=100,
        conversation_id=session_id,
    )
    conversations = SqlAlchemyConversationStore(db_uri)
    initial_run_id = run_id if created_the_session else uuid.uuid4().hex
    conversations.set_labels(
        session_id,
        {
            SCHEDULED_TASK_RUN_LABEL_KEY: run_id,
            SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY: initial_run_id,
        },
    )

    response = await auth_client.post(
        f"/v1/sessions/{session_id}/scheduled-run-outcome",
        json={"outcome": "failed", "reason": "The build broke"},
        headers=_headers(),
    )

    assert response.json() == (
        {**expected, "run_id": run_id} if expected["recorded"] else expected
    )
    labels = conversations.get_labels(session_id, (SCHEDULED_TASK_OUTCOME_LABEL_KEY,))
    assert bool(labels) is expected["recorded"]


async def test_automation_inbox_owner_scope_and_cursor(auth_client, db_uri):
    created = await auth_client.post(
        "/v1/scheduled-tasks", json=_create_body(), headers=_headers()
    )
    task_id = created.json()["id"]
    store = SqlAlchemyScheduledTaskStore(db_uri)
    run_id = uuid.uuid4().hex
    store.create_run(
        run_id=run_id,
        scheduled_task_id=task_id,
        status="failed",
        scheduled_at=100,
        finished_at=101,
        error_code="host_offline",
        error="private launch details",
    )
    response = await auth_client.get("/v1/scheduled-tasks/inbox", headers=_headers())
    assert response.status_code == 200, response.text
    assert response.json() == {
        "data": [
            {
                "task_id": task_id,
                "task_name": created.json()["name"],
                "run_id": run_id,
                "scheduled_at": 100,
                "finished_at": 101,
                "error_code": "host_offline",
                "reason": None,
            }
        ],
        "next_cursor": None,
    }
    second = await auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    second_task_id = second.json()["id"]
    store.create_run(
        run_id=uuid.uuid4().hex,
        scheduled_task_id=second_task_id,
        status="failed",
        scheduled_at=200,
    )
    first_page = (
        await auth_client.get("/v1/scheduled-tasks/inbox", headers=_headers(), params={"limit": 1})
    ).json()
    assert len(first_page["data"]) == 1 and first_page["next_cursor"] is not None
    second_page = (
        await auth_client.get(
            "/v1/scheduled-tasks/inbox",
            headers=_headers(),
            params={"limit": 1, "after": first_page["next_cursor"]},
        )
    ).json()
    assert len(second_page["data"]) == 1 and second_page["next_cursor"] is None
    assert {item["task_id"] for item in first_page["data"] + second_page["data"]} == {
        task_id,
        second_task_id,
    }
    other = await auth_client.get("/v1/scheduled-tasks/inbox", headers=_headers("bob@example.com"))
    assert other.status_code == 200 and other.json()["data"] == []
    for params in (
        {"limit": 0},
        {"limit": 101},
        {"after": "bad"},
        {"after": "-1:" + task_id},
        {"after": "100:"},
    ):
        invalid = await auth_client.get(
            "/v1/scheduled-tasks/inbox", headers=_headers(), params=params
        )
        assert invalid.status_code == 422


@pytest.mark.parametrize(
    ("cursor_id", "store_id"),
    [
        ("01234567-89AB-CDEF-0123-456789ABCDEF", "0123456789abcdef0123456789abcdef"),
        # An ID a deployment allocates in another form.
        ("4611686018427387904", "4611686018427387904"),
    ],
    ids=["uuid", "decimal"],
)
async def test_automation_inbox_cursor_keeps_any_task_id_form(
    auth_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    cursor_id: str,
    store_id: str,
) -> None:
    cursors: list[object] = []

    def _page(self: Any, **kwargs: Any) -> tuple[list[Any], tuple[int, str]]:
        cursors.append(kwargs["after"])
        return [], (50, store_id)

    monkeypatch.setattr(SqlAlchemyScheduledTaskStore, "list_inbox_failures", _page)
    response = await auth_client.get(
        "/v1/scheduled-tasks/inbox", headers=_headers(), params={"after": f"100:{cursor_id}"}
    )

    assert response.status_code == 200, response.text
    assert cursors == [(100, store_id)]
    assert response.json()["next_cursor"] == f"50:{store_id}"


async def test_automation_inbox_reads_the_store_off_the_event_loop(
    auth_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The inbox read issues a query per listed automation, so it must not hold the loop."""
    read_threads: list[threading.Thread] = []
    real_read = SqlAlchemyScheduledTaskStore.list_inbox_failures

    def recording_read(self: Any, **kwargs: Any) -> Any:
        read_threads.append(threading.current_thread())
        return real_read(self, **kwargs)

    monkeypatch.setattr(SqlAlchemyScheduledTaskStore, "list_inbox_failures", recording_read)
    response = await auth_client.get("/v1/scheduled-tasks/inbox", headers=_headers())

    assert response.status_code == 200, response.text
    assert response.json()["data"] == []
    assert len(read_threads) == 1
    # The ASGI app runs on this test's event loop, i.e. this thread.
    assert threading.current_thread() not in read_threads


async def test_automation_inbox_does_not_duplicate_a_deleted_session(auth_client, db_uri):
    created = await auth_client.post(
        "/v1/scheduled-tasks", json=_create_body(), headers=_headers()
    )
    session_id = _owned_session(db_uri)
    store = SqlAlchemyScheduledTaskStore(db_uri)
    store.create_run(
        run_id=uuid.uuid4().hex,
        scheduled_task_id=created.json()["id"],
        status="failed",
        scheduled_at=100,
        conversation_id=session_id,
        error_code="launch_failed",
    )
    for delete_session in (False, True):
        if delete_session:
            assert await SqlAlchemyConversationStore(db_uri).delete_conversation(session_id)
        response = await auth_client.get("/v1/scheduled-tasks/inbox", headers=_headers())
        assert response.status_code == 200 and response.json()["data"] == []


async def test_random_worktree_can_be_enabled_preserved_and_disabled(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    response = await auth_client.post(
        "/v1/scheduled-tasks",
        json=_create_body(base_branch="HEAD", session_mode="continue"),
        headers=_headers(),
    )
    assert response.status_code == 200, response.text
    task = response.json()
    assert task["base_branch"] == "HEAD"
    store = SqlAlchemyScheduledTaskStore(db_uri)
    session_id = _owned_session(db_uri)
    store.update(task["id"], session_id=session_id)
    url = f"/v1/scheduled-tasks/{task['id']}"
    for patch, expected in [
        ({"name": "renamed"}, "HEAD"),
        ({"base_branch": None}, None),
        ({"base_branch": "HEAD"}, "HEAD"),
    ]:
        store.update(task["id"], session_id=session_id)
        response = await auth_client.patch(url, json=patch, headers=_headers())
        assert response.status_code == 200, response.text
        assert response.json()["base_branch"] == expected
        if "base_branch" in patch:
            assert response.json()["session_id"] is None
        else:
            assert response.json()["session_id"] == session_id
        stored = SqlAlchemyScheduledTaskStore(db_uri).get(task["id"])
        assert stored is not None and stored.base_branch == expected


@pytest.mark.parametrize("missing", ["host_id", "workspace"])
async def test_random_worktree_requires_pinned_repository(
    auth_client: httpx.AsyncClient, missing: str
) -> None:
    response = await auth_client.post(
        "/v1/scheduled-tasks",
        json=_create_body(base_branch="HEAD", **{missing: None}),
        headers=_headers(),
    )
    assert response.status_code == 422, response.text
    assert "random worktree requires" in response.text


@pytest.mark.parametrize(
    "execution_target,session_mode,minutes,status",
    [
        ("connected_host", "new", 10, 200),
        ("connected_host", "new", 9, 400),
        ("connected_host", "continue", 10, 200),
        ("managed_sandbox", "continue", 10, 200),
        ("managed_sandbox", "new", 10, 200),
        ("managed_sandbox", "new", 9, 400),
        ("managed_sandbox", "new", 60, 200),
    ],
)
async def test_create_interval_policy(
    auth_client, auth_app, execution_target, session_mode, minutes, status
):
    auth_app.state.sandbox_config = _sandbox_deployment()
    response = await auth_client.post(
        "/v1/scheduled-tasks",
        json=_create_body(
            session_mode=session_mode,
            execution_target=execution_target,
            host_id=None,
            workspace=None,
            rrule=f"FREQ=MINUTELY;INTERVAL={minutes}",
        ),
        headers=_headers(),
    )
    assert response.status_code == status, response.text
    if status == 200:
        assert response.json()["session_mode"] == session_mode
        assert response.json()["execution_target"] == execution_target
        assert response.json()["session_id"] is None


async def test_update_allows_ten_minutes_for_every_target_and_session_mode(auth_client, auth_app):
    auth_app.state.sandbox_config = _sandbox_deployment()
    response = await auth_client.post(
        "/v1/scheduled-tasks",
        json=_create_body(execution_target="managed_sandbox", host_id=None, workspace=None),
        headers=_headers(),
    )
    assert response.status_code == 200, response.text
    url = f"/v1/scheduled-tasks/{response.json()['id']}"
    for patch, expected in [
        ({"rrule": "FREQ=MINUTELY;INTERVAL=10"}, 200),
        ({"rrule": "FREQ=MINUTELY;INTERVAL=10", "session_mode": "continue"}, 200),
        ({"rrule": "FREQ=MINUTELY;INTERVAL=15"}, 200),
        ({"rrule": "FREQ=MINUTELY;INTERVAL=9"}, 400),
        ({"session_mode": "new"}, 200),
        ({"name": "Renamed"}, 200),
        ({"execution_target": "connected_host", "session_mode": "new"}, 200),
        ({"execution_target": "managed_sandbox"}, 200),
        ({"execution_target": "managed_sandbox", "session_mode": "continue"}, 200),
    ]:
        response = await auth_client.patch(url, json=patch, headers=_headers())
        assert response.status_code == expected, response.text
    saved = (await auth_client.get(url, headers=_headers())).json()
    assert (saved["session_mode"], saved["rrule"]) == ("continue", "FREQ=MINUTELY;INTERVAL=15")
    response = await auth_client.patch(
        url, json={"session_mode": "new", "rrule": "FREQ=HOURLY"}, headers=_headers()
    )
    assert response.status_code == 200, response.text
    assert response.json()["session_mode"] == "new"


@pytest.mark.parametrize("ten_minutes_first", [False, True])
async def test_concurrent_schedule_edits_reject_stale_validation(
    auth_client, auth_app, monkeypatch, ten_minutes_first
):
    auth_app.state.sandbox_config = _sandbox_deployment()
    initial = _create_body(execution_target="managed_sandbox", host_id=None, workspace=None)
    response = await auth_client.post("/v1/scheduled-tasks", json=initial, headers=_headers())
    assert response.status_code == 200, response.text
    url = f"/v1/scheduled-tasks/{response.json()['id']}"
    ten_minutes = {"rrule": "FREQ=MINUTELY;INTERVAL=10"}
    half_hourly = {"rrule": "FREQ=MINUTELY;INTERVAL=30"}
    validate = scheduled_tasks_routes._validate_rrule_or_400
    validated = asyncio.Barrier(2)
    first_saved = asyncio.Event()

    async def validate_together(rrule, *, allow_single_fire):
        await validate(rrule, allow_single_fire=allow_single_fire)
        await validated.wait()
        if (rrule == ten_minutes["rrule"]) != ten_minutes_first:
            await first_saved.wait()

    async def patch(fields, first):
        try:
            return await auth_client.patch(url, json=fields, headers=_headers())
        finally:
            if first:
                first_saved.set()

    with monkeypatch.context() as patcher:
        patcher.setattr(scheduled_tasks_routes, "_validate_rrule_or_400", validate_together)
        async with asyncio.timeout(10):
            ten_minutes_response, half_hourly_response = await asyncio.gather(
                patch(ten_minutes, ten_minutes_first),
                patch(half_hourly, not ten_minutes_first),
            )
    winner, loser = (
        (ten_minutes_response, half_hourly_response)
        if ten_minutes_first
        else (half_hourly_response, ten_minutes_response)
    )
    assert winner.status_code == 200, winner.text
    assert loser.status_code == 409, loser.text
    assert "Reload and try again" in loser.text
    saved = (await auth_client.get(url, headers=_headers())).json()
    assert (saved["rrule"], saved["session_mode"], saved["execution_target"]) == (
        winner.json()["rrule"],
        winner.json()["session_mode"],
        winner.json()["execution_target"],
    )
    assert saved["state"] == "active"
    retry = await auth_client.patch(
        url, json=half_hourly if ten_minutes_first else ten_minutes, headers=_headers()
    )
    assert retry.status_code == 200, retry.text


# ── Sharing an automation ──────────────────────────────────────────────────

# Sharing needs automations_v2.
_SHARING = pytest.mark.parametrize("auth_app", [True], indirect=True)


def _permissions_url(task_id: str, user_id: str | None = None) -> str:
    url = f"/v1/scheduled-tasks/{task_id}/permissions"
    return url if user_id is None else f"{url}/{user_id}"


async def _create_task(client: httpx.AsyncClient, **overrides: object) -> str:
    created = await client.post(
        "/v1/scheduled-tasks", json=_create_body(**overrides), headers=_headers()
    )
    assert created.status_code == 200, created.text
    return created.json()["id"]


async def _share(
    client: httpx.AsyncClient,
    task_id: str,
    user_id: str,
    *,
    level: int = 1,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    return await client.put(
        _permissions_url(task_id),
        json={"user_id": user_id, "level": level},
        headers=headers or _headers(),
    )


def _task_grantees(db_uri: str, task_id: str) -> list[str]:
    grants, _ = SqlAlchemyPermissionStore(db_uri).list_for_scheduled_task(task_id, limit=1000)
    return [grant.user_id for grant in grants]


def _session_grants(db_uri: str, session_id: str) -> dict[str, int]:
    grants, _ = SqlAlchemyPermissionStore(db_uri).list_for_session(session_id, limit=1000)
    return {grant.user_id: grant.level for grant in grants}


@_SHARING
async def test_owner_shares_lists_and_revokes_an_automation(
    auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    task_id = await _create_task(auth_client)
    for user in ("carol@example.com", "bob@example.com", "dave@example.com"):
        shared = await _share(auth_client, task_id, user)
        assert shared.status_code == 200, shared.text
        assert shared.json() == {
            "user_id": user,
            "scheduled_task_id": task_id,
            "level": 1,
            "display_name": user,
        }

    # Paged like a session's grants, in grantee order.
    first = await auth_client.get(
        _permissions_url(task_id), params={"limit": 2}, headers=_headers()
    )
    assert first.status_code == 200, first.text
    assert [p["user_id"] for p in first.json()["permissions"]] == [
        "bob@example.com",
        "carol@example.com",
    ]
    second = await auth_client.get(
        _permissions_url(task_id),
        params={"limit": 2, "after": first.json()["next_cursor"]},
        headers=_headers(),
    )
    assert [p["user_id"] for p in second.json()["permissions"]] == ["dave@example.com"]
    assert second.json()["next_cursor"] is None

    looked_up: list[list[str]] = []

    def display_names(self: SqlAlchemyPermissionStore, user_ids: list[str]) -> dict[str, str]:
        looked_up.append(list(user_ids))
        return {user_id: user_id.split("@")[0].title() for user_id in user_ids}

    monkeypatch.setattr(SqlAlchemyPermissionStore, "display_names", display_names)
    named = await auth_client.get(_permissions_url(task_id), headers=_headers())
    assert [p["display_name"] for p in named.json()["permissions"]] == ["Bob", "Carol", "Dave"]
    # One batch for the page.
    assert looked_up == [["bob@example.com", "carol@example.com", "dave@example.com"]]

    for _ in range(2):
        revoked = await auth_client.delete(
            _permissions_url(task_id, "bob@example.com"), headers=_headers()
        )
        assert revoked.status_code == 204, revoked.text
    assert _task_grantees(db_uri, task_id) == ["carol@example.com", "dave@example.com"]

    # An ID with a slash, which a grant accepts, can be removed too.
    slashed = "team/member@example.com"
    assert (await _share(auth_client, task_id, slashed)).status_code == 200
    listed = await auth_client.get(_permissions_url(task_id), headers=_headers())
    assert slashed in [p["user_id"] for p in listed.json()["permissions"]]
    revoked = await auth_client.delete(_permissions_url(task_id, slashed), headers=_headers())
    assert revoked.status_code == 204, revoked.text
    assert _task_grantees(db_uri, task_id) == ["carol@example.com", "dave@example.com"]


@_SHARING
async def test_only_the_owner_reaches_an_automations_permissions(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    _make_user(db_uri, "bob@example.com")
    task_id = await _create_task(auth_client)
    assert (await _share(auth_client, task_id, "carol@example.com")).status_code == 200
    bob = _headers("bob@example.com")
    hidden = await auth_client.get(f"/v1/scheduled-tasks/{task_id}", headers=bob)
    assert hidden.status_code == 404

    async def assert_hidden(task: str, headers: dict[str, str]) -> None:
        for method, url, body in (
            ("GET", _permissions_url(task), None),
            ("PUT", _permissions_url(task), {"user_id": "dave@example.com", "level": 1}),
            ("DELETE", _permissions_url(task, "carol@example.com"), None),
        ):
            response = await auth_client.request(method, url, json=body, headers=headers)
            assert response.status_code == 404, (method, response.text)
            assert response.json() == hidden.json()

    await assert_hidden(task_id, bob)
    await assert_hidden(uuid.uuid4().hex, _headers())
    assert _task_grantees(db_uri, task_id) == ["carol@example.com"]
    deleted = await auth_client.delete(f"/v1/scheduled-tasks/{task_id}", headers=_headers())
    assert deleted.status_code == 200, deleted.text
    await assert_hidden(task_id, _headers())


@_SHARING
@pytest.mark.parametrize(
    ("user_id", "level", "status"),
    [
        ("", 1, 400),
        ("  ", 1, 400),
        ("alice@example.com", 1, 400),
        ("__public__", 1, 400),
        # Reserved IDs in another case or with outer space.
        ("__PUBLIC__", 1, 400),
        (" __public__ ", 1, 400),
        ("Local", 1, 400),
        ("bob@example.com", 2, 400),
        ("bob@example.com", 3, 400),
        ("bob@example.com", 4, 422),
        # Wider than the user and grant ID columns.
        ("x" * 200 + "@example.com", 1, 400),
    ],
)
async def test_grant_refuses_what_an_automation_cannot_be_shared_with(
    auth_client: httpx.AsyncClient, db_uri: str, user_id: str, level: int, status: int
) -> None:
    task_id = await _create_task(auth_client)
    permissions = SqlAlchemyPermissionStore(db_uri)
    users = {user.id for user in permissions.list_users()}
    refused = await _share(auth_client, task_id, user_id, level=level)
    assert refused.status_code == status, refused.text
    assert _task_grantees(db_uri, task_id) == []
    # Refused before any write.
    assert {user.id for user in permissions.list_users()} == users


@_SHARING
async def test_grant_stores_the_canonical_id_and_tolerates_a_name_lookup_failure(
    auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def canonical(
        self: SqlAlchemyPermissionStore, grants: list[tuple[str, int]]
    ) -> list[tuple[str, int]]:
        return [(user_id.lower(), level) for user_id, level in grants]

    def unavailable(self: SqlAlchemyPermissionStore, user_ids: list[str]) -> dict[str, str]:
        raise RuntimeError("directory unavailable")

    monkeypatch.setattr(SqlAlchemyPermissionStore, "validate_grants", canonical)
    monkeypatch.setattr(SqlAlchemyPermissionStore, "display_names", unavailable)
    task_id = await _create_task(auth_client)
    # The owner check sees the canonical ID.
    assert (await _share(auth_client, task_id, "Alice@Example.com")).status_code == 400
    shared = await _share(auth_client, task_id, "Bob@Example.com")
    assert shared.status_code == 200, shared.text
    assert shared.json()["display_name"] == "bob@example.com"
    assert _task_grantees(db_uri, task_id) == ["bob@example.com"]
    listed = await auth_client.get(_permissions_url(task_id), headers=_headers())
    assert listed.status_code == 200, listed.text
    assert [p["display_name"] for p in listed.json()["permissions"]] == ["bob@example.com"]


@_SHARING
@pytest.mark.parametrize("refusal", ["invalid_input", "forbidden", "unavailable"])
async def test_revoke_removes_the_grant_under_the_spelling_the_store_holds(
    auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch, refusal: str
) -> None:
    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ
    from omnigent.server.routes import scheduled_task_permissions

    refused: set[str] = set()

    def canonical(
        self: SqlAlchemyPermissionStore, grants: list[tuple[str, int]]
    ) -> list[tuple[str, int]]:
        if any(user_id.lower() in refused for user_id, _ in grants):
            if refusal == "unavailable":
                raise RuntimeError("directory unavailable")
            code = ErrorCode.INVALID_INPUT if refusal == "invalid_input" else ErrorCode.FORBIDDEN
            raise OmnigentError("No such principal", code=code)
        return [(user_id.lower(), level) for user_id, level in grants]

    monkeypatch.setattr(SqlAlchemyPermissionStore, "validate_grants", canonical)
    session_id = _owned_session(db_uri)
    task_id = await _create_task(auth_client, session_mode="continue", session_id=session_id)
    for user in ("Bob@Example.com", "Erin@Example.com"):
        assert (await _share(auth_client, task_id, user)).status_code == 200
    # A grant held under a spelling the store no longer produces, as after a rename.
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("Carol@Example.com")
    permissions.grant_for_scheduled_task("Carol@Example.com", task_id, LEVEL_READ)
    permissions.grant("Carol@Example.com", session_id, LEVEL_READ)
    audited: list[dict[str, object]] = []
    monkeypatch.setattr(
        scheduled_task_permissions, "add_audit_attrs", lambda **attrs: audited.append(attrs)
    )

    # A spelling that holds no grant is canonicalized.
    revoked = await auth_client.delete(
        _permissions_url(task_id, "BOB@example.com"), headers=_headers()
    )
    assert revoked.status_code == 204, revoked.text
    assert audited[-1] == {"target_user_id": "bob@example.com"}
    # The listed spelling is used as given.
    revoked = await auth_client.delete(
        _permissions_url(task_id, "Carol@Example.com"), headers=_headers()
    )
    assert revoked.status_code == 204, revoked.text
    assert _task_grantees(db_uri, task_id) == ["erin@example.com"]
    erin = {"alice@example.com": LEVEL_OWNER, "erin@example.com": LEVEL_READ}
    assert _session_grants(db_uri, session_id) == erin

    # A spelling the directory refuses, or can't look up, is used as given.
    refused.add("erin@example.com")
    revoked = await auth_client.delete(
        _permissions_url(task_id, "ERIN@example.com"), headers=_headers()
    )
    assert revoked.status_code == 204, revoked.text
    assert _task_grantees(db_uri, task_id) == ["erin@example.com"]
    # So a grantee it now refuses is still removed by their listed ID.
    revoked = await auth_client.delete(
        _permissions_url(task_id, "erin@example.com"), headers=_headers()
    )

    assert revoked.status_code == 204, revoked.text
    assert _task_grantees(db_uri, task_id) == []
    assert _session_grants(db_uri, session_id) == {"alice@example.com": LEVEL_OWNER}


@_SHARING
async def test_grant_refuses_the_stores_public_grantees(
    auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A store whose General access is a built-in group, which a sync never revokes.
    monkeypatch.setattr(
        SqlAlchemyPermissionStore, "public_grantees", lambda self: frozenset({"users"})
    )
    task_id = await _create_task(auth_client)
    permissions = SqlAlchemyPermissionStore(db_uri)
    users = {user.id for user in permissions.list_users()}

    refused = await _share(auth_client, task_id, "users")

    assert refused.status_code == 400, refused.text
    assert _task_grantees(db_uri, task_id) == []
    assert {user.id for user in permissions.list_users()} == users


@_SHARING
@pytest.mark.parametrize(
    ("mode", "target", "status"),
    [
        (SharingMode.OFF, "workspace", 403),
        (SharingMode.RESTRICTED_READ_ONLY, "home", 403),
        # Runs then start in the host's home directory.
        (SharingMode.RESTRICTED_READ_ONLY, "no workspace", 403),
        (SharingMode.RESTRICTED_READ_ONLY, "workspace", 200),
        (SharingMode.RESTRICTED_READ_ONLY, "sandbox", 200),
    ],
)
async def test_grant_follows_the_sharing_policy(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    db_uri: str,
    mode: SharingMode,
    target: str,
    status: int,
) -> None:
    auth_app.state.sandbox_config = _sandbox_deployment()
    overrides: dict[str, object] = {
        "workspace": {},
        "home": {"workspace": "/home/alice"},
        "no workspace": {"workspace": None},
        "sandbox": {"execution_target": "managed_sandbox", "host_id": None, "workspace": None},
    }[target]
    task_id = await _create_task(auth_client, **overrides)
    auth_app.state.sharing_mode = lambda: mode
    shared = await _share(auth_client, task_id, "bob@example.com")
    assert shared.status_code == status, shared.text
    assert _task_grantees(db_uri, task_id) == (["bob@example.com"] if status == 200 else [])


@_SHARING
@pytest.mark.parametrize(("workspace", "status"), [("/repo", 200), ("/home/alice", 403)])
async def test_restricted_grant_checks_the_continued_sessions_workspace(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, workspace: str, status: int, db_uri: str
) -> None:
    # The automation pins no workspace; its runs work in the session's.
    session_id = _owned_session(db_uri, workspace=workspace)
    task_id = await _create_task(
        auth_client, session_mode="continue", session_id=session_id, workspace=None
    )
    auth_app.state.sharing_mode = lambda: SharingMode.RESTRICTED_READ_ONLY
    shared = await _share(auth_client, task_id, "bob@example.com")
    assert shared.status_code == status, shared.text


@_SHARING
@pytest.mark.parametrize("header", [ORCHESTRATION_SOURCE_HEADER, RUNNER_TUNNEL_TOKEN_HEADER])
async def test_agents_cannot_reach_an_automations_permissions(
    auth_client: httpx.AsyncClient, db_uri: str, header: str
) -> None:
    task_id = await _create_task(auth_client)
    assert (await _share(auth_client, task_id, "bob@example.com")).status_code == 200
    agent = {**_headers(), header: "agent-value"}
    for method, url, body in (
        ("GET", _permissions_url(task_id), None),
        ("PUT", _permissions_url(task_id), {"user_id": "carol@example.com", "level": 1}),
        ("DELETE", _permissions_url(task_id, "bob@example.com"), None),
    ):
        response = await auth_client.request(method, url, json=body, headers=agent)
        assert response.status_code == 403, (method, response.text)
    assert _task_grantees(db_uri, task_id) == ["bob@example.com"]


def _agent_headers(db_uri: str) -> dict[str, str]:
    """Headers of an agent tool call from a session Alice owns, on its bound runner."""
    token = "scheduled-approval-token"
    conversations = SqlAlchemyConversationStore(db_uri)
    source = conversations.create_conversation()
    SqlAlchemyPermissionStore(db_uri).grant("alice@example.com", source.id, 4)
    conversations.set_runner_id(source.id, token_bound_runner_id(token))
    return {
        **_headers(),
        ORCHESTRATION_SOURCE_HEADER: source.id,
        RUNNER_TUNNEL_TOKEN_HEADER: token,
    }


@pytest.mark.parametrize("kind", ["automation", "all"])
async def test_agent_task_list_keeps_project_scope_across_pages(
    auth_app, auth_client, db_uri, kind
):
    """Task pages retain filing restrictions and distinguish unresolved from unfiled callers."""
    project = await _make_project(auth_client, "Caller project")
    other = await _make_project(auth_client, "Other project")
    headers = _agent_headers(db_uri)
    conversations = SqlAlchemyConversationStore(db_uri)
    source = headers[ORCHESTRATION_SOURCE_HEADER]
    conversations.set_conversation_project(source, project)
    store = SqlAlchemyScheduledTaskStore(db_uri)
    outside = _owned_session(db_uri)
    tasks = []
    for index, filing in enumerate((other, None, project) * 3 + (None,)):
        task_kind = ("automation", "reminder", "timer", "automation")[index // 3]
        tasks.append(
            store.create(
                scheduled_task_id=uuid.uuid4().hex,
                name=f"Task {index}",
                prompt=f"Instructions {index}",
                rrule="FREQ=DAILY;COUNT=1" if task_kind == "reminder" else _VALID_RRULE,
                user_id="alice@example.com",
                agent_id=builtin_agent_id(CLAUDE_NATIVE_AGENT_NAME),
                timezone="UTC",
                project_id=filing,
                session_mode="continue",
                session_id=outside if filing == other or index == 9 else source,
                kind=task_kind,
                first_run_at=1000 if task_kind == "timer" else None,
                schedule_anchor=index + 1,
            )
        )
    eligible = [task for task in tasks if kind == "all" or task.kind == "automation"]
    expected = [
        task.id for task in eligible if task.project_id == project or task.session_id == source
    ]
    _turn_factory_on(db_uri, project)
    auth_app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory"})
    seen, cursors = [], set()
    params = {"kind": kind, "limit": 2}
    for _ in range(len(eligible) + 1):
        response = await auth_client.get("/v1/scheduled-tasks", params=params, headers=headers)
        assert response.status_code == 200, response.text
        page = response.json()
        seen.extend(task["id"] for task in page["scheduled_tasks"])
        assert all(task["id"] in expected for task in page["scheduled_tasks"])
        cursor = page["next_cursor"]
        if cursor is None:
            break
        assert cursor not in cursors
        cursors.add(cursor)
        params["after"] = cursor
    else:
        pytest.fail("Task paging did not finish")
    assert cursors and seen == expected
    for caller, expected_ids in (
        (headers, expected),
        (_headers(), [task.id for task in eligible]),
    ):
        response = await auth_client.get(
            "/v1/scheduled-tasks", params={"kind": kind}, headers=caller
        )
        assert response.status_code == 200, response.text
        assert [task["id"] for task in response.json()["scheduled_tasks"]] == expected_ids
    for task in eligible:
        response = await auth_client.get(f"/v1/scheduled-tasks/{task.id}", headers=headers)
        assert response.status_code == (200 if task.id in expected else 404), response.text
    conversations.set_conversation_project(source, None)
    response = await auth_client.get("/v1/scheduled-tasks", params={"kind": kind}, headers=headers)
    assert response.status_code == 200
    assert [task["id"] for task in response.json()["scheduled_tasks"]] == [
        task.id for task in eligible
    ]

    for unverified in (
        {**headers, ORCHESTRATION_SOURCE_HEADER: uuid.uuid4().hex},
        {**headers, RUNNER_TUNNEL_TOKEN_HEADER: "another-runner-token"},
        {key: value for key, value in headers.items() if key != ORCHESTRATION_SOURCE_HEADER},
    ):
        response = await auth_client.get(
            "/v1/scheduled-tasks", params={"kind": kind}, headers=unverified
        )
        assert response.status_code == 200, response.text
        assert response.json() == {"scheduled_tasks": [], "next_cursor": None}


@pytest.fixture
async def task_list_over_one_batch(auth_app, auth_client, db_uri):
    project = await _make_project(auth_client, "Caller project")
    headers = _agent_headers(db_uri)
    source = headers[ORCHESTRATION_SOURCE_HEADER]
    SqlAlchemyConversationStore(db_uri).set_conversation_project(source, project)
    target = _owned_session(db_uri)
    store = SqlAlchemyScheduledTaskStore(db_uri)
    tasks = [
        store.create(
            scheduled_task_id=f"{index + 1:032x}",
            name=f"Task {index}",
            prompt="Review the summary",
            rrule=_VALID_RRULE,
            user_id="alice@example.com",
            agent_id=builtin_agent_id(CLAUDE_NATIVE_AGENT_NAME),
            timezone="UTC",
            session_mode="continue",
            session_id=target,
        )
        for index in range(501)
    ]
    auth_app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory"})
    return headers, [
        task.id for task in sorted(tasks, key=lambda task: (task.created_at, task.id))
    ]


@pytest.mark.parametrize("caller", ["sourced", "person", "factory_off", "unfiled", "older_runner"])
async def test_unpaged_task_list_bounds_only_sourced_requests(
    auth_app, auth_client, db_uri, task_list_over_one_batch, caller
):
    """Sourced lists read one raw batch with a cursor; other owner views read all rows."""
    headers, expected = task_list_over_one_batch
    if caller == "person":
        headers = _headers()
    elif caller == "factory_off":
        auth_app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "-factory"})
    elif caller == "unfiled":
        SqlAlchemyConversationStore(db_uri).set_conversation_project(
            headers[ORCHESTRATION_SOURCE_HEADER], None
        )
    elif caller == "older_runner":
        headers = {**_headers(), RUNNER_TUNNEL_TOKEN_HEADER: "older-runner-token"}
    with recorded_statements(db_uri, own_work_only=True) as statements:
        response = await auth_client.get("/v1/scheduled-tasks", headers=headers)
    assert response.status_code == 200, response.text
    result = response.json()
    raw_reads = [sql for sql in statements if "ORDER BY scheduled_tasks.created_at" in sql]
    scoped = caller in {"sourced", "unfiled"}
    assert len(raw_reads) == (1 if scoped else 2), raw_reads
    assert all("LIMIT" in sql for sql in raw_reads)
    assert [task["id"] for task in result["scheduled_tasks"]] == (
        expected[:500] if scoped else expected
    )
    if not scoped:
        assert result["next_cursor"] is None
        return
    assert len(result["scheduled_tasks"]) < len(expected)
    assert result["next_cursor"] is not None
    with recorded_statements(db_uri, own_work_only=True) as continuation:
        response = await auth_client.get(
            "/v1/scheduled-tasks", params={"after": result["next_cursor"]}, headers=headers
        )
    assert response.status_code == 200, response.text
    remaining = response.json()
    assert remaining["next_cursor"] is None
    assert [
        task["id"] for task in result["scheduled_tasks"] + remaining["scheduled_tasks"]
    ] == expected
    assert len([sql for sql in continuation if "ORDER BY scheduled_tasks.created_at" in sql]) == 1


async def test_scheduled_task_tool_exposes_and_forwards_continuation(
    auth_app, db_uri, task_list_over_one_batch
):
    """One tool call returns one scoped batch and lets the caller request the remaining tasks."""
    from omnigent.runner.tool_dispatch import execute_tool
    from omnigent.tools.builtins.scheduled_tasks import SysScheduledTaskListTool

    headers, expected = task_list_over_one_batch
    source = headers[ORCHESTRATION_SOURCE_HEADER]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=auth_app, client=("192.0.2.10", 12345)),
        base_url="http://test",
        headers={**_headers(), RUNNER_TUNNEL_TOKEN_HEADER: headers[RUNNER_TUNNEL_TOKEN_HEADER]},
    ) as server_client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_scheduled_task_list",
                arguments="{}",
                server_client=server_client,
                conversation_id=source,
            )
        )
        assert [task["id"] for task in result["scheduled_tasks"]] == expected[:500]
        assert result["next_cursor"] is not None
        arguments = {"cursor": result["next_cursor"]}
        import jsonschema

        jsonschema.validate(
            arguments, SysScheduledTaskListTool().get_schema()["function"]["parameters"]
        )
        with recorded_statements(db_uri, own_work_only=True) as statements:
            remaining = json.loads(
                await execute_tool(
                    tool_name="sys_scheduled_task_list",
                    arguments=json.dumps(arguments),
                    server_client=server_client,
                    conversation_id=source,
                )
            )
    assert remaining["next_cursor"] is None
    assert [
        task["id"] for task in result["scheduled_tasks"] + remaining["scheduled_tasks"]
    ] == expected
    assert len([sql for sql in statements if "ORDER BY scheduled_tasks.created_at" in sql]) == 1


@pytest.mark.parametrize("operation", ["list", "get", "update_project"])
async def test_scheduled_task_dispatch_reads_use_the_callers_project(
    auth_app, auth_client, db_uri, operation
):
    """Task tools retain their verified source through reads and update preflights."""
    from omnigent.runner.tool_dispatch import execute_tool

    project = await _make_project(auth_client, "Caller project")
    other = await _make_project(auth_client, "Other project")
    headers = _agent_headers(db_uri)
    source = _owned_session(
        db_uri,
        project_id=project,
        runner_id=token_bound_runner_id(headers[RUNNER_TUNNEL_TOKEN_HEADER]),
    )
    headers[ORCHESTRATION_SOURCE_HEADER] = source
    task_id = await _create_task(
        auth_client, project_id=project, session_mode="continue", session_id=source
    )
    await _create_task(auth_client, project_id=other)
    _turn_factory_on(db_uri, other)
    auth_app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory"})
    arguments = {} if operation == "list" else {"scheduled_task_id": task_id}
    if operation == "update_project":
        arguments.update(
            project_name="Caller project", prompt="Updated instructions", permission_mode=None
        )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=auth_app, client=("192.0.2.10", 12345)),
        base_url="http://test",
        headers={**_headers(), RUNNER_TUNNEL_TOKEN_HEADER: headers[RUNNER_TUNNEL_TOKEN_HEADER]},
    ) as server_client:
        result = json.loads(
            await execute_tool(
                tool_name=(
                    "sys_scheduled_task_update"
                    if operation == "update_project"
                    else "sys_scheduled_task_list"
                ),
                arguments=json.dumps(arguments),
                server_client=server_client,
                conversation_id=source,
            )
        )
    if operation == "list":
        assert [task["id"] for task in result["scheduled_tasks"]] == [task_id]
    else:
        assert result.get("id") == task_id, result
        assert result["project_id"] == project
        if operation == "update_project":
            assert (
                SqlAlchemyScheduledTaskStore(db_uri).get(task_id).prompt == "Updated instructions"
            )


@pytest.mark.parametrize("factory_source", [False, True], ids=["ordinary", "factory"])
async def test_agent_updates_an_ordinary_project_task_by_name(
    auth_app, auth_client, db_uri, factory_source
):
    """Ordinary-project reads and project-name preflights follow automation write scope."""
    from omnigent.runner.tool_dispatch import execute_tool

    project = await _make_project(auth_client, "Caller project")
    destination = await _make_project(auth_client, "Destination project")
    headers = _agent_headers(db_uri)
    source = headers[ORCHESTRATION_SOURCE_HEADER]
    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.set_conversation_project(source, project)
    target = _owned_session(db_uri, project_id=destination)
    task_id = await _create_task(
        auth_client, project_id=destination, session_mode="continue", session_id=target
    )
    child = _owned_session(db_uri, parent_conversation_id=target)
    peer_task = (
        SqlAlchemyScheduledTaskStore(db_uri)
        .create(
            scheduled_task_id=uuid.uuid4().hex,
            name="Peer continuation",
            prompt="Continue work",
            rrule=_VALID_RRULE,
            user_id="alice@example.com",
            timezone="UTC",
            agent_id=builtin_agent_id(CLAUDE_NATIVE_AGENT_NAME),
            project_id=destination,
            session_mode="continue",
            session_id=child,
        )
        .id
    )
    factory_project = await _make_project(auth_client, "Factory target")
    _turn_factory_on(db_uri, factory_project)
    factory_target = _owned_session(db_uri, project_id=factory_project)
    hidden_task = await _create_task(
        auth_client, project_id=destination, session_mode="continue", session_id=factory_target
    )
    task_rows = []
    for filing, session_id, ordinary_visible in (
        (None, target, True),
        (None, None, True),
        (factory_project, factory_target, False),
    ):
        row_id = await _create_task(
            auth_client,
            project_id=filing,
            session_mode="continue" if session_id is not None else "new",
            session_id=session_id,
        )
        task_rows.append((row_id, ordinary_visible))
    if factory_source:
        _turn_factory_on(db_uri, project)
    auth_app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory"})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=auth_app, client=("192.0.2.10", 12345)),
        base_url="http://test",
        headers={**_headers(), RUNNER_TUNNEL_TOKEN_HEADER: headers[RUNNER_TUNNEL_TOKEN_HEADER]},
    ) as server_client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_scheduled_task_update",
                arguments=json.dumps(
                    {
                        "scheduled_task_id": task_id,
                        "project_name": "Destination project",
                        "prompt": "Updated instructions",
                        "permission_mode": None,
                    }
                ),
                server_client=server_client,
                conversation_id=source,
            )
        )
    stored = SqlAlchemyScheduledTaskStore(db_uri).get(task_id)
    if factory_source:
        assert result.get("error") == "server returned 404", result
        assert stored.prompt != "Updated instructions"
    else:
        assert result.get("id") == task_id, result
        assert stored.prompt == "Updated instructions" and stored.project_id == destination
    for row_id, ordinary_visible in task_rows:
        response = await auth_client.get(f"/v1/scheduled-tasks/{row_id}", headers=headers)
        assert response.status_code == (200 if ordinary_visible and not factory_source else 404), (
            row_id,
            response.text,
        )
    with recorded_statements(db_uri, own_work_only=True) as statements:
        response = await auth_client.get("/v1/scheduled-tasks", headers=headers)
    assert {task["id"] for task in response.json()["scheduled_tasks"]} == (
        set()
        if factory_source
        else {task_id, peer_task, *(row_id for row_id, visible in task_rows if visible)}
    )
    assert (
        await auth_client.get(f"/v1/scheduled-tasks/{hidden_task}", headers=headers)
    ).status_code == 404
    if not factory_source:
        session_reads = [sql for sql in statements if "FROM conversations" in sql]
        assert len(session_reads) == 2, session_reads
        project_reads = [sql for sql in statements if "FROM projects" in sql]
        assert len(project_reads) == 2, project_reads


@pytest.mark.parametrize(
    "owner_state", ["ordinary", "factory", "lookup_error", "incomplete", "team"]
)
async def test_headerless_agent_task_reads_check_all_owner_projects(
    auth_app, auth_client, db_uri, owner_state, caplog
):
    """Older callers retain owner reads only after a complete ordinary-project lookup."""
    from sqlalchemy import event

    from omnigent.db.query_context import current_query_name
    from omnigent.db.utils import get_or_create_engine

    project = await _make_project(auth_client, "First project")
    other = await _make_project(auth_client, "Second project")
    if owner_state == "factory":
        _turn_factory_on(db_uri, other)
    else:
        foreign = await _make_project(auth_client, "Foreign project", owner="bob@example.com")
        _turn_factory_on(db_uri, foreign, owner="bob@example.com")
    if owner_state == "team":
        from omnigent.factory.team import FactoryTeam

        auth_app.state.factory.factory_team = lambda project: FactoryTeam(
            owner_team="Example team", principal_id="alice@example.com", host_id=_HOST_ID
        )
    if owner_state == "incomplete":
        projects = SqlAlchemyProjectStore(db_uri)
        for index in range(99):
            projects.create(uuid.uuid4().hex, f"Project {index}", user_id="alice@example.com")
    task_id = await _create_task(auth_client, project_id=project)
    tasks = SqlAlchemyScheduledTaskStore(db_uri)
    tasks.create_run(
        run_id=uuid.uuid4().hex,
        scheduled_task_id=task_id,
        status="failed",
        scheduled_at=100,
        error_code="host_offline",
    )
    headers = {**_headers(), RUNNER_TUNNEL_TOKEN_HEADER: "older-runner-token"}
    auth_app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory"})
    engine = get_or_create_engine(db_uri)

    def fail_lookup(_conn, _cursor, statement, *_args):
        if (
            owner_state == "lookup_error"
            and current_query_name() == "omnigent.project_store.list_projects_page"
            and "FROM projects" in statement
        ):
            raise TimeoutError("Project lookup unavailable")

    event.listen(engine, "before_cursor_execute", fail_lookup)
    try:
        for path in (
            "/v1/scheduled-tasks",
            f"/v1/scheduled-tasks/{task_id}",
            "/v1/scheduled-tasks/inbox",
        ):
            caplog.clear()
            with caplog.at_level("INFO", logger=scheduled_tasks_routes.__name__):
                with recorded_statements(db_uri, own_work_only=True) as statements:
                    response = await auth_client.get(path, headers=headers)
            if owner_state == "ordinary":
                assert response.status_code == 200, response.text
                if path.endswith("inbox"):
                    assert [item["task_id"] for item in response.json()["data"]] == [task_id]
                elif path.endswith(task_id):
                    assert response.json()["id"] == task_id
                else:
                    assert [task["id"] for task in response.json()["scheduled_tasks"]] == [task_id]
            elif path.endswith("inbox"):
                assert response.status_code == 403, response.text
            elif path.endswith(task_id):
                assert response.status_code == 404, response.text
            else:
                assert response.status_code == 200, response.text
                assert response.json() == {"scheduled_tasks": [], "next_cursor": None}
            fallback_logs = [
                record
                for record in caplog.records
                if "Scheduled task source fallback:" in record.message
            ]
            assert len(fallback_logs) == 1
            if owner_state == "lookup_error":
                assert fallback_logs[0].message.endswith("lookup_error (TimeoutError)")
                assert fallback_logs[0].exc_info is None
                assert "Project lookup unavailable" not in caplog.text
            if owner_state != "lookup_error":
                reads = [sql for sql in statements if "FROM projects" in sql]
                if owner_state == "team":
                    assert reads == []
                else:
                    assert len(reads) == 1 and "LIMIT" in reads[0], reads
    finally:
        event.remove(engine, "before_cursor_execute", fail_lookup)


async def test_headerless_agent_task_reads_fail_closed_on_project_lookup_timeout(
    auth_app, auth_client, db_uri, monkeypatch, caplog
):
    """A slow owner-project lookup returns no tasks and records one failed fallback."""
    from omnigent.db.query_context import current_query_name
    from omnigent.db.utils import get_or_create_engine

    project = await _make_project(auth_client, "Ordinary project")
    await _create_task(auth_client, project_id=project)
    auth_app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory"})
    monkeypatch.setattr(scheduled_tasks_routes, "_AGENT_READ_LOOKUP_TIMEOUT_SECONDS", 0.001)
    dialect = get_or_create_engine(db_uri).dialect
    execute = dialect.do_execute
    finished = threading.Event()

    def slow_project_lookup(cursor, statement, parameters, context=None):
        if (
            current_query_name() != "omnigent.project_store.list_projects_page"
            or "FROM projects" not in statement
        ):
            return execute(cursor, statement, parameters, context)
        try:
            time.sleep(0.05)
            return execute(cursor, statement, parameters, context)
        finally:
            finished.set()

    monkeypatch.setattr(dialect, "do_execute", slow_project_lookup)
    try:
        with caplog.at_level("INFO", logger=scheduled_tasks_routes.__name__):
            response = await auth_client.get(
                "/v1/scheduled-tasks",
                headers={**_headers(), RUNNER_TUNNEL_TOKEN_HEADER: "older-runner-token"},
            )
        assert response.status_code == 200, response.text
        assert response.json() == {"scheduled_tasks": [], "next_cursor": None}
        assert (
            caplog.text.count("Scheduled task source fallback: lookup_error (TimeoutError)") == 1
        )
    finally:
        # Cancellation leaves the database worker running; let it finish before teardown.
        await asyncio.to_thread(finished.wait, 0.5)


@pytest.mark.parametrize(
    ("route", "factory_enabled"),
    [("list", False), ("get", False), ("inbox", False), ("get", True), ("inbox", True)],
)
async def test_unfiled_agent_task_reads_keep_the_owner_view(
    auth_app, auth_client, db_uri, factory_enabled, route
):
    """Owner reads persist for unfiled callers and run identical SQL with Factory off."""
    project = await _make_project(auth_client, "First project")
    other = await _make_project(auth_client, "Second project")
    headers = _agent_headers(db_uri)
    if not factory_enabled:
        SqlAlchemyConversationStore(db_uri).set_conversation_project(
            headers[ORCHESTRATION_SOURCE_HEADER], project
        )
    task_ids = [
        await _create_task(auth_client, project_id=project_id)
        for project_id in (project, other, None)
    ]
    if not factory_enabled and route == "get":
        task_ids.append(
            SqlAlchemyScheduledTaskStore(db_uri)
            .create(
                scheduled_task_id=uuid.uuid4().hex,
                name="Own continuation",
                prompt="Continue work",
                rrule=_VALID_RRULE,
                user_id="alice@example.com",
                timezone="UTC",
                agent_id=builtin_agent_id(CLAUDE_NATIVE_AGENT_NAME),
                session_mode="continue",
                session_id=headers[ORCHESTRATION_SOURCE_HEADER],
            )
            .id
        )
    store = SqlAlchemyScheduledTaskStore(db_uri)
    for task_id in task_ids:
        store.create_run(
            run_id=uuid.uuid4().hex,
            scheduled_task_id=task_id,
            status="failed",
            scheduled_at=100,
            error_code="host_offline",
        )
    if factory_enabled:
        _turn_factory_on(db_uri, project)
    auth_app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "factory" if factory_enabled else "-factory"}
    )
    base = "/v1/scheduled-tasks"
    paths = (
        [f"{base}/{task_id}" for task_id in task_ids]
        if route == "get"
        else [base if route == "list" else f"{base}/inbox"]
    )
    for path in paths:
        with recorded_statements(db_uri, own_work_only=True) as person_statements:
            person = await auth_client.get(path, headers=_headers())
        with recorded_statements(db_uri, own_work_only=True) as statements:
            response = await auth_client.get(path, headers=headers)
        assert statements
        if not factory_enabled:
            assert statements == person_statements
            source_reads = [
                sql
                for sql in statements
                if "from conversations" in sql.lower() or "from conversation_labels" in sql.lower()
            ]
            assert len(source_reads) == 0, source_reads
        assert person.status_code == 200, person.text
        assert (response.status_code, response.json()) == (200, person.json())
        if route == "list":
            assert {task["id"] for task in response.json()["scheduled_tasks"]} == set(task_ids)
        elif route == "inbox":
            assert {item["task_id"] for item in response.json()["data"]} == set(task_ids)


@pytest.mark.parametrize("shape", ["direct", "sub_agent", "side_chat"])
async def test_agent_task_get_uses_the_callers_filed_project(auth_app, auth_client, db_uri, shape):
    """Task reads inherit the caller's filing without fetching any ancestor twice."""
    from omnigent.stores.conversation_store import (
        SIDE_CHAT_LABEL_KEY,
        SIDE_CHAT_SOURCE_LABEL_KEY,
    )

    project = await _make_project(auth_client, "Caller project")
    other = await _make_project(auth_client, "Other project")
    headers = _agent_headers(db_uri)
    conversations = SqlAlchemyConversationStore(db_uri)
    parent = headers[ORCHESTRATION_SOURCE_HEADER]
    conversations.set_conversation_project(parent, project)
    if shape == "sub_agent":
        parent = _owned_session(db_uri, parent_conversation_id=parent)
    if shape != "direct":
        source = _owned_session(
            db_uri,
            **(
                {"parent_conversation_id": parent}
                if shape == "sub_agent"
                else {"labels": {SIDE_CHAT_LABEL_KEY: "1", SIDE_CHAT_SOURCE_LABEL_KEY: parent}}
            ),
        )
        conversations.set_runner_id(
            source, token_bound_runner_id(headers[RUNNER_TUNNEL_TOKEN_HEADER])
        )
        headers[ORCHESTRATION_SOURCE_HEADER] = source
    own_task = await _create_task(auth_client, project_id=project)
    own_continuation = (
        SqlAlchemyScheduledTaskStore(db_uri)
        .create(
            scheduled_task_id=uuid.uuid4().hex,
            name="Own continuation",
            prompt="Continue work",
            rrule=_VALID_RRULE,
            user_id="alice@example.com",
            timezone="UTC",
            agent_id=builtin_agent_id(CLAUDE_NATIVE_AGENT_NAME),
            session_mode="continue",
            session_id=parent,
        )
        .id
    )
    hidden_tasks = [
        await _create_task(auth_client, project_id=other),
        await _create_task(auth_client),
    ]
    _turn_factory_on(db_uri, project)
    auth_app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory"})
    base = "/v1/scheduled-tasks"
    missing = await auth_client.get(f"{base}/{uuid.uuid4().hex}", headers=headers)
    assert missing.status_code == 404
    for task_id in hidden_tasks:
        response = await auth_client.get(f"{base}/{task_id}", headers=headers)
        assert (response.status_code, response.json()) == (404, missing.json())
    unverified = {**headers, ORCHESTRATION_SOURCE_HEADER: uuid.uuid4().hex}
    response = await auth_client.get(f"{base}/{own_task}", headers=unverified)
    assert (response.status_code, response.json()) == (404, missing.json())
    with recorded_statements(db_uri, own_work_only=True) as statements:
        response = await auth_client.get(f"{base}/{own_task}", headers=headers)
    assert response.status_code == 200, response.text
    ancestor_reads = [sql for sql in statements if "FROM conversations" in sql]
    expected_reads = {"direct": 1, "sub_agent": 3, "side_chat": 2}[shape]
    assert len(ancestor_reads) == expected_reads, ancestor_reads
    assert (
        await auth_client.get(f"{base}/{own_continuation}", headers=headers)
    ).status_code == 200
    for task_id in [own_task, *hidden_tasks]:
        assert (await auth_client.get(f"{base}/{task_id}", headers=_headers())).status_code == 200


async def test_automation_inbox_refuses_filed_agents_under_scope(auth_app, auth_client, db_uri):
    """Inbox refuses filed or unresolved callers while preserving the person's view."""
    project = await _make_project(auth_client, "Caller project")
    other = await _make_project(auth_client, "Other project")
    headers = _agent_headers(db_uri)
    SqlAlchemyConversationStore(db_uri).set_conversation_project(
        headers[ORCHESTRATION_SOURCE_HEADER], project
    )
    task_ids = [
        await _create_task(auth_client, project_id=project_id)
        for project_id in (project, other, None)
    ]
    store = SqlAlchemyScheduledTaskStore(db_uri)
    for task_id in task_ids:
        store.create_run(
            run_id=uuid.uuid4().hex,
            scheduled_task_id=task_id,
            status="failed",
            scheduled_at=100,
            error_code="host_offline",
        )
    _turn_factory_on(db_uri, project)
    auth_app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory"})
    for caller in (
        headers,
        {**headers, ORCHESTRATION_SOURCE_HEADER: uuid.uuid4().hex},
        {**headers, RUNNER_TUNNEL_TOKEN_HEADER: "another-runner-token"},
        {key: value for key, value in headers.items() if key != ORCHESTRATION_SOURCE_HEADER},
    ):
        response = await auth_client.get("/v1/scheduled-tasks/inbox", headers=caller)
        assert response.status_code == 403, response.text
    response = await auth_client.get("/v1/scheduled-tasks/inbox", headers=_headers())
    assert response.status_code == 200
    assert {item["task_id"] for item in response.json()["data"]} == set(task_ids)


@pytest.mark.parametrize(
    "denial,operation",
    [("snapshot", "update"), ("locked", "update"), ("human", "update")]
    + [
        (denial, operation)
        for denial in ("role", "binding", "project", "forwarded")
        for operation in ("update", "delete")
    ],
)
async def test_retained_automation_target_is_checked_before_and_during_update(
    auth_app, auth_client, db_uri, denial, operation
):
    from sqlalchemy import event

    from omnigent.db.query_context import current_query_name
    from omnigent.db.utils import get_or_create_engine
    from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
    from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY

    if denial != "snapshot" and get_or_create_engine(db_uri).dialect.name != "sqlite":
        pytest.skip("Locked revocation injection requires SQLite BEGIN IMMEDIATE.")

    project = await _make_project(auth_client, "Automation project")
    _turn_factory_on(db_uri, project)
    source, headers = _factory_project_agent(auth_app, db_uri, project)
    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.set_labels(source, {PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID})
    conversations.append(source, [_message("assistant", "finished", "Ready")])
    auth_app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "factory,automations_v2"}
    )
    target = _owned_session(db_uri, project_id=project)
    other_project = await _make_project(auth_client, "Other project")
    revocation = denial in {"role", "binding", "project", "forwarded"}
    task_id = await _create_task(
        auth_client,
        project_id=project,
        permission_mode="default",
        **(
            {"source_session_id": source}
            if revocation
            else {"session_mode": "continue", "session_id": target}
        ),
    )
    url = f"/v1/scheduled-tasks/{task_id}"
    tasks = auth_app.state.scheduled_task_store
    before = tasks.get(task_id)
    if denial == "forwarded":
        from starlette.datastructures import Headers

        from omnigent.server.factory_turn_cap import finish_input, reserve_input
        from omnigent.server.schemas import SessionEventInput
        from omnigent.server.startup_inputs import session_inputs

        inputs = session_inputs(auth_app)
        assert inputs is not None
        pending = await inputs.enqueue(
            source,
            SessionEventInput(
                type="message",
                data={
                    "role": "user",
                    "content": [{"type": "input_text", "text": "Review this request"}],
                },
            ),
            user_id="member@example.com",
            headers=Headers(),
            first=False,
            factory_level_cap=2,
        )
        finish_input(conversations, source, pending.id)
    revoked = []

    def revoke():
        revoked.append(denial)
        if denial == "role":
            conversations.delete_label(source, PROJECT_IDENTITY_LABEL_KEY)
        elif denial == "binding":
            assert conversations.clear_runner_id(source)
        elif denial == "forwarded":
            reserve_input(conversations, source, pending.id, 2)
        elif denial == "project":
            auth_app.state.factory.settings.update(
                project, actor_user_id="alice@example.com", changes={"enabled": False}
            )
        else:
            conversations.set_conversation_project(target, other_project)

    def revoke_on_lock(_conn, _cursor, statement, *_args):
        if (
            not revoked
            and statement == "BEGIN IMMEDIATE"
            and current_query_name() == f"omnigent.scheduled_task_store.{operation}_task"
        ):
            revoke()

    if denial == "snapshot":
        revoke()
    database = get_or_create_engine(db_uri)
    event.listen(database, "before_cursor_execute", revoke_on_lock)
    try:
        response = await auth_client.request(
            "DELETE" if operation == "delete" else "PATCH",
            url,
            json=None if operation == "delete" else {"prompt": "Updated reminder"},
            headers=_headers() if denial == "human" else headers,
        )
    finally:
        event.remove(database, "before_cursor_execute", revoke_on_lock)
    assert revoked == [denial]
    ordinary = denial in {"human", "project"}
    assert response.status_code == (200 if ordinary else 403 if revocation else 404), response.text
    if ordinary:
        if operation == "delete":
            assert tasks.get(task_id) is None
        else:
            assert tasks.get(task_id).prompt == "Updated reminder"
    else:
        assert tasks.get(task_id) == before


@pytest.mark.parametrize("phase", ["unchanged", "retarget", "human"])
async def test_deleting_an_automation_checks_its_locked_target(
    auth_app, auth_client, db_uri, monkeypatch, phase
):
    project = await _make_project(auth_client, "Agent project")
    other_project = await _make_project(auth_client, "Other project")
    _turn_factory_on(db_uri, project)
    headers = _agent_headers(db_uri)
    SqlAlchemyConversationStore(db_uri).set_conversation_project(
        headers[ORCHESTRATION_SOURCE_HEADER], project
    )
    target = _owned_session(db_uri, project_id=project)
    replacement = _owned_session(db_uri, project_id=other_project)
    task_id = await _create_task(auth_client, session_mode="continue", session_id=target)
    auth_app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "factory,automations_v2"}
    )
    store = auth_app.state.scheduled_task_store
    delete = store.delete

    def delete_after_retarget(task_id, **kwargs):
        if phase != "unchanged":
            store.update(task_id, session_id=replacement)
        return delete(task_id, **kwargs)

    monkeypatch.setattr(store, "delete", delete_after_retarget)
    response = await auth_client.delete(
        f"/v1/scheduled-tasks/{task_id}",
        headers=_headers() if phase == "human" else headers,
    )
    if phase == "retarget":
        assert response.status_code == 404, response.text
        assert store.get(task_id).session_id == replacement
    else:
        assert response.status_code == 200, response.text
        assert store.get(task_id) is None


@pytest.mark.parametrize("auth_app", [True], indirect=True)
@pytest.mark.parametrize("operation", ["create", "clone", "update", "run", "retarget"])
async def test_scoped_agents_cannot_schedule_new_session_automations(
    auth_app, auth_client, db_uri, operation, monkeypatch
):
    from unittest.mock import AsyncMock

    project_id = await _make_project(auth_client, "Agent project")
    _turn_factory_on(db_uri, project_id)
    other_project = await _make_project(auth_client, "Other project")
    headers = _agent_headers(db_uri)
    source = headers[ORCHESTRATION_SOURCE_HEADER]
    SqlAlchemyConversationStore(db_uri).set_conversation_project(source, project_id)
    target = _owned_session(db_uri, project_id=project_id)
    auth_app.state.one_time_automations_enabled = True
    task_id = await _create_task(
        auth_client,
        **(
            {"session_mode": "continue", "session_id": target, "rrule": "FREQ=DAILY;COUNT=1"}
            if operation == "retarget"
            else {}
        ),
    )
    url = f"/v1/scheduled-tasks/{task_id}"
    before = (await auth_client.get(url, headers=_headers())).json()
    trigger = AsyncMock()
    monkeypatch.setattr(auth_app.state.scheduled_task_scheduler, "run_now", trigger)
    auth_app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "factory,automations_v2"}
    )
    if operation == "create":
        response = await auth_client.post(
            "/v1/scheduled-tasks", json=_create_body(project_id=other_project), headers=headers
        )
    elif operation in {"clone", "run"}:
        response = await auth_client.post(f"{url}/{operation}", headers=headers)
    else:
        response = await auth_client.patch(
            url,
            json={"project_id": None} if operation == "update" else {"session_mode": "new"},
            headers=headers,
        )
    assert response.status_code == 403, response.text
    assert "continue a session" in response.text
    trigger.assert_not_called()
    assert (await auth_client.get(url, headers=_headers())).json() == before
    tasks = (await auth_client.get("/v1/scheduled-tasks", headers=_headers())).json()[
        "scheduled_tasks"
    ]
    assert [task["id"] for task in tasks] == [task_id]


@pytest.mark.parametrize("auth_app", [True], indirect=True)
async def test_ordinary_agents_manage_new_session_automations(
    auth_app, auth_client, db_uri, monkeypatch
):
    from unittest.mock import AsyncMock

    project_id = await _make_project(auth_client, "Agent project")
    headers = _agent_headers(db_uri)
    SqlAlchemyConversationStore(db_uri).set_conversation_project(
        headers[ORCHESTRATION_SOURCE_HEADER], project_id
    )
    trigger = AsyncMock()
    monkeypatch.setattr(auth_app.state.scheduled_task_scheduler, "run_now", trigger)
    auth_app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "factory,automations_v2"}
    )
    created = await auth_client.post(
        "/v1/scheduled-tasks", json=_create_body(project_id=project_id), headers=headers
    )
    assert created.status_code == 200, created.text
    url = f"/v1/scheduled-tasks/{created.json()['id']}"
    edited = await auth_client.patch(url, json={"name": "Updated"}, headers=headers)
    assert edited.status_code == 200, edited.text
    assert edited.json()["name"] == "Updated"
    clone = await auth_client.post(f"{url}/clone", headers=headers)
    assert clone.status_code == 200, clone.text
    run = await auth_client.post(f"{url}/run", headers=headers)
    assert run.status_code == 202, run.text
    deleted = await auth_client.delete(url, headers=headers)
    assert deleted.status_code == 200, deleted.text


@pytest.mark.parametrize(
    "peer_with_window,off_mode,delete_header",
    [
        (False, None, "own"),
        (True, None, "own"),
        (False, ("codex-native", "full-access", "check_updates"), "own"),
        (False, ("claude-native", "default", "ask"), "own"),
        (False, ("claude-native", "dontAsk", "check"), "own"),
        (False, ("claude-native", "auto", "check_updates"), "own"),
        (False, ("claude-sdk", None, "check_sdk_mode"), "own"),
        (False, ("claude-native", "default", "ask"), None),
        (False, ("claude-native", "default", "ask"), "other"),
    ],
    ids=[
        "own",
        "peer-open-window",
        "factory-off-check-mode",
        "factory-off-default",
        "factory-off-dont-ask",
        "factory-off-auto",
        "factory-off-sdk",
        "factory-off-no-header",
        "factory-off-other-header",
    ],
)
async def test_role_deletes_clone_automation_through_mcp_dispatch(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    db_uri: str,
    tmp_path: Path,
    peer_with_window: bool,
    off_mode: tuple[str, str | None, str] | None,
    delete_header: str | None,
) -> None:
    from omnigent.native import policy_allow_cache
    from omnigent.native.permission_modes import PERMISSION_LAUNCH_ARGS
    from omnigent.runner import create_runner_app
    from omnigent.runtime import get_runner_client, set_runner_client
    from omnigent.runtime.policies.builder import (
        _CHECK_SCHEDULED_TASK_CHANGE_SPEC,
        ASK_ON_SCHEDULED_TASK_CHANGE_POLICY,
    )
    from omnigent.server.routes._sessions.common import (
        _CLAUDE_NATIVE_LAUNCH_PERMISSION_MODE_LABEL_KEY,
    )
    from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY

    project = await _make_project(auth_client, "Automation project")
    _turn_factory_on(db_uri, project)
    auth_app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "factory,automations_v2"}
    )
    source, headers = _factory_project_agent(auth_app, db_uri, project)
    conversations = SqlAlchemyConversationStore(db_uri)
    source_agent = conversations.get_conversation(source).agent_id
    factory = auth_app.state.factory
    role = factory.identities.create_identity(
        project, actor_user_id="alice@example.com", name="Worker", agent_id=source_agent
    )
    assert factory.identities.set_active_session(project, role.id, source)
    conversations.set_labels(source, {PROJECT_IDENTITY_LABEL_KEY: role.id})
    conversations.append(source, [_message("assistant", "finished", "Ready")])
    created = await auth_client.post(
        "/v1/scheduled-tasks",
        headers=headers,
        json=_create_body(project_id=project, source_session_id=source, permission_mode="default"),
    )
    assert created.status_code == 200, created.text
    tasks = auth_app.state.scheduled_task_store
    task = tasks.get(created.json()["id"])
    assert task.session_id is None
    assert (
        conversations.get_conversation(task.source_session_id).labels[PROJECT_IDENTITY_LABEL_KEY]
        == role.id
    )

    async def resolve_spec(agent_id, _session_id):
        agent = factory.agent_store.get(agent_id)
        return factory.agent_cache.load_spec(
            agent.id, agent.bundle_location, expand_env=agent.operator_authored
        )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=auth_app, client=("192.0.2.10", 12345)),
        base_url="http://test",
        headers={**_headers(), RUNNER_TUNNEL_TOKEN_HEADER: headers[RUNNER_TUNNEL_TOKEN_HEADER]},
    ) as server_client:
        assert ORCHESTRATION_SOURCE_HEADER not in server_client.headers
        refused = await server_client.delete(f"/v1/scheduled-tasks/{task.id}")
        assert refused.status_code == 403, refused.text
        assert tasks.get(task.id) == task
        runner = create_runner_app(server_client=server_client, spec_resolver=resolve_spec)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=runner), base_url="http://runner"
        ) as runner_client:
            previous = get_runner_client()
            set_runner_client(runner_client)
            try:
                from sqlalchemy import event

                from omnigent.db.query_context import current_query_name
                from omnigent.db.utils import get_or_create_engine
                from omnigent.runner.identity import (
                    GUARDED_TASK_CHANGE_HEADER,
                    GUARDED_TASK_CHANGE_V1,
                )
                from tests._helpers.statements import recorded_statements

                task_reads = []

                def record_task_read(_conn, _cursor, statement, *_args):
                    if "FROM scheduled_tasks" in statement:
                        task_reads.append(current_query_name())

                database = get_or_create_engine(db_uri)
                event.listen(database, "before_cursor_execute", record_task_read)
                try:
                    with recorded_statements(db_uri) as statements:
                        changed = await auth_client.post(
                            f"/v1/sessions/{source}/mcp",
                            headers={
                                **headers,
                                GUARDED_TASK_CHANGE_HEADER: GUARDED_TASK_CHANGE_V1,
                            },
                            json={
                                "jsonrpc": "2.0",
                                "id": 0,
                                "method": "tools/call",
                                "params": {
                                    "name": "sys_scheduled_task_update",
                                    "arguments": {
                                        "scheduled_task_id": task.id,
                                        "prompt": "Updated automation",
                                        "permission_mode": "default",
                                    },
                                },
                            },
                        )
                finally:
                    event.remove(database, "before_cursor_execute", record_task_read)
                assert changed.status_code == 200, changed.text
                assert "input_required" not in changed.text, changed.text
                assert tasks.get(task.id).prompt == "Updated automation", changed.text
                assert task_reads.count("omnigent.scheduled_task_store.select_task_by_id") == 2, (
                    task_reads
                )
                assert "omnigent.scheduled_task_store.update_task" in task_reads
                assert sum("FROM scheduled_tasks" in sql for sql in statements) == len(task_reads)
                bridge_dir = tmp_path / "native-bridge"
                if peer_with_window:
                    peer = factory.identities.create_identity(
                        project,
                        actor_user_id="alice@example.com",
                        name="Peer",
                        agent_id=source_agent,
                    )
                    conversations.set_labels(
                        task.source_session_id, {PROJECT_IDENTITY_LABEL_KEY: peer.id}
                    )
                    assert factory.identities.set_active_session(
                        project, peer.id, task.source_session_id
                    )
                if peer_with_window or off_mode is not None:
                    bridge_dir.mkdir()
                    policy_allow_cache.record(
                        bridge_dir,
                        policy_allow_cache.generation(bridge_dir),
                        {"result": "POLICY_ACTION_ALLOW", "allow_cache_seconds": 60.0},
                        requested_at=time.time(),
                    )
                    assert policy_allow_cache._read_state(bridge_dir)[0] > time.time()
                review_policy = ASK_ON_SCHEDULED_TASK_CHANGE_POLICY
                if off_mode is not None:
                    harness, mode, review = off_mode
                    auth_app.state.feature_flags = resolve_feature_flags(
                        {"OMNIGENT_FEATURES": "automations_v2"}
                    )
                    conversations.update_conversation(
                        source,
                        harness_override=harness,
                        terminal_launch_args=PERMISSION_LAUNCH_ARGS[harness][mode]
                        if mode is not None
                        else [],
                    )
                    if harness == "claude-native" and mode is not None:
                        conversations.set_labels(
                            source, {_CLAUDE_NATIVE_LAUNCH_PERMISSION_MODE_LABEL_KEY: mode}
                        )
                    assert (
                        harness_settings.scheduled_task_review(
                            conversations.get_conversation(source), harness
                        )
                        == review
                    )
                    if review != "ask":
                        review_policy = _CHECK_SCHEDULED_TASK_CHANGE_SPEC.name
                params = {
                    "name": "sys_scheduled_task_delete",
                    "arguments": {"scheduled_task_id": task.id},
                }
                delete_headers = dict(headers)
                if delete_header is None:
                    delete_headers.pop(ORCHESTRATION_SOURCE_HEADER)
                elif delete_header == "other":
                    delete_headers[ORCHESTRATION_SOURCE_HEADER] = uuid.uuid4().hex
                response = await asyncio.wait_for(
                    auth_client.post(
                        f"/v1/sessions/{source}/mcp",
                        headers=delete_headers,
                        json={
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "tools/call",
                            "params": params,
                        },
                    ),
                    timeout=5,
                )
                assert response.status_code == 200, response.text
                result = response.json()["result"]
                if peer_with_window or (off_mode is not None and delete_header == "own"):
                    assert result.get("resultType") == "input_required", result
                    assert len(result["inputRequests"]) == 1
                    approval = next(iter(result["inputRequests"].values()))
                    assert approval["params"]["message"] == (
                        f"{review_policy}: Approve deleting this scheduled task?"
                    )
                    assert tasks.get(task.id) is not None
                    assert policy_allow_cache._read_state(bridge_dir)[0] > time.time()
                    elicitation_id = next(iter(result["inputRequests"]))
                    declined = await asyncio.wait_for(
                        auth_client.post(
                            f"/v1/sessions/{source}/mcp",
                            headers=delete_headers,
                            json={
                                "jsonrpc": "2.0",
                                "id": 2,
                                "method": "tools/call",
                                "params": {
                                    **params,
                                    "requestState": result["requestState"],
                                    "inputResponses": {elicitation_id: {"action": "decline"}},
                                },
                            },
                        ),
                        timeout=5,
                    )
                    assert declined.status_code == 200, declined.text
                    assert declined.json()["error"] == {
                        "code": -32000,
                        "message": "Tool call denied by user",
                    }
                    assert tasks.get(task.id) is not None
                else:
                    assert result.get("resultType") != "input_required", result
                    output = json.loads(result["content"][0]["text"])
                    assert output == {"deleted": True, "id": task.id}, output
                    assert tasks.get(task.id) is None
            finally:
                set_runner_client(previous)


@pytest.mark.parametrize(
    "caller,target,factory_on,mode_case",
    [
        pytest.param("role", "clone", True, "safe", id="accepted-copy"),
        pytest.param("lead", "other", True, "safe", id="accepted-peer"),
        pytest.param("role", "own", True, "unsafe", id="unsafe-refused"),
        pytest.param("role", "own", True, "unconfigured", id="unconfigured-mode"),
        pytest.param("role", "other", False, "safe", id="factory-off-safe"),
        pytest.param("lead", "other", False, "unsafe", id="factory-off-unsafe-continue"),
        pytest.param("role", "clone", False, "unsafe", id="factory-off-unsafe-copy"),
        pytest.param("lead", "other", True, "unknown", id="destination-mode"),
        pytest.param("lead", "own", True, "stale_codex", id="stale-source"),
        pytest.param("lead", "own", True, "forwarded", id="forwarded-cap"),
        pytest.param("lead", "own", True, "forwarded_read", id="forwarded-read-only"),
    ],
)
async def test_role_automation_authority_grid(
    auth_app, auth_client, db_uri, caller, target, factory_on, mode_case
):
    from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
    from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY

    project = await _make_project(auth_client, "Automation project")
    _turn_factory_on(db_uri, project)
    source, headers = _factory_project_agent(auth_app, db_uri, project)
    conversations = SqlAlchemyConversationStore(db_uri)
    source_agent = conversations.get_conversation(source).agent_id
    identities = auth_app.state.factory.identities
    role = (
        LEAD_IDENTITY_UUID
        if caller == "lead"
        else identities.create_identity(
            project, actor_user_id="alice@example.com", name="Worker", agent_id=source_agent
        ).id
    )
    assert identities.set_active_session(project, role, source)
    conversations.set_labels(source, {PROJECT_IDENTITY_LABEL_KEY: role})
    conversations.append(source, [_message("assistant", "finished", "Ready")])
    picked = (
        source
        if target == "own"
        else _owned_session(
            db_uri, project_id=project, terminal_launch_args=["--permission-mode", "default"]
        )
    )
    unresolved = mode_case in {"unconfigured", "unknown", "stale_codex"}
    unsafe = mode_case == "unsafe"
    if mode_case == "unconfigured":
        conversations.update_conversation(picked, terminal_launch_args=[])
        snapshot = await auth_client.get(f"/v1/sessions/{picked}", headers=_headers())
        assert snapshot.status_code == 200, snapshot.text
        assert snapshot.json()["permission_mode"] is None
    if mode_case.startswith("unknown"):
        conversations.set_labels(picked, {"omnigent.claude_native.permission_mode": "unknown"})
    if mode_case == "stale_codex":
        conversations.update_conversation(
            picked,
            harness_override="codex-native",
            terminal_launch_args=[
                "-c",
                'default_permissions="custom"',
                "-c",
                'approval_policy="never"',
            ],
        )
        conversations.set_labels(picked, {"omnigent.codex_native.approval_mode": "approve-for-me"})
    body = _create_body(
        project_id=project,
        rrule="FREQ=HOURLY",
        permission_mode="default",
        **(
            {"source_session_id": source}
            if target == "clone"
            else {"session_mode": "continue", "session_id": picked}
        ),
    )
    auth_app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "automations_v2" + (",factory" if factory_on else "")}
    )
    if mode_case.startswith("forwarded") or (caller == "role" and target == "other"):
        from starlette.datastructures import Headers

        from omnigent.server.schemas import SessionEventInput
        from omnigent.server.startup_inputs import session_inputs

        inputs = session_inputs(auth_app)
        assert inputs is not None
        pending = await inputs.enqueue(
            source,
            SessionEventInput(
                type="message",
                data={
                    "role": "user",
                    "content": [{"type": "input_text", "text": "Review this request"}],
                },
            ),
            user_id="member@example.com",
            headers=Headers(),
            first=False,
            factory_level_cap=1 if mode_case == "forwarded_read" else 2,
        )
        from omnigent.entities.conversation import MessageData

        assert isinstance(pending.data, MessageData)
        assert pending.data.startup_options is not None
        assert pending.data.startup_options.factory_level_cap == (
            1 if mode_case == "forwarded_read" else 2
        )
    forbidden = mode_case.startswith("forwarded") or (
        factory_on and caller == "role" and target == "other"
    )
    expected = (
        403
        if forbidden
        else 400
        if unresolved or (unsafe and (factory_on or target == "clone"))
        else 200
    )
    request_body = {
        **body,
        "permission_mode": None if unresolved else "bypassPermissions" if unsafe else "default",
    }
    if factory_on and target == "own" and not mode_case.startswith("forwarded"):
        verdict = await asyncio.wait_for(
            auth_client.post(
                f"/v1/sessions/{source}/policies/evaluate",
                headers=headers,
                json={
                    "event": {
                        "type": "PHASE_TOOL_CALL",
                        "data": {
                            "name": "sys_scheduled_task_create",
                            "arguments": request_body,
                        },
                    }
                },
            ),
            timeout=5,
        )
        assert verdict.status_code == 200, verdict.text
        assert verdict.json()["result"] == (
            "POLICY_ACTION_DENY" if unsafe or unresolved else "POLICY_ACTION_ALLOW"
        )
    if factory_on and mode_case == "safe":
        mcp = await auth_client.post(
            f"/v1/sessions/{source}/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "sys_scheduled_task_create", "arguments": request_body},
            },
        )
        assert mcp.status_code == 200, mcp.text
        assert "No runner bound" in mcp.json().get("error", {}).get("message", ""), mcp.text
        enabled_flags = auth_app.state.feature_flags
        auth_app.state.feature_flags = resolve_feature_flags(
            {"OMNIGENT_FEATURES": "automations_v2"}
        )
        try:
            off = await auth_client.post(
                f"/v1/sessions/{source}/mcp",
                headers=headers,
                json=json.loads(mcp.request.content),
            )
            assert off.status_code == 200, off.text
            assert off.json()["result"]["resultType"] == "input_required", off.text
            assert off.json()["result"]["inputRequests"], off.text
        finally:
            auth_app.state.feature_flags = enabled_flags
    tasks = auth_app.state.scheduled_task_store
    before_create = await auth_client.get("/v1/scheduled-tasks", headers=_headers())
    assert before_create.status_code == 200, before_create.text
    with recorded_statements(db_uri) as create_reads:
        created = await auth_client.post("/v1/scheduled-tasks", json=request_body, headers=headers)
    assert created.status_code == expected, created.text
    if mode_case == "forwarded_read":
        assert (
            "ask the owner to manage this automation directly"
            in created.json()["error"]["message"]
        )
    if created.status_code != 200:
        unchanged = await auth_client.get("/v1/scheduled-tasks", headers=_headers())
        assert unchanged.status_code == 200, unchanged.text
        assert unchanged.json()["scheduled_tasks"] == before_create.json()["scheduled_tasks"]
        created = await auth_client.post(
            "/v1/scheduled-tasks",
            json=request_body if mode_case == "stale_codex" else body,
            headers=_headers() if forbidden or mode_case == "stale_codex" else headers,
        )
        assert created.status_code == 200, created.text
        if unsafe:
            # Model an already-stored unsafe task, including legacy source copies.
            auth_app.state.scheduled_task_store.update(
                created.json()["id"], permission_mode="bypassPermissions"
            )
    task_id = created.json()["id"]
    url = f"/v1/scheduled-tasks/{task_id}"
    if mode_case == "forwarded_read":
        readable = await auth_client.get(url, headers=headers)
        assert readable.status_code == 200, readable.text
        assert readable.json()["id"] == task_id
    if target == "clone" and factory_on and not forbidden:
        copy = conversations.get_conversation(created.json()["source_session_id"])
        assert copy.labels[PROJECT_IDENTITY_LABEL_KEY] == role
    # Replacing a role must not take away its old session's bound work.
    if target in {"own", "clone"}:
        assert identities.set_active_session(project, role, None)
    from sqlalchemy import event

    from omnigent.db.query_context import current_query_name
    from omnigent.db.utils import get_or_create_engine

    count_peer = factory_on and mode_case == "safe" and caller == "lead" and target == "other"
    patches = [{"name": "Updated", "permission_mode": request_body["permission_mode"]}]
    if count_peer:
        patches.append({**patches[0], "session_id": picked})
    update_expected = (
        403
        if forbidden
        else 400
        if unresolved or (unsafe and (factory_on or target == "clone"))
        else 200
    )
    for patch in patches:
        before_update = tasks.get(task_id)
        peer_reads = []
        caller_label_reads = []
        locked = False

        def record_peer(
            _conn,
            _cursor,
            statement,
            _parameters,
            context,
            *_args,
            peer_reads=peer_reads,
            caller_label_reads=caller_label_reads,
        ):
            nonlocal locked
            if (
                current_query_name() == "omnigent.scheduled_task_store.update_task"
                and "FROM scheduled_tasks" in statement
            ):
                locked = True
            if (
                locked
                and "FROM conversation_labels" in statement
                and any(
                    params.get("conversation_id") == source
                    for params in context.compiled_parameters
                )
            ):
                caller_label_reads.append("key IN" in statement.replace('"', ""))
            if "FROM conversation_labels" in statement and any(
                params.get("conversation_id") == picked for params in context.compiled_parameters
            ):
                bounded = "key IN" in statement.replace('"', "")
                from omnigent.server.agent_session_scope import AUTOMATION_SOURCE_LABEL_KEYS

                if not bounded or any(
                    set(
                        params.get("keys", ())
                        or [value for key, value in params.items() if key.startswith("keys_")]
                    )
                    == set(AUTOMATION_SOURCE_LABEL_KEYS)
                    for params in context.compiled_parameters
                ):
                    peer_reads.append((locked, bounded))

        database = get_or_create_engine(db_uri)
        if count_peer:
            event.listen(database, "before_cursor_execute", record_peer)
        try:
            with recorded_statements(db_uri) as update_reads:
                updated = await auth_client.patch(url, json=patch, headers=headers)
        finally:
            if count_peer:
                event.remove(database, "before_cursor_execute", record_peer)
        assert updated.status_code == update_expected, updated.text
        if update_expected == 200:
            assert tasks.get(task_id).name == "Updated"
        else:
            assert tasks.get(task_id) == before_update
        if count_peer:
            # Reuse the full validation snapshot, then refresh the bounded authority labels.
            assert peer_reads == [(False, False), (True, True)], peer_reads
            assert caller_label_reads == [True], caller_label_reads
    before_pause = tasks.get(task_id)
    paused = await auth_client.patch(url, json={"state": "paused"}, headers=headers)
    assert paused.status_code == (403 if forbidden else 200), paused.text
    if forbidden:
        assert tasks.get(task_id) == before_pause
    else:
        assert tasks.get(task_id).state == "paused"
    before_delete = tasks.get(task_id)
    with recorded_statements(db_uri) as delete_reads:
        deleted = await auth_client.delete(url, headers=headers)
    read_only = mode_case == "forwarded_read"
    assert deleted.status_code == (403 if read_only else 200), deleted.text
    assert tasks.get(task_id) == (before_delete if read_only else None)
    if factory_on and mode_case == "safe" and caller == "role" and target in {"own", "clone"}:
        # Copies pre-check admission, then lock it; updates/deletes refresh activation.
        for reads, project_count, identity_count in (
            (create_reads, 3 if target == "clone" else 1, 2 if target == "clone" else 1),
            (update_reads, 2, 2),
            (delete_reads, 2, 2),
        ):
            assert sum("FROM projects" in sql for sql in reads) == project_count
            assert sum("FROM project_identities" in sql for sql in reads) == identity_count


@pytest.mark.parametrize(
    "caller,lookup_failure",
    [
        pytest.param("lead", None, id="lead"),
        pytest.param("role", None, id="role"),
        # A failed project lookup parks no approval, so the recovered call goes through.
        pytest.param("lead", "first_read", id="lead-lookup-fails-once"),
        pytest.param("lead", "whole_request", id="lead-lookup-fails-whole-request"),
    ],
)
async def test_role_new_session_automation_defaults_to_its_project_through_mcp_dispatch(
    auth_app, auth_client, db_uri, caller, lookup_failure
):
    from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
    from omnigent.runner import create_runner_app
    from omnigent.runtime import get_runner_client, set_runner_client
    from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY

    project = await _make_project(auth_client, "Factory project")
    _turn_factory_on(db_uri, project)
    auth_app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "factory,automations_v2"}
    )
    source, headers = _factory_project_agent(auth_app, db_uri, project)
    conversations = SqlAlchemyConversationStore(db_uri)
    factory = auth_app.state.factory
    role = (
        LEAD_IDENTITY_UUID
        if caller == "lead"
        else factory.identities.create_identity(
            project,
            actor_user_id="alice@example.com",
            name="Worker",
            agent_id=conversations.get_conversation(source).agent_id,
        ).id
    )
    assert factory.identities.set_active_session(project, role, source)
    conversations.set_labels(source, {PROJECT_IDENTITY_LABEL_KEY: role})
    conversations.append(source, [_message("assistant", "finished", "Ready")])

    async def resolve_spec(agent_id, _session_id):
        agent = factory.agent_store.get(agent_id)
        return factory.agent_cache.load_spec(
            agent.id, agent.bundle_location, expand_env=agent.operator_authored
        )

    arguments = {
        "name": "Poll CI",
        "prompt": "Poll CI and merge when green",
        "rrule": "FREQ=HOURLY",
        "timezone": "UTC",
        "agent_id": conversations.get_conversation(source).agent_id,
        "session_mode": "new",
        "permission_mode": "default",
    }
    activation_reads = []
    if caller == "lead":
        # A native CLI's PreToolUse hook reviews the same arguments before its MCP call.
        with recorded_statements(db_uri, own_work_only=True) as reads:
            verdict = await asyncio.wait_for(
                auth_client.post(
                    f"/v1/sessions/{source}/policies/evaluate",
                    headers=headers,
                    json={
                        "event": {
                            "type": "PHASE_TOOL_CALL",
                            "data": {"name": "sys_scheduled_task_create", "arguments": arguments},
                        }
                    },
                ),
                timeout=5,
            )
        assert verdict.json()["result"] == "POLICY_ACTION_ALLOW", verdict.text
        activation_reads.append(
            (
                sum("FROM projects" in sql for sql in reads),
                sum("FROM project_identities" in sql for sql in reads),
            )
        )
    tasks = auth_app.state.scheduled_task_store
    if lookup_failure is not None:
        from sqlalchemy import event

        from omnigent.db.utils import get_or_create_engine

        database = get_or_create_engine(db_uri)
        failures = []

        def fail_project_read(_connection, _cursor, statement, *_args):
            fails = lookup_failure == "whole_request" or not failures
            if "FROM projects" in statement and fails:
                failures.append(statement)
                raise OSError("Authority unavailable")

        event.listen(database, "before_cursor_execute", fail_project_read)
        try:
            failed = await auth_client.post(
                f"/v1/sessions/{source}/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 0,
                    "method": "tools/call",
                    "params": {"name": "sys_scheduled_task_create", "arguments": arguments},
                },
            )
        finally:
            event.remove(database, "before_cursor_execute", fail_project_read)
        assert failed.json()["error"]["message"] == (
            "Could not resolve this role's Factory project; try again"
        ), failed.text
        assert failures
        assert tasks.list() == []
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=auth_app, client=("192.0.2.10", 12345)),
        base_url="http://test",
        headers={**_headers(), RUNNER_TUNNEL_TOKEN_HEADER: headers[RUNNER_TUNNEL_TOKEN_HEADER]},
    ) as server_client:
        runner = create_runner_app(server_client=server_client, spec_resolver=resolve_spec)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=runner), base_url="http://runner"
        ) as runner_client:
            previous = get_runner_client()
            set_runner_client(runner_client)
            params = {"name": "sys_scheduled_task_create", "arguments": arguments}
            asked = False
            try:
                for rpc_id in (1, 2):
                    with recorded_statements(db_uri, own_work_only=True) as reads:
                        response = await auth_client.post(
                            f"/v1/sessions/{source}/mcp",
                            headers=headers,
                            json={
                                "jsonrpc": "2.0",
                                "id": rpc_id,
                                "method": "tools/call",
                                "params": params,
                            },
                        )
                    activation_reads.append(
                        (
                            sum("FROM projects" in sql for sql in reads),
                            sum("FROM project_identities" in sql for sql in reads),
                        )
                    )
                    assert response.status_code == 200, response.text
                    assert "result" in response.json(), response.text
                    result = response.json()["result"]
                    if result.get("resultType") != "input_required":
                        break
                    # Approve, so the create reaches the route's own scope check.
                    asked = True
                    params = {
                        **params,
                        "requestState": result["requestState"],
                        "inputResponses": {
                            elicitation: {"action": "accept"}
                            for elicitation in result["inputRequests"]
                        },
                    }
            finally:
                set_runner_client(previous)
    output = json.loads(result["content"][0]["text"])
    if caller == "lead":
        assert "error" not in output, output
        task = tasks.get(output["id"])
        assert task.project_id == project
        assert task.session_mode == "new"
        assert task.session_id is None
        assert not asked
    else:
        assert "continue a session" in output["details"], output
        assert asked
        assert all(task.project_id != project for task in tasks.list())
    # One activation read per reviewed request; the Lead's dispatched create adds its own.
    assert activation_reads == [(1, 1), (2, 2)]


@pytest.mark.parametrize("auth_app", ["one_time"], indirect=True)
@pytest.mark.parametrize(
    "one_time,factory_on,project_case,update_kind",
    [
        pytest.param(True, True, "same", "project", id="one-time-factory-on"),
        pytest.param(False, True, "same", "project", id="recurring-factory-on"),
        pytest.param(True, False, "same", "project", id="one-time-factory-off"),
        pytest.param(False, False, "same", "project", id="recurring-factory-off"),
        pytest.param(True, True, "different", "project", id="different-project"),
        pytest.param(True, True, "unowned", "project", id="unowned-project"),
        pytest.param(True, True, "same", "pause", id="pause"),
        pytest.param(True, True, "same", "prompt", id="prompt"),
        pytest.param(False, True, "same", "clone_prompt", id="role-clone-prompt"),
    ],
)
async def test_role_automation_update_reuses_project_before_locked_refresh(
    auth_app, auth_client, db_uri, one_time, factory_on, project_case, update_kind
):
    from sqlalchemy import event

    from omnigent.db.query_context import current_query_name
    from omnigent.db.utils import get_or_create_engine
    from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
    from omnigent.server.agent_session_scope import AUTOMATION_SOURCE_LABEL_KEYS
    from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY

    project_owner = "member@example.com" if project_case == "unowned" else "alice@example.com"
    _make_user(db_uri, project_owner)
    project = await _make_project(auth_client, "Automation project", owner=project_owner)
    selected = (
        await _make_project(auth_client, "Other project")
        if project_case == "different"
        else project
    )
    _turn_factory_on(db_uri, project, owner=project_owner)
    source, headers = _factory_project_agent(auth_app, db_uri, project)
    target = (
        source
        if update_kind in {"project", "clone_prompt"}
        else _owned_session(
            db_uri, project_id=project, terminal_launch_args=["--permission-mode", "default"]
        )
    )
    conversations = SqlAlchemyConversationStore(db_uri)
    role = LEAD_IDENTITY_UUID
    if update_kind == "clone_prompt":
        role = auth_app.state.factory.identities.create_identity(
            project,
            actor_user_id=project_owner,
            name="Worker",
            agent_id=conversations.get_conversation(source).agent_id,
        ).id
        assert auth_app.state.factory.identities.set_active_session(project, role, source)
        conversations.append(source, [_message("assistant", "finished", "Ready")])
    conversations.set_labels(source, {PROJECT_IDENTITY_LABEL_KEY: role})
    auth_app.state.feature_flags = resolve_feature_flags(
        {
            "OMNIGENT_FEATURES": "automations_v2,one_time_automations"
            + (",factory" if factory_on else "")
        }
    )
    with recorded_statements(db_uri, own_work_only=True) as create_reads:
        created = await auth_client.post(
            "/v1/scheduled-tasks",
            headers=_headers() if project_case == "unowned" else headers,
            json=_create_body(
                project_id=None if project_case == "unowned" else project,
                session_mode="new" if update_kind == "clone_prompt" else "continue",
                session_id=None if update_kind == "clone_prompt" else target,
                source_session_id=source if update_kind == "clone_prompt" else None,
                permission_mode="default",
                rrule="FREQ=DAILY;COUNT=1" if one_time else "FREQ=DAILY",
            ),
        )
    assert created.status_code == 200, created.text
    if update_kind == "clone_prompt":
        target = created.json()["source_session_id"]
        assert conversations.get_conversation(target).labels[PROJECT_IDENTITY_LABEL_KEY] == role
    # A fenced copy pre-checks admission, then locks the project before insertion.
    expected_create_reads = int(project_case != "unowned") + 2 * int(
        factory_on and update_kind == "clone_prompt"
    )
    assert sum("FROM projects" in sql for sql in create_reads) == expected_create_reads
    project_reads = []
    target_reads = []
    target_label_keys = []
    locked = False

    def record_project_read(_conn, _cursor, statement, _parameters, context, *_args):
        nonlocal locked
        if (
            current_query_name() == "omnigent.scheduled_task_store.update_task"
            and "FROM scheduled_tasks" in statement
        ):
            locked = True
        if "FROM projects" in statement:
            project_reads.append(locked)
        if "FROM conversation_labels" in statement:
            for params in context.compiled_parameters:
                if params.get("conversation_id") != target:
                    continue
                keys = set(
                    params.get("keys", ())
                    or [value for key, value in params.items() if key.startswith("keys_")]
                )
                target_reads.append(locked)
                target_label_keys.append(keys)

    database = get_or_create_engine(db_uri)
    event.listen(database, "before_cursor_execute", record_project_read)
    try:
        with recorded_statements(db_uri, own_work_only=True) as update_reads:
            updated = await auth_client.patch(
                f"/v1/scheduled-tasks/{created.json()['id']}",
                headers=headers,
                json=(
                    {"project_id": selected, "name": "Updated automation"}
                    if update_kind == "project"
                    else {"state": "paused"}
                    if update_kind == "pause"
                    else {"prompt": "Updated automation"}
                ),
            )
    finally:
        event.remove(database, "before_cursor_execute", record_project_read)
    expected_status = {"same": 200, "different": 403, "unowned": 404}[project_case]
    assert updated.status_code == expected_status, updated.text
    if project_case == "same":
        assert updated.json()["project_id"] == project
    if update_kind != "project":
        assert updated.json()["state" if update_kind == "pause" else "prompt"] == (
            "paused" if update_kind == "pause" else "Updated automation"
        )
        assert target_reads == [False, True], target_reads
        assert all(set(AUTOMATION_SOURCE_LABEL_KEYS) <= keys for keys in target_label_keys)
    expected_reads = (
        [False, False] if project_case != "same" else [False, True] if factory_on else [False]
    )
    assert project_reads == expected_reads, project_reads
    assert sum("FROM projects" in sql for sql in update_reads) == len(project_reads)


def _turn_factory_on(db_uri: str, project_id: str, *, owner: str = "alice@example.com") -> None:
    """Enable Factory on a project, which also inserts its Lead, so the project is active."""
    from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore

    SqlAlchemyFactorySettingsStore(db_uri).update(
        project_id, actor_user_id=owner, changes={"enabled": True}
    )


@pytest.mark.parametrize("auth_app", [True], indirect=True)
@pytest.mark.parametrize(
    "factory_project,forwarded_cap_disabled",
    [(False, False), (True, False), (True, True)],
    ids=["ordinary", "factory", "factory-forwarded-cap-disabled"],
)
async def test_owner_agent_creates_a_recurring_automation_in_its_project(
    auth_app, auth_client, db_uri, factory_project, forwarded_cap_disabled
):
    """Factory availability leaves ordinary continuations and the Manager exception intact."""
    project_id = await _make_project(auth_client, "Agent project")
    if factory_project:
        _turn_factory_on(db_uri, project_id)
    headers = _agent_headers(db_uri)
    SqlAlchemyConversationStore(db_uri).set_conversation_project(
        headers[ORCHESTRATION_SOURCE_HEADER], project_id
    )
    target = _owned_session(
        db_uri, project_id=project_id, terminal_launch_args=["--permission-mode", "default"]
    )
    if forwarded_cap_disabled:
        from omnigent.server.factory_turn_cap import reserve_input

        auth_app.state.feature_flags = resolve_feature_flags(
            {"OMNIGENT_FEATURES": "factory,automations_v2,factory_forwarded_turn_caps"}
        )
        assert auth_app.state.factory_forwarded_caps_enabled()
        reserve_input(
            SqlAlchemyConversationStore(db_uri),
            headers[ORCHESTRATION_SOURCE_HEADER],
            uuid.uuid4().hex,
            LEVEL_EDIT,
        )
    auth_app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "factory,automations_v2"}
    )
    created = await auth_client.post(
        "/v1/scheduled-tasks",
        json=_create_body(
            session_mode="continue",
            session_id=target,
            project_id=project_id,
            rrule="FREQ=HOURLY",
            host_id=None,
            workspace=None,
        ),
        headers=headers,
    )
    assert created.status_code == 200, created.text
    assert created.json()["rrule"] == "FREQ=HOURLY"


@pytest.mark.parametrize("auth_app", [True], indirect=True)
@pytest.mark.parametrize("factory_project", [False, True])
async def test_a_manager_agents_event_trigger_stays_in_its_project(
    auth_app, auth_client, db_uri, factory_project
):
    """A project-scoped agent may watch events only in its own projects."""
    project_id = await _make_project(auth_client, "Manager project")
    if factory_project:
        _turn_factory_on(db_uri, project_id)
    other_project = await _make_project(auth_client, "Other project")
    headers = _agent_headers(db_uri)
    SqlAlchemyConversationStore(db_uri).set_conversation_project(
        headers[ORCHESTRATION_SOURCE_HEADER], project_id
    )
    target = _owned_session(
        db_uri, project_id=project_id, terminal_launch_args=["--permission-mode", "default"]
    )
    auth_app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "factory,automations_v2,session_triggers"}
    )
    auth_app.state.scheduled_task_dispatch_enabled = True

    def body(**trigger: object) -> dict[str, object]:
        created = _create_body(
            session_mode="continue",
            session_id=target,
            project_id=project_id,
            host_id=None,
            workspace=None,
            trigger_config={"provider": "omnigent", "events": ["turn.failed"], **trigger},
        )
        created.pop("rrule")
        return created

    # No project filter would hear every session the owner can read.
    for trigger in ({}, {"project_ids": [project_id, uuid.uuid4().hex]}):
        refused = await auth_client.post(
            "/v1/scheduled-tasks", json=body(**trigger), headers=headers
        )
        assert refused.status_code == 403, refused.text
        assert "its own projects" in refused.text
    created = await auth_client.post(
        "/v1/scheduled-tasks", json=body(project_ids=[project_id]), headers=headers
    )
    assert created.status_code == 200, created.text
    cross_project = await auth_client.post(
        "/v1/scheduled-tasks", json=body(project_ids=[project_id, other_project]), headers=headers
    )
    assert cross_project.status_code == (403 if factory_project else 200), cross_project.text
    # Widening it by an edit is refused too.
    widened = await auth_client.patch(
        f"/v1/scheduled-tasks/{created.json()['id']}",
        json={"trigger_config": {"provider": "omnigent", "events": ["turn.failed"]}},
        headers=headers,
    )
    assert widened.status_code == 403, widened.text


@pytest.mark.parametrize("auth_app", [True], indirect=True)
async def test_a_manager_agent_cannot_widen_its_subscription_past_its_project(
    auth_app, auth_client, db_uri
):
    """Clearing the project filter through the subscription route is refused too."""
    project_id = await _make_project(auth_client, "Manager project")
    _turn_factory_on(db_uri, project_id)
    # The agent's own session, on its runner, which its trigger continues.
    token = "scheduled-approval-token"
    source = _owned_session(
        db_uri, project_id=project_id, terminal_launch_args=["--permission-mode", "default"]
    )
    SqlAlchemyConversationStore(db_uri).set_runner_id(source, token_bound_runner_id(token))
    headers = {
        **_headers(),
        ORCHESTRATION_SOURCE_HEADER: source,
        RUNNER_TUNNEL_TOKEN_HEADER: token,
    }
    auth_app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "factory,automations_v2,session_triggers"}
    )
    auth_app.state.scheduled_task_dispatch_enabled = True
    body = _create_body(
        session_mode="continue",
        session_id=source,
        project_id=project_id,
        host_id=None,
        workspace=None,
        trigger_config={
            "provider": "omnigent",
            "events": ["turn.failed"],
            "project_ids": [project_id],
        },
    )
    body.pop("rrule")
    created = await auth_client.post("/v1/scheduled-tasks", json=body, headers=headers)
    assert created.status_code == 200, created.text
    url = f"/v1/scheduled-tasks/{created.json()['id']}/trigger-subscription"
    muted = await auth_client.patch(url, json={"mute_session_ids": ["a" * 32]}, headers=headers)
    assert muted.status_code == 200, muted.text
    widened = await auth_client.patch(url, json={"project_ids": None}, headers=headers)
    assert widened.status_code == 403, widened.text
    assert "its own projects" in widened.text


@pytest.mark.parametrize("auth_app", [True], indirect=True)
@pytest.mark.parametrize(
    "forwarded_cap_disabled", [False, True], ids=["uncapped", "forwarded-cap-disabled"]
)
async def test_a_manager_agent_edits_a_recurring_automation_in_its_project(
    auth_app, auth_client, db_uri, forwarded_cap_disabled
):
    """A Manager-level agent may change the rule of a recurring automation in its project."""
    project_id = await _make_project(auth_client, "Manager project")
    _turn_factory_on(db_uri, project_id)
    headers = _agent_headers(db_uri)
    SqlAlchemyConversationStore(db_uri).set_conversation_project(
        headers[ORCHESTRATION_SOURCE_HEADER], project_id
    )
    target = _owned_session(
        db_uri, project_id=project_id, terminal_launch_args=["--permission-mode", "default"]
    )
    task_id = await _create_task(
        auth_client, session_mode="continue", session_id=target, host_id=None, workspace=None
    )
    if forwarded_cap_disabled:
        from omnigent.server.factory_turn_cap import reserve_input

        auth_app.state.feature_flags = resolve_feature_flags(
            {"OMNIGENT_FEATURES": "factory,automations_v2,factory_forwarded_turn_caps"}
        )
        assert auth_app.state.factory_forwarded_caps_enabled()
        reserve_input(
            SqlAlchemyConversationStore(db_uri),
            headers[ORCHESTRATION_SOURCE_HEADER],
            uuid.uuid4().hex,
            LEVEL_EDIT,
        )
    auth_app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "factory,automations_v2"}
    )
    edited = await auth_client.patch(
        f"/v1/scheduled-tasks/{task_id}", json={"rrule": "FREQ=HOURLY"}, headers=headers
    )
    assert edited.status_code == 200, edited.text
    assert edited.json()["rrule"] == "FREQ=HOURLY"


@pytest.mark.parametrize("auth_app", [True], indirect=True)
async def test_an_editor_agent_is_refused_recurring_rules_but_keeps_one_time_ones(
    auth_app, auth_client, db_uri
):
    """An agent capped at Editor in its own project stays limited to one-time automations."""
    project_id = await _make_project(auth_client, "Capped project")
    _turn_factory_on(db_uri, project_id)
    headers = _agent_headers(db_uri)
    conversations = SqlAlchemyConversationStore(db_uri)
    source = headers[ORCHESTRATION_SOURCE_HEADER]
    conversations.set_conversation_project(source, project_id)
    conversations.set_labels(source, {_TURN_LEVEL_CAP_LABEL: str(LEVEL_EDIT)})
    target = _owned_session(
        db_uri, project_id=project_id, terminal_launch_args=["--permission-mode", "default"]
    )
    auth_app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "factory,automations_v2"}
    )
    body = _create_body(
        session_mode="continue",
        session_id=target,
        project_id=project_id,
        host_id=None,
        workspace=None,
    )
    recurring = await auth_client.post("/v1/scheduled-tasks", json=body, headers=headers)
    assert recurring.status_code == 403, recurring.text
    assert "one-time automations" in recurring.text

    auth_app.state.one_time_automations_enabled = True
    one_time = await auth_client.post(
        "/v1/scheduled-tasks",
        json={**body, "rrule": "FREQ=DAILY;COUNT=1"},
        headers=headers,
    )
    assert one_time.status_code == 200, one_time.text


@pytest.mark.parametrize("auth_app", [True], indirect=True)
async def test_a_runner_token_alone_cannot_borrow_a_manager_session_for_recurring_rules(
    auth_app, auth_client, db_uri
):
    """A token-only call speaks for every session on its runner, so a capped one can't borrow."""
    project_id = await _make_project(auth_client, "Manager project")
    _turn_factory_on(db_uri, project_id)
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    token = f"runner-{uuid.uuid4().hex}"
    managed = conversations.create_conversation()
    capped = conversations.create_conversation()
    for session in (managed, capped):
        conversations.set_conversation_project(session.id, project_id)
        conversations.set_runner_id(session.id, token_bound_runner_id(token))
        permissions.grant("alice@example.com", session.id, LEVEL_OWNER)
    conversations.set_labels(capped.id, {_TURN_LEVEL_CAP_LABEL: str(LEVEL_EDIT)})
    target = _owned_session(db_uri, project_id=project_id)
    auth_app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "factory,automations_v2"}
    )
    resp = await auth_client.post(
        "/v1/scheduled-tasks",
        json=_create_body(
            session_mode="continue",
            session_id=target,
            project_id=project_id,
            rrule="FREQ=HOURLY",
            host_id=None,
            workspace=None,
        ),
        headers={**_headers(), RUNNER_TUNNEL_TOKEN_HEADER: token},
    )
    assert resp.status_code == 403, resp.text
    assert "one-time automations" in resp.text


@pytest.mark.parametrize("auth_app", [True], indirect=True)
@pytest.mark.parametrize("phase", ["unchanged", "request", "unfiled"])
async def test_manual_agent_runs_preserve_the_authorized_target(
    auth_app, auth_client, db_uri, monkeypatch, phase
):
    project = await _make_project(auth_client, "Agent project")
    _turn_factory_on(db_uri, project)
    headers = _agent_headers(db_uri)
    SqlAlchemyConversationStore(db_uri).set_conversation_project(
        headers[ORCHESTRATION_SOURCE_HEADER], project
    )
    target = _owned_session(db_uri, project_id=project)
    replacement = _owned_session(db_uri)
    task_id = await _create_task(auth_client, session_mode="continue", session_id=target)
    auth_app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "factory,automations_v2"}
    )
    scheduler = auth_app.state.scheduled_task_scheduler
    store = auth_app.state.scheduled_task_store
    run_now = scheduler.run_now

    async def request(task, **kwargs):
        assert kwargs == ({} if phase == "unfiled" else {"authorized_session_id": target})
        if phase == "request":
            store.update(task_id, session_id=replacement)
        return await run_now(task, **kwargs)

    monkeypatch.setattr(scheduler, "run_now", request)
    if phase == "unfiled":
        SqlAlchemyConversationStore(db_uri).set_conversation_project(
            headers[ORCHESTRATION_SOURCE_HEADER], None
        )
    async with scheduler._poll_lock:
        response = await auth_client.post(f"/v1/scheduled-tasks/{task_id}/run", headers=headers)
        if phase == "request":
            assert response.status_code == 409, response.text
            assert store.list_pending_runs() == []
        else:
            assert response.status_code == 202, response.text
            run = store.get_run(response.json()["run_id"])
            snapshot, _ = store.claim_pending_run(run, now=run.scheduled_at + 1, lease_seconds=60)
            assert snapshot.session_id == target


@_SHARING
@pytest.mark.parametrize(
    "field",
    # A new session mode or agent clears the continued session.
    ["session_id", "host_id", "workspace", "execution_target", "session_mode", "agent_id"],
)
async def test_agents_cannot_retarget_a_shared_automation(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, db_uri: str, field: str
) -> None:
    # Each change must otherwise be valid: the check runs on what the update would save.
    auth_app.state.sandbox_config = _sandbox_deployment()
    other_host = "5d0f8c6a1b2e4f3a9c7d6e5f4a3b2c1d"
    auth_app.state.host_store.upsert_on_connect(other_host, "alice-desktop", "alice@example.com")
    task_id = await _create_task(
        auth_client, session_mode="continue", session_id=_owned_session(db_uri)
    )
    assert (await _share(auth_client, task_id, "bob@example.com")).status_code == 200
    before = (await auth_client.get(f"/v1/scheduled-tasks/{task_id}", headers=_headers())).json()
    change = {
        "session_id": _owned_session(db_uri),
        "host_id": other_host,
        "workspace": "/repo/other",
        "execution_target": "managed_sandbox",
        "session_mode": "new",
        "agent_id": builtin_agent_id(CODEX_NATIVE_AGENT_NAME),
    }[field]
    transport = httpx.ASGITransport(app=auth_app, client=("192.0.2.10", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as agent:
        refused = await agent.patch(
            f"/v1/scheduled-tasks/{task_id}", json={field: change}, headers=_agent_headers(db_uri)
        )
    assert refused.status_code == 403, refused.text
    assert "of a shared automation" in refused.json()["error"]["message"]
    after = (await auth_client.get(f"/v1/scheduled-tasks/{task_id}", headers=_headers())).json()
    assert after == before


@_SHARING
async def test_a_grant_made_during_an_agents_retarget_still_refuses_it(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.server.auth import LEVEL_READ
    from omnigent.server.routes.scheduled_task_permissions import has_scheduled_task_grants

    task_id = await _create_task(auth_client)
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("bob@example.com")

    async def share_after_the_early_check(
        request: object, fields: object, task: Any, permission_store: Any
    ) -> None:
        # The early check finds no grant; the owner shares the automation right after.
        assert not has_scheduled_task_grants(permission_store, task.id)
        permissions.grant_for_scheduled_task("bob@example.com", task.id, LEVEL_READ)

    monkeypatch.setattr(
        scheduled_tasks_routes, "require_agent_keeps_shared_target", share_after_the_early_check
    )
    transport = httpx.ASGITransport(app=auth_app, client=("192.0.2.10", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as agent:
        refused = await agent.patch(
            f"/v1/scheduled-tasks/{task_id}",
            json={"workspace": "/repo/other"},
            headers=_agent_headers(db_uri),
        )
    # The update's own check, under the task's lock, sees the grant.
    assert refused.status_code == 403, refused.text
    assert "of a shared automation" in refused.json()["error"]["message"]
    saved = (await auth_client.get(f"/v1/scheduled-tasks/{task_id}", headers=_headers())).json()
    assert (saved["workspace"], saved["host_id"]) == ("/repo", _HOST_ID)
    assert _task_grantees(db_uri, task_id) == ["bob@example.com"]


@_SHARING
async def test_a_grant_shares_the_session_an_agent_moved_the_automation_to(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ

    first, second = _owned_session(db_uri), _owned_session(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("erin@example.com")
    permissions.grant("erin@example.com", first, LEVEL_READ)
    task_id = await _create_task(auth_client, session_mode="continue", session_id=first)
    grant = SqlAlchemyPermissionStore.grant_for_scheduled_task
    reached, resume = threading.Event(), threading.Event()

    def wait_then_grant(
        self: SqlAlchemyPermissionStore, user_id: str, scheduled_task_id: str, level: int
    ) -> Any:
        reached.set()
        assert resume.wait(15)
        return grant(self, user_id, scheduled_task_id, level)

    monkeypatch.setattr(SqlAlchemyPermissionStore, "grant_for_scheduled_task", wait_then_grant)
    sharing = asyncio.ensure_future(_share(auth_client, task_id, "bob@example.com"))
    try:
        assert await asyncio.to_thread(reached.wait, 15)
        # Not shared yet, so both of the agent's retarget checks pass.
        transport = httpx.ASGITransport(app=auth_app, client=("192.0.2.10", 12345))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as agent:
            moved = await agent.patch(
                f"/v1/scheduled-tasks/{task_id}",
                json={"session_id": second},
                headers=_agent_headers(db_uri),
            )
        assert moved.status_code == 200, moved.text
    finally:
        resume.set()
    shared = await sharing
    assert shared.status_code == 200, shared.text
    owner = {"alice@example.com": LEVEL_OWNER}
    # The session the grant's load saw keeps its own sharing.
    assert _session_grants(db_uri, first) == {**owner, "erin@example.com": LEVEL_READ}
    assert _session_grants(db_uri, second) == {**owner, "bob@example.com": LEVEL_READ}


@_SHARING
async def test_agents_can_still_edit_a_shared_automation_in_place(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    session_id = _owned_session(db_uri)
    shared = await _create_task(auth_client, session_mode="continue", session_id=session_id)
    shared_new = await _create_task(auth_client)
    for task_id in (shared, shared_new):
        assert (await _share(auth_client, task_id, "bob@example.com")).status_code == 200
    unshared = await _create_task(auth_client)
    unchanged = {
        "session_id": session_id,
        "host_id": _HOST_ID,
        "workspace": "/repo",
        "execution_target": "connected_host",
    }
    edits = (
        (shared, {"name": "renamed"}),
        (shared, unchanged),
        # The route keeps the stored target for a null one.
        (shared_new, {"execution_target": None}),
        (unshared, {"workspace": "/x"}),
    )
    transport = httpx.ASGITransport(app=auth_app, client=("192.0.2.10", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as agent:
        for task_id, fields in edits:
            edited = await agent.patch(
                f"/v1/scheduled-tasks/{task_id}", json=fields, headers=_agent_headers(db_uri)
            )
            assert edited.status_code == 200, (fields, edited.text)
    assert (await auth_client.get(f"/v1/scheduled-tasks/{shared}", headers=_headers())).json()[
        "session_id"
    ] == session_id
    # The owner can move a shared automation themselves.
    moved = await auth_client.patch(
        f"/v1/scheduled-tasks/{shared}", json={"workspace": "/x"}, headers=_headers()
    )
    assert moved.status_code == 200, moved.text


@pytest.mark.parametrize(
    ("auth_app", "store_supports", "sharing"),
    [(True, True, True), (False, True, False), (True, False, False)],
    indirect=["auth_app"],
)
async def test_sharing_is_advertised_and_served_together(
    auth_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    store_supports: bool,
    sharing: bool,
) -> None:
    from omnigent.stores.permission_store import PermissionStore

    if not store_supports:
        monkeypatch.setattr(
            SqlAlchemyPermissionStore,
            "supports_scheduled_task_grants",
            PermissionStore.supports_scheduled_task_grants,
        )
    info = (await auth_client.get("/v1/info", headers=_headers())).json()
    assert info["scheduled_task_sharing"] is sharing
    # Clients gate the shared list on its own flag, as older servers lack it.
    assert info["scheduled_task_shared_with_me"] is sharing
    task_id = await _create_task(auth_client)
    shared = await _share(auth_client, task_id, "bob@example.com")
    listed = await auth_client.get(_permissions_url(task_id), headers=_headers())
    revoked = await auth_client.delete(
        _permissions_url(task_id, "bob@example.com"), headers=_headers()
    )
    # Listing and removing need only the store, whose grants runs apply on either scheduler.
    assert [shared.status_code, listed.status_code, revoked.status_code] == [
        200 if sharing else 403,
        200 if store_supports else 403,
        204 if store_supports else 403,
    ]
    for response in (shared, listed, revoked):
        if response.status_code == 403:
            assert response.json()["error"]["message"] == (
                "Sharing automations is not supported by this server."
            )


@_SHARING
async def test_an_automation_its_store_cannot_share_is_reported_and_refused(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy_id, current_id = await _create_task(auth_client), await _create_task(auth_client)

    async def listed_shareable() -> dict[str, bool]:
        listed = await auth_client.get("/v1/scheduled-tasks", headers=_headers())
        assert listed.status_code == 200, listed.text
        return {task["id"]: task["shareable"] for task in listed.json()["scheduled_tasks"]}

    assert await listed_shareable() == {legacy_id: True, current_id: True}
    monkeypatch.setattr(
        SqlAlchemyPermissionStore,
        "scheduled_task_shareable",
        lambda self, task_id: task_id != legacy_id,
    )
    assert await listed_shareable() == {legacy_id: False, current_id: True}
    for task_id, shareable in ((legacy_id, False), (current_id, True)):
        url = f"/v1/scheduled-tasks/{task_id}"
        detail = await auth_client.get(url, headers=_headers())
        renamed = await auth_client.patch(url, json={"name": "renamed"}, headers=_headers())
        assert [detail.json()["shareable"], renamed.json()["shareable"]] == [shareable] * 2

    permissions = SqlAlchemyPermissionStore(db_uri)
    users = {user.id for user in permissions.list_users()}
    refused = await _share(auth_client, legacy_id, "bob@example.com")
    assert refused.status_code == 403, refused.text
    assert refused.json()["error"]["code"] == "forbidden"
    assert refused.json()["error"]["message"] == (
        "This is a legacy automation. Clone it, then share the copy."
    )
    # Refused before any write.
    assert _task_grantees(db_uri, legacy_id) == []
    assert {user.id for user in permissions.list_users()} == users
    assert (await _share(auth_client, current_id, "bob@example.com")).status_code == 200
    # Sharing off is the reason given, as in the web app.
    auth_app.state.sharing_mode = lambda: SharingMode.OFF
    off = await _share(auth_client, legacy_id, "bob@example.com")
    assert off.json()["error"]["message"] == "Sharing has been disabled for this Omnigent server."


async def test_owners_still_remove_grants_after_automations_v2_is_turned_off(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ
    from omnigent.server.scheduled.run_sharing import sync_continued_session

    # This server runs without automations_v2; the grant was made while it was on.
    session_id = _owned_session(db_uri)
    task_id = await _create_task(auth_client, session_mode="continue", session_id=session_id)
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("bob@example.com")
    permissions.grant_for_scheduled_task("bob@example.com", task_id, LEVEL_READ)
    task = SqlAlchemyScheduledTaskStore(db_uri).get(task_id)
    session = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
    assert task is not None and session is not None

    async def run_sync() -> None:
        # What each run does with its continued session, on either scheduler.
        await sync_continued_session(
            task,
            session,
            forced=False,
            permission_store=permissions,
            app_state=auth_app.state,
            host_registry=None,
        )

    owner = {"alice@example.com": LEVEL_OWNER}
    await run_sync()
    assert _session_grants(db_uri, session_id) == {**owner, "bob@example.com": LEVEL_READ}
    listed = await auth_client.get(_permissions_url(task_id), headers=_headers())
    assert [p["user_id"] for p in listed.json()["permissions"]] == ["bob@example.com"]
    revoked = await auth_client.delete(
        _permissions_url(task_id, "bob@example.com"), headers=_headers()
    )
    assert revoked.status_code == 204, revoked.text
    assert _task_grantees(db_uri, task_id) == []
    assert _session_grants(db_uri, session_id) == owner
    await run_sync()
    assert _session_grants(db_uri, session_id) == owner


@_SHARING
async def test_grant_changes_reach_a_continued_session_at_once(
    auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ

    session_id = _owned_session(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("erin@example.com")
    permissions.grant("erin@example.com", session_id, LEVEL_READ)
    task_id = await _create_task(auth_client, session_mode="continue", session_id=session_id)

    # Removing someone the automation never shared with leaves the session alone,
    # including their own share of it, and runs no sync.
    revoked = await auth_client.delete(
        _permissions_url(task_id, "erin@example.com"), headers=_headers()
    )
    assert revoked.status_code == 204, revoked.text
    owner = {"alice@example.com": LEVEL_OWNER}
    assert _session_grants(db_uri, session_id) == {**owner, "erin@example.com": LEVEL_READ}

    # Once shared, the automation manages the session's sharing.
    assert (await _share(auth_client, task_id, "bob@example.com")).status_code == 200
    assert _session_grants(db_uri, session_id) == {**owner, "bob@example.com": LEVEL_READ}
    # Removing the last grantee revokes them too, and a share made by hand meanwhile.
    permissions.ensure_user("dave@example.com")
    permissions.grant("dave@example.com", session_id, LEVEL_READ)
    revoked = await auth_client.delete(
        _permissions_url(task_id, "bob@example.com"), headers=_headers()
    )
    assert revoked.status_code == 204, revoked.text
    assert _session_grants(db_uri, session_id) == owner

    def unreadable(*args: object, **kwargs: object) -> None:
        raise RuntimeError("grants unavailable")

    # A failed sync never fails the grant.
    monkeypatch.setattr(SqlAlchemyPermissionStore, "list_for_session", unreadable)
    assert (await _share(auth_client, task_id, "carol@example.com")).status_code == 200
    assert _task_grantees(db_uri, task_id) == ["carol@example.com"]


def _record_first_session(db_uri: str, task: Any, grantee: str) -> str:
    """Do what a continue automation's first run does: record its new session, then share it."""
    from omnigent.server.auth import LEVEL_READ
    from omnigent.stores.conversation_store import SCHEDULED_TASK_ORIGIN_LABEL_KEY

    session_id = _owned_session(db_uri, labels={SCHEDULED_TASK_ORIGIN_LABEL_KEY: task.id})
    schedules = SqlAlchemyScheduledTaskStore(db_uri)
    assert schedules.adopt_session(task.id, session_id, snapshot=task) == "adopted"
    SqlAlchemyPermissionStore(db_uri).grant(grantee, session_id, LEVEL_READ)
    return session_id


def _record_first_session_before_grant_delete(
    monkeypatch: pytest.MonkeyPatch, db_uri: str, grantee: str
) -> list[str]:
    """Record and share a first run's session just before a DELETE removes the grant.

    :returns: A list that holds the session's ID once it is recorded.
    """
    delete_grant = SqlAlchemyPermissionStore.revoke_for_scheduled_task
    recorded: list[str] = []

    def record_then_delete(
        self: SqlAlchemyPermissionStore, user_id: str, scheduled_task_id: str
    ) -> bool:
        if not recorded:
            task = SqlAlchemyScheduledTaskStore(db_uri).get(scheduled_task_id)
            recorded.append(_record_first_session(db_uri, task, grantee))
        return delete_grant(self, user_id, scheduled_task_id)

    monkeypatch.setattr(SqlAlchemyPermissionStore, "revoke_for_scheduled_task", record_then_delete)
    return recorded


@_SHARING
@pytest.mark.parametrize("recorded", ["after_task_load", "before_grant_delete"])
async def test_revoke_observes_a_session_adopted_after_task_load(
    auth_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    recorded: str,
) -> None:
    from omnigent.server.auth import LEVEL_OWNER

    task_id = await _create_task(auth_client, session_mode="continue")
    assert (await _share(auth_client, task_id, "bob@example.com")).status_code == 200
    sessions: list[str] = []
    if recorded == "before_grant_delete":
        sessions = _record_first_session_before_grant_delete(
            monkeypatch, db_uri, "bob@example.com"
        )
    else:
        load = SqlAlchemyScheduledTaskStore.get

        def load_then_record(self: SqlAlchemyScheduledTaskStore, scheduled_task_id: str) -> Any:
            # The DELETE's first read sees no session; the first run records one right after.
            task = load(self, scheduled_task_id)
            if not sessions:
                sessions.append(_record_first_session(db_uri, task, "bob@example.com"))
            return task

        monkeypatch.setattr(SqlAlchemyScheduledTaskStore, "get", load_then_record)
    writes: list[str] = []
    revoke = SqlAlchemyPermissionStore.revoke
    delete_grant = SqlAlchemyPermissionStore.revoke_for_scheduled_task

    def revoke_session(self: SqlAlchemyPermissionStore, user_id: str, session_id: str) -> bool:
        writes.append("session")
        return revoke(self, user_id, session_id)

    def revoke_grant(
        self: SqlAlchemyPermissionStore, user_id: str, scheduled_task_id: str
    ) -> bool:
        writes.append("automation")
        return delete_grant(self, user_id, scheduled_task_id)

    def unreadable(*args: object, **kwargs: object) -> None:
        raise RuntimeError("grants unavailable")

    monkeypatch.setattr(SqlAlchemyPermissionStore, "revoke", revoke_session)
    monkeypatch.setattr(SqlAlchemyPermissionStore, "revoke_for_scheduled_task", revoke_grant)
    # The forced sync can't read the session's grants, so only the route's own revokes act.
    list_for_session = SqlAlchemyPermissionStore.list_for_session
    monkeypatch.setattr(SqlAlchemyPermissionStore, "list_for_session", unreadable)
    revoked = await auth_client.delete(
        _permissions_url(task_id, "bob@example.com"), headers=_headers()
    )
    monkeypatch.setattr(SqlAlchemyPermissionStore, "list_for_session", list_for_session)
    assert revoked.status_code == 204, revoked.text
    assert _task_grantees(db_uri, task_id) == []
    assert _session_grants(db_uri, sessions[0]) == {"alice@example.com": LEVEL_OWNER}
    # A session recorded before the revoke reads the task goes first, so a failure keeps
    # the grant; one recorded later is revoked once the grant is gone.
    assert writes == (
        ["session", "automation"] if recorded == "after_task_load" else ["automation", "session"]
    )


@_SHARING
@pytest.mark.parametrize("recorded_meanwhile", [False, True])
async def test_a_revoke_that_cannot_reach_the_session_keeps_the_grant_for_a_retry(
    auth_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    recorded_meanwhile: bool,
) -> None:
    from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ

    session_id = None if recorded_meanwhile else _owned_session(db_uri)
    task_id = await _create_task(auth_client, session_mode="continue", session_id=session_id)
    assert (await _share(auth_client, task_id, "bob@example.com")).status_code == 200
    sessions = (
        _record_first_session_before_grant_delete(monkeypatch, db_uri, "bob@example.com")
        if recorded_meanwhile
        else [session_id]
    )
    revoke = SqlAlchemyPermissionStore.revoke

    def failing(self: SqlAlchemyPermissionStore, user_id: str, conversation_id: str) -> bool:
        raise RuntimeError("transient database error")

    url = _permissions_url(task_id, "bob@example.com")
    monkeypatch.setattr(SqlAlchemyPermissionStore, "revoke", failing)
    failed = await auth_client.delete(url, headers=_headers())
    assert failed.status_code == 500, failed.text
    assert failed.json()["error"]["code"] == "internal_error"
    # The automation grant, put back if it was already deleted, records that the
    # session revoke is still owed.
    grants, _ = SqlAlchemyPermissionStore(db_uri).list_for_scheduled_task(task_id)
    assert [(grant.user_id, grant.level) for grant in grants] == [("bob@example.com", LEVEL_READ)]
    assert "bob@example.com" in _session_grants(db_uri, sessions[0])
    monkeypatch.setattr(SqlAlchemyPermissionStore, "revoke", revoke)
    assert (await auth_client.delete(url, headers=_headers())).status_code == 204
    assert _task_grantees(db_uri, task_id) == []
    assert _session_grants(db_uri, sessions[0]) == {"alice@example.com": LEVEL_OWNER}


@_SHARING
async def test_a_failed_read_after_the_grant_delete_restores_the_grant(
    auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server.auth import LEVEL_OWNER

    task_id = await _create_task(auth_client, session_mode="continue")
    assert (await _share(auth_client, task_id, "bob@example.com")).status_code == 200
    sessions = _record_first_session_before_grant_delete(monkeypatch, db_uri, "bob@example.com")
    delete_grant = SqlAlchemyPermissionStore.revoke_for_scheduled_task
    get = SqlAlchemyScheduledTaskStore.get
    state = {"failures_left": 1, "fail_next_read": False}

    def delete_then_fail_the_next_read(
        self: SqlAlchemyPermissionStore, user_id: str, scheduled_task_id: str
    ) -> bool:
        deleted = delete_grant(self, user_id, scheduled_task_id)
        if state["failures_left"]:
            state["failures_left"] -= 1
            state["fail_next_read"] = True
        return deleted

    def get_or_fail(self: SqlAlchemyScheduledTaskStore, *args: Any, **kwargs: Any) -> Any:
        if state["fail_next_read"]:
            state["fail_next_read"] = False
            raise RuntimeError("transient database error")
        return get(self, *args, **kwargs)

    monkeypatch.setattr(
        SqlAlchemyPermissionStore, "revoke_for_scheduled_task", delete_then_fail_the_next_read
    )
    monkeypatch.setattr(SqlAlchemyScheduledTaskStore, "get", get_or_fail)
    url = _permissions_url(task_id, "bob@example.com")

    failed = await auth_client.delete(url, headers=_headers())

    assert failed.status_code == 500, failed.text
    # The grant is back, so the session recorded meanwhile is still owed a revoke.
    assert _task_grantees(db_uri, task_id) == ["bob@example.com"]
    assert "bob@example.com" in _session_grants(db_uri, sessions[0])
    assert (await auth_client.delete(url, headers=_headers())).status_code == 204
    assert _task_grantees(db_uri, task_id) == []
    assert _session_grants(db_uri, sessions[0]) == {"alice@example.com": LEVEL_OWNER}


@_SHARING
async def test_revoke_takes_back_a_share_a_run_makes_before_a_retarget(
    auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ

    session_id = _owned_session(db_uri)
    task_id = await _create_task(auth_client, session_mode="continue", session_id=session_id)
    assert (await _share(auth_client, task_id, "bob@example.com")).status_code == 200
    delete_grant = SqlAlchemyPermissionStore.revoke_for_scheduled_task

    def reshare_and_retarget(
        self: SqlAlchemyPermissionStore, user_id: str, scheduled_task_id: str
    ) -> bool:
        # A run's sync shares the session again after the DELETE's first revoke, then
        # the owner moves the automation to a new session each run.
        self.grant(user_id, session_id, LEVEL_READ)
        SqlAlchemyScheduledTaskStore(db_uri).update(task_id, session_mode="new", session_id=None)
        return delete_grant(self, user_id, scheduled_task_id)

    monkeypatch.setattr(
        SqlAlchemyPermissionStore, "revoke_for_scheduled_task", reshare_and_retarget
    )
    revoked = await auth_client.delete(
        _permissions_url(task_id, "bob@example.com"), headers=_headers()
    )
    assert revoked.status_code == 204, revoked.text
    assert _task_grantees(db_uri, task_id) == []
    assert _session_grants(db_uri, session_id) == {"alice@example.com": LEVEL_OWNER}


@_SHARING
async def test_a_revoke_cancelled_after_the_grant_delete_restores_the_grant(
    auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    from omnigent.server.auth import LEVEL_READ

    task_id = await _create_task(auth_client)
    assert (await _share(auth_client, task_id, "bob@example.com")).status_code == 200
    delete_grant = SqlAlchemyPermissionStore.revoke_for_scheduled_task
    deleted, release = threading.Event(), threading.Event()

    def delete_then_wait(
        self: SqlAlchemyPermissionStore, user_id: str, scheduled_task_id: str
    ) -> bool:
        removed = delete_grant(self, user_id, scheduled_task_id)
        deleted.set()
        release.wait(15)
        return removed

    monkeypatch.setattr(SqlAlchemyPermissionStore, "revoke_for_scheduled_task", delete_then_wait)
    pending = asyncio.ensure_future(
        auth_client.delete(_permissions_url(task_id, "bob@example.com"), headers=_headers())
    )
    try:
        assert await asyncio.to_thread(deleted.wait, 15)
        # As when the client disconnects.
        pending.cancel()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await pending
    grants, _ = SqlAlchemyPermissionStore(db_uri).list_for_scheduled_task(task_id)
    assert [(grant.user_id, grant.level) for grant in grants] == [("bob@example.com", LEVEL_READ)]


@_SHARING
async def test_a_revoke_cancelled_before_the_grant_delete_commits_keeps_a_retry(
    auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ

    session_id = _owned_session(db_uri)
    task_id = await _create_task(auth_client, session_mode="continue", session_id=session_id)
    assert (await _share(auth_client, task_id, "bob@example.com")).status_code == 200
    delete_grant = SqlAlchemyPermissionStore.revoke_for_scheduled_task
    deleting, release, finished = threading.Event(), threading.Event(), threading.Event()

    def wait_then_delete(
        self: SqlAlchemyPermissionStore, user_id: str, scheduled_task_id: str
    ) -> bool:
        deleting.set()
        release.wait(15)
        try:
            return delete_grant(self, user_id, scheduled_task_id)
        finally:
            finished.set()

    monkeypatch.setattr(SqlAlchemyPermissionStore, "revoke_for_scheduled_task", wait_then_delete)
    url = _permissions_url(task_id, "bob@example.com")
    pending = asyncio.ensure_future(auth_client.delete(url, headers=_headers()))
    try:
        assert await asyncio.to_thread(deleting.wait, 15)
        # The client disconnects while the delete is still running.
        pending.cancel()
        # The request waits out the delete rather than restoring the grant under it.
        await asyncio.wait([pending], timeout=1)
        assert not pending.done()
        # A run shares the session meanwhile, finding the automation grant still there.
        SqlAlchemyPermissionStore(db_uri).grant("bob@example.com", session_id, LEVEL_READ)
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert await asyncio.to_thread(finished.wait, 15)

    # The grant is back after the delete, so the owed session revoke can still be retried.
    assert _task_grantees(db_uri, task_id) == ["bob@example.com"]
    monkeypatch.setattr(SqlAlchemyPermissionStore, "revoke_for_scheduled_task", delete_grant)
    assert (await auth_client.delete(url, headers=_headers())).status_code == 204
    assert _task_grantees(db_uri, task_id) == []
    assert _session_grants(db_uri, session_id) == {"alice@example.com": LEVEL_OWNER}


@_SHARING
async def test_session_permissions_name_the_automation_that_manages_them(
    auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server.auth import LEVEL_MANAGE
    from omnigent.stores.conversation_store import SCHEDULED_TASK_ORIGIN_LABEL_KEY

    task_id = await _create_task(auth_client, session_mode="continue", name="Daily digest")
    # The session the automation's first run created.
    session_id = _owned_session(db_uri, labels={SCHEDULED_TASK_ORIGIN_LABEL_KEY: task_id})
    schedules = SqlAlchemyScheduledTaskStore(db_uri)
    assert schedules.adopt_session(task_id, session_id, snapshot=schedules.get(task_id)) == (
        "adopted"
    )

    async def manager(session: str, email: str = "alice@example.com") -> object:
        listed = await auth_client.get(
            f"/v1/sessions/{session}/permissions", headers=_headers(email)
        )
        assert listed.status_code == 200, listed.text
        return listed.json()["managed_by_automation"]

    assert await manager(session_id) is None
    assert (await _share(auth_client, task_id, "bob@example.com")).status_code == 200
    assert await manager(session_id) == {"id": task_id, "name": "Daily digest"}
    # Only someone who can see the automation is told about it.
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("carol@example.com")
    permissions.grant("carol@example.com", session_id, LEVEL_MANAGE)
    assert await manager(session_id, "carol@example.com") is None
    # Another of its runs' sessions is not the one it continues.
    older = _owned_session(db_uri, labels={SCHEDULED_TASK_ORIGIN_LABEL_KEY: task_id})
    assert await manager(older) is None

    # A new-session automation's runs keep their own sharing.
    new_task = await _create_task(auth_client)
    run_session = _owned_session(db_uri, labels={SCHEDULED_TASK_ORIGIN_LABEL_KEY: new_task})
    assert (await _share(auth_client, new_task, "bob@example.com")).status_code == 200
    assert await manager(run_session) is None
    assert "bob@example.com" not in _session_grants(db_uri, run_session)

    def unavailable(self: SqlAlchemyScheduledTaskStore, scheduled_task_id: str) -> None:
        raise RuntimeError("scheduled task store unavailable")

    # The grants still load when the automation can't be read.
    monkeypatch.setattr(SqlAlchemyScheduledTaskStore, "get", unavailable)
    assert await manager(session_id) is None


@_SHARING
async def test_no_marker_for_a_session_its_automations_owner_does_not_own(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    from omnigent.server.auth import LEVEL_MANAGE
    from omnigent.stores.conversation_store import SCHEDULED_TASK_ORIGIN_LABEL_KEY

    task_id = await _create_task(auth_client, session_mode="continue")
    # Carol owns the session; Alice, the automation's owner, can only manage it.
    session_id = _owned_session(
        db_uri, "carol@example.com", labels={SCHEDULED_TASK_ORIGIN_LABEL_KEY: task_id}
    )
    SqlAlchemyPermissionStore(db_uri).grant("alice@example.com", session_id, LEVEL_MANAGE)
    schedules = SqlAlchemyScheduledTaskStore(db_uri)
    assert schedules.adopt_session(task_id, session_id, snapshot=schedules.get(task_id)) == (
        "adopted"
    )
    assert (await _share(auth_client, task_id, "bob@example.com")).status_code == 200
    listed = await auth_client.get(f"/v1/sessions/{session_id}/permissions", headers=_headers())
    assert listed.status_code == 200, listed.text
    assert listed.json()["managed_by_automation"] is None


# ── Reading an automation shared with you ──────────────────────────────────────

_BOB = _headers("bob@example.com")
_CAROL = _headers("carol@example.com")


def _in_groups(monkeypatch: pytest.MonkeyPatch, groups: dict[str, list[str]]) -> None:
    """Place callers in *groups*, as a permission store that models groups would."""

    def caller_principals(self: SqlAlchemyPermissionStore, user_id: str) -> list[str]:
        return [user_id, *groups.get(user_id, [])]

    monkeypatch.setattr(SqlAlchemyPermissionStore, "caller_principals", caller_principals)


def _read_urls(task_id: str) -> list[str]:
    url = f"/v1/scheduled-tasks/{task_id}"
    return [
        url,
        f"{url}/runs",
        f"{url}/run-steps",
        f"{url}/run-pull-requests",
        f"{url}/run-stats",
    ]


@pytest_asyncio.fixture()
async def workflows_client(
    runtime_init: None, db_uri: str, tmp_path: Path, mock_llm: ControllableMockClient
) -> AsyncIterator[httpx.AsyncClient]:
    """A server that shares automations and serves their run steps."""
    app = _build_app(db_uri, tmp_path, persistent=True, workflows=True)
    _make_user(db_uri)
    _register_host(app, _HOST_ID, "alice@example.com")
    async with _serve(app, mock_llm, tmp_path) as client:
        yield client


@pytest.mark.usefixtures("clean_session_read_state")
async def test_recipients_read_an_automation_its_runs_and_their_steps(
    workflows_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.runtime import pending_elicitations
    from omnigent.server.auth import LEVEL_READ
    from omnigent.server.routes._sessions.helpers import _set_read_state
    from omnigent.stores.session_journal_store import SessionJournalStore

    client = workflows_client
    task_id = await _create_task(client)
    # Bob can open this run's session, which has a cost, an approval and a plan.
    run_id, shared_session = uuid.uuid4().hex, _owned_session(db_uri)
    _seed_run(db_uri, task_id, run_id, scheduled_at=3000, conversation_id=shared_session)
    SqlAlchemyPermissionStore(db_uri).grant("bob@example.com", shared_session, LEVEL_READ)
    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.set_session_live_status(shared_session, "idle")
    conversations.set_session_usage(shared_session, {"total_cost_usd": 1.5})
    elicitation_id = uuid.uuid4().hex
    pending_elicitations.record_publish(
        shared_session,
        {"type": "response.elicitation_request", "elicitation_id": elicitation_id},
    )
    for user_id in ("alice@example.com", "bob@example.com"):
        _set_read_state(user_id, shared_session, 1, True)
    plan = {"name": "Triage", "steps": [{"id": "explore", "name": "Explore"}]}
    SessionJournalStore(db_uri).append(
        shared_session, "plan", plan, idempotency_key="plan", scheduled_task_run_id=run_id
    )
    # A run from a session that isn't shared with anyone, and one with no session.
    failed_id, skipped_id = uuid.uuid4().hex, uuid.uuid4().hex
    _seed_run(
        db_uri,
        task_id,
        failed_id,
        scheduled_at=2000,
        status="failed",
        error_code="runner_start_failed",
        error="the agent at runner.example.com exited",
        conversation_id=_owned_session(db_uri),
    )
    _seed_run(
        db_uri,
        task_id,
        skipped_id,
        scheduled_at=1000,
        status="skipped",
        error_code="no_online_host",
        error="no host was online",
        conversation_id=None,
    )
    assert (await _share(client, task_id, "bob@example.com")).status_code == 200
    assert (await _share(client, task_id, "team")).status_code == 200
    _in_groups(monkeypatch, {"carol@example.com": ["team"]})

    def display_names(self: SqlAlchemyPermissionStore, user_ids: list[str]) -> dict[str, str]:
        return {user_id: user_id.split("@")[0].title() for user_id in user_ids}

    monkeypatch.setattr(SqlAlchemyPermissionStore, "display_names", display_names)
    owned, owned_runs, owned_steps, _, _ = [
        (await client.get(url, headers=_headers())).json() for url in _read_urls(task_id)
    ]
    assert (owned["viewer_role"], owned["owner_display_name"]) == ("owner", None)
    newest = owned_runs["runs"][0]
    assert (newest["session_cost_usd"], newest["conversation_pending_approvals"]) == (1.5, 1)
    assert (newest["conversation_status"], newest["viewer_unread"]) == ("idle", True)
    assert owned_runs["runs"][1]["error_detail"] == "the agent at runner.example.com exited"
    assert [run["run_id"] for run in owned_steps["runs"]] == [run_id]
    # A recipient sees each run's outcome, none of its session's data, and no plans.
    without_session = {
        "error_detail": None,
        "conversation_updated_at": None,
        "conversation_status": None,
        "viewer_last_seen": None,
        "viewer_unread": None,
        "session_cost_usd": None,
        "conversation_pending_approvals": 0,
    }

    def refuse_session_read(*args: object) -> None:
        raise AssertionError("a recipient's history reads no session")

    # Directly and through a group.
    for recipient in (_BOB, _CAROL):
        with pytest.MonkeyPatch.context() as patched:
            patched.setattr(
                SqlAlchemyConversationStore, "get_session_activity", refuse_session_read
            )
            patched.setattr(SessionJournalStore, "run_start_plans", refuse_session_read)
            responses = [await client.get(url, headers=recipient) for url in _read_urls(task_id)]
        assert [r.status_code for r in responses] == [200] * 5, responses[-1].text
        task, runs, steps, run_prs, _ = (r.json() for r in responses)
        assert task == {**owned, "viewer_role": "viewer", "owner_display_name": "Alice"}
        assert runs == {
            "runs": [{**run, **without_session} for run in owned_runs["runs"]],
            "next_cursor": None,
        }
        assert [run["id"] for run in runs["runs"]] == [run_id, failed_id, skipped_id]
        assert steps == {"runs": [], "next_cursor": None}
        assert run_prs == {"runs": [], "refresh_pending": False, "next_cursor": None}
    pending_elicitations.resolve(shared_session, elicitation_id)

    # Someone it isn't shared with sees what a missing automation shows.
    missing = await client.get(
        _read_urls(uuid.uuid4().hex)[0], headers=_headers("dave@example.com")
    )
    for url in _read_urls(task_id):
        hidden = await client.get(url, headers=_headers("dave@example.com"))
        assert (hidden.status_code, hidden.json()) == (404, missing.json()), url

    # Removing the grant, or deleting the automation, ends a recipient's access.
    revoked = await client.delete(_permissions_url(task_id, "bob@example.com"), headers=_headers())
    assert revoked.status_code == 204, revoked.text
    assert [(await client.get(url, headers=_BOB)).status_code for url in _read_urls(task_id)] == [
        404
    ] * 5
    assert (await client.delete(_read_urls(task_id)[0], headers=_headers())).status_code == 200
    assert (await client.get(_read_urls(task_id)[0], headers=_CAROL)).status_code == 404


async def test_run_stats_answer_a_recipient_as_they_answer_the_owner(
    workflows_client: httpx.AsyncClient, db_uri: str
) -> None:
    """Run counts are outcomes a recipient already sees in the run list."""
    client = workflows_client
    task_id = await _create_task(client)
    _seed_run(
        db_uri,
        task_id,
        uuid.uuid4().hex,
        scheduled_at=int(time.time()) - 60,
        status="failed",
        conversation_id=None,
    )
    assert (await _share(client, task_id, "bob@example.com")).status_code == 200
    url = f"/v1/scheduled-tasks/{task_id}/run-stats"

    owned = await client.get(url, headers=_headers())
    shared = await client.get(url, headers=_BOB)

    assert (owned.status_code, shared.status_code) == (200, 200), shared.text
    counted = {"succeeded": 0, "failed": 1, "skipped": 0, "in_progress": 0}
    assert _run_stats_totals(owned.json()) == _run_stats_totals(shared.json()) == counted
    assert shared.json()["timezone"] == owned.json()["timezone"]


async def test_each_run_lists_the_prs_it_created_or_worked_on(
    workflows_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A PR belongs to the run whose turn the session was in when the server first stored it.

    A continued session's run records finishing when its prompt is delivered, so
    PRs its agent opens minutes later still count, while chat between runs adds
    none. Paging and switching the task to new sessions don't move PRs.
    """
    from omnigent.server import session_pull_requests as server_prs
    from omnigent.stores.conversation_store import (
        SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY,
        SCHEDULED_TASK_RUN_LABEL_KEY,
    )
    from omnigent.stores.session_pull_request_store import (
        FetchedState,
        PullRequestReport,
        SessionPullRequestStore,
    )

    client = workflows_client
    conversations = SqlAlchemyConversationStore(db_uri)
    shared = _owned_session(db_uri)
    task_id = await _create_task(client, session_mode="continue", session_id=shared)
    prs = SessionPullRequestStore(db_uri)

    def link(session: str, number: int, relationship: str = "worked_on") -> str:
        url = f"https://github.com/example/repo/pull/{number}"
        report = PullRequestReport(
            url=url,
            provider="github",
            host="github.com",
            repository="example/repo",
            number=number,
            relationship=relationship,  # type: ignore[arg-type]
            first_seen_at=1.0,
            last_seen_at=1.0,
            title=f"Change {number}",
        )
        prs.apply_report(session, [report], complete=True)
        return url

    def serve(session: str, run_id: str) -> None:
        conversations.set_labels(session, {SCHEDULED_TASK_RUN_LABEL_KEY: run_id})

    newest, later, earlier = uuid.uuid4().hex, uuid.uuid4().hex, uuid.uuid4().hex
    # The newest run started a session of its own, where the user linked a PR.
    own = _owned_session(db_uri)
    legacy = f"https://github.com/example/repo/pull/{1}"
    prs.attach(
        own,
        PullRequestReport(
            url=legacy,
            provider="github",
            host="github.com",
            repository="example/repo",
            number=1,
            relationship="attached",
            first_seen_at=1.0,
            last_seen_at=1.0,
        ),
    )
    conversations.set_labels(own, {SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY: newest})
    serve(own, newest)
    link(own, 2, "inferred")
    # Each continued run "finished" when its prompt was delivered.
    for run_id, start, session in (
        (newest, 3000, own),
        (later, 2000, shared),
        (earlier, 1000, shared),
    ):
        _seed_run(
            db_uri,
            task_id,
            run_id,
            scheduled_at=start,
            fired_at=start,
            finished_at=start + 1,
            conversation_id=session,
        )
    _seed_run(db_uri, task_id, uuid.uuid4().hex, status="skipped", conversation_id=None)
    serve(shared, earlier)
    # Minutes after delivery, the agent is still working on the earlier run.
    first = link(shared, 3)
    # The user writes to the session, then opens a PR by chatting.
    assert conversations.clear_scheduled_run_label(shared, earlier)
    chat = link(shared, 4)
    serve(shared, later)
    second = link(shared, 5, "created")
    # Seen again during the later run, the first PR stays the earlier run's.
    link(shared, 3)
    prs.apply_report(
        shared,
        [],
        fetched=[
            FetchedState(url=first, number=3, state="OPEN", is_draft=False),
            FetchedState(url=chat, number=4, state="CLOSED", is_draft=False),
            FetchedState(url=second, number=5, state="MERGED", is_draft=False),
        ],
        requested_at=time.time(),
    )
    refreshed: list[str] = []
    monkeypatch.setattr(server_prs, "request_refresh", refreshed.append)
    url = f"/v1/scheduled-tasks/{task_id}/run-pull-requests"

    async def attribution(limit: int) -> list[tuple[str, list[tuple[str, str | None]]]]:
        rows: list[tuple[str, list[tuple[str, str | None]]]] = []
        after: str | None = None
        while True:
            query = f"?limit={limit}" + (f"&after={after}" if after else "")
            response = await client.get(url + query, headers=_headers())
            assert response.status_code == 200, response.text
            page = response.json()
            rows += [
                (run["run_id"], [(pr["url"], pr["state"]) for pr in run["pull_requests"]])
                for run in page["runs"]
            ]
            after = page["next_cursor"]
            if after is None:
                return rows

    expected = [
        (newest, [(legacy, None)]),
        (later, [(second, "MERGED")]),
        (earlier, [(first, "OPEN")]),
    ]
    assert await attribution(20) == expected
    with recorded_statements(db_uri, own_work_only=True) as statements:
        assert await attribution(1) == expected
    # Only the page with the user-linked PR needs the session's initial-run label.
    assert sum("FROM conversation_labels" in sql for sql in statements) == 1
    # The session lists every PR; the runs leave out chat and the branch's PR.
    session_prs = (
        await client.get(f"/v1/sessions/{shared}/pull-requests", headers=_headers())
    ).json()
    assert {pr["url"] for pr in session_prs["data"]} == {first, chat, second}
    assert set(refreshed) == {own}
    assert (await client.get(url, headers=_headers())).json()["refresh_pending"] is True

    switched = await client.patch(
        f"/v1/scheduled-tasks/{task_id}", json={"session_mode": "new"}, headers=_headers()
    )
    assert switched.json()["session_mode"] == "new", switched.text
    assert await attribution(20) == expected

    project = await _make_project(client, "Agent project")
    other = await _make_project(client, "Other project")
    headers = _agent_headers(db_uri)
    conversations.set_conversation_project(headers[ORCHESTRATION_SOURCE_HEADER], project)
    conversations.set_conversation_project(own, project)
    conversations.set_conversation_project(shared, other)
    app = client._transport.app
    app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory,workflows"})
    base = f"/v1/scheduled-tasks/{task_id}"
    for suffix in ("runs", "run-steps", "run-pull-requests"):
        assert (await client.get(f"{base}/{suffix}", headers=headers)).status_code == 200

    _turn_factory_on(db_uri, project)
    # The current task is unbound; historical sessions still determine content access.
    for suffix in ("runs", "run-steps", "run-pull-requests"):
        assert (await client.get(f"{base}/{suffix}", headers=headers)).status_code == 404
        assert (await client.get(f"{base}/{suffix}", headers=_headers())).status_code == 200
    selected = await client.patch(
        base, json={"session_mode": "continue", "session_id": shared}, headers=_headers()
    )
    assert selected.status_code == 200, selected.text
    assert (await client.delete(base, headers=headers)).status_code == 404
    assert (await client.get(base, headers=_headers())).status_code == 200
    conversations.set_conversation_project(shared, project)
    for suffix in ("runs", "run-steps", "run-pull-requests"):
        assert (await client.get(f"{base}/{suffix}", headers=headers)).status_code == 200
    assert await conversations.delete_conversation(shared)
    conversations.set_conversation_project(headers[ORCHESTRATION_SOURCE_HEADER], None)
    for suffix in ("runs", "run-steps", "run-pull-requests"):
        assert (await client.get(f"{base}/{suffix}", headers=headers)).status_code == 200
    assert (await client.delete(base, headers=headers)).status_code == 200


def _automation_session(db_uri: str, task_id: str, run_id: str, *, serving: bool = True) -> str:
    """A session the automation's run created, bound to a runner that takes messages.

    :param serving: Whether the session's run label already names the run.
    """
    from omnigent.runner.identity import token_bound_runner_id
    from omnigent.server.auth import LEVEL_OWNER
    from omnigent.stores.conversation_store import (
        SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY,
        SCHEDULED_TASK_ORIGIN_LABEL_KEY,
        SCHEDULED_TASK_RUN_LABEL_KEY,
    )

    conversations = SqlAlchemyConversationStore(db_uri)
    session = conversations.create_conversation().id
    SqlAlchemyPermissionStore(db_uri).grant("alice@example.com", session, LEVEL_OWNER)
    conversations.set_labels(
        session,
        {
            SCHEDULED_TASK_ORIGIN_LABEL_KEY: task_id,
            SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY: run_id,
            **({SCHEDULED_TASK_RUN_LABEL_KEY: run_id} if serving else {}),
        },
    )
    conversations.set_runner_id(session, token_bound_runner_id("run-prs-test-runner"))
    return session


def _report_pr(db_uri: str, session: str, number: int) -> str:
    """Store a PR as the session's runner reports one."""
    from omnigent.stores.session_pull_request_store import (
        PullRequestReport,
        SessionPullRequestStore,
    )

    url = f"https://github.com/example/repo/pull/{number}"
    SessionPullRequestStore(db_uri).apply_report(
        session,
        [
            PullRequestReport(
                url=url,
                provider="github",
                host="github.com",
                repository="example/repo",
                number=number,
                relationship="created",
                first_seen_at=1.0,
                last_seen_at=1.0,
            )
        ],
        complete=True,
    )
    return url


async def _post_human_message(client: httpx.AsyncClient, session: str, text: str) -> None:
    response = await client.post(
        f"/v1/sessions/{session}/events",
        json={
            "type": "message",
            "data": {"role": "user", "content": [{"type": "text", "text": text}]},
        },
        headers=_headers(),
    )
    assert response.status_code == 202, response.text


async def _mirror_terminal_input(
    client: httpx.AsyncClient, session: str, text: str, source_id: str
) -> None:
    """Post a user message the native forwarder read from the terminal transcript."""
    response = await client.post(
        f"/v1/sessions/{session}/events",
        json={
            "type": "external_conversation_item",
            "data": {
                "item_type": "message",
                "item_data": {"role": "user", "content": [{"type": "input_text", "text": text}]},
                "response_id": "resp_native",
                "source_id": source_id,
            },
        },
        headers=_headers(),
    )
    assert response.status_code in (200, 201, 202), response.text


async def _run_prs(client: httpx.AsyncClient, task_id: str) -> dict[str, set[str]]:
    body = (
        await client.get(f"/v1/scheduled-tasks/{task_id}/run-pull-requests", headers=_headers())
    ).json()
    return {run["run_id"]: {pr["url"] for pr in run["pull_requests"]} for run in body["runs"]}


async def test_run_pr_polls_refresh_only_unsynced_sessions_or_stale_prs_on_the_page(
    workflows_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server import session_pull_requests as server_prs
    from omnigent.stores.conversation_store import SCHEDULED_TASK_RUN_LABEL_KEY

    task_id = await _create_task(workflows_client)
    older, newer = uuid.uuid4().hex, uuid.uuid4().hex
    session = _automation_session(db_uri, task_id, older, serving=False)
    _seed_run(db_uri, task_id, older, scheduled_at=1000, conversation_id=session)
    _seed_run(db_uri, task_id, newer, scheduled_at=2000, conversation_id=session)
    refreshed: list[str] = []
    monkeypatch.setattr(server_prs, "request_refresh", refreshed.append)

    async def refresh_pending(limit: int) -> bool:
        response = await workflows_client.get(
            f"/v1/scheduled-tasks/{task_id}/run-pull-requests?limit={limit}", headers=_headers()
        )
        assert response.status_code == 200, response.text
        return response.json()["refresh_pending"]

    # Even an empty session needs its first import, just once for both runs.
    assert await refresh_pending(2)
    assert refreshed == [session]
    refreshed.clear()

    _report_pr(db_uri, session, 1)  # Chat outside either run.
    assert not await refresh_pending(2)
    SqlAlchemyConversationStore(db_uri).set_labels(session, {SCHEDULED_TASK_RUN_LABEL_KEY: older})
    _report_pr(db_uri, session, 2)
    assert not await refresh_pending(1)
    assert refreshed == []
    assert await refresh_pending(2)
    assert refreshed == [session]


async def test_a_persons_message_ends_a_runs_pr_attribution_in_a_session_it_created(
    workflows_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Chat in an automation's own session adds no PR to its run, though the label stays.

    That holds for a message sent through the server and for input typed in the
    native terminal, but not for the terminal echoing the automation's prompt or
    a replayed transcript item.
    """
    from omnigent.runtime import pending_inputs
    from omnigent.server.routes._sessions.helpers import _publish_status
    from omnigent.stores.conversation_store import SCHEDULED_TASK_RUN_LABEL_KEY
    from tests.server.integration.test_sessions_harness_override import _stub_late_runner_bind

    client = workflows_client
    task_id = await _create_task(client)
    conversations = SqlAlchemyConversationStore(db_uri)
    run_id, next_run_id = uuid.uuid4().hex, uuid.uuid4().hex
    session = _automation_session(db_uri, task_id, run_id)
    for run, start in ((run_id, 1000), (next_run_id, 2000)):
        _seed_run(db_uri, task_id, run, scheduled_at=start, conversation_id=session)
    worked = _report_pr(db_uri, session, 1)
    _publish_status(session, "idle")
    _stub_late_runner_bind(monkeypatch)
    await _post_human_message(client, session, "Open another PR")
    # The journal still attributes the session to the run.
    assert conversations.get_conversation(session).labels[SCHEDULED_TASK_RUN_LABEL_KEY] == run_id
    _report_pr(db_uri, session, 2)
    conversations.set_labels(session, {SCHEDULED_TASK_RUN_LABEL_KEY: next_run_id})
    later = _report_pr(db_uri, session, 3)
    # The terminal echoes the next run's prompt, and a transcript replay re-posts it.
    pending_inputs.record(session, [{"type": "input_text", "text": "Run the nightly check"}])
    await _mirror_terminal_input(client, session, "Run the nightly check", "echo:0:message")
    await _mirror_terminal_input(client, session, "Run the nightly check", "echo:0:message")
    echoed = _report_pr(db_uri, session, 4)
    # A person types in the terminal.
    await _mirror_terminal_input(client, session, "Also bump the lockfile", "typed:0:message")
    _report_pr(db_uri, session, 5)

    assert await _run_prs(client, task_id) == {
        next_run_id: {later, echoed},
        run_id: {worked},
    }


@pytest.mark.parametrize(
    ("run_status", "stale", "ends"),
    [("running", False, False), ("succeeded", False, True), ("running", True, True)],
    ids=["dispatching", "finished", "stale-stamp"],
)
async def test_a_persons_message_waits_only_for_a_prompt_still_being_dispatched(
    workflows_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    run_status: str,
    stale: bool,
    ends: bool,
) -> None:
    """A pending stamp a failed settlement left behind doesn't keep the run's turn open."""
    from omnigent.server.routes._sessions.helpers import _publish_status
    from omnigent.server.scheduled import run_reconciler
    from omnigent.stores.conversation_store import (
        SCHEDULED_TASK_PENDING_RUN_LABEL_PREFIX,
        SCHEDULED_TASK_RUN_LABEL_KEY,
    )
    from tests.server.integration.test_sessions_harness_override import _stub_late_runner_bind

    client = workflows_client
    task_id = await _create_task(client)
    run_id = uuid.uuid4().hex
    session = _automation_session(db_uri, task_id, run_id, serving=False)
    _seed_run(db_uri, task_id, run_id, status=run_status, conversation_id=session)
    # A dispatch stamps the run before delivering its prompt.
    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.update_scheduled_run_label(session, run_id, action="begin")
    labels = conversations.get_conversation(session).labels
    assert labels[SCHEDULED_TASK_RUN_LABEL_KEY] == run_id
    assert SCHEDULED_TASK_PENDING_RUN_LABEL_PREFIX + run_id in labels
    if stale:
        monkeypatch.setattr(run_reconciler, "STALE_RUN_MAX_AGE_SECONDS", -1)
    _publish_status(session, "idle")
    _stub_late_runner_bind(monkeypatch)
    await _post_human_message(client, session, "Look at this instead")
    after = _report_pr(db_uri, session, 1)
    assert await _run_prs(client, task_id) == ({} if ends else {run_id: {after}})


async def test_a_shared_reminder_is_not_shown_to_recipients(
    workflows_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = workflows_client
    task_id = await _create_task(client)
    assert (await _share(client, task_id, "bob@example.com")).status_code == 200
    get = SqlAlchemyScheduledTaskStore.get
    get_many = SqlAlchemyScheduledTaskStore.get_many

    def as_reminder(task: Any) -> Any:
        if task is None or task.id != task_id:
            return task
        return dataclasses.replace(task, kind="reminder")

    monkeypatch.setattr(
        SqlAlchemyScheduledTaskStore,
        "get",
        lambda self, *args, **kwargs: as_reminder(get(self, *args, **kwargs)),
    )
    monkeypatch.setattr(
        SqlAlchemyScheduledTaskStore,
        "get_many",
        lambda self, ids: {key: as_reminder(task) for key, task in get_many(self, ids).items()},
    )

    # Sharing a reminder still saves the grant, which gives no read access.
    shared = await _share(client, task_id, "carol@example.com")

    assert shared.status_code == 200, shared.text
    assert _task_grantees(db_uri, task_id) == ["bob@example.com", "carol@example.com"]
    for headers in (_BOB, _CAROL):
        for url in _read_urls(task_id):
            assert (await client.get(url, headers=headers)).status_code == 404, url
        listed = await client.get("/v1/scheduled-tasks/shared", headers=headers)
        assert listed.status_code == 200, listed.text
        assert listed.json()["scheduled_tasks"] == []


async def test_a_deleted_automation_stays_hidden_from_a_grant_that_outlived_it(
    workflows_client: httpx.AsyncClient, db_uri: str
) -> None:
    client = workflows_client
    task_id = await _create_task(client)
    assert (await _share(client, task_id, "bob@example.com")).status_code == 200
    # Tombstoned with its grants still in place, as when deleting them failed.
    SqlAlchemyScheduledTaskStore(db_uri).update(task_id, state="deleted")

    assert _task_grantees(db_uri, task_id) == ["bob@example.com"]
    for url in _read_urls(task_id):
        assert (await client.get(url, headers=_BOB)).status_code == 404, url


@_SHARING
async def test_recipients_cannot_change_an_automation(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    task_id = await _create_task(auth_client)
    assert (await _share(auth_client, task_id, "bob@example.com")).status_code == 200
    url = f"/v1/scheduled-tasks/{task_id}"
    before = (await auth_client.get(url, headers=_headers())).json()
    missing = await auth_client.get(f"/v1/scheduled-tasks/{uuid.uuid4().hex}", headers=_BOB)
    for method, path, body in (
        ("PATCH", url, {"name": "renamed"}),
        ("PATCH", url, {"state": "paused"}),
        ("POST", f"{url}/run", None),
        ("DELETE", url, None),
        ("GET", _permissions_url(task_id), None),
        ("PUT", _permissions_url(task_id), {"user_id": "carol@example.com", "level": 1}),
        ("DELETE", _permissions_url(task_id, "bob@example.com"), None),
    ):
        refused = await auth_client.request(method, path, json=body, headers=_BOB)
        assert (refused.status_code, refused.json()) == (404, missing.json()), (method, path)
    assert (await auth_client.get(url, headers=_headers())).json() == before
    assert _task_grantees(db_uri, task_id) == ["bob@example.com"]


@_SHARING
@pytest.mark.parametrize("header", [ORCHESTRATION_SOURCE_HEADER, RUNNER_TUNNEL_TOKEN_HEADER])
async def test_agents_get_no_access_through_a_recipient(
    auth_client: httpx.AsyncClient, header: str
) -> None:
    task_id = await _create_task(auth_client)
    assert (await _share(auth_client, task_id, "bob@example.com")).status_code == 200
    agent = {**_BOB, header: "agent-value"}
    statuses = [
        (await auth_client.get(url, headers=agent)).status_code for url in _read_urls(task_id)
    ]
    # Run steps need workflows, which this server leaves off.
    assert statuses == [404] * 5
    assert (await auth_client.get(_read_urls(task_id)[0], headers=_BOB)).status_code == 200
    listed = await auth_client.get("/v1/scheduled-tasks/shared", headers=agent)
    assert listed.status_code == 403, listed.text
    # The owner's agent still reads the owner's automation.
    owner_agent = {**_headers(), header: "agent-value"}
    assert (await auth_client.get(_read_urls(task_id)[0], headers=owner_agent)).status_code == 200


@pytest.mark.parametrize(
    ("auth_app", "store_supports"), [(False, True), (True, False)], indirect=["auth_app"]
)
async def test_recipients_need_a_server_that_shares_automations(
    auth_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    store_supports: bool,
) -> None:
    from omnigent.server.auth import LEVEL_READ
    from omnigent.stores.permission_store import PermissionStore

    task_id = await _create_task(auth_client)
    # Granted while the server could share automations.
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("bob@example.com")
    permissions.grant_for_scheduled_task("bob@example.com", task_id, LEVEL_READ)
    if not store_supports:
        monkeypatch.setattr(
            SqlAlchemyPermissionStore,
            "supports_scheduled_task_grants",
            PermissionStore.supports_scheduled_task_grants,
        )
    assert (await auth_client.get(_read_urls(task_id)[0], headers=_BOB)).status_code == 404
    assert (await auth_client.get(_read_urls(task_id)[1], headers=_BOB)).status_code == 404
    listed = await auth_client.get("/v1/scheduled-tasks/shared", headers=_BOB)
    assert listed.json() == {"scheduled_tasks": [], "next_cursor": None}
    assert (await auth_client.get(_read_urls(task_id)[0], headers=_headers())).status_code == 200


@_SHARING
async def test_the_shared_list_pages_automations_shared_with_the_caller(
    auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server.auth import LEVEL_READ

    _make_user(db_uri, "bob@example.com")
    direct = [await _create_task(auth_client, name=f"direct {i}") for i in range(3)]
    both = await _create_task(auth_client, name="both")
    via_team = await _create_task(auth_client, name="team")
    deleted = await _create_task(auth_client, name="deleted")
    for task_id in [*direct, both, deleted]:
        assert (await _share(auth_client, task_id, "bob@example.com")).status_code == 200
    for task_id in (both, via_team):
        assert (await _share(auth_client, task_id, "team")).status_code == 200
    # Bob's own automation, shared with his group, is his, not shared with him.
    own = await auth_client.post(
        "/v1/scheduled-tasks", json=_create_body(host_id=None, workspace=None), headers=_BOB
    )
    assert own.status_code == 200, own.text
    SqlAlchemyPermissionStore(db_uri).grant_for_scheduled_task(
        "team", own.json()["id"], LEVEL_READ
    )
    assert (
        await auth_client.delete(f"/v1/scheduled-tasks/{deleted}", headers=_headers())
    ).status_code == 200
    # A deleted automation whose grant cleanup hasn't run yet.
    leftover = await _create_task(auth_client, name="leftover")
    assert (await _share(auth_client, leftover, "bob@example.com")).status_code == 200
    assert SqlAlchemyScheduledTaskStore(db_uri).update(leftover, state="deleted")
    # A reminder goes into its session, not onto the Automations page.
    reminder = SqlAlchemyScheduledTaskStore(db_uri).create(
        scheduled_task_id=uuid.uuid4().hex,
        name="Reminder: check CI",
        prompt="check CI",
        rrule="FREQ=YEARLY;BYMONTH=11;BYMONTHDAY=14;BYHOUR=15;BYMINUTE=0;BYSECOND=0;COUNT=1",
        user_id="alice@example.com",
        agent_id=builtin_agent_id(CLAUDE_NATIVE_AGENT_NAME),
        timezone="UTC",
        session_mode="continue",
        session_id=_owned_session(db_uri),
        kind="reminder",
    )
    SqlAlchemyPermissionStore(db_uri).grant_for_scheduled_task(
        "bob@example.com", reminder.id, LEVEL_READ
    )
    _in_groups(monkeypatch, {"bob@example.com": ["team"]})

    def _scans_run_history(*_args: object, **_kwargs: object) -> list[object]:
        raise AssertionError("the shared list reads one run per automation")

    # Finding running runs reads each automation's whole history.
    monkeypatch.setattr(
        SqlAlchemyScheduledTaskStore, "list_stale_running_runs_for_tasks", _scans_run_history
    )
    listed: list[dict[str, Any]] = []
    cursor = None
    pages = 0
    while True:
        params: dict[str, object] = {"limit": 2}
        if cursor is not None:
            params["after"] = cursor
        page = await auth_client.get("/v1/scheduled-tasks/shared", params=params, headers=_BOB)
        assert page.status_code == 200, page.text
        assert len(page.json()["scheduled_tasks"]) <= 2
        listed.extend(page.json()["scheduled_tasks"])
        cursor = page.json()["next_cursor"]
        pages += 1
        if cursor is None:
            break
    expected = sorted([*direct, both, via_team])
    assert [task["id"] for task in listed] == expected
    # Eight automations hold grants; the ones left out only shorten their pages.
    assert pages == 4
    assert {(t["viewer_role"], t["owner_user_id"], t["owner_display_name"]) for t in listed} == {
        ("viewer", "alice@example.com", "alice@example.com")
    }
    assert reminder.id not in [task["id"] for task in listed]
    # Nothing is shared with Alice.
    alice = await auth_client.get("/v1/scheduled-tasks/shared", headers=_headers())
    assert alice.json() == {"scheduled_tasks": [], "next_cursor": None}
    for params in ({"after": "not-a-cursor"}, {"limit": 0}, {"limit": 101}):
        refused = await auth_client.get("/v1/scheduled-tasks/shared", params=params, headers=_BOB)
        assert refused.status_code == 422, params


async def test_the_local_user_has_no_automations_shared_with_them(
    runtime_init: None, db_uri: str, tmp_path: Path, mock_llm: ControllableMockClient
) -> None:
    app = _build_app(db_uri, tmp_path, persistent=True, local_single_user=True)
    async with _serve(app, mock_llm, tmp_path) as client:
        listed = await client.get("/v1/scheduled-tasks/shared")
    assert listed.status_code == 200, listed.text
    assert listed.json() == {"scheduled_tasks": [], "next_cursor": None}


_SLACK_TRIGGER = {
    "prompt": "This automation watches Slack and starts one Omnigent session per message.",
    "session_mode": "continue",
}


@_SHARING
async def test_a_trigger_reads_its_rrule_as_null(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    _make_user(db_uri)
    _make_user(db_uri, "bob@example.com")
    created = await auth_client.post(
        "/v1/scheduled-tasks", json=_create_body(**_SLACK_TRIGGER), headers=_headers()
    )
    assert created.status_code == 200, created.text
    assert created.json()["rrule"] is None
    trigger_id = created.json()["id"]
    scheduled_id = await _create_task(auth_client)
    for task_id in (trigger_id, scheduled_id):
        assert (await _share(auth_client, task_id, "bob@example.com")).status_code == 200

    expected = {trigger_id: None, scheduled_id: _VALID_RRULE}
    listed = await auth_client.get("/v1/scheduled-tasks", headers=_headers())
    assert {t["id"]: t["rrule"] for t in listed.json()["scheduled_tasks"]} == expected
    shared = await auth_client.get("/v1/scheduled-tasks/shared", headers=_BOB)
    assert {t["id"]: t["rrule"] for t in shared.json()["scheduled_tasks"]} == expected
    url = f"/v1/scheduled-tasks/{trigger_id}"
    assert (await auth_client.get(url, headers=_headers())).json()["rrule"] is None
    renamed = await auth_client.patch(url, json={"name": "renamed"}, headers=_headers())
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["rrule"] is None
    cloned = await auth_client.post(f"{url}/clone", headers=_headers())
    assert cloned.status_code == 200, cloned.text
    assert cloned.json()["rrule"] is None
    # The saved rule and timezone are kept, and a clone copies them.
    store = SqlAlchemyScheduledTaskStore(db_uri)
    for task_id in (trigger_id, cloned.json()["id"]):
        saved = store.get(task_id)
        assert (saved.rrule, saved.timezone) == (_VALID_RRULE, "America/Los_Angeles")


async def test_the_legacy_scheduler_returns_a_triggers_saved_rule(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    # Its timers poll a trigger on the saved rule.
    _make_user(db_uri)
    created = await auth_client.post(
        "/v1/scheduled-tasks", json=_create_body(**_SLACK_TRIGGER), headers=_headers()
    )
    assert created.status_code == 200, created.text
    assert created.json()["rrule"] == _VALID_RRULE


@_SHARING
async def test_a_shared_run_session_lists_with_its_run_labels(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    from omnigent.server.auth import LEVEL_READ
    from omnigent.stores.conversation_store import (
        SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY,
        SCHEDULED_TASK_LAUNCH_LABEL_KEY,
        SCHEDULED_TASK_ORIGIN_LABEL_KEY,
    )

    # The sidebar files a recipient's shared runs by these server-owned labels.
    labels = {
        SCHEDULED_TASK_ORIGIN_LABEL_KEY: "a" * 32,
        SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY: "b" * 32,
        SCHEDULED_TASK_LAUNCH_LABEL_KEY: "a" * 32,
    }
    session_id = _owned_session(db_uri, labels=labels)
    _make_user(db_uri, "bob@example.com")
    SqlAlchemyPermissionStore(db_uri).grant("bob@example.com", session_id, LEVEL_READ)
    listed = await auth_client.get("/v1/sessions", params={"visibility": "shared"}, headers=_BOB)
    assert listed.status_code == 200, listed.text
    [item] = [row for row in listed.json()["data"] if row["id"] == session_id]
    assert item["owner"] == "alice@example.com"
    assert {key: item["labels"].get(key) for key in labels} == labels


# Cloning needs the database scheduler, which keeps the original's schedule anchor.
_ON_DATABASE_SCHEDULER = pytest.mark.parametrize("auth_app", [True], indirect=True)


@pytest.mark.parametrize("auth_app", ["retries_and_overlap"], indirect=True)
@pytest.mark.parametrize("state", ["active", "paused"])
async def test_clone_copies_an_automations_settings_under_a_new_id(
    auth_client: httpx.AsyncClient, db_uri: str, state: str
) -> None:
    project_id = await _make_project(auth_client, "triage")
    created = await auth_client.post(
        "/v1/scheduled-tasks",
        json=_create_body(
            max_cost_usd=2.5,
            max_retries=2,
            overlap_mode="skip",
            permission_mode="acceptEdits",
            model_override="databricks-claude-sonnet-4-6",
            reasoning_effort="high",
            base_branch="HEAD",
            notifications=False,
            project_id=project_id,
        ),
        headers=_headers(),
    )
    assert created.status_code == 200, created.text
    original = created.json()
    _seed_run(db_uri, original["id"], uuid.uuid4().hex, conversation_id=uuid.uuid4().hex)
    if state == "paused":
        paused = await auth_client.patch(
            f"/v1/scheduled-tasks/{original['id']}", json={"state": "paused"}, headers=_headers()
        )
        assert paused.status_code == 200, paused.text

    resp = await auth_client.post(
        f"/v1/scheduled-tasks/{original['id']}/clone", headers=_headers()
    )

    assert resp.status_code == 200, resp.text
    clone = resp.json()
    assert clone["id"] != original["id"]
    assert clone["name"] == "nightly triage (copy)"
    copied = (
        "prompt",
        "rrule",
        "agent_id",
        "timezone",
        "workspace",
        "host_id",
        "max_cost_usd",
        "max_retries",
        "overlap_mode",
        "permission_mode",
        "model_override",
        "reasoning_effort",
        "base_branch",
        "notifications",
        "project_id",
        "mcp_services",
        "session_mode",
        "execution_target",
    )
    assert {key: clone[key] for key in copied} == {key: original[key] for key in copied}
    # Non-default values, so a field the copy drops shows up as a difference.
    seeded = {
        "max_cost_usd": 2.5,
        "max_retries": 2,
        "overlap_mode": "skip",
        "permission_mode": "acceptEdits",
        "model_override": "databricks-claude-sonnet-4-6",
        "reasoning_effort": "high",
        "base_branch": "HEAD",
        "notifications": False,
        "project_id": project_id,
    }
    assert {key: clone[key] for key in seeded} == seeded
    # A paused original can't start running through its clone.
    assert clone["state"] == state
    assert clone["last_run_at"] is None
    runs = await auth_client.get(f"/v1/scheduled-tasks/{clone['id']}/runs", headers=_headers())
    assert runs.json()["runs"] == []
    listed = (await auth_client.get("/v1/scheduled-tasks", headers=_headers())).json()
    assert {task["id"] for task in listed["scheduled_tasks"]} == {original["id"], clone["id"]}


@_ON_DATABASE_SCHEDULER
async def test_clone_leaves_a_continued_session_with_the_original(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    session_id = _owned_session(db_uri)
    original = (
        await auth_client.post(
            "/v1/scheduled-tasks",
            json=_create_body(session_mode="continue", session_id=session_id),
            headers=_headers(),
        )
    ).json()

    resp = await auth_client.post(
        f"/v1/scheduled-tasks/{original['id']}/clone", headers=_headers()
    )

    assert resp.status_code == 200, resp.text
    # Its first run starts the session later runs continue.
    assert (resp.json()["session_mode"], resp.json()["session_id"]) == ("continue", None)


@_ON_DATABASE_SCHEDULER
async def test_clone_of_an_automation_from_a_session_gets_its_own_copy(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    from omnigent.stores.conversation_store import SCHEDULED_TASK_SOURCE_LABEL_KEY

    original = (
        await auth_client.post(
            "/v1/scheduled-tasks",
            json=_create_body(source_session_id=_session_with_history(db_uri), prompt=""),
            headers=_headers(),
        )
    ).json()

    resp = await auth_client.post(
        f"/v1/scheduled-tasks/{original['id']}/clone", headers=_headers()
    )

    assert resp.status_code == 200, resp.text
    clone = resp.json()
    assert clone["source_session_id"] not in (None, original["source_session_id"])
    clone_copy = SqlAlchemyConversationStore(db_uri).get_conversation(clone["source_session_id"])
    assert clone_copy is not None
    assert clone_copy.labels[SCHEDULED_TASK_SOURCE_LABEL_KEY] == clone["id"]
    assert _item_texts(db_uri, clone["source_session_id"]) == [
        "summarize the alerts",
        "three alerts",
    ]
    # Another automation's copy is still refused as a source.
    reused = await auth_client.post(
        "/v1/scheduled-tasks",
        json=_create_body(source_session_id=original["source_session_id"]),
        headers=_headers(),
    )
    assert reused.status_code == 400, reused.text
    # Deleting the original leaves the clone's runs a session to start from.
    deleted = await auth_client.delete(f"/v1/scheduled-tasks/{original['id']}", headers=_headers())
    assert deleted.status_code in (200, 204), deleted.text
    assert (
        SqlAlchemyConversationStore(db_uri).get_conversation(clone["source_session_id"])
        is not None
    )


@_ON_DATABASE_SCHEDULER
@pytest.mark.parametrize("shared", [False, True], ids=["stranger", "recipient"])
async def test_only_the_owner_can_clone_an_automation(
    auth_client: httpx.AsyncClient, db_uri: str, shared: bool
) -> None:
    original = (
        await auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    ).json()
    _make_user(db_uri, "bob@example.com")
    if shared:
        granted = await _share(auth_client, original["id"], "bob@example.com")
        assert granted.status_code == 200, granted.text

    resp = await auth_client.post(
        f"/v1/scheduled-tasks/{original['id']}/clone", headers=_headers("bob@example.com")
    )

    assert resp.status_code == 404, resp.text
    listed = (await auth_client.get("/v1/scheduled-tasks", headers=_headers())).json()
    assert [task["id"] for task in listed["scheduled_tasks"]] == [original["id"]]


# A database scheduler from before retries starts a waiting retry even once the next
# occurrence is due, so saving them waits for the release feature, as one-time
# automations do.
@pytest.mark.parametrize(
    ("auth_app", "enabled"),
    [(False, False), (True, False), ("retries_without_dispatch", False), ("retries", True)],
    indirect=["auth_app"],
    ids=["legacy_timer", "no_release_feature", "release_feature_without_dispatch", "enabled"],
)
async def test_retries_need_the_database_scheduler_and_the_release_feature(
    auth_client: httpx.AsyncClient, enabled: bool
) -> None:
    info = (await auth_client.get("/v1/info", headers=_headers())).json()
    assert info["scheduled_task_retries"] is enabled

    defaults = (
        await auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    ).json()
    # A create that leaves retries out gets some only where the server has them.
    assert defaults["max_retries"] == (2 if enabled else 0)
    created = await auth_client.post(
        "/v1/scheduled-tasks", json=_create_body(max_retries=3), headers=_headers()
    )
    patched = await auth_client.patch(
        f"/v1/scheduled-tasks/{defaults['id']}", json={"max_retries": 1}, headers=_headers()
    )

    if not enabled:
        assert created.status_code == 400, created.text
        assert patched.status_code == 400, patched.text
        assert "max_retries needs automation retries" in created.text
        # Turning retries off is never refused.
        cleared = await auth_client.patch(
            f"/v1/scheduled-tasks/{defaults['id']}", json={"max_retries": 0}, headers=_headers()
        )
        assert cleared.status_code == 200, cleared.text
        return
    assert created.status_code == 200, created.text
    assert created.json()["max_retries"] == 3
    assert patched.status_code == 200, patched.text
    assert patched.json()["max_retries"] == 1
    # An explicit 0 is saved as it is, not replaced by the default.
    off = await auth_client.post(
        "/v1/scheduled-tasks", json=_create_body(max_retries=0), headers=_headers()
    )
    assert off.json()["max_retries"] == 0


_ASK_POLICY = {"name": "ask", "handler": "omnigent.policies.builtins.safety.ask_on_os_tools"}
_BLOCK_POLICY = {
    "name": "no_deploy",
    "handler": "omnigent.policies.builtins.safety.block_skills",
    "factory_params": {"blocked": ["deploy"]},
}


# An older scheduler on the same database starts a run's session without the task's
# policies, so saving them waits for the release feature.
@pytest.mark.parametrize(
    ("auth_app", "enabled"),
    [(True, False), ("policy_store_without_feature", False), ("policies", True)],
    indirect=["auth_app"],
    ids=["no_policy_store", "store_without_release_feature", "enabled"],
)
async def test_policies_need_the_release_feature(
    auth_client: httpx.AsyncClient, enabled: bool
) -> None:
    info = (await auth_client.get("/v1/info", headers=_headers())).json()
    assert info["scheduled_task_policies"] is enabled

    plain = (
        await auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    ).json()
    assert plain["policies"] == []
    created = await auth_client.post(
        "/v1/scheduled-tasks",
        json=_create_body(policies=[_ASK_POLICY, _BLOCK_POLICY]),
        headers=_headers(),
    )
    patched = await auth_client.patch(
        f"/v1/scheduled-tasks/{plain['id']}",
        json={"policies": [_BLOCK_POLICY]},
        headers=_headers(),
    )

    if not enabled:
        assert created.status_code == 400, created.text
        assert patched.status_code == 400, patched.text
        assert "policies needs automation policies" in created.text
        # Clearing policies is never refused.
        cleared = await auth_client.patch(
            f"/v1/scheduled-tasks/{plain['id']}", json={"policies": []}, headers=_headers()
        )
        assert cleared.status_code == 200, cleared.text
        return
    assert created.status_code == 200, created.text
    assert created.json()["policies"] == [_ASK_POLICY, _BLOCK_POLICY]
    assert patched.status_code == 200, patched.text
    assert patched.json()["policies"] == [_BLOCK_POLICY]
    # An update that names no policies keeps them, and [] clears them.
    renamed = await auth_client.patch(
        f"/v1/scheduled-tasks/{plain['id']}", json={"name": "renamed"}, headers=_headers()
    )
    assert renamed.json()["policies"] == [_BLOCK_POLICY]
    cleared = await auth_client.patch(
        f"/v1/scheduled-tasks/{plain['id']}", json={"policies": []}, headers=_headers()
    )
    assert cleared.json()["policies"] == []
    copy = await auth_client.post(
        f"/v1/scheduled-tasks/{created.json()['id']}/clone", headers=_headers()
    )
    assert copy.status_code == 200, copy.text
    assert copy.json()["policies"] == [_ASK_POLICY, _BLOCK_POLICY]


@pytest.mark.parametrize("auth_app", ["policies"], indirect=True)
@pytest.mark.parametrize(
    ("policies", "status", "message"),
    [
        ([{"name": "x", "handler": "os.system"}], 400, "is not registered"),
        ([_ASK_POLICY, _ASK_POLICY], 400, "Two policies are named 'ask'"),
        (
            [{**_ASK_POLICY, "name": "__scheduled_task_cost_budget"}],
            400,
            "reserved for the automation's cost budget",
        ),
        ([{**_BLOCK_POLICY, "factory_params": {"blocked": "deploy"}}], 400, "blocked"),
        ([{**_ASK_POLICY, "type": "url"}], 422, "type"),
        ([{**_ASK_POLICY, "name": f"ask{i}"} for i in range(17)], 422, "policies"),
    ],
    ids=[
        "unregistered",
        "duplicate",
        "reserved",
        "bad_params",
        "extra",
        "many",
    ],
)
async def test_policies_are_checked_like_a_sessions(
    auth_client: httpx.AsyncClient, policies: list[dict[str, Any]], status: int, message: str
) -> None:
    resp = await auth_client.post(
        "/v1/scheduled-tasks", json=_create_body(policies=policies), headers=_headers()
    )

    assert resp.status_code == status, resp.text
    assert message in resp.text
    listed = (await auth_client.get("/v1/scheduled-tasks", headers=_headers())).json()
    assert listed["scheduled_tasks"] == []


@pytest.mark.parametrize("auth_app", ["policies"], indirect=True)
async def test_a_cancelled_update_finishes_its_session_policies_before_the_next_update(
    auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    created = (
        await auth_client.post(
            "/v1/scheduled-tasks", json=_create_body(policies=[]), headers=_headers()
        )
    ).json()
    session_id = SqlAlchemyConversationStore(db_uri).create_conversation().id
    SqlAlchemyPermissionStore(db_uri).grant("alice@example.com", session_id, LEVEL_OWNER)
    SqlAlchemyScheduledTaskStore(db_uri).update(
        created["id"], session_mode="continue", session_id=session_id
    )
    # The first update's write to the session pauses in its thread.
    started, release = threading.Event(), threading.Event()
    sync_managed = SqlAlchemyPolicyStore.sync_managed

    def paused_once(store, *args, **kwargs):
        if not started.is_set():
            started.set()
            assert release.wait(timeout=30)
        return sync_managed(store, *args, **kwargs)

    monkeypatch.setattr(SqlAlchemyPolicyStore, "sync_managed", paused_once)

    def update(policies: list[dict[str, object]]) -> asyncio.Task[httpx.Response]:
        return asyncio.create_task(
            auth_client.patch(
                f"/v1/scheduled-tasks/{created['id']}",
                json={"policies": policies},
                headers=_headers(),
            )
        )

    first = update([_ASK_POLICY])
    assert await asyncio.to_thread(started.wait, 30)
    first.cancel()
    second = update([_BLOCK_POLICY])
    # The cancelled update still holds its place: the next one waits for its write.
    done, _pending = await asyncio.wait({second}, timeout=0.5)
    assert not done
    release.set()

    assert (await second).status_code == 200
    with pytest.raises(asyncio.CancelledError):
        await first
    # The session ends with the policies of the update that was saved last.
    session_policies = SqlAlchemyPolicyStore(db_uri).list_for_session(session_id)
    assert [policy.name for policy in session_policies] == [_BLOCK_POLICY["name"]]
    saved = SqlAlchemyScheduledTaskStore(db_uri).get(created["id"])
    assert saved is not None
    assert [policy.name for policy in saved.policies] == [_BLOCK_POLICY["name"]]


@pytest.mark.parametrize("auth_app", ["policies"], indirect=True)
@pytest.mark.parametrize("handed_over", [False, True], ids=["sole_owner", "handed_over"])
async def test_an_update_takes_dropped_policies_off_the_session_the_task_continues(
    auth_client: httpx.AsyncClient, db_uri: str, handed_over: bool
) -> None:
    created = (
        await auth_client.post(
            "/v1/scheduled-tasks",
            json=_create_body(policies=[_ASK_POLICY, _BLOCK_POLICY]),
            headers=_headers(),
        )
    ).json()
    tasks = SqlAlchemyScheduledTaskStore(db_uri)
    session_id = SqlAlchemyConversationStore(db_uri).create_conversation().id
    # The owner picked a session of their own, as the create route requires.
    SqlAlchemyPermissionStore(db_uri).grant("alice@example.com", session_id, LEVEL_OWNER)
    task = tasks.update(created["id"], session_mode="continue", session_id=session_id)
    assert task is not None
    policies = SqlAlchemyPolicyStore(db_uri)
    # What a run leaves on the session, plus a policy its owner added there.
    await sync_task_policies(policies, task.id, task.policies, session_id)
    policies.create(
        policy_id=uuid.uuid4().hex,
        session_id=session_id,
        name="mine",
        type="python",
        handler=_ASK_POLICY["handler"],
    )

    patched = await auth_client.patch(
        f"/v1/scheduled-tasks/{created['id']}",
        json={"policies": [_BLOCK_POLICY]},
        headers=_headers(),
    )

    assert patched.status_code == 200, patched.text
    assert {policy.name for policy in policies.list_for_session(session_id)} == {
        "no_deploy",
        "mine",
    }
    conversations = SqlAlchemyConversationStore(db_uri)
    assert (
        conversations.get_conversation(session_id).labels[SCHEDULED_TASK_POLICIES_LABEL_KEY]
        == created["id"]
    )

    other_id = uuid.uuid4().hex
    other_policy = ScheduledTaskPolicy("other_guard", _ASK_POLICY["handler"])
    if handed_over:
        # Another automation now continues the session with its own policies, which
        # its run sets after taking the label over.
        tasks.create(
            scheduled_task_id=other_id,
            name="other",
            prompt="p",
            rrule="FREQ=DAILY",
            user_id="alice@example.com",
            agent_id=task.agent_id,
            timezone="UTC",
            session_mode="continue",
            session_id=session_id,
            policies=(other_policy,),
        )
        conversations.set_labels(session_id, {SCHEDULED_TASK_POLICIES_LABEL_KEY: other_id})
        await sync_task_policies(policies, other_id, (other_policy,), session_id)

    # A session the automation stops continuing no longer holds its policies.
    repointed = await auth_client.patch(
        f"/v1/scheduled-tasks/{created['id']}", json={"session_id": None}, headers=_headers()
    )

    assert repointed.status_code == 200, repointed.text
    session = conversations.get_conversation(session_id)
    kept = {policy.name for policy in policies.list_for_session(session_id)}
    tree = resolve_launch_tree(
        session, conversation_store=conversations, scheduled_task_store=tasks
    )
    if not handed_over:
        assert kept == {"mine"}
        assert session.labels[SCHEDULED_TASK_POLICIES_LABEL_KEY] == SCHEDULED_TASK_POLICIES_CLEARED
        assert tree is None
        return
    # The other automation keeps the label, its policies, and what launches are given.
    assert kept == {"mine", "other_guard"}
    assert session.labels[SCHEDULED_TASK_POLICIES_LABEL_KEY] == other_id
    assert tree is not None
    assert launch_policies(tree, policies) == (other_policy,)


@pytest.mark.parametrize("auth_app", [True, "policy_store_without_feature"], indirect=True)
async def test_saved_policies_stay_and_are_not_copied_while_the_feature_is_off(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    created = (
        await auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    ).json()
    # Saved while the feature was on.
    SqlAlchemyScheduledTaskStore(db_uri).update(
        created["id"],
        policies=(ScheduledTaskPolicy(_ASK_POLICY["name"], _ASK_POLICY["handler"]),),
    )

    fetched = await auth_client.get(f"/v1/scheduled-tasks/{created['id']}", headers=_headers())
    renamed = await auth_client.patch(
        f"/v1/scheduled-tasks/{created['id']}", json={"name": "renamed"}, headers=_headers()
    )
    copy = await auth_client.post(f"/v1/scheduled-tasks/{created['id']}/clone", headers=_headers())

    assert fetched.json()["policies"] == [_ASK_POLICY]
    assert renamed.json()["policies"] == [_ASK_POLICY]
    # A copy without the guardrails would run unguarded, so it is refused instead.
    assert copy.status_code == 400, copy.text
    assert "policies needs automation policies" in copy.text


@_ON_DATABASE_SCHEDULER
async def test_clone_copies_no_setting_whose_release_feature_is_off(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    created = (
        await auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    ).json()
    # Saved while the features were on.
    SqlAlchemyScheduledTaskStore(db_uri).update(created["id"], max_retries=2, overlap_mode="skip")

    resp = await auth_client.post(f"/v1/scheduled-tasks/{created['id']}/clone", headers=_headers())

    assert resp.status_code == 200, resp.text
    assert (resp.json()["max_retries"], resp.json()["overlap_mode"]) == (0, "allow")


@pytest.mark.parametrize("auth_app", ["retries"], indirect=True)
async def test_run_history_numbers_the_retries_of_an_occurrence(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    # Keep the retry waiting while its history and cancellation are checked.
    await auth_app.state.scheduled_task_scheduler.stop()
    created = (
        await auth_client.post(
            "/v1/scheduled-tasks",
            json=_create_body(max_retries=2),
            headers=_headers(),
        )
    ).json()
    store = SqlAlchemyScheduledTaskStore(db_uri)
    store.configure_dispatch(True)
    task = store.get(created["id"])
    first = store.claim_scheduled_run(
        task,
        now=task.next_run_at,
        next_run_at=task.next_run_at + 86400,
        host_id=task.host_id,
        lease_seconds=120,
    )
    store.transition_starting_run(
        first,
        now=lambda: task.next_run_at + 1,
        status="failed",
        error_code="host_offline",
        retryable=True,
    )

    resp = await auth_client.get(f"/v1/scheduled-tasks/{created['id']}/runs", headers=_headers())

    assert resp.status_code == 200, resp.text
    assert [(run["status"], run["retry_attempt"]) for run in resp.json()["runs"]] == [
        ("scheduled", 1),
        ("failed", 0),
    ]

    # Turning retries off drops the waiting one at once, as a rollback needs.
    await auth_client.patch(
        f"/v1/scheduled-tasks/{created['id']}", json={"max_retries": 0}, headers=_headers()
    )
    resp = await auth_client.get(f"/v1/scheduled-tasks/{created['id']}/runs", headers=_headers())
    assert [(run["status"], run["error_code"]) for run in resp.json()["runs"]] == [
        ("skipped", "retry_cancelled"),
        ("failed", "host_offline"),
    ]


# A database scheduler from before overlap modes starts every occurrence, and one
# from before queuing starts a queued run at once, so saving each waits for its
# release feature too.
@pytest.mark.parametrize(
    ("auth_app", "offered"),
    [
        (False, ["allow"]),
        (True, ["allow"]),
        ("overlap_without_dispatch", ["allow"]),
        ("overlap", ["allow", "skip"]),
        ("queue_without_overlap", ["allow"]),
        ("queue", ["allow", "skip", "queue"]),
    ],
    indirect=["auth_app"],
    ids=[
        "legacy_timer",
        "no_release_feature",
        "release_feature_without_dispatch",
        "overlap_modes",
        "queuing_without_overlap_modes",
        "queuing",
    ],
)
@pytest.mark.parametrize("mode", ["skip", "queue"])
async def test_an_overlap_mode_needs_the_database_scheduler_and_its_release_feature(
    auth_client: httpx.AsyncClient, offered: list[str], mode: str
) -> None:
    info = (await auth_client.get("/v1/info", headers=_headers())).json()
    assert info["scheduled_task_overlap_modes"] == offered

    defaults = (
        await auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    ).json()
    assert defaults["overlap_mode"] == "allow"
    created = await auth_client.post(
        "/v1/scheduled-tasks", json=_create_body(overlap_mode=mode), headers=_headers()
    )
    patched = await auth_client.patch(
        f"/v1/scheduled-tasks/{defaults['id']}",
        json={"overlap_mode": mode},
        headers=_headers(),
    )
    unknown = await auth_client.post(
        "/v1/scheduled-tasks", json=_create_body(overlap_mode="cancel"), headers=_headers()
    )

    assert unknown.status_code == 422, unknown.text
    if mode not in offered:
        assert created.status_code == 400, created.text
        assert patched.status_code == 400, patched.text
        missing = "overlap modes" if "skip" not in offered else "overlap queuing"
        assert f"needs automation {missing}" in created.text
        # The default is never refused.
        default = await auth_client.patch(
            f"/v1/scheduled-tasks/{defaults['id']}",
            json={"overlap_mode": "allow"},
            headers=_headers(),
        )
        assert default.status_code == 200, default.text
        return
    assert created.status_code == 200, created.text
    assert created.json()["overlap_mode"] == mode
    assert patched.status_code == 200, patched.text
    assert patched.json()["overlap_mode"] == mode


@pytest.mark.parametrize("auth_app", ["overlap"], indirect=True)
async def test_clone_copies_no_queuing_while_its_release_feature_is_off(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    created = (
        await auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    ).json()
    # Saved while queuing was on.
    SqlAlchemyScheduledTaskStore(db_uri).update(created["id"], overlap_mode="queue")

    resp = await auth_client.post(f"/v1/scheduled-tasks/{created['id']}/clone", headers=_headers())

    assert resp.status_code == 200, resp.text
    assert resp.json()["overlap_mode"] == "allow"


@pytest.mark.parametrize("auth_app", [False, True], indirect=True, ids=["legacy", "database"])
async def test_clone_is_served_on_the_database_scheduler_only(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    database = auth_app.state.scheduled_task_dispatch_enabled
    info = (await auth_client.get("/v1/info", headers=_headers())).json()
    assert info["scheduled_task_clone"] is database
    original = (
        await auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    ).json()

    resp = await auth_client.post(
        f"/v1/scheduled-tasks/{original['id']}/clone", headers=_headers()
    )

    # The legacy timer re-anchors an interval schedule at each arm, so it can't keep
    # a clone on the original's days.
    assert resp.status_code == (200 if database else 400), resp.text
    expected = 2 if database else 1
    assert len(SqlAlchemyScheduledTaskStore(db_uri).list()) == expected


@pytest.mark.parametrize("length", [0, 249, 250, 256])
async def test_a_clone_name_keeps_the_suffix_within_the_name_column(length: int) -> None:
    from omnigent.db.db_models import SqlScheduledTask
    from omnigent.server.routes.scheduled_tasks import _clone_name

    name = "n" * length
    clone_name = _clone_name(name)
    assert len(clone_name) == min(length + 7, SqlScheduledTask.__table__.c.name.type.length)
    assert clone_name == name[: len(clone_name) - 7] + " (copy)"


@_ON_DATABASE_SCHEDULER
async def test_a_longest_names_clone_fits_the_name_column(auth_client: httpx.AsyncClient) -> None:
    from omnigent.db.db_models import SqlScheduledTask

    name = "n" * 256
    original = (
        await auth_client.post(
            "/v1/scheduled-tasks", json=_create_body(name=name), headers=_headers()
        )
    ).json()

    resp = await auth_client.post(
        f"/v1/scheduled-tasks/{original['id']}/clone", headers=_headers()
    )

    assert resp.status_code == 200, resp.text
    # SQLite doesn't enforce the column length that other databases do.
    assert len(resp.json()["name"]) == SqlScheduledTask.__table__.c.name.type.length


@_ON_DATABASE_SCHEDULER
async def test_a_clone_runs_on_the_originals_interval_phase(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime

    from omnigent.stores.scheduled_task_store import sqlalchemy_store

    created_at = int(datetime(2026, 11, 18, 12, tzinfo=UTC).timestamp())
    first_run = int(datetime(2026, 11, 20, 9, tzinfo=UTC).timestamp())
    monkeypatch.setattr(sqlalchemy_store, "now_epoch", lambda: created_at)
    original = (
        await auth_client.post(
            "/v1/scheduled-tasks",
            json=_create_body(rrule="FREQ=DAILY;INTERVAL=2;BYHOUR=9;BYMINUTE=0", timezone="UTC"),
            headers=_headers(),
        )
    ).json()
    assert SqlAlchemyScheduledTaskStore(db_uri).get(original["id"]).next_run_at == first_run

    # A day later, a schedule anchored at the clone's own creation would run on the
    # 21st, the days the original skips.
    monkeypatch.setattr(sqlalchemy_store, "now_epoch", lambda: created_at + 86400)
    resp = await auth_client.post(
        f"/v1/scheduled-tasks/{original['id']}/clone", headers=_headers()
    )

    assert resp.status_code == 200, resp.text
    clone = SqlAlchemyScheduledTaskStore(db_uri).get(resp.json()["id"])
    assert clone is not None
    assert clone.next_run_at == first_run


@_ON_DATABASE_SCHEDULER
async def test_a_reminder_cannot_be_cloned(auth_client: httpx.AsyncClient, db_uri: str) -> None:
    rule, _ = _one_time_rule_in(hours=2)
    reminder = SqlAlchemyScheduledTaskStore(db_uri).create(
        scheduled_task_id=uuid.uuid4().hex,
        name="Check CI",
        prompt="Check CI",
        rrule=rule,
        user_id="alice@example.com",
        agent_id=builtin_agent_id(CLAUDE_NATIVE_AGENT_NAME),
        timezone="UTC",
        session_mode="continue",
        session_id=_owned_session(db_uri),
        kind="reminder",
    )

    resp = await auth_client.post(f"/v1/scheduled-tasks/{reminder.id}/clone", headers=_headers())

    assert resp.status_code == 400, resp.text
    assert "Only an automation can be cloned" in resp.text


@_ON_DATABASE_SCHEDULER
async def test_a_clone_of_an_automation_whose_project_is_gone_starts_unfiled(
    auth_client: httpx.AsyncClient,
) -> None:
    project_id = await _make_project(auth_client, "gone")
    original = (
        await auth_client.post(
            "/v1/scheduled-tasks", json=_create_body(project_id=project_id), headers=_headers()
        )
    ).json()
    # Paused, so no run clears the stale project first.
    paused = await auth_client.patch(
        f"/v1/scheduled-tasks/{original['id']}", json={"state": "paused"}, headers=_headers()
    )
    assert paused.status_code == 200, paused.text
    deleted = await auth_client.delete(f"/v1/projects/{project_id}", headers=_headers())
    assert deleted.status_code in (200, 204), deleted.text

    resp = await auth_client.post(
        f"/v1/scheduled-tasks/{original['id']}/clone", headers=_headers()
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["project_id"] is None


@_ON_DATABASE_SCHEDULER
@pytest.mark.parametrize(
    ("host_id", "status"), [("4b653f6031f35d168cc0b37caa1306d1", 200), ("other-host", 400)]
)
async def test_a_clones_routing_host_must_be_the_originals(
    auth_client: httpx.AsyncClient, db_uri: str, host_id: str, status: int
) -> None:
    original = (
        await auth_client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    ).json()

    resp = await auth_client.post(
        f"/v1/scheduled-tasks/{original['id']}/clone",
        json={"host_id": host_id},
        headers=_headers(),
    )

    assert resp.status_code == status, resp.text
    if status == 200:
        assert resp.json()["host_id"] == original["host_id"]
    else:
        assert len(SqlAlchemyScheduledTaskStore(db_uri).list()) == 1


# ── Agent timers ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("auth_app", [True], indirect=True)
@pytest.mark.parametrize(
    ("host_kind", "sharded", "keyed", "saved_host"),
    [
        ("sandbox", True, False, None),
        ("sandbox", True, True, _SANDBOX_HOST),
        ("sandbox", False, False, _SANDBOX_HOST),
        ("connected", True, False, _HOST_ID),
    ],
    ids=[
        "unkeyed_sandbox_on_shards",
        "keyed_sandbox_on_shards",
        "unkeyed_sandbox_unsharded",
        "connected_host_on_shards",
    ],
)
async def test_a_timer_is_saved_under_the_route_that_claims_its_session(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    host_kind: str,
    sharded: bool,
    keyed: bool,
    saved_host: str | None,
) -> None:
    """An unkeyed sandbox on a sharded deployment is claimed by the workspace's default route."""
    from omnigent.server.managed_hosts import REQUESTED_HOST_ID_LABEL_KEY
    from omnigent.server.routes import _host_launch
    from omnigent.stores.host_store import HostStore

    monkeypatch.setattr(_host_launch, "_host_sharded", sharded)
    if host_kind == "sandbox":
        HostStore(db_uri).reserve_sandbox_host(
            host_id=_SANDBOX_HOST, name="sandbox", user_id="alice@example.com", provider="company"
        )
        host_id = _SANDBOX_HOST
    else:
        auth_app.state.host_store.upsert_on_connect(
            host_id=_HOST_ID, name="laptop", user_id="alice@example.com"
        )
        host_id = _HOST_ID
    labels = {REQUESTED_HOST_ID_LABEL_KEY: host_id} if keyed else {}
    session_id = _owned_session(db_uri, host_id=host_id, labels=labels)

    created = await auth_client.post(
        f"/v1/sessions/{session_id}/timers",
        json={"seconds": 120, "repeat": False, "note": "poll workers"},
        headers=_headers(),
    )

    assert created.status_code == 201, created.text
    task = SqlAlchemyScheduledTaskStore(db_uri).get(created.json()["timer_id"])
    assert task is not None
    assert task.host_id == saved_host


@pytest.mark.parametrize("auth_app", [True], indirect=True)
@pytest.mark.parametrize(
    "seconds,repeat,rule,interval",
    [
        (150.5, True, "FREQ=SECONDLY;INTERVAL=151", 151),
        (120, False, "FREQ=SECONDLY;INTERVAL=120;COUNT=1", None),
    ],
    ids=["repeating", "one_shot"],
)
async def test_a_timer_is_one_hidden_task_its_session_can_cancel(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    db_uri: str,
    seconds: float,
    repeat: bool,
    rule: str,
    interval: int | None,
) -> None:
    import math

    session_id = _owned_session(db_uri)
    info = (await auth_client.get("/v1/info", headers=_headers())).json()
    assert info["session_timers"] is True
    assert info["session_loops"] is True
    before = time.time()
    created = await auth_client.post(
        f"/v1/sessions/{session_id}/timers",
        json={"seconds": seconds, "repeat": repeat, "note": "poll workers"},
        headers=_headers(),
    )
    after = time.time()
    assert created.status_code == 201, created.text
    timer = created.json()
    timer_id = timer["timer_id"]
    assert (
        timer["durable"],
        timer["status"],
        timer["interval_seconds"],
        timer["repeat"],
        timer["note"],
    ) == (
        True,
        "scheduled",
        interval,
        repeat,
        "poll workers",
    )
    fire_at = int(datetime.fromisoformat(timer["fire_at"]).timestamp())
    # Rounded up to a whole second, so a firing never comes early.
    assert math.ceil(before + seconds) <= fire_at <= math.ceil(after + seconds)

    task = SqlAlchemyScheduledTaskStore(db_uri).get(timer_id)
    assert task is not None
    assert (task.kind, task.session_mode, task.session_id, task.user_id) == (
        "timer",
        "continue",
        session_id,
        "alice@example.com",
    )
    assert (task.rrule, task.next_run_at, task.host_id) == (rule, fire_at, _HOST_ID)
    assert task.prompt == f"[System: timer {timer_id} fired]\nnote: 'poll workers'"

    async def listed(params: dict[str, str]) -> list[str]:
        resp = await auth_client.get("/v1/scheduled-tasks", params=params, headers=_headers())
        assert resp.status_code == 200, resp.text
        return [listed_task["id"] for listed_task in resp.json()["scheduled_tasks"]]

    assert await listed({}) == []
    assert await listed({"kind": "all"}) == [timer_id]
    got = await auth_client.get(f"/v1/scheduled-tasks/{timer_id}", headers=_headers())
    assert got.json()["kind"] == "timer"
    session_grants = _session_grants(db_uri, session_id)
    # A timer keeps the schedule its agent set and is never shared, which would also
    # share its session; it can only be cancelled.
    for method, url, body in (
        ("PATCH", f"/v1/scheduled-tasks/{timer_id}", {"rrule": "FREQ=DAILY"}),
        ("POST", f"/v1/scheduled-tasks/{timer_id}/run", None),
        ("GET", _permissions_url(timer_id), None),
        ("PUT", _permissions_url(timer_id), {"user_id": "bob@example.com", "level": 1}),
        ("DELETE", _permissions_url(timer_id, "bob@example.com"), None),
    ):
        refused = await auth_client.request(method, url, json=body, headers=_headers())
        assert refused.status_code == 400, refused.text
        assert "can't be run, edited or shared" in refused.text
    assert _task_grantees(db_uri, timer_id) == []
    assert _session_grants(db_uri, session_id) == session_grants

    cancel_url = f"/v1/sessions/{session_id}/timers/{timer_id}"
    cancelled = await auth_client.delete(cancel_url, headers=_headers())
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json() == {"timer_id": timer_id, "status": "cancelled"}
    assert SqlAlchemyScheduledTaskStore(db_uri).list_due_tasks(fire_at + 3600) == []
    # Cancelling again is safe: there is nothing left to cancel.
    again = await auth_client.delete(cancel_url, headers=_headers())
    assert again.status_code == 404, again.text


@pytest.mark.parametrize("auth_app", [True], indirect=True)
async def test_timer_routes_keep_to_the_callers_own_session(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    session_id = _owned_session(db_uri)
    other_session = _owned_session(db_uri)
    _make_user(db_uri, "bob@example.com")
    outsider = await auth_client.post(
        f"/v1/sessions/{session_id}/timers",
        json={"seconds": 300},
        headers=_headers("bob@example.com"),
    )
    assert outsider.status_code == 404, outsider.text
    created = await auth_client.post(
        f"/v1/sessions/{session_id}/timers", json={"seconds": 300}, headers=_headers()
    )
    timer_id = created.json()["timer_id"]
    automation_id = await _create_task(
        auth_client, session_mode="continue", session_id=session_id, host_id=None, workspace=None
    )
    for url, email in (
        # Another session of the same owner can't cancel it, nor can someone else.
        (f"/v1/sessions/{other_session}/timers/{timer_id}", "alice@example.com"),
        (f"/v1/sessions/{session_id}/timers/{timer_id}", "bob@example.com"),
        # The session's own automation is not a timer it can cancel, nor is an unknown ID.
        (f"/v1/sessions/{session_id}/timers/{automation_id}", "alice@example.com"),
        (f"/v1/sessions/{session_id}/timers/{uuid.uuid4().hex}", "alice@example.com"),
        (f"/v1/sessions/{session_id}/timers/not-an-id", "alice@example.com"),
    ):
        refused = await auth_client.delete(url, headers=_headers(email))
        assert refused.status_code == 404, refused.text
    tasks = SqlAlchemyScheduledTaskStore(db_uri)
    assert (tasks.get(timer_id).state, tasks.get(automation_id).state) == ("active", "active")
    # An archived session, or one closed without being archived, takes no timers.
    for refused_session, reason in (
        (_owned_session(db_uri, archived=True), "archived"),
        (_owned_session(db_uri, labels={"omnigent.closed": "true"}), "closed to new messages"),
    ):
        late = await auth_client.post(
            f"/v1/sessions/{refused_session}/timers", json={"seconds": 300}, headers=_headers()
        )
        assert late.status_code == 400, late.text
        assert reason in late.text


@pytest.mark.parametrize("auth_app", [True], indirect=True)
@pytest.mark.parametrize("shape", ["sub_agent", "side_chat"])
async def test_a_sub_agent_or_side_chat_timer_is_left_to_its_runner(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, db_uri: str, shape: str
) -> None:
    from omnigent.stores.conversation_store import (
        SIDE_CHAT_LABEL_KEY,
        SIDE_CHAT_SOURCE_LABEL_KEY,
    )

    parent_id = _owned_session(db_uri)
    # A sub-agent or side chat shares its parent's or source's runner without a host
    # binding of its own.
    child_id = (
        _owned_session(db_uri, host_id=None, kind="sub_agent", parent_conversation_id=parent_id)
        if shape == "sub_agent"
        else _owned_session(
            db_uri,
            host_id=None,
            labels={SIDE_CHAT_LABEL_KEY: "1", SIDE_CHAT_SOURCE_LABEL_KEY: parent_id},
        )
    )
    reply = await auth_client.post(
        f"/v1/sessions/{child_id}/timers", json={"seconds": 300}, headers=_headers()
    )
    # The runner keeps it in memory instead, and warns the agent.
    assert reply.status_code == 200, reply.text
    assert reply.json() == {
        "durable": False,
        "reason": "a sub-agent's or side chat's timers aren't saved",
    }
    refused = await auth_client.post(
        f"/v1/sessions/{child_id}/timers",
        json={"seconds": 300, "repeat": True, "note": "check CI", "origin": "loop"},
        headers=_headers(),
    )
    assert refused.status_code == 400, refused.text
    assert "not supported in sub-agents or side chats" in refused.text
    assert SqlAlchemyScheduledTaskStore(db_uri).list(kinds=None) == []


@pytest.mark.parametrize("auth_app", [True], indirect=True)
@pytest.mark.parametrize(
    "body,error",
    [
        # One shared-validator case; the tool's tests own the full input matrix.
        ({"seconds": -1}, "seconds must be non-negative"),
        ({"seconds": 119}, "saves timers of at least 120 seconds"),
        ({"seconds": 300, "every": 5}, "unknown timer fields: every"),
        ({"seconds": 300, "origin": "cron"}, "origin must be 'loop'"),
        ({"seconds": 300, "origin": "loop"}, "a loop needs a note"),
        ({"seconds": 300, "note": "check CI", "origin": "loop"}, "repeat must be true"),
        (
            {"seconds": 604801, "repeat": True, "note": "check CI", "origin": "loop"},
            "at most every 604800 seconds",
        ),
    ],
)
async def test_timer_requests_are_checked_like_the_tools_arguments(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, db_uri: str, body: dict, error: str
) -> None:
    session_id = _owned_session(db_uri)
    resp = await auth_client.post(
        f"/v1/sessions/{session_id}/timers", json=body, headers=_headers()
    )
    assert resp.status_code == 400, resp.text
    assert error in resp.text
    assert SqlAlchemyScheduledTaskStore(db_uri).list() == []


@pytest.mark.parametrize(
    ("persistent", "timers"),
    [(False, True), (True, False)],
    ids=["no-database-scheduler", "feature-off"],
)
async def test_timers_need_the_database_scheduler_and_their_feature(
    db_uri: str,
    tmp_path: Path,
    mock_llm: ControllableMockClient,
    runtime_init: None,
    persistent: bool,
    timers: bool,
) -> None:
    app = _build_app(db_uri, tmp_path, persistent=persistent, timers=timers)
    _make_user(db_uri)
    session_id = _owned_session(db_uri)
    async with _serve(app, mock_llm, tmp_path) as client:
        info = (await client.get("/v1/info", headers=_headers())).json()
        assert info["session_timers"] is False
        resp = await client.post(
            f"/v1/sessions/{session_id}/timers", json={"seconds": 300}, headers=_headers()
        )
    assert resp.status_code == 400, resp.text
    assert "database scheduler and the session_timers feature" in resp.text
    assert SqlAlchemyScheduledTaskStore(db_uri).list() == []


async def test_turning_timers_off_stops_new_ones_but_still_cancels_existing_ones(
    db_uri: str, tmp_path: Path, mock_llm: ControllableMockClient, runtime_init: None
) -> None:
    """A rollback drains existing timers with the feature off, so it must cancel them."""
    _make_user(db_uri)
    session_id = _owned_session(db_uri)
    timers_url = f"/v1/sessions/{session_id}/timers"
    on = _build_app(db_uri, tmp_path, persistent=True, timers=True, loops=True)
    async with _serve(on, mock_llm, tmp_path) as client:
        created = await client.post(timers_url, json={"seconds": 600}, headers=_headers())
        assert created.status_code == 201, created.text
        loop_body = {"seconds": 600, "repeat": True, "note": "check CI", "origin": "loop"}
        loop = await client.post(timers_url, json=loop_body, headers=_headers())
        assert loop.status_code == 201, loop.text
    timers_only = _build_app(db_uri, tmp_path, persistent=True, timers=True)
    async with _serve(timers_only, mock_llm, tmp_path) as client:
        info = (await client.get("/v1/info", headers=_headers())).json()
        assert info["session_timers"] and info["session_loops"]
        assert info["session_loop_creation"] is False
        refused = await client.post(timers_url, json=loop_body, headers=_headers())
        assert refused.status_code == 400
        stopped = await client.delete(timers_url, params={"origin": "loop"}, headers=_headers())
        assert stopped.json() == {"status": "cancelled", "timer_id": loop.json()["timer_id"]}
    timer_id = created.json()["timer_id"]
    off = _build_app(db_uri, tmp_path, persistent=True, timers=False, loops=True)
    async with _serve(off, mock_llm, tmp_path) as client:
        info = (await client.get("/v1/info", headers=_headers())).json()
        assert info["session_loops"] is True
        assert info["session_loop_creation"] is False
        refused = await client.post(timers_url, json={"seconds": 600}, headers=_headers())
        cancelled = await client.delete(f"{timers_url}/{timer_id}", headers=_headers())
    assert refused.status_code == 400, refused.text
    assert cancelled.status_code == 200, cancelled.text
    tasks = SqlAlchemyScheduledTaskStore(db_uri)
    assert tasks.list_due_tasks(int(time.time()) + 3600) == []
    assert [task.id for task in tasks.list(kinds=("timer",))] == []


@pytest.mark.parametrize("auth_app", [True], indirect=True)
async def test_only_the_owners_timers_are_saved_on_the_server(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    """A timer set in an editor's turn is declined, so the runner keeps it as that editor."""
    session_id = _owned_session(db_uri)
    _make_user(db_uri, "bob@example.com")
    SqlAlchemyPermissionStore(db_uri).grant("bob@example.com", session_id, LEVEL_EDIT)
    timers_url = f"/v1/sessions/{session_id}/timers"
    store = SqlAlchemyScheduledTaskStore(db_uri)

    declined = await auth_client.post(
        timers_url,
        json={"seconds": 300, "created_by": "bob@example.com"},
        headers=_headers("alice@example.com"),
    )
    assert declined.status_code == 200, declined.text
    assert declined.json()["durable"] is False
    assert store.list(kinds=("timer",)) == []

    own = await auth_client.post(
        timers_url,
        json={"seconds": 300, "created_by": "alice@example.com"},
        headers=_headers("alice@example.com"),
    )
    assert own.status_code == 201, own.text
    unnamed = await auth_client.post(
        timers_url, json={"seconds": 300}, headers=_headers("alice@example.com")
    )
    assert unnamed.status_code == 201, unnamed.text
    assert len(store.list(kinds=("timer",))) == 2

    bad_type = await auth_client.post(
        timers_url, json={"seconds": 300, "created_by": 7}, headers=_headers("alice@example.com")
    )
    assert bad_type.status_code == 400, bad_type.text


@pytest.mark.parametrize("auth_app", [True], indirect=True)
async def test_a_loop_replaces_the_sessions_loop_and_any_editor_can_stop_it(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.stores.conversation_store import sqlalchemy_store as conversation_sql

    session_id = _owned_session(db_uri)
    SqlAlchemyConversationStore(db_uri).set_labels(session_id, {"unrelated": "leave alone"})
    fetch_labels = conversation_sql._fetch_labels

    def bounded_labels(*args: Any, **kwargs: Any) -> dict[str, str]:
        labels = fetch_labels(*args, **kwargs)
        assert "unrelated" not in labels
        return labels

    _make_user(db_uri, "bob@example.com")
    SqlAlchemyPermissionStore(db_uri).grant("bob@example.com", session_id, LEVEL_EDIT)
    store = SqlAlchemyScheduledTaskStore(db_uri)

    async def saved(body: dict[str, object], email: str = "alice@example.com") -> dict[str, Any]:
        resp = await auth_client.post(
            f"/v1/sessions/{session_id}/timers", json=body, headers=_headers(email)
        )
        assert resp.status_code == 201, resp.text
        return resp.json()

    async def stop(email: str = "alice@example.com", **params: str) -> httpx.Response:
        with monkeypatch.context() as bounded_stop:
            bounded_stop.setattr(conversation_sql, "_fetch_labels", bounded_labels)
            return await auth_client.delete(
                f"/v1/sessions/{session_id}/timers", params=params, headers=_headers(email)
            )

    # The composer's loop beside an agent's own timer: the name carries the origin, and a
    # loop's prompt is what its firing sends visibly, where an agent's timer sends a hidden wake.
    first = await saved({"seconds": 300, "repeat": True, "note": "check CI", "origin": "loop"})
    agent_timer = await saved({"seconds": 600, "repeat": True})
    assert first["replaced_timer_id"] is None
    assert "replaced_timer_id" not in agent_timer
    loop_task, agent_task = store.get(first["timer_id"]), store.get(agent_timer["timer_id"])
    assert (loop_task.name, agent_task.name) == ("Loop: check CI", "Timer")
    assert (loop_task.prompt, agent_task.prompt) == (
        "check CI",
        f"[System: timer {agent_timer['timer_id']} fired]",
    )
    # Every editor shares the same slot; replacement adopts the new creator.
    second = await saved({"seconds": 120, "repeat": True, "note": "again", "origin": "loop"})
    assert second["replaced_timer_id"] == first["timer_id"]
    # The store hides a deleted task.
    assert store.get(first["timer_id"]) is None
    assert store.get(second["timer_id"]).state == "active"
    bobs = await saved(
        {"seconds": 300, "repeat": True, "note": "mine", "origin": "loop"}, "bob@example.com"
    )
    assert bobs["replaced_timer_id"] == second["timer_id"]
    assert store.get(second["timer_id"]) is None
    assert store.get(bobs["timer_id"]).user_id == "bob@example.com"
    assert {task.id for task in store.list(kinds=("timer",))} == {
        agent_timer["timer_id"],
        bobs["timer_id"],
    }
    # Cleanup for an earlier first send must leave the replacement alone.
    stale_cleanup = await auth_client.delete(
        f"/v1/sessions/{session_id}/timers/{second['timer_id']}?origin=loop",
        headers=_headers(),
    )
    assert stale_cleanup.status_code == 404, stale_cleanup.text
    assert (await stop(origin="cron")).status_code == 400
    assert (await stop()).status_code == 400
    stopped = await stop(origin="loop")
    assert stopped.status_code == 200, stopped.text
    assert stopped.json() == {"timer_id": bobs["timer_id"], "status": "cancelled"}
    assert (await stop("bob@example.com", origin="loop")).json() == {
        "timer_id": None,
        "status": "none",
    }
    # A loop the scheduler retired first, as it does once the session is superseded,
    # is still one the session remembered: the reply says so, once.
    third = await saved({"seconds": 300, "repeat": True, "note": "third", "origin": "loop"})
    assert store.delete(third["timer_id"])
    assert (await stop(origin="loop")).json() == {"timer_id": None, "status": "retired"}
    assert (await stop(origin="loop")).json() == {"timer_id": None, "status": "none"}
    assert [task.id for task in store.list(kinds=("timer",))] == [agent_timer["timer_id"]]
    # A user without access to the session is refused as for every timer call, and a
    # read-only collaborator can neither arm nor stop.
    _make_user(db_uri, "carol@example.com")
    assert (await stop("carol@example.com", origin="loop")).status_code == 404
    _make_user(db_uri, "dave@example.com")
    SqlAlchemyPermissionStore(db_uri).grant("dave@example.com", session_id, LEVEL_READ)
    read_only = await auth_client.post(
        f"/v1/sessions/{session_id}/timers",
        json={"seconds": 300, "repeat": True, "note": "mine", "origin": "loop"},
        headers=_headers("dave@example.com"),
    )
    assert read_only.status_code == 403, read_only.text
    assert (await stop("dave@example.com", origin="loop")).status_code == 403


@pytest.mark.parametrize("auth_app", [True], indirect=True)
@pytest.mark.parametrize(
    "level,cancel_status",
    [
        (None, 404),
        (LEVEL_READ, 403),
        (LEVEL_EDIT, 200),
        (LEVEL_MANAGE, 200),
        (LEVEL_OWNER, 200),
    ],
)
async def test_session_access_controls_loop_cancellation(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    db_uri: str,
    level: int | None,
    cancel_status: int,
) -> None:
    """Loop management follows session access while ordinary timers remain creator-only."""
    session_id = _owned_session(db_uri)
    other_session = _owned_session(db_uri)
    url = f"/v1/sessions/{session_id}/timers"
    _make_user(db_uri, "bob@example.com")
    if level is not None:
        SqlAlchemyPermissionStore(db_uri).grant("bob@example.com", session_id, level)
    loop = await auth_client.post(
        url,
        json={"seconds": 300, "repeat": True, "note": "check CI", "origin": "loop"},
        headers=_headers(),
    )
    assert loop.status_code == 201, loop.text
    timer_id = loop.json()["timer_id"]
    ordinary = await auth_client.post(url, json={"seconds": 300}, headers=_headers())
    assert ordinary.status_code == 201, ordinary.text
    ordinary_id = ordinary.json()["timer_id"]
    # Cleanup remains available after the creation flag is disabled.
    auth_app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "automations_v2,session_timers"}
    )
    headers = _headers("bob@example.com")
    # Even the creator's /loop-specific cancellation cannot cancel an ordinary timer.
    refused = await auth_client.delete(f"{url}/{ordinary_id}?origin=loop", headers=_headers())
    assert refused.status_code == 404, refused.text
    cross_session = await auth_client.delete(
        f"/v1/sessions/{other_session}/timers/{timer_id}?origin=loop", headers=_headers()
    )
    assert cross_session.status_code == 404, cross_session.text
    ordinary_cancel = await auth_client.delete(f"{url}/{ordinary_id}", headers=headers)
    assert ordinary_cancel.status_code == (404 if cancel_status == 200 else cancel_status)
    stopped = await auth_client.delete(f"{url}/{timer_id}?origin=loop", headers=headers)
    assert stopped.status_code == cancel_status, stopped.text
    store = SqlAlchemyScheduledTaskStore(db_uri)
    assert store.get(ordinary_id).state == "active"
    labels = SqlAlchemyConversationStore(db_uri).get_conversation(session_id).labels
    if cancel_status == 200:
        assert store.get(timer_id) is None
        assert LOOP_TIMER_LABEL_KEY not in labels
    else:
        assert store.get(timer_id).state == "active"
        assert labels[LOOP_TIMER_LABEL_KEY] == timer_id


@pytest.mark.parametrize("auth_app", [True], indirect=True)
async def test_replacement_keeps_named_candidate_when_commit_ack_and_read_fail(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = _owned_session(db_uri)
    url = f"/v1/sessions/{session_id}/timers"
    body = {"seconds": 300, "repeat": True, "note": "check CI", "origin": "loop"}
    first = (await auth_client.post(url, json=body, headers=_headers())).json()["timer_id"]
    arm_loop = SqlAlchemyConversationStore.arm_loop
    reads = []

    def lose_ack(self: Any, *args: Any) -> str | None:
        arm_loop(self, *args)
        raise RuntimeError("commit acknowledgement lost")

    def fail_read(self: Any, session_id: str, keys: tuple[str, ...]) -> dict[str, str]:
        reads.append(keys)
        raise RuntimeError("slot read failed")

    with monkeypatch.context() as failure:
        failure.setattr(SqlAlchemyConversationStore, "arm_loop", lose_ack)
        failure.setattr(SqlAlchemyConversationStore, "get_labels", fail_read)
        with pytest.raises(RuntimeError, match="slot read failed"):
            await auth_client.post(url, json=body, headers=_headers())
    assert reads == [(LOOP_TIMER_LABEL_KEY,)]
    named = SqlAlchemyConversationStore(db_uri).get_conversation(session_id).labels
    second = named[LOOP_TIMER_LABEL_KEY]
    assert second != first
    assert SqlAlchemyScheduledTaskStore(db_uri).get(second).state == "paused"
    stopped = await auth_client.delete(url, params={"origin": "loop"}, headers=_headers())
    assert stopped.json() == {"timer_id": second, "status": "cancelled"}


@pytest.mark.parametrize("auth_app", [True], indirect=True)
async def test_a_loop_the_session_cannot_record_is_not_saved(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A loop the session can't point at could never be stopped, so a failed record undoes it."""
    session_id = _owned_session(db_uri)

    def refuse(*args: object, **kwargs: object) -> str | None:
        raise RuntimeError("label store down")

    monkeypatch.setattr(SqlAlchemyConversationStore, "arm_loop", refuse)
    # The test transport surfaces the server's error directly.
    with pytest.raises(RuntimeError, match="label store down"):
        await auth_client.post(
            f"/v1/sessions/{session_id}/timers",
            json={"seconds": 300, "repeat": True, "note": "check CI", "origin": "loop"},
            headers=_headers(),
        )
    assert SqlAlchemyScheduledTaskStore(db_uri).list(kinds=("timer",)) == []


@pytest.mark.parametrize("auth_app", [True], indirect=True)
@pytest.mark.parametrize(
    "failure", ["retiring the replaced loop", "retiring the stopped loop", "the swap's await"]
)
async def test_a_loop_a_failed_replace_or_stop_leaves_behind_is_one_the_session_no_longer_names(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    """Once the label has moved the arm or stop has happened, and the reply says so even
    when retiring the old loop's timer fails: the session no longer names that timer, so
    a stop never finds it and its next firing retires it (``test_claimed_fire``)."""
    session_id = _owned_session(db_uri)
    store = SqlAlchemyScheduledTaskStore(db_uri)
    conversations = SqlAlchemyConversationStore(db_uri)
    label = LOOP_TIMER_LABEL_KEY

    async def arm(note: str) -> httpx.Response:
        return await auth_client.post(
            f"/v1/sessions/{session_id}/timers",
            json={"seconds": 300, "repeat": True, "note": note, "origin": "loop"},
            headers=_headers(),
        )

    async def stop() -> httpx.Response:
        return await auth_client.delete(
            f"/v1/sessions/{session_id}/timers", params={"origin": "loop"}, headers=_headers()
        )

    first = (await arm("check CI")).json()["timer_id"]
    assert conversations.get_conversation(session_id).labels[label] == first

    def refuse_delete(self: object, task_id: str) -> bool:
        raise RuntimeError("task store down")

    if failure == "the swap's await":
        real_swap = SqlAlchemyConversationStore.arm_loop

        def swap_then_cancel(self: Any, *args: Any, **kwargs: Any) -> str | None:
            # Cancelling the await doesn't stop the thread: the swap commits regardless.
            real_swap(self, *args, **kwargs)
            raise asyncio.CancelledError

        monkeypatch.setattr(SqlAlchemyConversationStore, "arm_loop", swap_then_cancel)
        # The app answers a request cancelled mid-flight with 499, client closed request.
        assert (await arm("again")).status_code == 499
        # The swap committed but activation was interrupted. The paused candidate
        # cannot fire, and stop can still find and remove it.
        named = conversations.get_conversation(session_id).labels.get(label)
        assert named not in (None, first) and store.get(named).state == "paused"
        expected_stop = {"timer_id": named, "status": "cancelled"}
    elif failure == "retiring the replaced loop":
        monkeypatch.setattr(SqlAlchemyScheduledTaskStore, "delete", refuse_delete)
        armed = await arm("again")
        # The new loop is armed and named, so the arm succeeded and says what it replaced.
        assert armed.status_code == 201, armed.text
        assert armed.json()["replaced_timer_id"] == first
        named = conversations.get_conversation(session_id).labels.get(label)
        assert named == armed.json()["timer_id"] and store.get(named).state == "active"
        expected_stop = {"timer_id": named, "status": "cancelled"}
    else:
        monkeypatch.setattr(SqlAlchemyScheduledTaskStore, "delete", refuse_delete)
        # The label no longer names the loop, so it is stopped: its firings never send.
        assert (await stop()).json() == {"timer_id": first, "status": "cancelled"}
        assert label not in conversations.get_conversation(session_id).labels
        expected_stop = {"timer_id": None, "status": "none"}
    # The first loop's timer row is still active, but only its next firing will see it.
    assert store.get(first).state == "active"
    monkeypatch.undo()
    assert (await stop()).json() == expected_stop
    assert store.get(first).state == "active"


@pytest.mark.parametrize("auth_app", [True], indirect=True)
@pytest.mark.parametrize(
    "legacy_labels", [False, True], ids=["current-snapshot", "legacy-snapshot"]
)
async def test_a_loops_label_stays_on_the_server_and_goes_when_the_loop_does(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    legacy_labels: bool,
) -> None:
    """Loop labels stay internal, including when /clear copies a legacy snapshot.
    Cancellation removes them; failed cleanup must not prevent a native redirect.
    """
    session_id = _owned_session(db_uri)
    conversations = SqlAlchemyConversationStore(db_uri)
    label = LOOP_TIMER_LABEL_KEY

    async def arm() -> str:
        resp = await auth_client.post(
            f"/v1/sessions/{session_id}/timers",
            json={"seconds": 300, "repeat": True, "note": "check CI", "origin": "loop"},
            headers=_headers(),
        )
        assert resp.status_code == 201, resp.text
        return resp.json()["timer_id"]

    first = await arm()
    assert conversations.get_conversation(session_id).labels[label] == first
    snapshot = (await auth_client.get(f"/v1/sessions/{session_id}", headers=_headers())).json()
    assert not [key for key in snapshot["labels"] if key.startswith("omnigent.loop_timer.")]
    # Older servers expose loop labels that native /clear copies into its replacement.
    copied_labels = {**snapshot["labels"], "topic": "CI"}
    if legacy_labels:
        copied_labels.update({label: first, LOOP_TIMER_SUPERSEDED_LABEL_KEY: "1"})
    replacement = await auth_client.post(
        "/v1/sessions",
        json={"agent_id": snapshot["agent_id"], "labels": copied_labels},
        headers=_headers(),
    )
    assert replacement.status_code == 201, replacement.text
    replacement_labels = conversations.get_conversation(replacement.json()["id"]).labels
    assert replacement_labels["topic"] == "CI"
    assert not [key for key in replacement_labels if key.startswith("omnigent.loop_timer.")]

    # Cancelled by id, as the composer does after a refused first run.
    cancelled = await auth_client.delete(
        f"/v1/sessions/{session_id}/timers/{first}", headers=_headers()
    )
    assert cancelled.status_code == 200, cancelled.text
    assert label not in conversations.get_conversation(session_id).labels

    # Superseded, as /clear and /rewind leave a session: its viewers follow the new one,
    # so the session is marked and its loop's next firing retires it (test_claimed_fire).
    second = await arm()
    redirects: list[tuple[str, str]] = []
    monkeypatch.setattr(
        routes_events,
        "_publish_session_superseded",
        lambda source, target: redirects.append((source, target)),
    )

    async def supersede() -> httpx.Response:
        return await auth_client.post(
            f"/v1/sessions/{session_id}/events",
            json={
                "type": "external_session_superseded",
                "data": {"target_conversation_id": replacement.json()["id"]},
            },
            headers=_headers(),
        )

    set_labels = SqlAlchemyConversationStore.set_labels

    def lose_the_mark(
        self: SqlAlchemyConversationStore, conversation_id: str, updates: dict[str, str]
    ) -> None:
        if LOOP_TIMER_SUPERSEDED_LABEL_KEY in updates:
            raise RuntimeError("label store down")
        set_labels(self, conversation_id, updates)

    # Cleanup fails, but the completed native move still redirects its viewers.
    with monkeypatch.context() as store_down:
        store_down.setattr(SqlAlchemyConversationStore, "set_labels", lose_the_mark)
        moved = await supersede()
        assert moved.status_code == 202, moved.text
    labels = conversations.get_conversation(session_id).labels
    assert (redirects, labels.get(label)) == ([(session_id, replacement.json()["id"])], second)
    assert LOOP_TIMER_SUPERSEDED_LABEL_KEY not in labels

    # A later duplicate report can finish cleanup without changing the redirect.
    superseded = await supersede()
    assert superseded.status_code == 202, superseded.text
    assert redirects == [(session_id, replacement.json()["id"])] * 2
    assert LOOP_TIMER_SUPERSEDED_LABEL_KEY in conversations.get_conversation(session_id).labels
    snapshot = (await auth_client.get(f"/v1/sessions/{session_id}", headers=_headers())).json()
    assert not [key for key in snapshot["labels"] if key.startswith("omnigent.loop_timer.")]
    # No new loop arms here, and the refusal says where to run it instead.
    tasks = SqlAlchemyScheduledTaskStore(db_uri)
    refused = await auth_client.post(
        f"/v1/sessions/{session_id}/timers",
        json={"seconds": 300, "repeat": True, "note": "again", "origin": "loop"},
        headers=_headers(),
    )
    assert refused.status_code == 400 and "continued in a new session" in refused.text
    assert [task.id for task in tasks.list(kinds=("timer",))] == [second]
    # The agent's own timers are not loops, and the earlier loop can still be stopped.
    agent_timer = await auth_client.post(
        f"/v1/sessions/{session_id}/timers", json={"seconds": 300}, headers=_headers()
    )
    assert agent_timer.status_code == 201, agent_timer.text
    stopped = await auth_client.delete(
        f"/v1/sessions/{session_id}/timers", params={"origin": "loop"}, headers=_headers()
    )
    assert stopped.json() == {"timer_id": second, "status": "cancelled"}


@pytest.mark.parametrize("auth_app", [True], indirect=True)
@pytest.mark.parametrize("replacing", [False, True])
async def test_supersession_fences_an_in_flight_loop_arm(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    replacing: bool,
) -> None:
    """An arm that saved its timer, then swapped the label only after ``/clear`` or
    ``/rewind`` superseded the session, must not leave a loop ticking where its viewers
    no longer are: the arm is refused and undone, whether or not it was replacing one."""
    session_id = _owned_session(db_uri)
    tasks = SqlAlchemyScheduledTaskStore(db_uri)
    conversations = SqlAlchemyConversationStore(db_uri)
    url = f"/v1/sessions/{session_id}/timers"
    body = {"seconds": 300, "repeat": True, "note": "check CI", "origin": "loop"}
    earlier = None
    if replacing:
        earlier = (await auth_client.post(url, json=body, headers=_headers())).json()["timer_id"]

    at_swap, superseded = threading.Event(), threading.Event()
    real_swap = SqlAlchemyConversationStore.arm_loop

    def paused_swap(self: Any, *args: Any, **kwargs: Any) -> str | None:
        at_swap.set()
        assert superseded.wait(10)
        return real_swap(self, *args, **kwargs)

    monkeypatch.setattr(SqlAlchemyConversationStore, "arm_loop", paused_swap)
    arming = asyncio.create_task(auth_client.post(url, json=body, headers=_headers()))
    try:
        assert await asyncio.to_thread(at_swap.wait, 10)
        candidate = next(task for task in tasks.list(kinds=("timer",)) if task.id != earlier)
        assert candidate.state == "paused"
        assert (
            tasks.claim_scheduled_run(
                candidate,
                now=candidate.next_run_at,
                next_run_at=None,
                host_id=None,
                lease_seconds=60,
            )
            is None
        )
        moved = await auth_client.post(
            f"/v1/sessions/{session_id}/events",
            json={
                "type": "external_session_superseded",
                "data": {"target_conversation_id": uuid.uuid4().hex},
            },
            headers=_headers(),
        )
        assert moved.status_code == 202, moved.text
    finally:
        superseded.set()
    refused = await arming

    assert refused.status_code == 400 and "continued in a new session" in refused.text
    labels = conversations.get_conversation(session_id).labels
    assert LOOP_TIMER_SUPERSEDED_LABEL_KEY in labels
    # The refused arm never swapped the pointer. The fence retires the old task.
    assert labels.get(LOOP_TIMER_LABEL_KEY) == earlier
    assert [task.id for task in tasks.list(kinds=("timer",))] == ([earlier] if replacing else [])


@pytest.mark.parametrize("auth_app", [True], indirect=True)
@pytest.mark.parametrize("second_user", ["alice@example.com", "bob@example.com"])
async def test_loops_armed_at_once_in_one_session_leave_one_running(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    second_user: str,
) -> None:
    """Concurrent arms share one slot, whether from the same or different editors."""
    session_id = _owned_session(db_uri)
    _make_user(db_uri, "bob@example.com")
    SqlAlchemyPermissionStore(db_uri).grant("bob@example.com", session_id, LEVEL_EDIT)
    barrier = threading.Barrier(2)
    original = SqlAlchemyConversationStore.arm_loop
    created_ids: set[str] = set()

    def overlap(self: Any, *args: Any, **kwargs: Any) -> str | None:
        created_ids.add(args[1])
        barrier.wait(10)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(SqlAlchemyConversationStore, "arm_loop", overlap)
    responses = await asyncio.gather(
        *(
            auth_client.post(
                f"/v1/sessions/{session_id}/timers",
                json={"seconds": 300, "repeat": True, "note": note, "origin": "loop"},
                headers=_headers(user),
            )
            for note, user in (("a", "alice@example.com"), ("b", second_user))
        )
    )
    assert all(resp.status_code in (201, 409) for resp in responses)
    saved = [resp.json() for resp in responses if resp.status_code == 201]
    assert saved
    running = {task.id for task in SqlAlchemyScheduledTaskStore(db_uri).list(kinds=("timer",))}
    assert len(running) == 1 and running < created_ids
    assert running <= {reply["timer_id"] for reply in saved}
    assert created_ids - running <= {reply["replaced_timer_id"] for reply in saved}


async def test_the_automations_gate_does_not_hide_timers(
    db_uri: str, tmp_path: Path, mock_llm: ControllableMockClient, runtime_init: None
) -> None:
    app = _build_app(
        db_uri, tmp_path, persistent=True, timers=True, loops=True, automations=lambda: False
    )
    _make_user(db_uri)
    session_id = _owned_session(db_uri)
    async with _serve(app, mock_llm, tmp_path) as client:
        hidden = await client.get("/v1/scheduled-tasks", headers=_headers())
        assert hidden.status_code == 404, hidden.text
        created = await client.post(
            f"/v1/sessions/{session_id}/timers", json={"seconds": 300}, headers=_headers()
        )
        assert created.status_code == 201, created.text
        looped = await client.post(
            f"/v1/sessions/{session_id}/timers",
            json={"seconds": 300, "repeat": True, "note": "check CI", "origin": "loop"},
            headers=_headers(),
        )
        assert looped.status_code == 201, looped.text
        stopped = await client.delete(
            f"/v1/sessions/{session_id}/timers", params={"origin": "loop"}, headers=_headers()
        )
        assert stopped.json() == {"timer_id": looped.json()["timer_id"], "status": "cancelled"}
        cancelled = await client.delete(
            f"/v1/sessions/{session_id}/timers/{created.json()['timer_id']}", headers=_headers()
        )
        assert cancelled.status_code == 200, cancelled.text


@pytest.mark.parametrize("auth_app", [True], indirect=True)
@pytest.mark.parametrize("committed", [False, True, "domain-error"])
@pytest.mark.parametrize("cancel_save", [False, True])
async def test_uncertain_loop_activation_is_reported_and_can_be_stopped(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    committed: bool | str,
    cancel_save: bool,
) -> None:
    session_id = _owned_session(db_uri)
    url = f"/v1/sessions/{session_id}/timers"
    update = SqlAlchemyScheduledTaskStore.update
    create = SqlAlchemyScheduledTaskStore.create
    entered, release = threading.Event(), threading.Event()

    def blocked_create(self: Any, **fields: Any) -> Any:
        entered.set()
        assert release.wait(5)
        return create(self, **fields)

    def unavailable(self: Any, timer_id: str, **kwargs: Any) -> Any:
        if kwargs.get("state") == "active":
            if committed == "domain-error":
                from omnigent.errors import ErrorCode, OmnigentError

                raise OmnigentError("Activation refused", code=ErrorCode.INVALID_INPUT)
            if committed:
                update(self, timer_id, **kwargs)
            raise RuntimeError("activation acknowledgement unavailable")
        return update(self, timer_id, **kwargs)

    with monkeypatch.context() as failure:
        failure.setattr(SqlAlchemyScheduledTaskStore, "update", unavailable)
        if cancel_save:
            failure.setattr(SqlAlchemyScheduledTaskStore, "create", blocked_create)
        pending = asyncio.create_task(
            auth_client.post(
                url,
                json={"seconds": 300, "repeat": True, "note": "check CI", "origin": "loop"},
                headers=_headers(),
            )
        )
        if cancel_save:
            try:
                assert await asyncio.to_thread(entered.wait, 2)
                pending.cancel()
                await asyncio.wait([pending], timeout=0.1)
                assert not pending.done()
            finally:
                release.set()
            with pytest.raises(asyncio.CancelledError) as cancelled:
                await pending
            assert cancelled.value.__cause__ is None
        else:
            response = await pending
    if cancel_save or committed == "domain-error":
        if not cancel_save:
            assert response.status_code == 400, response.text
            assert "Activation refused" in response.text
        timer_id = SqlAlchemyConversationStore(db_uri).get_labels(
            session_id, (LOOP_TIMER_LABEL_KEY,)
        )[LOOP_TIMER_LABEL_KEY]
    else:
        assert response.status_code == 202, response.text
        assert response.json()["status"] == "unknown"
        timer_id = response.json()["timer_id"]
    tasks = SqlAlchemyScheduledTaskStore(db_uri)
    assert tasks.get(timer_id).state == ("active" if committed is True else "paused")
    stopped = await auth_client.delete(url, params={"origin": "loop"}, headers=_headers())
    assert stopped.json() == {"timer_id": timer_id, "status": "cancelled"}
    assert tasks.get(timer_id) is None


@pytest.mark.parametrize(
    ("case", "card"),
    [
        ("bound", False),
        ("unbound", True),
        ("not-preapproved", True),
        ("agent", True),
        ("at-cap", True),
    ],
)
async def test_sdk_watch_review_trusts_only_the_bound_runners_report(
    auth_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    card: bool,
) -> None:
    from omnigent.runner.identity import ACTIVE_WATCHES_HEADER, CLAUDE_SDK_PREAPPROVED_HEADER
    from omnigent.server.routes import sessions
    from omnigent.stores.conversation_store import CREATED_BY_SESSION_LABEL_KEY

    source = _owned_session(db_uri, harness_override="claude-sdk")
    token = "watch-sdk-token"
    store = SqlAlchemyConversationStore(db_uri)
    store.set_runner_id(source, token_bound_runner_id(token))
    if case == "agent":
        # A Claude SDK creator's live mode is confirmed only on its own calls.
        creator = _owned_session(db_uri, harness_override="claude-sdk")
        store.set_labels(source, {CREATED_BY_SESSION_LABEL_KEY: creator})
    executions: list[dict[str, Any]] = []

    def runner(request: httpx.Request) -> httpx.Response:
        executions.append(json.loads(request.content))
        return httpx.Response(200, json={"result": {"output": "watch started"}})

    runner_client = httpx.AsyncClient(
        transport=httpx.MockTransport(runner), base_url="http://runner.test"
    )
    monkeypatch.setattr(sessions, "_get_runner_client", AsyncMock(return_value=runner_client))
    response = await auth_client.post(
        f"/v1/sessions/{source}/mcp",
        headers={
            **_headers(),
            RUNNER_TUNNEL_TOKEN_HEADER: "unbound" if case == "unbound" else token,
            CLAUDE_SDK_PREAPPROVED_HEADER: "0" if case == "not-preapproved" else "1",
            ACTIVE_WATCHES_HEADER: "5" if case == "at-cap" else "0",
        },
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "sys_watch_set",
                "arguments": {"command": "git status", "interval_seconds": 60},
            },
        },
    )
    await runner_client.aclose()
    body = response.text
    if not card:
        assert response.json()["result"]["content"] == [
            {"type": "text", "text": "watch started"}
        ], body
        [execution] = executions
        assert execution["params"]["name"] == "sys_watch_set", execution
        return
    assert executions == []
    assert "requestState" in body, body
    if case == "at-cap":
        assert "already runs 5 watchers" in body, body
