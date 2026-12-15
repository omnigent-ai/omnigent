"""Launch-time MCP filtering for Claude and Codex sessions.

Two inputs apply here: host-owned disable state, only for explicitly active
launches, and the user's MCP inheritance setting (:mod:`omnigent.mcp_inheritance`),
which allowlists servers when ``inherit`` is false.

Codex names are read in-process from prepared private, trusted project and CLI
config layers; launch never waits for a discovery subprocess. If that best-effort
reading disagrees with Codex and it exits before initialize, callers retry once
without the added overrides. Disabled servers may then run, signalled by a warning.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
import tomllib
from collections.abc import Collection, Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal, overload

import tomlkit
from filelock import FileLock
from tomlkit.exceptions import TOMLKitError

from omnigent.config import global_config_path
from omnigent.harnesses.codex_native.launch_args import _merge_tables, codex_config_overrides
from omnigent.mcp_inheritance import McpInheritance, resolve_mcp_inheritance

HarnessKey = Literal["claude", "codex"]
ExecutorId = Literal["claude-native", "claude-sdk", "codex-native", "codex"]
HARNESS_EXECUTORS: Final[Mapping[HarnessKey, tuple[ExecutorId, ...]]] = {
    "claude": ("claude-native", "claude-sdk"),
    "codex": ("codex-native", "codex"),
}
FILENAME: Final = "mcp-disabled-servers.json"
RELAUNCH_WITHOUT_OVERRIDES_EVENT: Final = "mcp_disabled_relaunch_without_overrides"
#: A harness subprocess's project MCP disables, as JSON ``{harness, server, plugin?}`` entries.
MCP_PROJECT_DISABLED_ENV_VAR: Final = "OMNIGENT_MCP_PROJECT_DISABLED"
_MAX_BYTES = 64 * 1024
_MAX_NAME_LENGTH = 1024
_TOML_BARE_KEY = re.compile(r"[A-Za-z0-9_-]+")
# Codex reads these on POSIX hosts below and above its user and project layers.
CODEX_SYSTEM_CONFIG_PATH = Path("/etc/codex/config.toml")
CODEX_MANAGED_CONFIG_PATH = Path("/etc/codex/managed_config.toml")
_write_lock = threading.Lock()
_read_failure_lock = threading.Lock()
_read_failures: set[tuple[Path, str, str]] = set()
_logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ServerKey:
    harness: HarnessKey
    server: str
    plugin: str | None = None


class McpStrictModeError(RuntimeError):
    """The CLI's launch configuration cannot honor the strict MCP policy."""

    def __init__(
        self, executor: str, path: Path, reason: str, *, problem: str | None = None
    ) -> None:
        self.path = path
        problem = problem or (
            f"{path} could not be read ({reason}), so MCP servers it configures could still load"
        )
        super().__init__(
            f"Strict MCP mode stopped this {executor} launch: {problem}. Fix that file, or "
            f"set harness.{executor}.mcp.inherit: true in {global_config_path()}."
        )
        _logger.warning(
            "mcp_strict_launch_refused executor=%s path=%s reason=%s", executor, path, reason
        )


class DisabledServerWriteError(ValueError):
    """A rejected state update, with a stable host-facing error code."""

    code: Literal["unsupported_harness", "reserved_name", "invalid_name", "io"]

    def __init__(
        self, code: Literal["unsupported_harness", "reserved_name", "invalid_name", "io"]
    ):
        self.code = code
        super().__init__(f"Cannot update disabled MCP servers: {code}")


def validate_server_key(key: ServerKey) -> None:
    """Reject keys no harness can disable: unknown family, reserved or malformed names.

    :raises DisabledServerWriteError: With the stable code for the rejection.
    """
    if not isinstance(key.harness, str) or key.harness not in HARNESS_EXECUTORS:
        raise DisabledServerWriteError("unsupported_harness")
    if key.server == "omnigent":
        raise DisabledServerWriteError("reserved_name")
    for name in (key.server, *((key.plugin,) if key.plugin is not None else ())):
        if (
            not isinstance(name, str)
            or not name.strip()
            or len(name) > _MAX_NAME_LENGTH
            or any(
                ord(character) < 32 or ord(character) == 127 or 0xD800 <= ord(character) <= 0xDFFF
                for character in name
            )
        ):
            raise DisabledServerWriteError("invalid_name")
    if key.harness != "claude" and key.plugin is not None:
        raise DisabledServerWriteError("invalid_name")


