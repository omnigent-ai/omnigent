"""Tests for Chrome browser signed-in profile detection."""

from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from omnigent.runner import chrome_browser_profile
from omnigent.runner.chrome_browser_profile import (
    CHROME_BROWSER_PROFILE_SETUP_ENV,
    ChromeBrowserProfileSetup,
    ProfileStateReader,
    ProfileStatus,
    address_prefix_matches,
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


@pytest.mark.parametrize(
    ("prefix", "url", "matches"),
    [
        ("https://sso.example.com/signin", "https://sso.example.com/signin?next=%2F", True),
        ("https://sso.example.com/signin", "https://sso.example.com/signin/mfa", True),
        ("https://sso.example.com/signin", "https://sso.example.com/settings", False),
        # A bare origin ends at its host, so a look-alike host never matches.
        ("https://sso.example.com", "https://sso.example.com/any", True),
        ("https://sso.example.com", "https://sso.example.com?x=1", True),
        ("https://sso.example.com", "https://sso.example.com", True),
        ("https://sso.example.com", "https://sso.example.com.evil.test/", False),
        ("https://sso.example.com", "https://sso.example.com:8443/", False),
        ("https://sso.example.com/", "https://evil.test/?next=https://sso.example.com/", False),
        # Plain addresses aren't patterns: regex characters match only themselves.
        ("https://app.example.com/a.b", "https://app.example.com/aXb", False),
        ("  ", "https://example.com/", False),
        # A hand-built prefix that doesn't parse never matches, instead of raising.
        ("https://[::1", "https://[::1]/", False),
    ],
)
def test_address_prefixes_match_from_the_start_and_respect_the_host(
    prefix: str, url: str, matches: bool
) -> None:
    assert address_prefix_matches(prefix, url) is matches


def test_each_pattern_field_can_hold_plain_address_prefixes_instead_of_regexes() -> None:
    setting = ChromeBrowserProfileSetup(
        setup_start_url="https://sso.example.com/start",
        setup_done_pattern="https://app.example.com/home",
        setup_done_match="prefix",
        needs_setup_patterns=["https://sso.example.com/signin", "https://sso.example.com/mfa("],
        needs_setup_match="prefix",
        first_setup_patterns=[r"https://idp\.example\.com/.*"],
    )

    assert setting.is_done_page("https://app.example.com/home?tab=1")
    assert not setting.is_done_page("https://app.example.com/other")
    assert setting.needs_setup("https://sso.example.com/mfa(1)", setup_completed=True)
    assert not setting.needs_setup(
        "https://sso.example.com.evil.test/signin", setup_completed=True
    )
    # Fields left as regexes keep full-match regex semantics.
    assert setting.needs_setup("https://idp.example.com/x", setup_completed=False)
    assert _SETTING.is_done_page("https://docs.example.com/home")
    assert not _SETTING.is_done_page("https://docs.example.com/home/x")


def test_a_bad_regex_is_rejected_only_where_the_field_is_a_regex() -> None:
    with pytest.raises(ValidationError, match="setup_done_pattern isn't a valid regular"):
        ChromeBrowserProfileSetup(setup_start_url="https://a.example.com/", setup_done_pattern="(")
    # A prefix that would match every page, or none, is refused.
    for bad in (
        " ",
        "h",
        "https://",
        "sso.example.com",
        "ftp://files.example.com",
        "https://[::1",
    ):
        with pytest.raises(ValidationError, match="needs http:// or https:// addresses"):
            ChromeBrowserProfileSetup(
                setup_start_url="https://a.example.com/",
                needs_setup_patterns=[bad],
                needs_setup_match="prefix",
            )
    with pytest.raises(ValidationError):
        ChromeBrowserProfileSetup(
            setup_start_url="https://a.example.com/", needs_setup_match="glob"
        )


def test_the_json_form_leaves_out_matching_still_at_its_regex_default() -> None:
    assert _SETTING.to_json_object() == {
        "setup_start_url": "https://accounts.example.com/signin",
        "setup_done_pattern": r"https://docs\.example\.com/home",
        "needs_setup_patterns": [r"https://accounts\.example\.com/(signin|remediate).*"],
        "first_setup_patterns": [r"https://sso\.example\.com/.*"],
    }
    prefixed = ChromeBrowserProfileSetup(
        setup_start_url="https://a.example.com/", needs_setup_match="prefix"
    )
    assert prefixed.to_json_object()["needs_setup_match"] == "prefix"
    assert parse_profile_setup(json.dumps(prefixed.to_json_object())) == prefixed


def test_json_is_serialized_once_per_instance_without_sharing_mutable_results() -> None:
    with patch.object(
        ChromeBrowserProfileSetup,
        "model_dump",
        autospec=True,
        return_value={
            "setup_start_url": "https://example.com/",
            "needs_setup_patterns": ["signin"],
        },
    ) as dump:
        setting = ChromeBrowserProfileSetup(
            setup_start_url="https://example.com/", needs_setup_patterns=["signin"]
        )
        first = setting.to_json_object()
        first["needs_setup_patterns"].append("changed")
        assert setting.to_json_object()["needs_setup_patterns"] == ["signin"]
    dump.assert_called_once_with(setting, mode="json")
    copied = setting.model_copy(update={"setup_start_url": "https://other.example.com/"})
    assert copied.to_json_object()["setup_start_url"] == "https://other.example.com/"
    assert setting.to_json_object()["setup_start_url"] == "https://example.com/"


@pytest.mark.parametrize(
    "values",
    [
        {"needs_setup_patterns": ["signin"] * 65},
        {"first_setup_patterns": ["signin"] * 65},
        {"needs_setup_patterns": ["x" * 4097]},
        {"setup_start_url": "https://example.com/" + "x" * 4096},
        {"setup_done_pattern": "x" * 4097},
        {"future": object()},
    ],
    ids=[
        "too-many-needs-patterns",
        "too-many-first-patterns",
        "long-pattern",
        "long-start",
        "long-done-pattern",
        "non-json-extra",
    ],
)
def test_setting_bounds_cover_patterns_and_extras(values: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        ChromeBrowserProfileSetup.model_validate(
            {"setup_start_url": "https://example.com/", **values}
        )


@pytest.mark.parametrize("size", [16_383, 16_384, 16_385])
def test_setting_compact_json_size_limit(size: int) -> None:
    payload = ChromeBrowserProfileSetup(
        setup_start_url="https://example.com/", future=""
    ).to_json_object()
    baseline_size = len(json.dumps(payload, separators=(",", ":")))
    payload["future"] = "x" * (size - baseline_size)
    assert len(json.dumps(payload, separators=(",", ":"))) == size
    if size > 16_384:
        with pytest.raises(ValidationError, match="at most 16384 characters"):
            ChromeBrowserProfileSetup.model_validate(payload)
    else:
        assert ChromeBrowserProfileSetup.model_validate(payload).to_json_object() == payload


def test_deployment_shaped_setting_fits_the_limits() -> None:
    payload = {
        "setup_start_url": "https://www.google.com/a/example.com/ServiceLogin?continue=https://docs.google.com/",
        "setup_done_pattern": r"https://docs\.google\.com/document/u/0/.*",
        "needs_setup_patterns": [
            r"https://access\.workspace\.google\.com/remediate.*",
            r"https://accounts\.google\.com/(?!.*(?i:oauth|client_id))"
            r"(?:v3/signin|signin|ServiceLogin|AccountChooser|InteractiveLogin|speedbump)(?:[/?#].*)?",
            r"https://www\.google\.com/a/[^/]+/ServiceLogin.*",
        ],
        "first_setup_patterns": [
            r"https://[A-Za-z0-9.-]+\.okta\.com/.*",
            r"https://[A-Za-z0-9.-]+\.okta-gov\.com/.*",
        ],
        "copy_sign_in_domains": [
            "example.com",
            "corp.example.com",
            "signin.example.com",
            "regulated.example.com",
            "code.example.com",
        ],
    }
    assert len(json.dumps(payload)) < 1024
    assert ChromeBrowserProfileSetup.model_validate(payload).to_json_object() == payload


def test_small_json_extras_and_generous_pattern_lists_still_round_trip() -> None:
    payload = {
        "setup_start_url": "https://example.com/",
        "needs_setup_patterns": [f"https://example.com/signin/{index}" for index in range(64)],
        "future": {"enabled": True, "options": [None, 1, 1.5, "value"]},
    }
    setting = ChromeBrowserProfileSetup.model_validate(payload)
    assert setting.to_json_object()["future"] == payload["future"]
    assert parse_profile_setup(json.dumps(setting.to_json_object())) == setting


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
        json.dumps({"setup_start_url": "https://example.com/", "future": "x" * 16384}),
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
        "oversized-setting",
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


def test_prefix_addresses_are_stored_with_a_lower_case_scheme_and_host() -> None:
    setting = ChromeBrowserProfileSetup(
        setup_start_url="https://a.example.com/",
        setup_done_pattern=" HTTPS://App.Example.com/Home ",
        setup_done_match="prefix",
        needs_setup_patterns=["https://user@SSO.example.com/SignIn"],
        needs_setup_match="prefix",
    )

    # Chrome shows hosts in lower case; paths keep their case.
    assert setting.setup_done_pattern == "https://app.example.com/Home"
    assert setting.needs_setup_patterns == ["https://user@sso.example.com/SignIn"]
    assert setting.is_done_page("https://app.example.com/Home?x=1")


@pytest.mark.parametrize(
    "url",
    [
        "https://sso.example.com",
        "https://sso.example.com/",
        "https://sso.example.com?x=1",
        "https://sso.example.com.evil.test/",
        "https://sso.example.com:8443/",
        "https://ssoXexampleYcom/signin",
        "https://sso.example.com/signin",
        "https://sso.example.com/signin?next=%2F",
        "https://sso.example.com/signin(1)",
        "https://sso.example.com/other",
    ],
)
def test_the_regex_form_for_older_hosts_matches_what_the_prefix_does(url: str) -> None:
    prefixed = ChromeBrowserProfileSetup(
        setup_start_url="https://a.example.com/",
        setup_done_pattern="https://sso.example.com",
        setup_done_match="prefix",
        needs_setup_patterns=["https://sso.example.com/signin", "https://sso.example.com/signin("],
        needs_setup_match="prefix",
    )
    legacy = prefixed.regex_only()

    assert "needs_setup_match" not in legacy.to_json_object()
    # An older host ignores `*_match` and full-matches every pattern as a regex.
    old_reader = ChromeBrowserProfileSetup.model_validate(legacy.to_json_object())
    assert old_reader.is_done_page(url) is prefixed.is_done_page(url)
    for completed in (False, True):
        assert old_reader.needs_setup(url, setup_completed=completed) is prefixed.needs_setup(
            url, setup_completed=completed
        )


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        (" Example.COM ", "example.com"),
        ("sub.example.com", "sub.example.com"),
        ("localhost", "localhost"),
        ("bücher.example", "xn--bcher-kva.example"),
        # As Chrome stores it (UTS #46), not IDNA 2003's "fass.de".
        ("faß.de", "xn--fa-hia.de"),
        ("10.0.0.1", "10.0.0.1"),
    ],
)
def test_copy_sign_in_domains_are_bare_lowercase_domains(given: str, expected: str) -> None:
    setting = ChromeBrowserProfileSetup(copy_sign_in_domains=[given, expected])

    assert setting.copy_sign_in_domains == [expected]


