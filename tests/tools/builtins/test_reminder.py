"""Tests for the ``sys_reminder_set`` schema and its time and rule helpers.

The rule a reminder saves must fire exactly once, at the requested minute, under
the database scheduler's creation-anchored ``COUNT``; these tests check that
against the scheduler's own :func:`get_next_fire_time`.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest

from omnigent.server.scheduled.rrule import get_next_fire_time, validate_rrule
from omnigent.tools.builtins.scheduled_tasks import (
    SysReminderSetTool,
    reminder_name,
    reminder_prompt,
    reminder_rrule,
    reminder_title,
    resolve_reminder_time,
)

_NOW = datetime(2026, 11, 10, 22, 15, 30, tzinfo=UTC)
_DECEMBER_2027 = datetime(2027, 12, 15, tzinfo=UTC)
_WHOLE_MINUTE = datetime(2026, 11, 10, 22, 15, tzinfo=UTC)


def test_delay_rounds_up_to_the_next_minute() -> None:
    assert resolve_reminder_time({"delay_seconds": 2700}, _NOW) == datetime(
        2026, 11, 10, 23, 1, tzinfo=UTC
    )


@pytest.mark.parametrize(
    "now,args,expected",
    [
        # Exactly 15 minutes from a whole minute.
        (_WHOLE_MINUTE, {"delay_seconds": 900}, _WHOLE_MINUTE + timedelta(minutes=15)),
        # Exactly the largest delay from a whole minute.
        (_WHOLE_MINUTE, {"delay_seconds": 90 * 86400}, _WHOLE_MINUTE + timedelta(days=90)),
        # The largest delay from mid-minute rounds up past the limit and is still
        # accepted; the limit applies before rounding.
        (_NOW, {"delay_seconds": 90 * 86400}, datetime(2027, 2, 8, 22, 16, tzinfo=UTC)),
        (_WHOLE_MINUTE, {"at": "2026-11-10T22:30:00Z"}, _WHOLE_MINUTE + timedelta(minutes=15)),
    ],
)
def test_exact_limits_are_accepted(now: datetime, args: dict[str, object], expected: datetime):
    assert resolve_reminder_time(args, now) == expected


def test_at_is_converted_to_utc() -> None:
    when = resolve_reminder_time({"at": "2026-11-12T15:00:00-08:00"}, _NOW)
    assert when == datetime(2026, 11, 12, 23, 0, tzinfo=UTC)
    assert resolve_reminder_time({"at": "2026-11-12T23:00:00Z"}, _NOW) == when
    # Any part of a second past the minute rounds up to the next one.
    for raw in (
        "2026-11-12T15:00:01-08:00",
        "2026-11-12T15:00:00.000001-08:00",
        # Digits past microseconds, which fromisoformat drops, still round up.
        "2026-11-12T15:00:00.0000001-08:00",
        "2026-11-12T15:00:00,000000000004-08:00",
    ):
        assert resolve_reminder_time({"at": raw}, _NOW) == datetime(
            2026, 11, 12, 23, 1, tzinfo=UTC
        ), raw
    # Zero digits past microseconds leave a whole minute alone.
    assert resolve_reminder_time({"at": "2026-11-12T23:00:00.000000000Z"}, _NOW) == when


@pytest.mark.parametrize(
    "args,error",
    [
        ({}, "exactly one"),
        ({"at": "2026-11-12T15:00:00Z", "delay_seconds": 60}, "exactly one"),
        ({"at": "2026-11-12T15:00:00"}, "UTC offset"),
        ({"at": "tomorrow"}, "not an ISO-8601"),
        ({"at": 5}, "ISO-8601 string"),
        ({"delay_seconds": True}, "must be a number"),
        ({"delay_seconds": "60"}, "must be a number"),
        ({"delay_seconds": float("nan")}, "finite"),
        ({"delay_seconds": 10}, "at least 15 minutes"),
        # Rounds up to 22:30, 14.5 minutes away.
        ({"delay_seconds": 840}, "at least 15 minutes"),
        ({"delay_seconds": 90 * 86400 + 1}, "at most 90 days"),
        ({"at": "2026-11-10T22:00:00Z"}, "at least 15 minutes"),
        ({"at": "2027-02-08T22:16:00Z"}, "at most 90 days"),
        # Values that would overflow a float or a timedelta before the range check.
        ({"delay_seconds": 10**400}, "at most 90 days"),
        ({"delay_seconds": -(10**400)}, "at least 15 minutes"),
        ({"delay_seconds": -1e300}, "at least 15 minutes"),
        ({"delay_seconds": 1e300}, "at most 90 days"),
        ({"at": "0001-01-01T00:00:00+05:00"}, "outside the supported date range"),
        ({"at": "9999-12-31T23:59:59-05:00"}, "outside the supported date range"),
        ({"at": "9999-12-31T23:59:59.9999991Z"}, "outside the supported date range"),
        # Offsets with seconds or fractions could round the wrong way.
        ({"at": "2026-11-12T23:00:00+00:00:00.0000001"}, "whole minutes"),
        ({"at": "2026-11-12T23:00:00.0000000-00:00:00.0000001"}, "whole minutes"),
        ({"at": "2026-11-12T23:00:00+05:30:15"}, "whole minutes"),
        # Rounding up would overflow here, but the limit is checked first.
        ({"at": "9999-12-31T23:59:59Z"}, "at most 90 days"),
    ],
)
def test_invalid_times_are_rejected(args: dict[str, object], error: str) -> None:
    result = resolve_reminder_time(args, _NOW)
    assert isinstance(result, str)
    assert error in result


@pytest.mark.usefixtures("frozen_recurrence_clock")
@pytest.mark.parametrize(
    "created,delay",
    [
        (_NOW, timedelta(minutes=15)),
        # Crosses a year boundary.
        (datetime(2026, 12, 31, 23, 50, tzinfo=UTC), timedelta(minutes=20)),
        # The largest delay.
        (_NOW, timedelta(days=90)),
        # A leap day, which a yearly rule reaches only every fourth year.
        (_DECEMBER_2027, datetime(2028, 2, 29, 9, tzinfo=UTC) - _DECEMBER_2027),
    ],
)
def test_rule_fires_once_at_the_requested_minute(created: datetime, delay: timedelta) -> None:
    when = resolve_reminder_time({"delay_seconds": delay.total_seconds()}, created)
    assert isinstance(when, datetime)
    rule = reminder_rrule(when)
    validate_rrule(rule, allow_single_fire=True)
    # The task is created a moment after the time is resolved.
    anchor = created + timedelta(seconds=2)
    assert get_next_fire_time(rule, anchor, UTC, anchor=anchor) == when
    assert get_next_fire_time(rule, when, UTC, anchor=anchor) is None


def test_rule_ignores_the_callers_offset() -> None:
    # 09:30 at +09:00 is 00:30 UTC; the rule must name the UTC calendar fields
    # even when handed a time that hasn't been converted yet.
    when = datetime(2026, 11, 11, 9, 30, tzinfo=timezone(timedelta(hours=9)))
    assert reminder_rrule(when) == (
        "FREQ=YEARLY;BYMONTH=11;BYMONTHDAY=11;BYHOUR=0;BYMINUTE=30;BYSECOND=0;COUNT=1"
    )


def test_prompt_and_name() -> None:
    when = datetime(2026, 11, 12, 23, 0, tzinfo=UTC)
    assert reminder_prompt("Check CI on PR #12.", when) == (
        "[Reminder set for 2026-11-12 23:00 UTC]\nCheck CI on PR #12."
    )
    assert reminder_name("Check  CI\non PR #12.") == "Reminder: Check CI on PR #12."
    long_name = reminder_name("x" * 200)
    assert len(long_name) == len("Reminder: ") + 60
    assert long_name.endswith("...")


def test_titled_prompt_and_name() -> None:
    when = datetime(2026, 11, 12, 23, 0, tzinfo=UTC)
    assert reminder_prompt("Check whether CI passed and report back.", when, "Check CI") == (
        "[Reminder: Check CI — set for 2026-11-12 23:00 UTC]\n"
        "Check whether CI passed and report back."
    )
    # The title names the automation instead of the message.
    assert reminder_name("a long message the name would otherwise quote", "Check CI") == (
        "Reminder: Check CI"
    )
    # Without a title nothing changes.
    assert reminder_name("Check CI", None) == "Reminder: Check CI"


@pytest.mark.parametrize(
    "raw,expected",
    [
        (None, None),
        ("", None),
        (5, None),
        # Whitespace collapses, so the title stays on one line.
        ("  Check   CI\non\tPR #12 ", "Check CI on PR #12"),
        # A closing bracket would end the header line early, so it is dropped.
        ("Check [CI] now", "Check [CI now"),
        ("x" * 200, "x" * 57 + "..."),
    ],
)
def test_reminder_title_is_sanitized(raw: object, expected: str | None) -> None:
    assert reminder_title(raw) == expected


def test_schema_requires_only_the_message() -> None:
    schema = SysReminderSetTool().get_schema()["function"]
    assert schema["name"] == "sys_reminder_set"
    params = schema["parameters"]
    assert params["required"] == ["message"]
    assert set(params["properties"]) == {"message", "at", "delay_seconds", "title"}
    assert params["additionalProperties"] is False
