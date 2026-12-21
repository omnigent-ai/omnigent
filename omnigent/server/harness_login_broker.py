"""Privilege-separated login broker for per-user harness logins.

The broker runs the vendor login flows a shared server cannot run in its
own process: ``agy login --no-browser`` and ``claude auth login --sso``
(paste-code), Codex device-code via ``codex app-server``, and the GitHub
device flow for Copilot (operator GitHub App user tokens, ``ghu_…``).
It returns the harvested credential to the server, which encrypts and
stores it; the broker itself holds **no database credentials, no KMS
decrypt rights, and no server secrets**. In deployment it runs as its own
process (``python -m omnigent.server.harness_login_broker worker``,
spawned by :class:`SubprocessBrokerClient` with a scrubbed environment,
or as a separate container speaking the same JSON-lines protocol), so a
broker compromise exposes only in-flight attempts, never stored logins.
Own-host local logins are untouched; this is generic shared-server
machinery, not sandbox-specific.

Per attempt:

- Pinned, checksum-verified CLI binary (operator config; unpinned CLIs
  are not offered, a checksum mismatch fails closed). Auto-update off.
- Isolated tmpfs HOME (0700, wiped on every terminal path). On Linux the
  CLI runs under bubblewrap (reusing
  :class:`omnigent.inner.bwrap_sandbox.BwrapSandboxBackend`): mount/PID
  namespaces, read-only system view, no host HOME, ``--unshare-net``.
- Egress only to the vendor's auth hosts, via a CONNECT-only allowlist
  proxy (TLS stays end-to-end to the vendor; no MITM). Inside bwrap a
  relay bridges loopback to the proxy's Unix socket; without bwrap the
  proxy is loopback TCP and enforcement is soft (the pinned CLI could
  dial directly) — ``isolation="none"`` is a dev/non-Linux mode.
- 5-minute TTL, one active attempt per user, rate-limited starts, the
  authorization code is accepted exactly once, and the harvested
  identity is attested (see
  :mod:`omnigent.server.harness_login_verifiers`) and checked against
  the expected Omnigent user before anything is returned. Mismatch =
  reject and wipe. CLI output is never logged verbatim; anything logged
  passes through :func:`redact_sensitive`.

Refresh seam for the server-side refresher (lease/fencing lives there,
not here): :meth:`LoginBroker.refresh` /
:meth:`SubprocessBrokerClient.refresh` take the stored credential payload
and return the possibly-rotated payload plus attested tenant, by
materializing the credential into a fresh isolated HOME and running the
official CLI command that triggers refresh — the broker never implements
vendor OAuth itself and never extracts client secrets embedded in vendor
binaries. Failure raises :class:`BrokerError` (needs-relogin); it never
returns a partial credential.

Configuration (environment):

- ``OMNIGENT_HARNESS_LOGIN_BROKER=1`` enables broker flows.
- ``OMNIGENT_HARNESS_LOGIN_BROKER_CLIS`` JSON pinning CLIs, e.g.
  ``{"claude": {"path": "/opt/clis/claude", "sha256": "…", "version": "…"},
  "antigravity": {"path": "/opt/clis/agy", "sha512": "…"}}``.
- ``OMNIGENT_HARNESS_LOGIN_BROKER_ISOLATION=bwrap|none`` (default:
  ``bwrap`` on Linux, ``none`` elsewhere).
- Copilot device flow uses ``OMNIGENT_COPILOT_GITHUB_CLIENT_ID``, falling
  back to the operator GitHub App's ``OMNIGENT_GITHUB_APP_CLIENT_ID``.
  No client secret is needed for the device flow.
- ``OMNIGENT_HARNESS_LOGIN_BROKER_UPSTREAM_PROXY`` optionally chains the
  egress allowlist proxy through a corporate HTTP proxy
  (``http://user:pass@proxy:3128``) for deployments without direct
  egress. The allowlist still applies; only the dial path changes.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import ipaddress
import json
import logging
import os
import re
import secrets
import shutil
import sys
import tempfile
import time
from collections import deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import httpx

from omnigent.server.harness_login_verifiers import (
    HarnessTenantVerifier,
    parse_claude_auth_status,
    parse_codex_claims,
)

_logger = logging.getLogger(__name__)

ATTEMPT_TTL_S = 300.0
_START_URL_TIMEOUT_S = 30.0
_COMPLETION_TIMEOUT_S = 120.0
_REFRESH_TIMEOUT_S = 60.0
_RATE_LIMIT_STARTS = 5
_RATE_LIMIT_WINDOW_S = 600.0

#: Flow kind per CLI: paste an authorization code back, or enter a device
#: code at the vendor (nothing pasted into Omnigent).
FLOW_KINDS: dict[str, str] = {
    "antigravity": "paste_code",
    "claude": "paste_code",
    "codex": "device",
    "copilot": "device",
}

#: The only hosts a login CLI may reach (port 443, CONNECT only).
EGRESS_HOSTS: dict[str, tuple[str, ...]] = {
    "antigravity": (
        "accounts.google.com",
        "oauth2.googleapis.com",
        "www.googleapis.com",
        "cloudcode-pa.googleapis.com",
        "daily-cloudcode-pa.googleapis.com",
    ),
    "claude": ("claude.ai", "platform.claude.com", "api.anthropic.com"),
    "codex": ("auth.openai.com", "chatgpt.com", "api.openai.com"),
    "copilot": ("github.com", "api.github.com"),
}

_CLI_ARGV: dict[str, tuple[str, ...]] = {
    "antigravity": ("login", "--no-browser"),
    "claude": ("auth", "login", "--sso"),
    "codex": ("app-server",),
}

#: Credential file each CLI writes under the isolated HOME, relative to it.
_CREDENTIAL_FILES: dict[str, str] = {
    "antigravity": ".gemini/antigravity-cli/antigravity-oauth-token",
    "claude": ".claude/.credentials.json",
    "codex": ".codex/auth.json",
}

_URL_RE = re.compile(r"https://[^\s\"'<>]+")
_REDACTIONS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"https?://([^/\s\"'<>]+)[^\s\"'<>]*"), r"https://\1/[redacted]"),
    (re.compile(r"\b(?:github_pat|ghu|gho|ghr|sk-ant|ya29)[-_A-Za-z0-9.]*"), "[redacted]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b"), "[redacted]"),
    (re.compile(r"\b(?:code|token|access_token|refresh_token)=[^\s&\"']+"), r"[redacted]"),
    (re.compile(r"\b[A-Za-z0-9_-]{32,}\b"), "[redacted]"),
)


def redact_sensitive(text: str) -> str:
    """Strip URLs' paths/queries and token-shaped strings from *text*.

    CLI stdout/stderr is never logged verbatim; this is the only form in
    which broker diagnostics may mention it.
    """
    redacted = text
    for pattern, replacement in _REDACTIONS:
        redacted = pattern.sub(replacement, redacted)
    return redacted[:500]


class BrokerError(RuntimeError):
    """A broker operation failed; messages never carry secret material."""


@dataclass(frozen=True)
class CliPin:
    """One pinned vendor CLI binary.

    :param path: Absolute path to the binary in the broker environment.
    :param sha256: Expected hex digest (or ``sha512``); one is required.
    :param version: Operator-recorded version label, for display/audit.
    """

    path: str
    sha256: str | None = None
    sha512: str | None = None
    version: str | None = None

    def verify(self) -> None:
        """Fail closed unless the binary exists and matches its pin."""
        path = Path(self.path)
        if not path.is_file():
            raise BrokerError(f"pinned CLI not found: {self.path}")
        algorithm = "sha512" if self.sha512 else "sha256"
        expected = (self.sha512 or self.sha256 or "").lower()
        if not expected:
            raise BrokerError(f"pinned CLI {self.path} has no checksum")
        digest = hashlib.new(algorithm)
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        if not secrets.compare_digest(digest.hexdigest(), expected):
            raise BrokerError(f"pinned CLI checksum mismatch: {self.path}")


@dataclass(frozen=True)
class BrokerConfig:
    """Broker configuration; built from env by :meth:`from_env`."""

    pins: Mapping[str, CliPin] = field(default_factory=dict)
    isolation: str = "bwrap"  # "bwrap" | "none"
    copilot_client_id: str | None = None
    upstream_proxy: str | None = None  # corporate proxy URL for egress chaining
    attempt_ttl_s: float = ATTEMPT_TTL_S
    rate_limit_starts: int = _RATE_LIMIT_STARTS
    rate_limit_window_s: float = _RATE_LIMIT_WINDOW_S
    home_base: str | None = None  # parent dir for attempt HOMEs (tmpfs)

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> BrokerConfig | None:
        """Return config when the broker is enabled in env, else ``None``."""
        env = os.environ if environ is None else environ
        if env.get("OMNIGENT_HARNESS_LOGIN_BROKER", "").strip() not in {"1", "true", "yes"}:
            return None
        pins: dict[str, CliPin] = {}
        raw_pins = env.get("OMNIGENT_HARNESS_LOGIN_BROKER_CLIS", "").strip()
        if raw_pins:
            try:
                parsed = json.loads(raw_pins)
            except ValueError as exc:
                raise BrokerError("OMNIGENT_HARNESS_LOGIN_BROKER_CLIS is not valid JSON") from exc
            if not isinstance(parsed, dict):
                raise BrokerError("OMNIGENT_HARNESS_LOGIN_BROKER_CLIS must be a JSON object")
            for cli, entry in parsed.items():
                if cli not in FLOW_KINDS or cli == "copilot" or not isinstance(entry, dict):
                    continue
                path = entry.get("path")
                if not isinstance(path, str) or not path:
                    continue
                pins[cli] = CliPin(
                    path=path,
                    sha256=entry.get("sha256") if isinstance(entry.get("sha256"), str) else None,
                    sha512=entry.get("sha512") if isinstance(entry.get("sha512"), str) else None,
                    version=entry.get("version")
                    if isinstance(entry.get("version"), str)
                    else None,
                )
        isolation = env.get("OMNIGENT_HARNESS_LOGIN_BROKER_ISOLATION", "").strip().lower()
        if isolation not in {"bwrap", "none"}:
            isolation = "bwrap" if sys.platform.startswith("linux") else "none"
        client_id = (
            env.get("OMNIGENT_COPILOT_GITHUB_CLIENT_ID", "").strip()
            or env.get("OMNIGENT_GITHUB_APP_CLIENT_ID", "").strip()
            or None
        )
        upstream_proxy = (
            env.get("OMNIGENT_HARNESS_LOGIN_BROKER_UPSTREAM_PROXY", "").strip() or None
        )
        return cls(
            pins=pins,
            isolation=isolation,
            copilot_client_id=client_id,
            upstream_proxy=upstream_proxy,
        )

    def available_flows(self) -> dict[str, str]:
        """``{cli: flow_kind}`` the broker can actually run right now.

        A pin whose binary is missing or not executable is not offered:
        ``broker_available`` in the Settings UI must mean the sign-in
        button will work, not merely that a pin was configured.
        (Checksum verification still happens per attempt, fail-closed.)
        """
        flows = {
            cli: FLOW_KINDS[cli]
            for cli, pin in self.pins.items()
            if cli in FLOW_KINDS and os.access(pin.path, os.X_OK) and Path(pin.path).is_file()
        }
        if self.copilot_client_id:
            flows["copilot"] = FLOW_KINDS["copilot"]
        return flows


def scrubbed_worker_env(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Environment for the broker worker: no DB/KMS/server secrets.

    Only PATH/locale/TLS basics and the broker's own config variables
    pass through. Everything else — credential-store keys, database URIs,
    provider API keys — stays in the server process.
    """
    env = os.environ if environ is None else environ
    allowed_exact = {"PATH", "LANG", "LC_ALL", "SSL_CERT_FILE", "SSL_CERT_DIR", "TZ"}
    allowed_prefixes = ("OMNIGENT_HARNESS_LOGIN_BROKER", "OMNIGENT_COPILOT_GITHUB_CLIENT_ID")
    scrubbed = {
        key: value
        for key, value in env.items()
        if key in allowed_exact or key.startswith(allowed_prefixes)
    }
    # The worker resolves the Copilot client id itself; pass the GitHub
    # App client id (an identifier, not a secret) when it is the source.
    if "OMNIGENT_COPILOT_GITHUB_CLIENT_ID" not in scrubbed and env.get(
        "OMNIGENT_GITHUB_APP_CLIENT_ID"
    ):
        scrubbed["OMNIGENT_COPILOT_GITHUB_CLIENT_ID"] = env["OMNIGENT_GITHUB_APP_CLIENT_ID"]
    scrubbed.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    return scrubbed


