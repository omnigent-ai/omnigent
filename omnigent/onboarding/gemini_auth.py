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

- Linux on agy 1.5.x can carry its OAuth token in the Secret Service keyring
  instead (verified live against agy 1.5.30: a signed-in, file-less host
  carried exactly one Secret Service item, ``agy models`` succeeded, and
  agy's own log recorded ``keyringAuth: loaded token`` / ``authenticated via
  keyring``). Reading that entry directly is a local D-Bus call, unlike the
  network round trip ``agy models`` makes.

Detection accepts the API key first, then legacy token files. On Linux it
then probes the OS Secret Service keyring directly, in a short-lived
subprocess (:func:`_agy_linux_keyring_has_token`): a usable entry answers
``True`` without ever starting ``agy``, so a signed-in host needs neither
network access nor a wait on a possibly slow ``agy models`` round trip. When
that probe finds nothing usable, fails, or the platform isn't Linux,
detection falls back — exactly as it does on macOS and Windows — to asking
the CLI via :func:`omnigent.onboarding.harness_install.harness_cli_logged_in`.
Its bounded, non-interactive ``agy models`` probe reads credentials wherever
agy stored them and exits 0 only when signed in.

The fallback asks the CLI rather than inspecting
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
``agy models``, or an unavailable, slow, or killed-on-timeout Linux keyring
probe — into ``False``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from omnigent.inner._proc import run_isolated
from omnigent.onboarding import harness_install
from omnigent.onboarding.provider_config import GEMINI_FAMILY

_GEMINI_DIR: Path = Path(os.path.expanduser("~")) / ".gemini"

# Where older ``agy`` versions write their OAuth token after sign-in. The
# location is platform-specific (verified against agy 1.0.10), so detection
# checks both: macOS uses ``oauth_creds.json``; Linux uses
# ``antigravity-cli/antigravity-oauth-token``. Neither file exists for a
# keyring-backed login — see :func:`gemini_auth_has_credential`'s fallbacks.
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
# and the ``secretstorage``/``keyring`` packages use, so searching for these
# two attributes (:func:`_agy_linux_keyring_present_sync`) matches the same
# entry agy itself loads.
_AGY_LINUX_KEYRING_SERVICE = "gemini"
_AGY_LINUX_KEYRING_USERNAME = "antigravity"

# Bounds the probe subprocess (see :func:`_agy_linux_keyring_has_token`).
# ``search_items`` itself is a fast local D-Bus round trip (confirmed live:
# sub-millisecond — see that function's docstring for why it cannot prompt or
# block on user input), so this is defense against a wedged D-Bus daemon, not
# against an interactive prompt. Not a network call.
_AGY_LINUX_KEYRING_PROBE_TIMEOUT_S = 2.0

# The subprocess entry point: import the tested function below and translate
# its boolean into an exit code, so the parent never has to parse stdout (and
# so the secret itself never crosses the process boundary).
_AGY_LINUX_KEYRING_PROBE_COMMAND = (
    "import sys\n"
    "from omnigent.onboarding.gemini_auth import _agy_linux_keyring_usable_sync\n"
    "sys.exit(0 if _agy_linux_keyring_usable_sync() else 1)\n"
)


def _agy_linux_keyring_usable_sync() -> bool:
    """Return whether agy's Linux Secret Service entry holds a usable secret.

    Searches for items matching the agy entry's attributes
    (:data:`_AGY_LINUX_KEYRING_SERVICE` / :data:`_AGY_LINUX_KEYRING_USERNAME`)
    via :func:`secretstorage.search_items` — the raw Secret Service
    ``SearchItems`` D-Bus method, which matches items from both locked and
    unlocked collections and never unlocks anything itself. Confirmed against
    the installed ``secretstorage`` 3.5.0 source: ``Item.is_locked`` is a
    plain ``Locked`` D-Bus property read (no prompt), and ``Item.get_secret``
    only calls ``ensure_not_locked`` — which itself just *raises* a
    ``LockedException`` if locked, rather than prompting — before issuing a
    direct ``GetSecret`` D-Bus call. Only ``keyring``'s *own* Linux backend
    (``keyring.backends.SecretService.Keyring.get_preferred_collection``)
    explicitly calls ``collection.unlock()`` when locked, which is the actual
    prompt trigger — a step neither this function nor plain ``secretstorage``
    ever takes.

    Accordingly: a locked item is skipped without calling ``unlock()`` or
    ``get_secret()`` on it at all (never prompts, never risks a race where it
    locks again between the check and a read); only an *unlocked* item's
    secret is read (also prompt-free, per the source above), decoded, and
    stripped — mirroring :func:`_file_carries_token`'s rule that a
    whitespace-only value is not a usable token. The secret is discarded
    immediately after that check; this function's boolean return is the only
    thing that crosses back out, and :func:`_agy_linux_keyring_has_token`'s
    subprocess reports even that only as an exit code — the value itself
    never leaves this process, let alone gets logged or returned.

    This function has no process-specific behavior, so tests call it
    in-process; :func:`_agy_linux_keyring_has_token` is the one that runs it
    inside a bounded, killable subprocess.

    Never raises, and never logs or returns the secret's value.

    :returns: ``True`` when at least one matching item is unlocked and holds
        a non-empty, non-whitespace secret; ``False`` when every match is
        locked or empty, there is no match, a secret fails to decode, the
        backend is missing/unavailable (``secretstorage`` not installed, no
        D-Bus session, a different Linux keyring backend such as kwallet), or
        any other failure occurs.
    """
    try:
        import secretstorage

        connection = secretstorage.dbus_init()
        try:
            items = secretstorage.search_items(
                connection,
                {"service": _AGY_LINUX_KEYRING_SERVICE, "username": _AGY_LINUX_KEYRING_USERNAME},
            )
            for found in items:
                if found.is_locked():
                    # Never unlock or read a locked item's secret — that is
                    # exactly the interactive-prompt path this module must
                    # not take.
                    continue
                try:
                    value = found.get_secret().decode("utf-8")
                except Exception:
                    # A decode failure or a lock race (locked again between
                    # the check above and this read) makes this one item
                    # unusable, not the whole probe.
                    continue
                if value.strip():
                    return True
            return False
        finally:
            connection.close()
    except Exception:
        # Broad on purpose: a missing backend, the optional D-Bus stack not
        # being installed, or any other failure all mean "can't confirm a
        # credential" here — never a crashed readiness poll.
        return False


