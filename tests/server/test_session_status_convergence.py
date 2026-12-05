"""Live status converges across replicas after an orphan settle of a live turn.

Only the replica holding a runner's tunnel relays its sessions' statuses; any
other replica reads the persisted row. When the runner's liveness stamp lapses
while the tunnel is healthy, a non-holder's session list settles the running
row to idle. These tests model the holder by swapping the backing maps of the
module-level status cache and persist dedupe, and use the app client as the
non-holder, whose tunnel registry is empty.
"""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
import time
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from asgiref.testing import ApplicationCommunicator
from fastapi import FastAPI

from omnigent.db.utils import generate_agent_id
from omnigent.runner.transports.ws_tunnel.frames import HelloFrame, encode_frame
from omnigent.server import managed_host_keepalive, session_live_state, shutdown_state
from omnigent.server.routes import runner_tunnel
from omnigent.server.routes._sessions import common, helpers
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store import RUNNER_LIVENESS_TTL_S
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests._helpers.polling import poll_until_async
from tests.budgets import budget
from tests.server.helpers import wait_for_tunnel_registration


class _Replica:
    """One replica's process-local live state."""

    def __init__(self) -> None:
        self.status_cache: dict[Any, Any] = {}
        self.settled: dict[Any, Any] = {}
        self.last_status: dict[Any, Any] = {}
        self.last_status_at: dict[Any, Any] = {}


@contextlib.contextmanager
def _as_replica(replica: _Replica) -> Iterator[None]:
    caches = (
        (common._session_status_cache, replica.status_cache),
        (common._settled_status_sessions, replica.settled),
        (session_live_state._last_status, replica.last_status),
        (session_live_state._last_status_at, replica.last_status_at),
    )
    saved = [cache._backing for cache, _ in caches]
    for cache, backing in caches:
        cache._backing = backing
    try:
        yield
    finally:
        for (cache, _), backing in zip(caches, saved, strict=True):
            cache._backing = backing


def _seed(db_uri: str, runner_id: str) -> str:
    agents = SqlAlchemyAgentStore(db_uri)
    conversations = SqlAlchemyConversationStore(db_uri)
    agent_id = generate_agent_id()
    agents.create(agent_id, name=f"a-{agent_id}", bundle_location="test:///bundle")
    conv = conversations.create_conversation(agent_id=agent_id, title="t")
    assert conversations.set_runner_id(conv.id, runner_id)
    return conv.id


def _row(db_uri: str, session_id: str) -> Any:
    conv = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
    assert conv is not None
    return conv


def _stamp(db_uri: str, runner_id: str, *, stale: bool) -> None:
    age = RUNNER_LIVENESS_TTL_S + 5 if stale else 0
    SqlAlchemyConversationStore(db_uri).touch_runner_liveness([runner_id], int(time.time()) - age)


async def _list_status(client: httpx.AsyncClient, session_id: str) -> str:
    resp = await client.get("/v1/sessions")
    assert resp.status_code == 200, resp.text
    return next(s["status"] for s in resp.json()["data"] if s["id"] == session_id)


async def _settle_live_turn(
    client: httpx.AsyncClient, db_uri: str, runner_id: str
) -> tuple[str, _Replica, _Replica]:
    """Run a turn on the holder, lapse its stamp, and let the non-holder settle it."""
    session_id = _seed(db_uri, runner_id)
    holder, other = _Replica(), _Replica()
    with _as_replica(holder):
        helpers._publish_status(session_id, "running")
        _drain()
    _stamp(db_uri, runner_id, stale=True)
    with _as_replica(other):
        # The settling request reports what it wrote.
        assert await _list_status(client, session_id) == "idle"
    assert _row(db_uri, session_id).live_status == "idle"
    return session_id, holder, other


def _stale_before() -> int:
    """The cutoff the ping loop passes: a settle needs a stamp at least this old."""
    return int(time.time()) - (RUNNER_LIVENESS_TTL_S - int(runner_tunnel.PING_INTERVAL_S))


def _drain() -> None:
    """Wait for queued live-state writes; the worker runs them in order."""
    session_live_state.submit("test_drain", lambda: None).result(timeout=20)


def _reassert(runner_id: str, session_id: str) -> None:
    """Run one holder ping tick: stamp the runner and re-assert its statuses."""
    future = session_live_state.refresh_runner_liveness(
        runner_id, [session_id], since=0.0, stale_before=_stale_before()
    )
    assert future is not None
    future.result(timeout=20)


