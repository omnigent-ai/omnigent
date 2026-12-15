"""Tests for TunnelRegistry session lifecycle + newest-wins + abort semantics.

Pinning:
- register/deregister maintains the dict.
- "newest wins" — re-registering aborts old session's in-flight.
- deregister aborts in-flight requests.
- route_response_frame routes to right req_id.
- close_request cleans up.
"""

from __future__ import annotations

import asyncio
import gc
import math
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from types import FrameType
from typing import NoReturn, TypeVar

import pytest

from omnigent.runner.transports.ws_tunnel.frames import (
    HelloFrame,
    ResponseBodyFrame,
    ResponseEndFrame,
    ResponseHeadFrame,
)
from omnigent.runner.transports.ws_tunnel.registry import RunnerSession, TunnelRegistry
from tests.budgets import budget

_Key = TypeVar("_Key")
_Value = TypeVar("_Value")


class _NoTraversalDict(dict[_Key, _Value]):
    def __iter__(self) -> NoReturn:
        raise AssertionError("unrelated runner mappings must not be traversed")

    def keys(self) -> NoReturn:
        raise AssertionError("unrelated runner mappings must not be traversed")

    def values(self) -> NoReturn:
        raise AssertionError("unrelated runner mappings must not be traversed")

    def items(self) -> NoReturn:
        raise AssertionError("unrelated runner mappings must not be traversed")

    def copy(self) -> NoReturn:
        raise AssertionError("unrelated runner mappings must not be copied")


class _NoopWS:
    """Minimal WebSocket fake for tests that don't actually send."""

    async def send_text(self, data: str) -> None:
        pass

    async def receive_text(self) -> str:
        # Block forever — tests that need to read drive their own
        # path; this fake exists so the registry has something to
        # hold.
        return await asyncio.Future()


class _ClosingWS(_NoopWS):
    """WebSocket fake that records its ``close()`` call.

    :ivar closed: ``None`` until ``close()`` runs, then the
        ``(code, reason)`` it was called with.
    """

    def __init__(self) -> None:
        self.closed: tuple[int, str] | None = None

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed = (code, reason)


def _hello() -> HelloFrame:
    return HelloFrame(runner_version="0.1.0", frame_protocol_version=1, harnesses=[], envs=[])


async def _wait_until(predicate: Callable[[], object], *, timeout_s: float = 1.0) -> None:
    """Wait until a synchronous predicate returns true.

    :param predicate: Zero-argument callable returning a truthy value
        when the wait should stop.
    :param timeout_s: Maximum seconds to wait, e.g. ``1.0``.
    :returns: None.
    :raises AssertionError: If the predicate never becomes true.
    """
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("predicate did not become true before timeout")


@pytest.mark.asyncio
async def test_register_then_get_returns_session() -> None:
    reg = TunnelRegistry()
    ws = _NoopWS()
    session = reg.register("r1", ws, _hello())
    fetched = reg.get("r1")
    assert fetched is session
    assert fetched.ws is ws


def test_get_returns_none_for_unknown() -> None:
    reg = TunnelRegistry()
    assert reg.get("ghost") is None


@pytest.mark.asyncio
async def test_wait_for_runner_returns_existing_session_immediately() -> None:
    """Registered runners resolve without creating waiter state."""
    reg = TunnelRegistry()
    session = reg.register("r1", _NoopWS(), _hello())

    resolved = await reg.wait_for_runner("r1", timeout_s=1.0)

    assert resolved is session
    assert reg.connect_waiter_count("r1") == 0
    assert reg.connect_wait_started_at("r1") is None


@pytest.mark.asyncio
async def test_wait_for_runner_resolves_when_runner_registers() -> None:
    """A waiter is event-woken by register() and cleaned up."""
    reg = TunnelRegistry()
    task = asyncio.create_task(reg.wait_for_runner("r1", timeout_s=1.0))
    await _wait_until(lambda: reg.connect_waiter_count("r1") == 1)
    started_at = reg.connect_wait_started_at("r1")

    session = reg.register("r1", _NoopWS(), _hello())
    resolved = await task

    assert resolved is session
    assert started_at is not None and started_at <= time.time()
    assert reg.connect_waiter_count("r1") == 0
    assert reg.connect_wait_started_at("r1") is None


