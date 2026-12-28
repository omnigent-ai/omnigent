"""Process manager for a per-conversation ``opencode serve`` server.

Mirrors :mod:`omnigent.harnesses.codex_native.app_server` but for OpenCode's HTTP +
SSE transport. The runner owns this server (and the SSE forwarder); the
harness-side executor injects web turns over REST using the loopback URL
and auth secret published in the bridge state.

Responsibilities:

- Resolve and version-check the ``opencode`` CLI.
- Allocate a loopback port and per-session XDG data/config roots.
- Launch ``opencode serve --hostname 127.0.0.1 --port <port>`` with a
  random ``OPENCODE_PASSWORD`` and the per-session XDG dirs.
- Poll the HTTP API for readiness.
- Expose ``base_url``, ``auth_headers``, ``xdg_data_home`` /
  ``xdg_config_home``, and a process handle.
- Build the ``opencode --server <url> --session <id>`` argv + env for the
  terminal TUI (the Codex ``--remote`` analog).
- Terminate the process on session close / runner shutdown.

Security posture: bind to ``127.0.0.1`` only, random per-session password,
per-session XDG dirs (never the user's global OpenCode state). The server
is runner-internal — the web UI attaches to Omnigent terminal resources,
never to the OpenCode HTTP port.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import shutil
import socket
import subprocess
import threading
import urllib.parse
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import IO

import httpx
import psutil
from packaging.version import InvalidVersion, Version

from omnigent.git_providers.github import gh_config_dir
from omnigent.harnesses.diagnostics import (
    MAX_STDERR_RECORD_BYTES,
    HarnessStderrExporter,
    bounded_diagnostic_tail,
    report_stderr_capture_start_failure,
)
from omnigent.harnesses.opencode_native.bridge import (
    OPENCODE_DB_ENV_VAR,
    OPENCODE_PASSWORD_ENV_VAR,
    OPENCODE_SERVER_PASSWORD_ENV_VAR,
    auth_headers_for_secret,
    ensure_auth_secret,
    opencode_db_path_for_bridge_dir,
    xdg_config_home_for_bridge_dir,
    xdg_data_home_for_bridge_dir,
    xdg_state_home_for_bridge_dir,
)
from omnigent.harnesses.opencode_native.client import (
    OPENCODE_MAX_VERSION_EXCLUSIVE,
    OPENCODE_MIN_VERSION,
    OPENCODE_SKIP_VERSION_CHECK_ENV,
    OpenCodeClient,
    opencode_version_check_skipped,
)
from omnigent.harnesses.opencode_native.process_registry import (
    OpenCodeNativeServerRegistration,
    register_opencode_native_server,
)
from omnigent.harnesses.opencode_native.provider import build_opencode_config_gate_content
from omnigent.inner import _proc
from omnigent.inner._proc import process_create_time
from omnigent.inner.agent_env import forwarded_session_env_names
from omnigent.process_logging import harness_stderr_capture_enabled
from omnigent.state_layout import data_dir, default_config_dir, single_tree

_logger = logging.getLogger(__name__)

# Env vars the OpenCode server inherits from the parent that are safe and
# useful (provider creds + proxy). Everything else is filtered out so the
# server runs against a clean, per-session environment.
_ENV_PASSTHROUGH_PREFIXES = (
    "OPENAI_",
    "ANTHROPIC_",
    "OPENCODE_",
    "DATABRICKS_",
    "GEMINI_",
    "GOOGLE_",
    "HTTP_",
    "HTTPS_",
    "NO_PROXY",
    "ALL_PROXY",
)
_ENV_PASSTHROUGH_KEYS = (
    "PATH",
    "HOME",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "no_proxy",
    "http_proxy",
    "https_proxy",
)
_RUNNER_ENV_PASSTHROUGH_ENV_VAR = "OMNIGENT_RUNNER_ENV_PASSTHROUGH"
# OpenCode env the parent must never leak into the isolated per-session server
# (global config, a foreign SQLite store, another server's password). Dropped
# despite matching the ``OPENCODE_`` passthrough prefix; the launcher sets its own below.
_ENV_OPENCODE_DENYLIST = frozenset(
    {
        "OPENCODE_CONFIG",
        "OPENCODE_CONFIG_CONTENT",
        "OPENCODE_CONFIG_DIR",
        "OPENCODE_DB",
        "OPENCODE_PASSWORD",
        "OPENCODE_SERVER_PASSWORD",
    }
)
# How long a ``--stdio`` server gets to exit after its stdin closes.
_STDIN_CLOSE_GRACE_S = 3.0
# Opt-in stderr diagnostics (OMNIGENT_HARNESS_STDERR_ENABLED); see docs/harness-diagnostics.md.
OPENCODE_PRINT_LOGS_FLAG = "--print-logs"
_STDERR_SOURCE_KIND = "opencode_serve_stderr"
_STDERR_THREAD_PREFIX = "opencode-stderr-diagnostics"
_STDERR_RECENT_LINES = 20
_STDERR_EXCERPT_LINES = 5
_STDERR_LINE_CHARS = 16 * 1024
_STDERR_READER_JOIN_S = 1.0

_VERSION_RE = re.compile(r"(\d+\.\d+\.\d+(?:[-.][0-9A-Za-z]+)*)")


class OpenCodeVersionError(RuntimeError):
    """Raised when the installed ``opencode`` CLI is an unsupported version."""


class OpenCodeCliNotFoundError(RuntimeError):
    """Raised when no ``opencode`` executable can be resolved on ``PATH``."""


def find_opencode_cli(opencode_path: str | None = None) -> str:
    """
    Resolve the ``opencode`` executable.

    :param opencode_path: Explicit path override; ``None`` searches ``PATH``.
    :returns: Absolute path to the ``opencode`` binary.
    :raises OpenCodeCliNotFoundError: When no binary can be resolved.
    """
    if opencode_path:
        if os.path.isabs(opencode_path) and os.access(opencode_path, os.X_OK):
            return opencode_path
        resolved = shutil.which(opencode_path)
        if resolved:
            return resolved
        raise OpenCodeCliNotFoundError(f"opencode executable not found: {opencode_path!r}")
    resolved = shutil.which("opencode")
    if not resolved:
        raise OpenCodeCliNotFoundError(
            "opencode CLI not found on PATH; install the '@opencode/cli' npm package"
        )
    return resolved


def parse_opencode_version(text: str) -> str | None:
    """
    Extract a semver string from ``opencode --version`` output.

    :param text: Raw CLI output, e.g. ``"opencode v2.0.18"`` or ``"2.0.18"``.
    :returns: The parsed version, e.g. ``"2.0.18"``, or ``None``.
    """
    match = _VERSION_RE.search(text or "")
    return match.group(1) if match else None


def check_opencode_version(
    version: str,
    *,
    minimum: str = OPENCODE_MIN_VERSION,
    maximum_exclusive: str = OPENCODE_MAX_VERSION_EXCLUSIVE,
) -> None:
    """
    Validate an OpenCode version against the supported range.

    :param version: Version string, e.g. ``"1.17.7"``.
    :param minimum: Inclusive lower bound.
    :param maximum_exclusive: Exclusive upper bound.
    :raises OpenCodeVersionError: When *version* is unparsable or outside
        ``[minimum, maximum_exclusive)``.
    """
    try:
        parsed = Version(version)
        low = Version(minimum)
        high = Version(maximum_exclusive)
    except InvalidVersion as exc:
        raise OpenCodeVersionError(f"Unparsable OpenCode version {version!r}: {exc}") from exc
    if parsed < low or parsed >= high:
        raise OpenCodeVersionError(
            f"Unsupported OpenCode version {version}: requires >={minimum},<{maximum_exclusive}. "
            "Install a pinned '@opencode/cli' release."
        )


def resolve_opencode_version(opencode_path: str) -> str:
    """
    Run ``opencode --version`` and return the parsed version.

    :param opencode_path: Path to the ``opencode`` binary.
    :returns: Parsed version string, e.g. ``"1.17.7"``.
    :raises OpenCodeVersionError: When the version cannot be determined.
    """
    try:
        completed = subprocess.run(
            [opencode_path, "--version"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise OpenCodeVersionError(f"Could not run 'opencode --version': {exc}") from exc
    output = f"{completed.stdout}\n{completed.stderr}"
    version = parse_opencode_version(output)
    if version is None:
        raise OpenCodeVersionError(f"Could not parse OpenCode version from: {output!r}")
    return version


def _descendant_pids(pid: int) -> list[int]:
    """Return ``pid`` and its descendants, walking each parent's own children list.

    psutil's recursive ``children()`` scans every process on the host, and the readiness
    poll repeats that every attempt. ``/proc/<pid>/task/<tid>/children`` lists just one
    parent's children. Without ``/proc`` (non-Linux), psutil is the fallback.
    """
    if not os.path.isdir("/proc"):
        return _psutil_descendant_pids(pid)
    pids = [pid]
    index = 0
    while index < len(pids):
        parent = pids[index]
        index += 1
        try:
            tids = os.listdir(f"/proc/{parent}/task")
        except OSError:
            continue  # The process exited, so it has no children to walk.
        for tid in tids:
            children_path = Path(f"/proc/{parent}/task/{tid}/children")
            try:
                pids.extend(int(token) for token in children_path.read_text().split())
            except FileNotFoundError:
                if Path(f"/proc/{parent}/task/{tid}").is_dir():
                    # A kernel without CONFIG_PROC_CHILDREN has no children files, so
                    # they can't say "none".
                    return _psutil_descendant_pids(pid)
            except (OSError, ValueError):
                continue  # The thread exited.
    return pids


def _psutil_descendant_pids(pid: int) -> list[int]:
    try:
        return [pid, *(c.pid for c in psutil.Process(pid).children(recursive=True))]
    except (psutil.Error, OSError) as exc:
        _warn_uninspectable(pid, None, exc)
        return []


_UNINSPECTABLE_WARNED: set[int] = set()


def _warn_uninspectable(pid: int, port: int | None, exc: BaseException) -> None:
    """Log once per server pid that its process tree couldn't be inspected, so a readiness
    timeout that follows isn't silent."""
    if pid in _UNINSPECTABLE_WARNED:
        return
    _UNINSPECTABLE_WARNED.add(pid)
    _logger.warning(
        "Can't inspect the opencode serve process tree (pid=%s, port=%s) to confirm it owns its "
        "listener; readiness waits until it can: %r",
        pid,
        port,
        exc,
    )