def _agy_linux_keyring_has_token() -> bool:
    """Return whether agy's Linux Secret Service entry carries a usable token.

    Runs :func:`_agy_linux_keyring_usable_sync` — a check that structurally
    cannot prompt and never lets the secret leave the process that read it
    (see its docstring) — inside a short-lived subprocess via
    :func:`omnigent.inner._proc.run_isolated`, which kills the whole process
    tree on timeout. Unlike a thread (which Python cannot forcibly stop once
    blocked), this means the probe is *genuinely* bounded: nothing from it
    keeps running past :data:`_AGY_LINUX_KEYRING_PROBE_TIMEOUT_S`, whatever
    the backend does.

    The subprocess's stdout/stderr are captured and discarded unread; the
    only signal that crosses the process boundary is the exit code, and that
    code carries only a boolean, never the secret.

    :returns: ``True`` when the subprocess confirms a usable token (exit 0);
        ``False`` on no usable match (exit 1), a failure to start the
        subprocess, a timeout (the tree is killed), or any other error —
        every unknown state fails closed to "not ready".
    """
    try:
        result = run_isolated(
            [sys.executable, "-c", _AGY_LINUX_KEYRING_PROBE_COMMAND],
            timeout=_AGY_LINUX_KEYRING_PROBE_TIMEOUT_S,
            stdin=subprocess.DEVNULL,
            capture_output=True,
        )
    except Exception:
        # Broad on purpose, matching this module's "readiness must never
        # raise" contract: OSError (couldn't spawn), TimeoutExpired (killed),
        # or anything run_isolated's teardown itself raises all read as
        # "can't confirm a credential right now".
        return False
    return result.returncode == 0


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
    (``oauth_creds.json``) and Linux (``antigravity-cli/antigravity-oauth-token``).
    When no file carries a token, Linux then probes the OS Secret Service
    keyring directly (:func:`_agy_linux_keyring_has_token`) before asking the
    CLI, because that probe is a local D-Bus call rather than the network
    round trip ``agy models`` makes; a usable entry there returns ``True``
    without ever starting ``agy``. When that probe finds nothing usable,
    fails, or the platform isn't Linux, detection falls back — on every
    platform, Linux included — to asking the CLI itself via a bounded,
    non-interactive ``agy models`` probe
    (:func:`omnigent.onboarding.harness_install.harness_cli_logged_in`), which
    also detects credentials in other OS keyrings there. With *creds_path*
    set, checks only that file — the caller named the signal it wants, so no
    fallback runs.

    A file counts as a completed login when it parses as a JSON object with a
    non-empty ``access_token`` / ``refresh_token`` string, flat or nested under
    ``token``. The Linux keyring probe applies the same stripped-non-empty rule
    to the Secret Service secret it reads (inside its own subprocess — see
    :func:`_agy_linux_keyring_usable_sync`). Neither the file check nor the
    keyring probe can detect server-side revocation; the CLI fallback can.

    Never raises — an unreadable file or home directory, a missing ``agy``
    binary, a hung or failing ``agy models``, and an unavailable, slow, or
    killed-on-timeout Linux keyring probe all read as ``False``.

    :param creds_path: A specific credential file to check; ``None`` checks all
        of :data:`GEMINI_OAUTH_CRED_PATHS`, then the platform fallback.
    :returns: ``True`` when a usable Gemini credential is present — an ambient
        API key, a token file on any platform, a Secret Service entry seen
        through the Linux keyring probe, or a keyring/Keychain credential seen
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
    if sys.platform.startswith("linux") and _agy_linux_keyring_has_token():
        # A usable Secret Service entry answers the question without ever
        # starting ``agy`` — no network wait, verified offline.
        return True
    # Modern agy can keep OAuth solely in the OS keyring on any platform.
    # Ask its status command rather than inferring login from settings files.
    try:
        return harness_install.harness_cli_logged_in(
            GEMINI_FAMILY,
            timeout=harness_install.READINESS_CLI_PROBE_TIMEOUT_S,
            isolated_agy=sys.platform == "darwin",
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        # Readiness must never raise: a probe that cannot run is "no credential".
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
        ``~/.gemini/antigravity-cli/antigravity-oauth-token``) carries a usable
        credential, a Linux Secret Service entry carries a usable secret, or
        ``agy models`` reports a signed-in CLI (including other OS keyring
        credentials); ``False`` otherwise.
    """
    return gemini_auth_has_credential()
