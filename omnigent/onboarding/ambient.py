"""Detect AI credentials already present on the machine.

For the ``omnigent setup --no-internal-beta`` first-run experience, this module
discovers credentials a user already has — vendor API keys in the
environment, a logged-in ``claude`` / ``codex`` CLI, or a local Ollama
server — so the setup flow can offer them as one-tap choices instead of
asking the user to paste keys they already have.

Detection is almost entirely pure standard library (``os``, ``socket``,
``pathlib``) and performs no network I/O beyond a single non-blocking
127.0.0.1 TCP probe for Ollama. When that probe connects, the listener's
owning account is checked (``/proc/net/tcp*`` on Linux, ``lsof`` on other
POSIX systems; see :func:`_ollama_listener_owner`). The one exception is macOS Claude detection:
Claude Code stores its subscription OAuth in the macOS Keychain (not a file),
so on macOS — and only when the file check comes up empty — Claude detection
falls back to a ``claude auth status`` subprocess (see
:func:`_claude_login_detected`). Linux detection stays purely file-based and
subprocess-free.

The output is a list of :class:`DetectedProvider`, one per credential
found, in a stable priority order (environment keys first, then CLI
logins, then a local server). The caller maps each detection's
:attr:`DetectedProvider.family` to the harness surface it serves.
"""

from __future__ import annotations

import concurrent.futures
import ipaddress
import json
import logging
import os
import shlex
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from omnigent.claude_paths import claude_account_home_dir, claude_joined_path
from omnigent.onboarding import codex_auth_readiness
from omnigent.onboarding.provider_config import ANTHROPIC_FAMILY, GEMINI_FAMILY, OPENAI_FAMILY
from omnigent.onboarding.providers import PROVIDER_ENV_VARS
from omnigent.util.env_credentials import getenv_nonempty_with_omnigent_prefix

DetectedKind = Literal["key", "subscription", "local", "cli-config"]

# The detection kinds. ``key`` is a vendor API key from the environment;
# ``subscription`` is a logged-in CLI; ``local`` is a self-hosted endpoint;
# ``cli-config`` is a custom model provider a harness CLI's own config file
# defines (today: a ``[model_providers.X]`` table in ``~/.codex/config.toml``
# that carries its own auth, e.g. the Databricks Unity Gateway set up by a
# wrapper's Codex setup).
KEY_KIND: DetectedKind = "key"
SUBSCRIPTION_KIND: DetectedKind = "subscription"
LOCAL_KIND: DetectedKind = "local"
CLI_CONFIG_KIND: DetectedKind = "cli-config"

# Ollama's default OpenAI-compatible endpoint. Pinned to the IPv4 loopback
# address: ``localhost`` can resolve to ::1, where another account's listener
# would answer while the owner check only reads the 127.0.0.1 socket.
_OLLAMA_HOST = "127.0.0.1"
_OLLAMA_PORT = 11434
_OLLAMA_URL = f"http://{_OLLAMA_HOST}:{_OLLAMA_PORT}"

# Timeout (seconds) for the Ollama TCP probe — short so setup stays snappy
# when nothing is listening.
_OLLAMA_PROBE_TIMEOUT = 0.25

_logger = logging.getLogger(__name__)

# An unprivileged port on a shared
# host can be bound by any local account, so a connectable 127.0.0.1:11434 is
# only adopted as the user's Ollama when the listening socket is verified to
# belong to the user, root, or the Ollama service account. Without root, lsof
# hides other accounts' sockets, so its listing can't prove ownership either.
# The switch below is the rollout control:
#   ``strict`` (default): adopt only a verified trusted owner; skip a listener
#       whose owner is foreign or can't be determined.
#   ``foreign``: skip a listener owned by another account, but adopt one whose
#       owner can't be determined (the pre-default behavior, for explicit opt-in).
#   ``off``: the unchecked probe (any connectable listener is adopted).
OLLAMA_LISTENER_CHECK_ENV = "OMNIGENT_OLLAMA_LISTENER_CHECK"
_LISTENER_CHECK_OFF = "off"
_LISTENER_CHECK_FOREIGN = "foreign"
_LISTENER_CHECK_STRICT = "strict"
_LISTENER_CHECK_DEFAULT = _LISTENER_CHECK_STRICT
_OLLAMA_SERVICE_ACCOUNT = "ollama"
_LSOF_TIMEOUT = 2.0
_PROC_NET_DIR = Path("/proc/net")
_PROC_TCP_LISTEN_STATE = "0A"
# Bound addresses whose listener can receive a connection to 127.0.0.1,
# including wildcard and IPv4-mapped binds. ::1 is deliberately absent: the probe
# never connects there, so a listener on it doesn't affect the adoption decision.
_LOOPBACK_IPV4_REACHABLE_BINDS = frozenset(
    ipaddress.ip_address(address)
    for address in ("127.0.0.1", "0.0.0.0", "::", "::ffff:127.0.0.1", "::ffff:0.0.0.0")
)

ListenerOwner = Literal["trusted", "foreign", "unknown"]

# Claude Code's enterprise "managed settings" chain, highest precedence first.
# An enterprise install configures Claude Code here and nowhere else: an
# ``env`` block pinning ``ANTHROPIC_BASE_URL`` at a gateway plus a top-level
# ``apiKeyHelper`` that prints the bearer token. Managed settings win at Claude
# Code's own launch, so this file alone is a complete, working credential — but
# it belongs to Claude Code, not omnigent: we reflect it (readiness + label), we
# never adopt it into a ``providers:`` shape (see ``claude_managed_gateway``).
_CLAUDE_CODE_MACOS_MANAGED_DIR = Path("/Library/Application Support/ClaudeCode")
_CLAUDE_CODE_LINUX_MANAGED_DIR = Path("/etc/claude-code")
CLAUDE_CODE_MANAGED_SETTINGS_PATHS: tuple[Path, ...] = (
    _CLAUDE_CODE_MACOS_MANAGED_DIR / "managed-settings.json",
    _CLAUDE_CODE_LINUX_MANAGED_DIR / "managed-settings.json",
    Path(os.environ.get("PROGRAMDATA", "C:/ProgramData")) / "ClaudeCode" / "managed-settings.json",
)

# Maps each provider whose env key we surface to the served model family.
# Providers absent here (or mapped to ``None``) are reported with
# ``family=None`` — their key is detected but no harness surface is
# implied. Anthropic serves the ``anthropic`` surface; OpenAI and
# OpenAI-compatible gateways (OpenRouter) serve the ``openai`` surface;
# Gemini serves the ``gemini`` surface (the antigravity-sdk harness drives
# the Gemini SDK directly with a GEMINI_API_KEY), so a detected
# GEMINI_API_KEY is adopted as a ``gemini``-family ``key`` provider.
_ENV_KEY_FAMILY: dict[str, str | None] = {
    "anthropic": ANTHROPIC_FAMILY,
    "openai": OPENAI_FAMILY,
    "openrouter": OPENAI_FAMILY,
    "gemini": GEMINI_FAMILY,
}


