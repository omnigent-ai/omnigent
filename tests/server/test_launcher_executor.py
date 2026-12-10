"""Dedicated-executor dispatch for sandbox-launcher lifecycle calls."""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import threading
import time

import pytest

from omnigent.server import launcher_executor
from omnigent.server.launcher_executor import MAX_LAUNCHER_WORKERS, run_launcher_call

_WORK: contextvars.ContextVar[str | None] = contextvars.ContextVar("test_workspace", default=None)


class _RecordingExecutor(concurrent.futures.ThreadPoolExecutor):
    """Loop default-executor stand-in that records every submit."""

    def __init__(self) -> None:
        super().__init__(max_workers=1, thread_name_prefix="sentinel-default")
        self.submitted: list[object] = []

    def submit(self, fn, /, *args, **kwargs):  # type: ignore[override]
        self.submitted.append(fn)
        return super().submit(fn, *args, **kwargs)


def _thread_name() -> str:
    return threading.current_thread().name


async def _drive_default_executor_isolation() -> None:
    loop = asyncio.get_running_loop()
    executor = _RecordingExecutor()
    loop.set_default_executor(executor)
    try:
        # The sentinel works: a plain to_thread call really lands on the loop's
        # default executor, on one of its own threads.
        assert (await asyncio.to_thread(_thread_name)).startswith("sentinel-default")
        assert executor.submitted, "sentinel default executor was never used"
        # A launcher call bypasses the default executor and runs on the
        # dedicated pool, under that pool's thread-name prefix.
        assert (await run_launcher_call(_thread_name)).startswith("sandbox-launcher")
        assert len(executor.submitted) == 1, (
            "run_launcher_call must not touch the default executor"
        )
    finally:
        executor.shutdown(wait=True)


def test_launcher_calls_skip_the_default_executor() -> None:
    asyncio.run(_drive_default_executor_isolation())


def test_contextvars_reach_the_launcher_thread() -> None:
    async def drive() -> tuple[str | None, str]:
        token = _WORK.set("ws-77")
        try:
            return await run_launcher_call(lambda: (_WORK.get(), _thread_name()))
        finally:
            _WORK.reset(token)

    seen, thread = asyncio.run(drive())
    assert seen == "ws-77"
    assert thread.startswith("sandbox-launcher")


def test_arguments_and_exceptions_propagate() -> None:
    def combine(a: str, *, b: str) -> str:
        return a + b

    def boom() -> None:
        raise RuntimeError("provider refused")

    async def drive() -> None:
        assert await run_launcher_call(combine, "pro", b="vision") == "provision"
        await run_launcher_call(boom)

    with pytest.raises(RuntimeError, match="provider refused"):
        asyncio.run(drive())


def test_cancelling_the_awaiter_leaves_the_call_running() -> None:
    started = threading.Event()
    finished = threading.Event()

    def slow_provision() -> str:
        started.set()
        time.sleep(0.25)
        finished.set()
        return "env-done"

    async def drive() -> None:
        task = asyncio.ensure_future(run_launcher_call(slow_provision))
        while not started.is_set():
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(drive())
    # The thread call runs to completion, exactly as asyncio.to_thread's would.
    assert finished.wait(timeout=5.0)


def test_pool_matches_the_default_executors_concurrency_cap() -> None:
    # asyncio's default executor is min(32, cpu + 4) workers, so a smaller
    # dedicated pool would throttle launches that interleave today.
    assert MAX_LAUNCHER_WORKERS >= 32
    assert launcher_executor._executor._max_workers == MAX_LAUNCHER_WORKERS
