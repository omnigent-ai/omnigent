"""DatabricksExecutor: real LLM execution via the Databricks FM API.

Uses the OpenAI-compatible chat completions API served by Databricks
Model Serving.  Works with any model hosted on the serving endpoint
(Claude, Llama, DBRX, etc.).

Environment:
    DATABRICKS_CONFIG_PROFILE – optional Databricks profile selector
    ~/.databrickscfg          – host + token profile for Databricks access
    (or)
    OPENAI_API_KEY + OPENAI_BASE_URL – direct override for any OpenAI-compatible
                                        endpoint (useful for local dev / testing)
"""

from __future__ import annotations

import asyncio
import configparser
import datetime as dt
import enum
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import time
from collections.abc import AsyncIterator, Generator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol, TypeAlias
from urllib.parse import urlsplit, urlunsplit

import httpx

from omnigent.util.threaded_auth import ThreadedAuth

if TYPE_CHECKING:
    import configparser
    from pathlib import Path

    from openai import OpenAI, Stream
    from openai.types.chat import ChatCompletionChunk

from .async_utils import run_sync_on_thread
from .executor import (
    Executor,
    ExecutorConfig,
    ExecutorError,
    ExecutorEvent,
    Message,
    TextChunk,
    ToolCallRequest,
    ToolSpec,
    TurnComplete,
    iterate_blocking_stream,
)

logger = logging.getLogger(__name__)


# OpenAI chat.completions.create(**kwargs) builds up a heterogeneous
# request body dynamically from cfg.extra; the SDK accepts many typed
# parameters but the splat site needs an open dict.
OpenAIKwargs: TypeAlias = dict[str, Any]  # type: ignore[explicit-any]

_API_CALL_TIMEOUT_SECONDS = 30.0
_STREAM_IDLE_TIMEOUT_SECONDS = 60.0
_CLI_TOKEN_REFRESH_MARGIN_SECONDS = 90.0
_CLI_TOKEN_DEFAULT_TTL_SECONDS = 50 * 60.0

_SESSION_ONLY_EXECUTOR_EXTRA_KEYS = {
    "new_user_messages_flushed",
    "stepwise_internal_turns",
}


@dataclass
class _DatabricksSessionState:
    active_stream: Stream[ChatCompletionChunk] | None = None
    interrupt_requested: bool = False


@dataclass(frozen=True)
class DatabricksCredentials:
    """Resolved Databricks workspace credentials.

    ``host`` is the workspace URL; ``token`` is a bearer usable as
    ``Authorization: Bearer <token>``. Callers that receive an instance
    can rely on both fields being non-empty — the credential readers
    return ``None`` when nothing is configured rather than a sentinel
    object with empty strings.
    """

    host: str
    token: str


def _read_databrickscfg(profile: str | None = None) -> DatabricksCredentials | None:
    """
    Resolve Databricks ``(host, bearer_token)`` for *profile* using the
    databricks-sdk's unified credential resolver.

    The SDK supports every ``auth_type`` shipped in ``~/.databrickscfg``
    (``pat``, ``databricks-cli`` / OAuth-U2M, service-principal OAuth,
    Azure CLI, env-OIDC, metadata-service, etc.) and always returns a
    freshly-minted bearer — critically, for OAuth profiles it mints a
    new access token rather than returning the stale ``token`` field
    that the CLI may have left behind. Prior to this fix, the function
    read the ``token`` field directly, which silently broke
    ``auth_type: databricks-cli`` profiles (every Databricks-backed
    harness returned HTTP 403).

    :param profile: Databricks config profile name. When ``None``, the SDK
        itself honors the standard resolution order
        (``DATABRICKS_CONFIG_PROFILE`` env var, then the ``DEFAULT``
        section). Example values: ``None``, ``"DEFAULT"``, ``"<your-profile>"``.
        When a named profile is given but cannot be found on the current
        machine (e.g. the spec was authored locally with ``profile: myprofile``
        but now runs on a Databricks App container with no
        ``~/.databrickscfg``), the function falls back to the ambient
        credential chain (``DATABRICKS_HOST`` + ``DATABRICKS_TOKEN`` env
        vars, metadata-service OIDC, etc.) before giving up.
    :returns: :class:`DatabricksCredentials` with ``host`` (workspace URL,
        e.g. ``"https://example.databricks.com"``) and
        ``token`` (bearer usable as ``Authorization: Bearer <token>``),
        or ``None`` when no credentials are configured.

    :raises: Never. SDK-level failures are swallowed and fall back to
        the legacy file-reading path (``_read_databrickscfg_file_fallback``)
        so exotic setups that predate the SDK's support matrix continue
        to work for plain-PAT configurations.

    .. note::

       Executors that need per-request token refresh should use
       :func:`_resolve_databricks_auth` instead, which returns an
       httpx Auth callback backed by ``Config.authenticate()``.
       This function still returns a static snapshot and is used
       by non-executor callers that only need a one-shot credential
       check.
    """
    if not _ambient_databricks_config_present():
        # Importing the SDK costs about a second; skip it when it has nothing to resolve.
        return None
    try:
        from databricks.sdk.config import Config
    except ImportError:
        # databricks-sdk should always be present (pinned in pyproject.toml),
        # but if it isn't we gracefully degrade to file reading.
        return _read_databrickscfg_file_fallback(profile)

    # ``None`` means "let the SDK decide" (env var / DEFAULT section).
    sdk_profile = profile or os.environ.get("DATABRICKS_CONFIG_PROFILE")
    try:
        cfg = Config(profile=sdk_profile)
        headers = cfg.authenticate()
    except (configparser.Error, UnicodeError):
        # Ambient credential probes must not expose malformed profile contents.
        return None
    except ValueError as profile_exc:
        # Config raises ValueError for missing profiles, credentials, and
        # unsupported auth types. Anything else (e.g. network errors
        # fetching OAuth tokens) should propagate.
        logger.debug(
            "databricks-sdk credential resolution failed for profile %r: %s",
            sdk_profile,
            profile_exc,
        )
        if sdk_profile is not None:
            # Profile not found; fall back to ambient credentials
            # (env vars, OIDC) so the spec works on App servers too.
            logger.debug(
                "profile %r not found; trying ambient Databricks credentials", sdk_profile
            )
            try:
                cfg = Config()
                headers = cfg.authenticate()
            except (configparser.Error, UnicodeError):
                return None
            except ValueError:
                return _read_databrickscfg_file_fallback(profile)
        else:
            return _read_databrickscfg_file_fallback(profile)

    host = cfg.host
    auth = headers.get("Authorization")
    if not host or not auth or not auth.startswith("Bearer "):
        # Non-Bearer auth schemes (e.g. Basic) or missing host/auth are
        # treated as unresolved. None of our harnesses support non-Bearer
        # today.
        return None
    return DatabricksCredentials(host=host, token=auth.removeprefix("Bearer "))


# Model Serving containers authenticate through these, with no config file.
_MODEL_SERVING_ENV_VARS = frozenset(
    {
        "IS_IN_DB_MODEL_SERVING_ENV",
        "IS_IN_DATABRICKS_MODEL_SERVING_ENV",
        "DB_MODEL_SERVING_HOST_URL",
    }
)


def _ambient_databricks_config_present() -> bool:
    """Return whether the SDK has any source to resolve a workspace from.

    The SDK learns a workspace host only from the config file, a
    ``DATABRICKS_*`` environment variable (including the runtime's own), or
    the Model Serving environment, so with none it cannot resolve credentials.

    :returns: ``True`` when the config file exists or such a variable is set.
    """
    if any(
        value and (name.startswith("DATABRICKS_") or name in _MODEL_SERVING_ENV_VARS)
        for name, value in os.environ.items()
    ):
        return True
    try:
        return _databrickscfg_path().exists()
    except (OSError, RuntimeError):
        # An unresolvable home directory: let the SDK report it.
        return True


def _read_databrickscfg_file_fallback(profile: str | None = None) -> DatabricksCredentials | None:
    """
    Legacy fallback: read ``host`` and ``token`` directly from
    ``~/.databrickscfg``.

    Only used when the databricks-sdk cannot initialize a ``Config``
    for the requested profile (see :func:`_read_databrickscfg`). This
    preserves backward compatibility for plain-PAT setups whose
    config files the SDK rejects for unrelated reasons.

    Profile resolution order:
      1. Explicit *profile* argument
      2. ``DATABRICKS_CONFIG_PROFILE`` env var
      3. ``DEFAULT`` section (if it has both host and token)
      4. First section that has both host and token

    :param profile: Databricks config profile name, or ``None`` for the
        default resolution order. Example: ``"DEFAULT"``.
    :returns: :class:`DatabricksCredentials` with both fields populated,
        or ``None`` when the file is absent or no matching section has
        both fields.
    """
    import configparser

    cfg_path = _databrickscfg_path()
    if not cfg_path.exists():
        return None

    config = configparser.ConfigParser()
    try:
        config.read(cfg_path)
    except (configparser.Error, UnicodeError):
        return None

    resolved_profile = profile or os.environ.get("DATABRICKS_CONFIG_PROFILE")
    if resolved_profile and resolved_profile in config:
        host = config[resolved_profile].get("host")
        token = config[resolved_profile].get("token")
        if host and token:
            return DatabricksCredentials(host=host, token=token)

    # Try DEFAULT section
    default = config.defaults()
    default_host = default.get("host")
    default_token = default.get("token")
    if default_host and default_token:
        return DatabricksCredentials(host=default_host, token=default_token)

    # Try first section with both host and token
    for section in config.sections():
        host = config[section].get("host")
        token = config[section].get("token")
        if host and token:
            logger.info("Using Databricks profile [%s] from ~/.databrickscfg", section)
            return DatabricksCredentials(host=host, token=token)

    return None


