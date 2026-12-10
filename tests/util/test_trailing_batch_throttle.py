"""A key's work runs inline when idle; what arrives meanwhile shares one rate-limited run."""

from __future__ import annotations

import asyncio
import itertools
import logging
import time

import pytest

from omnigent.util.trailing_batch_throttle import TrailingBatchThrottle
from tests.budgets import budget


class _Recorder:
    """Records inline and batch runs with their start times; runs can be gated."""

    def __init__(self) -> None:
        self.runs: list[tuple[str, list[str], float]] = []
        self.gate: asyncio.Event | None = None
        self.batches = asyncio.Queue[list[str]]()

    def inline(self, member: str):
        async def run() -> None:
            self.runs.append(("inline", [member], time.monotonic()))
            if self.gate is not None:
                await asyncio.wait_for(self.gate.wait(), timeout=budget(5))

        return run

    async def batch(self, members: list[str]) -> None:
        self.runs.append(("batch", members, time.monotonic()))
        await self.batches.put(members)

    async def next_batch(self) -> list[str]:
        return await asyncio.wait_for(self.batches.get(), timeout=budget(5))


# A run's interval counts from just before its inline work records its start, so a
# batch that wakes right at the deadline can measure a few microseconds short.
_SLACK_S = 0.001


def _throttle(min_interval_s: float = 0.2, multiple: float = 10.0, max_interval_s: float = 5.0):
    return TrailingBatchThrottle(
        min_interval_s=min_interval_s, duration_multiple=multiple, max_interval_s=max_interval_s
    )


async def test_a_lone_call_runs_inline() -> None:
    throttle, rec = _throttle(), _Recorder()

    assert await throttle.run_or_defer("tree", "a", rec.inline("a"), rec.batch) is True
    assert [(kind, members) for kind, members, _ in rec.runs] == [("inline", ["a"])]


async def test_calls_during_a_run_share_one_batch_after_the_interval() -> None:
    throttle, rec = _throttle(), _Recorder()
    rec.gate = asyncio.Event()
    first = asyncio.create_task(throttle.run_or_defer("tree", "a", rec.inline("a"), rec.batch))
    while not rec.runs:
        await asyncio.sleep(0)

    # Queued callers return at once, without waiting for the running call.
    for member in ("b", "c", "b", "a"):
        assert await throttle.run_or_defer("tree", member, rec.inline(member), rec.batch) is False
    rec.gate.set()
    assert await first is True

    assert await rec.next_batch() == ["b", "c", "a"]
    (_, _, inline_at), (_, _, batch_at) = rec.runs
    assert batch_at - inline_at >= 0.2 - _SLACK_S


async def test_calls_soon_after_a_run_are_deferred_until_the_interval() -> None:
    throttle, rec = _throttle(), _Recorder()
    await throttle.run_or_defer("tree", "a", rec.inline("a"), rec.batch)

    assert await throttle.run_or_defer("tree", "b", rec.inline("b"), rec.batch) is False
    assert await rec.next_batch() == ["b"]
    (_, _, inline_at), (_, _, batch_at) = rec.runs
    assert batch_at - inline_at >= 0.2 - _SLACK_S


async def test_the_interval_grows_with_the_last_runs_duration() -> None:
    throttle, rec = _throttle(min_interval_s=0.01, multiple=10.0), _Recorder()

    async def slow() -> None:
        rec.runs.append(("inline", ["a"], time.monotonic()))
        await asyncio.sleep(0.05)

    await throttle.run_or_defer("tree", "a", slow, rec.batch)
    await throttle.run_or_defer("tree", "b", rec.inline("b"), rec.batch)
    await rec.next_batch()
    (_, _, inline_at), (_, _, batch_at) = rec.runs
    # Ten times the 0.05 s run, far past the 0.01 s floor.
    assert batch_at - inline_at >= 0.5 - _SLACK_S


async def test_the_interval_is_capped() -> None:
    throttle, rec = (
        _throttle(min_interval_s=0.01, multiple=1000.0, max_interval_s=0.2),
        _Recorder(),
    )

    async def slow() -> None:
        rec.runs.append(("inline", ["a"], time.monotonic()))
        await asyncio.sleep(0.05)

    await throttle.run_or_defer("tree", "a", slow, rec.batch)
    await throttle.run_or_defer("tree", "b", rec.inline("b"), rec.batch)
    await rec.next_batch()
    (_, _, inline_at), (_, _, batch_at) = rec.runs
    assert 0.2 - _SLACK_S <= batch_at - inline_at < 2.0


async def test_members_queued_during_a_batch_get_another_batch() -> None:
    throttle, rec = _throttle(min_interval_s=0.05), _Recorder()
    batch_gate = asyncio.Event()

    async def gated_batch(members: list[str]) -> None:
        await rec.batch(members)
        if members == ["b"]:
            await asyncio.wait_for(batch_gate.wait(), timeout=budget(5))

    await throttle.run_or_defer("tree", "a", rec.inline("a"), gated_batch)
    await throttle.run_or_defer("tree", "b", rec.inline("b"), gated_batch)
    assert await rec.next_batch() == ["b"]
    assert await throttle.run_or_defer("tree", "c", rec.inline("c"), gated_batch) is False
    batch_gate.set()
    assert await rec.next_batch() == ["c"]


async def test_keys_are_independent() -> None:
    throttle, rec = _throttle(), _Recorder()

    assert await throttle.run_or_defer("one", "a", rec.inline("a"), rec.batch) is True
    assert await throttle.run_or_defer("two", "b", rec.inline("b"), rec.batch) is True


