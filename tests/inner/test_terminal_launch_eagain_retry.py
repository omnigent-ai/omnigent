"""Verify ``TerminalInstance.launch`` retries transient ``EAGAIN`` spawn failures."""

from __future__ import annotations

import errno
from pathlib import Path

import pytest

from omnigent.inner import terminal as terminal_mod
from omnigent.inner.terminal import TerminalInstance


class _OkProc:
    returncode = 0

    async def communicate(self) -> tuple[bytes, bytes]:
        return b"", b""


@pytest.mark.asyncio
async def test_terminal_launch_retries_transient_eagain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Transient ``BlockingIOError(EAGAIN)`` during ``tmux new-session`` retries and succeeds."""
    attempts = 0

    async def _flaky_exec(*_args: object, **_kwargs: object) -> _OkProc:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable")
        return _OkProc()

    monkeypatch.setattr(terminal_mod, "tmux_unavailable_reason", lambda: None)
    monkeypatch.setattr(terminal_mod, "_TERMINAL_LAUNCH_RETRY_DELAYS_S", (0.0, 0.0))
    monkeypatch.setattr(terminal_mod.asyncio, "create_subprocess_exec", _flaky_exec)

    private_dir = tmp_path / "term"
    private_dir.mkdir()
    instance = TerminalInstance(
        name="main",
        session_key="s1",
        socket_path=private_dir / "tmux.sock",
        private_dir=private_dir,
        command="bash",
    )
    await instance.launch(cwd=tmp_path)

    assert attempts == 2
    assert instance.running is True
