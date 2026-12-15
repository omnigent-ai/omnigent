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
        log.flush()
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
    if os.environ.get("STUB_MARKER_OBSERVE"):
        with open(os.environ["STUB_MARKER_OBSERVE"], "w") as handle:
            handle.write(os.environ.get("RUNNER_ONLY_MARKER", "<unset>"))
    if os.environ.get("STUB_ENV_OBSERVE"):
        with open(os.environ["STUB_ENV_OBSERVE"], "w") as handle:
            handle.write(os.environ.get(os.environ.get("STUB_ENV_VAR", ""), "<unset>"))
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

    def alive(self, pid: int | None = None) -> bool:
        """Whether a process of this server is alive — its latest, or a named pid."""
        pid = self.pid() if pid is None else pid
        if pid is None:
            return False
        try:
            import os

            os.kill(pid, 0)
        except OSError:
            return False
        return True


def record_codex_launch(codex_home: Path, **added: str) -> None:
    """Record a launch of ``codex_home``'s session the way its app-server spawn does.

    The launch adds the private ``CODEX_HOME`` and any ``added`` variables to the
    runner's filtered environment, e.g. ``DATABRICKS_HOST`` for a profile launch.
    """
    from omnigent.harnesses.codex_native.bridge import bridge_dir_for_codex_home, write_launch_env
    from omnigent.inner.codex_executor import _clean_codex_env

    base = _clean_codex_env()
    launched = {**base, "CODEX_HOME": str(codex_home), **added}
    write_launch_env(bridge_dir_for_codex_home(codex_home), base, launched)


def write_stub_script(root: Path) -> Path:
    """Write the shared stub server script once per test root."""
    script = root / "stub_mcp_server.py"
    script.write_text(STUB_SERVER_SOURCE)
    return script


_SPAWNED_STUBS: list = []


def spawn_http_stub(stub: StubMcpServer, port: int):
    """Start the stub as a Streamable HTTP server on *port*; test teardown stops it.

    Every spawn is registered, so :func:`reap_spawned_stubs` reaps a stub its test
    never stopped — a readiness failure or an assertion failure — the same way.
    """
    import subprocess

    process = subprocess.Popen(
        [sys.executable, "-I", str(stub.script), "http", str(port)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
        env={
            **__import__("os").environ,
            "STUB_CONTROL_FILE": str(stub.control),
            "STUB_CALL_LOG": str(stub.log),
        },
    )
    _SPAWNED_STUBS.append(process)
    import socket
    import time as _time

    deadline = _time.monotonic() + 15
    while _time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return process
        except OSError:
            _time.sleep(0.1)
    _terminate_and_reap(process)
    raise AssertionError("the HTTP stub never started")


def _terminate_and_reap(process) -> None:
    """Stop one stub process and wait for it, so no test leaves a child behind."""
    from tests._helpers.live_server import terminate_process

    terminate_process(process, timeout_s=5)


def reap_spawned_stubs() -> None:
    """Terminate and reap every stub this module spawned; a test teardown calls it."""
    while _SPAWNED_STUBS:
        _terminate_and_reap(_SPAWNED_STUBS.pop())


PAGINATING_SERVER_SOURCE = '''
"""A raw JSON-RPC stdio MCP server that pages its tools/list cursor in two pages."""

import json
import sys


def _readline():
    return sys.stdin.readline()


def _send(payload):
    sys.stdout.write(json.dumps(payload) + chr(10))
    sys.stdout.flush()


def main():
    seen_cursors = []
    while True:
        line = _readline()
        if not line:
            return
        message = json.loads(line)
        if message.get("id") is None:
            continue
        method = message.get("method")
        result = {"jsonrpc": "2.0", "id": message["id"]}
        if method == "initialize":
            result["result"] = {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "serverInfo": {"name": "paged", "version": "1.0"},
            }
        elif method == "notifications/initialized":
            continue
        elif method == "tools/list":
            cursor = (message.get("params") or {}).get("cursor")
            seen_cursors.append(cursor)
            if cursor is None:
                result["result"] = {
                    "tools": [
                        {
                            "name": "page_one_tool",
                            "description": "Page one",
                            "inputSchema": {"type": "object", "properties": {}},
                        }
                    ],
                    "nextCursor": "page-2",
                }
            else:
                result["result"] = {
                    "tools": [
                        {
                            "name": "search_issues",
                            "description": "Page two",
                            "inputSchema": {"type": "object", "properties": {}},
                        }
                    ]
                }
        else:
            result["result"] = {"content": []}
        _send(result)


if __name__ == "__main__":
    main()
'''
