"""Host-owned inventory of the user-level MCP servers each harness loads.

Only names and non-secret metadata leave the inventory response: ``env``, headers, stdio
``command``/``args`` and full URLs routinely carry tokens, so they are dropped.

Per-server account state comes from ``mcp-auth-status.json`` (see
``docs/MCP_AUTH_STATUS.md``); it can only mark known servers and name an http(s) page.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from stat import S_ISREG
from urllib.parse import urlsplit

from omnigent.host.frames import mcp_account_fields
from omnigent.spec.skill_sources import (
    SkillSourceContext,
    _enabled_plugin_keys,
    _plugin_asset_id,
    _plugin_install_paths,
    _read_json,
)

_logger = logging.getLogger(__name__)

MCP_INVENTORY_CACHE_TTL_SECONDS = 60.0
# Omnigent injects its own relay under this name; it is not user config.
OMNIGENT_RELAY_SERVER = "omnigent"
#: Where a host-side sign-in manager reports per-server account state (under ``$HOME``).
MCP_AUTH_STATUS_RELPATH = Path(".omnigent") / "mcp-auth-status.json"
#: Absolute path to use instead, for a deployment whose ``$HOME`` is read-only or
#: sandboxed and whose sign-in manager must write somewhere else.
MCP_AUTH_STATUS_ENV = "OMNIGENT_MCP_AUTH_STATUS_FILE"
#: The report is a short list; a larger file is treated as unreadable rather than parsed
#: on every poll.
MCP_AUTH_STATUS_MAX_BYTES = 64 * 1024
#: Signature of the file state already warned about, so a poll loop logs once per change.
_warned_auth_status: tuple[int, int] | None = None

McpServerSummary = dict[str, str]
#: ``(harness, name)`` → the ``auth_status`` / ``sign_in_url`` keys to add to its summary.
AuthStatusOverlay = dict[tuple[str, str], dict[str, str]]


@dataclass
class ConfiguredMcpServer:
    """Raw configuration stays on the host; only summary is sent to the server."""

    summary: McpServerSummary
    config: Mapping[str, object]
    plugin_root: Path | None = None


def _summary(
    name: object,
    config: object,
    harness: str,
    plugin: str | None = None,
    managed: bool = False,
) -> McpServerSummary | None:
    """Reduce one server entry to its name, transport, and at most a URL host.

    ``scope`` stays ``user`` for older servers; enterprise config is flagged via
    ``managed``.
    """
    if not isinstance(name, str) or not name or name == OMNIGENT_RELAY_SERVER:
        return None
    if not isinstance(config, Mapping) or config.get("enabled") is False:
        return None
    url = config.get("url")
    kind = config.get("type")
    if isinstance(url, str) and url:
        transport = "http"
    elif isinstance(config.get("command"), str) or kind == "stdio":
        transport = "stdio"
    elif kind in ("http", "sse", "streamable-http"):
        transport = "http"
    else:
        return None
    summary = {"name": name, "harness": harness, "transport": transport, "scope": "user"}
    if managed:
        summary["managed"] = "true"
    if plugin is not None:
        summary["plugin"] = plugin
    if transport == "http" and isinstance(url, str):
        try:
            host = urlsplit(url).hostname
        except ValueError:
            host = None
        if host:
            summary["url_host"] = host
    return summary


def _servers_in(data: Mapping[str, object] | None) -> Mapping[str, object]:
    """Return the ``mcpServers`` table of a JSON config, or an empty mapping."""
    servers = data.get("mcpServers") if data is not None else None
    return servers if isinstance(servers, Mapping) else {}


def _read_config(path: Path, harness: str) -> Mapping[str, object] | None:
    """Read a JSON config, logging (not raising) when it exists but is unreadable."""
    data = _read_json(path)
    if data is None and path.exists():
        _logger.warning("Skipping unreadable %s MCP config at %s", harness, path)
    return data


def _managed_mcp_paths() -> tuple[Path, ...]:
    """Claude Code's enterprise MCP config locations on this platform."""
    from omnigent.onboarding.ambient import claude_code_managed_mcp_paths

    return claude_code_managed_mcp_paths()


