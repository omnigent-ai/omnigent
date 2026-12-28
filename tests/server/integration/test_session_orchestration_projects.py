"""Independent sessions an orchestrating session starts are filed in its project or a named one."""

import asyncio
import json
import uuid
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from omnigent.errors import OmnigentError
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    PROJECT_MOVE_TARGET_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
)
from omnigent.runner.tool_dispatch import execute_tool
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.server.managed_hosts import parse_sandbox_config
from omnigent.server.permissions import project_session_access_scope
from omnigent.server.routes import sessions as sessions_module
from omnigent.server.routes._sessions import common as sessions_common
from omnigent.server.routes._sessions import orchestration
from omnigent.server.session_orchestration import require_owned_session
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store import (
    CREATED_BY_SESSION_LABEL_KEY,
    FAMILY_POSITION_LABEL_KEY,
    SCHEDULED_TASK_ORIGIN_LABEL_KEY,
    SIDE_CHAT_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from tests._helpers.home_space import (
    ALICE,
    BOB,
    as_user,
    home_project,
    home_space_app,
    share_project,
)
from tests.server.helpers import create_test_session
from tests.server.integration.test_sessions_attribution import _bind_runner
from tests.server.integration.test_sessions_harness_override import _stub_late_runner_bind
from tests.server.integration.test_sessions_permissions import _create_session_as

pytestmark = pytest.mark.asyncio


async def test_checked_project_does_not_exempt_other_project_or_inherited_sources(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    app = home_space_app(db_uri, tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test", headers=as_user(ALICE)
    ) as client:
        home = await home_project(client, app, db_uri)
        other = await home_project(client, app, db_uri, name="Other board")
        side = (await create_test_session(client))["id"]
    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.set_conversation_project(side, home["project"])
    conversations.set_labels(
        side, {SIDE_CHAT_LABEL_KEY: "1", SIDE_CHAT_SOURCE_LABEL_KEY: other["lead"]}
    )
    child = conversations.create_conversation(
        title="Child", parent_conversation_id=other["lead"], project_id=home["project"]
    )
    share_project(db_uri, other["project"], BOB, LEVEL_EDIT)
    permissions = SqlAlchemyPermissionStore(db_uri)
    with project_session_access_scope(app.state.factory):
        # Even if the source names the checked project, inherited restrictions are rechecked.
        cases = [
            (other["lead"], home["project"]),
            (side, home["project"]),
            (child.id, home["project"]),
            (side, other["project"]),
            (child.id, other["project"]),
        ]
        for session_id, checked_project_id in cases:
            with pytest.raises(OmnigentError, match="shared with edit access"):
                require_owned_session(
                    session_id,
                    ALICE,
                    conversations,
                    permissions,
                    private=True,
                    owner_private=True,
                    checked_project_id=checked_project_id,
                )


@pytest.fixture(autouse=True, params=[False, True], ids=["standalone", "nested"])
def orchestration_environment(monkeypatch, request):
    monkeypatch.setenv(
        "OMNIGENT_FEATURES", "sibling_sessions" if request.param else "-sibling_sessions"
    )
    return request.param


@pytest.fixture
def auth_app(runtime_init: None, db_uri: str, tmp_path: Path) -> FastAPI:
    """An auth-enabled app with projects and managed sandboxes."""
    from omnigent.server.auth import UnifiedAuthProvider

    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        permission_store=SqlAlchemyPermissionStore(db_uri),
        project_store=SqlAlchemyProjectStore(db_uri),
        auth_provider=UnifiedAuthProvider(source="header"),
        host_store=HostStore(db_uri),
        sandbox_config=parse_sandbox_config(
            {
                "provider": "modal",
                "server_url": "https://managed-test.example.com",
                "modal": {"image": "docker.io/test/omnigent-host:latest"},
            }
        ),
    )


async def _start_worker(
    auth_client,
    auth_app,
    db_uri,
    monkeypatch,
    source,
    *,
    body: dict | None = None,
    tool_args: dict | None = None,
    runner_headers: dict[str, str] | None = None,
) -> str:
    """Start a managed worker from ``source``.

    With no ``body`` this runs the real ``sys_session_create`` tool, adding
    ``tool_args`` to its arguments; with one it posts that body to the
    orchestrated create route the tool uses, e.g. to send an explicit null.
    """
    from omnigent.server.routes.sessions import routes_core

    auth_client.headers.update(runner_headers or _bind_runner(db_uri, source["id"]))
    _stub_late_runner_bind(monkeypatch)
    launched = asyncio.Event()

    async def launch(**_kwargs):
        launched.set()

    monkeypatch.setattr(routes_core, "_run_managed_launch", launch)
    try:
        if body is None:
            result = json.loads(
                await execute_tool(
                    tool_name="sys_session_create",
                    arguments=json.dumps(
                        {
                            "agent_id": source["agent_id"],
                            "placement": "managed",
                            "message": "Go",
                            **(tool_args or {}),
                        }
                    ),
                    server_client=auth_client,
                    conversation_id=source["id"],
                )
            )
            assert "error" not in result, result
            worker_id = result["conversation_id"]
        else:
            response = await auth_client.post(
                "/v1/sessions/orchestrated",
                headers={ORCHESTRATION_SOURCE_HEADER: source["id"]},
                json={"agent_id": source["agent_id"], "host_type": "managed", **body},
            )
            assert response.status_code == 201, response.text
            worker_id = response.json()["id"]
        await asyncio.wait_for(launched.wait(), timeout=2)
    finally:
        await auth_app.state.startup_inputs.shutdown()
    return worker_id


async def _project(auth_client, name: str, config: dict | None = None) -> str:
    response = await auth_client.post("/v1/projects", json={"name": name, "config": config or {}})
    assert response.status_code == 200, response.text
    return response.json()["id"]


async def _file(auth_client, db_uri, session_id: str, project_id: str) -> None:
    response = await auth_client.patch(
        f"/v1/sessions/{session_id}", json={"project_id": project_id}
    )
    assert response.status_code == 200, response.text
    assert SqlAlchemyConversationStore(db_uri).get_conversation(session_id).project_id == (
        project_id
    )


_DEFAULTS_THAT_WOULD_CHANGE_THE_WORKER = {"workspace": "/project-default", "git": {"base": "main"}}
_NESTED_ONLY = pytest.mark.parametrize(
    "orchestration_environment", [True], ids=["nested"], indirect=True
)


@pytest.mark.parametrize("factory", [False, True])
@pytest.mark.parametrize("filed", [True, False])
@pytest.mark.parametrize("child_sender", [True, False])
async def test_worker_is_filed_in_the_project_of_the_session_that_started_it(
    auth_client,
    auth_app,
    db_uri,
    monkeypatch,
    filed,
    child_sender,
    orchestration_environment,
    factory,
):
    auth_client.headers["X-Forwarded-Email"] = "alice"
    source = await _create_session_as(auth_client, "", "alice")
    project_id = None
    if filed:
        # Defaults that would change the worker if they were applied to it.
        other_agent = (await _create_session_as(auth_client, "", "alice"))["agent_id"]
        project_id = await _project(
            auth_client,
            "Triage",
            {"agent_id": other_agent, **_DEFAULTS_THAT_WOULD_CHANGE_THE_WORKER},
        )
        await _file(auth_client, db_uri, source["id"], project_id)

    runner_headers = None
    if factory:
        flags = "factory," + (
            "sibling_sessions" if orchestration_environment else "-sibling_sessions"
        )
        auth_app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": flags})
        runner_headers = _bind_runner(db_uri, source["id"])
        auth_client.headers.update(runner_headers)
    sender = source
    if child_sender:
        response = await auth_client.post(
            "/v1/sessions",
            json={"agent_id": source["agent_id"], "parent_session_id": source["id"]},
        )
        assert response.status_code == 201, response.text
        sender = response.json()
        child = SqlAlchemyConversationStore(db_uri).get_conversation(sender["id"])
        assert child.project_id is None
        assert child.workspace != "/project-default"
        assert child.git_branch is None
    worker_id = await _start_worker(
        auth_client, auth_app, db_uri, monkeypatch, sender, runner_headers=runner_headers
    )

    worker = SqlAlchemyConversationStore(db_uri).get_conversation(worker_id)
    assert worker.labels[CREATED_BY_SESSION_LABEL_KEY] == sender["id"]
    assert worker.family_id == (source["id"] if orchestration_environment else None)
    assert worker.parent_conversation_id is None
    assert worker.project_id == (
        project_id if factory or orchestration_environment or not child_sender else None
    )
    # Only the filing carries over: the worker keeps its own agent and placement.
    assert worker.agent_id == source["agent_id"]
    assert worker.workspace != "/project-default"
    assert worker.git_branch is None

    if factory and filed and child_sender and not orchestration_environment:
        from tests.server.integration.test_session_orchestration import (
            _answer_workspace_and_launch,
        )
        from tests.server.integration.test_sessions_permissions import _register_online_host

        store = SqlAlchemyConversationStore(db_uri)
        assert store.get_conversation(sender["id"]).project_id is None
        host_id = uuid.uuid4().hex
        _register_online_host(auth_app, host_id, "alice")
        monkeypatch.setattr(
            auth_app.state.host_registry, "send_text", _answer_workspace_and_launch
        )
        store.set_host_id(sender["id"], host_id, workspace="/work/agent")
        launched = json.loads(
            await execute_tool(
                tool_name="sys_session_create",
                arguments=json.dumps(
                    {"agent_id": source["agent_id"], "placement": "same_host", "message": "Go"}
                ),
                server_client=auth_client,
                conversation_id=sender["id"],
            )
        )
        assert "error" not in launched, launched
        worker_id = launched["conversation_id"]
        same_host = store.get_conversation(worker_id)
        assert same_host.project_id == project_id
        assert same_host.workspace == "/work/agent" and same_host.git_branch is None
        changed = await auth_client.patch(
            f"/v1/sessions/{worker_id}",
            json={"title": "Continue here"},
            headers={ORCHESTRATION_SOURCE_HEADER: sender["id"]},
        )
        assert changed.status_code == 200, changed.text

    if factory and filed and child_sender:
        for key in runner_headers or {}:
            auth_client.headers.pop(key, None)
        auth_client.headers.pop(ORCHESTRATION_SOURCE_HEADER, None)
        moved_project = await _project(auth_client, "Moved")
        await _file(auth_client, db_uri, source["id"], moved_project)
        auth_client.headers.update(runner_headers or {})
        changed = await auth_client.patch(
            f"/v1/sessions/{sender['id']}",
            json={"title": "Follow the parent"},
            headers={ORCHESTRATION_SOURCE_HEADER: source["id"]},
        )
        assert changed.status_code == 200, changed.text
        child = SqlAlchemyConversationStore(db_uri).get_conversation(sender["id"])
        assert child.project_id is None
        assert child.title == "Follow the parent"


async def test_worker_handles_unavailable_source_project(
    auth_client, auth_app, db_uri, monkeypatch, orchestration_environment
):
    auth_client.headers["X-Forwarded-Email"] = "alice"
    source = await _create_session_as(auth_client, "", "alice")
    await _file(auth_client, db_uri, source["id"], await _project(auth_client, "Triage"))
    # The source still points at a project the owner can no longer read.
    monkeypatch.setattr(SqlAlchemyProjectStore, "get", lambda self, pid, *, user_id: None)

    if not orchestration_environment:
        worker_id = await _start_worker(auth_client, auth_app, db_uri, monkeypatch, source)
        worker = SqlAlchemyConversationStore(db_uri).get_conversation(worker_id)
        assert worker.project_id is None
        assert worker.family_id is None
        return

    auth_client.headers.update(_bind_runner(db_uri, source["id"]))
    response = await auth_client.post(
        "/v1/sessions/orchestrated",
        headers={ORCHESTRATION_SOURCE_HEADER: source["id"]},
        json={"agent_id": source["agent_id"], "host_type": "managed"},
    )
    assert response.status_code == 404
    assert SqlAlchemyConversationStore(db_uri).get_conversation(source["id"]).family_id is None


@pytest.mark.parametrize(
    ("factory", "requested"),
    [
        (False, "other"),
        (False, "none"),
        (False, "source"),
        (False, "tool_none"),
        # With Factory available, only a project other than the source's takes a new path.
        (True, "other"),
        (True, "none"),
        # The tool's null argument stays an omission with Factory available.
        (True, "tool_none"),
    ],
)
async def test_a_project_named_in_the_request_wins_over_the_source_project(
    auth_client, auth_app, db_uri, monkeypatch, requested, orchestration_environment, factory
):
    auth_client.headers["X-Forwarded-Email"] = "alice"
    source = await _create_session_as(auth_client, "", "alice")
    triage = await _project(auth_client, "Triage")
    await _file(auth_client, db_uri, source["id"], triage)
    other = await _project(auth_client, "Elsewhere")
    project_id = {"other": other, "none": None, "source": triage, "tool_none": None}[requested]

    if factory:
        flags = (
            "sibling_sessions,factory"
            if orchestration_environment
            else "-sibling_sessions,factory"
        )
        auth_app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": flags})

    placement = {"tool_args" if requested == "tool_none" else "body": {"project_id": project_id}}
    worker_id = await _start_worker(
        auth_client, auth_app, db_uri, monkeypatch, source, **placement
    )

    worker = SqlAlchemyConversationStore(db_uri).get_conversation(worker_id)
    # The tool's existing null argument means omission; the raw route preserves explicit null.
    assert worker.project_id == (triage if requested == "tool_none" else project_id)
    # Only the source's own project keeps the worker in the source's family.
    nested = orchestration_environment and requested in {"source", "tool_none"}
    assert worker.family_id == (source["id"] if nested else None)


@_NESTED_ONLY
@pytest.mark.parametrize(
    "mode,destination",
    [
        ("off", "other"),
        ("off", "none"),
        ("ordinary", "other"),
        ("ordinary", "none"),
        ("factory_parent", "other"),
        ("factory_parent", "none"),
        ("factory_destination", "other"),
    ],
)
async def test_unfiled_runner_can_choose_an_ordinary_childs_project(
    auth_client, auth_app, db_uri, mode, destination
):
    auth_client.headers["X-Forwarded-Email"] = "alice"
    source = await _create_session_as(auth_client, "", "alice")
    parent = await _create_session_as(auth_client, "", "alice")
    parent_project = await _project(auth_client, "Parent project")
    other_project = await _project(auth_client, "Other project")
    store = SqlAlchemyConversationStore(db_uri)
    store.set_conversation_project(parent["id"], parent_project)
    if mode in {"factory_parent", "factory_destination"}:
        SqlAlchemyFactorySettingsStore(db_uri).update(
            parent_project if mode == "factory_parent" else other_project,
            actor_user_id="alice",
            changes={"enabled": True},
        )
    auth_client.headers.update(_bind_runner(db_uri, source["id"]))
    assert ORCHESTRATION_SOURCE_HEADER not in auth_client.headers
    auth_app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "sibling_sessions" + (",factory" if mode != "off" else "")}
    )
    project_id = other_project if destination == "other" else None
    response = await auth_client.post(
        "/v1/sessions",
        json={
            "agent_id": source["agent_id"],
            "parent_session_id": parent["id"],
            "project_id": project_id,
        },
    )
    refused = mode in {"factory_parent", "factory_destination"}
    assert response.status_code == (403 if refused else 201), response.text
    if refused:
        assert store.list_child_conversation_ids_page(parent["id"], limit=1) == []
    else:
        child = store.get_conversation(response.json()["id"])
        assert child.parent_conversation_id == parent["id"]
        assert child.project_id == project_id
    assert store.get_conversation(source["id"]).project_id is None
    assert store.get_conversation(parent["id"]).project_id == parent_project


