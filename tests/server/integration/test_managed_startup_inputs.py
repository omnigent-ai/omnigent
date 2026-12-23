"""Saved inputs dispatch in order past a withheld echo, and live gates bound recovery load."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import threading
import time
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
from omnigent.runner.transports.ws_tunnel.frames import HelloFrame
from omnigent.runner.transports.ws_tunnel.registry import TunnelRegistry
from omnigent.runtime import pending_inputs
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.server.managed_hosts import parse_sandbox_config
from omnigent.server.routes._sessions.helpers import _HostLaunchAttempt
from omnigent.server.routes.sessions import routes_core
from omnigent.server.scheduled.telemetry import scheduled_run_scope
from omnigent.server.schemas import SessionEventInput
from omnigent.server.startup_inputs import (
    SENT_AT_LABEL,
    STARTUP_LABEL,
    ManagedStartupInputs,
    StartupInputContext,
    automatic_kind,
    restore_pending_inputs,
    wake_startup_worker,
)
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store import (
    PENDING_INPUT_RESPONSE_ID,
    STARTUP_FAILURE_DETAIL_LABEL_KEYS,
)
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
from tests.server.test_runner_query_budget import budget_app as budget_app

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


@pytest.mark.parametrize("restart_after_save", [False, True])
@pytest.mark.parametrize("previous_failed", [False, True])
async def test_dropped_automatic_windows_keep_authored_inputs_and_queue_one_catch_up(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    restart_after_save: bool,
    previous_failed: bool,
    scheduled_run_context: ScheduledRunLogContext,
) -> None:
    import time

    from sqlalchemy import event
    from sqlalchemy.orm import Session

    from omnigent.server.host_registry import HostRegistry
    from omnigent.stores.automatic_updates import ExpiredAutomatic, parse_automatic_expiry

    wide_ledger = ExpiredAutomatic(s=2**63 - 1, c=2**63 - 1, t="f" * 32, a=2**63 - 1, p="f" * 32)
    assert len(wide_ledger.model_dump_json(by_alias=True)) == 151 < 256
    wide_ledger.count = 10**124 - 1
    assert len(wide_ledger.model_dump_json(by_alias=True)) == 256

    clock = [1_800_000_000]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation()
    service = ManagedStartupInputs(store, HostRegistry())
    app = FastAPI()
    app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "saved_message_delivery"}
    )

    async def save(
        text: str,
        kind: str | None = None,
        *,
        origin: str | None = None,
        first: bool = False,
        stable_id: str | None = None,
    ):
        return await service.enqueue(
            session.id,
            SessionEventInput(
                type="message",
                data={
                    "role": "user",
                    "stable_id": stable_id or uuid4().hex,
                    "origin": origin,
                    "content": [{"type": "input_text", "text": text}],
                },
            ),
            user_id="owner@example.com",
            headers=Headers(),
            first=first,
            automatic=kind,
        )

    with scheduled_run_scope(scheduled_run_context):
        initial = await save("The prompt this session was created for", first=True)
    authored = [
        initial,
        await save("A person's instruction"),
        await save("Another agent's instruction", origin="session_message"),
    ]
    first = await save("Ticket activity", "ticket_update")
    clock[0] += 60
    with scheduled_run_scope(scheduled_run_context):
        authored.append(await save("Scheduled activity"))
    for item in authored:
        assert not await service._expire_automatic(app, session.id, item)
    more = await save("More ticket activity", "ticket_update")
    clock[0] += 60
    stuck = await save("Stuck tool activity", "stuck_tool_call")
    for item in (first, more, stuck):
        assert await service._expire_automatic(app, session.id, item)
        assert not await service._expire_automatic(app, session.id, item)
        assert store.get_item(session.id, item.id) is None
    assert [item.id for item in store.list_pending_inputs(session.id)] == [
        item.id for item in authored
    ]

    def lose_process(_session):
        raise RuntimeError("Process stopped after saving catch-up")

    if restart_after_save:
        event.listen(Session, "after_commit", lose_process)
        try:
            with pytest.raises(RuntimeError, match="Process stopped after saving catch-up"):
                await service._catch_up(app, session.id)
        finally:
            event.remove(Session, "after_commit", lose_process)
        await service.shutdown()
        service = ManagedStartupInputs(store, HostRegistry())
        clock[0] += 3600

    try:
        await asyncio.gather(
            service._catch_up(app, session.id), service._catch_up(app, session.id)
        )
        await service._catch_up(app, session.id)
        pending = store.list_pending_inputs(session.id)
        [note] = [item for item in pending if item.id == store.get_automatic_expiry(session.id)]
        text = note.data.model_dump()["content"][0]["text"]
        assert "3 automatic updates" in text
        assert time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(first.created_at)) in text
        assert "source of truth" in text
        assert {item.id for item in authored} < {item.id for item in pending}
        assert store.get_automatic_expiry(session.id) == note.id
        assert parse_automatic_expiry(store.get_automatic_expiry(session.id)).count == 0

        clock[0] += 60
        second = await save("A later ticket update", "ticket_update", stable_id=first.id)
        assert await service._expire_automatic(app, session.id, second)
        await service._catch_up(app, session.id)
        assert len(store.list_pending_inputs(session.id)) == len(authored) + 1
        assert store.get_item(session.id, note.id) is not None
        if previous_failed:
            assert store.transition_pending_input(
                session.id, note.id, expected="in_progress", status="failed"
            )
        else:
            store.append(
                session.id,
                [
                    NewConversationItem(
                        type="message",
                        data=note.data,
                        stable_id=note.id,
                        replaces_pending_id=note.id,
                        response_id="catch-up-receipt",
                        status="completed",
                    )
                ],
            )
        await service._catch_up(app, session.id)
        await service._catch_up(app, session.id)
        [later] = [
            item
            for item in store.list_pending_inputs(session.id)
            if item.id == store.get_automatic_expiry(session.id) and item.status != "failed"
        ]
        assert later.id != note.id
        assert store.get_automatic_expiry(session.id) == later.id
        await service._catch_up(app, session.id)
        assert parse_automatic_expiry(store.get_automatic_expiry(session.id)).count == 0
        text = later.data.model_dump()["content"][0]["text"]
        assert "1 automatic update " in text
        assert time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(second.created_at)) in text
        assert {item.id for item in authored} < {
            item.id for item in store.list_pending_inputs(session.id)
        }
    finally:
        await service.shutdown()


async def test_failed_expiry_count_keeps_the_dropped_input_for_retry(db_uri: str) -> None:
    from sqlalchemy import event
    from sqlalchemy.orm import Session

    from omnigent.db.db_models import SqlConversationLabel
    from omnigent.server.host_registry import HostRegistry
    from omnigent.stores.automatic_updates import EXPIRED_AUTOMATIC_LABEL, parse_automatic_expiry

    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation()
    service = ManagedStartupInputs(store, HostRegistry())
    app = FastAPI()
    app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "saved_message_delivery"}
    )
    dropped = await service.enqueue(
        session.id,
        SessionEventInput(
            type="message",
            data={
                "role": "user",
                "stable_id": uuid4().hex,
                "content": [{"type": "input_text", "text": "Ticket activity"}],
            },
        ),
        user_id="owner@example.com",
        headers=Headers(),
        first=False,
        automatic="ticket_update",
    )

    def fail_ledger_write(flushing: Session, _context, _instances) -> None:
        if any(
            isinstance(row, SqlConversationLabel) and row.key == EXPIRED_AUTOMATIC_LABEL
            for row in [*flushing.new, *flushing.dirty]
        ):
            raise RuntimeError("ledger storage failure")

    try:
        event.listen(Session, "before_flush", fail_ledger_write)
        try:
            with pytest.raises(RuntimeError, match="ledger storage failure"):
                await service._expire_automatic(app, session.id, dropped)
        finally:
            event.remove(Session, "before_flush", fail_ledger_write)
        # The drop and its count commit together, so a failed count leaves the input queued.
        assert store.get_item(session.id, dropped.id).status == "in_progress"
        assert store.get_automatic_expiry(session.id) is None

        assert await service._expire_automatic(app, session.id, dropped)
        assert store.get_item(session.id, dropped.id) is None
        assert parse_automatic_expiry(store.get_automatic_expiry(session.id)).count == 1
        assert not await service._expire_automatic(app, session.id, dropped)
        assert parse_automatic_expiry(store.get_automatic_expiry(session.id)).count == 1
    finally:
        await service.shutdown()


async def test_catch_up_survives_legacy_reader_refusal(db_uri: str) -> None:
    """Guard a mixed-version refusal that can erase a note after its count was reset."""
    from omnigent.server.host_registry import HostRegistry
    from omnigent.stores.automatic_updates import parse_automatic_expiry, record_expired_automatic

    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation()
    service = ManagedStartupInputs(store, HostRegistry())
    app = FastAPI()
    app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "saved_message_delivery"}
    )
    record_expired_automatic(store, session.id, trigger=uuid4().hex, since=session.created_at)
    try:
        await service._housekeeping(app, session.id)
        [note] = store.list_pending_inputs(session.id)
        assert store.get_automatic_expiry(session.id) == note.id
        app.state.feature_flags = resolve_feature_flags({})
        assert store.transition_pending_input(
            session.id,
            note.id,
            expected="in_progress",
            status=None if automatic_kind(note) else "failed",
        )
        queued, failed = await service.snapshot(session.id)
        assert queued == []
        assert [entry["pending_id"] for entry in failed] == [
            pending_inputs.make_pending_id(session.id, note.id)
        ]
        assert store.get_item(session.id, note.id).status == "failed"
        assert not await service._expire_automatic(app, session.id, note)
        assert store.get_automatic_expiry(session.id) == note.id
        assert parse_automatic_expiry(store.get_automatic_expiry(session.id)).count == 0
    finally:
        await service.shutdown()


@pytest.mark.parametrize(
    "fault",
    ["invalid_ledger", "full_queue", "refused_note", "refused_scheduled_prompt", "unlisted_kind"],
)
async def test_catch_up_failures_leave_authored_inputs_deliverable(
    auth_app: FastAPI, db_uri: str, fault: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy import insert
    from starlette.websockets import WebSocket

    from omnigent.db.db_models import SqlConversationLabel
    from omnigent.db.utils import get_or_create_engine
    from omnigent.server import session_live_state
    from omnigent.server.scheduled.telemetry import run_log_context
    from omnigent.stores.automatic_updates import EXPIRED_AUTOMATIC_LABEL
    from omnigent.stores.conversation_store import MAX_PENDING_INPUTS
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore

    service = auth_app.state.startup_inputs
    auth_app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "saved_message_delivery"}
    )
    store = service.conversations
    session = store.create_conversation()
    host_id = uuid4().hex
    frames: asyncio.Queue[Any] = asyncio.Queue()
    host = service.hosts.register(
        host_id,
        WebSocket({"type": "websocket"}, frames.get, frames.put),
        HostHelloFrame(version="test", frame_protocol_version=1, name="idle", runners=[]),
        owner=None,
    )
    store.set_host_id(session.id, host_id, "/tmp/workspace")

    async def save(text: str, kind: str | None = None):
        return await service.enqueue(
            session.id,
            SessionEventInput(
                type="message",
                data={
                    "role": "user",
                    "content": [{"type": "input_text", "text": text}],
                },
            ),
            user_id="owner@example.com",
            headers=Headers(),
            first=False,
            automatic=kind,
        )

    if fault == "refused_note":
        note = await save("Catch up on missed updates", "catch_up")
        await service._deliver(auth_app, session.id, note)
        assert store.get_item(session.id, note.id).status == "failed"
    scheduled = None
    run = None
    if fault == "refused_scheduled_prompt":
        # A real run catches silent prompt expiry that can later report false success.
        auth_app.state.feature_flags = resolve_feature_flags(
            {"OMNIGENT_FEATURES": "automations,saved_message_delivery"}
        )
        scheduled = SqlAlchemyScheduledTaskStore(db_uri)
        task = scheduled.create(
            uuid4().hex,
            "Hourly check",
            "Check the workspace",
            "FREQ=HOURLY",
            None,
            uuid4().hex,
            "UTC",
            host_id=host_id,
            workspace="/tmp/workspace",
        )
        run = scheduled.create_run(
            uuid4().hex, task.id, "running", 1000, conversation_id=session.id
        )
        session_live_state.configure(store, scheduled)
        with scheduled_run_scope(run_log_context(task, run)):
            human = await save(task.prompt)
    else:
        human = await save(
            "A person's instruction", "unlisted_kind" if fault == "unlisted_kind" else None
        )
    if fault == "invalid_ledger":
        with get_or_create_engine(db_uri).begin() as connection:
            connection.execute(
                insert(SqlConversationLabel).values(
                    workspace_id=current_workspace_id(),
                    conversation_id=session.id,
                    key=EXPIRED_AUTOMATIC_LABEL,
                    value="not-json",
                    updated_at=human.created_at,
                )
            )
    elif fault not in ("refused_scheduled_prompt", "unlisted_kind"):
        from omnigent.stores.automatic_updates import record_expired_automatic

        record_expired_automatic(store, session.id, trigger=uuid4().hex, since=human.created_at)
        if fault == "full_queue":
            original_count = store.get_automatic_expiry(session.id)
            store.append(
                session.id,
                [
                    NewConversationItem(
                        type="message",
                        data=human.data,
                        response_id=PENDING_INPUT_RESPONSE_ID,
                        status="in_progress",
                    )
                    for _ in range(MAX_PENDING_INPUTS - 1)
                ],
            )
    try:
        await service._housekeeping(auth_app, session.id)
        queued, failed = await service.snapshot(session.id)
        assert any(entry["content"] == human.data.model_dump()["content"] for entry in queued)
        if fault == "full_queue":
            assert store.get_automatic_expiry(session.id) == original_count
            assert all(item.data == human.data for item in store.list_pending_inputs(session.id))
        if fault == "refused_note":
            assert len(failed) == 1
            assert len(queued) == 2
        assert await service._recover_session(auth_app, session.id, host)
        await asyncio.gather(*service._deliveries.values())
        assert store.get_item(session.id, human.id).status == "failed"
        assert any(item.type == "error" for item in store.list_items(session.id).data)
        if fault == "unlisted_kind":
            # Unknown producers must retain visible failures and survive the stale window.
            import time

            assert store.get_item(session.id, human.id).response_id == PENDING_INPUT_RESPONSE_ID
            assert store.get_automatic_expiry(session.id) is None
            stale = await save("An unfamiliar automatic update", "unlisted_kind")
            monkeypatch.setattr(time, "time", lambda: stale.created_at + 3600)
            await service._housekeeping(auth_app, session.id)
            assert store.get_item(session.id, stale.id).status == "in_progress"
            assert [item.id for item in store.list_pending_inputs(session.id)] == [
                human.id,
                stale.id,
            ]
            assert store.get_automatic_expiry(session.id) is None
        if scheduled is not None and run is not None:
            assert store.get_item(session.id, human.id).response_id == PENDING_INPUT_RESPONSE_ID
            await poll_until_async(lambda: scheduled.get_run(run.id).status == "failed")
            await service._housekeeping(auth_app, session.id)
            assert store.get_automatic_expiry(session.id) is None
            assert [item.id for item in store.list_pending_inputs(session.id)] == [human.id]
    finally:
        await service.shutdown()
        if scheduled is not None:
            session_live_state.configure(store, auth_app.state.scheduled_task_store)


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
        restarted = ManagedStartupInputs(env.conv_store, original.hosts)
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
    recover_during_settlement: bool,
) -> None:
    from sqlalchemy import event

    from omnigent.db.query_context import current_query_name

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

    def held_settlement(_conn, _cursor, statement, *_args):
        upper = statement.lstrip().upper()
        if (current_query_name() or "").endswith(".settle_pending_inputs") and (
            upper == "BEGIN IMMEDIATE" or ("FROM CONVERSATIONS" in upper and "FOR UPDATE" in upper)
        ):
            settlement_entered.set()
            assert release_settlement.wait(10)

    if recover_during_settlement:
        event.listen(env.conv_store._conv_engine, "before_cursor_execute", held_settlement)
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
        try:
            response = await asyncio.wait_for(request, timeout=5)
        finally:
            if recover_during_settlement:
                event.remove(env.conv_store._conv_engine, "before_cursor_execute", held_settlement)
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


@pytest.mark.parametrize(
    "scenario",
    [
        "late_echo",  # A delayed native receipt replaces the stopped failure.
        "retry_after_stop",  # An intentional retry is forwarded despite retained correlation.
        "settlement_handoff",  # A retry can arm its watch before the old commit returns.
        "settlement_rollback",  # A failed discard keeps its receipt and original deadline.
        "settlement_conflict",  # A resumed queue keeps its original receipt watch.
        "resend_after_stop",  # A new POST with the stopped stable id reaches the runner.
        "resend_after_stop_second_stop",  # Stop settles both retained attempts.
        "resend_after_stop_receipt_expiry",  # Recovery expires only the resend.
        "resend_after_stop_original_first",  # The original echo leaves the resend queued.
        "repeated_stop",  # Later Stops preserve failures while discarding unsent inputs.
        "overlapping_stop",  # An earlier Stop cannot clear a later Stop's cancellation.
        "stop_preserves_failed",  # Stop preserves a launch failure after input handoff.
        "stop_preserves_pending",  # Stop preserves a newer launch after input handoff.
        "cleanup_failure",  # A cleanup write failure cannot suppress the interrupt.
        "flag_off_head",  # Recovery still delivers a cancelled queue's unsubmitted head.
        "receipt_expiry_flag_off",  # A stopped submission expires as it does without delivery.
        "resend_flag_off",  # A client retry of a stopped stable id stays deduplicated.
        "retry_flag_off",  # Retrying a failed row preserves its pending correlation.
        "retry_factory_flag_off",  # The Factory queue also retains correlation with delivery off.
        "retry_factory_flag_on",  # The Factory queue reads the live delivery flag on retry.
        "automatic_expiry_before_settlement",  # Receipt expiry shares Stop's accounting.
        "repair_flag_off",  # The live flag leaves an older cancelled queue untouched.
        "repair_index_order",  # Repair uses the response index with bounded reads off.
        "post_stop",  # A message saved after Stop still reaches the agent.
        "repair_message",  # A new message repairs the same leftovers without being discarded.
        "repair_with_post_stop_messages",  # Repair delivers new rows and fails only submissions.
        "post_stop_pair_accepts",  # Admission must preserve both inputs saved after Stop.
        "post_stop_pair_reconnect",  # Reconnect must preserve both inputs saved after Stop.
        "post_stop_pair_enqueue",  # Enqueue repair preserves a concurrent sender's saved input.
        "claim_before_commit",  # Stop joins a paused claim before deciding what it discarded.
        "claim_after_commit",  # Stop joins a committed claim and retains its undelivered row.
        "late_during_stop",  # Stop rechecks a late claim and discards an unsent arrival.
        "handed_over_automatic",  # Automatic submissions count only with the live flag on.
    ],
)
async def test_stopped_startup_queue(
    startup_env: _Env,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from types import SimpleNamespace

    from sqlalchemy import event
    from sqlalchemy.exc import OperationalError
    from sqlalchemy.orm import Session

    from omnigent.db.query_context import current_query_name
    from omnigent.stores.automatic_updates import parse_automatic_expiry
    from tests._helpers.statements import recorded_statements

    resend_settlement = scenario.removeprefix("resend_after_stop_")
    original_echo_first = resend_settlement == "original_first"
    if original_echo_first or resend_settlement in ("second_stop", "receipt_expiry"):
        scenario = "resend_after_stop"
    env = startup_env
    create_options = {}
    retry_factory = scenario.startswith("retry_factory_")
    if retry_factory or scenario in ("resend_flag_off", "retry_flag_off"):
        create_options["initial_input"] = {
            **_INPUT,
            "data": {**_INPUT["data"], "stable_id": uuid4().hex},
        }
    session_id = await _create(env, name=CLAUDE_NATIVE_CODING_AGENT.agent_name, **create_options)
    entry = _bind(env, session_id)
    startup = env.app.state.startup_inputs
    forwarded: list[dict[str, Any]] = []
    runner = _stub_runner(monkeypatch, forwarded)
    if (
        scenario in ("retry_after_stop", "stop_preserves_failed", "receipt_expiry_flag_off")
        or resend_settlement == "receipt_expiry"
    ):
        receipt_now = 0.0
        receipt_waits: list[tuple[float, asyncio.Future[None]]] = []

        async def receipt_sleep(delay: float) -> None:
            future = asyncio.get_running_loop().create_future()
            receipt_waits.append((receipt_now + delay, future))
            await future

        def advance_receipts(now: float) -> None:
            nonlocal receipt_now
            receipt_now = now
            for deadline, future in receipt_waits:
                if deadline <= now and not future.done():
                    future.set_result(None)

        monkeypatch.setattr(
            "omnigent.server.startup_inputs.asyncio",
            SimpleNamespace(**{**vars(asyncio), "sleep": receipt_sleep}),
        )
    repairing = scenario.startswith("repair_") and scenario != "repair_flag_off"
    if scenario != "flag_off_head" and not scenario.endswith("_flag_off"):
        env.app.state.feature_flags = resolve_feature_flags(
            {"OMNIGENT_FEATURES": "saved_message_delivery"}
        )
    try:
        if retry_factory or scenario in ("resend_flag_off", "retry_flag_off"):
            env.app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": ""})
            await startup._deliver(env.app, session_id, entry)
            pending_id = pending_inputs.pending_id_for_stable_id(session_id, entry.id)
            assert pending_id is not None
            if scenario == "resend_flag_off":
                response = await env.client.post(
                    f"/v1/sessions/{session_id}/events", json={"type": "interrupt"}
                )
                assert response.status_code == 202, response.text
                assert pending_inputs.snapshot_for(session_id) == []
                response = await env.client.post(
                    f"/v1/sessions/{session_id}/events",
                    json={**_INPUT, "data": {**_INPUT["data"], "stable_id": entry.id}},
                )
                assert response.status_code == 202, response.text
                assert sum(_TEXT in json.dumps(turn) for turn in forwarded) == 1
                assert response.json()["pending_id"] == pending_id
                assert pending_inputs.snapshot_for(session_id) == []
            else:
                assert env.conv_store.transition_pending_input(
                    session_id, entry.id, expected="incomplete", status="failed"
                )
                before = pending_inputs.snapshot_for(session_id)
                assert before
                retry_inputs = startup
                if retry_factory:
                    retry_inputs = ManagedStartupInputs(
                        env.conv_store, startup.hosts, feature_app=env.app
                    )
                    env.app.state.feature_flags = resolve_feature_flags(
                        {
                            "OMNIGENT_FEATURES": "saved_message_delivery"
                            if scenario.endswith("_flag_on")
                            else ""
                        }
                    )
                assert (await retry_inputs.retry(session_id)).changed
                assert env.conv_store.get_item(session_id, entry.id).status == "in_progress"
                assert pending_inputs.snapshot_for(session_id) == (
                    [] if scenario.endswith("_flag_on") else before
                )
            assert pending_inputs.pending_id_for_stable_id(session_id, entry.id) == (
                None if scenario.endswith("_flag_on") else pending_id
            )
            assert sum(_TEXT in json.dumps(turn) for turn in forwarded) == 1
            return
        if scenario == "receipt_expiry_flag_off":
            env.app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": ""})
            await startup._deliver(env.app, session_id, entry)
            assert env.conv_store.get_item(session_id, entry.id).status == "incomplete"
            await startup.cancel(session_id)
            labels = env.conv_store.get_labels(
                session_id, (STARTUP_LABEL, *STARTUP_FAILURE_DETAIL_LABEL_KEYS)
            )
            assert labels == {STARTUP_LABEL: "cancelled"}
            stopped_snapshot = await startup.snapshot(session_id)
            watch = startup._receipt_watches[(current_workspace_id(), session_id, entry.id)]
            await poll_until_async(
                lambda: any(
                    deadline == 600 and not future.done() for deadline, future in receipt_waits
                ),
                timeout_s=5,
            )
            advance_receipts(599)
            assert env.conv_store.get_item(session_id, entry.id).status == "incomplete"
            advance_receipts(600)
            await asyncio.wait_for(asyncio.shield(watch), timeout=5)
            assert env.conv_store.get_item(session_id, entry.id) is None
            assert env.conv_store.list_pending_inputs(session_id) == []
            assert not [
                item
                for item in env.conv_store.list_items(session_id).data
                if isinstance(item.data, ErrorData)
            ]
            assert (
                env.conv_store.get_labels(
                    session_id, (STARTUP_LABEL, *STARTUP_FAILURE_DETAIL_LABEL_KEYS)
                )
                == labels
            )
            assert stopped_snapshot == ([], [])
            assert await startup.snapshot(session_id) == ([], [])
            assert sum(_TEXT in json.dumps(turn) for turn in forwarded) == 1
            return
        if scenario.startswith("stop_preserves_"):
            await startup._deliver(env.app, session_id, entry)
            env.conv_store.set_labels(session_id, {STARTUP_LABEL: "pending"})
            await startup.record_launch_failure(session_id, "The sandbox could not start")
            label = scenario.removeprefix("stop_preserves_")
            labels = env.conv_store.get_labels(
                session_id, (STARTUP_LABEL, *STARTUP_FAILURE_DETAIL_LABEL_KEYS)
            )
            assert labels[STARTUP_LABEL] == "failed"
            assert labels[STARTUP_FAILURE_DETAIL_LABEL_KEYS[0]] == "The sandbox could not start"
            assert env.conv_store.get_item(session_id, entry.id).status == "incomplete"
            if label == "failed":
                await startup.shutdown()
                pending_inputs.reset_for_tests()
                startup = ManagedStartupInputs(env.conv_store, startup.hosts, app=env.app)
                env.app.state.startup_inputs = startup
                assert startup._receipt_watches == {}
            resumed = False

            def resume_launch(_session):
                nonlocal resumed
                if (
                    label == "pending"
                    and not resumed
                    and (current_query_name() or "").endswith(".settle_pending_inputs")
                ):
                    resumed = True
                    env.conv_store.set_labels(session_id, {STARTUP_LABEL: label})

            event.listen(Session, "after_commit", resume_launch)
            try:
                await startup.cancel(session_id)
            finally:
                event.remove(Session, "after_commit", resume_launch)
            assert resumed == (label == "pending")
            expected = labels if label == "failed" else {STARTUP_LABEL: label}
            assert (
                env.conv_store.get_labels(
                    session_id, (STARTUP_LABEL, *STARTUP_FAILURE_DETAIL_LABEL_KEYS)
                )
                == expected
            )
            assert env.conv_store.get_item(session_id, entry.id).status == "incomplete"
            if label == "failed":
                receipt_key = (current_workspace_id(), session_id, entry.id)
                watch = startup._receipt_watches[receipt_key]
                await poll_until_async(
                    lambda: any(
                        deadline == 600 and not future.done() for deadline, future in receipt_waits
                    ),
                    timeout_s=5,
                )
                advance_receipts(599)
                assert env.conv_store.get_item(session_id, entry.id).status == "incomplete"
                advance_receipts(600)
                await asyncio.wait_for(asyncio.shield(watch), timeout=5)
                assert env.conv_store.get_item(session_id, entry.id).status == "failed"
                queued, [failed] = await startup.snapshot(session_id)
                assert queued == []
                assert failed["pending_id"] == pending_inputs.make_pending_id(session_id, entry.id)
                assert (
                    env.conv_store.get_labels(
                        session_id, (STARTUP_LABEL, *STARTUP_FAILURE_DETAIL_LABEL_KEYS)
                    )
                    == labels
                )
                assert (await startup.retry(session_id)).changed
                assert env.conv_store.get_item(session_id, entry.id).status == "in_progress"
                assert sum(_TEXT in json.dumps(turn) for turn in forwarded) == 1
                assert not any(
                    isinstance(item.data, MessageData)
                    for item in env.conv_store.list_items(session_id).data
                )
            return
        if scenario == "overlapping_stop":
            await startup._deliver(env.app, session_id, entry)
            settled = threading.Event()
            closing, release_close = threading.Event(), threading.Event()
            transitioning, release_transition = threading.Event(), threading.Event()
            second_submitted = threading.Event()

            def after_settlement(_session):
                if (current_query_name() or "").endswith(".transition_pending_input"):
                    settled.set()

            def before_transaction(_conn, _cursor, statement, *_args):
                operation = (current_query_name() or "").rsplit(".", 1)[-1]
                upper = statement.lstrip().upper()
                if not (
                    upper == "BEGIN IMMEDIATE"
                    or ("FROM CONVERSATIONS" in upper and "FOR UPDATE" in upper)
                ):
                    return
                if (
                    settled.is_set()
                    and not closing.is_set()
                    and operation in ("replace_label_if", "settle_pending_inputs")
                ):
                    closing.set()
                    assert release_close.wait(10)
                elif second_submitted.is_set() and operation == "transition_pending_input":
                    transitioning.set()
                    assert release_transition.wait(10)

            event.listen(Session, "after_commit", after_settlement)
            event.listen(env.conv_store._conv_engine, "before_cursor_execute", before_transaction)
            first_stop = asyncio.create_task(startup.cancel(session_id))
            second_stop = None
            try:
                assert await asyncio.to_thread(closing.wait, 5)
                assert env.conv_store.get_item(session_id, entry.id).status == "failed"
                env.app.state.feature_flags = resolve_feature_flags(
                    {"OMNIGENT_FEATURES": "saved_message_delivery"}
                )
                conv = env.conv_store.get_conversation(session_id)
                assert conv is not None and conv.labels[STARTUP_LABEL] == "cancelled"
                assert not await startup.accepts(conv, env.app)
                assert env.conv_store.get_labels(session_id, (STARTUP_LABEL,)) == {
                    STARTUP_LABEL: "ready"
                }
                submitted = await startup.enqueue(
                    session_id,
                    _message_event("Input for the second Stop"),
                    user_id=None,
                    headers=Headers(),
                    first=False,
                )
                await startup._deliver(env.app, session_id, submitted)
                second_submitted.set()
                second_stop = asyncio.create_task(startup.cancel(session_id))
                assert await asyncio.to_thread(transitioning.wait, 5)
                assert env.conv_store.get_item(session_id, submitted.id).status == "incomplete"
                assert env.conv_store.get_labels(session_id, (STARTUP_LABEL,)) == {
                    STARTUP_LABEL: "cancelled"
                }
                release_close.set()
                await asyncio.wait_for(first_stop, timeout=5)
                release_transition.set()
                await asyncio.wait_for(second_stop, timeout=5)
                assert env.conv_store.get_item(session_id, submitted.id).status == "failed"
                queued, failed = await startup.snapshot(session_id)
                assert queued == []
                assert {item["pending_id"] for item in failed} == {
                    pending_inputs.make_pending_id(session_id, item.id)
                    for item in (entry, submitted)
                }
                followup = await startup.enqueue(
                    session_id,
                    _message_event("Message after overlapping Stops"),
                    user_id=None,
                    headers=Headers(),
                    first=False,
                )
                await startup._deliver(env.app, session_id, followup)
                assert env.conv_store.get_item(session_id, followup.id).status == "incomplete"
                assert (
                    sum(
                        "Message after overlapping Stops" in json.dumps(turn) for turn in forwarded
                    )
                    == 1
                )
            finally:
                release_close.set()
                release_transition.set()
                event.remove(Session, "after_commit", after_settlement)
                event.remove(
                    env.conv_store._conv_engine, "before_cursor_execute", before_transaction
                )
                for task in (first_stop, second_stop):
                    if task is not None:
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
            return
        if scenario in ("repeated_stop", "cleanup_failure"):
            await startup._deliver(env.app, session_id, entry)
            faults: list[bool] = []

            def fail_cleanup(_conn, _cursor, statement, parameters, *_args):
                if (
                    not faults
                    and (current_query_name() or "").endswith(".transition_pending_input")
                    and statement.lstrip().upper().startswith("UPDATE CONVERSATION_ITEMS")
                ):
                    faults.append(True)
                    raise OperationalError(
                        statement, parameters, RuntimeError("Cleanup write failed")
                    )

            if scenario == "cleanup_failure":
                event.listen(env.conv_store._conv_engine, "before_cursor_execute", fail_cleanup)
            try:
                response = await env.client.post(
                    f"/v1/sessions/{session_id}/events", json={"type": "interrupt"}
                )
            finally:
                if scenario == "cleanup_failure":
                    event.remove(
                        env.conv_store._conv_engine, "before_cursor_execute", fail_cleanup
                    )
            assert response.status_code == 202, response.text
            assert any(turn.get("type") == "interrupt" for turn in forwarded)
            if scenario == "cleanup_failure":
                assert faults == [True]
                assert "Unable to settle stopped inputs" in caplog.text
                assert env.conv_store.get_item(session_id, entry.id).status == "incomplete"
                assert env.conv_store.get_labels(session_id, (STARTUP_LABEL,)) == {
                    STARTUP_LABEL: "cancelled"
                }
            followup = await startup.enqueue(
                session_id,
                _message_event("After the first Stop"),
                user_id=None,
                headers=Headers(),
                first=False,
            )
            if scenario == "repeated_stop":
                response = await env.client.post(
                    f"/v1/sessions/{session_id}/events", json={"type": "interrupt"}
                )
                assert response.status_code == 202, response.text
                assert env.conv_store.get_item(session_id, followup.id) is None
                await startup.cancel(session_id)
            assert env.conv_store.get_item(session_id, entry.id).status == "failed"
            assert (await startup.snapshot(session_id))[1][0]["pending_id"] == (
                pending_inputs.make_pending_id(session_id, entry.id)
            )
            if scenario == "cleanup_failure":
                assert env.conv_store.get_conversation(session_id).labels[STARTUP_LABEL] == "ready"
                await startup._deliver(env.app, session_id, followup)
                assert env.conv_store.get_item(session_id, followup.id).status == "incomplete"
                assert sum("After the first Stop" in json.dumps(turn) for turn in forwarded) == 1
            else:
                assert (await startup.retry(session_id)).changed
                await startup._deliver(
                    env.app, session_id, env.conv_store.get_item(session_id, entry.id)
                )
                assert sum(_TEXT in json.dumps(turn) for turn in forwarded) == 2
                await _forwarder_echo(env.client, session_id, _TEXT, "retried-after-two-stops")
                assert env.conv_store.list_pending_inputs(session_id) == []
            return
        if scenario.startswith("settlement_"):
            if scenario == "settlement_rollback":
                await startup.cancel(session_id)
                entry = await startup.enqueue(
                    session_id,
                    _message_event(_TEXT),
                    user_id=None,
                    headers=Headers(),
                    first=False,
                    automatic="ticket_update",
                )
                env.app.state.feature_flags = resolve_feature_flags(
                    {"OMNIGENT_FEATURES": "saved_message_delivery"}
                )
            await startup._deliver(env.app, session_id, entry)
            key = (current_workspace_id(), session_id, entry.id)
            pending_id = pending_inputs.make_pending_id(session_id, entry.id)
            original_watch = startup._receipt_watches[key]
            original_sent_at = startup._sent_at[key]
            original_receipt = pending_inputs.delivery_attributes_for(session_id, pending_id)
            reached, release = threading.Event(), threading.Event()

            def hold_commit(_session):
                if (current_query_name() or "").endswith(
                    ".transition_pending_input"
                ) and not reached.is_set():
                    assert key not in startup._receipt_watches
                    reached.set()
                    if scenario == "settlement_rollback":
                        raise RuntimeError("Settlement commit failed")
                    assert release.wait(10)

            def resume_before_lock(_conn, _cursor, statement, *_args):
                upper = statement.lstrip().upper()
                if (
                    (current_query_name() or "").endswith(".transition_pending_input")
                    and not reached.is_set()
                    and (
                        upper == "BEGIN IMMEDIATE"
                        or ("FROM CONVERSATIONS" in upper and "FOR UPDATE" in upper)
                    )
                ):
                    assert key not in startup._receipt_watches
                    reached.set()
                    assert env.conv_store.replace_label_if(
                        session_id, STARTUP_LABEL, expected="cancelled", value="ready"
                    )

            stop = None
            timing = "before_commit" if scenario == "settlement_rollback" else "after_commit"
            if scenario == "settlement_conflict":
                event.listen(
                    env.conv_store._conv_engine, "before_cursor_execute", resume_before_lock
                )
            else:
                event.listen(Session, timing, hold_commit)
            try:
                if scenario == "settlement_rollback":
                    await startup.cancel(session_id)
                    assert "Settlement commit failed" in caplog.text
                elif scenario == "settlement_conflict":
                    await startup.cancel(session_id)
                else:
                    stop = asyncio.create_task(startup.cancel(session_id))
                    assert await asyncio.to_thread(reached.wait, 5)
                    assert not original_watch.done()
                    await startup._close_stopped(session_id)
                    assert (await startup.retry(session_id)).changed
                    await startup._deliver(
                        env.app, session_id, env.conv_store.get_item(session_id, entry.id)
                    )
                    replacement = startup._receipt_watches[key]
                    sent_at = startup._sent_at[key]
                    receipt = pending_inputs.delivery_attributes_for(session_id, pending_id)
                    release.set()
                    await asyncio.wait_for(stop, timeout=5)
                    assert original_watch.cancelled() and replacement is not original_watch
                    assert startup._receipt_watches[key] is replacement
                    assert startup._sent_at[key] == sent_at
                    assert (
                        pending_inputs.delivery_attributes_for(session_id, pending_id)[
                            "delivery_attempt_id"
                        ]
                        == receipt["delivery_attempt_id"]
                    )
                assert reached.is_set()
                assert env.conv_store.get_item(session_id, entry.id).status == "incomplete"
                if scenario != "settlement_handoff":
                    assert startup._receipt_watches[key] is original_watch
                    assert not original_watch.done()
                    assert startup._sent_at[key] == original_sent_at
                    assert (
                        pending_inputs.delivery_attributes_for(session_id, pending_id)[
                            "delivery_attempt_id"
                        ]
                        == original_receipt["delivery_attempt_id"]
                    )
            finally:
                release.set()
                if scenario == "settlement_conflict":
                    event.remove(
                        env.conv_store._conv_engine, "before_cursor_execute", resume_before_lock
                    )
                else:
                    event.remove(Session, timing, hold_commit)
                if stop is not None:
                    stop.cancel()
                    await asyncio.gather(stop, return_exceptions=True)
            if scenario == "settlement_rollback":
                assert (
                    parse_automatic_expiry(env.conv_store.get_automatic_expiry(session_id)).count
                    == 0
                )
                await startup.cancel(session_id)
                assert original_watch.cancelled()
                assert pending_inputs.pending_id_for_stable_id(session_id, entry.id) is None
                assert env.conv_store.get_item(session_id, entry.id) is None
                assert (
                    parse_automatic_expiry(env.conv_store.get_automatic_expiry(session_id)).count
                    == 1
                )
            else:
                await _forwarder_echo(env.client, session_id, _TEXT, "settlement-echo")
                assert env.conv_store.list_pending_inputs(session_id) == []
            return
        if scenario == "flag_off_head":
            env.app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": ""})
            env.conv_store.set_labels(session_id, {STARTUP_LABEL: "cancelled"})
            conv = env.conv_store.get_conversation(session_id)
            assert conv is not None and conv.host_id is not None
            assert await startup._recover_session(
                env.app, session_id, _connect_host(env, conv.host_id)
            )
            delivery = startup._deliveries[(current_workspace_id(), session_id)]
            await asyncio.wait_for(asyncio.shield(delivery), timeout=5)
            assert env.conv_store.get_item(session_id, entry.id).status == "incomplete"
            assert sum(_TEXT in json.dumps(turn) for turn in forwarded) == 1
            return
        if scenario == "repair_flag_off":
            await startup._deliver(env.app, session_id, entry)
            assert env.conv_store.settle_pending_inputs(session_id, cancel=True) == [entry.id]
            env.app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": ""})
            conv = env.conv_store.get_conversation(session_id)
            assert conv is not None and conv.host_id is not None
            assert not await startup.accepts(conv, env.app)
            followup = await startup.enqueue(
                session_id,
                _message_event("Message with repair disabled"),
                user_id=None,
                headers=Headers(),
                first=False,
            )
            assert not await startup._recover_session(
                env.app, session_id, _connect_host(env, conv.host_id)
            )
            assert env.conv_store.get_item(session_id, entry.id).status == "incomplete"
            assert env.conv_store.get_item(session_id, followup.id).status == "in_progress"
            assert env.conv_store.get_labels(session_id, (STARTUP_LABEL,)) == {
                STARTUP_LABEL: "cancelled"
            }
            return
        if scenario.startswith("post_stop_pair_"):
            await startup._deliver(env.app, session_id, entry)
            assert env.conv_store.settle_pending_inputs(session_id, cancel=True) == [entry.id]
            conv = env.conv_store.get_conversation(session_id)
            assert conv is not None and conv.host_id is not None
            assert conv.labels[STARTUP_LABEL] == "cancelled"
            connection = _connect_host(env, conv.host_id)
            reached, release = threading.Event(), threading.Event()

            def pause_post_save_read(_conn, _cursor, statement, *_args):
                if (
                    (current_query_name() or "").endswith(".select_conversation_by_id")
                    and statement.lstrip().upper().startswith("SELECT")
                    and not reached.is_set()
                ):
                    reached.set()
                    assert release.wait(10)

            event.listen(
                env.conv_store._conv_engine, "before_cursor_execute", pause_post_save_read
            )
            first_save = asyncio.create_task(
                startup.enqueue(
                    session_id,
                    _message_event("First input after Stop"),
                    user_id=None,
                    headers=Headers(),
                    first=False,
                )
            )
            try:
                assert await asyncio.to_thread(reached.wait, 5)
                # The first input is committed; its post-save read has not closed the queue.
                assert env.conv_store.get_labels(session_id, (STARTUP_LABEL,)) == {
                    STARTUP_LABEL: "cancelled"
                }
                if scenario == "post_stop_pair_accepts":
                    assert not await startup.accepts(conv, env.app)
                elif scenario == "post_stop_pair_reconnect":
                    assert not await startup._recover_session(env.app, session_id, connection)
                second = await startup.enqueue(
                    session_id,
                    _message_event("Second input after Stop"),
                    user_id=None,
                    headers=Headers(),
                    first=False,
                )
                release.set()
                first = await asyncio.wait_for(first_save, timeout=5)
                assert first.status == second.status == "in_progress"
                for saved in (first, second):
                    await startup._deliver(env.app, session_id, saved)
                    assert env.conv_store.get_item(session_id, saved.id).status == "incomplete"
                for title in ("First input after Stop", "Second input after Stop"):
                    assert sum(title in json.dumps(turn) for turn in forwarded) == 1
                assert env.conv_store.get_item(session_id, entry.id).status == "failed"
            finally:
                release.set()
                event.remove(
                    env.conv_store._conv_engine, "before_cursor_execute", pause_post_save_read
                )
                first_save.cancel()
                await asyncio.gather(first_save, return_exceptions=True)
            return
        if scenario in ("claim_before_commit", "claim_after_commit", "late_during_stop"):
            reached, release = threading.Event(), threading.Event()
            late_inputs = []
            pending_id = pending_inputs.make_pending_id(session_id, entry.id)
            if scenario == "late_during_stop":
                pending_inputs.record(session_id, _INPUT["data"]["content"], stable_id=entry.id)

            def before_transaction(_conn, _cursor, statement, *_args):
                operation = (current_query_name() or "").rsplit(".", 1)[-1]
                upper = statement.lstrip().upper()
                opening = upper == "BEGIN IMMEDIATE" or (
                    "FROM CONVERSATIONS" in upper and "FOR UPDATE" in upper
                )
                if not opening:
                    return
                if scenario == "claim_before_commit" and operation == "transition_pending_input":
                    if not reached.is_set():
                        reached.set()
                        assert release.wait(10)
                elif scenario == "late_during_stop" and operation == "settle_pending_inputs":
                    if late_inputs:
                        return
                    assert env.conv_store.transition_pending_input(
                        session_id,
                        entry.id,
                        expected="in_progress",
                        status="incomplete",
                        created_at=entry.created_at,
                    )
                    late_inputs.extend(
                        env.conv_store.append(
                            session_id,
                            [
                                NewConversationItem(
                                    type="message",
                                    response_id=PENDING_INPUT_RESPONSE_ID,
                                    status="in_progress",
                                    stable_id=uuid4().hex,
                                    data=MessageData(
                                        role="user",
                                        content=[
                                            {
                                                "type": "input_text",
                                                "text": "Late input during Stop",
                                            }
                                        ],
                                    ),
                                )
                            ],
                        )
                    )

            def after_claim_commit(_session):
                if (
                    scenario == "claim_after_commit"
                    and (current_query_name() or "").endswith(".transition_pending_input")
                    and not reached.is_set()
                ):
                    reached.set()
                    assert release.wait(10)

            event.listen(env.conv_store._conv_engine, "before_cursor_execute", before_transaction)
            event.listen(Session, "after_commit", after_claim_commit)
            delivery = stop = None
            try:
                if scenario == "late_during_stop":
                    await startup.cancel(session_id)
                    assert len(late_inputs) == 1
                    assert env.conv_store.get_item(session_id, late_inputs[0].id) is None
                else:
                    delivery = asyncio.create_task(startup._deliver(env.app, session_id, entry))
                    assert await asyncio.to_thread(reached.wait, 5)
                    assert env.conv_store.get_item(session_id, entry.id).status == (
                        "incomplete" if scenario == "claim_after_commit" else "in_progress"
                    )
                    stop = asyncio.create_task(startup.cancel(session_id))
                    await poll_until_async(lambda: delivery.cancelling() > 0, timeout_s=5)
                    assert not stop.done() and not delivery.done()
                    release.set()
                    await asyncio.wait_for(stop, timeout=5)
                    assert delivery.cancelled()
                expected = [] if scenario == "claim_before_commit" else [(entry.id, "failed")]
                assert [
                    (item.id, item.status)
                    for item in env.conv_store.list_pending_inputs(session_id)
                ] == expected
                assert pending_inputs.snapshot_for(session_id) == []
                assert (
                    env.conv_store.get_labels(session_id, (STARTUP_LABEL,)).get(STARTUP_LABEL)
                    != "cancelled"
                )
                queued, failed = await startup.snapshot(session_id)
                assert queued == []
                assert [item["pending_id"] for item in failed] == (
                    [pending_id] if expected else []
                )
                await startup._finish(session_id)
                monkeypatch.setattr("omnigent.server.startup_inputs._RECEIPT_TIMEOUT_S", 0)
                await startup._expire_unconfirmed(session_id, entry.id, pending_id)
                assert await startup.snapshot(session_id) == ([], failed)
                assert not [turn for turn in forwarded if turn.get("type") == "message"]
            finally:
                release.set()
                event.remove(
                    env.conv_store._conv_engine, "before_cursor_execute", before_transaction
                )
                event.remove(Session, "after_commit", after_claim_commit)
                for task in (delivery, stop):
                    if task is not None:
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
            return
        if scenario in ("handed_over_automatic", "automatic_expiry_before_settlement"):
            await startup.cancel(session_id)
            for features, expected_count in (("", 0), ("saved_message_delivery", 1), ("", 1)):
                automatic = await startup.enqueue(
                    session_id,
                    _message_event("Submitted automatic update"),
                    user_id=None,
                    headers=Headers(),
                    first=False,
                    automatic="ticket_update",
                )
                await startup._deliver(env.app, session_id, automatic)
                assert env.conv_store.get_item(session_id, automatic.id).status == "incomplete"
                # A live switch after handover controls this Stop's count.
                env.app.state.feature_flags = resolve_feature_flags(
                    {"OMNIGENT_FEATURES": features}
                )
                if scenario == "automatic_expiry_before_settlement":
                    reached, release = threading.Event(), threading.Event()

                    def pause_stop_commit(_session, *, reached=reached, release=release):
                        if (current_query_name() or "").endswith(
                            ".settle_pending_inputs"
                        ) and not reached.is_set():
                            reached.set()
                            assert release.wait(10)

                    event.listen(Session, "after_commit", pause_stop_commit)
                    stop = asyncio.create_task(startup.cancel(session_id))
                    try:
                        assert await asyncio.to_thread(reached.wait, 5)
                        assert env.conv_store.get_labels(session_id, (STARTUP_LABEL,)) == {
                            STARTUP_LABEL: "cancelled"
                        }
                        with monkeypatch.context() as deadline:
                            deadline.setattr(
                                "omnigent.server.startup_inputs._RECEIPT_TIMEOUT_S", 0
                            )
                            await startup._expire_unconfirmed(
                                session_id,
                                automatic.id,
                                pending_inputs.make_pending_id(session_id, automatic.id),
                            )
                        assert env.conv_store.get_item(session_id, automatic.id) is None
                        ledger = parse_automatic_expiry(
                            env.conv_store.get_automatic_expiry(session_id)
                        )
                        assert ledger.count == expected_count
                        release.set()
                        await asyncio.wait_for(stop, timeout=5)
                    finally:
                        release.set()
                        event.remove(Session, "after_commit", pause_stop_commit)
                        stop.cancel()
                        await asyncio.gather(stop, return_exceptions=True)
                else:
                    await startup.cancel(session_id)
                    if not features:
                        assert (
                            env.conv_store.get_item(session_id, automatic.id).status
                            == "incomplete"
                        )
                        assert env.conv_store.get_labels(session_id, (STARTUP_LABEL,)) == {
                            STARTUP_LABEL: "cancelled"
                        }
                        with monkeypatch.context() as deadline:
                            deadline.setattr(
                                "omnigent.server.startup_inputs._RECEIPT_TIMEOUT_S", 0
                            )
                            await startup._expire_unconfirmed(
                                session_id,
                                automatic.id,
                                pending_inputs.make_pending_id(session_id, automatic.id),
                            )
                assert env.conv_store.get_item(session_id, automatic.id) is None
                ledger = parse_automatic_expiry(env.conv_store.get_automatic_expiry(session_id))
                assert ledger.count == expected_count
                await startup._finish(session_id)
            return
        if repairing:
            peer_event = _message_event("Another agent's message")
            peer_event.data["origin"] = "session_message"
            peer = await startup.enqueue(
                session_id,
                peer_event,
                user_id=None,
                headers=Headers(),
                first=False,
            )
            automatic = []
            for title in ("Unsent update", "Submitted update"):
                automatic.append(
                    await startup.enqueue(
                        session_id,
                        _message_event(title),
                        user_id=None,
                        headers=Headers(),
                        first=False,
                        automatic="ticket_update",
                    )
                )
            # Older Stop retained submitted inputs and the cancelled label.
            for submitted in (entry, peer, *automatic):
                assert env.conv_store.transition_pending_input(
                    session_id,
                    submitted.id,
                    expected="in_progress",
                    status="incomplete",
                    created_at=submitted.created_at,
                )
            env.conv_store.set_labels(session_id, {STARTUP_LABEL: "cancelled"})
            if scenario == "repair_index_order":
                pending_inputs.reset_for_tests()
                assert pending_inputs.pending_id_for_stable_id(session_id, entry.id) is None
            else:
                pending_id = pending_inputs.record(
                    session_id, _INPUT["data"]["content"], stable_id=entry.id
                )
                pending_inputs.mark_interrupted(session_id, [pending_id])
            queued_after_stop = []
            if scenario == "repair_with_post_stop_messages":
                queued_after_stop = env.conv_store.append(
                    session_id,
                    [
                        NewConversationItem(
                            type="message",
                            response_id=PENDING_INPUT_RESPONSE_ID,
                            status="in_progress",
                            data=MessageData(
                                role="user", content=[{"type": "input_text", "text": title}]
                            ),
                        )
                        for title in ("Queued after Stop A", "Queued after Stop B")
                    ],
                )
            if scenario in (
                "repair_with_post_stop_messages",
                "repair_index_order",
            ):
                conv = env.conv_store.get_conversation(session_id)
                assert conv is not None and conv.host_id is not None
                with recorded_statements(
                    engines=[env.conv_store._conv_engine], own_work_only=True
                ) as repair_statements:
                    await startup._recover_session(
                        env.app, session_id, _connect_host(env, conv.host_id)
                    )
                if scenario == "repair_index_order":
                    repair_reads = [
                        statement
                        for statement in repair_statements
                        if "FROM conversation_items" in statement and "ORDER BY" in statement
                    ]
                    assert len(repair_reads) == 2
                    for repair_sql in repair_reads:
                        assert "ORDER BY conversation_items.id" in repair_sql
                        assert "LIMIT" in repair_sql
                        assert "position" not in repair_sql.split("WHERE", 1)[1]
            for queued in queued_after_stop:
                assert env.conv_store.get_item(session_id, queued.id).status == "in_progress"
                await startup._deliver(env.app, session_id, queued)
                assert env.conv_store.get_item(session_id, queued.id).status == "incomplete"
                title = queued.data.model_dump()["content"][0]["text"]
                assert sum(title in json.dumps(turn) for turn in forwarded) == 1
        else:
            if scenario in (
                "post_stop",
                "late_echo",
                "retry_after_stop",
                "resend_after_stop",
            ):
                await startup._deliver(env.app, session_id, entry)
                assert env.conv_store.get_item(session_id, entry.id).status == "incomplete"
                if scenario == "retry_after_stop":
                    receipt_key = (current_workspace_id(), session_id, entry.id)
                    original_watch = startup._receipt_watches[receipt_key]
                    advance_receipts(590)
                elif scenario == "late_echo":
                    pending_inputs.reset_for_tests()
                unsent = await startup.enqueue(
                    session_id,
                    _message_event("Unsent follow-up"),
                    user_id=None,
                    headers=Headers(),
                    first=False,
                )
            response = await env.client.post(
                f"/v1/sessions/{session_id}/events", json={"type": "interrupt"}
            )
            assert response.status_code == 202, response.text
            assert env.conv_store.get_item(session_id, unsent.id) is None

        if scenario in ("post_stop", "repair_message"):
            followup = await startup.enqueue(
                session_id,
                _message_event("Message after Stop"),
                user_id=None,
                headers=Headers(),
                first=False,
            )
            assert followup.status == "in_progress"
            await startup._deliver(env.app, session_id, followup)
            assert env.conv_store.get_item(session_id, followup.id).status == "incomplete"
            assert any("Message after Stop" in json.dumps(turn) for turn in forwarded)

        expected_failed = (
            [entry.id, peer.id]
            if repairing
            else (
                [entry.id]
                if scenario
                in (
                    "post_stop",
                    "late_echo",
                    "retry_after_stop",
                    "resend_after_stop",
                )
                else []
            )
        )
        kept = env.conv_store.list_pending_inputs(session_id)
        assert [item.id for item in kept if item.status == "failed"] == expected_failed
        assert env.conv_store.get_conversation(session_id).labels.get(STARTUP_LABEL) != "cancelled"
        _, failed = await startup.snapshot(session_id)
        assert [item["pending_id"] for item in failed] == [
            pending_inputs.make_pending_id(session_id, item_id) for item_id in expected_failed
        ]
        if expected_failed:
            notes = [
                item.data.message
                for item in env.conv_store.list_items(session_id).data
                if isinstance(item.data, ErrorData)
            ]
            assert any("Check the terminal" in note and "send it again" in note for note in notes)
            if repairing:
                assert all(
                    env.conv_store.get_item(session_id, item.id) is None for item in automatic
                )
                ledger = parse_automatic_expiry(env.conv_store.get_automatic_expiry(session_id))
                assert ledger.count == 2
                assert await startup._catch_up(env.app, session_id)
                assert not await startup._catch_up(env.app, session_id)
                catch_up = [
                    item
                    for item in env.conv_store.list_pending_inputs(session_id)
                    if "Catch-up:" in json.dumps(item.data.model_dump())
                ]
                assert len(catch_up) == 1
                assert "about 2 automatic updates" in json.dumps(catch_up[0].data.model_dump())
            if scenario in ("late_echo", "retry_after_stop", "resend_after_stop"):
                assert pending_inputs.snapshot_for(session_id) == []
                if scenario == "retry_after_stop":
                    advance_receipts(591)
                    assert (await startup.retry(session_id)).changed
                    await startup._deliver(
                        env.app, session_id, env.conv_store.get_item(session_id, entry.id)
                    )
                    assert env.conv_store.get_item(session_id, entry.id).status == "incomplete"
                    assert sum(_TEXT in json.dumps(turn) for turn in forwarded) == 2
                    retry_watch = startup._receipt_watches[receipt_key]
                    advance_receipts(600)
                    await asyncio.gather(original_watch, return_exceptions=True)
                    assert env.conv_store.get_item(session_id, entry.id).status == "incomplete"
                    assert startup._receipt_watches[receipt_key] is retry_watch
                    assert receipt_key in startup._sent_at and not retry_watch.done()
                    advance_receipts(1190)
                    assert env.conv_store.get_item(session_id, entry.id).status == "incomplete"
                    advance_receipts(1191)
                    await asyncio.wait_for(asyncio.shield(retry_watch), timeout=5)
                    assert env.conv_store.get_item(session_id, entry.id).status == "failed"
                    assert (await startup.retry(session_id)).changed
                    await startup._deliver(
                        env.app, session_id, env.conv_store.get_item(session_id, entry.id)
                    )
                    assert sum(_TEXT in json.dumps(turn) for turn in forwarded) == 3
                elif scenario == "resend_after_stop":
                    if resend_settlement in ("second_stop", "receipt_expiry"):
                        original_id = pending_inputs.make_pending_id(session_id, entry.id)
                        # Resume the saved submission while its original receipt is retained.
                        assert env.conv_store.transition_pending_input(
                            session_id, entry.id, expected="failed", status="in_progress"
                        )
                        if resend_settlement == "receipt_expiry":
                            advance_receipts(591)
                        await startup._deliver(
                            env.app, session_id, env.conv_store.get_item(session_id, entry.id)
                        )
                        [active] = pending_inputs.snapshot_for(session_id)
                        resend_id = active["pending_id"]
                        assert resend_id != original_id
                        assert pending_inputs.pending_ids(session_id) == [original_id, resend_id]
                        assert env.conv_store.get_item(session_id, entry.id).status == "incomplete"
                        assert sum(_TEXT in json.dumps(turn) for turn in forwarded) == 2
                        receipt_key = (current_workspace_id(), session_id, entry.id)
                        if resend_settlement == "second_stop":
                            await startup.cancel(session_id)
                        else:
                            watch = startup._receipt_watches.pop(receipt_key)
                            watch.cancel()
                            await asyncio.gather(watch, return_exceptions=True)
                            startup._watch_receipt(session_id, entry.id)
                            recovered_watch = startup._receipt_watches[receipt_key]
                            await poll_until_async(
                                lambda: any(
                                    deadline == 1191 and not future.done()
                                    for deadline, future in receipt_waits
                                ),
                                timeout_s=5,
                            )
                            advance_receipts(600)
                            assert (
                                env.conv_store.get_item(session_id, entry.id).status
                                == "incomplete"
                            )
                            advance_receipts(1191)
                            await asyncio.wait_for(asyncio.shield(recovered_watch), timeout=5)
                            assert pending_inputs.pending_ids(session_id) == [original_id]
                        assert env.conv_store.get_item(session_id, entry.id).status == "failed"
                        assert pending_inputs.snapshot_for(session_id) == []
                        assert not pending_inputs.has_pending(session_id)
                        queued, [settled] = await startup.snapshot(session_id)
                        assert queued == []
                        assert settled["pending_id"] == original_id
                        assert settled["content"] == failed[0]["content"]
                        await _forwarder_echo(
                            env.client, session_id, _TEXT, "original-echo-after-resend-settled"
                        )
                        assert (
                            pending_inputs.delivery_attributes_for(session_id, original_id) == {}
                        )
                        assert pending_inputs.pending_ids(session_id) == (
                            [resend_id] if resend_settlement == "second_stop" else []
                        )
                        assert not pending_inputs.has_pending(session_id)
                        assert await startup.snapshot(session_id) == ([], [])
                        return
                    intervening = await env.client.post(
                        f"/v1/sessions/{session_id}/events",
                        json={
                            **_INPUT,
                            "data": {
                                **_INPUT["data"],
                                "stable_id": uuid4().hex,
                                "content": [{"type": "input_text", "text": "Intervening message"}],
                            },
                        },
                    )
                    assert intervening.status_code == 202, intervening.text
                    resend = {
                        **_INPUT,
                        "data": {**_INPUT["data"], "stable_id": entry.id},
                    }
                    response = await env.client.post(
                        f"/v1/sessions/{session_id}/events", json=resend
                    )
                    assert response.status_code == 202, response.text
                    assert sum(_TEXT in json.dumps(turn) for turn in forwarded) == 2
                    active = next(
                        item
                        for item in pending_inputs.snapshot_for(session_id)
                        if item["pending_id"] == response.json()["pending_id"]
                    )
                    assert {
                        item["pending_id"] for item in pending_inputs.snapshot_for(session_id)
                    } == {intervening.json()["pending_id"], active["pending_id"]}
                    assert active["pending_id"] == response.json()["pending_id"]
                    repeated = await env.client.post(
                        f"/v1/sessions/{session_id}/events", json=resend
                    )
                    assert repeated.status_code == 202, repeated.text
                    assert repeated.json()["pending_id"] == active["pending_id"]
                    assert sum(_TEXT in json.dumps(turn) for turn in forwarded) == 2
                    if original_echo_first:
                        await _forwarder_echo(
                            env.client, session_id, _TEXT, "original-native-echo"
                        )
                        assert [
                            item["pending_id"] for item in pending_inputs.snapshot_for(session_id)
                        ] == [intervening.json()["pending_id"], active["pending_id"]]
                        assert env.conv_store.get_item(session_id, entry.id) is None
                    await _forwarder_echo(
                        env.client, session_id, "Intervening message", "intervening-echo"
                    )
                    assert [
                        item["pending_id"] for item in pending_inputs.snapshot_for(session_id)
                    ] == [active["pending_id"]]
                    if not original_echo_first:
                        assert env.conv_store.get_item(session_id, entry.id).status == "failed"
                await _forwarder_echo(env.client, session_id, _TEXT, "delayed-native-echo")
                assert env.conv_store.list_pending_inputs(session_id) == []
                assert await startup.snapshot(session_id) == ([], [])
                delivered = [
                    item
                    for item in env.conv_store.list_items(session_id).data
                    if isinstance(item.data, MessageData)
                    and _TEXT in json.dumps(item.data.model_dump())
                ]
                assert len(delivered) == (2 if original_echo_first else 1)
                assert not any(
                    isinstance(item.data, ErrorData)
                    and item.data.code == "native_prompt_not_recorded"
                    for item in env.conv_store.list_items(session_id).data
                )
                assert not (await startup.retry(session_id)).changed
                return
            monkeypatch.setattr("omnigent.server.startup_inputs._RECEIPT_TIMEOUT_S", 0)
            await startup._expire_unconfirmed(session_id, entry.id, entry.id)
            assert env.conv_store.get_item(session_id, entry.id).status == "failed"
            _, failed_after_timeout = await startup.snapshot(session_id)
            assert failed_after_timeout == failed
            if scenario == "repair_index_order":
                assert pending_inputs.snapshot_for(session_id) == []
                for repaired, text in ((entry, _TEXT), (peer, "Another agent's message")):
                    await _forwarder_echo(env.client, session_id, text, f"late-{repaired.id}")
                    delivered = [
                        item
                        for item in env.conv_store.list_items(session_id).data
                        if isinstance(item.data, MessageData)
                        and text in json.dumps(item.data.model_dump())
                    ]
                    assert len(delivered) == 1
                    assert env.conv_store.get_item(session_id, repaired.id) is None
                assert (await startup.snapshot(session_id))[1] == []
                assert [item.id for item in env.conv_store.list_pending_inputs(session_id)] == [
                    catch_up[0].id
                ]
    finally:
        await runner.aclose()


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
    assert not (await startup.retry(session_id)).changed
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

    refused, idle_scans = [0], [0]
    waits_out_move = startup._waits_out_session_move
    list_work = env.conv_store.list_host_startup_work_page

    async def count_refusals(*args: Any) -> bool:
        waited = await waits_out_move(*args)
        refused[0] += waited
        return waited

    def count_idle_scans(*args: Any, **kwargs: Any) -> tuple[list[str], str | None]:
        page = list_work(*args, **kwargs)
        if page == ([], None):
            idle_scans[0] += 1
        return page

    monkeypatch.setattr(startup, "_waits_out_session_move", count_refusals)
    monkeypatch.setattr(env.conv_store, "list_host_startup_work_page", count_idle_scans)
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
        # Settled sessions are filtered out of recovery; an empty host scan
        # must not deliver the input again.
        delivered_at = idle_scans[0]
        wake_startup_worker(host_id)
        await poll_until_async(lambda: idle_scans[0] > delivered_at, timeout_s=10)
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
    startup = ManagedStartupInputs(env.conv_store, env.app.state.host_registry)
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
    # A late fragment without a settlement marker cannot attach to pending startup.
    env.conv_store.set_labels(session_id, {"omnigent.startup.failure.0": "previous launch failed"})
    assert not env.conv_store.get_labels(session_id, ("omnigent.startup.failure.0",))
    connection = _connect_host(env, host_id)
    startup = env.app.state.startup_inputs
    assert await startup._recover_session(env.app, session_id, connection) is False
    conv = env.conv_store.get_conversation(session_id)
    assert conv is not None and STARTUP_LABEL not in conv.labels
    assert not any(key.startswith("omnigent.startup.failure.") for key in conv.labels)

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

    async def deliver(_app: Any, _session_id: str, item: Any, **_: Any) -> None:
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
        assert (await startup.retry(session_id)).changed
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


def _echoing_dispatch(
    env: _Env, forwarded: list[tuple[str, float]], echoes: list[asyncio.Task[None]], withheld: str
) -> Any:
    """Take each saved input as a native session does, and echo all but *withheld* at once."""

    async def dispatch(context: StartupInputContext, session_id: str, event: SessionEventInput):
        text = event.data["content"][-1]["text"]
        assert await context.claim(env.conv_store, session_id)
        forwarded.append((text, time.time()))
        pending_id = pending_inputs.record(
            session_id, [{"type": "input_text", "text": text}], stable_id=context.input_id
        )
        if text != withheld:
            echo = _forwarder_echo(env.client, session_id, text, f"echo-{context.input_id}")
            echoes.append(asyncio.create_task(echo))
        return {"queued": True, "pending_id": pending_id}

    return dispatch


async def _forwarder_echo(
    client: httpx.AsyncClient, session_id: str, text: str, source_id: str
) -> None:
    """Post a transcript echo the way the native forwarder does, keyed by its source id."""
    resp = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={
            "type": "external_conversation_item",
            "data": {
                "item_type": "message",
                "item_data": {"role": "user", "content": [{"type": "input_text", "text": text}]},
                "response_id": "resp_claude_echo",
                "source_id": source_id,
            },
        },
    )
    assert resp.status_code in (200, 201, 202), resp.text


def _message_event(text: str) -> SessionEventInput:
    content = [{"type": "input_text", "text": text}]
    return SessionEventInput.model_validate(
        {"type": "message", "data": {"role": "user", "content": content}}
    )


def _tunnel_runner(env: _Env, session_id: str) -> None:
    """Bind the session to a runner whose tunnel this server holds, so its inputs drain here."""
    from omnigent.runner.transports.ws_tunnel.frames import HelloFrame
    from omnigent.runner.transports.ws_tunnel.registry import TunnelRegistry

    runner_id = uuid4().hex
    env.conv_store.set_runner_id(session_id, runner_id)
    tunnels = TunnelRegistry()
    hello = HelloFrame(runner_version="0.0.0", frame_protocol_version=1)
    tunnels.register(runner_id, AsyncMock(), hello)
    env.app.state.tunnel_registry = tunnels


async def test_withheld_echo_holds_later_inputs_for_one_hold_period(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A withheld echo holds the inputs behind it one hold period; each goes out once, in order."""
    env = startup_env
    env.app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "saved_message_delivery"}
    )
    hold_s = 0.5
    monkeypatch.setattr("omnigent.server.startup_inputs._RECEIPT_HOLD_S", hold_s)
    session_id = await _create(env, name=CLAUDE_NATIVE_CODING_AGENT.agent_name)
    _tunnel_runner(env, session_id)
    startup = env.app.state.startup_inputs
    forwarded: list[tuple[str, float]] = []
    echoes: list[asyncio.Task[None]] = []
    startup.dispatch = _echoing_dispatch(env, forwarded, echoes, withheld=_TEXT)
    # Automatic kinds go out in the order they were saved, between people's messages.
    queued = [
        ("Automatic ticket update", "ticket_update"),
        ("Second message", None),
        ("Third message", None),
        ("Automatic digest", "ticket_update"),
    ]
    for text, automatic in queued:
        await startup.enqueue(
            session_id,
            _message_event(text),
            user_id=None,
            headers=Headers(),
            first=False,
            automatic=automatic,
        )
    await startup.deliver_pending(env.app, session_id)
    expected = [
        _TEXT,
        "Automatic ticket update",
        "Second message",
        "Third message",
        "Automatic digest",
    ]
    try:
        await poll_until_async(lambda: len(forwarded) == len(expected), timeout_s=10)
        assert [text for text, _ in forwarded] == expected
        # The rest waited out the head's hold before going out.
        assert forwarded[1][1] - forwarded[0][1] >= hold_s
        # The later inputs' echoes land first; the withheld head is still awaiting its own.
        await asyncio.gather(*echoes)
        items = (await env.client.get(f"/v1/sessions/{session_id}/items")).json()["data"]
        assert [item for item in items if item.get("type") == "error"] == []
        [head] = env.conv_store.list_pending_inputs(session_id)
        assert head.status == "incomplete"

        await _forwarder_echo(env.client, session_id, _TEXT, f"echo-{head.id}")
        assert env.conv_store.list_pending_inputs(session_id) == []
        items = (await env.client.get(f"/v1/sessions/{session_id}/items")).json()["data"]
        assert [item for item in items if item.get("type") == "error"] == []
        transcript = [
            block["text"]
            for item in items
            if item.get("type") == "message"
            for block in item.get("content", [])
            if block.get("type") == "input_text"
        ]
        assert [transcript.count(text) for text in expected] == [1] * len(expected)
    finally:
        await startup.shutdown()