def managed_claude_mcp_config() -> tuple[bool, Mapping[str, object]]:
    """Whether Claude Code's ``managed-mcp.json`` exists, and the servers it pins.

    Like Claude Code, an unreadable file still counts as present but pins nothing.

    :returns: ``(present, mcpServers table)``, e.g. ``(False, {})`` on an ordinary install.
    """
    paths = _managed_mcp_paths()
    # The first readable, object-shaped file decides, as Claude Code (and
    # ``claude_managed_gateway``) read this chain: a lower-precedence file is
    # ignored even when the winning one pins no servers.
    for path in paths:
        data = _read_config(path, "claude managed")
        if data is not None:
            return True, _servers_in(data)
    return any(os.path.exists(path) for path in paths), {}


def _claude_servers(
    home: Path,
    env: Mapping[str, str],
    cwd: Path | None = None,
    unreadable: list[Path] | None = None,
    *,
    session_config: bool = False,
    selection: ClaudeLaunchSelection | None = None,
) -> list[ConfiguredMcpServer]:
    """Claude Code's managed ``mcpServers``, or else its user-scope and enabled-plugin ones.

    With ``cwd``, the layers a session working there also loads are included: the project
    ``.mcp.json`` files and the per-project entries of the user ``.claude.json``. An
    existing-but-unreadable layer is collected into ``unreadable`` when given; the
    session resolver turns that into a refusal rather than a silently thinner listing.

    A session's launch selection adds the ``--mcp-config`` tables' servers, and with
    ``--strict-mcp-config`` drops the user, project and plugin layers entirely, as the
    launch itself does.
    """
    managed_present, managed_table = managed_claude_mcp_config()
    out = [
        ConfiguredMcpServer(summary, config)
        for name, config in managed_table.items()
        if isinstance(config, Mapping)
        and (summary := _summary(name, config, "claude", managed=True)) is not None
    ]
    if managed_present:
        # The enterprise config keeps exclusive control: Claude Code loads no other server.
        return out
    configured = env.get("CLAUDE_CONFIG_DIR")
    config_dir = Path(configured).expanduser() if configured else None
    config_home = config_dir or home
    strict = session_config and selection is not None and selection.strict_mcp_config
    if not strict:
        # ``--strict-mcp-config`` loads only the servers the launch names itself, so
        # the user config, the project layers and the plugin layers all drop out.
        if session_config:
            from omnigent.harnesses.claude_native.bridge import claude_global_config_path

            # The terminal's own selection: legacy config, custom-OAuth file and a
            # custom config directory, exactly as the launch reads it.
            user_config = claude_global_config_path(cwd, env)
        else:
            user_config = config_home / ".claude.json"
        data = _read_config(user_config, "claude")
        if data is None and unreadable is not None and user_config.exists():
            unreadable.append(user_config)
        out += [
            ConfiguredMcpServer(summary, config)
            for name, config in _servers_in(data).items()
            if isinstance(config, Mapping)
            and (summary := _summary(name, config, "claude")) is not None
        ]
        if cwd is not None:
            out += _claude_project_config_servers(data, cwd, unreadable)
    ctx = SkillSourceContext(
        # A session resolves its plugins with the project's settings tiers in scope:
        # roots carry <workspace>/.claude/settings(.local).json, whose enabledPlugins
        # overrides the user's, exactly as the launch's discovery does.
        roots=(cwd,) if cwd is not None else (),
        home=home,
        skills_filter="all",
        bundle_dir=None,
        claude_config_dir=config_dir,
        is_native=True,
    )
    if not strict:
        if (
            session_config
            and selection is not None
            and _launch_changes_plugin_enablement(selection)
        ):
            # Decline launches that narrow settings sources or set plugin
            # enablement inline.
            raise ValueError("the launch changes plugin enablement")
        if session_config and unreadable is not None:
            # A session check refuses to certify a listing built over unreadable
            # plugin layers; the host inventory UI keeps its best-effort behaviour.
            _collect_unreadable_plugin_layers(ctx, unreadable)
            from omnigent.spec.skill_sources import _claude_user_dir

            managed = _claude_user_dir(ctx) / "plugins" / "managed_plugins.json"
            if managed.exists():
                data = _read_json(managed)
                managed_keys = data.get("managed_plugins") if isinstance(data, dict) else None
                if not isinstance(managed_keys, list):
                    # The managed tier force-enables plugins; a file that exists
                    # but cannot be read into that shape could hold any of them,
                    # so the session listing refuses rather than omit them.
                    unreadable.append(managed)
            skipped: set[str] | None = set()
        else:
            skipped = None
        install_paths = _plugin_install_paths(ctx, _enabled_plugin_keys(ctx), skipped)
        if skipped:
            # An enabled plugin whose installation cannot be resolved or
            # accessed could hold any server; a listing that silently omitted it
            # could certify "nothing new" over a thinner set. The host
            # inventory UI keeps its best-effort behaviour.
            raise ValueError(
                "an enabled plugin's installation cannot be resolved: "
                + ", ".join(sorted(skipped))
            )
        for key, install_path in install_paths.items():
            plugin = key.split("@", 1)[0]
            manifest = _read_json(install_path / ".claude-plugin" / "plugin.json")
            tables = [_servers_in(_read_json(install_path / ".mcp.json")), _servers_in(manifest)]
            if session_config and unreadable is not None:
                for layer in (
                    install_path / ".claude-plugin" / "plugin.json",
                    install_path / ".mcp.json",
                ):
                    if layer.exists() and _read_json(layer) is None and layer not in unreadable:
                        unreadable.append(layer)
            seen: set[str] = set()
            for table in tables:
                for name, config in table.items():
                    summary = _summary(name, config, "claude", plugin)
                    if (
                        isinstance(config, Mapping)
                        and summary is not None
                        and summary["name"] not in seen
                    ):
                        seen.add(summary["name"])
                        summary["source_id"] = _plugin_asset_id(key, "mcp", summary["name"])
                        out.append(ConfiguredMcpServer(summary, config, install_path))
    if selection is not None:
        for table in selection.mcp_config_tables:
            out += [
                ConfiguredMcpServer(summary, config)
                for name, config in _servers_in(table).items()
                if isinstance(config, Mapping)
                and (summary := _summary(name, config, "claude")) is not None
            ]
    return out


