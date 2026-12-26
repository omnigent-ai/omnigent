"""Detect Google Antigravity (``agy``) credentials for ``antigravity-native``.

The ``agy`` CLI authenticates via a browser OAuth flow on first interactive run
— it has no ``agy login`` / ``agy auth status`` subcommand. *Where* and *how* it
persists the resulting token is **platform-specific**:

As of agy 1.1.13, it can instead use a non-empty ambient ``GEMINI_API_KEY``
with ``modelProvider: "gemini"`` in its settings.

- macOS through agy 1.0.10 writes ``~/.gemini/oauth_creds.json`` — a flat
  OAuth2 object (verified live against agy 1.0.10)::

      {"access_token": "ya29.…", "refresh_token": "1//0g…",
       "expiry_date": …, "id_token": "eyJ…", "scope": "…", "token_type": "Bearer"}

- Linux on agy 1.0.10 writes ``~/.gemini/antigravity-cli/antigravity-oauth-token``
  — the OAuth object **nested under** ``token`` (verified live):

  .. code-block:: json

      {"auth_method": "oauth",
       "token": {"access_token": "ya29.…", "refresh_token": "1//0g…",
                 "token_type": "Bearer", "expiry": "…"}}

- Google documents OS keyring storage (macOS Keychain, Linux Secret
  Service/dbus, or Windows Credential Manager) at
  https://antigravity.google/docs/cli/install/. Keyring-only storage was
  observed with agy 1.2.8 on Linux.

Detection accepts the API key first, then legacy token files, then asks the CLI
via :func:`omnigent.onboarding.harness_install.harness_cli_logged_in`. Its
bounded, non-interactive ``agy models`` probe reads credentials wherever agy
stored them and exits 0 only when signed in.

The fallback asks the CLI rather than inspecting
``~/.gemini/antigravity-cli/settings.json`` because omnigent's own CLI launch
path creates that file under the real home before agy ever starts
(:func:`omnigent.harnesses.antigravity_native.bridge.ensure_agy_feedback_survey_disabled`).
Its presence proves only that omnigent ran, not that anyone signed in, so
keying on it would leave the credential gate permanently satisfied. Nothing
omnigent writes can make ``agy models`` exit 0.

Like :func:`omnigent.onboarding.ambient.codex_auth_has_credential` and
:func:`omnigent.onboarding.ambient.claude_auth_has_credential`, the file check
cannot detect server-side revocation — its job is to reject the "no-credential /
file-empty / file-corrupt" cases. On the rare machine carrying *both* files —
e.g. a home directory migrated across OSes — a stale token could read as
logged-in; that is benign (agy re-drives OAuth on launch) and ``agy models``
remains the authoritative check.

This module feeds a readiness path that must never raise, so every probe turns
failure — an unreadable home, a missing ``agy`` binary, a hung or non-zero
``agy models`` — into ``False``.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from omnigent.onboarding import harness_install
from omnigent.onboarding.gemini_gateway import GEMINI_BASE_URL_ENV
from omnigent.onboarding.provider_config import GEMINI_FAMILY

_GEMINI_DIR: Path = Path(os.path.expanduser("~")) / ".gemini"

# Where older ``agy`` versions write their OAuth token after sign-in. The
# location is platform-specific (verified against agy 1.0.10), so detection
# checks both: macOS uses ``oauth_creds.json``; Linux uses
# ``antigravity-cli/antigravity-oauth-token``.
DEFAULT_GEMINI_OAUTH_CREDS: Path = _GEMINI_DIR / "oauth_creds.json"
LINUX_GEMINI_OAUTH_TOKEN: Path = _GEMINI_DIR / "antigravity-cli" / "antigravity-oauth-token"
GEMINI_OAUTH_CRED_PATHS: tuple[Path, ...] = (DEFAULT_GEMINI_OAUTH_CREDS, LINUX_GEMINI_OAUTH_TOKEN)

# The OAuth fields whose non-empty presence proves a completed sign-in. agy
# stores them flat (macOS) or nested under ``token`` (Linux); detection looks in
# both places.
_OAUTH_CRED_FIELDS: tuple[str, ...] = ("access_token", "refresh_token")
_GEMINI_API_KEY_ENV = "GEMINI_API_KEY"
# API-key credentials removed from the OAuth login probe's environment: with
# one set, ``agy models`` can succeed on the key alone.
_API_KEY_LOGIN_ENV: tuple[str, ...] = (
    _GEMINI_API_KEY_ENV,
    "OMNIGENT_GEMINI_API_KEY",
    GEMINI_BASE_URL_ENV,
)


def _file_carries_token(path: Path) -> bool:
    """Return whether a single creds file parses as JSON carrying a usable token.

    Accepts both agy token shapes: the OAuth fields flat at the top level
    (macOS) or nested under a ``token`` object (Linux).

    :param path: Path to a candidate credential file.
    :returns: ``True`` when *path* reads as a JSON object with a non-empty
        ``access_token`` / ``refresh_token`` string (flat or under ``token``);
        ``False`` when missing, unreadable, non-UTF-8, not JSON, not an object,
        or token-less.
    """
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        # OSError: missing / unreadable file. UnicodeDecodeError: the file
        # exists but holds non-UTF-8 bytes (a corrupt creds file) — treat it as
        # "no usable credential" rather than letting the decode crash.
        return False
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return False
    if not isinstance(data, dict):
        return False
    # macOS stores the OAuth fields flat; Linux nests them under ``token``.
    nested = data.get("token")
    sources = [data, nested] if isinstance(nested, dict) else [data]
    for source in sources:
        for field in _OAUTH_CRED_FIELDS:
            value = source.get(field)
            if isinstance(value, str) and value.strip():
                return True
    return False


def gemini_auth_has_credential(creds_path: Path | None = None) -> bool:
    """Return whether ``agy`` has a usable API key or OAuth login.

    First accepts a non-empty ambient ``GEMINI_API_KEY``. With *creds_path*
    unset, checks every known platform location
    (:data:`GEMINI_OAUTH_CRED_PATHS`) and returns ``True`` if any carries a
    usable token — so a logged-in user is recognized on both macOS
    (``oauth_creds.json``) and Linux
    (``antigravity-cli/antigravity-oauth-token``). When no file carries a token,
    falls back to asking the CLI itself via a bounded, non-interactive
    ``agy models`` probe, which also detects credentials in the OS keyring.
    With *creds_path* set, checks only that file — the caller named the signal
    it wants, so no CLI fallback runs.

    A file counts as a completed login when it parses as a JSON object with a
    non-empty ``access_token`` / ``refresh_token`` string, flat or nested under
    ``token``. The file check cannot detect server-side revocation; the
    CLI fallback can.

    Never raises — an unreadable file or home directory, a missing ``agy``
    binary, and a hung or failing ``agy models`` all read as ``False``.

    :param creds_path: A specific credential file to check; ``None`` checks all
        of :data:`GEMINI_OAUTH_CRED_PATHS`, then the CLI fallback.
    :returns: ``True`` when a usable Gemini credential is present — an ambient
        API key, a token file on any platform, or a keyring credential seen
        through the CLI fallback. ``False`` when none is available.
    """
    api_key = os.environ.get(_GEMINI_API_KEY_ENV)
    if api_key is not None and api_key.strip():
        return True
    paths = (creds_path,) if creds_path is not None else GEMINI_OAUTH_CRED_PATHS
    if any(_file_carries_token(path) for path in paths):
        return True
    if creds_path is not None:
        return False
    # Modern agy can keep OAuth solely in the OS keyring on any platform.
    # Ask its status command rather than inferring login from settings files.
    try:
        return harness_install.harness_cli_logged_in(
            GEMINI_FAMILY, timeout=harness_install.READINESS_CLI_PROBE_TIMEOUT_S
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        # Readiness must never raise: a probe that cannot run is "no credential".
        return False


def gemini_oauth_login_detected() -> bool:
    """Return whether ``agy`` has a persisted Google OAuth login.

    Unlike :func:`gemini_auth_has_credential` this ignores a non-empty ambient
    ``GEMINI_API_KEY``: it answers "is the user signed in via OAuth", which is
    the question that decides which identity an agy session should use when a
    stray ambient key would otherwise preempt the subscription login.

    :returns: ``True`` when a token file carries a usable credential or the
        CLI status probe reports a keyring login; ``False`` otherwise.
    """
    if any(_file_carries_token(path) for path in GEMINI_OAUTH_CRED_PATHS):
        return True
    try:
        return harness_install.harness_cli_logged_in(
            GEMINI_FAMILY,
            timeout=harness_install.READINESS_CLI_PROBE_TIMEOUT_S,
            env_unset=_API_KEY_LOGIN_ENV,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def gemini_login_detected() -> bool:
    """Return whether a usable ``agy`` credential is present on this machine.

    Thin wrapper over :func:`gemini_auth_has_credential` across all known
    platform locations (:data:`GEMINI_OAUTH_CRED_PATHS`). Used by the readiness
    layer to check whether the ``antigravity-native`` harness has a Gemini API
    key or Google subscription credential. This is a hard launch gate — a wrong
    ``True`` lets a runner spawn that dies on its first turn — so the signal has
    to prove a credential rather than merely suggest one.

    :returns: ``True`` when ``GEMINI_API_KEY`` is non-empty, a token file
        (macOS ``~/.gemini/oauth_creds.json``, Linux
        ``~/.gemini/antigravity-cli/antigravity-oauth-token``) carries a
        usable credential, or ``agy models`` reports a signed-in CLI (including
        OS keyring credentials); ``False`` otherwise.
    """
    return gemini_auth_has_credential()
