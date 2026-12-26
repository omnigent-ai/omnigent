"""Recovery stays quiet with delivery off and takes one bounded pass with it on."""

from __future__ import annotations

import asyncio
import gc
import json
import logging
import math
import os
import re
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI

from omnigent.db.db_models import SqlConversation, SqlConversationItem, current_workspace_id
from omnigent.db.query_context import current_query_name
from omnigent.db.utils import generate_agent_id
from omnigent.entities.conversation import Conversation, MessageData, NewConversationItem
from omnigent.runner import create_runner_app
from omnigent.runtime import get_artifact_store, pending_inputs
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server import session_live_state
from omnigent.server.app import create_app
from omnigent.server.bundles import bundle_location
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.routes import sessions
from omnigent.server.startup_inputs import STARTUP_LABEL, ManagedStartupInputs
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.automatic_updates import (
    EXPIRED_AUTOMATIC_LABEL,
    parse_automatic_expiry,
    record_expired_automatic,
)
from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.polling import poll_until_async
from tests._helpers.statements import is_write_statement, recorded_statements
from tests.budgets import budget
from tests.e2e.conftest import mock_llm_server_url as mock_llm_server_url
from tests.server.helpers import build_agent_bundle
from tests.server.integration.test_runner_tunnel_route import _connect_route, _send_hello

# A short observation includes initial recovery; the long idle row proves it stops.
_STEADY_SECONDS = 2.0
# Cancelled sessions keep the same five-second wait with either gate state.
_CANCELLED_OFF_POLL_SECONDS = 5.0
_CANCELLED_ON_POLL_SECONDS = 5.0
# sqlalchemy_store.py:1590–1597 reads conversation, metadata and labels; :3310 adds inputs.
_READS_PER_DRAIN_PASS = 4
# Read metadata, conversations, and labels for the binding list and batch refresh.
_STARTUP_READS_PER_RUNNER = 6
# Read the root's metadata, conversation, labels, agent, and child bindings.
_STARTUP_READS_PER_BOUND_SESSION = 5
# Schema and fixture setup finish before recording, so there are no fixed reads.
_STARTUP_FIXED_READS = 0
# Stamp runner liveness with two bulk metadata UPDATEs per connect.
_STARTUP_WRITES_PER_RUNNER = 2
# Flag-on connect pass: one page per runner (startup_inputs.py:1064, 1077, 1090).
_RECOVERY_READS_PER_PAGE = 5
# Each cancelled session's restore and drain reads (startup_inputs.py:170, 190, 198, 1247, 1254).
_RECOVERY_READS_PER_CANCELLED_SESSION = 9
_STEADY_READ_BUDGET = 0
# Measured for ten runners of fifty sessions with two saved inputs: the connect-attached
# reads plus both pages of each runner. The idle window adds none.
_BASELINE_STARTUP_RECOVERY_READS = 190
_STEADY_WRITE_BUDGET = 0


@pytest.fixture
def budget_app(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    features: str,
) -> FastAPI:
    return _budget_app(db_uri, tmp_path, monkeypatch, features)


def _budget_app(
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    features: str,
    **options: Any,
) -> FastAPI:
    """Build the budget harness app; *options* go to ``create_app``."""
    monkeypatch.setenv("OMNIGENT_FEATURES", ",".join(filter(None, ("-factory", features))))
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
        # There is no host in this harness, so the host scan cannot run even by default.
        project_store=SqlAlchemyProjectStore(db_uri),
        **options,
    )


def _counts(statements: list[str]) -> dict[str, int]:
    # SQLite connection configuration and transaction boundaries are not data reads.
    controls = sum(
        statement.lstrip().upper().startswith(("PRAGMA ", "BEGIN")) for statement in statements
    )
    writes = sum(is_write_statement(statement) for statement in statements)
    return {"reads": len(statements) - writes - controls, "writes": writes, "controls": controls}


# Names only the recovery pass issues on connect; get_conversations also serves child recovery.
_RECOVERY_PASS_QUERY_NAMES = frozenset(
    {"list_runner_session_statuses", "sessions_with_pending_inputs"}
)


@contextmanager
def _recovery_queries(
    store: SqlAlchemyConversationStore,
    query_names: frozenset[str] = frozenset(
        {
            "list_conversations_by_runner_id",
            "list_runner_session_statuses",
            "get_conversations",
            "sessions_with_pending_inputs",
        }
    ),
) -> Iterator[list[tuple[float, str]]]:
    """Observe named recovery reads separately from a saved session's own drain."""
    queries: list[tuple[float, str]] = []

    def record(_connection, _cursor, statement, _parameters, _context, _many):
        name = current_query_name() or ""
        if statement.lstrip().upper().startswith("SELECT") and name.rsplit(".", 1)[-1] in (
            query_names
        ):
            queries.append((time.monotonic(), statement))

    engines = list(dict.fromkeys([store._engine, store._conv_engine]))
    for engine in engines:
        sa.event.listen(engine, "before_cursor_execute", record)
    try:
        yield queries
    finally:
        for engine in engines:
            sa.event.remove(engine, "before_cursor_execute", record)


@contextmanager
def _failing_pending_batch_reads(
    store: SqlAlchemyConversationStore, *, fail_attempt: Callable[[int], bool]
) -> Iterator[list[float]]:
    """Fail the recovery pass's pending-batch reads that *fail_attempt* selects, in SQL."""
    attempts: list[float] = []

    def fail(_connection, _cursor, statement, parameters, *_args):
        if (current_query_name() or "").rsplit(".", 1)[-1] != "sessions_with_pending_inputs":
            return
        if not statement.lstrip().upper().startswith("SELECT"):
            return
        attempts.append(time.monotonic())
        if fail_attempt(len(attempts)):
            raise sa.exc.OperationalError(
                statement, parameters, RuntimeError("Injected pending-read failure")
            )

    sa.event.listen(store._conv_engine, "before_cursor_execute", fail)
    try:
        yield attempts
    finally:
        sa.event.remove(store._conv_engine, "before_cursor_execute", fail)


def _statement_shape(statement: str) -> str:
    statement = re.sub(r"%\([^)]+\)s", "?", statement)
    statement = re.sub(r"'(?:''|[^'])*'|\b\d+(?:\.\d+)?\b", "?", statement)
    statement = re.sub(r"\?(?:\s*,\s*\?)+", "?", statement)
    return " ".join(statement.split())