def parse_server_keys(entries: object) -> list[ServerKey]:
    """Read stored ``{harness, server, plugin?}`` entries, skipping invalid ones and duplicates."""
    result: list[ServerKey] = []
    for entry in entries if isinstance(entries, list) else ():
        if not isinstance(entry, dict):
            continue
        try:
            harness, server, plugin = (
                entry.get("harness"),
                entry.get("server"),
                entry.get("plugin"),
            )
            if harness not in HARNESS_EXECUTORS or not isinstance(server, str):
                continue
            if plugin is not None and not isinstance(plugin, str):
                continue
            key = ServerKey(harness, server, plugin)
            validate_server_key(key)
        except (DisabledServerWriteError, TypeError):
            continue
        if key not in result:
            result.append(key)
    return result


def server_key_entries(keys: Iterable[ServerKey]) -> list[dict[str, str]]:
    """Serialize keys in the stored ``{harness, server, plugin?}`` form."""
    return [
        {
            "harness": key.harness,
            "server": key.server,
            **({"plugin": key.plugin} if key.plugin is not None else {}),
        }
        for key in keys
    ]


def _log_read_failure(
    path: Path, reason: str, *, event: str = "mcp_disabled_servers_read_failed"
) -> None:
    with _read_failure_lock:
        if (path, reason, event) in _read_failures:
            return
        _read_failures.add((path, reason, event))
    _logger.warning("%s path=%s reason=%s", event, path, reason)


def _read(path: Path, *, for_write: bool = False) -> list[ServerKey]:
    try:
        with path.open("rb") as stream:
            raw = stream.read(_MAX_BYTES + 1)
        if len(raw) > _MAX_BYTES:
            raise ValueError("oversized")
        document = json.loads(raw)
        if (
            not isinstance(document, dict)
            or type(document.get("version")) is not int
            or document.get("version") != 1
            or not isinstance(document.get("disabled"), list)
        ):
            raise ValueError("invalid format")
        return parse_server_keys(document["disabled"])
    except (OSError, ValueError, RecursionError) as error:
        _log_read_failure(path, type(error).__name__)
        if for_write and not isinstance(error, FileNotFoundError):
            raise DisabledServerWriteError("io") from error
        return []


def set_disabled(key: ServerKey, disabled: bool) -> None:
    """Atomically update exactly one key, preserving unknown-to-inventory entries."""
    validate_server_key(key)
    temporary: str | None = None
    try:
        path = global_config_path().parent / FILENAME
        with _write_lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            # On POSIX FileLock is fcntl.flock on the same file, so it excludes older writers too.
            with FileLock(path.with_suffix(".lock")):
                entries = _read(path, for_write=True)
                if disabled and key not in entries:
                    entries.append(key)
                elif not disabled:
                    entries = [entry for entry in entries if entry != key]
                document = {"version": 1, "disabled": server_key_entries(entries)}
                payload = (json.dumps(document, indent=2) + "\n").encode()
                if len(payload) > _MAX_BYTES:
                    raise DisabledServerWriteError("io")
                with tempfile.NamedTemporaryFile(
                    dir=path.parent, prefix=f".{FILENAME}.", delete=False
                ) as stream:
                    temporary = stream.name
                    stream.write(payload)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, path)
                temporary = None
    except OSError as error:
        raise DisabledServerWriteError("io") from error
    finally:
        if temporary is not None:
            with suppress(OSError):
                Path(temporary).unlink(missing_ok=True)


def read_disabled_servers() -> frozenset[ServerKey]:
    """Read a preference snapshot; unreadable storage behaves as empty."""
    return frozenset(_read(global_config_path().parent / FILENAME))


def is_disabled(key: ServerKey) -> bool:
    """Return normalized saved state; unreadable storage behaves as empty."""
    return key in read_disabled_servers()


def _active_entries(
    harness: HarnessKey,
    active_harnesses: Collection[str] | None,
    extra_entries: Iterable[ServerKey] = (),
) -> list[ServerKey]:
    """The host's saved disables when *harness* is active, then *extra_entries* for it.

    The server activated *extra_entries* already, so they apply even when this
    process's activation excludes *harness*.
    """
    entries = (
        [key for key in _read(global_config_path().parent / FILENAME) if key.harness == harness]
        if active_harnesses and harness in active_harnesses
        else []
    )
    for key in extra_entries:
        if key.harness == harness and key not in entries:
            entries.append(key)
    return entries