async def test_restart_keeps_a_withheld_echo_holding_later_inputs(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restart keeps the recorded send time, so the input behind a withheld echo still waits."""
    env = startup_env
    env.app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "saved_message_delivery"}
    )
    hold_s = 0.5
    monkeypatch.setattr("omnigent.server.startup_inputs._RECEIPT_HOLD_S", hold_s)
    session_id = await _create(env, name=CLAUDE_NATIVE_CODING_AGENT.agent_name)
    _tunnel_runner(env, session_id)
    startup = env.app.state.startup_inputs
    forwarded: list[tuple[str, float]] = []
    echoes: list[asyncio.Task[None]] = []
    startup.dispatch = _echoing_dispatch(env, forwarded, echoes, withheld=_TEXT)
    await startup.enqueue(
        session_id, _message_event("Second message"), user_id=None, headers=Headers(), first=False
    )
    await startup.deliver_pending(env.app, session_id)
    await poll_until_async(lambda: len(forwarded) == 1, timeout_s=10)
    # The dispatch records the send before its send time is persisted; restart only after that.
    await poll_until_async(
        lambda: (
            (conv := env.conv_store.get_conversation(session_id)) is not None
            and SENT_AT_LABEL in conv.labels
        ),
        timeout_s=10,
    )
    await startup.shutdown()

    restarted = ManagedStartupInputs(env.conv_store, env.app.state.host_registry)
    restarted.dispatch = _echoing_dispatch(env, forwarded, echoes, withheld=_TEXT)
    try:
        await restarted.deliver_pending(env.app, session_id)
        await poll_until_async(lambda: len(forwarded) == 2, timeout_s=10)
        assert [text for text, _ in forwarded] == [_TEXT, "Second message"]
        assert forwarded[1][1] - forwarded[0][1] >= hold_s
    finally:
        await restarted.shutdown()


def _withholding_dispatch(env: _Env, submitted: list[str]) -> Any:
    """Take each saved input as a native session does, and never echo it."""

    async def dispatch(context: StartupInputContext, session_id: str, event: SessionEventInput):
        text = event.data["content"][-1]["text"]
        assert await context.claim(env.conv_store, session_id)
        submitted.append(text)
        pending_id = pending_inputs.record(
            session_id, [{"type": "input_text", "text": text}], stable_id=context.input_id
        )
        return {"queued": True, "pending_id": pending_id}

    return dispatch


async def test_restart_rebuilds_receipts_in_the_order_inputs_were_sent(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Inputs go out in saved order, so a restart's receipt cache matches each echo as sent."""
    env = startup_env
    env.app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "saved_message_delivery"}
    )
    monkeypatch.setattr("omnigent.server.startup_inputs._RECEIPT_HOLD_S", 0.5)
    session_id = await _create(env, name=CLAUDE_NATIVE_CODING_AGENT.agent_name, initial_input=None)
    _tunnel_runner(env, session_id)
    startup = env.app.state.startup_inputs
    submitted: list[str] = []
    startup.dispatch = _withholding_dispatch(env, submitted)
    automatic_text, typed_text = "Automatic ticket update", "Typed follow-up"
    await startup.enqueue(
        session_id,
        _message_event(automatic_text),
        user_id=None,
        headers=Headers(),
        first=False,
        automatic="ticket_update",
    )
    await startup.enqueue(
        session_id, _message_event(typed_text), user_id=None, headers=Headers(), first=False
    )
    await startup.deliver_pending(env.app, session_id)
    await poll_until_async(lambda: len(submitted) == 2, timeout_s=10)
    assert submitted == [automatic_text, typed_text]
    assert [item.status for item in env.conv_store.list_pending_inputs(session_id)] == [
        "incomplete",
        "incomplete",
    ]
    await startup.shutdown()

    pending_inputs.reset_for_tests()
    restarted = ManagedStartupInputs(env.conv_store, env.app.state.host_registry)
    restarted.dispatch = _withholding_dispatch(env, submitted)
    try:
        await restore_pending_inputs(env.conv_store, session_id)
        await restarted.deliver_pending(env.app, session_id)
        for index, text in enumerate(submitted):
            response = await env.client.post(
                f"/v1/sessions/{session_id}/events",
                json={
                    "type": "external_conversation_item",
                    "data": {
                        "item_type": "message",
                        "item_data": {
                            "role": "user",
                            "content": [{"type": "input_text", "text": text}],
                        },
                        "response_id": "native-transcript",
                        "source_id": f"native-transcript:{index}",
                    },
                },
            )
            assert response.status_code == 202, response.text
        assert env.conv_store.list_pending_inputs(session_id) == []
        assert submitted == [automatic_text, typed_text]
        assert not [
            notice
            for notice in env.conv_store.list_items(session_id).data
            if isinstance(notice.data, ErrorData)
        ]
        items = (await env.client.get(f"/v1/sessions/{session_id}/items")).json()["data"]
        transcript = [
            block["text"]
            for item in items
            if item.get("type") == "message"
            for block in item.get("content", [])
            if block.get("type") == "input_text"
        ]
        assert [transcript.count(text) for text in submitted] == [1, 1]
    finally:
        await restarted.shutdown()


