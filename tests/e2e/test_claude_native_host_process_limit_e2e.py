"""E2E: a Claude terminal killed by the host's process limit says so.

The failure mode this guards: a host runs many agent sessions, each with its own
MCP servers, hooks and tool commands. They all share the host's process and thread
limit (``ulimit -u`` or a cgroup's ``pids.max``). At the limit, every fork,
``posix_spawn`` and thread start fails with ``EAGAIN``: Claude Code's hooks and MCP
servers stop starting, and Claude Code aborts once it cannot start a thread. The
runner reported that as the generic "Required terminal exited unexpectedly; the
session runtime is no longer available", which hides both the cause and the fix.

This drives the real runner: a real ``tmux`` pane launched as the session's
required ``claude`` terminal through ``SessionResourceRegistry``, the real idle
watcher and exit handling, and the ``session.status`` the runner publishes to the
server. Only Claude Code is a stand-in: a small program that hits a real kernel
process limit (it lowers its own ``RLIMIT_NPROC``), gets the kernel's ``EAGAIN``
when it starts a hook and a thread, then aborts with a real ``SIGABRT``.

- ``test_terminal_that_hit_the_process_limit_reports_it``: the pane shows the
  spawn failures. The failure must name the process limit.
- ``test_runner_refused_processes_before_a_silent_crash``: the pane shows nothing
  useful, but the runner itself was refused a process (a real ``EAGAIN`` from
  the kernel on its own tmux probe) just before the crash. The failure must name
  the process limit too.

Runs with no LLM, no ``claude`` binary and no server; only ``tmux``::

    pytest tests/e2e/test_claude_native_host_process_limit_e2e.py -v
"""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

import omnigent.inner.terminal as terminal_mod
from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec, TerminalEnvSpec
from omnigent.runner import create_runner_app
from omnigent.runner.resource_registry import SessionResourceRegistry
from omnigent.terminals import TerminalRegistry
from tests._helpers.polling import poll_until_async

# The stdlib resource module is POSIX-only; skip the whole module where it is absent.
resource = pytest.importorskip("resource", reason="requires POSIX process limits")

pytestmark = [
    pytest.mark.skipif(shutil.which("tmux") is None, reason="requires tmux on PATH"),
    pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX process limits"),
    # Root ignores RLIMIT_NPROC, so the kernel would never refuse the stand-in.
    pytest.mark.skipif(
        hasattr(os, "geteuid") and os.geteuid() == 0, reason="root bypasses limits"
    ),
]

_TIMEOUT_S = 20.0
_TITLE = "The host ran out of processes"

# Stand-in for Claude Code. It shows a prompt, waits for the test's go signal,
# then (in "starved" mode) drops its process limit to zero so the kernel refuses
# every new process and thread, reports those refusals the way Claude Code's hook
# and MCP errors do, and aborts. In "silent" mode it only aborts.
_FAKE_CLAUDE = """\
import os, resource, subprocess, sys, threading, time
from pathlib import Path

go, mode = Path(sys.argv[1]), sys.argv[2]
print("Claude Code (stand-in) ready", flush=True)
print("\\u276f ", flush=True)
while not go.exists():
    time.sleep(0.05)
if mode == "starved":
    hard = resource.getrlimit(resource.RLIMIT_NPROC)[1]
    resource.setrlimit(resource.RLIMIT_NPROC, (0, hard))
    try:
        subprocess.run(["/bin/sh", "-c", "true"], check=False)
    except OSError as exc:
        print(f"PreToolUse:Bash hook error: {exc}", flush=True)
    try:
        threading.Thread(target=lambda: None).start()
    except RuntimeError as exc:
        print(f"Error: {exc}", flush=True)
time.sleep(0.5)
os.abort()
"""