# ---------------------------------------------------------------------------
# Egress: CONNECT-only allowlist proxy (no MITM; TLS is end-to-end)
# ---------------------------------------------------------------------------

AddressPolicy = Callable[[str], bool]


def _is_public_address(address: str) -> bool:
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return False
    return not (
        parsed.is_private
        or parsed.is_loopback
        or parsed.is_link_local
        or parsed.is_multicast
        or parsed.is_reserved
        or parsed.is_unspecified
    )


class _EgressDenied(Exception):
    """Allowlisted host resolved to a non-public address."""


class ConnectAllowlistProxy:
    """HTTP CONNECT proxy restricted to exact vendor hosts on port 443.

    Plain-HTTP proxying is refused. Destination IPs must all be public
    (private ranges and cloud metadata endpoints are blocked even if a
    vendor hostname were rebound to them). ``address_policy`` is
    injectable only so tests can point a fake vendor host at loopback;
    production uses the public-address policy.
    """

    def __init__(
        self,
        allowed_hosts: Sequence[str],
        *,
        address_policy: AddressPolicy | None = None,
        upstream_proxy: str | None = None,
    ) -> None:
        self._allowed = frozenset(host.lower() for host in allowed_hosts)
        self._address_policy = address_policy or _is_public_address
        self._upstream_proxy = upstream_proxy
        self._server: asyncio.AbstractServer | None = None
        self._writers: set[asyncio.StreamWriter] = set()

    async def start_unix(self, socket_path: Path) -> None:
        """Listen on a Unix socket (bind-mounted into the bwrap namespace)."""
        with contextlib.suppress(FileNotFoundError):
            socket_path.unlink()
        self._server = await asyncio.start_unix_server(self._handle, path=str(socket_path))
        socket_path.chmod(0o600)

    async def start_tcp(self) -> int:
        """Listen on loopback TCP; returns the chosen port (soft mode)."""
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        return int(self._server.sockets[0].getsockname()[1])

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            # Close live CONNECT tunnels first: wait_closed() otherwise
            # blocks until they end on their own (a CLI awaiting device
            # login holds its tunnel open, deadlocking cancel).
            for writer in list(self._writers):
                writer.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._server.wait_closed(), timeout=5)
            self._server = None
        for writer in list(self._writers):
            writer.close()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writers.add(writer)
        try:
            await self._handle_inner(reader, writer)
        except Exception:  # noqa: BLE001 — a proxy fault must not kill the broker
            _logger.warning("login broker egress proxy connection failed")
        finally:
            self._writers.discard(writer)
            with contextlib.suppress(Exception):
                writer.close()

    async def _handle_inner(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=15)
        except (TimeoutError, asyncio.LimitOverrunError, asyncio.IncompleteReadError):
            return
        if len(header) > 16384:
            return
        request_line = header.split(b"\r\n", 1)[0].decode("latin-1", "replace")
        parts = request_line.split(" ")
        if len(parts) != 3 or parts[0] != "CONNECT":
            writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
            return
        host, _, port_text = parts[1].rpartition(":")
        host = host.strip("[]").lower()
        if host not in self._allowed or port_text != "443":
            _logger.warning("login broker egress denied host=%s", redact_sensitive(host))
            writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
            return
        try:
            upstream_reader, upstream_writer = await self._dial(host)
        except _EgressDenied:
            writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
            return
        except (OSError, TimeoutError):
            writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
            return
        self._writers.add(upstream_writer)
        writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        await writer.drain()
        try:
            await asyncio.gather(
                self._pump(reader, upstream_writer),
                self._pump(upstream_reader, writer),
            )
        finally:
            self._writers.discard(upstream_writer)
            upstream_writer.close()

    async def _dial(self, host: str) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """Dial ``host:443`` directly (public IPs only) or via upstream proxy."""
        if self._upstream_proxy:
            return await self._dial_via_upstream(host)
        loop = asyncio.get_running_loop()
        answers = await loop.getaddrinfo(host, 443, type=1)  # SOCK_STREAM
        addresses = [str(answer[4][0]) for answer in answers]
        if not addresses or not all(self._address_policy(address) for address in addresses):
            _logger.warning("login broker egress denied non-public address host=%s", host)
            raise _EgressDenied(host)
        return await asyncio.wait_for(asyncio.open_connection(addresses[0], 443), timeout=15)

    async def _dial_via_upstream(
        self, host: str
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """Chain CONNECT through the operator's corporate proxy.

        The allowlist check already ran; the upstream resolves the vendor
        hostname, so no local DNS/public-address check applies here.
        """
        from urllib.parse import unquote, urlsplit

        parts = urlsplit(self._upstream_proxy or "")
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            raise BrokerError("invalid OMNIGENT_HARNESS_LOGIN_BROKER_UPSTREAM_PROXY")
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(parts.hostname, parts.port or 3128), timeout=15
        )
        try:
            lines = [f"CONNECT {host}:443 HTTP/1.1", f"Host: {host}:443"]
            if parts.username:
                credentials = f"{unquote(parts.username)}:{unquote(parts.password or '')}"
                token = base64.b64encode(credentials.encode()).decode()
                lines.append(f"Proxy-Authorization: Basic {token}")
            writer.write(("\r\n".join(lines) + "\r\n\r\n").encode())
            await writer.drain()
            header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=15)
            status = header.split(b" ", 2)[1:2]
            if status != [b"200"]:
                raise OSError("upstream proxy refused CONNECT")
        except BaseException:
            writer.close()
            raise
        return reader, writer

    @staticmethod
    async def _pump(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while chunk := await reader.read(65536):
                writer.write(chunk)
                await writer.drain()
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            with contextlib.suppress(Exception):
                writer.write_eof()


#: Standalone relay run inside the bwrap network namespace: listens on
#: loopback and bridges to the proxy Unix socket, then execs the CLI.
#: Self-contained (stdlib only) because the omnigent package is not
#: mounted into the namespace.
_RELAY_SCRIPT = """\
import os
import socket
import sys
import threading

port = int(sys.argv[1])
socket_path = sys.argv[2]
assert sys.argv[3] == "--"
command = sys.argv[4:]

listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
listener.bind(("127.0.0.1", port))
listener.listen(16)


def pump(source, sink):
    try:
        while True:
            data = source.recv(65536)
            if not data:
                break
            sink.sendall(data)
    except OSError:
        pass
    finally:
        try:
            sink.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def handle(client):
    upstream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        upstream.connect(socket_path)
    except OSError:
        client.close()
        return
    threading.Thread(target=pump, args=(client, upstream), daemon=True).start()
    threading.Thread(target=pump, args=(upstream, client), daemon=True).start()


def accept_loop():
    while True:
        try:
            client, _ = listener.accept()
        except OSError:
            return
        threading.Thread(target=handle, args=(client,), daemon=True).start()


threading.Thread(target=accept_loop, daemon=True).start()
os.execvpe(command[0], command, os.environ)
"""


# ---------------------------------------------------------------------------
# Process runner seam (real subprocesses; labelled fakes in tests)
# ---------------------------------------------------------------------------


class RunningProcess(Protocol):
    """One spawned login CLI process."""

    async def readline(self) -> str | None:
        """Next stdout/stderr line (merged), or ``None`` at EOF."""
        ...

    async def write_line(self, line: str) -> None:
        """Write one line to the process stdin."""
        ...

    async def wait(self, timeout_s: float) -> int:
        """Wait for exit; raise ``TimeoutError`` past *timeout_s*."""
        ...

    async def terminate(self) -> None:
        """Terminate (then kill) the process; idempotent."""
        ...


class ProcessRunner(Protocol):
    """Spawns login CLIs inside the attempt isolation boundary."""

    async def spawn(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str],
        home: Path,
        egress_hosts: Sequence[str],
    ) -> RunningProcess:
        """Spawn *argv* with HOME=*home* and egress limited to hosts."""
        ...

    async def run_once(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str],
        home: Path,
        egress_hosts: Sequence[str],
        timeout_s: float,
    ) -> tuple[int, str]:
        """Run to completion; return ``(returncode, stdout)``."""
        ...


