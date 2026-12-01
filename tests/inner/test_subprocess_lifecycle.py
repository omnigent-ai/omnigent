"""Regression tests for bounded subprocess cleanup."""

from __future__ import annotations

import asyncio
import errno
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from omnigent.inner import _subprocess_lifecycle as lifecycle
from omnigent.inner._subprocess_lifecycle import (
    retry_process_start,
    subprocess_exited,
    terminate_direct_subprocess,
    terminate_subprocess,
)


@pytest.mark.parametrize("error_number", [errno.EAGAIN, errno.ENOMEM, errno.EMFILE, errno.ENFILE])
async def test_process_creation_recovers_from_refused_allocation(
    monkeypatch: pytest.MonkeyPatch, error_number: int
) -> None:
    monkeypatch.setattr(lifecycle, "_PROCESS_START_RETRY_DELAYS_S", (0, 0))
    process = Mock(returncode=0)
    start = AsyncMock(side_effect=[OSError(error_number, "resource pressure"), process])

    assert await retry_process_start(start) is process
    assert start.await_count == 2
    process.communicate.assert_not_called()


@pytest.mark.parametrize("error_number", [errno.ENOENT, errno.EACCES, errno.EINVAL])
async def test_process_creation_keeps_permanent_failures(error_number: int) -> None:
    failure = OSError(error_number, "permanent failure")
    start = AsyncMock(side_effect=failure)

    with pytest.raises(OSError) as caught:
        await retry_process_start(start)

    assert caught.value is failure
    start.assert_awaited_once()


async def test_process_creation_exhaustion_preserves_the_last_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(lifecycle, "_PROCESS_START_RETRY_DELAYS_S", (0, 0))
    failures = [OSError(errno.EAGAIN, f"refusal {index}") for index in range(3)]
    start = AsyncMock(side_effect=failures)

    with pytest.raises(OSError) as caught:
        await retry_process_start(start)

    assert caught.value is failures[-1]
    assert start.await_count == 3


async def test_process_creation_backoff_is_cancellable(monkeypatch: pytest.MonkeyPatch) -> None:
    backing_off = asyncio.Event()

    async def wait_for_retry(_delay: float) -> None:
        backing_off.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(lifecycle, "asyncio", SimpleNamespace(sleep=wait_for_retry))
    start = AsyncMock(side_effect=OSError(errno.EAGAIN, "resource pressure"))
    task = asyncio.create_task(retry_process_start(start))
    try:
        await asyncio.wait_for(backing_off.wait(), timeout=1)
    finally:
        task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    start.assert_awaited_once()


class _NeverReapedProcess:
    pid = 43210
    returncode = None

    async def wait(self) -> int:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")


async def test_exit_check_does_not_wait_after_exit() -> None:
    proc = Mock(returncode=1)
    assert await subprocess_exited(proc)
    proc.wait.assert_not_called()


async def test_exit_check_allows_delayed_child_notification() -> None:
    proc = Mock(returncode=None)

    async def notify_exit():
        await asyncio.sleep(0)
        proc.returncode = 1
        return 1

    proc.wait = notify_exit
    assert await subprocess_exited(proc)


async def test_exit_check_does_not_hang_on_a_live_child() -> None:
    proc = _NeverReapedProcess()
    assert not await asyncio.wait_for(subprocess_exited(proc, timeout=0.01), timeout=1)


async def test_final_wait_after_kill_is_bounded() -> None:
    proc = _NeverReapedProcess()
    terminate = Mock()
    kill = Mock()

    reaped = await asyncio.wait_for(
        terminate_subprocess(
            proc,
            terminate_timeout=0.01,
            kill_timeout=0.01,
            label="test child",
            terminate_tree=terminate,
            kill_tree=kill,
        ),
        timeout=0.2,
    )

    assert not reaped
    terminate.assert_called_once_with(proc)
    kill.assert_called_once_with(proc)


async def test_direct_cleanup_never_signals_a_process_group() -> None:
    class _AttachProcess:
        pid = 43211
        returncode = None

        def __init__(self) -> None:
            self.terminate_calls = 0
            self.kill_calls = 0
            self.wait_calls = 0

        def terminate(self) -> None:
            self.terminate_calls += 1

        def kill(self) -> None:
            self.kill_calls += 1
            self.returncode = -9

        async def wait(self) -> int:
            self.wait_calls += 1
            if self.returncode is None:
                await asyncio.Event().wait()
            return self.returncode

    proc = _AttachProcess()

    assert await terminate_direct_subprocess(proc, terminate_timeout=0.01, kill_timeout=0.01)
    assert proc.terminate_calls == 1
    assert proc.kill_calls == 1
    assert proc.wait_calls == 2
