"""Saved managed inputs dispatch normally while live gates bound recovery scan and poll load."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import threading
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from starlette.datastructures import Headers

from omnigent.db.db_models import current_workspace_id
from omnigent.entities.conversation import ErrorData, MessageData, NewConversationItem
from omnigent.entities.scheduled_task import ScheduledRunLogContext
from omnigent.harness_plugins import CLAUDE_NATIVE_CODING_AGENT, CODEX_NATIVE_CODING_AGENT
from omnigent.host.frames import HostHelloFrame
from omnigent.runtime import pending_inputs
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.feature_flags import Feature, resolve_feature_flags
from omnigent.server.managed_hosts import parse_sandbox_config
from omnigent.server.routes._sessions.helpers import _HostLaunchAttempt
from omnigent.server.routes.sessions import routes_core
from omnigent.server.scheduled.telemetry import scheduled_run_scope
from omnigent.server.schemas import SessionEventInput
from omnigent.server.startup_inputs import (
    STARTUP_LABEL,
    ManagedStartupInputs,
    StartupInputContext,
    restore_pending_inputs,
    wake_startup_worker,
)
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests._helpers.polling import poll_until_async
from tests.budgets import budget
from tests.server.helpers import (
    RecordingRunner,
    build_agent_bundle,
    create_test_agent,
    install_recording_runner,
)
from tests.server.integration.test_managed_launch_failure_teardown import (
    _Env,
)
from tests.server.integration.test_managed_launch_failure_teardown import (
    teardown_env as teardown_env,
)
from tests.server.integration.test_sessions_native_kickoff_duplicate import (
    _simulate_transcript_forwarder_echo,
)
from tests.server.integration.test_sessions_web_send_stable_id import _stub_runner

pytestmark = pytest.mark.asyncio
_TEXT = "Run the saved first message after the browser has gone."
_INPUT = {
    "type": "message",
    "data": {"role": "user", "content": [{"type": "input_text", "text": _TEXT}]},
}


@pytest.fixture
def scheduled_run_context() -> ScheduledRunLogContext:
    return ScheduledRunLogContext(
        task_id=uuid4().hex,
        run_id=uuid4().hex,
        task_workspace_id=0,
        scheduled_at=1000,
        trigger_key="schedule:1000",
        target="managed_sandbox",
        session_mode="new",
    )


@pytest.fixture
def startup_permissions(db_uri: str) -> SqlAlchemyPermissionStore:
    return SqlAlchemyPermissionStore(db_uri)


@pytest.fixture
def auth_app(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    request: pytest.FixtureRequest,
    startup_permissions: SqlAlchemyPermissionStore,
) -> FastAPI:
    """The shared auth-enabled app, with managed sandboxes configured."""
    from omnigent.server.auth import UnifiedAuthProvider

    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        permission_store=startup_permissions,
        auth_provider=UnifiedAuthProvider(
            source="header", local_single_user=getattr(request, "param", False)
        ),
        host_store=HostStore(db_uri),
        sandbox_config=parse_sandbox_config(
            {
                "provider": "modal",
                "server_url": "https://managed-test.example.com",
                "modal": {"image": "docker.io/test/omnigent-host:latest"},
            }
        ),
    )


@pytest_asyncio.fixture
async def startup_env(teardown_env: _Env, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Env]:
    tasks: set[asyncio.Task[Any]] = set()
    features = resolve_feature_flags(
        {
            "OMNIGENT_FEATURES": ",".join(
                [*teardown_env.app.state.feature_flags.enabled_names(), "saved_message_delivery"]
            )
        }
    )
    monkeypatch.setattr(teardown_env.app.state, "feature_flags", features)
    monkeypatch.setattr(teardown_env.app.state.startup_inputs, "features", features)

    async def wait_for_provisioning(**_: Any) -> None:
        task = asyncio.current_task()
        assert task is not None
        tasks.add(task)
        await asyncio.Future()

    async def relay_ready(*_: Any, **__: Any) -> None:
        pass

    monkeypatch.setattr(routes_core, "_run_managed_launch", wait_for_provisioning)
    monkeypatch.setattr("omnigent.server.routes.sessions._ensure_runner_relay_ready", relay_ready)
    yield teardown_env
    await teardown_env.app.state.startup_inputs.shutdown()
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def _create(env: _Env, *, name: str = "startup-probe", **options: Any) -> str:
    agent = await create_test_agent(env.client, name=name)
    response = await env.client.post(
        "/v1/sessions",
        json={"agent_id": agent["id"], "host_type": "managed", "initial_input": _INPUT, **options},
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def test_workflow_plan_is_available_while_managed_first_input_waits_for_host(
    startup_env: _Env,
) -> None:
    startup_env.app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "workflows"})
    saved = await startup_env.client.post(
        "/v1/workflows",
        json={
            "name": "Review changes",
            "description": "Review the local changes.",
            "steps": [
                {"id": "review", "name": "Review the diff", "goal": "Identify regressions."}
            ],
        },
    )
    assert saved.status_code == 200, saved.text
    workflow = saved.json()
    session_id = await _create(startup_env, workflow_id=workflow["id"])
    assert len(startup_env.conv_store.list_pending_inputs(session_id)) == 1
    journal = await startup_env.client.get(f"/v1/sessions/{session_id}/journal")
    assert journal.status_code == 200, journal.text
    plan = journal.json()["data"][1]
    assert plan["workflow_id"] == workflow["id"]
    assert plan["content"]["steps"] == workflow["steps"]
    assert plan["content"]["source"] == "workflow"
    runs = await startup_env.client.get(f"/v1/workflows/{workflow['id']}/runs")
    assert runs.status_code == 200, runs.text
    assert [run["session_id"] for run in runs.json()["data"]] == [session_id]


def _bind(env: _Env, session_id: str):
    env.conv_store.set_host_id(session_id, uuid4().hex, "/tmp/managed-workspace")
    return env.conv_store.list_pending_inputs(session_id)[0]


@pytest.mark.parametrize(
    "name,native",
    [
        ("startup-probe", False),
        (CLAUDE_NATIVE_CODING_AGENT.agent_name, True),
        (CODEX_NATIVE_CODING_AGENT.agent_name, True),
    ],
)
@pytest.mark.parametrize("scheduled", [False, True])
@pytest.mark.parametrize("origin", [None, "loop"])
async def test_saved_input_survives_service_recreation_and_dispatches_once(
    startup_env: _Env,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    native: bool,
    origin: str | None,
    scheduled,
    scheduled_run_context,
    caplog,
) -> None:
    caplog.set_level(logging.INFO)
    env = startup_env
    forwarded: list[dict[str, Any]] = []
    runner = _stub_runner(monkeypatch, forwarded)
    try:
        with scheduled_run_scope(scheduled_run_context if scheduled else None):
            session_id = await _create(
                env,
                name=name,
                initial_input={**_INPUT, "data": {**_INPUT["data"], "origin": origin}},
            )
        original = env.app.state.startup_inputs
        entry = env.conv_store.list_pending_inputs(session_id)[0]
        assert entry.status == "in_progress"
        assert entry.data.startup_options.scheduled_run == (
            scheduled_run_context if scheduled else None
        )
        assert not [
            r
            for r in caplog.records
            if getattr(r, "event_name", None) == "scheduled_run_prompt_sent"
        ]
        snapshot = (await env.client.get(f"/v1/sessions/{session_id}")).json()
        assert snapshot["items"] == [], "accepted input must not be seeded as history"
        assert snapshot["pending_inputs"][0]["content"] == _INPUT["data"]["content"]
        if origin is None:
            assert "origin" not in snapshot["pending_inputs"][0]
        else:
            assert snapshot["pending_inputs"][0]["origin"] == origin
        pending_id = snapshot["pending_inputs"][0]["pending_id"]
        assert not [event for event in forwarded if event.get("type") == "message"]

        entry = _bind(env, session_id)
        restarted = ManagedStartupInputs(
            env.conv_store, original.hosts, features=env.app.state.feature_flags
        )
        restarted.dispatch = original.dispatch
        await asyncio.gather(
            original._deliver(env.app, session_id, entry),
            restarted._deliver(env.app, session_id, entry),
        )
        turns = [event for event in forwarded if event.get("type") == "message"]
        assert len(turns) == 1 and _TEXT in json.dumps(turns[0])
        await restarted._deliver(env.app, session_id, entry)
        assert len([event for event in forwarded if event.get("type") == "message"]) == 1
        sent = [
            r
            for r in caplog.records
            if getattr(r, "event_name", None) == "scheduled_run_prompt_sent"
        ]
        assert len(sent) == int(scheduled)
        if scheduled:
            assert sent[0].attributes.items() >= scheduled_run_context.model_dump().items()
            assert sent[0].attributes["input_id"] == entry.id
            assert sent[0].session_id == session_id
            assert scheduled_run_context.run_id not in json.dumps(turns)

        snapshot = (await env.client.get(f"/v1/sessions/{session_id}")).json()
        if native:
            assert not [item for item in snapshot["items"] if item["type"] == "message"]
            assert snapshot["pending_inputs"][0]["pending_id"] == pending_id
            pending_inputs.reset_for_tests()
            await _simulate_transcript_forwarder_echo(env.client, session_id, _TEXT)
        snapshot = (await env.client.get(f"/v1/sessions/{session_id}")).json()
        assert len([item for item in snapshot["items"] if item["type"] == "message"]) == 1
        assert snapshot["pending_inputs"] == []
    finally:
        await runner.aclose()


@pytest.mark.parametrize("origin", [None, "loop"])
async def test_refused_delivery_retains_input_until_explicit_retry(
    startup_env: _Env,
    monkeypatch: pytest.MonkeyPatch,
    origin: str | None,
    scheduled_run_context,
    caplog,
    debug_log_rows,
) -> None:
    caplog.set_level(logging.INFO)
    env = startup_env
    with scheduled_run_scope(scheduled_run_context):
        session_id = await _create(
            env,
            initial_input={**_INPUT, "data": {**_INPUT["data"], "origin": origin}},
        )
    entry = _bind(env, session_id)
    startup = env.app.state.startup_inputs
    denied = True

    async def evaluate(*_: Any, **__: Any):
        return {"verdict": "deny", "reason": "Blocked test input"} if denied else None

    monkeypatch.setattr(
        "omnigent.server.routes.sessions.routes_events._evaluate_input_policy", evaluate
    )
    forwarded: list[dict[str, Any]] = []
    runner = _stub_runner(monkeypatch, forwarded)
    try:
        await startup._deliver(env.app, session_id, entry)
        assert env.conv_store.list_pending_inputs(session_id)[0].status == "failed"
        assert not [event for event in forwarded if event.get("type") == "message"]
        assert not [
            r
            for r in caplog.records
            if getattr(r, "event_name", None) == "scheduled_run_prompt_sent"
        ]
        [failure] = [
            r
            for r in caplog.records
            if getattr(r, "event_name", None) == "scheduled_run_stage_failed"
        ]
        assert failure.attributes["run_id"] == scheduled_run_context.run_id
        assert failure.attributes["outcome"] == "not_sent"
        assert failure.attributes["failure_stage"] == "input_policy"
        assert failure.attributes["input_id"] == entry.id
        [refused_attempt] = [
            r
            for r in caplog.records
            if getattr(r, "event_name", None) == "scheduled_run_prompt_dispatch_started"
        ]
        refused_dispatch_id = failure.attributes["dispatch_id"]
        assert refused_dispatch_id
        assert refused_attempt.attributes["dispatch_id"] == refused_dispatch_id
        assert refused_attempt.attributes["input_id"] == entry.id
        [row] = [
            row
            for row in debug_log_rows
            if row["message"].startswith("Unable to deliver saved message")
        ]
        assert row["session_id"] == session_id
        assert row["attributes"]["run_id"] == scheduled_run_context.run_id
        snapshot = (await env.client.get(f"/v1/sessions/{session_id}")).json()
        assert any(
            item["type"] == "error" and item["data"]["code"] == "startup_input_failed"
            for item in snapshot["items"]
        )
        [refused_input] = snapshot["failed_inputs"]
        assert refused_input["content"] == _INPUT["data"]["content"]
        if origin is None:
            assert "origin" not in refused_input
        else:
            assert refused_input["origin"] == origin
        assert snapshot["pending_inputs"] == []
        denied = False
        env.conv_store.set_runner_id(session_id, uuid4().hex)
        retried = await env.client.post(
            f"/v1/sessions/{session_id}/events", json={"type": "retry_session"}
        )
        assert retried.status_code == 202, retried.text
        # A retry queues the input again, so it is no longer undelivered.
        snapshot = (await env.client.get(f"/v1/sessions/{session_id}")).json()
        assert snapshot["failed_inputs"] == []
        assert [entry["pending_id"] for entry in snapshot["pending_inputs"]] == [
            refused_input["pending_id"]
        ]
        await startup._deliver(
            env.app, session_id, env.conv_store.list_pending_inputs(session_id)[0]
        )
        assert env.conv_store.list_pending_inputs(session_id) == []
        assert len([event for event in forwarded if event.get("type") == "message"]) == 1
        [sent] = [
            r
            for r in caplog.records
            if getattr(r, "event_name", None) == "scheduled_run_prompt_sent"
        ]
        [first_attempt, retry_attempt] = [
            r
            for r in caplog.records
            if getattr(r, "event_name", None) == "scheduled_run_prompt_dispatch_started"
        ]
        assert first_attempt is refused_attempt
        assert retry_attempt.attributes["input_id"] == sent.attributes["input_id"] == entry.id
        retry_dispatch_id = retry_attempt.attributes["dispatch_id"]
        assert retry_dispatch_id and retry_dispatch_id != refused_dispatch_id
        assert sent.attributes["dispatch_id"] == retry_dispatch_id
        assert sent.attributes["run_id"] == scheduled_run_context.run_id
    finally:
        await runner.aclose()


@pytest.mark.parametrize("child", [False, True], ids=["managed", "child"])
async def test_cancelled_bundled_create_finishes_only_without_parent(
    startup_env: _Env,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    child: bool,
) -> None:
    env = startup_env
    observer = SqlAlchemyConversationStore(db_uri)
    metadata = {"host_type": "managed", "initial_input": _INPUT}
    runner: RecordingRunner | None = None
    if child:
        agent = await create_test_agent(env.client)
        parent = await env.client.post("/v1/sessions", json={"agent_id": agent["id"]})
        assert parent.status_code == 201, parent.text
        parent_id = parent.json()["id"]
        observer.set_runner_id(parent_id, "parent-runner")
        metadata["parent_session_id"] = parent_id
        runner = install_recording_runner(monkeypatch)

    launched = asyncio.Event()
    launch = routes_core._run_managed_launch

    async def capture_launch(**kwargs: Any) -> None:
        launched.set()
        await launch(**kwargs)

    monkeypatch.setattr(routes_core, "_run_managed_launch", capture_launch)
    startup = env.app.state.startup_inputs
    enqueue = startup.enqueue
    saving: asyncio.Queue[str] = asyncio.Queue()
    release_save = asyncio.Event()
    interrupted = []

    async def held_enqueue(session_id: str, *args: Any, **kwargs: Any) -> Any:
        assert observer.get_conversation(session_id) is not None
        assert observer.list_pending_inputs(session_id) == []
        saving.put_nowait(session_id)
        try:
            await release_save.wait()
        except asyncio.CancelledError:
            interrupted.append(session_id)
            raise
        return await enqueue(session_id, *args, **kwargs)

    monkeypatch.setattr(startup, "enqueue", held_enqueue)
    unattended_before = routes_core._unattended_work.copy()
    request = asyncio.create_task(
        env.client.post(
            "/v1/sessions",
            data={"metadata": json.dumps(metadata)},
            files={"bundle": ("agent.tar.gz", build_agent_bundle("bundled"), "application/gzip")},
        )
    )
    try:
        session_id = await asyncio.wait_for(saving.get(), timeout=5)
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        release_save.set()
        if child:
            assert runner is not None
            assert interrupted == [session_id]
            # The stopped child is undone: removed, and dropped from its parent's runner.
            assert observer.get_conversation(session_id) is None
            assert ("DELETE", f"/v1/sessions/{session_id}") in runner.requests
            # Released through the runner it inherited, on the control path.
            assert (session_id, "parent-runner", True) in runner.lookups
            assert observer.list_pending_inputs(session_id) == []
            assert not launched.is_set()
            assert env.app.state.managed_launches.get(session_id) is None
        else:
            assert interrupted == []
            await asyncio.wait_for(launched.wait(), timeout=5)
            [pending] = observer.list_pending_inputs(session_id)
            assert pending.data.content == _INPUT["data"]["content"]
            monkeypatch.setattr(startup, "enqueue", enqueue)
            followup = await env.client.post(f"/v1/sessions/{session_id}/events", json=_INPUT)
            assert followup.status_code == 202, followup.text
            assert len(observer.list_pending_inputs(session_id)) == 2
    finally:
        release_save.set()
        request.cancel()
        await asyncio.gather(request, return_exceptions=True)
        await poll_until_async(
            lambda: not routes_core._unattended_work.difference(unattended_before), timeout_s=5
        )
        if runner is not None:
            await runner.client.aclose()
    if not child:
        assert "failed after its request was cancelled" not in caplog.text


async def test_cancelled_bundled_child_insert_is_undone(
    startup_env: _Env, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bundled child insert that commits after its request is cancelled is undone."""
    import threading

    env = startup_env
    observer = SqlAlchemyConversationStore(db_uri)
    agent = await create_test_agent(env.client)
    parent = await env.client.post("/v1/sessions", json={"agent_id": agent["id"]})
    assert parent.status_code == 201, parent.text
    parent_id = parent.json()["id"]
    observer.set_runner_id(parent_id, "parent-runner")
    runner = install_recording_runner(monkeypatch)
    inserted: list[str] = []
    stored, delivered = threading.Event(), threading.Event()
    create_from_bundle = routes_core._create_session_from_bundle

    def held_insert(*args: Any, **kwargs: Any) -> Any:
        result = create_from_bundle(*args, **kwargs)
        inserted.append(result.session_id)
        stored.set()
        # The row is committed; its result reaches the request only after the cancel.
        assert delivered.wait(5)
        return result

    monkeypatch.setattr(routes_core, "_create_session_from_bundle", held_insert)
    request = asyncio.create_task(
        env.client.post(
            "/v1/sessions",
            data={"metadata": json.dumps({"parent_session_id": parent_id})},
            files={"bundle": ("agent.tar.gz", build_agent_bundle("bundled"), "application/gzip")},
        )
    )
    try:
        assert await asyncio.to_thread(stored.wait, 5)
        request.cancel()
        delivered.set()
        with pytest.raises(asyncio.CancelledError):
            await request
    finally:
        delivered.set()
        await runner.client.aclose()
    [child_id] = inserted
    assert observer.get_conversation(child_id) is None
    assert ("DELETE", f"/v1/sessions/{child_id}") in runner.requests
    # Released through the runner it inherited, on the control path.
    assert (child_id, "parent-runner", True) in runner.lookups


