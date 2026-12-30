"""Server-written turns on sessions without a managed host: saved once, delivered in order,
with the session access projects confer."""

from __future__ import annotations

import asyncio
import json
import linecache
import logging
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

from omnigent.db.account_authority import account_authority_scope, current_account_user
from omnigent.db.db_models import current_workspace_id, workspace_scope
from omnigent.entities import MessageData, NewConversationItem
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.mcp_selection import MCP_SELECTION_PREFIX
from omnigent.server import session_wake
from omnigent.server.accounts_store import SqlAlchemyAccountStore
from omnigent.server.auth import LEVEL_EDIT, LEVEL_OWNER
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.host_registry import HostRegistry
from omnigent.server.managed_hosts import MANAGED_REPO_LABEL_KEY, REQUESTED_HOST_ID_LABEL_KEY
from omnigent.server.permissions import project_session_levels
from omnigent.server.schemas import SessionEventInput
from omnigent.server.startup_inputs import (
    STARTUP_LABEL,
    ManagedStartupInputs,
    StartupInputContext,
    deliver_turn,
    deliver_turn_result,
)
from omnigent.stores.conversation_store import MAX_PENDING_INPUTS, PENDING_INPUT_RESPONSE_ID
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
    # A server without the session's runner saves nothing, but a host-bound turn is held for its
    # host, which the saved turn's delivery then waits on.
    assert (
        await deliver_turn(elsewhere, inputs, session, "One", user_id=None, stable_id=first)
        is None
    )
    held = [] if host_id is None else [first]
    assert [item.id for item in conversations.list_pending_inputs(session.id)] == held
    try:
        if recovery == "reconnect":
            hosts = HostStore(db_uri)
            elsewhere.state.host_store = hosts
            elsewhere.state.host_sharded = True
            elsewhere.state.feature_flags = FeatureFlags(frozenset({Feature.FACTORY}))
            # Nothing live holds a host-bound turn for its host, and retries without a second save.
            assert (
                await deliver_turn(
                    elsewhere,
                    inputs,
                    session,
                    "Remote",
                    user_id=None,
                    stable_id="9" * 32,
                    automatic="ticket_update",
                )
                is None
            )
            if host_id is not None:
                hosts.upsert_on_connect(host_id, "Remote host", "owner@example.com")
            else:
                conversations.touch_runner_liveness([RUNNER], int(time.time()))
            elsewhere.state.host_sharded = False
            with recorded_statements(db_uri, own_work_only=True) as single_server_statements:
                assert (
                    await deliver_turn(
                        elsewhere,
                        inputs,
                        session,
                        "Remote",
                        user_id=None,
                        stable_id="9" * 32,
                        automatic="ticket_update",
                    )
                    is None
                )
            assert not any(
                "runner_last_seen" in sql or "hosts" in sql for sql in single_server_statements
            )
            elsewhere.state.host_sharded = True
            elsewhere.state.feature_flags = FeatureFlags()
            pending_before_off = conversations.list_pending_inputs(session.id)
            with recorded_statements(db_uri, own_work_only=True) as off_statements:
                assert (
                    await deliver_turn(
                        elsewhere, inputs, session, "Remote", user_id=None, stable_id="9" * 32
                    )
                    is None
                )
            # Flag off keeps the existing saved-input lookup, without liveness reads or a new save.
            assert not any("runner_last_seen" in sql or "hosts" in sql for sql in off_statements)
            assert conversations.list_pending_inputs(session.id) == pending_before_off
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
            pending = conversations.list_pending_inputs(session.id)
            assert [item.id for item in pending] == [*held, "9" * 32]
            saved = pending[-1]
            assert saved.id == "9" * 32
            assert saved.data.startup_options.automatic == "ticket_update"
            # A different service instance on the tunnel owner recovers the saved input.
            receiver = ManagedStartupInputs(conversations, HostRegistry())
            receiver.dispatch = dispatch
            try:
                receiver.runner_changed(here, RUNNER)
                await poll_until_async(
                    lambda: sent == ["One"] * len(held) + ["Remote"],
                    timeout_s=DELIVERY_TIMEOUT_S,
                )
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
            # A reconnect delivers a host-bound "One" before the list is cleared.
            assert sent == [
                *([] if host_id is not None and recovery == "reconnect" else ["One"]),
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
@pytest.mark.parametrize(
    "flags",
    [
        frozenset({Feature.HOST_SAVED_INPUT_SCAN, Feature.SAVED_MESSAGE_DELIVERY}),
        frozenset(),
        frozenset({Feature.FACTORY, Feature.FACTORY_DIGEST_WRITES}),
        frozenset({Feature.FACTORY}),
    ],
    ids=["flags-on", "flags-off", "factory-writer", "factory-writer-off"],
)
async def test_a_turn_to_an_asleep_role_wakes_it_once_and_is_delivered_after_it_connects(
    db_uri: str,
    flags: frozenset[Feature],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    session = conversations.create_conversation(
        agent_id=uuid.uuid4().hex,
        runner_id=RUNNER,
        host_id="e" * 32,
        workspace="/workspace",
    )
    # An unrelated label the wake must not load, so the re-read stays bounded to its keys.
    conversations.set_labels(
        session.id, {REQUESTED_HOST_ID_LABEL_KEY: "e" * 32, "example.unrelated": "x"}
    )
    # A projection without labels, as stuck-tool notices deliver it. Its caller copy carries an
    # MCP selection the wake must keep, and a repo label the store no longer has, which it drops.
    projected = conversations.get_conversation(session.id, label_keys=())
    caller = replace(
        projected,
        labels={MCP_SELECTION_PREFIX + "example": "1", MANAGED_REPO_LABEL_KEY: "stale-repo"},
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
    # The sleeping role has no runner in this server's tunnel registry until it comes back.
    asleep = SimpleNamespace(
        state=SimpleNamespace(tunnel_registry={}, feature_flags=FeatureFlags(flags))
    )
    connected = asyncio.Event()
    wakes: list[str] = []
    wake_labels: list[dict[str, str]] = []

    async def wake(**kwargs: Any) -> tuple[object, Any]:
        # The sandbox provider's resume stands in for the runner start; it finishes once connected.
        wakes.append(kwargs["session_id"])
        wake_labels.append(kwargs["conv"].labels)
        await connected.wait()
        return object(), kwargs["conv"]

    monkeypatch.setattr("omnigent.server.routes.sessions.ensure_runner_connected", wake)
    turn = "a" * 32
    factory_options = {"factory_delivery": True} if Feature.FACTORY in flags else {}
    try:
        assert (
            await deliver_turn(
                asleep,
                inputs,
                caller,
                "Asleep",
                user_id=None,
                stable_id=turn,
                **factory_options,
            )
            is None
        )
        await poll_until_async(lambda: wakes == [session.id], timeout_s=DELIVERY_TIMEOUT_S)
        [pending] = conversations.list_pending_inputs(session.id)
        receipt_enabled = Feature.FACTORY_DIGEST_WRITES in flags
        assert pending.data.startup_options.factory_delivery is receipt_enabled
        assert conversations.factory_delivery_saved(session.id, turn) is receipt_enabled
        if receipt_enabled:
            from omnigent.stores.factory_delivery import FactoryDeliveryCollision

            with pytest.raises(FactoryDeliveryCollision):
                await deliver_turn(
                    asleep,
                    inputs,
                    caller,
                    "Changed",
                    user_id=None,
                    stable_id=turn,
                    **factory_options,
                )
        # The wake reads the stored row, so the requested-host label reaches recovery,
        # while the re-read loads only the wake's labels. The caller's MCP selection is kept,
        # and a wake label only the caller had is not revived.
        assert wake_labels[0].get(REQUESTED_HOST_ID_LABEL_KEY) == "e" * 32
        assert wake_labels[0].get(MCP_SELECTION_PREFIX + "example") == "1"
        assert MANAGED_REPO_LABEL_KEY not in wake_labels[0]
        assert "example.unrelated" not in wake_labels[0]
        # A retry while the wake runs holds the turn again without a second wake or a second save.
        assert (
            await deliver_turn(
                asleep,
                inputs,
                session,
                "Asleep",
                user_id=None,
                stable_id=turn,
                **factory_options,
            )
            is None
        )
        assert [item.id for item in conversations.list_pending_inputs(session.id)] == [turn]
        assert wakes == [session.id]
        assert sent == []
        connected.set()
        await poll_until_async(
            lambda: session_wake.wake_starts.get(session.id) is None,
            timeout_s=DELIVERY_TIMEOUT_S,
        )
        assert wakes == [session.id]
        # The runner registers with the tunnel; the held turn is delivered exactly once.
        asleep.state.tunnel_registry[RUNNER] = object()
        inputs.runner_changed(asleep, RUNNER)
        await deliver_turn(
            asleep, inputs, session, "Asleep", user_id=None, stable_id=turn, **factory_options
        )
        await poll_until_async(lambda: sent == ["Asleep"], timeout_s=DELIVERY_TIMEOUT_S)
        await _settled(inputs, session.id, sent)
        assert sent == ["Asleep"]
        assert conversations.list_pending_inputs(session.id) == []
    finally:
        await inputs.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["shutdown", "enqueue", "flip"])
@pytest.mark.parametrize("delivery_enabled", [False, True])
async def test_a_drain_keeps_ownership_and_wakes_during_its_final_read(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, action: str, delivery_enabled: bool
) -> None:
    """Guard shutdown and late saves while a completed database read is waiting to resume."""
    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.saved_message_delivery_enabled = lambda: delivery_enabled
    session = conversations.create_conversation(agent_id=uuid.uuid4().hex, runner_id=RUNNER)
    inputs = ManagedStartupInputs(conversations, HostRegistry())
    app = SimpleNamespace(state=SimpleNamespace(tunnel_registry={RUNNER: object()}))
    loop = asyncio.get_running_loop()
    read_ready, release_read = asyncio.Event(), threading.Event()
    original_readers = {
        False: conversations.list_pending_inputs,
        True: conversations.list_pending_inputs_by_status,
    }
    reader_modes: list[bool] = []
    reads = 0
    sent: list[str] = []

    def pause_final_read(session_id: str, *, bounded: bool, **kwargs: Any):
        nonlocal reads
        reader_modes.append(bounded)
        items = original_readers[bounded](session_id, **kwargs)
        reads += 1
        if reads == 2:
            loop.call_soon_threadsafe(read_ready.set)
            assert release_read.wait(budget(10)), "The final read was not released"
        return items

    async def dispatch(context: StartupInputContext, session_id: str, event: SessionEventInput):
        assert await context.claim(conversations, session_id)
        sent.append(event.data["content"][0]["text"])
        return {"queued": True}

    monkeypatch.setattr(
        conversations,
        "list_pending_inputs",
        lambda session_id, **kwargs: pause_final_read(session_id, bounded=False, **kwargs),
    )
    monkeypatch.setattr(
        conversations,
        "list_pending_inputs_by_status",
        lambda session_id, **kwargs: pause_final_read(session_id, bounded=True, **kwargs),
    )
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
            if action == "flip":
                delivery_enabled = not delivery_enabled
            assert await deliver_turn(
                app, inputs, session, "Two", user_id=None, stable_id="b" * 32
            )
            drains.update(task for task, _wake in inputs._drains.values())
            release_read.set()
            await wait_for(asyncio.gather(*drains), "the late turn's drains to finish")
            assert sent == ["Two"]
            assert conversations.list_pending_inputs(session.id) == []
            if action == "flip":
                assert reader_modes[2:-1]
                assert all(mode == delivery_enabled for mode in reader_modes[2:-1])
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
    """Disabled accounting drops quietly without writing failure details."""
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
            # Only the startup UPSERT and settlement cleanup.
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


@pytest.mark.asyncio
@pytest.mark.parametrize("failures", ["automatic", "typed"])
async def test_failed_notices_filling_the_queue_make_room_for_factory_delivery(
    db_uri: str,
    client_for: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failures: str,
) -> None:
    """Failed automatic notices nobody retries must not refuse every later Factory delivery."""
    from omnigent.entities.conversation import StartupInputOptions
    from omnigent.stores.automatic_updates import parse_automatic_expiry

    app, client = client_for("factory,saved_message_delivery")
    conversations = SqlAlchemyConversationStore(db_uri)
    agent = await create_test_agent(client)
    session = conversations.create_conversation(agent_id=agent["id"], runner_id=RUNNER)
    inputs = app.state.session_inputs
    monkeypatch.setattr(app.state, "tunnel_registry", {RUNNER: object()})
    sent: list[str] = []

    async def dispatch(
        context: StartupInputContext, session_id: str, event: SessionEventInput
    ) -> dict[str, bool | str]:
        assert await context.claim(conversations, session_id)
        sent.append(event.data["content"][0]["text"])
        return {"queued": True}

    inputs.dispatch = dispatch
    typed = 1 if failures == "automatic" else MAX_PENDING_INPUTS
    kept = conversations.append(
        session.id,
        [
            NewConversationItem(
                type="message",
                response_id=PENDING_INPUT_RESPONSE_ID,
                status="failed",
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": "Failed notice"}],
                    startup_options=StartupInputOptions(
                        automatic=None if number < typed else "ticket_update"
                    ),
                ),
            )
            for number in range(MAX_PENDING_INPUTS)
        ],
    )[:typed]
    # Wraps the real read to count how often a deferral reads the session's failures.
    failure_reads: list[tuple[str, ...]] = []
    read_by_status = inputs.conversations.list_pending_inputs_by_status

    def counted_read(*args: Any, **kwargs: Any) -> Any:
        if kwargs.get("statuses") == ("failed",):
            failure_reads.append(kwargs["statuses"])
        return read_by_status(*args, **kwargs)

    monkeypatch.setattr(inputs.conversations, "list_pending_inputs_by_status", counted_read)

    def deliver() -> Awaitable[Any]:
        return deliver_turn_result(
            app,
            inputs,
            session,
            "Ticket update",
            user_id=None,
            stable_id="e" * 32,
            automatic="ticket_update",
            factory_delivery=True,
        )

    try:
        with caplog.at_level(logging.WARNING, logger="omnigent.server.startup_inputs"):
            assert await deliver() is None
        assert f"Factory delivery deferred for session {session.id}: " in caplog.text
        assert conversations.get_item(session.id, "e" * 32) is None
        assert len(failure_reads) == 1
        assert conversations.list_pending_inputs(session.id) == kept
        if failures == "typed":
            # Messages people typed wait for Retry or Stop, without a re-read per deferral.
            assert await deliver() is None
            assert len(failure_reads) == 1
            assert conversations.list_pending_inputs(session.id) == kept
            assert conversations.get_automatic_expiry(session.id) is None
            return
        expired = MAX_PENDING_INPUTS - typed
        ledger = parse_automatic_expiry(conversations.get_automatic_expiry(session.id))
        assert ledger.count == expired
        assert await deliver() == "delivering"
        await poll_until_async(lambda: "Ticket update" in sent, timeout_s=DELIVERY_TIMEOUT_S)
        texts = [
            *sent,
            *(
                item.data.model_dump()["content"][0]["text"]
                for item in conversations.list_pending_inputs(session.id)
            ),
        ]
        assert any(f"about {expired} automatic updates" in text for text in texts), texts
    finally:
        await inputs.shutdown()
