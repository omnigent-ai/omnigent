"""Shared reads behind the relay host-offline probe."""

from __future__ import annotations

import asyncio
import contextvars
import threading

import pytest

from omnigent.server.relay_host_probe import InflightBatch, InflightShare


class _GatedRead:
    """A batched read that records each call and blocks until released."""

    def __init__(self, missing: set[str] = frozenset()) -> None:  # type: ignore[assignment]
        self.calls: list[list[str]] = []
        self.started = threading.Event()
        self.release = threading.Event()
        self.missing = missing
        self.fail: Exception | None = None

    def __call__(self, ids: list[str]) -> dict[str, str]:
        self.calls.append(list(ids))
        self.started.set()
        assert self.release.wait(timeout=10)
        if self.fail is not None:
            raise self.fail
        return {item: f"row-{item}" for item in ids if item not in self.missing}


async def _started(read: _GatedRead) -> None:
    assert await asyncio.to_thread(read.started.wait, 10)
    read.started.clear()


@pytest.mark.asyncio
async def test_batch_reads_ids_that_arrive_during_a_read_in_the_next_call() -> None:
    read = _GatedRead(missing={"gone"})
    batch = InflightBatch(read)
    first = asyncio.create_task(batch.get("ws", "a"))
    await _started(read)
    # Asked while "a" is being read: read in the next call, after they asked.
    later = [asyncio.create_task(batch.get("ws", item)) for item in ("b", "c", "gone", "b")]
    await asyncio.sleep(0)
    read.release.set()
    assert await first == "row-a"
    assert await asyncio.gather(*later) == ["row-b", "row-c", None, "row-b"]
    assert read.calls == [["a"], ["b", "c", "gone"]]


_CALLER: contextvars.ContextVar[str] = contextvars.ContextVar("caller", default="?")


@pytest.mark.asyncio
async def test_batch_scopes_never_share_a_call_and_cap_its_size() -> None:
    calls: list[list[str]] = []

    def read(ids: list[str]) -> dict[str, str]:
        # Runs in the leading caller's context, so a shared call would leak it.
        calls.append(list(ids))
        return {item: f"{_CALLER.get()}:{item}" for item in ids}

    batch = InflightBatch(read, max_batch=2)

    async def get(caller: str, item: str) -> str | None:
        _CALLER.set(caller)
        return await batch.get(caller, item)

    results = await asyncio.gather(
        *(asyncio.create_task(get("ws-1", item)) for item in "pqrs"),
        asyncio.create_task(get("ws-2", "p")),
    )
    assert results == ["ws-1:p", "ws-1:q", "ws-1:r", "ws-1:s", "ws-2:p"]
    assert all(len(call) <= 2 for call in calls)
    assert sorted(item for call in calls for item in call) == sorted("ppqrs")


@pytest.mark.asyncio
async def test_batch_failure_reaches_each_waiter_of_that_call() -> None:
    read = _GatedRead()
    read.fail = RuntimeError("store unavailable")
    batch = InflightBatch(read)
    first = asyncio.create_task(batch.get("ws", "a"))
    await _started(read)
    # Both join the next call, which fails too: each of its waiters sees the error.
    joined = [asyncio.create_task(batch.get("ws", item)) for item in ("b", "c")]
    await asyncio.sleep(0)
    read.release.set()
    with pytest.raises(RuntimeError):
        await first
    for task in joined:
        with pytest.raises(RuntimeError):
            await task
    assert read.calls[1:] == [["b", "c"]]
    read.fail = None
    assert await batch.get("ws", "a") == "row-a"


@pytest.mark.asyncio
async def test_a_cancelled_leader_hands_its_ids_to_a_waiter() -> None:
    read = _GatedRead()
    batch = InflightBatch(read)
    leader = asyncio.create_task(batch.get("ws", "a"))
    await _started(read)
    waiter = asyncio.create_task(batch.get("ws", "b"))
    await asyncio.sleep(0)
    leader.cancel()
    with pytest.raises(asyncio.CancelledError):
        await leader
    read.release.set()
    assert await waiter == "row-b"
    # The cancelled caller's id is dropped, never left pending.
    assert batch._pending == {}


