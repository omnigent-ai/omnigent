"""The harness's own MCP servers, listed and called for trigger checks only.

A trigger source (GitHub, Jira, ...) is often configured as an MCP server of the harness
itself — Claude Code's user and project config, Cursor's global and project config —
rather than of the agent, so the session's own tool listing cannot see it. When a trigger
check names a source, this module resolves that source's servers from the session's
effective harness configuration (the host inventory's session layers, the harness the
session actually runs, and the MCP inheritance and saved-disable decisions its launches
apply) and exposes the tools as ``harness_mcp__<server>__<tool>``. Nothing here enters
the agent's own tool list, and a server that needs an interactive sign-in is reported,
never started.

A Codex-native session resolves its servers from the private per-session ``CODEX_HOME``
its launch materialized; the same launch-time inheritance and saved-disable decisions
apply. A session whose own configuration cannot be resolved — another harness, an
unknown harness, a plain Codex session whose home the runner cannot attribute, or a
Codex home with layers beyond its own table — is reported as a failure, so its check
stays inconclusive and the poll is sent rather than skipped on partial knowledge.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from omnigent.host.mcp_inventory import (
    SESSION_MCP_HARNESSES,
    ConfiguredMcpServer,
    session_configured_mcp_servers,
)
from omnigent.host.mcp_tools import effective_mcp_config
from omnigent.mcp_disabled_servers import active_disabled_entries
from omnigent.mcp_inheritance import resolve_mcp_inheritance
from omnigent.runner.identity import runner_mcp_disabled_servers_active_harnesses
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
# How often the retirement loop looks for idle connections while any remain.
RETIREMENT_INTERVAL_SECONDS = 60.0
# A server that lists more tools than this is reported instead of listed, so one listing
# stays bounded.
MAX_TOOLS_PER_SERVER = 500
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
        """The identity of everything that decides the connection, transport included."""
        return f"{compute_server_hash(self.config, self.cwd)}:{self.transport}"


def _resolve_source(
    source: str,
    harness: str | None,
    cwd: Path | None,
    codex_home: Path | None,
    claude_launch_env: Mapping[str, str] | None,
) -> tuple[list[_ResolvedServer], dict[str, str]]:
    """The harness servers the session loads for ``source``, and the ones not usable.

    Every failure lands in the second mapping, which a listing reports so its check stays
    inconclusive. A server the session's own launch settings exclude (inheritance, saved
    disables) is simply absent: its launch never loads it, so it holds nothing new.
    """
    try:
        configured = session_configured_mcp_servers(
            harness, cwd, codex_home=codex_home, claude_launch_env=claude_launch_env
        )
    except ValueError as exc:
        return [], {"session": str(exc)}
    harness_key = SESSION_MCP_HARNESSES.get(harness or "", "")
    inheritance = resolve_mcp_inheritance(harness or "")
    excluded = active_disabled_entries(harness_key, runner_mcp_disabled_servers_active_harnesses())
    resolved: list[_ResolvedServer] = []
    skipped: dict[str, str] = {}
    for server in configured:
        if server.summary["harness"] != harness_key:
            # Another harness's server is never started, even by a misreporting reader.
            continue
        name = server.summary["name"]
        if not server_matches_source(name, source):
            continue
        plugin = server.summary.get("plugin")
        # Inheritance applies to the same canonical identity the harness's own launch
        # enforcement uses, so a strict allowlist's bare name never admits an enabled
        # plugin that declares that name.
        identity = f"plugin:{plugin}:{name}" if plugin else name
        if not inheritance.allows(identity):
            continue
        if any(entry.server == name and entry.plugin == plugin for entry in excluded):
            continue
        if _needs_interactive_auth(server):
            skipped[name] = "needs an interactive sign-in"
            continue
        try:
            config, server_cwd, transport = effective_mcp_config(server)
        except PermissionError:
            skipped[name] = "needs a credential that is not available"
            continue
        except (ValueError, TypeError):
            skipped[name] = "has an unsupported configuration"
            continue
        # A session's harness launches its stdio servers in the session's own working
        # directory; an entry that declares its own directory (Codex) keeps that one.
        launch_cwd = (
            server_cwd if harness_key == "codex" and server.config.get("cwd") is not None else cwd
        )
        resolved.append(_ResolvedServer(server, config, launch_cwd or server_cwd, transport))
    return resolved, skipped


def _needs_interactive_auth(server: ConfiguredMcpServer) -> bool:
    """Whether the entry can only authenticate through a sign-in the runner cannot run.

    Codex keeps OAuth-managed entries with an ``oauth`` table; without a token variable
    the sign-in needs a browser, which a trigger check must never open.
    """
    if server.summary["harness"] != "codex" or "oauth" not in server.config:
        return False
    token_var = server.config.get("bearer_token_env_var")
    return not (isinstance(token_var, str) and os.environ.get(token_var))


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
    """Give up on a connection without waiting for a graceful close it may never reach."""
    try:
        await connection.abandon()
    except Exception:
        _logger.exception("Closing a harness MCP connection failed")


@dataclass
class _PoolEntry:
    """A warm connection and the tools its listing found."""

    connection: McpServerConnection
    tools: list[McpToolDef]
    last_used: float


@dataclass
class _KeyGate:
    """The per-key serialization point, with the waiters currently holding a path to it.

    A gate with no waiters and no entry is dead: reclaiming it then cannot race a waiter,
    because a waiter counts itself before it looks the gate up, with no await between.
    """

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    waiters: int = 0


class HarnessMcpPool:
    """Warm connections to harness MCP servers, keyed by effective configuration.

    A retirement loop exists only while a connection is warm: it closes connections idle
    past ``CONNECTION_IDLE_SECONDS`` and ends when the pool is empty, so an unused pool
    runs no timers at all. Shutdown cancels the loop and closes what remains.
    """

    def __init__(self) -> None:
        self._entries: dict[str, _PoolEntry] = {}
        self._gates: dict[str, _KeyGate] = {}
        self._retire_loop: asyncio.Task[None] | None = None

    def _reclaim_gate(self, key: str, gate: _KeyGate) -> None:
        """Drop a dead key's gate: no waiter, no entry, so nothing can still need it.

        A waiter counts itself before it looks the gate up, with no ``await`` between,
        so ``waiters == 0`` on this loop means no coroutine holds a path to it.
        """
        if gate.waiters == 0 and key not in self._entries and self._gates.get(key) is gate:
            del self._gates[key]

    async def _connection(self, resolved: _ResolvedServer) -> _PoolEntry:
        """The warm entry for ``resolved``, connecting once under a per-server lock.

        A server that never finishes initializing is abandoned within the call timeout:
        its lifecycle task is cancelled, which terminates its subprocess, and the lock
        is released rather than held by cleanup that never completes.
        """
        key = resolved.cache_key
        gate = self._gates.setdefault(key, _KeyGate())
        gate.waiters += 1
        try:
            async with gate.lock:
                entry = self._entries.get(key)
                if entry is None:
                    connection = McpServerConnection(
                        resolved.config, cwd=resolved.cwd, http_transport=resolved.transport
                    )
                    try:
                        async with asyncio.timeout(CALL_TIMEOUT_SECONDS):
                            tools = await connection.connect()
                    except BaseException:
                        # Abandoning, not closing: a transport stuck in initialize never
                        # observes close's event, and waiting for it would hold this lock.
                        await _close_quietly(connection)
                        raise
                    entry = _PoolEntry(connection, tools, time.monotonic())
                    self._entries[key] = entry
                    self._ensure_retire_loop()
                entry.last_used = time.monotonic()
                return entry
        finally:
            gate.waiters -= 1
            self._reclaim_gate(key, gate)

    def _ensure_retire_loop(self) -> None:
        """Start the idle-retirement loop when the first connection becomes warm."""
        if self._retire_loop is None or self._retire_loop.done():
            self._retire_loop = asyncio.create_task(self._retire_idle())

    async def _retire_idle(self) -> None:
        """Close idle connections periodically; end once the pool holds none."""
        while self._entries:
            await asyncio.sleep(RETIREMENT_INTERVAL_SECONDS)
            now = time.monotonic()
            for key, entry in list(self._entries.items()):
                if now - entry.last_used > CONNECTION_IDLE_SECONDS:
                    del self._entries[key]
                    await _close_quietly(entry.connection)
                    gate = self._gates.get(key)
                    if gate is not None:
                        self._reclaim_gate(key, gate)

    async def list_tools(
        self,
        source: str,
        *,
        harness: str | None,
        cwd: Path | None,
        codex_home: Path | None,
        claude_launch_env: Mapping[str, str] | None,
    ) -> tuple[list[dict[str, Any]], dict[str, str]]:
        """The harness tool schemas the session can serve ``source`` with, and failures."""
        resolved, skipped = await asyncio.to_thread(
            _resolve_source, source, harness, cwd, codex_home, claude_launch_env
        )
        schemas: list[dict[str, Any]] = []
        for server in resolved:
            try:
                entry = await self._connection(server)
            except Exception:
                _logger.exception("Harness MCP server %r could not be listed", server.name)
                skipped[server.name] = "could not be reached"
                continue
            if len(entry.tools) > MAX_TOOLS_PER_SERVER:
                skipped[server.name] = "lists more tools than a check can read"
                continue
            schemas.extend(_tool_schema(server.name, tool) for tool in entry.tools)
        return schemas, skipped

    async def call(
        self,
        source: str,
        tool_name: str,
        arguments: Mapping[str, Any],
        *,
        harness: str | None,
        cwd: Path | None,
        codex_home: Path | None,
        claude_launch_env: Mapping[str, str] | None,
    ) -> str:
        """Call one harness tool, routed only to a server the session resolves."""
        if not tool_name.startswith(HARNESS_MCP_TOOL_PREFIX):
            raise LookupError(f"not a harness MCP tool name: {tool_name!r}")
        server_name, separator, bare_name = tool_name[len(HARNESS_MCP_TOOL_PREFIX) :].partition(
            "__"
        )
        if not separator or not bare_name:
            raise LookupError(f"not a harness MCP tool name: {tool_name!r}")
        resolved, _ = await asyncio.to_thread(
            _resolve_source, source, harness, cwd, codex_home, claude_launch_env
        )
        server = next((candidate for candidate in resolved if candidate.name == server_name), None)
        if server is None:
            raise LookupError(f"no harness MCP server serving tool {tool_name!r}")
        entry = await self._connection(server)
        async with asyncio.timeout(CALL_TIMEOUT_SECONDS):
            return await entry.connection.call_tool(bare_name, dict(arguments))

    async def shutdown(self) -> None:
        """Cancel retirement and close every warm connection, on runner shutdown."""
        loop, self._retire_loop = self._retire_loop, None
        if loop is not None:
            loop.cancel()
            with suppress(asyncio.CancelledError):
                await loop
        entries = list(self._entries.values())
        self._entries.clear()
        self._gates.clear()
        for entry in entries:
            await _close_quietly(entry.connection)


_pool = HarnessMcpPool()


async def list_harness_tools(
    source: str,
    *,
    harness: str | None,
    cwd: Path | None,
    codex_home: Path | None,
    claude_launch_env: Mapping[str, str] | None,
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """The session's harness tool schemas for ``source``, and the servers not listed."""
    return await _pool.list_tools(
        source,
        harness=harness,
        cwd=cwd,
        codex_home=codex_home,
        claude_launch_env=claude_launch_env,
    )


async def call_harness_tool(
    source: str,
    tool_name: str,
    arguments: Mapping[str, Any],
    *,
    harness: str | None,
    cwd: Path | None,
    codex_home: Path | None,
    claude_launch_env: Mapping[str, str] | None,
) -> str:
    """Call one harness tool of ``source`` by its ``harness_mcp__`` name."""
    return await _pool.call(
        source,
        tool_name,
        arguments,
        harness=harness,
        cwd=cwd,
        codex_home=codex_home,
        claude_launch_env=claude_launch_env,
    )


async def shutdown_harness_mcp() -> None:
    """Close the warm harness MCP connections, on runner shutdown."""
    await _pool.shutdown()
