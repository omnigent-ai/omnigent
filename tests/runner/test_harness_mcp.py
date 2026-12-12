"""Tests for the runner's bridge to the session's harness-configured MCP servers.

The bridge is driven with fakes at the inventory seam (``session_configured_mcp_servers``)
and the connection seam (``McpServerConnection``); initialization and retirement are
exercised with real stdio servers, including one that never answers ``initialize``.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from mcp.types import Tool

from omnigent.host.mcp_inventory import ConfiguredMcpServer
from omnigent.mcp_inheritance import McpInheritance
from omnigent.runner import harness_mcp
from omnigent.spec.types import MCPServerConfig
from tests._helpers.polling import poll_until, poll_until_async


def _server(name: str, extra: dict[str, Any] | None = None) -> ConfiguredMcpServer:
    return ConfiguredMcpServer(
        {"name": name, "harness": "claude", "transport": "stdio", "scope": "user"},
        {"command": "stub-server", "args": [], **(extra or {})},
    )


def _tool(name: str) -> Tool:
    return Tool(
        name=name,
        description=f"Tool {name}",
        inputSchema={
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
    )


_TOOLS = [_tool("search_issues"), _tool("list_items")]
_GITHUB_SCHEMA_NAMES = [
    "harness_mcp__github__search_issues",
    "harness_mcp__github__list_items",
]


class _FakeConnection:
    """Stands in for ``McpServerConnection``, recording its calls."""

    def __init__(self, config: MCPServerConfig, *, fail: bool = False, hang: bool = False) -> None:
        self.config = config
        self.tools = _TOOLS
        self.fail = fail
        self.hang = hang
        self.connects = 0
        self.calls: list[tuple[str, dict]] = []
        self.closed = 0

    async def connect(self) -> list[Tool]:
        self.connects += 1
        if self.fail:
            raise RuntimeError("cannot start the server")
        return self.tools

    async def call_tool(self, name: str, arguments: dict, session_id=None) -> str:
        self.calls.append((name, arguments))
        if self.hang:
            import asyncio

            await asyncio.sleep(10)
        return f"output:{name}"

    async def abandon(self) -> None:
        self.closed += 1


@pytest.fixture
def connections(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Fake connections the pool asks for; ``fail_for`` and ``hang_for`` name servers."""
    made: list[_FakeConnection] = []
    fail_for: set[str] = set()
    hang_for: set[str] = set()

    def factory(config: MCPServerConfig, *, cwd=None, http_transport="auto") -> _FakeConnection:
        connection = _FakeConnection(
            config, fail=config.name in fail_for, hang=config.name in hang_for
        )
        made.append(connection)
        return connection

    monkeypatch.setattr(harness_mcp, "McpServerConnection", factory)
    return SimpleNamespace(made=made, fail_for=fail_for, hang_for=hang_for)