async def test_release_past_an_unconfirmed_input_keeps_the_drain_backoff(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Releases past one unconfirmed input share the drain's backoff, not a fresh one each."""
    env = startup_env
    env.app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "saved_message_delivery"}
    )
    released = ["Released one", "Released two", "Released three"]
    # A hold long enough for the backoff to climb.
    monkeypatch.setattr("omnigent.server.startup_inputs._RECEIPT_HOLD_S", 2.0)
    session_id = await _create(env, name=CLAUDE_NATIVE_CODING_AGENT.agent_name, initial_input=None)
    _tunnel_runner(env, session_id)
    startup = env.app.state.startup_inputs
    submitted: list[str] = []
    startup.dispatch = _withholding_dispatch(env, submitted)
    head_text = "Unconfirmed head"
    await startup.enqueue(
        session_id, _message_event(head_text), user_id=None, headers=Headers(), first=False
    )
    await startup.deliver_pending(env.app, session_id)
    await poll_until_async(lambda: submitted == [head_text], timeout_s=10)

    store_reads: list[str] = []
    for method in ("get_conversation", "list_pending_inputs"):
        original = getattr(startup.conversations, method)

        def counted(*args: Any, _original=original, _method=method, **kwargs: Any) -> Any:
            store_reads.append(_method)
            return _original(*args, **kwargs)

        monkeypatch.setattr(startup.conversations, method, counted)
    for text in released:
        await startup.enqueue(
            session_id, _message_event(text), user_id=None, headers=Headers(), first=False
        )
    try:
        await poll_until_async(lambda: len(submitted) == 1 + len(released), timeout_s=10)
        assert submitted == [head_text, *released]
        # Each drain pass reads the pending inputs once, so the releases share one backoff.
        passes = store_reads.count("list_pending_inputs")
        assert passes <= 8, f"{passes} drain passes, {len(store_reads)} store reads"
    finally:
        await startup.shutdown()


