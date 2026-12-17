"""Evidence for a native Codex MCP startup that never delivered the omnigent tools."""

from __future__ import annotations

import re
from pathlib import Path

from tests._helpers.server_runner import ServerRunner

_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*m")
# Codex's rmcp client and MCP manager log through these targets at RUST_LOG trace level.
_CODEX_MCP_MARKERS = (
    "codex_rmcp_client",
    "rmcp::",
    "codex_mcp::",
    "mcp_bridge_startup",
)
_CODEX_MCP_LINES_PER_RUNNER = 60


def native_startup_evidence(root: Path, stack: ServerRunner) -> str:
    """
    Name the MCP bridge's last startup phase and the Codex MCP lines on a readiness timeout.

    Codex's MCP lines reach the runner logs when the stack sets
    ``RUST_LOG=rmcp=trace,codex_rmcp_client=trace``.

    :param root: Test root that holds the server and runner logs.
    :param stack: Running server runner, whose log tail ends the message.
    :returns: Multi-line text for an assertion message.
    """
    lines = []
    for trace in sorted(
        path for path in root.rglob("bridge-*.log") if path.parent.name == "mcp-bridge"
    ):
        trace_lines = trace.read_text(errors="replace").splitlines()
        last = trace_lines[-1] if trace_lines else "<empty>"
        lines.append(f"MCP bridge trace {trace.relative_to(root)} last line: {last}")
    if not lines:
        lines.append("No MCP bridge startup trace was written under the test root.")
    codex_logs = sorted(
        str(path.relative_to(root))
        for directory in ("codex-config", "codex-state")
        for path in (root / directory).rglob("*")
        if path.suffix in {".log", ".sqlite"}
    )
    # Codex's stderr is captured into the runner log included in the tail below.
    lines.append(
        f"Codex log files: {codex_logs or 'none (Codex stderr is in the runner log below)'}"
    )
    for runner_log in sorted(root.rglob("runner-*.log")):
        mcp_lines = [
            _ANSI_ESCAPE.sub("", line)[:300]
            for line in runner_log.read_text(errors="replace").splitlines()
            if any(marker in line for marker in _CODEX_MCP_MARKERS)
        ]
        if mcp_lines:
            lines.append(f"Codex MCP lines in {runner_log.name}:")
            lines.extend(mcp_lines[-_CODEX_MCP_LINES_PER_RUNNER:])
    return "\n".join([*lines, stack.log_tail()])
