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

import importlib.metadata
import importlib.util
import logging
import shutil
import subprocess
import sys

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.models.model_catalog import model_family_token
from omnigent.onboarding.extra_install import _is_uv_tool_install, extra_install_command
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

logger = logging.getLogger(__name__)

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


def looks_like_github_copilot_token(value: str) -> bool:
    """Return whether *value* has the shape of a Copilot-capable GitHub token.

    :param value: A pasted/typed candidate token, e.g. ``"gho_AbC123"`` or
        ``"github_pat_..."``.
    :returns: ``True`` when *value* starts with a known Copilot-capable prefix
        (a fine-grained PAT or an OAuth token); ``False`` for an empty string or
        a classic ``ghp_`` PAT (which Copilot rejects).
    """
    return value.startswith(_GITHUB_TOKEN_PREFIXES)


# The OPTIONAL pip extra that ships the Copilot SDK (``microsoft-copilot-sdk``,
# imported as ``copilot``) — not in the default install, so the ``copilot:``
# token can be set with no SDK present. Setup surfaces the command verbatim when
# the extra is missing. Mirrors cursor's ``CURSOR_EXTRA`` / antigravity's
# ``ANTIGRAVITY_EXTRA``. The name carries literal brackets — markup-rendered
# surfaces must escape it.
COPILOT_EXTRA = "copilot"
COPILOT_SDK_DIST = "microsoft-copilot-sdk"
LEGACY_COPILOT_SDK_DIST = "github-copilot-sdk"


def _dist_version(name: str) -> str | None:
    """Return the installed version of distribution ``name``, or ``None``."""
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return None


def copilot_sdk_install_issue() -> str | None:
    """Return an actionable diagnostic for a mixed or legacy Copilot SDK install, or ``None``.

    Both ``github-copilot-sdk`` 1.x and ``microsoft-copilot-sdk`` 2.x install
    the ``copilot`` package. A mixed or legacy installation must uninstall the
    legacy distribution before reinstalling the ``copilot`` extra.
    """
    sdk_version = _dist_version(COPILOT_SDK_DIST)
    legacy_version = _dist_version(LEGACY_COPILOT_SDK_DIST)
    if sdk_version is not None and legacy_version is not None:
        return (
            f"Both legacy '{LEGACY_COPILOT_SDK_DIST}' ({legacy_version}) and "
            f"'{COPILOT_SDK_DIST}' ({sdk_version}) are installed and share the 'copilot' "
            f"package; uninstall '{LEGACY_COPILOT_SDK_DIST}' first, then reinstall the "
            "copilot extra."
        )
    if legacy_version is not None:
        return (
            f"Legacy '{LEGACY_COPILOT_SDK_DIST}' ({legacy_version}) is installed, but "
            f"Omnigent requires '{COPILOT_SDK_DIST}' 2.x; uninstall "
            f"'{LEGACY_COPILOT_SDK_DIST}' first, then install the copilot extra."
        )
    if sdk_version is not None and sdk_version.split(".", 1)[0] != "2":
        return (
            f"Installed '{COPILOT_SDK_DIST}' ({sdk_version}) is unsupported; "
            f"Omnigent requires '{COPILOT_SDK_DIST}' 2.x."
        )
    return None


def copilot_sdk_installed() -> bool:
    """Return whether the Copilot SDK (the optional extra) is importable.

    The executor imports it lazily on the first turn
    (:mod:`omnigent.inner.copilot_executor`), so a token can be set with no SDK;
    setup uses this to detect that and offer to install it. The
    ``microsoft-copilot-sdk`` package is imported as ``copilot``. Mirrors
    :func:`omnigent.onboarding.cursor_auth.cursor_sdk_installed` /
    :func:`omnigent.onboarding.antigravity_auth.antigravity_sdk_installed`:
    :func:`importlib.util.find_spec` avoids importing the heavy SDK, and the
    guard catches the ``ModuleNotFoundError`` it raises when a parent package is
    absent.

    The legacy ``github-copilot-sdk`` 1.x also provides ``copilot``, so the
    ``microsoft-copilot-sdk`` distribution must be installed at major version 2
    and the legacy distribution must be absent.

    :returns: ``True`` when SDK 2 is installed and ``copilot`` is importable.
    """
    sdk_version = _dist_version(COPILOT_SDK_DIST)
    if sdk_version is None or sdk_version.split(".", 1)[0] != "2":
        return False
    if _dist_version(LEGACY_COPILOT_SDK_DIST) is not None:
        # A legacy install alongside SDK 2 may have overwritten shared files.
        return False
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