_RECEIPT_DEADLINE_S = 600.0


class _VirtualDrainClock:
    """Run the drain's waits on virtual time: each wait advances the clock and returns at once.

    The drain's task ends cancelled once the clock reaches *end*.
    """

    def __init__(self, start: float, end: float) -> None:
        self.now = start
        self.end = end
        self.waits: list[float] = []

    def time_module(self) -> Any:
        from types import SimpleNamespace

        return SimpleNamespace(
            **{**vars(time), "time": lambda: self.now, "monotonic": lambda: self.now}
        )

    def asyncio_module(self) -> Any:
        from types import SimpleNamespace

        return SimpleNamespace(**{**vars(asyncio), "wait_for": self.wait_for})

    async def wait_for(self, awaitable: Any, *, timeout: float) -> Any:
        awaitable.close()
        self.waits.append(timeout)
        self.now += timeout
        if self.now >= self.end:
            raise asyncio.CancelledError
        raise TimeoutError


def _doubling_retry_delay(attempts: int, *, base_seconds: float, max_seconds: float) -> float:
    """The drain's backoff without jitter, so each pass lands at a known time."""
    return min(max_seconds, base_seconds * 2 ** (attempts - 1))


@pytest.mark.parametrize(
    "followers",
    [[], ["Queued one", "Queued two"]],
    ids=["no_follower", "two_followers"],
)
async def test_flag_off_unconfirmed_input_holds_the_queue_on_main_cadence(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch, followers: list[str]
) -> None:
    """Flag off, an unconfirmed input holds everything behind it on main's polling schedule."""
    env = startup_env
    start = time.time()
    clock = _VirtualDrainClock(start, end=start + _RECEIPT_DEADLINE_S)
    monkeypatch.setattr("omnigent.server.startup_inputs.time", clock.time_module())
    monkeypatch.setattr("omnigent.server.startup_inputs.asyncio", clock.asyncio_module())
    monkeypatch.setattr("omnigent.server.startup_inputs.retry_delay", _doubling_retry_delay)
    session_id = await _create(env, name=CLAUDE_NATIVE_CODING_AGENT.agent_name, initial_input=None)
    _tunnel_runner(env, session_id)
    startup = env.app.state.startup_inputs
    submitted: list[str] = []
    startup.dispatch = _withholding_dispatch(env, submitted)
    reads: list[str] = []
    original_list_pending = startup.conversations.list_pending_inputs

    def counted_list_pending(*args: Any, **kwargs: Any) -> Any:
        reads.append("list_pending_inputs")
        return original_list_pending(*args, **kwargs)

    monkeypatch.setattr(startup.conversations, "list_pending_inputs", counted_list_pending)
    for text in [_TEXT, *followers]:
        await startup.enqueue(
            session_id, _message_event(text), user_id=None, headers=Headers(), first=False
        )
    try:
        assert await startup.deliver_pending(env.app, session_id)
        task, _ = startup._drains[(current_workspace_id(), session_id)]
        with contextlib.suppress(asyncio.CancelledError):
            await task
        # Only the head goes out: no follower is released past the unconfirmed input.
        assert submitted == [_TEXT]
        # Unjittered backoff: 0.25 s after the delivery, doubling to the 30 s cap. A 30 s
        # wake at the hold's end would cut the 16 s wait short and add a pass.
        assert clock.waits == [0.25, 1.0, 2.0, 4.0, 8.0, 16.0, *[30.0] * 19]
        assert reads == ["list_pending_inputs"] * len(clock.waits)
    finally:
        await startup.shutdown()


