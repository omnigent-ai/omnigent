"""The runner's bridge to a session's harness-configured MCP servers.

Configuration, admission and connection reuse follow the session's own launch
environment; anything that cannot be established for that session is refused, so the
check stays inconclusive. The scheduled README keeps the full lifecycle contract."""

from __future__ import annotations

import asyncio
import json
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
    ClaudeLaunchSelection,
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
# One check opens at most this many matching servers for a source, so
# subprocess growth cannot be proportional to configuration size; a larger
# resolution is declined whole.
MAX_SERVERS_PER_SOURCE = 8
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
    exact_env: bool = False

    @property
    def name(self) -> str:
        return self.server.summary["name"]

    @property
    def cache_key(self) -> str:
        """The identity of everything that decides the connection, transport included."""
        return f"{compute_server_hash(self.config, self.cwd)}:{self.transport}"


def _codex_launch_env_overrides(codex_home: Path | None) -> tuple[dict[str, str], str | None]:
    """The native app-server launcher's own environment overrides for one session.

    The launch runs the app-server with the filtered runner environment plus the
    private ``CODEX_HOME``, and a Databricks-profile launch pins
    ``DATABRICKS_HOST`` to the workspace origin its materialized provider names.
    Both are reproduced from the session's own private home, so a server that
    reads either variable sees the session's value, never the runner's ambient
    one. A materialized provider whose origin cannot be read back is not
    reproducible, and the discovery declines rather than let a server answer
    for the wrong account.
    """
    if codex_home is None:
        return {}, None
    overrides = {"CODEX_HOME": str(codex_home)}
    try:
        import tomllib

        config = tomllib.loads((codex_home / "config.toml").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        # The server listing declines separately on an unreadable config; the
        # overrides here only add what a readable one can prove.
        return overrides, None
    providers = config.get("model_providers") if isinstance(config, dict) else None
    if not isinstance(providers, dict):
        return overrides, None
    from urllib.parse import urlsplit

    from omnigent.databricks_ai_gateway import is_databricks_ai_gateway_url

    for provider in providers.values():
        if not isinstance(provider, dict):
            continue
        base_url = provider.get("base_url")
        if not isinstance(base_url, str) or not is_databricks_ai_gateway_url(base_url):
            continue
        origin = urlsplit(base_url)
        if not origin.scheme or not origin.netloc:
            return {}, "the codex provider's workspace origin cannot be reproduced"
        overrides["DATABRICKS_HOST"] = f"{origin.scheme}://{origin.netloc}"
        return overrides, None
    return overrides, None


def _resolve_source(
    source: str,
    harness: str | None,
    cwd: Path | None,
    codex_home: Path | None,
    claude_launch_env: Mapping[str, str] | None,
    claude_selection: ClaudeLaunchSelection | None = None,
) -> tuple[list[_ResolvedServer], dict[str, str]]:
    """The harness servers the session loads for ``source``, and the ones not usable.

    Every failure lands in the second mapping, which a listing reports so its check stays
    inconclusive. A server the session's own launch settings exclude (inheritance, saved
    disables) is simply absent: its launch never loads it, so it holds nothing new.
    """
    effective_launch_env = claude_launch_env
    if SESSION_MCP_HARNESSES.get(harness or "", "") == "codex" and (effective_launch_env is None):
        # The native app-server's environment is the filtered copy of this runner's
        # own environment, so its stdio MCP children run with exactly this — but
        # only when the session's app-server is the plain Codex binary. A
        # configured command or wrapper (an ``env`` wrapper that swaps a
        # credential variable, for example) runs the session with an
        # environment this resolution cannot reproduce, and a search with the
        # wrong credentials could return a complete empty answer for the wrong
        # account, so the discovery declines instead of contacting the source.
        from omnigent.config import load_effective_config
        from omnigent.harness_startup_config import resolve_codex_app_server_command

        if resolve_codex_app_server_command(load_effective_config(workspace=cwd)):
            return [], {"session": "configured codex app-server command"}
        from omnigent.inner.codex_executor import _clean_codex_env

        overrides, problem = _codex_launch_env_overrides(codex_home)
        if problem is not None:
            return [], {"session": problem}
        effective_launch_env = {**_clean_codex_env(), **overrides}
    try:
        configured = session_configured_mcp_servers(
            harness,
            cwd,
            codex_home=codex_home,
            claude_launch_env=effective_launch_env,
            claude_selection=claude_selection,
        )
    except ValueError as exc:
        return [], {"session": str(exc)}
    if effective_launch_env is None and configured:
        # Interpolation must never fall back to the runner's own environment: a
        # variable the session's launch does not carry is unknown to it, and the
        # runner's value could hold a credential the launch strips. Without the
        # launch environment the whole listing declines.
        return [], {"session": "launch environment of the session is unknown"}
    try:
        allow_entries, deny_entries = (
            _claude_mcp_admission(cwd, claude_launch_env, claude_selection)
            if SESSION_MCP_HARNESSES.get(harness or "", "") == "claude"
            else ([], [])
        )
    except ValueError as exc:
        # An unevaluable restriction cannot be guessed; the whole listing declines.
        return [], {"session": str(exc)}
    harness_key = SESSION_MCP_HARNESSES.get(harness or "", "")
    inheritance = resolve_mcp_inheritance(harness or "")
    excluded = active_disabled_entries(harness_key, runner_mcp_disabled_servers_active_harnesses())
    resolved: list[_ResolvedServer] = []
    skipped: dict[str, str] = {}
    identities: set[str] = set()
    ambiguous: set[str] = set()
    for server in configured:
        if server.summary["harness"] != harness_key:
            # Another harness's server is never started, even by a misreporting reader.
            continue
        name = server.summary["name"]
        if not server_matches_source(name, source):
            continue
        plugin = server.summary.get("plugin")
        # The same canonical identity from two layers is ambiguous: which layer wins is
        # the harness's launch precedence, not this listing's to guess, and a call must
        # never first-match between them.
        identity = f"plugin:{plugin}:{name}" if plugin else name
        if identity in identities:
            ambiguous.add(identity)
        identities.add(identity)
        if not inheritance.allows(identity):
            continue
        if harness_key == "claude" and _claude_project_disabled(
            server, cwd, claude_launch_env, claude_selection
        ):
            # Claude's own per-project disable list (`/mcp disable`) and the
            # `.mcp.json` approval fields: the launch refuses to connect these,
            # so the check never starts them either.
            continue
        if any(entry.server == name and entry.plugin == plugin for entry in excluded):
            continue
        if any(_restriction_matches(entry, server) for entry in deny_entries):
            # The session's launch would not load this server.
            continue
        if allow_entries and not _admitted_by_allowlist(allow_entries, server):
            continue
        if _needs_interactive_auth(server, effective_launch_env):
            skipped[name] = "needs an interactive sign-in"
            continue
        try:
            config, server_cwd, transport = effective_mcp_config(
                server, launch_env=effective_launch_env
            )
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
        resolved.append(
            _ResolvedServer(
                server,
                config,
                launch_cwd or server_cwd,
                transport,
                # A resolved launch environment means the child's env is exactly the
                # session's, never merged with the runner's own variables.
                exact_env=effective_launch_env is not None,
            )
        )
    if ambiguous:
        # Every duplicate identity the source could be served by is unusable, so the
        # listing fails instead of answering from whichever layer happened to come first.
        return [], {sorted(ambiguous)[0]: "is configured in more than one layer"}
    return resolved, skipped


def _claude_mcp_admission(
    cwd: Path | None,
    launch_env: Mapping[str, str] | None,
    selection: ClaudeLaunchSelection | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The (allow, deny) MCP entries the session's Claude launch applies, merged.

    ``allowedMcpServers`` and ``deniedMcpServers`` are read from the user, project and
    managed settings files that launch reads. A file that exists but is malformed, or an
    entry whose kind is not one Claude defines, raises: which servers the session loads
    is the launch's decision, and an unevaluable restriction cannot be guessed.

    :raises ValueError: When a restriction cannot be evaluated.
    """
    if cwd is None or launch_env is None:
        return [], []
    from omnigent.mcp_disabled_servers import _claude_inherited_settings_paths

    # The launch's own traversal: user, project, local and managed settings, including
    # every managed ``managed-settings.d`` drop-in, with its unreadable-directory
    # behaviour surfaced as an exception.
    sources = selection.setting_sources if selection is not None else None
    candidates = _claude_inherited_settings_paths(cwd, "claude-native", launch_env, sources)
    allow: list[dict[str, Any]] = []
    deny: list[dict[str, Any]] = []

    def collect(layer: Mapping[str, Any], origin: object) -> None:
        for key, collected in (("allowedMcpServers", allow), ("deniedMcpServers", deny)):
            entries = layer.get(key)
            if entries is None:
                continue
            if not isinstance(entries, list) or not all(
                isinstance(entry, dict) for entry in entries
            ):
                raise ValueError(f"malformed {key} in {origin}")
            for entry in entries:
                if not _known_restriction_entry(entry):
                    raise ValueError(f"an unevaluable {key} entry in {origin}")
                collected.append(entry)

    managed_roots = _managed_settings_roots()
    for path in candidates:
        data = _read_json_if_parseable(path)
        if data is None:
            if path.exists():
                raise ValueError(f"an unreadable settings file: {path}")
            continue
        if path in managed_roots and (
            "allowManagedMcpServersOnly" in data or "managedMcpServers" in data
        ):
            # Managed-only MCP mode restricts the session to administrator-pinned
            # servers, an execution and egress boundary the check does not
            # reproduce: the whole listing declines rather than model it.
            raise ValueError(f"managed-only MCP restrictions in {path}")
        collect(data, path)
    if selection is not None:
        # The launch's inline --settings layers apply in flag order, after the files.
        for layer in selection.settings_layers:
            collect(layer, "an inline --settings value")
    return allow, deny


def _managed_settings_roots() -> set[Path]:
    """Every managed settings file and drop-in an admission read may see."""
    from omnigent.onboarding import ambient

    roots: set[Path] = set()
    for managed in ambient.claude_code_platform_managed_settings_paths():
        roots.add(managed)
        drop_ins = managed.with_name("managed-settings.d")
        try:
            names = sorted(name for name in os.listdir(drop_ins) if name.endswith(".json"))
        except (FileNotFoundError, NotADirectoryError, OSError):
            continue
        roots.update(drop_ins / name for name in names)
    return roots


def _known_restriction_entry(entry: Mapping[str, Any]) -> bool:
    """Whether the entry is one of Claude Code's restriction kinds, well typed."""
    fields = set(entry)
    if fields == {"serverName"}:
        return isinstance(entry["serverName"], str)
    if fields == {"serverUrl"}:
        return isinstance(entry["serverUrl"], str)
    if fields == {"serverCommand"}:
        command = entry["serverCommand"]
        return isinstance(command, list) and all(isinstance(part, str) for part in command)
    return False


def _restriction_matches(entry: Mapping[str, Any], server: ConfiguredMcpServer) -> bool:
    """Whether one restriction entry matches the configured server.

    ``serverName`` matches exactly. ``serverUrl`` is a wildcard pattern against an
    HTTP server's URL; a stdio server has none, so it never matches. ``serverCommand``
    is the exact command array of a stdio server; an HTTP server has none.
    """
    from fnmatch import fnmatchcase

    if "serverName" in entry:
        # The launch matches the canonical identity, so a plugin server is
        # ``plugin:<plugin>:<server>`; only a bare server matches its bare name.
        plugin = server.summary.get("plugin")
        identity = (
            f"plugin:{plugin}:{server.summary['name']}" if plugin else server.summary["name"]
        )
        return entry["serverName"] == identity
    if "serverUrl" in entry:
        url = server.config.get("url")
        return (
            server.summary["transport"] == "http"
            and isinstance(url, str)
            and fnmatchcase(url, entry["serverUrl"])
        )
    if server.summary["transport"] != "stdio":
        return False
    command = entry.get("serverCommand")
    configured = server.config.get("command")
    arguments = server.config.get("args", [])
    if not isinstance(configured, str) or not isinstance(arguments, list):
        return False
    return command == [configured, *arguments]


def _admitted_by_allowlist(
    allow_entries: list[dict[str, Any]], server: ConfiguredMcpServer
) -> bool:
    """Whether the launch's allowlist admits the server, by the launch's own rules.

    Transport-specific allowlist entries override name admission, exactly as
    ``mcp_disabled_servers`` documents in its strict-mode checks: command entries
    admit stdio servers by command only, URL entries admit remote servers by URL
    only, and a name entry never admits a server through the other transport's
    rule.
    """
    if any("serverCommand" in entry for entry in allow_entries):
        if server.summary["transport"] == "stdio":
            return any(
                _restriction_matches(entry, server)
                for entry in allow_entries
                if "serverCommand" in entry
            )
    if any("serverUrl" in entry for entry in allow_entries):
        if server.summary["transport"] != "stdio":
            return any(
                _restriction_matches(entry, server)
                for entry in allow_entries
                if "serverUrl" in entry
            )
    return any(_restriction_matches(entry, server) for entry in allow_entries)


def _read_json_if_parseable(path: Path) -> dict[str, Any] | None:
    """One settings file, or ``None`` when absent or unreadable."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _claude_project_disabled(
    server: ConfiguredMcpServer,
    cwd: Path | None,
    launch_env: Mapping[str, str] | None,
    selection: ClaudeLaunchSelection | None,
) -> bool:
    """Whether Claude's own per-project selection excludes the server.

    Reads the user config's ``projects[<cwd>]`` entry — the same physical-path keys
    Claude uses — for the ``disabledMcpServers`` list ``/mcp disable`` writes and
    the ``disabledMcpjsonServers`` approval declines. A project ``.mcp.json`` server
    the launch did not approve (not in ``enabledMcpjsonServers``, and the launch
    settings did not set ``enableAllProjectMcpServers``) is one Claude would ask
    about at startup: the check cannot reproduce that answer, so it treats the
    server as excluded rather than start it.
    """
    if cwd is None:
        return False
    from fnmatch import fnmatchcase

    from omnigent.harnesses.claude_native.bridge import claude_global_config_path
    from omnigent.host.mcp_inventory import _read_config
    from omnigent.mcp_disabled_servers import claude_project_directories

    name = server.summary["name"]
    # Provenance first: a server a project `.mcp.json` defines needs the
    # project's approval, and missing approval metadata — no user config, no
    # `projects` map, no matching entry — is an empty approval set, not approval.
    from_project_file = any(
        isinstance((project_data := _read_config(directory / ".mcp.json", "claude project")), dict)
        and isinstance(project_data.get("mcpServers"), dict)
        and name in project_data["mcpServers"]
        for directory in claude_project_directories(cwd)
    )
    try:
        data = _read_config(claude_global_config_path(cwd, launch_env), "claude")
    except Exception:  # noqa: BLE001 — an unreadable config cannot be reproduced
        return True
    projects = data.get("projects") if isinstance(data, dict) else None
    project = None
    if isinstance(projects, dict):
        for directory in claude_project_directories(cwd):
            for key in (str(directory), os.path.realpath(directory)):
                entry = projects.get(key)
                if isinstance(entry, dict):
                    project = entry

    def listed(field: str) -> list[str]:
        if project is None:
            return []
        value = project.get(field)
        return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []

    disabled = listed("disabledMcpServers") + listed("disabledMcpjsonServers")
    if any(fnmatchcase(name, pattern) or name == pattern for pattern in disabled):
        return True
    if from_project_file:
        enabled = listed("enabledMcpjsonServers")
        if any(fnmatchcase(name, pattern) or name == pattern for pattern in enabled):
            return False
        if selection is not None and any(
            isinstance(layer, Mapping) and layer.get("enableAllProjectMcpServers") is True
            for layer in selection.settings_layers
        ):
            return False
        # An unapproved project server: the launch would ask about it at
        # startup, an answer the check cannot reproduce.
        return True
    return False


def _needs_interactive_auth(
    server: ConfiguredMcpServer, launch_env: Mapping[str, str] | None
) -> bool:
    """Whether the entry can only authenticate through a sign-in the runner cannot run.

    Codex keeps OAuth-managed entries with an ``oauth`` table; without a token variable
    the sign-in needs a browser, which a trigger check must never open.
    """
    if server.summary["harness"] != "codex" or "oauth" not in server.config:
        return False
    token_var = server.config.get("bearer_token_env_var")
    values = launch_env if launch_env is not None else {}
    return not (isinstance(token_var, str) and values.get(token_var))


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
                task = getattr(entry.connection, "_lifecycle_task", None) if entry else None
                if task is not None and task.done():
                    # A connection whose lifecycle ended cannot serve: evict it
                    # instead of refreshing its idle clock, and connect afresh.
                    del self._entries[key]
                    entry = None
                if entry is None:
                    connection = McpServerConnection(
                        resolved.config,
                        cwd=resolved.cwd,
                        http_transport=resolved.transport,
                        exact_env=resolved.exact_env,
                        discovery_limit=MAX_TOOLS_PER_SERVER,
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
        claude_selection: ClaudeLaunchSelection | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, str]]:
        """The harness tool schemas the session can serve ``source`` with, and failures."""
        resolved, skipped = await asyncio.to_thread(
            _resolve_source,
            source,
            harness,
            cwd,
            codex_home,
            claude_launch_env,
            claude_selection,
        )
        if len(resolved) > MAX_SERVERS_PER_SOURCE:
            # More matching servers than one check may open: opening each
            # would grow subprocesses with the configuration, so the whole
            # listing is declined and the check stays inconclusive.
            skipped[source] = "more matching servers than a check may open"
            return [], skipped
        schemas: list[dict[str, Any]] = []
        for server in resolved:
            try:
                entry = await self._connection(server)
            except Exception:
                _logger.exception("Harness MCP server %r could not be listed", server.name)
                skipped[server.name] = "could not be reached"
                continue
            if len(entry.tools) > MAX_TOOLS_PER_SERVER or entry.connection._discovery_overflowed:
                # More tools exist than the listing read, so the source's search tool
                # may be beyond it: the server is refused rather than certified absent.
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
        claude_selection: ClaudeLaunchSelection | None = None,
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
            _resolve_source,
            source,
            harness,
            cwd,
            codex_home,
            claude_launch_env,
            claude_selection,
        )
        matches = [candidate for candidate in resolved if candidate.name == server_name]
        if len(matches) != 1:
            # Never first-match: one server is the listing's answer, and anything else
            # is a refusal the check reads as inconclusive.
            raise LookupError(f"no single harness MCP server serving tool {tool_name!r}")
        server = matches[0]
        entry = await self._connection(server)
        try:
            async with asyncio.timeout(CALL_TIMEOUT_SECONDS):
                return await entry.connection.call_tool(bare_name, dict(arguments))
        except BaseException:
            # A failed or timed-out call leaves the connection unusable: evict it
            # so the next check reconnects instead of reusing it forever.
            key = server.cache_key
            if self._entries.get(key) is entry:
                del self._entries[key]
            await _close_quietly(entry.connection)
            raise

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
    claude_selection: ClaudeLaunchSelection | None = None,
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """The session's harness tool schemas for ``source``, and the servers not listed."""
    return await _pool.list_tools(
        source,
        harness=harness,
        cwd=cwd,
        codex_home=codex_home,
        claude_launch_env=claude_launch_env,
        claude_selection=claude_selection,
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
    claude_selection: ClaudeLaunchSelection | None = None,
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
        claude_selection=claude_selection,
    )


async def shutdown_harness_mcp() -> None:
    """Close the warm harness MCP connections, on runner shutdown."""
    await _pool.shutdown()
