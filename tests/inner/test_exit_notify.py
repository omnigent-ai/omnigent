"""Tests for :mod:`omnigent.inner._exit_notify` against real processes."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import textwrap
import time

import pytest

from omnigent.inner import _exit_notify
from omnigent.inner._exit_notify import ExitNotifier

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX exit notification")

_LINUX_ONLY = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="pidfd is Linux-only"
)


def _sleeper() -> subprocess.Popen[bytes]:
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])


def _open_or_skip(pid: int) -> ExitNotifier:
    """Open a notifier, skipping where the platform offers none (callers then poll)."""
    notifier = ExitNotifier.open(pid)
    if notifier is None:
        pytest.skip("no exit notification on this platform")
    return notifier


def test_fires_only_after_the_process_exits() -> None:
    proc = _sleeper()
    try:
        notifier = _open_or_skip(proc.pid)
        try:
            assert not notifier.exited()
            proc.terminate()
            # Not reaped yet: a zombie already counts as exited.
            deadline = time.monotonic() + 10
            while not notifier.exited():
                assert time.monotonic() < deadline, "exit was never reported"
                time.sleep(0.01)
            proc.wait(timeout=5)
            assert notifier.exited()
        finally:
            notifier.close()
    finally:
        proc.kill()
        proc.wait()


async def test_wait_returns_when_the_process_exits() -> None:
    proc = _sleeper()
    try:
        notifier = _open_or_skip(proc.pid)
        try:
            waiter = asyncio.ensure_future(notifier.wait())
            await asyncio.sleep(0.2)
            assert not waiter.done()
            proc.kill()
            await asyncio.wait_for(waiter, timeout=10)
            assert notifier.exited()
        finally:
            notifier.close()
    finally:
        proc.kill()
        proc.wait()


def test_a_process_already_gone_has_already_fired() -> None:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()  # reaped: the pid no longer names any process
    notifier = _open_or_skip(proc.pid)
    try:
        assert notifier.exited()
    finally:
        notifier.close()


def test_close_is_idempotent() -> None:
    proc = _sleeper()
    try:
        notifier = _open_or_skip(proc.pid)
        notifier.close()
        notifier.close()
    finally:
        proc.kill()
        proc.wait()


@_LINUX_ONLY
def test_raw_syscall_fallback_without_os_pidfd_open(monkeypatch: pytest.MonkeyPatch) -> None:
    """CPython builds that omit ``os.pidfd_open`` still get a pidfd via the syscall."""
    monkeypatch.delattr(os, "pidfd_open", raising=False)
    live = _sleeper()
    try:
        notifier = _open_or_skip(live.pid)
        try:
            assert not notifier.exited()
            live.kill()
            live.wait()
            assert notifier.exited()
        finally:
            notifier.close()
    finally:
        live.kill()
        live.wait()
    gone = subprocess.Popen([sys.executable, "-c", "pass"])
    gone.wait()
    with pytest.raises(ProcessLookupError):
        _exit_notify._pidfd_open(gone.pid)
    notifier = _open_or_skip(gone.pid)
    try:
        assert notifier.exited()
    finally:
        notifier.close()


def test_no_descriptor_left_gives_no_notifier_instead_of_raising() -> None:
    """Out of descriptors, open() returns None (callers poll) for live and gone pids alike."""
    script = textwrap.dedent(
        """
        import json, os, resource, subprocess, sys
        from omnigent.inner._exit_notify import ExitNotifier
        live = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        gone = subprocess.Popen([sys.executable, "-c", "pass"])
        gone.wait()
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        resource.setrlimit(resource.RLIMIT_NOFILE, (min(soft, 256), hard))
        held = []
        try:
            while True:
                held.append(os.open(os.devnull, os.O_RDONLY))
        except OSError:
            pass
        out = {}
        for name, pid in (("live", live.pid), ("gone", gone.pid)):
            try:
                out[name] = repr(ExitNotifier.open(pid))
            except BaseException as exc:
                out[name] = "raised " + type(exc).__name__
        for fd in held:
            os.close(fd)
        live.kill()
        live.wait()
        print(json.dumps(out))
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout.strip().splitlines()[-1])
    assert out == {"live": "None", "gone": "None"}, out


def test_reports_exit_on_a_descriptor_above_select_limit() -> None:
    """A busy daemon's notifier fd can exceed select()'s 1024 limit."""
    import resource  # POSIX-only; imported here so the module still collects elsewhere

    soft, _hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft < 1200:
        pytest.skip("needs an fd limit above 1200")
    filler: list[int] = []
    proc: subprocess.Popen[bytes] | None = None
    notifier: ExitNotifier | None = None
    try:
        filler = [os.open(os.devnull, os.O_RDONLY) for _ in range(1100)]
        proc = _sleeper()
        notifier = _open_or_skip(proc.pid)
        assert not notifier.exited()
        proc.kill()
        proc.wait()
        assert notifier.exited()
    finally:
        if notifier is not None:
            notifier.close()
        for fd in filler:
            os.close(fd)
        if proc is not None:
            proc.kill()
            proc.wait()
