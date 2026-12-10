"""Tests for Chrome browser signed-in profile detection."""

from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path

import pytest

from omnigent.runner import chrome_browser_profile
from omnigent.runner.chrome_browser_profile import (
    CHROME_BROWSER_PROFILE_SETUP_ENV,
    ChromeBrowserProfileSetup,
    ProfileStateReader,
    ProfileStatus,
    configured_profile_setup,
    parse_profile_setup,
    profile_status,
)
from omnigent.runner.chrome_browser_state import (
    SETUP_FAILED,
    SETUP_RUNNING,
    ChromeBrowserSetup,
    ChromeBrowserState,
    read_state,
    write_state,
)

_SETTING = ChromeBrowserProfileSetup(
    setup_start_url="https://accounts.example.com/signin",
    setup_done_pattern=r"https://docs\.example\.com/home",
    needs_setup_patterns=[r"https://accounts\.example\.com/(signin|remediate).*"],
    first_setup_patterns=[r"https://sso\.example\.com/.*"],
)


@pytest.fixture(autouse=True)
def _fresh_parse_cache() -> None:
    parse_profile_setup.cache_clear()


@pytest.mark.parametrize(
    ("url", "needs_setup"),
    [
        ("https://accounts.example.com/signin?continue=x", True),
        ("https://accounts.example.com/remediate", True),
        # Full match: a look-alike host or a pattern buried in another URL is not a match.
        ("https://accounts.example.com.evil.test/signin", False),
        ("https://evil.test/?next=https://accounts.example.com/signin", False),
        ("https://accounts.example.com/settings", False),
    ],
)
def test_needs_setup_patterns_match_the_whole_url(url: str, needs_setup: bool) -> None:
    assert _SETTING.needs_setup(url, setup_completed=True) is needs_setup


def test_first_setup_patterns_apply_only_until_setup_has_completed() -> None:
    url = "https://sso.example.com/authorize?client=app"

    assert _SETTING.needs_setup(url, setup_completed=False) is True
    assert _SETTING.needs_setup(url, setup_completed=True) is False
    assert (
        _SETTING.needs_setup("https://sso.example.com.evil.test/", setup_completed=False) is False
    )


def test_setting_round_trips_through_its_environment_variable() -> None:
    environ = {CHROME_BROWSER_PROFILE_SETUP_ENV: _SETTING.model_dump_json()}

    assert configured_profile_setup(environ) == _SETTING


@pytest.mark.parametrize("raw", [None, "", "  ", "null", "{}"])
def test_an_empty_or_missing_setting_turns_the_feature_off(raw: str | None) -> None:
    assert parse_profile_setup(raw) is None


@pytest.mark.parametrize(
    "raw",
    [
        "{not json",
        "[]",
        json.dumps({"needs_setup_patterns": ["x"]}),
        json.dumps({"setup_start_url": "https://example.com/", "needs_setup_patterns": ["("]}),
        json.dumps({"setup_start_url": "https://example.com/", "setup_done_pattern": "["}),
        json.dumps(
            {"setup_start_url": "https://example.com/", "needs_setup_patterns": ["a{4294967296}"]}
        ),
        json.dumps(
            {
                "setup_start_url": "https://example.com/",
                "needs_setup_patterns": ["(" * 1000 + ")" * 1000],
            }
        ),
        "[" * 10000 + "0" + "]" * 10000,
    ],
    ids=[
        "bad-json",
        "not-an-object",
        "no-start-url",
        "bad-regex",
        "bad-done-regex",
        "regex-overflow",
        "regex-too-deep",
        "json-too-deep",
    ],
)
def test_an_invalid_setting_turns_the_feature_off_with_one_warning(
    raw: str, caplog: pytest.LogCaptureFixture, restore_recursion_limit: None
) -> None:
    # CEL raises the process-wide limit; the nested regex needs Python's default limit.
    sys.setrecursionlimit(1000)
    with caplog.at_level(logging.WARNING, logger="omnigent.runner.chrome_browser_profile"):
        assert parse_profile_setup(raw) is None
        assert parse_profile_setup(raw) is None

    assert len(caplog.records) == 1
    # The value may hold deployment URLs; the warning must not repeat it.
    assert raw not in caplog.text


def test_chromes_own_consent_page_needs_setup_only_with_a_setting() -> None:
    state = ChromeBrowserState()
    notice = "chrome://managed-user-profile-notice/"

    assert profile_status(notice, _SETTING, state).status == "needs_setup"
    # No setting turns detection fully off, so the user can still click through it.
    assert profile_status(notice, None, state).status == "ready"
    assert profile_status("https://example.com/", None, state).status == "ready"


@pytest.mark.parametrize(
    "setup",
    [
        ChromeBrowserSetup(state=SETUP_RUNNING, started_by_session="conv_1"),
        ChromeBrowserSetup(state=SETUP_FAILED, message="Timed out."),
    ],
    ids=["running", "failed"],
)
def test_no_setting_reads_as_ready_whatever_the_state_file_says(
    setup: ChromeBrowserSetup,
) -> None:
    state = ChromeBrowserState(setup=setup)

    assert profile_status("https://sso.example.com/x", None, state) == ProfileStatus("ready")


