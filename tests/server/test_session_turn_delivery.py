"""Server-written turns on sessions without a managed host: saved once, delivered in order,
with the session access projects confer."""

from __future__ import annotations

import asyncio
import json
import linecache
import sys
import threading
import time
import traceback
import uuid
from collections.abc import AsyncIterator, Awaitable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from starlette.datastructures import Headers

from omnigent.db.account_authority import account_authority_scope, current_account_user
from omnigent.db.db_models import current_workspace_id, workspace_scope
from omnigent.entities import MessageData, NewConversationItem
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.server.accounts_store import SqlAlchemyAccountStore
from omnigent.server.auth import LEVEL_EDIT, LEVEL_OWNER
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.host_registry import HostRegistry
from omnigent.server.permissions import project_session_levels
from omnigent.server.schemas import SessionEventInput
from omnigent.server.startup_inputs import (
    STARTUP_LABEL,
    ManagedStartupInputs,
    StartupInputContext,
    deliver_turn,
    deliver_turn_result,
)
from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests._helpers.polling import poll_until_async
from tests._helpers.statements import recorded_statements
from tests.budgets import budget
from tests.server.helpers import create_test_agent, install_recording_runner
from tests.server.integration.test_sessions_web_send_stable_id import _stub_runner
from tests.server.test_factory_lifecycle import client_for as client_for

