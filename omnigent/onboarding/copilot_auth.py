"""GitHub Copilot token storage for ``omnigent setup`` and the runtime.

Copilot authenticates against GitHub's Copilot backend with a **GitHub token**
by default. It can instead route through the Databricks Unity Gateway when a
Databricks provider or an Anthropic- or OpenAI-compatible provider is selected (see
:func:`omnigent.runtime.workflow._build_copilot_spawn_env` and
:func:`copilot_databricks_default_provider`). The GitHub token has no
``providers:`` family entry, but a user should still be able to register a
Copilot token once through ``omnigent setup`` rather than exporting it in every
shell.

This module is that home. The token is stored exactly like the api-key
providers' secrets — in the omnigent secret store (OS keychain, else a ``0600``
JSON file; see :mod:`omnigent.onboarding.secrets`) — and referenced from a
dedicated top-level ``copilot:`` block in ``~/.omnigent/config.yaml``::

    copilot:
      github_token_ref: keychain:copilot   # or env:GH_TOKEN

The reference is resolved with the same :func:`resolve_secret` resolver the
provider families use. A dedicated block (rather than the shared global
``auth:`` block) is required because ``auth:`` is the *gateway* credential the
SDK harnesses inherit when their spec declares no auth — a Copilot token parked
there would be mis-consumed by claude-sdk / codex / pi / openai-agents.

Accepted token types mirror what the Copilot CLI/SDK honors: a fine-grained PAT
(``github_pat_``) with the "Copilot Requests" permission, or an OAuth token from
the GitHub CLI (``gho_``) / Copilot CLI app. Classic PATs (``ghp_``) are NOT
accepted by Copilot.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
from pathlib import Path
from typing import Any

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.models.model_catalog import model_family_token
from omnigent.onboarding.extra_install import extra_install_command
from omnigent.onboarding.provider_config import (
    ANTHROPIC_FAMILY,
    DATABRICKS_KIND,
    GATEWAY_KIND,
    KEY_KIND,
    LOCAL_KIND,
    OPENAI_FAMILY,
    ProviderEntry,
    get_default_provider,
    load_config,
    load_providers,
    resolve_secret,
)

# The secret-store name (and thus ``keychain:<name>``) under which a Copilot
# GitHub token is stored — stable so the setup flow and the resolver agree.
COPILOT_SECRET_NAME = "copilot"

# The dedicated top-level config block and the field that references the token.
COPILOT_CONFIG_KEY = "copilot"
_TOKEN_REF_FIELD = "github_token_ref"
_TOKEN_FIELD = "github_token"
_HOST_FIELD = "github_host"
_BACKEND_FIELD = "backend"
_DATABRICKS_PROVIDER_FIELD = "databricks_provider"
_PROVIDER_FIELD = "provider"

# Values of ``copilot.backend``. Absent means "auto": a stored Copilot token
# wins over a default Databricks provider (which is used for an unset or
# ``databricks-*`` model), and ambient GitHub credentials only matter when
# neither is configured, so GitHub-token users see no change.
COPILOT_BACKEND_DATABRICKS = "databricks"
COPILOT_BACKEND_GITHUB = "github"
# ``backend: provider`` routes Copilot through the ``providers:`` entry named by
# ``copilot.provider`` (a key / gateway / local provider).
COPILOT_BACKEND_PROVIDER = "provider"

# Provider kinds whose inline anthropic / openai families Copilot can call.
COPILOT_COMPATIBLE_PROVIDER_KINDS = frozenset({KEY_KIND, GATEWAY_KIND, LOCAL_KIND})

# The Copilot CLI's own GHE hostname override (``copilot help environment``). It
# wins over ``GH_HOST``, so setting only this leaves a user's ``gh`` host alone.
COPILOT_HOST_ENV_VAR = "COPILOT_GH_HOST"

# Shown when a token-less Copilot session cannot start and no CLI login exists.
COPILOT_LOGIN_HINT = (
    "Run `copilot login` on this host, or set a GitHub token "
    "(COPILOT_GITHUB_TOKEN / GH_TOKEN, or `omnigent setup`)."
)

# Ambient GitHub-token env vars, in the precedence the Copilot CLI/SDK honors.
COPILOT_TOKEN_ENV_VARS = ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN")

# Token-shape prefixes Copilot accepts. The check is deliberately *soft* — a
# user may force a non-matching value through — so a future prefix change can
# never lock anyone out of their own token. Classic ``ghp_`` PATs are excluded
# because Copilot rejects them.
_GITHUB_TOKEN_PREFIXES = ("github_pat_", "gho_", "ghu_", "ghs_")


def gh_cli_github_token(host: str | None = None) -> str | None:
    """Return the ``gh`` CLI's stored OAuth token, or ``None`` if unavailable.

    The Copilot CLI honors a ``gh`` login only by reading ``oauth_token`` out of
    ``~/.config/gh/hosts.yml``. On macOS (and any host with a working credential
    helper) ``gh`` keeps the token in the OS keychain and omits it from that
    file, so a logged-in user still looks credential-less to Copilot. Asking
    ``gh`` itself works on every platform.

    :param host: GitHub hostname to fetch the token for, e.g. ``"acme.ghe.com"``;
        ``None`` lets ``gh`` pick its default host.
    :returns: The token, or ``None`` when ``gh`` is absent, logged out, or fails.
    """
    argv = ["gh", "auth", "token"]
    if host:
        argv += ["--hostname", host]
    try:
        completed = subprocess.run(argv, capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    token = completed.stdout.strip()
    return token if completed.returncode == 0 and token else None


def _copilot_cli_config() -> dict[str, Any]:
    """Return the Copilot CLI's ``config.json`` (empty when missing or malformed)."""
    home = os.environ.get("COPILOT_HOME")
    path = (Path(home) if home else Path.home() / ".copilot") / "config.json"
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError:
        return {}
    # The CLI writes ``//`` comment lines above the JSON body.
    body = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("//"))
    try:
        data = json.loads(body)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _bare_host(host: object) -> str:
    text = host.strip() if isinstance(host, str) else ""
    return text.removeprefix("https://").removeprefix("http://").rstrip("/").lower()