def _databricks_sdk_token_command(host: str, profile: str | None) -> str:
    """Auth-command fallback that mints a bearer via the databricks-sdk.

    ``databricks auth token`` (the mint in :func:`databricks_bearer_token_command`)
    supports U2M only, so an OAuth **M2M** / service-principal profile — an agent
    authenticating as a workload identity, e.g. on a self-hosted Fargate host —
    yields no CLI token and the gateway request fails. The
    :mod:`omnigent.inner.databricks_token` entrypoint resolves the bearer through
    the databricks-sdk's unified ``Config.authenticate()``, which does the
    client-credentials exchange (and also covers env / file OIDC and a static
    PAT), so it reuses the SDK rather than reimplementing any OAuth. Runs only
    after the CLI mint (and, for the connect profile, the broker) yield nothing.

    ``--host`` is always passed (the gateway's workspace) so the entrypoint can
    fail closed when a named profile resolves to a *different* workspace; a named
    ``--profile`` is added on top and pins identity to that section.

    :param host: Databricks workspace host, e.g.
        ``"https://example.databricks.com"``.
    :param profile: ``~/.databrickscfg`` profile name, or ``None`` to select by
        host (env / OIDC service-principal credentials against that workspace).
    :returns: Shell command that prints a bearer token on stdout, or nothing.
    """
    args = f"--host {shlex.quote(host.rstrip('/'))}"
    if profile:
        args += f" --profile {shlex.quote(profile)}"
    return f"python3 -m omnigent.inner.databricks_token {args}"


def _sh_double_quote(value: str) -> str:
    """Quote *value* as one literal POSIX-shell double-quoted word.

    ``json.dumps`` quoting leaves ``$(...)``, backticks and ``$VAR`` live inside
    the double quotes, so a profile name or host reaching ``sh -c`` could run
    commands. Backslash-escaping ``\\``, ``"``, ``$`` and the backtick keeps the
    word literal while leaving ordinary names (``"oss"``) unchanged.

    :param value: A profile name or workspace host, e.g. ``"oss"``.
    :returns: The double-quoted word, e.g. ``'"oss"'``.
    """
    return '"' + re.sub(r'(["\\$`])', r"\\\1", value) + '"'


def databricks_bearer_token_command(
    host: str,
    profile: str | None = None,
    fallback_command: str | None = None,
) -> str:
    """Build the shell command a harness runs to mint a workspace bearer token.

    The one definition of the generated helper, so the claude and codex
    harnesses cannot drift apart on which profile they authenticate as or how
    they handle a refresh failure.

    **Profile selection.** ``--profile`` when the caller names one, ``--host``
    only as the fallback. Two profiles can share a host, and ``databricks auth
    token --host`` then fails ("Use --profile to specify which profile") →
    empty token → 401. Host lookup is also how a pane and the server end up
    authenticating as *different* profiles for the same workspace, one of them
    re-authed and the other not.

    **Refresh.** ``--force-refresh`` is attempted first: it renews a still-valid
    cached token, which is what keeps a long gateway session from hitting a
    mid-session 401. But it *fails* when the refresh token itself has gone
    stale, and unconditionally forcing turned a perfectly usable cached access
    token into a hard auth failure. So the forced attempt is speculative — its
    output is captured and its stderr dropped — and an empty result falls back
    to plain ``auth token``, which serves the cached token and renews it only
    when it is near expiry. The fallback keeps its stderr so a genuine auth
    failure is still visible. ``--force-refresh`` only exists in Databricks CLI
    >= v0.296.0, so it stays behind the ``--help`` capability probe.

    **Fallbacks.** After the CLI mint, empty-token fallbacks run in order. A
    caller-supplied command (the one ucode recorded, pinned to the named
    profile) or the managed-connect broker runs first. The databricks-sdk mint
    (:func:`_databricks_sdk_token_command`) is always appended last, so an M2M /
    service-principal (or OIDC / PAT) profile the U2M CLI can't mint still
    resolves — for every harness, including one that passed its own
    ``fallback_command``.

    **Ambient bearer.** Prefer the configured profile because
    ``DATABRICKS_BEARER`` may be stale. Bound and silence that mint attempt so
    a profile without usable OAuth state quickly falls back to the bearer,
    preserving deliberately injected credentials in mint-less environments.

    :param host: Databricks workspace host, e.g.
        ``"https://example.databricks.com"``.
    :param profile: ``~/.databrickscfg`` profile name, e.g. ``"oss"``, or
        ``None`` to select the workspace by host.
    :param fallback_command: Shell command printing a bearer token on stdout,
        run (before the databricks-sdk mint) when the profile above yields an
        empty token.
    :returns: Shell command that prints a bearer token on stdout.
    """
    # Fallbacks tried in order after the CLI mint, each only while the token is
    # still empty. A caller-supplied command or the managed-connect broker runs
    # first; the databricks-sdk mint is always the last resort so an M2M / OIDC /
    # PAT profile the U2M CLI can't mint still resolves — for every harness.
    fallbacks: list[str] = []
    if fallback_command is not None:
        fallbacks.append(fallback_command)
    else:
        # In a managed connect sandbox the owner's workspace profile is host-only
        # (its bearer lives in the credential broker, not on disk), so
        # ``databricks auth token`` finds no OAuth cache. Default ONLY that
        # connect profile to the broker fetch. Gate on the profile, not the host:
        # a *different* credential-less profile sharing the connected workspace
        # host must not silently mint as the owner (distinct profiles on one host
        # can be different users / service principals).
        from omnigent.host.databricks_credential import HOST_DATABRICKS_PROFILE

        if profile == HOST_DATABRICKS_PROFILE:
            try:
                from omnigent.host.databricks_credential import broker_token_command

                broker = broker_token_command(host)
            except Exception as exc:  # noqa: BLE001 - best-effort; no sidecar ⇒ no broker.
                logger.info("databricks bearer: broker fallback lookup failed: %r", exc)
                broker = None
            if broker is not None:
                fallbacks.append(broker)
    fallbacks.append(_databricks_sdk_token_command(host, profile))

    selector = (
        f"--profile {_sh_double_quote(profile)}"
        if profile
        else f"--host {_sh_double_quote(host.rstrip('/'))}"
    )
    mint = f"env -u DATABRICKS_CONFIG_PROFILE databricks auth token {selector}"
    fallback = "".join(
        # ``eval`` on a quoted string: a recorded command is opaque shell, and
        # inlining it bare would let its own quoting reshape this script.
        f'if [ -z "$token" ]; then token=$(eval {shlex.quote(fc)}); fi; '
        for fc in fallbacks
    )
    return (
        # An ambient bearer may be injected or stale: prefer a bounded,
        # quiet profile mint, and use the bearer only when it yields nothing.
        'if [ -n "${DATABRICKS_BEARER:-}" ]; then '
        f"token=$({mint} --timeout 15s --output json 2>/dev/null "
        "| jq -r '.access_token // empty'); "
        'if [ -z "$token" ]; then token="$DATABRICKS_BEARER"; fi; '
        'printf "%s\\n" "$token"; '
        "else token=''; "
        "if databricks auth token --help 2>&1 | grep -q force-refresh; then "
        f"token=$({mint} --force-refresh --output json 2>/dev/null "
        "| jq -r '.access_token // empty'); "
        "fi; "
        'if [ -z "$token" ]; then '
        f"token=$({mint} --output json | jq -r '.access_token // empty'); "
        "fi; "
        f"{fallback}"
        # A single CLI/OIDC blip must not empty the token: retry the plain mint once.
        'if [ -z "$token" ]; then sleep 1; '
        f"token=$({mint} --output json | jq -r '.access_token // empty'); "
        "fi; "
        'printf "%s\\n" "$token"; fi'
    )


def _read_databrickscfg_host(profile: str | None = None) -> str | None:
    """
    Read only the workspace host from the Databricks config file.

    Codex gateway launches use the cfg profile as a host selector and delegate
    bearer refresh to ``databricks auth token --profile ...`` via Codex's
    ``auth.command``. That startup path must work even when ``databricks-sdk``
    is unavailable in the runner environment, because raw
    ``auth_type=databricks-cli`` sections often have a host but no static
    token.

    Profile resolution order is intentionally narrower than
    :func:`_read_databrickscfg_file_fallback`: an explicit missing profile
    returns ``None`` instead of falling through to another profile, because
    the generated auth command will still be pinned to the explicit profile.

    :param profile: Databricks config profile name, or ``None`` to use
        ``DATABRICKS_CONFIG_PROFILE``, ``[DEFAULT]``, then the first section
        with a host.
    :returns: Workspace host URL, or ``None`` when no host can be resolved.
    """
    import configparser

    cfg_path = _databrickscfg_path()
    if not cfg_path.exists():
        return None

    config = configparser.ConfigParser()
    config.read(cfg_path)

    resolved_profile = profile or os.environ.get("DATABRICKS_CONFIG_PROFILE")
    if resolved_profile:
        if resolved_profile in config:
            host = config[resolved_profile].get("host")
            return host or None
        return None

    default_host = config.defaults().get("host")
    if default_host:
        return default_host

    for section in config.sections():
        host = config[section].get("host")
        if host:
            logger.info("Using Databricks host from profile [%s] in ~/.databrickscfg", section)
            return host

    return None


