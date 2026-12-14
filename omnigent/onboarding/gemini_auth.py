"""Detect Google Antigravity (``agy``) credentials for ``antigravity-native``.

The ``agy`` CLI authenticates via a browser OAuth flow on first interactive run
— it has no ``agy login`` / ``agy auth status`` subcommand. *Where* and *how* it
persists the resulting token is **platform-specific**, and has moved between
agy releases:

As of agy 1.1.13, it can instead use a non-empty ambient ``GEMINI_API_KEY``
with ``modelProvider: "gemini"`` in its settings.

- macOS through agy 1.0.10 writes ``~/.gemini/oauth_creds.json`` — a flat
  OAuth2 object (verified live against agy 1.0.10)::

      {"access_token": "ya29.…", "refresh_token": "1//0g…",
       "expiry_date": …, "id_token": "eyJ…", "scope": "…", "token_type": "Bearer"}

- Linux through agy 1.0.10 writes ``~/.gemini/antigravity-cli/antigravity-oauth-token``
  — the OAuth object **nested under** ``token`` (verified live against agy
  1.0.10):

  .. code-block:: json

      {"auth_method": "oauth",
       "token": {"access_token": "ya29.…", "refresh_token": "1//0g…",
                 "token_type": "Bearer", "expiry": "…"}}

- macOS on agy 1.1.7+ writes **no token file at all** — the OAuth credential
  goes into the **Keychain**. A signed-in Mac therefore has neither file above,
  and a file-only check locks the user out of a harness they can actually run.

- Linux on agy 1.5.x can likewise write no token file — the OAuth credential
  goes into the Secret Service keyring instead (verified live against agy
  1.5.30: a signed-in host had neither file above, ``agy models`` succeeded,
  and agy's own log recorded ``keyringAuth: loaded token`` /
  ``authenticated via keyring``). agy still falls back to the token file when
  the keyring times out (per a string embedded in the agy 1.5.30 binary), so
  the file check remains the first signal; it just can no longer be the only
  one on Linux.

Detection is file-first with a platform-specific keyring/CLI fallback,
mirroring :func:`omnigent.onboarding.ambient._claude_login_detected` (Claude
Code has the same Keychain split). A non-empty ``access_token`` /
``refresh_token`` string — flat (macOS) or nested under ``token`` (Linux) —
counts as a completed login. When no file carries one, macOS asks the CLI
itself via :func:`omnigent.onboarding.harness_install.harness_cli_logged_in`,
which runs ``agy models`` (exit 0 only when signed in) and so reads the
credential wherever agy stored it, Keychain included; Linux instead queries
the OS keyring directly (:func:`_agy_linux_keyring_has_token`) rather than
paying for an ``agy models`` round trip (which fetches the model list over the
network) on every readiness refresh.

The macOS fallback asks the CLI rather than inspecting
``~/.gemini/antigravity-cli/settings.json`` because omnigent's own CLI launch
path creates that file under the real home before agy ever starts
(:func:`omnigent.harnesses.antigravity_native.bridge.ensure_agy_feedback_survey_disabled`).
Its presence proves only that omnigent ran, not that anyone signed in, so
keying on it would leave the credential gate permanently satisfied. Nothing
omnigent writes can make ``agy models`` exit 0, and nothing omnigent writes can
populate agy's keyring entry either.

Like :func:`omnigent.onboarding.ambient.codex_auth_has_credential` and
:func:`omnigent.onboarding.ambient.claude_auth_has_credential`, the file check
cannot detect server-side revocation — its job is to reject the "no-credential /
file-empty / file-corrupt" cases. On the rare machine carrying *both* files —
e.g. a home directory migrated across OSes — a stale token could read as
logged-in; that is benign (agy re-drives OAuth on launch) and ``agy models``
remains the authoritative check.

This module feeds a readiness path that must never raise, so every probe turns
failure — an unreadable home, a missing ``agy`` binary, a hung or non-zero
``agy models``, or an unavailable/locked/slow OS keyring — into ``False``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path

from omnigent.onboarding import harness_install
from omnigent.onboarding.provider_config import GEMINI_FAMILY

_GEMINI_DIR: Path = Path(os.path.expanduser("~")) / ".gemini"

# Where ``agy`` writes its OAuth token after the first interactive sign-in when
# it uses file-backed storage. The location is platform-specific (verified
# against agy 1.0.10), so detection checks both: macOS uses
# ``oauth_creds.json``; Linux uses ``antigravity-cli/antigravity-oauth-token``.
# Neither file exists for a keyring-backed login (agy 1.1.7+ on macOS, agy
# 1.5.x on Linux) — see :func:`gemini_auth_has_credential`'s platform fallbacks.
DEFAULT_GEMINI_OAUTH_CREDS: Path = _GEMINI_DIR / "oauth_creds.json"
LINUX_GEMINI_OAUTH_TOKEN: Path = _GEMINI_DIR / "antigravity-cli" / "antigravity-oauth-token"
GEMINI_OAUTH_CRED_PATHS: tuple[Path, ...] = (DEFAULT_GEMINI_OAUTH_CREDS, LINUX_GEMINI_OAUTH_TOKEN)

# The OAuth fields whose non-empty presence proves a completed sign-in. agy
# stores them flat (macOS) or nested under ``token`` (Linux); detection looks in
# both places.
_OAUTH_CRED_FIELDS: tuple[str, ...] = ("access_token", "refresh_token")
_GEMINI_API_KEY_ENV = "GEMINI_API_KEY"

# agy 1.5.x on Linux can store its OAuth token in the OS Secret Service
# (zalando/go-keyring, per strings embedded in the agy 1.5.30 binary) instead
# of the token file above. Verified live against agy 1.5.30: a signed-in,
# file-less host carried exactly one Secret Service item with these
# attributes and this label —
#
#     attributes: {"service": "gemini", "username": "antigravity"}
#     label: "Password for 'antigravity' on 'gemini'"
#
# — which is the Linux Secret Service naming convention both zalando/go-keyring
# and Python's ``keyring`` package use, so
# ``keyring.get_password(_AGY_LINUX_KEYRING_SERVICE, _AGY_LINUX_KEYRING_USERNAME)``
# reads the same entry agy itself loads.
_AGY_LINUX_KEYRING_SERVICE = "gemini"
_AGY_LINUX_KEYRING_USERNAME = "antigravity"

# Bounds the Secret Service probe. Neither ``keyring`` nor the underlying D-Bus
# call takes a timeout, and a locked backend can block on an interactive unlock
# prompt that nobody is there to answer; readiness runs periodically and must
# not stall on that. This is a local IPC round trip, not a network call.
_AGY_LINUX_KEYRING_PROBE_TIMEOUT_S = 2.0

# Single-flight state for the probe thread. Readiness polls periodically and
# concurrently (one call per harness spelling, see
# ``_harness_availability_core``'s ``ThreadPoolExecutor``), so without this a
# keyring stuck on an unanswered unlock prompt would get a fresh thread (and a
# fresh attempt to reach the backend) on every single poll, forever — "a
# blocked thread behind on EVERY periodic readiness poll". Guarded by
# :data:`_keyring_probe_lock`; only :func:`_agy_linux_keyring_has_token` and
# the probe thread it starts touch these.
_keyring_probe_lock = threading.Lock()
_keyring_probe_thread: threading.Thread | None = None
_keyring_probe_outcome: bool | None = None


def _agy_linux_keyring_collection_locked() -> bool | None:
    """Best-effort, prompt-free check of whether the Secret Service is locked.

    Reads the default collection's ``Locked`` D-Bus property directly through
    ``secretstorage`` (the library backing ``keyring``'s own Linux Secret
    Service implementation) instead of going through
    ``keyring.get_password``, which first *unlocks* the collection —
    prompting interactively when it is locked — before searching it. A
    property read never prompts.

    :returns: ``True`` when the collection reports locked, ``False`` when it
        reports unlocked, or ``None`` when the check itself is inconclusive
        (``secretstorage`` not installed, no D-Bus session, a different Linux
        keyring backend such as kwallet, or any other failure) — callers then
        fall back to the ordinary ``keyring.get_password`` probe rather than
        being blocked by an inconclusive lock check.
    """
    try:
        import secretstorage

        connection = secretstorage.dbus_init()
        try:
            return secretstorage.get_default_collection(connection).is_locked()
        finally:
            connection.close()
    except Exception:
        return None


def _run_agy_linux_keyring_probe() -> None:
    """Resolve and record the outcome of a single keyring probe.

    Runs on the dedicated probe thread started by
    :func:`_agy_linux_keyring_has_token`. Checks the locked state first
    (:func:`_agy_linux_keyring_collection_locked`) so a locked backend reads
    as "no credential" without triggering an interactive unlock prompt; only
    when that check is unlocked or inconclusive does it query the credential
    itself. Writes the boolean outcome to :data:`_keyring_probe_outcome` under
    :data:`_keyring_probe_lock` — never the token value, and never raises.
    """
    global _keyring_probe_outcome
    result = False
    try:
        if _agy_linux_keyring_collection_locked() is not True:
            import keyring

            token = keyring.get_password(_AGY_LINUX_KEYRING_SERVICE, _AGY_LINUX_KEYRING_USERNAME)
            # Mirrors _file_carries_token's rule: a whitespace-only value is
            # not a usable token.
            result = isinstance(token, str) and bool(token.strip())
    except Exception:
        # Broad on purpose: a missing backend, the optional D-Bus stack not
        # being installed, or any other keyring failure all mean "can't
        # confirm a credential" here — never a crashed readiness poll.
        result = False
    with _keyring_probe_lock:
        _keyring_probe_outcome = result


def _agy_linux_keyring_has_token() -> bool:
    """Return whether agy's Linux Secret Service entry carries a usable token.

    Queries the OS keyring for the entry agy 1.5.x writes on a keyring-backed
    sign-in (:data:`_AGY_LINUX_KEYRING_SERVICE` /
    :data:`_AGY_LINUX_KEYRING_USERNAME`) from a daemon probe thread bounded by
    :data:`_AGY_LINUX_KEYRING_PROBE_TIMEOUT_S`. A probe that does not finish in
    time is abandoned for THIS call, which returns ``False`` rather than
    blocking the readiness refresh that called it — but the probe thread
    itself is not replaced: single-flight, via :data:`_keyring_probe_thread`,
    means a still-running probe is reused by the next call instead of a new
    thread being started on top of it, so a keyring stuck on an unanswered
    unlock prompt accumulates at most one background thread no matter how
    many readiness polls land while it is stuck. Starting the thread itself
    can fail (e.g. the process is out of OS threads); that is caught too.

    Only the token's presence is observed. Its value is never logged, raised,
    or returned, and the ``keyring`` import (which pulls in the optional D-Bus
    stack) is deferred to the probe thread so this never costs platforms that
    never reach this function.

    :returns: ``True`` when the keyring holds a non-empty, non-whitespace
        token under the agy entry; ``False`` on a missing entry, a locked,
        missing, or unavailable backend, any probe error, a probe that
        exceeds the timeout, or a failure to start the probe thread.
    """
    global _keyring_probe_thread
    with _keyring_probe_lock:
        thread = _keyring_probe_thread
        if thread is None or not thread.is_alive():
            try:
                thread = threading.Thread(
                    target=_run_agy_linux_keyring_probe, name="agy-keyring-probe", daemon=True
                )
                thread.start()
            except RuntimeError:
                # Thread creation/start can itself fail (e.g. the process has
                # hit its OS thread limit). Readiness must never raise.
                return False
            _keyring_probe_thread = thread
    thread.join(_AGY_LINUX_KEYRING_PROBE_TIMEOUT_S)
    with _keyring_probe_lock:
        if thread.is_alive():
            return False
        return bool(_keyring_probe_outcome)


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
    (``antigravity-cli/antigravity-oauth-token``). When no file carries a
    token, falls back to a platform-specific probe: macOS asks the CLI itself
    (:func:`omnigent.onboarding.harness_install.harness_cli_logged_in`, which
    runs ``agy models``), because agy 1.1.7+ keeps the credential in the
    Keychain and writes no token file; Linux instead queries the OS keyring
    directly (:func:`_agy_linux_keyring_has_token`), because agy 1.5.x can
    likewise keep the credential in the Secret Service and write no token
    file. With *creds_path* set, checks only that file — the caller named the
    signal it wants, so no fallback runs.

    A file counts as a completed login when it parses as a JSON object with a
    non-empty ``access_token`` / ``refresh_token`` string, flat or nested under
    ``token``. The file check cannot detect server-side revocation; the macOS
    CLI fallback can (the Linux keyring fallback, like the file check, cannot).

    Never raises — an unreadable file or home directory, a missing ``agy``
    binary, a hung or failing ``agy models``, and an unavailable, locked, or
    slow-to-respond OS keyring all read as ``False``.

    :param creds_path: A specific credential file to check; ``None`` checks all
        of :data:`GEMINI_OAUTH_CRED_PATHS`, then the platform fallback.
    :returns: ``True`` when a usable Gemini credential is present — an ambient
        API key, a token file on any platform, a Keychain credential seen
        through the macOS CLI fallback, or a Secret Service credential seen
        through the Linux keyring fallback. ``False`` when none is available.
    """
    api_key = os.environ.get(_GEMINI_API_KEY_ENV)
    if api_key is not None and api_key.strip():
        return True
    paths = (creds_path,) if creds_path is not None else GEMINI_OAUTH_CRED_PATHS
    if any(_file_carries_token(path) for path in paths):
        return True
    if creds_path is not None:
        return False
    if sys.platform == "darwin":
        # agy 1.1.7+ on macOS keeps OAuth in the Keychain and writes no token file,
        # so only the CLI can see the login. Resolved through the module so a test
        # can monkeypatch it without this call site caching the old function.
        try:
            return harness_install.harness_cli_logged_in(GEMINI_FAMILY)
        except (OSError, ValueError, subprocess.SubprocessError):
            # Readiness must never raise: a probe that cannot run is "no credential".
            return False
    if sys.platform.startswith("linux"):
        # agy 1.5.x on Linux can likewise keep OAuth in the Secret Service and
        # write no token file; query the keyring directly rather than paying
        # for an ``agy models`` network round trip on every readiness refresh.
        return _agy_linux_keyring_has_token()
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
        usable credential, or — on macOS, where agy 1.1.7+ stores OAuth in the
        Keychain — ``agy models`` reports a signed-in CLI, or — on Linux,
        where agy 1.5.x can store OAuth in the Secret Service — the OS keyring
        carries the agy entry; ``False`` otherwise.
    """
    return gemini_auth_has_credential()