def _receipt_watches_armed(
    inputs: ManagedStartupInputs, conversations: list[Conversation]
) -> bool:
    """Whether each cancelled session's drain has read its interrupted input and armed a watch."""
    armed = {key[1] for key in inputs._receipt_watches}
    return all(conversation.id in armed for conversation in conversations)


def _create_cancelled_input(app: FastAPI, *, agent_id: str, runner_id: str) -> Conversation:
    """Set up a cancelled input for the poll row and its matching flags-off control."""
    store = app.state.runner_router._conversation_store
    conversation = store.create_conversation(agent_id=agent_id, runner_id=runner_id)
    store.set_session_live_status(conversation.id, "idle")
    store.append(
        conversation.id,
        [
            NewConversationItem(
                type="message",
                response_id=PENDING_INPUT_RESPONSE_ID,
                status="incomplete",
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": "Await the terminal receipt."}],
                ),
            )
        ],
    )
    store.set_labels(conversation.id, {STARTUP_LABEL: "cancelled"})
    return conversation


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "runner_count,idle_session_count,features,cancelled_sessions,delivery_enabled",
    [
        pytest.param(n, m, flags, cancelled, False, id=f"{n}-{m}-{name}")
        for n, m in [(1, 0), (1, 50), (10, 0), (10, 50)]
        for flags, cancelled, name in [
            ("", 0, "default"),
            ("-saved_message_delivery,-host_saved_input_scan", 0, "strict"),
            ("", 1, "cancelled-default"),
        ]
    ]
    + [
        pytest.param(10, 50, "saved_message_delivery", 0, True, id="10-50-saved-delivery-on"),
        pytest.param(1, 0, "saved_message_delivery", 1, True, id="1-0-cancelled-delivery-on"),
        pytest.param(1, 0, "saved_message_delivery", 2, True, id="1-0-two-cancelled-delivery-on"),
    ],
)
async def test_idle_runner_query_budget(
    budget_app: FastAPI,
    db_uri: str,
    runner_count: int,
    idle_session_count: int,
    features: str,
    cancelled_sessions: int,
    delivery_enabled: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    app = budget_app
    assert not app.state.feature_flags.enabled(Feature.FACTORY)
    assert app.state.feature_flags.enabled(Feature.SAVED_MESSAGE_DELIVERY) == delivery_enabled
    assert app.state.feature_flags.enabled(Feature.HOST_SAVED_INPUT_SCAN) == (
        "-host_saved_input_scan" not in features
    )
    assert app.state.session_inputs is not None
    store = app.state.runner_router._conversation_store
    agent_id = generate_agent_id()
    bundle = build_agent_bundle("idle-agent")
    location = bundle_location(agent_id, bundle)
    get_artifact_store().put(location, bundle)
    agent = app.state.agent_store.create(agent_id, "Idle agent", location)
    runner_ids = [f"budget-runner-{index}" for index in range(runner_count)]
    conversations = []
    for index in range(idle_session_count):
        conversation = store.create_conversation(
            agent_id=agent.id, runner_id=runner_ids[index % runner_count]
        )
        store.set_session_live_status(conversation.id, "idle")
        conversations.append(conversation)

    cancelled_conversations = [
        _create_cancelled_input(app, agent_id=agent.id, runner_id=runner_ids[0])
        for _ in range(cancelled_sessions)
    ]
    conversations.extend(cancelled_conversations)

    communicators = []
    runner_clients = []
    server_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://server"
    )
    caplog.set_level(logging.INFO, logger="omnigent.server.routes.runner_tunnel")
    try:
        # Use the real runner ASGI app without starting a host or any harness process.
        for runner_id in runner_ids:
            runner_app = create_runner_app(server_client=server_client)
            client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=runner_app), base_url="http://runner"
            )
            runner_clients.append(client)
            app.state.runner_router._clients[runner_id] = client
        with (
            recorded_statements(db_uri) as observed,
            _recovery_queries(store, _RECOVERY_PASS_QUERY_NAMES) as recovery_queries,
        ):
            for runner_id in runner_ids:
                communicator = await _connect_route(app, f"/v1/runners/{runner_id}/tunnel")
                communicators.append(communicator)
                await _send_hello(communicator, app.state.tunnel_registry, runner_id=runner_id)
            await poll_until_async(
                lambda: (
                    sum(
                        getattr(record, "event_name", None) == "runner_recovery"
                        and record.attributes.get("outcome") == "completed"
                        for record in caplog.records
                    )
                    == runner_count
                ),
                timeout_s=budget(10),
                interval_s=0.01,
            )
            # Drain the ordered writer, as in tests/server/test_app.py:3201.
            await asyncio.wrap_future(
                session_live_state.submit("query budget barrier", lambda: None)
            )
            inputs = app.state.session_inputs
            if delivery_enabled:
                # The connect hook starts the saved-input pass, and each cancelled drain's first
                # read arms its receipt watch. Wait for both so the snapshot excludes neither.
                await poll_until_async(
                    lambda: (
                        not inputs._runner_workers
                        and _receipt_watches_armed(inputs, cancelled_conversations)
                    ),
                    timeout_s=budget(10),
                    interval_s=0.01,
                )
            startup = observed.copy()
            # Starting and settling the drains is test setup, outside the reconnect budget.
            for conversation in cancelled_conversations:
                assert await inputs.deliver_pending(app, conversation.id) is True
            if cancelled_conversations:
                # A receipt watch is armed after the cancelled drain's first database pass.
                # startup_inputs.py:1328–1330 expires it after 600 seconds; do not wait for it.
                await poll_until_async(
                    lambda: _receipt_watches_armed(inputs, cancelled_conversations),
                    timeout_s=budget(5),
                    interval_s=0.01,
                )
            steady_seconds = (
                _CANCELLED_OFF_POLL_SECONDS + 1 if cancelled_sessions else _STEADY_SECONDS
            )
            steady_start = len(observed)
            await asyncio.sleep(steady_seconds)
            steady = observed[steady_start:]
        # Ordered recovery pages are distinct from the connect hook's unpaged attachment.
        rescan_shapes = Counter(
            shape
            for sql in observed
            if "FROM omnigent_conversation_metadata WHERE " in (shape := _statement_shape(sql))
            and "omnigent_conversation_metadata.runner_id = ?" in shape
            and "ORDER BY omnigent_conversation_metadata.id LIMIT " in shape
        )
        result = {
            "features": features,
            "cancelled_sessions": cancelled_sessions,
            "runners": runner_count,
            "idle_sessions": idle_session_count,
            "seconds": steady_seconds,
            "cancelled_poll_seconds": (
                _CANCELLED_ON_POLL_SECONDS if delivery_enabled else _CANCELLED_OFF_POLL_SECONDS
            )
            if cancelled_sessions
            else None,
            "startup": _counts(startup),
            "steady": _counts(steady),
            "startup_shapes": dict(Counter(_statement_shape(sql) for sql in startup)),
            "steady_shapes": dict(Counter(_statement_shape(sql) for sql in steady)),
            "rescan_shapes": dict(rescan_shapes),
        }
        if output := os.environ.get("QUERY_BUDGET_MEASUREMENTS"):
            with Path(output).open("a") as stream:
                stream.write(json.dumps(result) + "\n")
        # This grid catches aggregate query growth that a review of one change can miss.
        assert result["steady"]["writes"] <= _STEADY_WRITE_BUDGET, result
        assert bool(rescan_shapes) == delivery_enabled, result
        # With the gate off, the recovery pass's named statements do not run.
        assert bool(recovery_queries) == delivery_enabled, recovery_queries
        if delivery_enabled and not cancelled_sessions:
            # The dedicated pass and long-idle rows bound recovery reads.
            return
        if cancelled_sessions:
            # The same budget catches rapid stopped-session polling in either flag state.
            assert (
                _READS_PER_DRAIN_PASS
                <= result["steady"]["reads"]
                <= (
                    _READS_PER_DRAIN_PASS
                    * (math.ceil(steady_seconds / _CANCELLED_OFF_POLL_SECONDS) + 1)
                    * cancelled_sessions
                )
            ), result
            if delivery_enabled:
                # Connection recovery runs concurrently with startup when delivery is on.
                return
        else:
            assert result["steady"]["reads"] <= _STEADY_READ_BUDGET, result
        # The one-time saved-input pass adds its page and cancelled-session reads, flag on only.
        recovery_reads = (
            _RECOVERY_READS_PER_PAGE * runner_count
            + _RECOVERY_READS_PER_CANCELLED_SESSION * cancelled_sessions
            if delivery_enabled
            else 0
        )
        assert result["startup"]["reads"] <= (
            _STARTUP_READS_PER_RUNNER * runner_count
            + _STARTUP_READS_PER_BOUND_SESSION * len(conversations)
            + _STARTUP_FIXED_READS
            + recovery_reads
        ), result
        assert result["startup"]["writes"] <= _STARTUP_WRITES_PER_RUNNER * runner_count, result
    finally:
        await app.state.session_inputs.shutdown()
        relay_tasks = [handle.task for handle in sessions._runner_relay_tasks.values()]
        for task in relay_tasks:
            task.cancel()
        await asyncio.gather(*relay_tasks, return_exceptions=True)
        sessions._runner_relay_tasks.clear()
        for communicator in communicators:
            await communicator.send_input({"type": "websocket.disconnect", "code": 1000})
        await asyncio.gather(
            *(communicator.wait(timeout=budget(5)) for communicator in communicators)
        )
        grace = [
            task
            for task in asyncio.all_tasks()
            if task.get_name().startswith("runner-disconnect-grace-budget-runner-")
        ]
        for task in grace:
            task.cancel()
        await asyncio.gather(*grace, return_exceptions=True)
        for client in runner_clients:
            await client.aclose()
        await server_client.aclose()
        for conversation in conversations:
            sessions._session_status_cache.pop(conversation.id, None)
            for pending_id in pending_inputs.pending_ids(conversation.id):
                pending_inputs.resolve(conversation.id, pending_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("features", ["saved_message_delivery"], ids=["10x50-two-saved-10s-60s"])
async def test_saved_delivery_enabled_load_baseline(
    budget_app: FastAPI,
    db_uri: str,
    tmp_path: Path,
    mock_llm_server_url: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    record_property,
) -> None:
    # A real busy pair among 500 sessions exposes the scan cost hidden by short idle rows.
    from dataclasses import replace

    from omnigent.server import startup_inputs
    from tests.server.integration.test_saved_message_recovery_grid import _recovery_stack

    caplog.set_level(logging.INFO, logger="omnigent.server.routes.runner_tunnel")
    async with _recovery_stack(
        budget_app,
        db_uri,
        tmp_path,
        mock_llm_server_url,
        monkeypatch,
    ) as env:
        runners = [
            replace(
                env,
                runner_id=f"load-runner-{index}",
                runner=env.runner if index == 0 else env.make_runner(),
                communicator=None,
                pump=None,
            )
            for index in range(10)
        ]
        for runner in runners:
            for _ in range(50):
                runner.session()
        queued = [
            env.store.list_conversations_by_runner_id(runner.runner_id, limit=1)[0]
            for runner in runners[:2]
        ]
        for index, conv in enumerate(queued):
            await env.save(conv, f"baseline-saved-input-{index}")
        try:
            with (
                recorded_statements(engines=[env.store._engine, env.store._conv_engine]) as sql,
                _recovery_queries(env.store) as recovery_queries,
            ):
                started = asyncio.get_running_loop().time()
                for runner in runners:
                    await runner.connect()
                await asyncio.sleep(max(0.0, started + 10 - asyncio.get_running_loop().time()))
                # Let initial connection recovery finish on slower runners before the idle window.
                await poll_until_async(
                    lambda: (
                        sum(
                            getattr(row, "event_name", None) == "runner_recovery"
                            and row.attributes.get("outcome") == "completed"
                            for row in caplog.records
                        )
                        == len(runners)
                    ),
                    timeout_s=budget(30),
                    interval_s=0.05,
                )
                await poll_until_async(
                    lambda: not env.app.state.session_inputs._runner_workers,
                    timeout_s=budget(30),
                    interval_s=0.05,
                )
                first = sql.copy()
                steady_started = len(sql)
                recovery_started = len(recovery_queries)
                await asyncio.sleep(60)
                steady = sql[steady_started:]
                idle_recovery = recovery_queries[recovery_started:]
            requests = await env.requests()
            result = {
                "runners": 10,
                "sessions_per_runner": 50,
                "saved_messages": 2,
                "startup_seconds": 10,
                "idle_seconds": 60,
                "startup": _counts(first),
                "idle": _counts(steady),
                "llm_requests": len(requests),
                "receipt_timeout_seconds": startup_inputs._RECEIPT_TIMEOUT_S,
                "startup_recovery_reads": recovery_started,
                "idle_recovery_reads": len(idle_recovery),
            }
            print("SAVED_LOAD_BASELINE " + json.dumps(result), flush=True)
            record_property("saved_delivery_load", json.dumps(result))
            if output := os.environ.get("QUERY_BUDGET_MEASUREMENTS"):
                with Path(output).open("a") as stream:
                    stream.write(json.dumps(result) + "\n")
            assert len(requests) == 2, result
            assert result["startup_recovery_reads"] == _BASELINE_STARTUP_RECOVERY_READS, result
            # The recovery pass does not repeat while idle, however long the window lasts.
            assert result["idle_recovery_reads"] == 0, result
        finally:
            for runner in runners:
                await runner.disconnect()


@pytest.mark.asyncio
@pytest.mark.timeout(45)
@pytest.mark.parametrize("features", ["saved_message_delivery"], ids=["slow-5s-retry"])
async def test_runner_recovery_retries_transient_pending_read(
    budget_app: FastAPI,
    db_uri: str,
    tmp_path: Path,
    mock_llm_server_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A real driver fault must not strand saved work until the next runner connection.
    from tests.server.integration.test_saved_message_recovery_grid import _recovery_stack

    async with _recovery_stack(
        budget_app, db_uri, tmp_path, mock_llm_server_url, monkeypatch
    ) as env:
        conv = env.session()
        text = "Deliver this saved input after the database recovers."
        await env.save(conv, text)
        attempts: list[float] = []

        def fail_first_batch(_connection, _cursor, statement, parameters, *_args):
            query = (current_query_name() or "").rsplit(".", 1)[-1]
            if query == "sessions_with_pending_inputs" and statement.lstrip().upper().startswith(
                "SELECT"
            ):
                attempts.append(time.monotonic())
                if len(attempts) == 1:
                    raise sa.exc.OperationalError(
                        statement,
                        parameters,
                        RuntimeError("Injected transient pending-read failure"),
                    )

        sa.event.listen(env.store._conv_engine, "before_cursor_execute", fail_first_batch)
        try:
            await env.connect()
            await poll_until_async(
                lambda: bool(attempts) and not env.app.state.session_inputs._runner_workers,
                timeout_s=20,
            )
            assert len(attempts) == 2, attempts
            assert attempts[1] - attempts[0] >= 5

            async with asyncio.timeout(15):
                while not any(text in json.dumps(row) for row in await env.requests()):
                    await asyncio.sleep(0.05)
            assert not env.app.state.session_inputs._runner_workers
            print(
                f"RECOVERY_TRANSIENT_READ attempts={len(attempts)} "
                f"retry_seconds={attempts[1] - attempts[0]:.3f} delivered=True pass_ended=True",
                flush=True,
            )
        finally:
            sa.event.remove(env.store._conv_engine, "before_cursor_execute", fail_first_batch)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "features,session_count,expected_statements",
    [("", 200, 35), ("", 32, 6)],
    ids=["200-sessions-seven-pages", "32-sessions-full-page-then-empty"],
)
async def test_runner_recovery_pass_visits_every_session_with_five_reads_per_page(
    budget_app: FastAPI,
    caplog: pytest.LogCaptureFixture,
    session_count: int,
    expected_statements: int,
) -> None:
    # Observing a complete real pass catches both per-session reads and a repeating scan.
    from omnigent.server.feature_flags import FeatureFlags

    app = budget_app
    runner_id = "page-bound-runner"
    caplog.set_level(logging.INFO, logger="omnigent.server.routes.runner_tunnel")
    communicator = await _connect_route(app, f"/v1/runners/{runner_id}/tunnel")
    inputs = app.state.session_inputs
    try:
        await _send_hello(communicator, app.state.tunnel_registry, runner_id=runner_id)
        await poll_until_async(
            lambda: any(
                getattr(row, "event_name", None) == "runner_recovery"
                and row.attributes.get("outcome") == "completed"
                for row in caplog.records
            )
        )
        store = app.state.runner_router._conversation_store
        expected = {
            store.create_conversation(runner_id=runner_id, agent_id=generate_agent_id()).id
            for _ in range(session_count)
        }
        visited: set[str] = set()

        def record_visits(_connection, _cursor, _statement, parameters, *_args):
            if (current_query_name() or "").rsplit(".", 1)[-1] == "sessions_with_pending_inputs":
                values = parameters.values() if isinstance(parameters, dict) else parameters
                for value in values:
                    if isinstance(value, (bytes, bytearray, memoryview)):
                        value = bytes(value).hex()
                    if isinstance(value, str) and value in expected:
                        visited.add(value)

        app.state.feature_flags = FeatureFlags(frozenset({Feature.SAVED_MESSAGE_DELIVERY}))
        sa.event.listen(store._conv_engine, "before_cursor_execute", record_visits)
        try:
            with _recovery_queries(store) as queries:
                inputs.runner_changed(app, runner_id)
                worker = next(iter(inputs._runner_workers.values()))[1]
                await asyncio.wait_for(asyncio.shield(worker), timeout=10)
                assert visited == expected
                completed = len(queries)
                assert completed == expected_statements
                await asyncio.sleep(1)  # custom-lint: disable=sleep-then-assert -- No repeats.
                assert len(queries) == completed
            print(
                f"RECOVERY_PAGE_BOUND statements={completed} sessions={len(visited)}",
                flush=True,
            )
        finally:
            sa.event.remove(store._conv_engine, "before_cursor_execute", record_visits)
    finally:
        await inputs.shutdown()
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


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False], ids=["option-on", "option-off"])
async def test_runner_recovery_option_decides_whether_a_connecting_runner_is_scanned(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    enabled: bool,
) -> None:
    # With saved delivery on, the option alone decides whether a runner connection starts the
    # paged scan of its sessions; on, the call below starts the scan's worker before it returns.
    app = _budget_app(
        db_uri, tmp_path, monkeypatch, "saved_message_delivery", runner_inputs_recovery=enabled
    )
    runner_id = "recovery-option-runner"
    caplog.set_level(logging.INFO, logger="omnigent.server.app")
    caplog.set_level(logging.INFO, logger="omnigent.server.routes.runner_tunnel")
    inputs = app.state.session_inputs
    assert inputs.runner_recovery_enabled is enabled
    store = app.state.runner_router._conversation_store
    store.create_conversation(runner_id=runner_id, agent_id=generate_agent_id())
    communicator = await _connect_route(app, f"/v1/runners/{runner_id}/tunnel")
    try:
        await _send_hello(communicator, app.state.tunnel_registry, runner_id=runner_id)
        # The connection's own call ran right after this row was logged.
        await poll_until_async(
            lambda: any(
                getattr(row, "event_name", None) == "runner_connected" for row in caplog.records
            )
        )
        inputs.runner_changed(app, runner_id)
        assert bool(inputs._runner_workers) is enabled
        if not enabled:
            assert not any(
                getattr(row, "event_name", None) == "runner_recovery" for row in caplog.records
            )
    finally:
        await inputs.shutdown()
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


