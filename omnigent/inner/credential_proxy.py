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
import json
import os
import secrets
import shlex
import shutil
import socket
import stat
import subprocess
import threading
import time
from collections.abc import Buffer, Callable, Mapping
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.inner.datamodel import (
    CredentialProxySpec,
    CredentialSourceSpec,
    DatabricksProxySpec,
)
from omnigent.inner.sandbox import SandboxPolicy, protect_credential_source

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
# SDK auth fields plus selectors read by the CLIs and libraries the SDK delegates to.
_DATABRICKS_AMBIENT_AUTH_ENV = frozenset(
    {
        "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
        "ACTIONS_ID_TOKEN_REQUEST_URL",
        "ARM_CLIENT_ID",
        "ARM_CLIENT_SECRET",
        "ARM_ENVIRONMENT",
        "ARM_TENANT_ID",
        "ARM_USE_MSI",
        "AZURE_CONFIG_DIR",
        "CLOUDSDK_CONFIG",
        "DATABRICKS_ACCOUNT_ID",
        "DATABRICKS_AUTH_TYPE",
        "DATABRICKS_AZURE_RESOURCE_ID",
        "DATABRICKS_CLI_PATH",
        "DATABRICKS_CLIENT_ID",
        "DATABRICKS_CLIENT_SECRET",
        "DATABRICKS_CLOUD",
        "DATABRICKS_CONFIG_FILE",
        "DATABRICKS_CONFIG_PROFILE",
        "DATABRICKS_DISCOVERY_URL",
        "DATABRICKS_DEBUG_HEADERS",
        "DATABRICKS_GOOGLE_SERVICE_ACCOUNT",
        "DATABRICKS_GROUP_ID",
        "DATABRICKS_HOST",
        "DATABRICKS_METADATA_SERVICE_URL",
        "DATABRICKS_MODEL_SERVING_HOST_URL",
        "DB_MODEL_SERVING_HOST_URL",
        "DATABRICKS_OIDC_TOKEN",
        "DATABRICKS_OIDC_TOKEN_ENV",
        "DATABRICKS_OIDC_TOKEN_FILE",
        "DATABRICKS_OIDC_TOKEN_FILEPATH",
        "DATABRICKS_PASSWORD",
        "DATABRICKS_TOKEN",
        "DATABRICKS_TOKEN_AUDIENCE",
        "DATABRICKS_USERNAME",
        "DATABRICKS_WORKSPACE_ID",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GOOGLE_CREDENTIALS",
        "IS_IN_DATABRICKS_MODEL_SERVING_ENV",
        "IS_IN_DB_MODEL_SERVING_ENV",
        "SERVING_CREDENTIALS_DIR",
        "SYSTEM_ACCESSTOKEN",
    }
)


def _databricks_ambient_overrides(profile: str) -> list[str]:
    return sorted(
        name
        for name in _DATABRICKS_AMBIENT_AUTH_ENV
        if os.environ.get(name)
        and not (name == "DATABRICKS_CONFIG_PROFILE" and os.environ[name] == profile)
    )


class CredentialSourceUnavailable(ValueError):
    """A credential source could not supply the requested token."""

    def __init__(self, message: str, *, operator_hint: str | None = None) -> None:
        super().__init__(message)
        self.operator_hint = operator_hint


def _https_origin_key(value: str) -> tuple[str, str, int]:
    """Return a canonical HTTPS origin key, rejecting non-origin URLs."""
    parsed = urlsplit(value)
    try:
        # An explicit ``:0`` must not collapse into the default HTTPS port.
        port = 443 if parsed.port is None else parsed.port
    except ValueError as error:
        raise ValueError("Databricks workspace host has an invalid port") from error
    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or port != 443
        or parsed.username is not None
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Databricks workspace host must be an HTTPS origin")
    return ("https", parsed.hostname.lower(), 443)