def project_entries_from_wire(raw: object) -> tuple[ServerKey, ...]:
    """Decode a launch's project disables; absent or malformed applies none."""
    return tuple(parse_server_keys(raw))


def project_entries_from_env(env: Mapping[str, str] | None = None) -> tuple[ServerKey, ...]:
    """Decode the project disables a runner set for this harness subprocess."""
    raw = (os.environ if env is None else env).get(MCP_PROJECT_DISABLED_ENV_VAR)
    if not raw:
        return ()
    try:
        return project_entries_from_wire(json.loads(raw))
    except (ValueError, RecursionError):
        return ()


def launch_project_entries(
    entries: Iterable[ServerKey], *, executor: ExecutorId, session_id: str | None = None
) -> tuple[ServerKey, ...]:
    """Keep the project disables for *executor*'s family, and log what the launch requests."""
    harness = next(key for key, executors in HARNESS_EXECUTORS.items() if executor in executors)
    entries = tuple(entries)
    kept = tuple(key for key in entries if key.harness == harness)
    if entries:
        _logger.info(
            "mcp_project_disabled_requested executor=%s names=%s ignored=%s",
            executor,
            tuple(_claude_name(key) if key.harness == "claude" else key.server for key in kept),
            tuple(key.server for key in entries if key.harness != harness),
            extra={"session_id": session_id} if session_id else None,
        )
    return kept


def _claude_name(key: ServerKey) -> str:
    return f"plugin:{key.plugin}:{key.server}" if key.plugin else key.server


def _claude_inherited_settings_paths(
    cwd: Path,
    executor: str,
    env: Mapping[str, str] | None,
    setting_sources: Collection[str] | None,
) -> list[Path]:
    """List the user, project, local and managed settings files Claude merges from *cwd*."""
    from omnigent.onboarding import ambient

    sources = {"user", "project", "local"} if setting_sources is None else set(setting_sources)
    paths = [ambient.claude_user_settings_path(cwd, env)] if "user" in sources else []
    if sources & {"project", "local"}:
        for directory in _claude_project_directories(cwd):
            if "project" in sources:
                paths.append(directory / ".claude" / "settings.json")
            if "local" in sources:
                paths.append(directory / ".claude" / "settings.local.json")
    for managed in ambient.claude_code_platform_managed_settings_paths():
        paths.append(managed)
        drop_ins = managed.with_name("managed-settings.d")
        try:
            names = sorted(name for name in os.listdir(drop_ins) if name.endswith(".json"))
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError as error:
            raise McpStrictModeError(executor, drop_ins, type(error).__name__) from error
        paths.extend(drop_ins / name for name in names)
    return list(dict.fromkeys(paths))


def _claude_project_directories(cwd: Path) -> list[Path]:
    """The launch directory, its Git root and, for a linked worktree, the main checkout.

    Claude versions differ in which of these they read project and local settings
    from, so strict mode reads all of them.
    """
    git_root = next(
        (directory for directory in (cwd, *cwd.parents) if (directory / ".git").exists()), cwd
    )
    return list(dict.fromkeys(path for path in (cwd, git_root, _canonical_git_root(cwd)) if path))


def _claude_allowlisted_servers(
    cwd: Path,
    inheritance: McpInheritance,
    env: Mapping[str, str] | None,
    managed_settings: Sequence[Mapping[str, object]],
    claude_args: Sequence[str],
) -> list[tuple[str, Mapping[str, object]]]:
    """Return the readable configs of strict-allowlisted servers Claude may load from *cwd*."""
    from omnigent.harnesses.claude_native.bridge import claude_global_config_path
    from omnigent.host.mcp_inventory import managed_claude_mcp_config

    def servers_in(data: object) -> Mapping[str, object]:
        servers = data.get("mcpServers") if isinstance(data, Mapping) else None
        return servers if isinstance(servers, Mapping) else {}

    def read(path: Path, *, diagnostic_path: Path | None = None) -> Mapping[str, object]:
        # Unreadable configs hide allowlisted transports, so a matching entry is denied.
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, UnicodeError, ValueError, RecursionError) as error:
            _log_read_failure(
                diagnostic_path or path,
                type(error).__name__,
                event="mcp_strict_claude_config_read_failed",
            )
            return {}
        return payload if isinstance(payload, dict) else {}

    present, managed = managed_claude_mcp_config()
    tables = [managed, *managed_settings]
    if not present:
        user = read(claude_global_config_path(cwd, env))
        projects = user.get("projects")
        tables.append(servers_in(user))
        for directory in _claude_project_directories(cwd):
            # Claude keys projects by its physical working directory.
            for key in dict.fromkeys((str(directory), os.path.realpath(directory))):
                project = projects.get(key) if isinstance(projects, dict) else None
                tables.append(servers_in(project))
            tables.append(servers_in(read(directory / ".mcp.json")))
    configs: list[str] = []
    collecting = False
    for arg in claude_args:
        if arg == "--":
            break
        if arg == "--mcp-config":
            collecting = True
        elif arg.startswith("--mcp-config="):
            configs.append(arg.partition("=")[2])
            collecting = True
        elif arg.startswith("-"):
            collecting = False
        elif collecting:
            configs.append(arg)
    for config in configs:
        try:
            payload = json.loads(config)
        except (ValueError, RecursionError):
            payload = read(cwd / config, diagnostic_path=Path("--mcp-config"))
        tables.append(servers_in(payload))
    return [
        (name, config)
        for table in tables
        for name, config in table.items()
        if isinstance(config, Mapping) and inheritance.allows(name)
    ]


