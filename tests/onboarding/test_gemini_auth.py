"""Tests for :mod:`omnigent.onboarding.gemini_auth`.

Covers both real ``agy`` token formats — macOS ``oauth_creds.json``
(``access_token`` / ``refresh_token``) and Linux
``antigravity-cli/antigravity-oauth-token`` (``{auth_method, token}``) — the
dual-path default that recognizes a logged-in user on either platform, the
cross-platform ``agy models`` fallback for credentials stored in the OS
keyring, and the Linux-only OS keyring probe (agy 1.5.x, which can keep OAuth
in the Secret Service and write no token file) that runs ahead of it. The
Linux file shape was confirmed live against agy 1.0.10 on k3s; the Linux
keyring shape was confirmed live against agy 1.5.30.

The Linux keyring probe applies the same stripped-non-empty rule as the file
check to the secret it reads, but only inside its own short-lived subprocess
— the value itself never crosses back into this process, in tests or in
production.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from omnigent.onboarding import gemini_auth as ga
from omnigent.onboarding import harness_install
from omnigent.onboarding.harness_install import harness_cli_logged_in

# Captured before the autouse fixture below stubs ``ga._agy_linux_keyring_has_token``
# to "absent", so the tests that exercise the real implementation can restore
# it for just their own test.
_REAL_AGY_LINUX_KEYRING_HAS_TOKEN = ga._agy_linux_keyring_has_token


def _write(path: Path, payload: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _fake_secretstorage_module(items):
    """Build a stand-in for ``secretstorage`` whose ``search_items`` yields *items*.

    :mod:`omnigent.onboarding.gemini_auth` imports ``secretstorage`` lazily
    inside :func:`~omnigent.onboarding.gemini_auth._agy_linux_keyring_usable_sync`,
    so swapping ``sys.modules["secretstorage"]`` (rather than an attribute on
    ``ga``) is what that import actually resolves to.

    :param items: The sequence ``search_items`` should yield (empty for "no
        matching entry"); build each with :func:`_fake_secretstorage_item`.
    :returns: An object usable in place of the ``secretstorage`` module.
    """
    connection = SimpleNamespace(close=lambda: None)
    return SimpleNamespace(
        dbus_init=lambda: connection,
        search_items=lambda connection, attributes: iter(items),
    )


def _fake_secretstorage_item(*, locked: bool, secret: bytes | None = None):
    """Build a stand-in for a ``secretstorage.Item``, tracking calls made on it.

    ``locked`` and ``secret`` is the state a test wants to simulate;
    ``.calls`` records whether ``get_secret``/``unlock`` were actually
    invoked, so a test can assert "never called" directly rather than relying
    on an exception — the code under test has a broad ``except Exception``
    around this item, which would otherwise silently swallow a raised
    AssertionError and turn a real bug into a passing test.

    :param locked: What ``is_locked()`` returns.
    :param secret: What ``get_secret()`` returns; omit for a locked item that
        must never call it.
    :returns: A fake item with ``is_locked``, ``get_secret``, ``unlock``, and
        a ``calls`` dict of booleans keyed by those same three names.
    """
    calls = {"is_locked": False, "get_secret": False, "unlock": False}

    def _is_locked() -> bool:
        calls["is_locked"] = True
        return locked

    def _get_secret() -> bytes:
        calls["get_secret"] = True
        assert secret is not None, "get_secret() called on an item with no secret configured"
        return secret

    def _unlock() -> None:
        calls["unlock"] = True

    return SimpleNamespace(
        is_locked=_is_locked, get_secret=_get_secret, unlock=_unlock, calls=calls
    )


@pytest.fixture(autouse=True)
def _isolate_detection(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep detection off the developer's real machine.

    Points the default credential paths at an empty tmp home, neutralizes the
    CLI fallback, and stubs the Linux keyring probe to "absent", so no test
    reads a real ``~/.gemini``, shells out to a real ``agy models``, or
    queries this machine's real OS keyring — any of which, on a signed-in
    host, would flip the not-logged-in assertions. Tests opt back in to
    exactly the signal they exercise.

    :param monkeypatch: pytest's env/attr patching fixture.
    :param tmp_path: pytest's per-test temporary directory fixture.
    :returns: None.
    """
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    home = tmp_path / "gemini-home"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(
        ga,
        "GEMINI_OAUTH_CRED_PATHS",
        (home / "oauth_creds.json", home / "antigravity-cli" / "antigravity-oauth-token"),
    )
    monkeypatch.setattr(harness_install, "harness_cli_logged_in", lambda key, **kwargs: False)
    monkeypatch.setattr(ga, "_agy_linux_keyring_has_token", lambda: False)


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
# OS keyring fallback
# ---------------------------------------------------------------------------


def test_keyring_login_detected_via_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    """A signed-in CLI detects a keyring login even when no token file exists."""
    seen_keys: list[str] = []

    def _fake_logged_in(key: str, *, timeout: float, **kwargs: object) -> bool:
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
    _write(
        tmp_path / "gemini-home" / "antigravity-cli" / "settings.json",
        {"showFeedbackSurvey": False},
    )
    monkeypatch.setattr(harness_install, "harness_cli_logged_in", lambda key, **kwargs: False)
    assert ga.gemini_login_detected() is False


def test_macos_keyring_readiness_rejects_login_only_available_in_real_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(harness_install, "harness_cli_logged_in", harness_cli_logged_in)
    monkeypatch.setattr(harness_install, "_LOGIN_PROBE_CACHE", {})
    monkeypatch.setattr(harness_install, "resolve_cli_binary", lambda name: "/mock/bin/agy")
    real = tmp_path / ".gemini"
    real.mkdir()
    (real / "antigravity-unified-session").touch()

    def probe(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if argv == ["/mock/bin/agy", "models"]:
            return subprocess.CompletedProcess(argv, 0)
        isolated = Path(argv[1].removeprefix("--gemini_dir="))
        assert isolated != real
        assert (isolated / "antigravity-unified-session").is_file()
        return subprocess.CompletedProcess(argv, 1)

    monkeypatch.setattr(harness_install, "run_isolated", probe)
    assert harness_cli_logged_in("gemini")
    assert not ga.gemini_login_detected()


@pytest.mark.parametrize("platform", ["linux", "darwin", "win32"])
@pytest.mark.parametrize("outcome", ["success", "failure", "timeout", "missing"])
def test_keyring_login_uses_bounded_cli_probe(
    monkeypatch: pytest.MonkeyPatch, platform: str, outcome: str
) -> None:
    """Keyring-only logins use the non-interactive status command on every OS."""
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(harness_install, "harness_cli_logged_in", harness_cli_logged_in)
    monkeypatch.setattr(harness_install, "_LOGIN_PROBE_CACHE", {})
    monkeypatch.setattr(harness_install, "resolve_cli_binary", lambda name: "/mock/bin/agy")
    run = Mock(return_value=subprocess.CompletedProcess([], 0 if outcome == "success" else 1))
    if outcome == "timeout":
        run.side_effect = subprocess.TimeoutExpired(
            cmd="agy models", timeout=harness_install.READINESS_CLI_PROBE_TIMEOUT_S
        )
    elif outcome == "missing":
        run.side_effect = FileNotFoundError("agy unavailable")
    monkeypatch.setattr(harness_install, "run_isolated", run)

    assert ga.gemini_login_detected() is (outcome == "success")
    args = ["/mock/bin/agy", "models"]
    if platform == "darwin":
        flag = run.call_args.args[0][1]
        assert flag.startswith("--gemini_dir=")
        assert not Path(flag.split("=", 1)[1]).exists()
        args.insert(1, flag)
    run.assert_called_once_with(
        args,
        timeout=harness_install.READINESS_CLI_PROBE_TIMEOUT_S,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        cwd=None,
    )


def test_unresolved_cli_does_not_start_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unavailable agy binary reads as not ready without spawning a process."""
    monkeypatch.setattr(harness_install, "harness_cli_logged_in", harness_cli_logged_in)
    monkeypatch.setattr(harness_install, "resolve_cli_binary", lambda name: None)
    run = Mock(side_effect=AssertionError("unresolved CLI must not start a subprocess"))
    monkeypatch.setattr(harness_install, "run_isolated", run)

    assert ga.gemini_login_detected() is False
    run.assert_not_called()


@pytest.mark.parametrize("platform", ["linux", "darwin", "win32"])
def test_api_key_short_circuits_cli_fallback(
    monkeypatch: pytest.MonkeyPatch, platform: str
) -> None:
    """An API key avoids the CLI probe even when no token file exists."""
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-key")
    probe = Mock(side_effect=AssertionError("API key must bypass the CLI"))
    monkeypatch.setattr(harness_install, "harness_cli_logged_in", probe)
    assert ga.gemini_login_detected() is True
    probe.assert_not_called()


@pytest.mark.parametrize("platform", ["linux", "darwin", "win32"])
def test_token_file_short_circuits_cli_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, platform: str
) -> None:
    """A usable token file wins without paying for a subprocess."""
    monkeypatch.setattr(sys, "platform", platform)
    macos = _write(tmp_path / "oauth_creds.json", {"access_token": "ya29.macos"})
    monkeypatch.setattr(ga, "GEMINI_OAUTH_CRED_PATHS", (macos,))

    def _must_not_call(key: str, *, timeout: float) -> bool:
        raise AssertionError(f"file-present path must not invoke the CLI (key={key!r})")

    monkeypatch.setattr(harness_install, "harness_cli_logged_in", _must_not_call)
    assert ga.gemini_login_detected() is True


@pytest.mark.parametrize("platform", ["linux", "darwin", "win32"])
def test_explicit_creds_path_skips_cli_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, platform: str
) -> None:
    """An explicit *creds_path* checks only that file — the fallback stays off.

    The caller named the signal it wants, so a Keychain login must not rescue a
    file it explicitly asked about. Pinned because the carve-out is load-bearing
    for the documented semantics and for test isolation.
    """
    monkeypatch.setattr(sys, "platform", platform)

    def _must_not_call(key: str, *, timeout: float) -> bool:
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
        subprocess.TimeoutExpired(
            cmd="agy models", timeout=harness_install.READINESS_CLI_PROBE_TIMEOUT_S
        ),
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

    def _raise(key: str, *, timeout: float, **kwargs: object) -> bool:
        raise error

    monkeypatch.setattr(harness_install, "harness_cli_logged_in", _raise)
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

    def _must_not_call(key: str, **kwargs: object) -> bool:
        raise AssertionError(f"CLI fallback must not run on Linux (key={key!r})")

    monkeypatch.setattr(harness_install, "harness_cli_logged_in", _must_not_call)
    assert ga.gemini_login_detected() is True


def test_linux_keyring_absent_not_detected(monkeypatch: pytest.MonkeyPatch) -> None:
    """On Linux with no token file and no keyring entry, detection is False."""
    monkeypatch.setattr(ga.sys, "platform", "linux")
    monkeypatch.setattr(ga, "_agy_linux_keyring_has_token", lambda: False)
    assert ga.gemini_login_detected() is False


def test_linux_keyring_miss_falls_through_to_cli_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Linux keyring miss (or probe failure, which also surfaces as a miss —
    see :func:`_agy_linux_keyring_has_token`'s own fail-closed contract) falls
    through to the CLI probe rather than reporting not-logged-in outright.
    """
    monkeypatch.setattr(ga.sys, "platform", "linux")
    monkeypatch.setattr(ga, "_agy_linux_keyring_has_token", lambda: False)
    seen_keys: list[str] = []

    def _fake_logged_in(key: str, *, timeout: float) -> bool:
        seen_keys.append(key)
        return True

    monkeypatch.setattr(harness_install, "harness_cli_logged_in", _fake_logged_in)
    assert ga.gemini_login_detected() is True
    assert seen_keys == ["gemini"]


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


@pytest.mark.parametrize("platform", ["darwin", "win32"])
def test_non_linux_never_runs_keyring_probe(
    monkeypatch: pytest.MonkeyPatch, platform: str
) -> None:
    """Off Linux the Secret Service probe never runs — only the CLI fallback.

    The Linux keyring probe is a Secret Service/D-Bus call that has no
    equivalent wiring on macOS or Windows, so it must stay off there; the
    stub raises if called, so any off-Linux invocation fails this test.
    """
    monkeypatch.setattr(ga.sys, "platform", platform)

    def _must_not_call() -> bool:
        raise AssertionError(f"keyring probe must not run off Linux (platform={platform!r})")

    monkeypatch.setattr(ga, "_agy_linux_keyring_has_token", _must_not_call)
    monkeypatch.setattr(harness_install, "harness_cli_logged_in", lambda key, **kwargs: True)
    assert ga.gemini_login_detected() is True


# ---------------------------------------------------------------------------
# _agy_linux_keyring_usable_sync — the prompt-free usability check.
#
# Has no process-specific behavior (it is only ever imported and called, by
# this module's own subprocess command and by the tests below), so it is
# tested directly, in-process, against a fake ``secretstorage`` module.
# ---------------------------------------------------------------------------


def test_agy_linux_keyring_usable_sync_unlocked_non_empty_usable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unlocked matching item with a non-empty secret reads as usable."""

    def _search_items(connection: object, attributes: dict[str, str]) -> object:
        assert attributes == {
            "service": ga._AGY_LINUX_KEYRING_SERVICE,
            "username": ga._AGY_LINUX_KEYRING_USERNAME,
        }
        return iter([_fake_secretstorage_item(locked=False, secret=b"ya29.secret")])

    fake = SimpleNamespace(
        dbus_init=lambda: SimpleNamespace(close=lambda: None), search_items=_search_items
    )
    monkeypatch.setitem(sys.modules, "secretstorage", fake)
    assert ga._agy_linux_keyring_usable_sync() is True


@pytest.mark.parametrize("blank", [b"", b"   ", b"\t\n"])
def test_agy_linux_keyring_usable_sync_unlocked_blank_not_usable(
    monkeypatch: pytest.MonkeyPatch, blank: bytes
) -> None:
    """An unlocked item whose secret is empty or whitespace-only is not usable.

    Mirrors ``_file_carries_token``'s stripped-non-empty rule: without it, a
    blank stored value would read as a usable credential that isn't actually
    usable (the pass-1 false positive the round-3 review flagged).
    """
    item = _fake_secretstorage_item(locked=False, secret=blank)
    monkeypatch.setitem(sys.modules, "secretstorage", _fake_secretstorage_module([item]))
    assert ga._agy_linux_keyring_usable_sync() is False


def test_agy_linux_keyring_usable_sync_undecodable_secret_not_usable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A secret that fails to decode as UTF-8 is not usable, not an error."""
    item = _fake_secretstorage_item(locked=False, secret=b"\xff\xfe")
    monkeypatch.setitem(sys.modules, "secretstorage", _fake_secretstorage_module([item]))
    assert ga._agy_linux_keyring_usable_sync() is False


def test_agy_linux_keyring_usable_sync_locked_not_usable_skips_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A locked item is not usable, and its secret is never read nor unlocked
    — ``get_secret()``/``unlock()`` would be the prompt-risking calls."""
    item = _fake_secretstorage_item(locked=True)
    monkeypatch.setitem(sys.modules, "secretstorage", _fake_secretstorage_module([item]))
    assert ga._agy_linux_keyring_usable_sync() is False
    assert item.calls["get_secret"] is False
    assert item.calls["unlock"] is False


def test_agy_linux_keyring_usable_sync_mixed_locked_and_usable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Several matching items, one locked and one usable: still usable
    overall, and the locked item's secret is still never touched."""
    locked_item = _fake_secretstorage_item(locked=True)
    usable_item = _fake_secretstorage_item(locked=False, secret=b"ya29.secret")
    monkeypatch.setitem(
        sys.modules, "secretstorage", _fake_secretstorage_module([locked_item, usable_item])
    )
    assert ga._agy_linux_keyring_usable_sync() is True
    assert locked_item.calls["get_secret"] is False
    assert locked_item.calls["unlock"] is False


def test_agy_linux_keyring_usable_sync_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    """No matching item (``search_items`` yields nothing) reads as absent."""
    monkeypatch.setitem(sys.modules, "secretstorage", _fake_secretstorage_module([]))
    assert ga._agy_linux_keyring_usable_sync() is False


def test_agy_linux_keyring_usable_sync_backend_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A D-Bus/backend failure (no session, locked out entirely) reads as
    absent, not an error — this is the fail-closed "unknown state" case."""

    def _raise() -> None:
        raise RuntimeError("no D-Bus session")

    fake = SimpleNamespace(dbus_init=_raise, search_items=lambda connection, attributes: iter([]))
    monkeypatch.setitem(sys.modules, "secretstorage", fake)
    assert ga._agy_linux_keyring_usable_sync() is False


def test_agy_linux_keyring_usable_sync_missing_dependency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing ``secretstorage`` package (optional dependency not
    installed, or a different backend such as kwallet) reads as absent."""
    monkeypatch.setitem(sys.modules, "secretstorage", None)
    assert ga._agy_linux_keyring_usable_sync() is False


# ---------------------------------------------------------------------------
# _agy_linux_keyring_has_token — the bounded, killable subprocess boundary.
#
# Mocks run_isolated to prove the wrapper interprets outcomes correctly
# (returncode, timeout, failure-to-spawn); the real-subprocess test at the
# bottom proves the wiring itself is not broken.
# ---------------------------------------------------------------------------


def test_agy_linux_keyring_has_token_present(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ga, "_agy_linux_keyring_has_token", _REAL_AGY_LINUX_KEYRING_HAS_TOKEN)
    monkeypatch.setattr(
        ga,
        "run_isolated",
        lambda *args, **kwargs: subprocess.CompletedProcess(args, 0, b"", b""),
    )
    assert ga._agy_linux_keyring_has_token() is True


def test_agy_linux_keyring_has_token_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ga, "_agy_linux_keyring_has_token", _REAL_AGY_LINUX_KEYRING_HAS_TOKEN)
    monkeypatch.setattr(
        ga,
        "run_isolated",
        lambda *args, **kwargs: subprocess.CompletedProcess(args, 1, b"", b""),
    )
    assert ga._agy_linux_keyring_has_token() is False


def test_agy_linux_keyring_has_token_unexpected_returncode_not_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Any exit code other than the defined "found" (0) reads as absent —
    the fail-closed "unknown state" case for the subprocess boundary."""
    monkeypatch.setattr(ga, "_agy_linux_keyring_has_token", _REAL_AGY_LINUX_KEYRING_HAS_TOKEN)
    monkeypatch.setattr(
        ga,
        "run_isolated",
        lambda *args, **kwargs: subprocess.CompletedProcess(args, 2, b"", b""),
    )
    assert ga._agy_linux_keyring_has_token() is False


def test_agy_linux_keyring_has_token_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    """A probe that outlives the bound reads as absent, not an error.

    ``run_isolated`` itself kills the whole process tree before raising
    ``TimeoutExpired``, so (unlike a thread) nothing from the probe survives
    this — the caller only needs to turn the exception into ``False``.
    """
    monkeypatch.setattr(ga, "_agy_linux_keyring_has_token", _REAL_AGY_LINUX_KEYRING_HAS_TOKEN)

    def _raise_timeout(*args: object, **kwargs: object) -> None:
        raise subprocess.TimeoutExpired(cmd=["python3"], timeout=2.0)

    monkeypatch.setattr(ga, "run_isolated", _raise_timeout)
    assert ga._agy_linux_keyring_has_token() is False


def test_agy_linux_keyring_has_token_spawn_failure_not_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failure to even start the subprocess reads as absent instead of
    raising out of a readiness poll."""
    monkeypatch.setattr(ga, "_agy_linux_keyring_has_token", _REAL_AGY_LINUX_KEYRING_HAS_TOKEN)

    def _raise_oserror(*args: object, **kwargs: object) -> None:
        raise OSError("could not fork")

    monkeypatch.setattr(ga, "run_isolated", _raise_oserror)
    assert ga._agy_linux_keyring_has_token() is False


@pytest.mark.parametrize(("exit_code", "expected"), [(0, True), (1, False)])
def test_agy_linux_keyring_has_token_real_subprocess_exit_code(
    monkeypatch: pytest.MonkeyPatch, exit_code: int, expected: bool
) -> None:
    """End-to-end through a real, unmocked subprocess (no ``run_isolated``
    stub): the wrapper spawns ``sys.executable``, waits for it, and maps its
    exit code to the right boolean. The probe command here is a stand-in for
    the production one — it exits deterministically instead of depending on
    this host's (or CI's) actual Secret Service state — so this test proves
    the subprocess plumbing itself, complementing the in-process usability
    tests above, which already cover ``_agy_linux_keyring_usable_sync``'s
    own logic against a fake backend.
    """
    monkeypatch.setattr(ga, "_agy_linux_keyring_has_token", _REAL_AGY_LINUX_KEYRING_HAS_TOKEN)
    monkeypatch.setattr(
        ga, "_AGY_LINUX_KEYRING_PROBE_COMMAND", f"import sys; sys.exit({exit_code})"
    )
    assert ga._agy_linux_keyring_has_token() is expected


def test_agy_linux_keyring_has_token_real_subprocess_times_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end through a real, unmocked, genuinely slow subprocess: the
    wrapper returns ``False`` within (close to) the configured timeout rather
    than waiting for the child, and the wall-clock time proves the call
    returned rather than blocking — the bound the round-3 review asked for.
    """
    monkeypatch.setattr(ga, "_agy_linux_keyring_has_token", _REAL_AGY_LINUX_KEYRING_HAS_TOKEN)
    monkeypatch.setattr(ga, "_AGY_LINUX_KEYRING_PROBE_TIMEOUT_S", 0.5)
    monkeypatch.setattr(ga, "_AGY_LINUX_KEYRING_PROBE_COMMAND", "import time; time.sleep(30)")
    started = time.monotonic()
    assert ga._agy_linux_keyring_has_token() is False
    assert time.monotonic() - started < 10


# ---------------------------------------------------------------------------
# Integrated: gemini_login_detected() through the real usability check, not a
# stub, against a fake ``secretstorage`` module (in-process, per the round-2
# non-blocking suggestion — the subprocess boundary itself is covered above).
# ---------------------------------------------------------------------------


def test_linux_keyring_login_detected_integrated(monkeypatch: pytest.MonkeyPatch) -> None:
    """``gemini_login_detected()`` drives the real usability check in-process
    against a fake ``secretstorage`` module, rather than stubbing
    ``_agy_linux_keyring_has_token`` itself away as the wiring tests above
    do. ``run_isolated`` is faked to call ``_agy_linux_keyring_usable_sync``
    directly instead of actually spawning a subprocess — a real child process
    could not see this test's faked ``secretstorage`` module anyway, so the
    real-subprocess tests above cover that boundary for real instead.
    """
    monkeypatch.setattr(ga.sys, "platform", "linux")
    monkeypatch.setattr(ga, "_agy_linux_keyring_has_token", _REAL_AGY_LINUX_KEYRING_HAS_TOKEN)
    item = _fake_secretstorage_item(locked=False, secret=b"ya29.secret")
    monkeypatch.setitem(sys.modules, "secretstorage", _fake_secretstorage_module([item]))
    monkeypatch.setattr(
        ga,
        "run_isolated",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args, 0 if ga._agy_linux_keyring_usable_sync() else 1, b"", b""
        ),
    )
    assert ga.gemini_login_detected() is True
