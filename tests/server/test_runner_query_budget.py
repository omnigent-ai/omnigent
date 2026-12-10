"""With delivery off, idle runners stay quiet and cancelled-input drains stay slow."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
from collections import Counter
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from omnigent.db.utils import generate_agent_id
from omnigent.entities.conversation import Conversation, MessageData, NewConversationItem
from omnigent.runner import create_runner_app
from omnigent.runtime import get_artifact_store, pending_inputs
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server import session_live_state
from omnigent.server.app import create_app
from omnigent.server.bundles import bundle_location
from omnigent.server.feature_flags import Feature
from omnigent.server.routes import sessions
from omnigent.server.startup_inputs import STARTUP_LABEL
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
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

# The scan backs off to 30 seconds (startup_inputs.py:879); catch its initial repeats.
_STEADY_SECONDS = 2.0
# startup_inputs.py:988–990 waits five seconds while off, or 0.25 seconds while on.
_CANCELLED_OFF_POLL_SECONDS = 5.0
_CANCELLED_ON_POLL_SECONDS = 0.25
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
_STEADY_READ_BUDGET = 0
_STEADY_WRITE_BUDGET = 0


@pytest.fixture
def budget_app(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    features: str,
) -> FastAPI:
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
    )


def _counts(statements: list[str]) -> dict[str, int]:
    # SQLite connection configuration and transaction boundaries are not data reads.
    controls = sum(
        statement.lstrip().upper().startswith(("PRAGMA ", "BEGIN")) for statement in statements
    )
    writes = sum(is_write_statement(statement) for statement in statements)
    return {"reads": len(statements) - writes - controls, "writes": writes, "controls": controls}


def _statement_shape(statement: str) -> str:
    statement = re.sub(r"'(?:''|[^'])*'|\b\d+(?:\.\d+)?\b", "?", statement)
    statement = re.sub(r"\?(?:\s*,\s*\?)+", "?", statement)
    return " ".join(statement.split())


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
    "runner_count,idle_session_count,features,cancelled_drain,expect_polling",
    [
        pytest.param(n, m, flags, cancelled, False, id=f"{n}-{m}-{name}")
        for n, m in [(1, 0), (1, 50), (10, 0), (10, 50)]
        for flags, cancelled, name in [
            ("", False, "default"),
            ("-saved_message_delivery,-host_saved_input_scan", False, "strict"),
            ("", True, "cancelled-default"),
        ]
    ]
    + [
        pytest.param(10, 50, "saved_message_delivery", False, True, id="10-50-saved-delivery-on"),
        pytest.param(1, 0, "saved_message_delivery", True, True, id="1-0-cancelled-delivery-on"),
    ],
)
async def test_idle_runner_query_budget(
    budget_app: FastAPI,
    db_uri: str,
    runner_count: int,
    idle_session_count: int,
    features: str,
    cancelled_drain: bool,
    expect_polling: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    app = budget_app
    assert not app.state.feature_flags.enabled(Feature.FACTORY)
    assert app.state.feature_flags.enabled(Feature.SAVED_MESSAGE_DELIVERY) == expect_polling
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

    cancelled_conversation = None
    if cancelled_drain:
        cancelled_conversation = _create_cancelled_input(
            app, agent_id=agent.id, runner_id=runner_ids[0]
        )
        conversations.append(cancelled_conversation)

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
        with recorded_statements(db_uri) as observed:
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
            startup = observed.copy()
            # Starting and settling the drain is test setup, outside the reconnect budget.
            if cancelled_conversation is not None:
                inputs = app.state.session_inputs
                started = await inputs.deliver_pending(app, cancelled_conversation.id)
                assert started is True
                if started:
                    # A receipt watch is armed after the cancelled drain's first database pass.
                    # startup_inputs.py:1328–1330 expires it after 600 seconds; do not wait for it.
                    await poll_until_async(
                        lambda: any(
                            key[1] == cancelled_conversation.id for key in inputs._receipt_watches
                        ),
                        timeout_s=budget(5),
                        interval_s=0.01,
                    )
            steady_seconds = (
                _CANCELLED_OFF_POLL_SECONDS + 1
                if cancelled_drain and not expect_polling
                else _STEADY_SECONDS
            )
            steady_start = len(observed)
            await asyncio.sleep(steady_seconds)
            steady = observed[steady_start:]
        # list_conversations_by_runner_id rescans use ORDER BY id LIMIT; reconnect is unbounded.
        rescan_shapes = Counter(
            shape
            for sql in observed
            if "FROM omnigent_conversation_metadata WHERE " in (shape := _statement_shape(sql))
            and "omnigent_conversation_metadata.runner_id = ?" in shape
            and "ORDER BY omnigent_conversation_metadata.id LIMIT " in shape
        )
        result = {
            "features": features,
            "cancelled_drain": cancelled_drain,
            "runners": runner_count,
            "idle_sessions": idle_session_count,
            "seconds": steady_seconds,
            "cancelled_poll_seconds": (
                _CANCELLED_ON_POLL_SECONDS if expect_polling else _CANCELLED_OFF_POLL_SECONDS
            )
            if cancelled_drain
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
        assert bool(rescan_shapes) == expect_polling, result
        if expect_polling:
            # Aggregate positive controls observe enabled background reads, not the drain cadence.
            return
        if cancelled_drain:
            # Plain defaults prove other steady reads are zero, so these belong to the drain.
            assert (
                _READS_PER_DRAIN_PASS
                <= result["steady"]["reads"]
                <= (
                    _READS_PER_DRAIN_PASS
                    * (math.ceil(steady_seconds / _CANCELLED_OFF_POLL_SECONDS) + 1)
                )
            ), result
        else:
            assert result["steady"]["reads"] <= _STEADY_READ_BUDGET, result
        assert result["startup"]["reads"] <= (
            _STARTUP_READS_PER_RUNNER * runner_count
            + _STARTUP_READS_PER_BOUND_SESSION * len(conversations)
            + _STARTUP_FIXED_READS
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
    record_property,
) -> None:
    # A real busy pair among 500 sessions exposes the scan cost hidden by short idle rows.
    from dataclasses import replace

    from omnigent.server import startup_inputs
    from tests.server.integration.test_saved_message_recovery_grid import _recovery_stack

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
            with recorded_statements(engines=[env.store._engine, env.store._conv_engine]) as sql:
                started = asyncio.get_running_loop().time()
                for runner in runners:
                    await runner.connect()
                await asyncio.sleep(max(0.0, started + 10 - asyncio.get_running_loop().time()))
                first = sql.copy()
                steady_started = len(sql)
                await asyncio.sleep(60)
                steady = sql[steady_started:]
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
            }
            print("SAVED_LOAD_BASELINE " + json.dumps(result), flush=True)
            record_property("saved_delivery_load", json.dumps(result))
            if output := os.environ.get("QUERY_BUDGET_MEASUREMENTS"):
                with Path(output).open("a") as stream:
                    stream.write(json.dumps(result) + "\n")
            assert len(requests) == 2, result
            assert result["startup"]["reads"] > 0, result
            assert result["idle"]["reads"] > 0, result
        finally:
            for runner in runners:
                await runner.disconnect()