def _claude_inherited_denials(
    cwd: Path,
    inheritance: McpInheritance,
    executor: str,
    env: Mapping[str, str] | None,
    setting_sources: Collection[str] | None,
    claude_args: Sequence[str],
) -> list[dict[str, object]]:
    """Deny inherited MCP admissions outside the strict allowlist.

    Claude unions allowlists across its settings sources, but a deny from any source
    wins, so mirroring them is the only way an injected allowlist can narrow them.
    Policy-delivered servers skip the allowlist, so their names are denied too.

    :raises McpStrictModeError: When an inherited transport entry cannot be denied
        without also blocking an allowlisted server or the ``omnigent`` relay.
    """
    from omnigent.host.mcp_inventory import managed_claude_mcp_config
    from omnigent.onboarding import ambient

    settings: list[tuple[Path, dict[str, object]]] = []
    managed_settings: list[Mapping[str, object]] = []
    managed_paths = ambient.claude_code_platform_managed_settings_paths()
    for path in _claude_inherited_settings_paths(cwd, executor, env, setting_sources):
        try:
            text = path.read_text(encoding="utf-8")
        except (FileNotFoundError, NotADirectoryError):
            continue
        except (OSError, UnicodeError) as error:
            raise McpStrictModeError(executor, path, type(error).__name__) from error
        try:
            payload = json.loads(text)
        except (ValueError, RecursionError) as error:
            raise McpStrictModeError(executor, path, "invalid JSON") from error
        if not isinstance(payload, dict):
            raise McpStrictModeError(executor, path, "not a JSON object")
        if payload.get("allowManagedMcpServersOnly") is True and any(
            path == managed or path.parent == managed.with_name("managed-settings.d")
            for managed in managed_paths
        ):
            raise McpStrictModeError(
                executor,
                path,
                "managed-only MCP allowlist",
                problem=(
                    f"{path} enables a managed-only MCP allowlist, so Omnigent cannot "
                    "enforce its invocation MCP allowlist"
                ),
            )
        settings.append((path, payload))
        servers = payload.get("managedMcpServers")
        if isinstance(servers, dict):
            managed_settings.append(servers)

    allowlisted: list[tuple[str, Mapping[str, object]]] | None = None
    denials: list[dict[str, object]] = []
    for path, payload in settings:
        inherited = payload.get("allowedMcpServers")
        for entry in inherited if isinstance(inherited, list) else ():
            for field, value in entry.items() if isinstance(entry, dict) else ():
                if field == "serverName":
                    mirrored = isinstance(value, str) and not inheritance.allows(value)
                elif (
                    field == "serverCommand"
                    and isinstance(value, list)
                    and all(isinstance(part, str) for part in value)
                ):
                    # With any command entry, Claude admits stdio servers by command only.
                    raise McpStrictModeError(
                        executor,
                        path,
                        "inherited serverCommand allow entry",
                        problem=(
                            f"{path} allows MCP servers by command, so Claude admits stdio "
                            "servers only by command and ignores the name allowlist, "
                            "including for the omnigent relay. Replace it with serverName "
                            "entries"
                        ),
                    )
                elif field == "serverUrl" and isinstance(value, str):
                    if allowlisted is None:
                        allowlisted = _claude_allowlisted_servers(
                            cwd, inheritance, env, managed_settings, claude_args
                        )
                    remote = next(
                        (
                            name
                            for name, config in allowlisted
                            if isinstance(config.get("url"), str)
                        ),
                        None,
                    )
                    if remote is not None:
                        raise McpStrictModeError(
                            executor,
                            path,
                            "serverUrl overrides name-based remote admission",
                            problem=(
                                f"{path} contains a serverUrl allow entry, so Claude uses "
                                "URL-only admission and cannot enforce the name allowlist "
                                f"for allowlisted remote server {remote}. Replace serverUrl "
                                "entries with serverName entries"
                            ),
                        )
                    mirrored = True
                else:
                    mirrored = False
                if mirrored and {field: value} not in denials:
                    denials.append({field: value})
    _, managed = managed_claude_mcp_config()
    for table in (*managed_settings, managed):
        for name in table:
            if not inheritance.allows(name) and {"serverName": name} not in denials:
                denials.append({"serverName": name})
    return denials


