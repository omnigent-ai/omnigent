"""Session close stops codex's stdio MCP servers before codex itself.

Codex's own shutdown signals each MCP server's process group, then waits out a 2 s
grace while the exited child is unreaped. A session close therefore stops those groups
first and waits, bounded, until codex has reaped them. These tests drive real processes:
a stand-in "codex" that runs children in their own process groups.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import subprocess
import sys
import textwrap
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from unittest.mock import AsyncMock

import psutil
import pytest

from omnigent.harnesses.codex_native import app_server
from omnigent.harnesses.codex_native.app_server import CodexNativeAppServer

pytestmark = pytest.mark.skipif(os.name != "posix", reason="process groups are POSIX-only")

_LISTEN = "ws://127.0.0.1:1"
# Like codex: each child leads its own process group. With "reaps", the parent reaps
# them on SIGCHLD as codex does once a server exits before shutdown.
_FAKE_CODEX = textwrap.dedent(
    """
    import os, signal, subprocess, sys, time
    mode, count = sys.argv[1], int(sys.argv[2])
    sleeper = [sys.executable, "-c", "import time; time.sleep(120)"]
    leaders = [subprocess.Popen(sleeper, process_group=0) for _ in range(count)]
    in_own_group = subprocess.Popen(sleeper)
    if mode == "reaps":
        def reap(*_):
            while True:
                try:
                    if os.waitpid(-1, os.WNOHANG)[0] == 0:
                        return
                except ChildProcessError:
                    return
        signal.signal(signal.SIGCHLD, reap)
    print(" ".join(str(p.pid) for p in leaders), in_own_group.pid, flush=True)
    while True:
        time.sleep(0.05)
    """
)


@pytest.fixture
def spawn(
    tmp_path: Path,
) -> Iterator[Callable[[str, int], tuple[subprocess.Popen[str], list[int], int]]]:
    started: list[subprocess.Popen[str]] = []

    def _spawn(mode: str, count: int) -> tuple[subprocess.Popen[str], list[int], int]:
        script = tmp_path / "fake_codex.py"
        script.write_text(_FAKE_CODEX)
        proc = subprocess.Popen(
            [sys.executable, str(script), mode, str(count), "app-server", "--listen", _LISTEN],
            stdout=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        started.append(proc)
        assert proc.stdout is not None
        *leaders, same_group = (int(pid) for pid in proc.stdout.readline().split())
        return proc, leaders, same_group

    yield _spawn
    for proc in started:
        with contextlib.suppress(psutil.Error, OSError):
            for child in psutil.Process(proc.pid).children(recursive=True):
                with contextlib.suppress(OSError):
                    os.killpg(child.pid, signal.SIGKILL)
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=10)


def _alive(pid: int) -> bool:
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


async def test_close_path_stops_codex_mcp_groups_and_spares_other_groups(spawn) -> None:
    proc, leaders, same_group = spawn("reaps", 2)
    unrelated = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)"], start_new_session=True
    )
    try:
        started = time.monotonic()
        await app_server._stop_codex_mcp_servers(proc.pid, _LISTEN)
        elapsed = time.monotonic() - started
        # Both MCP groups were signalled and reaped by "codex" well inside the bound.
        assert elapsed < app_server._MCP_PRESTOP_TIMEOUT_SECONDS
        assert not any(psutil.pid_exists(pid) for pid in leaders)
        # Codex itself, a child in codex's own group, and an unrelated group live on.
        assert _alive(proc.pid)
        assert _alive(same_group)
        assert unrelated.poll() is None
    finally:
        unrelated.kill()
        unrelated.wait(timeout=10)


async def test_close_path_falls_back_when_codex_never_reaps(spawn) -> None:
    proc, leaders, _same_group = spawn("never-reaps", 2)
    started = time.monotonic()
    await app_server._stop_codex_mcp_servers(proc.pid, _LISTEN)
    elapsed = time.monotonic() - started
    # The servers exited but stayed unreaped: the wait gives up at its bound.
    assert app_server._MCP_PRESTOP_TIMEOUT_SECONDS <= elapsed < 2.0
    assert all(not _alive(pid) for pid in leaders)
    assert _alive(proc.pid)


@pytest.mark.parametrize("failure", ["no-process-groups", "process-listing-denied"])
async def test_close_path_skips_cleanly_without_discovery(
    spawn, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    proc, leaders, _same_group = spawn("reaps", 1)

    def _denied(*_args: object, **_kwargs: object) -> None:
        raise psutil.AccessDenied(proc.pid)

    with monkeypatch.context() as patch:
        if failure == "no-process-groups":
            patch.setattr(app_server, "IS_POSIX", False)
        else:
            patch.setattr(psutil.Process, "children", _denied)
        started = time.monotonic()
        await app_server._stop_codex_mcp_servers(proc.pid, _LISTEN)
        assert time.monotonic() - started < 0.5
    assert all(_alive(pid) for pid in leaders)


async def test_close_path_keeps_its_bound_when_discovery_is_slow(
    spawn, monkeypatch: pytest.MonkeyPatch
) -> None:
    proc, leaders, _same_group = spawn("reaps", 1)
    listing = psutil.Process.children

    def _slow_children(self: psutil.Process, *args: object, **kwargs: object) -> object:
        time.sleep(app_server._MCP_PRESTOP_TIMEOUT_SECONDS + 0.5)
        return listing(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(psutil.Process, "children", _slow_children)
        started = time.monotonic()
        await app_server._stop_codex_mcp_servers(proc.pid, _LISTEN)
        elapsed = time.monotonic() - started
    # Gives up at the bound without signalling; codex's own shutdown then runs.
    assert app_server._MCP_PRESTOP_TIMEOUT_SECONDS <= elapsed < 1.4
    assert all(_alive(pid) for pid in leaders)


def test_group_is_not_signalled_once_its_leader_left_codex(
    spawn, monkeypatch: pytest.MonkeyPatch
) -> None:
    proc, leaders, _same_group = spawn("reaps", 1)
    sent: list[int] = []
    leader = psutil.Process(leaders[0])
    with monkeypatch.context() as patch:
        patch.setattr(app_server.os, "killpg", lambda pgid, _sig: sent.append(pgid))
        # A leader re-parented (or a reused pid) since discovery is no longer codex's child.
        assert not app_server._signal_codex_child_group(leader, {proc.pid + 100_000})
        assert app_server._signal_codex_child_group(leader, {proc.pid})
    assert sent == [leaders[0]]


async def test_close_still_signals_codex_when_the_prestop_is_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    terminated: list[int] = []

    entered = asyncio.Event()

    async def _hangs(_pid: int, _listen: str) -> None:
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(app_server, "_stop_codex_mcp_servers", _hangs)
    monkeypatch.setattr(
        app_server, "_terminate_process_tree", lambda proc: terminated.append(proc.pid)
    )
    server = CodexNativeAppServer(
        codex_path="codex",
        socket_path=tmp_path / "codex.sock",
        codex_home=tmp_path / "codex-home",
        env={},
        config_overrides=[],
        cwd=tmp_path,
        bridge_dir=tmp_path / "bridge",
    )
    proc = AsyncMock()
    proc.returncode = None
    proc.pid = 4242
    server.proc = proc
    server.stop_mcp_servers_on_close = True
    closing = asyncio.create_task(server.close())
    await asyncio.wait_for(entered.wait(), timeout=5)
    closing.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await closing
    assert terminated == [4242]


@pytest.mark.parametrize("session_close", [True, False])
async def test_only_a_session_close_stops_mcp_servers_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, session_close: bool
) -> None:
    calls: list[str] = []

    async def _prestop(pid: int, listen: str) -> None:
        calls.append(f"prestop {pid} {listen}")

    monkeypatch.setattr(app_server, "_stop_codex_mcp_servers", _prestop)
    monkeypatch.setattr(app_server, "_terminate_process_tree", lambda _proc: calls.append("term"))
    server = CodexNativeAppServer(
        codex_path="codex",
        socket_path=tmp_path / "codex.sock",
        codex_home=tmp_path / "codex-home",
        env={},
        config_overrides=[],
        cwd=tmp_path,
        bridge_dir=tmp_path / "bridge",
    )
    proc = AsyncMock()
    proc.returncode = None
    proc.pid = 4242
    server.proc = proc
    server.stop_mcp_servers_on_close = session_close
    await asyncio.wait_for(server.close(), timeout=5)
    expected = [f"prestop 4242 unix://{tmp_path / 'codex.sock'}", "term"]
    assert calls == (expected if session_close else ["term"])