@pytest.mark.parametrize(
    ("automation_project", "is_run", "expected_project"),
    [
        pytest.param("moved", True, "moved", id="moved"),
        pytest.param("poller", True, "poller", id="unchanged"),
        pytest.param(None, True, None, id="cleared"),
        # A session the automation no longer runs in keeps filing workers beside it.
        pytest.param("moved", False, "poller", id="not-its-run"),
    ],
)
async def test_an_automation_run_files_workers_in_the_automations_current_project(
    auth_client,
    auth_app,
    db_uri,
    monkeypatch,
    automation_project,
    is_run,
    expected_project,
    orchestration_environment,
):
    auth_client.headers["X-Forwarded-Email"] = "alice"
    poller = await _create_session_as(auth_client, "", "alice")
    projects = {
        "poller": await _project(auth_client, "Automation V1"),
        "moved": await _project(auth_client, "Automation V2"),
        None: None,
    }
    await _file(auth_client, db_uri, poller["id"], projects["poller"])
    schedules = SqlAlchemyScheduledTaskStore(db_uri)
    task = schedules.create(
        scheduled_task_id=uuid.uuid4().hex,
        name="PR Review",
        prompt="Start a session for each new pull request",
        rrule="FREQ=HOURLY",
        user_id="alice",
        agent_id=poller["agent_id"],
        timezone="UTC",
        session_mode="continue" if is_run else "new",
        session_id=poller["id"] if is_run else None,
        project_id=projects[automation_project],
    )
    SqlAlchemyConversationStore(db_uri).set_labels(
        poller["id"], {SCHEDULED_TASK_ORIGIN_LABEL_KEY: task.id}
    )
    monkeypatch.setattr(auth_app.state, "scheduled_task_store", schedules, raising=False)

    worker_id = await _start_worker(auth_client, auth_app, db_uri, monkeypatch, poller)

    worker = SqlAlchemyConversationStore(db_uri).get_conversation(worker_id)
    assert worker.project_id == projects[expected_project]
    nested = orchestration_environment and expected_project == "poller"
    assert worker.family_id == (poller["id"] if nested else None)


