"""The harness's own MCP servers, listed and called for trigger checks only.

A trigger source (GitHub, Jira, ...) is often configured as an MCP server of the harness
itself — Claude Code's user config, Codex's ``config.toml`` — rather than of the agent, so
the session's own tool listing cannot see it. When a trigger check names a source, this
module resolves that source's harness-configured servers through the host inventory and
exposes their tools as ``harness_mcp__<server>__<tool>``. Nothing here enters the agent's
own tool list, and a server that needs an interactive sign-in is reported, never started.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from omnigent.host.mcp_inventory import ConfiguredMcpServer, configured_mcp_servers
from omnigent.host.mcp_tools import effective_mcp_config
from omnigent.runner.mcp_manager import compute_server_hash
from omnigent.spec.types import MCPServerConfig
from omnigent.tools.mcp import McpServerConnection, McpToolDef, _normalize_input_schema

_logger = logging.getLogger(__name__)

# Harness tools carry their own namespace, so a check's bare-name matching keeps working
# and a harness tool can never be confused with a session's ``<server>__<tool>`` name.
HARNESS_MCP_TOOL_PREFIX = "harness_mcp__"
# One runner call of a trigger check is bounded by the same timeout on the server, so a
# stuck harness server never outlives the check that asked for it.
CALL_TIMEOUT_SECONDS = 20.0
# A warm connection is closed after this much idle time, so a server the last check
# started does not sit idle for the runner's whole life.
CONNECTION_IDLE_SECONDS = 600.0
# A trigger source may also be served by harness servers named for its vendor.
_SOURCE_NAME_ALIASES = {"jira": ("jira", "atlassian")}


def harness_tool_name(server_name: str, tool_name: str) -> str:
    """The listed name of one harness tool: ``harness_mcp__<server>__<tool>``."""
    return f"{HARNESS_MCP_TOOL_PREFIX}{server_name}__{tool_name}"


def server_matches_source(server_name: str, source: str) -> bool:
    """Whether a configured server's name serves ``source``, case-insensitively.

    The source may appear anywhere in the name, so ``team-github`` serves ``github``;
    ``jira`` also matches servers named for Atlassian.
    """
    lowered = server_name.lower()
    names = _SOURCE_NAME_ALIASES.get(source.lower(), (source.lower(),))
    return any(name in lowered for name in names)


def _needs_interactive_auth(server: ConfiguredMcpServer) -> bool:
    """Whether the entry can only authenticate through a sign-in the runner cannot run.

    Codex keeps OAuth-managed entries with an ``oauth`` table; without a token variable
    the sign-in needs a browser, which a trigger check must never open.
    """
    if server.summary["harness"] != "codex" or "oauth" not in server.config:
        return False
    token_var = server.config.get("bearer_token_env_var")
    return not (isinstance(token_var, str) and os.environ.get(token_var))


@dataclass(frozen=True)
class _ResolvedServer:
    """One matching harness server, with the connection settings the host inventory gives."""

    server: ConfiguredMcpServer
    config: MCPServerConfig
    cwd: Path
    transport: str

    @property
    def name(self) -> str:
        return self.server.summary["name"]

    @property
    def cache_key(self) -> str:
        """The hash of everything that decides the connection, so a config change reconnects."""
        return compute_server_hash(self.config, self.cwd)


def _resolve_source(source: str) -> tuple[list[_ResolvedServer], dict[str, str]]:
    """The harness servers serving ``source``, and the ones skipped with why."""
    resolved: list[_ResolvedServer] = []
    skipped: dict[str, str] = {}
    for server in configured_mcp_servers():
        name = server.summary["name"]
        if not server_matches_source(name, source):
            continue
        if _needs_interactive_auth(server):
            skipped[name] = "needs an interactive sign-in"
            continue
        try:
            config, cwd, transport = effective_mcp_config(server)
        except PermissionError:
            skipped[name] = "needs a credential that is not available"
            continue
        except (ValueError, TypeError):
            skipped[name] = "has an unsupported configuration"
            continue
        resolved.append(_ResolvedServer(server, config, cwd, transport))
    return resolved, skipped


def _tool_schema(server_name: str, tool: McpToolDef) -> dict[str, Any]:
    """One tool's schema under the harness namespace, in the runner's listing shape."""
    name = harness_tool_name(server_name, tool.name)
    return {
        "type": "function",
        "name": name,
        "description": tool.description or "",
        "parameters": _normalize_input_schema(tool.inputSchema, name),
    }


async def _close_quietly(connection: McpServerConnection) -> None:
    try:
        await connection.close()
    except Exception:
        _logger.exception("Closing a harness MCP connection failed")


@dataclass
class _PoolEntry:
    """A warm connection and the tools its listing found."""

    connection: McpServerConnection
    tools: list[McpToolDef]
    last_used: float


class HarnessMcpPool:
    """Warm connections to harness MCP servers, keyed by effective configuration."""

    def __init__(self) -> None:
        self._entries: dict[str, _PoolEntry] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def _connection(self, resolved: _ResolvedServer) -> _PoolEntry:
        """The warm entry for ``resolved``, connecting once under a per-server lock."""
        key = resolved.cache_key
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            await self._drop_idle()
            entry = self._entries.get(key)
            if entry is None:
                connection = McpServerConnection(
                    resolved.config, cwd=resolved.cwd, http_transport=resolved.transport
                )
                try:
                    async with asyncio.timeout(CALL_TIMEOUT_SECONDS):
                        tools = await connection.connect()
                except BaseException:
                    await _close_quietly(connection)
                    raise
                entry = _PoolEntry(connection, tools, time.monotonic())
                self._entries[key] = entry
            entry.last_used = time.monotonic()
            return entry

    async def _drop_idle(self) -> None:
        """Close the connections idle past the timeout; their callers have finished."""
        now = time.monotonic()
        idle = [
            key
            for key, entry in self._entries.items()
            if now - entry.last_used > CONNECTION_IDLE_SECONDS
        ]
        for key in idle:
            entry = self._entries.pop(key, None)
            if entry is not None:
                await _close_quietly(entry.connection)

    async def list_tools(self, source: str) -> tuple[list[dict[str, Any]], dict[str, str]]:
        """The harness tool schemas serving ``source``, and the servers not listed."""
        resolved, skipped = await asyncio.to_thread(_resolve_source, source)
        schemas: list[dict[str, Any]] = []
        for server in resolved:
            try:
                entry = await self._connection(server)
            except Exception:
                _logger.exception("Harness MCP server %r could not be listed", server.name)
                skipped[server.name] = "could not be reached"
                continue
            schemas.extend(_tool_schema(server.name, tool) for tool in entry.tools)
        return schemas, skipped

    async def call(self, source: str, tool_name: str, arguments: Mapping[str, Any]) -> str:
        """Call one harness tool, routed only to a server resolved for ``source``."""
        if not tool_name.startswith(HARNESS_MCP_TOOL_PREFIX):
            raise LookupError(f"not a harness MCP tool name: {tool_name!r}")
        server_name, separator, bare_name = tool_name[len(HARNESS_MCP_TOOL_PREFIX) :].partition(
            "__"
        )
        if not separator or not bare_name:
            raise LookupError(f"not a harness MCP tool name: {tool_name!r}")
        resolved, _ = await asyncio.to_thread(_resolve_source, source)
        server = next((candidate for candidate in resolved if candidate.name == server_name), None)
        if server is None:
            raise LookupError(f"no harness MCP server serving tool {tool_name!r}")
        entry = await self._connection(server)
        async with asyncio.timeout(CALL_TIMEOUT_SECONDS):
            return await entry.connection.call_tool(bare_name, dict(arguments))

    async def shutdown(self) -> None:
        """Close every warm connection, on runner shutdown."""
        entries = list(self._entries.values())
        self._entries.clear()
        for entry in entries:
            await _close_quietly(entry.connection)


_pool = HarnessMcpPool()


async def list_harness_tools(source: str) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """The harness tool schemas for ``source``, and the servers that could not be listed."""
    return await _pool.list_tools(source)


async def call_harness_tool(source: str, tool_name: str, arguments: Mapping[str, Any]) -> str:
    """Call one harness tool of ``source`` by its ``harness_mcp__`` name."""
    return await _pool.call(source, tool_name, arguments)


async def shutdown_harness_mcp() -> None:
    """Close the warm harness MCP connections, on runner shutdown."""
    await _pool.shutdown()