@overload
def apply_claude_settings(
    settings: dict[str, object],
    *,
    executor: Literal["claude-native"],
    active_harnesses: Collection[str] | None,
    cwd: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    discover_inherited: bool = True,
    setting_sources: Collection[str] | None = None,
    claude_args: Sequence[str] = (),
    extra_entries: Iterable[ServerKey] = (),
) -> dict[str, object]: ...


@overload
def apply_claude_settings(
    settings: str | None,
    *,
    executor: Literal["claude-sdk"],
    active_harnesses: Collection[str] | None,
    cwd: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    discover_inherited: bool = True,
    setting_sources: Collection[str] | None = None,
    claude_args: Sequence[str] = (),
    extra_entries: Iterable[ServerKey] = (),
) -> str | None: ...


def apply_claude_settings(
    settings: dict[str, object] | str | None,
    *,
    executor: Literal["claude-native", "claude-sdk"],
    active_harnesses: Collection[str] | None,
    cwd: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    discover_inherited: bool = True,
    setting_sources: Collection[str] | None = None,
    claude_args: Sequence[str] = (),
    extra_entries: Iterable[ServerKey] = (),
) -> dict[str, object] | str | None:
    """Add Claude deny and strict-mode allow entries without modifying the caller's settings.

    The executor selects native dict settings versus the SDK's JSON-string form.
    With ``inherit: false``, ``allowedMcpServers`` replaces any caller allowlist and
    inherited allow entries outside it, read from Claude's settings files for the
    launch *cwd* and *env* (default: this process's), are added to ``deniedMcpServers``.
    ``discover_inherited=False`` skips that reading, for a caller that applies these
    settings again once the launch context is known.
    ``setting_sources`` narrows ordinary files to the CLI's effective scopes;
    managed policy always applies. ``claude_args`` supplies additional native
    ``--mcp-config`` definitions for remote admission checks.
    ``extra_entries`` are the session's project disables, denied whatever the
    host activation.

    :raises McpStrictModeError: In strict mode, when the caller's settings or an
        inherited settings file cannot be read as a JSON object.
    """
    entries = _active_entries("claude", active_harnesses, extra_entries)
    inheritance = resolve_mcp_inheritance(executor)
    if not entries and inheritance.inherit:
        return settings
    try:
        parsed = json.loads(settings) if isinstance(settings, str) else settings
    except (ValueError, RecursionError):
        parsed = None
    if parsed is None and settings is None:
        parsed = {}
    if not isinstance(parsed, dict):
        if not inheritance.inherit:
            raise McpStrictModeError(executor, Path("--settings"), "not a JSON object")
        return settings
    merged = dict(parsed)
    denied = parsed.get("deniedMcpServers", [])
    if not isinstance(denied, list):
        if not inheritance.inherit:
            raise McpStrictModeError(executor, Path("--settings"), "deniedMcpServers not a list")
        denied = None
    if denied is not None:
        wanted: list[dict[str, object]] = [{"serverName": _claude_name(key)} for key in entries]
        if not inheritance.inherit and discover_inherited:
            launch_cwd = Path(cwd) if cwd is not None else Path.cwd()
            wanted.extend(
                _claude_inherited_denials(
                    launch_cwd.absolute(), inheritance, executor, env, setting_sources, claude_args
                )
            )
        additions: list[dict[str, object]] = []
        for entry in wanted:
            if entry not in denied and entry not in additions:
                additions.append(entry)
        if additions:
            merged["deniedMcpServers"] = [*denied, *additions]
    if not inheritance.inherit:
        merged["allowedMcpServers"] = [
            {"serverName": name} for name in inheritance.allowed_names()
        ]
    if merged == parsed:
        return settings
    return merged if executor == "claude-native" else json.dumps(merged)