def _databricks_gateway_host(profile: str | None = None) -> str | None:
    """Resolve the gateway workspace host that matches *profile*'s minted token.

    Codex/Pi gateway launches derive the base URL from the profile host but
    mint the bearer with ``databricks auth token --profile <profile>``, which
    reads the profile section only and ignores ``DATABRICKS_HOST``. The SDK
    resolver (:func:`_read_databrickscfg`) instead lets ``DATABRICKS_HOST``
    override the profile host, so on a machine whose environment or ``DEFAULT``
    section points at a different workspace, the base URL and the token would
    target two workspaces and the gateway rejects the token ("Invalid Token").

    So for an explicit profile, read the profile section host directly
    (env-independent, same as the token) and only fall back to the SDK/ambient
    chain when the section has no host — e.g. a spec authored with a profile
    that is absent on a Databricks App container, which authenticates through
    ambient env/OIDC credentials. Without a profile there is no profile-pinned
    token to diverge from, so the SDK path (which the ``--host`` auth command
    matches) is used directly.

    :param profile: Databricks config profile name, or ``None``.
    :returns: Workspace host URL, or ``None`` when none can be resolved.
    """
    if profile is not None:
        host = _read_databrickscfg_host(profile)
        if host:
            return host
    creds = _read_databrickscfg(profile)
    if creds is not None:
        return creds.host
    return _read_databrickscfg_host(profile)


class DatabricksAuthError(OSError):
    """Raised when Databricks credential resolution or token refresh fails.

    Carries an actionable message pointing the user to
    ``databricks auth login``.
    """


class _DatabricksAuthConfig(Protocol):
    def authenticate(self) -> dict[str, str]:
        raise NotImplementedError


@dataclass(frozen=True)
class _DatabricksCliToken:
    access_token: str
    expires_at: float


@dataclass
class _DatabricksCliProfileAuthConfig:
    """Profile-pinned Databricks CLI OAuth token source."""

    profile: str
    host: str
    _cached_token: _DatabricksCliToken | None = field(default=None, init=False, repr=False)

    def authenticate(self) -> dict[str, str]:
        now = time.time()
        cached = self._cached_token
        if cached is None or cached.expires_at - now <= _CLI_TOKEN_REFRESH_MARGIN_SECONDS:
            cached = _databricks_cli_profile_token(self.profile, now=now)
            self._cached_token = cached
        return {"Authorization": f"Bearer {cached.access_token}"}


def _databricks_cli_profile_token(
    profile: str, *, now: float | None = None
) -> _DatabricksCliToken:
    """Mint a bearer token by profile, avoiding ambiguous host lookup."""
    databricks_bin = shutil.which("databricks")
    if databricks_bin is None:
        raise ValueError("databricks CLI is not installed")
    try:
        result = subprocess.run(
            [databricks_bin, "auth", "token", "--profile", profile, "--output", "json"],
            check=False,
            capture_output=True,
            text=True,
            timeout=30.0,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"databricks auth token --profile {profile} timed out") from exc
    if result.returncode != 0:
        detail = result.stderr.strip()
        raise ValueError(detail or f"databricks auth token --profile {profile} failed")
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"databricks auth token --profile {profile} returned invalid JSON"
        ) from exc
    token = payload.get("access_token") if isinstance(payload, dict) else None
    if not isinstance(token, str) or not token.strip():
        raise ValueError(f"databricks auth token --profile {profile} returned no access_token")
    return _DatabricksCliToken(
        access_token=token.strip(),
        expires_at=_databricks_cli_token_expires_at(payload, now=now),
    )


def _databricks_cli_token_expires_at(
    payload: dict[str, Any], *, now: float | None = None
) -> float:
    """Return the CLI token expiry timestamp, falling back conservatively.

    The absolute ``expiry`` is authoritative: the CLI keeps ``expires_in`` at the
    original TTL however old the cached token is, so it may only shorten the lifetime.
    """
    base = time.time() if now is None else now
    candidates: list[float] = []
    expiry = payload.get("expiry")
    if isinstance(expiry, str) and expiry:
        try:
            normalized = expiry.replace("Z", "+00:00")
            parsed = dt.datetime.fromisoformat(normalized)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=dt.UTC)
            candidates.append(parsed.timestamp())
        except ValueError:
            pass
    expires_in = payload.get("expires_in")
    if isinstance(expires_in, str):
        try:
            expires_in = float(expires_in)
        except ValueError:
            expires_in = None
    if isinstance(expires_in, (int, float)):
        candidates.append(base + max(float(expires_in), 0.0))
    return min(candidates, default=base + _CLI_TOKEN_DEFAULT_TTL_SECONDS)


class _UnknownConfigFile(enum.Enum):
    """Marks auth whose Databricks config file version was not recorded."""

    UNKNOWN = "unknown"


# ``(st_dev, st_ino, st_mtime_ns, st_size)`` of the config file, ``None`` when
# it is missing, or UNKNOWN when nobody recorded which version auth came from.
_ConfigFileVersion: TypeAlias = tuple[int, int, int, int] | _UnknownConfigFile | None


class _DatabricksBearerAuth(ThreadedAuth):
    """httpx Auth that calls ``Config.authenticate()`` on every HTTP request.

    Unlike the snapshot approach (read a token once, set ``api_key``),
    this delegates token lifecycle to the Databricks SDK. OAuth tokens
    are refreshed transparently via the SDK's refresh-token exchange,
    so sessions that run longer than the 1-hour access-token lifetime
    survive without manual intervention.

    Inspired by ``databricks-ai-bridge``'s ``BearerAuth``.

    :param config: A ``databricks.sdk.config.Config`` instance whose
        ``authenticate()`` method returns fresh ``Authorization``
        headers on every call.
    :param profile_name: Human-readable profile name for error
        messages, e.g. ``"dev"``.
    """

    def __init__(
        self,
        config: _DatabricksAuthConfig,
        profile_name: str | None = None,
        failure_message: str | None = None,
    ) -> None:
        """
        :param config: Databricks SDK ``Config`` instance.
        :param profile_name: Profile name shown in error messages.
        :param failure_message: Full replacement error message for
            auth failures, e.g. ``"Databricks authentication failed
            for workspace https://example.databricks.com. Run: ..."``.
            ``None`` builds the default profile-flavored message.
        """
        self._config = config
        self._profile_name = profile_name
        self._failure_message = failure_message
        # The config file as it was before this auth was resolved; stamped by
        # :func:`_resolve_databricks_auth`.
        self.resolved_config_file: _ConfigFileVersion = _UnknownConfigFile.UNKNOWN
        self.resolved_workspace_host: str | None = None

    @property
    def profile_name(self) -> str | None:
        return self._profile_name

    def _authenticate_headers(self) -> dict[str, str]:
        """
        Return fresh ``Authorization`` headers from the reused Config.

        Reusing the wrapped ``Config`` is what makes this cheap on repeat
        calls: the SDK serves the cached OAuth token from memory and only
        re-runs the Databricks CLI when the token nears expiry.

        :returns: Header dict from ``Config.authenticate()``, e.g.
            ``{"Authorization": "Bearer dapi..."}``.
        :raises DatabricksAuthError: When the SDK cannot mint a token
            (expired refresh token, revoked credentials, etc.).
        """
        try:
            return self._config.authenticate()
        except Exception as exc:
            if self._failure_message is not None:
                raise DatabricksAuthError(self._failure_message) from exc
            profile_flag = f" -p {self._profile_name}" if self._profile_name else ""
            raise DatabricksAuthError(
                f"Databricks authentication failed for profile {self._profile_name!r}. "
                f"Run: databricks auth login{profile_flag}"
            ) from exc

    def current_token(self) -> str | None:
        """
        Return the current bearer token, minting/refreshing via the SDK.

        Backed by :meth:`_authenticate_headers`, so callers that invoke
        this once per HTTP request pay the ~0.5s Databricks CLI shell-out
        only on the first call (and on token refresh), not every call.

        :returns: The bearer token string (no ``"Bearer "`` prefix), or
            ``None`` when the SDK returns a non-Bearer / empty
            ``Authorization`` header.
        :raises DatabricksAuthError: When the SDK cannot mint a token.
        """
        auth_value = self._authenticate_headers().get("Authorization", "")
        if auth_value.startswith("Bearer "):
            return auth_value.removeprefix("Bearer ")
        return None

    def auth_flow(
        self,
        request: httpx.Request,
    ) -> Generator[httpx.Request, httpx.Response, None]:
        """Inject a fresh ``Authorization: Bearer`` header.

        :param request: The outgoing httpx request.
        :yields: The request with the auth header set.
        :raises DatabricksAuthError: When the SDK cannot mint a
            token (expired refresh token, revoked credentials, etc.).
        """
        auth_value = self._authenticate_headers().get("Authorization", "")
        if auth_value:
            request.headers["Authorization"] = auth_value
        yield request