@_NESTED_ONLY
async def test_a_client_sibling_keeps_its_source_project(auth_client, db_uri):
    auth_client.headers["X-Forwarded-Email"] = "alice"
    source = await _create_session_as(auth_client, "", "alice")
    await _file(auth_client, db_uri, source["id"], await _project(auth_client, "Triage"))
    other = await _project(auth_client, "Elsewhere")

    response = await auth_client.post(
        "/v1/sessions",
        json={
            "agent_id": source["agent_id"],
            "sibling_source_id": source["id"],
            "project_id": other,
        },
    )

    assert response.status_code == 400, response.text
    assert "stay in their source session's project" in response.json()["error"]["message"]
    assert SqlAlchemyConversationStore(db_uri).get_conversation(source["id"]).family_id is None


@_NESTED_ONLY
async def test_another_project_keeps_the_destination_policy(auth_client, auth_app, db_uri):
    from omnigent.server.sharing_settings import SiblingSessionDestinations

    auth_client.headers["X-Forwarded-Email"] = "alice"
    source = await _create_session_as(auth_client, "", "alice")
    other = await _project(auth_client, "Elsewhere")
    auth_app.state.sibling_session_destinations = lambda: SiblingSessionDestinations.CURRENT_HOST
    auth_client.headers.update(_bind_runner(db_uri, source["id"]))
    store = SqlAlchemyConversationStore(db_uri)
    before = {session.id for session in store.list_conversations().data}

    response = await auth_client.post(
        "/v1/sessions/orchestrated",
        headers={ORCHESTRATION_SOURCE_HEADER: source["id"]},
        json={"agent_id": source["agent_id"], "host_type": "managed", "project_id": other},
    )

    assert response.status_code == 403, response.text
    assert "limited to the current host" in response.json()["error"]["message"]
    assert {session.id for session in store.list_conversations().data} == before