def copilot_cli_login_present(host: str | None = None) -> bool:
    """Return whether ``copilot login`` has recorded a user for *host*.

    Only login and host labels are read from the CLI config; the token itself
    lives in the OS credential store and is never touched.

    :param host: GitHub hostname to match; ``None`` means ``github.com``.
    """
    config = _copilot_cli_config()
    logged_in = config.get("loggedInUsers")
    users = [config.get("lastLoggedInUser"), *(logged_in if isinstance(logged_in, list) else [])]
    wanted = _bare_host(host) if host else "github.com"
    return any(
        isinstance(user, dict) and user.get("login") and _bare_host(user.get("host")) == wanted
        for user in users
    )


def looks_like_github_copilot_token(value: str) -> bool:
    """Return whether *value* has the shape of a Copilot-capable GitHub token.

    :param value: A pasted/typed candidate token, e.g. ``"gho_AbC123"`` or
        ``"github_pat_..."``.
    :returns: ``True`` when *value* starts with a known Copilot-capable prefix
        (a fine-grained PAT or an OAuth token); ``False`` for an empty string or
        a classic ``ghp_`` PAT (which Copilot rejects).
    """
    return value.startswith(_GITHUB_TOKEN_PREFIXES)


# The OPTIONAL pip extra that ships the Copilot SDK (``github-copilot-sdk``,
# imported as ``copilot``) — not in the default install, so the ``copilot:``
# token can be set with no SDK present. Setup surfaces the command verbatim when
# the extra is missing. Mirrors cursor's ``CURSOR_EXTRA`` / antigravity's
# ``ANTIGRAVITY_EXTRA``. The name carries literal brackets — markup-rendered
# surfaces must escape it.
COPILOT_EXTRA = "copilot"


