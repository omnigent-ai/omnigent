"""Pin the SQL statements one idle pass of each hot database loop issues.

These loops run continuously for every connected host, runner and open sidebar,
so a change that adds a query per pass multiplies across a deployment. The
counts below are today's values, not targets: optimisations are expected to
lower them, and each such change updates its number here.
"""

from __future__ import annotations

import asyncio
import json
import threading
from collections import Counter
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import omnigent.server.routes.sessions as sessions_routes
from omnigent.entities.conversation import MessageData, NewConversationItem
from omnigent.server import startup_inputs
from omnigent.server.auth import LEVEL_OWNER, UnifiedAuthProvider
from omnigent.server.feature_flags import FeatureFlags
from omnigent.server.host_registry import HostRegistry
from omnigent.server.routes.sessions import create_sessions_router, routes_core
from omnigent.server.startup_inputs import ManagedStartupInputs
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests._helpers.statements import recorded_queries
from tests.server.test_host_registry import FakeWebSocket, _make_hello

# Current statement counts, on SQLite, for one pass over _SESSIONS idle sessions.
# Expected to go DOWN: a change that lowers one updates its number here.
QUERY_COUNTS = {
    "host_startup_scan": 25,
    "runner_recovery_page": 12,
    "session_updates_tick": 8,
    "conversation_append": 6,
}
_SESSIONS = 3
# A rescan interval the tick test recognises, so it can release ticks one at a time.
_TICK_INTERVAL_S = 3600.0


@pytest.fixture
def sqlite_only(db_uri: str) -> None:
    # Other dialects take different branches (e.g. full-text indexing), so counts differ.
    if not db_uri.startswith("sqlite"):
        pytest.skip("query counts are pinned on SQLite")


def _assert_count(scenario: str, queries: list[str]) -> None:
    by_name = "\n".join(f"{count} x {name}" for name, count in sorted(Counter(queries).items()))
    assert len(queries) == QUERY_COUNTS[scenario], f"{scenario} ran:\n{by_name}"


def _idle_sessions(store: SqlAlchemyConversationStore, **binding: str) -> list[str]:
    agent_id = uuid4().hex
    return [
        store.create_conversation(agent_id=agent_id, workspace="/repo", **binding).id
        for _ in range(_SESSIONS)
    ]


def _loop_app(**state: Any) -> Any:
    flags = FeatureFlags(
        enabled_features=frozenset({"host_saved_input_scan", "saved_message_delivery"})
    )
    return SimpleNamespace(state=SimpleNamespace(feature_flags=flags, **state))


def _stop_at_first_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """End a worker loop when it first waits, which is after its first page of sessions."""

    async def stop(awaitable: Any = None, *_: Any, **__: Any) -> None:
        if asyncio.iscoroutine(awaitable):
            awaitable.close()
        raise asyncio.CancelledError

    patched = SimpleNamespace(**{**vars(asyncio), "sleep": stop, "wait_for": stop})
    monkeypatch.setattr(startup_inputs, "asyncio", patched)


async def _one_worker_pass(inputs: ManagedStartupInputs, start: Any) -> None:
    """Start one recovery worker and wait until it stops at its first wait."""
    start()
    [worker] = [
        entry[1] for entry in (*inputs._workers.values(), *inputs._runner_workers.values())
    ]
    await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.asyncio
async def test_idle_host_startup_scan(
    db_uri: str, sqlite_only: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    host_id = uuid4().hex
    _idle_sessions(store, host_id=host_id)
    hosts = HostRegistry()
    hosts.register(
        host_id, FakeWebSocket(), _make_hello(), owner=None, registered_with_managed_token=True
    )
    inputs = ManagedStartupInputs(store, hosts)
    app = _loop_app()
    _stop_at_first_wait(monkeypatch)
    try:
        with recorded_queries(engines=[store._engine, store._conv_engine]) as queries:
            await _one_worker_pass(inputs, lambda: inputs.host_changed(app, host_id))
    finally:
        await inputs.shutdown()
    _assert_count("host_startup_scan", queries)


@pytest.mark.asyncio
async def test_idle_runner_recovery_page(
    db_uri: str, sqlite_only: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    runner_id = uuid4().hex
    _idle_sessions(store, runner_id=runner_id)
    inputs = ManagedStartupInputs(store, HostRegistry())
    app = _loop_app(tunnel_registry={runner_id: object()})
    _stop_at_first_wait(monkeypatch)
    try:
        with recorded_queries(engines=[store._engine, store._conv_engine]) as queries:
            await _one_worker_pass(inputs, lambda: inputs.runner_changed(app, runner_id))
    finally:
        await inputs.shutdown()
    _assert_count("runner_recovery_page", queries)


def test_idle_session_updates_tick(
    db_uri: str, sqlite_only: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = "owner@example.com"
    conversations = SqlAlchemyConversationStore(db_uri)
    agents = SqlAlchemyAgentStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    agent_id = uuid4().hex
    agents.create(agent_id=agent_id, name="tick-agent", bundle_location=f"{agent_id}/bundle")
    permissions.ensure_user(owner)
    session_ids = []
    for _ in range(_SESSIONS):
        session_id = conversations.create_conversation(agent_id=agent_id).id
        permissions.grant(owner, session_id, LEVEL_OWNER)
        session_ids.append(session_id)
    app = FastAPI()
    app.include_router(
        create_sessions_router(
            conversation_store=conversations,
            agent_store=agents,
            auth_provider=UnifiedAuthProvider(source="header"),
            permission_store=permissions,
        ),
        prefix="/v1",
    )
    # Each tick waits for the test to release it, and ends by sending a heartbeat.
    released_ticks = threading.Semaphore(0)
    real_sleep = asyncio.sleep

    async def sleep_until_released(delay: float, *args: Any, **kwargs: Any) -> Any:
        if delay != _TICK_INTERVAL_S:
            return await real_sleep(delay, *args, **kwargs)
        while not released_ticks.acquire(blocking=False):
            await real_sleep(0.01)
        return None

    monkeypatch.setattr(sessions_routes, "_SESSION_UPDATES_RESCAN_INTERVAL_S", _TICK_INTERVAL_S)
    monkeypatch.setattr(sessions_routes, "_SESSION_UPDATES_HEARTBEAT_INTERVAL_S", 0)
    monkeypatch.setattr(
        routes_core, "asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": sleep_until_released})
    )
    with TestClient(app).websocket_connect(
        "/v1/sessions/updates", headers={"X-Forwarded-Email": owner}
    ) as socket:
        socket.send_text(json.dumps({"type": "watch", "session_ids": session_ids}))
        assert socket.receive_json()["type"] == "snapshot"
        with recorded_queries(db_uri) as queries:
            released_ticks.release()
            assert socket.receive_json()["type"] == "heartbeat"
    _assert_count("session_updates_tick", queries)


def test_plain_conversation_append(db_uri: str, sqlite_only: None) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    session_id = store.create_conversation(agent_id=uuid4().hex, workspace="/repo").id
    message = NewConversationItem(
        type="message",
        response_id=uuid4().hex,
        data=MessageData(role="user", content=[{"type": "input_text", "text": "hello"}]),
    )
    with recorded_queries(engines=[store._engine, store._conv_engine]) as queries:
        store.append(session_id, [message])
    _assert_count("conversation_append", queries)
