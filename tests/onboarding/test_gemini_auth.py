"""Tests for :mod:`omnigent.onboarding.gemini_auth`.

Covers both real ``agy`` token formats — macOS ``oauth_creds.json``
(``access_token`` / ``refresh_token``) and Linux
``antigravity-cli/antigravity-oauth-token`` (``{auth_method, token}``) — the
dual-path default that recognizes a logged-in user on either platform, the
macOS-only ``agy models`` fallback that covers agy 1.1.7+, which keeps OAuth in
the Keychain and writes no token file, and the Linux-only OS keyring fallback
that covers agy 1.5.x, which can likewise keep OAuth in the Secret Service and
write no token file. The Linux file shape was confirmed live against agy
1.0.10 on k3s; the Linux keyring shape was confirmed live against agy 1.5.30.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from omnigent.onboarding import gemini_auth as ga
from omnigent.onboarding import harness_install

# Captured before the autouse fixture below stubs ``ga._agy_linux_keyring_has_token``
# to "absent", so the tests that exercise the real implementation can restore
# it for just their own test.
_REAL_AGY_LINUX_KEYRING_HAS_TOKEN = ga._agy_linux_keyring_has_token


def _write(path: Path, payload: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _fake_keyring_module(get_password):
    """Build a stand-in for the ``keyring`` module exposing only ``get_password``.

    :mod:`omnigent.onboarding.gemini_auth` imports ``keyring`` lazily inside
    :func:`~omnigent.onboarding.gemini_auth._agy_linux_keyring_has_token`, so
    swapping ``sys.modules["keyring"]`` (rather than an attribute on ``ga``)
    is what that import actually resolves to.

    :param get_password: Callable taking ``(service, username)`` and
        returning the stored password or ``None``, or one that raises to
        simulate a backend failure.
    :returns: An object usable in place of the ``keyring`` module.
    """
    return SimpleNamespace(get_password=get_password)


@pytest.fixture(autouse=True)
def _isolate_detection(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep detection off the developer's real machine.

    Points the default credential paths at an empty tmp home, neutralizes the
    macOS CLI fallback, and stubs the Linux keyring fallback to "absent", so
    no test reads a real ``~/.gemini``, shells out to a real ``agy models``,
    or queries this machine's real OS keyring — any of which, on a signed-in
    host, would flip the not-logged-in assertions. Tests opt back in to
    exactly the signal they exercise.

    :param monkeypatch: pytest's env/attr patching fixture.
    :param tmp_path: pytest's per-test temporary directory fixture.
    :returns: None.
    """
    home = tmp_path / "gemini-home"
    monkeypatch.setattr(
        ga,
        "GEMINI_OAUTH_CRED_PATHS",
        (home / "oauth_creds.json", home / "antigravity-cli" / "antigravity-oauth-token"),
    )
    monkeypatch.setattr(harness_install, "harness_cli_logged_in", lambda key: False)
    monkeypatch.setattr(ga, "_agy_linux_keyring_has_token", lambda: False)
    # The single-flight probe thread/outcome are process-global state (see
    # ga._keyring_probe_lock); reset them around every test so a probe thread
    # one test starts (e.g. a simulated timeout) can never be "still running"
    # as far as a later test's single-flight check is concerned.
    monkeypatch.setattr(ga, "_keyring_probe_thread", None)
    monkeypatch.setattr(ga, "_keyring_probe_outcome", None)


def test_macos_oauth_creds_format_detected(tmp_path: Path) -> None:
    """The macOS ``oauth_creds.json`` shape (``access_token``) is a usable login."""
    creds = _write(
        tmp_path / "oauth_creds.json",
        {"access_token": "ya29.abc", "token_type": "Bearer"},
    )
    assert ga.gemini_auth_has_credential(creds) is True


def test_linux_antigravity_token_format_detected(tmp_path: Path) -> None:
    """The Linux ``antigravity-oauth-token`` shape (``{auth_method, token}``) is a
    usable login — the real agy 1.0.10 Linux format (verified on k3s). The old
    ``access_token``/``refresh_token``-only check missed this and falsely read
    the deploy target as not-logged-in.
    """
    creds = _write(
        tmp_path / "antigravity-oauth-token",
        {
            "auth_method": "oauth",
            "token": {
                "access_token": "ya29.xyz",
                "refresh_token": "1//0gabc",
                "token_type": "Bearer",
                "expiry": "2026-06-19T12:00:00Z",
            },
        },
    )
    assert ga.gemini_auth_has_credential(creds) is True