async def test_cancelled_child_undo_outlasts_another_cancel(
    startup_env: _Env, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A child's request cancelled again while its create is undone still undoes all of it."""
    env = startup_env
    observer = SqlAlchemyConversationStore(db_uri)
    agent = await create_test_agent(env.client)
    parent = await env.client.post("/v1/sessions", json={"agent_id": agent["id"]})
    assert parent.status_code == 201, parent.text
    parent_id = parent.json()["id"]
    observer.set_runner_id(parent_id, "parent-runner")
    releasing, released = asyncio.Event(), asyncio.Event()

    async def held_release(runner_request: httpx.Request) -> httpx.Response:
        # Releasing the runner session is the undo's first step; deleting the session follows.
        if runner_request.method == "DELETE":
            releasing.set()
            await released.wait()
        return httpx.Response(202, json={"queued": True})

    runner = install_recording_runner(monkeypatch, held_release)
    saving: asyncio.Queue[str] = asyncio.Queue()

    async def stalled_enqueue(session_id: str, *_: Any, **__: Any) -> None:
        saving.put_nowait(session_id)
        await asyncio.Future()

    monkeypatch.setattr(env.app.state.startup_inputs, "enqueue", stalled_enqueue)
    request = asyncio.create_task(
        env.client.post(
            "/v1/sessions",
            json={
                "agent_id": agent["id"],
                "parent_session_id": parent_id,
                "host_type": "managed",
                "initial_input": _INPUT,
            },
        )
    )
    try:
        session_id = await asyncio.wait_for(saving.get(), timeout=5)
        request.cancel()
        await asyncio.wait_for(releasing.wait(), timeout=5)
        assert observer.get_conversation(session_id) is not None
        request.cancel()
        # The request waits out its undo instead of ending at the second cancel.
        await asyncio.sleep(0.2)
        assert not request.done()
        released.set()
        with pytest.raises(asyncio.CancelledError):
            await request
    finally:
        released.set()
        request.cancel()
        await asyncio.gather(request, return_exceptions=True)
        await runner.client.aclose()
    assert observer.get_conversation(session_id) is None
    assert runner.requests[-1] == ("DELETE", f"/v1/sessions/{session_id}")


async def test_cancelled_bundled_validation_leaves_no_session(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server.routes import sandbox_inference

    env = startup_env
    before = {conv.id for conv in env.conv_store.list_conversations().data}
    validating = asyncio.Event()
    prepare = sandbox_inference.prepare_create_inference

    async def held_validation(*args: Any, **kwargs: Any) -> Any:
        validating.set()
        await asyncio.Future()
        return await prepare(*args, **kwargs)

    monkeypatch.setattr(sandbox_inference, "prepare_create_inference", held_validation)
    unattended_before = routes_core._unattended_work.copy()
    request = asyncio.create_task(
        env.client.post(
            "/v1/sessions",
            data={"metadata": json.dumps({"host_type": "managed", "initial_input": _INPUT})},
            files={"bundle": ("agent.tar.gz", build_agent_bundle("bundled"), "application/gzip")},
        )
    )
    try:
        await asyncio.wait_for(validating.wait(), timeout=5)
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        assert not routes_core._unattended_work.difference(unattended_before)
        assert {conv.id for conv in env.conv_store.list_conversations().data} == before
    finally:
        request.cancel()
        await asyncio.gather(request, return_exceptions=True)


@pytest.mark.parametrize(
    ("bundled", "cancelled"), [(False, False), (True, False), (False, True), (True, True)]
)
async def test_multipart_input_keeps_attachment_in_session_namespace(
    startup_env: _Env,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    bundled: bool,
    cancelled: bool,
) -> None:
    env = startup_env
    agent = await create_test_agent(env.client)
    repositories = ["https://github.com/acme/api", "https://github.com/acme/web"]
    monkeypatch.setattr(
        type(env.app.state.sandbox_config),
        "provider_ui_capabilities",
        lambda _: {"modal": {"multi_repo": True}},
    )
    metadata = {"host_type": "managed", "initial_input": _INPUT, "workspaces": repositories}
    launches = []
    launch = routes_core._run_managed_launch

    async def capture_launch(**kwargs: Any) -> None:
        launches.append(kwargs)
        await launch(**kwargs)

    monkeypatch.setattr(routes_core, "_run_managed_launch", capture_launch)
    files = [("initial_files", ("context.txt", b"context that outlives the tab", "text/plain"))]
    if bundled:
        files.append(
            ("bundle", ("agent.tar.gz", build_agent_bundle("bundled"), "application/gzip"))
        )
    else:
        metadata["agent_id"] = agent["id"]
    create = env.client.post(
        "/v1/sessions",
        data={"metadata": json.dumps(metadata)},
        files=files,
    )
    if cancelled:
        uploading: list[str] = []
        release_upload = asyncio.Event()
        upload = env.app.state.initial_file_upload

        async def held_upload(request: Any, session_id: str, file: Any) -> dict[str, Any]:
            assert SqlAlchemyConversationStore(db_uri).get_conversation(session_id) is not None
            assert not file.file.closed
            uploading.append(session_id)
            await release_upload.wait()
            assert not file.file.closed
            return await upload(request, session_id, file)

        monkeypatch.setattr(env.app.state, "initial_file_upload", held_upload)
        unattended_before = routes_core._unattended_work.copy()
        request = asyncio.create_task(create)
        try:
            await poll_until_async(lambda: uploading, timeout_s=5)
            # The client gives up before the parsed upload is stored.
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
            [session_id] = uploading
        finally:
            release_upload.set()
            request.cancel()
            await asyncio.gather(request, return_exceptions=True)
            await poll_until_async(
                lambda: not routes_core._unattended_work.difference(unattended_before), timeout_s=5
            )
        assert "failed after its request was cancelled" not in caplog.text
    else:
        response = await create
        assert response.status_code == 201, response.text
        session_id = response.json()["session_id" if bundled else "id"]
    await poll_until_async(lambda: bool(launches), timeout_s=5)
    assert [repo.url for repo in launches[0]["repos"]] == repositories
    snapshot = (await env.client.get(f"/v1/sessions/{session_id}")).json()
    blocks = snapshot["pending_inputs"][0]["content"]
    assert blocks[1:] == _INPUT["data"]["content"]
    assert blocks[0]["type"] == "input_file" and blocks[0]["filename"] == "context.txt"
    stored = SqlAlchemyFileStore(db_uri).get(blocks[0]["file_id"], session_id=session_id)
    assert stored is not None and stored.session_id == session_id
    downloaded = await env.client.get(
        f"/v1/sessions/{session_id}/resources/files/{stored.id}/content"
    )
    assert downloaded.status_code == 200, downloaded.text
    assert downloaded.content == b"context that outlives the tab"
    forwarded: list[dict[str, Any]] = []
    runner = _stub_runner(monkeypatch, forwarded)
    try:
        await env.app.state.startup_inputs._deliver(env.app, session_id, _bind(env, session_id))
    finally:
        await runner.aclose()
    turns = [event for event in forwarded if event.get("type") == "message"]
    assert len(turns) == 1
    file_data = turns[0]["content"][0]["file_data"]
    assert base64.b64decode(file_data.split(",", 1)[1]) == b"context that outlives the tab"


@pytest.mark.parametrize(
    "options",
    [
        {"host_type": "external"},
        {"initial_items": [_INPUT]},
        {"initial_input": {"type": "interrupt", "data": {}}},
        {"initial_input": {**_INPUT, "created_by": "someone-else"}},
        {"initial_input": {"type": "message", "data": {"role": "assistant", "content": []}}},
        {"initial_input": {"type": "slash_command", "data": {"kind": "shell", "name": "x"}}},
    ],
)
async def test_invalid_startup_input_is_refused(
    startup_env: _Env, options: dict[str, Any]
) -> None:
    agent = await create_test_agent(startup_env.client)
    response = await startup_env.client.post(
        "/v1/sessions",
        json={"agent_id": agent["id"], "host_type": "managed", "initial_input": _INPUT, **options},
    )
    assert response.status_code == 422, response.text


async def test_deleting_provisioning_session_discards_saved_input(startup_env: _Env) -> None:
    env = startup_env
    session_id = await _create(env)
    assert env.conv_store.list_pending_inputs(session_id)
    response = await env.client.delete(f"/v1/sessions/{session_id}")
    assert response.status_code == 200, response.text
    assert env.conv_store.list_pending_inputs(session_id) == []


async def test_cancelled_worker_leaves_unsent_input_for_restart(startup_env: _Env) -> None:
    env = startup_env
    session_id = await _create(env)
    entry = _bind(env, session_id)
    startup = env.app.state.startup_inputs
    entered = asyncio.Event()

    async def slow_dispatch(*_: Any) -> dict[str, bool | str]:
        entered.set()
        await asyncio.Future()
        return {"queued": True}

    startup.dispatch = slow_dispatch
    delivery = asyncio.create_task(startup._deliver(env.app, session_id, entry))
    await asyncio.wait_for(entered.wait(), timeout=5)
    delivery.cancel()
    with pytest.raises(asyncio.CancelledError):
        await delivery
    assert env.conv_store.list_pending_inputs(session_id)[0].status == "in_progress"


@pytest.mark.parametrize("control", ["interrupt", "stop_session"])
async def test_stop_before_host_ready_cancels_all_saved_inputs(
    startup_env: _Env, control: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = startup_env
    session_id = await _create(env)
    startup = env.app.state.startup_inputs
    for _ in range(2):
        followup = await env.client.post(f"/v1/sessions/{session_id}/events", json=_INPUT)
        assert followup.status_code == 202, followup.text
    assert len(env.conv_store.list_pending_inputs(session_id)) == 3
    entry = env.conv_store.list_pending_inputs(session_id)[0]
    response = await env.client.post(f"/v1/sessions/{session_id}/events", json={"type": control})
    assert response.status_code == 202, response.text
    assert env.conv_store.list_pending_inputs(session_id) == []
    # SDK startup/reconnect loads this endpoint and resumes a trailing user item.
    history = await env.client.get(f"/v1/sessions/{session_id}/items")
    assert history.status_code == 200, history.text
    assert history.json()["data"] == [], "Stop must not turn queued input into recovery history"
    forwarded: list[dict[str, Any]] = []
    runner = _stub_runner(monkeypatch, forwarded)
    try:
        await startup._deliver(env.app, session_id, entry)
    finally:
        await runner.aclose()
    assert forwarded == []


@pytest.mark.parametrize("recover_during_settlement", [False, True])
async def test_stop_cancels_local_dispatch_and_clears_saved_input(
    startup_env: _Env,
    scheduled_run_context,
    caplog,
    monkeypatch: pytest.MonkeyPatch,
    recover_during_settlement: bool,
) -> None:
    caplog.set_level(logging.INFO)
    env = startup_env
    with scheduled_run_scope(scheduled_run_context):
        session_id = await _create(env)
    startup = env.app.state.startup_inputs
    entry = _bind(env, session_id)
    entered = asyncio.Event()
    stopped = asyncio.Event()

    async def dispatch(*_: Any) -> dict[str, bool | str]:
        entered.set()
        try:
            await asyncio.Future()
        finally:
            stopped.set()
        return {"queued": True}

    startup.dispatch = dispatch
    delivery = asyncio.create_task(startup._deliver(env.app, session_id, entry))
    await asyncio.wait_for(entered.wait(), timeout=5)
    settlement_entered, release_settlement = threading.Event(), threading.Event()
    settle = env.conv_store.settle_pending_inputs

    def held_settlement(session: str, *, cancel: bool = False) -> list[str]:
        if cancel:
            settlement_entered.set()
            assert release_settlement.wait(10)
        return settle(session, cancel=cancel)

    if recover_during_settlement:
        monkeypatch.setattr(env.conv_store, "settle_pending_inputs", held_settlement)
    request = asyncio.create_task(
        env.client.post(f"/v1/sessions/{session_id}/events", json={"type": "interrupt"})
    )
    try:
        if recover_during_settlement:
            await poll_until_async(settlement_entered.is_set, timeout_s=5)
            conversation = env.conv_store.get_conversation(session_id)
            assert conversation is not None and conversation.host_id is not None
            connection = _connect_host(env, conversation.host_id)
            await startup._recover_session(env.app, session_id, connection)
            assert list(startup._deliveries.values()) == [delivery]
            assert not stopped.is_set()
    finally:
        release_settlement.set()
        response = await asyncio.wait_for(request, timeout=5)
    assert response.status_code == 202, response.text
    assert stopped.is_set() and delivery.cancelled()
    assert env.conv_store.list_pending_inputs(session_id) == []

    [interrupted] = [
        r
        for r in caplog.records
        if getattr(r, "event_name", None) == "scheduled_run_prompt_dispatch_interrupted"
    ]
    assert interrupted.attributes["run_id"] == scheduled_run_context.run_id
    assert interrupted.attributes["input_id"] == entry.id
    assert interrupted.attributes["outcome"] == "not_sent"
    assert not any(
        getattr(r, "event_name", None) == "scheduled_run_prompt_sent" for r in caplog.records
    )


@pytest.mark.parametrize("committed", [False, True])
async def test_stop_joins_a_claim_before_deciding_whether_to_clear_cancellation(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch, committed: bool
) -> None:
    env = startup_env
    session_id = await _create(env)
    entry = _bind(env, session_id)
    startup = env.app.state.startup_inputs
    entered, release = threading.Event(), threading.Event()
    transition = env.conv_store.transition_pending_input

    def held_claim(*args: Any, **kwargs: Any) -> bool:
        if kwargs.get("status") == "incomplete":
            result = transition(*args, **kwargs) if committed else None
            entered.set()
            assert release.wait(10)
            if committed:
                assert result is not None
                return result
        return transition(*args, **kwargs)

    monkeypatch.setattr(env.conv_store, "transition_pending_input", held_claim)

    async def dispatch(context: StartupInputContext, session_id: str, _: Any) -> Any:
        await context.claim(env.conv_store, session_id)
        pytest.fail("A cancelled claim must not reach dispatch")

    startup.dispatch = dispatch
    delivery = asyncio.create_task(startup._deliver(env.app, session_id, entry))
    stop = None
    try:
        await poll_until_async(entered.is_set, timeout_s=5)
        stop = asyncio.create_task(startup.cancel(session_id))
        await poll_until_async(lambda: delivery.cancelling() > 0, timeout_s=5)
        await asyncio.sleep(0)
        assert not stop.done()
        release.set()
        await asyncio.wait_for(stop, timeout=5)
        assert delivery.cancelled()
        remaining = env.conv_store.list_pending_inputs(session_id)
        labels = env.conv_store.get_conversation(session_id).labels
        if committed:
            assert [item.status for item in remaining] == ["incomplete"]
            assert labels[STARTUP_LABEL] == "cancelled"
        else:
            assert remaining == [] and STARTUP_LABEL not in labels
        assert await startup.snapshot(session_id) == ([], [])
        # Expiry of the stopped claim must not create a visible retryable failure.
        await startup.shutdown()
        monkeypatch.setattr("omnigent.server.startup_inputs._RECEIPT_TIMEOUT_S", 0)
        await startup._expire_unconfirmed(session_id, entry.id, entry.id)
        assert env.conv_store.list_pending_inputs(session_id) == []
        assert await startup.snapshot(session_id) == ([], [])
    finally:
        release.set()
        for task in (delivery, stop):
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


async def test_stop_rechecks_a_claim_that_committed_after_its_initial_snapshot(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = startup_env
    session_id = await _create(env)
    entry = _bind(env, session_id)
    pending_id = pending_inputs.record(
        session_id, [{"type": "input_text", "text": _TEXT}], stable_id=entry.id
    )
    assert [item["pending_id"] for item in pending_inputs.snapshot_for(session_id)] == [pending_id]
    settle = env.conv_store.settle_pending_inputs
    late_inputs: list[str] = []

    def claim_before_cleanup(session: str, *, cancel: bool = False) -> list[str]:
        if cancel:
            assert env.conv_store.transition_pending_input(
                session, entry.id, expected="in_progress", status="incomplete"
            )
            late = env.conv_store.append(
                session,
                [
                    NewConversationItem(
                        type="message",
                        response_id=entry.response_id,
                        status="in_progress",
                        stable_id=uuid4().hex,
                        data=MessageData(
                            role="user", content=[{"type": "input_text", "text": "Late input"}]
                        ),
                    )
                ],
            )[0]
            late_inputs.append(late.id)
        return settle(session, cancel=cancel)

    monkeypatch.setattr(env.conv_store, "settle_pending_inputs", claim_before_cleanup)
    startup = env.app.state.startup_inputs
    await startup.cancel(session_id)
    assert pending_inputs.snapshot_for(session_id) == []
    assert set(startup._receipt_watches) == {(current_workspace_id(), session_id, entry.id)}
    assert len(late_inputs) == 1
    assert env.conv_store.get_item(session_id, late_inputs[0]) is None
    assert [item.id for item in env.conv_store.list_pending_inputs(session_id)] == [entry.id]
    await startup._finish(session_id)
    assert env.conv_store.get_conversation(session_id).labels[STARTUP_LABEL] == "cancelled"
    assert await startup.snapshot(session_id) == ([], [])
    await startup.shutdown()
    monkeypatch.setattr("omnigent.server.startup_inputs._RECEIPT_TIMEOUT_S", 0)
    await startup._expire_unconfirmed(session_id, entry.id, pending_id)
    assert env.conv_store.list_pending_inputs(session_id) == []
    assert await startup.snapshot(session_id) == ([], [])


@pytest.mark.parametrize(
    "restart_at",
    [
        "before_handoff",
        "awaiting_receipt",
        "overdue",
        "late_receipt",
        "never_submitted",
        "two_expired",
        "missing_expiry_marker",
        "retried_withdrawn",
        "retried_missing_marker",
        "retry_during_receipt",
        "settled_before_next_stamp",
        "two_replica_retry",
        "stale_rollback_before_stamp",
        "empty_marker",
        "stale_retry",
        "flag_cycle",
        "feature_off",
    ],
)
async def test_saved_input_receipt_deadline_survives_restarts(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, restart_at: str
) -> None:
    # A real-store restart grid guards deadline drift and safe late-receipt eligibility.
    from types import SimpleNamespace

    from omnigent.server import startup_inputs
    from omnigent.server.host_registry import HostRegistry
    from omnigent.server.routes._sessions.orchestration import _persist_external_conversation_item
    from tests._helpers.statements import recorded_statements

    now = 1000.0
    sleeps: list[tuple[float, asyncio.Event]] = []

    class ReceiptClock:
        def __getattr__(self, name: str) -> Any:
            return getattr(asyncio, name)

        async def sleep(self, delay: float) -> None:
            ready = asyncio.Event()
            sleeps.append((delay, ready))
            if delay > 0:
                await ready.wait()

    monkeypatch.setattr(startup_inputs, "asyncio", ReceiptClock())
    monkeypatch.setattr(startup_inputs, "time", SimpleNamespace(time=lambda: now), raising=False)
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(labels={"omnigent.wrapper": "codex-native"})
    app = FastAPI()
    app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "saved_message_delivery" if restart_at != "feature_off" else ""}
    )
    service = ManagedStartupInputs(store, HostRegistry(), features=app.state.feature_flags)
    services = [service]
    content = [
        {"type": "input_text", "text": "first saved message"},
        {"type": "input_file", "filename": "note.txt", "file_data": "data:text/plain;base64,YQ=="},
    ]
    first = await service.enqueue(
        conv.id,
        SessionEventInput(
            type="message", data={"role": "user", "content": content, "origin": "loop"}
        ),
        user_id="sender@example.test",
        headers=Headers(),
    )
    second = await service.enqueue(
        conv.id,
        SessionEventInput(
            type="message",
            data={
                "role": "user",
                "content": [{"type": "input_text", "text": "second saved message"}],
            },
        ),
        user_id="sender@example.test",
        headers=Headers(),
        first=False,
    )

    async def restart() -> ManagedStartupInputs:
        await services[-1].shutdown()
        pending_inputs.reset_for_tests()
        recovered = ManagedStartupInputs(
            SqlAlchemyConversationStore(db_uri), HostRegistry(), features=app.state.feature_flags
        )
        services.append(recovered)
        await restore_pending_inputs(recovered.conversations, conv.id)
        return recovered

    async def receipt(
        text: str,
        source: str,
        *,
        created_by: str | None = None,
        extra_content: list[dict[str, Any]] | None = None,
        origin: str | None = None,
    ) -> None:
        current = store.get_conversation(conv.id)
        assert current is not None
        await _persist_external_conversation_item(
            conv.id,
            current,
            SessionEventInput(
                type="external_conversation_item",
                data={
                    "item_type": "message",
                    "item_data": {
                        "role": "user",
                        "content": [{"type": "input_text", "text": text}, *(extra_content or [])],
                        "origin": origin,
                    },
                    "source_id": source,
                    "response_id": "native_turn",
                },
            ),
            store,
            created_by=created_by,
            features=app.state.feature_flags,
        )

    async def check_late_lookup(text: str, expected_id: str | None) -> None:
        with recorded_statements(engines=(store._conv_engine,)) as statements:
            matched = await startup_inputs.late_native_receipt(store, conv.id, text)
        if expected_id is None:
            assert matched is None
        else:
            assert matched is not None and matched[0].id == expected_id
        # Point reads must not become a queue scan when the transcript grows.
        reads = [" ".join(statement.lower().split()) for statement in statements]
        assert not any(
            "response_id" in statement.partition(" where ")[2] or "order by" in statement
            for statement in reads
        ), reads

    try:
        if restart_at == "never_submitted":
            # An unsent failure must keep its retry and cannot donate files or authorship.
            await service.release_held_inputs(conv.id, "Launch withdrawn", move_claim=None)
            await receipt(
                "first saved message", "native:typed", created_by="terminal@example.test"
            )
            saved = store.get_item(conv.id, first.id)
            assert saved is not None and saved.status == "failed"
            [typed] = [row for row in store.list_items(conv.id).data if row.type == "message"]
            assert typed.created_by == "terminal@example.test"
            assert typed.data.content == [{"type": "input_text", "text": "first saved message"}]
            assert typed.data.origin is None
            assert pending_inputs.make_pending_id(conv.id, first.id) in [
                row["pending_id"] for row in (await service.snapshot(conv.id))[1]
            ]
            assert await service.retry(conv.id)
            assert store.get_item(conv.id, first.id).status == "in_progress"
            return
        if restart_at == "before_handoff":
            service = await restart()
            assert [row.id for row in store.list_pending_inputs(conv.id)] == [first.id, second.id]
        if restart_at == "feature_off":
            store.set_labels(
                conv.id, {startup_inputs.SENT_AT_LABEL: f"{first.id}:1000.0:{'a' * 32}"}
            )
        context = StartupInputContext(app, Headers(), first.created_by, first.id)
        with recorded_statements(engines=(store._conv_engine,)) as claim_statements:
            assert await context.claim(store, conv.id)
        if restart_at == "feature_off":
            from sqlalchemy import event

            assert not app.state.feature_flags.enabled(Feature.SAVED_MESSAGE_DELIVERY)
            assert not any("conversation_labels" in sql.lower() for sql in claim_statements)
            with recorded_statements(engines=(store._conv_engine,)) as rollback_statements:
                await context._unclaim(store, conv.id)
                assert await context.claim(store, conv.id)
            assert not any("conversation_labels" in sql.lower() for sql in rollback_statements)
            now += 700
            with recorded_statements(engines=(store._conv_engine,)) as watch_statements:
                service._watch_receipt(conv.id, first.id)
                await poll_until_async(lambda: len(sleeps) == 1, timeout_s=2)
            assert watch_statements == []
            assert sleeps[0][0] == 600.0
            label_accesses = []

            def observe_sent_label(_conn, _cursor, statement, _params, execution, _many):
                if any(
                    startup_inputs.SENT_AT_LABEL in params.values()
                    for params in execution.compiled_parameters
                ):
                    label_accesses.append(statement)

            event.listen(store._conv_engine, "before_cursor_execute", observe_sent_label)
            try:
                sleeps[0][1].set()
                await asyncio.gather(*service._receipt_watches.values())
                assert store.get_item(conv.id, first.id).status == "failed"
                await receipt(
                    "first saved message",
                    "native:flag-off",
                    created_by="terminal@example.test",
                    origin="terminal",
                )
                assert store.get_item(conv.id, first.id).status == "failed"
                with recorded_statements(engines=(store._conv_engine,)) as retry_statements:
                    assert await service.retry(conv.id)
                assert not any("conversation_labels" in sql.lower() for sql in retry_statements)
            finally:
                event.remove(store._conv_engine, "before_cursor_execute", observe_sent_label)
            assert label_accesses == []
            assert store.get_labels(conv.id, (startup_inputs.SENT_AT_LABEL,)) == {
                startup_inputs.SENT_AT_LABEL: f"{first.id}:1000.0:{'a' * 32}"
            }
            [typed] = [row for row in store.list_items(conv.id).data if row.type == "message"]
            assert typed.created_by == "terminal@example.test" and typed.data.origin == "terminal"
            return
        service._watch_receipt(conv.id, first.id)
        await poll_until_async(lambda: len(sleeps) == 1, timeout_s=2)
        if restart_at == "flag_cycle":
            # A flag-off retry must not revive an expired attempt's deadline or failure key.
            now += 600
            sleeps[-1][1].set()
            await asyncio.gather(*service._receipt_watches.values())
            assert store.get_item(conv.id, first.id).status == "failed"
            expired_stamp = store.get_labels(conv.id, (startup_inputs.SENT_AT_LABEL,))
            app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": ""})
            service = await restart()
            assert await service.retry(conv.id)
            assert await StartupInputContext(app, Headers(), first.created_by, first.id).claim(
                store, conv.id
            )
            assert store.get_labels(conv.id, (startup_inputs.SENT_AT_LABEL,)) == expired_stamp
            now += 100
            app.state.feature_flags = resolve_feature_flags(
                {"OMNIGENT_FEATURES": "saved_message_delivery"}
            )
            service = await restart()
            service._watch_receipt(conv.id, first.id)
            await poll_until_async(lambda: len(sleeps) == 2, timeout_s=2)
            assert sleeps[-1][0] == 600.0
            assert store.get_item(conv.id, first.id).status == "incomplete"
            replacement_stamp = store.get_labels(conv.id, (startup_inputs.SENT_AT_LABEL,))
            assert replacement_stamp != expired_stamp
            now += 100
            service = await restart()
            service._watch_receipt(conv.id, first.id)
            await poll_until_async(lambda: len(sleeps) == 3, timeout_s=2)
            assert sleeps[-1][0] == 500.0
            assert store.get_labels(conv.id, (startup_inputs.SENT_AT_LABEL,)) == replacement_stamp
            now += 500
            sleeps[-1][1].set()
            await asyncio.gather(*service._receipt_watches.values())
            assert store.get_item(conv.id, first.id).status == "failed"
            errors = [row for row in store.list_items(conv.id).data if row.type == "error"]
            assert len(errors) == 2 and errors[0].response_id != errors[1].response_id
            await check_late_lookup("first saved message", first.id)
            return
        if restart_at == "stale_retry":
            # A Retry stalled across another attempt must not requeue its newer failure.
            from sqlalchemy import event

            now += 600
            sleeps[-1][1].set()
            await asyncio.gather(*service._receipt_watches.values())
            entered, release = threading.Event(), threading.Event()

            def pause_retry_list(_conn, _cursor, statement, *_args):
                sql = " ".join(statement.lower().split())
                if "from conversation_items" in sql and "limit" in sql and not entered.is_set():
                    entered.set()
                    assert release.wait(10), "stale Retry was not released"

            event.listen(store._conv_engine, "before_cursor_execute", pause_retry_list)
            stalled = asyncio.create_task(service.retry(conv.id))
            try:
                assert await asyncio.to_thread(entered.wait, 10), "Retry did not pause"
                assert await service.retry(conv.id)
                assert await StartupInputContext(app, Headers(), first.created_by, first.id).claim(
                    store, conv.id
                )
                service._watch_receipt(conv.id, first.id)
                await poll_until_async(lambda: len(sleeps) == 2, timeout_s=2)
                now += 600
                sleeps[-1][1].set()
                await asyncio.gather(*service._receipt_watches.values())
                current_stamp = store.get_labels(conv.id, (startup_inputs.SENT_AT_LABEL,))
                release.set()
                assert not await stalled
                assert store.get_item(conv.id, first.id).status == "failed"
                assert store.get_labels(conv.id, (startup_inputs.SENT_AT_LABEL,)) == current_stamp
                await receipt("first saved message", "native:current-attempt")
                assert store.get_item(conv.id, first.id) is None
            finally:
                release.set()
                await asyncio.gather(stalled, return_exceptions=True)
                event.remove(store._conv_engine, "before_cursor_execute", pause_retry_list)
            return
        if restart_at == "empty_marker":
            # An empty persisted marker must not spin on insert-if-absent after recovery.
            store.set_labels(conv.id, {startup_inputs.SENT_AT_LABEL: ""})
            service = await restart()
            with recorded_statements(engines=(store._conv_engine,)) as statements:
                service._watch_receipt(conv.id, first.id)
                await asyncio.sleep(0.1)
                inserts = [sql for sql in statements if "INSERT INTO conversation_labels" in sql]
                assert not inserts, f"unpaced marker insertion attempts: {len(inserts)}"
                await poll_until_async(lambda: len(sleeps) == 2, timeout_s=2)
                assert sleeps[-1][0] == 600.0
            now += 600
            sleeps[-1][1].set()
            await asyncio.gather(*service._receipt_watches.values())
            assert store.get_item(conv.id, first.id).status == "failed"
            assert await StartupInputContext(app, Headers(), second.created_by, second.id).claim(
                store, conv.id
            )
            return
        if restart_at == "stale_rollback_before_stamp":
            # Recovery must never see a new claim carrying its rolled-back attempt's stamp.
            from sqlalchemy import event
            from sqlalchemy.orm import Session

            stamp = store.get_labels(conv.id, (startup_inputs.SENT_AT_LABEL,))[
                startup_inputs.SENT_AT_LABEL
            ]

            def fail_cleanup(_conn, _cursor, statement, _params, _execution, _many):
                if (
                    statement.lstrip().upper().startswith("SELECT")
                    and "conversation_labels" in statement
                ):
                    raise RuntimeError("cleanup read unavailable")

            event.listen(store._conv_engine, "before_cursor_execute", fail_cleanup)
            try:
                await context._unclaim(store, conv.id, sent_attempt=stamp)
            finally:
                event.remove(store._conv_engine, "before_cursor_execute", fail_cleanup)
            assert store.get_item(conv.id, first.id).status == "in_progress"
            assert (
                store.get_labels(conv.id, (startup_inputs.SENT_AT_LABEL,))[
                    startup_inputs.SENT_AT_LABEL
                ]
                == stamp
            )
            assert (
                sum(
                    "Unable to clear hand-off time" in record.getMessage()
                    for record in caplog.records
                )
                == 1
            )
            await service.shutdown()
            now += 700
            recovered = ManagedStartupInputs(
                SqlAlchemyConversationStore(db_uri),
                HostRegistry(),
                features=app.state.feature_flags,
            )
            services.append(recovered)
            entered, release = threading.Event(), threading.Event()

            def pause_after_claim(_session):
                if not entered.is_set():
                    entered.set()
                    assert release.wait(10), "new claim was not released"

            event.listen(Session, "after_commit", pause_after_claim)
            claiming = asyncio.create_task(
                StartupInputContext(app, Headers(), first.created_by, first.id).claim(
                    store, conv.id
                )
            )
            try:
                assert await asyncio.to_thread(entered.wait, 10), "new claim did not commit"
                recovered._watch_receipt(conv.id, first.id)
                await poll_until_async(
                    lambda: (
                        len(sleeps) > 1 and (sleeps[-1][0] > 0 or not recovered._receipt_watches)
                    ),
                    timeout_s=5,
                )
                assert store.get_item(conv.id, first.id).status == "incomplete"
                assert sleeps[-1][0] == 600.0
                assert (
                    store.get_labels(conv.id, (startup_inputs.SENT_AT_LABEL,))[
                        startup_inputs.SENT_AT_LABEL
                    ]
                    != stamp
                )
            finally:
                release.set()
                await claiming
                event.remove(Session, "after_commit", pause_after_claim)
            return
        if restart_at == "two_replica_retry":
            # A recovered watcher must not use an old attempt's deadline to fail a retry.
            from sqlalchemy import event

            now += 700
            recovered = ManagedStartupInputs(
                SqlAlchemyConversationStore(db_uri),
                HostRegistry(),
                features=app.state.feature_flags,
            )
            services.append(recovered)
            host_id = uuid4().hex
            store.set_host_id(conv.id, host_id, "/tmp/workspace")
            connection = recovered.hosts.register(
                host_id,
                AsyncMock(),
                HostHelloFrame(
                    version="test", frame_protocol_version=1, name="recovery", runners=[]
                ),
                owner=None,
            )
            entered, release = threading.Event(), threading.Event()

            def pause_recovered_row(_conn, _cursor, statement, _params, execution, _many):
                sql = " ".join(statement.lower().split())
                if (
                    sql.startswith("select")
                    and "from conversation_items" in sql
                    and not entered.is_set()
                    and any(
                        first.id in parameters.values()
                        for parameters in execution.compiled_parameters
                    )
                ):
                    entered.set()
                    assert release.wait(10), "recovered watcher was not released"

            event.listen(
                recovered.conversations._conv_engine, "before_cursor_execute", pause_recovered_row
            )
            try:
                assert not await recovered._recover_session(app, conv.id, connection)
                assert await asyncio.to_thread(entered.wait, 10), "recovered watcher did not pause"
                sleeps[0][1].set()
                await asyncio.gather(*service._receipt_watches.values())
                assert store.get_item(conv.id, first.id).status == "failed"
                assert await service.retry(conv.id)
                assert await StartupInputContext(app, Headers(), first.created_by, first.id).claim(
                    store, conv.id
                )
                retried_stamp = store.get_labels(conv.id, (startup_inputs.SENT_AT_LABEL,))[
                    startup_inputs.SENT_AT_LABEL
                ]
                release.set()
                await poll_until_async(
                    lambda: (
                        len(sleeps) > 1 and (sleeps[-1][0] > 0 or not recovered._receipt_watches)
                    ),
                    timeout_s=5,
                )
                assert store.get_item(conv.id, first.id).status == "incomplete"
                assert sleeps[-1][0] == 600.0
                assert (
                    store.get_labels(conv.id, (startup_inputs.SENT_AT_LABEL,))[
                        startup_inputs.SENT_AT_LABEL
                    ]
                    == retried_stamp
                )
                now += 600
                sleeps[-1][1].set()
                await asyncio.gather(*recovered._receipt_watches.values())
                assert store.get_item(conv.id, first.id).status == "failed"
                await receipt("first saved message", "native:retried-replica")
                assert store.get_item(conv.id, first.id) is None
            finally:
                release.set()
                event.remove(
                    recovered.conversations._conv_engine,
                    "before_cursor_execute",
                    pause_recovered_row,
                )
            return
        if restart_at in {"retried_withdrawn", "retried_missing_marker", "retry_during_receipt"}:
            from sqlalchemy import event

            first_stamp = store.get_labels(conv.id, (startup_inputs.SENT_AT_LABEL,))[
                startup_inputs.SENT_AT_LABEL
            ]
            sleeps[-1][1].set()
            await asyncio.gather(*service._receipt_watches.values())
            assert store.get_item(conv.id, first.id).status == "failed"
            service = await restart()
            terminal_files = [
                {
                    "type": "input_file",
                    "filename": "terminal.txt",
                    "file_data": "data:text/plain;base64,Yg==",
                }
            ]
            if restart_at == "retry_during_receipt":
                entered, release = threading.Event(), threading.Event()

                def pause_lookup(_conn, _cursor, statement, _params, execution, _many):
                    sql = " ".join(statement.lower().split())
                    if (
                        sql.startswith("select")
                        and "from conversation_items" in sql
                        and not entered.is_set()
                        and any(
                            first.id in parameters.values()
                            for parameters in execution.compiled_parameters
                        )
                    ):
                        entered.set()
                        assert release.wait(10), "late lookup was not released"

                event.listen(store._conv_engine, "before_cursor_execute", pause_lookup)
                receipt_task = asyncio.create_task(
                    receipt(
                        "[Attached: /tmp/note.txt]\nfirst saved message",
                        "native:retried",
                        created_by="terminal@example.test",
                        extra_content=terminal_files,
                        origin="terminal-source",
                    )
                )
                try:
                    assert await asyncio.to_thread(entered.wait, 10), "late lookup did not pause"
                    assert await service.retry(conv.id)
                    await service.release_held_inputs(conv.id, "Launch withdrawn", move_claim=None)
                    release.set()
                    await receipt_task
                finally:
                    release.set()
                    event.remove(store._conv_engine, "before_cursor_execute", pause_lookup)
                    await asyncio.gather(receipt_task, return_exceptions=True)
            else:
                assert await service.retry(conv.id)
            if restart_at == "retried_withdrawn":
                await service.release_held_inputs(conv.id, "Launch withdrawn", move_claim=None)
            elif restart_at == "retried_missing_marker":
                assert await StartupInputContext(app, Headers(), first.created_by, first.id).claim(
                    store, conv.id
                )
                service._watch_receipt(conv.id, first.id)
                await poll_until_async(lambda: len(sleeps) == 2, timeout_s=2)

                def fail_retry_marker(_conn, _cursor, statement, *_args):
                    if statement.lstrip().upper().startswith("INSERT INTO CONVERSATION_ITEMS"):
                        raise RuntimeError("retry marker write unavailable")

                event.listen(store._conv_engine, "before_cursor_execute", fail_retry_marker)
                try:
                    sleeps[-1][1].set()
                    with pytest.raises(RuntimeError, match="retry marker write unavailable"):
                        await asyncio.gather(*service._receipt_watches.values())
                finally:
                    event.remove(store._conv_engine, "before_cursor_execute", fail_retry_marker)
            service = await restart()
            await check_late_lookup("[Attached: /tmp/note.txt]\nfirst saved message", None)
            if restart_at != "retry_during_receipt":
                await receipt(
                    "[Attached: /tmp/note.txt]\nfirst saved message",
                    "native:retried",
                    created_by="terminal@example.test",
                )
            saved = store.get_item(conv.id, first.id)
            assert saved is not None and saved.status == "failed"
            [typed] = [row for row in store.list_items(conv.id).data if row.type == "message"]
            assert typed.created_by == "terminal@example.test"
            assert typed.data.origin == (
                "terminal-source" if restart_at == "retry_during_receipt" else None
            )
            assert typed.data.content == [
                {"type": "input_text", "text": "[Attached: /tmp/note.txt]\nfirst saved message"},
                *(terminal_files if restart_at == "retry_during_receipt" else []),
            ]
            assert pending_inputs.make_pending_id(conv.id, first.id) in [
                row["pending_id"] for row in (await service.snapshot(conv.id))[1]
            ]
            labels = store.get_labels(conv.id, (startup_inputs.SENT_AT_LABEL,))
            if restart_at != "retried_missing_marker":
                assert startup_inputs.SENT_AT_LABEL not in labels
            else:
                second_stamp = labels[startup_inputs.SENT_AT_LABEL]
                assert first_stamp.split(":")[:2] == second_stamp.split(":")[:2]
                assert first_stamp.split(":")[2] != second_stamp.split(":")[2]
            if restart_at == "retry_during_receipt":
                assert (
                    sum(
                        "Late receipt lost its delivery claim" in record.getMessage()
                        for record in caplog.records
                    )
                    == 1
                )
            return
        if restart_at == "missing_expiry_marker":
            # A crash after failure must preserve Retry without borrowing the saved identity.
            from sqlalchemy import event

            def fail_marker_write(_conn, _cursor, statement, *_args):
                if statement.lstrip().upper().startswith("INSERT INTO CONVERSATION_ITEMS"):
                    raise RuntimeError("expiry marker write unavailable")

            event.listen(store._conv_engine, "before_cursor_execute", fail_marker_write)
            try:
                now += 600
                sleeps[-1][1].set()
                with pytest.raises(RuntimeError, match="expiry marker write unavailable"):
                    await asyncio.gather(*service._receipt_watches.values())
            finally:
                event.remove(store._conv_engine, "before_cursor_execute", fail_marker_write)
            service = await restart()
            await check_late_lookup("[Attached: /tmp/note.txt]\nfirst saved message", None)
            await receipt(
                "[Attached: /tmp/note.txt]\nfirst saved message",
                "native:typed",
                created_by="terminal@example.test",
            )
            assert store.get_item(conv.id, first.id).status == "failed"
            [typed] = [row for row in store.list_items(conv.id).data if row.type == "message"]
            assert typed.created_by == "terminal@example.test"
            assert typed.data.origin is None
            assert not any(block["type"] == "input_file" for block in typed.data.content)
            assert pending_inputs.make_pending_id(conv.id, first.id) in [
                row["pending_id"] for row in (await service.snapshot(conv.id))[1]
            ]
            return
        if restart_at in {"late_receipt", "two_expired", "settled_before_next_stamp"}:
            now += 600
            sleeps[-1][1].set()
            await asyncio.gather(*service._receipt_watches.values())
            assert store.get_item(conv.id, first.id).status == "failed"
            service = await restart()
            if restart_at == "two_expired":
                # A newer hand-off fences old echoes even when both inputs expired.
                assert await StartupInputContext(
                    app, Headers(), second.created_by, second.id
                ).claim(store, conv.id)
                service._watch_receipt(conv.id, second.id)
                await poll_until_async(lambda: len(sleeps) == 2, timeout_s=2)
                now += 600
                sleeps[-1][1].set()
                await asyncio.gather(*service._receipt_watches.values())
                service = await restart()
                await check_late_lookup("[Attached: /tmp/note.txt]\nfirst saved message", None)
                await receipt(
                    "[Attached: /tmp/note.txt]\nfirst saved message",
                    "native:first",
                    created_by="terminal@example.test",
                )
                assert store.get_item(conv.id, first.id).status == "failed"
                assert store.get_item(conv.id, second.id).status == "failed"
                await check_late_lookup("second saved message", second.id)
                await receipt("second saved message", "native:second")
                assert store.get_item(conv.id, first.id).status == "failed"
                assert store.get_item(conv.id, second.id) is None
                messages = [
                    row
                    for row in store.list_items(conv.id, order="asc").data
                    if row.type == "message"
                ]
                assert {row.data.content[0]["text"]: row.created_by for row in messages} == {
                    "[Attached: /tmp/note.txt]\nfirst saved message": "terminal@example.test",
                    "second saved message": "sender@example.test",
                }
                assert all(row.data.origin is None for row in messages)
                assert all(
                    block["type"] != "input_file" for row in messages for block in row.data.content
                )
                assert [row["pending_id"] for row in (await service.snapshot(conv.id))[1]] == [
                    pending_inputs.make_pending_id(conv.id, first.id)
                ]
                return
            for _ in range(2):
                await receipt("[Attached: /tmp/note.txt]\nfirst   saved message", "native:first")
            assert store.get_item(conv.id, first.id) is None
            assert store.get_item(conv.id, second.id).status == "in_progress"
            [delivered] = [row for row in store.list_items(conv.id).data if row.type == "message"]
            assert delivered.id != first.id
            assert delivered.created_by == "sender@example.test"
            assert delivered.data.origin == "loop"
            assert delivered.data.content[0] == content[-1]
            assert store.get_labels(conv.id, (startup_inputs.SENT_AT_LABEL,)) == {
                startup_inputs.SENT_AT_LABEL: delivered.id
            }
            sleep_count = len(sleeps)
            await service._expire_unconfirmed(
                conv.id, first.id, pending_inputs.make_pending_id(conv.id, first.id)
            )
            assert len(sleeps) == sleep_count
            if restart_at == "settled_before_next_stamp":
                # A stop between claim and stamp must not let an older receipt jam the queue.
                third = await service.enqueue(
                    conv.id,
                    SessionEventInput(
                        type="message",
                        data={
                            "role": "user",
                            "content": [{"type": "input_text", "text": "third saved message"}],
                        },
                    ),
                    user_id="sender@example.test",
                    headers=Headers(),
                    first=False,
                )
                assert store.transition_pending_input(
                    conv.id, second.id, expected="in_progress", status="incomplete"
                )
                now += 120
                service = await restart()
                service._watch_receipt(conv.id, second.id)
                await poll_until_async(
                    lambda: len(sleeps) == sleep_count + 1 or not service._receipt_watches,
                    timeout_s=2,
                )
                assert len(sleeps) == sleep_count + 1
                assert sleeps[-1][0] == 600.0
                assert store.get_item(conv.id, second.id).status == "incomplete"
                assert store.get_labels(conv.id, (startup_inputs.SENT_AT_LABEL,)) == {
                    startup_inputs.SENT_AT_LABEL: delivered.id
                }
                now += 600
                sleeps[-1][1].set()
                await asyncio.gather(*service._receipt_watches.values())
                queued, failed = await service.snapshot(conv.id)
                assert [row["pending_id"] for row in failed] == [
                    pending_inputs.make_pending_id(conv.id, second.id)
                ]
                assert [row["pending_id"] for row in queued] == [
                    pending_inputs.make_pending_id(conv.id, third.id)
                ]
                assert await StartupInputContext(app, Headers(), third.created_by, third.id).claim(
                    store, conv.id
                )
                await restore_pending_inputs(store, conv.id)
                await receipt("third saved message", "native:third")
                assert store.get_item(conv.id, third.id) is None
                assert store.get_item(conv.id, second.id).status == "failed"
                messages = [
                    row
                    for row in store.list_items(conv.id, order="asc").data
                    if row.type == "message"
                ]
                assert [
                    next(
                        block["text"]
                        for block in row.data.content
                        if block["type"] == "input_text"
                    )
                    for row in messages
                ] == ["[Attached: /tmp/note.txt]\nfirst   saved message", "third saved message"]
                return
            assert (await service.snapshot(conv.id))[1] == []
            return

        now += 700 if restart_at == "overdue" else 240
        service = await restart()
        assert not await StartupInputContext(app, Headers(), first.created_by, first.id).claim(
            store, conv.id
        )
        service._watch_receipt(conv.id, first.id)
        await poll_until_async(lambda: len(sleeps) == 2, timeout_s=2)
        assert sleeps[-1][0] == pytest.approx(0 if restart_at == "overdue" else 360)
        if restart_at == "overdue":
            await asyncio.gather(*service._receipt_watches.values())
            queued, failed = await service.snapshot(conv.id)
            assert [row["pending_id"] for row in failed] == [
                pending_inputs.make_pending_id(conv.id, first.id)
            ]
            assert [row["pending_id"] for row in queued] == [
                pending_inputs.make_pending_id(conv.id, second.id)
            ]
        else:
            now += 120
            service = await restart()
            service._watch_receipt(conv.id, first.id)
            await poll_until_async(lambda: len(sleeps) == 3, timeout_s=2)
            assert sleeps[-1][0] == pytest.approx(240)
            await receipt("first saved message", "native:first")
            assert await StartupInputContext(app, Headers(), second.created_by, second.id).claim(
                store, conv.id
            )
            await restore_pending_inputs(store, conv.id)
            await receipt("second saved message", "native:second")
            messages = [
                row for row in store.list_items(conv.id, order="asc").data if row.type == "message"
            ]
            assert [
                next(block["text"] for block in row.data.content if block["type"] == "input_text")
                for row in messages
            ] == ["first saved message", "second saved message"]
            assert await service.snapshot(conv.id) == ([], [])
    finally:
        for current_service in services:
            await current_service.shutdown()


@pytest.mark.parametrize("origin", [None, "loop"])
async def test_uncertain_native_submission_is_not_retried_on_restart(
    startup_env: _Env, scheduled_run_context, caplog, origin: str | None
) -> None:
    caplog.set_level(logging.INFO)
    env = startup_env
    with scheduled_run_scope(scheduled_run_context):
        session_id = await _create(
            env,
            name=CODEX_NATIVE_CODING_AGENT.agent_name,
            initial_input={**_INPUT, "data": {**_INPUT["data"], "origin": origin}},
        )
    entry = _bind(env, session_id)
    startup = env.app.state.startup_inputs
    entered = asyncio.Event()

    async def dispatch(context: StartupInputContext, session_id: str, _: SessionEventInput):
        assert await context.claim(env.conv_store, session_id)
        entered.set()
        await asyncio.Future()
        return {"queued": True}

    startup.dispatch = dispatch
    delivery = asyncio.create_task(startup._deliver(env.app, session_id, entry))
    await asyncio.wait_for(entered.wait(), timeout=5)
    delivery.cancel()
    with pytest.raises(asyncio.CancelledError):
        await delivery
    assert env.conv_store.list_pending_inputs(session_id)[0].status == "incomplete"
    assert not [
        r for r in caplog.records if getattr(r, "event_name", None) == "scheduled_run_prompt_sent"
    ]
    [interrupted] = [
        r
        for r in caplog.records
        if getattr(r, "event_name", None) == "scheduled_run_prompt_dispatch_interrupted"
    ]
    assert interrupted.attributes["run_id"] == scheduled_run_context.run_id
    assert interrupted.attributes["outcome"] == "uncertain"
    entered.clear()
    await startup._deliver(env.app, session_id, entry)
    assert not entered.is_set()
    assert not await startup.retry(session_id)
    pending_inputs.reset_for_tests()
    await _simulate_transcript_forwarder_echo(env.client, session_id, _TEXT)
    assert env.conv_store.list_pending_inputs(session_id) == []
    history = (await env.client.get(f"/v1/sessions/{session_id}/items")).json()["data"]
    [message] = [item for item in history if item["type"] == "message"]
    assert message.get("origin") == origin


@pytest.mark.parametrize(
    "auth_app,user_id,revoke_access",
    [(False, "alice", False), (False, "alice", True), (True, "local", False)],
    indirect=["auth_app"],
    ids=["named-user", "revoked-user", "local-user"],
)
async def test_queued_input_preserves_identity_and_rechecks_access(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    startup_permissions: SqlAlchemyPermissionStore,
    monkeypatch: pytest.MonkeyPatch,
    user_id: str,
    revoke_access: bool,
) -> None:
    if user_id != "local":
        auth_client.headers["X-Forwarded-Email"] = user_id
    agent = await create_test_agent(auth_client)
    response = await auth_client.post("/v1/sessions", json={"agent_id": agent["id"]})
    assert response.status_code == 201, response.text
    session_id = response.json()["id"]
    startup = auth_app.state.startup_inputs
    startup.conversations.set_labels(session_id, {STARTUP_LABEL: "pending"})
    response = await auth_client.post(f"/v1/sessions/{session_id}/events", json=_INPUT)
    assert response.status_code == 202, response.text
    [entry] = startup.conversations.list_pending_inputs(session_id)
    if revoke_access:
        startup_permissions.revoke(user_id, session_id)
    forwarded: list[dict[str, Any]] = []
    runner = _stub_runner(monkeypatch, forwarded)
    try:
        await startup._deliver(auth_app, session_id, entry)
    finally:
        await runner.aclose()
    if revoke_access:
        assert not forwarded
        assert startup.conversations.list_pending_inputs(session_id)[0].status == "failed"
    else:
        turns = [event for event in forwarded if event.get("type") == "message"]
        assert len(turns) == 1 and _TEXT in json.dumps(turns[0])
        assert startup.conversations.list_pending_inputs(session_id) == []
        history = (await auth_client.get(f"/v1/sessions/{session_id}/items")).json()["data"]
        [message] = [item for item in history if item["type"] == "message"]
        assert message.get("created_by") == (None if user_id == "local" else user_id)
    assert entry.created_by == user_id


@pytest.mark.parametrize("with_first", [True, False])
async def test_accepts_followups_before_provisioning_and_delivers_in_order(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch, with_first: bool
) -> None:
    env = startup_env
    session_id = await _create(env, initial_input=_INPUT if with_first else None)
    texts = [_TEXT] if with_first else []
    for text in ("Second startup instruction", "Third startup instruction"):
        event = {
            "type": "message",
            "data": {
                "role": "user",
                "content": [{"type": "input_text", "text": text}],
                "stable_id": uuid4().hex,
            },
        }
        response = await env.client.post(f"/v1/sessions/{session_id}/events", json=event)
        assert response.status_code == 202, response.text
        assert response.json()["pending_id"]
        retry = await env.client.post(f"/v1/sessions/{session_id}/events", json=event)
        assert retry.json() == response.json()
        texts.append(text)
    from starlette.datastructures import Headers

    stable_id = "a" * 32
    automatic_text = "Automatic ticket activity"
    automatic = SessionEventInput(
        type="message",
        data={
            "role": "user",
            "stable_id": stable_id,
            "content": [{"type": "input_text", "text": automatic_text}],
        },
    )
    for _ in range(2):
        await env.app.state.startup_inputs.enqueue(
            session_id,
            automatic,
            user_id="local",
            headers=Headers(),
            first=False,
            automatic="ticket_update",
        )
    texts.append(automatic_text)
    pending = env.conv_store.list_pending_inputs(session_id)
    assert len(pending) == len(texts)
    assert pending[-1].id == stable_id and pending[-1].created_by == "local"
    assert pending[-1].data.startup_options.automatic == "ticket_update"
    snapshot = (await env.client.get(f"/v1/sessions/{session_id}")).json()
    assert snapshot["host_id"] is None and snapshot["runner_id"] is None
    assert [item["content"][-1]["text"] for item in snapshot["pending_inputs"]] == texts
    _bind(env, session_id)
    forwarded: list[dict[str, Any]] = []
    runner = _stub_runner(monkeypatch, forwarded)
    try:
        for item in env.conv_store.list_pending_inputs(session_id):
            await env.app.state.startup_inputs._deliver(env.app, session_id, item)
    finally:
        await runner.aclose()
    turns = [event for event in forwarded if event.get("type") == "message"]
    assert [turn["content"][-1]["text"] for turn in turns] == texts
    assert env.conv_store.list_pending_inputs(session_id) == []


async def test_native_mirror_retry_does_not_consume_next_identical_input(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = startup_env
    session_id = await _create(env, name=CODEX_NATIVE_CODING_AGENT.agent_name)
    response = await env.client.post(f"/v1/sessions/{session_id}/events", json=_INPUT)
    assert response.status_code == 202, response.text
    first = _bind(env, session_id)
    startup = env.app.state.startup_inputs
    forwarded: list[dict[str, Any]] = []
    runner = _stub_runner(monkeypatch, forwarded)

    async def echo(source: str):
        result = await env.client.post(
            f"/v1/sessions/{session_id}/events",
            json={
                "type": "external_conversation_item",
                "data": {
                    "item_type": "message",
                    "item_data": _INPUT["data"],
                    "response_id": source,
                    "source_id": source,
                },
            },
        )
        assert result.status_code == 202, result.text

    try:
        await startup._deliver(env.app, session_id, first)
        pending_inputs.reset_for_tests()
        await echo("native-first")
        [second] = env.conv_store.list_pending_inputs(session_id)
        await startup._deliver(env.app, session_id, second)
        await echo("native-first")
        assert env.conv_store.list_pending_inputs(session_id)[0].id == second.id
        pending_inputs.reset_for_tests()
        await echo("native-second")
    finally:
        await runner.aclose()
    assert env.conv_store.list_pending_inputs(session_id) == []
    assert len([event for event in forwarded if event.get("type") == "message"]) == 2
    snapshot = (await env.client.get(f"/v1/sessions/{session_id}")).json()
    assert len([item for item in snapshot["items"] if item["type"] == "message"]) == 2


async def test_saved_input_waits_while_clear_moves_the_session(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A saved input the host worker meets while ``/clear`` moves the session waits.

    It is neither run in the session being moved nor marked failed; once the
    move ends the worker delivers it on its own, exactly once.
    """
    from omnigent.server.routes._sessions import orchestration

    env = startup_env
    forwarded: list[dict[str, Any]] = []
    runner = _stub_runner(monkeypatch, forwarded)
    session_id = await _create(env)
    host_id = uuid4().hex
    saved = env.conv_store.list_pending_inputs(session_id)[0]
    env.conv_store.set_host_id(session_id, host_id, "/tmp/managed-workspace")
    env.conv_store.set_runner_id(session_id, uuid4().hex)
    _connect_host(env, host_id)
    startup = env.app.state.startup_inputs

    def turns() -> list[dict[str, Any]]:
        return [event for event in forwarded if event.get("type") == "message"]

    refused, passes = [0], [0]
    waits_out_move, recover = startup._waits_out_session_move, startup._recover_session

    async def count_refusals(*args: Any) -> bool:
        waited = await waits_out_move(*args)
        refused[0] += waited
        return waited

    async def count_passes(*args: Any) -> bool:
        passes[0] += 1
        return await recover(*args)

    monkeypatch.setattr(startup, "_waits_out_session_move", count_refusals)
    monkeypatch.setattr(startup, "_recover_session", count_passes)
    moving = orchestration._mark_session_moving(session_id)
    moving.__enter__()
    startup.host_changed(env.app, host_id)
    [(_, worker, _)] = startup._workers.values()
    try:
        # The worker keeps retrying while the move holds the session.
        await poll_until_async(lambda: refused[0] >= 3, timeout_s=10)
        [pending] = env.conv_store.list_pending_inputs(session_id)
        assert (pending.id, pending.status) == (saved.id, "in_progress")
        assert env.conv_store.list_items(session_id).data == []
        assert turns() == []

        moving.__exit__(None, None, None)
        wake_startup_worker(host_id)
        await poll_until_async(
            lambda: len(turns()) == 1 and not env.conv_store.list_pending_inputs(session_id),
            timeout_s=10,
        )
        # A full pass after the delivery finished does not deliver it again.
        delivered_at = passes[0]
        wake_startup_worker(host_id)
        await poll_until_async(lambda: passes[0] > delivered_at, timeout_s=10)
        assert len(turns()) == 1
    finally:
        if orchestration._session_is_moving(session_id):
            moving.__exit__(None, None, None)
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        await runner.aclose()


async def test_pending_input_retains_request_options_on_service_restart(startup_env: _Env) -> None:
    env = startup_env
    event = {**_INPUT, "model_override": "chosen-model", "tools": []}
    session_id = await _create(env, initial_input=event)
    item = _bind(env, session_id)
    startup = ManagedStartupInputs(
        env.conv_store, env.app.state.host_registry, features=env.app.state.feature_flags
    )
    dispatched = []

    async def dispatch(context: StartupInputContext, session_id: str, event: SessionEventInput):
        assert await context.claim(env.conv_store, session_id)
        dispatched.append(event)
        return {"queued": True}

    startup.dispatch = dispatch
    await startup._deliver(env.app, session_id, item)
    assert dispatched[0].model_override == "chosen-model"
    assert dispatched[0].tools == []
    assert "startup_options" not in dispatched[0].data


@pytest.mark.parametrize("detail", [None, "harness is not configured on this host"])
async def test_host_refusal_keeps_startup_input_without_repeated_launches(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch, detail: str | None
) -> None:
    env = startup_env
    session_id = await _create(env)
    saved = _bind(env, session_id)
    conv = env.conv_store.get_conversation(session_id)
    env.app.state.host_registry.register(
        conv.host_id,
        AsyncMock(),
        HostHelloFrame(version="test", frame_protocol_version=1, name="startup-test", runners=[]),
        owner=None,
        registered_with_managed_token=True,
    )
    launch = AsyncMock(
        return_value=_HostLaunchAttempt(
            runner_id=uuid4().hex, error_code="harness_not_configured", error=detail
        )
    )
    monkeypatch.setattr(
        "omnigent.server.routes.sessions._get_runner_client", AsyncMock(return_value=None)
    )
    monkeypatch.setattr("omnigent.server.routes.sessions._launch_runner_on_host", launch)
    startup = env.app.state.startup_inputs
    await startup._deliver(env.app, session_id, saved)
    await startup._deliver(env.app, session_id, saved)
    assert launch.await_count == 1
    [pending] = env.conv_store.list_pending_inputs(session_id)
    assert pending.id == saved.id and pending.status == "failed"
    [error] = env.conv_store.list_items(session_id).data
    assert error.data.code == "startup_input_failed"
    assert (detail or "The host refused to launch the session") in error.data.message


async def test_saved_sdk_skill_resolves_after_launch_and_replaces_pending_bubble(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = startup_env
    calls: list[tuple[str, dict[str, Any]]] = []
    meta_text = "<skill>Inspect the saved instruction and its workspace.</skill>"

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.path, json.loads(request.content)))
        if request.url.path.endswith("/skills/resolve"):
            return httpx.Response(200, json={"meta_text": meta_text})
        return httpx.Response(202, json={"queued": True})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://runner"
    ) as runner:

        async def get_runner(*_: Any, **__: Any) -> httpx.AsyncClient:
            return runner

        monkeypatch.setattr("omnigent.server.routes.sessions._get_runner_client", get_runner)
        agent = await create_test_agent(
            env.client,
            skills=[{"name": "review", "description": "Review a change", "content": meta_text}],
        )
        response = await env.client.post(
            "/v1/sessions",
            json={
                "agent_id": agent["id"],
                "host_type": "managed",
                "initial_input": {
                    "type": "slash_command",
                    "data": {
                        "kind": "skill",
                        "name": "review",
                        "arguments": "the startup flow",
                    },
                },
            },
        )
        assert response.status_code == 201, response.text
        session_id = response.json()["id"]
        saved = _bind(env, session_id)
        assert not [path for path, _ in calls if path.endswith(("/skills/resolve", "/events"))], (
            "skill resolution and delivery must wait for the host"
        )
        startup = env.app.state.startup_inputs
        await startup._deliver(env.app, session_id, saved)
        await startup._deliver(env.app, session_id, saved)

    assert len([path for path, _ in calls if path.endswith("/skills/resolve")]) == 1
    [turn] = [body for path, body in calls if path.endswith("/events")]
    assert turn["content"] == [{"type": "input_text", "text": meta_text}]
    assert env.conv_store.list_pending_inputs(session_id) == []
    items = env.conv_store.list_items(session_id).data
    [visible] = [item for item in items if item.type == "slash_command"]
    [hidden] = [item for item in items if item.type == "message"]
    assert visible.id == saved.id
    assert visible.data.name == "review" and visible.data.arguments == "the startup flow"
    assert hidden.data.is_meta and hidden.id == turn["persisted_item_id"]


def _connect_host(env: _Env, host_id: str) -> Any:
    return env.app.state.host_registry.register(
        host_id,
        AsyncMock(),
        HostHelloFrame(version="test", frame_protocol_version=1, name="startup-test", runners=[]),
        owner=None,
        registered_with_managed_token=True,
    )


def _stub_launch(
    env: _Env,
    monkeypatch: pytest.MonkeyPatch,
    *,
    error_code: str | None = None,
    error: str | None = None,
) -> AsyncMock:
    """Stand in for the host's spawn verdict; the real launch binds the runner first."""

    async def launch(conv: Any, *_: Any) -> _HostLaunchAttempt:
        runner_id = uuid4().hex
        env.conv_store.set_runner_id(conv.id, runner_id)
        return _HostLaunchAttempt(runner_id=runner_id, error_code=error_code, error=error)

    stub = AsyncMock(side_effect=launch)
    monkeypatch.setattr("omnigent.server.routes.sessions._launch_runner_on_host", stub)
    return stub


async def test_host_replica_starts_the_runner_its_launch_skipped(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A launch that bound the host on another replica left no runner; the host's replica
    starts one, then clears the session's startup state."""
    env = startup_env
    session_id = await _create(env, initial_input=None)
    host_id = uuid4().hex
    env.conv_store.set_host_id(session_id, host_id, "/tmp/managed-workspace")
    connection = _connect_host(env, host_id)
    launch = _stub_launch(env, monkeypatch)
    startup = env.app.state.startup_inputs

    assert await startup._recover_session(env.app, session_id, connection) is True
    assert launch.await_count == 1
    assert await startup._recover_session(env.app, session_id, connection) is False
    assert launch.await_count == 1
    conv = env.conv_store.get_conversation(session_id)
    assert conv is not None and STARTUP_LABEL not in conv.labels
    assert env.conv_store.list_items(session_id).data == []


async def test_refused_recovery_launch_is_reported_once(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = startup_env
    session_id = await _create(env, initial_input=None)
    host_id = uuid4().hex
    env.conv_store.set_host_id(session_id, host_id, "/tmp/managed-workspace")
    connection = _connect_host(env, host_id)
    launch = _stub_launch(
        env,
        monkeypatch,
        error_code="harness_not_configured",
        error="harness is not configured on this host",
    )
    startup = env.app.state.startup_inputs

    await startup._recover_session(env.app, session_id, connection)
    await startup._recover_session(env.app, session_id, connection)
    assert launch.await_count == 1
    [error] = env.conv_store.list_items(session_id).data
    assert isinstance(error.data, ErrorData) and error.data.code == "startup_input_failed"
    assert "harness is not configured on this host" in error.data.message


async def test_finished_startup_skips_pending_input_reads(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = startup_env
    session_id = await _create(env, initial_input=None)
    host_id = uuid4().hex
    env.conv_store.set_host_id(session_id, host_id, "/tmp/managed-workspace")
    env.conv_store.set_runner_id(session_id, uuid4().hex)
    startup = env.app.state.startup_inputs
    assert (
        await startup._recover_session(env.app, session_id, _connect_host(env, host_id)) is False
    )
    reads = AsyncMock()
    monkeypatch.setattr(env.conv_store, "list_pending_inputs", reads)
    conv = env.conv_store.get_conversation(session_id)
    assert conv is not None
    assert not await startup.accepts(conv, env.app)
    reads.assert_not_called()


async def test_host_worker_starts_the_runner_once_the_launch_binds_its_host(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The host connects before its launch binds a session; the worker keeps checking."""
    env = startup_env
    session_id = await _create(env, initial_input=None)
    host_id = uuid4().hex
    _connect_host(env, host_id)
    launch = _stub_launch(env, monkeypatch)
    startup = env.app.state.startup_inputs

    startup.host_changed(env.app, host_id)
    [(_, worker, _)] = startup._workers.values()
    try:
        await asyncio.sleep(0.5)
        assert launch.await_count == 0
        env.conv_store.set_host_id(session_id, host_id, "/tmp/managed-workspace")
        for _ in range(100):
            conv = env.conv_store.get_conversation(session_id)
            if conv is not None and STARTUP_LABEL not in conv.labels:
                break
            await asyncio.sleep(0.1)
        assert launch.await_count == 1
        assert conv is not None and STARTUP_LABEL not in conv.labels
        assert not worker.done()
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


async def test_input_saved_while_startup_finishes_is_still_delivered(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A follow-up accepted just before the label was cleared must not be stranded."""
    env = startup_env
    session_id = await _create(env, initial_input=None)
    host_id = uuid4().hex
    env.conv_store.set_host_id(session_id, host_id, "/tmp/managed-workspace")
    env.conv_store.set_runner_id(session_id, uuid4().hex)
    connection = _connect_host(env, host_id)
    startup = env.app.state.startup_inputs
    assert await startup._recover_session(env.app, session_id, connection) is False
    conv = env.conv_store.get_conversation(session_id)
    assert conv is not None and STARTUP_LABEL not in conv.labels

    saved = await startup.enqueue(
        session_id,
        SessionEventInput.model_validate(_INPUT),
        user_id=None,
        headers=Headers(),
        first=False,
    )
    conv = env.conv_store.get_conversation(session_id)
    assert conv is not None and conv.labels[STARTUP_LABEL] == "ready"
    delivered: list[str] = []

    async def deliver(_app: Any, _session_id: str, item: Any) -> None:
        delivered.append(item.id)

    monkeypatch.setattr(startup, "_deliver", deliver)
    env.conv_store.delete_label(session_id, STARTUP_LABEL)
    assert await startup._recover_session(env.app, session_id, connection) is True
    await asyncio.sleep(0)
    assert delivered == [saved.id]


async def _listed_status(env: _Env, session_id: str) -> str:
    response = await env.client.get("/v1/sessions")
    assert response.status_code == 200, response.text
    [listed] = [row for row in response.json()["data"] if row["id"] == session_id]
    return listed["status"]


async def test_failed_create_launch_is_visible_to_every_replica(
    startup_env: _Env,
) -> None:
    env = startup_env
    session_id = await _create(env)
    # Lists keep a launching sandbox session working rather than done.
    assert await _listed_status(env, session_id) == "running"
    host_id = uuid4().hex
    env.conv_store.set_host_id(session_id, host_id, "/tmp/managed-workspace")
    startup = env.app.state.startup_inputs
    await startup.record_launch_failure(session_id, "spend limit reached")
    conv = env.conv_store.get_conversation(session_id)
    assert conv is not None and conv.labels[STARTUP_LABEL] == "failed"
    # No sandbox is left to deliver the saved first input; say so in the transcript.
    [pending] = env.conv_store.list_pending_inputs(session_id)
    assert pending.status == "failed"
    [error] = env.conv_store.list_items(session_id).data
    assert isinstance(error.data, ErrorData) and "spend limit reached" in error.data.message
    assert await _listed_status(env, session_id) == "failed"
    # The snapshot keeps the undelivered message so the client can show it.
    snapshot = (await env.client.get(f"/v1/sessions/{session_id}")).json()
    assert snapshot["pending_inputs"] == []
    assert [entry["content"] for entry in snapshot["failed_inputs"]] == [_INPUT["data"]["content"]]
    # Another replica has no tracker entry for the launch.
    env.app.state.managed_launches = type(env.app.state.managed_launches)()
    assert not await startup.accepts(conv, env.app)
    assert (
        await startup._recover_session(env.app, session_id, _connect_host(env, host_id)) is False
    )


async def test_undelivered_inputs_name_the_transcript_items_around_them(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Clients place each undelivered message next to the items saved around it, not last."""
    env = startup_env
    session_id = await _create(env)
    startup = env.app.state.startup_inputs

    def append_replies(response_id: str) -> list[str]:
        saved = env.conv_store.append(
            session_id,
            [
                NewConversationItem(
                    type="message",
                    response_id=response_id,
                    data=MessageData(
                        role="assistant",
                        agent="startup-probe",
                        content=[{"type": "output_text", "text": f"Reply {index}"}],
                    ),
                )
                for index in range(21)
            ],
        )
        return [item.id for item in saved]

    earlier = append_replies("resp_earlier")
    follow_up = {
        "type": "message",
        "data": {"role": "user", "content": [{"type": "input_text", "text": "Second input"}]},
    }
    await startup.enqueue(
        session_id,
        SessionEventInput.model_validate(follow_up),
        user_id=None,
        headers=Headers(),
        first=False,
    )
    later = append_replies("resp_later")
    await startup.record_launch_failure(session_id, "spend limit reached")
    snapshot = (await env.client.get(f"/v1/sessions/{session_id}")).json()
    first, second = snapshot["failed_inputs"]
    # Each side names the nearest 20 items, skipping the other undelivered input.
    assert first["preceding_item_ids"] == []
    assert first["following_item_ids"] == earlier[:20]
    assert second["preceding_item_ids"] == earlier[::-1][:20]
    assert second["following_item_ids"] == later[:20]

    # An input resolved while its neighbors are read drops out; the read still succeeds.
    first_input, _ = env.conv_store.list_pending_inputs(session_id)
    list_items = env.conv_store.list_items
    resolved: list[str] = []

    def resolve_before_neighbor_lookup(conversation_id: str, *args: Any, **kwargs: Any) -> Any:
        if kwargs.get("after") == first_input.id and not resolved:
            assert env.conv_store.transition_pending_input(
                conversation_id, first_input.id, expected="failed", status=None
            )
            resolved.append(first_input.id)
        return list_items(conversation_id, *args, **kwargs)

    monkeypatch.setattr(env.conv_store, "list_items", resolve_before_neighbor_lookup)
    response = await env.client.get(f"/v1/sessions/{session_id}")
    assert response.status_code == 200, response.text
    assert resolved == [first_input.id]
    assert response.json()["failed_inputs"] == [second]


async def test_registration_timeout_fences_prompt_before_provider_hint(
    startup_env: _Env, db_uri: str
) -> None:
    from omnigent.server.managed_hosts import ManagedLaunchTracker
    from omnigent.server.scheduled.fire import _ClaimedRunRecorder
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
    from tests.server.helpers import FakeSandboxLauncher
    from tests.server.scheduled.test_claimed_fire import _claim, _deps, _runs
    from tests.server.test_managed_hosts import _injected_config

    env = startup_env
    session_id = await _create(env)
    [saved] = env.conv_store.list_pending_inputs(session_id)
    store = SqlAlchemyScheduledTaskStore(db_uri)
    store.configure_dispatch(True)
    claimed = _claim(store, execution_target="managed_sandbox", host_id=None, workspace=None)
    host_id = claimed.lease.run.host_id
    fake = FakeSandboxLauncher()
    env.host_store.register_managed_host(
        host_id=host_id,
        name="late-host",
        user_id="local",
        token="launch-token",
        token_expires_at=2**31 - 1,
        provider=fake.provider,
        sandbox_id="late-sandbox",
    )
    startup = env.app.state.startup_inputs
    startup.dispatch = AsyncMock(return_value={})
    tracker = ManagedLaunchTracker()
    tracker.begin(session_id)
    state = tracker.get(session_id)
    assert state is not None
    hint_started = asyncio.Event()
    release_hint = threading.Event()
    loop = asyncio.get_running_loop()

    def hint() -> str:
        loop.call_soon_threadsafe(hint_started.set)
        release_hint.wait()
        return "Inspect provider logs."

    state.host_online_failure_hint = hint

    async def launching() -> None:
        try:
            await asyncio.Future()
        finally:
            state.host_online_failure_hint = None

    launch = asyncio.create_task(launching())
    recorder = _ClaimedRunRecorder(
        _deps(
            store,
            conversation_store=env.conv_store,
            host_store=env.host_store,
            startup_inputs=startup,
            managed_launches=tracker,
            sandbox_config=_injected_config(fake),
        ),
        claimed.task,
        claimed.lease,
        registration_timeout_s=0.01,
    )
    await recorder.session_created(session_id)
    conv = env.conv_store.get_conversation(session_id)
    assert conv is not None
    failure = asyncio.create_task(recorder.hand_off_managed(conv, claimed.task, lambda *_: launch))
    try:
        await asyncio.wait_for(hint_started.wait(), 5)
        env.conv_store.set_host_id(session_id, host_id, "/tmp/workspace")
        env.conv_store.set_runner_id(session_id, uuid4().hex)
        connection = _connect_host(env, host_id)
        # A new worker and a delivery that already read the pending item both lose the claim.
        assert not await startup._recover_session(env.app, session_id, connection)
        context = StartupInputContext(env.app, Headers(), saved.created_by, saved.id)
        assert not await context.claim(env.conv_store, session_id)
        await startup._deliver(env.app, session_id, saved)
        startup.dispatch.assert_not_awaited()
        release_hint.set()
        await asyncio.wait_for(failure, 5)
    finally:
        release_hint.set()
        for task in (failure, launch):
            task.cancel()
        await asyncio.gather(failure, launch, return_exceptions=True)
    [run] = _runs(store, claimed.task)
    assert (run.status, run.error_code) == ("failed", "sandbox_registration_timeout")
    assert run.error == (
        "the sandbox did not register within 0.01 seconds — Inspect provider logs."
    )
    [error] = env.conv_store.list_items(session_id).data
    assert isinstance(error.data, ErrorData)
    assert error.data.message == f"The message could not be delivered: {run.error}"
    assert env.conv_store.list_pending_inputs(session_id)[0].status == "failed"
    assert fake.terminated == ["late-sandbox"]
    assert state.host_online_failure_hint is None


async def _session_count(env: _Env) -> int:
    response = await env.client.get("/v1/sessions")
    assert response.status_code == 200, response.text
    return len(response.json()["data"])


async def test_initial_files_without_initial_input_create_nothing(startup_env: _Env) -> None:
    env = startup_env
    agent = await create_test_agent(env.client)
    before = await _session_count(env)
    response = await env.client.post(
        "/v1/sessions",
        data={"metadata": json.dumps({"agent_id": agent["id"], "host_type": "managed"})},
        files=[("initial_files", ("context.txt", b"orphan attachment", "text/plain"))],
    )
    assert response.status_code == 400, response.text
    assert await _session_count(env) == before


async def test_failed_initial_upload_deletes_the_new_session(
    startup_env: _Env, db_uri: str
) -> None:
    env = startup_env
    agent = await create_test_agent(env.client)
    before = await _session_count(env)
    created: list[str] = []
    upload = env.app.state.initial_file_upload

    async def failing_upload(request: Any, session_id: str, file: Any) -> dict[str, Any]:
        created.append(session_id)
        await upload(request, session_id, file)
        raise RuntimeError("attachment storage is unavailable")

    env.app.state.initial_file_upload = failing_upload
    with pytest.raises(RuntimeError, match="attachment storage is unavailable"):
        await env.client.post(
            "/v1/sessions",
            data={
                "metadata": json.dumps(
                    {"agent_id": agent["id"], "host_type": "managed", "initial_input": _INPUT}
                )
            },
            files=[("initial_files", ("context.txt", b"never delivered", "text/plain"))],
        )
    assert await _session_count(env) == before
    [session_id] = created
    assert env.conv_store.get_conversation(session_id) is None
    assert SqlAlchemyFileStore(db_uri).list(session_id=session_id).data == []


async def test_crashed_create_launch_is_recorded_on_the_session(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = startup_env

    async def crash(**_: Any) -> None:
        raise RuntimeError("store unavailable")

    monkeypatch.setattr(routes_core, "_run_managed_launch", crash)
    session_id = await _create(env)
    # The failed label lands before its error item.
    for _ in range(50):
        conv = env.conv_store.get_conversation(session_id)
        items = env.conv_store.list_items(session_id).data
        if conv is not None and conv.labels.get(STARTUP_LABEL) == "failed" and items:
            break
        await asyncio.sleep(0.1)
    assert conv is not None and conv.labels.get(STARTUP_LABEL) == "failed"
    [error] = items
    assert isinstance(error.data, ErrorData) and "store unavailable" in error.data.message


async def test_launch_cancelled_at_shutdown_before_binding_fails_its_saved_input(
    startup_env: _Env,
) -> None:
    """A launch shutdown gives up on before it binds a host leaves no replica to deliver
    the saved first message, so the session reports that instead of waiting forever."""
    from omnigent.server.routes.sessions import cancel_managed_launch_tasks

    env = startup_env
    session_id = await _create(env)

    # The drain precedes the launch's five-second failure-recording window.
    await asyncio.wait_for(cancel_managed_launch_tasks(drain_s=0.2), timeout=budget(10.0))

    conv = env.conv_store.get_conversation(session_id)
    assert conv is not None and conv.labels[STARTUP_LABEL] == "failed"
    [pending] = env.conv_store.list_pending_inputs(session_id)
    assert pending.status == "failed"
    [error] = env.conv_store.list_items(session_id).data
    assert isinstance(error.data, ErrorData) and "shut down" in error.data.message


async def test_refused_input_does_not_hold_back_the_next_one(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Policy denies A; B behind it is still delivered, and retrying A doesn't replay B."""
    env = startup_env
    session_id = await _create(env)
    host_id = uuid4().hex
    env.conv_store.set_host_id(session_id, host_id, "/tmp/managed-workspace")
    env.conv_store.set_runner_id(session_id, uuid4().hex)
    connection = _connect_host(env, host_id)
    startup = env.app.state.startup_inputs
    first = env.conv_store.list_pending_inputs(session_id)[0]
    follow_up = {
        "type": "message",
        "data": {"role": "user", "content": [{"type": "input_text", "text": "Second input"}]},
    }
    second = await startup.enqueue(
        session_id,
        SessionEventInput.model_validate(follow_up),
        user_id=None,
        headers=Headers(),
        first=False,
    )
    denied_texts = {_TEXT}

    async def evaluate(_request: Any, _session_id: str, _conv: Any, body: Any, *_: Any, **__: Any):
        text = body.data["content"][-1]["text"]
        return (
            {"verdict": "deny", "reason": "Blocked test input"} if text in denied_texts else None
        )

    monkeypatch.setattr(
        "omnigent.server.routes.sessions.routes_events._evaluate_input_policy", evaluate
    )
    forwarded: list[dict[str, Any]] = []
    runner = _stub_runner(monkeypatch, forwarded)

    def sent() -> list[str]:
        return [
            event["content"][-1]["text"] for event in forwarded if event.get("type") == "message"
        ]

    async def recover_until_idle() -> None:
        for _ in range(10):
            await startup._recover_session(env.app, session_id, connection)
            await asyncio.gather(*startup._deliveries.values(), return_exceptions=True)

    try:
        await recover_until_idle()
        assert sent() == ["Second input"]
        [refused] = env.conv_store.list_pending_inputs(session_id)
        assert refused.id == first.id and refused.status == "failed"
        assert second.id not in {
            item.id for item in env.conv_store.list_pending_inputs(session_id)
        }

        denied_texts.clear()
        assert await startup.retry(session_id)
        await recover_until_idle()
        assert sent() == ["Second input", _TEXT]
        assert env.conv_store.list_pending_inputs(session_id) == []
    finally:
        await runner.aclose()


@pytest.mark.parametrize("same_item_id", [False, True])
async def test_restore_does_not_requeue_an_input_received_after_listing(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, same_item_id: bool
) -> None:
    """A receipt that commits before restore records its list result stays settled."""
    store = SqlAlchemyConversationStore(db_uri)
    session_id = store.create_conversation(agent_id=uuid4().hex).id
    stable_id = uuid4().hex
    data = MessageData(role="user", content=_INPUT["data"]["content"])
    store.append(
        session_id,
        [
            NewConversationItem(
                type="message",
                response_id=PENDING_INPUT_RESPONSE_ID,
                stable_id=stable_id,
                status="incomplete",
                data=data,
            )
        ],
    )
    pending_id = pending_inputs.record(session_id, _INPUT["data"]["content"], stable_id=stable_id)
    list_pending = store.list_pending_inputs

    def receipt_after_listing(session_id: str):
        items = list_pending(session_id)
        assert len(items) == 1 and items[0].status == "incomplete"
        drained = pending_inputs.resolve_oldest(session_id, hold=True)
        assert drained is not None
        store.append(
            session_id,
            [
                NewConversationItem(
                    type="message",
                    response_id="received",
                    stable_id=stable_id if same_item_id else uuid4().hex,
                    replaces_pending_id=stable_id,
                    data=data,
                )
            ],
        )
        pending_inputs.release(session_id, drained)
        assert list_pending(session_id) == []
        assert pending_inputs.snapshot_for(session_id) == []
        return items

    monkeypatch.setattr(store, "list_pending_inputs", receipt_after_listing)
    try:
        await restore_pending_inputs(store, session_id)
        assert list_pending(session_id) == []
        assert pending_inputs.snapshot_for(session_id) == []
    finally:
        pending_inputs.resolve(session_id, pending_id)


async def test_native_receipt_wakes_the_host_worker(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The transcript echo that replaces a submitted input frees the next one at once."""
    env = startup_env
    session_id = await _create(env, name=CODEX_NATIVE_CODING_AGENT.agent_name)
    entry = _bind(env, session_id)
    startup = env.app.state.startup_inputs

    async def dispatch(context: StartupInputContext, session_id: str, _: SessionEventInput):
        assert await context.claim(env.conv_store, session_id)
        return {"queued": True, "pending_id": "pending"}

    startup.dispatch = dispatch
    await startup._deliver(env.app, session_id, entry)
    assert env.conv_store.list_pending_inputs(session_id)[0].status == "incomplete"
    woken: list[str] = []
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.orchestration.wake_startup_worker", woken.append
    )
    pending_inputs.reset_for_tests()
    await _simulate_transcript_forwarder_echo(env.client, session_id, _TEXT)
    assert env.conv_store.list_pending_inputs(session_id) == []
    conv = env.conv_store.get_conversation(session_id)
    assert conv is not None and woken == [conv.host_id]


async def test_unconfirmed_native_submission_stops_holding_later_inputs(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A submitted input the CLI never echoes is failed, so later messages are not held."""
    env = startup_env
    monkeypatch.setattr("omnigent.server.startup_inputs._RECEIPT_TIMEOUT_S", 0)
    session_id = await _create(env, name=CLAUDE_NATIVE_CODING_AGENT.agent_name)
    entry = _bind(env, session_id)
    startup = env.app.state.startup_inputs
    pending_id = pending_inputs.record(
        session_id, [{"type": "input_text", "text": _TEXT}], stable_id=entry.id
    )

    async def dispatch(context: StartupInputContext, session_id: str, _: SessionEventInput):
        assert await context.claim(env.conv_store, session_id)
        return {"queued": True, "pending_id": pending_id}

    startup.dispatch = dispatch
    woken: list[str] = []
    monkeypatch.setattr("omnigent.server.startup_inputs.wake_startup_worker", woken.append)
    await startup._deliver(env.app, session_id, entry)
    await asyncio.gather(*startup._receipt_watches.values())

    [failed] = env.conv_store.list_pending_inputs(session_id)
    assert failed.id == entry.id and failed.status == "failed"
    assert not await startup.has_undelivered(session_id)
    assert pending_inputs.pending_id_for_stable_id(session_id, entry.id) is None
    [notice] = env.conv_store.list_items(session_id).data
    assert isinstance(notice.data, ErrorData) and notice.data.code == "startup_input_failed"
    conv = env.conv_store.get_conversation(session_id)
    assert conv is not None and woken == [conv.host_id]


async def test_runner_held_native_submission_waits_out_its_hold_before_failing(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The receipt deadline waits while the runner reports the input held before handoff."""
    from omnigent.server.routes._sessions.orchestration import _record_native_input_lifecycle

    env = startup_env
    window = 1.0
    monkeypatch.setattr("omnigent.server.startup_inputs._RECEIPT_TIMEOUT_S", window)
    session_id = await _create(env, name=CODEX_NATIVE_CODING_AGENT.agent_name)
    entry = _bind(env, session_id)
    startup = env.app.state.startup_inputs
    pending_id = pending_inputs.record(
        session_id, [{"type": "input_text", "text": _TEXT}], stable_id=entry.id
    )

    async def dispatch(context: StartupInputContext, session_id: str, _: SessionEventInput):
        assert await context.claim(env.conv_store, session_id)
        return {"queued": True, "pending_id": pending_id}

    startup.dispatch = dispatch
    await startup._deliver(env.app, session_id, entry)
    [watch] = startup._receipt_watches.values()
    heartbeat = {
        "type": "response.heartbeat",
        "input_stable_id": entry.id,
        "pending_id": pending_id,
    }

    async def send_heartbeats(event: dict[str, object], seconds: float) -> None:
        loop = asyncio.get_running_loop()
        until = loop.time() + seconds
        while loop.time() < until:
            _record_native_input_lifecycle(session_id, event)
            await asyncio.sleep(window / 10)

    await send_heartbeats({**heartbeat, "input_held": True}, 2 * window)
    assert not watch.done()
    [held] = env.conv_store.list_pending_inputs(session_id)
    assert held.status == "incomplete"

    await send_heartbeats(heartbeat, window / 2)
    assert not watch.done()
    await send_heartbeats(heartbeat, window)
    await asyncio.wait_for(watch, timeout=10)
    [failed] = env.conv_store.list_pending_inputs(session_id)
    assert failed.status == "failed"
    assert pending_inputs.pending_id_for_stable_id(session_id, entry.id) is None


async def test_confirmed_native_submission_is_not_failed_by_its_receipt_watch(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = startup_env
    session_id = await _create(env, name=CLAUDE_NATIVE_CODING_AGENT.agent_name)
    entry = _bind(env, session_id)
    startup = env.app.state.startup_inputs

    async def dispatch(context: StartupInputContext, session_id: str, _: SessionEventInput):
        assert await context.claim(env.conv_store, session_id)
        return {"queued": True, "pending_id": "pending"}

    startup.dispatch = dispatch
    await startup._deliver(env.app, session_id, entry)
    pending_inputs.reset_for_tests()
    await _simulate_transcript_forwarder_echo(env.client, session_id, _TEXT)
    assert env.conv_store.list_pending_inputs(session_id) == []

    monkeypatch.setattr("omnigent.server.startup_inputs._RECEIPT_TIMEOUT_S", 0)
    await startup._expire_unconfirmed(session_id, entry.id, "pending")
    assert not [
        item
        for item in env.conv_store.list_items(session_id).data
        if isinstance(item.data, ErrorData)
    ]


@pytest.mark.parametrize("failed_reads", [False, True])
async def test_runner_recovery_backs_off_resets_for_work_and_stops_on_disconnect(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch, failed_reads: bool
) -> None:
    from dataclasses import replace
    from types import SimpleNamespace

    from omnigent.server import startup_inputs

    env = startup_env
    env.app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "saved_message_delivery"}
    )
    session_id = await _create(env, initial_input=None)
    conversation = env.conv_store.get_conversation(session_id)
    assert conversation is not None
    startup = env.app.state.startup_inputs
    tunnels = Mock()
    tunnels.get.return_value = object()
    monkeypatch.setattr(env.app.state, "tunnel_registry", tunnels)
    delays: list[float] = []
    first_page = [replace(conversation, id=f"{index:032x}") for index in range(1, 33)]
    completed_scans = 0

    def read_page(*_: Any, after: str | None, limit: int) -> list[Any]:
        nonlocal completed_scans
        assert limit == 32
        if failed_reads and completed_scans < 8:
            completed_scans += 1
            raise RuntimeError("temporarily unavailable")
        if after is None:
            return first_page
        assert after == first_page[-1].id
        completed_scans += 1
        return [conversation]

    async def sleep(delay: float) -> None:
        delays.append(delay)
        if completed_scans == 10:
            tunnels.get.return_value = None
        await asyncio.sleep(0)

    reads = Mock(side_effect=read_page)
    deliver = AsyncMock(return_value=True)
    monkeypatch.setattr(env.conv_store, "list_conversations_by_runner_id", reads)
    monkeypatch.setattr(startup, "drains_here", Mock(return_value=True))
    monkeypatch.setattr(startup_inputs, "restore_pending_inputs", AsyncMock())
    monkeypatch.setattr(
        startup,
        "has_undelivered",
        AsyncMock(
            side_effect=lambda session_id: completed_scans == 8 and session_id == first_page[0].id
        ),
    )
    monkeypatch.setattr(startup, "deliver_pending", deliver)
    monkeypatch.setattr(
        startup_inputs, "asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": sleep})
    )
    startup.runner_changed(env.app, "runner-recovery")
    [(_, worker)] = startup._runner_workers.values()
    await asyncio.wait_for(worker, timeout=5)

    idle_delays = [0.5, 1, 2, 4, 8, 16, 30, 30]
    expected_idle = (
        idle_delays if failed_reads else [delay for idle in idle_delays for delay in (0.25, idle)]
    )
    assert delays == [*expected_idle, 0.25, 0.25, 0.25, 0.5]
    assert reads.call_count == len(delays)
    deliver.assert_awaited_once_with(env.app, first_page[0].id, first_page[0])
    assert not startup._runner_workers


async def test_waking_a_host_worker_sets_its_event(startup_env: _Env) -> None:
    env = startup_env
    host_id = uuid4().hex
    _connect_host(env, host_id)
    startup = env.app.state.startup_inputs
    startup.host_changed(env.app, host_id)
    [(_, worker, wake)] = startup._workers.values()
    try:
        wake.clear()
        wake_startup_worker(host_id)
        assert wake.is_set()
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.parametrize(
    "failed_stage",
    [
        "runner_start",
        "input_claim",
        "prompt_send",
        "dispatch_bookkeeping",
        "post_delivery",
        "post_delivery_cancelled",
        "timestamp_write_human",
        "timestamp_write_automatic",
    ],
)
async def test_saved_delivery_identifies_failed_boundary(
    startup_env, monkeypatch, scheduled_run_context, caplog, failed_stage
):
    caplog.set_level(logging.INFO)
    cancelled = failed_stage == "post_delivery_cancelled"
    reported_stage = failed_stage.removesuffix("_cancelled")
    env = startup_env
    with scheduled_run_scope(scheduled_run_context):
        session_id = await _create(env)
    entry = _bind(env, session_id)
    timestamp_fault = failed_stage.startswith("timestamp_write_")
    if failed_stage == "timestamp_write_automatic":
        entry = await env.app.state.startup_inputs.enqueue(
            session_id,
            SessionEventInput(**_INPUT),
            user_id=entry.created_by,
            headers=Headers(),
            first=False,
            automatic="ticket_update",
        )
    forwarded = []
    runner = _stub_runner(
        monkeypatch, forwarded, status=503 if failed_stage == "prompt_send" else 202
    )
    if failed_stage == "runner_start":
        monkeypatch.setattr(
            "omnigent.server.routes.sessions._get_runner_client",
            AsyncMock(side_effect=ConnectionError("runner unavailable")),
        )
    elif failed_stage == "dispatch_bookkeeping":
        from omnigent.server.routes._sessions import orchestration

        monkeypatch.setattr(
            orchestration,
            "_publish_input_consumed",
            Mock(side_effect=RuntimeError("bookkeeping failed after acceptance")),
        )
    elif reported_stage == "post_delivery":
        monkeypatch.setattr(
            env.conv_store,
            "replace_label_if",
            Mock(
                side_effect=(
                    asyncio.CancelledError("bookkeeping cancelled")
                    if cancelled
                    else RuntimeError("bookkeeping failed")
                )
            ),
        )
    try:
        startup = env.app.state.startup_inputs
        if timestamp_fault or failed_stage == "input_claim":
            from sqlalchemy import event

            from omnigent.server.startup_inputs import SENT_AT_LABEL

            claim_failed = False

            def fail_claim_transaction(_conn, _cursor, statement, _params, execution, _many):
                nonlocal claim_failed
                sql = statement.lstrip().upper()
                matches_stage = (
                    sql.startswith("SELECT")
                    if failed_stage == "input_claim"
                    else sql.startswith(("INSERT", "UPDATE"))
                )
                if (
                    not claim_failed
                    and matches_stage
                    and any(
                        SENT_AT_LABEL in parameters.values()
                        for parameters in execution.compiled_parameters
                    )
                ):
                    claim_failed = True
                    raise RuntimeError("claim transaction unavailable")

            event.listen(
                env.conv_store._conv_engine, "before_cursor_execute", fail_claim_transaction
            )
            try:
                await startup._deliver(env.app, session_id, entry)
            finally:
                event.remove(
                    env.conv_store._conv_engine, "before_cursor_execute", fail_claim_transaction
                )
            saved = env.conv_store.get_item(session_id, entry.id)
            assert saved is not None and saved.status == "in_progress"
            assert claim_failed
            assert env.conv_store.get_labels(session_id, (SENT_AT_LABEL,)) == {}
            assert not [event for event in forwarded if event.get("type") == "message"]
            assert not [
                item for item in env.conv_store.list_items(session_id).data if item.type == "error"
            ]
            assert startup._closed_retry_wait((current_workspace_id(), session_id)) > 0
            assert "input stays queued" in caplog.text
            assert "Unable to clear hand-off time" not in caplog.text
            await startup._deliver(env.app, session_id, entry)
            await startup._deliver(env.app, session_id, entry)
            assert len([event for event in forwarded if event.get("type") == "message"]) == 1
            assert env.conv_store.get_item(session_id, entry.id).status != "in_progress"
            return
        if cancelled:
            with pytest.raises(asyncio.CancelledError, match="bookkeeping cancelled"):
                await startup._deliver(env.app, session_id, entry)
            assert env.conv_store.list_pending_inputs(session_id) == []
            assert not await startup.retry(session_id)
            await startup._deliver(env.app, session_id, entry)
            assert len([event for event in forwarded if event.get("type") == "message"]) == 1
        else:
            await startup._deliver(env.app, session_id, entry)
    finally:
        await runner.aclose()
    failure_event = (
        "scheduled_run_prompt_dispatch_interrupted" if cancelled else "scheduled_run_stage_failed"
    )
    failures = [r for r in caplog.records if getattr(r, "event_name", None) == failure_event]
    if cancelled:
        assert not any(
            getattr(r, "event_name", None) == "scheduled_run_stage_failed" for r in caplog.records
        )
    assert len(failures) == 1
    assert failures[0].attributes["failure_stage"] == (
        "prompt_send" if failed_stage == "dispatch_bookkeeping" else reported_stage
    )
    if failed_stage == "dispatch_bookkeeping":
        assert len([event for event in forwarded if event.get("type") == "message"]) == 1
    assert failures[0].attributes["outcome"] == (
        "sent"
        if reported_stage == "post_delivery"
        else "uncertain"
        if failed_stage in {"prompt_send", "dispatch_bookkeeping"}
        else "not_sent"
    )
    assert len(
        [
            r
            for r in caplog.records
            if getattr(r, "event_name", None) == "scheduled_run_prompt_sent"
        ]
    ) == int(reported_stage == "post_delivery")


@pytest.mark.parametrize("site", ["runner", "host"])
@pytest.mark.parametrize("live_disable", [False, True], ids=["off-entry", "live-off"])
async def test_saved_input_scans_obey_live_load_gates(
    db_uri: str, site: str, live_disable: bool
) -> None:
    """Statement budgets catch a disabled scan creating work or traversing another page."""
    from types import SimpleNamespace

    import sqlalchemy as sa

    from omnigent.server.feature_flags import FeatureFlags
    from omnigent.server.host_registry import HostRegistry
    from tests._helpers.statements import recorded_statements
    from tests.server.test_host_registry import FakeWebSocket, _make_hello

    store = SqlAlchemyConversationStore(db_uri)
    host_id, runner_id = uuid4().hex, uuid4().hex
    for _ in range(40):
        store.create_conversation(
            agent_id=uuid4().hex, runner_id=runner_id, host_id=host_id, workspace="/repo"
        )
    hosts = HostRegistry()
    hosts.register(
        host_id, FakeWebSocket(), _make_hello(), owner=None, registered_with_managed_token=True
    )
    enabled = {"host_saved_input_scan", "saved_message_delivery"}
    gate = "saved_message_delivery" if site == "runner" else "host_saved_input_scan"
    if not live_disable:
        enabled.remove(gate)
    app = SimpleNamespace(
        state=SimpleNamespace(
            feature_flags=FeatureFlags(enabled_features=frozenset(enabled)),
            tunnel_registry={runner_id: object()},
        )
    )
    inputs = ManagedStartupInputs(store, hosts)
    item_reads: list[str] = []

    def flip(_conn: Any, _cursor: Any, sql: str, *_: Any) -> None:
        if sql.startswith("SELECT") and "FROM conversation_items" in sql:
            item_reads.append(sql)
            if live_disable and len(item_reads) == 1:
                app.state.feature_flags = FeatureFlags(
                    enabled_features=frozenset(enabled - {gate})
                )

    sa.event.listen(store._conv_engine, "before_cursor_execute", flip)
    try:
        with recorded_statements(engines=[store._engine, store._conv_engine]) as statements:
            if site == "runner":
                inputs.runner_changed(app, runner_id)
                worker = next(iter(inputs._runner_workers.values()))[1] if live_disable else None
            else:
                inputs.host_changed(app, host_id)
                worker = next(iter(inputs._workers.values()))[1] if live_disable else None
            if worker is not None:
                await asyncio.wait_for(worker, timeout=5)
                assert 0 < len(item_reads) <= (64 if site == "runner" else 32)
            else:
                assert statements == []
            assert not inputs._runner_workers and not inputs._workers
    finally:
        sa.event.remove(store._conv_engine, "before_cursor_execute", flip)
        await inputs.shutdown()


async def test_host_scan_resumes_saved_input_on_next_event_after_enable(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A live switch flip must recover inputs saved while the host scan was disabled."""
    from tests._helpers.statements import recorded_statements

    env = startup_env
    env.app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "-host_saved_input_scan"}
    )
    session_id = await _create(env)
    _bind(env, session_id)
    conv = env.conv_store.get_conversation(session_id)
    assert conv is not None and conv.host_id is not None
    env.conv_store.set_runner_id(session_id, uuid4().hex)
    _connect_host(env, conv.host_id)
    startup = env.app.state.startup_inputs
    forwarded: list[dict[str, Any]] = []
    runner = _stub_runner(monkeypatch, forwarded)
    try:
        with recorded_statements(
            engines=[env.conv_store._engine, env.conv_store._conv_engine]
        ) as statements:
            startup.host_changed(env.app, conv.host_id)
            await asyncio.sleep(0)
        assert statements == []
        assert not startup._workers
        assert len(env.conv_store.list_pending_inputs(session_id)) == 1
        env.app.state.feature_flags = resolve_feature_flags({})
        startup.host_changed(env.app, conv.host_id)
        await poll_until_async(
            lambda: (
                not env.conv_store.list_pending_inputs(session_id)
                and len([event for event in forwarded if event.get("type") == "message"]) == 1
            ),
            timeout_s=5,
        )
        assert len([event for event in forwarded if event.get("type") == "message"]) == 1
    finally:
        await startup.shutdown()
        await runner.aclose()


@pytest.mark.parametrize("receipt", ["settled", "expired"])
async def test_cancelled_receipt_wait_uses_a_five_second_off_budget(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, receipt: str
) -> None:
    """A stopped session stays idle for four seconds and still releases on receipt completion."""
    from types import SimpleNamespace

    from omnigent.server.feature_flags import FeatureFlags
    from omnigent.server.host_registry import HostRegistry
    from tests._helpers.statements import recorded_statements

    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation(agent_id=uuid4().hex, runner_id="receipt-runner")
    [item] = store.append(
        session.id,
        [
            NewConversationItem(
                type="message",
                response_id=PENDING_INPUT_RESPONSE_ID,
                status="incomplete",
                data=MessageData(role="user", content=[]),
            )
        ],
    )
    store.set_labels(session.id, {STARTUP_LABEL: "cancelled"})
    inputs = ManagedStartupInputs(store, HostRegistry())
    app = SimpleNamespace(
        state=SimpleNamespace(
            feature_flags=FeatureFlags(),
            tunnel_registry={"receipt-runner": object()},
        )
    )
    try:
        assert await inputs.deliver_pending(app, session.id)
        task, _ = inputs._drains[(current_workspace_id(), session.id)]
        await poll_until_async(lambda: bool(inputs._receipt_watches), timeout_s=5)
        with recorded_statements(engines=[store._engine, store._conv_engine]) as quiet:
            await asyncio.sleep(4.05)
        assert quiet == []
        if receipt == "settled":
            store.append(
                session.id,
                [
                    NewConversationItem(
                        type="message",
                        response_id="receipt",
                        stable_id=item.id,
                        replaces_pending_id=item.id,
                        data=MessageData(role="user", content=[]),
                    )
                ],
            )
        else:
            monkeypatch.setattr("omnigent.server.startup_inputs._RECEIPT_TIMEOUT_S", 0)
            await inputs._expire_unconfirmed(session.id, item.id, item.id)
        await asyncio.wait_for(task, timeout=5.25 if receipt == "settled" else 1)
        assert store.list_pending_inputs(session.id) == []
        assert not inputs._drains
    finally:
        await inputs.shutdown()
