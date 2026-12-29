"""Reconnect refreshes stay batched without recovering rebound roots or losing healthy peers."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI

from omnigent.db.query_context import current_query_name
from omnigent.db.utils import generate_agent_id, get_or_create_engine
from omnigent.entities import Conversation, MessageData, NewConversationItem
from omnigent.host.frames import CAP_MCP_REGISTRY, CAP_TCP_EGRESS
from omnigent.runner import create_runner_app
from omnigent.runner.transports.ws_tunnel.frames import HelloFrame, encode_frame
from omnigent.runtime import get_artifact_store
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server import disconnect_evidence, session_live_state, shutdown_state
from omnigent.server.app import create_app
from omnigent.server.bundles import bundle_location
from omnigent.server.disconnect_evidence import DisconnectEvidence
from omnigent.server.feature_flags import Feature
from omnigent.server.routes import sessions
from omnigent.server.routes._sessions import common, orchestration
from omnigent.server.routes._sessions.common import _next_status_intake
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store import (
    PENDING_INPUT_RESPONSE_ID,
    RUN_INTERRUPTED_AT_LABEL_KEY,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.polling import poll_until_async
from tests._helpers.statements import is_write_statement, recorded_statements
from tests.server.helpers import build_agent_bundle, wait_for_tunnel_registration
from tests.server.integration.test_runner_tunnel_route import _connect_route
from tests.server.test_runner_query_budget import budget_app as budget_app

pytestmark = [pytest.mark.asyncio, pytest.mark.parametrize("features", [""])]
_RUNNER = "runner-reconnect-reads"
_OTHER_RUNNER = "runner-reconnect-other"
_BULK_QUERY = "omnigent.conversation_store.get_conversations"
_ROOT_QUERY = "omnigent.conversation_store.select_conversation_by_id"


def _roots(app: FastAPI, *, eager: bool = False) -> list[Conversation]:
    store = app.state.runner_router._conversation_store
    agent_id = None
    if eager:
        agent_id = generate_agent_id()
        bundle = build_agent_bundle("reconnect-reads")
        location = bundle_location(agent_id, bundle)
        get_artifact_store().put(location, bundle)
        app.state.agent_store.create(agent_id, "Reconnect reads", location)
    roots = []
    for index in range(200):
        root = store.create_conversation(
            runner_id=_RUNNER, agent_id=agent_id if index == 0 else None
        )
        store.set_session_live_status(root.id, "running" if eager and index == 0 else "idle")
        roots.append(root)
    return roots


class _AnswerSessionInit(httpx.AsyncBaseTransport):
    """The runner process's session-init reply, naming whether it runs the session's turn."""

    def __init__(
        self,
        inner: httpx.AsyncBaseTransport,
        turn_running: bool | None,
        before_reply: Callable[[str], None] | None = None,
        runtime_restarted: bool = True,
    ) -> None:
        self._inner = inner
        self._turn_running = turn_running
        self._before_reply = before_reply
        self._runtime_restarted = runtime_restarted
        self.requests: list[httpx.Request] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.method != "POST" or request.url.path != "/v1/sessions":
            return await self._inner.handle_async_request(request)
        body = json.loads(request.content)
        if self._before_reply is not None:
            self._before_reply(body["session_id"])
        # An older runner sends only ``status``, which reads idle here either way.
        reply = {"id": body["session_id"], "agent_id": body["agent_id"], "status": "idle"}
        if self._turn_running is not None:
            reply["turn_running"] = self._turn_running
            reply["runtime_restarted"] = self._runtime_restarted
        return httpx.Response(201, json={**reply, "recovery_turn": False, "created_at": 0})

    def input_dispatches(self, session_id: str) -> list[httpx.Request]:
        """Requests that would deliver input to the session's runner."""
        path = f"/v1/sessions/{session_id}/events"
        return [r for r in self.requests if r.method == "POST" and r.url.path == path]