def test_refresh_token_only_detected(tmp_path: Path) -> None:
    """A ``refresh_token`` alone (no ``access_token``) still counts as logged in."""
    creds = _write(tmp_path / "oauth_creds.json", {"refresh_token": "1//0gabc"})
    assert ga.gemini_auth_has_credential(creds) is True


def test_flat_token_survives_nondict_token_field(tmp_path: Path) -> None:
    """A valid top-level ``access_token`` is honored even when a sibling
    ``token`` field is a (non-dict) string — the nested-scan guard must not
    shadow the flat credential.
    """
    creds = _write(
        tmp_path / "oauth_creds.json",
        {"access_token": "ya29.flat", "token": "some-opaque-string"},
    )
    assert ga.gemini_auth_has_credential(creds) is True


@pytest.mark.parametrize(
    "payload",
    [
        {},  # object but no token field
        {"access_token": ""},  # empty token
        {"token": "   "},  # "token" present but a (whitespace) string, not creds
        {"token": "abc"},  # "token" is a non-empty string, not a creds object
        {"auth_method": "oauth"},  # Linux shape but token object missing
        {"token": {}},  # nested token object but empty
        {"token": {"access_token": ""}},  # nested but empty access_token
        ["not", "an", "object"],  # JSON but not an object
    ],
)
def test_tokenless_or_malformed_not_detected(tmp_path: Path, payload: object) -> None:
    """A file with no usable token field reads as not-logged-in."""
    creds = _write(tmp_path / "oauth_creds.json", payload)
    assert ga.gemini_auth_has_credential(creds) is False


def test_missing_file_not_detected(tmp_path: Path) -> None:
    """A path that does not exist reads as not-logged-in (must not raise)."""
    assert ga.gemini_auth_has_credential(tmp_path / "nope.json") is False


def test_gemini_api_key_detected_without_oauth_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """agy 1.1.13+ can authenticate directly from the ambient Gemini key."""
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-key")
    assert ga.gemini_auth_has_credential(tmp_path / "nope.json") is True
    assert ga.gemini_login_detected() is True


def test_blank_gemini_api_key_not_detected(monkeypatch: pytest.MonkeyPatch) -> None:
    """Whitespace is not a usable API key."""
    monkeypatch.setenv("GEMINI_API_KEY", "  ")
    assert ga.gemini_login_detected() is False


def test_non_json_file_not_detected(tmp_path: Path) -> None:
    """A non-JSON file reads as not-logged-in."""
    p = tmp_path / "oauth_creds.json"
    p.write_text("not json at all", encoding="utf-8")
    assert ga.gemini_auth_has_credential(p) is False


