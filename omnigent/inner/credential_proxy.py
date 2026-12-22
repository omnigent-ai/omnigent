"""Runtime for the secretless sandbox credential proxy.

Real, long-lived secrets stay in the parent process. For each
:class:`~omnigent.inner.datamodel.CredentialProxyEntry` the parent
resolves the real secret and hands the egress MITM proxy a
:class:`CredentialRewriteRule` that binds it to one host. The proxy
attaches the real credential to outbound requests for that host (see
:mod:`omnigent.inner.egress.proxy`).

The default model is **swap-on-access**: nothing credential-shaped
enters the sandbox. A tool makes its request with no ``Authorization``
header and the proxy injects the real credential on the way out. An
entry may additionally opt into injecting a synthetic ``oa_cred_*``
placeholder into the sandbox env (``inject_env``) for clients that
refuse to issue a request without a local credential (e.g. ``gh``); the
proxy then recognises the placeholder and swaps it, rejecting a
placeholder replayed to a different host with HTTP 403.

This module owns two pieces:

- :func:`prepare_credential_proxy_runtime` — parent-side: resolve
  secrets, mint placeholders for ``inject_env`` entries, and build the
  helper env updates plus the proxy rewrite rules.
- :class:`CredentialRewriteRule` — the host-scoped real-credential
  mapping the proxy enforces.
"""

from __future__ import annotations

import http.client
import os
import secrets
import socket
import ssl
import stat
import subprocess
import threading
import time
from collections.abc import Buffer, Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import urlsplit

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.inner.datamodel import (
    CredentialProxySpec,
    CredentialSourceSpec,
    DatabricksProxySpec,
)
from omnigent.inner.sandbox import (
    SandboxPolicy,
    protect_credential_source,
    protect_rotating_credential_source,
    protect_trust_anchor_source,
)

# Prefix on every minted placeholder. The proxy uses it to recognise a
# value as one of *its* synthetic credentials (so it can reject a
# placeholder sent to the wrong host instead of forwarding it). Chosen
# to be unmistakable and to use only base64url-safe characters so it
# survives Basic-auth ``base64(user:pass)`` round-trips intact.
SYNTHETIC_CREDENTIAL_PREFIX = "oa_cred_"
CODEX_GATEWAY_TOKEN_ENV = "OMNIGENT_CODEX_GATEWAY_TOKEN"
# Timeout for a ``command:`` source subprocess, in seconds.
_COMMAND_SOURCE_TIMEOUT_SECONDS = 30
_BROKER_SOURCE_TIMEOUT_SECONDS = 5
_MAX_BROKER_TOKEN_BYTES = 65536


class CredentialSourceUnavailable(ValueError):
    """A credential source could not supply the requested token."""


class _BrokerSocket(socket.socket):
    """Apply one deadline to connection setup, HTTP headers, and the token body."""

    def __init__(self) -> None:
        super().__init__(socket.AF_UNIX, socket.SOCK_STREAM)
        self._deadline = time.monotonic() + _BROKER_SOURCE_TIMEOUT_SECONDS
        self.set_remaining_timeout()

    def set_remaining_timeout(self) -> None:
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("credential broker deadline exceeded")
        self.settimeout(remaining)

    def recv_into(self, buffer: Buffer, nbytes: int = 0, flags: int = 0) -> int:
        self.set_remaining_timeout()
        return super().recv_into(buffer, nbytes, flags)