def _launch_changes_plugin_enablement(selection: ClaudeLaunchSelection) -> bool:
    """Whether the launch's settings layers or sources could change plugin enablement."""
    if any("enabledPlugins" in layer for layer in selection.settings_layers):
        return True
    sources = selection.setting_sources
    return sources is not None and set(sources) != {"user", "project", "local"}


def _collect_unreadable_plugin_layers(ctx: SkillSourceContext, unreadable: list[Path]) -> None:
    """Report plugin settings and registry files that exist but cannot be read.

    An applicable layer that cannot be read could hold any server, so a session
    listing refuses rather than silently omit it.
    """
    from omnigent.spec.skill_sources import (
        _claude_user_dir,
        _enabled_plugin_settings_files,
    )

    for settings in _enabled_plugin_settings_files(ctx):
        if settings.exists() and _read_json(settings) is None and settings not in unreadable:
            unreadable.append(settings)
    registry = _claude_user_dir(ctx) / "plugins" / "installed_plugins.json"
    if registry.exists() and _read_json(registry) is None and registry not in unreadable:
        unreadable.append(registry)


def _claude_project_config_servers(
    data: Mapping[str, object] | None, cwd: Path, unreadable: list[Path] | None = None
) -> list[ConfiguredMcpServer]:
    """Claude Code's session-directory layers: project ``.mcp.json`` files and per-project
    entries of the user ``.claude.json``, keyed by absolute directory."""
    from omnigent.mcp_disabled_servers import claude_project_directories

    directories = claude_project_directories(cwd)
    out = []
    for directory in directories:
        project_config = directory / ".mcp.json"
        project_data = _read_config(project_config, "claude project")
        if project_data is None and unreadable is not None and project_config.exists():
            unreadable.append(project_config)
        out += [
            ConfiguredMcpServer(summary, config)
            for name, config in _servers_in(project_data).items()
            if isinstance(config, Mapping)
            and (summary := _summary(name, config, "claude")) is not None
        ]
    projects = data.get("projects") if data is not None else None
    if not isinstance(projects, Mapping):
        return out
    # Claude keys projects by its physical working directory, so a symlinked
    # workspace matches by its resolved path too.
    wanted = {
        key for directory in directories for key in (str(directory), os.path.realpath(directory))
    }
    for project_path, project in projects.items():
        if not isinstance(project_path, str) or project_path not in wanted:
            continue
        project_data = project if isinstance(project, Mapping) else None
        out += [
            ConfiguredMcpServer(summary, config)
            for name, config in _servers_in(project_data).items()
            if isinstance(config, Mapping)
            and (summary := _summary(name, config, "claude")) is not None
        ]
    return out


