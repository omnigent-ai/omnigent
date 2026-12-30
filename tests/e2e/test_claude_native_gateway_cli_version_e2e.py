"""E2E: a gateway launch that fails its Databricks CLI version check says so.

The failure mode this guards: Claude Code is configured to start through the
Databricks gateway launcher, which runs ``databricks --version`` with a short
timeout before it starts Claude Code. On a busy host that check times out, the
launcher prints "Could not parse Databricks CLI version", and exits 1 before
Claude Code ever runs. The runner reported that as the generic
``required_terminal_exited``, which hides the cause; the failure must carry
``gateway_cli_version_check_failed`` with a host fault category.

This drives the real runner: a real ``tmux`` pane launched as the session's
required ``claude`` terminal through ``SessionResourceRegistry``, the real idle
watcher and exit handling, the ``session.status`` the runner publishes, and its
``required_terminal_exited`` log row. Only the launcher is a stand-in: a small
program that runs a real ``databricks --version`` subprocess (a stand-in CLI
that does not answer in time), hits a real timeout, and exits the way the
gateway launcher does.

Runs with no LLM, no ``claude`` or ``databricks`` binary and no server; only ``tmux``::

    pytest tests/e2e/test_claude_native_gateway_cli_version_e2e.py -v
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

import omnigent.inner.terminal as terminal_mod
from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec, TerminalEnvSpec
from omnigent.runner import create_runner_app
from omnigent.runner.resource_registry import SessionResourceRegistry
from omnigent.terminals import TerminalRegistry

pytestmark = [
    pytest.mark.skipif(shutil.which("tmux") is None, reason="requires tmux on PATH"),
    pytest.mark.skipif(sys.platform == "win32", reason="requires a POSIX shell CLI"),
]

_TIMEOUT_S = 20.0

# A Databricks CLI on a host too busy to answer the launcher's version check in time.
_SLOW_DATABRICKS = "#!/bin/sh\nsleep 30\necho 'Databricks CLI v1.32.0'\n"

# Stand-in for the gateway launcher: its setup lines, the version check, then its
# error and exit banner, in the order a real launch prints them.
_FAKE_LAUNCHER = """\
import subprocess, sys

databricks = sys.argv[1]
print("Generating claude-code MCP client config...", flush=True)
print("Checking the Databricks CLI version...", flush=True)
try:
    output = subprocess.run(
        [databricks, "--version"], capture_output=True, text=True, timeout=2
    ).stdout
except subprocess.TimeoutExpired as exc:
    output = f"<error reading version: {exc}>"
print(
    "ERROR Could not parse Databricks CLI version from `databricks --version` "
    f"output: {output!r}",
    flush=True,
)
print("\\u256d\\u2500\\u2500 Error \\u2500\\u2500\\u256e", flush=True)
print("\\u2502 Claude Code exited with code 1 \\u2502", flush=True)
print("Error: claude session failed to launch (exit code 1)", flush=True)
sys.exit(1)
"""


@pytest.fixture
def work() -> Iterator[Path]:
    # Short paths keep the tmux socket under the macOS Unix socket path limit.
    with tempfile.TemporaryDirectory(prefix="og-ugver-", dir="/tmp") as directory:
        yield Path(directory)


@pytest.fixture(autouse=True)
def _fast_watcher(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(terminal_mod, "_IDLE_POLL_INTERVAL_SECONDS", 0.05)


async def _failed_status(events: asyncio.Queue[dict[str, Any]]) -> dict[str, Any]:
    """The first ``session.status`` the runner publishes; it must be a failure."""
    async with asyncio.timeout(_TIMEOUT_S):
        while True:
            event = await events.get()
            if event.get("type") == "session.status":
                assert event.get("status") == "failed", event
                return event["error"]


@pytest.mark.asyncio
async def test_gateway_version_check_timeout_names_the_cause(
    work: Path, caplog: pytest.LogCaptureFixture
) -> None:
    databricks = work / "databricks"
    databricks.write_text(_SLOW_DATABRICKS, encoding="utf-8")
    databricks.chmod(0o755)
    launcher = work / "launcher.py"
    launcher.write_text(_FAKE_LAUNCHER, encoding="utf-8")
    terminals = TerminalRegistry()
    resources = SessionResourceRegistry(terminal_registry=terminals)
    session_id = "gateway-cli-version"
    caplog.set_level(logging.ERROR)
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
                    args=[str(launcher), str(databricks)],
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
            error = await _failed_status(events)
            pane = terminal.last_pane_text() or ""
        finally:
            await resources.cleanup_session(session_id)
            app.state.session_event_queues.pop(session_id, None)

    # The launcher's version check really timed out on the stand-in CLI.
    assert "timedoutafter2seconds" in "".join(pane.split()), pane
    assert error["code"] == "gateway_cli_version_check_failed", error["message"]
    assert error.get("title") == "The gateway launcher couldn't read the Databricks CLI version"
    assert "`databricks --version` answers quickly" in error.get("remediation", "")
    [exit_log] = [
        record
        for record in caplog.records
        if getattr(record, "event_name", None) == "required_terminal_exited"
    ]
    attributes = exit_log.attributes  # type: ignore[attr-defined]
    assert attributes["error_code"] == "gateway_cli_version_check_failed"
    assert attributes["error_category"] == "host"
