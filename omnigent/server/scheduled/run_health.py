"""How an automation's recent runs are going: its failure streak and whether it's overdue.

Pure helpers for ``GET /v1/projects/{id}/automations``; the route reads the stores.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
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

    Gaps are measured over :data:`_GAP_HORIZON` from the next run, and always include the
    one after it, so a weekly or monthly schedule reads the same whatever the day. An
    hourly daytime schedule's longest gap is its overnight one, so "overdue" doesn't fire
    every night. A rule with fewer than two runs left has no gap.
    """
    try:
        tz = ZoneInfo(timezone or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        tz = ZoneInfo("UTC")
    longest = 0.0
    first: datetime | None = None
    previous: datetime | None = None
    cursor = now
    for _ in range(_GAP_MAX_OCCURRENCES):
        try:
            upcoming = get_next_fire_time(rule, cursor, tz)
        except RRuleValidationError:
            return None
        if upcoming is None:
            break
        if first is None:
            first = upcoming
        elif longest and upcoming - first > _GAP_HORIZON:
            break
        if previous is not None:
            longest = max(longest, (upcoming - previous).total_seconds())
        previous = cursor = upcoming
    return longest or None


def is_overdue(task: ScheduledTask, runs: Sequence[ScheduledTaskRun], now: datetime) -> bool:
    """Whether an active automation has gone too long without a successful run.

    "Too long" is :data:`OVERDUE_GAP_MULTIPLE` times its schedule's longest gap,
    counted from its last success among *runs*, or from its creation if none succeeded.

    :param runs: The task's recent runs, in any order.
    """
    if task.state != "active" or task.kind != "automation":
        return False
    gap = longest_gap_seconds(task.rrule, task.timezone, now)
    if gap is None:
        return False
    successes = [run.finished_at or run.fired_at for run in runs if run.status == "succeeded"]
    since = max((at for at in successes if at), default=task.created_at)
    return now.timestamp() - since > OVERDUE_GAP_MULTIPLE * gap


@dataclass(frozen=True)
class RunHealth:
    """How an automation's recent runs went, for a project's list of automations."""

    last_run_status: str | None
    last_run_error_code: str | None
    failure_streak: int
    overdue: bool


def run_health(
    task: ScheduledTask,
    runs: Sequence[ScheduledTaskRun],
    last_run_status: str | None,
    now: datetime,
    *,
    schedule_known: bool = True,
) -> RunHealth:
    """Summarize *task*'s recent runs. Iterates its rule, so call it off the event loop.

    :param runs: The task's recent runs, newest first.
    :param last_run_status: The status of its latest run, as the store reports it.
    :param schedule_known: ``False`` when the saved rule isn't when it runs, as for a
        trigger the server polls, so it's never overdue.
    """
    return RunHealth(
        last_run_status=last_run_status,
        last_run_error_code=(
            next((run.error_code for run in runs if run.status == "failed"), None)
            if last_run_status == "failed"
            else None
        ),
        failure_streak=failure_streak(runs),
        overdue=schedule_known and is_overdue(task, runs, now),
    )
