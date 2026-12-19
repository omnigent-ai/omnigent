"""Tests for :mod:`omnigent.inner._exit_notify` against real processes."""

from __future__ import annotations

import asyncio
import os
import resource
import subprocess
import sys
import time

import pytest

from omnigent.inner._exit_notify import ExitNotifier

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX exit notification")


def _sleeper() -> subprocess.Popen[bytes]:
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])


def test_fires_only_after_the_process_exits() -> None:
    proc = _sleeper()
    notifier = ExitNotifier.open(proc.pid)
    assert notifier is not None
    try:
        assert not notifier.exited()
        proc.terminate()
        # Not reaped yet: a zombie already counts as exited.
        deadline = time.monotonic() + 10
        while not notifier.exited():
            assert time.monotonic() < deadline, "exit was never reported"
            time.sleep(0.01)
        assert proc.poll() is not None or proc.wait(timeout=5) is not None
        assert notifier.exited()
    finally:
        notifier.close()
        proc.kill()
        proc.wait()


async def test_wait_returns_when_the_process_exits() -> None:
    proc = _sleeper()
    notifier = ExitNotifier.open(proc.pid)
    assert notifier is not None
    try:
        waiter = asyncio.ensure_future(notifier.wait())
        await asyncio.sleep(0.2)
        assert not waiter.done()
        proc.kill()
        await asyncio.wait_for(waiter, timeout=10)
        assert notifier.exited()
    finally:
        notifier.close()
        proc.wait()


def test_a_process_already_gone_has_already_fired() -> None:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()  # reaped: the pid no longer names any process
    notifier = ExitNotifier.open(proc.pid)
    assert notifier is not None
    try:
        assert notifier.exited()
    finally:
        notifier.close()


def test_close_is_idempotent() -> None:
    proc = _sleeper()
    notifier = ExitNotifier.open(proc.pid)
    assert notifier is not None
    notifier.close()
    notifier.close()
    proc.kill()
    proc.wait()


def test_reports_exit_on_a_descriptor_above_select_limit() -> None:
    """A busy daemon's notifier fd can exceed select()'s 1024 limit."""
    soft, _hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft < 1200:
        pytest.skip("needs an fd limit above 1200")
    filler = [os.open(os.devnull, os.O_RDONLY) for _ in range(1100)]
    proc = _sleeper()
    notifier = ExitNotifier.open(proc.pid)
    try:
        assert notifier is not None
        assert not notifier.exited()
        proc.kill()
        proc.wait()
        assert notifier.exited()
    finally:
        if notifier is not None:
            notifier.close()
        for fd in filler:
            os.close(fd)
        proc.kill()
        proc.wait()