class _SubprocessProcess:
    def __init__(
        self, process: asyncio.subprocess.Process, proxy: ConnectAllowlistProxy | None
    ) -> None:
        self._process = process
        self._proxy = proxy

    async def readline(self) -> str | None:
        assert self._process.stdout is not None
        line = await self._process.stdout.readline()
        return line.decode("utf-8", "replace") if line else None

    async def write_line(self, line: str) -> None:
        assert self._process.stdin is not None
        self._process.stdin.write((line + "\n").encode())
        await self._process.stdin.drain()

    async def wait(self, timeout_s: float) -> int:
        return await asyncio.wait_for(self._process.wait(), timeout=timeout_s)

    async def terminate(self) -> None:
        if self._process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                self._process.terminate()
            try:
                await asyncio.wait_for(self._process.wait(), timeout=3)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    self._process.kill()
                await self._process.wait()
        if self._proxy is not None:
            await self._proxy.stop()
            self._proxy = None


class SubprocessRunner:
    """Real runner: bubblewrap isolation + egress proxy, or soft mode."""

    def __init__(self, *, isolation: str = "bwrap", upstream_proxy: str | None = None) -> None:
        self._isolation = isolation
        self._upstream_proxy = upstream_proxy

    async def spawn(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str],
        home: Path,
        egress_hosts: Sequence[str],
    ) -> RunningProcess:
        proxy = ConnectAllowlistProxy(egress_hosts, upstream_proxy=self._upstream_proxy)
        child_env = dict(env)
        try:
            if self._isolation == "bwrap":
                command = await self._bwrap_command(argv, home=home, proxy=proxy, env=child_env)
            else:
                port = await proxy.start_tcp()
                self._proxy_env(child_env, port)
                command = list(argv)
            process = await asyncio.create_subprocess_exec(
                *command,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=child_env,
                cwd=str(home),
            )
        except BaseException:
            await proxy.stop()
            raise
        return _SubprocessProcess(process, proxy)

    async def run_once(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str],
        home: Path,
        egress_hosts: Sequence[str],
        timeout_s: float,
    ) -> tuple[int, str]:
        process = await self.spawn(argv, env=env, home=home, egress_hosts=egress_hosts)
        lines: list[str] = []

        async def collect() -> None:
            while (line := await process.readline()) is not None:
                lines.append(line)

        collector = asyncio.create_task(collect())
        try:
            return_code = await process.wait(timeout_s)
            await asyncio.wait_for(collector, timeout=2)
        except TimeoutError:
            collector.cancel()
            await process.terminate()
            raise
        await process.terminate()  # stops the egress proxy
        return return_code, "".join(lines)

    @staticmethod
    def _proxy_env(env: dict[str, str], port: int) -> None:
        proxy_url = f"http://127.0.0.1:{port}"
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            env[key] = proxy_url
        env["NO_PROXY"] = ""
        env["no_proxy"] = ""

    async def _bwrap_command(
        self,
        argv: Sequence[str],
        *,
        home: Path,
        proxy: ConnectAllowlistProxy,
        env: dict[str, str],
    ) -> list[str]:
        if shutil.which("bwrap") is None:
            raise BrokerError("bubblewrap (bwrap) is required for login broker isolation")
        from omnigent.inner.bwrap_sandbox import BwrapSandboxBackend
        from omnigent.inner.sandbox import SandboxPolicy

        socket_path = home / ".egress.sock"
        await proxy.start_unix(socket_path)
        relay_path = home / ".omnigent-egress-relay.py"
        relay_path.write_text(_RELAY_SCRIPT, encoding="utf-8")
        relay_path.chmod(0o600)
        # Ephemeral relay port inside the fresh network namespace.
        relay_port = 20000 + secrets.randbelow(20000)
        self._proxy_env(env, relay_port)
        wrapper = [sys.executable, str(relay_path), str(relay_port), str(socket_path), "--"]
        policy = SandboxPolicy(
            backend_type="linux_bwrap",
            active=True,
            read_roots=None,
            write_roots=[home],
            write_files=[],
            allow_network=False,  # --unshare-net; only the relay/proxy path out
            cwd_allow_hidden=["*"],  # the attempt HOME is empty and broker-owned
        )
        return BwrapSandboxBackend().wrap_launcher_argv(
            [*wrapper, *argv], policy, home, chdir=home, target=argv[0]
        )