@pytest.mark.asyncio
async def test_wait_for_runner_timeout_removes_waiter() -> None:
    """Timed-out waiters do not leave stale registry state."""
    reg = TunnelRegistry()

    resolved = await reg.wait_for_runner("missing", timeout_s=0.01)

    assert resolved is None
    assert reg.connect_waiter_count("missing") == 0
    assert reg.connect_wait_started_at("missing") is None


@pytest.mark.asyncio
async def test_wait_for_runner_cancel_removes_waiter() -> None:
    """Cancelled request tasks clean their waiter in the finally block."""
    reg = TunnelRegistry()
    task = asyncio.create_task(reg.wait_for_runner("r1", timeout_s=10.0))
    await _wait_until(lambda: reg.connect_waiter_count("r1") == 1)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert reg.connect_waiter_count("r1") == 0
    assert reg.connect_wait_started_at("r1") is None


@pytest.mark.asyncio
async def test_wait_for_runner_resolves_multiple_waiters() -> None:
    """One registration wakes every active waiter for that runner id."""
    reg = TunnelRegistry()
    tasks = [asyncio.create_task(reg.wait_for_runner("r1", timeout_s=1.0)) for _ in range(3)]
    await _wait_until(lambda: reg.connect_waiter_count("r1") == 3)

    session = reg.register("r1", _NoopWS(), _hello())
    resolved = await asyncio.gather(*tasks)

    assert resolved == [session, session, session]
    assert reg.connect_waiter_count("r1") == 0


@pytest.mark.asyncio
async def test_wait_for_runner_cap_bounds_waiter_growth() -> None:
    """The per-runner cap prevents unbounded waiter accumulation."""
    reg = TunnelRegistry(max_connect_waiters_per_runner=1)
    # Registration ends the admitted wait; scheduling delays must not expire it.
    first = asyncio.create_task(reg.wait_for_runner("r1", timeout_s=math.inf))
    tasks = [first]
    try:
        await _wait_until(lambda: reg.connect_waiter_count("r1") == 1, timeout_s=budget(1.0))

        second = asyncio.create_task(reg.wait_for_runner("r1", timeout_s=0.01))
        tasks.append(second)
        await asyncio.sleep(0)
        assert reg.connect_waiter_count("r1") == 1

        assert await second is None
        assert reg.connect_waiter_count("r1") == 1
        session = reg.register("r1", _NoopWS(), _hello())
        assert await asyncio.wait_for(first, timeout=budget(1.0)) is session
        assert reg.connect_waiter_count("r1") == 0
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_wait_for_runner_global_cap_bounds_waiter_growth() -> None:
    """The global cap prevents unbounded waiter accumulation across runner ids."""
    reg = TunnelRegistry(max_connect_waiters_total=1)
    first = asyncio.create_task(reg.wait_for_runner("r1", timeout_s=math.inf))
    tasks = [first]
    try:
        await _wait_until(lambda: reg.connect_waiter_count() == 1, timeout_s=budget(1.0))

        second = asyncio.create_task(reg.wait_for_runner("r2", timeout_s=0.01))
        tasks.append(second)
        await asyncio.sleep(0)
        assert reg.connect_waiter_count() == 1
        assert reg.connect_waiter_count("r2") == 0
        assert reg.connect_wait_started_at("r2") is None

        assert await second is None
        assert reg.connect_waiter_count() == 1
        session = reg.register("r1", _NoopWS(), _hello())
        assert await asyncio.wait_for(first, timeout=budget(1.0)) is session
        assert reg.connect_waiter_count() == 0
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def test_wait_for_runner_rejects_invalid_waiter_caps() -> None:
    """Waiter caps must be positive finite counters."""
    with pytest.raises(ValueError, match="per_runner"):
        TunnelRegistry(max_connect_waiters_per_runner=0)
    with pytest.raises(ValueError, match="total"):
        TunnelRegistry(max_connect_waiters_total=0)


@pytest.mark.asyncio
async def test_deregister_removes_session() -> None:
    reg = TunnelRegistry()
    reg.register("r1", _NoopWS(), _hello())
    assert "r1" in reg
    reg.deregister("r1")
    assert reg.get("r1") is None
    assert "r1" not in reg


def test_deregister_unknown_runner_is_noop() -> None:
    reg = TunnelRegistry()
    # Should not raise.
    assert reg.deregister("ghost") is None