@dataclass(frozen=True)
class DetectedProvider:
    """A credential found on the machine during ambient detection.

    :param name: The provider/source name, e.g. ``"anthropic"``,
        ``"openai"``, ``"openrouter"``, ``"gemini"``, ``"claude"``,
        ``"codex"``, or ``"ollama"``.
    :param kind: How the credential authenticates — ``"key"`` (an API key
        in the environment), ``"subscription"`` (a logged-in CLI), or
        ``"local"`` (a self-hosted endpoint).
    :param family: The model family this credential serves
        (``"anthropic"`` / ``"openai"`` / ``"gemini"``), or ``None`` when the
        credential is detected but maps to no omnigent harness surface.
    :param source: A human-readable descriptor of where the credential
        comes from, e.g. ``"$ANTHROPIC_API_KEY"``, ``"claude CLI login"``,
        or ``"http://localhost:11434"``.
    :param model_provider: For ``kind="cli-config"`` only: the custom
        provider id the CLI's config file selects, e.g. ``"Databricks"``
        (the ``model_provider`` key in ``~/.codex/config.toml``). ``None``
        for other kinds.
    :param display_name: For ``kind="cli-config"`` only: the provider's
        human display name from its config table (``name = "Databricks AI
        Gateway"``), falling back to :attr:`model_provider` when the table
        names none. ``None`` for other kinds.
    """

    name: str
    kind: DetectedKind
    family: str | None
    source: str
    model_provider: str | None = None
    display_name: str | None = None


def _claude_credentials_path() -> Path:
    """Return the path to the Claude CLI's stored login credentials.

    Honors ``$HOME`` (and thus ``monkeypatch.setenv("HOME", ...)``) so the
    check can be redirected in tests.

    :returns: Path to ``~/.claude/.credentials.json``.
    """
    return Path(os.path.expanduser("~")) / ".claude" / ".credentials.json"


def _codex_auth_path() -> Path:
    """Return the path to the Codex CLI's stored login credentials.

    Honors ``$HOME`` so the check can be redirected in tests.

    :returns: Path to ``~/.codex/auth.json``.
    """
    return Path(os.path.expanduser("~")) / ".codex" / "auth.json"


def codex_auth_has_credential(auth_path: Path) -> bool:
    """Return whether a Codex ``auth.json`` carries a usable stored credential.

    The Codex CLI persists login state in ``auth.json`` as an ``AuthDotJson``
    object whose fields are *all* optional, so an empty ``{}`` — or a file left
    behind after a logout — parses cleanly while representing **no** usable
    login. Treating mere file existence as "logged in" let such a stale file
    masquerade as a subscription provider, which then shadowed a real
    configured credential and dropped Codex to its own login screen at run time
    (the bug this guards against).

    A file counts as a real login when it parses as a JSON object and carries
    at least one credential the Codex CLI can authenticate with, mirroring
    Codex's own ``AuthDotJson`` shape (``openai/codex``,
    ``codex-rs/login/src/{auth/storage,token_data}.rs``):

    - ``OPENAI_API_KEY`` — a non-empty string (``auth_mode: "apikey"``);
    - ``tokens.access_token`` or ``tokens.refresh_token`` — a non-empty string
      (``auth_mode: "chatgpt"``; a refresh token alone suffices because the
      CLI mints a fresh access token from it);
    - ``personal_access_token`` — a non-empty string (enterprise / external
      token integrations).

    The check is purely local (no network), so it cannot detect a
    *present-but-expired* OAuth access token — but the Codex CLI refreshes
    those itself from the refresh token. Its job is to reject the empty /
    logged-out / malformed cases.

    :param auth_path: Path to the Codex ``auth.json`` to inspect, e.g.
        ``Path("~/.codex/auth.json").expanduser()``.
    :returns: ``True`` when the file carries a usable credential; ``False``
        when it is missing, unreadable, not valid JSON, not a JSON object, or
        carries no credential field.
    """
    # Delegate so the credential set can never drift from the mode resolver.
    return codex_auth_effective_mode(auth_path) is not None


