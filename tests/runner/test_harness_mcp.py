"""Tests for the runner's bridge to the harness's own MCP servers (trigger checks only)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from mcp.types import Tool

from omnigent.host.mcp_inventory import ConfiguredMcpServer
from omnigent.runner import harness_mcp
from omnigent.spec.types import MCPServerConfig


def _server(
    name: str, harness: str = "claude", extra: dict[str, Any] | None = None
) -> ConfiguredMcpServer:
    return ConfiguredMcpServer(
        {"name": name, "harness": harness, "transport": "stdio", "scope": "user"},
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
            await asyncio.sleep(10)
        return f"output:{name}"

    async def close(self) -> None:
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
def configured(monkeypatch: pytest.MonkeyPatch) -> list[ConfiguredMcpServer]:
    """The servers the inventory reports, replaceable per test."""
    servers: list[ConfiguredMcpServer] = []

    def read() -> list[ConfiguredMcpServer]:
        return list(servers)

    monkeypatch.setattr(harness_mcp, "configured_mcp_servers", read)
    return servers


def test_a_source_matches_anywhere_in_the_server_name_and_its_alias() -> None:
    assert harness_mcp.server_matches_source("github", "github")
    assert harness_mcp.server_matches_source("team-github", "GitHub")
    assert harness_mcp.server_matches_source("jira", "jira")
    assert harness_mcp.server_matches_source("team-atlassian", "jira")
    assert not harness_mcp.server_matches_source("team-atlassian", "github")
    assert not harness_mcp.server_matches_source("slack", "github")


def test_only_matching_servers_are_listed_under_the_harness_prefix(
    configured, connections
) -> None:
    configured.extend([_server("github"), _server("slack")])

    schemas, failures = asyncio.run(harness_mcp.list_harness_tools("github"))

    assert failures == {}
    assert [schema["name"] for schema in schemas] == [
        "harness_mcp__github__search_issues",
        "harness_mcp__github__list_items",
    ]
    assert schemas[0]["parameters"]["required"] == ["query"]
    assert len(connections.made) == 1  # the slack server was never started


def test_a_server_that_needs_an_interactive_sign_in_is_reported_not_started(
    configured, connections, monkeypatch
) -> None:
    monkeypatch.delenv("FAKE_OAUTH_TOKEN", raising=False)
    configured.append(_server("atlassian", "codex", {"oauth": {"flow": "device"}}))

    schemas, failures = asyncio.run(harness_mcp.list_harness_tools("jira"))

    assert schemas == []
    assert failures == {"atlassian": "needs an interactive sign-in"}
    assert connections.made == []


def test_an_oauth_entry_with_a_token_variable_is_listed(
    configured, connections, monkeypatch
) -> None:
    monkeypatch.setenv("FAKE_OAUTH_TOKEN", "value")
    configured.append(
        _server("atlassian", "codex", {"oauth": {}, "bearer_token_env_var": "FAKE_OAUTH_TOKEN"})
    )

    schemas, failures = asyncio.run(harness_mcp.list_harness_tools("jira"))

    assert failures == {}
    assert [schema["name"] for schema in schemas] == [
        "harness_mcp__atlassian__search_issues",
        "harness_mcp__atlassian__list_items",
    ]


def test_an_unsupported_configuration_is_reported(configured, connections) -> None:
    configured.append(_server("github", extra={"type": "weird"}))

    schemas, failures = asyncio.run(harness_mcp.list_harness_tools("github"))

    assert schemas == []
    assert failures == {"github": "has an unsupported configuration"}
    assert connections.made == []


def test_one_servers_failure_does_not_hide_another_servers_tools(configured, connections) -> None:
    connections.fail_for.add("github")
    configured.extend([_server("github"), _server("team-github")])

    schemas, failures = asyncio.run(harness_mcp.list_harness_tools("github"))

    # The failed server makes the listing inconclusive for the check; the surviving
    # server's schemas are still reported.
    assert failures == {"github": "could not be reached"}
    assert [schema["name"] for schema in schemas] == [
        "harness_mcp__team-github__search_issues",
        "harness_mcp__team-github__list_items",
    ]


def test_a_warm_connection_is_reused_until_its_configuration_changes(
    configured, connections
) -> None:
    configured.append(_server("github"))

    asyncio.run(harness_mcp.list_harness_tools("github"))
    asyncio.run(harness_mcp.list_harness_tools("github"))

    assert len(connections.made) == 1
    assert connections.made[0].connects == 1

    configured[0] = _server("github", extra={"args": ["--changed"]})
    asyncio.run(harness_mcp.list_harness_tools("github"))

    assert len(connections.made) == 2


def test_an_idle_connection_is_closed_and_reconnected(
    configured, connections, monkeypatch
) -> None:
    monkeypatch.setattr(harness_mcp, "CONNECTION_IDLE_SECONDS", 0.0)
    configured.append(_server("github"))
    pool = harness_mcp.HarnessMcpPool()

    asyncio.run(pool.list_tools("github"))
    asyncio.run(pool.list_tools("github"))

    assert len(connections.made) == 2
    assert connections.made[0].closed == 1
    assert connections.made[1].closed == 0


def test_shutdown_closes_the_warm_connections(configured, connections) -> None:
    configured.append(_server("github"))
    pool = harness_mcp.HarnessMcpPool()

    asyncio.run(pool.list_tools("github"))
    asyncio.run(pool.shutdown())

    assert connections.made[0].closed == 1


def test_a_call_routes_only_to_a_server_resolved_for_the_source(configured, connections) -> None:
    configured.extend([_server("github"), _server("slack")])

    output = asyncio.run(
        harness_mcp.call_harness_tool(
            "github", "harness_mcp__github__search_issues", {"query": "is:issue"}
        )
    )

    assert output == "output:search_issues"
    assert connections.made[0].calls == [("search_issues", {"query": "is:issue"})]


def test_a_call_refuses_names_the_source_does_not_serve(configured, connections) -> None:
    configured.append(_server("github"))

    with pytest.raises(LookupError):
        asyncio.run(harness_mcp.call_harness_tool("github", "github__search_issues", {}))
    with pytest.raises(LookupError):
        asyncio.run(
            harness_mcp.call_harness_tool("github", "harness_mcp__slack__search_issues", {})
        )
    with pytest.raises(LookupError):
        asyncio.run(harness_mcp.call_harness_tool("github", "harness_mcp__github", {}))
    assert connections.made == []


def test_a_hanging_call_is_bounded_by_the_call_timeout(
    configured, connections, monkeypatch
) -> None:
    monkeypatch.setattr(harness_mcp, "CALL_TIMEOUT_SECONDS", 0.01)
    connections.hang_for.add("github")
    configured.append(_server("github"))

    with pytest.raises(TimeoutError):
        asyncio.run(
            harness_mcp.call_harness_tool(
                "github", "harness_mcp__github__search_issues", {"query": "is:issue"}
            )
        )