@pytest.fixture
def session_servers(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The servers the session's harness configuration reports, keyed by executor."""
    reported: dict[str, list[ConfiguredMcpServer]] = {}
    seen: list[tuple[str | None, Path | None]] = []

    def read(executor: str | None, cwd: Path | None) -> list[ConfiguredMcpServer]:
        seen.append((executor, cwd))
        return list(reported.get(executor or "", []))

    monkeypatch.setattr(harness_mcp, "session_configured_mcp_servers", read)
    return SimpleNamespace(reported=reported, seen=seen)


@pytest.fixture(autouse=True)
def no_launch_exclusions(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each test starts inheriting everything, with no saved disables."""
    monkeypatch.setattr(harness_mcp, "resolve_mcp_inheritance", lambda executor: McpInheritance())
    monkeypatch.setattr(harness_mcp, "active_disabled_entries", lambda harness, active: [])


def _report(session_servers, executor: str, *servers: ConfiguredMcpServer) -> None:
    session_servers.reported[executor] = list(servers)


async def test_a_session_sees_only_its_own_harness_servers_for_the_source(
    session_servers, connections
) -> None:
    # The source may appear anywhere in a server name, case-insensitively, and jira also
    # matches Atlassian-named servers.
    assert harness_mcp.server_matches_source("github", "github")
    assert harness_mcp.server_matches_source("team-github", "GitHub")
    assert harness_mcp.server_matches_source("team-atlassian", "jira")
    assert not harness_mcp.server_matches_source("team-atlassian", "github")
    assert not harness_mcp.server_matches_source("slack", "github")

    _report(
        session_servers,
        "claude-native",
        _server("github"),
        _server("slack"),
        ConfiguredMcpServer(
            {"name": "github", "harness": "codex", "transport": "stdio", "scope": "user"},
            {"command": "other-server", "args": []},
        ),
    )
    pool = harness_mcp.HarnessMcpPool()

    schemas, failures = await pool.list_tools(
        "github", harness="claude-native", cwd=Path("/session/work")
    )

    # Only the session's own harness's github server is listed, under the harness prefix;
    # the Codex server of another harness is never started.
    assert failures == {}
    assert [schema["name"] for schema in schemas] == _GITHUB_SCHEMA_NAMES
    assert schemas[0]["parameters"]["required"] == ["query"]
    assert session_servers.seen == [("claude-native", Path("/session/work"))]
    assert len(connections.made) == 1
    await pool.shutdown()


@pytest.mark.parametrize(
    "extra",
    [
        pytest.param({"type": "weird"}, id="unsupported-transport"),
        pytest.param({"command": "stub", "env": {"TOKEN": "${MISSING_TOKEN}"}}, id="missing-var"),
    ],
)
async def test_an_entry_that_cannot_be_configured_is_reported_not_started(
    session_servers, connections, extra
) -> None:
    _report(session_servers, "claude-sdk", _server("github", extra=extra))

    schemas, failures = await harness_mcp.list_harness_tools(
        "github", harness="claude-sdk", cwd=Path("/session/work")
    )

    assert schemas == []
    assert failures == {"github": "has an unsupported configuration"}
    assert connections.made == []


@pytest.mark.parametrize(
    ("harness", "cwd", "reason"),
    [
        pytest.param("codex-native", Path("/w"), "a Codex session", id="codex"),
        pytest.param(
            "openai-agents", Path("/w"), "no harness MCP configuration", id="other-harness"
        ),
        pytest.param("claude-native", None, "working directory is unknown", id="no-cwd"),
        pytest.param(None, Path("/w"), "no harness MCP configuration", id="no-harness"),
    ],
)
async def test_a_session_whose_configuration_cannot_be_resolved_is_declined(
    connections, harness, cwd, reason
) -> None:
    # The bridge never guesses against the real inventory: servers may exist that it
    # cannot attribute to this session, so the listing fails and the check polls.
    schemas, failures = await harness_mcp.list_harness_tools("github", harness=harness, cwd=cwd)

    assert schemas == []
    assert reason in failures["session"]
    assert connections.made == []


async def test_a_server_excluded_by_inheritance_or_a_saved_disable_is_absent(
    session_servers, connections, monkeypatch
) -> None:
    _report(session_servers, "claude-native", _server("github"), _server("team-github"))

    monkeypatch.setattr(
        harness_mcp,
        "resolve_mcp_inheritance",
        lambda executor: McpInheritance(inherit=False, allow=frozenset({"github"})),
    )
    saved = SimpleNamespace(harness="claude", server="team-github", plugin=None)
    monkeypatch.setattr(harness_mcp, "active_disabled_entries", lambda harness, active: [saved])

    schemas, failures = await harness_mcp.list_harness_tools(
        "github", harness="claude-native", cwd=Path("/w")
    )

    # Both exclusions are silent: the session's launch never loads those servers.
    assert failures == {}
    assert [schema["name"] for schema in schemas] == _GITHUB_SCHEMA_NAMES
    assert len(connections.made) == 1
    assert connections.made[0].config.name == "github"


async def test_one_servers_failure_does_not_hide_another_servers_tools(
    session_servers, connections
) -> None:
    connections.fail_for.add("github")
    _report(session_servers, "claude-native", _server("github"), _server("team-github"))

    schemas, failures = await harness_mcp.list_harness_tools(
        "github", harness="claude-native", cwd=Path("/w")
    )

    # The failed server makes the listing inconclusive for the check; the surviving
    # server's schemas are still reported, and it answers a call.
    assert failures == {"github": "could not be reached"}
    assert [schema["name"] for schema in schemas] == [
        "harness_mcp__team-github__search_issues",
        "harness_mcp__team-github__list_items",
    ]
    output = await harness_mcp.call_harness_tool(
        "github",
        "harness_mcp__team-github__search_issues",
        {"query": "is:issue"},
        harness="claude-native",
        cwd=Path("/w"),
    )
    assert output == "output:search_issues"


async def test_a_warm_connection_is_reused_and_a_changed_configuration_reconnects(
    session_servers, connections
) -> None:
    _report(session_servers, "claude-native", _server("github"))
    pool = harness_mcp.HarnessMcpPool()

    first, first_failures = await pool.list_tools(
        "github", harness="claude-native", cwd=Path("/w")
    )
    second, second_failures = await pool.list_tools(
        "github", harness="claude-native", cwd=Path("/w")
    )
    assert first_failures == second_failures == {}

    assert len(connections.made) == 1
    assert connections.made[0].connects == 1
    # The reuse serves the check, not just the pool's bookkeeping.
    assert [schema["name"] for schema in second] == _GITHUB_SCHEMA_NAMES
    assert [schema["name"] for schema in first] == _GITHUB_SCHEMA_NAMES

    session_servers.reported["claude-native"] = [_server("github", extra={"args": ["--changed"]})]
    third, _ = await pool.list_tools("github", harness="claude-native", cwd=Path("/w"))

    assert len(connections.made) == 2
    assert [schema["name"] for schema in third] == _GITHUB_SCHEMA_NAMES
    await pool.shutdown()


async def test_a_warm_connection_is_keyed_by_its_transport_too(
    session_servers, connections
) -> None:
    http = ConfiguredMcpServer(
        {"name": "github", "harness": "claude", "transport": "http", "scope": "user"},
        {"url": "https://mcp.example.test/sse", "type": "sse"},
    )
    streamable = ConfiguredMcpServer(
        {"name": "github", "harness": "claude", "transport": "http", "scope": "user"},
        {"url": "https://mcp.example.test/sse", "type": "streamable-http"},
    )
    _report(session_servers, "claude-native", http)
    pool = harness_mcp.HarnessMcpPool()

    await pool.list_tools("github", harness="claude-native", cwd=Path("/w"))
    session_servers.reported["claude-native"] = [streamable]
    schemas, _ = await pool.list_tools("github", harness="claude-native", cwd=Path("/w"))

    # One transport switch must not keep the previous connection.
    assert len(connections.made) == 2
    assert [schema["name"] for schema in schemas] == _GITHUB_SCHEMA_NAMES
    await pool.shutdown()


async def test_an_idle_connection_retires_without_any_further_request(
    session_servers, connections, monkeypatch
) -> None:
    monkeypatch.setattr(harness_mcp, "CONNECTION_IDLE_SECONDS", 0.05)
    monkeypatch.setattr(harness_mcp, "RETIREMENT_INTERVAL_SECONDS", 0.05)
    _report(session_servers, "claude-native", _server("github"))
    pool = harness_mcp.HarnessMcpPool()

    schemas, _ = await pool.list_tools("github", harness="claude-native", cwd=Path("/w"))
    assert [schema["name"] for schema in schemas] == _GITHUB_SCHEMA_NAMES

    # No second request: the pool's own retirement loop closes the connection and ends.
    await poll_until_async(lambda: connections.made[0].closed == 1, timeout_s=5)
    assert pool._entries == {}
    await poll_until_async(lambda: pool._retire_loop is not None and pool._retire_loop.done())


async def test_shutdown_closes_the_warm_connections_and_retirement(
    session_servers, connections
) -> None:
    _report(session_servers, "claude-native", _server("github"))
    pool = harness_mcp.HarnessMcpPool()

    await pool.list_tools("github", harness="claude-native", cwd=Path("/w"))
    await pool.shutdown()

    assert connections.made[0].closed == 1
    assert pool._entries == {}
    assert pool._retire_loop is None or pool._retire_loop.done()


async def test_a_call_routes_only_to_a_server_the_session_resolves(
    session_servers, connections
) -> None:
    _report(session_servers, "claude-native", _server("github"), _server("slack"))

    output = await harness_mcp.call_harness_tool(
        "github",
        "harness_mcp__github__search_issues",
        {"query": "is:issue"},
        harness="claude-native",
        cwd=Path("/w"),
    )

    assert output == "output:search_issues"
    assert connections.made[0].calls == [("search_issues", {"query": "is:issue"})]


async def test_a_call_refuses_names_the_session_does_not_serve(
    session_servers, connections
) -> None:
    _report(session_servers, "claude-native", _server("github"))

    with pytest.raises(LookupError):
        await harness_mcp.call_harness_tool(
            "github", "github__search_issues", {}, harness="claude-native", cwd=Path("/w")
        )
    with pytest.raises(LookupError):
        await harness_mcp.call_harness_tool(
            "github",
            "harness_mcp__slack__search_issues",
            {},
            harness="claude-native",
            cwd=Path("/w"),
        )
    with pytest.raises(LookupError):
        await harness_mcp.call_harness_tool(
            "github", "harness_mcp__github", {}, harness="claude-native", cwd=Path("/w")
        )
    assert connections.made == []


async def test_a_hanging_call_is_bounded_by_the_call_timeout(
    session_servers, connections, monkeypatch
) -> None:
    monkeypatch.setattr(harness_mcp, "CALL_TIMEOUT_SECONDS", 0.01)
    connections.hang_for.add("github")
    _report(session_servers, "claude-native", _server("github"))

    with pytest.raises(TimeoutError):
        await harness_mcp.call_harness_tool(
            "github",
            "harness_mcp__github__search_issues",
            {"query": "is:issue"},
            harness="claude-native",
            cwd=Path("/w"),
        )


async def test_a_real_server_that_never_initializes_is_abandoned_and_reaped(
    session_servers, tmp_path, monkeypatch
) -> None:
    """A stdio server that starts but never answers ``initialize`` cannot hold the check.

    The pool must report the failure within its bound, cancel the connection's lifecycle,
    and leave no server process behind, so later checks never pile up behind its lock.
    """
    monkeypatch.setattr(harness_mcp, "CALL_TIMEOUT_SECONDS", 0.5)
    script = tmp_path / "never-initializes.py"
    script.write_text(
        "import os, time\n"
        "with open(os.environ['STUB_PID_FILE'], 'w') as handle:\n"
        "    handle.write(str(os.getpid()))\n"
        "time.sleep(3600)\n"
    )
    pid_file = tmp_path / "server.pid"
    session_servers.reported["claude-native"] = [
        _server(
            "github",
            {
                "command": sys.executable,
                "args": ["-I", str(script)],
                "env": {"STUB_PID_FILE": str(pid_file)},
            },
        )
    ]
    pool = harness_mcp.HarnessMcpPool()

    schemas, failures = await pool.list_tools("github", harness="claude-native", cwd=tmp_path)

    assert schemas == []
    assert failures == {"github": "could not be reached"}

    def reaped() -> bool:
        try:
            os.kill(int(pid_file.read_text()), 0)
        except (OSError, ValueError):
            return True
        return False

    poll_until(reaped, timeout_s=15, interval_s=0.1)
    assert pool._entries == {}
    await pool.shutdown()