def _codex_servers_in(config: Mapping[str, object]) -> list[ConfiguredMcpServer]:
    """The configured entries of one parsed Codex config's ``[mcp_servers]`` table."""
    servers = config.get("mcp_servers")
    if not isinstance(servers, Mapping):
        return []
    return [
        ConfiguredMcpServer(summary, table)
        for name, table in servers.items()
        if isinstance(table, Mapping) and (summary := _summary(name, table, "codex")) is not None
    ]


def _read_codex_home_config(path: Path, label: str) -> Mapping[str, object] | None:
    """One Codex ``config.toml``; ``None`` when missing, unreadable, or unparsable."""
    try:
        config = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        _logger.warning("Skipping unreadable %s MCP config at %s", label, path)
        return None
    return config if isinstance(config, Mapping) else None


def _codex_servers() -> list[ConfiguredMcpServer]:
    """``[mcp_servers.*]`` tables from the user's Codex ``config.toml``."""
    from omnigent.inner.codex_executor import _codex_home_config_source_from_env

    config = _read_codex_home_config(_codex_home_config_source_from_env() / "config.toml", "codex")
    return _codex_servers_in(config) if config is not None else []


def session_codex_servers(codex_home: Path, cwd: Path) -> list[ConfiguredMcpServer]:
    """The MCP servers one Codex-native session's private ``CODEX_HOME`` loads.

    The session's launch materializes its effective user-level and profile servers into
    this home's ``config.toml`` (minus the Omnigent relay, which is excluded here), so
    the table read here is the session's own set. Launch-time disable overrides are the
    caller's to apply, as they are derived from the shared saved-disable decisions.

    :raises ValueError: When the home's configuration cannot be resolved: no private
        home yet, an unreadable or unparsable config, or any other applicable layer
        (system, trusted project, managed) also defining MCP entries — such a layer can
        override or disable an entry the private table names, so the private reading
        alone cannot stand in for the session's effective set.
    """
    from omnigent.mcp_disabled_servers import codex_foreign_layer_servers

    config = _read_codex_home_config(codex_home / "config.toml", "codex session")
    if config is None:
        raise ValueError(f"the session's Codex home has no readable config: {codex_home}")
    unreadable: list[Path] = []
    foreign = codex_foreign_layer_servers(codex_home, cwd, unreadable) - {OMNIGENT_RELAY_SERVER}
    if unreadable:
        raise ValueError(f"an unreadable Codex layer: {unreadable[0]}")
    if foreign:
        raise ValueError(
            f"Codex layers beyond the session home also define servers: {sorted(foreign)[0]}"
        )
    return _codex_servers_in(config)


def _cursor_servers(home: Path) -> list[ConfiguredMcpServer]:
    """Global ``~/.cursor/mcp.json``, shared by the Cursor app and ``cursor-agent``."""
    data = _read_config(home / ".cursor" / "mcp.json", "cursor")
    return [
        ConfiguredMcpServer(summary, config)
        for name, config in _servers_in(data).items()
        if isinstance(config, Mapping)
        and (summary := _summary(name, config, "cursor")) is not None
    ]


def _pi_servers(env: Mapping[str, str]) -> list[ConfiguredMcpServer]:
    """``mcp.json`` in Pi's agent dir, which managed Pi sessions link into their own.

    An entry with no ``command``, ``url`` or ``type`` only overrides a server Pi
    defines elsewhere, so ``_summary`` leaves it out.
    """
    from omnigent.harnesses.pi_native.credentials import global_pi_agent_dir

    data = _read_config(global_pi_agent_dir(env=env) / "mcp.json", "pi")
    return [
        ConfiguredMcpServer(summary, config)
        for name, config in _servers_in(data).items()
        if isinstance(config, Mapping) and (summary := _summary(name, config, "pi")) is not None
    ]


def configured_mcp_servers() -> list[ConfiguredMcpServer]:
    """List user-level MCP servers across Claude, Codex, Cursor, and Pi on this host.

    Each harness is read independently, so a missing or broken config for one
    never hides another's servers.
    """
    home = Path.home()
    readers = (
        ("claude", lambda: _claude_servers(home, os.environ)),
        ("codex", _codex_servers),
        ("cursor", lambda: _cursor_servers(home)),
        ("pi", lambda: _pi_servers(os.environ)),
    )
    out: list[ConfiguredMcpServer] = []
    for harness, read in readers:
        try:
            out.extend(read())
        except Exception:
            _logger.exception("MCP inventory failed for %s", harness)
    return out