@asynccontextmanager
async def _reconnect(
    app: FastAPI,
    caplog: pytest.LogCaptureFixture,
    *,
    fake_init: bool = False,
    turn_running: bool | None = None,
    before_reply: Callable[[str], None] | None = None,
    runtime_restarted: bool = True,
) -> AsyncIterator[httpx.AsyncClient]:
    caplog.set_level(logging.INFO, logger="omnigent.server.app")
    caplog.set_level(logging.INFO, logger="omnigent.server.runner_session_init")
    caplog.set_level(logging.INFO, logger="omnigent.server.routes.runner_tunnel")
    server_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://server"
    )
    runner_app = create_runner_app(server_client=server_client)
    transport: httpx.AsyncBaseTransport = httpx.ASGITransport(app=runner_app)
    if fake_init:
        transport = _AnswerSessionInit(transport, turn_running, before_reply, runtime_restarted)
    runner_client = httpx.AsyncClient(transport=transport, base_url="http://runner")
    app.state.runner_router._clients[_RUNNER] = runner_client
    communicator = None
    try:
        communicator = await _connect_route(app, f"/v1/runners/{_RUNNER}/tunnel")
        hello = HelloFrame(
            runner_version="0.1.0-test",
            frame_protocol_version=1,
            harnesses=["claude-sdk"],
            envs=["os_sandbox"],
            capabilities=[CAP_MCP_REGISTRY, CAP_TCP_EGRESS],
        )
        await communicator.send_input({"type": "websocket.receive", "text": encode_frame(hello)})
        await wait_for_tunnel_registration(communicator, app.state.tunnel_registry, _RUNNER)
        await poll_until_async(
            lambda: any(
                getattr(record, "event_name", None) == "runner_recovery"
                and record.attributes.get("outcome") == "completed"
                for record in caplog.records
            ),
            timeout_s=60,
        )
        await asyncio.wrap_future(session_live_state.submit("reconnect barrier", lambda: None))
        yield runner_client
    finally:
        await app.state.session_inputs.shutdown()
        relays = [handle.task for handle in sessions._runner_relay_tasks.values()]
        for task in relays:
            task.cancel()
        await asyncio.gather(*relays, return_exceptions=True)
        sessions._runner_relay_tasks.clear()
        if communicator is not None:
            await communicator.send_input({"type": "websocket.disconnect", "code": 1000})
            await communicator.wait(timeout=10)
        grace = [
            task
            for task in asyncio.all_tasks()
            if task.get_name().startswith(f"runner-disconnect-grace-{_RUNNER}")
        ]
        for task in grace:
            task.cancel()
        await asyncio.gather(*grace, return_exceptions=True)
        await runner_client.aclose()
        await server_client.aclose()


def _decisions(caplog: pytest.LogCaptureFixture) -> set[str]:
    return {
        record.session_id
        for record in caplog.records
        if getattr(record, "event_name", None) == "runner_session_init_decision"
        and record.attributes.get("init_trigger") == "runner_connect"
    }


def _bulk_start(statement: str) -> bool:
    return current_query_name() == _BULK_QUERY and "\nFROM conversations \n" in statement


def _contains_id(context: Any, session_id: str) -> bool:
    return any(
        session_id in value if isinstance(value, (list, tuple)) else value == session_id
        for parameters in context.compiled_parameters
        for value in parameters.values()
    )


async def test_idle_reconnect_final_refresh_statement_budget(
    budget_app: FastAPI, db_uri: str, caplog: pytest.LogCaptureFixture
) -> None:
    # A real 200-root reconnect catches accidental per-root reads that small journeys hide.
    roots = _roots(budget_app)
    assert not budget_app.state.feature_flags.enabled(Feature.FACTORY)
    assert not budget_app.state.feature_flags.enabled(Feature.SAVED_MESSAGE_DELIVERY)
    engine = get_or_create_engine(db_uri)
    with engine.connect() as connection:
        version = (
            connection.execute(sa.text("SELECT version()")).scalar_one()
            if engine.dialect.name == "postgresql"
            else ""
        )
    print(f"TEST ENGINE: {engine.dialect.name}/{engine.dialect.driver} {version}")
    with recorded_statements(db_uri) as statements:
        async with _reconnect(budget_app, caplog):
            assert {root.id for root in roots} <= set(sessions._runner_relay_tasks)
            assert _decisions(caplog) == {root.id for root in roots}
    reads = sum(statement.lstrip().upper().startswith("SELECT ") for statement in statements)
    writes = sum(is_write_statement(statement) for statement in statements)
    # Discovery uses three reads, then the two existing attachment pages use six.
    final_reads = reads - 9
    print(f"RECONNECT COUNTS: reads={reads} final_reads={final_reads} writes={writes}")
    # This row guards reads only; disconnect cleanup writes finish asynchronously.
    assert final_reads <= 6
    assert reads <= 15


