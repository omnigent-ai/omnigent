"""Otto's settings validation: notifications, flags, snoozes, unflags and in-app links."""

from __future__ import annotations

from typing import Any

import pytest

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.assistant_settings import (
    DEFAULT_NOTIFICATIONS,
    FLAG_REASON_MAX_CHARS,
    MAX_SNOOZES,
    SNOOZE_MAX_SECONDS,
    flag_id,
    in_app_href,
    merge_notifications,
    notifications_settings,
    suggestion_dial,
    valid_timezone,
    validate_flag_body,
    validate_flag_reason,
    validate_flag_ref,
    validate_item_id,
    validate_notifications,
    validate_snooze,
    validate_unflag,
)

_NOW = 1_800_000_000


def _refused(call: Any) -> str:
    with pytest.raises(OmnigentError) as raised:
        call()
    assert raised.value.code == ErrorCode.INVALID_INPUT
    return str(raised.value)


def test_defaults_are_the_documented_notification_settings() -> None:
    assert notifications_settings({}) == {
        "toasts": True,
        "sound": False,
        "desktop": "needs_you",
        "quiet_hours": {"enabled": True, "start_hour": 9, "end_hour": 18, "timezone": None},
        "suggestions": "normal",
    }


def test_stored_values_override_the_defaults_and_unknown_stored_keys_are_dropped() -> None:
    stored = {
        "notifications": {
            "sound": True,
            "quiet_hours": {"timezone": "Europe/Paris", "legacy": 1},
            "retired": "x",
        }
    }
    settings = notifications_settings(stored)

    assert settings["sound"] is True
    assert settings["quiet_hours"] == {
        "enabled": True,
        "start_hour": 9,
        "end_hour": 18,
        "timezone": "Europe/Paris",
    }
    assert "retired" not in settings


def test_a_partial_body_changes_only_the_fields_it_names() -> None:
    assert validate_notifications({"toasts": False}) == {"toasts": False}
    assert validate_notifications({"quiet_hours": {"end_hour": 17}}) == {
        "quiet_hours": {"end_hour": 17}
    }
    assert validate_notifications({}) == {}
    assert validate_notifications({"suggestions": "quiet"}) == {"suggestions": "quiet"}


def test_the_suggestion_dial_reads_a_stray_stored_value_as_normal() -> None:
    assert suggestion_dial(notifications_settings({"notifications": {"suggestions": "more"}})) == (
        "more"
    )
    assert suggestion_dial(notifications_settings({"notifications": {"suggestions": "loud"}})) == (
        "normal"
    )


def test_merging_a_nested_change_keeps_the_other_quiet_hours() -> None:
    merged = merge_notifications({}, {"quiet_hours": {"enabled": False}})

    assert merged["quiet_hours"] == {**DEFAULT_NOTIFICATIONS["quiet_hours"], "enabled": False}
    assert merged["desktop"] == "needs_you"


@pytest.mark.parametrize(
    "body",
    [
        {"toasts": "yes"},
        {"toasts": 1},
        {"sound": None},
        {"desktop": "everyone"},
        {"quiet_hours": {"start_hour": 24}},
        {"quiet_hours": {"start_hour": -1}},
        {"quiet_hours": {"end_hour": True}},
        {"quiet_hours": {"start_hour": "9"}},
        {"quiet_hours": {"enabled": "false"}},
        {"quiet_hours": {"timezone": "Mars/Olympus"}},
        {"quiet_hours": {"timezone": "../../etc/passwd"}},
        {"quiet_hours": {"timezone": ""}},
        {"quiet_hours": {"timezone": 5}},
        {"quiet_hours": {"midnight": True}},
        {"suggestions": "loud"},
        {"suggestions": 3},
        {"unknown_field": True},
        ["toasts"],
        None,
    ],
)
def test_a_bad_notification_value_is_refused(body: Any) -> None:
    _refused(lambda: validate_notifications(body))


def test_the_unknown_time_zone_is_named_in_the_refusal() -> None:
    message = _refused(
        lambda: validate_notifications({"quiet_hours": {"timezone": "Mars/Olympus"}})
    )

    assert "timezone" in message


def test_iana_zones_are_valid_and_junk_is_not() -> None:
    assert valid_timezone("UTC")
    assert valid_timezone("America/New_York")
    assert not valid_timezone("Not/AZone")
    assert not valid_timezone(None)


def test_a_reason_is_trimmed_and_one_line() -> None:
    assert validate_flag_reason("  Fix the nightly sync  ") == "Fix the nightly sync"