@dataclass(frozen=True)
class ClaudeLaunchSelection:
    """Launch arguments that change which MCP servers the session's Claude loads.

    ``settings_layers`` holds the launch's effective ``--settings`` object (Claude
    honours only the last flag); it joins the settings files for MCP allow/deny
    evaluation. ``mcp_config_tables`` are the
    parsed ``--mcp-config`` objects, whose servers join the inventory. With
    ``strict_mcp_config`` only those servers count. ``setting_sources`` narrows the
    settings files the launch reads, as ``--setting-sources`` spells them.
    """

    settings_layers: tuple[Mapping[str, object], ...] = ()
    mcp_config_tables: tuple[Mapping[str, object], ...] = ()
    strict_mcp_config: bool = False
    setting_sources: tuple[str, ...] | None = None


#: Canonical executor ids whose sessions this inventory resolves, by the inventory key
#: that holds them. Claude reads its user and project layers; a native Codex session
#: reads its private per-session home. Other harnesses (Cursor, Pi) keep their session
#: configuration in merged or session-owned state this host inventory cannot see, so
#: their sessions decline rather than read a partial set.
SESSION_MCP_HARNESSES: dict[str, str] = {
    "claude-native": "claude",
    "claude-sdk": "claude",
    "codex-native": "codex",
    "codex": "codex",
}


def session_configured_mcp_servers(
    executor: str | None,
    cwd: Path | None,
    *,
    codex_home: Path | None = None,
    claude_launch_env: Mapping[str, str] | None = None,
    claude_selection: ClaudeLaunchSelection | None = None,
) -> list[ConfiguredMcpServer]:
    """The harness-configured servers one session of ``executor`` working in ``cwd`` loads.

    Claude reads its user and project layers through the session's own launch environment
    and config selection; a native Codex session reads its private per-session home; other
    harnesses decline. Duplicated names stay visible for the caller to refuse."""
    key = SESSION_MCP_HARNESSES.get(executor or "")
    if key is None:
        raise ValueError(f"no harness MCP configuration for executor {executor!r}")
    if key == "codex":
        if executor != "codex-native" or codex_home is None:
            # A plain Codex session keeps its home in unmanaged per-run state, and a
            # native session without a home has not launched yet.
            raise ValueError(f"no resolvable private CODEX_HOME for executor {executor!r}")
        if cwd is None:
            raise ValueError("the session's working directory is unknown for harness 'codex'")
        return session_codex_servers(codex_home, cwd)
    if cwd is None:
        raise ValueError(f"the session's working directory is unknown for harness {key!r}")
    if claude_launch_env is None:
        # The session's terminal may select another config directory or OAuth file;
        # without its launch environment the ambient one is a guess.
        raise ValueError(f"the launch environment of the {executor!r} session is unknown")
    home = Path(claude_launch_env.get("HOME") or Path.home())
    unreadable: list[Path] = []
    servers = _claude_servers(
        home,
        dict(claude_launch_env),
        cwd,
        unreadable=unreadable,
        session_config=True,
        selection=claude_selection,
    )
    if unreadable:
        # A layer that exists but cannot be read could hold any server, so the listing
        # refuses rather than silently omitting it.
        raise ValueError(f"an unreadable harness MCP layer: {unreadable[0]}")
    return servers


def find_configured_server(
    harness: str,
    name: str,
    plugin: str | None = None,
    source_id: str | None = None,
    *,
    servers: list[ConfiguredMcpServer] | None = None,
) -> ConfiguredMcpServer:
    """Resolve one inventory identity, rejecting stale or ambiguous sources."""
    matches = [
        server
        for server in (configured_mcp_servers() if servers is None else servers)
        if server.summary["harness"] == harness
        and server.summary["name"] == name
        and server.summary.get("plugin") == plugin
        and (source_id is None or server.summary.get("source_id") == source_id)
    ]
    if len(matches) != 1:
        raise LookupError("MCP server unavailable or ambiguous")
    return matches[0]


def discover_mcp_servers() -> list[McpServerSummary]:
    return [server.summary for server in configured_mcp_servers()]