async def test_flag_off_restart_holds_the_queue_until_the_submitted_head_echoes(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flag off, after a restart, a queued input waits for the submitted head's echo."""
    env = startup_env
    session_id = await _create(env, name=CLAUDE_NATIVE_CODING_AGENT.agent_name, initial_input=None)
    _tunnel_runner(env, session_id)
    startup = env.app.state.startup_inputs
    submitted: list[str] = []
    startup.dispatch = _withholding_dispatch(env, submitted)
    head_text, follower_text = "Submitted head", "Queued follower"
    for text in (head_text, follower_text):
        await startup.enqueue(
            session_id, _message_event(text), user_id=None, headers=Headers(), first=False
        )
    await startup.deliver_pending(env.app, session_id)
    await poll_until_async(lambda: submitted == [head_text], timeout_s=10)
    await startup.shutdown()

    pending_inputs.reset_for_tests()
    restarted = ManagedStartupInputs(env.conv_store, env.app.state.host_registry)
    restarted.dispatch = _withholding_dispatch(env, submitted)
    passes: list[str] = []
    original_list_pending = restarted.conversations.list_pending_inputs

    def counted_list_pending(*args: Any, **kwargs: Any) -> Any:
        passes.append("list_pending_inputs")
        return original_list_pending(*args, **kwargs)

    monkeypatch.setattr(restarted.conversations, "list_pending_inputs", counted_list_pending)
    try:
        await restore_pending_inputs(env.conv_store, session_id)
        await restarted.deliver_pending(env.app, session_id)
        # Let several drain passes run while the head is unconfirmed.
        await poll_until_async(lambda: len(passes) >= 3, timeout_s=10)
        assert submitted == [head_text]
        [head, follower] = env.conv_store.list_pending_inputs(session_id)
        assert (head.status, follower.status) == ("incomplete", "in_progress")

        await _forwarder_echo(env.client, session_id, head_text, f"echo-{head.id}")
        await poll_until_async(lambda: submitted == [head_text, follower_text], timeout_s=10)
        [submitted_follower] = env.conv_store.list_pending_inputs(session_id)
        assert submitted_follower.id == follower.id and submitted_follower.status == "incomplete"
        await _forwarder_echo(env.client, session_id, follower_text, f"echo-{follower.id}")
        assert env.conv_store.list_pending_inputs(session_id) == []
        items = (await env.client.get(f"/v1/sessions/{session_id}/items")).json()["data"]
        assert [item for item in items if item.get("type") == "error"] == []
        transcript = [
            block["text"]
            for item in items
            if item.get("type") == "message"
            for block in item.get("content", [])
            if block.get("type") == "input_text"
        ]
        assert [transcript.count(text) for text in (head_text, follower_text)] == [1, 1]
    finally:
        await restarted.shutdown()


async def test_native_submission_without_saved_delivery_writes_no_send_time(
    startup_env: _Env,
) -> None:
    """With saved-message delivery off, a native submission writes no send-time label."""
    from tests._helpers.statements import is_write_statement, recorded_statements

    env = startup_env
    store = env.conv_store
    session_id = await _create(env, name=CLAUDE_NATIVE_CODING_AGENT.agent_name)
    _tunnel_runner(env, session_id)
    startup = env.app.state.startup_inputs
    forwarded: list[tuple[str, float]] = []
    echoes: list[asyncio.Task[None]] = []
    startup.dispatch = _echoing_dispatch(env, forwarded, echoes, withheld=_TEXT)
    entry = _bind(env, session_id)
    try:
        with recorded_statements(engines=[store._engine, store._conv_engine]) as statements:
            await startup._deliver_scoped(env.app, session_id, entry)
        writes = [statement for statement in statements if is_write_statement(statement)]
        assert len(forwarded) == 1
        conv = store.get_conversation(session_id)
        assert conv is not None and SENT_AT_LABEL not in conv.labels
        # The in-memory hold still applies with the flag off.
        assert startup._hold_end(env.app, conv, entry) is not None
        # Only the startup-label swap may write the label table; a send-time upsert would add one.
        label_writes = [statement for statement in writes if "conversation_labels" in statement]
        assert len(label_writes) == 1, label_writes
    finally:
        await startup.shutdown()
        await asyncio.gather(*echoes, return_exceptions=True)


_MALFORMED_SEND_TIMES = [
    pytest.param("nan", id="nan"),
    pytest.param("inf", id="inf"),
    pytest.param(str(time.time() + 3600), id="future"),
    pytest.param("soon", id="garbage"),
]
# Drain reads over the window below. A spinning drain reads thousands of rows; a settled one, tens.
_MALFORMED_TIME_READ_BOUND = 150


@pytest.mark.parametrize("raw_time", _MALFORMED_SEND_TIMES)
async def test_malformed_persisted_send_time_releases_the_next_input(
    startup_env: _Env, monkeypatch: pytest.MonkeyPatch, raw_time: str
) -> None:
    """A persisted send time that is not a real past time releases the next input on schedule."""
    from tests._helpers.statements import recorded_statements

    env = startup_env
    env.app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "saved_message_delivery"}
    )
    monkeypatch.setattr("omnigent.server.startup_inputs._RECEIPT_HOLD_S", 30.0)
    session_id = await _create(env, name=CLAUDE_NATIVE_CODING_AGENT.agent_name)
    _tunnel_runner(env, session_id)
    startup = env.app.state.startup_inputs
    forwarded: list[tuple[str, float]] = []
    echoes: list[asyncio.Task[None]] = []
    startup.dispatch = _echoing_dispatch(env, forwarded, echoes, withheld=_TEXT)
    await startup.enqueue(
        session_id, _message_event("Second message"), user_id=None, headers=Headers(), first=False
    )
    await startup.deliver_pending(env.app, session_id)
    await poll_until_async(lambda: len(forwarded) == 1, timeout_s=10)
    head = env.conv_store.list_pending_inputs(session_id)[0]
    await startup.shutdown()

    restarted = ManagedStartupInputs(env.conv_store, env.app.state.host_registry)
    restarted.dispatch = _echoing_dispatch(env, forwarded, echoes, withheld=_TEXT)
    try:
        # The stored value is what a restart reads; no in-memory send time survives it.
        env.conv_store.set_labels(session_id, {SENT_AT_LABEL: f"{head.id}:{raw_time}"})
        with recorded_statements(
            engines=[env.conv_store._engine, env.conv_store._conv_engine]
        ) as statements:
            await restarted.deliver_pending(env.app, session_id)
            await asyncio.sleep(3.0)
        reads = [
            statement
            for statement in statements
            if statement.lstrip().upper().startswith("SELECT")
        ]
        assert [text for text, _ in forwarded] == [_TEXT, "Second message"]
        assert len(reads) <= _MALFORMED_TIME_READ_BOUND, len(reads)
    finally:
        await restarted.shutdown()
        await asyncio.gather(*echoes, return_exceptions=True)