def _linux_process_start_id(pid: int) -> str | None:
    """Return a wall-clock-independent Linux process identity ``linux:<boot_id>:<starttime>``."""
    try:
        boot_id = Path("/proc/sys/kernel/random/boot_id").read_bytes().decode("ascii").strip()
        stat = Path(f"/proc/{pid}/stat").read_bytes()
    except (OSError, UnicodeDecodeError):
        return None
    # Field 2 (comm) may contain arbitrary non-UTF-8 bytes, spaces, or parens; parse raw bytes
    # after the last b')' so field 22 (ASCII starttime ticks since boot) is index 19.
    rparen = stat.rfind(b")")
    if rparen < 0 or not boot_id:
        return None
    fields = stat[rparen + 1 :].split()
    if len(fields) <= 19:
        return None
    try:
        starttime = fields[19].decode("ascii")
    except UnicodeDecodeError:
        return None
    if not starttime.isdigit():
        return None
    return f"linux:{boot_id}:{starttime}"


def _process_start_id(pid: int) -> str | None:
    """Return a process-generation identifier for *pid* (wall-clock-independent on Linux)."""
    if os.path.isdir("/proc"):
        return _linux_process_start_id(pid)
    try:
        stamp = process_create_time(pid)
    except (psutil.Error, OSError):
        return None
    return None if stamp is None else f"psutil:{stamp!r}"