def _resolve_databricks_auth(
    profile: str | None = None,
    *,
    host: str | None = None,
    workspace_id: str | None = None,
) -> tuple[_DatabricksBearerAuth, str]:
    """Resolve Databricks credentials, recording the config file they came from.

    See :func:`_discover_databricks_auth` for parameters and errors. The
    returned auth's ``resolved_config_file`` is the config file version taken
    before resolving, so a rewrite that lands mid-resolution still reads as a
    change to :class:`_ReusedDatabricksTokenSource`.
    """
    config_file = _databrickscfg_fingerprint()
    auth, resolved_host = _discover_databricks_auth(profile, host=host, workspace_id=workspace_id)
    auth.resolved_config_file = config_file
    auth.resolved_workspace_host = host
    return auth, resolved_host


def _discover_databricks_auth(
    profile: str | None = None,
    *,
    host: str | None = None,
    workspace_id: str | None = None,
) -> tuple[_DatabricksBearerAuth, str]:
    """Resolve Databricks credentials and return per-request auth + host.

    Validates that authentication succeeds at call time. On success,
    returns an httpx Auth that re-authenticates on every HTTP request
    (surviving OAuth access-token expiry transparently) and the
    workspace host URL.

    :param profile: Databricks config profile name, e.g. ``"dev"``.
        ``None`` uses the SDK's default resolution order. Mutually
        exclusive with ``host``.
    :param host: Workspace host to authenticate against, e.g.
        ``"https://example.databricks.com"``. Used by the
        ``omnigent login <apps-url>`` pointer records, which name a
        workspace rather than a profile; resolution is delegated to
        :func:`_resolve_databricks_auth_for_host`. The ambient
        profile/env fallback is NOT attempted in this mode — the
        record asked for a specific workspace, so a credential miss
        fails loud.
    :param workspace_id: With ``host``, the ``?o=`` workspace the caller
        targets, e.g. ``"123"``. Profiles pinned to it are tried first (see
        :func:`_prefer_profiles_for_workspace`).
    :returns: ``(auth, host)`` — an httpx Auth for injection into
        ``httpx.Client``/``httpx.AsyncClient`` and the workspace URL,
        e.g. ``"https://example.cloud.databricks.com"``.
    :raises DatabricksAuthError: When credentials are missing or
        authentication fails.
    :raises ImportError: When the ``databricks-sdk`` package is not
        installed.
    :raises ValueError: When both ``profile`` and ``host`` are given.
    """
    if host is not None:
        if profile is not None:
            raise ValueError("_resolve_databricks_auth takes profile or host, not both")
        return _resolve_databricks_auth_for_host(host, workspace_id=workspace_id)

    profile_flag = f" -p {profile}" if profile else ""
    if not _ambient_databricks_config_present():
        # Importing the SDK costs about a second; skip it when it has nothing to resolve.
        raise DatabricksAuthError(
            f"Databricks profile {profile!r} is not authenticated. "
            f"Run: databricks auth login{profile_flag}"
        )
    try:
        from databricks.sdk.config import Config
    except ImportError as exc:
        raise ImportError(
            "The 'databricks-sdk' package is required for Databricks authentication. "
            "Install it with: pip install databricks-sdk"
        ) from exc

    sdk_profile = profile or os.environ.get("DATABRICKS_CONFIG_PROFILE")
    cfg = None

    try:
        cfg = Config(profile=sdk_profile)
        cfg.authenticate()
    except ValueError:
        if profile is None and sdk_profile is not None:
            # Profile name came from the DATABRICKS_CONFIG_PROFILE env var,
            # not from an explicit profile argument.  Fall back to the
            # ambient credential chain (OIDC, metadata service, etc.) so CI
            # environments that inject tokens via env vars but have no
            # ~/.databrickscfg still work.  Log a warning so the fallback is
            # visible rather than silent.
            #
            # When the profile was explicit (profile is not None), we do NOT
            # fall back — the user asked for a specific workspace and silently
            # using a different one violates the "Fail loud" principle.
            logger.warning(
                "Databricks profile %r (from DATABRICKS_CONFIG_PROFILE) not found "
                "in config file; falling back to ambient credential chain.",
                sdk_profile,
            )
            try:
                cfg = Config()
                cfg.authenticate()
            except ValueError:
                cfg = None
        else:
            cfg = None
    except Exception as exc:
        raise DatabricksAuthError(
            f"Databricks authentication failed for profile {profile!r}. "
            f"Run: databricks auth login{profile_flag}"
        ) from exc

    if cfg is not None and cfg.host:
        return _DatabricksBearerAuth(cfg, profile_name=profile), cfg.host

    # SDK-based resolution failed (simple PAT profile, missing auth_type,
    # etc.). Fall back to reading ~/.databrickscfg directly — static PATs
    # don't need per-request refresh.
    creds = _read_databrickscfg(profile)
    if creds is not None:
        static_cfg = type(
            "_StaticAuth",
            (),
            {
                "authenticate": lambda _self: {"Authorization": f"Bearer {creds.token}"},
            },
        )()
        return _DatabricksBearerAuth(static_cfg, profile_name=profile), creds.host

    raise DatabricksAuthError(
        f"Databricks profile {profile!r} is not authenticated. "
        f"Run: databricks auth login{profile_flag}"
    )


def _sdk_config(**kwargs: str) -> Any:  # type: ignore[explicit-any]  # SDK Config, imported lazily
    """Construct a databricks-sdk ``Config`` (test indirection point).

    The SDK probes host metadata at construction time, which makes
    offline unit tests against placeholder hosts impossible — tests
    patch this helper with a stub instead of touching the SDK module.

    :param kwargs: ``Config`` keyword arguments, e.g.
        ``profile="my-ws"`` or ``host=..., auth_type="databricks-cli"``.
    :returns: The constructed ``databricks.sdk.config.Config``.
    """
    from databricks.sdk.config import Config

    # The SDK types ``Config.__init__`` as taking a CredentialsStrategy
    # positionally; keyword config attributes are dynamically declared,
    # so the kwargs expansion is untypeable here.
    return Config(**kwargs)  # type: ignore[arg-type]


def _resolve_databricks_auth_for_host(
    host: str, *, workspace_id: str | None = None
) -> tuple[_DatabricksBearerAuth, str]:
    """Resolve per-request auth for a specific workspace host.

    Prefers a ``~/.databrickscfg`` profile pinned to *host*:
    ``databricks auth login --host <host>`` saves one, and the CLI's
    host-keyed token lookup (``databricks auth token --host``) is
    unreliable across CLI versions — it can miss a grant the login
    cached under the profile name, and some builds return a cached
    grant for a *different* workspace. A ``databricks-cli`` profile mints
    through ``databricks auth token --profile`` first; other profiles go
    through the SDK's full credential chain (OAuth refresh, PAT, …) first,
    and each falls back to the other. The host-keyed ``databricks-cli``
    lookup remains as the last resort for cfg-less setups.

    When several profiles match the host, they are tried in identity
    preference order (see :func:`_order_profiles_by_identity_preference`):
    the ``DATABRICKS_CONFIG_PROFILE`` profile first, then user (U2M)
    profiles, then M2M service-principal profiles — so a machine with
    both a user login and an SP for the same workspace authenticates
    as the person, not the service principal. Among user profiles, the
    one whose token the server last accepted for this host goes first
    (see :func:`_remember_profile`), so a stale login listed earlier is
    not retried by every new process. When *workspace_id* is given, profiles
    pinned to that workspace go ahead of the rest of their identity class
    (see :func:`_prefer_profiles_for_workspace`).

    :param host: Workspace host, e.g.
        ``"https://example.databricks.com"``.
    :param workspace_id: The ``?o=`` workspace the caller targets, e.g.
        ``"123"``, or ``None`` when the host names a single workspace.
    :returns: ``(auth, host)`` — an httpx Auth and the workspace URL.
    :raises DatabricksAuthError: When no credential source resolves
        for the host.
    """
    host_failure = (
        f"Databricks authentication failed for workspace {host}. "
        f"Run: databricks auth login --host {host}"
    )
    # One parse of ~/.databrickscfg yields the host-matching profiles, which of
    # them are service principals, and which sign in through the Databricks CLI.
    config = _read_databrickscfg_no_inheritance()
    matches, sp_sections = _databrickscfg_host_matches_and_sp_sections(host, config)
    cli_logins = {
        name
        for name in matches
        if config is not None
        and config[name].get("auth_type", "").strip().lower() == "databricks-cli"
    }
    remembered = _remembered_profiles().get(_host_match_key(host))
    # User profiles that matched the host but failed to authenticate (e.g. an
    # expired OAuth grant). Tracked so we can warn if a lower-priority service
    # principal is then selected — otherwise the host would silently register
    # under the SP again, the exact wrong-identity symptom the ordering fixes.
    failed_user_profiles: list[str] = []
    for profile_name in _prefer_profiles_for_workspace(
        _prefer_remembered_profile(
            _order_profiles_by_identity_preference(matches, sp_sections), remembered, sp_sections
        ),
        config,
        workspace_id,
        sp_sections,
    ):
        sources = ["SDK", "CLI"]
        if profile_name in cli_logins:
            # The SDK would shell out to the same CLI, and its host-keyed lookup
            # fails when several profiles share the host. Going straight to the
            # CLI also leaves the SDK (~0.7 s to import) unloaded.
            sources.reverse()
        cfg = None
        for source in sources:
            try:
                candidate = (
                    _sdk_config(profile=profile_name)
                    if source == "SDK"
                    else _DatabricksCliProfileAuthConfig(
                        profile=profile_name,
                        host=_databrickscfg_profile_host(config, profile_name) or host,
                    )
                )
                candidate.authenticate()
            except Exception:  # noqa: BLE001 — try the next source or profile
                logger.debug(
                    "profile %r matched host %s but did not authenticate via %s",
                    profile_name,
                    host,
                    source,
                )
                continue
            cfg = candidate
            break
        if cfg is None:
            if profile_name not in sp_sections:
                failed_user_profiles.append(profile_name)
            continue
        if profile_name in sp_sections and failed_user_profiles:
            logger.warning(
                "Authenticating to %s as service principal %r because "
                "your user profile(s) %s matched the host but failed to "
                "authenticate (likely an expired login). This host will "
                "register under the service principal, not you — run "
                "`databricks auth login --host %s` (or pass the right "
                "profile) to re-authenticate as yourself.",
                host,
                profile_name,
                ", ".join(repr(p) for p in failed_user_profiles),
                host,
            )
        return _DatabricksBearerAuth(cfg, profile_name=profile_name), cfg.host or host
    try:
        host_cfg = _sdk_config(host=host, auth_type="databricks-cli")
        host_cfg.authenticate()
    except Exception as exc:
        raise DatabricksAuthError(host_failure) from exc
    return _DatabricksBearerAuth(host_cfg, failure_message=host_failure), host