@pytest.mark.parametrize("by_id", [False, True])
async def test_the_tool_files_a_worker_in_a_named_project_without_its_defaults(
    auth_client, auth_app, db_uri, monkeypatch, by_id
):
    auth_client.headers["X-Forwarded-Email"] = "alice"
    source = await _create_session_as(auth_client, "", "alice")
    await _file(auth_client, db_uri, source["id"], await _project(auth_client, "Triage"))
    other_agent = (await _create_session_as(auth_client, "", "alice"))["agent_id"]
    named = await _project(
        auth_client,
        "Elsewhere",
        {"agent_id": other_agent, **_DEFAULTS_THAT_WOULD_CHANGE_THE_WORKER},
    )

    if by_id:
        from omnigent.server.feature_flags import Feature, FeatureFlags

        auth_app.state.feature_flags = FeatureFlags(
            auth_app.state.feature_flags.enabled_features | {Feature.SCRIPTED_SESSIONS}
        )
    worker_id = await _start_worker(
        auth_client,
        auth_app,
        db_uri,
        monkeypatch,
        source,
        tool_args={"project_id": named} if by_id else {"project_name": "Elsewhere"},
    )

    worker = SqlAlchemyConversationStore(db_uri).get_conversation(worker_id)
    assert worker.project_id == named
    assert worker.family_id is None
    assert worker.agent_id == source["agent_id"]
    assert worker.workspace != "/project-default"
    assert worker.git_branch is None
    info = json.loads(
        await execute_tool(
            tool_name="sys_session_get_info",
            arguments=json.dumps({"session_id": worker_id}),
            server_client=auth_client,
            conversation_id=source["id"],
        )
    )
    assert info["project_id"] == named
    assert info["project_name"] == "Elsewhere"


async def test_a_name_only_another_user_has_gets_a_new_project(
    auth_client, auth_app, db_uri, monkeypatch
):
    auth_client.headers["X-Forwarded-Email"] = "bob"
    await _create_session_as(auth_client, "", "bob")
    bobs_project = await _project(auth_client, "Bob's work")
    auth_client.headers["X-Forwarded-Email"] = "alice"
    source = await _create_session_as(auth_client, "", "alice")

    worker_id = await _start_worker(
        auth_client,
        auth_app,
        db_uri,
        monkeypatch,
        source,
        tool_args={"project_name": "Bob's work"},
    )

    worker = SqlAlchemyConversationStore(db_uri).get_conversation(worker_id)
    assert worker.project_id not in (None, bobs_project)
    alices = SqlAlchemyProjectStore(db_uri).get(worker.project_id, user_id="alice")
    assert alices is not None and alices.name == "Bob's work"


async def test_same_host_worker_in_a_named_project_starts_no_worktree(
    auth_client, auth_app, db_uri, monkeypatch
):
    from omnigent.host.frames import HostLaunchRunnerFrame, HostStatFrame, decode_host_frame
    from tests.server.integration.test_sessions_permissions import _register_online_host

    auth_client.headers["X-Forwarded-Email"] = "alice"
    source = await _create_session_as(auth_client, "", "alice")
    host_id = "a" * 32
    _register_online_host(auth_app, host_id, "alice")
    store = SqlAlchemyConversationStore(db_uri)
    store.set_host_id(source["id"], host_id, workspace="/original")
    named = await _project(auth_client, "Elsewhere", _DEFAULTS_THAT_WOULD_CHANGE_THE_WORKER)

    def answer_host(connection, payload):
        frame = decode_host_frame(payload)
        if isinstance(frame, HostStatFrame):
            connection.pending_stats[frame.request_id].set_result(
                {"status": "ok", "exists": True, "type": "directory", "canonical_path": frame.path}
            )
        elif isinstance(frame, HostLaunchRunnerFrame):
            connection.pending_launches[frame.request_id].set_result({"status": "launched"})
        else:
            pytest.fail(f"Unexpected host frame: {frame}")

    monkeypatch.setattr(auth_app.state.host_registry, "send_text", answer_host)
    auth_client.headers.update(_bind_runner(db_uri, source["id"]))
    _stub_late_runner_bind(monkeypatch)
    result = json.loads(
        await execute_tool(
            tool_name="sys_session_create",
            arguments=json.dumps(
                {
                    "agent_id": source["agent_id"],
                    "placement": "same_host",
                    "project_name": "Elsewhere",
                }
            ),
            server_client=auth_client,
            conversation_id=source["id"],
        )
    )

    assert "error" not in result, result
    worker = store.get_conversation(result["conversation_id"])
    assert worker.project_id == named
    assert worker.workspace == "/original"
    assert worker.git_branch is None


@_NESTED_ONLY
async def test_the_tool_nests_a_worker_named_into_its_source_project(
    auth_client, auth_app, db_uri, monkeypatch
):
    auth_client.headers["X-Forwarded-Email"] = "alice"
    source = await _create_session_as(auth_client, "", "alice")
    triage = await _project(auth_client, "Triage")
    await _file(auth_client, db_uri, source["id"], triage)

    worker_id = await _start_worker(
        auth_client, auth_app, db_uri, monkeypatch, source, tool_args={"project_name": "Triage"}
    )

    worker = SqlAlchemyConversationStore(db_uri).get_conversation(worker_id)
    assert worker.project_id == triage
    assert worker.family_id == source["id"]


# The project tools do not depend on the sibling-sessions environment.
_ONE_ENVIRONMENT = _NESTED_ONLY


@pytest.fixture
async def peers(auth_client, db_uri, monkeypatch):
    source = await _create_session_as(auth_client, "", "alice")
    target = await _create_session_as(auth_client, "", "alice")
    auth_client.headers.update(
        {"X-Forwarded-Email": "alice", **_bind_runner(db_uri, source["id"])}
    )
    return source, target, _stub_late_runner_bind(monkeypatch)