@dataclass
class CredentialRewriteRule:
    """Host-scoped mapping to a real secret enforced by the egress proxy.

    Consumed by the egress proxy in two ways:

    - **Swap-on-access (default).** For an outbound request to
      :attr:`host` that carries no ``Authorization`` header, the proxy
      injects ``Authorization: <scheme> <real>`` on the way out.
    - **Placeholder swap (opt-in).** When :attr:`synthetic` is set, a
      request whose ``Authorization`` header carries that placeholder is
      rewritten to the real credential. A request carrying *any*
      ``oa_cred_*`` placeholder bound to a different host is rejected
      with HTTP 403 (the cross-host leak guard).

    :param host: Exact hostname this rewrite applies to (lower-cased),
        e.g. ``"github.com"``.
    :param scheme: ``Authorization`` scheme emitted upstream, one of
        ``"basic"``, ``"bearer"``, or ``"token"``.
    :param real_secret: The real upstream credential the proxy attaches.
    :param synthetic: The placeholder the sandbox sees when the entry
        opted into ``inject_env``, e.g. ``"oa_cred_xT9..."``. ``None``
        for pure swap-on-access entries (nothing is injected, so no
        placeholder will appear in requests).
    :param username: Basic-auth username emitted when ``scheme="basic"``,
        e.g. ``"x-access-token"``. ``None`` for ``bearer`` / ``token``.
    :param real_secret: A static real credential. Used when
        :attr:`secret_provider` is ``None`` (the ``env`` / ``file`` /
        ``command`` sources default to resolving once at helper start).
    :param secret_provider: A zero-arg callable returning the *current*
        real credential, re-resolved on each swap. Used for sources whose
        secret expires and must be refreshed for long sessions (e.g. a
        Databricks OAuth profile). Takes precedence over
        :attr:`real_secret` when set.
    :param inject_on_missing: Attach the credential to bare requests by default.
    :param https_only: Reject plain HTTP requests to this host.
    :param required_tls_port: Restrict CONNECT to one TLS port when set.
    """

    host: str
    scheme: str
    real_secret: str | None = None
    synthetic: str | None = None
    username: str | None = None
    secret_provider: Callable[[], str] | None = None
    inject_on_missing: bool = True
    https_only: bool = False
    required_tls_port: int | None = None

    def resolve_secret(self) -> str:
        """
        Return the current real credential for this rule.

        Prefers :attr:`secret_provider` (refreshing sources) and falls
        back to the static :attr:`real_secret`.

        :returns: The real upstream credential the proxy should attach.
        :raises ValueError: If neither a provider nor a static secret is
            configured (a malformed rule).
        """
        if self.secret_provider is not None:
            try:
                return self.secret_provider()
            except Exception as error:
                raise CredentialSourceUnavailable("Credential source unavailable") from error
        if self.real_secret is not None:
            return self.real_secret
        raise ValueError(
            f"credential rewrite for host {self.host!r} has neither a static secret nor a provider"
        )


@dataclass
class MaterializedFile:
    """A file the parent writes into the sandbox scratch dir at start.

    Used by the ``databricks_cli`` policy to place a ``.databrickscfg``
    that lists the proxied profiles with **placeholder** tokens (never a
    real secret). The parent writes :attr:`content` to
    ``<scratch>/<name>`` and, when :attr:`env_var` is set, points that
    environment variable at the absolute path so the tool discovers it.

    :param name: File name relative to the sandbox scratch directory,
        e.g. ``"databrickscfg"``.
    :param content: Full file contents (placeholders only — no real
        secret ever lands in the sandbox).
    :param mode: POSIX file mode, e.g. ``0o600``.
    :param env_var: Environment variable pointed at the written file's
        absolute path, e.g. ``"DATABRICKS_CONFIG_FILE"``. ``None`` to
        write the file without exporting a pointer.
    """

    name: str
    content: str
    mode: int = 0o600
    env_var: str | None = None


@dataclass
class MtlsIdentityRule:
    """Host+port-scoped parent-held mTLS client certificate rule."""

    host: str
    port: int
    context_provider: MtlsContextProvider
    allowed_cidrs: tuple[str, ...] = ()
    enforce_destination_policy: bool = False

    def get_ssl_context(
        self,
        *,
        alpn_h2: bool = False,
        fallback_ca_cadata: str | None = None,
    ) -> ssl.SSLContext:
        """Return an upstream :class:`ssl.SSLContext` with live cert reload."""
        return self.context_provider.get_ssl_context(
            alpn_h2=alpn_h2,
            fallback_ca_cadata=fallback_ca_cadata,
        )