@pytest.mark.asyncio
async def test_deregister_reports_only_a_deliberate_retirement() -> None:
    retired: list[str] = []
    reg = TunnelRegistry(on_retire=retired.append)
    reg.register("r1", _NoopWS(), _hello())
    closed = reg.register("r2", _NoopWS(), _hello())
    stale = reg.register("r3", _NoopWS(), _hello())
    reg.register("r3", _NoopWS(), _hello())

    assert reg.deregister("ghost") is None
    assert reg.deregister("r3", stale) is None
    # The route's cleanup after the socket closed is not a retirement.
    assert reg.deregister("r2", closed, retire=False) is closed
    assert reg.deregister("r1") is not None
    assert retired == ["r1"]


@pytest.mark.asyncio
async def test_register_replacing_existing_session_aborts_inflight() -> None:
    """Newest-wins (RUNNER.md §2): old session's in-flight requests get
    a ConnectionError so awaiters don't hang."""
    reg = TunnelRegistry()
    reg.register("r1", _NoopWS(), _hello())
    state = reg.open_request("r1", "req1")

    # Re-register with a different WS — old session should be aborted.
    reg.register("r1", _NoopWS(), _hello())

    # The old in-flight request's head_future got an exception.
    assert state.head_future.done()
    with pytest.raises(ConnectionError, match="newest-wins"):
        state.head_future.result()


@pytest.mark.asyncio
async def test_deregister_aborts_inflight() -> None:
    """Tunnel close → in-flight requests fail with ConnectionError, not hang."""
    reg = TunnelRegistry()
    reg.register("r1", _NoopWS(), _hello())
    state = reg.open_request("r1", "req1")

    reg.deregister("r1")

    assert state.head_future.done()
    with pytest.raises(ConnectionError, match="tunnel closed"):
        state.head_future.result()


@pytest.mark.asyncio
async def test_deregister_closes_socket_with_recycle_code() -> None:
    """Deregistering a live session closes with 1001, not 4003.

    1001 ("going away") lands in the runner's existing tunnel-recycle path
    (serve.py's ``_TUNNEL_RECYCLE_CLOSE_CODES``), so a server-initiated
    retire (rollout, slice rehoming) gets a prompt, spread reconnect
    instead of the runner's escalating backoff.
    """
    reg = TunnelRegistry()
    ws = _ClosingWS()
    reg.register("r1", ws, _hello())

    reg.deregister("r1")
    await _wait_until(lambda: ws.closed is not None)

    assert ws.closed == (1001, "tunnel retired by server; reconnect")


@pytest.mark.asyncio
async def test_register_replacing_session_still_closes_old_socket_with_4000() -> None:
    """Newest-wins keeps closing the replaced socket with 4000 'tunnel replaced'.

    Confirms the deregister retire-code change (4003 -> 1001) left
    register()'s own retire call untouched.
    """
    reg = TunnelRegistry()
    old_ws = _ClosingWS()
    reg.register("r1", old_ws, _hello())

    reg.register("r1", _ClosingWS(), _hello())
    await _wait_until(lambda: old_ws.closed is not None)

    assert old_ws.closed == (4000, "tunnel replaced")


@pytest.mark.asyncio
@pytest.mark.parametrize("deregister_before_reconnect", [False, True])
async def test_stale_deregister_does_not_remove_newest_session(
    deregister_before_reconnect: bool,
) -> None:
    """Cleanup from an old route handler must not remove a newer tunnel."""
    reg = TunnelRegistry()
    old_session = reg.register("r1", _NoopWS(), _hello())
    if deregister_before_reconnect:
        assert reg.deregister("r1", old_session) is old_session
    new_session = reg.register("r1", _NoopWS(), _hello())

    assert old_session.superseded
    assert not new_session.superseded

    assert reg.deregister("r1", old_session) is None
    assert reg.get("r1") is new_session

    assert reg.deregister("r1", new_session) is new_session
    assert reg.get("r1") is None
    assert old_session.superseded
    assert not new_session.superseded

    del old_session, new_session
    await asyncio.sleep(0)
    gc.collect()
    assert not reg._latest_sessions


@pytest.mark.asyncio
async def test_open_request_for_unknown_runner_raises_keyerror() -> None:
    reg = TunnelRegistry()
    with pytest.raises(KeyError):
        reg.open_request("ghost", "req1")