@pytest.mark.asyncio
@pytest.mark.timeout(600)
@pytest.mark.parametrize("features", ["saved_message_delivery"])
@pytest.mark.parametrize(
    "runner_count,sessions_per_runner",
    [
        pytest.param(10, 40, id="10x40-storm"),
        pytest.param(
            50,
            200,
            id="50x200-benchmark",
            marks=pytest.mark.skipif(
                not os.environ.get("OMNIGENT_RECOVERY_STORM_BENCHMARK"),
                reason="full-size storm is an opt-in benchmark",
            ),
        ),
    ],
)
async def test_runner_recovery_connection_storm(
    budget_app: FastAPI,
    db_uri: str,
    caplog: pytest.LogCaptureFixture,
    record_property,
    runner_count: int,
    sessions_per_runner: int,
) -> None:
    # A burst of real tunnel connections exposes aggregate load that one pass cannot show.
    # The default size keeps the same assertions cheap; the 50x200 benchmark is opt-in.
    app = budget_app
    store = app.state.runner_router._conversation_store
    setup_started = time.monotonic()
    runner_ids = []
    for index in range(runner_count):
        runner_id = f"storm-runner-{index}"
        for _ in range(sessions_per_runner):
            conv = store.create_conversation(runner_id=runner_id)
            store.set_session_live_status(conv.id, "idle")
        runner_ids.append(runner_id)
    setup_seconds = time.monotonic() - setup_started
    caplog.set_level(logging.INFO, logger="omnigent.server.routes.runner_tunnel")
    communicators = []
    clients = []
    server_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://server"
    )
    try:
        # Nothing is saved, so real runner apps need no harness processes.
        for runner_id in runner_ids:
            client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=create_runner_app(server_client=server_client)),
                base_url="http://runner",
            )
            clients.append(client)
            app.state.runner_router._clients[runner_id] = client
        all_sql: list[tuple[float, str]] = []

        def record(_connection, _cursor, statement, *_args):
            if statement.lstrip().upper().startswith(("SELECT", "UPDATE", "INSERT", "DELETE")):
                all_sql.append((time.monotonic(), statement))

        engines = list(dict.fromkeys([store._engine, store._conv_engine]))
        for engine in engines:
            sa.event.listen(engine, "before_cursor_execute", record)
        try:
            with _recovery_queries(store) as recovery_queries:
                started = time.monotonic()
                for index, runner_id in enumerate(runner_ids):
                    await asyncio.sleep(max(0, started + index / 15 - time.monotonic()))
                    communicator = await _connect_route(app, f"/v1/runners/{runner_id}/tunnel")
                    communicators.append(communicator)
                    await _send_hello(communicator, app.state.tunnel_registry, runner_id=runner_id)
                await poll_until_async(
                    lambda: (
                        sum(
                            getattr(row, "event_name", None) == "runner_recovery"
                            and row.attributes.get("outcome") == "completed"
                            for row in caplog.records
                        )
                        == len(runner_ids)
                    ),
                    timeout_s=120,
                )
                await poll_until_async(
                    lambda: not app.state.session_inputs._runner_workers, timeout_s=120
                )
                finished = time.monotonic()
                recovery_count = len(recovery_queries)
                await asyncio.sleep(2)  # custom-lint: disable=sleep-then-assert -- No repeats.
                assert len(recovery_queries) == recovery_count
            buckets = Counter(int(at - started) for at, _sql in all_sql if at <= finished)
            result = {
                "runners": len(runner_ids),
                "sessions_per_runner": sessions_per_runner,
                "target_connects_per_second": 15,
                "setup_seconds": round(setup_seconds, 3),
                "last_pass_seconds": round(finished - started, 3),
                "peak_statements_per_second": max(buckets.values(), default=0),
                "total_statements": sum(buckets.values()),
                "named_recovery_reads_including_connect_attachment": recovery_count,
                "all_passes_ended": True,
                "repeated_recovery_reads": 0,
            }
            print("RECOVERY_STORM " + json.dumps(result), flush=True)
            record_property("recovery_storm", json.dumps(result))
            if output := os.environ.get("QUERY_BUDGET_MEASUREMENTS"):
                with Path(output).open("a") as stream:
                    stream.write(json.dumps(result) + "\n")
        finally:
            for engine in engines:
                sa.event.remove(engine, "before_cursor_execute", record)
    finally:
        await app.state.session_inputs.shutdown()
        relays = [handle.task for handle in sessions._runner_relay_tasks.values()]
        for task in relays:
            task.cancel()
        await asyncio.gather(*relays, return_exceptions=True)
        sessions._runner_relay_tasks.clear()
        for communicator in communicators:
            await communicator.send_input({"type": "websocket.disconnect", "code": 1000})
        await asyncio.gather(*(comm.wait(timeout=5) for comm in communicators))
        grace = [
            task
            for task in asyncio.all_tasks()
            if task.get_name().startswith("runner-disconnect-grace-storm-runner-")
        ]
        for task in grace:
            task.cancel()
        await asyncio.gather(*grace, return_exceptions=True)
        for client in clients:
            await client.aclose()
        await server_client.aclose()


