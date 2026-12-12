"""A stand-in stdio MCP server shared by the harness bridge and route tests.

The server lists two tools (``search_issues`` and ``list_items``), appends every startup
pid, observes an optional ``${TOKEN}`` expansion, and answers each call from a JSON
control file — recording the call in a log. Only the replies are scripted; the process,
its transport and its cleanup are real.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

STUB_SERVER_SOURCE = '''
import json, os, time
from mcp.server.fastmcp import FastMCP

mcp = FastMCP("stub")


def control():
    with open(os.environ["STUB_CONTROL_FILE"], encoding="utf-8") as handle:
        return json.load(handle)


@mcp.tool()
def search_issues(query: str, perPage: int = 30) -> str:
    """Search issues (stand-in)."""
    return reply("search_issues", {"query": query, "perPage": perPage})


@mcp.tool()
def list_items(query: str) -> str:
    """List items (stand-in)."""
    return reply("list_items", {"query": query})


def reply(tool, arguments):
    with open(os.environ["STUB_CALL_LOG"], "a", encoding="utf-8") as log:
        log.write(json.dumps({"tool": tool, "arguments": arguments}) + chr(10))
    state = control()
    if state.get("mode") == "error":
        raise RuntimeError(state.get("message", "stub error"))
    if state.get("mode") == "hang":
        time.sleep(30)
    return state.get("output", "[]")


if __name__ == "__main__":
    import sys as _sys
    if os.environ.get("STUB_TOKEN_OBSERVE"):
        with open(os.environ["STUB_TOKEN_OBSERVE"], "w") as handle:
            handle.write(os.environ.get("TOKEN", "<unset>"))
    if os.environ.get("STUB_PID_FILE"):
        with open(os.environ["STUB_PID_FILE"], "a") as handle:
            handle.write(str(os.getpid()) + chr(10))
    if len(_sys.argv) == 3 and _sys.argv[1] == "http":
        mcp.settings.host = "127.0.0.1"
        mcp.settings.port = int(_sys.argv[2])
        mcp.run("streamable-http")
    else:
        mcp.run("stdio")
'''

HARNESS_TOOL_NAMES = [
    "harness_mcp__github__search_issues",
    "harness_mcp__github__list_items",
]


class StubMcpServer:
    """One configured server name: its config entries, control file and call log."""

    def __init__(self, root: Path, name: str, script: Path) -> None:
        self.name = name
        self.script = script
        self.control = root / f"{name}-control.json"
        self.log = root / f"{name}-calls.jsonl"
        self.pid_file = root / f"{name}-pid"
        self.control.write_text(json.dumps({"mode": "output", "output": "[]"}))

    def _env(self) -> dict[str, str]:
        return {
            "STUB_CONTROL_FILE": str(self.control),
            "STUB_CALL_LOG": str(self.log),
            "STUB_PID_FILE": str(self.pid_file),
        }

    def stdio_entry(self) -> dict[str, object]:
        """A user-config entry that runs the stub over stdio."""
        entry: dict[str, object] = {
            "command": sys.executable,
            "args": ["-I", str(self.script)],
            "env": self._env(),
        }
        return entry

    def token_entry(self, out: Path) -> dict[str, object]:
        """A stdio entry that also observes the expanded ``${SOURCE_TOKEN}``."""
        entry = self.stdio_entry()
        environment = dict(self._env())
        environment["STUB_TOKEN_OBSERVE"] = str(out)
        environment["TOKEN"] = "${SOURCE_TOKEN}"
        return {**entry, "env": environment}

    def set_mode(self, mode: str, output: object = None, message: str = "") -> None:
        state: dict[str, object] = {"mode": mode}
        if output is not None:
            state["output"] = output
        if message:
            state["message"] = message
        self.control.write_text(json.dumps(state))

    def calls(self) -> list[dict[str, object]]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines() if line.strip()]

    def pid(self) -> int | None:
        startups = self.startups()
        return startups[-1] if startups else None

    def startups(self) -> list[int]:
        """Every pid the server appended at startup, in order."""
        if not self.pid_file.exists():
            return []
        lines = [line for line in self.pid_file.read_text().splitlines() if line.strip()]
        return [int(line) for line in lines]

    def alive(self) -> bool:
        pid = self.pid()
        if pid is None:
            return False
        try:
            import os

            os.kill(pid, 0)
        except OSError:
            return False
        return True


def write_stub_script(root: Path) -> Path:
    """Write the shared stub server script once per test root."""
    script = root / "stub_mcp_server.py"
    script.write_text(STUB_SERVER_SOURCE)
    return script
