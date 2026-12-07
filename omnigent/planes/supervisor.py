"""Own the lifetime and local reuse record of the two server planes."""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import logging
import math
import os
import secrets
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import click
import httpx
import psutil

from omnigent.inner import _proc
from omnigent.util.server_url import format_host_port

PARENT_FD = "OMNIGENT_PLANE_PARENT_FD"
TOKEN = "OMNIGENT_PLANE_TOKEN"
INTERNAL_SOCKET = "OMNIGENT_PLANE_INTERNAL_SOCKET"
PROJECT_SOCKET = "OMNIGENT_PLANE_PROJECT_SOCKET"
PUBLIC_FD = "OMNIGENT_PLANE_PUBLIC_FD"
PAIR_REAP_S = 2.0
PAIR_STOP_MARGIN_S = 2.0

_logger = logging.getLogger(__name__)


class PairSurvivors(click.ClickException):
    def __init__(self, pids: list[int]) -> None:
        self.pids = pids
        self.managed_pair = False
        super().__init__(
            f"Server processes survived SIGKILL (PIDs {', '.join(map(str, pids))}); "
            "their pair record is retained."
        )


@dataclass(frozen=True)
class ChildTransport:
    """Private startup values consumed only for an explicitly supervised child."""

    token: str
    internal_socket: str
    project_socket: str
    parent_fd: int
    public_fd: int | None
    database_uri: str | None = None
    conversation_database_uri: str | None = None
    artifact_location: str | None = None


def consume_child_transport(*, supervised: bool) -> ChildTransport | None:
    """Remove private startup values before application code can spawn descendants."""
    values = {
        key: os.environ.pop(key, None)
        for key in (TOKEN, INTERNAL_SOCKET, PROJECT_SOCKET, PARENT_FD, PUBLIC_FD)
    }
    if not supervised:
        return None
    token, internal, project, parent, public = (
        values[key] for key in (TOKEN, INTERNAL_SOCKET, PROJECT_SOCKET, PARENT_FD, PUBLIC_FD)
    )
    if not token or not internal or not project or parent is None:
        raise click.UsageError("--plane-child requires private supervisor startup values.")
    try:
        return ChildTransport(
            token,
            internal,
            project,
            int(parent),
            int(public) if public is not None else None,
            os.environ.pop("OMNIGENT_DATABASE_URI", None),
            os.environ.pop("OMNIGENT_CONVERSATION_DATABASE_URI", None),
            os.environ.pop("OMNIGENT_ARTIFACT_LOCATION", None),
        )
    except ValueError:
        raise click.UsageError("Invalid supervisor file descriptor.") from None


def _process(entry: dict[str, Any]) -> psutil.Process | None:
    try:
        process = psutil.Process(entry["pid"])
        started = _proc.process_create_time(entry["pid"])
        if (
            started is not None
            and started == entry["started"]
            and process.status() != psutil.STATUS_ZOMBIE
        ):
            return process
    except (KeyError, TypeError, psutil.Error):
        pass
    return None


def _identity(pid: int) -> dict[str, Any]:
    started = _proc.process_create_time(pid)
    if started is None:
        raise click.ClickException(
            "Cannot verify a server process identity; refusing to record it."
        )
    return {"pid": pid, "started": started}


def _reject_live_legacy(entries: list[dict[str, Any]]) -> None:
    for entry in entries:
        if isinstance(entry, dict) and "started" not in entry:
            pid = entry.get("pid")
            if isinstance(pid, int) and psutil.pid_exists(pid):
                raise click.ClickException(
                    "Cannot safely verify a legacy process identity; stop the original server "
                    "before replacing its record."
                )