@pytest.mark.parametrize("history_count", [10000], ids=["indexed-pending-batch"])
def test_pending_batch_query_plan(db_uri: str, history_count: int, record_property) -> None:
    # A deep transcript can make a position-index plan expensive despite a tiny result.
    from omnigent.db.db_models import workspace_scope

    store = SqlAlchemyConversationStore(db_uri)
    convs = [store.create_conversation() for _ in range(32)]
    store.append(
        convs[0].id,
        [
            NewConversationItem(
                type="message",
                response_id="history",
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": "History"}],
                ),
            )
            for _ in range(history_count)
        ],
    )
    store.append(
        convs[0].id,
        [
            NewConversationItem(
                type="message",
                response_id=PENDING_INPUT_RESPONSE_ID,
                data=MessageData(role="user", content=[]),
                status="in_progress",
            )
        ],
    )
    with workspace_scope(1):
        other = store.create_conversation(conversation_id=convs[1].id)
        store.append(
            other.id,
            [
                NewConversationItem(
                    type="message",
                    response_id=PENDING_INPUT_RESPONSE_ID,
                    data=MessageData(role="user", content=[]),
                    status="incomplete",
                )
            ],
        )
    captured = []

    def record(_connection, _cursor, statement, parameters, *_args):
        if statement.lstrip().upper().startswith("SELECT DISTINCT"):
            captured.append((statement, parameters))

    sa.event.listen(store._conv_engine, "before_cursor_execute", record)
    try:
        assert store.sessions_with_pending_inputs([conv.id for conv in convs]) == [convs[0].id]
    finally:
        sa.event.remove(store._conv_engine, "before_cursor_execute", record)
    assert len(captured) == 1
    statement, parameters = captured[0]
    assert "ORDER BY" not in statement.upper()
    dialect = store._conv_engine.dialect.name
    if dialect not in {"sqlite", "postgresql"}:
        pytest.skip("The plan assertion covers SQLite and PostgreSQL.")
    with store._conv_engine.connect() as connection:
        connection.exec_driver_sql("ANALYZE conversation_items")
        prefix = "EXPLAIN QUERY PLAN " if dialect == "sqlite" else "EXPLAIN "
        plan = str(connection.exec_driver_sql(prefix + statement, parameters).all())
    print(f"PENDING_BATCH_PLAN dialect={dialect} {plan}", flush=True)
    record_property("pending_batch_plan", plan)
    assert "ix_conversation_items_response_id" in plan or "pending_status" in plan
    assert "ix_conversation_items_conversation_id_position" not in plan


