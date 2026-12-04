"""Failure streaks, overdue and spend for project automations."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

from omnigent.server.project_automations import (
    failure_streak,
    is_overdue,
    longest_gap_seconds,
    spend_by_session,
)

NOW = datetime(2026, 12, 1, 18, 0, tzinfo=UTC)


def _run(status: str, hours_ago: float = 1):
    at = int(NOW.timestamp() - hours_ago * 3600)
    return SimpleNamespace(status=status, finished_at=at, fired_at=at)


def _task(rrule: str, *, state: str = "active", created_hours_ago: float = 100):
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


def test_a_daytime_hourly_schedule_measures_its_overnight_gap() -> None:
    hourly_daytime = "FREQ=DAILY;BYHOUR=8,9,10,11,12,13,14,15,16,17,18,19,20;BYMINUTE=5"
    assert longest_gap_seconds(hourly_daytime, "America/Los_Angeles", NOW) == 12 * 3600
    assert longest_gap_seconds("not a rule", "UTC", NOW) is None


def test_overdue_after_two_longest_gaps_without_a_success() -> None:
    daily = "FREQ=DAILY;BYHOUR=9;BYMINUTE=0"
    assert is_overdue(_task(daily), [_run("succeeded", hours_ago=30)], NOW) is False
    assert is_overdue(_task(daily), [_run("succeeded", hours_ago=50)], NOW) is True
    assert is_overdue(_task(daily, created_hours_ago=10), [], NOW) is False  # new task
    assert is_overdue(_task(daily, state="paused"), [], NOW) is False


def test_spend_adds_only_the_task_run_sessions() -> None:
    rows = [("a", "2026-12-01", 1.5), ("b", "2026-12-01", 4.0), ("a", "2026-11-30", 0.5)]
    assert spend_by_session(rows, {"a"}) == 2.0


def test_a_task_that_never_fired_goes_quiet_after_two_gaps() -> None:
    from omnigent.server.project_automations import describe_gap, not_run_since

    daily = "FREQ=DAILY;BYHOUR=9;BYMINUTE=0"
    task = _task(daily, created_hours_ago=60)
    task.last_run_at = None
    found = not_run_since(task, NOW)
    assert found is not None and found[1] == 24 * 3600
    task.last_run_at = int(NOW.timestamp() - 30 * 3600)
    assert not_run_since(task, NOW) is None
    assert not_run_since(SimpleNamespace(name="no schedule"), NOW) is None
    assert describe_gap(12 * 3600) == "12 hours" and describe_gap(7 * 86400) == "7 days"
    assert describe_gap(900) == "15 minutes"