def claude_loaded_anyway(
    loaded_names: Iterable[str],
    *,
    active_harnesses: Collection[str] | None,
    extra_entries: Iterable[ServerKey] = (),
) -> tuple[str, ...]:
    """Identify disabled names in an SDK init event, then any outside a strict allowlist."""
    entries = _active_entries("claude", active_harnesses, extra_entries)
    loaded = list(dict.fromkeys(loaded_names))
    found = [_claude_name(key) for key in entries if _claude_name(key) in loaded]
    inheritance = resolve_mcp_inheritance("claude-sdk")
    found.extend(name for name in loaded if not inheritance.allows(name) and name not in found)
    return tuple(found)


def _read_codex_config(path: Path, unreadable: list[Path]) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
        try:
            return tomllib.loads(text)
        except ValueError:
            # Codex accepts TOML 1.1 forms, such as trailing commas, that tomllib rejects.
            return tomlkit.parse(text).unwrap()
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, UnicodeError, RecursionError, TOMLKitError) as error:
        _log_read_failure(
            path, type(error).__name__, event="mcp_disabled_codex_config_read_failed"
        )
        unreadable.append(path)
        return {}


def _codex_cli_overrides(
    overrides: Sequence[str], config_path: Path, unreadable: list[Path] | None = None
) -> dict[str, Any]:
    """Build Codex's single CLI layer, assigning each dotted path in order.

    An ``mcp_servers`` or ``mcp_servers.<name>`` override that is not a TOML table
    goes to *unreadable*, since the servers it was meant to configure are unknown.
    """
    result: dict[str, Any] = {}
    for override in overrides:
        key, separator, value = override.partition("=")
        # Codex splits the key literally; TOML quoting applies only to the value.
        *parents, name = key.strip().split(".")
        server_table = [*parents, name][:1] == ["mcp_servers"] and len(parents) <= 1
        try:
            if not separator:
                raise ValueError("Missing assignment")
            parsed = _parse_codex_override_value(value)
            if server_table and not isinstance(parsed, dict) and unreadable is not None:
                unreadable.append(Path(f"-c {key.strip()}"))
            target = result
            for parent in parents:
                if not isinstance(target.get(parent), dict):
                    target[parent] = {}
                target = target[parent]
            target[name] = parsed
        except (ValueError, KeyError, TypeError, RecursionError):
            # Do not log override values: they may contain credentials.
            _log_read_failure(
                config_path, "InvalidOverride", event="mcp_disabled_codex_config_read_failed"
            )
            if server_table and unreadable is not None:
                unreadable.append(Path(f"-c {key.strip()}"))
    return result


def _parse_codex_override_value(value: str) -> object:
    try:
        return tomllib.loads(f"value={value}")["value"]
    except ValueError:
        pass
    try:
        # Codex accepts TOML 1.1 forms, such as multiline inline tables.
        return tomlkit.parse(f"value={value}").unwrap()["value"]
    except (TOMLKitError, ValueError, KeyError):
        # Codex accepts unquoted strings when a value is not valid TOML.
        return value.strip()


def _canonical_git_root(cwd: Path) -> Path | None:
    """Resolve the trust root, including linked worktrees, without invoking git."""
    for directory in (cwd, *cwd.parents):
        dot_git = directory / ".git"
        if dot_git.is_dir():
            if (dot_git / "HEAD").exists():
                return directory
        elif dot_git.is_file() and not dot_git.is_symlink():
            try:
                pointer = dot_git.read_text().strip()
                if not pointer.startswith("gitdir:"):
                    return None
                git_dir = (directory / pointer.removeprefix("gitdir:").strip()).resolve()
                common = (git_dir / (git_dir / "commondir").read_text().strip()).resolve()
                registered = Path((git_dir / "gitdir").read_text().strip())
                if (
                    git_dir.parent.name == "worktrees"
                    and common == git_dir.parent.parent
                    and registered.name == ".git"
                    and registered.parent.resolve() == directory.resolve()
                    and (common.parent / ".git").resolve() == common
                ):
                    return common.parent
            except (OSError, ValueError, RuntimeError, UnicodeError):
                return None
            return None
    return None