def codex_auth_effective_mode(auth_path: Path) -> str | None:
    """Return the auth mode a Codex ``auth.json``'s credential effectively uses.

    Mirrors the Codex CLI's own resolution (``openai/codex``,
    ``codex-rs/login``): ChatGPT OAuth tokens win when present, else a baked-in
    API key, else an enterprise personal access token. This is what ``codex``
    itself reports as ``auth_mode`` — surfacing it keeps omnigent's listing
    from calling an API-key-backed login a bare "subscription", which points a
    quota diagnosis at the wrong credential.

    :param auth_path: Path to the Codex ``auth.json`` to inspect, e.g.
        ``Path("~/.codex/auth.json").expanduser()``.
    :returns: ``"chatgpt"``, ``"apikey"``, or ``"pat"``; ``None`` when the file
        is missing, malformed, or carries no usable credential (the same cases
        :func:`codex_auth_has_credential` rejects).
    """
    try:
        data = json.loads(auth_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    tokens = data.get("tokens")
    if isinstance(tokens, dict):
        for field in ("access_token", "refresh_token"):
            value = tokens.get(field)
            if isinstance(value, str) and value.strip():
                return "chatgpt"
    api_key = data.get("OPENAI_API_KEY")
    if isinstance(api_key, str) and api_key.strip():
        return "apikey"
    personal_access_token = data.get("personal_access_token")
    if isinstance(personal_access_token, str) and personal_access_token.strip():
        return "pat"
    return None


def codex_cli_effective_auth_mode() -> str | None:
    """Return the effective auth mode of the Codex CLI's own login, if any.

    Reads the default ``~/.codex/auth.json`` (honoring ``$HOME``) through
    :func:`codex_auth_effective_mode`.

    :returns: ``"chatgpt"``, ``"apikey"``, or ``"pat"``; ``None`` when there is
        no usable login.
    """
    return codex_auth_effective_mode(_codex_auth_path())


def _codex_config_path() -> Path:
    """Return the path to the Codex CLI's user config file.

    Honors ``$HOME`` so the check can be redirected in tests.

    :returns: Path to ``~/.codex/config.toml``.
    """
    return Path(os.path.expanduser("~")) / ".codex" / "config.toml"


@dataclass(frozen=True)
class CodexConfigProvider:
    """A custom, auth-carrying model provider found in ``~/.codex/config.toml``.

    :param provider_id: The ``model_provider`` id the config selects, i.e.
        the key under ``[model_providers.<id>]``, e.g. ``"Databricks"``.
    :param display_name: The provider table's ``name`` field, e.g.
        ``"Databricks Unity Gateway"``; falls back to :attr:`provider_id` when
        the table names none.
    """

    provider_id: str
    display_name: str


def codex_config_custom_provider(config_path: Path) -> CodexConfigProvider | None:
    """Detect a custom, auth-carrying default model provider in a Codex config.

    Enterprise setup tooling configures
    Codex by writing ``~/.codex/config.toml`` only: a custom
    ``[model_providers.X]`` table whose ``[X.auth]`` command prints a
    bearer token, selected via a top-level ``model_provider = "X"``. No
    ``auth.json`` is ever written, so the subscription detection sees
    nothing — this is the detection for that state.

    A config counts when its **effective default provider** is a custom
    (non-built-in) ``[model_providers.X]`` table with self-contained auth
    (see :func:`codex_auth_readiness.provider_table_has_self_contained_auth`).
    The effective
    provider mirrors Codex's own resolution (``openai/codex``,
    ``codex-rs/core/src/config``): the active profile's ``model_provider``
    (top-level ``profile = "name"`` selecting ``[profiles.name]``) wins
    over the top-level ``model_provider``; absent both, Codex defaults to
    the built-in ``openai`` provider and there is nothing to detect.

    Purely local and structural: parses one TOML file, runs nothing, and
    never validates that the auth command actually yields a live token —
    like the ``auth.json`` check, its job is to reject "not configured,"
    not to prove the credential will authenticate.

    :param config_path: Path to the Codex ``config.toml`` to inspect, e.g.
        ``Path("~/.codex/config.toml").expanduser()``.
    :returns: The detected provider, or ``None`` when the file is missing /
        malformed, the effective provider is built-in or unset, its table
        is absent, or the table carries no self-contained auth.
    """
    config = codex_auth_readiness.load_codex_config(config_path)
    if config is None:
        # Missing, unreadable, or malformed — treat as not configured.
        return None

    provider_id = codex_auth_readiness.effective_codex_model_provider(config)
    if provider_id is None or provider_id in codex_auth_readiness.CODEX_BUILTIN_PROVIDERS:
        return None

    providers = config.get("model_providers")
    if not isinstance(providers, dict):
        return None
    table = providers.get(provider_id)
    if not isinstance(table, dict):
        # The config selects a provider it never defines — codex itself
        # would fail; nothing usable to adopt.
        return None
    if table.get("requires_openai_auth") is True:
        # Rides the ChatGPT login — the auth.json subscription detection's
        # territory, not a config-defined credential.
        return None
    if not codex_auth_readiness.provider_table_has_self_contained_auth(table):
        return None

    name = table.get("name")
    display_name = name if isinstance(name, str) and name.strip() else provider_id
    return CodexConfigProvider(provider_id=provider_id, display_name=display_name)


@dataclass(frozen=True)
class CodexConfigTransport:
    """The base URL + auth command from a Codex ``[model_providers.X]`` table.

    The runtime-routing counterpart of :class:`CodexConfigProvider` (which
    only carries the id / display name for the setup menu). This reads the
    fields a harness needs to actually talk to the provider, the ones a
    Codex setup writes for the Databricks Unity Gateway.

    :param base_url: The provider table's ``base_url``, e.g.
        ``"https://<workspace>.ai-gateway.cloud.databricks.com/codex/v1"``.
    :param auth_command: A single shell command string that prints a bearer
        token to stdout, reconstructed from the table's ``[X.auth]``
        ``command`` + ``args`` (e.g. ``"jq -r .access_token /path/token.json"``).
        ``None`` when the table carries no ``[X.auth]`` token command (e.g. it
        authenticates via a static header or AWS SigV4 instead).
    :param auth_refresh_interval_ms: Positive token cache lifetime from the auth
        table; absent or invalid values disable caching.
    :param auth_timeout_ms: Positive auth timeout, defaulting to twenty seconds.
    """

    base_url: str
    auth_command: str | None
    auth_refresh_interval_ms: int = 0
    auth_timeout_ms: int = 20_000


def codex_config_provider_transport(
    config_path: Path, provider_id: str
) -> CodexConfigTransport | None:
    """Read the base URL + auth command for one Codex ``[model_providers.X]``.

    A harness that pinned a ``cli-config`` provider (e.g. pi-native routing the
    user's Databricks Unity Gateway) needs the *transport* — where to send
    requests and how to authenticate — not just the id. This parses the named
    ``[model_providers.<provider_id>]`` table out of ``config.toml`` and returns
    its ``base_url`` plus a shell command (rebuilt from ``[X.auth]``
    ``command`` + ``args``) that prints a bearer token.

    Purely local and structural (parses one TOML file, runs nothing). Returns
    ``None`` — rather than raising — for every "can't resolve" case so a caller
    can fall back gracefully without crashing a launch.

    :param config_path: Path to the Codex ``config.toml`` to inspect, e.g.
        ``Path("~/.codex/config.toml").expanduser()``.
    :param provider_id: The ``[model_providers.X]`` id to read, e.g.
        ``"Databricks"``.
    :returns: The :class:`CodexConfigTransport`, or ``None`` when the file is
        missing / malformed, the table is absent, or it declares no
        ``base_url``.
    """
    config = codex_auth_readiness.load_codex_config(config_path)
    if config is None:
        return None

    providers = config.get("model_providers")
    if not isinstance(providers, dict):
        return None
    table = providers.get(provider_id)
    if not isinstance(table, dict):
        return None
    base_url = table.get("base_url")
    if not isinstance(base_url, str) or not base_url.strip():
        return None

    auth_command: str | None = None
    auth = table.get("auth")
    if isinstance(auth, dict):
        command = auth.get("command")
        args = auth.get("args")
        if isinstance(command, str) and command.strip():
            parts = [command]
            if isinstance(args, list):
                parts.extend(str(arg) for arg in args)
            # shlex.join produces a single shell-safe string Pi can run as a
            # "!command" apiKey (it shell-quotes the token file path etc.).
            auth_command = shlex.join(parts)
    refresh_interval = auth.get("refresh_interval_ms", 0) if isinstance(auth, dict) else 0
    timeout = auth.get("timeout_ms", 20_000) if isinstance(auth, dict) else 20_000
    return CodexConfigTransport(
        base_url=base_url.strip(),
        auth_command=auth_command,
        auth_refresh_interval_ms=(
            refresh_interval if type(refresh_interval) is int and refresh_interval > 0 else 0
        ),
        auth_timeout_ms=timeout if type(timeout) is int and timeout > 0 else 20_000,
    )


def codex_config_uses_databricks_gateway(config_path: Path, provider_id: str) -> bool:
    """Whether the named CLI provider uses a supported Databricks Codex endpoint."""
    from omnigent.databricks_ai_gateway import is_databricks_ai_gateway_url

    if provider_id in codex_auth_readiness.CODEX_BUILTIN_PROVIDERS:
        return False
    transport = codex_config_provider_transport(config_path, provider_id)
    if transport is None:
        return False
    try:
        return is_databricks_ai_gateway_url(transport.base_url) and urlsplit(
            transport.base_url
        ).path.rstrip("/").endswith("/codex/v1")
    except ValueError:
        return False


def codex_config_detection() -> DetectedProvider | None:
    """Return the ``cli-config`` detection for ``~/.codex/config.toml``, if any.

    The single constructor for this detection — used by
    :func:`detect_providers` and by callers that need to identify the
    detection on its own (e.g. the launch path checking whether the host
    config's custom default provider was dismissed by a Remove).

    :returns: A ``kind="cli-config"`` :class:`DetectedProvider` (stable name
        ``codex-<slug>``, e.g. ``"codex-databricks"``), or ``None`` when the
        config carries no custom, self-contained-auth default provider (see
        :func:`codex_config_custom_provider`).
    """
    codex_config = codex_config_custom_provider(_codex_config_path())
    if codex_config is None:
        return None
    return DetectedProvider(
        name=f"codex-{_slug(codex_config.provider_id)}",
        kind=CLI_CONFIG_KIND,
        family=OPENAI_FAMILY,
        source=f"~/.codex/config.toml provider {codex_config.provider_id!r}",
        model_provider=codex_config.provider_id,
        display_name=codex_config.display_name,
    )


def _slug(value: str) -> str:
    """Slugify a provider id into a config-friendly provider entry name part.

    :param value: A Codex provider id, e.g. ``"Databricks"`` or
        ``"My Proxy"``.
    :returns: A lowercase, hyphenated slug, e.g. ``"databricks"`` or
        ``"my-proxy"``; ``"provider"`` when nothing alphanumeric survives.
    """
    slug = "".join(ch if ch.isalnum() else "-" for ch in value.lower()).strip("-")
    while "--" in slug:
        slug = slug.replace("--", "-")
    # A provider id with no alphanumerics at all would otherwise produce an
    # empty entry name; "provider" keeps the synthesized name well-formed.
    return slug or "provider"


def claude_auth_has_credential(creds_path: Path) -> bool:
    """Return whether a Claude ``.credentials.json`` carries a usable login.

    The mirror of :func:`codex_auth_has_credential` for Claude Code, which
    stores its subscription OAuth credentials under a ``claudeAiOauth`` object
    (verified against a live file: ``accessToken``, ``refreshToken``,
    ``expiresAt`` as epoch **milliseconds**, ``scopes``, ``subscriptionType``).

    The access token is short-lived (~hours) and the CLI silently refreshes it
    from ``refreshToken``, so "expired" is the normal steady state — gating on
    ``expiresAt`` alone would flag a perfectly good login every time the token
    rolls over. A login therefore counts as usable when it parses and has a
    non-empty ``accessToken`` that is **either renewable** (a non-empty
    ``refreshToken``) **or** not yet expired (``expiresAt`` in the future). This
    rejects the empty / logged-out / malformed cases (matching the codex helper)
    without false-flagging a stale-but-refreshable token.

    Like the codex helper this is purely local (no network): it cannot detect a
    server-side *revocation* — only the harness's own login attempt can. Its job
    is to reject "no usable login," not to prove the token will authenticate.

    :param creds_path: Path to ``.credentials.json``, e.g.
        ``Path("~/.claude/.credentials.json").expanduser()``.
    :returns: ``True`` when the file carries a usable (present + renewable or
        unexpired) subscription login; ``False`` when missing, unreadable, not
        valid JSON, not an object, or carrying no usable credential.
    """
    try:
        raw = creds_path.read_text(encoding="utf-8")
    except OSError:
        return False
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return False
    if not isinstance(data, dict):
        return False
    oauth = data.get("claudeAiOauth")
    if not isinstance(oauth, dict):
        return False
    access_token = oauth.get("accessToken")
    if not (isinstance(access_token, str) and access_token.strip()):
        return False
    # Renewable: a refresh token means the CLI can mint a fresh access token
    # even if the current one has expired.
    refresh_token = oauth.get("refreshToken")
    if isinstance(refresh_token, str) and refresh_token.strip():
        return True
    # No refresh token — the access token must still be unexpired to be usable.
    expires_at = oauth.get("expiresAt")  # epoch milliseconds
    if isinstance(expires_at, (int, float)) and not isinstance(expires_at, bool):
        return expires_at > time.time() * 1000
    return False


def claude_managed_gateway(
    paths: tuple[Path, ...] | None = None,
) -> tuple[str | None, bool]:
    """Read the credential Claude Code applies from its managed settings chain.

    The single canonical parser for Claude Code's managed-settings credential,
    shared by ambient detection, the readiness gate, and the Smart-Routing
    gateway check (:func:`omnigent.harnesses.claude_native.main.managed_claude_gateway_signal`
    delegates here). A credential counts as delivered when the file carries a
    top-level ``apiKeyHelper`` (a token-printing command) or a truthy
    ``env.CLAUDE_CODE_USE_GATEWAY``.

    The **first readable, object-shaped** file decides, matching Claude Code's
    own precedence: a settings file that exists but pins no credential reports
    "none" rather than falling through to a lower-precedence file it would
    itself override.

    :param paths: Settings files to read, highest precedence first; defaults to
        :data:`CLAUDE_CODE_MANAGED_SETTINGS_PATHS`.
    :returns: ``(base_url, has_credential)`` from the first readable file, or
        ``(None, False)`` when none is present or parseable. ``base_url`` is the
        gateway ``env.ANTHROPIC_BASE_URL`` (``None`` when unset — a helper alone
        credentials api.anthropic.com); ``has_credential`` is whether Claude
        Code has a usable credential to apply at launch.
    """
    payload = read_claude_managed_settings(paths)
    if payload is None:
        return None, False
    raw_env = payload.get("env")
    env = raw_env if isinstance(raw_env, dict) else {}
    raw_base_url = env.get("ANTHROPIC_BASE_URL")
    base_url = raw_base_url.strip() if isinstance(raw_base_url, str) else None
    has_helper = bool(payload.get("apiKeyHelper"))
    use_gateway = str(env.get("CLAUDE_CODE_USE_GATEWAY", "")).strip().lower() not in (
        "",
        "0",
        "false",
    )
    return base_url or None, has_helper or use_gateway


def read_claude_managed_settings(
    paths: tuple[Path, ...] | None = None,
) -> dict[str, object] | None:
    """Return the managed settings file Claude Code applies, parsed.

    The first readable, object-shaped file decides, matching Claude Code's own
    precedence.

    :param paths: Settings files to read, highest precedence first; defaults to
        :data:`CLAUDE_CODE_MANAGED_SETTINGS_PATHS`.
    :returns: The parsed settings object, or ``None`` when no file is readable.
    """
    for path in CLAUDE_CODE_MANAGED_SETTINGS_PATHS if paths is None else paths:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(payload, dict):
            return payload
    return None


def claude_user_settings_path(
    cwd: str | Path | None = None, env: Mapping[str, str] | None = None
) -> Path:
    """Return the user settings path Claude Code reads from *cwd*.

    :param cwd: The CLI's working directory, e.g. ``"/home/user/repo"``;
        ``None`` means this process's working directory.
    :param env: The CLI's launch environment; ``None`` means this process's.
    :returns: ``$CLAUDE_CONFIG_DIR/settings.json`` when set, else
        ``~/.claude/settings.json``. Cowork mode selects ``cowork_settings.json``.
    """
    env = os.environ if env is None else env
    configured = env.get("CLAUDE_CONFIG_DIR")
    home = env.get("HOME") or str(claude_account_home_dir())
    config_dir = configured if configured is not None else os.path.join(home, ".claude")
    config_dir = unicodedata.normalize("NFC", config_dir)
    filename = (
        "cowork_settings.json"
        if env.get("CLAUDE_CODE_USE_COWORK_PLUGINS", "").lower() in {"1", "true", "yes", "on"}
        else "settings.json"
    )
    return claude_joined_path(Path(cwd) if cwd is not None else None, config_dir, filename)


def read_claude_user_settings(cwd: str | None = None) -> dict[str, object] | None:
    """Return Claude Code's user ``settings.json``, parsed.

    Uses a non-empty ``$CLAUDE_CONFIG_DIR/settings.json`` override, else
    ``~/.claude/settings.json``.
    As in Claude Code, ``~`` in ``CLAUDE_CONFIG_DIR`` is not expanded and a
    relative value is relative to the CLI's working directory.

    :param cwd: The CLI's working directory, e.g. ``"/home/user/repo"``;
        ``None`` means this process's working directory.
    :returns: The settings object, or ``None`` when the file is missing,
        unreadable, or not an object.
    """
    settings, _ = read_claude_user_settings_with_sources(cwd)
    return settings


def read_claude_user_settings_with_sources(
    cwd: str | None = None,
) -> tuple[dict[str, object] | None, tuple[Path, ...]]:
    """Read user settings and retain the directory and file actually selected."""
    configured = os.environ.get("CLAUDE_CONFIG_DIR")
    config_dir = Path(configured) if configured else Path.home() / ".claude"
    settings_path = Path(os.path.abspath(Path(cwd or "") / config_dir / "settings.json"))
    try:
        resolved_path = settings_path.resolve(strict=True)
        payload = json.loads(resolved_path.read_text(encoding="utf-8"))
    except (OSError, RuntimeError, ValueError):
        return None, ()
    if not isinstance(payload, dict):
        return None, ()
    sources = tuple(
        dict.fromkeys(
            (
                settings_path.parent.absolute(),
                settings_path.absolute(),
                resolved_path.parent,
                resolved_path,
            )
        )
    )
    return payload, sources


def claude_managed_env(paths: tuple[Path, ...] | None = None) -> dict[str, str]:
    """The ``env`` block Claude Code applies from its managed settings chain.

    Same precedence as :func:`claude_managed_gateway`: the first readable,
    object-shaped file decides, even when it carries no ``env``. Only
    non-empty string values are returned, stripped.

    :param paths: Settings files to read, highest precedence first; defaults to
        :data:`CLAUDE_CODE_MANAGED_SETTINGS_PATHS`.
    :returns: The managed environment, e.g. ``{"ANTHROPIC_BASE_URL": "https://…"}``,
        or ``{}`` when no file is readable.
    """
    for path in CLAUDE_CODE_MANAGED_SETTINGS_PATHS if paths is None else paths:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        raw_env = payload.get("env")
        env = raw_env if isinstance(raw_env, dict) else {}
        return {
            key: value.strip()
            for key, value in env.items()
            if isinstance(key, str) and isinstance(value, str) and value.strip()
        }
    return {}


def claude_managed_gateway_routes(paths: tuple[Path, ...] | None = None) -> str | None:
    """Return the non-Anthropic gateway Claude Code's managed settings pin, if any.

    Claude Code applies managed settings over the environment omnigent passes,
    so when this returns a URL it — not omnigent's provider config — decides
    where native Claude inference goes.

    :param paths: Settings files to read; defaults to
        :data:`CLAUDE_CODE_MANAGED_SETTINGS_PATHS`.
    :returns: The managed ``ANTHROPIC_BASE_URL``, or ``None`` when no credentialed
        managed gateway is configured or it points at Anthropic itself.
    """
    base_url, has_credential = claude_managed_gateway(paths)
    if not base_url or not has_credential:
        return None
    host = (urlsplit(base_url).hostname or "").lower()
    if host == "anthropic.com" or host.endswith(".anthropic.com"):
        return None
    return base_url


def claude_managed_model_picker(
    paths: tuple[Path, ...] | None = None,
) -> tuple[tuple[str, str], ...]:
    """Read a replacement model picker from Claude Code's managed settings."""
    for path in CLAUDE_CODE_MANAGED_SETTINGS_PATHS if paths is None else paths:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        picker = payload.get("modelPicker")
        if not isinstance(picker, dict) or picker.get("replaceBuiltInOptions") is not True:
            return ()
        options = picker.get("options")
        if not isinstance(options, list):
            return ()
        return tuple(
            (model.strip(), label.strip())
            for option in options
            if isinstance(option, dict)
            and isinstance((model := option.get("model")), str)
            and model.strip()
            and isinstance((label := option.get("label", model)), str)
            and label.strip()
        )
    return ()


def claude_managed_gateway_display_name(paths: tuple[Path, ...] | None = None) -> str | None:
    """A human label for the managed-settings credential, when one is delivered.

    Used by the setup / ``/model`` display layer to show the Claude credential
    as its actual backing (e.g. ``"Databricks Unity Gateway"``) rather than the
    generic ``"Subscription"``. Purely a display derivation from live managed
    settings — nothing is persisted.

    :param paths: Settings files to read; defaults to
        :data:`CLAUDE_CODE_MANAGED_SETTINGS_PATHS`.
    :returns: ``"Databricks Unity Gateway"`` for a recognized Databricks gateway,
        the gateway host for another gateway, ``"Claude Code gateway"`` for a
        credential with no pinned base URL, or ``None`` when no credential is
        delivered.
    """
    base_url, has_credential = claude_managed_gateway(paths)
    if not has_credential:
        return None
    if base_url is None:
        return "Claude Code gateway"
    # Lazy: the gateway-URL allowlist lives in its own module and is only
    # needed once a base URL is actually present.
    from omnigent.databricks_ai_gateway import is_databricks_ai_gateway_url

    if is_databricks_ai_gateway_url(base_url):
        return "Databricks Unity Gateway"
    return urlsplit(base_url).hostname or "Claude Code gateway"


def claude_code_platform_managed_settings_paths() -> tuple[Path, ...]:
    """The managed ``settings.json`` files Claude Code reads on this platform.

    Claude Code reads only its own platform's directory, so this skips the other POSIX
    one, and Windows paths on POSIX, which would resolve against the working directory.
    """
    other_platform_dir = (
        _CLAUDE_CODE_LINUX_MANAGED_DIR
        if sys.platform == "darwin"
        else _CLAUDE_CODE_MACOS_MANAGED_DIR
    )
    return tuple(
        path
        for path in CLAUDE_CODE_MANAGED_SETTINGS_PATHS
        if path.is_absolute() and path.parent != other_platform_dir
    )


def claude_code_managed_mcp_paths() -> tuple[Path, ...]:
    """Claude Code's enterprise MCP config, which sits beside its managed settings."""
    return tuple(
        path.with_name("managed-mcp.json")
        for path in claude_code_platform_managed_settings_paths()
    )


def claude_code_managed_mcp_present() -> bool:
    """Whether an enterprise MCP config is deployed, so Claude Code refuses ``--mcp-config``.

    Like Claude Code, an unreadable file still counts but an inaccessible directory
    does not, which is why this uses ``os.path.exists`` rather than ``Path.exists``.
    """
    return any(os.path.exists(path) for path in claude_code_managed_mcp_paths())


def _claude_login_detected() -> bool:
    """Return whether a usable Claude Code subscription login is present.

    File-first, with a macOS Keychain fallback. Claude Code stores its OAuth
    credential in ``~/.claude/.credentials.json`` on Linux but in the **macOS
    Keychain** on macOS — so the fast, no-subprocess file check
    (:func:`claude_auth_has_credential`) is accurate on Linux yet silently
    misses a real, working subscription on a Mac, where that file does not
    exist. That gap is why ``configure harnesses`` failed to auto-detect a
    Claude subscription that the same machine could sign in to without a web
    login (the CLI had already cached the credential in the Keychain).

    To close the gap without slowing the common path, this checks the file
    first and, only on macOS and only when the file check comes up empty, falls
    back to the authoritative CLI status check
    (:func:`omnigent.onboarding.harness_install.harness_cli_logged_in`, which
    runs ``claude auth status`` — the command that reads wherever the CLI
    actually stored the credential, Keychain included). The fallback costs one
    subprocess and runs only on macOS when the file is absent (the normal macOS
    case), so Linux detection stays purely file-based and subprocess-free.

    The fallback is a no-op when the ``claude`` binary is not on ``PATH``
    (``harness_cli_logged_in`` returns ``False`` there), so a Keychain
    credential is detected only when the CLI that wrote it is still installed.

    :returns: ``True`` when a usable Claude subscription login is present — via
        the credentials file on any platform, or via the macOS Keychain through
        the CLI status fallback; ``False`` otherwise.
    """
    if claude_auth_has_credential(_claude_credentials_path()):
        return True
    if sys.platform == "darwin":
        # macOS stores the Claude OAuth token in the Keychain, not the file
        # checked above. Ask the CLI itself (``claude auth status`` reads the
        # Keychain) rather than reimplement Keychain access here. Lazy import
        # keeps this module's import graph light and pays nothing off-macOS.
        from omnigent.onboarding.harness_install import harness_cli_logged_in

        return harness_cli_logged_in(ANTHROPIC_FAMILY)
    return False


def _ollama_listener_check_mode() -> str:
    """Return the ``OMNIGENT_OLLAMA_LISTENER_CHECK`` mode.

    Unset or unrecognized values select the default (``strict``), so a typo
    never weakens the owner check.
    """
    value = os.environ.get(OLLAMA_LISTENER_CHECK_ENV, "").strip().lower()
    if value in (_LISTENER_CHECK_OFF, _LISTENER_CHECK_FOREIGN, _LISTENER_CHECK_STRICT):
        return value
    return _LISTENER_CHECK_DEFAULT


def _decode_proc_net_address(
    hex_address: str,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Decode a ``/proc/net/tcp*`` local address.

    The kernel prints each 32-bit word of the address as a host-order
    integer, so each word is packed back in native order to recover the
    network-order bytes.
    """
    if len(hex_address) not in (8, 32):
        return None
    try:
        raw = b"".join(
            struct.pack("=I", int(hex_address[index : index + 8], 16))
            for index in range(0, len(hex_address), 8)
        )
    except ValueError:
        return None
    return ipaddress.ip_address(raw)


def _proc_net_listener_uids(port: int, proc_net_dir: Path = _PROC_NET_DIR) -> list[int] | None:
    """Return the owner uids of Linux listeners that ``127.0.0.1:port`` reaches.

    :returns: One uid per matching listening socket in this network
        namespace; ``None`` when neither ``tcp`` nor ``tcp6`` can be read.
    """
    uids: list[int] = []
    readable = False
    for table in ("tcp", "tcp6"):
        try:
            lines = (proc_net_dir / table).read_text().splitlines()
        except FileNotFoundError:
            continue
        except OSError:
            return None
        readable = True
        for line in lines[1:]:
            fields = line.split()
            if len(fields) < 8 or fields[3] != _PROC_TCP_LISTEN_STATE:
                continue
            address_hex, _, port_hex = fields[1].partition(":")
            try:
                if int(port_hex, 16) != port:
                    continue
                uid = int(fields[7])
            except ValueError:
                continue
            if _decode_proc_net_address(address_hex) in _LOOPBACK_IPV4_REACHABLE_BINDS:
                uids.append(uid)
    return uids if readable else None


def _parse_lsof_listener_uids(output: str, port: int) -> list[int]:
    """Parse ``lsof -F un`` output into owner uids of matching listeners."""
    uids: list[int] = []
    uid: int | None = None
    for line in output.splitlines():
        if line.startswith("p"):
            uid = None
        elif line.startswith("u"):
            try:
                uid = int(line[1:])
            except ValueError:
                uid = None
        elif line.startswith("n") and uid is not None:
            host, _, port_text = line[1:].rpartition(":")
            if port_text != str(port):
                continue
            host = host.strip("[]")
            if host == "*":
                uids.append(uid)
                continue
            try:
                address = ipaddress.ip_address(host)
            except ValueError:
                continue
            if address in _LOOPBACK_IPV4_REACHABLE_BINDS:
                uids.append(uid)
    return uids


def _lsof_listener_uids(port: int) -> list[int] | None:
    """Return the owner uids of listeners on ``port`` visible to ``lsof``.

    Without privileges ``lsof`` may not list other accounts' sockets, so an
    empty result means the owner is unknown, not that the port is free.
    """
    lsof = shutil.which("lsof") or ("/usr/sbin/lsof" if Path("/usr/sbin/lsof").exists() else None)
    if lsof is None:
        return None
    try:
        completed = subprocess.run(
            [lsof, "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fun"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=_LSOF_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return _parse_lsof_listener_uids(completed.stdout, port)


def _listener_uids(port: int) -> list[int] | None:
    """Return owner uids of the listeners ``127.0.0.1:port`` reaches, or ``None``."""
    if sys.platform.startswith("linux"):
        return _proc_net_listener_uids(port)
    if os.name == "posix":
        return _lsof_listener_uids(port)
    return None


def _listing_shows_all_accounts() -> bool:
    """Return whether the listener listing covers sockets of every account.

    ``/proc/net`` lists every socket in the network namespace to any reader. On
    other POSIX hosts, ``lsof`` hides other accounts' sockets unless it runs as
    root, so a listing from a non-root run can't prove a listener is ours.
    """
    if sys.platform.startswith("linux"):
        return True
    return os.name == "posix" and os.geteuid() == 0


def _trusted_listener_uids() -> frozenset[int]:
    """Return the accounts whose listener is accepted as the user's Ollama."""
    trusted = {os.geteuid(), 0}
    try:
        # POSIX-only: Windows has no pwd, and this module loads there too.
        import pwd

        trusted.add(pwd.getpwnam(_OLLAMA_SERVICE_ACCOUNT).pw_uid)
    except (ImportError, KeyError):
        pass
    return frozenset(trusted)


def _has_passwd_entry(uid: int) -> bool:
    """Return whether ``uid`` names an account in this host's passwd database.

    Errs toward ``True`` where passwd is unavailable (Windows), so an unknown
    owner is never promoted to trusted.
    """
    try:
        # POSIX-only, as in _trusted_listener_uids.
        import pwd
    except ImportError:
        return True
    try:
        pwd.getpwuid(uid)
    except KeyError:
        return False
    return True


_SUBUID_PATH = Path("/etc/subuid")


def _other_accounts_subuid_ranges() -> list[tuple[int, int]]:
    """Return ``(start, count)`` subordinate uid ranges ``/etc/subuid`` gives other accounts.

    A rootless user namespace's processes show up on the host under a uid from
    its owner's range. Ranges served by NSS instead of the file aren't listed.
    """
    names = {str(os.geteuid())}
    try:
        # POSIX-only, as in _trusted_listener_uids.
        import pwd

        names.add(pwd.getpwuid(os.geteuid()).pw_name)
    except (ImportError, KeyError):
        pass
    try:
        lines = _SUBUID_PATH.read_text().splitlines()
    except OSError:
        return []
    ranges = []
    for line in lines:
        parts = line.strip().split(":")
        if len(parts) != 3 or parts[0] in names:
            continue
        try:
            ranges.append((int(parts[1]), int(parts[2])))
        except ValueError:
            continue
    return ranges


def _in_other_accounts_subuid_range(uid: int, ranges: list[tuple[int, int]]) -> bool:
    return any(start <= uid < start + count for start, count in ranges)


def _unmapped_listener_uids() -> frozenset[int]:
    """Return uids that stand for an account outside this user namespace.

    Inside a child user namespace, sockets owned by unmapped accounts show the
    kernel's overflow uid, which identifies no one, so it is treated as an
    unknown owner rather than a foreign one.
    """
    if not sys.platform.startswith("linux"):
        return frozenset()
    try:
        uid_map = Path("/proc/self/uid_map").read_text().split()
    except OSError:
        uid_map = []
    if uid_map == ["0", "0", "4294967295"]:
        return frozenset()
    try:
        overflow_uid = int(Path("/proc/sys/kernel/overflowuid").read_text().strip())
    except (OSError, ValueError):
        overflow_uid = 65534
    return frozenset({overflow_uid})


def _ollama_listener_owner() -> ListenerOwner:
    """Classify who owns the listeners that ``127.0.0.1:11434`` reaches.

    :returns: ``"foreign"`` when any visible listener belongs to another
        account (a listing is valid evidence even when partial). ``"trusted"``
        only when the listing covers every account and each listener belongs
        to a trusted account. ``"unknown"`` otherwise: no listing, an
        overflow uid from an unmapped account, or a non-root ``lsof`` run.
    """
    uids = _listener_uids(_OLLAMA_PORT)
    if not uids:
        return "unknown"
    trusted = _trusted_listener_uids()
    unmapped = _unmapped_listener_uids()
    # A uid with no passwd entry is a container's or DynamicUser service account,
    # a uid from the user's own rootless namespace, or one from another account's.
    # The explicit ``foreign`` opt-in trusts it. Strict treats it as foreign only
    # inside another account's /etc/subuid range, and otherwise leaves it unknown,
    # which is not adopted.
    no_passwd = frozenset(uid for uid in uids if not _has_passwd_entry(uid))
    if _ollama_listener_check_mode() == _LISTENER_CHECK_FOREIGN:
        trusted = trusted | no_passwd
    else:
        other_ranges = _other_accounts_subuid_ranges() if no_passwd else []
        unmapped = unmapped | frozenset(
            uid for uid in no_passwd if not _in_other_accounts_subuid_range(uid, other_ranges)
        )
    if any(uid not in trusted and uid not in unmapped for uid in uids):
        return "foreign"
    if not _listing_shows_all_accounts():
        return "unknown"
    if any(uid not in trusted for uid in uids):
        return "unknown"
    return "trusted"


# Verdict cache. Only a foreign listener is remembered, and only briefly: a
# stale foreign verdict fails closed, and expiring it lets a long-running REPL,
# server or host adopt the user's own Ollama once the other account's listener
# is gone. A trusted verdict is re-read on every pass, because a cached trusted
# verdict would let a listener that takes over the port inherit the user's trust.
_FOREIGN_VERDICT_TTL_S = 60.0
_foreign_listener_seen_at: float | None = None


def _ollama_connects() -> bool:
    """Return whether something accepts a TCP connection on ``127.0.0.1:11434``."""
    try:
        with socket.create_connection((_OLLAMA_HOST, _OLLAMA_PORT), timeout=_OLLAMA_PROBE_TIMEOUT):
            pass
    except OSError:
        return False
    return True


def _ollama_owner_for_adoption() -> ListenerOwner:
    """Return the owner verdict that decides whether the connectable listener is adopted.

    A listing that can't cover every account (a non-root ``lsof`` run, Windows)
    can't reach ``trusted``, and a non-root ``lsof`` shows no other account's
    sockets, so it can't reach ``foreign`` either. The lookup is skipped rather
    than spending an ``lsof`` call (up to ``_LSOF_TIMEOUT``) on ``unknown``.
    """
    global _foreign_listener_seen_at
    now = time.monotonic()
    if (
        _foreign_listener_seen_at is not None
        and now - _foreign_listener_seen_at < _FOREIGN_VERDICT_TTL_S
    ):
        return "foreign"
    _foreign_listener_seen_at = None
    if not _listing_shows_all_accounts():
        return "unknown"
    owner = _ollama_listener_owner()
    if owner == "foreign":
        _foreign_listener_seen_at = now
    return owner


def _ollama_reachable() -> bool:
    """Return whether the user's own local Ollama server accepts connections.

    Performs a single short-timeout connect to ``127.0.0.1:11434``, then
    checks which account owns the listening socket (see
    :func:`_ollama_listener_owner` and ``OMNIGENT_OLLAMA_LISTENER_CHECK``).
    Isolated in its own helper so tests can monkeypatch it without real
    network I/O.

    :returns: ``True`` when ``127.0.0.1:11434`` accepts a TCP connection and
        the listener passes the owner check, ``False`` on refusal, timeout,
        any socket error, or a listener the owner check does not accept.
    """
    if not _ollama_connects():
        return False
    mode = _ollama_listener_check_mode()
    if mode == _LISTENER_CHECK_OFF:
        return True
    owner = _ollama_owner_for_adoption()
    if owner == "trusted":
        return True
    if owner == "foreign":
        _logger.warning(
            "Not using the server on 127.0.0.1:%d as Ollama: its listener belongs to another"
            " account; if it is yours, set %s=foreign",
            _OLLAMA_PORT,
            OLLAMA_LISTENER_CHECK_ENV,
        )
        return False
    adopted = mode == _LISTENER_CHECK_FOREIGN
    _logger.info(
        "Ollama listener owner could not be verified on 127.0.0.1:%d"
        " (platform=%s, mode=%s, adopted=%s)%s",
        _OLLAMA_PORT,
        sys.platform,
        mode,
        adopted,
        "" if adopted else f"; to use it set {OLLAMA_LISTENER_CHECK_ENV}=foreign",
    )
    return adopted


# One-shot prewarmed detection result, produced by
# :func:`prewarm_detect_providers` and consumed by the next
# :func:`detect_providers` call. Guarded by ``_prewarm_lock``.
_prewarm_lock = threading.Lock()
_prewarmed_detection: concurrent.futures.Future[list[DetectedProvider]] | None = None


def prewarm_detect_providers() -> None:
    """Start :func:`detect_providers` on a background thread.

    The next ``detect_providers()`` call consumes the result instead of
    re-running the sweep — on macOS the Claude Keychain fallback shells out
    to ``claude auth status`` (~0.6-0.9s), which a claude-native runner
    would otherwise pay inside terminal creation while the user watches the
    "Starting up…" spinner.

    One-shot by design: the result is a point-in-time snapshot, so only the
    first detection after the prewarm uses it and later calls run fresh.
    Call it only from short-lived processes (the runner) where the prewarm
    and its consumer are seconds apart. No-op when a prewarm is already
    pending.
    """
    global _prewarmed_detection
    with _prewarm_lock:
        if _prewarmed_detection is not None:
            return
        future: concurrent.futures.Future[list[DetectedProvider]] = concurrent.futures.Future()
        _prewarmed_detection = future

    def _run() -> None:
        try:
            future.set_result(_detect_providers_now())
        except BaseException as exc:  # the future must always complete
            future.set_exception(exc)

    try:
        threading.Thread(target=_run, name="ambient-detect-prewarm", daemon=True).start()
    except RuntimeError as exc:
        # A missing worker must not abort startup or strand the detection consumer.
        future.set_exception(exc)


def detect_providers() -> list[DetectedProvider]:
    """Detect credentials already present on the machine.

    Consumes (one-shot) a pending :func:`prewarm_detect_providers` result
    when one exists, waiting for it to finish if needed; otherwise runs the
    sweep inline.

    Checks, in a stable priority order:

    1. Vendor API keys in the environment, via
       :data:`omnigent.onboarding.providers.PROVIDER_ENV_VARS`. Only
       variables that are set and non-empty are reported, in the order they
       appear in ``PROVIDER_ENV_VARS``.
    2. A logged-in Claude CLI — ``~/.claude/.credentials.json`` carries a
       usable login (see :func:`claude_auth_has_credential`), or, on macOS,
       the credential lives in the Keychain and ``claude auth status`` reports
       a login (see :func:`_claude_login_detected`).
    3. A custom, auth-carrying model provider in ``~/.codex/config.toml``
       (see :func:`codex_config_custom_provider`) — e.g. the Databricks AI
       Gateway provider that a Codex setup writes. Ordered
       before the codex login check so the auto-default matches Codex's own
       resolution (config.toml's default provider beats auth.json).
    4. A logged-in Codex CLI (``~/.codex/auth.json`` exists *and* carries a
       usable credential — see :func:`codex_auth_has_credential`).
    5. A reachable local Ollama (``127.0.0.1:11434`` TCP-connectable, with a
       listener verified as owned by the user, root, or the Ollama service account; see
       :func:`_ollama_reachable`).

    No network I/O is performed except the single Ollama probe (see
    :func:`_ollama_reachable`). On macOS, a ``claude auth status`` subprocess
    may run as the Claude Keychain fallback (see :func:`_claude_login_detected`).

    :returns: One :class:`DetectedProvider` per credential found, in the
        priority order above. Empty when nothing is detected.
    """
    global _prewarmed_detection
    with _prewarm_lock:
        prewarmed = _prewarmed_detection
        _prewarmed_detection = None
    if prewarmed is not None:
        try:
            return prewarmed.result()
        except Exception:
            # A failed speculative sweep must never make detection worse —
            # fall through to a fresh one.
            pass
    return _detect_providers_now()


def _detect_providers_now() -> list[DetectedProvider]:
    """Run the ambient-credential sweep (see :func:`detect_providers`)."""
    detected: list[DetectedProvider] = []

    # 1. Environment API keys.
    for provider, env_var in PROVIDER_ENV_VARS.items():
        # Only surface providers we can map to a family decision; other
        # PROVIDER_ENV_VARS entries (mistral, groq, ...) are not part of
        # the model-selection surface yet.
        if provider not in _ENV_KEY_FAMILY:
            continue
        resolved = getenv_nonempty_with_omnigent_prefix(env_var)
        if resolved is None:
            continue
        actual_env_var, _value = resolved
        detected.append(
            DetectedProvider(
                name=provider,
                kind=KEY_KIND,
                family=_ENV_KEY_FAMILY[provider],
                source=f"${actual_env_var}",
            )
        )

    # 1b. Claude Code on Vertex AI — the CLI reads three env vars for GCP auth.
    # Detected separately from plain API keys because Vertex uses GCP ADC
    # (no Anthropic key), so none of the PROVIDER_ENV_VARS entries cover it.
    _vertex_truthy = ("1", "true", "yes")
    if (
        os.environ.get("CLAUDE_CODE_USE_VERTEX", "").strip().lower() in _vertex_truthy
        and os.environ.get("ANTHROPIC_VERTEX_PROJECT_ID", "").strip()
        and os.environ.get("CLOUD_ML_REGION", "").strip()
    ):
        detected.append(
            DetectedProvider(
                name="vertex-claude",
                kind=KEY_KIND,
                family=ANTHROPIC_FAMILY,
                source="$CLAUDE_CODE_USE_VERTEX",
            )
        )

    # 2. Claude Code credential. Prefer the managed-settings gateway — read
    #    straight from the enterprise settings file (no subprocess, works on
    #    Linux where there is no Keychain, and it is what Claude Code actually
    #    applies at launch). Fall back to a CLI login otherwise (which on macOS
    #    reads the Keychain via ``claude auth status``). Either way it is
    #    surfaced as a ``subscription``: the credential lives in Claude Code's
    #    own files and Claude Code applies it itself, so omnigent must NOT adopt
    #    a gateway/cli-config provider shape for it — native routing defers to
    #    Claude Code's settings (a subscription resolves to "no override"), and
    #    the in-process SDK falls back to its own auth. Persisting a new shape
    #    here is exactly what a released/stale runner's parser rejects.
    if claude_managed_gateway()[1]:
        detected.append(
            DetectedProvider(
                name="claude",
                kind=SUBSCRIPTION_KIND,
                family=ANTHROPIC_FAMILY,
                source="Claude Code managed settings",
            )
        )
    elif _claude_login_detected():
        detected.append(
            DetectedProvider(
                name="claude",
                kind=SUBSCRIPTION_KIND,
                family=ANTHROPIC_FAMILY,
                source="claude CLI login",
            )
        )

    # 3. A custom model provider in ~/.codex/config.toml (e.g. the
    #    Databricks Unity Gateway, whose setup writes config.toml only, never
    #    auth.json, so the login check below cannot see it). Ordered BEFORE the
    #    codex login check so that on a machine with both, the auto-default
    #    matches what a plain ``codex`` invocation does: config.toml's default
    #    model_provider wins over auth.json.
    codex_config_det = codex_config_detection()
    if codex_config_det is not None:
        detected.append(codex_config_det)

    # 4. Codex CLI login. Existence alone is not enough — an empty or
    #    logged-out ``auth.json`` carries no usable credential, and adopting it
    #    as a subscription would plant a phantom default that shadows a real
    #    configured credential and strands Codex at its own login screen. See
    #    ``codex_auth_has_credential``.
    if codex_auth_has_credential(_codex_auth_path()):
        detected.append(
            DetectedProvider(
                name="codex",
                kind=SUBSCRIPTION_KIND,
                family=OPENAI_FAMILY,
                source="codex CLI login",
            )
        )

    # 5. Local Ollama.
    if _ollama_reachable():
        detected.append(
            DetectedProvider(
                name="ollama",
                kind=LOCAL_KIND,
                family=OPENAI_FAMILY,
                source=_OLLAMA_URL,
            )
        )

    return detected