@pytest.mark.parametrize(
    "reason",
    ["", "   ", "first line\nsecond", "tab\there", "x" * (FLAG_REASON_MAX_CHARS + 1), 7],
)
def test_a_bad_reason_is_refused(reason: Any) -> None:
    _refused(lambda: validate_flag_reason(reason))


def test_a_ticket_ref_needs_its_project() -> None:
    assert validate_flag_ref({"kind": "ticket", "id": "t1", "project": "Board"}) == (
        "ticket",
        "t1",
        "Board",
    )
    _refused(lambda: validate_flag_ref({"kind": "ticket", "id": "t1"}))


def test_only_a_ticket_ref_takes_a_project_and_only_known_kinds_are_accepted() -> None:
    assert validate_flag_ref({"kind": "session", "id": "s1"}) == ("session", "s1", None)
    assert validate_flag_ref({"kind": "project", "id": "p1"}) == ("project", "p1", None)
    _refused(lambda: validate_flag_ref({"kind": "project", "id": "p1", "project": "x"}))
    _refused(lambda: validate_flag_ref({"kind": "file", "id": "f1"}))
    _refused(lambda: validate_flag_ref({"kind": "session", "id": "s1", "extra": 1}))
    _refused(lambda: validate_flag_ref({"kind": "session", "id": "has space"}))
    _refused(lambda: validate_flag_ref({"kind": "session"}))


def test_a_flag_body_checks_the_ref_and_the_reason_and_nothing_else() -> None:
    assert validate_flag_body({"ref": {"kind": "project", "id": "p1"}, "reason": "Look"}) == (
        "project",
        "p1",
        None,
        "Look",
    )
    _refused(lambda: validate_flag_body({"ref": {"kind": "project", "id": "p1"}}))
    _refused(
        lambda: validate_flag_body(
            {"ref": {"kind": "project", "id": "p1"}, "reason": "Look", "outcome": "x"}
        )
    )


def test_a_flag_id_is_stable_for_the_same_ref() -> None:
    assert flag_id("ticket", "t1") == "flagged:ticket:t1" == flag_id("ticket", "t1")
    assert flag_id("ticket", "t1") != flag_id("session", "t1")


def test_an_unflag_defaults_to_resolved_and_takes_only_known_outcomes() -> None:
    assert validate_unflag({"id": "flagged:project:p1"}) == ("flagged:project:p1", "resolved")
    assert validate_unflag({"id": "flagged:project:p1", "outcome": "dismissed"}) == (
        "flagged:project:p1",
        "dismissed",
    )
    _refused(lambda: validate_unflag({"id": "flagged:project:p1", "outcome": "later"}))
    _refused(lambda: validate_unflag({"outcome": "resolved"}))


def test_an_item_id_must_be_one_token() -> None:
    assert validate_item_id("decision:p1:t1:3") == "decision:p1:t1:3"
    _refused(lambda: validate_item_id("two words"))
    _refused(lambda: validate_item_id(""))
    _refused(lambda: validate_item_id("x" * 201))


def test_a_snooze_runs_to_a_later_time_within_90_days_and_takes_a_preset_choice() -> None:
    assert validate_snooze({"until": _NOW + 3600}, now=_NOW) == (_NOW + 3600, None)
    assert validate_snooze({"until": _NOW + 60, "choice": "hour"}, now=_NOW) == (
        _NOW + 60,
        "hour",
    )
    assert (
        validate_snooze({"until": _NOW + SNOOZE_MAX_SECONDS, "choice": None}, now=_NOW)[0]
        == _NOW + SNOOZE_MAX_SECONDS
    )


@pytest.mark.parametrize(
    "body",
    [
        {"until": _NOW},
        {"until": _NOW - 1},
        {"until": _NOW + SNOOZE_MAX_SECONDS + 1},
        {"until": "tomorrow"},
        {"until": True},
        {"until": _NOW + 60, "choice": "forever"},
        {"until": _NOW + 60, "reason": "later"},
        {},
    ],
)
def test_a_bad_snooze_is_refused(body: Any) -> None:
    _refused(lambda: validate_snooze(body, now=_NOW))


def test_the_snooze_cap_is_a_documented_bound() -> None:
    assert MAX_SNOOZES == 20


@pytest.mark.parametrize(
    ("href", "allowed"),
    [
        ("/projects/abc?ticket=t1", True),
        ("/c/abc", True),
        ("https://example.com/x", False),
        ("//example.com/x", False),
        ("javascript:alert(1)", False),
        ("/\\example.com", False),
        ("relative/path", False),
        ("", False),
        (None, False),
        ("/ok\nevil", False),
    ],
)
def test_only_paths_inside_omnigent_are_in_app(href: Any, allowed: bool) -> None:
    assert in_app_href(href) is allowed