class MtlsContextProvider:
    """Build and hot-reload upstream mTLS :class:`ssl.SSLContext` instances.

    Reloads ``cert_file`` / ``key_file`` / ``ca_file`` whenever any file's
    ``(resolved_path, mtime_ns, inode, size)`` changes so rotating short-lived
    developer certificates stay valid across long sessions. Fails closed on
    missing, unreadable, or mismatched PEM files.
    """

    def __init__(
        self,
        cert_file: str,
        *,
        key_file: str | None = None,
        ca_file: str | None = None,
        sandbox: SandboxPolicy | None = None,
        cwd: Path | None = None,
    ) -> None:
        self._cert_raw = cert_file
        self._key_raw = key_file
        self._ca_raw = ca_file
        self._sandbox = sandbox
        self._cwd = (cwd or Path.cwd()).resolve()
        self._lock = threading.Lock()
        self._fingerprint: tuple[object, ...] | None = None
        self._http1_ctx: ssl.SSLContext | None = None
        self._h2_ctx: ssl.SSLContext | None = None
        self._cert_boundary: Path | None = None
        self._key_boundary: Path | None = None
        # Validate and load eagerly so bad paths or mismatched PEMs fail at startup.
        self._reload_locked(fallback_ca_cadata=None, startup=True)

    def _resolve_protected_paths(self) -> tuple[Path, Path | None, Path | None]:
        if self._sandbox is not None and self._sandbox.active:
            cert_path, cert_boundary = protect_rotating_credential_source(
                CredentialSourceSpec(kind="file", path=self._cert_raw),
                self._sandbox,
                cwd=self._cwd,
            )
            if self._cert_boundary is None:
                self._cert_boundary = cert_boundary
            elif not cert_path.is_relative_to(self._cert_boundary):
                raise ValueError("mTLS cert_file rotated outside its protected boundary")
            key_path: Path | None = None
            if self._key_raw is not None:
                key_path, key_boundary = protect_rotating_credential_source(
                    CredentialSourceSpec(kind="file", path=self._key_raw),
                    self._sandbox,
                    cwd=self._cwd,
                )
                if self._key_boundary is None:
                    self._key_boundary = key_boundary
                elif not key_path.is_relative_to(self._key_boundary):
                    raise ValueError("mTLS key_file rotated outside its protected boundary")
            ca_path = (
                protect_trust_anchor_source(self._ca_raw, self._sandbox)
                if self._ca_raw is not None
                else None
            )
            return cert_path, key_path, ca_path
        cert_path = Path(self._cert_raw).expanduser().resolve()
        key_path = (
            Path(self._key_raw).expanduser().resolve() if self._key_raw is not None else None
        )
        ca_path = Path(self._ca_raw).expanduser().resolve() if self._ca_raw is not None else None
        return cert_path, key_path, ca_path

    @staticmethod
    def _stat_file(path: Path, label: str) -> tuple[str, int, int, int]:
        try:
            st = path.stat()
        except OSError as exc:
            raise ValueError(f"mTLS {label} is unreadable: {path}") from exc
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"mTLS {label} is not a regular file: {path}")
        return (str(path), st.st_mtime_ns, st.st_ino, st.st_size)

    def _compute_fingerprint(
        self,
        cert_path: Path,
        key_path: Path | None,
        ca_path: Path | None,
        fallback_ca_cadata: str | None,
    ) -> tuple[object, ...]:
        parts: list[object] = [
            self._stat_file(cert_path, "cert_file"),
            self._stat_file(key_path, "key_file") if key_path is not None else None,
            self._stat_file(ca_path, "ca_file") if ca_path is not None else None,
            id(fallback_ca_cadata) if fallback_ca_cadata is not None else None,
        ]
        return tuple(parts)

    @staticmethod
    def _reject_encrypted_key() -> str:
        raise ValueError("encrypted mTLS private keys are not supported")

    @staticmethod
    def _build_ssl_context(
        *,
        cafile: str | None,
        cadata: str | None,
        cert_path: Path,
        key_path: Path | None,
        alpn_protocols: list[str] | None = None,
    ) -> ssl.SSLContext:
        ctx = ssl.create_default_context(cafile=cafile, cadata=cadata)
        ctx.load_cert_chain(
            certfile=str(cert_path),
            keyfile=str(key_path) if key_path is not None else None,
            password=MtlsContextProvider._reject_encrypted_key,
        )
        if alpn_protocols is not None:
            ctx.set_alpn_protocols(alpn_protocols)
        return ctx

    def _reload_locked(
        self,
        *,
        fallback_ca_cadata: str | None,
        startup: bool,
    ) -> None:
        try:
            cert_path, key_path, ca_path = self._resolve_protected_paths()
            fingerprint = self._compute_fingerprint(
                cert_path, key_path, ca_path, fallback_ca_cadata
            )
            if fingerprint == self._fingerprint and self._http1_ctx is not None:
                return
            cafile = str(ca_path) if ca_path is not None else None
            cadata = None if ca_path is not None else fallback_ca_cadata
            http1_ctx = self._build_ssl_context(
                cafile=cafile, cadata=cadata, cert_path=cert_path, key_path=key_path
            )
            # Offer both h2 and http/1.1 upstream so HTTP/1.1-only TLS servers can
            # still negotiate cleanly when a dual-protocol client uses h2 to the proxy.
            h2_ctx = self._build_ssl_context(
                cafile=cafile,
                cadata=cadata,
                cert_path=cert_path,
                key_path=key_path,
                alpn_protocols=["h2", "http/1.1"],
            )
            self._http1_ctx = http1_ctx
            self._h2_ctx = h2_ctx
            self._fingerprint = fingerprint
        except (OSError, ssl.SSLError, ValueError) as exc:
            self._http1_ctx = None
            self._h2_ctx = None
            self._fingerprint = None
            if startup:
                raise ValueError(f"failed to load mTLS client certificate: {exc}") from exc
            raise CredentialSourceUnavailable("mTLS credential source unavailable") from exc

    def get_ssl_context(
        self,
        *,
        alpn_h2: bool = False,
        fallback_ca_cadata: str | None = None,
    ) -> ssl.SSLContext:
        """Return the active upstream :class:`ssl.SSLContext`, reloading on change."""
        with self._lock:
            self._reload_locked(fallback_ca_cadata=fallback_ca_cadata, startup=False)
            ctx = self._h2_ctx if alpn_h2 else self._http1_ctx
            assert ctx is not None
            return ctx