# ---------------------------------------------------------------------------
# Attempt engine
# ---------------------------------------------------------------------------


@dataclass
class _Attempt:
    attempt_id: str
    user_id: str
    cli: str
    flow: str
    home: Path
    expected_email: str | None
    created_monotonic: float
    expires_at: float  # wall clock, for display
    state: str = "starting"  # awaiting_code|awaiting_device|completing|completed|failed
    verification_url: str | None = None
    user_code: str | None = None
    code_submitted: bool = False
    process: RunningProcess | None = None
    task: asyncio.Task[None] | None = None
    result: dict[str, Any] | None = None  # credential+tenant+email, once
    error: str | None = None


def _attempt_home_base(config: BrokerConfig) -> Path | None:
    if config.home_base:
        return Path(config.home_base)
    shm = Path("/dev/shm")
    return shm if shm.is_dir() and os.access(shm, os.W_OK) else None


def _wipe_home(home: Path) -> None:
    """Best-effort zero credential files, then remove the attempt HOME."""
    for relative in _CREDENTIAL_FILES.values():
        candidate = home / relative
        with contextlib.suppress(OSError):
            if candidate.is_file():
                candidate.write_bytes(b"\x00" * candidate.stat().st_size)
    shutil.rmtree(home, ignore_errors=True)


def _cli_env(cli: str, home: Path, pin: CliPin | None) -> dict[str, str]:
    """From-scratch CLI environment: no inherited server secrets."""
    path_entries = ["/usr/local/bin", "/usr/bin", "/bin"]
    if pin is not None:
        path_entries.insert(0, str(Path(pin.path).parent))
    env = {
        "HOME": str(home),
        "PATH": os.pathsep.join(path_entries),
        "TERM": "dumb",
        "NO_COLOR": "1",
        "LANG": "C.UTF-8",
        "TMPDIR": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "XDG_DATA_HOME": str(home / ".local" / "share"),
    }
    # Some CLIs refuse to start when their config dir does not exist yet
    # (codex: "CODEX_HOME points to ..., but that path does not exist").
    for relative in (".config", ".cache", ".local/share", ".claude", ".codex"):
        (home / relative).mkdir(parents=True, exist_ok=True)
    if cli == "claude":
        env["CLAUDE_CONFIG_DIR"] = str(home / ".claude")
        env["DISABLE_AUTOUPDATER"] = "1"
    elif cli == "antigravity":
        env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "1"
        # Harvest must be the known file, never an OS keyring.
        env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = "1"
    elif cli == "codex":
        env["CODEX_HOME"] = str(home / ".codex")
    return env


