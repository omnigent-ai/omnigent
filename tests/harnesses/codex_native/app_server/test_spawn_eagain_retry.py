"""Verify Codex app-server spawn retries transient ``EAGAIN`` errors."""

from __future__ import annotations

import errno
from pathlib import Path

import pytest

from omnigent.harnesses.codex_native import app_server


class _FakeProc:
    pid = 99999
    returncode = None

    class _EmptyStderr:
        async def read(self, _n: int = -1) -> bytes:
            return b""

    stderr = _EmptyStderr()


@pytest.mark.asyncio
async def test_spawn_app_server_retries_transient_eagain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Transient ``BlockingIOError(EAGAIN)`` on app-server spawn retries and succeeds."""
    spawn_attempts = 0

    class _FakeLock:
        path = tmp_path / "owner.lock"

        def close(self) -> None:
            return None

    async def _flaky_exec(*_args: object, **_kwargs: object) -> _FakeProc:
        nonlocal spawn_attempts
        spawn_attempts += 1
        if spawn_attempts == 1:
            raise BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable")
        return _FakeProc()

    monkeypatch.setattr(app_server, "acquire_codex_native_process_owner_lock", lambda: _FakeLock())
    monkeypatch.setattr(app_server, "register_codex_native_process", lambda **_kw: None)
    monkeypatch.setattr(app_server, "_process_group_id", lambda _p: 99999)
    monkeypatch.setattr(app_server, "_APP_SERVER_SPAWN_RETRY_DELAYS_S", (0.0, 0.0))
    monkeypatch.setattr(app_server.asyncio, "create_subprocess_exec", _flaky_exec)

    server = app_server.CodexNativeAppServer(
        socket_path=tmp_path / "codex.sock",
        codex_home=tmp_path / "codex-home",
        cwd=tmp_path,
        codex_path="/usr/bin/codex",
        env={},
        config_overrides=[],
        bridge_dir=tmp_path / "bridge",
    )
    await server._spawn_app_server_process("ws://127.0.0.1:0")
    if server.stderr_task is not None:
        server.stderr_task.cancel()

    assert spawn_attempts == 2