def _legacy_copilot_uninstall_command() -> list[str] | None:
    """Return the argv to remove legacy ``github-copilot-sdk``, or ``None`` for ``uv tool``."""
    if _is_uv_tool_install():
        return None
    if shutil.which("uv") is not None:
        return ["uv", "pip", "uninstall", "--python", sys.executable, LEGACY_COPILOT_SDK_DIST]
    return [sys.executable, "-P", "-m", "pip", "uninstall", "-y", LEGACY_COPILOT_SDK_DIST]


def copilot_runtime_download_command() -> list[str]:
    """Return the argv that pre-downloads the native Copilot SDK 2 runtime."""
    return [sys.executable, "-m", "copilot", "download-runtime"]


def install_copilot_sdk() -> bool:
    """Install the ``copilot`` extra and pre-download the native runtime.

    Uninstalls legacy ``github-copilot-sdk`` first when present (best-effort),
    shells out to :func:`copilot_install_command`, re-checks
    :func:`copilot_sdk_installed`, and pre-downloads the native Copilot runtime
    via ``python -m copilot download-runtime``.

    :returns: ``True`` when SDK 2 is installed and the runtime download succeeds;
        ``False`` if any step fails to spawn, times out, or exits non-zero.
    """
    uninstalled_legacy = False
    if _dist_version(LEGACY_COPILOT_SDK_DIST) is not None:
        uninstall_cmd = _legacy_copilot_uninstall_command()
        if uninstall_cmd is not None:
            try:
                uninstall_result = subprocess.run(uninstall_cmd, check=False, timeout=120)
                if uninstall_result.returncode == 0:
                    uninstalled_legacy = True
            except (OSError, subprocess.TimeoutExpired) as exc:
                logger.warning(
                    "Best-effort uninstall of %s failed: %s", LEGACY_COPILOT_SDK_DIST, exc
                )

    install_cmd = list(copilot_install_command())
    if uninstalled_legacy:
        if len(install_cmd) >= 3 and install_cmd[:3] == ["uv", "pip", "install"]:
            install_cmd = [
                *install_cmd[:3],
                "--reinstall-package",
                COPILOT_SDK_DIST,
                *install_cmd[3:],
            ]
        elif "pip" in install_cmd and "install" in install_cmd:
            install_idx = install_cmd.index("install") + 1
            install_cmd = [
                *install_cmd[:install_idx],
                "--force-reinstall",
                *install_cmd[install_idx:],
            ]

    try:
        install_result = subprocess.run(install_cmd, check=False, timeout=600)
    except (OSError, subprocess.TimeoutExpired):
        return False
    if install_result.returncode != 0:
        return False
    # Invalidate import caches so a just-installed package is seen without
    # restarting the process.
    importlib.invalidate_caches()
    if not copilot_sdk_installed():
        return False

    download_cmd = copilot_runtime_download_command()
    try:
        download_result = subprocess.run(download_cmd, check=False, timeout=600)
    except (OSError, subprocess.TimeoutExpired) as exc:
        msg = (
            f"Copilot SDK installed, but downloading the native runtime failed ({exc}). "
            "Run `python -m copilot download-runtime` when online, or set COPILOT_CLI_PATH."
        )
        logger.warning(msg)
        print(msg, file=sys.stderr)
        return False
    if download_result.returncode != 0:
        msg = (
            f"Copilot SDK installed, but `python -m copilot download-runtime` exited with code "
            f"{download_result.returncode}. Run it manually when online, or set COPILOT_CLI_PATH."
        )
        logger.warning(msg)
        print(msg, file=sys.stderr)
        return False
    return True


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
