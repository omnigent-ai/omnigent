"""Failure streaks and overdue automations, from their recent runs."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from omnigent.server.scheduled.run_health import failure_streak, is_overdue, longest_gap_seconds

NOW = datetime(2026, 12, 1, 18, 0, tzinfo=UTC)
DAILY = "FREQ=DAILY;BYHOUR=9;BYMINUTE=0"


def _run(status: str, hours_ago: float = 1) -> Any:
    at = int(NOW.timestamp() - hours_ago * 3600)
    return SimpleNamespace(status=status, finished_at=at, fired_at=at)


def _task(rrule: str, *, state: str = "active", created_hours_ago: float = 100) -> Any:
    return SimpleNamespace(
        rrule=rrule,
        timezone="America/Los_Angeles",
        state=state,
        kind="automation",
        created_at=int(NOW.timestamp() - created_hours_ago * 3600),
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
