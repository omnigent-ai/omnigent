"""Failure streaks and overdue automations, from their recent runs."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.server.scheduled.run_health import (
    RunHealth,
    failure_streak,
    is_overdue,
    longest_gap_seconds,
    run_health,
)

# A Tuesday.
NOW = datetime(2026, 12, 1, 18, 0, tzinfo=UTC)
DAILY = "FREQ=DAILY;BYHOUR=9;BYMINUTE=0"
WEEKLY = "FREQ=WEEKLY;BYDAY=MO;BYHOUR=9;BYMINUTE=0"


def _run(
    status: str, hours_ago: float = 1, *, now: datetime = NOW, error_code: str | None = None
) -> Any:
    at = int(now.timestamp() - hours_ago * 3600)
    return SimpleNamespace(status=status, finished_at=at, fired_at=at, error_code=error_code)


def _task(
    rrule: str, *, state: str = "active", created_hours_ago: float = 100, now: datetime = NOW
) -> Any:
    return SimpleNamespace(
        rrule=rrule,
        timezone="America/Los_Angeles",
        state=state,
        kind="automation",
        created_at=int(now.timestamp() - created_hours_ago * 3600),
    )


def test_a_streak_counts_failures_since_the_last_success_and_ignores_skips() -> None:
    runs = [_run("failed"), _run("skipped"), _run("failed"), _run("succeeded"), _run("failed")]
    assert failure_streak(runs) == 2
    assert failure_streak([_run("running"), _run("succeeded")]) == 0
    assert failure_streak([]) == 0


def test_a_daytime_hourly_schedule_measures_its_overnight_gap() -> None:
    hourly_daytime = "FREQ=DAILY;BYHOUR=8,9,10,11,12,13,14,15,16,17,18,19,20;BYMINUTE=5"
    assert longest_gap_seconds(hourly_daytime, "America/Los_Angeles", NOW) == 12 * 3600
    assert longest_gap_seconds("not a rule", "UTC", NOW) is None
    # A one-time rule has no gap between runs.
    assert longest_gap_seconds("FREQ=DAILY;COUNT=1", "UTC", NOW) is None
    # An unknown timezone reads as UTC.
    assert longest_gap_seconds(DAILY, "Not/AZone", NOW) == 24 * 3600


def test_overdue_after_two_longest_gaps_without_a_success() -> None:
    assert is_overdue(_task(DAILY), [_run("succeeded", hours_ago=30)], NOW) is False
    assert is_overdue(_task(DAILY), [_run("succeeded", hours_ago=50)], NOW) is True
    # Without a success it counts from creation.
    assert is_overdue(_task(DAILY, created_hours_ago=10), [_run("failed")], NOW) is False
    assert is_overdue(_task(DAILY, created_hours_ago=50), [_run("failed")], NOW) is True
    assert is_overdue(_task(DAILY, state="paused"), [], NOW) is False


# A Tuesday and the Sunday before the schedule's Monday.
@pytest.mark.parametrize("now", [NOW, datetime(2026, 12, 6, 18, 0, tzinfo=UTC)])
def test_a_weekly_schedule_reads_the_same_whatever_the_day(now: datetime) -> None:
    assert longest_gap_seconds(WEEKLY, "America/Los_Angeles", now) == 7 * 86400
    three_weeks_failing = _task(WEEKLY, created_hours_ago=24 * 60, now=now)
    runs = [_run("failed", 24 * days, now=now) for days in (1, 8, 15)]
    assert is_overdue(three_weeks_failing, [*runs, _run("succeeded", 24 * 22, now=now)], now)
    assert not is_overdue(three_weeks_failing, [_run("succeeded", 24 * 6, now=now)], now)


def test_a_monthly_schedule_measures_its_month() -> None:
    monthly = "FREQ=MONTHLY;BYMONTHDAY=1;BYHOUR=9;BYMINUTE=0"
    assert longest_gap_seconds(monthly, "UTC", NOW) == 31 * 86400


def test_run_health_reports_the_failure_only_while_the_latest_run_failed() -> None:
    runs = [_run("failed", error_code="launch_failed"), _run("succeeded", 30)]
    assert run_health(_task(DAILY), runs, "failed", NOW) == RunHealth(
        last_run_status="failed",
        last_run_error_code="launch_failed",
        failure_streak=1,
        overdue=False,
    )
    still_running = run_health(_task(DAILY), [_run("running"), *runs], "running", NOW)
    assert (still_running.last_run_error_code, still_running.failure_streak) == (None, 1)
    never_succeeded = [_run("failed", 50)]
    assert run_health(_task(DAILY, created_hours_ago=60), never_succeeded, "failed", NOW).overdue
    # A rule that isn't when it runs can't make it overdue.
    assert not run_health(
        _task(DAILY, created_hours_ago=60), never_succeeded, "failed", NOW, schedule_known=False
    ).overdue