def _databrickscfg_path() -> Path:
    """Return the Databricks config file the SDK and CLI read.

    :returns: ``$DATABRICKS_CONFIG_FILE`` when set, else ``~/.databrickscfg``,
        with a leading ``~`` expanded as the SDK does.
    """
    from pathlib import Path

    return Path(
        os.environ.get("DATABRICKS_CONFIG_FILE") or (Path.home() / ".databrickscfg")
    ).expanduser()


def _databrickscfg_fingerprint() -> tuple[int, int, int, int] | None:
    """Identify the current version of the Databricks config file.

    Follows symlinks, so a profile linked to a file that is atomically
    replaced (a new inode) or rewritten in place (a new mtime) both register
    as a change.

    :returns: ``(st_dev, st_ino, st_mtime_ns, st_size)``, or ``None`` when the
        file is missing or unreadable.
    """
    try:
        stat = _databrickscfg_path().stat()
    except OSError:
        return None
    return (stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size)


class _ReusedDatabricksTokenSource:
    """Reuse SDK auth until a mint fails, the config changes, or the workspace changes."""

    def __init__(self, server_url: str | None = None, *, host: str | None = None) -> None:
        if server_url is not None and host is not None:
            raise ValueError("_ReusedDatabricksTokenSource takes server_url or host, not both")
        self._server_url = server_url
        self._host = host
        # Keep auth, its config version, and its workspace binding together so
        # concurrent resolutions cannot pair auth with another resolution's state.
        self._cached: tuple[_DatabricksBearerAuth, _ConfigFileVersion, str | None] | None = None
        self._failure_logged = False

    @property
    def profile_name(self) -> str | None:
        """The ``~/.databrickscfg`` profile behind the resolved auth, if any."""
        cached = self._cached
        return cached[0].profile_name if cached is not None else None

    def _workspace_host(self) -> str | None:
        """Return the explicit host or the server's current saved workspace."""
        if self._host is not None:
            return self._host
        if self._server_url:
            from omnigent.cli_auth import load_databricks_workspace_host

            return load_databricks_workspace_host(self._server_url)
        return None

    def _resolve(self) -> tuple[_DatabricksBearerAuth, _ConfigFileVersion, str | None] | None:
        """Resolve fresh SDK auth, returning ``None`` on credential failure.

        Callers proceed unauthenticated on ``None``, so the failure is logged
        here: it is otherwise the only record of why a request carried no
        bearer. Only the first failure since the last successful resolution is
        logged, since a failing source is re-resolved on every mint.

        :returns: The auth, config version, and workspace taken before resolution,
            so concurrent config rewrites or logins remain visible on the next mint.
        """
        workspace_host = self._workspace_host()
        config_file = _databrickscfg_fingerprint()
        try:
            if workspace_host is not None:
                auth = _resolve_databricks_auth(host=workspace_host)[0]
            else:
                auth = _resolve_databricks_auth()[0]
        except (DatabricksAuthError, ImportError, ValueError) as exc:
            if not self._failure_logged:
                self._failure_logged = True
                logger.info("Databricks SDK auth unavailable: %s: %s", type(exc).__name__, exc)
            return None
        self._failure_logged = False
        return auth, config_file, workspace_host

    def current_token(self) -> str | None:
        """Mint a token, resolving auth lazily and retrying once if it is stale.

        Auth is also re-resolved when the config file has changed since it was
        resolved. A PAT profile's token is read once at resolution and never
        fails to mint locally, so a profile rewritten with a rotated token
        would otherwise keep serving the old one until the server rejects it.
        """
        cached = self._cached
        if (
            cached is not None
            and self._workspace_host() == cached[2]
            and _databrickscfg_fingerprint() == cached[1]
        ):
            try:
                token = cached[0].current_token()
                if token:
                    return token
            except DatabricksAuthError:
                pass
        resolved = self._resolve()
        if resolved is None:
            if self._cached is cached:
                self._cached = None
            return None
        self._cached = resolved
        try:
            return resolved[0].current_token()
        except DatabricksAuthError:
            return None

    def adopt(self, auth: _DatabricksBearerAuth) -> None:
        """Serve tokens from *auth*, which the server has already accepted.

        *auth* keeps the config file version it was resolved from, so a file
        rewritten while the server was verifying it is still picked up on the
        next mint. Auth with no recorded version is re-resolved on that mint.

        :param auth: Auth resolved outside this source, e.g. by a recovery
            after the server refused this source's token.
        """
        self._cached = (auth, auth.resolved_config_file, auth.resolved_workspace_host)
        self._failure_logged = False


_REMEMBERED_PROFILES_FILE = "databricks_profiles.json"