async def test_failed_send_time_write_keeps_the_delivery(startup_env: _Env, db_uri: str) -> None:
    """A send-time label the store refuses to write does not fail a submission already sent."""
    from omnigent.entities.conversation import ErrorData

    class _SendTimeWriteRefused(SqlAlchemyConversationStore):
        def set_labels(
            self, conversation_id: str, updates: dict[str, str], *args: Any, **kwargs: Any
        ) -> None:
            if SENT_AT_LABEL in updates:
                raise RuntimeError("label store refused the write")
            return super().set_labels(conversation_id, updates, *args, **kwargs)

    env = startup_env
    env.app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "saved_message_delivery"}
    )
    session_id = await _create(env, name=CLAUDE_NATIVE_CODING_AGENT.agent_name)
    _tunnel_runner(env, session_id)
    startup = env.app.state.startup_inputs
    startup.conversations = _SendTimeWriteRefused(db_uri)
    forwarded: list[tuple[str, float]] = []
    echoes: list[asyncio.Task[None]] = []
    startup.dispatch = _echoing_dispatch(env, forwarded, echoes, withheld=_TEXT)
    try:
        await startup.deliver_pending(env.app, session_id)
        await poll_until_async(lambda: len(forwarded) == 1, timeout_s=10)
        [head] = env.conv_store.list_pending_inputs(session_id)
        assert head.status == "incomplete"
        notices = [
            item
            for item in env.conv_store.list_items(session_id).data
            if isinstance(item.data, ErrorData)
        ]
        assert notices == []
    finally:
        await startup.shutdown()
        await asyncio.gather(*echoes, return_exceptions=True)