def copilot_sdk_installed() -> bool:
    """Return whether the Copilot SDK (the optional extra) is importable.

    The executor imports it lazily on the first turn
    (:mod:`omnigent.inner.copilot_executor`), so a token can be set with no SDK;
    setup uses this to detect that and offer to install it. The
    ``github-copilot-sdk`` package is imported as ``copilot``. Mirrors
    :func:`omnigent.onboarding.cursor_auth.cursor_sdk_installed` /
    :func:`omnigent.onboarding.antigravity_auth.antigravity_sdk_installed`:
    :func:`importlib.util.find_spec` avoids importing the heavy SDK, and the
    guard catches the ``ModuleNotFoundError`` it raises when a parent package is
    absent.

    :returns: ``True`` when ``copilot`` is importable.
    """
    try:
        return importlib.util.find_spec("copilot") is not None
    except ModuleNotFoundError:
        # Guard like the cursor/antigravity checks: find_spec can raise (not
        # return None) when a parent package is absent.
        return False


def copilot_install_command() -> list[str]:
    """Return the argv that installs the ``copilot`` extra into this env.

    Delegates to :func:`~omnigent.onboarding.extra_install.extra_install_command`
    which detects ``uv tool`` / ``uv`` / ``pip`` installs automatically.

    :returns: The install argv.
    """
    return extra_install_command(COPILOT_EXTRA)


def install_copilot_sdk() -> bool:
    """Install the ``copilot`` extra; return whether the SDK is now present.

    Shells out to :func:`copilot_install_command` and re-checks
    :func:`copilot_sdk_installed`; pip/uv output is not captured so failures are
    visible. Mirrors :func:`omnigent.onboarding.cursor_auth.install_cursor_sdk`.

    :returns: ``True`` when ``copilot`` is importable after the attempt;
        ``False`` if the process failed to spawn, timed out, or the SDK is still
        absent.
    """
    try:
        subprocess.run(copilot_install_command(), check=False, timeout=600)
    except (OSError, subprocess.TimeoutExpired):
        return False
    # Invalidate import caches so a just-installed package is seen without
    # restarting the process.
    importlib.invalidate_caches()
    return copilot_sdk_installed()


def copilot_github_token_ref(config: dict[str, object] | None = None) -> str | None:
    """Return the configured Copilot GitHub-token secret reference, if any.

    Reads the dedicated ``copilot:`` block of the global config. Both the
    ``github_token_ref`` (``keychain:`` / ``env:``) and an inline ``github_token``
    (``$VAR`` / literal) shapes are accepted so a hand-edited config works too;
    ``github_token_ref`` wins when both are present.

    :param config: A pre-loaded config mapping; ``None`` loads
        ``~/.omnigent/config.yaml`` via :func:`load_config`.
    :returns: The secret reference, e.g. ``"keychain:copilot"`` or
        ``"env:GH_TOKEN"``, or ``None`` when no Copilot token is configured.
    """
    cfg = load_config() if config is None else config
    block = cfg.get(COPILOT_CONFIG_KEY)
    if not isinstance(block, dict):
        return None
    ref = block.get(_TOKEN_REF_FIELD) or block.get(_TOKEN_FIELD)
    return ref if isinstance(ref, str) and ref else None


def resolve_copilot_github_token(config: dict[str, object] | None = None) -> str | None:
    """Resolve the configured Copilot GitHub token to its plaintext value, softly.

    Looks up the ``copilot:`` block's secret reference and resolves it via
    :func:`resolve_secret`. Unlike :func:`resolve_secret`, this **never raises**:
    a missing block or an unresolvable reference (deleted keychain entry, unset
    env var) returns ``None`` so the caller — the copilot spawn-env builder and
    the setup readout — can fall back to an inherited ``GH_TOKEN`` instead of
    crashing a run.

    :param config: A pre-loaded config mapping; ``None`` loads the global config.
    :returns: The plaintext GitHub token, or ``None`` when none is configured or
        it cannot be resolved.
    """
    ref = copilot_github_token_ref(config)
    if ref is None:
        return None
    try:
        return resolve_secret(ref)
    except OmnigentError:
        return None