@pytest.mark.asyncio
async def test_open_request_with_duplicate_id_raises() -> None:
    """req_ids are per-session unique; reusing one is a programming bug."""
    reg = TunnelRegistry()
    reg.register("r1", _NoopWS(), _hello())
    reg.open_request("r1", "req1")
    with pytest.raises(ValueError, match="already in flight"):
        reg.open_request("r1", "req1")


@pytest.mark.asyncio
async def test_route_response_head_resolves_future() -> None:
    reg = TunnelRegistry()
    reg.register("r1", _NoopWS(), _hello())
    state = reg.open_request("r1", "req1")
    routed = reg.route_response_frame(
        "r1",
        ResponseHeadFrame(id="req1", status=200, headers=[["content-type", "text/plain"]]),
    )
    assert routed is True
    head = await state.head_future
    assert head.status == 200


@pytest.mark.asyncio
async def test_route_response_head_from_other_thread_wakes_future_promptly() -> None:
    """Response frames routed from the WS loop wake a DBOS-loop waiter."""
    reg = TunnelRegistry()
    reg.register("r1", _NoopWS(), _hello())
    state = reg.open_request("r1", "req1")
    route_now = threading.Event()

    def _route_from_thread() -> None:
        """Route the head frame from a non-asyncio worker thread."""
        assert route_now.wait(timeout=1.0), "test did not release routing thread"
        reg.route_response_frame("r1", ResponseHeadFrame(id="req1", status=200))

    thread = threading.Thread(target=_route_from_thread, name="route-response-frame")
    started = time.monotonic()
    thread.start()
    try:
        asyncio.get_running_loop().call_later(0.02, route_now.set)
        head = await asyncio.wait_for(state.head_future, timeout=1.0)
    finally:
        thread.join(timeout=1.0)

    assert head.status == 200
    assert time.monotonic() - started < 0.5


@pytest.mark.asyncio
async def test_route_body_then_end_drains_queue() -> None:
    reg = TunnelRegistry()
    reg.register("r1", _NoopWS(), _hello())
    state = reg.open_request("r1", "req1")
    reg.route_response_frame("r1", ResponseHeadFrame(id="req1", status=200))
    reg.route_response_frame("r1", ResponseBodyFrame(id="req1", body="chunk1", encoding="utf-8"))
    reg.route_response_frame("r1", ResponseEndFrame(id="req1"))
    # Body queue: chunk1 then a None sentinel from the end-event.
    first = await state.body_queue.get()
    assert isinstance(first, ResponseBodyFrame)
    assert first.body == "chunk1"
    second = await state.body_queue.get()
    assert second is None  # sentinel for end-of-stream
    assert state.end_event.is_set()


@pytest.mark.asyncio
async def test_route_response_drops_stale_request_when_owner_loop_closed() -> None:
    """Late frames for a closed request loop do not tear down the tunnel."""
    reg = TunnelRegistry()
    session = reg.register("r1", _NoopWS(), _hello())
    state = reg.open_request("r1", "req1")
    closed_loop = asyncio.new_event_loop()
    closed_loop.close()
    state.loop = closed_loop

    routed = reg.route_response_frame("r1", ResponseHeadFrame(id="req1", status=200))

    assert routed is False
    assert reg.get("r1") is session
    assert "req1" not in session.in_flight


def test_route_response_for_unknown_runner_returns_false() -> None:
    """Late frame for a runner that's no longer registered: silent drop, return False."""
    reg = TunnelRegistry()
    routed = reg.route_response_frame("ghost", ResponseHeadFrame(id="req1", status=200))
    assert routed is False


@pytest.mark.asyncio
async def test_route_response_for_unknown_req_id_returns_false() -> None:
    """Late frame for a req_id we already closed: silent drop."""
    reg = TunnelRegistry()
    reg.register("r1", _NoopWS(), _hello())
    routed = reg.route_response_frame("r1", ResponseHeadFrame(id="never_opened", status=200))
    assert routed is False


@pytest.mark.asyncio
async def test_close_request_removes_state() -> None:
    # Async because ``open_request`` allocates an asyncio.Future via
    # the running loop; without a loop in scope it raises
    # "There is no current event loop in thread 'MainThread'" once
    # earlier tests have closed/cleared the default loop.
    reg = TunnelRegistry()
    reg.register("r1", _NoopWS(), _hello())
    reg.open_request("r1", "req1")
    reg.close_request("r1", "req1")
    # The req_id is no longer trackable.
    routed = reg.route_response_frame("r1", ResponseHeadFrame(id="req1", status=200))
    assert routed is False


