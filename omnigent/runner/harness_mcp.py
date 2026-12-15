"""The runner's bridge to a session's harness-configured MCP servers.

Configuration, admission and connection reuse follow the session's own launch
environment; anything that cannot be established for that session is refused, so the
check stays inconclusive. The scheduled README keeps the full lifecycle contract."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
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
from omnigent.server.scheduled.trigger_check import server_matches_source
from omnigent.spec.types import MCPServerConfig
from omnigent.tools.mcp import McpServerConnection, McpToolDef, _normalize_input_schema

_logger = logging.getLogger(__name__)

# Harness tools carry their own namespace, so a check's bare-name matching keeps working
# and a harness tool can never be confused with a session's ``<server>__<tool>`` name.
HARNESS_MCP_TOOL_PREFIX = "harness_mcp__"
# One runner call of a trigger check is bounded by the same timeout on the server, so a
# stuck harness server never outlives the check that asked for it.
CALL_TIMEOUT_SECONDS = 20.0
# Opening a server — spawn, initialize and the tools listing — is bounded on
# its own, so a check's shortened call deadline never falls on its startup.
CONNECT_TIMEOUT_SECONDS = 20.0
# A server that lists more tools than this is reported instead of listed, so one listing
# stays bounded.
MAX_TOOLS_PER_SERVER = 500
# One check opens at most this many matching servers for a source, so
# subprocess growth cannot be proportional to configuration size; a larger
# resolution is declined whole.
MAX_SERVERS_PER_SOURCE = 8
# Rendered size of one harness listing's schemas, before a check's selection keeps only
# its search tools; a larger listing is declined here instead of rendered.
MAX_LISTING_BYTES = 2 * 1024 * 1024


# Variables that choose where an HTTP connection goes and which certificates it trusts.
# The check's client reads them from the runner, so a session with other values declines.
_TRANSPORT_ENV = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "NODE_EXTRA_CA_CERTS",
)
# Variables that locate the Claude configuration a listing reads.
_CONFIG_LOCATION_ENV = ("HOME", "CLAUDE_CONFIG_DIR")


def _transport_env_differs(launch_env: Mapping[str, str] | None) -> bool:
    """Whether the session's HTTP routing or trust settings differ from the runner's."""
    if launch_env is None:
        return False
    return any(launch_env.get(key) != os.environ.get(key) for key in _TRANSPORT_ENV)


def harness_tool_name(server_name: str, tool_name: str) -> str:
    """The listed name of one harness tool: ``harness_mcp__<server>__<tool>``."""
    return f"{HARNESS_MCP_TOOL_PREFIX}{server_name}__{tool_name}"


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


def _codex_launch_env(codex_home: Path | None) -> dict[str, str] | None:
    """The environment the session's latest app-server launch ran with, or ``None``.

    The launcher records what it adds to the runner's filtered environment (the
    private ``CODEX_HOME``, a Databricks profile's ``DATABRICKS_HOST``, ...), so a
    server sees the session's values, never the runner's ambient ones or a guess
    from the providers the private home lists.
    """
    if codex_home is None:
        return None
    from omnigent.harnesses.codex_native.bridge import bridge_dir_for_codex_home, read_launch_env
    from omnigent.inner.codex_executor import _clean_codex_env

    return read_launch_env(bridge_dir_for_codex_home(codex_home), _clean_codex_env())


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
        # Custom app-server wrappers may change credentials; decline when their
        # launch environment cannot be reproduced.
        from omnigent.config import load_effective_config
        from omnigent.harness_startup_config import resolve_codex_app_server_command

        if resolve_codex_app_server_command(load_effective_config(workspace=cwd)):
            return [], {"session": "configured codex app-server command"}
        effective_launch_env = _codex_launch_env(codex_home)
        if effective_launch_env is None:
            return [], {"session": "launch environment of the session is unknown"}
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
        # Interpolation must never fall back to the runner's own environment;
        # without the launch environment the whole listing declines.
        return [], {"session": "launch environment of the session is unknown"}
    try:
        allow_entries, deny_entries, gated_rules, settings_env = (
            _claude_mcp_admission(cwd, claude_launch_env, claude_selection)
            if SESSION_MCP_HARNESSES.get(harness or "", "") == "claude"
            else ([], [], [], {})
        )
    except ValueError as exc:
        # An unevaluable restriction cannot be guessed; the whole listing declines.
        return [], {"session": str(exc)}
    if settings_env and effective_launch_env is not None:
        if any(
            settings_env.get(key, effective_launch_env.get(key)) != effective_launch_env.get(key)
            for key in _CONFIG_LOCATION_ENV
        ):
            # The configuration above was read where the process environment points.
            return [], {"session": "Claude settings move the session's configuration"}
        # Claude applies its settings' env inside the CLI, so its servers see them.
        effective_launch_env = {**effective_launch_env, **settings_env}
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
        if _claude_permission_gates(gated_rules, server):
            # Claude would deny or ask before calling this server's tools; a
            # check cannot answer that, so the listing declines.
            skipped[name] = "has tools Claude's permission rules deny or ask about"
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
        if config.transport == "http" and _transport_env_differs(effective_launch_env):
            # The check's HTTP client follows the runner's proxy and certificate
            # settings, so a session with others could reach the source another way.
            skipped[name] = "its session's proxy or certificate settings differ from the runner's"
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
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str], dict[str, str]]:
    """The (allow, deny) MCP entries the session's Claude launch applies, merged, its
    ``permissions.deny``/``permissions.ask`` rules that name MCP tools, and the ``env``
    its settings apply inside the CLI (which the process environment does not show).

    ``allowedMcpServers`` and ``deniedMcpServers`` are read from the user, project and
    managed settings files that launch reads. A file that exists but is malformed, or an
    entry whose kind is not one Claude defines, raises: which servers the session loads
    is the launch's decision, and an unevaluable restriction cannot be guessed.

    :raises ValueError: When a restriction cannot be evaluated, or settings layers set
        one environment variable to different values (the winner is not established).
    """
    if cwd is None or launch_env is None:
        return [], [], [], {}
    from omnigent.mcp_disabled_servers import _claude_inherited_settings_paths

    # The launch's own traversal: user, project, local and managed settings, including
    # every managed ``managed-settings.d`` drop-in, with its unreadable-directory
    # behaviour surfaced as an exception.
    sources = selection.setting_sources if selection is not None else None
    candidates = _claude_inherited_settings_paths(cwd, "claude-native", launch_env, sources)
    allow: list[dict[str, Any]] = []
    deny: list[dict[str, Any]] = []
    gated: list[str] = []
    settings_env: dict[str, str] = {}

    def collect(layer: Mapping[str, Any], origin: object) -> None:
        env = layer.get("env")
        if env is not None:
            if not isinstance(env, dict) or not all(
                isinstance(key, str) and isinstance(value, str) for key, value in env.items()
            ):
                raise ValueError(f"malformed env in {origin}")
            for key, value in env.items():
                if settings_env.setdefault(key, value) != value:
                    raise ValueError(f"settings layers set {key} to different values")
        permissions = layer.get("permissions")
        if permissions is not None:
            if not isinstance(permissions, dict):
                raise ValueError(f"malformed permissions in {origin}")
            for key in ("deny", "ask"):
                rules = permissions.get(key)
                if rules is None:
                    continue
                if not isinstance(rules, list) or not all(isinstance(rule, str) for rule in rules):
                    raise ValueError(f"malformed permissions.{key} in {origin}")
                gated.extend(rule for rule in rules if rule.startswith("mcp__"))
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
        # The launch's effective inline --settings value applies after the files.
        for layer in selection.settings_layers:
            collect(layer, "an inline --settings value")
    return allow, deny, gated, settings_env


def _claude_tool_server_name(name: str) -> str:
    """A server name as Claude writes it in ``mcp__<server>__<tool>`` tool names."""
    return re.sub(r"[^A-Za-z0-9_-]", "_", name)


def _claude_permission_gates(rules: list[str], server: ConfiguredMcpServer) -> bool:
    """Whether a deny or ask rule could name one of ``server``'s tools.

    Matched on the rule's server part, normalized as Claude names tools; a plugin
    server's name may carry a plugin prefix, so a suffix match counts too, and a
    wildcard server part is assumed to match.
    """
    wanted = _claude_tool_server_name(server.summary["name"])
    for rule in rules:
        server_part = rule[len("mcp__") :].split("__", 1)[0]
        if "*" in server_part or server_part == wanted or server_part.endswith("_" + wanted):
            return True
    return False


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
    from omnigent.spec.skill_sources import read_config_text

    try:
        data = json.loads(read_config_text(path))
    except (OSError, ValueError, RecursionError):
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
    # A strict launch loads no project server at all, so a launch-named server
    # sharing a project entry's name is never one; elsewhere a shared name is
    # already a listing configured in two layers, which declines.
    strict = selection is not None and selection.strict_mcp_config
    from_project_file = not strict and any(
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


async def _open_harness_connection(
    resolved: _ResolvedServer,
) -> tuple[McpServerConnection, list[McpToolDef]]:
    """Open one harness server's connection and list its tools, for one request.

    A server that never finishes initializing is abandoned within the call
    timeout: its lifecycle task is cancelled, which terminates its subprocess,
    before the failure reaches the caller.
    """
    connection = McpServerConnection(
        resolved.config,
        cwd=resolved.cwd,
        http_transport=resolved.transport,
        exact_env=resolved.exact_env,
        discovery_limit=MAX_TOOLS_PER_SERVER,
    )
    try:
        async with asyncio.timeout(CONNECT_TIMEOUT_SECONDS):
            tools = await connection.connect()
    except BaseException:
        await _close_quietly(connection)
        raise
    return connection, tools


async def list_harness_tools(
    source: str,
    *,
    harness: str | None,
    cwd: Path | None,
    codex_home: Path | None,
    claude_launch_env: Mapping[str, str] | None,
    claude_selection: ClaudeLaunchSelection | None = None,
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """The session's harness tool schemas for ``source``, and the servers not listed.

    The connections live for this call: each server is opened, listed and
    closed before returning, on every path — errors, timeouts and cancellation
    included — so nothing persists between checks and no idle lifetime exists.
    """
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
    try:
        async with asyncio.timeout(CALL_TIMEOUT_SECONDS):
            for server in resolved:
                try:
                    connection, tools = await _open_harness_connection(server)
                except Exception:
                    _logger.exception("Harness MCP server %r could not be listed", server.name)
                    skipped[server.name] = "could not be reached"
                    continue
                try:
                    if len(tools) > MAX_TOOLS_PER_SERVER or connection._discovery_overflowed:
                        # More tools exist than the listing read, so the source's
                        # search tool may be beyond it: the server is refused rather
                        # than certified absent.
                        skipped[server.name] = "lists more tools than a check can read"
                        continue
                    schemas.extend(_tool_schema(server.name, tool) for tool in tools)
                finally:
                    await _close_quietly(connection)
    except TimeoutError:
        # The whole operation, cleanup included, shares one bound; an
        # exhausted one declines with its reason.
        skipped["session"] = "harness discovery timed out"
        return [], skipped
    if not await asyncio.to_thread(_within_listing_bytes, schemas):
        skipped["session"] = "the harness listing is larger than a check reads"
        return [], skipped
    return schemas, skipped


def _within_listing_bytes(schemas: list[dict[str, Any]]) -> bool:
    """Whether the schemas render within ``MAX_LISTING_BYTES``, stopping at the bound."""
    total = 0
    for schema in schemas:
        total += len(json.dumps(schema, default=str).encode("utf-8"))
        if total > MAX_LISTING_BYTES:
            return False
    return True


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
    """Call one harness tool of ``source`` by its ``harness_mcp__`` name.

    The connection lives for this call: the server is opened, called and
    closed before returning, on every path, so nothing persists between checks.
    """
    if not tool_name.startswith(HARNESS_MCP_TOOL_PREFIX):
        raise LookupError(f"not a harness MCP tool name: {tool_name!r}")
    server_name, separator, bare_name = tool_name[len(HARNESS_MCP_TOOL_PREFIX) :].partition("__")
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
    connection: McpServerConnection | None = None
    try:
        async with asyncio.timeout(CALL_TIMEOUT_SECONDS):
            connection, _tools = await _open_harness_connection(matches[0])
            return await connection.call_tool(bare_name, dict(arguments))
    finally:
        if connection is not None:
            await _close_quietly(connection)