@pytest.mark.parametrize("features", ["", "saved_message_delivery"])
async def test_runner_recovery_full_failed_queue_stays_bounded(
    budget_app: FastAPI,
    features: str,
    caplog: pytest.LogCaptureFixture,
    db_uri: str,
) -> None:
    # A refused catch-up must keep its expiry ledger without starting another scan.
    from omnigent.db.utils import generate_agent_id
    from omnigent.stores.automatic_updates import record_expired_automatic
    from omnigent.stores.conversation_store import MAX_PENDING_INPUTS
    from tests._helpers.statements import recorded_statements
    from tests.server.integration.test_runner_tunnel_route import _connect_route, _send_hello

    app = budget_app
    app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": ""})
    caplog.set_level(logging.INFO)
    runner_id = "blocked-catch-up"
    startup = app.state.session_inputs
    store = app.state.runner_router._conversation_store
    communicator = await _connect_route(app, f"/v1/runners/{runner_id}/tunnel")
    try:
        await _send_hello(communicator, app.state.tunnel_registry, runner_id=runner_id)
        await poll_until_async(
            lambda: any(
                getattr(row, "event_name", None) == "runner_recovery"
                and row.attributes.get("outcome") == "completed"
                for row in caplog.records
            )
        )
        conv = store.create_conversation(agent_id=generate_agent_id(), runner_id=runner_id)
        store.append(
            conv.id,
            [
                NewConversationItem(
                    type="message",
                    response_id=PENDING_INPUT_RESPONSE_ID,
                    data=MessageData(role="user", content=[]),
                    status="failed",
                )
                for _ in range(MAX_PENDING_INPUTS)
            ],
        )
        record_expired_automatic(store, conv.id, trigger=uuid4().hex, since=1)
        original_count = store.get_automatic_expiry(conv.id)
        assert "omnigent.recovery.expired_automatic" not in store.get_conversation(conv.id).labels
        app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": features})
        with recorded_statements(db_uri) as statements:
            startup.runner_changed(app, runner_id)
            if features:
                worker = next(iter(startup._runner_workers.values()))[1]
                await asyncio.wait_for(asyncio.shield(worker), timeout=10)
                await poll_until_async(lambda: not startup._drains)
            else:
                assert statements == []
        assert not startup._runner_workers
        assert store.get_automatic_expiry(conv.id) == original_count
        assert len(store.list_pending_inputs(conv.id)) == MAX_PENDING_INPUTS
        warnings = [
            row
            for row in caplog.records
            if row.name == "omnigent.server.startup_inputs"
            and row.msg == "Admission refused catch-up for session %s: %s"
        ]
        assert len(warnings) == bool(features)
    finally:
        await startup.shutdown()
        await communicator.send_input({"type": "websocket.disconnect", "code": 1000})
        await communicator.wait(timeout=5)
        grace = [
            task
            for task in asyncio.all_tasks()
            if task.get_name().startswith(f"runner-disconnect-grace-{runner_id}")
        ]
        for task in grace:
            task.cancel()
        await asyncio.gather(*grace, return_exceptions=True)


@pytest.mark.parametrize(
    ("session_count", "scenario"),
    [
        (33, "idle"),
        (32, "idle"),
        (5, "idle"),
        (33, "busy_first_page"),
        (33, "wake_between_pages"),
        (33, "failed_reads"),
        (33, "later_page_fails_once"),
        (33, "later_page_fails_always"),
    ],
    ids=[
        "idle_two_pages",
        "idle_one_full_page",
        "idle_one_page",
        "busy_first_page",
        "wake_between_pages",
        "failed_reads",
        "later_page_fails_once",
        "later_page_fails_always",
    ],
)
async def test_host_recovery_backs_off_per_scan_not_per_page(
    startup_env: _Env,
    monkeypatch: pytest.MonkeyPatch,
    session_count: int,
    scenario: str,
) -> None:
    from types import SimpleNamespace

    from omnigent.server import startup_inputs

    env = startup_env
    startup = env.app.state.startup_inputs
    host_id = uuid4().hex
    connection = SimpleNamespace(registered_with_managed_token=True)
    hosts = Mock()
    hosts.get.return_value = connection
    session_ids = [f"{index:032x}" for index in range(session_count)]
    first_page = session_ids[:32]
    # Work appears in the scan after the idle wait has reached its 30 s cap.
    active_scan = 7
    completed_scans = 0
    between_pages = False
    later_page_failures = 0
    timeouts: list[float] = []

    def read_page(requested_host: str, *, after: str | None) -> list[str]:
        nonlocal completed_scans, between_pages, later_page_failures
        assert requested_host == host_id
        if scenario == "failed_reads":
            completed_scans += 1
            raise RuntimeError("temporarily unavailable")
        if (
            scenario.startswith("later_page_fails")
            and after is not None
            and completed_scans == active_scan
            and (scenario == "later_page_fails_always" or not later_page_failures)
        ):
            # The active scan's second page fails after its first page was recovered.
            later_page_failures += 1
            between_pages = False
            raise RuntimeError("temporarily unavailable")
        page = first_page if after is None else session_ids[32:]
        if after is not None:
            assert after == first_page[-1]
        between_pages = len(page) == 32
        if not between_pages:
            completed_scans += 1
        return page

    async def recover(_app: Any, session_id: str, _connection: Any, **_: Any) -> bool:
        # Only a session on the first page of the active scan has work.
        return (
            scenario == "busy_first_page"
            and completed_scans == active_scan
            and session_id == first_page[0]
        )

    async def wait_for(awaitable: Any, *, timeout: float) -> None:
        awaitable.close()
        timeouts.append(timeout)
        if completed_scans == 8 or later_page_failures == 4:
            hosts.get.return_value = None
        if scenario == "wake_between_pages" and completed_scans == active_scan and between_pages:
            # An input queued for a first-page session wakes the gap between pages.
            return
        raise TimeoutError

    monkeypatch.setattr(startup_inputs, "_feature_enabled", lambda *_: True)
    monkeypatch.setattr(startup, "hosts", hosts)
    monkeypatch.setattr(env.conv_store, "list_host_conversation_ids", read_page)
    monkeypatch.setattr(startup, "_recover_session", recover)
    monkeypatch.setattr(
        startup_inputs, "asyncio", SimpleNamespace(**{**vars(asyncio), "wait_for": wait_for})
    )
    startup.host_changed(env.app, host_id)
    [(_, worker, _)] = startup._workers.values()
    await asyncio.wait_for(worker, timeout=5)

    idle_delays = [0.5, 1, 2, 4, 8, 16, 30, 30]
    if scenario in ("busy_first_page", "wake_between_pages"):
        # The active scan revisits soon, even though its last page found nothing.
        idle_delays[active_scan] = 0.25
    # A scan that spans two pages waits a short fixed gap between them.
    spans_two_pages = session_count >= 32 and scenario != "failed_reads"
    per_scan = [[0.25, idle] if spans_two_pages else [idle] for idle in idle_delays]
    if scenario == "later_page_fails_once":
        # The failed scan is retried soon and completes; the idle backoff then restarts.
        per_scan[active_scan:] = [[0.25, 0.25], [0.25, 0.5]]
    elif scenario == "later_page_fails_always":
        # Only the first failure is retried soon; a page that keeps failing backs off.
        per_scan[active_scan:] = [[0.25, 0.25], [0.25, 0.5], [0.25, 1], [0.25, 2]]
    assert timeouts == [timeout for scan in per_scan for timeout in scan]
    assert not startup._workers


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
    forwarded = []
    runner = _stub_runner(
        monkeypatch, forwarded, status=503 if failed_stage == "prompt_send" else 202
    )
    if failed_stage == "runner_start":
        monkeypatch.setattr(
            "omnigent.server.routes.sessions._get_runner_client",
            AsyncMock(side_effect=ConnectionError("runner unavailable")),
        )
    elif failed_stage == "input_claim":
        original = env.conv_store.transition_pending_input

        def fail_claim(*args, **kwargs):
            if kwargs.get("status") == "incomplete":
                raise RuntimeError("claim unavailable")
            return original(*args, **kwargs)

        monkeypatch.setattr(env.conv_store, "transition_pending_input", fail_claim)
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
        if cancelled:
            with pytest.raises(asyncio.CancelledError, match="bookkeeping cancelled"):
                await startup._deliver(env.app, session_id, entry)
            assert env.conv_store.list_pending_inputs(session_id) == []
            assert not (await startup.retry(session_id)).changed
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
        # The drain starts its 5-second wait before the watch is seen, so this
        # bound still fails a slower poll. The extra second covers one thread-pool
        # hop on a busy runner after the wait ends.
        deadline = asyncio.get_running_loop().time() + 5.0 + 1.0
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
        remaining = max(0, deadline - asyncio.get_running_loop().time())
        await asyncio.wait_for(task, timeout=remaining)
        assert store.list_pending_inputs(session.id) == []
        assert not inputs._drains
    finally:
        await inputs.shutdown()


class _OneHost:
    """The host registry of a replica that holds one managed host's tunnel."""

    def __init__(self, host_id: str) -> None:
        from types import SimpleNamespace

        self.connection: Any = SimpleNamespace(host_id=host_id, registered_with_managed_token=True)

    def get(self, host_id: str) -> Any:
        connection = self.connection
        return connection if connection is not None and connection.host_id == host_id else None


class _WorkerClock:
    """Stand in for the host worker's ``asyncio``, recording its thread hops and passes.

    Hops go to the real ``asyncio.to_thread``. A pass ends at the first wait after the page
    read that reached the end of the host's sessions, under either page read.
    """

    def __init__(self, hosts: _OneHost, *, instant: bool, passes: int | None = None) -> None:
        self.hosts = hosts
        self.instant = instant
        self.passes = passes
        self.hops: list[tuple[str, tuple[Any, ...]]] = []
        self.completed = 0
        self._last_page = False

    async def to_thread(self, function: Any, /, *args: Any, **kwargs: Any) -> Any:
        name = getattr(function, "__name__", repr(function))
        self.hops.append((name, args))
        result = await asyncio.to_thread(function, *args, **kwargs)
        if name == "list_host_startup_work_page":
            self._last_page = result[1] is None
        elif name == "list_host_conversation_ids":
            self._last_page = len(result) < 32
        return result

    async def wait_for(self, awaitable: Any, *, timeout: float) -> Any:
        if self._last_page:
            self._last_page = False
            self.completed += 1
            if self.passes is not None and self.completed >= self.passes:
                self.hosts.connection = None
        if self.instant:
            awaitable.close()
            raise TimeoutError
        return await asyncio.wait_for(awaitable, timeout=timeout)

    def module(self) -> Any:
        from types import SimpleNamespace

        return SimpleNamespace(
            **{**vars(asyncio), "to_thread": self.to_thread, "wait_for": self.wait_for}
        )


def _scan_app(*features: str) -> Any:
    from types import SimpleNamespace

    from omnigent.server.feature_flags import FeatureFlags

    return SimpleNamespace(
        state=SimpleNamespace(
            feature_flags=FeatureFlags(enabled_features=frozenset(features)),
            tunnel_registry={},
        )
    )


def _bind_sessions(
    store: SqlAlchemyConversationStore, host_id: str, indexes: range, **options: Any
) -> list[str]:
    """Bind sessions with ids in index order, so a test knows where each falls on its pages."""
    return [
        store.create_conversation(
            conversation_id=f"{index:032x}",
            agent_id=uuid4().hex,
            runner_id=options.get("runner_id", uuid4().hex),
            host_id=host_id,
            workspace="/repo",
        ).id
        for index in indexes
    ]


def _saved_input(store: SqlAlchemyConversationStore, session_id: str, status: str) -> str:
    [item] = store.append(
        session_id,
        [
            NewConversationItem(
                type="message",
                response_id=PENDING_INPUT_RESPONSE_ID,
                status="in_progress",
                stable_id=uuid4().hex,
                data=MessageData(role="user", content=[{"type": "input_text", "text": _TEXT}]),
            )
        ],
    )
    if status != "in_progress":
        assert store.transition_pending_input(
            session_id, item.id, expected="in_progress", status=status
        )
    return item.id