def copilot_github_token_configured(config: dict[str, object] | None = None) -> bool:
    """Return whether a usable Copilot GitHub token is configured.

    ``True`` only when the ``copilot:`` block names a reference **and** it
    resolves — a dangling reference reads as not-configured so the setup readout
    never claims a credential the runtime can't actually use.

    :param config: A pre-loaded config mapping; ``None`` loads the global config.
    :returns: ``True`` when a Copilot GitHub token is configured and resolvable.
    """
    return resolve_copilot_github_token(config) is not None


def copilot_github_host(config: dict[str, object] | None = None) -> str | None:
    """Return the configured GitHub Enterprise hostname, if any.

    Reads ``copilot.github_host`` from the global config. Organizations reaching
    Copilot through a GHE (data-residency) instance need auth and API calls
    pointed at their own host rather than ``github.com``.

    :param config: A pre-loaded config mapping; ``None`` loads the global config.
    :returns: The hostname (e.g. ``"acme.ghe.com"``), or ``None`` when unset.
        A scheme, if pasted, is stripped — the CLI wants a bare hostname.
    """
    cfg = load_config() if config is None else config
    block = cfg.get(COPILOT_CONFIG_KEY)
    if not isinstance(block, dict):
        return None
    host = block.get(_HOST_FIELD)
    if not isinstance(host, str) or not host.strip():
        return None
    return host.strip().removeprefix("https://").removeprefix("http://").rstrip("/")


def copilot_github_host_settings(host: str | None) -> dict[str, object]:
    """Build the ``{"copilot": {...}}`` settings dict recording *host*.

    Preserves the existing token reference: the saver replaces the whole
    ``copilot:`` block, so dropping the token here would unset it.

    :param host: The GHE hostname to record; ``None`` / empty clears the field.
    :returns: The ``copilot:`` block to persist.
    """
    block: dict[str, object] = _copilot_backend_fields()
    ref = copilot_github_token_ref()
    if ref is not None:
        block[_TOKEN_REF_FIELD] = ref
    if host and host.strip():
        block[_HOST_FIELD] = host.strip()
    return {COPILOT_CONFIG_KEY: block}


def copilot_token_removal_settings() -> dict[str, object] | None:
    """Return the ``copilot:`` block that must remain after removing the token.

    Preserves ``github_host``: the saver replaces the whole block, so unsetting
    it wholesale would silently discard a configured GHE host.

    :returns: The block to persist, or ``None`` when nothing is left to keep and
        the whole ``copilot:`` key can be unset. A chosen backend is kept too.
    """
    block = _copilot_backend_fields()
    host = copilot_github_host()
    if host:
        block[_HOST_FIELD] = host
    return {COPILOT_CONFIG_KEY: block} if block else None


def copilot_github_token_settings(ref: str) -> dict[str, object]:
    """Build the ``{"copilot": {...}}`` settings dict that records *ref*.

    Handed to :func:`omnigent.cli._save_global_config` (a shallow update, so it
    replaces the whole ``copilot:`` block) to persist the reference.

    Preserves any configured ``github_host`` — the saver replaces the whole
    ``copilot:`` block, so omitting it here would silently unset the GHE host.

    :param ref: The secret reference to record, e.g. ``"keychain:copilot"`` or
        ``"env:GH_TOKEN"``.
    :returns: ``{"copilot": {"github_token_ref": ref, ...}}``.
    """
    block: dict[str, object] = {_TOKEN_REF_FIELD: ref, **_copilot_backend_fields()}
    host = copilot_github_host()
    if host is not None:
        block[_HOST_FIELD] = host
    return {COPILOT_CONFIG_KEY: block}


def _copilot_backend_fields(config: dict[str, object] | None = None) -> dict[str, object]:
    """Return the backend-selection fields of the ``copilot:`` block.

    The saver replaces the whole ``copilot:`` block, so every writer must carry
    these over or a token / host edit would silently reset the backend choice.

    :param config: A pre-loaded config mapping; ``None`` loads the global config.
    :returns: A subset of ``{"backend": ..., "databricks_provider": ...,
        "provider": ...}``.
    """
    cfg = load_config() if config is None else config
    block = cfg.get(COPILOT_CONFIG_KEY)
    if not isinstance(block, dict):
        return {}
    return {
        key: block[key]
        for key in (_BACKEND_FIELD, _DATABRICKS_PROVIDER_FIELD, _PROVIDER_FIELD)
        if isinstance(block.get(key), str) and block[key]
    }