# ELF, Mach-O (thin and universal), and PE headers. Scripts are rejected because
# their interpreter is resolved at exec time and can sit outside these checks.
_NATIVE_EXECUTABLE_MAGIC = (
    b"\x7fELF",
    b"\xfe\xed\xfa\xce",
    b"\xfe\xed\xfa\xcf",
    b"\xce\xfa\xed\xfe",
    b"\xcf\xfa\xed\xfe",
    b"\xca\xfe\xba\xbe",
    b"MZ",
)

# Methods whose credentials live only in the profile file or the Databricks CLI
# cache, both of which the managed sandbox keeps unreachable.
_MANAGED_DATABRICKS_AUTH_TYPES = frozenset({"pat", "oauth-m2m", "databricks-cli"})


def _trusted_databricks_cli(
    configured: str | None, sandbox: SandboxPolicy | None
) -> tuple[Path, tuple[int, ...]]:
    """Resolve the Databricks CLI the parent will run and reject replaceable paths.

    The CLI runs outside containment with the real credentials, so neither the
    executable nor any path leading to it may be writable through the sandbox.
    """
    from .model_auth import _validate_auth_executable_path
    from .sandbox import (
        _launcher_path_variants,
        _validate_launcher_write_grants,
        _validate_trusted_hardlink_aliases,
    )

    untrusted = (
        "The Databricks CLI must be a trusted executable outside sandbox-writable paths; "
        "install it outside the workspace and sandbox grants."
    )
    if sandbox is None or not sandbox.active:
        raise OmnigentError(
            "Databricks CLI profiles require an active sandbox policy.",
            code=ErrorCode.INVALID_INPUT,
        )
    name = configured or "databricks"
    candidate = name if "/" in name else shutil.which(name)
    if candidate is None or not Path(candidate).expanduser().is_absolute():
        raise OmnigentError(untrusted, code=ErrorCode.INVALID_INPUT)
    try:
        executable = _validate_auth_executable_path(Path(candidate).expanduser())
        entries = _launcher_path_variants(executable.path) | _launcher_path_variants(
            Path(candidate).expanduser()
        )
        _validate_launcher_write_grants(sandbox, entries, set())
        _validate_trusted_hardlink_aliases(sandbox, entries, set())
        with executable.path.open("rb") as binary:
            header = binary.read(4)
    except OSError:
        raise OmnigentError(untrusted, code=ErrorCode.INVALID_INPUT) from None
    if not header.startswith(_NATIVE_EXECUTABLE_MAGIC):
        raise OmnigentError(
            "The Databricks CLI must be the native `databricks` executable, not a script "
            "or wrapper.",
            code=ErrorCode.INVALID_INPUT,
        )
    return executable.path, _file_signature(executable.path)


def _file_signature(path: Path) -> tuple[int, ...]:
    # Inode numbers are reused after deletion, so timestamps and size also count.
    info = path.stat()
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _run_bounded_cli_token_command(cmd: list[str]) -> bytes:
    """Run a CLI token command with a deadline, killing and reaping it on timeout.

    CLI errors are summarized because the SDK's message embeds the command output.
    """
    from databricks.sdk import credentials_provider

    try:
        completed = credentials_provider._run_subprocess(
            cmd, capture_output=True, check=True, timeout=_COMMAND_SOURCE_TIMEOUT_SECONDS
        )
    except subprocess.TimeoutExpired:
        raise OSError("Databricks CLI token command timed out") from None
    except subprocess.CalledProcessError:
        raise OSError("Databricks CLI token command failed") from None
    return completed.stdout