@dataclass
class CredentialProxyRuntime:
    """Prepared parent-side assets for one helper process.

    :param helper_env_updates: Environment-variable names mapped to a
        synthetic placeholder, merged into the helper's spawn env so a
        credential-gating tool that reads them emits the placeholder,
        e.g. ``{"GH_TOKEN": "oa_cred_...", "GITHUB_TOKEN": "oa_cred_..."}``.
        Empty when every entry uses pure swap-on-access.
    :param rewrites: Host-scoped real-credential rewrite rules the egress
        proxy enforces.
    :param sandbox_files: Placeholder-only files the parent materializes
        into the sandbox scratch dir (e.g. a ``.databrickscfg``).
    :param mtls_identities: Host+port-scoped parent-held mTLS client
        certificate rules enforced by the egress proxy.
    """

    helper_env_updates: dict[str, str] = field(default_factory=dict)
    rewrites: list[CredentialRewriteRule] = field(default_factory=list)
    sandbox_files: list[MaterializedFile] = field(default_factory=list)
    mtls_identities: list[MtlsIdentityRule] = field(default_factory=list)


def prepare_credential_proxy_runtime(
    spec: CredentialProxySpec | None,
    *,
    parent_env: dict[str, str],
    sandbox: SandboxPolicy | None = None,
    cwd: Path | None = None,
) -> CredentialProxyRuntime:
    """
    Resolve secrets, mint placeholders, and build the proxy rewrite rules.

    Each entry resolves its real secret in the (unsandboxed) parent. An
    entry that opts into ``inject_env`` also gets a freshly minted
    synthetic placeholder, which is injected into the helper env so a
    credential-gating client emits a request the proxy can recognise.
    Pure swap-on-access entries mint nothing — the proxy attaches the
    real credential to bound-host requests directly.

    :param spec: Parsed credential-proxy policy, or ``None`` (no-op).
    :param parent_env: Parent process environment used to resolve
        ``env`` / ``command`` sources. ``file`` sources read the
        filesystem directly.
    :param sandbox: Effective sandbox policy, required for renewable and socket sources.
    :param cwd: Sandbox workspace, including when it is mounted read-only.
    :returns: A :class:`CredentialProxyRuntime` with helper env updates
        (only for ``inject_env`` entries) and the proxy rewrite rules.
    :raises ValueError: If any configured source cannot be resolved to a
        non-empty secret.
    """
    runtime = CredentialProxyRuntime()
    if spec is None:
        return runtime

    if spec.databricks is not None:
        _prepare_databricks_runtime(spec.databricks, runtime)

    synthetic_by_env: dict[str, str] = {}
    providers: dict[int, RefreshingSecretProvider] = {}
    for entry in spec.entries:
        secret_provider: Callable[[], str] | None = None
        if entry.source.refresh_interval_seconds is not None:
            source_id = id(entry.source)
            provider = providers.get(source_id)
            if provider is None:
                provider = RefreshingSecretProvider(
                    entry.source, parent_env=parent_env, sandbox=sandbox, cwd=cwd
                )
                provider.resolve()
                providers[source_id] = provider
            secret_provider = provider.resolve
            real_secret = None
        else:
            source = entry.source
            if source.kind == "unix_socket":
                path = protect_credential_source(source, sandbox, cwd=cwd)
                source = replace(source, path=str(path))
            real_secret = _resolve_secret(source, parent_env=parent_env)
        # Mint a placeholder only when the entry injects an env var. The
        # placeholder is what the cross-host leak guard keys on; pure
        # swap-on-access entries put nothing in the sandbox, so there is
        # no placeholder to mint or guard.
        synthetic: str | None = None
        if entry.inject_env:
            existing = {
                synthetic_by_env[env_name]
                for env_name in entry.inject_env
                if env_name in synthetic_by_env
            }
            if len(existing) > 1:
                raise ValueError(
                    "credential_proxy inject_env names resolve to conflicting placeholders"
                )
            synthetic = existing.pop() if existing else None
            if synthetic is None:
                synthetic = f"{SYNTHETIC_CREDENTIAL_PREFIX}{secrets.token_urlsafe(24)}"
            for env_name in entry.inject_env:
                synthetic_by_env[env_name] = synthetic
                runtime.helper_env_updates[env_name] = synthetic
        # OS tools share this binding, so every relay must require HTTPS and the placeholder.
        locked_gateway = CODEX_GATEWAY_TOKEN_ENV in entry.inject_env
        runtime.rewrites.append(
            CredentialRewriteRule(
                host=entry.host,
                scheme=entry.scheme,
                real_secret=real_secret,
                synthetic=synthetic,
                username=entry.username,
                secret_provider=secret_provider,
                inject_on_missing=not locked_gateway,
                https_only=locked_gateway,
                required_tls_port=443 if locked_gateway else None,
            )
        )
    for mtls_entry in spec.mtls:
        if mtls_entry.cert_file is None:
            raise ValueError(
                f"credential_proxy mTLS identity {mtls_entry.identity!r} was not resolved"
            )
        mtls_provider = MtlsContextProvider(
            mtls_entry.cert_file,
            key_file=mtls_entry.key_file,
            ca_file=mtls_entry.ca_file,
            sandbox=sandbox,
            cwd=cwd,
        )
        runtime.mtls_identities.append(
            MtlsIdentityRule(
                host=mtls_entry.host.lower(),
                port=mtls_entry.port,
                context_provider=mtls_provider,
                allowed_cidrs=mtls_entry.allowed_cidrs,
                enforce_destination_policy=mtls_entry.enforce_destination_policy,
            )
        )
    return runtime