def _codex_layer_trusted(projects: Any, *candidates: Path | None) -> bool:
    if not isinstance(projects, dict):
        return False
    for candidate in candidates:
        if candidate is None:
            continue
        for key in (str(candidate.resolve()), str(candidate)):
            project = projects.get(key)
            level = project.get("trust_level") if isinstance(project, dict) else None
            if level in ("trusted", "untrusted"):
                return level == "trusted"
    return False


def _codex_server_names(
    codex_home: Path,
    cwd: Path,
    config_overrides: Sequence[str],
    unreadable: list[Path],
    managed_enabled: list[str] | None = None,
) -> set[str]:
    """Read system and already-materialized profile MCPs, then trusted project, CLI and
    managed layers. Paths of layers that exist but cannot be read go to *unreadable*,
    and servers the managed layer sets ``enabled = true`` go to *managed_enabled*."""
    config_path = codex_home / "config.toml"
    config: dict[str, Any] = {}
    if os.name == "posix":
        _merge_tables(config, _read_codex_config(CODEX_SYSTEM_CONFIG_PATH, unreadable))
    _merge_tables(config, _read_codex_config(config_path, unreadable))
    cli = _codex_cli_overrides(config_overrides, config_path, unreadable)
    discovery: dict[str, Any] = {}
    _merge_tables(discovery, config)
    _merge_tables(discovery, cli)
    markers = discovery.get("project_root_markers", [".git"])
    if not isinstance(markers, list) or any(not isinstance(marker, str) for marker in markers):
        _log_read_failure(
            config_path, "InvalidProjectRootMarkers", event="mcp_disabled_codex_config_read_failed"
        )
        markers = []
    directories = (cwd, *cwd.parents)
    root = cwd
    for directory in directories:
        if any(
            (directory / marker).exists()
            and (
                marker != ".git"
                or not (directory / marker).is_dir()
                or (directory / marker / "HEAD").exists()
            )
            for marker in markers
        ):
            root = directory
            break
    git_root = _canonical_git_root(cwd)
    projects = discovery.get("projects", {})
    layers = list(directories[: directories.index(root) + 1])
    for directory in reversed(layers):
        # Trust is checked per layer: a trusted cwd does not trust its parents.
        trusted = _codex_layer_trusted(projects, directory, root, git_root)
        project_home = directory / ".codex"
        if trusted and project_home.resolve() != codex_home.resolve():
            _merge_tables(config, _read_codex_config(project_home / "config.toml", unreadable))
    _merge_tables(config, cli)
    if os.name == "posix":
        managed = _read_codex_config(CODEX_MANAGED_CONFIG_PATH, unreadable)
        managed_servers = managed.get("mcp_servers")
        if managed_enabled is not None and isinstance(managed_servers, dict):
            managed_enabled.extend(
                name
                for name, server in managed_servers.items()
                if isinstance(server, dict) and server.get("enabled") is True
            )
        _merge_tables(config, managed)
    servers = config.get("mcp_servers", {})
    return (
        {name for name, server in servers.items() if isinstance(server, dict)}
        if isinstance(servers, dict)
        else set()
    )


@dataclass(frozen=True, slots=True)
class CodexLaunchPlan:
    config_overrides: tuple[str, ...]
    fallback_config_overrides: tuple[str, ...]
    outcome: Literal["none", "applied"]
    dropped: tuple[str, ...]
    #: Project disables the overrides apply; the early-exit retry drops them.
    project_applied: tuple[str, ...] = ()

    def overrides_after_early_exit(self) -> tuple[str, ...] | None:
        """Return the baseline for one retry after any pre-initialize exit.

        Disabled servers may run on retry; callers signal this with the warning event
        and :meth:`report_early_exit_retry`.
        """
        return self.fallback_config_overrides if self.outcome == "applied" else None

    def report_early_exit_retry(self, executor: str) -> None:
        """Log the project disables the retry without preference overrides drops."""
        if self.project_applied:
            _logger.warning(
                "mcp_project_disabled_dropped executor=%s reason=early_exit names=%s",
                executor,
                self.project_applied,
            )


def _codex_disable_overrides(
    names: Sequence[str], original: Sequence[str], config_path: Path
) -> list[str]:
    """Build ``-c`` overrides that set ``enabled=false`` for each named server."""
    if not names:
        return []
    if all(_TOML_BARE_KEY.fullmatch(name) for name in names):
        return [f"mcp_servers.{name}.enabled=false" for name in names]
    # Codex splits dotted paths literally. Rebuild its CLI MCP table so
    # adding quoted names preserves existing CLI transports.
    cli_servers = _codex_cli_overrides(original, config_path).get("mcp_servers", {})
    for name in names:
        cli_servers.setdefault(name, {})["enabled"] = False
    table = tomlkit.inline_table()
    table.update(cli_servers)
    return [f"mcp_servers={table.as_string()}"]