def _bounded_databricks_cli_token_source(pinned_config: Any) -> Any:
    """Build the SDK CLI token source with a deadline on its token subprocess.

    The SDK runs ``databricks auth token`` with no timeout, so a hung CLI would
    otherwise hold the provider lock and every waiting request indefinitely.
    """
    from databricks.sdk import oauth
    from databricks.sdk.credentials_provider import DatabricksCliTokenSource

    class BoundedCliTokenSource(DatabricksCliTokenSource):
        def _exec_cli_command(self, cmd: list[str]) -> oauth.Token:
            try:
                result = json.loads(_run_bounded_cli_token_command(cmd).decode())
                return oauth.Token(
                    access_token=result[self._access_token_field],
                    token_type=result[self._token_type_field],
                    expiry=self._parse_expiry(result[self._expiry_field]),
                )
            except (KeyError, TypeError, ValueError):
                raise ValueError("cannot unmarshal Databricks CLI token result") from None

    return BoundedCliTokenSource(pinned_config)


def _profile_pinned_authenticate(
    profile: str, cli: tuple[Path, tuple[int, ...]] | None = None
) -> Callable[[object], str]:
    """Mint SDK tokens, keeping Databricks CLI acquisition pinned to *profile*.

    :param cli: Validated CLI path and file signature, required for ``databricks-cli``.
    """
    cli_source: Any = None

    def authenticate(config: object) -> str:
        nonlocal cli_source
        if getattr(config, "auth_type", None) != "databricks-cli":
            return _databricks_authenticate(config)
        if cli is None:
            raise OmnigentError(
                "Databricks CLI authentication requires a validated CLI.",
                code=ErrorCode.INVALID_INPUT,
            )
        cli_path, signature = cli
        if _file_signature(cli_path) != signature:
            raise PermissionError("trusted Databricks CLI changed after validation")
        if cli_source is None:
            # Omit host so CLIs without profile support cannot select another same-host profile.
            pinned_config: Any = SimpleNamespace(
                databricks_cli_path=str(cli_path),
                profile=profile,
                host=None,
                scopes=getattr(config, "scopes", None),
                get_scopes=getattr(config, "get_scopes", lambda: None),
                disable_async_token_refresh=True,
            )
            cli_source = _bounded_databricks_cli_token_source(pinned_config)
        token = cli_source.token()
        # The CLI can return a stale cached token; never forward an expired one.
        if str(token.token_type).lower() != "bearer" or not token.valid:
            raise OmnigentError(
                "Databricks CLI returned an expired or non-Bearer token.",
                code=ErrorCode.INVALID_INPUT,
            )
        return str(token.access_token)

    return authenticate


def _managed_profile_auth_type(section: Mapping[str, str]) -> str:
    """Return the one SDK strategy a profile selects, mirroring SDK precedence."""
    if section.get("auth_type"):
        return section["auth_type"]
    if section.get("token"):
        return "pat"
    if section.get("client_id") and section.get("client_secret"):
        return "oauth-m2m"
    return "databricks-cli"


def _read_managed_profile(profile: str) -> Mapping[str, str]:
    """Read *profile* without SDK authentication; parser errors can echo secrets."""
    import configparser

    from omnigent.inner.databricks_executor import _databrickscfg_path

    # Like the SDK, treat [DEFAULT] as an ordinary profile that named profiles
    # do not inherit from.
    parser = configparser.ConfigParser(
        interpolation=None, default_section="\x00omnigent-no-default-section"
    )
    try:
        parser.read(_databrickscfg_path())
    except (configparser.Error, OSError, UnicodeError):
        parser = None
    if parser is None or not parser.has_section(profile):
        raise OmnigentError(
            f"Cannot load Databricks profile {profile!r}. Check that the profile file is "
            f"valid, or run `databricks auth login --profile {shlex.quote(profile)}` and retry.",
            code=ErrorCode.INVALID_INPUT,
        )
    return dict(parser[profile])


