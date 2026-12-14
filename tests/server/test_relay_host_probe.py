"""Shared reads behind the relay host-offline probe."""

from __future__ import annotations

import asyncio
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


@pytest.mark.asyncio
async def test_batch_scopes_never_share_a_call_and_cap_its_size() -> None:
    read = _GatedRead()
    read.release.set()
    batch = InflightBatch(read, max_batch=2)
    results = await asyncio.gather(
        *(batch.get("ws-1", item) for item in "pqrs"), batch.get("ws-2", "p")
    )
    assert results == ["row-p", "row-q", "row-r", "row-s", "row-p"]
    assert all(len(call) <= 2 for call in read.calls)
    assert sorted(item for call in read.calls for item in call) == sorted("ppqrs")


@pytest.mark.asyncio
async def test_batch_failure_reaches_each_waiter_of_that_call() -> None:
    read = _GatedRead()
    read.fail = RuntimeError("store unavailable")
    batch = InflightBatch(read)
    first = asyncio.create_task(batch.get("ws", "a"))
    await _started(read)
    joined = asyncio.create_task(batch.get("ws", "b"))
    await asyncio.sleep(0)
    read.release.set()
    with pytest.raises(RuntimeError):
        await first
    with pytest.raises(RuntimeError):
        await joined  # its own call failed the same way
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
async def test_share_runs_one_call_per_key_while_in_flight_only() -> None:
    calls: list[str] = []
    gate = asyncio.Event()

    async def read(key: str) -> str:
        calls.append(key)
        await gate.wait()
        return f"host-{key}"

    share: InflightShare[str] = InflightShare()
    pending = [asyncio.create_task(share.run(k, lambda k=k: read(k))) for k in "aab"]
    await asyncio.sleep(0)
    gate.set()
    assert await asyncio.gather(*pending) == ["host-a", "host-a", "host-b"]
    assert calls == ["a", "b"]
    # A finished result is never reused: the next caller reads again.
    assert await share.run("a", lambda: read("a")) == "host-a"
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