@asynccontextmanager
async def _claude_session(
    work: Path, mode: str
) -> AsyncIterator[tuple[asyncio.Queue[dict[str, Any]], Any, Path]]:
    """Launch the stand-in as a session's required ``claude`` terminal on a real runner.

    :param work: Short private directory for the pane, script and go file.
    :param mode: ``"starved"`` or ``"silent"``, see :data:`_FAKE_CLAUDE`.
    :returns: The runner's event queue for the session, the live terminal, and the
        go file that makes the stand-in proceed.
    """
    script = work / "fake_claude.py"
    script.write_text(_FAKE_CLAUDE, encoding="utf-8")
    go = work / "go"
    terminals = TerminalRegistry()
    resources = SessionResourceRegistry(terminal_registry=terminals)
    session_id = f"process-limit-{mode}"
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={})),
        base_url="http://server",
    ) as server_client:
        app = create_runner_app(
            server_client=server_client, terminal_registry=terminals, resource_registry=resources
        )
        events: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        app.state.session_event_queues[session_id] = events
        try:
            await resources.launch_required_terminal(
                session_id,
                "claude",
                "main",
                TerminalEnvSpec(
                    command=sys.executable,
                    args=[str(script), str(go), mode],
                    keep_alive_after_exit=True,
                    os_env=OSEnvSpec(
                        type="caller_process",
                        cwd=str(work),
                        sandbox=OSEnvSandboxSpec(type="none"),
                    ),
                ),
            )
            terminal = terminals.get(session_id, "claude", "main")
            assert terminal is not None
            await poll_until_async(
                lambda: "ready" in (terminal.last_pane_text() or ""), timeout_s=_TIMEOUT_S
            )
            yield events, terminal, go
        finally:
            await resources.cleanup_session(session_id)
            app.state.session_event_queues.pop(session_id, None)


async def _failed_status(events: asyncio.Queue[dict[str, Any]]) -> dict[str, Any]:
    """The first ``session.status`` the runner publishes; it must be a failure."""
    async with asyncio.timeout(_TIMEOUT_S):
        while True:
            event = await events.get()
            if event.get("type") == "session.status":
                assert event.get("status") == "failed", event
                return event["error"]


@pytest.fixture
def work() -> Any:
    # Short paths keep the tmux socket under the macOS Unix socket path limit.
    with tempfile.TemporaryDirectory(prefix="og-nproc-", dir="/tmp") as directory:
        yield Path(directory)


@pytest.fixture(autouse=True)
def _fast_watcher(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(terminal_mod, "_IDLE_POLL_INTERVAL_SECONDS", 0.05)


@pytest.mark.asyncio
async def test_terminal_that_hit_the_process_limit_reports_it(work: Path) -> None:
    async with _claude_session(work, "starved") as (events, terminal, go):
        go.touch()
        error = await _failed_status(events)
        pane = terminal.last_pane_text() or ""

    # The stand-in really was refused by the kernel, and really aborted.
    assert "Resource temporarily unavailable" in pane, pane
    assert error["code"] == "required_terminal_exited"
    assert error.get("title") == _TITLE, error["message"]
    assert "limit on processes and threads" in error["message"]
    assert "Terminal diagnostics:" in error["message"]


@pytest.mark.asyncio
async def test_runner_refused_processes_before_a_silent_crash(work: Path) -> None:
    async with _claude_session(work, "silent") as (events, terminal, go):
        # Bring this process to its process limit for one probe: the kernel refuses
        # the runner's own tmux liveness probe with EAGAIN, as on a host at its limit.
        soft, hard = resource.getrlimit(resource.RLIMIT_NPROC)
        resource.setrlimit(resource.RLIMIT_NPROC, (0, hard))
        try:
            assert await terminal.is_alive()
        finally:
            resource.setrlimit(resource.RLIMIT_NPROC, (soft, hard))
        go.touch()
        error = await _failed_status(events)
        pane = terminal.last_pane_text() or ""

    assert "Resource temporarily unavailable" not in pane, pane
    assert error["code"] == "required_terminal_exited"
    assert error.get("title") == _TITLE, error["message"]