@pytest.mark.asyncio
async def test_cancelled_callers_of_a_taken_batch_leave_nothing_pending() -> None:
    calls: list[list[str]] = []
    gates: list[threading.Event] = []
    started = threading.Event()

    def read(ids: list[str]) -> dict[str, str]:
        gate = threading.Event()
        calls.append(list(ids))
        gates.append(gate)
        started.set()
        assert gate.wait(timeout=10)
        return {item: f"row-{item}" for item in ids}

    async def next_call() -> None:
        assert await asyncio.to_thread(started.wait, 10)
        started.clear()

    batch = InflightBatch(read)
    first = asyncio.create_task(batch.get("ws", "a"))
    await next_call()
    leader = asyncio.create_task(batch.get("ws", "b"))
    follower = asyncio.create_task(batch.get("ws", "c"))
    await asyncio.sleep(0)
    gates[0].set()
    assert await first == "row-a"
    await next_call()
    assert calls[1] == ["b", "c"]
    # Both callers of the taken batch leave: the follower first, then its leader.
    follower.cancel()
    with pytest.raises(asyncio.CancelledError):
        await follower
    leader.cancel()
    with pytest.raises(asyncio.CancelledError):
        await leader
    assert batch._pending == {}
    gates[1].set()
    later = asyncio.create_task(batch.get("ws", "d"))
    await next_call()
    gates[2].set()
    assert await later == "row-d"
    assert calls[2] == ["d"]


@pytest.mark.asyncio
async def test_each_batch_wakes_only_its_callers_and_one_successor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read = _GatedRead()
    batch = InflightBatch(read, max_batch=200)
    arms = 0
    real_wait = asyncio.wait

    async def counted_wait(*args: object, **kwargs: object) -> object:
        nonlocal arms
        arms += 1
        return await real_wait(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(asyncio, "wait", counted_wait)
    callers = 1601
    first = asyncio.create_task(batch.get("ws", "id-0"))
    await _started(read)
    rest = [asyncio.create_task(batch.get("ws", f"id-{n}")) for n in range(1, callers)]
    await asyncio.sleep(0)
    read.release.set()
    results = await asyncio.gather(first, *rest)
    assert results == [f"row-id-{n}" for n in range(callers)]
    assert len(read.calls) == 1 + -(-(callers - 1) // 200)
    # Each caller waits once, plus once per batch it is handed: linear, not per batch.
    assert arms <= callers + 2 * len(read.calls), (arms, len(read.calls))


@pytest.mark.asyncio
async def test_share_runs_one_call_per_key_while_in_flight_only() -> None:
    calls: list[str] = []
    gate = asyncio.Event()

    async def read(key: str) -> str:
        calls.append(key)
        generation = len(calls)
        await gate.wait()
        return f"host-{key}-{generation}"

    share: InflightShare[str] = InflightShare()
    pending = [asyncio.create_task(share.run(k, lambda k=k: read(k))) for k in "aab"]
    await asyncio.sleep(0)
    gate.set()
    assert await asyncio.gather(*pending) == ["host-a-1", "host-a-1", "host-b-2"]
    assert calls == ["a", "b"]
    # A finished result is never reused: the next caller sees a fresh read's value.
    assert await share.run("a", lambda: read("a")) == "host-a-3"
    assert calls == ["a", "b", "a"]


@pytest.mark.asyncio
async def test_share_failures_reach_joined_callers_and_a_cancelled_leader_is_replaced() -> None:
    gate = asyncio.Event()

    async def fail() -> str:
        await gate.wait()
        raise RuntimeError("host row unreadable")

    share: InflightShare[str] = InflightShare()
    joined = [asyncio.create_task(share.run("h", fail)) for _ in range(2)]
    await asyncio.sleep(0)
    gate.set()
    for task in joined:
        with pytest.raises(RuntimeError):
            await task

    blocked = asyncio.Event()

    async def never() -> str:
        await blocked.wait()
        return "unused"

    leader = asyncio.create_task(share.run("h", never))
    await asyncio.sleep(0)
    follower = asyncio.create_task(share.run("h", lambda: asyncio.sleep(0, result="fresh")))
    await asyncio.sleep(0)
    leader.cancel()
    with pytest.raises(asyncio.CancelledError):
        await leader
    assert await follower == "fresh"


@pytest.mark.asyncio
async def test_share_a_follower_cancelled_with_its_leader_stays_cancelled() -> None:
    started: list[str] = []
    blocked = asyncio.Event()

    async def read(who: str) -> str:
        started.append(who)
        await blocked.wait()
        return who

    share: InflightShare[str] = InflightShare()
    leader = asyncio.create_task(share.run("h", lambda: read("leader")))
    await asyncio.sleep(0)
    follower = asyncio.create_task(share.run("h", lambda: read("replacement")))
    await asyncio.sleep(0)
    # A relay teardown cancels both at once: the follower must not start a new read.
    leader.cancel()
    follower.cancel()
    for task in (leader, follower):
        with pytest.raises(asyncio.CancelledError):
            await task
    assert started == ["leader"]
    assert share._flights == {}