def _start_id_matches(actual: str | None, expected: str) -> bool:
    """Compare two process-generation identifiers from :func:`_process_start_id` exactly."""
    return actual is not None and actual == expected


def _process_tree_listens_on(
    pid: int,
    *,
    hostname: str,
    port: int,
    expected_start_id: str | None = None,
) -> bool:
    """Whether ``pid`` or a descendant holds a TCP LISTEN socket on ``hostname:port``.

    Fails closed: a process tree that cannot be inspected counts as not listening, and
    when ``expected_start_id`` is provided a mismatched process identity (PID reuse) is
    rejected before inspecting sockets.
    ``AttributeError`` covers psutil 5.9, which has ``connections`` rather than
    ``net_connections``.
    """
    if expected_start_id is not None and not _start_id_matches(
        _process_start_id(pid), expected_start_id
    ):
        return False
    processes = []
    for tree_pid in _descendant_pids(pid):
        try:
            processes.append(psutil.Process(tree_pid))
        except (psutil.Error, OSError):
            continue
    for process in processes:
        try:
            connections = process.net_connections(kind="tcp")
        except (psutil.Error, OSError, AttributeError):
            try:
                connections = process.connections(kind="tcp")
            except (psutil.Error, OSError, AttributeError) as exc:
                _warn_uninspectable(pid, port, exc)
                continue
        for connection in connections:
            address = connection.laddr
            if (
                connection.status == psutil.CONN_LISTEN
                and address
                and address.port == port
                and getattr(address, "ip", None) == hostname
            ):
                return True
    return False