def _managed_databricks_profile_secret(
    profile: str, workspace_host: str, *, sandbox: SandboxPolicy | None = None
) -> Callable[[], str]:
    """
    Bind the managed Codex gateway token to one profile and workspace.

    The SDK reads process-global environment variables, so ambient selectors are
    rejected at startup and before every refresh. Failures never echo SDK text,
    which can include credential-file lines.

    :param profile: Host-selected ``~/.databrickscfg`` profile.
    :param workspace_host: HTTPS origin the profile must resolve to.
    :param sandbox: Worker sandbox policy; a CLI it can write to is rejected.
    :returns: A resolver raising :class:`CredentialSourceUnavailable` on failure.
    :raises OmnigentError: If the profile cannot be bound to the workspace.
    """
    login_hint = f"run `databricks auth login --profile {shlex.quote(profile)}` and retry."

    def ambient_override_message() -> str | None:
        overrides = _databricks_ambient_overrides(profile)
        if not overrides:
            return None
        return (
            "Databricks profile authentication rejects ambient credential overrides: "
            + ", ".join(overrides)
        )

    configured_workspace = workspace_host.rstrip("/")
    try:
        expected_origin = _https_origin_key(configured_workspace)
    except ValueError as error:
        raise OmnigentError(str(error), code=ErrorCode.INVALID_INPUT) from error

    def verify_workspace() -> None:
        # CLI-backed refresh selects by profile name, so a profile edited to
        # target another workspace would otherwise mint that workspace's token.
        try:
            current = _read_managed_profile(profile).get("host", "")
            matches = _https_origin_key(current) == expected_origin
        except (OmnigentError, ValueError):
            matches = False
        if not matches:
            raise CredentialSourceUnavailable(
                "Credential source unavailable",
                operator_hint=(
                    f"Databricks profile {profile!r} no longer targets configured workspace "
                    f"{configured_workspace!r}; restore the profile or update the provider "
                    "and retry."
                ),
            )

    if (message := ambient_override_message()) is not None:
        raise OmnigentError(message, code=ErrorCode.INVALID_INPUT)
    # SDK config construction authenticates immediately, so the workspace and
    # strategy are validated from the profile file before any SDK call.
    section = _read_managed_profile(profile)
    try:
        profile_matches = _https_origin_key(section.get("host", "")) == expected_origin
    except ValueError:
        profile_matches = False
    if not profile_matches:
        raise OmnigentError(
            f"Databricks profile {profile!r} does not target configured workspace "
            f"{configured_workspace!r}.",
            code=ErrorCode.INVALID_INPUT,
        )
    auth_type = _managed_profile_auth_type(section)
    if auth_type not in _MANAGED_DATABRICKS_AUTH_TYPES:
        raise OmnigentError(
            f"Databricks profile {profile!r} uses {auth_type!r} authentication; managed "
            "gateway auth supports only "
            + ", ".join(sorted(_MANAGED_DATABRICKS_AUTH_TYPES))
            + " profiles.",
            code=ErrorCode.INVALID_INPUT,
        )
    cli = None
    if auth_type == "databricks-cli":
        # Validate before the SDK runs any CLI subprocess, including its version probe.
        cli = _trusted_databricks_cli(section.get("databricks_cli_path"), sandbox)
        # The SDK's own CLI strategy can fall back to host-only selection, so
        # CLI profiles skip SDK config and mint only through the pinned path.
        cli_config = SimpleNamespace(
            host=section["host"], workspace_id=section.get("workspace_id"), auth_type=auth_type
        )
        config_factory: Callable[[str], object] = lambda _profile: cli_config  # noqa: E731
    else:
        config_factory = partial(_databricks_config, auth_type=auth_type)
    try:
        provider = DatabricksProfileTokenProvider(
            profile,
            # The SDK token sources track expiry; an outer cache could replay an
            # expired bearer, so they decide validity on every request.
            refresh_interval=0.0,
            config_factory=config_factory,
            authenticate=_profile_pinned_authenticate(profile, cli),
            verify_refresh=verify_workspace,
        )
    except OmnigentError:
        raise OmnigentError(
            f"Cannot load Databricks profile {profile!r}. Check that the Databricks SDK is "
            f"installed and the profile file is valid, or {login_hint}",
            code=ErrorCode.INVALID_INPUT,
        ) from None
    try:
        workspace_matches = _https_origin_key(provider.workspace_url) == expected_origin
    except ValueError as error:
        raise OmnigentError(str(error), code=ErrorCode.INVALID_INPUT) from error
    if not workspace_matches:
        raise OmnigentError(
            f"Databricks profile {profile!r} resolves to {provider.workspace_url!r}, "
            f"not configured workspace {configured_workspace!r}.",
            code=ErrorCode.INVALID_INPUT,
        )
    if provider.auth_type not in _MANAGED_DATABRICKS_AUTH_TYPES:
        raise OmnigentError(
            f"Databricks profile {profile!r} uses {provider.auth_type or 'unknown'!r} "
            "authentication; managed gateway auth supports only "
            + ", ".join(sorted(_MANAGED_DATABRICKS_AUTH_TYPES))
            + " profiles.",
            code=ErrorCode.INVALID_INPUT,
        )

    def resolve() -> str:
        if (message := ambient_override_message()) is not None:
            raise CredentialSourceUnavailable(
                "Credential source unavailable", operator_hint=f"{message}; unset them and retry."
            )
        try:
            return provider.resolve()
        except CredentialSourceUnavailable:
            raise
        except Exception as error:
            raise CredentialSourceUnavailable(
                "Credential source unavailable",
                operator_hint=(
                    f"Databricks profile {profile!r} could not refresh authentication; "
                    + login_hint
                ),
            ) from error

    return resolve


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
            except CredentialSourceUnavailable:
                # The egress proxy keeps this detail out of worker responses.
                raise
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
    """

    helper_env_updates: dict[str, str] = field(default_factory=dict)
    rewrites: list[CredentialRewriteRule] = field(default_factory=list)
    sandbox_files: list[MaterializedFile] = field(default_factory=list)


def prepare_credential_proxy_runtime(
    spec: CredentialProxySpec | None,
    *,
    parent_env: dict[str, str],
    sandbox: SandboxPolicy | None = None,
    cwd: Path | None = None,
    allow_managed_codex_gateway: bool = False,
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
    :param allow_managed_codex_gateway: Permit the host-created Databricks profile
        source reserved for the locked Codex gateway path.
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
        if entry.source.kind == "databricks_profile":
            source = entry.source
            if (
                not allow_managed_codex_gateway
                or entry.scheme != "bearer"
                or entry.inject_env != [CODEX_GATEWAY_TOKEN_ENV]
            ):
                raise ValueError(
                    "databricks_profile sources are reserved for the managed Codex gateway"
                )
            if not source.databricks_profile or not source.workspace_host:
                raise ValueError(
                    "credential_proxy databricks_profile source requires profile and "
                    "workspace_host"
                )
            secret_provider = _managed_databricks_profile_secret(
                source.databricks_profile, source.workspace_host, sandbox=sandbox
            )
            real_secret = None
        elif entry.source.refresh_interval_seconds is not None:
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
        verify_refresh: Callable[[], None] | None = None,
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
        :param verify_refresh: Called after each mint and before caching; raising
            discards the new token.
        :raises OmnigentError: If the SDK is unavailable or the profile has
            no ``host``.
        """
        self.profile = profile
        self._refresh_interval = refresh_interval
        self._verify_refresh = verify_refresh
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
        self.auth_type = str(getattr(self._config, "auth_type", "") or "") or None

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
            if self._verify_refresh is not None:
                self._verify_refresh()
            self._token = token
            self._next_refresh = now + self._refresh_interval
            return token


def _databricks_config(profile: str, *, auth_type: str | None = None) -> object:
    """
    Build a ``databricks.sdk.config.Config`` for *profile* (SDK required).

    :param profile: The ``~/.databrickscfg`` profile name.
    :param auth_type: Restrict SDK initialization to this one strategy.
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
        return Config(profile=profile, auth_type=auth_type)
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
    "RefreshingSecretProvider",
    "prepare_credential_proxy_runtime",
]