def plan_codex_launch(
    config_overrides: Sequence[str],
    *,
    executor: Literal["codex-native", "codex"],
    active_harnesses: Collection[str] | None,
    codex_home: Path,
    cwd: Path,
    launch_args: Sequence[str] = (),
    extra_entries: Iterable[ServerKey] = (),
) -> CodexLaunchPlan:
    """Plan synchronously from prepared config files; never spawn or await a probe.

    Call after profile/MCP preparation in the session's private CODEX_HOME and
    before building argv. Unreadable layers are skipped with one warning each.
    With ``inherit: false`` every discovered server outside the allowlist is
    disabled, and the early-exit retry keeps those overrides. ``extra_entries``
    are the session's project disables, applied whatever the host activation
    and dropped, like host ones, by that retry.

    :raises McpStrictModeError: With ``inherit: false``, when a config layer
        exists but cannot be read or parsed, or the managed layer enables a server
        outside the allowlist, since it outranks the ``-c`` disables.
    """
    original = tuple(config_overrides)
    project = [key for key in extra_entries if key.harness == "codex"]
    entries = _active_entries("codex", active_harnesses, project)
    inheritance = resolve_mcp_inheritance(executor)
    if not entries and inheritance.inherit:
        return CodexLaunchPlan(original, original, "none", ())
    config_path = codex_home / "config.toml"
    effective_overrides = (*codex_config_overrides(launch_args), *original)
    unreadable: list[Path] = []
    managed_enabled: list[str] = []
    try:
        servers = _codex_server_names(
            codex_home.resolve(), cwd.absolute(), effective_overrides, unreadable, managed_enabled
        )
    except (OSError, ValueError, RuntimeError, RecursionError) as error:
        _log_read_failure(
            config_path,
            type(error).__name__,
            event="mcp_disabled_codex_config_read_failed",
        )
        unreadable.append(config_path)
        servers = set()
    if unreadable and not inheritance.inherit:
        # Servers in an unreadable layer cannot be named, so they could still load.
        raise McpStrictModeError(executor, unreadable[0], "unreadable or invalid TOML")
    forced = next((name for name in managed_enabled if not inheritance.allows(name)), None)
    if forced is not None and not inheritance.inherit:
        raise McpStrictModeError(
            executor,
            CODEX_MANAGED_CONFIG_PATH,
            "managed layer enables a server outside the allowlist",
            problem=(
                f"{CODEX_MANAGED_CONFIG_PATH} sets enabled = true for MCP server {forced}, "
                "which outranks the launch's disable, so it would still load. Remove that "
                f"setting or add {forced} to the allowlist"
            ),
        )
    strict = _codex_strict_names(servers, inheritance, executor)
    applied = [key.server for key in entries if key.server in servers and key.server not in strict]
    dropped = [key.server for key in entries if key.server not in servers]
    if dropped:
        _logger.warning(
            "mcp_disabled_servers_not_reported names=%s",
            tuple(dropped),
            extra={"executor": executor},
        )
    project_applied = tuple(
        name for name in dict.fromkeys(key.server for key in project) if name in applied
    )
    if project:
        _logger.info(
            "mcp_project_disabled_applied executor=%s applied=%s dropped=%s",
            executor,
            project_applied,
            tuple(key.server for key in project if key.server not in servers),
        )
    baseline = (*original, *_codex_disable_overrides(strict, effective_overrides, config_path))
    if not applied:
        return CodexLaunchPlan(baseline, baseline, "none", tuple(dropped))
    overrides = _codex_disable_overrides([*strict, *applied], effective_overrides, config_path)
    return CodexLaunchPlan(
        (*original, *overrides), baseline, "applied", tuple(dropped), project_applied
    )


def _codex_strict_names(
    servers: Collection[str], inheritance: McpInheritance, executor: str
) -> list[str]:
    """Return discovered servers outside a strict allowlist, in a stable order."""
    if inheritance.inherit:
        return []
    names = sorted(name for name in servers if not inheritance.allows(name))
    _logger.info(
        "mcp_strict_mode_applied executor=%s disabled=%s allowed=%s",
        executor,
        tuple(names),
        inheritance.allowed_names(),
    )
    return names