RUNNER = "runner-1"
DELIVERY_TIMEOUT_S = 25


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [0, 2, 402, 1002])
async def test_idle_factory_drain_bounds_workspace_reads(
    db_uri: str, client_for: Any, count: int
) -> None:
    """Guard empty, off, tenant, batch and memory budgets that happy-path delivery misses."""
    app, _client = client_for("factory")
    inputs = app.state.session_inputs
    app.state.tunnel_registry = {RUNNER: object()}
    inputs.start_factory_idle_drain(app)
    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation(agent_id=uuid.uuid4().hex, runner_id=RUNNER)
    try:
        for index in range(count):
            with workspace_scope(index % 2):
                inputs.remember_factory_idle(app, replace(session, id=f"{index + 1:032x}"))
        assert len(inputs._factory_idle) == min(count, 1000)
        if count > 1000:
            assert (0, f"{1:032x}") not in inputs._factory_idle
            assert next(reversed(inputs._factory_idle)) == (1, f"{count:032x}")
        with recorded_statements(engines=[store._engine, store._conv_engine]) as statements:
            await inputs.drain_factory_idle_once(app)
        reads = [statement for statement in statements if not statement.startswith("PRAGMA")]
        assert len(reads) == (0 if not count else 2 * ((min(count, 1000) // 2 + 199) // 200))
        app.state.feature_flags = FeatureFlags()
        with recorded_statements(engines=[store._engine, store._conv_engine]) as statements:
            await inputs.drain_factory_idle_once(app)
            inputs.remember_factory_idle(app, session)
        assert statements == [] and not inputs._factory_idle
        await asyncio.sleep(0)
        assert inputs._factory_idle_task is None
        saved = store.append(
            session.id,
            [
                NewConversationItem(
                    type="message",
                    response_id=PENDING_INPUT_RESPONSE_ID,
                    status="in_progress",
                    data=MessageData(
                        role="user", content=[{"type": "input_text", "text": "Saved"}]
                    ),
                )
            ],
        )
        assert store.sessions_with_pending_inputs([session.id]) == [session.id]
        with workspace_scope(1):
            assert store.sessions_with_pending_inputs([session.id]) == []
        assert store.transition_pending_input(
            session.id, saved[0].id, expected="in_progress", status="incomplete"
        )
        assert store.sessions_with_pending_inputs([session.id]) == [session.id]
        assert store.transition_pending_input(
            session.id, saved[0].id, expected="incomplete", status="failed"
        )
        app.state.feature_flags = FeatureFlags(frozenset({Feature.FACTORY}))
        inputs.remember_factory_idle(app, session)
        with recorded_statements(engines=[store._engine, store._conv_engine]) as statements:
            await inputs.drain_factory_idle_once(app)
            await inputs.drain_factory_idle_once(app)
        reads = [statement for statement in statements if not statement.startswith("PRAGMA")]
        assert len(reads) == 2 and all(statement.startswith("SELECT") for statement in reads)
    finally:
        await inputs.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(("busy", "rotate_owner"), [(False, False), (True, False), (False, True)])
async def test_idle_factory_remote_turn_uses_the_real_saved_input_path_once(
    db_uri: str,
    client_for: Any,
    monkeypatch: pytest.MonkeyPatch,
    busy: bool,
    rotate_owner: bool,
) -> None:
    """Guard remote saves with recovery flags off, live enable and overlapping pod drains."""
    from omnigent.server.routes._sessions.helpers import _publish_status

    app, client = client_for("")
    elsewhere, _other_client = client_for("factory", host_sharded=True)
    store = SqlAlchemyConversationStore(db_uri)
    host_id = uuid.uuid4().hex
    hosts = HostStore(db_uri)
    hosts.upsert_on_connect(host_id, "User host", "owner@example.com")
    elsewhere.state.host_store = hosts
    agent = await create_test_agent(client)
    project = (await client.post("/v1/projects", json={"name": "Board"})).json()["id"]
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project, actor_user_id=None, changes={"enabled": True}
    )
    session = store.create_conversation(
        agent_id=agent["id"],
        runner_id=RUNNER,
        host_id=host_id,
        workspace="/workspace",
        project_id=project,
    )
    app.state.tunnel_registry = {RUNNER: object()}
    inputs = app.state.session_inputs
    inputs.start_factory_idle_drain(app)
    sent: list[dict[str, Any]] = []
    actors: list[str | None] = []

    class Heartbeats(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b'data: {"type": "session.heartbeat"}\n\n'
            await asyncio.Future()

    async def answer(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, stream=Heartbeats())
        sent.append(json.loads(request.content))
        actors.append(current_account_user())
        return httpx.Response(202, json={"queued": True})

    runner = install_recording_runner(monkeypatch, answer)
    competing = ManagedStartupInputs(store, HostRegistry())
    competing.dispatch = inputs.dispatch
    try:
        with recorded_statements(engines=[store._engine, store._conv_engine]) as statements:
            inputs.remember_factory_idle(app, session)
            await inputs.drain_factory_idle_once(app)
        assert statements == [] and inputs._factory_idle_task is None
        app.state.feature_flags = FeatureFlags(frozenset({Feature.FACTORY}))
        _publish_status(session.id, "running", persist_live_status=False)
        if rotate_owner:
            accounts = SqlAlchemyAccountStore(db_uri)
            alice = accounts.create_user_with_password("alice", "test-password-hash")
            bob = accounts.create_user_with_password("bob", "test-password-hash")
            first = store.create_conversation(
                agent_id=agent["id"], runner_id=RUNNER, project_id=project
            )
            permissions = SqlAlchemyPermissionStore(db_uri)
            permissions.grant("alice", first.id, LEVEL_OWNER)
            permissions.grant("bob", session.id, LEVEL_OWNER)
            with account_authority_scope("alice", alice.account_generation):
                await asyncio.to_thread(app.state.factory.turn_end, first, "alice", "completed")
            await poll_until_async(
                lambda: bool(inputs._factory_idle), timeout_s=DELIVERY_TIMEOUT_S
            )
            assert (
                accounts.update_password(
                    "alice", "replacement-password-hash", revoke_sessions=True
                )
                != alice.account_generation
            )
            with account_authority_scope("bob", bob.account_generation):
                await asyncio.to_thread(app.state.factory.turn_end, session, "bob", "completed")
        else:
            await asyncio.to_thread(app.state.factory.turn_end, session, None, "completed")
        await poll_until_async(
            lambda: (current_workspace_id(), session.id) in inputs._factory_idle,
            timeout_s=DELIVERY_TIMEOUT_S,
        )
        await poll_until_async(lambda: bool(inputs._factory_idle), timeout_s=DELIVERY_TIMEOUT_S)
        assert inputs._factory_idle_task is not None
        with recorded_statements(engines=[store._engine, store._conv_engine]) as statements:
            await inputs.drain_factory_idle_once(app)
        assert inputs._factory_idle
        if not rotate_owner:
            assert statements == []
        _publish_status(session.id, "idle", persist_live_status=False)
        if busy:
            _publish_status(session.id, "running", persist_live_status=False)
            await asyncio.sleep(0)
        assert (
            await deliver_turn_result(
                elsewhere,
                elsewhere.state.session_inputs,
                session,
                "Ticket update",
                user_id="bob" if rotate_owner else None,
                stable_id="9" * 32,
                automatic="ticket_update",
            )
            == "saved"
        )
        assert len(store.list_pending_inputs(session.id)) == 1 and not sent
        if busy:
            with recorded_statements(engines=[store._engine, store._conv_engine]) as statements:
                await inputs.drain_factory_idle_once(app)
            assert statements == [] and not sent
            _publish_status(session.id, "idle", persist_live_status=False)
            await asyncio.to_thread(app.state.factory.turn_end, session, None, "completed")
            await poll_until_async(
                lambda: bool(inputs._factory_idle), timeout_s=DELIVERY_TIMEOUT_S
            )
        if rotate_owner:
            await poll_until_async(lambda: bool(sent), timeout_s=DELIVERY_TIMEOUT_S)
        else:
            await asyncio.gather(
                inputs.drain_factory_idle_once(app), competing.deliver_pending(app, session.id)
            )
        await _settled(inputs, session.id)
        await _settled(competing, session.id)
        await inputs.drain_factory_idle_once(app)
        assert len([event for event in sent if event.get("type") == "message"]) == 1
        if rotate_owner:
            assert actors == [None]
        assert store.list_pending_inputs(session.id) == []
    finally:
        await inputs.shutdown()
        await competing.shutdown()
        await runner.client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["running", "archived", "disconnected"])
async def test_idle_factory_membership_tracks_session_lifecycle(
    db_uri: str, client_for: Any, action: str
) -> None:
    """Guard stale idle membership that would keep polling after a session leaves."""
    from omnigent.server.routes._sessions.helpers import _publish_status

    app, client = client_for("factory")
    store = SqlAlchemyConversationStore(db_uri)
    agent = await create_test_agent(client)
    session = store.create_conversation(agent_id=agent["id"], runner_id=RUNNER)
    app.state.tunnel_registry = {RUNNER: object()}
    inputs = app.state.session_inputs
    inputs.start_factory_idle_drain(app)
    inputs.remember_factory_idle(app, session)
    assert (current_workspace_id(), session.id) in inputs._factory_idle
    try:
        if action == "running":
            _publish_status(session.id, "running", persist_live_status=False)
        elif action == "archived":
            response = await client.patch(f"/v1/sessions/{session.id}", json={"archived": True})
            assert response.status_code == 200, response.text
        else:
            app.state.tunnel_registry.clear()
        await asyncio.sleep(0)
        with recorded_statements(engines=[store._engine, store._conv_engine]) as statements:
            await inputs.drain_factory_idle_once(app)
        assert statements == [] and not inputs._factory_idle
    finally:
        await inputs.shutdown()


@contextmanager
def _input_wait(
    inputs: ManagedStartupInputs, session_id: str, sent: Sequence[str] = ()
) -> Iterator[None]:
    try:
        yield
    except (AssertionError, TimeoutError) as error:
        details = [f"failure_monotonic={time.monotonic():.6f}"]
        try:
            trace = error.__traceback__
            while trace is not None:
                if trace.tb_frame.f_code is poll_until_async.__code__:
                    timing = trace.tb_frame.f_locals
                    started = timing["deadline"] - timing["timeout_s"]
                    details.append(f"wait_started_monotonic={started:.6f}")
                trace = trace.tb_next
            state = {
                name: list(getattr(inputs, name))
                for name in ("_drains", "_deliveries", "_receipt_watches", "_runner_workers")
            }
            details.extend([f"{state=}", f"{sent=}"])
            # Show what each remaining drain is awaiting when a delivery assertion fails.
            for task, _wake in inputs._drains.values():
                awaiting: list[Any] = [task]
                seen: set[int] = set()
                frames_seen: set[int] = set()
                while awaiting and len(frames_seen) < 20:
                    current = awaiting.pop()
                    if current is None or id(current) in seen:
                        continue
                    seen.add(id(current))
                    if isinstance(current, asyncio.Task):
                        details.append(f"Drain task: {current!r}")
                        frames = current.get_stack(limit=20 - len(frames_seen))
                        awaiting.extend(
                            [getattr(current, "_fut_waiter", None), current.get_coro()]
                        )
                    else:
                        frame = getattr(current, "cr_frame", None) or getattr(
                            current, "gi_frame", None
                        )
                        frames = [frame] if frame is not None else []
                        awaiting.append(
                            getattr(current, "cr_await", None)
                            or getattr(current, "gi_yieldfrom", None)
                        )
                    for frame in frames:
                        if id(frame) in frames_seen:
                            continue
                        frames_seen.add(id(frame))
                        if frame.f_code.co_name == "_drain":
                            statement = linecache.getline(
                                frame.f_code.co_filename, frame.f_lineno
                            ).strip()
                            details.append(
                                f"Drain backoff={frame.f_locals.get('delay')!r}; "
                                f"current_statement={statement}"
                            )
                        details.extend(traceback.format_stack(frame, limit=1))
            pending = [
                (item.status, item.id)
                for item in inputs.conversations.list_pending_inputs(session_id)
            ]
            failed_stable_ids = [item_id for status, item_id in pending if status == "failed"]
            details.extend([f"{pending=}", f"{failed_stable_ids=}"])
            names = {thread.ident: thread.name for thread in threading.enumerate()}
            for ident, frame in sys._current_frames().items():
                details.append(f"Thread {ident} ({names.get(ident, 'unknown')}):")
                details.extend(traceback.format_stack(frame))
        except Exception as capture_error:
            details.append(
                f"State capture failed: {type(capture_error).__name__}: {capture_error}"
            )
        raise AssertionError(f"{type(error).__name__}: {error}\n" + "\n".join(details)) from error


async def _settled(
    inputs: ManagedStartupInputs, session_id: str, sent: Sequence[str] = ()
) -> None:
    with _input_wait(inputs, session_id, sent):
        # A stopped drain may need its five-second receipt check before it exits.
        await poll_until_async(lambda: not inputs._drains, timeout_s=DELIVERY_TIMEOUT_S)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "recovery",
    ["reconnect", "restart", "restart-no-receipt", "stop-restart-no-receipt"],
)
@pytest.mark.parametrize("host_id", [None, "e" * 32], ids=["no-host", "reconnecting-host"])
async def test_a_turn_is_saved_once_and_delivered_in_order_where_its_runner_is(
    db_uri: str,
    host_id: str | None,
    recovery: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stopped = recovery.startswith("stop")
    managed_recovery = stopped and host_id is not None
    conversations = SqlAlchemyConversationStore(db_uri)
    session = conversations.create_conversation(
        agent_id=uuid.uuid4().hex,
        runner_id=RUNNER,
        host_id=host_id,
        workspace="/workspace" if host_id else None,
    )
    inputs = ManagedStartupInputs(conversations, HostRegistry())
    sent: list[str] = []

    async def dispatch(
        context: StartupInputContext, session_id: str, event: SessionEventInput
    ) -> dict[str, bool | str]:
        assert await context.claim(conversations, session_id)
        sent.append(event.data["content"][0]["text"])
        return {"queued": True}

    inputs.dispatch = dispatch
    elsewhere = SimpleNamespace(state=SimpleNamespace(tunnel_registry={}))
    here = SimpleNamespace(
        state=SimpleNamespace(
            tunnel_registry={RUNNER: object()},
            feature_flags=FeatureFlags(frozenset({Feature.SAVED_MESSAGE_DELIVERY})),
        )
    )
    first, second = "a" * 32, "b" * 32
    # A server without the session's runner saves nothing.
    assert (
        await deliver_turn(elsewhere, inputs, session, "One", user_id=None, stable_id=first)
        is None
    )
    assert conversations.list_pending_inputs(session.id) == []
    try:
        if recovery == "reconnect":
            hosts = HostStore(db_uri)
            elsewhere.state.host_store = hosts
            elsewhere.state.host_sharded = True
            elsewhere.state.feature_flags = FeatureFlags(frozenset({Feature.FACTORY}))
            # Nothing live still leaves the turn with its caller.
            assert (
                await deliver_turn(
                    elsewhere, inputs, session, "Remote", user_id=None, stable_id="9" * 32
                )
                is None
            )
            if host_id is not None:
                hosts.upsert_on_connect(host_id, "Remote host", "owner@example.com")
            else:
                conversations.touch_runner_liveness([RUNNER], int(time.time()))
            elsewhere.state.host_sharded = False
            with recorded_statements(db_uri) as single_server_statements:
                assert (
                    await deliver_turn(
                        elsewhere, inputs, session, "Remote", user_id=None, stable_id="9" * 32
                    )
                    is None
                )
            assert not any(
                "runner_last_seen" in sql or "hosts" in sql for sql in single_server_statements
            )
            elsewhere.state.host_sharded = True
            elsewhere.state.feature_flags = FeatureFlags()
            with recorded_statements(db_uri) as off_statements:
                assert (
                    await deliver_turn(
                        elsewhere, inputs, session, "Remote", user_id=None, stable_id="9" * 32
                    )
                    is None
                )
            # Flag off keeps the existing saved-input lookup, without liveness reads.
            assert not any("runner_last_seen" in sql or "hosts" in sql for sql in off_statements)
            assert conversations.get_item(session.id, "9" * 32) is None
            elsewhere.state.feature_flags = FeatureFlags(frozenset({Feature.FACTORY}))
            for _ in range(2):
                assert await deliver_turn(
                    elsewhere,
                    inputs,
                    session,
                    "Remote",
                    user_id=None,
                    stable_id="9" * 32,
                    automatic="ticket_update",
                )
            [saved] = conversations.list_pending_inputs(session.id)
            assert saved.id == "9" * 32
            assert saved.data.startup_options.automatic == "ticket_update"
            # A different service instance on the tunnel owner recovers the saved input.
            receiver = ManagedStartupInputs(conversations, HostRegistry())
            receiver.dispatch = dispatch
            try:
                receiver.runner_changed(here, RUNNER)
                await poll_until_async(lambda: sent == ["Remote"], timeout_s=DELIVERY_TIMEOUT_S)
                await _settled(receiver, session.id, sent)
                assert conversations.list_pending_inputs(session.id) == []
            finally:
                await receiver.shutdown()
            sent.clear()
        for text, stable_id in (("One", first), ("One, retried", first), ("Two", second)):
            assert await deliver_turn(
                here, inputs, session, text, user_id=None, stable_id=stable_id
            )
        await _settled(inputs, session.id, sent)
        assert await deliver_turn(elsewhere, inputs, session, "One", user_id=None, stable_id=first)
        entered = asyncio.Event()

        async def wait_before_submission(*_: Any) -> dict[str, bool | str]:
            entered.set()
            await asyncio.Future()
            return {"queued": True}

        inputs.dispatch = wait_before_submission
        assert await deliver_turn(
            here, inputs, session, "Cancelled", user_id=None, stable_id="e" * 32
        )
        await asyncio.wait_for(entered.wait(), timeout=5)
        await inputs.cancel(session.id)
        inputs.dispatch = dispatch
        assert await deliver_turn(
            here, inputs, session, "After Stop", user_id=None, stable_id="f" * 32
        )
        await _settled(inputs, session.id, sent)
        submitted = asyncio.Event()

        async def delay_receipt(context, session_id, event):
            await dispatch(context, session_id, event)
            if event.data["content"][0]["text"] == "Submitted":
                # Stop commits while the runner's acknowledgement is still in flight.
                conversations.set_labels(session_id, {STARTUP_LABEL: "cancelled"})
            submitted.set()
            return {"pending_id": "delayed"}

        inputs.dispatch = delay_receipt
        delayed_id = "1" * 32
        assert await deliver_turn(
            here, inputs, session, "Submitted", user_id=None, stable_id=delayed_id
        )
        await asyncio.wait_for(submitted.wait(), timeout=5)
        with _input_wait(inputs, session.id, sent):
            await poll_until_async(lambda: not inputs._deliveries, timeout_s=DELIVERY_TIMEOUT_S)
        assert conversations.get_labels(session.id, (STARTUP_LABEL,)) == {
            STARTUP_LABEL: "cancelled"
        }
        await inputs.cancel(session.id)
        inputs.dispatch = dispatch
        assert await deliver_turn(
            here, inputs, session, "After receipt", user_id=None, stable_id="2" * 32
        )
        queued, failed = await inputs.snapshot(session.id)
        assert len(queued) == 1 and queued[0]["content"][0]["text"] == "After receipt"
        assert failed == []
        assert sent[-1] == "Submitted"
        conversations.append(
            session.id,
            [
                NewConversationItem(
                    type="message",
                    response_id="received",
                    stable_id=delayed_id,
                    replaces_pending_id=delayed_id,
                    data=MessageData(
                        role="user", content=[{"type": "input_text", "text": "Submitted"}]
                    ),
                )
            ],
        )
        await _settled(inputs, session.id, sent)
        submitted.clear()
        inputs.dispatch = delay_receipt
        assert await deliver_turn(
            here, inputs, session, "Before disconnect", user_id=None, stable_id="3" * 32
        )
        await asyncio.wait_for(submitted.wait(), timeout=5)
        if stopped:
            await inputs.cancel(session.id)
        assert await deliver_turn(
            here, inputs, session, "After reconnect", user_id=None, stable_id="4" * 32
        )
        here.state.tunnel_registry.pop(RUNNER)
        await _settled(inputs, session.id, sent)
        if "restart" in recovery:
            await inputs.shutdown()
            inputs = ManagedStartupInputs(conversations, HostRegistry())
        expire_receipt = asyncio.Event()
        if recovery.endswith("no-receipt"):
            expire = inputs._expire_unconfirmed

            async def expire_after_signal(session_id: str, item_id: str, pending_id: str) -> None:
                await expire_receipt.wait()
                await expire(session_id, item_id, pending_id)

            monkeypatch.setattr(inputs, "_expire_unconfirmed", expire_after_signal)
            monkeypatch.setattr("omnigent.server.startup_inputs._RECEIPT_TIMEOUT_S", 0)
        inputs.dispatch = dispatch
        # A replica without the runner cannot resume either accepted turn.
        inputs.runner_changed(here, RUNNER)
        assert not inputs._runner_workers
        here.state.tunnel_registry[RUNNER] = object()
        if managed_recovery:
            await inputs._recover_session(here, session.id, SimpleNamespace(host_id=host_id))
        else:
            inputs.runner_changed(here, RUNNER)
            with _input_wait(inputs, session.id, sent):
                await poll_until_async(lambda: bool(inputs._drains), timeout_s=DELIVERY_TIMEOUT_S)
        assert sent[-1] == "Before disconnect"
        if recovery.endswith("no-receipt"):
            with _input_wait(inputs, session.id, sent):
                await poll_until_async(
                    lambda: bool(inputs._receipt_watches), timeout_s=DELIVERY_TIMEOUT_S
                )
            if not managed_recovery:
                inputs.runner_changed(here, RUNNER)
            inputs._watch_receipt(session.id, "3" * 32)
            assert len(inputs._receipt_watches) == 1
            expire_receipt.set()
        else:
            conversations.append(
                session.id,
                [
                    NewConversationItem(
                        type="message",
                        response_id="received-again",
                        stable_id="3" * 32,
                        replaces_pending_id="3" * 32,
                        data=MessageData(
                            role="user",
                            content=[{"type": "input_text", "text": "Before disconnect"}],
                        ),
                    )
                ],
            )
        if managed_recovery:
            with _input_wait(inputs, session.id, sent):
                async with asyncio.timeout(5):
                    while sent[-1] != "After reconnect":
                        await inputs._recover_session(
                            here, session.id, SimpleNamespace(host_id=host_id)
                        )
                        await asyncio.sleep(0.01)
        else:
            with _input_wait(inputs, session.id, sent):
                await poll_until_async(
                    lambda: sent[-1] == "After reconnect", timeout_s=DELIVERY_TIMEOUT_S
                )
        with _input_wait(inputs, session.id, sent):
            await poll_until_async(lambda: not inputs._deliveries, timeout_s=DELIVERY_TIMEOUT_S)
        await _settled(inputs, session.id, sent)
        with _input_wait(inputs, session.id, sent):
            assert sent == [
                "One",
                "Two",
                "After Stop",
                "Submitted",
                "After receipt",
                "Before disconnect",
                "After reconnect",
            ]
            pending = conversations.list_pending_inputs(session.id)
            assert [(item.id, item.status) for item in pending] == (
                [("3" * 32, "failed")] if recovery == "restart-no-receipt" else []
            )
    finally:
        await inputs.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["shutdown", "enqueue"])
async def test_a_drain_keeps_ownership_and_wakes_during_its_final_read(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    """Guard shutdown and late saves while a completed database read is waiting to resume."""
    conversations = SqlAlchemyConversationStore(db_uri)
    session = conversations.create_conversation(agent_id=uuid.uuid4().hex, runner_id=RUNNER)
    inputs = ManagedStartupInputs(conversations, HostRegistry())
    app = SimpleNamespace(state=SimpleNamespace(tunnel_registry={RUNNER: object()}))
    loop = asyncio.get_running_loop()
    read_ready, release_read = asyncio.Event(), threading.Event()
    list_pending = conversations.list_pending_inputs
    reads = 0
    sent: list[str] = []

    def pause_final_read(session_id: str):
        nonlocal reads
        items = list_pending(session_id)
        reads += 1
        if reads == 2:
            loop.call_soon_threadsafe(read_ready.set)
            assert release_read.wait(budget(10)), "The final read was not released"
        return items

    async def dispatch(context: StartupInputContext, session_id: str, event: SessionEventInput):
        assert await context.claim(conversations, session_id)
        sent.append(event.data["content"][0]["text"])
        return {"queued": True}

    monkeypatch.setattr(conversations, "list_pending_inputs", pause_final_read)
    inputs.dispatch = dispatch
    assert await inputs.deliver_pending(app, session.id)
    drain = next(iter(inputs._drains.values()))[0]
    drains = {drain}

    async def wait_for(awaitable: Awaitable[Any], description: str) -> Any:
        try:
            async with asyncio.timeout(budget(5)):
                return await awaitable
        except TimeoutError as error:
            raise AssertionError(f"Timed out waiting for {description}") from error

    try:
        await wait_for(read_ready.wait(), "the drain's final database read")
        if action == "shutdown":
            await wait_for(inputs.shutdown(), "shutdown to join the paused drain")
            assert drain.done()
        else:
            assert await deliver_turn(
                app, inputs, session, "Two", user_id=None, stable_id="b" * 32
            )
            drains.update(task for task, _wake in inputs._drains.values())
            release_read.set()
            await wait_for(asyncio.gather(*drains), "the late turn's drains to finish")
            assert sent == ["Two"]
            assert conversations.list_pending_inputs(session.id) == []
    finally:
        original_error = sys.exception()
        release_read.set()
        try:
            async with asyncio.timeout(budget(5)):
                await inputs.shutdown()
                await asyncio.gather(*drains, return_exceptions=True)
        except TimeoutError as error:
            message = "Timed out waiting for cleanup to stop the drain tasks"
            if original_error is None:
                raise AssertionError(message) from error
            original_error.add_note(message)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("automatic", "accounting_enabled"),
    [(None, True), ("ticket_update", True), ("ticket_update", False)],
    ids=["authored", "accounting-on", "accounting-off"],
)
@pytest.mark.parametrize("host_id", [None, "e" * 32], ids=["no-host", "reconnecting-host"])
async def test_dropped_automatic_turn_gets_one_note_and_refused_notes_fail_visibly(
    db_uri: str,
    automatic: str | None,
    accounting_enabled: bool,
    host_id: str | None,
    client_for: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Disabled accounting keeps the quiet drop and only main's startup-label writes."""
    from omnigent.server.startup_inputs import automatic_kind
    from omnigent.stores.automatic_updates import parse_automatic_expiry

    app, client = client_for("factory,saved_message_delivery" if accounting_enabled else "factory")
    conversations = SqlAlchemyConversationStore(db_uri)
    agent = await create_test_agent(client)
    session = conversations.create_conversation(
        agent_id=agent["id"],
        runner_id=RUNNER,
        host_id=host_id,
        workspace="/workspace" if host_id else None,
    )
    assert app.state.startup_inputs is None
    inputs = app.state.session_inputs
    assert inputs is not None
    monkeypatch.setattr(app.state, "tunnel_registry", {RUNNER: object()})

    async def refuse(*_args: Any) -> dict[str, bool | str]:
        raise RuntimeError("the runner went away")

    sent: list[str] = []
    inputs.dispatch = refuse
    runner = _stub_runner(monkeypatch)
    monkeypatch.setattr("omnigent.server.routes.sessions._ensure_runner_relay_ready", AsyncMock())
    try:
        with recorded_statements(db_uri) as statements:
            assert await deliver_turn(
                app,
                inputs,
                session,
                "Update",
                user_id=None,
                stable_id="c" * 32,
                automatic=automatic,
            )
            await _settled(inputs, session.id, sent)
        left = conversations.list_pending_inputs(session.id)
        if not accounting_enabled:
            assert conversations.get_item(session.id, "c" * 32) is None
            assert left == []
            assert conversations.get_automatic_expiry(session.id) is None
            ledger_reads = [
                statement
                for statement in statements
                if statement.startswith("SELECT conversation_labels.value ")
            ]
            label_writes = [
                statement
                for statement in statements
                if statement.startswith(
                    (
                        "INSERT INTO conversation_labels ",
                        "UPDATE conversation_labels ",
                        "DELETE FROM conversation_labels ",
                    )
                )
            ]
            assert ledger_reads == []
            assert len(label_writes) == 2, label_writes
            return
        errors = [
            item for item in conversations.list_items(session.id).data if item.type == "error"
        ]
        assert [item.status for item in left] == ["failed"]
        assert len(errors) == 1
        if automatic:
            assert conversations.get_item(session.id, "c" * 32) is None
            [note] = left
            assert automatic_kind(note) is None
            assert conversations.get_automatic_expiry(session.id) == note.id
            assert "about 1 automatic update " in note.data.model_dump()["content"][0]["text"]
            assert (
                parse_automatic_expiry(conversations.get_automatic_expiry(session.id)).count == 0
            )
            await inputs._housekeeping(app, session.id)
            assert [item.id for item in conversations.list_pending_inputs(session.id)] == [note.id]
            assert await deliver_turn(
                app, inputs, session, "A person's instruction", user_id=None, stable_id="b" * 32
            )
            await _settled(inputs, session.id, sent)
            assert conversations.get_item(session.id, "b" * 32).status == "failed"
        if automatic is None:
            snapshot = await client.get(f"/v1/sessions/{session.id}")
            assert snapshot.status_code == 200, snapshot.text
            assert len(snapshot.json()["failed_inputs"]) == 1

            async def dispatch(
                context: StartupInputContext, session_id: str, event: SessionEventInput
            ):
                assert await context.claim(conversations, session_id)
                sent.append(event.data["content"][0]["text"])
                return {"queued": True}

            inputs.dispatch = dispatch
            retried = await client.post(
                f"/v1/sessions/{session.id}/events", json={"type": "retry_session"}
            )
            assert retried.status_code == 202, retried.text
            await _settled(inputs, session.id, sent)
            assert sent == ["Update"]
            assert conversations.list_pending_inputs(session.id) == []
            inputs.dispatch = refuse
            assert await deliver_turn(
                app, inputs, session, "Cancel this", user_id=None, stable_id="d" * 32
            )
            await _settled(inputs, session.id, sent)
            stopped = await client.post(
                f"/v1/sessions/{session.id}/events", json={"type": "interrupt"}
            )
            assert stopped.status_code == 202, stopped.text
            assert conversations.list_pending_inputs(session.id) == []
    finally:
        await inputs.shutdown()
        await runner.aclose()


class _Projects:
    """Project session access that gives *member* Editor access to every session."""

    def __init__(self, member: str) -> None:
        self.member = member

    def session_levels(self, user_id: str | None, sessions: Any) -> dict[str, int]:
        return {session.id: LEVEL_EDIT for session in sessions} if user_id == self.member else {}

    def shares_input(self, user_id: str, session: Any) -> bool:
        return False


@pytest.mark.asyncio
@pytest.mark.parametrize("projects", [False, True])
async def test_saved_inputs_are_delivered_with_the_access_projects_confer(
    db_uri: str, projects: bool
) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    session = conversations.create_conversation(agent_id=uuid.uuid4().hex, runner_id=RUNNER)
    inputs = ManagedStartupInputs(conversations, HostRegistry())
    if projects:
        inputs.session_access = _Projects("editor@example.com")
    seen: list[tuple[str | None, dict[str, int]]] = []

    async def dispatch(
        context: StartupInputContext, session_id: str, event: SessionEventInput
    ) -> dict[str, bool | str]:
        assert await context.claim(conversations, session_id)
        seen.append((context.user_id, project_session_levels(context.user_id, [session])))
        return {"queued": True}

    inputs.dispatch = dispatch
    app = SimpleNamespace(state=SimpleNamespace(tunnel_registry={RUNNER: object()}))
    try:
        assert await deliver_turn(
            app, inputs, session, "Hi", user_id="editor@example.com", stable_id="d" * 32
        )
        await _settled(inputs, session.id)
    finally:
        await inputs.shutdown()
    # The turn is the member's own, with the session access their project gives them.
    levels = {session.id: LEVEL_EDIT} if projects else {}
    assert seen == [("editor@example.com", levels)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "ordered",
        "native_spec",
        "native_override",
        "wrapper",
        "unknown",
        "missing_child",
        "unreadable_child",
        "corrupt_child",
    ],
)
async def test_follow_up_input_source_requires_a_known_ordered_harness(
    db_uri: str, client_for: Any, case: str
) -> None:
    from omnigent._wrapper_labels import CODEX_NATIVE_WRAPPER_VALUE, WRAPPER_LABEL_KEY
    from omnigent.factory.access import FactoryCaller
    from omnigent.factory.follow_ups import prepare_input_source

    app, client = client_for("factory")
    agent = await create_test_agent(
        client,
        executor={
            "type": "omnigent",
            "config": {"harness": "codex-native" if case == "native_spec" else "openai-agents"},
        },
    )
    project_id = (await client.post("/v1/projects", json={"name": "Input boundary"})).json()["id"]
    project = app.state.factory.settings.update(
        project_id, actor_user_id=None, changes={"enabled": True}
    )
    if case == "unreadable_child":
        app.state.factory.agent_store.update(agent["id"], bundle_location="missing-bundle")
    elif case == "corrupt_child":
        app.state.factory.artifact_store.put("corrupt-bundle", b"not an agent archive")
        app.state.factory.agent_store.update(agent["id"], bundle_location="corrupt-bundle")
    source = SqlAlchemyConversationStore(db_uri).create_conversation(
        agent_id=None if case == "unknown" else agent["id"],
        project_id=project_id,
        harness_override="codex-native" if case == "native_override" else None,
        sub_agent_name="missing"
        if case in ("missing_child", "unreadable_child", "corrupt_child")
        else None,
        labels={WRAPPER_LABEL_KEY: CODEX_NATIVE_WRAPPER_VALUE} if case == "wrapper" else {},
    )
    caller = FactoryCaller(None, project, LEVEL_EDIT, source.id)
    assert (prepare_input_source(app.state.factory, caller) is not None) == (case == "ordered")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        "s3_unavailable",
        "endpoint_unavailable",
        "stream_unavailable",
        "s3_forbidden",
        "s3_config",
        "volume_unavailable",
        "volume_forbidden",
        "volume_invalid",
        "database",
        "cipher",
        "invalid_artifact_key",
        "unsafe_cache_path",
        "invalid_bundle",
    ],
)
async def test_cold_artifact_failure_only_falls_back_for_availability(
    db_uri: str, client_for: Any, tmp_path: Any, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    from botocore.exceptions import (
        ClientError,
        EndpointConnectionError,
        IncompleteReadError,
        NoCredentialsError,
    )
    from databricks.sdk.errors import BadRequest, PermissionDenied, TemporarilyUnavailable
    from sqlalchemy.exc import OperationalError

    from omnigent.db.envelope import EnvelopeCipherUnavailableError
    from omnigent.factory import tickets
    from omnigent.factory.access import FactoryCaller
    from omnigent.factory.ticket_store import EventActor, TicketChange
    from omnigent.runtime.agent_cache import AgentCache
    from tests._helpers.factory_followups import saved_ticket_digest
    from tests._helpers.session import bundle_files

    app, client = client_for("factory")
    factory = app.state.factory
    agent = await create_test_agent(
        client, executor={"type": "omnigent", "config": {"harness": "openai-agents"}}
    )
    project_id = (await client.post("/v1/projects", json={"name": "Artifact fallback"})).json()[
        "id"
    ]
    project = factory.settings.update(project_id, actor_user_id=None, changes={"enabled": True})
    source = tickets.create_ticket(
        factory, FactoryCaller(None, project, LEVEL_EDIT), title="Source"
    )
    factory.tickets.edit_ticket(
        project_id,
        source["id"],
        actor=EventActor(),
        edit=lambda *_: TicketChange(owner_id="source-owner@example.test"),
    )
    session = SqlAlchemyConversationStore(db_uri).create_conversation(
        agent_id=agent["id"], project_id=project_id
    )
    caller = FactoryCaller(None, project, LEVEL_EDIT, session.id)
    event, _ = saved_ticket_digest(
        factory, project_id, source["id"], session.id, EventActor(session_id=uuid.uuid4().hex)
    )
    errors = {
        "stream_unavailable": IncompleteReadError(actual_bytes=4, expected_bytes=8),
        "endpoint_unavailable": EndpointConnectionError(
            endpoint_url="https://storage.example.test"
        ),
        "s3_unavailable": ClientError(
            {"Error": {"Code": "ServiceUnavailable"}, "ResponseMetadata": {"HTTPStatusCode": 503}},
            "GetObject",
        ),
        "s3_forbidden": ClientError(
            {"Error": {"Code": "AccessDenied"}, "ResponseMetadata": {"HTTPStatusCode": 403}},
            "GetObject",
        ),
        "s3_config": NoCredentialsError(),
        "volume_unavailable": TemporarilyUnavailable("offline"),
        "volume_forbidden": PermissionDenied("denied"),
        "volume_invalid": BadRequest("invalid configuration"),
        "database": OperationalError("query", {}, RuntimeError("offline")),
        "cipher": EnvelopeCipherUnavailableError("offline"),
    }
    error = errors.get(failure)
    reads = []

    def unavailable(key):
        reads.append(key)
        assert error is not None
        raise error

    # A fresh cache exercises the real load_spec -> artifact get boundary.
    cache_dir = tmp_path / "cold-cache"
    monkeypatch.setattr(factory, "agent_cache", AgentCache(factory.artifact_store, cache_dir))
    if failure == "invalid_artifact_key":
        factory.agent_store.update(agent["id"], bundle_location="")
    elif failure == "invalid_bundle":
        factory.artifact_store.put(
            "invalid-spec", bundle_files({"config.yaml": b"spec_version: 99\nname: invalid\n"})
        )
        factory.agent_store.update(agent["id"], bundle_location="invalid-spec")
    elif failure == "unsafe_cache_path":
        cache_dir.mkdir()
        outside = tmp_path / "outside-cache"
        outside.mkdir()
        (cache_dir / agent["id"]).symlink_to(outside, target_is_directory=True)
    else:
        monkeypatch.setattr(factory.artifact_store, "get", unavailable)
    arguments = {
        "title": "Follow-up",
        "source_ticket_id": source["id"],
        "source_event_id": event.id,
    }
    if failure.endswith("unavailable") or failure == "invalid_bundle":
        result = tickets.create_ticket(factory, caller, **arguments)
        assert result["requested_by"] == result["owner_id"] == caller.user_id
        created = factory.tickets.list_events(project_id, result["id"], limit=1).items[0]
        assert created.actor == caller.actor
        assert created.payload["follow_up_for"] == "caller"
    else:
        with pytest.raises(type(error) if error is not None else ValueError) as raised:
            tickets.create_ticket(factory, caller, **arguments)
        if error is not None:
            assert raised.value is error
        else:
            assert str(raised.value).startswith(
                "invalid artifact key" if failure == "invalid_artifact_key" else "unsafe agent id"
            )
        assert len(factory.tickets.list_tickets(project_id).items) == 1
    assert len(reads) == int(error is not None)


@pytest.mark.asyncio
async def test_dispatched_ticket_digest_can_attribute_a_follow_up(
    db_uri: str, client_for: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.factory import tickets
    from omnigent.factory.access import agent_caller
    from omnigent.factory.notifications import FactoryNotifications
    from omnigent.factory.responder import ticket_batch_turn
    from omnigent.factory.share_provider import SqlProjectShareProvider
    from omnigent.factory.ticket_store import (
        NOTIFICATION_DIGEST_PENDING,
        EventActor,
        TicketChange,
    )
    from omnigent.planes.api import TurnDeliveryRequest
    from omnigent.server.routes._sessions.helpers import _extract_persistent_item_from_sse

    app, client = client_for("factory")
    factory = app.state.factory
    store = SqlAlchemyConversationStore(db_uri)
    agent = await create_test_agent(
        client, executor={"type": "omnigent", "config": {"harness": "openai-agents"}}
    )
    project_id = (await client.post("/v1/projects", json={"name": "Follow-up board"})).json()["id"]
    project = factory.settings.update(project_id, actor_user_id=None, changes={"enabled": True})
    author = "editor@example.test"
    SqlProjectShareProvider(db_uri).grant(project, author, LEVEL_EDIT, actor=None)
    session = store.create_conversation(
        agent_id=agent["id"], runner_id=RUNNER, project_id=project_id
    )
    app.state.tunnel_registry = {RUNNER: object()}
    source = (
        await client.post(f"/v1/projects/{project_id}/tickets", json={"title": "Source work"})
    ).json()
    factory.tickets.edit_ticket(
        project_id,
        source["id"],
        actor=EventActor(),
        edit=lambda _project, _ticket, _ask: TicketChange(owner_id="source-owner@example.test"),
    )
    event = factory.tickets.append_event(
        project_id,
        source["id"],
        kind="comment",
        payload={"text": "Automatic follow-up"},
        actor=EventActor(user_id=author, session_id=uuid.uuid4().hex),
        notification_state=NOTIFICATION_DIGEST_PENDING,
    )
    assert event is not None
    batch = factory.tickets.reserve_notification_batch(
        [event], session_id=session.id, text=ticket_batch_turn([event])
    )
    assert batch is not None
    forwarded: list[dict[str, Any]] = []

    class Heartbeats(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b'data: {"type": "session.heartbeat"}\n\n'
            await asyncio.Future()

    async def answer(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, stream=Heartbeats())
        forwarded.append(json.loads(request.content))
        return httpx.Response(202, json={"queued": True})

    runner = install_recording_runner(monkeypatch, answer)
    inputs = app.state.session_inputs
    dispatch = inputs.dispatch
    release = asyncio.Event()

    async def delayed_dispatch(*args):
        await release.wait()
        return await dispatch(*args)

    inputs.dispatch = delayed_dispatch

    async def deliver(target, text, *, actor, stable_id, automatic):
        return await app.state.turn_delivery.deliver(
            target.id,
            TurnDeliveryRequest(
                workspace_id=current_workspace_id(),
                project_id=project_id,
                text=text,
                user_id=actor.user_id,
                stable_id=stable_id,
                automatic=automatic,
            ),
        )

    worker = FactoryNotifications(factory, deliver)
    try:
        assert not await worker._deliver_batch(project, batch)
        saved = store.get_item(session.id, batch.input_id)
        assert saved is not None and saved.response_id == PENDING_INPUT_RESPONSE_ID
        assert saved.data.ticket_delivery == session.id
        caller = agent_caller(factory, project, session.id, author)
        pending = tickets.create_ticket(
            factory,
            caller,
            title="Pending delivery follow-up",
            source_ticket_id=source["id"],
            source_event_id=event.id,
        )
        assert pending["requested_by"] == pending["owner_id"] == author
        release.set()
        await _settled(inputs, session.id)
        saved = store.get_item(session.id, batch.input_id)
        assert saved is not None and saved.created_by == event.actor.user_id
        assert saved.data.ticket_delivery == session.id
        assert saved.response_id != PENDING_INPUT_RESPONSE_ID
        assert any(item.get("type") == "message" for item in forwarded)
        output = _extract_persistent_item_from_sse(
            {
                "type": "response.output_item.done",
                "item": {
                    "type": "message",
                    "role": "assistant",
                    "agent": "worker",
                    "content": [{"type": "output_text", "text": "Preparing follow-up"}],
                },
            },
            saved.response_id,
        )
        assert output is not None
        stored_output = store.append(session.id, [output])[0]
        assert stored_output.data.execution_input is False
        caller = agent_caller(factory, project, session.id, saved.created_by)
        follow_up = tickets.create_ticket(
            factory,
            caller,
            title="Follow-up",
            source_ticket_id=source["id"],
            source_event_id=event.id,
        )
        assert follow_up["requested_by"] == follow_up["owner_id"] == "source-owner@example.test"
        store.append(
            session.id,
            [
                NewConversationItem(
                    type="message",
                    response_id=PENDING_INPUT_RESPONSE_ID,
                    data=MessageData(
                        role="user", content=[{"type": "input_text", "text": "New request"}]
                    ),
                    created_by=author,
                )
            ],
        )
        deliberate = tickets.create_ticket(
            factory,
            caller,
            title="Human-requested follow-up",
            source_ticket_id=source["id"],
            source_event_id=event.id,
        )
        assert deliberate["requested_by"] == deliberate["owner_id"] == author
        created = factory.tickets.list_events(project_id, deliberate["id"], limit=1).items[0]
        assert created.actor == caller.actor
    finally:
        release.set()
        await inputs.shutdown()
        await runner.client.aclose()


@pytest.mark.asyncio
async def test_delivery_dedup_preserves_original_provenance(db_uri: str) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    session = conversations.create_conversation()
    inputs = ManagedStartupInputs(conversations, HostRegistry())
    event = SessionEventInput(
        type="message",
        data={"role": "user", "content": [], "stable_id": "a" * 32},
    )
    original = await inputs.enqueue(
        session.id, event, user_id="author@example.test", headers=Headers(), first=False
    )
    assert original.data.ticket_delivery is None
    with pytest.raises(OmnigentError) as raised:
        await inputs.enqueue(
            session.id,
            event,
            user_id="author@example.test",
            headers=Headers(),
            first=False,
            automatic="ticket_update",
        )
    assert raised.value.code == ErrorCode.CONFLICT
    saved = conversations.get_item(session.id, original.id)
    assert saved is not None and saved.data.ticket_delivery is None


@pytest.mark.asyncio
async def test_a_full_queue_retries_new_inputs_and_accepts_saved_duplicates(db_uri: str) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    session = conversations.create_conversation(agent_id=uuid.uuid4().hex, runner_id=RUNNER)
    inputs = ManagedStartupInputs(conversations, HostRegistry())
    app = SimpleNamespace(state=SimpleNamespace(tunnel_registry={RUNNER: object()}))
    try:
        entered = asyncio.Event()

        async def hold(*_args):
            entered.set()
            await asyncio.Future()

        inputs.dispatch = hold
        queued = [
            NewConversationItem(
                type="message",
                response_id=PENDING_INPUT_RESPONSE_ID,
                stable_id=f"{number:032x}",
                status="in_progress",
                data=MessageData(role="user", content=[{"type": "input_text", "text": "Waiting"}]),
            )
            for number in range(100)
        ]
        conversations.append(session.id, queued)
        fresh = "e" * 32
        assert inputs.drains_here(app, session)
        assert (
            await deliver_turn(
                app,
                inputs,
                session,
                "Fresh digest",
                user_id="editor@example.com",
                stable_id=fresh,
                automatic="ticket_update",
            )
            is None
        )
        assert conversations.get_item(session.id, fresh) is None
        assert len(conversations.list_pending_inputs(session.id)) == 100
        # A duplicate is accepted because its input exists, even while the queue is full.
        assert await deliver_turn(
            app,
            inputs,
            session,
            "Retry",
            user_id="editor@example.com",
            stable_id="0" * 32,
        )
        await asyncio.wait_for(entered.wait(), 5)
        conversations.append(
            session.id,
            [
                NewConversationItem(
                    type="message",
                    response_id="received",
                    stable_id="0" * 32,
                    replaces_pending_id="0" * 32,
                    data=MessageData(
                        role="user", content=[{"type": "input_text", "text": "Waiting"}]
                    ),
                )
            ],
        )
        assert await deliver_turn(
            app,
            inputs,
            session,
            "Fresh digest",
            user_id="editor@example.com",
            stable_id=fresh,
            automatic="ticket_update",
        )
        saved = conversations.get_item(session.id, fresh)
        assert saved is not None and saved.data.startup_options.automatic == "ticket_update"
    finally:
        await inputs.shutdown()