class RefreshingSecretProvider:
    """Cache a trusted file or private broker secret until its next refresh."""

    def __init__(
        self,
        source: CredentialSourceSpec,
        *,
        parent_env: dict[str, str],
        sandbox: SandboxPolicy | None = None,
        cwd: Path | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        interval = source.refresh_interval_seconds
        if (
            source.kind not in ("file", "unix_socket")
            or interval is None
            or not 0 < interval < float("inf")
        ):
            raise ValueError(
                "credential refresh requires a file or unix_socket and a finite positive interval"
            )
        self._cwd = (cwd or Path.cwd()).resolve()
        self._path = protect_credential_source(source, sandbox, cwd=self._cwd)
        self._source = source
        self._sandbox = sandbox
        self._parent_env = dict(parent_env)
        self._interval = interval
        self._clock = clock
        self._lock = threading.Lock()
        self._secret: str | None = None
        self._next_refresh = 0.0

    def resolve(self) -> str:
        """Refresh on access; a failed refresh never falls back to an old token."""
        with self._lock:
            if self._secret is None or self._clock() >= self._next_refresh:
                path = protect_credential_source(self._source, self._sandbox, cwd=self._cwd)
                if path != self._path:
                    raise ValueError("credential source symlink target changed")
                self._secret = _resolve_secret(
                    replace(self._source, path=str(self._path)), parent_env=self._parent_env
                )
                self._next_refresh = self._clock() + self._interval
            return self._secret


def _resolve_secret(source: CredentialSourceSpec, *, parent_env: dict[str, str]) -> str:
    """
    Resolve a real secret from an environment, file, command, or private socket.

    :param source: The parsed source descriptor.
    :param parent_env: Parent process environment for ``env`` lookups and
        as the environment for ``command`` execution.
    :returns: The resolved secret with surrounding whitespace stripped.
    :raises ValueError: If the source is misconfigured, missing, empty,
        or (for ``command``) exits non-zero.
    """
    if source.kind == "unix_socket":
        if not source.path:
            raise ValueError("credential_proxy unix_socket source requires a path")
        try:
            path = Path(source.path).expanduser()
            if not stat.S_ISSOCK(path.stat().st_mode):
                raise ValueError("credential broker path is not a Unix socket")
            with _BrokerSocket() as connection:
                connection.connect(str(path))
                connection.set_remaining_timeout()
                connection.sendall(
                    b"GET /token HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"
                )
                with http.client.HTTPResponse(connection) as response:
                    response.begin()
                    if response.status != 200:
                        raise ValueError("credential broker returned an unsuccessful response")
                    payload = response.read(_MAX_BROKER_TOKEN_BYTES + 1)
        except (OSError, http.client.HTTPException) as error:
            raise ValueError("credential broker is unavailable") from error
        if len(payload) > _MAX_BROKER_TOKEN_BYTES:
            raise ValueError("credential broker response is too large")
        token = payload.decode("utf-8").strip()
        if not token or "\r" in token or "\n" in token:
            raise ValueError("credential broker returned an invalid token")
        return token
    if source.kind == "env":
        if not source.env:
            raise ValueError("credential_proxy env source requires an 'env' name")
        value = parent_env.get(source.env)
        if value is None or not value.strip():
            raise ValueError(f"credential_proxy env source {source.env!r} is missing or empty")
        return value.strip()
    if source.kind == "file":
        if not source.path:
            raise ValueError("credential_proxy file source requires a 'path'")
        path = Path(os.path.expanduser(source.path))
        if not path.is_file():
            raise ValueError(f"credential_proxy file source does not exist: {path}")
        value = path.read_text(encoding="utf-8").strip()
        if not value:
            raise ValueError(f"credential_proxy file source is empty: {path}")
        return value
    if source.kind == "command":
        if not source.command:
            raise ValueError("credential_proxy command source requires a 'command'")
        # ``shell=True`` is intentional: the command is spec-author
        # supplied (e.g. ``gh auth token``) and runs in the trusted
        # parent process, never inside the sandbox.
        completed = subprocess.run(
            source.command,
            shell=True,
            capture_output=True,
            text=True,
            env=parent_env,
            timeout=_COMMAND_SOURCE_TIMEOUT_SECONDS,
            check=False,
        )
        if completed.returncode != 0:
            stderr = (completed.stderr or "").strip()
            raise ValueError(
                f"credential_proxy command source exited {completed.returncode}"
                + (f": {stderr}" if stderr else "")
            )
        value = completed.stdout.strip()
        if not value:
            raise ValueError("credential_proxy command source produced empty stdout")
        return value
    raise ValueError(f"unsupported credential_proxy source kind: {source.kind!r}")


# Default seconds between re-authentications for a Databricks profile. The
# OAuth token lives ~1h and the SDK refreshes it in-memory near expiry, so a
# short throttle keeps per-request overhead negligible while still picking up
# a refreshed token well before it expires.
_DATABRICKS_REFRESH_INTERVAL_SECONDS = 60.0


class DatabricksProfileTokenProvider:
    """Refreshing bearer-token source for one ``~/.databrickscfg`` profile.

    Resolves a Databricks workspace profile via the ``databricks`` SDK in
    the (trusted) parent. The workspace URL / host are read once from the
    profile at construction; the bearer token is minted lazily on first
    use and re-minted via ``Config.authenticate()`` at most once per
    :attr:`_refresh_interval` so a long agent session survives OAuth
    access-token expiry (the SDK caches in-memory and only re-shells the
    CLI near expiry). Thread-safe: the egress proxy resolves from its own
    event-loop thread.

    The real token never leaves the parent — only a synthetic placeholder
    is written into the sandbox ``.databrickscfg``.
    """

    def __init__(
        self,
        profile: str,
        *,
        refresh_interval: float = _DATABRICKS_REFRESH_INTERVAL_SECONDS,
        config_factory: Callable[[str], object] | None = None,
        authenticate: Callable[[object], str] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """
        Build a provider for *profile*, resolving its workspace host now.

        :param profile: The ``~/.databrickscfg`` profile (section) name.
        :param refresh_interval: Minimum seconds between re-authentications.
        :param config_factory: Test seam returning an object exposing a
            ``host`` attribute for *profile* (defaults to the SDK ``Config``).
        :param authenticate: Test seam minting a bearer from the config
            object (defaults to ``Config.authenticate()`` unpacking).
        :param clock: Monotonic clock, injectable for tests.
        :raises OmnigentError: If the SDK is unavailable or the profile has
            no ``host``.
        """
        self.profile = profile
        self._refresh_interval = refresh_interval
        self._authenticate = authenticate or _databricks_authenticate
        self._clock = clock
        self._lock = threading.Lock()
        self._token: str | None = None
        self._next_refresh = 0.0

        factory = config_factory or _databricks_config
        self._config = factory(profile)
        host = getattr(self._config, "host", None)
        if not host or not str(host).strip():
            raise OmnigentError(
                f"Databricks profile {profile!r} has no 'host'; add it to "
                "~/.databrickscfg (e.g. `databricks auth login --profile "
                f"{profile}`).",
                code=ErrorCode.INVALID_INPUT,
            )
        self.workspace_url = str(host).strip().rstrip("/")
        hostname = urlsplit(self.workspace_url).hostname
        if not hostname:
            raise OmnigentError(
                f"Databricks profile {profile!r} host {self.workspace_url!r} is not a valid URL.",
                code=ErrorCode.INVALID_INPUT,
            )
        self.hostname = hostname.lower()
        # Unified hosts front many workspaces under one hostname; the profile's
        # recorded workspace id is the selector their APIs route by.
        self.workspace_id = str(getattr(self._config, "workspace_id", "") or "").strip() or None

    def resolve(self) -> str:
        """
        Return the current bearer token, re-minting past the throttle window.

        :returns: A live workspace bearer token.
        :raises OmnigentError: If authentication fails.
        """
        with self._lock:
            now = self._clock()
            if self._token is not None and now < self._next_refresh:
                return self._token
            token = self._authenticate(self._config)
            if not token:
                raise OmnigentError(
                    f"Databricks profile {self.profile!r} produced an empty token.",
                    code=ErrorCode.INVALID_INPUT,
                )
            self._token = token
            self._next_refresh = now + self._refresh_interval
            return token


def _databricks_config(profile: str) -> object:
    """
    Build a ``databricks.sdk.config.Config`` for *profile* (SDK required).

    :param profile: The ``~/.databrickscfg`` profile name.
    :returns: A configured SDK ``Config`` instance.
    :raises OmnigentError: If the ``databricks`` extra is not installed or
        the profile cannot be loaded.
    """
    try:
        from databricks.sdk.config import Config
    except ImportError as exc:
        raise OmnigentError(
            "os_env.sandbox.credential_proxy type 'databricks_cli' requires the "
            "Databricks SDK. Install the 'databricks' extra (e.g. "
            "`pip install omnigent[databricks]`).",
            code=ErrorCode.INVALID_INPUT,
        ) from exc
    try:
        return Config(profile=profile)
    except Exception as exc:
        raise OmnigentError(
            f"Failed to load Databricks profile {profile!r}: {exc}",
            code=ErrorCode.INVALID_INPUT,
        ) from exc


def _databricks_authenticate(config: object) -> str:
    """
    Mint a fresh bearer from an SDK ``Config`` via ``authenticate()``.

    :param config: An SDK ``Config`` instance.
    :returns: The bearer token (``Authorization`` value minus ``Bearer ``).
    :raises OmnigentError: If authentication fails or returns a non-Bearer
        scheme.
    """
    try:
        headers = config.authenticate()  # type: ignore[attr-defined]
    except Exception as exc:
        raise OmnigentError(
            f"Databricks authentication failed: {exc}",
            code=ErrorCode.INVALID_INPUT,
        ) from exc
    auth = (headers or {}).get("Authorization", "")
    if not isinstance(auth, str) or not auth.startswith("Bearer "):
        raise OmnigentError(
            "Databricks authentication returned a non-Bearer scheme; only "
            "Bearer tokens (PAT / OAuth) are supported by the credential proxy.",
            code=ErrorCode.INVALID_INPUT,
        )
    return auth.removeprefix("Bearer ").strip()


def _prepare_databricks_runtime(
    spec: DatabricksProxySpec,
    runtime: CredentialProxyRuntime,
    *,
    provider_factory: Callable[[str], DatabricksProfileTokenProvider] | None = None,
) -> None:
    """
    Resolve Databricks profiles into rewrite rules + a placeholder cfg.

    For each profile the parent resolves the workspace host, mints one
    ``oa_cred_*`` placeholder, and adds a refreshing bearer rewrite rule
    bound to that host. A ``.databrickscfg`` naming every profile with its
    placeholder token is materialized into the sandbox. Reaching the
    workspace still requires the operator to list its host in
    ``egress_rules`` — the same as every other credential-proxy type.

    :param spec: The parsed Databricks proxy policy.
    :param runtime: The runtime being assembled (mutated in place).
    :param provider_factory: Test seam building a provider per profile.
    :raises OmnigentError: If a profile can't be resolved or two profiles
        resolve to the same workspace host (they'd collide in the proxy's
        host-keyed rewrite table).
    """
    factory = provider_factory or DatabricksProfileTokenProvider
    sections: list[str] = []
    seen_hosts: dict[str, str] = {}
    for binding in spec.profiles:
        provider = factory(binding.profile)
        host = provider.hostname
        if host in seen_hosts:
            raise OmnigentError(
                f"Databricks profiles {seen_hosts[host]!r} and "
                f"{binding.profile!r} both resolve to workspace host {host!r}; "
                "the credential proxy binds one credential per host. Proxy only "
                "one profile per workspace.",
                code=ErrorCode.INVALID_INPUT,
            )
        seen_hosts[host] = binding.profile
        synthetic = f"{SYNTHETIC_CREDENTIAL_PREFIX}{secrets.token_urlsafe(24)}"
        runtime.rewrites.append(
            CredentialRewriteRule(
                host=host,
                scheme="bearer",
                secret_provider=provider.resolve,
                synthetic=synthetic,
            )
        )
        sections.append(
            f"[{binding.profile}]\nhost = {provider.workspace_url}\ntoken = {synthetic}\n"
        )
    runtime.sandbox_files.append(
        MaterializedFile(
            name="databrickscfg",
            content="\n".join(sections),
            mode=0o600,
            env_var=spec.config_env,
        )
    )
    if spec.default is not None:
        runtime.helper_env_updates["DATABRICKS_CONFIG_PROFILE"] = spec.default


__all__ = [
    "SYNTHETIC_CREDENTIAL_PREFIX",
    "CredentialProxyRuntime",
    "CredentialRewriteRule",
    "CredentialSourceUnavailable",
    "DatabricksProfileTokenProvider",
    "MaterializedFile",
    "MtlsContextProvider",
    "MtlsIdentityRule",
    "RefreshingSecretProvider",
    "prepare_credential_proxy_runtime",
]