def test_default_checks_both_platform_paths(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """With no explicit path, detection succeeds when EITHER platform location
    carries a token — so a logged-in Linux host (token only at
    ``antigravity-cli/antigravity-oauth-token``, no ``oauth_creds.json``) is
    recognized. This is the deploy-target case the old single-path check broke.
    """
    macos = tmp_path / "oauth_creds.json"
    linux = tmp_path / "antigravity-cli" / "antigravity-oauth-token"
    monkeypatch.setattr(ga, "GEMINI_OAUTH_CRED_PATHS", (macos, linux))

    # Neither present → not logged in.
    assert ga.gemini_auth_has_credential() is False
    assert ga.gemini_login_detected() is False

    # Only the Linux-format token present → logged in.
    _write(linux, {"auth_method": "oauth", "token": {"access_token": "ya29.linux"}})
    assert ga.gemini_auth_has_credential() is True
    assert ga.gemini_login_detected() is True

    # Symmetrically: only the macOS-format file present → logged in.
    linux.unlink()
    _write(macos, {"access_token": "ya29.macos"})
    assert ga.gemini_login_detected() is True


# ---------------------------------------------------------------------------
# macOS Keychain fallback (agy 1.1.7+)
# ---------------------------------------------------------------------------


def test_macos_keychain_login_detected_via_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    """On macOS with no token file, a signed-in CLI counts as logged in.

    agy 1.1.7+ puts the OAuth credential in the Keychain and writes neither
    ``oauth_creds.json`` nor ``antigravity-oauth-token``, so a file-only check
    reported ``antigravity-native`` as unconfigured and refused to launch it for
    a user who was in fact signed in. ``agy models`` reads the Keychain, so it
    sees the login the files cannot.
    """
    monkeypatch.setattr(ga.sys, "platform", "darwin")
    seen_keys: list[str] = []

    def _fake_logged_in(key: str) -> bool:
        seen_keys.append(key)
        return True

    monkeypatch.setattr(harness_install, "harness_cli_logged_in", _fake_logged_in)
    assert ga.gemini_login_detected() is True
    # The fallback asked about the gemini family specifically.
    assert seen_keys == ["gemini"]


def test_omnigent_written_settings_json_is_not_a_login(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A settings.json omnigent wrote itself must not read as a login.

    ``ensure_agy_feedback_survey_disabled`` creates
    ``~/.gemini/antigravity-cli/settings.json`` under the real home before agy
    starts, so its existence proves only that omnigent ran. Treating it as a
    credential would leave the launch gate permanently satisfied for a user who
    never signed in. Only the CLI verdict may decide.
    """
    monkeypatch.setattr(ga.sys, "platform", "darwin")
    _write(
        tmp_path / "gemini-home" / "antigravity-cli" / "settings.json",
        {"showFeedbackSurvey": False},
    )
    monkeypatch.setattr(harness_install, "harness_cli_logged_in", lambda key: False)
    assert ga.gemini_login_detected() is False


def test_non_darwin_never_runs_cli_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Off macOS the ``agy models`` CLI fallback never runs.

    Linux has its own fallback (the OS keyring, exercised below) instead of
    paying for an ``agy models`` subprocess — and, unlike the Keychain, a
    Linux Secret Service query doesn't need one. The stub raises if called, so
    any non-darwin invocation of the CLI fallback fails this test.
    """
    monkeypatch.setattr(ga.sys, "platform", "linux")
    monkeypatch.setattr(ga, "_agy_linux_keyring_has_token", lambda: False)

    def _must_not_call(key: str) -> bool:
        raise AssertionError(f"CLI fallback must not run off macOS (key={key!r})")

    monkeypatch.setattr(harness_install, "harness_cli_logged_in", _must_not_call)
    assert ga.gemini_login_detected() is False


# ---------------------------------------------------------------------------
# Linux OS keyring fallback (agy 1.5.x)
# ---------------------------------------------------------------------------


def test_linux_keyring_login_detected(monkeypatch: pytest.MonkeyPatch) -> None:
    """On Linux with no token file, a keyring-backed login counts as logged in.

    agy 1.5.x can put the OAuth credential in the Secret Service and write
    neither token file, so a file-only check reported ``antigravity-native``
    as unconfigured for a user who was in fact signed in.
    """
    monkeypatch.setattr(ga.sys, "platform", "linux")
    monkeypatch.setattr(ga, "_agy_linux_keyring_has_token", lambda: True)

    def _must_not_call(key: str) -> bool:
        raise AssertionError(f"CLI fallback must not run on Linux (key={key!r})")

    monkeypatch.setattr(harness_install, "harness_cli_logged_in", _must_not_call)
    assert ga.gemini_login_detected() is True


def test_linux_keyring_absent_not_detected(monkeypatch: pytest.MonkeyPatch) -> None:
    """On Linux with no token file and no keyring entry, detection is False."""
    monkeypatch.setattr(ga.sys, "platform", "linux")
    monkeypatch.setattr(ga, "_agy_linux_keyring_has_token", lambda: False)
    assert ga.gemini_login_detected() is False


def test_linux_token_file_short_circuits_keyring_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A usable token file wins on Linux without paying for a keyring probe."""
    monkeypatch.setattr(ga.sys, "platform", "linux")
    linux = _write(tmp_path / "antigravity-oauth-token", {"token": {"access_token": "ya29.linux"}})
    monkeypatch.setattr(ga, "GEMINI_OAUTH_CRED_PATHS", (linux,))

    def _must_not_call() -> bool:
        raise AssertionError("file-present path must not query the keyring")

    monkeypatch.setattr(ga, "_agy_linux_keyring_has_token", _must_not_call)
    assert ga.gemini_login_detected() is True


def test_linux_explicit_creds_path_skips_keyring_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An explicit *creds_path* checks only that file on Linux too."""
    monkeypatch.setattr(ga.sys, "platform", "linux")

    def _must_not_call() -> bool:
        raise AssertionError("explicit creds_path must not query the keyring")

    monkeypatch.setattr(ga, "_agy_linux_keyring_has_token", _must_not_call)
    assert ga.gemini_auth_has_credential(tmp_path / "nope.json") is False


@pytest.fixture
def _real_keyring_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    """Restore the real probe and neutralize the locked-state pre-check.

    The tests below exercise :func:`_agy_linux_keyring_has_token` itself
    (restored from :data:`_REAL_AGY_LINUX_KEYRING_HAS_TOKEN`, past the
    autouse fixture's blanket stub) against a fake ``keyring`` module. The
    locked-state check is covered separately below, so here it is pinned to
    "inconclusive" (``None``) so every test free to reach the real
    ``keyring.get_password`` call regardless of this host's real D-Bus state.

    :param monkeypatch: pytest's env/attr patching fixture.
    :returns: None.
    """
    monkeypatch.setattr(ga, "_agy_linux_keyring_has_token", _REAL_AGY_LINUX_KEYRING_HAS_TOKEN)
    monkeypatch.setattr(ga, "_agy_linux_keyring_collection_locked", lambda: None)


def test_agy_linux_keyring_has_token_present(
    monkeypatch: pytest.MonkeyPatch, _real_keyring_probe: None
) -> None:
    """A keyring entry under the agy service/username reads as present."""

    def _get_password(service: str, username: str) -> str | None:
        assert (service, username) == (
            ga._AGY_LINUX_KEYRING_SERVICE,
            ga._AGY_LINUX_KEYRING_USERNAME,
        )
        return "ya29.secret"

    monkeypatch.setitem(sys.modules, "keyring", _fake_keyring_module(_get_password))
    assert ga._agy_linux_keyring_has_token() is True


def test_agy_linux_keyring_has_token_absent(
    monkeypatch: pytest.MonkeyPatch, _real_keyring_probe: None
) -> None:
    """No matching keyring entry (``get_password`` returns ``None``) reads as absent."""
    monkeypatch.setitem(
        sys.modules, "keyring", _fake_keyring_module(lambda service, username: None)
    )
    assert ga._agy_linux_keyring_has_token() is False


@pytest.mark.parametrize("blank", ["", "   ", "\t\n"])
def test_agy_linux_keyring_has_token_whitespace_only_absent(
    monkeypatch: pytest.MonkeyPatch, _real_keyring_probe: None, blank: str
) -> None:
    """A whitespace-only (or empty) stored value is not a usable token.

    Mirrors ``_file_carries_token``'s stripped-non-empty rule (``:200-202``):
    ``bool(token)`` alone would read a whitespace-only string as truthy and
    falsely report a credential that isn't actually usable.
    """
    monkeypatch.setitem(
        sys.modules, "keyring", _fake_keyring_module(lambda service, username: blank)
    )
    assert ga._agy_linux_keyring_has_token() is False


def test_agy_linux_keyring_has_token_backend_unavailable(
    monkeypatch: pytest.MonkeyPatch, _real_keyring_probe: None
) -> None:
    """A keyring backend error (locked / no Secret Service) reads as absent, not an error."""

    def _raise(service: str, username: str) -> str | None:
        raise RuntimeError("no backend")

    monkeypatch.setitem(sys.modules, "keyring", _fake_keyring_module(_raise))
    assert ga._agy_linux_keyring_has_token() is False


def test_agy_linux_keyring_has_token_missing_dependency(
    monkeypatch: pytest.MonkeyPatch, _real_keyring_probe: None
) -> None:
    """A missing ``keyring`` package (optional dependency not installed) reads as absent."""
    monkeypatch.setitem(sys.modules, "keyring", None)
    assert ga._agy_linux_keyring_has_token() is False


def test_agy_linux_keyring_has_token_times_out(
    monkeypatch: pytest.MonkeyPatch, _real_keyring_probe: None
) -> None:
    """A probe that outlives the bound reads as absent instead of blocking.

    Simulates a locked keyring stuck on an unanswered unlock prompt: the probe
    thread never returns, so the function must still return within its own
    timeout rather than waiting on the thread.
    """
    release = threading.Event()

    def _blocking_get_password(service: str, username: str) -> str | None:
        release.wait(timeout=5)
        return "ya29.too-late"

    monkeypatch.setattr(ga, "_AGY_LINUX_KEYRING_PROBE_TIMEOUT_S", 0.05)
    monkeypatch.setitem(sys.modules, "keyring", _fake_keyring_module(_blocking_get_password))
    try:
        assert ga._agy_linux_keyring_has_token() is False
    finally:
        release.set()
        thread = ga._keyring_probe_thread
        if thread is not None:
            thread.join(5)


def test_agy_linux_keyring_has_token_repeated_timeouts_single_flight(
    monkeypatch: pytest.MonkeyPatch, _real_keyring_probe: None
) -> None:
    """Several consecutive polls while the first lookup is still blocked must
    not pile up additional probe threads or additional keyring lookups.

    Simulates a keyring stuck on an unanswered unlock prompt — the exact
    scenario the single-flight guard (``_keyring_probe_thread`` /
    ``_keyring_probe_lock``) exists for: without it, every poll below would
    start its own thread and its own ``get_password`` call, leaving one
    blocked thread behind per poll forever.
    """
    release = threading.Event()
    call_count = 0
    count_lock = threading.Lock()

    def _blocking_get_password(service: str, username: str) -> str | None:
        nonlocal call_count
        with count_lock:
            call_count += 1
        release.wait(timeout=5)
        return "ya29.too-late"

    monkeypatch.setattr(ga, "_AGY_LINUX_KEYRING_PROBE_TIMEOUT_S", 0.05)
    monkeypatch.setitem(sys.modules, "keyring", _fake_keyring_module(_blocking_get_password))
    try:
        # Several consecutive readiness polls land while the first lookup is
        # still blocked on the (simulated) unlock prompt.
        for _ in range(5):
            assert ga._agy_linux_keyring_has_token() is False
        # Single-flight: only the very first poll's probe thread ever called
        # into the keyring — the other four reused it instead of starting
        # their own, so no additional lookups piled up.
        assert call_count == 1
        # And exactly one probe thread exists, still running (not replaced).
        probe_thread = ga._keyring_probe_thread
        assert probe_thread is not None
        assert probe_thread.is_alive()
    finally:
        release.set()
        thread = ga._keyring_probe_thread
        if thread is not None:
            thread.join(5)


def test_agy_linux_keyring_has_token_thread_start_failure_not_ready(
    monkeypatch: pytest.MonkeyPatch, _real_keyring_probe: None
) -> None:
    """A failure to even start the probe thread (e.g. OS thread limit hit)
    reads as absent instead of raising out of a readiness poll."""

    def _raise_runtime_error(*args: object, **kwargs: object) -> None:
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(ga.threading, "Thread", _raise_runtime_error)
    assert ga._agy_linux_keyring_has_token() is False


def test_agy_linux_keyring_has_token_locked_skips_get_password(
    monkeypatch: pytest.MonkeyPatch, _real_keyring_probe: None
) -> None:
    """A collection the lock pre-check reports locked is never queried for the
    secret — ``keyring.get_password`` would unlock-and-prompt interactively."""
    monkeypatch.setattr(ga, "_agy_linux_keyring_collection_locked", lambda: True)

    def _must_not_call(service: str, username: str) -> str | None:
        raise AssertionError("a locked collection must not be queried for the secret")

    monkeypatch.setitem(sys.modules, "keyring", _fake_keyring_module(_must_not_call))
    assert ga._agy_linux_keyring_has_token() is False


# ---------------------------------------------------------------------------
# _agy_linux_keyring_collection_locked (the prompt-free lock pre-check)
# ---------------------------------------------------------------------------


def _fake_secretstorage_module(locked: bool):
    """Build a stand-in for ``secretstorage`` reporting a fixed locked state."""
    collection = SimpleNamespace(is_locked=lambda: locked)
    connection = SimpleNamespace(close=lambda: None)
    return SimpleNamespace(
        dbus_init=lambda: connection,
        get_default_collection=lambda connection: collection,
    )


def test_collection_locked_true(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "secretstorage", _fake_secretstorage_module(locked=True))
    assert ga._agy_linux_keyring_collection_locked() is True


def test_collection_locked_false(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "secretstorage", _fake_secretstorage_module(locked=False))
    assert ga._agy_linux_keyring_collection_locked() is False


def test_collection_locked_inconclusive_when_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing ``secretstorage`` (different backend, e.g. kwallet) is
    inconclusive, not "locked" — callers fall back to the normal probe."""
    monkeypatch.setitem(sys.modules, "secretstorage", None)
    assert ga._agy_linux_keyring_collection_locked() is None


def test_collection_locked_inconclusive_on_dbus_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def _raise() -> None:
        raise RuntimeError("no D-Bus session")

    fake = SimpleNamespace(dbus_init=_raise, get_default_collection=lambda connection: None)
    monkeypatch.setitem(sys.modules, "secretstorage", fake)
    assert ga._agy_linux_keyring_collection_locked() is None


# ---------------------------------------------------------------------------
# Integrated: gemini_login_detected() through the real probe, not a stub
# ---------------------------------------------------------------------------


def test_linux_keyring_login_detected_integrated(
    monkeypatch: pytest.MonkeyPatch, _real_keyring_probe: None
) -> None:
    """End-to-end: ``gemini_login_detected()`` drives the real keyring probe
    against a fake ``keyring`` module, rather than stubbing
    ``_agy_linux_keyring_has_token`` itself as the wiring tests above do."""
    monkeypatch.setattr(ga.sys, "platform", "linux")
    monkeypatch.setitem(
        sys.modules, "keyring", _fake_keyring_module(lambda service, username: "ya29.secret")
    )
    assert ga.gemini_login_detected() is True


def test_token_file_short_circuits_cli_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A usable token file wins on macOS without paying for a subprocess."""
    monkeypatch.setattr(ga.sys, "platform", "darwin")
    macos = _write(tmp_path / "oauth_creds.json", {"access_token": "ya29.macos"})
    monkeypatch.setattr(ga, "GEMINI_OAUTH_CRED_PATHS", (macos,))

    def _must_not_call(key: str) -> bool:
        raise AssertionError(f"file-present path must not invoke the CLI (key={key!r})")

    monkeypatch.setattr(harness_install, "harness_cli_logged_in", _must_not_call)
    assert ga.gemini_login_detected() is True


def test_explicit_creds_path_skips_cli_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An explicit *creds_path* checks only that file — the fallback stays off.

    The caller named the signal it wants, so a Keychain login must not rescue a
    file it explicitly asked about. Pinned because the carve-out is load-bearing
    for the documented semantics and for test isolation.
    """
    monkeypatch.setattr(ga.sys, "platform", "darwin")

    def _must_not_call(key: str) -> bool:
        raise AssertionError(f"explicit creds_path must not invoke the CLI (key={key!r})")

    monkeypatch.setattr(harness_install, "harness_cli_logged_in", _must_not_call)
    assert ga.gemini_auth_has_credential(tmp_path / "nope.json") is False


# ---------------------------------------------------------------------------
# Readiness must never raise
# ---------------------------------------------------------------------------


def test_unreadable_home_reads_as_no_credential(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An inaccessible ~/.gemini reads as not-logged-in rather than raising.

    This verdict feeds the daemon's hello frame and readiness refresh loop, both
    of which call it unguarded, so one odd-permission home must not abort them.
    """
    home = tmp_path / "locked"
    (home / "antigravity-cli").mkdir(parents=True)
    macos = home / "oauth_creds.json"
    linux = home / "antigravity-cli" / "antigravity-oauth-token"
    macos.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(ga, "GEMINI_OAUTH_CRED_PATHS", (macos, linux))
    home.chmod(0o000)
    try:
        assert ga.gemini_login_detected() is False
    finally:
        # Restore before tmp_path cleanup, which cannot remove a mode-000 dir.
        home.chmod(0o700)


@pytest.mark.parametrize(
    "error",
    [
        OSError("spawn failed"),
        subprocess.TimeoutExpired(cmd="agy models", timeout=30),
        subprocess.SubprocessError("boom"),
        ValueError("bad args"),
    ],
)
def test_cli_fallback_failure_reads_as_no_credential(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    """A fallback that cannot run reads as not-logged-in rather than raising.

    ``harness_cli_logged_in`` already absorbs a missing binary, a non-zero exit,
    and a timeout; this pins the outer contract so a future change there cannot
    turn a probe failure into a crashed readiness poll.
    """
    monkeypatch.setattr(ga.sys, "platform", "darwin")

    def _raise(key: str) -> bool:
        raise error

    monkeypatch.setattr(harness_install, "harness_cli_logged_in", _raise)
    assert ga.gemini_login_detected() is False