def copilot_backend(config: dict[str, object] | None = None) -> str | None:
    """Return the Copilot backend chosen in setup, if any.

    :param config: A pre-loaded config mapping; ``None`` loads the global config.
    :returns: ``"databricks"``, ``"github"`` or ``"provider"`` when
        ``copilot.backend`` names one,
        else ``None`` (auto: a stored GitHub token wins, else the default
        Databricks provider).
    """
    value = _copilot_backend_fields(config).get(_BACKEND_FIELD)
    if value in (COPILOT_BACKEND_DATABRICKS, COPILOT_BACKEND_GITHUB, COPILOT_BACKEND_PROVIDER):
        return str(value)
    return None


def copilot_selected_databricks_provider(
    config: dict[str, object] | None = None,
) -> ProviderEntry | None:
    """Return the Databricks provider Copilot was explicitly pointed at, if any.

    :param config: A pre-loaded config mapping; ``None`` loads the global config.
    :returns: The ``databricks``-kind provider named by
        ``copilot.databricks_provider`` when ``copilot.backend`` is
        ``databricks``; ``None`` when Databricks was not chosen or the named
        provider is gone or not a Databricks provider.
    :raises OmnigentError: If the ``providers:`` block is malformed.
    """
    cfg = load_config() if config is None else config
    fields = _copilot_backend_fields(cfg)
    if fields.get(_BACKEND_FIELD) != COPILOT_BACKEND_DATABRICKS:
        return None
    name = fields.get(_DATABRICKS_PROVIDER_FIELD)
    entry = load_providers(cfg).get(str(name)) if name else None
    return entry if entry is not None and entry.kind == DATABRICKS_KIND else None


def copilot_selected_provider(config: dict[str, object] | None = None) -> ProviderEntry | None:
    """Return the compatible provider Copilot was pointed at with ``backend: provider``.

    :param config: A pre-loaded config mapping; ``None`` loads the global config.
    :returns: The ``providers:`` entry named by ``copilot.provider``, or ``None``
        when ``copilot.backend`` is not ``provider``.
    :raises OmnigentError: If ``backend: provider`` is set but ``copilot.provider``
        names no configured provider, or one whose kind or families Copilot
        cannot call.
    """
    cfg = load_config() if config is None else config
    fields = _copilot_backend_fields(cfg)
    if fields.get(_BACKEND_FIELD) != COPILOT_BACKEND_PROVIDER:
        return None
    name = fields.get(_PROVIDER_FIELD)
    entry = load_providers(cfg).get(str(name)) if name else None
    if (
        entry is None
        or entry.kind not in COPILOT_COMPATIBLE_PROVIDER_KINDS
        or not {ANTHROPIC_FAMILY, OPENAI_FAMILY} & set(entry.families)
    ):
        raise OmnigentError(
            "copilot.backend is 'provider', but copilot.provider does not name a "
            "configured key, gateway or local provider with an anthropic or openai "
            "endpoint. Fix copilot.provider in ~/.omnigent/config.yaml and retry.",
            code=ErrorCode.INVALID_INPUT,
        )
    return entry


def copilot_compatible_family_name(provider: ProviderEntry, model: str | None) -> str | None:
    """Return the family of *provider* that Copilot calls for *model*.

    A Claude model uses the ``anthropic`` family and any other model the
    ``openai`` one. A provider with only one of the two serves every model
    through it, as an OpenAI-compatible gateway does for Claude ids. A family
    that defines the model as an alias, or has a default when no model is set,
    is preferred.

    :param provider: A key, gateway or local provider.
    :param model: The launch model, or ``None`` for the provider's default.
    :returns: ``"anthropic"`` or ``"openai"``, or ``None`` when the provider
        has neither family.
    """
    is_claude = model is not None and model_family_token(model) == "claude"
    candidates = (
        (ANTHROPIC_FAMILY, OPENAI_FAMILY) if is_claude else (OPENAI_FAMILY, ANTHROPIC_FAMILY)
    )
    configured = [name for name in candidates if name in provider.families]

    def names_no_model(family_name: str) -> bool:
        raw_family = provider.families[family_name]
        if model is None:
            return raw_family.default_model is None
        return raw_family.resolve_model_tier(model) == model

    configured.sort(key=names_no_model)
    return configured[0] if configured else None