def test_close_request_unknown_runner_is_noop() -> None:
    reg = TunnelRegistry()
    # Should not raise.
    reg.close_request("ghost", "req1")


@pytest.mark.asyncio
async def test_online_runner_ids_returns_insertion_order() -> None:
    """Insertion-order iteration gives routing layer a deterministic round-robin."""
    reg = TunnelRegistry()
    reg.register("r1", _NoopWS(), _hello())
    reg.register("r2", _NoopWS(), _hello())
    reg.register("r3", _NoopWS(), _hello())
    assert reg.online_runner_ids() == ["r1", "r2", "r3"]
    reg.deregister("r2")
    assert reg.online_runner_ids() == ["r1", "r3"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("owner", "expected"),
    [
        (None, ["r0", "r1", "r2", "r3", "r4", "r5", "r6"]),
        ("alice@example.test", ["r0", "r1", "r3", "r4"]),
        ("bob@example.test", ["r1", "r2", "r4", "r5"]),
        ("other@example.test", ["r1", "r4"]),
        ("", ["r1", "r4", "r6"]),
    ],
)
async def test_online_runner_ids_filters_owner_without_reordering(
    owner: str | None, expected: list[str]
) -> None:
    reg = TunnelRegistry()
    for index, registered_owner in enumerate(
        [*["alice@example.test", None, "bob@example.test"] * 2, ""]
    ):
        reg.register(f"r{index}", _NoopWS(), _hello(), owner=registered_owner)

    assert reg.online_runner_ids(owner=owner) == expected


@pytest.mark.asyncio
async def test_owner_listing_never_traverses_global_or_foreign_mappings() -> None:
    reg = TunnelRegistry()
    reg.register("own", _NoopWS(), _hello(), owner="alice@example.test")
    reg.register("foreign", _NoopWS(), _hello(), owner="bob@example.test")
    reg.register("unowned", _NoopWS(), _hello())
    reg._sessions = _NoTraversalDict(reg._sessions)
    reg._sessions_by_owner["bob@example.test"] = _NoTraversalDict(
        reg._sessions_by_owner["bob@example.test"]
    )
    reg._sessions_by_owner = _NoTraversalDict(reg._sessions_by_owner)

    assert reg.online_runner_ids(owner="alice@example.test") == ["own", "unowned"]
    assert reg.online_runner_ids(owner="other@example.test") == ["unowned"]