async def _project_tool(client, source, tool_name, **arguments):
    return json.loads(
        await execute_tool(
            tool_name=tool_name,
            arguments=json.dumps(arguments),
            server_client=client,
            conversation_id=source["id"],
        )
    )


@_ONE_ENVIRONMENT
@pytest.mark.parametrize("factory", [False, True])
async def test_project_tools_list_and_file_running_sessions(
    auth_app, auth_client, peers, db_uri, factory
):
    if factory:
        auth_app.state.feature_flags = resolve_feature_flags(
            {"OMNIGENT_FEATURES": "sibling_sessions,factory"}
        )
    source, target, captured = peers
    store = SqlAlchemyConversationStore(db_uri)
    existing_id = await _project(auth_client, "Release prep")
    store.set_labels(target["id"], {"omni_project": "Legacy folder"})
    captured.clear()

    listed = await _project_tool(auth_client, source, "sys_project_list")
    assert {"name": "Release prep", "id": existing_id} in listed["projects"]
    rows = {row["session_id"]: row for row in listed["sessions"]}
    assert rows[source["id"]]["project"] is None and rows[source["id"]]["this_session"]
    assert rows[target["id"]]["project"] is None

    # The calling session is mid-turn; filing it must not touch the turn.
    store.set_session_live_status(source["id"], "running")
    for session_id in (source["id"], target["id"]):
        updated = await _project_tool(
            auth_client,
            source,
            "sys_session_update",
            session_id=session_id,
            project="Release prep",
        )
        assert updated == {
            "session_id": session_id,
            "status": "updated",
            "project": "Release prep",
            "project_created": False,
        }
        saved = store.get_conversation(session_id)
        assert saved.project_id == existing_id
        # Filing clears the retired label, which older servers still file by.
        assert not saved.labels.get("omni_project")
    assert store.get_conversation(source["id"]).live_status == "running"
    assert not captured.get("posts")

    created = await _project_tool(
        auth_client, source, "sys_session_update", session_id=target["id"], project="Follow-ups"
    )
    assert created["project_created"] is True and created["status"] == "updated"
    filtered = await _project_tool(auth_client, source, "sys_project_list", project="Follow-ups")
    assert [row["session_id"] for row in filtered["sessions"]] == [target["id"]]
    again = await _project_tool(
        auth_client, source, "sys_session_update", session_id=target["id"], project="Follow-ups"
    )
    assert again["status"] == "unchanged"
    unfiled = await _project_tool(
        auth_client, source, "sys_session_update", session_id=target["id"], project=""
    )
    assert unfiled["status"] == "updated" and unfiled["project"] is None
    assert store.get_conversation(target["id"]).project_id is None
    if factory:
        SqlAlchemyFactorySettingsStore(db_uri).update(
            existing_id, actor_user_id="alice", changes={"enabled": True}
        )
        requests: list[httpx.Request] = []

        async def record_request(request: httpx.Request) -> None:
            requests.append(request)

        auth_client.event_hooks["request"].append(record_request)
        refused = await _project_tool(
            auth_client,
            source,
            "sys_session_update",
            session_id=source["id"],
            project="Refused move",
        )
        assert "error" in refused, refused
        created = next(
            request
            for request in requests
            if request.method == "POST" and request.url.path == "/v1/projects"
        )
        assert created.headers[PROJECT_MOVE_TARGET_HEADER] == source["id"]
        projects = (await auth_client.get("/v1/projects")).json()["data"]
        assert "Refused move" not in {project["name"] for project in projects}


@_ONE_ENVIRONMENT
async def test_project_update_refuses_sessions_it_cannot_refile(auth_client, peers, db_uri):
    source, target, _ = peers
    store = SqlAlchemyConversationStore(db_uri)
    others = await _create_session_as(auth_client, "", "bob")
    child = store.create_conversation(
        agent_id=source["agent_id"], parent_conversation_id=source["id"]
    )
    family_member = await _create_session_as(auth_client, "", "alice")
    store.add_new_sibling(target["id"], family_member["id"], user_id="alice")

    async def update(session_id: str, project: str) -> dict:
        return await _project_tool(
            auth_client, source, "sys_session_update", session_id=session_id, project=project
        )

    assert "not found" in (await update(others["id"], "Triage"))["error"]
    refused_child = await update(child.id, "Triage")
    assert (
        f"follow their parent's project; update {source['id']} instead" in refused_child["error"]
    )
    refused_member = await update(family_member["id"], "Triage")
    assert f"update {target['id']} instead" in refused_member["error"]
    assert (await update("not-a-session", "Triage"))["error"] == "invalid session ID"
    assert store.get_conversation(others["id"]).project_id is None
    assert store.get_conversation(family_member["id"]).project_id is None
    projects = (await auth_client.get("/v1/projects")).json()["data"]
    assert "Triage" not in {project["name"] for project in projects}

    read_shared = await _create_session_as(auth_client, "", "bob")
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("alice")
    permissions.grant("alice", read_shared["id"], LEVEL_READ)
    unfile = await update(read_shared["id"], "")
    assert "only the session's owner" in unfile["error"], unfile

    family = await update(target["id"], "Triage")
    assert family["status"] == "updated"
    assert store.get_conversation(family_member["id"]).project_id is not None


@_ONE_ENVIRONMENT
async def test_project_update_allows_a_source_shared_with_edit_access(
    auth_client, peers, db_uri, monkeypatch
):
    from omnigent.server.routes.sessions import routes_core

    async def launch(**_kwargs):
        return None

    monkeypatch.setattr(routes_core, "_run_managed_launch", launch)
    source, target, _ = peers
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("bob")
    permissions.grant("bob", source["id"], LEVEL_EDIT)

    listed = await _project_tool(auth_client, source, "sys_project_list")
    assert target["id"] in {row["session_id"] for row in listed["sessions"]}
    filed = await _project_tool(
        auth_client, source, "sys_session_update", session_id=target["id"], project="Shared"
    )
    assert filed["status"] == "updated", filed
    created = await _project_tool(
        auth_client,
        source,
        "sys_session_create",
        agent_id=source["agent_id"],
        placement="managed",
        project_name="Spawned",
    )
    assert "error" not in created, created
    projects = (await auth_client.get("/v1/projects")).json()["data"]
    assert {"Shared", "Spawned"} <= {project["name"] for project in projects}
    existing = await auth_client.post("/v1/projects", json={"name": "Existing"})
    assert existing.status_code == 200, existing.text
    moved = await _project_tool(
        auth_client, source, "sys_session_update", session_id=target["id"], project="Existing"
    )
    assert moved["status"] == "updated", moved
    assert (
        SqlAlchemyConversationStore(db_uri).get_conversation(target["id"]).project_id
        == existing.json()["id"]
    )
    direct = await auth_client.patch(
        f"/v1/sessions/{target['id']}",
        headers={ORCHESTRATION_SOURCE_HEADER: target["id"], RUNNER_TUNNEL_TOKEN_HEADER: "other"},
        json={"project_id": ""},
    )
    assert direct.status_code == 403 and "bound runner" in direct.text