class LoginBroker:
    """Attempt engine. Runs in the worker process; tests drive it directly
    with a labelled fake runner / fake vendor transport.

    :param config: Pins, isolation, Copilot client id, limits.
    :param runner: Process runner seam (default: real subprocesses).
    :param verifier: Tenant verifier (default: vendor-API verifier).
    :param transport: Injectable httpx transport for Copilot device flow
        and verifier calls in tests.
    :param clock: Monotonic clock, injectable for TTL/rate-limit tests.
    """

    def __init__(
        self,
        config: BrokerConfig,
        *,
        runner: ProcessRunner | None = None,
        verifier: HarnessTenantVerifier | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._config = config
        self._runner = runner or SubprocessRunner(
            isolation=config.isolation, upstream_proxy=config.upstream_proxy
        )
        self._transport = transport
        self._verifier = verifier or HarnessTenantVerifier(transport=transport)
        self._clock = clock
        self._attempts: dict[str, _Attempt] = {}
        self._starts: dict[str, deque[float]] = {}
        self._refreshing: set[tuple[str, str]] = set()

    # -- public API (mirrored by the worker protocol) ----------------------

    def available_flows(self) -> dict[str, str]:
        return self._config.available_flows()

    async def start(
        self, *, user_id: str, cli: str, expected_email: str | None = None
    ) -> dict[str, Any]:
        """Start one login attempt; returns URL/code for the Settings UI."""
        await self._sweep_expired()
        if cli not in self.available_flows():
            raise BrokerError(f"login broker flow is not available for {cli}")
        if any(
            attempt.user_id == user_id and attempt.state not in {"completed", "failed"}
            for attempt in self._attempts.values()
        ):
            raise BrokerError("a login attempt is already active for this user")
        now = self._clock()
        starts = self._starts.setdefault(user_id, deque())
        while starts and starts[0] <= now - self._config.rate_limit_window_s:
            starts.popleft()
        if len(starts) >= self._config.rate_limit_starts:
            raise BrokerError("too many login attempts; wait before trying again")
        starts.append(now)

        home = Path(
            tempfile.mkdtemp(prefix="omnigent-login-", dir=_attempt_home_base(self._config))
        )
        home.chmod(0o700)
        attempt = _Attempt(
            attempt_id=secrets.token_urlsafe(24),
            user_id=user_id,
            cli=cli,
            flow=FLOW_KINDS[cli],
            home=home,
            expected_email=expected_email.lower() if expected_email else None,
            created_monotonic=now,
            expires_at=time.time() + self._config.attempt_ttl_s,
        )
        self._attempts[attempt.attempt_id] = attempt
        try:
            if cli == "copilot":
                await self._start_copilot(attempt)
            elif cli == "codex":
                await self._start_codex(attempt)
            else:
                await self._start_paste_code(attempt)
        except BaseException:
            await self._finish(attempt, error="could not start the login flow")
            await self._discard(attempt)
            raise
        _logger.info(
            "harness login attempt started provider=%s user=%s flow=%s",
            cli,
            user_id,
            attempt.flow,
        )
        return self._public(attempt)

    async def submit_code(self, *, user_id: str, attempt_id: str, code: str) -> dict[str, Any]:
        """Accept the authorization code exactly once (paste-code flows)."""
        await self._sweep_expired()
        attempt = self._owned(user_id, attempt_id)
        if attempt.flow != "paste_code" or attempt.state != "awaiting_code":
            raise BrokerError("this login attempt is not waiting for a code")
        if attempt.code_submitted:
            raise BrokerError("an authorization code was already submitted")
        if not code.strip() or len(code) > 4096:
            raise BrokerError("authorization code is missing or too long")
        attempt.code_submitted = True
        attempt.state = "completing"
        assert attempt.process is not None
        try:
            await attempt.process.write_line(code.strip())
        except Exception as exc:
            await self._finish(attempt, error="the login CLI exited before accepting the code")
            raise BrokerError("the login CLI exited before accepting the code") from exc
        attempt.task = asyncio.create_task(self._complete_cli_attempt(attempt))
        return self._public(attempt)

    async def poll(self, *, user_id: str, attempt_id: str) -> dict[str, Any]:
        """Attempt state. A completed result is returned exactly once."""
        await self._sweep_expired()
        attempt = self._owned(user_id, attempt_id)
        public = self._public(attempt)
        if attempt.state == "completed":
            public["result"] = attempt.result
            await self._discard(attempt)
        elif attempt.state == "failed":
            await self._discard(attempt)
        return public

    async def cancel(self, *, user_id: str, attempt_id: str) -> dict[str, Any]:
        attempt = self._owned(user_id, attempt_id)
        await self._finish(attempt, error="login attempt cancelled")
        await self._discard(attempt)
        return {"attempt_id": attempt_id, "state": "cancelled"}

    async def refresh(
        self, *, user_id: str, cli: str, credential: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Refresh-by-CLI seam for the server-side refresher.

        Materializes *credential* (the stored-secret shape
        ``{access_token, refresh_token}``, or the connect-payload shape)
        into a fresh
        isolated HOME, runs the official CLI command that triggers
        refresh, harvests the possibly-rotated credential, attests the
        tenant, and wipes. The caller owns lease/fencing and storage;
        this method is safe to call only under that lease for rotating
        refresh tokens. Raises :class:`BrokerError` on any failure
        (needs-relogin) and never returns a partial credential.
        """
        if cli not in self.available_flows():
            raise BrokerError(f"login broker flow is not available for {cli}")
        key = (user_id, cli)
        if key in self._refreshing:
            raise BrokerError("a refresh is already in progress for this connection")
        self._refreshing.add(key)
        home = Path(
            tempfile.mkdtemp(prefix="omnigent-refresh-", dir=_attempt_home_base(self._config))
        )
        home.chmod(0o700)
        try:
            if cli == "copilot":
                return await self._refresh_copilot(credential)
            pin = self._verified_pin(cli)
            self._materialize(cli, home, credential)
            env = _cli_env(cli, home, pin)
            if cli == "codex":
                await self._codex_refresh_rpc(pin, env, home)
            else:
                trigger = ("models",) if cli == "antigravity" else ("auth", "status", "--json")
                return_code, _output = await self._runner.run_once(
                    [pin.path, *trigger],
                    env=env,
                    home=home,
                    egress_hosts=EGRESS_HOSTS[cli],
                    timeout_s=_REFRESH_TIMEOUT_S,
                )
                if return_code != 0:
                    raise BrokerError(f"{cli} refresh failed; reconnect required")
            return await self._harvest(cli, home, pin, env)
        finally:
            self._refreshing.discard(key)
            _wipe_home(home)

    # -- flow starters ------------------------------------------------------

    def _verified_pin(self, cli: str) -> CliPin:
        pin = self._config.pins.get(cli)
        if pin is None:
            raise BrokerError(f"no pinned CLI configured for {cli}")
        pin.verify()
        return pin

    async def _start_paste_code(self, attempt: _Attempt) -> None:
        pin = self._verified_pin(attempt.cli)
        argv = [pin.path, *_CLI_ARGV[attempt.cli]]
        if attempt.cli == "claude" and attempt.expected_email:
            argv += ["--email", attempt.expected_email]
        attempt.process = await self._runner.spawn(
            argv,
            env=_cli_env(attempt.cli, attempt.home, pin),
            home=attempt.home,
            egress_hosts=EGRESS_HOSTS[attempt.cli],
        )
        url = await self._read_login_url(attempt)
        if url is None:
            raise BrokerError("the login CLI did not produce a sign-in URL")
        attempt.verification_url = url
        attempt.state = "awaiting_code"

    async def _read_login_url(self, attempt: _Attempt) -> str | None:
        assert attempt.process is not None
        deadline = self._clock() + _START_URL_TIMEOUT_S
        while self._clock() < deadline:
            remaining = deadline - self._clock()
            try:
                line = await asyncio.wait_for(attempt.process.readline(), timeout=remaining)
            except TimeoutError:
                return None
            if line is None:
                return None
            match = _URL_RE.search(line)
            if match:
                return match.group(0).rstrip(").,")
        return None

    async def _start_codex(self, attempt: _Attempt) -> None:
        pin = self._verified_pin("codex")
        attempt.process = await self._runner.spawn(
            [pin.path, *_CLI_ARGV["codex"]],
            env=_cli_env("codex", attempt.home, pin),
            home=attempt.home,
            egress_hosts=EGRESS_HOSTS["codex"],
        )
        rpc = _CodexRpc(attempt.process)
        attempt.task = None
        await rpc.request(
            "initialize",
            {
                "clientInfo": {"name": "omnigent", "version": "0.1"},
                "capabilities": {"experimentalApi": True},
            },
        )
        await rpc.notify("initialized")
        result = await rpc.request("account/login/start", {"type": "chatgptDeviceCode"})
        login_id = result.get("loginId")
        verification_url = result.get("verificationUrl")
        user_code = result.get("userCode")
        if not all(
            isinstance(value, str) and value for value in (login_id, verification_url, user_code)
        ):
            raise BrokerError("codex returned incomplete device login details")
        attempt.verification_url = str(verification_url)
        attempt.user_code = str(user_code)
        attempt.state = "awaiting_device"
        attempt.task = asyncio.create_task(
            self._complete_codex_attempt(attempt, rpc, str(login_id))
        )

    async def _start_copilot(self, attempt: _Attempt) -> None:
        client_id = self._config.copilot_client_id
        if not client_id:
            raise BrokerError("no GitHub App client id configured for Copilot login")
        async with httpx.AsyncClient(timeout=15, transport=self._transport) as client:
            response = await client.post(
                "https://github.com/login/device/code",
                data={"client_id": client_id},
                headers={"Accept": "application/json"},
            )
        if response.status_code != 200:
            raise BrokerError("GitHub device flow could not be started")
        payload = response.json()
        device_code = payload.get("device_code")
        user_code = payload.get("user_code")
        verification_url = payload.get("verification_uri") or "https://github.com/login/device"
        if not isinstance(device_code, str) or not isinstance(user_code, str):
            raise BrokerError("GitHub returned incomplete device login details")
        interval = payload.get("interval")
        attempt.verification_url = str(verification_url)
        attempt.user_code = user_code
        attempt.state = "awaiting_device"
        attempt.task = asyncio.create_task(
            self._complete_copilot_attempt(
                attempt,
                client_id=client_id,
                device_code=device_code,
                interval_s=float(interval) if isinstance(interval, (int, float)) else 5.0,
            )
        )

    # -- completion ---------------------------------------------------------

    async def _complete_cli_attempt(self, attempt: _Attempt) -> None:
        try:
            assert attempt.process is not None
            return_code = await attempt.process.wait(_COMPLETION_TIMEOUT_S)
            if return_code != 0:
                raise BrokerError("the login CLI did not complete sign-in")
            pin = self._verified_pin(attempt.cli)
            harvested = await self._harvest(
                attempt.cli, attempt.home, pin, _cli_env(attempt.cli, attempt.home, pin)
            )
            self._check_identity(attempt, harvested)
            attempt.result = harvested
            attempt.state = "completed"
        except Exception as exc:  # noqa: BLE001 — terminal state, redacted message
            attempt.error = str(exc) if isinstance(exc, BrokerError) else "login failed; try again"
            attempt.state = "failed"
            _logger.warning(
                "harness login attempt failed provider=%s user=%s error=%s",
                attempt.cli,
                attempt.user_id,
                redact_sensitive(attempt.error),
            )
        finally:
            if attempt.process is not None:
                await attempt.process.terminate()
            _wipe_home(attempt.home)

    async def _complete_codex_attempt(
        self, attempt: _Attempt, rpc: _CodexRpc, login_id: str
    ) -> None:
        try:
            success = await rpc.wait_login_completed(login_id, _COMPLETION_TIMEOUT_S)
            if not success:
                raise BrokerError("codex device login did not complete")
            pin = self._verified_pin("codex")
            harvested = await self._harvest(
                "codex", attempt.home, pin, _cli_env("codex", attempt.home, pin)
            )
            self._check_identity(attempt, harvested)
            attempt.result = harvested
            attempt.state = "completed"
        except Exception as exc:  # noqa: BLE001
            attempt.error = str(exc) if isinstance(exc, BrokerError) else "login failed; try again"
            attempt.state = "failed"
        finally:
            if attempt.process is not None:
                await attempt.process.terminate()
            _wipe_home(attempt.home)

    async def _complete_copilot_attempt(
        self, attempt: _Attempt, *, client_id: str, device_code: str, interval_s: float
    ) -> None:
        try:
            deadline = self._clock() + _COMPLETION_TIMEOUT_S
            interval = max(interval_s, 0.1)  # server-dictated; slow_down backs off
            while self._clock() < deadline:
                await asyncio.sleep(interval)
                async with httpx.AsyncClient(timeout=15, transport=self._transport) as client:
                    response = await client.post(
                        "https://github.com/login/oauth/access_token",
                        data={
                            "client_id": client_id,
                            "device_code": device_code,
                            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                        },
                        headers={"Accept": "application/json"},
                    )
                payload = response.json() if response.status_code == 200 else {}
                if isinstance(payload.get("access_token"), str):
                    credential = self._copilot_credential(payload)
                    tenant = await self._verifier("copilot", credential) or {}
                    harvested = {
                        "credential": credential,
                        "tenant": tenant,
                        "email": tenant.get("email"),
                    }
                    self._check_identity(attempt, harvested)
                    attempt.result = harvested
                    attempt.state = "completed"
                    return
                error = payload.get("error")
                if error == "slow_down":
                    interval += 5
                elif error in {"access_denied", "expired_token", "incorrect_device_code"}:
                    raise BrokerError("GitHub device login was denied or expired")
                elif error != "authorization_pending":
                    raise BrokerError("GitHub device login failed")
            raise BrokerError("GitHub device login timed out")
        except Exception as exc:  # noqa: BLE001
            attempt.error = str(exc) if isinstance(exc, BrokerError) else "login failed; try again"
            attempt.state = "failed"
        finally:
            _wipe_home(attempt.home)

    @staticmethod
    def _copilot_credential(payload: Mapping[str, Any]) -> dict[str, Any]:
        credential: dict[str, Any] = {"access_token": payload["access_token"]}
        if isinstance(payload.get("refresh_token"), str):
            credential["refresh_token"] = payload["refresh_token"]
        expires_in = payload.get("expires_in")
        if isinstance(expires_in, (int, float)):
            credential["expires_at"] = time.time() + float(expires_in)
        return credential

    async def _refresh_copilot(self, credential: Mapping[str, Any]) -> dict[str, Any]:
        client_id = self._config.copilot_client_id
        refresh_token = credential.get("refresh_token")
        if not client_id or not isinstance(refresh_token, str) or not refresh_token:
            raise BrokerError("copilot refresh requires a refresh token; reconnect required")
        async with httpx.AsyncClient(timeout=15, transport=self._transport) as client:
            response = await client.post(
                "https://github.com/login/oauth/access_token",
                data={
                    "client_id": client_id,
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                },
                headers={"Accept": "application/json"},
            )
        payload = response.json() if response.status_code == 200 else {}
        if not isinstance(payload.get("access_token"), str):
            raise BrokerError("copilot refresh failed; reconnect required")
        refreshed = self._copilot_credential(payload)
        tenant = await self._verifier("copilot", refreshed) or {}
        return {"credential": refreshed, "tenant": tenant, "email": tenant.get("email")}

    # -- harvest / identity ---------------------------------------------------

    async def _harvest(
        self, cli: str, home: Path, pin: CliPin, env: Mapping[str, str]
    ) -> dict[str, Any]:
        """Read the known credential file, attest tenant identity."""
        credential_path = home / _CREDENTIAL_FILES[cli]
        try:
            payload = json.loads(credential_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise BrokerError(f"{cli} login produced no readable credential") from exc
        if not isinstance(payload, dict):
            raise BrokerError(f"{cli} login produced a malformed credential")
        tenant: dict[str, Any] = {}
        if cli == "claude":
            credential = payload
            return_code, output = await self._runner.run_once(
                [pin.path, "auth", "status", "--json"],
                env=env,
                home=home,
                egress_hosts=EGRESS_HOSTS[cli],
                timeout_s=30,
            )
            if return_code == 0:
                with contextlib.suppress(ValueError):
                    status = json.loads(output)
                    if isinstance(status, dict):
                        tenant = parse_claude_auth_status(status) or {}
            if "organization_id" not in tenant:
                oauth = payload.get("claudeAiOauth")
                access_token = oauth.get("accessToken") if isinstance(oauth, dict) else None
                if isinstance(access_token, str):
                    attested = await self._verifier(cli, {"access_token": access_token})
                    if attested:
                        tenant = {**attested, **tenant}
                        tenant.setdefault("organization_id", attested.get("organization_id"))
        elif cli == "antigravity":
            credential = payload
            token = payload.get("token")
            access_token = token.get("access_token") if isinstance(token, dict) else None
            if isinstance(access_token, str):
                tenant = await self._verifier(cli, {"access_token": access_token}) or {}
            if isinstance(payload.get("auth_method"), str):
                tenant.setdefault("auth_method", payload["auth_method"])
        elif cli == "codex":
            tokens = payload.get("tokens")
            if not isinstance(tokens, dict) or not isinstance(tokens.get("access_token"), str):
                raise BrokerError("codex login produced no access token")
            credential = {"access_token": tokens["access_token"]}
            if isinstance(tokens.get("refresh_token"), str):
                credential["refresh_token"] = tokens["refresh_token"]
            tenant = parse_codex_claims(tokens["access_token"]) or {}
        else:  # pragma: no cover - copilot harvests over HTTP
            raise BrokerError(f"no file harvest for {cli}")
        return {"credential": credential, "tenant": tenant, "email": tenant.get("email")}

    def _check_identity(self, attempt: _Attempt, harvested: Mapping[str, Any]) -> None:
        """Anti-fixation: harvested identity must be the Omnigent user.

        Paste-code flows must attest an email (Claude auth status / Google
        tokeninfo); device flows attest email only sometimes, so a missing
        email there falls back to the tenant allowlist check server-side.
        A present-but-mismatched email always rejects.
        """
        email = harvested.get("email")
        if attempt.flow == "paste_code" and attempt.expected_email and not email:
            raise BrokerError("could not verify the signed-in account identity")
        if (
            attempt.expected_email
            and isinstance(email, str)
            and email.lower() != attempt.expected_email
        ):
            raise BrokerError(
                "the signed-in account does not match your Omnigent account; connection rejected"
            )

    def _materialize(self, cli: str, home: Path, credential: Mapping[str, Any]) -> None:
        """Write a stored credential back into an isolated HOME for refresh."""
        path = home / _CREDENTIAL_FILES[cli]
        path.parent.mkdir(parents=True, exist_ok=True)
        if cli == "codex":
            payload: dict[str, Any] = {
                "tokens": {
                    "access_token": credential.get("access_token"),
                    "refresh_token": credential.get("refresh_token"),
                }
            }
        elif cli == "claude" and "claudeAiOauth" not in credential:
            payload = {
                "claudeAiOauth": {
                    "accessToken": credential.get("access_token"),
                    "refreshToken": credential.get("refresh_token"),
                }
            }
        elif cli == "antigravity" and "token" not in credential:
            payload = {
                "auth_method": "oauth",
                "token": {
                    "access_token": credential.get("access_token"),
                    "refresh_token": credential.get("refresh_token"),
                },
            }
        else:
            payload = dict(credential)
        path.write_text(json.dumps(payload), encoding="utf-8")
        path.chmod(0o600)

    async def _codex_refresh_rpc(self, pin: CliPin, env: Mapping[str, str], home: Path) -> None:
        process = await self._runner.spawn(
            [pin.path, "app-server"], env=env, home=home, egress_hosts=EGRESS_HOSTS["codex"]
        )
        try:
            rpc = _CodexRpc(process)
            await rpc.request(
                "initialize",
                {
                    "clientInfo": {"name": "omnigent", "version": "0.1"},
                    "capabilities": {"experimentalApi": True},
                },
            )
            await rpc.notify("initialized")
            await rpc.request("account/read", {"refreshToken": True})
        finally:
            await process.terminate()

    # -- bookkeeping ----------------------------------------------------------

    def _owned(self, user_id: str, attempt_id: str) -> _Attempt:
        attempt = self._attempts.get(attempt_id)
        if attempt is None or attempt.user_id != user_id:
            raise BrokerError("login attempt not found")
        return attempt

    def _public(self, attempt: _Attempt) -> dict[str, Any]:
        return {
            "attempt_id": attempt.attempt_id,
            "cli": attempt.cli,
            "flow": attempt.flow,
            "state": attempt.state,
            "verification_url": attempt.verification_url,
            "user_code": attempt.user_code,
            "expires_at": attempt.expires_at,
            "error": attempt.error,
        }

    async def _sweep_expired(self) -> None:
        now = self._clock()
        for attempt in list(self._attempts.values()):
            if now - attempt.created_monotonic <= self._config.attempt_ttl_s:
                continue
            if attempt.state not in {"completed", "failed"}:
                await self._finish(attempt, error="login attempt expired")
            # Terminal results are also dropped at TTL: a harvested
            # credential must not sit in worker memory unpolled.
            await self._discard(attempt)

    async def _finish(self, attempt: _Attempt, *, error: str) -> None:
        if attempt.task is not None and not attempt.task.done():
            attempt.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await attempt.task
        if attempt.process is not None:
            await attempt.process.terminate()
            attempt.process = None
        attempt.state = "failed"
        attempt.error = error
        attempt.result = None
        _wipe_home(attempt.home)

    async def _discard(self, attempt: _Attempt) -> None:
        self._attempts.pop(attempt.attempt_id, None)
        if attempt.process is not None:
            await attempt.process.terminate()
            attempt.process = None
        _wipe_home(attempt.home)


class _CodexRpc:
    """Minimal JSON-RPC over a spawned ``codex app-server`` process."""

    def __init__(self, process: RunningProcess) -> None:
        self._process = process
        self._next_id = 1
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._events: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self._reader = asyncio.create_task(self._read_loop())

    async def _read_loop(self) -> None:
        try:
            while (line := await self._process.readline()) is not None:
                with contextlib.suppress(ValueError):
                    message = json.loads(line)
                    if not isinstance(message, dict):
                        continue
                    request_id = message.get("id")
                    if isinstance(request_id, int) and request_id in self._pending:
                        future = self._pending.pop(request_id)
                        if not future.done():
                            future.set_result(message)
                    elif isinstance(message.get("method"), str):
                        self._events.put_nowait(message)
        finally:
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(BrokerError("codex app-server disconnected"))
            self._events.put_nowait(None)

    async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        request_id = self._next_id
        self._next_id += 1
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        await self._process.write_line(
            json.dumps({"id": request_id, "method": method, "params": params})
        )
        try:
            response = await asyncio.wait_for(future, timeout=15)
        except TimeoutError as exc:
            self._pending.pop(request_id, None)
            raise BrokerError(f"codex app-server did not answer {method}") from exc
        if response.get("error"):
            raise BrokerError(f"codex app-server rejected {method}")
        result = response.get("result")
        return result if isinstance(result, dict) else {}

    async def notify(self, method: str) -> None:
        await self._process.write_line(json.dumps({"method": method}))

    async def wait_login_completed(self, login_id: str, timeout_s: float) -> bool:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            try:
                event = await asyncio.wait_for(
                    self._events.get(), timeout=deadline - time.monotonic()
                )
            except TimeoutError:
                return False
            if event is None:
                return False
            if event.get("method") != "account/login/completed":
                continue
            params = event.get("params")
            if isinstance(params, dict) and params.get("loginId") == login_id:
                return params.get("success") is True
        return False


# ---------------------------------------------------------------------------
# Worker process + server-side client
# ---------------------------------------------------------------------------


class BrokerClient(Protocol):
    """Server-side handle to the broker (worker subprocess or in-process).

    ``refresh`` is the seam the server-side refresher plugs into under its
    per-connection lease: pass the stored credential payload, receive
    ``{"credential", "tenant", "email"}`` or :class:`BrokerError`.
    """

    def available_flows(self) -> dict[str, str]: ...

    async def start(
        self, *, user_id: str, cli: str, expected_email: str | None = None
    ) -> dict[str, Any]: ...

    async def submit_code(self, *, user_id: str, attempt_id: str, code: str) -> dict[str, Any]: ...

    async def poll(self, *, user_id: str, attempt_id: str) -> dict[str, Any]: ...

    async def cancel(self, *, user_id: str, attempt_id: str) -> dict[str, Any]: ...

    async def refresh(
        self, *, user_id: str, cli: str, credential: Mapping[str, Any]
    ) -> dict[str, Any]: ...


class LocalBrokerClient:
    """In-process broker. Explicit opt-in for tests/dev only — production
    uses :class:`SubprocessBrokerClient` so login CLIs never run inside
    the server process."""

    def __init__(self, broker: LoginBroker) -> None:
        self._broker = broker

    def available_flows(self) -> dict[str, str]:
        return self._broker.available_flows()

    async def start(self, **kwargs: Any) -> dict[str, Any]:
        return await self._broker.start(**kwargs)

    async def submit_code(self, **kwargs: Any) -> dict[str, Any]:
        return await self._broker.submit_code(**kwargs)

    async def poll(self, **kwargs: Any) -> dict[str, Any]:
        return await self._broker.poll(**kwargs)

    async def cancel(self, **kwargs: Any) -> dict[str, Any]:
        return await self._broker.cancel(**kwargs)

    async def refresh(self, **kwargs: Any) -> dict[str, Any]:
        return await self._broker.refresh(**kwargs)


class SubprocessBrokerClient:
    """Spawns the broker worker lazily with a scrubbed environment.

    JSON-lines over the child's stdin/stdout is the authenticated channel
    (a pipe only the server holds). If the worker dies, in-flight
    attempts are lost and polls fail as not-found; the next start spawns
    a fresh worker. Stored logins are never in the worker, so nothing
    else is lost.
    """

    def __init__(self, config: BrokerConfig) -> None:
        self._config = config
        self._process: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()
        self._next_id = 1
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._reader: asyncio.Task[None] | None = None

    def available_flows(self) -> dict[str, str]:
        return self._config.available_flows()

    async def _ensure_worker(self) -> asyncio.subprocess.Process:
        if self._process is not None and self._process.returncode is None:
            return self._process
        self._process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "omnigent.server.harness_login_broker",
            "worker",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=scrubbed_worker_env(),
        )
        return self._process

    async def _read_loop(self, process: asyncio.subprocess.Process) -> None:
        assert process.stdout is not None
        try:
            while line := await process.stdout.readline():
                with contextlib.suppress(ValueError):
                    response = json.loads(line)
                    future = self._pending.pop(response.get("id"), None)
                    if future is not None and not future.done():
                        future.set_result(response)
        finally:
            if self._process is process:
                self._process = None
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(BrokerError("login broker worker exited; try again"))
            self._pending.clear()

    async def _call(self, op: str, params: Mapping[str, Any]) -> dict[str, Any]:
        async with self._lock:
            process = await self._ensure_worker()
            if self._reader is None or self._reader.done():
                self._reader = asyncio.create_task(self._read_loop(process))
            request_id = self._next_id
            self._next_id += 1
            future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
            self._pending[request_id] = future
            assert process.stdin is not None
            process.stdin.write(
                (json.dumps({"id": request_id, "op": op, "params": dict(params)}) + "\n").encode()
            )
            await process.stdin.drain()
        try:
            response = await asyncio.wait_for(future, timeout=180)
        except TimeoutError as exc:
            self._pending.pop(request_id, None)
            raise BrokerError("login broker did not respond") from exc
        if response.get("error"):
            raise BrokerError(str(response["error"]))
        result = response.get("result")
        return result if isinstance(result, dict) else {}

    async def start(
        self, *, user_id: str, cli: str, expected_email: str | None = None
    ) -> dict[str, Any]:
        return await self._call(
            "start", {"user_id": user_id, "cli": cli, "expected_email": expected_email}
        )

    async def submit_code(self, *, user_id: str, attempt_id: str, code: str) -> dict[str, Any]:
        return await self._call(
            "submit_code", {"user_id": user_id, "attempt_id": attempt_id, "code": code}
        )

    async def poll(self, *, user_id: str, attempt_id: str) -> dict[str, Any]:
        return await self._call("poll", {"user_id": user_id, "attempt_id": attempt_id})

    async def cancel(self, *, user_id: str, attempt_id: str) -> dict[str, Any]:
        return await self._call("cancel", {"user_id": user_id, "attempt_id": attempt_id})

    async def refresh(
        self, *, user_id: str, cli: str, credential: Mapping[str, Any]
    ) -> dict[str, Any]:
        return await self._call(
            "refresh", {"user_id": user_id, "cli": cli, "credential": dict(credential)}
        )


def build_broker_client(
    environ: Mapping[str, str] | None = None,
) -> SubprocessBrokerClient | None:
    """Broker client when enabled in env, else ``None`` (paste/import only)."""
    config = BrokerConfig.from_env(environ)
    if config is None or not config.available_flows():
        return None
    return SubprocessBrokerClient(config)


async def _worker_main() -> None:
    """JSON-lines worker loop. Holds no DB/KMS/server secrets by design."""
    config = BrokerConfig.from_env()
    if config is None:
        config = BrokerConfig()
    broker = LoginBroker(config)
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader()
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer)
    ops: dict[str, Callable[..., Awaitable[dict[str, Any]]]] = {
        "start": broker.start,
        "submit_code": broker.submit_code,
        "poll": broker.poll,
        "cancel": broker.cancel,
        "refresh": broker.refresh,
    }
    write_lock = asyncio.Lock()

    async def handle(line: bytes) -> None:
        request_id = None
        try:
            request = json.loads(line)
            request_id = request.get("id")
            op = ops[request["op"]]
            result = await op(**request.get("params", {}))
            response: dict[str, Any] = {"id": request_id, "result": result}
        except BrokerError as exc:
            response = {"id": request_id, "error": str(exc)}
        except Exception:  # never leak internals/secrets to the wire
            _logger.exception("login broker worker operation failed")
            response = {"id": request_id, "error": "login broker operation failed"}
        async with write_lock:
            sys.stdout.write(json.dumps(response) + "\n")
            sys.stdout.flush()

    tasks: set[asyncio.Task[None]] = set()
    while line := await reader.readline():
        task = asyncio.create_task(handle(line))
        tasks.add(task)
        task.add_done_callback(tasks.discard)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "worker":
        asyncio.run(_worker_main())
    else:  # pragma: no cover
        raise SystemExit("usage: python -m omnigent.server.harness_login_broker worker")