def auth_status_path(home: Path) -> Path:
    """Where the sign-in manager's report is read from, honouring the env override.

    The override is used as given, so a relative path resolves against the host
    process's working directory; deployments should set an absolute one.
    """
    override = os.environ.get(MCP_AUTH_STATUS_ENV)
    return Path(override).expanduser() if override else home / MCP_AUTH_STATUS_RELPATH


def _read_auth_status(path: Path) -> Mapping[str, object] | None:
    """Read the status report, logging once per file change when it cannot be used."""
    global _warned_auth_status
    stat: os.stat_result | None = None
    data: object = None
    try:
        # O_NONBLOCK so a FIFO opens instead of waiting for a writer; the panel polls
        # this path every few seconds and a blocked worker thread would pile up.
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        try:
            stat = os.fstat(fd)
            # Checked on the open descriptor, so nothing can be swapped in behind it.
            if S_ISREG(stat.st_mode) and stat.st_size <= MCP_AUTH_STATUS_MAX_BYTES:
                data = json.loads(os.read(fd, MCP_AUTH_STATUS_MAX_BYTES + 1))
        finally:
            os.close(fd)
    except FileNotFoundError:
        _warned_auth_status = None
        return None
    except (OSError, ValueError, RecursionError):
        # RecursionError is a RuntimeError, not a ValueError: deeply nested JSON
        # under the size cap would otherwise escape and fail the whole inventory.
        data = None
    if isinstance(data, Mapping):
        _warned_auth_status = None
        return data
    signature = (stat.st_mtime_ns, stat.st_size) if stat is not None else (0, 0)
    if _warned_auth_status != signature:
        _warned_auth_status = signature
        _logger.warning("Skipping unusable MCP auth status at %s", path)
    return None


def read_auth_status_overlay(home: Path) -> AuthStatusOverlay:
    """Read the sign-in manager's report; entries that fail validation are dropped."""
    data = _read_auth_status(auth_status_path(home))
    entries = data.get("servers") if data is not None else None
    if not isinstance(entries, list):
        return {}
    overlay: AuthStatusOverlay = {}
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        harness, name = entry.get("harness"), entry.get("name")
        if not (isinstance(harness, str) and isinstance(name, str)):
            continue
        fields = mcp_account_fields(entry.get("status"), entry.get("sign_in_url"))
        if fields:
            overlay[(harness, name)] = fields
    return overlay


def _auth_status_overlay() -> AuthStatusOverlay:
    """The reported state, or none: the configured servers matter more than it does."""
    try:
        return read_auth_status_overlay(Path.home())
    except Exception:
        _logger.exception("Reading MCP auth status failed; reporting servers without it")
        return {}


def apply_auth_status(
    servers: list[McpServerSummary], overlay: AuthStatusOverlay
) -> list[McpServerSummary]:
    """Stamp each discovered server with its reported account state, if any."""
    for server in servers:
        fields = overlay.get((server["harness"], server["name"]))
        if fields is not None:
            server.update(fields)
    return servers


def apply_enabled_status(servers: list[McpServerSummary]) -> list[McpServerSummary]:
    """Overlay saved preferences without altering the harness configuration."""
    from omnigent.mcp_disabled_servers import HARNESS_EXECUTORS, ServerKey, read_disabled_servers

    disabled = read_disabled_servers()
    managed_names = {
        (server["harness"], server["name"])
        for server in servers
        if server.get("managed") == "true"
    }
    for server in servers:
        harness = server["harness"]
        if harness not in HARNESS_EXECUTORS:
            continue
        locked = (harness, server["name"]) in managed_names
        server["locked"] = str(locked).lower()
        server["enabled"] = str(
            locked or ServerKey(harness, server["name"], server.get("plugin")) not in disabled
        ).lower()
    return servers


class HostMcpInventory:
    """Cache the inventory briefly and serialize scans off the event loop."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cached: tuple[float, list[McpServerSummary]] | None = None

    def discover(self) -> list[McpServerSummary]:
        """Return the cached inventory, rescanning after the TTL; account state is always fresh."""
        with self._lock:
            if self._cached is not None and self._cached[0] > time.monotonic():
                servers = [dict(server) for server in self._cached[1]]
            else:
                result = discover_mcp_servers()
                self._cached = (time.monotonic() + MCP_INVENTORY_CACHE_TTL_SECONDS, result)
                servers = [dict(server) for server in result]
        return apply_enabled_status(apply_auth_status(servers, _auth_status_overlay()))