def _remembered_profiles() -> dict[str, str]:
    """Return the user profile the server last accepted for each workspace host.

    :returns: Map of :func:`_host_match_key` to profile name, e.g.
        ``{"example.databricks.com": "my-ws"}``; empty when nothing is stored
        or the file is unreadable.
    """
    from omnigent.process_logging import data_dir

    try:
        stored = json.loads((data_dir() / _REMEMBERED_PROFILES_FILE).read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(stored, dict):
        return {}
    return {host: profile for host, profile in stored.items() if isinstance(profile, str)}


def _store_remembered_profiles(remembered: dict[str, str]) -> None:
    """Write the remembered profiles; best effort, since they only order the walk.

    :param remembered: Map of workspace host to profile name.
    """
    from omnigent.install_ledger import atomic_write_json
    from omnigent.process_logging import data_dir

    payload: dict[str, object] = dict(remembered)
    try:
        atomic_write_json(data_dir() / _REMEMBERED_PROFILES_FILE, payload)
    except OSError as exc:
        logger.debug("could not store remembered Databricks profiles: %s", exc)


def _remember_profile(host: str, profile: str) -> None:
    """Record *profile*, whose token the server just accepted, for *host*.

    Later processes try it before the other user profiles. Service principals
    are not recorded, so a user login for the same workspace stays first.

    :param host: Workspace host, e.g. ``"https://example.databricks.com"``.
    :param profile: The verified profile, e.g. ``"my-ws"``.
    """
    remembered = _remembered_profiles()
    key = _host_match_key(host)
    if remembered.get(key) == profile:
        return
    if profile in _databrickscfg_host_matches_and_sp_sections(host)[1]:
        return
    remembered[key] = profile
    _store_remembered_profiles(remembered)


def _forget_remembered_profile(host: str) -> None:
    """Stop preferring a profile for *host* after the server refused its token.

    :param host: Workspace host, e.g. ``"https://example.databricks.com"``.
    """
    remembered = _remembered_profiles()
    if remembered.pop(_host_match_key(host), None) is not None:
        _store_remembered_profiles(remembered)


def _prefer_remembered_profile(
    ordered: list[str], remembered: str | None, sp_sections: set[str]
) -> list[str]:
    """Move the remembered user profile ahead of the other user profiles.

    An explicit ``DATABRICKS_CONFIG_PROFILE`` stays first, and service
    principals stay behind every user profile, so the identity preference of
    :func:`_order_profiles_by_identity_preference` holds.

    :param ordered: Profiles in identity preference order.
    :param remembered: The profile that last authenticated this host, if any.
    :param sp_sections: Section names classified as service principals.
    :returns: *ordered*, with *remembered* moved up when it is a user profile.
    """
    if remembered is None or remembered not in ordered or remembered in sp_sections:
        return ordered
    env_profile = (os.environ.get("DATABRICKS_CONFIG_PROFILE") or "").strip()
    rest = [name for name in ordered if name != remembered]
    position = 1 if rest[:1] == [env_profile] else 0
    return [*rest[:position], remembered, *rest[position:]]


def _prefer_profiles_for_workspace(
    ordered: list[str],
    config: configparser.ConfigParser | None,
    workspace_id: str | None,
    sp_sections: set[str],
) -> list[str]:
    """Within each identity class, prefer profiles pinned to *workspace_id*.

    A ``databricks auth login --host <host>?o=<id>`` records ``workspace_id``;
    profiles pinned to the target go first, then unpinned ones, then ones
    pinned elsewhere, which stay reachable because an account-wide grant may
    still reach the target.

    :param ordered: Profiles in identity (and remembered) preference order.
    :param config: The parsed ``~/.databrickscfg``, or ``None`` when absent.
    :param workspace_id: The targeted workspace, e.g. ``"123"``, or ``None``.
    :param sp_sections: Section names classified as service principals.
    :returns: *ordered*, reordered when *workspace_id* is given.
    """
    if workspace_id is None or config is None:
        return ordered
    env_profile = (os.environ.get("DATABRICKS_CONFIG_PROFILE") or "").strip()
    explicit = ordered[:1] if ordered[:1] == [env_profile] else []

    def rank(name: str) -> tuple[bool, int]:
        pinned = config[name].get("workspace_id", "").strip() if name in config else ""
        return (name in sp_sections, 0 if pinned == workspace_id else 1 if not pinned else 2)

    return explicit + sorted(ordered[len(explicit) :], key=rank)


# Sentinel default_section: keeps [DEFAULT] a plain section carrying only its
# own keys (no inheritance in either direction), so a [DEFAULT] user profile's
# ``auth_type = databricks-cli`` cannot smear onto named SP sections and
# misclassify them as user profiles.
_NO_DEFAULT_INHERITANCE = "@omnigent-no-default-inheritance@"


def _read_databrickscfg_no_inheritance() -> configparser.ConfigParser | None:
    """Parse ``~/.databrickscfg`` with default-section inheritance disabled.

    :returns: A ``ConfigParser`` whose ``[DEFAULT]`` is a plain section, or
        ``None`` when the config file is missing or unparseable.
    """
    import configparser

    cfg_path = _databrickscfg_path()
    if not cfg_path.exists():
        return None
    config = configparser.ConfigParser(default_section=_NO_DEFAULT_INHERITANCE)
    try:
        config.read(cfg_path)
    except configparser.Error:
        return None
    return config


def _section_is_service_principal(options: configparser.SectionProxy) -> bool:
    """Whether a ``~/.databrickscfg`` section holds M2M service-principal creds.

    A section is a service principal when it names a machine (M2M)
    ``auth_type`` — OAuth-M2M, Azure secret/managed-identity, GCP service
    account, metadata-service, and federated-OIDC flows — or carries client
    credentials (the generic ``client_id`` + ``client_secret`` or the Azure
    ``azure_client_id`` + ``azure_client_secret`` pair), and no
    user-interactive ``auth_type`` overrides that.

    :param options: The section mapping (a ``ConfigParser`` section).
    :returns: ``True`` when the section is an M2M service principal.
    """
    # auth_type literals mirror the databricks-sdk's known types. Interactive
    # (user) types short-circuit to non-SP; the machine set covers M2M secret
    # and federated-OIDC flows (which carry no client_secret pair, so the
    # heuristic below would miss them). A future SDK machine type not listed
    # still falls through to the client-credentials heuristic.
    user_auth_types = {"databricks-cli", "external-browser", "pat", "runtime"}
    machine_auth_types = {
        "oauth-m2m",
        "azure-client-secret",
        "github-oidc",
        "github-oidc-azure",
        "env-oidc",
        "file-oidc",
        "azure-devops-oidc",
        "google-credentials",
        "google-id",
        "azure-msi",
        "metadata-service",
    }
    auth_type = options.get("auth_type", "").strip().lower()
    if auth_type in user_auth_types:
        return False
    has_client_secret_pair = ("client_id" in options and "client_secret" in options) or (
        "azure_client_id" in options and "azure_client_secret" in options
    )
    return auth_type in machine_auth_types or has_client_secret_pair


def _host_match_key(host: str) -> str:
    """The form in which two workspace hosts compare equal.

    Scheme, case and a trailing ``/`` are ignored, so
    ``"https://Example.databricks.com/"`` and ``"example.databricks.com"``
    name the same workspace.

    :param host: Workspace host, e.g. ``"https://example.databricks.com"``.
    :returns: The comparison key, e.g. ``"example.databricks.com"``.
    """
    return host.strip().rstrip("/").split("://", 1)[-1].lower()


def _databrickscfg_profile_host(
    config: configparser.ConfigParser | None, profile: str
) -> str | None:
    """The workspace URL *profile* configures, spelled as the SDK reports it.

    A named section without its own ``host`` inherits ``[DEFAULT]``'s, as in
    :func:`_databrickscfg_host_matches_and_sp_sections`. Like the SDK, it adds
    ``https://`` when the scheme is missing and drops a trailing ``/`` and a
    ``:443`` port, so a CLI mint reports the URL an SDK mint would.

    :param config: A parse from :func:`_read_databrickscfg_no_inheritance`.
    :param profile: Section name, e.g. ``"my-ws"``.
    :returns: The URL, e.g. ``"https://example.databricks.com"``, or ``None``
        when the profile names no usable host.
    """
    if config is None or not config.has_section(profile):
        return None
    default_host = config["DEFAULT"].get("host", "") if config.has_section("DEFAULT") else ""
    host = config[profile].get("host", default_host).strip()
    if not host:
        return None
    if "://" not in host:
        host = f"https://{host}"
    parts = urlsplit(host)
    try:
        netloc = parts.netloc.rsplit(":", 1)[0] if parts.port == 443 else parts.netloc
    except ValueError:
        return None
    return urlunsplit((parts.scheme, netloc, parts.path.rstrip("/"), parts.query, parts.fragment))


def _databrickscfg_host_matches_and_sp_sections(
    host: str, config: configparser.ConfigParser | None = None
) -> tuple[list[str], set[str]]:
    """Host-matching profiles and which of them are service principals.

    Parses ``~/.databrickscfg`` once and derives both, so the resolver
    doesn't read the file twice per credential resolution. Host matching
    still honours ``[DEFAULT]`` inheritance (a named section with no ``host``
    of its own inherits the default's), replicated here on the
    no-inheritance parse so SP classification is not polluted.

    :param host: Workspace host to match, e.g.
        ``"https://example.databricks.com"``.
    :param config: The caller's parse from
        :func:`_read_databrickscfg_no_inheritance`, or ``None`` to read the
        file here.
    :returns: ``(matches, sp_sections)`` — matching section names in file
        order (``"DEFAULT"`` included when it carries a matching host) and
        the subset of *all* section names that are service principals.
        ``([], set())`` when the file is missing or unparseable.
    """
    if config is None:
        config = _read_databrickscfg_no_inheritance()
    if config is None:
        return [], set()
    wanted = _host_match_key(host)
    # With the sentinel default_section, the file's [DEFAULT] is a plain
    # section named "DEFAULT"; its host is what named sections inherit.
    default_host = config["DEFAULT"].get("host", "") if config.has_section("DEFAULT") else ""
    matches: list[str] = []
    sp_sections: set[str] = set()
    for section in config.sections():
        options = config[section]
        if _section_is_service_principal(options):
            sp_sections.add(section)
        if section == "DEFAULT":
            # Ordered last, below, to mirror the file-order walk that keeps
            # [DEFAULT] a fallback behind named sections.
            continue
        # A named section with no host *key* of its own inherits [DEFAULT]'s
        # host. Key-presence (not truthiness): an explicit ``host =`` (empty)
        # overrides inheritance to no host, matching ConfigParser semantics —
        # so an empty host does not fall back and does not match.
        section_host = options.get("host", default_host)
        if _host_match_key(section_host) == wanted:
            matches.append(section)
    if default_host and _host_match_key(default_host) == wanted:
        matches.append("DEFAULT")
    return matches, sp_sections


def _order_profiles_by_identity_preference(matches: list[str], sp_sections: set[str]) -> list[str]:
    """Order host-matching profiles by identity preference.

    File order is identity-blind: an M2M service-principal section listed
    before the user's ``[DEFAULT]`` (U2M) section always wins a
    first-successful-auth walk, because static client credentials never
    fail to mint. On a machine holding both identities for one workspace
    the host would then silently register as the service principal — a
    different account from the signed-in app user, so the user sees no
    live host. Order by intent instead:

    1. The ``DATABRICKS_CONFIG_PROFILE`` profile, when it matches — an
       explicit selection always wins (even naming an SP profile).
    2. User (U2M / PAT) profiles, in file order.
    3. M2M service-principal profiles, in file order — still reachable
       when they are the only credential for the host.

    :param matches: Host-matching profile names, in file order.
    :param sp_sections: Section names classified as service principals.
    :returns: The matching profile names, most-preferred first.
    """
    if len(matches) < 2:
        return matches
    env_profile = (os.environ.get("DATABRICKS_CONFIG_PROFILE") or "").strip()
    explicit = [name for name in matches if name == env_profile]
    users = [name for name in matches if name != env_profile and name not in sp_sections]
    sps = [name for name in matches if name != env_profile and name in sp_sections]
    return explicit + users + sps


def _databrickscfg_profiles_for_host(host: str) -> list[str]:
    """List ``~/.databrickscfg`` profile names whose ``host`` is *host*.

    Comparison is scheme-insensitive and ignores trailing slashes, so
    ``my-ws.cloud.databricks.com`` in the cfg matches a
    ``https://my-ws.cloud.databricks.com`` query. Delegates to
    :func:`_databrickscfg_host_matches_and_sp_sections` (dropping the
    service-principal set) so host matching lives in one place.

    :param host: Workspace host to match, e.g.
        ``"https://example.databricks.com"``.
    :returns: Matching section names in file order (the ``DEFAULT``
        section included when it carries a matching host), or ``[]``
        when the config file is missing or unparseable.
    """
    matches, _sp_sections = _databrickscfg_host_matches_and_sp_sections(host)
    return matches


def databrickscfg_workspace_id_for_host(host: str) -> str | None:
    """Return the ``workspace_id`` the Databricks CLI recorded for *host*.

    ``databricks auth login --host <host>`` resolves a workspace during login
    (auto-selecting the only accessible one, or the one the user picks) and
    writes its id into the matching ``~/.databrickscfg`` profile. On an
    account-fronting host — one hostname over many workspaces — that recorded id
    is the only trace of which workspace the login chose, and an account token
    routes to it once the id is replayed as the ``?o=`` selector.

    :param host: Workspace host to match, e.g.
        ``"https://example.databricks.com"``.
    :returns: The recorded workspace id, or ``None`` when the file is
        missing/unparseable or no matching profile carries one.
    """
    import configparser

    cfg_path = _databrickscfg_path()
    if not cfg_path.exists():
        return None
    config = configparser.ConfigParser()
    try:
        config.read(cfg_path)
    except configparser.Error:
        return None
    for section in _databrickscfg_profiles_for_host(host):
        values = config.defaults() if section == "DEFAULT" else config[section]
        workspace_id = values.get("workspace_id")
        if workspace_id:
            return workspace_id
    return None


def databrickscfg_workspace_id_for_profile(profile: str) -> str | None:
    """Return the ``workspace_id`` recorded for an exact Databricks profile."""
    import configparser

    cfg_path = _databrickscfg_path()
    if not cfg_path.exists():
        return None
    config = configparser.ConfigParser()
    try:
        config.read(cfg_path)
    except configparser.Error:
        return None
    if profile == "DEFAULT":
        values = config.defaults()
    elif profile in config:
        values = config[profile]
    else:
        values = None
    if values is None:
        return None
    workspace_id = values.get("workspace_id")
    return workspace_id if workspace_id else None


def databrickscfg_own_workspace_ids_for_host(host: str) -> set[str]:
    """Return the ``workspace_id`` values that profiles naming *host* record themselves.

    A named profile does not inherit ``[DEFAULT]``'s id, matching the Databricks SDK.
    """
    config = _read_databrickscfg_no_inheritance()
    if config is None:
        return set()
    return {
        workspace_id
        for section in _databrickscfg_profiles_for_host(host)
        if (workspace_id := config[section].get("workspace_id"))
    }


def _get_openai_client(profile: str | None = None) -> OpenAI:
    """Lazily import and construct the OpenAI client.

    Supports two configuration modes (in priority order):
      1. Direct OpenAI-compatible: OPENAI_BASE_URL + OPENAI_API_KEY
      2. Databricks config file: ~/.databrickscfg
    """
    try:
        from openai import OpenAI
    except ImportError as exc:
        raise ImportError(
            "The 'openai' package is required for DatabricksExecutor. "
            "Install it with: pip install openai"
        ) from exc

    # Direct OpenAI-compatible config takes precedence
    if os.environ.get("OPENAI_BASE_URL"):
        from omnigent.databricks_ai_gateway import gateway_request_tag_headers

        from .open_responses_sdk import _OPENAI_KEY_PLACEHOLDER

        return OpenAI(
            base_url=os.environ["OPENAI_BASE_URL"],
            default_headers=gateway_request_tag_headers(os.environ["OPENAI_BASE_URL"]),
            # See _OPENAI_KEY_PLACEHOLDER docstring in open_responses_sdk.
            api_key=os.environ.get("OPENAI_API_KEY", _OPENAI_KEY_PLACEHOLDER),
        )

    from .open_responses_sdk import _OPENAI_KEY_PLACEHOLDER as _placeholder

    auth, host = _resolve_databricks_auth(profile)
    base_url = host.rstrip("/") + "/serving-endpoints"
    return OpenAI(
        base_url=base_url,
        api_key=_placeholder,
        http_client=httpx.Client(auth=auth),
    )


def _convert_tools_to_openai(tools: list[ToolSpec]) -> list[ToolSpec]:
    """Convert our tool schemas to OpenAI function-calling format.

    Our tool schema looks like:
        {"name": "sql_query", "description": "...", "parameters": {...}}

    OpenAI expects:
        {"type": "function", "function": {"name": ..., "description": ..., "parameters": ...}}
    """
    result: list[ToolSpec] = []
    for tool in tools:
        # ``Message`` / ``ToolSpec`` are JSON-typed ``dict[str, Any]``; the
        # OpenAI SDK requires ``name``/``description`` as plain strings. The
        # ternaries below are the boundary coercion — a missing key in the
        # tool dict surfaces to OpenAI as an empty field rather than ``None``.
        raw_name = tool.get("name")
        raw_description = tool.get("description")
        fn: ToolSpec = {
            "name": raw_name if isinstance(raw_name, str) else "",
            "description": raw_description if isinstance(raw_description, str) else "",
        }
        if "parameters" in tool:
            fn["parameters"] = tool["parameters"]
        else:
            fn["parameters"] = {"type": "object", "properties": {}}
        result.append({"type": "function", "function": fn})
    return result


def _convert_messages(
    messages: list[Message],
    system_prompt: str,
) -> list[Message]:
    """Convert our internal message format to OpenAI chat messages.

    Our internal format uses roles: user, assistant, tool_call, tool_result.
    OpenAI expects: system, user, assistant (with optional tool_calls), tool.
    """
    result: list[Message] = []
    if system_prompt:
        result.append({"role": "system", "content": system_prompt})

    i = 0
    while i < len(messages):
        msg = messages[i]
        # ``Message`` is ``dict[str, Any]``; role/content are untyped JSON.
        # Narrow to ``str``/``""`` for the role dispatch below — a missing
        # role short-circuits to the default-user branch, mirroring the
        # fall-through for unknown roles.
        raw_role = msg.get("role")
        role = raw_role if isinstance(raw_role, str) else ""
        content = msg.get("content") if msg.get("content") is not None else ""

        if role == "user":
            text = str(content) if content else "(empty)"
            result.append({"role": "user", "content": text})

        elif role == "assistant":
            text = str(content) if content else "(empty)"
            result.append({"role": "assistant", "content": text})

        elif role == "tool_call":
            # Our format stores tool_call + tool_result as adjacent pairs.
            # OpenAI expects: assistant message with tool_calls array,
            # followed by a tool message with the result.
            if isinstance(content, str):
                try:
                    content = json.loads(content)
                except (json.JSONDecodeError, TypeError):
                    content = {}
            if isinstance(content, dict):
                raw_call_tool = content.get("tool")
                tool_name = raw_call_tool if isinstance(raw_call_tool, str) else ""
                tool_args = content.get("args", {})
            else:
                tool_name = ""
                tool_args = {}

            call_id = f"call_{i}"
            result.append(
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {
                                "name": tool_name,
                                "arguments": json.dumps(tool_args)
                                if isinstance(tool_args, dict)
                                else str(tool_args),
                            },
                        }
                    ],
                }
            )

            # Consume the following tool_result if present
            if i + 1 < len(messages) and messages[i + 1].get("role") == "tool_result":
                i += 1
                # ``Message.content`` is untyped JSON; non-str values are
                # json-encoded below. ``None`` / missing surfaces as ``""``.
                raw_tr = messages[i].get("content")
                tr_content = raw_tr if raw_tr is not None else ""
                if not isinstance(tr_content, str):
                    tr_content = json.dumps(tr_content)
                result.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "content": tr_content,
                    }
                )

        elif role == "tool_result":
            # Orphan tool_result without a preceding tool_call — skip or
            # treat as a user message so the LLM sees it.
            tr_content = content if isinstance(content, str) else json.dumps(content)
            result.append({"role": "user", "content": f"[tool result] {tr_content}"})

        else:
            # Unknown role — pass through as user
            result.append({"role": "user", "content": str(content)})

        i += 1

    return result


