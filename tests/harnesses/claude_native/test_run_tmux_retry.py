"""Verify ``claude_native.bridge._run_tmux`` retries transient failures on idempotent ops."""

from __future__ import annotations

import errno
import subprocess

import pytest

from omnigent.harnesses.claude_native import bridge


def test_run_tmux_retries_idempotent_operation_on_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An idempotent tmux op like ``load-buffer`` retries once on transient timeout."""
    monkeypatch.setattr(bridge, "_TMUX_TRANSIENT_RETRY_DELAY_S", 0.0)
    calls = 0

    def _flaky_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=10.0)
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", _flaky_run)

    bridge._run_tmux("/tmp/test.sock", "load-buffer", "-b", "b0", "/tmp/msg.txt")
    assert calls == 2


def test_run_tmux_retries_idempotent_operation_on_eagain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An idempotent tmux op retries once on transient ``EAGAIN``."""
    monkeypatch.setattr(bridge, "_TMUX_TRANSIENT_RETRY_DELAY_S", 0.0)
    calls = 0

    def _flaky_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable")
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", _flaky_run)

    bridge._run_tmux("/tmp/test.sock", "resize-window", "-t", "main", "-x", "120", "-y", "40")
    assert calls == 2


def test_run_tmux_does_not_retry_send_keys_on_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-idempotent ``send-keys`` is never retried so keystrokes cannot be duplicated."""
    monkeypatch.setattr(bridge, "_TMUX_TRANSIENT_RETRY_DELAY_S", 0.0)
    calls = 0

    def _timeout_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        nonlocal calls
        calls += 1
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=10.0)

    monkeypatch.setattr(subprocess, "run", _timeout_run)

    with pytest.raises(RuntimeError, match="timed out"):
        bridge._run_tmux("/tmp/test.sock", "send-keys", "-t", "main", "Enter")
    assert calls == 1