async def test_an_inline_failure_reaches_its_caller_and_frees_the_key() -> None:
    # No interval, so only a key left marked as running could defer the next call.
    throttle, rec = _throttle(min_interval_s=0.0, multiple=0.0), _Recorder()

    async def boom() -> None:
        raise RuntimeError("store down")

    with pytest.raises(RuntimeError, match="store down"):
        await throttle.run_or_defer("tree", "a", boom, rec.batch)
    assert await throttle.run_or_defer("tree", "b", rec.inline("b"), rec.batch) is True


async def test_a_failed_batch_is_logged_and_later_members_still_run(
    caplog: pytest.LogCaptureFixture,
) -> None:
    throttle, rec = _throttle(min_interval_s=0.05), _Recorder()
    failed = asyncio.Event()

    async def flaky_batch(members: list[str]) -> None:
        if members == ["b"]:
            failed.set()
            raise RuntimeError("store down")
        await rec.batch(members)

    await throttle.run_or_defer("tree", "a", rec.inline("a"), flaky_batch)
    with caplog.at_level(logging.WARNING, logger="omnigent.util.trailing_batch_throttle"):
        await throttle.run_or_defer("tree", "b", rec.inline("b"), flaky_batch)
        await asyncio.wait_for(failed.wait(), timeout=budget(5))
        await throttle.run_or_defer("tree", "c", rec.inline("c"), flaky_batch)
        assert await rec.next_batch() == ["c"]
    assert "Deferred batch for tree failed; dropped 1 member(s)" in caplog.text


async def test_the_batch_starts_through_the_callers_spawn() -> None:
    throttle, rec = _throttle(min_interval_s=0.05), _Recorder()
    spawned: list[str] = []

    def spawn(coroutine):
        spawned.append("trailer")
        return asyncio.get_running_loop().create_task(coroutine)

    await throttle.run_or_defer("tree", "a", rec.inline("a"), rec.batch, spawn)
    assert await throttle.run_or_defer("tree", "b", rec.inline("b"), rec.batch, spawn) is False
    assert await rec.next_batch() == ["b"]
    assert spawned == ["trailer"]


async def test_a_batch_cancelled_before_it_starts_does_not_wedge_the_key() -> None:
    throttle, rec = _throttle(min_interval_s=0.0, multiple=0.0), _Recorder()
    rec.gate = asyncio.Event()
    cancelled: list[asyncio.Task[None]] = []

    def spawn_then_cancel(coroutine):
        # A wrapper task cancelled before its first step never runs the
        # coroutine, so nothing inside it can clear the key's trailer.
        async def wrapper() -> None:
            await coroutine

        task = asyncio.get_running_loop().create_task(wrapper())
        task.cancel()
        coroutine.close()
        cancelled.append(task)
        return task

    first = asyncio.create_task(
        throttle.run_or_defer("tree", "a", rec.inline("a"), rec.batch, spawn_then_cancel)
    )
    while not rec.runs:
        await asyncio.sleep(0)
    await throttle.run_or_defer("tree", "b", rec.inline("b"), rec.batch, spawn_then_cancel)
    rec.gate.set()
    await first
    assert len(cancelled) == 1
    await asyncio.gather(*cancelled, return_exceptions=True)

    rec.gate = None
    # The key runs inline again, and "b", still queued, goes out with the next batch.
    assert await throttle.run_or_defer("tree", "c", rec.inline("c"), rec.batch) is True
    assert await rec.next_batch() == ["b"]


async def test_a_spawn_that_fails_leaves_members_for_the_next_caller(
    caplog: pytest.LogCaptureFixture,
) -> None:
    throttle, rec = _throttle(min_interval_s=0.2), _Recorder()
    spawns: list[str] = []

    def broken_spawn(coroutine):
        spawns.append("broken")
        raise RuntimeError("no background scope")

    await throttle.run_or_defer("tree", "a", rec.inline("a"), rec.batch)
    with caplog.at_level(logging.WARNING, logger="omnigent.util.trailing_batch_throttle"):
        assert (
            await throttle.run_or_defer("tree", "b", rec.inline("b"), rec.batch, broken_spawn)
            is False
        )
    assert spawns == ["broken"]
    assert "Could not start the deferred batch for tree" in caplog.text
    assert await throttle.run_or_defer("tree", "c", rec.inline("c"), rec.batch) is False
    assert await rec.next_batch() == ["b", "c"]


async def test_the_batch_task_keeps_the_batch_of_the_call_that_started_it() -> None:
    throttle, rec = _throttle(min_interval_s=0.2), _Recorder()
    later_batches: list[list[str]] = []

    async def later_batch(members: list[str]) -> None:
        later_batches.append(members)

    await throttle.run_or_defer("tree", "a", rec.inline("a"), rec.batch)
    # "b" starts the batch task with its own batch; "c" joins it with another.
    assert await throttle.run_or_defer("tree", "b", rec.inline("b"), rec.batch) is False
    assert await throttle.run_or_defer("tree", "c", rec.inline("c"), later_batch) is False
    assert await rec.next_batch() == ["b", "c"]
    assert later_batches == []


async def test_a_batch_takes_at_most_max_batch_members_and_keeps_the_rest_queued() -> None:
    throttle = TrailingBatchThrottle(
        min_interval_s=0.05, duration_multiple=10.0, max_interval_s=1.0, max_batch=2
    )
    rec = _Recorder()

    await throttle.run_or_defer("tree", "a", rec.inline("a"), rec.batch)
    for member in ("b", "c", "d", "e", "f"):
        assert await throttle.run_or_defer("tree", member, rec.inline(member), rec.batch) is False

    # Arrival order, never more than two per run, and no member lost.
    assert [await rec.next_batch() for _ in range(3)] == [["b", "c"], ["d", "e"], ["f"]]
    starts = [at for kind, _, at in rec.runs if kind == "batch"]
    assert all(later - earlier >= 0.05 - _SLACK_S for earlier, later in itertools.pairwise(starts))