def allocate_loopback_port() -> int:
    """
    Allocate an ephemeral loopback TCP port.

    :returns: A free port number on ``127.0.0.1``.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def build_opencode_serve_args(
    *,
    hostname: str,
    port: int,
    opencode_args: Sequence[str] = (),
) -> list[str]:
    """
    Build the ``opencode serve`` argv tail (after the executable).

    Always passes explicit ``--hostname``/``--port``. ``--stdio`` ties the
    server's lifetime to its stdin: it exits when the launcher closes the pipe,
    so a crashed runner never orphans it.

    :param hostname: Bind hostname, e.g. ``"127.0.0.1"``.
    :param port: Bind port.
    :param opencode_args: Extra pass-through args.
    :returns: Argv tail, e.g. ``["serve", "--hostname", "127.0.0.1",
        "--port", "49231", "--stdio"]``.
    """
    return ["serve", "--hostname", hostname, "--port", str(port), "--stdio", *opencode_args]


def build_tui_command(
    opencode_path: str,
    *,
    base_url: str,
    session_id: str,
    workspace: str,
    extra_args: Sequence[str] = (),
) -> list[str]:
    """
    Build the full argv for the OpenCode TUI bound to this session's server.

    The TUI connects to the runner-owned ``opencode serve`` (``--server``) and
    opens the Omnigent-owned session, so the terminal, forwarder, and web UI
    drive one OpenCode session. The password travels in the environment (see
    :func:`opencode_terminal_env`), never on argv.

    :param opencode_path: Path to the ``opencode`` binary.
    :param base_url: Server URL, e.g. ``"http://127.0.0.1:49231"``.
    :param session_id: OpenCode session id, e.g. ``"ses_abc123"``.
    :param workspace: Directory the TUI starts in (positional argument).
    :param extra_args: User pass-through args appended last.
    :returns: ``[opencode, "--server", url, "--session", id, workspace, *extra]``.
    """
    return [
        opencode_path,
        "--server",
        base_url,
        "--session",
        session_id,
        workspace,
        *extra_args,
    ]


def filtered_server_env(
    *,
    bridge_dir: Path,
    auth_secret: str,
    extra_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """
    Build the launch environment for ``opencode serve``.

    Per-session XDG dirs isolate OpenCode's state from the user's global
    config; ``GH_CONFIG_DIR`` keeps the GitHub CLI on the host's own login,
    which that isolation would otherwise hide from the agent's shell.
    ``OPENCODE_PASSWORD`` (plus the legacy ``OPENCODE_SERVER_PASSWORD``) secures
    the loopback server. Only provider/proxy env, operator-declared runner
    passthrough vars, and variables the launching CLI forwarded for this
    session are passed through.

    :param bridge_dir: Native OpenCode bridge directory.
    :param auth_secret: Server password for basic auth.
    :param extra_env: Additional provider env (e.g. from Omnigent setup).
    :returns: The environment mapping for the server subprocess.
    """
    extra_names = {
        name.strip()
        for name in os.environ.get(_RUNNER_ENV_PASSTHROUGH_ENV_VAR, "").split(",")
        if name.strip()
    } | forwarded_session_env_names()
    env: dict[str, str] = {}
    for key, value in os.environ.items():
        if key in _ENV_OPENCODE_DENYLIST:
            # Never inherit the parent's OpenCode config, DB, or password.
            continue
        if (
            key in _ENV_PASSTHROUGH_KEYS
            or key.startswith(_ENV_PASSTHROUGH_PREFIXES)
            or key in extra_names
        ):
            env[key] = value
    # gh resolves its config under XDG_CONFIG_HOME, so the per-session override
    # below would hide the host's `gh auth login`; pin gh to the host's dir.
    # Without a home directory there is no host login to expose.
    with contextlib.suppress(RuntimeError):
        env["GH_CONFIG_DIR"] = gh_config_dir()
    env.update(extra_env or {})
    # Pin the session gate after project config while preserving other caller settings.
    env["OPENCODE_CONFIG_CONTENT"] = build_opencode_config_gate_content(
        env.get("OPENCODE_CONFIG_CONTENT")
    )
    # The per-session XDG dirs below would hide Omnigent's own files from an
    # `omnigent` command the agent runs.
    if single_tree() is None:
        env.setdefault("OMNIGENT_CONFIG_HOME", str(default_config_dir()))
        env.setdefault("OMNIGENT_DATA_DIR", str(data_dir()))
    env["XDG_DATA_HOME"] = str(xdg_data_home_for_bridge_dir(bridge_dir))
    env["XDG_CONFIG_HOME"] = str(xdg_config_home_for_bridge_dir(bridge_dir))
    env["XDG_STATE_HOME"] = str(xdg_state_home_for_bridge_dir(bridge_dir))
    env[OPENCODE_DB_ENV_VAR] = str(opencode_db_path_for_bridge_dir(bridge_dir))
    env[OPENCODE_PASSWORD_ENV_VAR] = auth_secret
    env[OPENCODE_SERVER_PASSWORD_ENV_VAR] = auth_secret
    return env


def opencode_terminal_env(
    secret: str,
    *,
    xdg_data_home: Path | None = None,
    xdg_config_home: Path | None = None,
    xdg_state_home: Path | None = None,
) -> dict[str, str]:
    """
    Build the environment for the OpenCode TUI terminal process.

    :param secret: The per-session server password.
    :param xdg_data_home: Per-session ``XDG_DATA_HOME`` so TUI-local state stays
        out of the user's global OpenCode data dir; ``None`` leaves it unset.
    :param xdg_config_home: Per-session ``XDG_CONFIG_HOME``; ``None`` leaves it
        unset.
    :param xdg_state_home: Per-session ``XDG_STATE_HOME`` so the TUI does not
        reopen tabs from an earlier session of the same workspace; ``None``
        leaves it unset.
    :returns: Env carrying the password as ``OPENCODE_PASSWORD`` and the legacy
        ``OPENCODE_SERVER_PASSWORD``.
    """
    env = {
        OPENCODE_PASSWORD_ENV_VAR: secret,
        OPENCODE_SERVER_PASSWORD_ENV_VAR: secret,
    }
    if xdg_data_home is not None:
        env["XDG_DATA_HOME"] = str(xdg_data_home)
    if xdg_config_home is not None:
        env["XDG_CONFIG_HOME"] = str(xdg_config_home)
    if xdg_state_home is not None:
        env["XDG_STATE_HOME"] = str(xdg_state_home)
    return env


class OpenCodeNativeServer:
    """
    A managed ``opencode serve`` subprocess bound to one conversation.

    :param bridge_dir: Native OpenCode bridge directory.
    :param workspace: Working directory for the server.
    :param opencode_path: Path to the ``opencode`` binary; ``None``
        searches ``PATH``.
    :param hostname: Bind hostname (always loopback).
    :param port: Explicit port; ``None`` allocates an ephemeral one.
    :param extra_env: Provider env merged into the launch environment.
    :param opencode_args: Extra ``serve`` pass-through args.
    :param verify_version: Whether to version-check the CLI on start.
    :param session_id: Omnigent conversation id, used to label exported
        diagnostics, e.g. ``"conv_ab12"``; ``None`` leaves them unlabelled.
    """

    def __init__(
        self,
        *,
        bridge_dir: Path,
        workspace: Path,
        opencode_path: str | None = None,
        hostname: str = "127.0.0.1",
        port: int | None = None,
        extra_env: Mapping[str, str] | None = None,
        opencode_args: Sequence[str] = (),
        verify_version: bool = True,
        session_id: str | None = None,
    ) -> None:
        self.bridge_dir = bridge_dir
        self.session_id = session_id
        self.workspace = workspace
        self.hostname = hostname
        self._explicit_port = port
        self._extra_env = dict(extra_env or {})
        self._opencode_args = tuple(opencode_args)
        self._verify_version = verify_version
        self.opencode_path = find_opencode_cli(opencode_path)
        self.auth_secret = ensure_auth_secret(bridge_dir)
        self.xdg_data_home = xdg_data_home_for_bridge_dir(bridge_dir)
        self.xdg_config_home = xdg_config_home_for_bridge_dir(bridge_dir)
        self.xdg_state_home = xdg_state_home_for_bridge_dir(bridge_dir)
        self.port: int | None = port
        self.process: subprocess.Popen[bytes] | None = None
        self.process_start_id: str | None = None
        self.process_registration: OpenCodeNativeServerRegistration | None = None
        self.version: str | None = None
        # Raw recent stderr lines; only redacted excerpts ever leave the process.
        self.recent_stderr: deque[str] = deque(maxlen=_STDERR_RECENT_LINES)
        self.stderr_capture_error_type: str | None = None
        self._stderr_capture = False
        self._stderr_reader: threading.Thread | None = None
        self._stderr_exporter: HarnessStderrExporter | None = None

    @property
    def base_url(self) -> str:
        """:returns: The server base URL once a port is bound."""
        if self.port is None:
            raise RuntimeError("OpenCode server has no port yet; call start() first")
        return f"http://{self.hostname}:{self.port}"

    @property
    def auth_headers(self) -> dict[str, str]:
        """:returns: Basic-auth headers for the server."""
        return auth_headers_for_secret(self.auth_secret)

    @property
    def env(self) -> dict[str, str]:
        """:returns: The launch environment for the server process."""
        return filtered_server_env(
            bridge_dir=self.bridge_dir,
            auth_secret=self.auth_secret,
            extra_env=self._extra_env,
        )

    def build_argv(self) -> list[str]:
        """
        Build the full server argv for the resolved port.

        :returns: ``[opencode, serve, --hostname, ..., --port, ...]``.
        :raises RuntimeError: When no port has been allocated.
        """
        if self.port is None:
            raise RuntimeError("OpenCode server port not allocated")
        opencode_args = list(self._opencode_args)
        if self._stderr_capture and OPENCODE_PRINT_LOGS_FLAG not in opencode_args:
            # OpenCode logs to its own file unless asked to print to stderr.
            opencode_args.append(OPENCODE_PRINT_LOGS_FLAG)
        return [
            self.opencode_path,
            *build_opencode_serve_args(
                hostname=self.hostname,
                port=self.port,
                opencode_args=opencode_args,
            ),
        ]

    async def start(self) -> None:
        """
        Launch the server subprocess and wait until it is ready.

        :raises OpenCodeVersionError: When the CLI version is unsupported.
        :raises RuntimeError: When the server does not become ready.
        """
        if self._verify_version:
            self.version = resolve_opencode_version(self.opencode_path)
            if opencode_version_check_skipped():
                _logger.warning(
                    "%s set; skipping OpenCode version gate (got %s, supported >=%s,<%s)",
                    OPENCODE_SKIP_VERSION_CHECK_ENV,
                    self.version,
                    OPENCODE_MIN_VERSION,
                    OPENCODE_MAX_VERSION_EXCLUSIVE,
                )
            else:
                check_opencode_version(self.version)
        if self.port is None:
            self.port = self._explicit_port or allocate_loopback_port()
        self._stderr_capture = harness_stderr_capture_enabled()
        argv = self.build_argv()
        _logger.info(
            "Launching opencode serve: port=%s workspace=%s xdg_data=%s",
            self.port,
            self.workspace,
            self.xdg_data_home,
        )
        self.recent_stderr.clear()
        # Own process group, recorded so host maintenance can reap it if this runner dies.
        self.process = subprocess.Popen(
            argv,
            cwd=str(self.workspace),
            env=self.env,
            # ``--stdio`` serves until stdin closes; keep the pipe open.
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE if self._stderr_capture else subprocess.DEVNULL,
            **_proc.spawn_kwargs(),
        )
        self.process_start_id = _process_start_id(self.process.pid)
        if self._stderr_capture and self.process.stderr is not None:
            self._start_stderr_capture(self.process.stderr, pid=self.process.pid)
        try:
            self.process_registration = register_opencode_native_server(self.process.pid)
            await self._wait_until_ready()
        except BaseException:
            # No caller owns the child until startup succeeds.
            await self.close()
            raise

    def _start_stderr_capture(self, stream: IO[bytes], *, pid: int) -> None:
        """Drain stderr on a daemon thread and export it while diagnostics are on."""
        exporter: HarnessStderrExporter | None = None
        self.stderr_capture_error_type = None
        try:
            exporter = HarnessStderrExporter(
                logger=_logger,
                label="OpenCode",
                harness="opencode-native",
                source_kind=_STDERR_SOURCE_KIND,
                thread_prefix=_STDERR_THREAD_PREFIX,
                pid=pid,
                session_id=lambda: self.session_id,
            )
        except Exception as exc:  # noqa: BLE001 - capture must never stop pipe draining
            self.stderr_capture_error_type = type(exc).__name__[:128]
            report_stderr_capture_start_failure(
                logger=_logger,
                label="OpenCode",
                harness="opencode-native",
                source_kind=_STDERR_SOURCE_KIND,
                thread_prefix="opencode-stderr",
                session_id=self.session_id,
                pid=pid,
                error_type=self.stderr_capture_error_type,
            )
        self._stderr_exporter = exporter
        # Always drain: an unread pipe would stall the server once it fills.
        reader = threading.Thread(
            target=self._drain_stderr,
            args=(stream, exporter),
            name=f"opencode-stderr-reader-{pid}",
            daemon=True,
        )
        self._stderr_reader = reader
        reader.start()

    def _drain_stderr(self, stream: IO[bytes], exporter: HarnessStderrExporter | None) -> None:
        """Split stderr into records for the recent-lines buffer and the exporter."""
        pending = bytearray()
        omitted_bytes = 0

        def record_line(*, newline: bool) -> None:
            text = pending[:_STDERR_LINE_CHARS].decode("utf-8", errors="replace").rstrip()
            if omitted_bytes or len(pending) > _STDERR_LINE_CHARS:
                text = f"{text}...[truncated]"
            self.recent_stderr.append(text)
            if exporter is not None:
                exporter.submit(
                    bytes(pending) + (b"\n" if newline else b""), bytes_omitted=omitted_bytes
                )

        try:
            while chunk := stream.read1(8 * 1024):  # type: ignore[attr-defined]
                parts = chunk.split(b"\n")
                for index, part in enumerate(parts):
                    remaining = MAX_STDERR_RECORD_BYTES - len(pending)
                    pending.extend(part[:remaining])
                    omitted_bytes += max(0, len(part) - remaining)
                    if index < len(parts) - 1:
                        record_line(newline=True)
                        pending.clear()
                        omitted_bytes = 0
        except (OSError, ValueError):
            pass  # The pipe closed under us during teardown.
        finally:
            if pending or omitted_bytes:
                record_line(newline=False)
            if exporter is not None:
                exporter.finish()

    def _stderr_excerpt(self) -> str:
        """Return a redacted tail of recent stderr for startup errors, or ``""`` when off."""
        if not self._stderr_capture:
            return ""
        tail = bounded_diagnostic_tail(list(self.recent_stderr)[-_STDERR_EXCERPT_LINES:])
        text = str(tail["tail"]).replace("\n", " | ")
        return f"; stderr: {text}" if text else ""

    async def _stop_stderr_capture(self) -> None:
        """Let the reader reach EOF, then flush the exporter; both waits are bounded."""
        reader, self._stderr_reader = self._stderr_reader, None
        exporter, self._stderr_exporter = self._stderr_exporter, None
        if reader is not None:
            # A descendant can keep the pipe open after the server exits.
            await asyncio.to_thread(reader.join, _STDERR_READER_JOIN_S)
        if exporter is not None:
            with contextlib.suppress(Exception):
                await asyncio.to_thread(exporter.close)

    def _owns_listener(self) -> bool:
        """Whether the spawned server, or a process it started, holds the listening socket."""
        if self.process is None or self.port is None:
            return False
        return _process_tree_listens_on(
            self.process.pid,
            hostname=self.hostname,
            port=self.port,
            expected_start_id=getattr(self, "process_start_id", None),
        )

    async def _wait_until_ready(self, *, attempts: int = 60, delay: float = 0.5) -> None:
        """
        Poll ``GET /api/info`` until the server reports ready.

        The server answers 503 while booting and 200 once its routes are live;
        the ready body's ``version`` is recorded on :attr:`version`.

        The port is released before the child binds it, so another local user can
        bind it first. No request, and so no password, is sent until the spawned
        process tree holds the listening socket.

        :param attempts: Maximum readiness polls.
        :param delay: Seconds between polls.
        :raises RuntimeError: When the server rejects the password, exits early,
            or never becomes ready.
        """
        last_error = "no response"
        async with httpx.AsyncClient(
            base_url=self.base_url,
            headers=self.auth_headers,
            timeout=httpx.Timeout(5.0, connect=2.0),
        ) as client:
            for _ in range(attempts):
                if self.process is not None and self.process.poll() is not None:
                    reader = self._stderr_reader
                    if reader is not None:
                        # Let the reader collect the exit output before quoting it.
                        await asyncio.to_thread(reader.join, _STDERR_READER_JOIN_S)
                    raise RuntimeError(
                        f"opencode serve exited early with code {self.process.returncode}"
                        f"{self._stderr_excerpt()}"
                    )
                # psutil walks the process tree synchronously; keep it off the shared event loop.
                if not await asyncio.to_thread(self._owns_listener):
                    last_error = f"port {self.port} is not held by opencode serve"
                    await asyncio.sleep(delay)
                    continue
                try:
                    response = await client.get("/api/info")
                except httpx.HTTPError as exc:
                    last_error = repr(exc)
                else:
                    if response.status_code == 200:
                        self._record_info(response)
                        return
                    if response.status_code == 401:
                        raise RuntimeError("opencode serve rejected the per-session password")
                    last_error = f"HTTP {response.status_code}"
                await asyncio.sleep(delay)
        raise RuntimeError(
            f"opencode serve did not become ready: {last_error}{self._stderr_excerpt()}"
        )

    def _record_info(self, response: httpx.Response) -> None:
        """
        Record the server-reported version from a ready ``/api/info`` response.

        :param response: The 200 response; its body is the bare ``ServerInfo``
            object ``{version, pid, urls, paths}``.
        """
        try:
            body = response.json()
        except ValueError:
            _logger.debug("opencode serve /api/info body was not JSON")
            return
        version = body.get("version") if isinstance(body, dict) else None
        if isinstance(version, str) and version:
            self.version = version
        else:
            _logger.debug("opencode serve /api/info body had no version: %r", body)

    def client(self, *, directory: str | None = None) -> OpenCodeClient:
        """
        Build an :class:`OpenCodeClient` bound to this server.

        :param directory: Optional workspace directory routing header.
        :returns: A new client (caller owns closing it).
        """
        return OpenCodeClient(
            self.base_url,
            headers=self.auth_headers,
            directory=directory or str(self.workspace),
            verify_listener=self._owns_listener,
        )

    async def close(self) -> None:
        """Stop the server: close stdin (graceful ``--stdio`` exit), then escalate."""
        process = self.process
        if process is None:
            await self._stop_stderr_capture()
            return
        if process.stdin is not None:
            with contextlib.suppress(OSError):
                process.stdin.close()
        if process.poll() is None:
            try:
                await asyncio.to_thread(process.wait, _STDIN_CLOSE_GRACE_S)
            except subprocess.TimeoutExpired:
                _proc.terminate_tree(process)
                try:
                    await asyncio.to_thread(process.wait, 10)
                except subprocess.TimeoutExpired:
                    _proc.kill_tree(process)
                    await asyncio.to_thread(process.wait)
        if self.process_registration is not None:
            self.process_registration.release()
            self.process_registration = None
        self.process = None
        self.process_start_id = None
        await self._stop_stderr_capture()


def _listener_verifier_for_url(
    base_url: str,
    *,
    server_pid: int,
    server_start_id: str | None = None,
) -> Callable[[], bool]:
    """Build a fail-closed listener-ownership predicate for *base_url* and *server_pid*."""
    parsed = urllib.parse.urlparse(base_url)
    hostname = parsed.hostname
    port = parsed.port
    if not hostname or port is None:
        return lambda: False
    return lambda: _process_tree_listens_on(
        server_pid,
        hostname=hostname,
        port=port,
        expected_start_id=server_start_id,
    )


def client_for_state(
    *,
    base_url: str,
    auth_secret: str | None,
    directory: str | None = None,
    server_pid: int | None = None,
    server_start_id: str | None = None,
) -> OpenCodeClient:
    """
    Build an :class:`OpenCodeClient` from persisted bridge state.

    Used by the harness-side executor, which never owns the server process
    — it only has the URL + auth secret from bridge state. When ``server_pid``
    is recorded, every outgoing request verifies that process tree still owns
    the listening socket before connecting.

    :param base_url: Server base URL.
    :param auth_secret: Server password, or ``None``.
    :param directory: Optional workspace routing header.
    :param server_pid: Optional PID of the spawned ``opencode serve`` process.
    :param server_start_id: Optional process identity (see ``_process_start_id``) that
        guards against PID reuse.
    :returns: A new client.
    """
    verify_listener = (
        _listener_verifier_for_url(
            base_url,
            server_pid=server_pid,
            server_start_id=server_start_id,
        )
        if server_pid is not None
        else None
    )
    return OpenCodeClient(
        base_url,
        headers=auth_headers_for_secret(auth_secret),
        directory=directory,
        verify_listener=verify_listener,
    )