def _read(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _signature_key(root: Path, *, create: bool) -> bytes:
    """Read an existing private key, or initialize it before the first pair starts."""
    path = root / "plane-signature.key"
    try:
        if create:
            try:
                descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                pass
            else:
                with os.fdopen(descriptor, "wb") as output:
                    output.write(secrets.token_bytes(32))
        if stat.S_IMODE(path.stat().st_mode) & ~0o600:
            raise click.ClickException(
                "The private signature key has unsafe permissions; refusing reuse."
            )
        key = path.read_bytes()
    except OSError:
        raise click.ClickException(
            "Cannot read the private pair signature key; refusing reuse."
        ) from None
    if len(key) != 32:
        raise click.ClickException("The private pair signature key is malformed; refusing reuse.")
    return key


def _canonical_json(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _canonical_json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_canonical_json(item) for item in value]
    return value


# Everything in the server's namespace is policy unless it is explicitly represented or plumbing.
_POLICY_EXCLUSIONS = {
    "OMNIGENT_LOG_LEVEL": "Log verbosity does not change application policy.",
    "OMNIGENT_LOG_TO_STDERR": "Log output destination is presentation.",
    "OMNIGENT_LOG_FORCE_COLOR": "Log color is presentation.",
    "OMNIGENT_PROCESS_LOG_FILE": "The launcher chooses a new output file per process.",
    "OMNIGENT_LOG_TTY_FD": "The launcher passes a transient logging descriptor.",
    "OMNIGENT_ACCOUNTS_AUTO_OPEN": "Foreground auto-open is already in its CLI signature.",
    "OMNIGENT_AUTH_PROVIDER": "The effective auth source is compared below.",
    "OMNIGENT_AUTH_ENABLED": "The effective auth switch is compared below.",
    "OMNIGENT_FEATURES": "The resolved feature set is compared below.",
    "OMNIGENT_WEB_BASE_PATH": "The normalized base path is compared below.",
    "OMNIGENT_CONFIG": "The selected file and its contents are compared below.",
    "OMNIGENT_SERVER_TWO_PROCESS": "Ignored legacy mode selector; only the flag enables it.",
    "OMNIGENT_PLANE": "This obsolete bare plane selector is ignored by server startup.",
    "OMNIGENT_USER_ID": "The host stamps its resolved user for log attribution.",
    "OMNIGENT_SESSION_ID": "A harness launch stamps the current session identity.",
    "OMNIGENT_CLIENT_SURFACE": "The caller surface identifies a launch, not server policy.",
    "OMNIGENT_POLICY_URL": "A harness receives its runner's policy endpoint.",
    "OMNIGENT_POLICY_HEADERS": "A harness receives request-scoped policy client credentials.",
    "OMNIGENT_RELAY_FILE": "A harness receives its per-launch relay path.",
    "OMNIGENT_INFERENCE_CONFIG": "The runner receives a session-specific inference overlay.",
    "OMNIGENT_STARTUP_CONTEXT": "The launcher stamps per-invocation startup context.",
    "OMNIGENT_HOST_NO_OPEN": "The host controls whether its client opens a browser.",
    "OMNIGENT_HOST_OPEN_IN_DESKTOP": "The host chooses the client window for opening a session.",
    "OMNIGENT_HOST_NAME": "The connecting host supplies its own display name.",
    "OMNIGENT_HOST_ID": "The connecting host supplies its own identity.",
    "OMNIGENT_HOST_LIFECYCLE_POLL_S": "The host chooses its client reconnect polling interval.",
    "OMNIGENT_BANG_CONTEXT_MAX": "The REPL limits locally captured shell context.",
    "OMNIGENT_BANG_DISPLAY_MAX": "The REPL limits displayed shell output.",
    "OMNIGENT_BANG_TIMEOUT_S": "The REPL limits its local shell commands.",
    "OMNIGENT_SESSIONS_ADAPTER_DEBUG": "The REPL chooses its client diagnostics.",
    "OMNIGENT_HEADLESS_TIMEOUT_S": "The headless client chooses how long to wait.",
    "OMNIGENT_MODEL": "The chat client selects the model for its request.",
    "OMNIGENT_NO_BANNER": "The client controls its startup banner.",
    "OMNIGENT_NO_SPINNER": "The client controls progress presentation.",
    "OMNIGENT_THEME": "The client selects its terminal theme.",
    "OMNIGENT_NO_UPDATE_CHECK": "The CLI controls its update reminder.",
    "OMNIGENT_SKIP_WEB_UI": "The installer chooses whether to build the UI.",
    "OMNIGENT_INDEX_URL": "The updater selects its package index.",
    "OMNIGENT_SKIP_ONBOARD": "The CLI controls its onboarding prompt.",
    "OMNIGENT_RESUME_COMMAND_PREFIX": "The client chooses the command in its resume hint.",
    "OMNIGENT_API_KEY": "The configuration client submits its own authentication credential.",
    "OMNIGENT_SERVER": "The configuration client selects its remote endpoint.",
    "OMNIGENT_REMOTE_AUTH_TOKEN": "The chat client supplies its outbound authentication token.",
    "OMNIGENT_CLAUDE_STARTUP_PROFILE": "The CLI controls diagnostic timing output.",
    "OMNIGENT_FULL_TRACEBACK": "Crash presentation controls library-frame collapsing.",
    "OMNIGENT_MCP_AUTH_STATUS_FILE": "Read only by the host and its executors.",
    "OMNIGENT_SESSION_ENV_PASSTHROUGH": "The host selects per-session environment.",
    "OMNIGENT_NATIVE_PANE_IDLE_TIMEOUT_S": "The host and runner choose when to reap native panes.",
    "OMNIGENT_BACKGROUND_TITLE_CLAUDE_MODEL": "The runner selects its host-managed title model.",
    "OMNIGENT_CLAUDE_LAUNCHER": "The host selects the launcher for its Claude process.",
    "OMNIGENT_WRAPPER_COMMAND": "The CLI names its wrapper in client hints.",
    "OMNIGENT_CLAUDE_PATH": "The host or executor selects its own harness executable.",
    "OMNIGENT_CODEX_PATH": "The host or executor selects its own harness executable.",
    "OMNIGENT_CURSOR_PATH": "The host or executor selects its own harness executable.",
    "OMNIGENT_DEVIN_PATH": "The host or executor selects its own harness executable.",
    "OMNIGENT_KIRO_PATH": "The host or executor selects its own harness executable.",
    "OMNIGENT_PI_PATH": "The host or executor selects its own harness executable.",
    "OMNIGENT_GOOSE_PATH": "The host or executor selects its own harness executable.",
    "OMNIGENT_HERMES_PATH": "The host or executor selects its own harness executable.",
    "OMNIGENT_QWEN_PATH": "The host or executor selects its own harness executable.",
    "OMNIGENT_KIMI_PATH": "The host or executor selects its own harness executable.",
    "OMNIGENT_OPENCODE_PATH": "The host or executor selects its own harness executable.",
}
_POLICY_EXCLUDED_PREFIXES = {
    "OMNIGENT_PLANE_": "Private transport and local-pair metadata are per-launch plumbing.",
    "OMNIGENT_RUNNER_": "Runner identity, transport and launch context belong to its process.",
    "OMNIGENT_TERMINAL_": "Terminal context belongs to the launching session.",
    "OMNIGENT_HARNESS_": "Harness descriptors, paths and diagnostics belong to its launch.",
    "OMNIGENT_LAUNCHER_": "Launcher bookkeeping is per invocation.",
    "OMNIGENT_HOST_DAEMON_": "Daemon bookkeeping describes its process, not the server.",
}
# This server-side runner allow-list is policy, despite its runner-prefixed name.
_POLICY_INCLUDED_CONTEXT_NAMES = {"OMNIGENT_RUNNER_TUNNEL_TOKEN"}


def absolute_startup_path(value: str) -> str:
    """Anchor a local startup path to the caller without dereferencing symlinks."""
    return str(Path(value).expanduser().absolute())


def _startup_database_uri(value: str) -> str:
    from sqlalchemy.engine import make_url

    url = make_url(value)
    if url.get_backend_name() == "sqlite" and url.database not in (None, "", ":memory:"):
        # SQLite URI filenames keep their URI syntax and query parameters.
        database = url.database
        if database.startswith("file:"):
            if url.query.get("mode") == "memory" or database == "file::memory:":
                return value
            database = "file:" + absolute_startup_path(database.removeprefix("file:"))
        else:
            database = absolute_startup_path(database)
        return url.set(database=database).render_as_string(hide_password=False)
    return value


def startup_environment() -> dict[str, str]:
    """Use the same filesystem locations in policy snapshots and child environments."""
    environment = dict(os.environ)
    for name in (
        "OMNIGENT_DATA_DIR",
        "OMNIGENT_CONFIG_HOME",
        "OMNIGENT_CONFIG",
        "OMNIGENT_ADMIN_LIST_PATH",
        "OMNIGENT_ADMIN_CREDENTIALS_PATH",
        "OMNIGENT_OIDC_ALLOWED_DOMAINS_PATH",
        "OMNIGENT_GITHUB_APP_PRIVATE_KEY_PATH",
        "OMNIGENT_MCP_REGISTRY",
        "OMNIGENT_DICTATION_MODEL_DIR",
        "OMNIGENT_DICTATION_PUNCT_DIR",
        "OMNIGENT_WEB_UI_DIST",
        "OMNIGENT_KUBERNETES_KUBECONFIG",
    ):
        if value := environment.get(name):
            environment[name] = absolute_startup_path(value)
    if value := environment.get("OMNIGENT_DATABASE_URI"):
        environment["OMNIGENT_DATABASE_URI"] = _startup_database_uri(value)
    if value := environment.get("OMNIGENT_BUILTIN_AGENT_DIRS"):
        environment["OMNIGENT_BUILTIN_AGENT_DIRS"] = os.pathsep.join(
            absolute_startup_path(entry.strip())
            for entry in value.split(os.pathsep)
            if entry.strip()
        )
    return environment


def resolve_startup_paths(
    options: dict[str, Any], configuration: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Resolve filesystem inputs once for both the pair signature and child startup."""
    from omnigent.cli import _space_location

    options = dict(options)
    options["agent_dirs"] = tuple(
        absolute_startup_path(path) for path in options.get("agent_dirs", ())
    )
    resolved = dict(configuration)
    for name in ("cfg", "server_config"):
        if isinstance(resolved.get(name), dict):
            config = resolved[name] = deepcopy(resolved[name])
            for keys in (
                ("sandbox", "boxlite", "local", "home_dir"),
                ("sandbox", "kubernetes", "kubeconfig"),
            ):
                section = config
                for key in keys[:-1]:
                    section = section.get(key, {})
                    if not isinstance(section, dict):
                        break
                if isinstance(section, dict) and isinstance(value := section.get(keys[-1]), str):
                    if value.strip():
                        section[keys[-1]] = absolute_startup_path(value.strip())
    if path := resolved.get("config_path"):
        resolved["config_path"] = absolute_startup_path(path)
    for name in ("database_uri", "conversation_database_uri"):
        if value := resolved.get(name):
            resolved[name] = _startup_database_uri(value)
    if value := resolved.get("artifact_location"):
        if not value.startswith("dbfs:/Volumes/"):
            resolved["artifact_location"] = absolute_startup_path(value)
    resolved["space_location"] = absolute_startup_path(
        _space_location(resolved.get("cfg", {}), resolved.get("config_path"))
    )
    return options, resolved


def http_stack_options() -> dict[str, Any]:
    """Resolve inbound HTTP trust for both signing and serving."""
    import uvicorn

    config = uvicorn.Config("omnigent.server.app:create_app", workers=1, log_config=None)
    return {
        name: getattr(config, name)
        for name in (
            "forwarded_allow_ips",
            "proxy_headers",
            "root_path",
            "ssl_cert_reqs",
            "ssl_ca_certs",
            "ssl_certfile",
            "ssl_keyfile",
        )
    }


def _startup_policy(
    root: Path, *, local_server: bool, url: str | None, adopting: bool = False
) -> dict[str, Any]:
    """Snapshot server-owned policy in memory; callers persist only a keyed digest."""
    from omnigent.host.local_server import _local_server_endpoint, _resolve_effective_base_path
    from omnigent.server.auth import _auth_enabled, resolve_auth_source
    from omnigent.server.feature_flags import resolve_feature_flags
    from omnigent.server.server_config import resolve_config_path

    environment = {
        name: value
        for name, value in sorted(startup_environment().items())
        if name.startswith("OMNIGENT_")
        and name not in _POLICY_EXCLUSIONS
        and (
            name in _POLICY_INCLUDED_CONTEXT_NAMES
            or not name.startswith(tuple(_POLICY_EXCLUDED_PREFIXES))
        )
    }
    # These opaque values use startup's `value or None`; an empty token is no allow-list.
    for name in ("OMNIGENT_RUNNER_TUNNEL_TOKEN", "OMNIGENT_ACCOUNTS_INIT_ADMIN_PASSWORD"):
        if environment.get(name) == "":
            environment.pop(name)
    single_user = os.environ.get("OMNIGENT_LOCAL_SINGLE_USER")
    if local_server and adopting and single_user is None:
        single_user = "1"  # The canonical background launcher supplies this default.
    environment["OMNIGENT_LOCAL_SINGLE_USER"] = (
        "1" if (single_user or "").strip().lower() in {"1", "true", "yes"} else "0"
    )
    if resolve_auth_source() == "accounts":
        cookie = environment.get("OMNIGENT_ACCOUNTS_COOKIE_SECRET")
        if cookie is None and local_server:
            try:
                cookie = (root / "accounts-cookie-secret").read_text().strip()
            except OSError:
                raise click.ClickException(
                    "Cannot read the pair's cookie key; refusing reuse."
                ) from None
        if cookie is not None:
            environment["OMNIGENT_ACCOUNTS_COOKIE_SECRET"] = cookie
        base_url = environment.get("OMNIGENT_ACCOUNTS_BASE_URL")
        if base_url is None or (
            url and _local_server_endpoint(base_url) == _local_server_endpoint(url)
        ):
            environment["OMNIGENT_ACCOUNTS_BASE_URL"] = "<listener>"
    path = resolve_config_path()
    files: dict[str, str] = {}
    github_key_path = None
    if (
        environment.get("OMNIGENT_GITHUB_APP_CLIENT_ID", "").strip()
        and environment.get("OMNIGENT_GITHUB_APP_CLIENT_SECRET", "").strip()
        and not environment.get("OMNIGENT_GITHUB_APP_PRIVATE_KEY", "").strip()
    ):
        github_key_path = environment.get("OMNIGENT_GITHUB_APP_PRIVATE_KEY_PATH", "").strip()
    # These files are loaded at boot. Live admin/sharing files remain live, not snapshotted.
    for name, file_path in (
        ("configuration", path),
        ("github_private_key", github_key_path),
        ("mcp_registry", environment.get("OMNIGENT_MCP_REGISTRY")),
    ):
        if file_path:
            try:
                files[name] = Path(absolute_startup_path(str(file_path))).read_text()
            except OSError:
                raise click.ClickException(
                    "Cannot read a server policy file; refusing reuse."
                ) from None
    return {
        "environment": environment,
        "http_stack": http_stack_options(),
        "files": files,
        "configuration_path": absolute_startup_path(str(path)) if path is not None else None,
        "auth_source": resolve_auth_source(),
        "auth_enabled": _auth_enabled(),
        "base_path": _resolve_effective_base_path(),
        "features": resolve_feature_flags().enabled_names(),
    }


def policy_signature(
    root: Path, *, local_server: bool, url: str | None = None, adopting: bool = False
) -> str:
    """Compare the same private policy for foreground reuse and background adoption."""
    payload = json.dumps(
        _startup_policy(root, local_server=local_server, url=url, adopting=adopting),
        sort_keys=True,
    )
    return (
        "hmac-sha256:"
        + hmac.new(
            _signature_key(root, create=False), payload.encode(), hashlib.sha256
        ).hexdigest()
    )


def signature(
    options: dict[str, Any],
    *,
    configuration: dict[str, Any] | None = None,
    local_server: bool = False,
) -> str:
    """Digest effective settings without publishing a verifier for low-entropy secrets."""
    from omnigent.host.local_server import _local_data_dir

    root = _local_data_dir()
    root.mkdir(parents=True, exist_ok=True)
    previous = _read(root / "plane-pair.json").get("signature", "")
    # Legacy records predate the key; a missing key for an HMAC record must fail closed.
    keyed = isinstance(previous, str) and previous.startswith("hmac-sha256:")
    key = _signature_key(root, create=not keyed)
    from omnigent.host.local_server import _resolve_effective_base_path

    options, resolved = resolve_startup_paths(options, configuration or {})
    resolved.pop("config_path", None)
    cfg = resolved.get("cfg", {})
    memory = cfg.get("memory") if isinstance(cfg.get("memory"), dict) else {}
    # Hash behavior, not whether a value arrived as a default or a rendered child argument.
    config = {
        name: value
        for name, value in options.items()
        if name
        not in {
            "background",
            "admin_password",
            "config_path",
            "database_uri",
            "conversation_database_uri",
            "artifact_location",
            "base_path",
            "listen_fd",
        }
    }
    if local_server:
        config.update(host="127.0.0.1", port=None)
    config["base_path"] = _resolve_effective_base_path()
    config["execution_timeout"] = (
        options.get("execution_timeout") or cfg.get("execution_timeout") or 7200
    )
    config["memory_backend"] = (
        options.get("memory_backend") or memory.get("backend") or "sqlalchemy"
    )
    listener = format_host_port(options.get("host", "127.0.0.1"), options.get("port", 6767))
    payload = json.dumps(
        _canonical_json(
            {
                "options": config,
                "configuration": resolved,
                "policy": _startup_policy(
                    root,
                    local_server=local_server,
                    url=f"http://{listener}",
                ),
            }
        ),
        sort_keys=True,
        default=str,
    )
    return "hmac-sha256:" + hmac.new(key, payload.encode(), hashlib.sha256).hexdigest()


def reusable(root: Path, expected: str) -> str | None:
    record = _read(root / "plane-pair.json")
    from omnigent.host.local_server import server_config_signature

    runtime_signature = server_config_signature(two_process=True)
    if record.get("stopping") and _process(record.get("parent", {})):
        raise click.ClickException(
            "The two-process server is stopping; wait for shutdown to finish."
        )
    matches = (
        record.get("runtime_signature") == runtime_signature
        and record.get("signature") == expected
        and record.get("policy_signature")
        == policy_signature(
            root, local_server=bool(record.get("local_signature")), url=record.get("url")
        )
    )
    if not matches:
        return None
    return _healthy_pair_url(record)


def _healthy_pair_url(record: dict[str, Any]) -> str | None:
    if record.get("stopping") and _process(record.get("parent", {})):
        raise click.ClickException(
            "The two-process server is stopping; wait for shutdown to finish."
        )
    if not record.get("ready"):
        return None
    entries = [record.get("parent", {}), *record.get("children", [])]
    if len(entries) != 3 or not all(_process(entry) for entry in entries):
        return None
    try:
        response = httpx.get(record["url"] + "/health", timeout=2, trust_env=False)
        return record["url"] if response.status_code == 200 else None
    except (KeyError, httpx.HTTPError):
        return None


def recorded_local_pair(root: Path, *, signature: str | None, pid: int) -> bool:
    """Recognize a verified local pair after its caller's runtime settings have changed."""
    record = _read(root / "plane-pair.json")
    parent = record.get("parent")
    return (
        signature is not None
        and record.get("local_signature") == signature
        and isinstance(parent, dict)
        and parent.get("pid") == pid
        and _process(parent) is not None
    )


def adoptable(root: Path) -> str | None:
    """Adopt only a healthy local pair with matching policy; never create a key."""
    from omnigent.host.local_server import server_config_signature

    try:
        record = _read(root / "plane-pair.json")
        runtime = server_config_signature(two_process=True)
        if record.get("local_signature") != runtime or record.get("runtime_signature") != runtime:
            _logger.warning("Pair record is not adoptable: missing or incompatible local settings")
            return None
        expected = policy_signature(root, local_server=True, url=record.get("url"), adopting=True)
        if not hmac.compare_digest(str(record.get("policy_signature", "")), expected):
            _logger.warning("Pair record is not adoptable: server policy differs")
            return None
        result = _healthy_pair_url(record)
        if result is None:
            _logger.warning("Pair record is not adoptable: stale identities or unavailable health")
        return result
    except (
        click.ClickException,
        KeyError,
        TypeError,
        ValueError,
        OSError,
        psutil.Error,
        httpx.HTTPError,
    ):
        _logger.warning("Pair record is not adoptable: invalid record or unreadable policy/key")
        return None


class PairLease:
    """Serialize startup and recover only children with matching process identities."""

    def __init__(self, root: Path, config_signature: str) -> None:
        self.root = root
        self.signature = config_signature
        self.policy_signature: str | None = None
        self.record = root / "plane-pair.json"
        self.local = False
        self.shutdown_grace_s: float | None = None
        self._lock: Any = None

    def __enter__(self) -> PairLease:
        if os.name != "posix":
            raise click.ClickException(
                "Two-process server mode requires POSIX process supervision."
            )
        import fcntl

        self.root.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(self.root / "plane-pair.lock", os.O_CREAT | os.O_RDWR, 0o600)
        self._lock = os.fdopen(descriptor, "w")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self._lock.close()
            record = _read(self.record)
            if record.get("signature") not in (None, self.signature):
                raise click.ClickException(
                    "A two-process server is already running with different settings. "
                    "Stop it with `omnigent server stop` before starting another."
                ) from None
            raise click.ClickException(
                "The two-process server is already running or starting."
            ) from None
        old = _read(self.record)
        grace = recorded_shutdown_grace(old)
        try:
            _reject_live_legacy([old.get("parent", {}), *old.get("children", [])])
            terminate_recorded(old.get("children", []), grace_s=grace if grace is not None else 10)
            for name in ("plane-session.sock", "plane-project.sock"):
                (self.root / name).unlink(missing_ok=True)
        except BaseException:
            self._lock.close()
            raise
        return self

    def write(self, children: list[subprocess.Popen[bytes]], url: str, *, ready: bool) -> None:
        from omnigent.host.local_server import server_config_signature

        value: dict[str, Any] = {
            "parent": _identity(os.getpid()),
            "children": [_identity(child.pid) for child in children],
            "signature": self.signature,
            "url": url,
            "ready": ready,
            "runtime_signature": server_config_signature(two_process=True),
        }
        if self.policy_signature is not None:
            value["policy_signature"] = self.policy_signature
        if self.local:
            value["local_signature"] = server_config_signature(two_process=True)
        if self.shutdown_grace_s is not None:
            value["shutdown_grace_s"] = self.shutdown_grace_s
        self._write(value)

    def _write(self, value: dict[str, Any]) -> None:
        temporary = self.record.with_suffix(".tmp")
        descriptor = os.open(temporary, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w") as output:
            json.dump(value, output)
        temporary.replace(self.record)

    def mark_stopping(self) -> None:
        record = _read(self.record)
        if record.get("parent", {}).get("pid") == os.getpid():
            self._write({**record, "ready": False, "stopping": True})

    def __exit__(self, *_exc: object) -> None:
        try:
            record = _read(self.record)
            _reject_live_legacy(record.get("children", []))
            if not any(_process(entry) for entry in record.get("children", [])):
                self.record.unlink(missing_ok=True)
                for name in ("plane-session.sock", "plane-project.sock"):
                    (self.root / name).unlink(missing_ok=True)
        finally:
            if self._lock is not None:
                self._lock.close()


def watch_parent(descriptor: int) -> None:
    """A pipe closes even after SIGKILL, so children cannot outlive their supervisor."""

    def watch() -> None:
        try:
            os.read(descriptor, 1)
            os.kill(os.getpid(), signal.SIGTERM)
        finally:
            os.close(descriptor)

    threading.Thread(target=watch, name="plane-parent-watch", daemon=True).start()


def _wait_ready(
    children: list[subprocess.Popen[bytes]], client: httpx.Client, shutdown: threading.Event
) -> None:
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        if shutdown.is_set():
            raise click.ClickException("Server pair stopped during startup.")
        for child in children:
            if child.poll() is not None:
                raise click.ClickException(
                    f"Server plane exited during startup (status {child.returncode})."
                )
        try:
            if client.get("/health").status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.1)
    raise click.ClickException("Server plane did not become ready within 90 seconds.")


def child_command(
    plane: str, arguments: list[str], environment: dict[str, str]
) -> tuple[list[str], dict[str, str]]:
    """Build a plane child's command and startup environment without launching it."""
    args = [*arguments, "--plane", plane, "--plane-child"]
    environment = dict(environment)
    # Resolved credentials must not become visible through the process command line.
    for option, variable in (
        ("--database-uri", "OMNIGENT_DATABASE_URI"),
        ("--conversation-database-uri", "OMNIGENT_CONVERSATION_DATABASE_URI"),
        ("--artifact-location", "OMNIGENT_ARTIFACT_LOCATION"),
    ):
        if option in args:
            index = args.index(option)
            environment[variable] = args[index + 1]
            del args[index : index + 2]
    if plane == "project":
        while "--agent" in args:
            index = args.index("--agent")
            del args[index : index + 2]
    return [sys.executable, "-P", "-m", "omnigent.cli", "server", *args], environment


def shutdown_grace(drain_s: float) -> float:
    """Return the time allowed for each child's graceful shutdown."""
    from omnigent.host.local_server import _STOP_GRACE_S
    from omnigent.server.graceful_shutdown import SERVER_GRACEFUL_SHUTDOWN_TIMEOUT_S

    # Lifespan draining follows uvicorn's connection wait; retain the usual teardown allowance.
    return drain_s + SERVER_GRACEFUL_SHUTDOWN_TIMEOUT_S + _STOP_GRACE_S


def recorded_shutdown_grace(record: dict[str, Any]) -> float | None:
    """Read the optional pair budget without changing the fallback for older records."""
    grace = record.get("shutdown_grace_s")
    if isinstance(grace, (int, float)) and not isinstance(grace, bool):
        if math.isfinite(grace) and grace >= 0:
            return float(grace)
    return None


def _wait_recorded(entries: list[dict[str, Any]], timeout: float) -> list[psutil.Process]:
    """Wait using fresh boot-relative identities, rather than cached wall-clock identities."""
    deadline = time.monotonic() + timeout
    while True:
        alive = [process for entry in entries if (process := _process(entry)) is not None]
        remaining = deadline - time.monotonic()
        if not alive or remaining <= 0:
            return alive
        psutil.wait_procs(alive, timeout=min(0.1, remaining))


def terminate_recorded(entries: list[dict[str, Any]], *, grace_s: float) -> None:
    """Terminate, wait and escalate only processes whose recorded identities still match."""
    _reject_live_legacy(entries)
    processes = [process for entry in entries if (process := _process(entry)) is not None]
    for process in processes:
        with contextlib.suppress(psutil.Error):
            process.terminate()
    alive = _wait_recorded(entries, grace_s)
    for process in alive:
        with contextlib.suppress(psutil.Error):
            process.kill()
    remaining = _wait_recorded(entries, PAIR_REAP_S)
    if remaining:
        raise PairSurvivors([process.pid for process in remaining])


def clear_stopped_record(root: Path, record: dict[str, Any]) -> None:
    """Exclude a new startup while removing the stopped pair's own files."""
    import fcntl

    descriptor = os.open(root / "plane-pair.lock", os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(descriptor, "w"):
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        if _read(root / "plane-pair.json") == record:
            (root / "plane-pair.json").unlink(missing_ok=True)
            for name in ("plane-session.sock", "plane-project.sock"):
                (root / name).unlink(missing_ok=True)


def stop_recorded_pair(root: Path, pid: int, *, managed_signature: str | None) -> bool:
    """Clean up a recorded pair; claim managed stop only for its saved registration."""
    record = _read(root / "plane-pair.json")
    grace = recorded_shutdown_grace(record)
    parent_entry = record.get("parent")
    if not isinstance(parent_entry, dict) or parent_entry.get("pid") != pid:
        return False
    managed_pair = bool(managed_signature) and managed_signature == record.get("local_signature")
    _reject_live_legacy([parent_entry, *record.get("children", [])])
    if grace is None:
        if _process(parent_entry) is None and psutil.pid_exists(pid):
            raise click.ClickException(
                "Cannot verify the recorded supervisor; refusing to signal it."
            )
        return False
    parent = _process(parent_entry)
    if parent is None:
        started = _proc.process_create_time(pid)
        # A matching zombie is dead; a different start stamp means PID reuse.
        if started is not None and started != parent_entry.get("started"):
            _logger.warning(
                "Skipping reused supervisor PID %s; checking its recorded children", pid
            )
        if started is None and psutil.pid_exists(pid):
            _logger.warning(
                "Skipping unverifiable supervisor PID %s; checking its recorded children", pid
            )
    # Keep the snapshot: the supervisor can remove its record while stop is waiting.
    if parent is not None:
        with contextlib.suppress(psutil.Error):
            parent.terminate()
        _wait_recorded([parent_entry], grace + PAIR_REAP_S + PAIR_STOP_MARGIN_S)
    try:
        terminate_recorded(record.get("children", []), grace_s=grace if parent is None else 0)
    except PairSurvivors as exc:
        exc.managed_pair = managed_pair
        raise
    if parent is not None and (parent := _process(parent_entry)) is not None:
        with contextlib.suppress(psutil.Error):
            parent.kill()
        _wait_recorded([parent_entry], PAIR_REAP_S)
    clear_stopped_record(root, record)
    return managed_pair


def stop_untracked_pair(root: Path) -> int | None:
    """Stop an identified local pair even when its managed pidfile has been lost."""
    record = _read(root / "plane-pair.json")
    entry = record.get("parent", {})
    if not record.get("local_signature") or not isinstance(entry, dict):
        return None
    _reject_live_legacy([entry, *record.get("children", [])])
    parent = _process(entry)
    children = [process for child in record.get("children", []) if (process := _process(child))]
    if parent is not None:
        with contextlib.suppress(psutil.Error):
            if not any(child.ppid() == parent.pid for child in children):
                return None
    elif not children:
        return None
    pid = entry.get("pid")
    return (
        pid
        if isinstance(pid, int)
        and stop_recorded_pair(root, pid, managed_signature=record.get("local_signature"))
        else None
    )


def validate_socket_paths(root: Path) -> None:
    """Reject paths that cannot fit in the platform's Unix socket address."""
    limit = 104 if sys.platform == "darwin" else 108
    for name in ("plane-session.sock", "plane-project.sock"):
        if len(os.fsencode(root / name)) >= limit:
            raise click.ClickException(
                f"Two-process socket paths must be shorter than {limit} bytes; "
                "choose a shorter OMNIGENT_DATA_DIR."
            )


def run_pair(
    lease: PairLease,
    *,
    arguments: list[str],
    host: str,
    port: int,
    listener: socket.socket | None,
    canonical: bool,
    shutdown_drain_s: float = 0,
) -> None:
    """Start project first, then session, and stop the pair on any child exit."""
    children: list[subprocess.Popen[bytes]] = []
    validate_socket_paths(lease.root)
    lease.shutdown_grace_s = shutdown_grace(shutdown_drain_s)
    lease.local = canonical or os.environ.get("OMNIGENT_PLANE_LOCAL_PAIR") == "1"
    read_fd, write_fd = os.pipe()
    shutdown = threading.Event()
    previous = {}
    for signum in (signal.SIGINT, signal.SIGTERM):
        previous[signum] = signal.signal(signum, lambda *_: shutdown.set())
    env = {
        **startup_environment(),
        TOKEN: secrets.token_hex(32),
        INTERNAL_SOCKET: str(lease.root / "plane-session.sock"),
        PROJECT_SOCKET: str(lease.root / "plane-project.sock"),
        PARENT_FD: str(read_fd),
    }
    env.pop(PUBLIC_FD, None)
    url = f"http://{format_host_port(host, port)}"
    try:
        for plane in ("project", "session"):
            child_env = dict(env)
            descriptors = [read_fd]
            if plane == "session" and listener is not None:
                descriptors.append(listener.fileno())
                child_env[PUBLIC_FD] = str(listener.fileno())
            child_args, child_env = child_command(plane, arguments, child_env)
            child = subprocess.Popen(
                child_args,
                env=child_env,
                pass_fds=tuple(descriptors),
                start_new_session=True,
            )
            children.append(child)
            lease.write(children, url, ready=False)
            if plane == "project":
                transport = httpx.HTTPTransport(uds=env[PROJECT_SOCKET])
                with httpx.Client(
                    transport=transport,
                    base_url="http://project-plane",
                    timeout=1,
                    headers={"X-Omnigent-Plane-Token": env[TOKEN]},
                ) as client:
                    _wait_ready(children, client, shutdown)
            else:
                with httpx.Client(base_url=url, timeout=1, trust_env=False) as client:
                    _wait_ready(children, client, shutdown)
        lease.write(children, url, ready=True)
        if canonical:
            from omnigent.host.local_server import register_local_server

            register_local_server(port, two_process=True)
        click.echo(f"Two-process server ready at {url}")
        while not shutdown.wait(0.1):
            for plane, child in zip(("project", "session"), children, strict=True):
                if child.poll() is not None:
                    raise click.ClickException(
                        f"The {plane} plane exited (status {child.returncode}); "
                        "stopping the server pair."
                    )
    finally:
        with contextlib.suppress(OSError):
            lease.mark_stopping()
        os.close(write_fd)
        os.close(read_fd)
        # Both children share deadlines, including time for application lifespan cleanup.
        started = time.monotonic()
        terminate_deadline = started + lease.shutdown_grace_s
        reap_deadline = terminate_deadline + PAIR_REAP_S
        for child in children:
            if child.poll() is None:
                child.terminate()
        for child in children:
            try:
                child.wait(timeout=max(0, terminate_deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                child.kill()
        for child in children:
            try:
                child.wait(timeout=max(0, reap_deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                _logger.warning("Plane child %s did not exit after SIGKILL", child.pid)
        if canonical:
            from omnigent.host.local_server import clear_local_server_record

            clear_local_server_record()
        for signum, handler in previous.items():
            signal.signal(signum, handler)