@pytest.mark.asyncio
@pytest.mark.parametrize("old_owner", [None, "", "alice@example.test", "bob@example.test"])
@pytest.mark.parametrize("new_owner", [None, "", "alice@example.test", "bob@example.test"])
async def test_owner_index_follows_replacement_and_ignores_stale_cleanup(
    old_owner: str | None, new_owner: str | None
) -> None:
    reg = TunnelRegistry()
    old = reg.register("replaced", _NoopWS(), _hello(), owner=old_owner)
    remaining = [("r1", "alice@example.test"), ("r2", None), ("r3", "bob@example.test")]
    for runner_id, owner in remaining:
        reg.register(runner_id, _NoopWS(), _hello(), owner=owner)
    for _ in range(3):
        new = reg.register("replaced", _NoopWS(), _hello(), owner=new_owner)
        assert reg.deregister("replaced", old) is None
        old = new

    for viewer in (None, "", "alice@example.test", "bob@example.test", "other@example.test"):
        assert reg.online_runner_ids(owner=viewer) == [
            runner_id
            for runner_id, owner in [*remaining, ("replaced", new_owner)]
            if viewer is None or owner is None or owner == viewer
        ]

    assert reg.deregister("replaced", new) is new
    for viewer in (None, "", "alice@example.test", "bob@example.test", "other@example.test"):
        assert reg.online_runner_ids(owner=viewer) == [
            runner_id
            for runner_id, owner in remaining
            if viewer is None or owner is None or owner == viewer
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", [None, "", "alice@example.test", "bob@example.test"])
async def test_owner_index_releases_empty_buckets(owner: str | None) -> None:
    reg = TunnelRegistry()
    session = reg.register("r1", _NoopWS(), _hello(), owner=owner)

    assert reg.deregister("r1", session) is session

    assert reg.online_runner_ids() == []
    assert reg.online_runner_ids(owner="alice@example.test") == []
    assert reg._sessions_by_owner == {}


@pytest.mark.asyncio
async def test_owner_listing_uses_registration_lock_order_across_loops() -> None:
    reg = TunnelRegistry()
    constructed = threading.Event()

    async def register_on_worker() -> RunnerSession:
        def observe(frame: FrameType, event: str, value: object) -> None:
            if event == "return" and frame.f_code is RunnerSession.__init__.__code__:
                constructed.set()

        previous = sys.getprofile()
        sys.setprofile(observe)
        try:
            return reg.register("delayed", _NoopWS(), _hello(), owner="alice@example.test")
        finally:
            sys.setprofile(previous)

    with ThreadPoolExecutor(max_workers=1) as worker:
        with reg._lock:
            pending = worker.submit(asyncio.run, register_on_worker())
            assert constructed.wait(timeout=budget(5))
            immediate = reg.register("immediate", _NoopWS(), _hello())
        delayed = pending.result(timeout=budget(5))

    assert delayed.generation < immediate.generation
    assert reg.online_runner_ids(owner="alice@example.test") == ["immediate", "delayed"]


# ── send_text same-loop fast path ───────────────────────


@pytest.mark.asyncio
async def test_send_text_same_loop_enqueues_without_loop_wakeup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Same-loop callers enqueue inline: no call_soon_threadsafe wakeup."""
    reg = TunnelRegistry()
    session = reg.register("r1", _NoopWS(), _hello())
    wakeups: list[object] = []
    monkeypatch.setattr(session.loop, "call_soon_threadsafe", lambda *a, **k: wakeups.append(a))
    reg.open_request("r1", "req1")

    # Driving the coroutine by hand: the fast path finishes without suspending on a Future.
    with pytest.raises(StopIteration):
        reg.send_text(session, "payload", request_id="req1").send(None)

    assert wakeups == []
    frame = session.outbound_queue.get_nowait()
    assert frame is not None
    assert frame.data == "payload"
    request = session.in_flight["req1"]
    assert request.request_frame is frame


@pytest.mark.asyncio
async def test_send_text_same_loop_raises_on_replaced_session() -> None:
    reg = TunnelRegistry()
    old_session = reg.register("r1", _NoopWS(), _hello())
    reg.register("r1", _NoopWS(), _hello())

    with pytest.raises(ConnectionError, match="replaced"):
        await reg.send_text(old_session, "data")
    # Only the replacement's shutdown sentinel may remain; no data frame was queued.
    leftovers = [
        old_session.outbound_queue.get_nowait() for _ in range(old_session.outbound_queue.qsize())
    ]
    assert all(item is None for item in leftovers)


@pytest.mark.asyncio
async def test_send_text_same_loop_raises_on_closed_request() -> None:
    reg = TunnelRegistry()
    session = reg.register("r1", _NoopWS(), _hello())
    reg.open_request("r1", "req1")
    reg.close_request("r1", "req1")

    with pytest.raises(ConnectionError, match="already closed"):
        await reg.send_text(session, "data", request_id="req1")
    assert session.outbound_queue.empty()


@pytest.mark.asyncio
async def test_send_text_cross_loop_uses_threadsafe_handoff_and_forwards_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Callers on another loop still hand off via call_soon_threadsafe."""
    reg = TunnelRegistry()
    session = reg.register("r1", _NoopWS(), _hello())
    original = session.loop.call_soon_threadsafe
    handoffs: list[object] = []

    def spy(callback: Callable[..., object], *args: object) -> object:
        if getattr(callback, "__name__", "") == "_enqueue":
            handoffs.append(callback)
        return original(callback, *args)

    monkeypatch.setattr(session.loop, "call_soon_threadsafe", spy)

    await asyncio.to_thread(lambda: asyncio.run(reg.send_text(session, "payload")))
    assert len(handoffs) == 1
    frame = session.outbound_queue.get_nowait()
    assert frame is not None
    assert frame.data == "payload"

    replacement = reg.register("r1", _NoopWS(), _hello())
    with pytest.raises(ConnectionError, match="replaced"):
        await asyncio.to_thread(lambda: asyncio.run(reg.send_text(session, "stale")))
    assert replacement.outbound_queue.empty()