@pytest.mark.asyncio
@pytest.mark.parametrize("features", [""])
async def test_runner_recovery_crosses_an_orphan_metadata_page(
    budget_app: FastAPI,
    db_uri: str,
    tmp_path: Path,
    mock_llm_server_url: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Temporary diagnostic for mock connection timeouts; remove with the fix.
    test_started = time.perf_counter()
    gc_starts: dict[int, float] = {}
    gc_pauses: list[tuple[int, float, float, int]] = []
    last_loop_tick = test_started
    longest_loop_gap = 0.0

    def record_gc(phase: str, info: dict[str, int]) -> None:
        generation = info["generation"]
        now = time.perf_counter()
        if phase == "start":
            gc_starts[generation] = now
        elif generation in gc_starts:
            started = gc_starts.pop(generation)
            gc_pauses.append(
                (generation, started - test_started, now - started, info["collected"])
            )

    async def record_loop_ticks() -> None:
        nonlocal last_loop_tick, longest_loop_gap
        while True:
            await asyncio.sleep(0.05)
            now = time.perf_counter()
            longest_loop_gap = max(longest_loop_gap, now - last_loop_tick)
            last_loop_tick = now

    # Durable orphan rows must not hide saved work beyond a completely missing page.
    from tests.server.integration.test_saved_message_recovery_grid import _recovery_stack

    gc.callbacks.append(record_gc)
    loop_monitor = asyncio.create_task(record_loop_ticks())
    try:
        caplog.set_level(logging.INFO, logger="omnigent.server.routes.runner_tunnel")
        async with _recovery_stack(
            budget_app, db_uri, tmp_path, mock_llm_server_url, monkeypatch
        ) as env:
            convs = sorted([env.session() for _ in range(40)], key=lambda conv: conv.id)
            text = "Recover the saved input beyond the orphaned page."
            await env.save(convs[-1], text)
            orphan_ids = [conv.id for conv in convs[:32]]
            with env.store._conv_engine.begin() as connection:
                connection.execute(
                    sa.delete(SqlConversation).where(
                        SqlConversation.workspace_id == current_workspace_id(),
                        SqlConversation.id.in_(orphan_ids),
                    )
                )
            assert len(env.store.list_runner_session_statuses(env.runner_id, limit=32)) == 32
            assert env.store.get_conversations(orphan_ids) == {}
            await env.connect()
            await poll_until_async(
                lambda: any(
                    getattr(row, "event_name", None) == "runner_recovery"
                    and row.attributes.get("outcome") == "completed"
                    for row in caplog.records
                ),
                timeout_s=10,
            )
            env.app.state.feature_flags = FeatureFlags(frozenset({Feature.SAVED_MESSAGE_DELIVERY}))
            inputs = env.app.state.session_inputs
            inputs.runner_changed(env.app, env.runner_id)
            worker = next(iter(inputs._runner_workers.values()))[1]
            await asyncio.wait_for(asyncio.shield(worker), timeout=15)
            async with asyncio.timeout(15):
                try:
                    while not any(text in json.dumps(row) for row in await env.requests()):
                        await asyncio.sleep(0.05)
                except httpx.ConnectTimeout as error:
                    now = time.perf_counter()
                    elapsed = now - test_started
                    gen2_recent = sum(
                        max(0.0, min(start + duration, elapsed) - max(start, elapsed - 10))
                        for generation, start, duration, _collected in gc_pauses
                        if generation == 2
                    )
                    long_pauses = "; ".join(
                        f"gen={generation} start=+{start:.3f}s "
                        f"duration={duration:.3f}s collected={collected}"
                        for generation, start, duration, collected in gc_pauses
                        if duration > 0.05
                    )
                    loop_gap = max(longest_loop_gap, now - last_loop_tick)
                    raise httpx.ConnectTimeout(
                        "Mock request connection timed out: "
                        f"gen2_pause_last_10s={gen2_recent:.3f}s; "
                        f"GC pauses over 50ms=[{long_pauses}]; longest_loop_gap={loop_gap:.3f}s",
                        request=error.request,
                    ) from error
                await poll_until_async(
                    lambda: not env.store.list_pending_inputs(convs[-1].id), timeout_s=10
                )
            assert sum(text in json.dumps(row) for row in await env.requests()) == 1
            short_reads = [
                record.getMessage()
                for record in caplog.records
                if "hydrated" in record.getMessage()
            ]
            assert short_reads == [
                f"Saved-input recovery hydrated 0 of 32 sessions on runner {env.runner_id}"
            ], short_reads
            print("RECOVERY_ORPHAN_PAGE orphaned=32 delivered=True pass_ended=True", flush=True)
    finally:
        gc.callbacks.remove(record_gc)
        loop_monitor.cancel()
        await asyncio.gather(loop_monitor, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.timeout(60)
@pytest.mark.parametrize("features", [""])
async def test_runner_recovery_retries_a_failed_catch_up_read(
    budget_app: FastAPI,
    db_uri: str,
    tmp_path: Path,
    mock_llm_server_url: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A swallowed ledger fault otherwise loses the only recovery attempt until reconnect.
    from tests.server.integration.test_saved_message_recovery_grid import _recovery_stack

    caplog.set_level(logging.INFO, logger="omnigent.server.routes.runner_tunnel")
    async with _recovery_stack(
        budget_app, db_uri, tmp_path, mock_llm_server_url, monkeypatch
    ) as env:
        conv = env.session()
        record_expired_automatic(env.store, conv.id, trigger=conv.id, since=int(time.time()) - 60)
        assert env.store.list_pending_inputs(conv.id) == []
        hydrated = env.store.get_conversations([conv.id], label_keys=(EXPIRED_AUTOMATIC_LABEL,))
        assert parse_automatic_expiry(hydrated[conv.id].labels[EXPIRED_AUTOMATIC_LABEL]).count == 1
        await env.connect()
        await poll_until_async(
            lambda: any(
                getattr(row, "event_name", None) == "runner_recovery"
                and row.attributes.get("outcome") == "completed"
                for row in caplog.records
            ),
            timeout_s=10,
        )
        attempts: list[float] = []

        def fail_first_catch_up(_connection, _cursor, statement, parameters, *_args):
            if (current_query_name() or "").rsplit(".", 1)[
                -1
            ] == "get_automatic_expiry" and statement.lstrip().upper().startswith("SELECT"):
                attempts.append(time.monotonic())
                if len(attempts) == 1:
                    raise sa.exc.OperationalError(
                        statement, parameters, RuntimeError("Injected catch-up read failure")
                    )

        sa.event.listen(env.store._conv_engine, "before_cursor_execute", fail_first_catch_up)
        try:
            env.app.state.feature_flags = FeatureFlags(frozenset({Feature.SAVED_MESSAGE_DELIVERY}))
            inputs = env.app.state.session_inputs
            inputs.runner_changed(env.app, env.runner_id)
            worker = next(iter(inputs._runner_workers.values()))[1]
            await asyncio.wait_for(asyncio.shield(worker), timeout=20)
            assert len(attempts) >= 2, attempts
            assert attempts[1] - attempts[0] >= 5
            async with asyncio.timeout(15):
                while not any("Catch-up:" in json.dumps(row) for row in await env.requests()):
                    await asyncio.sleep(0.05)
                await poll_until_async(
                    lambda: not env.store.list_pending_inputs(conv.id), timeout_s=10
                )
            history = env.store.list_items(conv.id).data
            assert any("Catch-up:" in str(item.data) for item in history)
            assert parse_automatic_expiry(env.store.get_automatic_expiry(conv.id)).count == 0
            print(
                f"RECOVERY_CATCH_UP_RETRY seconds={attempts[1] - attempts[0]:.3f} "
                "saved=True delivered=True pass_ended=True",
                flush=True,
            )
        finally:
            sa.event.remove(env.store._conv_engine, "before_cursor_execute", fail_first_catch_up)


@pytest.mark.asyncio
@pytest.mark.timeout(60)
@pytest.mark.parametrize("features", [""])
async def test_runner_recovery_delivers_a_catch_up_note_saved_before_its_read_failed(
    budget_app: FastAPI,
    db_uri: str,
    tmp_path: Path,
    mock_llm_server_url: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A read that fails after the note commits must not strand it until the next connect.
    from tests.server.integration.test_saved_message_recovery_grid import _recovery_stack

    caplog.set_level(logging.INFO, logger="omnigent.server.routes.runner_tunnel")
    async with _recovery_stack(
        budget_app, db_uri, tmp_path, mock_llm_server_url, monkeypatch
    ) as env:
        conv = env.session()
        record_expired_automatic(env.store, conv.id, trigger=conv.id, since=int(time.time()) - 60)
        await env.connect()
        await poll_until_async(
            lambda: any(
                getattr(row, "event_name", None) == "runner_recovery"
                and row.attributes.get("outcome") == "completed"
                for row in caplog.records
            ),
            timeout_s=10,
        )
        env.app.state.feature_flags = FeatureFlags(frozenset({Feature.SAVED_MESSAGE_DELIVERY}))
        inputs = env.app.state.session_inputs
        store = inputs.conversations
        appended: list[bool] = []
        failures: list[str] = []
        real_append = store.append
        real_get_conversation = store.get_conversation

        def append_and_mark(*args, **kwargs):
            saved = real_append(*args, **kwargs)
            appended.append(True)
            return saved

        def fail_first_read_after_append(*args, **kwargs):
            # enqueue's post-save read is the first read after the catch-up note commits.
            if appended and not failures:
                failures.append("injected")
                raise RuntimeError("Injected read failure after the catch-up note committed")
            return real_get_conversation(*args, **kwargs)

        monkeypatch.setattr(store, "append", append_and_mark)
        monkeypatch.setattr(store, "get_conversation", fail_first_read_after_append)
        inputs.runner_changed(env.app, env.runner_id)
        worker = next(iter(inputs._runner_workers.values()))[1]
        await asyncio.wait_for(asyncio.shield(worker), timeout=20)
        assert failures == ["injected"], failures
        async with asyncio.timeout(15):
            while not any("Catch-up:" in json.dumps(row) for row in await env.requests()):
                await asyncio.sleep(0.05)
        await poll_until_async(lambda: not store.list_pending_inputs(conv.id), timeout_s=10)
        assert sum("Catch-up:" in json.dumps(row) for row in await env.requests()) == 1


@pytest.mark.asyncio
@pytest.mark.timeout(60)
@pytest.mark.parametrize("features", ["saved_message_delivery"])
async def test_runner_recovery_keeps_going_past_an_unreadable_session(
    budget_app: FastAPI,
    db_uri: str,
    tmp_path: Path,
    mock_llm_server_url: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A saved row that cannot be decoded must not hold back a healthy session on the same runner.
    from tests.server.integration.test_saved_message_recovery_grid import _recovery_stack

    caplog.set_level(logging.ERROR, logger="omnigent.server.startup_inputs")
    async with _recovery_stack(
        budget_app, db_uri, tmp_path, mock_llm_server_url, monkeypatch
    ) as env:
        # Sorted first, the unreadable session would abort a page-wide pass before the healthy one.
        unreadable, healthy = sorted([env.session(), env.session()], key=lambda conv: conv.id)
        await env.save(unreadable, "Saved row the server cannot decode.")
        text = "Deliver the healthy session's saved input."
        await env.save(healthy, text)
        with env.store._conv_engine.begin() as connection:
            connection.execute(
                sa.update(SqlConversationItem)
                .where(
                    SqlConversationItem.workspace_id == current_workspace_id(),
                    SqlConversationItem.conversation_id == unreadable.id,
                    SqlConversationItem.response_id == PENDING_INPUT_RESPONSE_ID,
                )
                .values(data="{not json")
            )
        await env.connect()
        async with asyncio.timeout(20):
            while not any(text in json.dumps(row) for row in await env.requests()):
                await asyncio.sleep(0.05)
        await poll_until_async(
            lambda: not env.app.state.session_inputs._runner_workers, timeout_s=15
        )
        failed = [
            record.getMessage()
            for record in caplog.records
            if "Unable to recover saved inputs" in record.getMessage()
        ]
        # The unreadable session fails once in the page and once in the deferred retry.
        message = (
            f"Unable to recover saved inputs for session {unreadable.id} on runner {env.runner_id}"
        )
        assert failed == [message, message]


@pytest.mark.asyncio
@pytest.mark.timeout(60)
@pytest.mark.parametrize("features", ["saved_message_delivery"])
async def test_runner_recovery_gives_up_after_three_failed_reads(
    budget_app: FastAPI,
    db_uri: str,
    tmp_path: Path,
    mock_llm_server_url: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Three failed reads wait five then ten seconds, log the give-up, and end the pass.
    from tests.server.integration.test_saved_message_recovery_grid import _recovery_stack

    caplog.set_level(logging.WARNING, logger="omnigent.server.startup_inputs")
    async with _recovery_stack(
        budget_app, db_uri, tmp_path, mock_llm_server_url, monkeypatch
    ) as env:
        conv = env.session()
        await env.save(conv, "Stranded while every read fails.")
        with _failing_pending_batch_reads(env.store, fail_attempt=lambda _: True) as attempts:
            await env.connect()
            await poll_until_async(
                lambda: len(attempts) >= 3 and not env.app.state.session_inputs._runner_workers,
                timeout_s=30,
            )
        assert len(attempts) == 3, attempts
        assert 5 <= attempts[1] - attempts[0] < 7, attempts
        assert 10 <= attempts[2] - attempts[1] < 12, attempts
        assert await env.requests() == []
        gave_up = [
            record.getMessage()
            for record in caplog.records
            if record.getMessage().startswith("Giving up saved-input recovery")
        ]
        assert gave_up == [
            f"Giving up saved-input recovery for runner {env.runner_id} after cursor None"
        ]


@pytest.mark.asyncio
@pytest.mark.timeout(60)
@pytest.mark.parametrize("features", ["saved_message_delivery"])
@pytest.mark.parametrize("stop", ["flag_off", "disconnect"])
@pytest.mark.parametrize("fault", ["page_read", "session_error"])
async def test_runner_recovery_ends_a_retry_wait_when_its_runner_or_flag_goes(
    budget_app: FastAPI,
    db_uri: str,
    tmp_path: Path,
    mock_llm_server_url: str,
    monkeypatch: pytest.MonkeyPatch,
    stop: str,
    fault: str,
) -> None:
    # A stop during the five-second wait ends the pass without another read.
    from tests.server.integration.test_saved_message_recovery_grid import _recovery_stack

    async with _recovery_stack(
        budget_app, db_uri, tmp_path, mock_llm_server_url, monkeypatch
    ) as env:
        conv = env.session()
        await env.save(conv, "Held while the first read fails.")
        if fault == "session_error":
            # One session raises after the page's reads, leaving only the deferred retry.
            original_deliver = ManagedStartupInputs._deliver_recovered_session
            raised: list[str] = []

            async def raise_once(self, app, conversation, pending) -> None:
                if not raised:
                    raised.append(conversation.id)
                    raise RuntimeError("Injected session recovery failure")
                await original_deliver(self, app, conversation, pending)

            monkeypatch.setattr(ManagedStartupInputs, "_deliver_recovered_session", raise_once)
            with _recovery_queries(
                env.store, frozenset({"sessions_with_pending_inputs", "get_conversations"})
            ) as queries:
                await env.connect()
                await poll_until_async(lambda: bool(raised), timeout_s=10)
                reads_before_wait = len(queries)
                if stop == "flag_off":
                    env.app.state.feature_flags = FeatureFlags(frozenset())
                else:
                    await env.disconnect()
                await poll_until_async(
                    lambda: not env.app.state.session_inputs._runner_workers, timeout_s=15
                )
            assert len(queries) == reads_before_wait, queries[reads_before_wait:]
            assert await env.requests() == []
            return
        with _failing_pending_batch_reads(
            env.store, fail_attempt=lambda attempt: attempt == 1
        ) as (attempts):
            await env.connect()
            await poll_until_async(lambda: bool(attempts), timeout_s=10)
            if stop == "flag_off":
                env.app.state.feature_flags = FeatureFlags(frozenset())
            else:
                await env.disconnect()
            await poll_until_async(
                lambda: not env.app.state.session_inputs._runner_workers, timeout_s=15
            )
        assert len(attempts) == 1, attempts
        assert await env.requests() == []


@pytest.mark.asyncio
@pytest.mark.timeout(60)
@pytest.mark.parametrize("features", ["saved_message_delivery"])
async def test_runner_recovery_resumes_a_failed_later_page_from_its_cursor(
    budget_app: FastAPI,
    db_uri: str,
    tmp_path: Path,
    mock_llm_server_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A failed second page retries that page alone; the first page is not read again.
    from tests.server.integration.test_saved_message_recovery_grid import _recovery_stack

    async with _recovery_stack(
        budget_app, db_uri, tmp_path, mock_llm_server_url, monkeypatch
    ) as env:
        convs = sorted([env.session() for _ in range(40)], key=lambda conv: conv.id)
        text = "Saved on the second page of sessions."
        await env.save(convs[-1], text)
        with _failing_pending_batch_reads(env.store, fail_attempt=lambda n: n == 2) as attempts:
            await env.connect()
            async with asyncio.timeout(30):
                while not any(text in json.dumps(row) for row in await env.requests()):
                    await asyncio.sleep(0.05)
            await poll_until_async(
                lambda: not env.app.state.session_inputs._runner_workers, timeout_s=10
            )
        # Page one, the failed second page, then the same second page again.
        assert len(attempts) == 3, attempts
        assert attempts[2] - attempts[1] >= 5, attempts
        assert sum(text in json.dumps(row) for row in await env.requests()) == 1
