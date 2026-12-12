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
from collections import deque
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import IO

import httpx
from omnigent_client._http import is_loopback_url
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
)
from omnigent.harnesses.opencode_native.client import (
    OPENCODE_MAX_VERSION_EXCLUSIVE,
    OPENCODE_MIN_VERSION,
    OPENCODE_SKIP_VERSION_CHECK_ENV,
    OpenCodeClient,
    opencode_version_check_skipped,
)
from omnigent.inner.agent_env import forwarded_session_env_names
from omnigent.process_logging import harness_stderr_capture_enabled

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
# opencode is a Bun binary: its fetch honors HTTP(S)_PROXY for every request,
# including loopback targets, unless NO_PROXY exempts the host.
_LOOPBACK_NO_PROXY_HOSTS = ("127.0.0.1", "localhost")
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


def loopback_no_proxy_env(
    hostname: str, base_env: Mapping[str, str] | None = None
) -> dict[str, str]:
    """
    Build ``NO_PROXY`` / ``no_proxy`` values that exempt the loopback server.

    Unions the exceptions already present under either spelling in *base_env*,
    appends *hostname* and the loopback names, and returns that one list under
    both spellings, so an inherited proxy still carries remote traffic while
    ``opencode`` reaches loopback endpoints directly.

    :param hostname: Bind host of ``opencode serve``, e.g. ``"127.0.0.1"``.
    :param base_env: Environment whose exceptions are preserved; ``None``
        reads ``os.environ``.
    :returns: Both spellings set to the merged list, e.g.
        ``"corp.example,127.0.0.1,localhost"``.
    """
    source = os.environ if base_env is None else base_env
    entries: list[str] = []
    for key in ("NO_PROXY", "no_proxy"):
        for raw in source.get(key, "").split(","):
            entry = raw.strip()
            if entry and entry not in entries:
                entries.append(entry)
    for host in (hostname, *_LOOPBACK_NO_PROXY_HOSTS):
        if host not in entries:
            entries.append(host)
    merged = ",".join(entries)
    return {"NO_PROXY": merged, "no_proxy": merged}


def filtered_server_env(
    *,
    bridge_dir: Path,
    auth_secret: str,
    extra_env: Mapping[str, str] | None = None,
    hostname: str = "127.0.0.1",
) -> dict[str, str]:
    """
    Build the launch environment for ``opencode serve``.

    Per-session XDG dirs isolate OpenCode's state from the user's global
    config; ``GH_CONFIG_DIR`` keeps the GitHub CLI on the host's own login,
    which that isolation would otherwise hide from the agent's shell.
    ``OPENCODE_PASSWORD`` (plus the legacy ``OPENCODE_SERVER_PASSWORD``) secures
    the loopback server. Only provider/proxy env, operator-declared runner
    passthrough vars, and variables the launching CLI forwarded for this
    session are passed through, with loopback exempted from that proxy so the
    bundled plugin reaches the runner's relay directly.

    :param bridge_dir: Native OpenCode bridge directory.
    :param auth_secret: Server password for basic auth.
    :param extra_env: Additional provider env (e.g. from Omnigent setup).
    :param hostname: Loopback bind host added to ``NO_PROXY``.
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
    env.update(loopback_no_proxy_env(hostname, env))
    env["XDG_DATA_HOME"] = str(xdg_data_home_for_bridge_dir(bridge_dir))
    env["XDG_CONFIG_HOME"] = str(xdg_config_home_for_bridge_dir(bridge_dir))
    env[OPENCODE_DB_ENV_VAR] = str(opencode_db_path_for_bridge_dir(bridge_dir))
    env[OPENCODE_PASSWORD_ENV_VAR] = auth_secret
    env[OPENCODE_SERVER_PASSWORD_ENV_VAR] = auth_secret
    return env


def opencode_terminal_env(
    secret: str,
    *,
    xdg_data_home: Path | None = None,
    xdg_config_home: Path | None = None,
    hostname: str = "127.0.0.1",
) -> dict[str, str]:
    """
    Build the environment for the OpenCode TUI terminal process.

    The pane inherits the runner's proxy env, so the server host is exempted
    via ``NO_PROXY`` or the TUI would never reach loopback.

    :param secret: The per-session server password.
    :param xdg_data_home: Per-session ``XDG_DATA_HOME`` so TUI-local state stays
        out of the user's global OpenCode data dir; ``None`` leaves it unset.
    :param xdg_config_home: Per-session ``XDG_CONFIG_HOME``; ``None`` leaves it
        unset.
    :param hostname: Bind host of ``opencode serve`` added to ``NO_PROXY``.
    :returns: Env carrying the password as ``OPENCODE_PASSWORD`` and the legacy
        ``OPENCODE_SERVER_PASSWORD``, plus the loopback ``NO_PROXY`` exemption.
    """
    env = {
        OPENCODE_PASSWORD_ENV_VAR: secret,
        OPENCODE_SERVER_PASSWORD_ENV_VAR: secret,
        **loopback_no_proxy_env(hostname),
    }
    if xdg_data_home is not None:
        env["XDG_DATA_HOME"] = str(xdg_data_home)
    if xdg_config_home is not None:
        env["XDG_CONFIG_HOME"] = str(xdg_config_home)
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
        self.port: int | None = port
        self.process: subprocess.Popen[bytes] | None = None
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
            hostname=self.hostname,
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
        self.process = subprocess.Popen(
            argv,
            cwd=str(self.workspace),
            env=self.env,
            # ``--stdio`` serves until stdin closes; keep the pipe open.
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE if self._stderr_capture else subprocess.DEVNULL,
        )
        if self._stderr_capture and self.process.stderr is not None:
            self._start_stderr_capture(self.process.stderr, pid=self.process.pid)
        try:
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

    async def _wait_until_ready(self, *, attempts: int = 60, delay: float = 0.5) -> None:
        """
        Poll ``GET /api/info`` until the server reports ready.

        The server answers 503 while booting and 200 once its routes are live;
        the ready body's ``version`` is recorded on :attr:`version`.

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
            trust_env=not is_loopback_url(self.base_url),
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
                process.terminate()
                try:
                    await asyncio.to_thread(process.wait, 10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    await asyncio.to_thread(process.wait)
        self.process = None
        await self._stop_stderr_capture()


def client_for_state(
    *,
    base_url: str,
    auth_secret: str | None,
    directory: str | None = None,
) -> OpenCodeClient:
    """
    Build an :class:`OpenCodeClient` from persisted bridge state.

    Used by the harness-side executor, which never owns the server process
    — it only has the URL + auth secret from bridge state.

    :param base_url: Server base URL.
    :param auth_secret: Server password, or ``None``.
    :param directory: Optional workspace routing header.
    :returns: A new client.
    """
    return OpenCodeClient(
        base_url,
        headers=auth_headers_for_secret(auth_secret),
        directory=directory,
    )