@_ONE_ENVIRONMENT
@pytest.mark.parametrize("factory", [False, True])
async def test_organizing_tools_rename_pin_archive_and_manage_projects(
    auth_app, auth_client, peers, db_uri, monkeypatch, factory
):
    if factory:
        auth_app.state.feature_flags = resolve_feature_flags(
            {"OMNIGENT_FEATURES": "sibling_sessions,factory"}
        )
    source, target, _ = peers
    store = SqlAlchemyConversationStore(db_uri)

    async def tool(tool_name: str, /, **arguments) -> dict:
        result = await _project_tool(auth_client, source, tool_name, **arguments)
        assert "error" not in result, result
        return result

    await tool(
        "sys_session_update", session_id=target["id"], title="Quarterly report", pinned=True
    )
    assert store.get_conversation(target["id"]).title == "Quarterly report"
    pinned = await tool("sys_project_list", pinned=True)
    assert [(row["session_id"], row.get("pinned")) for row in pinned["sessions"]] == [
        (target["id"], True)
    ]
    found = await tool("sys_project_list", search="quarterly")
    assert [row["session_id"] for row in found["sessions"]] == [target["id"]]

    await tool("sys_session_update", session_id=target["id"], project="Drafts")
    renamed = await tool("sys_project_update", project="Drafts", name="Reports", icon="📊")
    assert renamed == {
        "project": "Reports",
        "status": "updated",
        "previous_name": "Drafts",
        "icon": "📊",
    }
    (project,) = (await auth_client.get("/v1/projects")).json()["data"]
    assert project["name"] == "Reports" and project["config"] == {"icon": "📊"}

    # The calling session is mid-turn; archiving another session must not touch it.
    # (Listing reconciles live status against the stubbed runner, so set it here.)
    store.set_session_live_status(source["id"], "running")
    target_child = store.create_conversation(
        agent_id=source["agent_id"], parent_conversation_id=target["id"]
    )
    source_child = store.create_conversation(
        agent_id=source["agent_id"], parent_conversation_id=source["id"]
    )
    running = (source["id"], source_child.id, target["id"], target_child.id)
    stopped: list[str] = []

    async def record_stop(session_id: str, _runner_router) -> bool:
        stopped.append(session_id)
        return True

    monkeypatch.setattr(sessions_module, "_ARCHIVE_STOP_UNDO_GRACE_S", 0.0)
    monkeypatch.setattr(orchestration, "_stop_session_via_runner", record_stop)
    for session_id in running:
        monkeypatch.setitem(sessions_common._session_status_cache, session_id, "running")
    archived = await tool("sys_session_update", session_id=target["id"], archived=True)
    assert archived["status"] == "updated"
    await asyncio.gather(*list(orchestration._detached_stop_tasks))
    # Teardown reaches the archived session and its sub-agent, never the caller's tree.
    assert sorted(stopped) == sorted([target["id"], target_child.id])
    saved = store.get_conversation(target["id"])
    assert saved.archived is True and saved.project_id == project["id"]
    assert store.get_conversation(source["id"]).live_status == "running"
    listed = await tool("sys_project_list", include_archived=True)
    rows = {row["session_id"]: row for row in listed["sessions"]}
    assert rows[target["id"]].get("archived") is True and "pinned" not in rows[target["id"]]


@_ONE_ENVIRONMENT
async def test_the_tool_archives_sub_agents_in_any_of_the_owners_trees(
    auth_client, peers, db_uri, monkeypatch
):
    source, target, _ = peers
    store = SqlAlchemyConversationStore(db_uri)
    # One sub-agent in another tree, and one of the caller's own on its runner.
    other_tree_child = store.create_conversation(
        kind="sub_agent",
        agent_id=source["agent_id"],
        parent_conversation_id=target["id"],
        title="researcher:auth",
    )
    own_child = store.create_conversation(
        kind="sub_agent",
        agent_id=source["agent_id"],
        parent_conversation_id=source["id"],
        title="Worker",
    )
    # Stopping a native side chat closes it without releasing its title.
    closed_child = store.create_conversation(
        kind="sub_agent",
        agent_id=source["agent_id"],
        parent_conversation_id=target["id"],
        title="Stopped worker",
        labels={"omnigent.closed": "true"},
    )
    children = (other_tree_child, own_child, closed_child)
    runner_id = store.get_conversation(source["id"]).runner_id
    assert runner_id
    assert store.set_runner_id(own_child.id, runner_id) is True
    stopped: list[str] = []

    async def record_stop(session_id: str, _runner_router) -> bool:
        stopped.append(session_id)
        return True

    monkeypatch.setattr(sessions_module, "_ARCHIVE_STOP_UNDO_GRACE_S", 0.0)
    monkeypatch.setattr(orchestration, "_stop_session_via_runner", record_stop)
    store.set_session_live_status(source["id"], "running")
    for session_id in (source["id"], target["id"], *(child.id for child in children)):
        monkeypatch.setitem(sessions_common._session_status_cache, session_id, "running")

    for child in children:
        result = await _project_tool(
            auth_client, source, "sys_session_update", session_id=child.id, archived=True
        )
        assert result == {
            "session_id": child.id,
            "status": "updated",
            "archived": True,
            "closed": True,
        }
    await asyncio.gather(*list(orchestration._detached_stop_tasks))
    # Only the archived sub-agents stop; their parents keep running.
    assert sorted(stopped) == sorted(child.id for child in children)
    assert store.get_conversation(source["id"]).live_status == "running"
    assert store.get_conversation(target["id"]).archived is not True
    for child in children:
        title = child.title
        saved = store.get_conversation(child.id)
        assert saved.archived is True and saved.labels["omnigent.closed"] == "true"
        assert saved.title == f"{title}:closed:{child.id}"
        shown = (await auth_client.get(f"/v1/sessions/{child.id}")).json()
        assert shown["title"] == title
        # The parent can start a new sub-agent under the freed name.
        store.create_conversation(
            kind="sub_agent",
            agent_id=source["agent_id"],
            parent_conversation_id=saved.parent_conversation_id,
            title=title,
        )

    # Snapshots hide the tombstone; archiving again must preserve the stored title.
    repeated = await _project_tool(
        auth_client, source, "sys_session_update", session_id=closed_child.id, archived=True
    )
    await asyncio.gather(*list(orchestration._detached_stop_tasks))
    assert repeated["closed"] is True and repeated["archived"] is True
    assert store.get_conversation(closed_child.id).title == (
        f"Stopped worker:closed:{closed_child.id}"
    )

    # Siblings left on the caller's runner after their parent was rebound: the
    # host-bound one owns it, so archiving it would stop the caller; it is refused.
    rebound = store.create_conversation(
        kind="sub_agent",
        agent_id=source["agent_id"],
        parent_conversation_id=target["id"],
        title="Rebound",
    )
    owner = store.create_conversation(
        kind="sub_agent",
        agent_id=source["agent_id"],
        parent_conversation_id=rebound.id,
        title="Owner",
    )
    sibling = store.create_conversation(
        kind="sub_agent",
        agent_id=source["agent_id"],
        parent_conversation_id=rebound.id,
        title="Sibling",
    )
    assert store.set_runner_id(rebound.id, "rebound-runner") is True
    store.set_host_id(owner.id, "c1b2c3d4e5f61234567890abcdef0123", workspace="/tmp/ws")
    for session_id in (owner.id, sibling.id):
        assert store.set_runner_id(session_id, runner_id) is True
    stopped.clear()
    refused = json.loads(
        await execute_tool(
            tool_name="sys_session_update",
            arguments=json.dumps({"session_id": owner.id, "archived": True}),
            server_client=auth_client,
            conversation_id=sibling.id,
        )
    )
    assert "owns the runner it runs on" in refused["error"], refused
    assert store.get_conversation(owner.id).archived is not True
    assert stopped == []