def test_unknown_setting_keys_are_logged_once_without_values(
    caplog: pytest.LogCaptureFixture,
) -> None:
    raw = json.dumps(
        {"setup_start_url": "https://example.com/", "needs_setup_pattern": ["https://x/.*"]}
    )

    with caplog.at_level(logging.INFO, logger="omnigent.runner.chrome_browser_profile"):
        setting = parse_profile_setup(raw)
        assert parse_profile_setup(raw) is setting

    assert [record.getMessage() for record in caplog.records] == [
        "Chrome browser profile setup setting has unknown keys: needs_setup_pattern"
    ]
    # Kept when passed on (server frame and runner env), so a newer runner still sees it.
    assert setting is not None
    assert setting.model_dump(mode="json")["needs_setup_pattern"] == ["https://x/.*"]
    assert json.loads(setting.model_dump_json())["needs_setup_pattern"] == ["https://x/.*"]


@pytest.mark.parametrize(
    ("url", "state", "expected"),
    [
        ("https://example.com/", ChromeBrowserState(), ProfileStatus("ready")),
        ("https://sso.example.com/x", ChromeBrowserState(), ProfileStatus("needs_setup")),
        (
            "https://sso.example.com/x",
            ChromeBrowserState(setup_completed_at="2026-01-01T00:00:00Z"),
            ProfileStatus("ready"),
        ),
        (
            "https://accounts.example.com/signin",
            ChromeBrowserState(setup_completed_at="2026-01-01T00:00:00Z"),
            ProfileStatus("needs_setup"),
        ),
        (
            "https://example.com/",
            ChromeBrowserState(
                setup=ChromeBrowserSetup(
                    state=SETUP_RUNNING, started_by_session="conv_1", message="Finish signing in."
                )
            ),
            ProfileStatus("setting_up", message="Finish signing in.", started_by_session="conv_1"),
        ),
        (
            "https://example.com/",
            ChromeBrowserState(
                setup=ChromeBrowserSetup(state=SETUP_RUNNING, close_when_done=True)
            ),
            ProfileStatus("setting_up", close_when_done=True),
        ),
        (
            "https://sso.example.com/x",
            ChromeBrowserState(setup=ChromeBrowserSetup(state=SETUP_FAILED, message="Timed out.")),
            ProfileStatus("setup_failed", message="Timed out."),
        ),
        (
            "https://example.com/",
            ChromeBrowserState(setup=ChromeBrowserSetup(state=SETUP_FAILED, message="Timed out.")),
            ProfileStatus("ready"),
        ),
    ],
    ids=[
        "plain-page",
        "first-setup-page",
        "first-setup-page-after-setup",
        "needs-setup-page-after-setup",
        "setup-running-wins",
        "setup-running-finishes-on-close",
        "setup-failed-on-a-setup-page",
        "setup-failed-on-a-usable-page",
    ],
)
def test_profile_status_combines_the_page_and_the_state_file(
    url: str, state: ChromeBrowserState, expected: ProfileStatus
) -> None:
    assert profile_status(url, _SETTING, state) == expected


def test_profile_status_message_omits_empty_fields() -> None:
    assert ProfileStatus("ready").to_message() == {"type": "profile", "status": "ready"}
    assert ProfileStatus("setting_up", "Wait.", "conv_1").to_message() == {
        "type": "profile",
        "status": "setting_up",
        "message": "Wait.",
        "started_by_session": "conv_1",
    }
    assert ProfileStatus("setting_up", close_when_done=True).to_message() == {
        "type": "profile",
        "status": "setting_up",
        "close_when_done": True,
    }


def test_state_reader_reports_a_change_only_when_the_file_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "state.json"
    reader = ProfileStateReader(path)
    reads: list[Path] = []

    def _counting_read(read_path: Path) -> ChromeBrowserState:
        reads.append(read_path)
        return read_state(read_path)

    monkeypatch.setattr(chrome_browser_profile, "read_state", _counting_read)

    assert reader.read() == (ChromeBrowserState(), False)

    write_state(path, ChromeBrowserState(setup=ChromeBrowserSetup(state=SETUP_RUNNING)))
    state, changed = reader.read()
    assert (state.setup.state, changed) == (SETUP_RUNNING, True)
    assert reader.read()[1] is False
    assert len(reads) == 1

    write_state(path, ChromeBrowserState(setup_completed_at="2026-01-01T00:00:00Z"))
    # Same size as before is possible; force a distinct modification time.
    os.utime(path, ns=(1, 1))
    state, changed = reader.read()
    assert (state.setup_completed_at, changed) == ("2026-01-01T00:00:00Z", True)
    assert len(reads) == 2

    # An atomic replace with the same mtime and size is still seen, via the inode.
    replacement = tmp_path / "replacement.json"
    write_state(replacement, ChromeBrowserState(setup_completed_at="2026-02-02T00:00:00Z"))
    os.utime(replacement, ns=(1, 1))
    assert replacement.stat().st_size == path.stat().st_size
    keep_inode = tmp_path / "keep-inode"
    os.link(path, keep_inode)  # stops the old inode number being reused
    os.replace(replacement, path)
    state, changed = reader.read()
    assert (state.setup_completed_at, changed) == ("2026-02-02T00:00:00Z", True)
    assert len(reads) == 3

    path.unlink()
    assert reader.read() == (ChromeBrowserState(), True)


def test_state_reader_reads_a_file_that_isnt_utf8_as_empty(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    path.write_bytes(b"\xff\xfe not utf-8")

    assert ProfileStateReader(path).read() == (ChromeBrowserState(), False)


def test_state_reader_without_a_file_reads_as_empty() -> None:
    assert ProfileStateReader(None).read() == (ChromeBrowserState(), False)
