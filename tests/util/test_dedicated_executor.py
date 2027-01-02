"""Blocking calls on a dedicated pool, apart from the loop's default executor."""

from __future__ import annotations

import asyncio
import contextvars
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest

from omnigent.util.dedicated_executor import DedicatedExecutor
from tests.budgets import budget

request_id: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="unset")


def _pool_threads(prefix: str) -> list[threading.Thread]:
    return [thread for thread in threading.enumerate() if thread.name.startswith(f"{prefix}_")]


async def test_runs_with_caller_context_on_its_own_threads_started_on_first_use() -> None:
    # A usable pool can silently lose diagnostics if its watchdog starts early or twice.
    watchdog_name = "omnigent-runner-pool-watchdog"
    watchdogs = {thread for thread in threading.enumerate() if thread.name == watchdog_name}
    executor = DedicatedExecutor(max_workers=1, thread_name_prefix="dedicated-test")
    # No worker exists until first use, so a process can still fork safely.
    assert _pool_threads("dedicated-test") == []
    assert (
        not {thread for thread in threading.enumerate() if thread.name == watchdog_name}
        - watchdogs
    )
    request_id.set("req-123")

    def observe() -> tuple[str, str]:
        return threading.current_thread().name, request_id.get()

    try:
        thread_name, seen_request_id = await executor.run(observe)
        assert thread_name == "dedicated-test_0"
        assert seen_request_id == "req-123"
        [watchdog] = {
            thread for thread in threading.enumerate() if thread.name == watchdog_name
        } - watchdogs
        assert watchdog.is_alive() and watchdog.daemon
        assert await executor.run(observe) == (thread_name, seen_request_id)
        assert {
            thread for thread in threading.enumerate() if thread.name == watchdog_name
        } - watchdogs == {watchdog}
    finally:
        executor.close(wait=True)


async def test_runs_while_the_default_executor_is_full() -> None:
    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
    release = threading.Event()
    default_job = asyncio.ensure_future(asyncio.to_thread(release.wait, budget(10)))
    executor = DedicatedExecutor(max_workers=1, thread_name_prefix="dedicated-busy-test")
    try:
        assert await asyncio.wait_for(executor.run(sum, [1, 2]), timeout=budget(2)) == 3
    finally:
        release.set()
        await default_job
        executor.close(wait=True)


async def test_rejected_call_does_not_run_after_the_pool_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executor = DedicatedExecutor(max_workers=1, thread_name_prefix="rejected-call-test")
    pool = executor._get_executor()
    calls: list[str] = []
    failure = RuntimeError("can't start new thread")
    try:
        with monkeypatch.context() as patch:
            patch.setattr(pool, "_adjust_thread_count", Mock(side_effect=failure))
            with pytest.raises(RuntimeError) as caught:
                await executor.run(calls.append, "rejected")
            assert caught.value is failure
        # Starting the first worker also drains the earlier queued work.
        await executor.run(calls.append, "accepted")
        assert calls == ["accepted"]
    finally:
        executor.close(wait=True)


async def test_close_releases_the_pool_without_starting_unused_workers() -> None:
    executor = DedicatedExecutor(max_workers=1, thread_name_prefix="dedicated-close-test")
    executor.close()
    assert executor._executor is None
    assert await executor.run(lambda: 1) == 1
    first = executor._executor
    executor.close(wait=True)
    assert first is not None and first._shutdown
    assert executor._executor is None
    assert await executor.run(lambda: 2) == 2
    assert executor._executor is not first
    executor.close(wait=True)
    assert _pool_threads("dedicated-close-test") == []

    entered, release = threading.Event(), threading.Event()

    def blocking() -> None:
        entered.set()
        assert release.wait(budget(10)), "Running call was not released"

    running = asyncio.create_task(executor.run(blocking))
    queued = None
    try:
        assert await asyncio.to_thread(entered.wait, budget(2))
        queued = asyncio.create_task(executor.run(lambda: pytest.fail("Queued call ran")))
        # The queue is populated before close, and the worker cannot finish yet.
        await asyncio.sleep(0)
        assert not queued.done()
        await asyncio.wait_for(asyncio.to_thread(executor.close), timeout=budget(2))
        assert not release.is_set() and not running.done()
        with pytest.raises(asyncio.CancelledError):
            await queued
        assert executor._executor is None
    finally:
        release.set()
        await running
        if queued is not None and not queued.done():
            queued.cancel()
            await asyncio.gather(queued, return_exceptions=True)