@_ONE_ENVIRONMENT
async def test_the_parent_orders_its_nested_sessions(auth_client, peers, db_uri):
    source, target, _ = peers
    store = SqlAlchemyConversationStore(db_uri)
    third = await _create_session_as(auth_client, "", "alice")
    outsider = await _create_session_as(auth_client, "", "alice")
    for member in (target, third):
        store.set_session_nest(member["id"], source["id"], user_id="alice")

    ordered = await _project_tool(
        auth_client,
        source,
        "sys_session_update",
        session_id=source["id"],
        nested_order=[third["id"], target["id"]],
    )
    assert ordered == {
        "session_id": source["id"],
        "status": "updated",
        "nested_order": [third["id"], target["id"]],
    }
    listed = await _project_tool(auth_client, source, "sys_project_list")
    rows = {row["session_id"]: row for row in listed["sessions"]}
    assert [rows[member["id"]].get("nested_position") for member in (source, third, target)] == [
        None,
        0,
        1,
    ]
    sidebar = (await auth_client.get("/v1/sessions", params={"expand_families": "true"})).json()
    positions = {row["id"]: (row.get("family") or {}).get("position") for row in sidebar["data"]}
    assert positions[third["id"]] == 0 and positions[target["id"]] == 1
    snapshot = (await auth_client.get(f"/v1/sessions/{third['id']}")).json()
    assert snapshot["family"]["position"] == 0
    # The saved place is server-owned: hidden from labels and refused as a label write.
    assert FAMILY_POSITION_LABEL_KEY not in snapshot["labels"]
    forged = await auth_client.patch(
        f"/v1/sessions/{third['id']}", json={"labels": {FAMILY_POSITION_LABEL_KEY: "9"}}
    )
    assert forged.status_code == 400, forged.text

    refused = await _project_tool(
        auth_client,
        source,
        "sys_session_update",
        session_id=source["id"],
        nested_order=[outsider["id"]],
    )
    assert "Not nested with this session" in refused["error"]
    assert store.get_conversation(third["id"]).labels[FAMILY_POSITION_LABEL_KEY] == "0"

    # A session that leaves the nest drops its place; [] clears the rest.
    store.set_session_nest(target["id"], None, user_id="alice")
    assert FAMILY_POSITION_LABEL_KEY not in store.get_conversation(target["id"]).labels
    cleared = await _project_tool(
        auth_client, source, "sys_session_update", session_id=source["id"], nested_order=[]
    )
    assert cleared["nested_order"] == []
    assert FAMILY_POSITION_LABEL_KEY not in store.get_conversation(third["id"]).labels

    auth_client.headers["X-Forwarded-Email"] = "bob"
    del auth_client.headers[RUNNER_TUNNEL_TOKEN_HEADER]
    foreign = await auth_client.put(
        f"/v1/sessions/{source['id']}/family/order", json={"session_ids": [third["id"]]}
    )
    assert foreign.status_code == 404, foreign.text


@_ONE_ENVIRONMENT
async def test_organizing_tools_allow_a_source_shared_with_edit_access(auth_client, peers, db_uri):
    source, target, _ = peers
    project_id = await _project(auth_client, "Shared folder")
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("bob")
    permissions.grant("bob", source["id"], LEVEL_EDIT)

    for name, arguments in (
        ("sys_session_update", {"session_id": target["id"], "title": "Hijacked"}),
        ("sys_session_update", {"session_id": target["id"], "pinned": True}),
        ("sys_session_update", {"session_id": target["id"], "archived": True}),
        ("sys_project_update", {"project": "Shared folder", "name": "Renamed"}),
    ):
        organized = await _project_tool(auth_client, source, name, **arguments)
        assert "error" not in organized, (name, organized)
    # The routes accept the shared source as they accept the owner's own calls.
    source_headers = {ORCHESTRATION_SOURCE_HEADER: source["id"]}
    patched = await auth_client.patch(
        f"/v1/projects/{project_id}",
        headers=source_headers,
        json={"config": {"icon": "🔥"}},
    )
    assert patched.status_code == 200, patched.text
    saved = SqlAlchemyConversationStore(db_uri).get_conversation(target["id"])
    assert saved.title == "Hijacked" and saved.archived is True
    (project,) = (await auth_client.get("/v1/projects")).json()["data"]
    assert project == {**project, "id": project_id, "name": "Renamed", "config": {"icon": "🔥"}}
    deleted = await auth_client.delete(f"/v1/projects/{project_id}", headers=source_headers)
    assert deleted.status_code == 200, deleted.text