def copilot_backend_settings(
    backend: str | None, databricks_provider: str | None = None
) -> dict[str, object]:
    """Build the ``{"copilot": {...}}`` settings dict recording the backend choice.

    Preserves the token reference and GHE host (the saver replaces the whole
    block).

    :param backend: ``"databricks"``, ``"github"``, or ``None`` to return to auto.
    :param databricks_provider: The ``providers:`` entry name, used with
        ``backend="databricks"``, e.g. ``"databricks"``.
    :returns: The ``copilot:`` block to persist.
    """
    block: dict[str, object] = {}
    ref = copilot_github_token_ref()
    if ref is not None:
        block[_TOKEN_REF_FIELD] = ref
    host = copilot_github_host()
    if host is not None:
        block[_HOST_FIELD] = host
    if backend is not None:
        block[_BACKEND_FIELD] = backend
    if backend == COPILOT_BACKEND_DATABRICKS and databricks_provider:
        block[_DATABRICKS_PROVIDER_FIELD] = databricks_provider
    return {COPILOT_CONFIG_KEY: block}


def copilot_databricks_default_provider(
    config: dict[str, object] | None = None,
) -> ProviderEntry | None:
    """Return the Databricks provider a Copilot session uses by default, if any.

    Copilot has no provider family of its own, so it follows the Databricks
    provider the user made the default for Claude or Codex models, or the
    global ``auth: {type: databricks}`` block. A backend chosen in ``omnigent
    setup`` (``copilot.backend``) wins: ``github`` opts out of Databricks, and
    ``databricks`` uses the provider the user picked. Other default kinds (API keys,
    subscriptions) are not Copilot credentials and are ignored.

    :param config: A pre-loaded config mapping; ``None`` loads the global config.
    :returns: A ``databricks``-kind provider, or ``None`` when none is the default.
    :raises OmnigentError: If the ``providers:`` block is malformed.
    """
    cfg = load_config() if config is None else config
    backend = copilot_backend(cfg)
    if backend in (COPILOT_BACKEND_GITHUB, COPILOT_BACKEND_PROVIDER):
        return None
    selected = copilot_selected_databricks_provider(cfg)
    if selected is not None:
        return selected
    for family in (ANTHROPIC_FAMILY, OPENAI_FAMILY):
        entry = get_default_provider(cfg, family)
        if entry is not None and entry.kind == DATABRICKS_KIND:
            return entry
    auth = cfg.get("auth")
    if isinstance(auth, dict) and auth.get("type") == "databricks":
        profile = auth.get("profile")
        if isinstance(profile, str) and profile:
            return ProviderEntry(name="databricks", kind=DATABRICKS_KIND, profile=profile)
    return None


def copilot_databricks_provider_for_default_model(
    config: dict[str, object] | None = None,
) -> ProviderEntry | None:
    """Return the Databricks provider a launch with no explicit model would use.

    The one place that orders the config-driven precedence, shared by the
    runtime router and the ``omni setup`` displays so they cannot disagree:
    an explicit ``github`` choice wins, then a Databricks provider picked in
    setup, then a stored Copilot GitHub token (GitHub), then the default
    Databricks provider.

    :param config: A pre-loaded config mapping; ``None`` loads the global config.
    :returns: The ``databricks``-kind provider, or ``None`` when GitHub is the
        backend (or nothing Databricks is configured).
    :raises OmnigentError: If the ``providers:`` block is malformed.
    """
    cfg = load_config() if config is None else config
    if copilot_backend(cfg) in (COPILOT_BACKEND_GITHUB, COPILOT_BACKEND_PROVIDER):
        return None
    picked = copilot_selected_databricks_provider(cfg)
    if picked is not None:
        return picked
    if resolve_copilot_github_token(cfg) is not None:
        return None
    return copilot_databricks_default_provider(cfg)
