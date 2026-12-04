"""Health of a project's automations: failure streak, overdue and spend, from runs and costs.

Pure helpers for ``GET /v1/projects/{id}/automations``; the route reads the stores.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from omnigent.entities.scheduled_task import ScheduledTask, ScheduledTaskRun
from omnigent.server.scheduled.rrule import RRuleValidationError, get_next_fire_time

#: A task is overdue after this many of its longest gaps without a successful run.
OVERDUE_GAP_MULTIPLE = 2
#: How far ahead to look for the schedule's longest gap between runs.
_GAP_HORIZON = timedelta(days=8)
_GAP_MAX_OCCURRENCES = 400


def failure_streak(runs: Sequence[ScheduledTaskRun]) -> int:
    """Failed runs in a row, newest first, ignoring runs still going or skipped.

    :param runs: The task's runs, newest first.
    :returns: How many of the latest finished runs failed before one succeeded.
    """
    streak = 0
    for run in runs:
        if run.status == "failed":
            streak += 1
        elif run.status == "succeeded":
            break
    return streak


def longest_gap_seconds(rule: str, timezone: str, now: datetime) -> float | None:
    """The longest wait between two upcoming runs of *rule*, or ``None`` if it can't tell.

    An hourly daytime schedule's longest gap is its overnight one, so "overdue" doesn't fire
    every night.
    """
    try:
        tz = ZoneInfo(timezone or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        tz = ZoneInfo("UTC")
    longest = 0.0
    previous: datetime | None = None
    cursor = now
    for _ in range(_GAP_MAX_OCCURRENCES):
        try:
            nxt = get_next_fire_time(rule, cursor, tz)
        except RRuleValidationError:
            return None
        if nxt is None or nxt - now > _GAP_HORIZON:
            break
        if previous is not None:
            longest = max(longest, (nxt - previous).total_seconds())
        previous = cursor = nxt
    return longest or None


def is_overdue(task: ScheduledTask, runs: Sequence[ScheduledTaskRun], now: datetime) -> bool:
    """Whether an active task has gone too long without a successful run.

    "Too long" is :data:`OVERDUE_GAP_MULTIPLE` times its schedule's longest gap,
    counted from its last success, or from creation if it never succeeded.
    """
    if task.state != "active" or task.kind != "automation":
        return False
    gap = longest_gap_seconds(task.rrule, task.timezone, now)
    if gap is None:
        return False
    successes = [run.finished_at or run.fired_at for run in runs if run.status == "succeeded"]
    since = max((at for at in successes if at), default=task.created_at)
    return now.timestamp() - since > OVERDUE_GAP_MULTIPLE * gap


def not_run_since(task: object, now: datetime) -> tuple[int, float] | None:
    """When an active automation last fired, and its longest gap, if it's gone quiet.

    "Quiet" is no run at all for :data:`OVERDUE_GAP_MULTIPLE` longest gaps, counted from
    its last firing, or its creation if it never fired: a run that never started leaves
    no failed run behind. ``None`` when it's fine, inactive, or its schedule can't tell.
    """
    rule = getattr(task, "rrule", None)
    if getattr(task, "state", None) != "active" or getattr(task, "kind", None) != "automation":
        return None
    if not isinstance(rule, str):
        return None
    gap = longest_gap_seconds(rule, getattr(task, "timezone", "UTC"), now)
    since = getattr(task, "last_run_at", None) or getattr(task, "created_at", None)
    if gap is None or not since:
        return None
    if now.timestamp() - since <= OVERDUE_GAP_MULTIPLE * gap:
        return None
    return int(since), gap


def describe_gap(seconds: float) -> str:
    """A schedule's gap in plain words, e.g. "12 hours" or "7 days"."""
    hours = seconds / 3600
    if hours < 1:
        return f"{max(1, round(seconds / 60))} minutes"
    if hours < 48:
        value = round(hours)
        return f"{value} hour{'' if value == 1 else 's'}"
    days = round(hours / 24)
    return f"{days} days"


def spend_by_session(costs: Iterable[tuple[str, str, float]], session_ids: set[str]) -> float:
    """Total spend of *session_ids* in ``(root_session_id, day, usd)`` cost rows."""
    return sum(usd for root, _day, usd in costs if root in session_ids)


def utc_day(days_ago: int, now: datetime | None = None) -> str:
    """The UTC date *days_ago* days back, as ``YYYY-MM-DD``."""
    return ((now or datetime.now(UTC)) - timedelta(days=days_ago)).strftime("%Y-%m-%d")
