"""Tests for Chrome browser signed-in profile detection."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

import pytest

from omnigent.runner.chrome_browser_profile import (
    CHROME_BROWSER_PROFILE_SETUP_ENV,
    ChromeBrowserProfileSetup,
    ProfileStateReader,
    ProfileStatus,
    configured_profile_setup,
    parse_profile_setup,
    profile_setup_to_json,
    profile_status,
)
from omnigent.runner.chrome_browser_state import (
    SETUP_FAILED,
    SETUP_RUNNING,
    ChromeBrowserSetup,
    ChromeBrowserState,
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
    environ = {CHROME_BROWSER_PROFILE_SETUP_ENV: profile_setup_to_json(_SETTING)}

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
    ],
    ids=["bad-json", "not-an-object", "no-start-url", "bad-regex", "bad-done-regex"],
)
def test_an_invalid_setting_turns_the_feature_off_with_one_warning(
    raw: str, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="omnigent.runner.chrome_browser_profile"):
        assert parse_profile_setup(raw) is None
        assert parse_profile_setup(raw) is None

    assert len(caplog.records) == 1
    # The value may hold deployment URLs; the warning must not repeat it.
    assert raw not in caplog.text


def test_chromes_own_consent_page_needs_setup_without_a_setting() -> None:
    state = ChromeBrowserState()

    assert profile_status("chrome://managed-user-profile-notice/", None, state).status == (
        "needs_setup"
    )
    assert profile_status("https://example.com/", None, state).status == "ready"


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
            "https://sso.example.com/x",
            ChromeBrowserState(setup=ChromeBrowserSetup(state=SETUP_FAILED, message="Timed out.")),
            ProfileStatus("setup_failed", message="Timed out."),
        ),
        (
            "https://example.com/",
            ChromeBrowserState(setup=ChromeBrowserSetup(state=SETUP_FAILED, message="Timed out.")),
            ProfileStatus("ready"),
        ),
        (
            "https://sso.example.com/x",
            ChromeBrowserState(launch_error="Port 9222 is in use."),
            ProfileStatus("needs_setup", message="Port 9222 is in use."),
        ),
    ],
    ids=[
        "plain-page",
        "first-setup-page",
        "first-setup-page-after-setup",
        "needs-setup-page-after-setup",
        "setup-running-wins",
        "setup-failed-on-a-setup-page",
        "setup-failed-on-a-usable-page",
        "launch-error-message",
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


def test_state_reader_reports_a_change_only_when_the_file_changes(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    reader = ProfileStateReader(path)

    assert reader.read() == (ChromeBrowserState(), False)

    write_state(path, ChromeBrowserState(setup=ChromeBrowserSetup(state=SETUP_RUNNING)))
    state, changed = reader.read()
    assert (state.setup.state, changed) == (SETUP_RUNNING, True)
    assert reader.read()[1] is False

    write_state(path, ChromeBrowserState(setup_completed_at="2026-01-01T00:00:00Z"))
    # Same size as before is possible; force a distinct modification time.
    os.utime(path, ns=(1, 1))
    state, changed = reader.read()
    assert (state.setup_completed_at, changed) == ("2026-01-01T00:00:00Z", True)

    path.unlink()
    assert reader.read() == (ChromeBrowserState(), True)


def test_state_reader_without_a_file_reads_as_empty() -> None:
    assert ProfileStateReader(None).read() == (ChromeBrowserState(), False)