def _record_recovery(inputs: ManagedStartupInputs, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Record deliveries and runner launches in place of the host round trips."""
    from types import SimpleNamespace

    effects = SimpleNamespace(delivered=[], launched=[])

    async def deliver(_app: Any, session_id: str, _item: Any, **_: Any) -> None:
        effects.delivered.append(session_id)

    async def launch(conv: Any, conversations: Any, *_: Any) -> _HostLaunchAttempt:
        effects.launched.append(conv.id)
        runner_id = uuid4().hex
        conversations.set_runner_id(conv.id, runner_id)
        return _HostLaunchAttempt(runner_id=runner_id, error_code=None, error=None)

    monkeypatch.setattr(inputs, "_deliver", deliver)
    monkeypatch.setattr("omnigent.server.routes.sessions._launch_runner_on_host", launch)
    return effects


async def test_host_scan_reads_each_page_in_one_hop_and_leaves_idle_sessions_unread(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pass over idle history costs one thread hop and at most three statements per page.

    One store call reads and filters each window of up to 500 bound sessions, so the
    event loop hands one job per page to the executor; no idle session is read on its own.
    """
    import math
    from collections import Counter

    from omnigent.server import startup_inputs
    from tests._helpers.statements import recorded_statements

    store = SqlAlchemyConversationStore(db_uri)
    host_id = uuid4().hex
    idle = _bind_sessions(store, host_id, range(1, 1001))
    hosts = _OneHost(host_id)
    clock = _WorkerClock(hosts, instant=True, passes=1)
    inputs = ManagedStartupInputs(store, hosts)  # type: ignore[arg-type]
    monkeypatch.setattr(startup_inputs, "asyncio", clock.module())
    try:
        with recorded_statements(engines=[store._engine, store._conv_engine]) as statements:
            inputs.host_changed(_scan_app("host_saved_input_scan"), host_id)
            [(_, worker, _)] = inputs._workers.values()
            await asyncio.wait_for(worker, timeout=120)
    finally:
        await inputs.shutdown()
    # Two full pages, then the empty read that ends the pass.
    pages = math.ceil(len(idle) / 500) + 1
    assert Counter(name for name, _ in clock.hops) == {"list_host_startup_work_page": pages}
    # Connection setup isn't a read of the host's sessions.
    reads = [
        statement
        for statement in statements
        if not statement.lstrip().upper().startswith("PRAGMA")
    ]
    assert len(reads) <= 3 * pages, len(reads)


_STARTUP_STATES = (None, "pending", "ready", "cancelled", "failed", "withdrawn")
_SAVED_STATES = (None, "in_progress", "incomplete", "failed")
_RUNNER_KINDS = ("runner", None, "live move claim", "expired move claim")
_EXPIRY_LEDGERS = (None, "reported", "unreported")


def _seed_startup_state(
    store: SqlAlchemyConversationStore,
    session_id: str,
    *,
    startup: str | None,
    saved: str | None,
    ledger: str | None,
) -> None:
    from omnigent.stores.automatic_updates import record_expired_automatic

    if saved is not None:
        _saved_input(store, session_id, saved)
    if startup is not None:
        store.set_labels(session_id, {STARTUP_LABEL: startup})
    if ledger == "unreported":
        record_expired_automatic(store, session_id, trigger=uuid4().hex, since=1000)
    elif ledger == "reported":
        assert store.replace_automatic_expiry(session_id, expected=None, value=uuid4().hex)


def _runner_id(kind: str | None) -> str | None:
    from omnigent.server.managed_hosts import MOVE_CLAIM_RUNNER_ID_PREFIX, new_move_claim

    if kind == "runner":
        return uuid4().hex
    if kind == "live move claim":
        return new_move_claim()
    if kind == "expired move claim":
        return f"{MOVE_CLAIM_RUNNER_ID_PREFIX}{0:012x}{uuid4().hex}"
    return None


async def test_host_scan_skips_only_sessions_their_recovery_would_leave_alone(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every startup state the worker skips is one where recovering it does nothing.

    The host carries every combination of startup label, saved-input status, runner kind
    and catch-up ledger, beside sessions with none of them. After one pass, no idle
    session was recovered, and recovering each skipped session again from scratch
    returns idle with no writes, deliveries, launches or receipt watches.
    """
    from itertools import product

    from omnigent.server import startup_inputs
    from tests._helpers.statements import is_write_statement, recorded_statements

    store = SqlAlchemyConversationStore(db_uri)
    host_id = uuid4().hex
    states: dict[str, tuple[str | None, ...]] = {}
    combinations = list(product(_STARTUP_STATES, _SAVED_STATES, _RUNNER_KINDS, _EXPIRY_LEDGERS))
    for index, (startup, saved, runner, ledger) in enumerate(combinations, start=1):
        [session_id] = _bind_sessions(
            store, host_id, range(index, index + 1), runner_id=_runner_id(runner)
        )
        _seed_startup_state(store, session_id, startup=startup, saved=saved, ledger=ledger)
        states[session_id] = (startup, saved, runner, ledger)
    idle = set(_bind_sessions(store, host_id, range(1001, 1101)))
    app = _scan_app("host_saved_input_scan", "saved_message_delivery")
    hosts = _OneHost(host_id)
    clock = _WorkerClock(hosts, instant=True, passes=1)
    inputs = ManagedStartupInputs(store, hosts)  # type: ignore[arg-type]
    _record_recovery(inputs, monkeypatch)
    visited: list[str] = []
    recover = inputs._recover_session

    async def spy(app_: Any, session_id: str, connection: Any, **kwargs: Any) -> bool:
        visited.append(session_id)
        return await recover(app_, session_id, connection, **kwargs)

    monkeypatch.setattr(inputs, "_recover_session", spy)
    monkeypatch.setattr(startup_inputs, "asyncio", clock.module())
    replay_hosts = _OneHost(host_id)
    replay = ManagedStartupInputs(store, replay_hosts)  # type: ignore[arg-type]
    try:
        inputs.host_changed(app, host_id)
        [(_, worker, _)] = inputs._workers.values()
        await asyncio.wait_for(worker, timeout=120)
        assert not idle & set(visited), f"{len(idle & set(visited))} idle sessions were read"
        skipped = [session_id for session_id in states if session_id not in visited]
        # A failed startup holding saved inputs is among them, unless a move claims it.
        assert any(
            states[session_id][0] == "failed" and states[session_id][1] == "in_progress"
            for session_id in skipped
        )
        effects = _record_recovery(replay, monkeypatch)
        for session_id in skipped:
            with recorded_statements(engines=[store._engine, store._conv_engine]) as statements:
                busy = await replay._recover_session(
                    app, session_id, replay_hosts.connection, housekeeping_enabled=True
                )
            outcome = (
                busy,
                [statement for statement in statements if is_write_statement(statement)],
                dict(replay._deliveries),
                dict(replay._receipt_watches),
                effects.delivered,
                effects.launched,
            )
            assert outcome == (False, [], {}, {}, [], []), states[session_id]
    finally:
        await replay.shutdown()
        await inputs.shutdown()


@pytest.mark.parametrize(
    "work",
    [
        "saved input",
        "submitted input",
        "cancelled submitted input",
        "cancelled startup",
        "launch to start",
        "startup to finish",
        "catch-up",
        "saved input on a busy host",
    ],
)
async def test_host_scan_recovers_startup_work_written_without_a_wake(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, work: str
) -> None:
    """Startup work another replica writes, waking nobody, is found within the scan cadence.

    The session sorts after 200 idle ones, the worst place for a pass that walks them. The
    write lands right after the first pass, while the worker waits; the time to its
    recovery is printed for comparison across builds.
    """
    import time

    from omnigent.server import startup_inputs
    from omnigent.server.managed_hosts import new_move_claim
    from omnigent.stores.automatic_updates import record_expired_automatic

    store = SqlAlchemyConversationStore(db_uri)
    host_id = uuid4().hex
    _bind_sessions(store, host_id, range(1, 201))
    if work == "saved input on a busy host":
        # A live move claim keeps the host's scan on its short busy cadence.
        _bind_sessions(store, host_id, range(900, 901), runner_id=new_move_claim())
    [session_id] = _bind_sessions(
        store,
        host_id,
        range(1000, 1001),
        runner_id=None if work == "launch to start" else uuid4().hex,
    )
    hosts = _OneHost(host_id)
    clock = _WorkerClock(hosts, instant=False)
    inputs = ManagedStartupInputs(store, hosts)  # type: ignore[arg-type]
    effects = _record_recovery(inputs, monkeypatch)
    monkeypatch.setattr(startup_inputs, "asyncio", clock.module())

    def recovered() -> bool:
        if work in ("saved input", "saved input on a busy host", "catch-up"):
            return session_id in effects.delivered
        if work == "submitted input":
            return any(key[1] == session_id for key in inputs._receipt_watches)
        if work == "cancelled submitted input":
            return any(item.status == "failed" for item in store.list_pending_inputs(session_id))
        if work == "launch to start":
            return session_id in effects.launched
        return STARTUP_LABEL not in store.get_labels(session_id, (STARTUP_LABEL,))

    try:
        inputs.host_changed(_scan_app("host_saved_input_scan", "saved_message_delivery"), host_id)
        await poll_until_async(lambda: clock.completed >= 1, timeout_s=60, interval_s=0.005)
        written = time.monotonic()
        if work in ("saved input", "saved input on a busy host"):
            _saved_input(store, session_id, "in_progress")
        elif work == "submitted input":
            _saved_input(store, session_id, "incomplete")
        elif work == "cancelled submitted input":
            _saved_input(store, session_id, "incomplete")
            store.set_labels(session_id, {STARTUP_LABEL: "cancelled"})
        elif work == "cancelled startup":
            store.set_labels(session_id, {STARTUP_LABEL: "cancelled"})
        elif work == "launch to start":
            store.set_labels(session_id, {STARTUP_LABEL: "pending"})
        elif work == "startup to finish":
            store.set_labels(session_id, {STARTUP_LABEL: "ready"})
        else:
            record_expired_automatic(store, session_id, trigger=uuid4().hex, since=1000)
        await poll_until_async(recovered, timeout_s=30, interval_s=0.005)
        latency = time.monotonic() - written
    finally:
        await inputs.shutdown()
    print(json.dumps({"startup_work": work, "recovered_after_s": round(latency, 3)}))
    # The next pass follows a wait of at most half a second; walking the 200 idle
    # sessions one by one took the worker about two more.
    assert latency < 10


@pytest.mark.parametrize("queue_state", ["ready", "cancelled", "stop"])
async def test_host_pass_and_drain_keep_their_sql_budget_without_housekeeping(
    startup_env: _Env,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    queue_state: str,
) -> None:
    # Housekeeping-off host and drain passes keep their SELECT budgets and read no expiry label.
    from omnigent.stores.automatic_updates import record_expired_automatic
    from omnigent.stores.conversation_store import MAX_PENDING_INPUTS
    from tests._helpers.statements import recorded_statements

    env = startup_env
    env.app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": ""})
    session_id = await _create(env, initial_input=None)
    seeded = env.conv_store.get_conversation(session_id)
    assert seeded is not None
    startup = env.app.state.startup_inputs
    if queue_state == "stop":
        _saved_input(env.conv_store, session_id, "incomplete")
        with recorded_statements(
            engines=[env.conv_store._engine, env.conv_store._conv_engine], own_work_only=True
        ) as stop_statements:
            await startup.cancel(session_id)
        stop_data_statements = [
            statement
            for statement in stop_statements
            if statement.lstrip().upper().startswith(("SELECT ", "INSERT ", "UPDATE ", "DELETE "))
        ]
        assert len(stop_data_statements) == 5, stop_statements
        return
    if queue_state == "cancelled":
        _saved_input(env.conv_store, session_id, "incomplete")
    env.conv_store.set_labels(session_id, {STARTUP_LABEL: queue_state})
    admission = env.conv_store.get_conversation(session_id)
    assert admission is not None
    with recorded_statements(
        engines=[env.conv_store._engine, env.conv_store._conv_engine], own_work_only=True
    ) as admission_statements:
        assert not await startup.accepts(admission, env.app)
    if queue_state == "cancelled":
        assert admission_statements == []
    # Match the conversation timestamp so the budget does not depend on crossing a second.
    with monkeypatch.context() as clock:
        clock.setattr(time, "time", lambda: seeded.updated_at)
        with recorded_statements(
            engines=[env.conv_store._engine, env.conv_store._conv_engine], own_work_only=True
        ) as enqueue_statements:
            await startup.enqueue(
                session_id,
                _message_event("Queued input within the SQL budget"),
                user_id=None,
                headers=Headers(),
                first=False,
            )
    enqueue_data_statements = [
        statement
        for statement in enqueue_statements
        if statement.lstrip().upper().startswith(("SELECT ", "INSERT ", "UPDATE ", "DELETE "))
    ]
    enqueue_selects = sum(
        statement.lstrip().upper().startswith("SELECT ") for statement in enqueue_data_statements
    )
    # Repair detection reuses the post-save read, preserving main's enqueue budget.
    expected_statements = 10 if env.conv_store._conv_engine.dialect.name == "sqlite" else 9
    assert (enqueue_selects, len(enqueue_data_statements)) == (7, expected_statements), (
        enqueue_statements
    )
    conversation = env.conv_store.create_conversation(agent_id=seeded.agent_id)
    runner_id = "budget-runner"
    env.conv_store.set_runner_id(conversation.id, runner_id)
    # A live tunnel lets the drain pass reach its delivery reads.
    tunnels = TunnelRegistry()
    tunnels.register(
        runner_id, AsyncMock(), HelloFrame(runner_version="0.0.0", frame_protocol_version=1)
    )
    env.app.state.tunnel_registry = tunnels
    env.conv_store.append(
        conversation.id,
        [
            NewConversationItem(
                type="message",
                response_id=PENDING_INPUT_RESPONSE_ID,
                data=MessageData(role="user", content=[]),
                status="failed",
            )
            for _ in range(MAX_PENDING_INPUTS)
        ],
    )
    record_expired_automatic(env.conv_store, conversation.id, trigger=uuid4().hex, since=1)
    host_id = uuid4().hex
    host = _connect_host(env, host_id)
    env.conv_store.set_host_id(conversation.id, host_id, "/tmp/workspace")
    with recorded_statements(db_uri) as host_statements:
        for saved_id in env.conv_store.list_host_conversation_ids(host_id):
            assert not await startup._recover_session(
                env.app, saved_id, host, housekeeping_enabled=False
            )
    env.conv_store.set_host_id(conversation.id, None)
    with recorded_statements(db_uri) as drain_statements:
        await startup._drain(env.app, (current_workspace_id(), conversation.id), asyncio.Event())
    host_selects = sum(statement.startswith("SELECT ") for statement in host_statements)
    drain_selects = sum(statement.startswith("SELECT ") for statement in drain_statements)
    assert (host_selects, drain_selects) == (5, 7), (host_statements, drain_statements)
    assert not any(
        statement.startswith("SELECT conversation_labels.value")
        for statement in [*host_statements, *drain_statements]
    )