@_ONE_ENVIRONMENT
@pytest.mark.parametrize("parent_case", ["rebound-root", "sub-agent", "sub-agent-undo"])
async def test_a_child_cannot_archive_its_parent(
    auth_client, peers, db_uri, monkeypatch, parent_case
):
    source, _, _ = peers
    store = SqlAlchemyConversationStore(db_uri)
    parent = store.get_conversation(source["id"])
    if parent_case != "rebound-root":
        parent = store.create_conversation(
            kind="sub_agent",
            agent_id=source["agent_id"],
            parent_conversation_id=source["id"],
            title="Lead",
            runner_id=parent.runner_id,
        )
    child = store.create_conversation(
        kind="sub_agent",
        agent_id=source["agent_id"],
        parent_conversation_id=parent.id,
        title="Helper",
    )
    auth_client.headers.update(_bind_runner(db_uri, child.id))
    if parent_case == "rebound-root":
        # The parent moved to another runner while the child stayed on the original.
        store.clear_runner_id(parent.id)
        assert store.set_runner_id(parent.id, "rebound-runner")

    async def archive_parent(**fields) -> dict:
        return await _project_tool(
            auth_client,
            {"id": child.id},
            "sys_session_update",
            session_id=parent.id,
            archived=True,
            **fields,
        )

    async def undo_after_snapshot(response):
        if response.request.method == "GET" and response.request.url.path == (
            f"/v1/sessions/{parent.id}"
        ):
            await response.aread()
            assert response.json()["archived"] is True
            restored = await auth_client.patch(
                f"/v1/sessions/{parent.id}", json={"archived": False}
            )
            assert restored.status_code == 200, restored.text

    with monkeypatch.context() as patch:
        if parent_case == "sub-agent-undo":
            store.update_conversation(parent.id, archived=True)
            # Undo after the read keeps source validation from masking the lineage guard.
            patch.setitem(
                auth_client.event_hooks,
                "response",
                [*auth_client.event_hooks["response"], undo_after_snapshot],
            )
        result = await archive_parent()
    assert "cannot archive a session it runs under" in result["error"], result
    unchanged = store.get_conversation(parent.id)
    assert unchanged.archived is not True and unchanged.title == parent.title
    assert unchanged.labels == parent.labels and unchanged.project_id is None
    if parent_case != "rebound-root":
        return

    existing_id = await _project(auth_client, "Existing")
    into_existing = await archive_parent(project="Existing")
    assert "a session it runs under" in into_existing["error"], into_existing
    into_new = await archive_parent(project="Brand new")
    assert "in separate calls" in into_new["error"], into_new
    unchanged = store.get_conversation(parent.id)
    assert unchanged.archived is not True and unchanged.project_id is None
    projects = (await auth_client.get("/v1/projects")).json()["data"]
    assert [project["id"] for project in projects] == [existing_id]


@_ONE_ENVIRONMENT
async def test_project_update_refuses_a_label_without_a_project_row(auth_client, peers, db_uri):
    """A retired project label cannot be promoted by updating a missing project."""
    source, target, _ = peers
    store = SqlAlchemyConversationStore(db_uri)
    store.set_labels(target["id"], {"omni_project": "Legacy folder"})
    result = await _project_tool(
        auth_client,
        source,
        "sys_project_update",
        project="Legacy folder",
        name="Field notes",
        icon="📁",
    )
    assert result["error"].startswith("no project named 'Legacy folder'")
    assert (await auth_client.get("/v1/projects")).json()["data"] == []
    saved = store.get_conversation(target["id"])
    assert saved.project_id is None
    assert saved.labels["omni_project"] == "Legacy folder"


@_ONE_ENVIRONMENT
@pytest.mark.parametrize(
    ("undone", "via"),
    [(False, "tool"), (True, "tool"), (False, "dashed-path")],
    ids=["turn-ends", "undone", "turn-ends-dashed-path"],
)
async def test_a_session_archives_itself_and_stops_once_its_turn_ends(
    auth_client, peers, db_uri, monkeypatch, undone, via
):
    source, _, _ = peers
    store = SqlAlchemyConversationStore(db_uri)
    torn_down: list[str] = []

    async def record_teardown(session_id: str, _store, _runner_router) -> list[str]:
        torn_down.append(session_id)
        return []

    monkeypatch.setattr(sessions_module, "_ARCHIVE_STOP_UNDO_GRACE_S", 0.0)
    monkeypatch.setattr(orchestration, "_SELF_ARCHIVE_TURN_POLL_S", 0.01)
    monkeypatch.setattr(sessions_module, "_best_effort_stop", record_teardown)
    # The wait has seen the turn running twice, so it is looping rather than
    # merely slow to start.
    seen_running_twice = asyncio.Event()
    running_reads = 0
    real_status = orchestration._session_status_from_cache

    def counted_status(session_id: str, *args):
        nonlocal running_reads
        status = real_status(session_id, *args)
        if session_id == source["id"] and status == "running":
            running_reads += 1
            if running_reads >= 2:
                seen_running_twice.set()
        return status

    monkeypatch.setattr(orchestration, "_session_status_from_cache", counted_status)
    # The tool call happens mid-turn.
    monkeypatch.setitem(sessions_common._session_status_cache, source["id"], "running")
    if via == "tool":
        result = await _project_tool(
            auth_client, source, "sys_session_update", session_id=source["id"], archived=True
        )
        assert result["status"] == "updated" and result["archived"] is True, result
    else:
        # The path may spell the id with dashes; the wait and the pending stop
        # still key it by the canonical id.
        response = await auth_client.patch(
            f"/v1/sessions/{uuid.UUID(source['id'])}",
            headers={ORCHESTRATION_SOURCE_HEADER: source["id"]},
            json={"archived": True},
        )
        assert response.status_code == 200, response.text
    assert store.get_conversation(source["id"]).archived is True

    await asyncio.wait_for(seen_running_twice.wait(), 5)
    assert torn_down == [] and source["id"] in orchestration._pending_archive_stops
    if undone:
        # An Undo on another replica only clears the flag; the wait ends without
        # the turn ending.
        store.update_conversation(source["id"], archived=False)
    else:
        sessions_common._session_status_cache[source["id"]] = "idle"
    await asyncio.wait_for(asyncio.gather(*list(orchestration._detached_stop_tasks)), 5)
    assert torn_down == ([] if undone else [source["id"]])