def _extract_stream_text_delta(content: object) -> str:
    """
    Extract assistant-visible text from a Chat Completions stream delta.

    Some OpenAI-compatible Databricks models stream ``delta.content`` as
    a list of typed content blocks instead of a plain string. Kimi, for
    example, emits ``{"type": "reasoning", "summary": [...]}`` blocks
    before the final answer. The legacy executor contract only supports
    assistant-visible text chunks, so reasoning blocks are ignored while
    recognized text blocks are concatenated.

    :param content: Raw ``choice.delta.content`` value from the OpenAI SDK,
        e.g. ``"hello"`` or ``[{"type": "text", "text": "hello"}]``.
    :returns: Plain text to emit as a :class:`TextChunk`, or ``""`` when
        the delta contains no assistant-visible text.
    """
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""

    pieces: list[str] = []
    for block in content:
        if isinstance(block, str):
            pieces.append(block)
            continue
        if not isinstance(block, dict):
            continue
        if block.get("type") in {"text", "output_text"}:
            text = block.get("text")
            if isinstance(text, str):
                pieces.append(text)
    return "".join(pieces)


class DatabricksExecutor(Executor):
    """Execute agent turns using Databricks-hosted LLMs (or any OpenAI-compatible API).

    This is a synchronous (non-streaming) implementation that makes a single
    chat completions call per turn and maps the response to ExecutorEvents.

    Streaming support can be added later by setting ``stream=True`` and
    yielding TextChunk events as deltas arrive.
    """

    def __init__(self, client: OpenAI | None = None, profile: str | None = None) -> None:
        """Create a DatabricksExecutor.

        Args:
            client: An OpenAI client instance.  If ``None``, one is created
                    from OPENAI_BASE_URL/API_KEY or ~/.databrickscfg.
            profile: Databricks config profile name to use from ~/.databrickscfg,
                    or ``None`` to let the SDK's standard resolution order decide.

        Raises:
            ImportError: If the ``openai`` package is not installed.
            EnvironmentError: If no credentials are configured.
        """
        self._profile = profile
        self._client = client if client is not None else _get_openai_client(profile=profile)
        self._session_states: dict[str, _DatabricksSessionState] = {}

    def supports_streaming(self) -> bool:
        return True

    def supports_tool_calling(self) -> bool:
        return True

    def max_context_tokens(self) -> int | None:
        return None  # Let the model handle truncation

    def _session_key(self, messages: list[Message]) -> str:
        if messages:
            if messages[-1].get("session_id"):
                return str(messages[-1]["session_id"])
            metadata = messages[-1].get("metadata", {})
            if isinstance(metadata, dict) and metadata.get("session_id"):
                return str(metadata["session_id"])
        return "default"

    def _get_or_create_session_state(self, session_key: str) -> _DatabricksSessionState:
        state = self._session_states.get(session_key)
        if state is None:
            state = _DatabricksSessionState()
            self._session_states[session_key] = state
        return state

    async def close_session(self, session_key: str) -> None:
        self._session_states.pop(session_key, None)

    async def interrupt_session(self, session_key: str) -> bool:
        state = self._session_states.get(session_key)
        if state is None or state.active_stream is None:
            return False
        state.interrupt_requested = True
        await run_sync_on_thread(state.active_stream.close)
        return True

    async def run_turn(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
        system_prompt: str,
        config: ExecutorConfig | None = None,
    ) -> AsyncIterator[ExecutorEvent]:
        """Call the LLM with streaming and yield ExecutorEvents as they arrive.

        Text content is yielded as TextChunk events in real time.  Tool calls
        are accumulated across stream chunks and yielded as ToolCallRequest
        events once the stream signals ``finish_reason="tool_calls"``.
        """
        cfg = config or ExecutorConfig()
        model = cfg.model
        if not model:
            # Imported lazily: the catalog pulls in the spec parser and provider config,
            # which most importers of this module never use.
            from omnigent.models import model_catalog

            resolution = await run_sync_on_thread(
                model_catalog.resolve_catalog_model,
                "databricks",
                family="claude",
            )
            model = resolution.model_id
        session_key = self._session_key(messages)
        state = self._get_or_create_session_state(session_key)
        state.interrupt_requested = False

        client = self._client

        oai_messages = _convert_messages(messages, system_prompt)
        oai_tools = _convert_tools_to_openai(tools) if tools else None

        kwargs: OpenAIKwargs = {
            "model": model,
            "messages": oai_messages,
            "max_tokens": cfg.max_tokens,
            "temperature": cfg.temperature,
            "stream": True,
        }
        if oai_tools:
            kwargs["tools"] = oai_tools
        kwargs.update(
            {
                key: value
                for key, value in cfg.extra.items()
                if key not in _SESSION_ONLY_EXECUTOR_EXTRA_KEYS
            }
        )

        try:
            logger.debug(
                "DatabricksExecutor: streaming %s with %d messages, %d tools",
                model,
                len(oai_messages),
                len(tools),
            )
            create_fn = client.chat.completions.create
            stream = await asyncio.wait_for(
                run_sync_on_thread(create_fn, **kwargs),
                timeout=_API_CALL_TIMEOUT_SECONDS,
            )
            state.active_stream = stream
        except TimeoutError:
            logger.error(
                "DatabricksExecutor: API call timed out after %ss", _API_CALL_TIMEOUT_SECONDS
            )
            yield ExecutorError(
                message=f"LLM API call timed out after {int(_API_CALL_TIMEOUT_SECONDS)}s"
            )
            return
        except Exception as exc:  # noqa: BLE001 — executor boundary surfaces any error as an ExecutorError event
            logger.error("DatabricksExecutor: API call failed: %s", exc)
            # Append an env-var hint when stale ``DATABRICKS_*`` is set —
            # those silently shadow the profile lookup and surface here as
            # "Unable to load OAuth Config" / 401 with no other clue.
            from omnigent.onboarding.setup import detect_conflicting_env_vars

            conflicts = detect_conflicting_env_vars()
            extra = ""
            if conflicts:
                extra = (
                    f"\nHint: these env vars are set and may be overriding "
                    f"your profile: {', '.join(conflicts)}. Unset them, or "
                    f"run via `env -u {' -u '.join(conflicts)} <command>`."
                )
            yield ExecutorError(message=f"LLM API error: {exc}{extra}")
            return

        full_text = ""
        # Tool call arguments arrive in pieces; accumulate per index.
        pending_tool_calls: dict[int, dict[str, str]] = {}

        try:
            stream_iter = iterate_blocking_stream(stream)
            while True:
                try:
                    chunk = await asyncio.wait_for(
                        anext(stream_iter),
                        timeout=_STREAM_IDLE_TIMEOUT_SECONDS,
                    )
                except StopAsyncIteration:
                    break
                except TimeoutError as exc:
                    raise TimeoutError(
                        f"Databricks stream was idle for {int(_STREAM_IDLE_TIMEOUT_SECONDS)}s"
                    ) from exc
                if state.interrupt_requested:
                    return
                if not chunk.choices:
                    continue
                choice = chunk.choices[0]
                delta = choice.delta

                if delta:
                    text_delta = _extract_stream_text_delta(delta.content)
                    if text_delta:
                        yield TextChunk(text=text_delta)
                        full_text += text_delta

                if delta and delta.tool_calls:
                    for tc_delta in delta.tool_calls:
                        idx = tc_delta.index
                        if idx not in pending_tool_calls:
                            pending_tool_calls[idx] = {"name": "", "arguments": ""}
                        if tc_delta.function:
                            if tc_delta.function.name:
                                pending_tool_calls[idx]["name"] = tc_delta.function.name
                            if tc_delta.function.arguments:
                                pending_tool_calls[idx]["arguments"] += tc_delta.function.arguments

                if choice.finish_reason == "tool_calls":
                    for idx in sorted(pending_tool_calls):
                        tc = pending_tool_calls[idx]
                        try:
                            args = json.loads(tc["arguments"]) if tc["arguments"] else {}
                        except (json.JSONDecodeError, TypeError):
                            args = {"raw": tc["arguments"]}
                        yield ToolCallRequest(name=tc["name"], args=args)
                    return

                if choice.finish_reason == "stop":
                    if state.interrupt_requested:
                        return
                    yield TurnComplete(response=full_text)
                    return
        except KeyboardInterrupt:
            raise
        except Exception as exc:  # noqa: BLE001 — stream boundary converts any error into an ExecutorError event
            if state.interrupt_requested:
                return
            logger.error("DatabricksExecutor: stream error: %s", exc)
            yield ExecutorError(message=f"LLM stream error: {exc}")
            return
        finally:
            state.active_stream = None

        # Stream ended without an explicit finish_reason
        if state.interrupt_requested:
            return
        if pending_tool_calls:
            for idx in sorted(pending_tool_calls):
                tc = pending_tool_calls[idx]
                try:
                    args = json.loads(tc["arguments"]) if tc["arguments"] else {}
                except (json.JSONDecodeError, TypeError):
                    args = {"raw": tc["arguments"]}
                yield ToolCallRequest(name=tc["name"], args=args)
        elif full_text:
            # Truncated stream that still produced content: surface what we got
            # but warn — a missing finish_reason means the turn may be incomplete.
            logger.warning(
                "DatabricksExecutor: stream ended without finish_reason; "
                "returning %d chars of partial content",
                len(full_text),
            )
            yield TurnComplete(response=full_text)
        else:
            # No finish_reason, no content, no tool calls: the worker stream died
            # mid-turn. Fail loudly instead of yielding a silent empty success
            # that masks the aborted turn (#1118).
            yield ExecutorError(message="Stream ended without finish_reason")