async def test_settling_replica_follows_the_holders_later_status(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    """The settling replica serves the row once the holder persists a newer status."""
    session_id, holder, other = await _settle_live_turn(client, db_uri, "runner_r1")

    # The holder's next turn: its relay publishes idle, then running.
    with _as_replica(holder):
        helpers._publish_status(session_id, "idle")
        _drain()
        helpers._publish_status(session_id, "running")
        _drain()
    _stamp(db_uri, "runner_r1", stale=False)
    assert _row(db_uri, session_id).live_status == "running"

    with _as_replica(other):
        assert await _list_status(client, session_id) == "running"
        snapshot = await client.get(f"/v1/sessions/{session_id}")
        assert snapshot.status_code == 200, snapshot.text
        assert snapshot.json()["status"] == "running"


async def test_settling_replica_settles_a_later_real_orphan_again(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    """After the holder restored running and then died, the same replica settles it."""
    session_id, holder, other = await _settle_live_turn(client, db_uri, "runner_r2")
    with _as_replica(holder):
        _reassert("runner_r2", session_id)
    with _as_replica(other):
        assert await _list_status(client, session_id) == "running"

    # The holder dies mid-turn: no terminal status, and the stamp goes stale.
    _stamp(db_uri, "runner_r2", stale=True)
    with _as_replica(other):
        assert await _list_status(client, session_id) == "idle"
    assert _row(db_uri, session_id).live_status == "idle"


async def test_holder_reasserts_running_after_foreign_settle(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    """The holder's re-assert restores the turn the other replica settled.

    Failed or delayed stamps let the stamp lapse while the tunnel stays up, and
    the holder's dedupe swallows every later ``running`` publish; without the
    re-assert the row would stay idle until the turn ends.
    """
    session_id, holder, other = await _settle_live_turn(client, db_uri, "runner_r3")
    with _as_replica(holder):
        helpers._publish_status(session_id, "running")
        _drain()
        assert _row(db_uri, session_id).live_status == "idle"  # deduped
        _reassert("runner_r3", session_id)

    assert _row(db_uri, session_id).live_status == "running"
    with _as_replica(other):
        assert await _list_status(client, session_id) == "running"


async def test_holder_does_not_reassert_a_terminal_status(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    """A newer running written through another replica outranks the holder's idle.

    A settle only ever writes idle over running or waiting, so only those are
    re-asserted, even while the stamp is stale.
    """
    session_id = _seed(db_uri, "runner_r4")
    _stamp(db_uri, "runner_r4", stale=True)
    holder = _Replica()
    with _as_replica(holder):
        helpers._publish_status(session_id, "idle")
        _drain()
    SqlAlchemyConversationStore(db_uri).set_session_live_status(session_id, "running")

    with _as_replica(holder):
        _reassert("runner_r4", session_id)
    assert _row(db_uri, session_id).live_status == "running"


async def test_fresh_stamp_keeps_a_status_another_replica_wrote(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    """While the runner's stamp is fresh the row was not settled, so it is left alone.

    Status writes can reach the row through another replica (the runner's own
    requests are not routed by tunnel), and the holder never sees them.
    """
    session_id = _seed(db_uri, "runner_r13")
    holder = _Replica()
    with _as_replica(holder):
        helpers._publish_status(session_id, "running")
        _drain()
    _stamp(db_uri, "runner_r13", stale=False)
    SqlAlchemyConversationStore(db_uri).set_session_live_status(session_id, "idle")

    with _as_replica(holder):
        _reassert("runner_r13", session_id)
    assert _row(db_uri, session_id).live_status == "idle"


async def test_refresh_without_a_persisted_status_only_stamps(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    session_id = _seed(db_uri, "runner_r5")
    _stamp(db_uri, "runner_r5", stale=True)
    SqlAlchemyConversationStore(db_uri).set_session_live_status(session_id, "idle")
    holder = _Replica()
    with _as_replica(holder):
        # An unencodable status is remembered for dedupe but never written.
        session_live_state.persist_live_status(session_id, "launching")
        _reassert("runner_r5", session_id)
    row = _row(db_uri, session_id)
    assert row.live_status == "idle"
    assert row.runner_last_seen is not None and row.runner_last_seen >= int(time.time()) - 5


async def test_reassert_rereads_the_status_when_it_runs(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    """A session handed off after the re-assert was queued keeps the settled row."""
    session_id, holder, _other = await _settle_live_turn(client, db_uri, "runner_r6")
    gate = asyncio.Event()
    loop = asyncio.get_running_loop()
    with _as_replica(holder):
        # Hold the ordered worker so the hand-off happens before the write runs.
        session_live_state.submit(
            "test_gate",
            lambda: asyncio.run_coroutine_threadsafe(gate.wait(), loop).result(timeout=20),
        )
        reassert = session_live_state.refresh_runner_liveness(
            "runner_r6", [session_id], since=0.0, stale_before=_stale_before()
        )
        assert reassert is not None
        session_live_state.forget_live_status(session_id)
        gate.set()
        await asyncio.to_thread(reassert.result, 20)
    assert _row(db_uri, session_id).live_status == "idle"


async def test_reassert_yields_to_a_newer_publish(client: httpx.AsyncClient, db_uri: str) -> None:
    """A turn end published after the re-assert is queued still lands last."""
    session_id, holder, _other = await _settle_live_turn(client, db_uri, "runner_r7")
    gate = asyncio.Event()
    loop = asyncio.get_running_loop()
    with _as_replica(holder):
        session_live_state.submit(
            "test_gate",
            lambda: asyncio.run_coroutine_threadsafe(gate.wait(), loop).result(timeout=20),
        )
        reassert = session_live_state.refresh_runner_liveness(
            "runner_r7", [session_id], since=0.0, stale_before=_stale_before()
        )
        assert reassert is not None
        helpers._publish_status(session_id, "idle")
        gate.set()
        await asyncio.to_thread(_drain)
    assert _row(db_uri, session_id).live_status == "idle"


async def test_reassert_skips_statuses_from_before_the_current_connection(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    """A status from before a reconnect may be stale, so it is not re-asserted."""
    session_id = _seed(db_uri, "runner_r10")
    holder = _Replica()
    with _as_replica(holder):
        helpers._publish_status(session_id, "running")
        _drain()
        SqlAlchemyConversationStore(db_uri).set_session_live_status(session_id, "idle")
        refresh = session_live_state.refresh_runner_liveness(
            "runner_r10", [session_id], since=time.time() + 1, stale_before=_stale_before()
        )
        assert refresh is not None
        refresh.result(timeout=20)
    assert _row(db_uri, session_id).live_status == "idle"


async def test_reassert_only_touches_rows_bound_to_the_runner(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    """A session rebound to another runner keeps that runner's status."""
    session_id = _seed(db_uri, "runner_old")
    holder = _Replica()
    store = SqlAlchemyConversationStore(db_uri)
    with _as_replica(holder):
        helpers._publish_status(session_id, "running")
        _drain()
        assert store.replace_runner_id(session_id, "runner_new", expected_runner_id="runner_old")
        store.set_session_live_status(session_id, "idle")
        _reassert("runner_old", session_id)
    assert _row(db_uri, session_id).live_status == "idle"


class _FakeRegistry:
    def __init__(self, elapsed: float) -> None:
        self.elapsed = elapsed
        self.pings = 0

    def seconds_since_last_frame(self, session: Any) -> float:
        return self.elapsed

    async def send_text(self, session: Any, text: str, *, app_ping_ts: int) -> None:
        self.pings += 1
        raise ConnectionError("stop after one tick")


@pytest.mark.parametrize(("answered_last_ping", "expected"), [(True, "running"), (False, "idle")])
async def test_ping_loop_reasserts_only_while_the_runner_answers(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    answered_last_ping: bool,
    expected: str,
) -> None:
    session_id, holder, _other = await _settle_live_turn(client, db_uri, "runner_r8")
    monkeypatch.setattr(managed_host_keepalive, "is_enabled", lambda: True)
    monkeypatch.setattr(runner_tunnel, "PING_INTERVAL_S", 10.0)
    registry = _FakeRegistry(elapsed=1.0 if answered_last_ping else 20.0)

    async def _forever() -> None:
        await asyncio.Event().wait()

    relay = asyncio.create_task(_forever())
    saved = common._runner_relay_tasks._backing
    common._runner_relay_tasks._backing = {}
    try:
        common._runner_relay_tasks[session_id] = common._RelayHandle(
            "runner_r8", relay, asyncio.Event()
        )
        with _as_replica(holder):
            await runner_tunnel._ping_loop(
                SimpleNamespace(), SimpleNamespace(connected_at=0.0), "runner_r8", registry
            )
            _drain()
    finally:
        common._runner_relay_tasks._backing = saved
        relay.cancel()
    assert registry.pings == 1
    assert _row(db_uri, session_id).live_status == expected


def test_restore_live_status_is_conditional_and_keeps_updated_at(db_uri: str) -> None:
    session_id = _seed(db_uri, "runner_r9")
    other_id = _seed(db_uri, "runner_r9")
    store = SqlAlchemyConversationStore(db_uri)
    store.set_session_live_status(session_id, "idle")
    store.set_session_live_status(other_id, "running")
    with contextlib.closing(sqlite3.connect(db_uri.removeprefix("sqlite:///"))) as db:
        db.execute("UPDATE conversations SET updated_at = 1")
        db.commit()

    ids = [session_id, other_id]
    cutoff = _stale_before()
    assert store.restore_live_status(ids, "running", "runner_other", cutoff) == 0
    assert store.restore_live_status(ids, "running", "runner_r9", cutoff) == 1
    assert store.restore_live_status(ids, "running", "runner_r9", cutoff) == 0
    store.touch_runner_liveness(["runner_r9"], cutoff)
    assert store.restore_live_status(ids, "waiting", "runner_r9", cutoff) == 0
    store.touch_runner_liveness(["runner_r9"], cutoff - 1)
    assert store.restore_live_status(ids, "waiting", "runner_r9", cutoff) == 2

    for conv_id in ids:
        row = _row(db_uri, conv_id)
        assert row.live_status == "waiting"
        assert row.updated_at == 1


def test_restore_after_a_failed_stamp_retries_once(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One failed liveness write is retried, so it cannot start the TTL running down."""
    session_id = _seed(db_uri, "runner_r11")
    _stamp(db_uri, "runner_r11", stale=True)
    real = SqlAlchemyConversationStore(db_uri)
    failures: list[int] = []

    class _FailsOnce:
        def __getattr__(self, name: str) -> Any:
            return getattr(real, name)

        def touch_runner_liveness(self, runner_ids: list[str], now: int) -> None:
            if not failures:
                failures.append(now)
                raise RuntimeError("transient write failure")
            real.touch_runner_liveness(runner_ids, now)

    monkeypatch.setattr(session_live_state, "_store", _FailsOnce())
    session_live_state.refresh_runner_liveness(
        "runner_r11", [session_id], since=0.0, stale_before=_stale_before()
    ).result(timeout=20)
    _drain()
    assert failures
    assert _row(db_uri, session_id).runner_last_seen == failures[0]


def test_settled_entry_defers_to_the_row_for_every_reader() -> None:
    """Readers that fall back to the row treat a settled cache entry as a miss."""
    replica = _Replica()
    with _as_replica(replica):
        common._session_status_cache["conv_relayed"] = "running"
        common._session_status_cache["conv_settled"] = "idle"
        common._settled_status_sessions["conv_settled"] = True
        assert common._cached_live_status("conv_relayed", "idle") == "running"
        assert common._cached_live_status("conv_settled", "running") == "running"
        assert common._cached_live_status("conv_settled") == "idle"
        assert common._cached_live_status("conv_missing", "waiting") == "waiting"


def _websocket_scope(path: str) -> dict[str, object]:
    return {
        "type": "websocket",
        "asgi": {"version": "3.0"},
        "scheme": "ws",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": [],
        "client": ("127.0.0.1", 50000),
        "server": ("testserver", 80),
        "subprotocols": [],
    }


async def _connect_runner(app: FastAPI, runner_id: str) -> ApplicationCommunicator:
    communicator = ApplicationCommunicator(
        app, _websocket_scope(f"/v1/runners/{runner_id}/tunnel")
    )
    await communicator.send_input({"type": "websocket.connect"})
    accepted = await communicator.receive_output(timeout=budget(2.0))
    assert accepted["type"] == "websocket.accept", accepted
    hello = HelloFrame(
        runner_version="0.1.0-test", frame_protocol_version=1, harnesses=[], envs=["os_sandbox"]
    )
    await communicator.send_input({"type": "websocket.receive", "text": encode_frame(hello)})
    await wait_for_tunnel_registration(communicator, app.state.tunnel_registry, runner_id)
    return communicator


async def _disconnect_runner(communicator: ApplicationCommunicator) -> None:
    await communicator.send_input({"type": "websocket.disconnect", "code": 1000})
    with contextlib.suppress(Exception):
        await communicator.wait(timeout=budget(5.0))


@pytest.fixture
def _pumpless_connect_hook(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    """Answer the connect hook's session init and skip its relay; no runner pumps the tunnel."""
    from omnigent.runner.routing import RoutedRunner
    from omnigent.server.routes import sessions as sessions_module

    class _Response:
        status_code = 200

        def raise_for_status(self) -> None:
            return None

    class _Client:
        async def post(self, *args: Any, **kwargs: Any) -> _Response:
            return _Response()

    router = app.state.runner_router
    real_resolver = router.client_for_session_resources

    def _resolver(conv_id: str, **kwargs: Any) -> RoutedRunner:
        return RoutedRunner(runner_id=real_resolver(conv_id, **kwargs).runner_id, client=_Client())  # type: ignore[arg-type]

    monkeypatch.setattr(router, "client_for_session_resources", _resolver)
    monkeypatch.setattr(sessions_module, "_ensure_runner_relay", lambda *args, **kwargs: None)


@pytest.mark.usefixtures("_pumpless_connect_hook")
async def test_reconnect_persists_the_runners_status_replay(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str
) -> None:
    """A runner that drops and reconnects to the same holder heals a settle made meanwhile.

    The relay rides out the drop, another replica settles the turn to idle, and
    the runner replays ``running`` after reconnecting. That replay must reach the
    row; the dedupe from before the drop would otherwise swallow it for the turn.
    """
    runner_id = "runner_reconnect"
    session_id = _seed(db_uri, runner_id)
    first = await _connect_runner(app, runner_id)
    helpers._publish_status(session_id, "running")
    _drain()
    relay = asyncio.create_task(asyncio.Event().wait())
    common._runner_relay_tasks[session_id] = common._RelayHandle(runner_id, relay, asyncio.Event())
    try:
        await _disconnect_runner(first)
        SqlAlchemyConversationStore(db_uri).set_session_live_status(session_id, "idle")

        second = await _connect_runner(app, runner_id)
        try:
            helpers._publish_status(session_id, "running")
            _drain()
            assert _row(db_uri, session_id).live_status == "running"
        finally:
            await _disconnect_runner(second)
    finally:
        common._runner_relay_tasks.pop(session_id, None)
        relay.cancel()


def test_reset_keeps_statuses_persisted_on_the_current_connection(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    session_id = _seed(db_uri, "runner_r12")
    holder = _Replica()
    with _as_replica(holder):
        connected_at = time.time()
        helpers._publish_status(session_id, "running")
        _drain()
        session_live_state.reset_live_status_dedupe([session_id], before=connected_at)
        SqlAlchemyConversationStore(db_uri).set_session_live_status(session_id, "idle")
        helpers._publish_status(session_id, "running")
        _drain()
        assert _row(db_uri, session_id).live_status == "idle"  # still deduped
        session_live_state.reset_live_status_dedupe([session_id], before=time.time() + 1)
        helpers._publish_status(session_id, "running")
        _drain()
        assert _row(db_uri, session_id).live_status == "running"


@pytest.mark.usefixtures("_pumpless_connect_hook")
async def test_handoff_hands_the_old_holders_reads_to_the_row(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After handing a runner off, this replica serves the row the new holder writes.

    If the runner later comes back, its next edge must reach the row: the dedupe
    left from before the handoff would otherwise swallow it.
    """
    from omnigent.server.routes import sessions as sessions_module

    monkeypatch.setattr(sessions_module, "RUNNER_DISCONNECT_GRACE_S", 60.0)
    runner_id = "runner_handoff"
    session_id = _seed(db_uri, runner_id)
    communicator = await _connect_runner(app, runner_id)
    helpers._publish_status(session_id, "running")
    _drain()
    shutdown_state.mark_runner_handed_off(runner_id, reason="test_rebalance")
    try:
        await _disconnect_runner(communicator)
        await poll_until_async(
            lambda: session_id not in session_live_state._last_status,
            timeout_s=budget(5.0),
            interval_s=0.01,
        )
        # The new holder finishes the turn; this replica now serves its row.
        SqlAlchemyConversationStore(db_uri).set_session_live_status(session_id, "idle")
        assert await _list_status(client, session_id) == "idle"

        # The runner comes back and starts a turn here.
        back = await _connect_runner(app, runner_id)
        try:
            helpers._publish_status(session_id, "running")
            _drain()
            assert _row(db_uri, session_id).live_status == "running"
            assert await _list_status(client, session_id) == "running"
        finally:
            await _disconnect_runner(back)
    finally:
        shutdown_state.reset_for_tests()