@pytest.mark.parametrize(
    "domain",
    [
        "https://example.com",
        "example.com/path",
        "*.example.com",
        "example.com:443",
        "user@example.com",
        "com",
        "",
        "-bad.example.com",
        "exa mple.com",
        ".example.com",
        # A fragment of an address would match other addresses that end with it.
        "1.1",
        "300.0.0.1",
        # Shared by unrelated sites, so copying it would take all of them.
        "co.uk",
        "github.io",
    ],
)
def test_copy_sign_in_domains_refuse_anything_but_a_bare_domain(domain: str) -> None:
    with pytest.raises(ValidationError, match="copy_sign_in_domains"):
        ChromeBrowserProfileSetup(copy_sign_in_domains=[domain])


def test_a_setting_with_only_copy_domains_covers_no_page() -> None:
    setting = ChromeBrowserProfileSetup(copy_sign_in_domains=["example.com"])

    assert not setting.guides_sign_in
    payload = setting.to_json_object()
    assert payload["copy_sign_in_domains"] == ["example.com"]
    assert "setup_start_url" not in payload
    assert profile_status(
        "chrome://managed-user-profile-notice", setting, ChromeBrowserState()
    ) == ProfileStatus("ready")
    assert parse_profile_setup(json.dumps({"copy_sign_in_domains": ["example.com"]})) == setting
    with pytest.raises(ValidationError, match="setup_start_url"):
        ChromeBrowserProfileSetup()


def test_copy_domains_stay_out_of_the_json_until_set() -> None:
    assert "copy_sign_in_domains" not in _SETTING.to_json_object()
    with_domains = _SETTING.model_copy(update={"copy_sign_in_domains": ["example.com"]})
    assert with_domains.to_json_object()["copy_sign_in_domains"] == ["example.com"]