@pytest.mark.parametrize("timing", ["before_attach", "before_recovery", "before_initialize"])
async def test_reconnect_refuses_rebound_root(
    budget_app: FastAPI, db_uri: str, caplog: pytest.LogCaptureFixture, timing: str
) -> None:
    # Race timings guard both snapshot freshness and the eager root's last-moment read.
    roots = _roots(budget_app, eager=timing == "before_initialize")
    target = roots[0]
    store = budget_app.state.runner_router._conversation_store
    engine = get_or_create_engine(db_uri)
    batches = 0
    rebound = False

    def rebind() -> None:
        nonlocal rebound
        rebound = True
        store.replace_runner_id(target.id, _OTHER_RUNNER)

    def before_read(connection: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        nonlocal batches
        if _bulk_start(statement):
            batches += 1
            if not rebound and (
                (timing == "before_attach" and batches == 1)
                or (timing == "before_recovery" and batches == 3)
            ):
                rebind()
        if (
            timing == "before_initialize"
            and batches >= 3
            and current_query_name() == _BULK_QUERY
            and "\nFROM omnigent_conversation_metadata \n" in statement
            and _contains_id(_args[1], target.id)
        ):
            connection.info["rebind_after_refresh"] = True

    def checked_in(_connection: Any, record: Any) -> None:
        if record.info.pop("rebind_after_refresh", False) and not rebound:
            rebind()

    sa.event.listen(engine, "before_cursor_execute", before_read)
    sa.event.listen(engine, "checkin", checked_in)
    try:
        async with _reconnect(budget_app, caplog) as runner_client:
            assert rebound
            assert store.get_conversation(target.id).runner_id == _OTHER_RUNNER
            assert _decisions(caplog) == {root.id for root in roots[1:]}
            assert not budget_app.state.runner_session_initializer.is_initialized(
                target, runner_client
            )
            attached = set(sessions._runner_relay_tasks)
            assert {root.id for root in roots[1:]} <= attached
            if timing == "before_attach":
                assert target.id not in attached
    finally:
        sa.event.remove(engine, "before_cursor_execute", before_read)
        sa.event.remove(engine, "checkin", checked_in)


@pytest.mark.parametrize("failure", ["batch", "root"])
async def test_reconnect_read_failures_are_isolated(
    budget_app: FastAPI, db_uri: str, caplog: pytest.LogCaptureFixture, failure: str
) -> None:
    # Driver faults prove a failed refresh cannot strand a batch or unrelated roots.
    roots = _roots(budget_app, eager=failure == "root")
    engine = get_or_create_engine(db_uri)
    batches = 0
    failed = False

    def fail_once(_connection: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        nonlocal batches, failed
        if _bulk_start(statement):
            batches += 1
        should_fail = (
            _bulk_start(statement) and batches == 3
            if failure == "batch"
            else current_query_name() == _ROOT_QUERY
            and _contains_id(_args[1], roots[0].id)
            and statement.lstrip().upper().startswith("SELECT ")
        )
        if should_fail and not failed:
            failed = True
            raise sa.exc.OperationalError(statement, None, RuntimeError("injected read failure"))

    sa.event.listen(engine, "before_cursor_execute", fail_once)
    try:
        async with _reconnect(budget_app, caplog):
            assert failed
            expected = {root.id for root in (roots if failure == "batch" else roots[1:])}
            assert _decisions(caplog) == expected
            assert {root.id for root in roots} <= set(sessions._runner_relay_tasks)
            assert batches == 4
            if failure == "batch":
                assert "reading roots separately" in caplog.text
            else:
                assert "Failed to re-assign session" in caplog.text
    finally:
        sa.event.remove(engine, "before_cursor_execute", fail_once)


def _running_root(app: FastAPI, *, host_id: str | None = None) -> Conversation:
    """One root with an agent, saved mid-turn on the runner, with a submitted input."""
    store = app.state.runner_router._conversation_store
    agent_id = generate_agent_id()
    bundle = build_agent_bundle("reconnect-reads")
    location = bundle_location(agent_id, bundle)
    get_artifact_store().put(location, bundle)
    app.state.agent_store.create(agent_id, "Reconnect reads", location)
    root = store.create_conversation(
        runner_id=_RUNNER,
        agent_id=agent_id,
        host_id=host_id,
        workspace="/workspace" if host_id is not None else None,
    )
    store.set_session_live_status(root.id, "running")
    store.append(
        root.id,
        [
            NewConversationItem(
                type="message",
                response_id=PENDING_INPUT_RESPONSE_ID,
                status="incomplete",
                stable_id=uuid4().hex,
                data=MessageData(
                    role="user", content=[{"type": "input_text", "text": "lost with the runner"}]
                ),
            )
        ],
    )
    return root


@pytest.mark.parametrize(
    ("turn_running", "runtime_restarted"),
    [(False, True), (True, True), (None, True), (False, False)],
    ids=["no_turn", "runs_turn", "older_runner", "same_runner_turn_ended"],
)
async def test_fresh_runner_under_the_same_id_settles_only_a_turn_it_does_not_run(
    budget_app: FastAPI,
    caplog: pytest.LogCaptureFixture,
    turn_running: bool | None,
    runtime_restarted: bool,
) -> None:
    # The runner died mid-turn and one registers under its id: it runs the turn, or it doesn't.
    # The same runner, whose turn ended while its tunnel was down, reports that end itself.
    root = _running_root(budget_app)
    store = budget_app.state.runner_router._conversation_store
    [submitted] = store.list_pending_inputs(root.id)
    async with _reconnect(
        budget_app,
        caplog,
        fake_init=True,
        turn_running=turn_running,
        runtime_restarted=runtime_restarted,
    ) as runner_client:
        assert budget_app.state.runner_session_initializer.is_initialized(root, runner_client)
        if turn_running is False and runtime_restarted:
            await poll_until_async(
                lambda: store.get_conversation(root.id).live_status == "idle", timeout_s=10
            )
        else:
            # A runner running the turn, one too old to say, or one that already had the
            # session leaves it as it was, with no failure shown in between.
            assert store.get_conversation(root.id).live_status == "running"
            assert sessions._session_status_cache.get(root.id) != "failed"
        # The submitted input is neither lost nor sent again.
        assert runner_client._transport.input_dispatches(root.id) == []
    assert [(item.id, item.status) for item in store.list_pending_inputs(root.id)] == [
        (submitted.id, "incomplete")
    ]


@pytest.mark.parametrize(
    ("drop_age_s", "previous_connection_offset_s", "names_drop"),
    [
        pytest.param(2.0, None, True, id="no-earlier-connection-known"),
        pytest.param(2.0, -5.0, True, id="drop-ended-the-previous-connection"),
        # A host hold kept the turn past the grace; the previous connection's drop still counts.
        pytest.param(
            orchestration.RUNNER_DISCONNECT_GRACE_S + 60.0,
            -5.0,
            True,
            id="drop-older-than-the-grace",
        ),
        # The dropped tunnel's successor recovered the turn, then went away without a drop.
        pytest.param(2.0, 1.0, False, id="drop-predates-the-previous-connection"),
    ],
)
async def test_a_turn_lost_on_reconnect_names_the_drop_before_it(
    budget_app: FastAPI,
    caplog: pytest.LogCaptureFixture,
    drop_age_s: float,
    previous_connection_offset_s: float | None,
    names_drop: bool,
) -> None:
    # The runner's tunnel dropped with 1006 before a fresh runner took its id.
    root = _running_root(budget_app)
    sessions._session_status_cache[root.id] = "running"
    dropped_at = time.time() - drop_age_s
    disconnect_evidence.remember_runner_drop(
        _RUNNER,
        DisconnectEvidence(
            disconnected_at=dropped_at,
            close_code=1006,
            close_reason_category="abnormal",
            connection_age_s=7.25,
        ),
    )
    if previous_connection_offset_s is not None:
        disconnect_evidence.record_runner_connection(
            _RUNNER, dropped_at + previous_connection_offset_s
        )
    async with _reconnect(budget_app, caplog, fake_init=True, turn_running=False):
        pass
    [failure] = [
        record
        for record in caplog.records
        if getattr(record, "event_name", None) == "session_turn_failed"
        and getattr(record, "session_id", None) == root.id
    ]
    assert failure.attributes["origin"] == "runner_disconnected_mid_turn"
    if names_drop:
        assert failure.attributes["drop_close_code"] == "1006"
        assert failure.attributes["drop_connection_age_s"] == "7.25"
    else:
        assert not [key for key in failure.attributes if key.startswith("drop_")]


async def test_a_return_after_a_handoff_does_not_name_the_handoff_close(
    budget_app: FastAPI, caplog: pytest.LogCaptureFixture
) -> None:
    # The runner leaves this replica in a handoff and runs the turn elsewhere, then a
    # fresh runtime comes back here without it.
    root = _running_root(budget_app)
    sessions._session_status_cache[root.id] = "running"
    try:
        async with _reconnect(budget_app, caplog, fake_init=True, turn_running=True):
            shutdown_state.mark_runner_handed_off(_RUNNER, reason="rebalance")
        handoff = disconnect_evidence.recent_runner_drop(_RUNNER, since=0.0)
        assert handoff is not None, "the handoff close should still be remembered for the relay"
        caplog.clear()
        async with _reconnect(budget_app, caplog, fake_init=True, turn_running=False):
            pass
    finally:
        shutdown_state.clear_runner_handoff(_RUNNER)
    [failure] = [
        record
        for record in caplog.records
        if getattr(record, "event_name", None) == "session_turn_failed"
        and getattr(record, "session_id", None) == root.id
    ]
    assert failure.attributes["origin"] == "runner_disconnected_mid_turn"
    assert not [key for key in failure.attributes if key.startswith("drop_")]


async def test_a_turn_started_after_the_reconnect_is_not_failed(
    budget_app: FastAPI, caplog: pytest.LogCaptureFixture
) -> None:
    # The cache still says running from the dead turn; a new turn starts before init replies.
    root = _running_root(budget_app)
    store = budget_app.state.runner_router._conversation_store
    sessions._session_status_cache[root.id] = "running"
    async with _reconnect(
        budget_app,
        caplog,
        fake_init=True,
        turn_running=False,
        before_reply=lambda session_id: sessions._publish_status(session_id, "running"),
    ):
        assert sessions._session_status_cache.get(root.id) == "running"
    assert store.get_conversation(root.id).live_status == "running"


async def test_a_root_rebound_while_its_old_runner_initializes_is_not_failed(
    budget_app: FastAPI, caplog: pytest.LogCaptureFixture
) -> None:
    # The session moves to another runner while the reconnected one is still answering init.
    root = _running_root(budget_app)
    store = budget_app.state.runner_router._conversation_store
    sessions._session_status_cache[root.id] = "running"
    async with _reconnect(
        budget_app,
        caplog,
        fake_init=True,
        turn_running=False,
        before_reply=lambda session_id: store.replace_runner_id(session_id, _OTHER_RUNNER),
    ):
        assert sessions._session_status_cache.get(root.id) == "running"
    assert sessions._last_task_error_from_labels(store.get_conversation(root.id).labels) is None


async def test_a_turn_edge_received_before_the_settle_still_wins(
    budget_app: FastAPI, caplog: pytest.LogCaptureFixture
) -> None:
    # A new turn's edge takes its intake after the connect but applies after the settle.
    root = _running_root(budget_app)
    received: list[int] = []
    async with _reconnect(
        budget_app,
        caplog,
        fake_init=True,
        turn_running=False,
        before_reply=lambda _session_id: received.append(_next_status_intake()),
    ):
        await poll_until_async(
            lambda: sessions._session_status_cache.get(root.id) == "idle", timeout_s=10
        )
        sessions._publish_status(root.id, "running", status_intake=received[0])
        assert sessions._session_status_cache.get(root.id) == "running"


@pytest.mark.parametrize("recording", ["cancelled_in_its_write", "after_the_new_turn"])
async def test_a_settle_recorded_late_keeps_a_new_turns_cleared_labels(
    budget_app: FastAPI, monkeypatch: pytest.MonkeyPatch, recording: str
) -> None:
    # The settle has published its failure; a new turn's edge clears the failure labels
    # and runs before the settle's label write, or while that write is still in flight
    # and its relay has been cancelled.
    root = _running_root(budget_app)
    store = budget_app.state.runner_router._conversation_store
    sessions._session_status_cache[root.id] = "running"
    failure = orchestration._publish_turn_lost_with_runner(
        root.id, status_intake=_next_status_intake()
    )
    assert failure is not None

    async def new_turn() -> None:
        # The external status route clears the labels, then publishes the edge.
        await sessions._persist_session_status_error_labels(root.id, None, store)
        sessions._publish_status(root.id, "running")

    def record() -> Any:
        return orchestration._record_turn_lost_with_runner(
            root.id, store, _RUNNER, failure, conversation=root
        )

    if recording == "after_the_new_turn":
        await new_turn()
        await record()
    else:
        write_started, release_write = threading.Event(), threading.Event()
        set_labels = store.set_labels

        def hold_failure_write(conversation_id: str, updates: dict[str, str]) -> None:
            if "runner_disconnected" in updates.values():
                write_started.set()
                release_write.wait(timeout=10)
            set_labels(conversation_id, updates)

        monkeypatch.setattr(store, "set_labels", hold_failure_write)
        recorded = asyncio.create_task(record())
        assert await asyncio.to_thread(write_started.wait, 10)
        recorded.cancel()
        started = asyncio.create_task(new_turn())
        # The new turn finishes, or waits behind the in-flight failure write.
        await poll_until_async(
            lambda: (
                started.done()
                or getattr(common._session_error_label_locks.get(root.id), "writers", 0) > 1
            ),
            timeout_s=10,
        )
        release_write.set()
        await started
        with pytest.raises(asyncio.CancelledError):
            await recorded
    assert sessions._session_status_cache.get(root.id) == "running"
    labels = store.get_conversation(root.id).labels
    assert sessions._last_task_error_from_labels(labels) is None
    assert not labels.get(RUN_INTERRUPTED_AT_LABEL_KEY)


@pytest.fixture
def recovery_app(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    features: str,
) -> FastAPI:
    """The budget harness with a host store, so host session recovery exists."""
    monkeypatch.setenv("OMNIGENT_FEATURES", ",".join(filter(None, ("-factory", features))))
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
        project_store=SqlAlchemyProjectStore(db_uri),
        host_store=HostStore(db_uri),
        host_session_recovery=True,
    )


async def test_a_turn_host_recovery_is_resuming_is_not_failed(
    recovery_app: FastAPI, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Host recovery has launched the replacement runner and will dispatch its continuation.
    budget_app = recovery_app
    root = _running_root(budget_app, host_id=uuid4().hex)
    store = budget_app.state.runner_router._conversation_store
    recoverer = budget_app.state.host_session_recoverer
    monkeypatch.setattr(recoverer, "enabled", lambda host_id: host_id == root.host_id)
    recoverer.record_turn(root.id, _RUNNER, "resp_interrupted", finished=False)
    recoverer.record_interruption(store.get_conversation(root.id))
    intent = store.get_session_recovery(root.id)
    assert store.replace_session_recovery(root.id, intent, replace(intent, phase="launching"))
    async with _reconnect(budget_app, caplog, fake_init=True, turn_running=False) as client:
        assert budget_app.state.runner_session_initializer.is_initialized(root, client)
    assert store.get_conversation(root.id).live_status == "running"
    assert not [
        record
        for record in caplog.records
        if getattr(record, "event_name", None) == "session_turn_failed"
    ]
