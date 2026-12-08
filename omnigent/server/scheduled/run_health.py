"""How an automation's recent runs went: its latest outcome and failure streak.

Pure helpers for ``GET /v1/projects/{id}/automations``; the route reads the stores.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from omnigent.entities.scheduled_task import ScheduledTaskRun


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


@dataclass(frozen=True)
class RunHealth:
    """How an automation's recent runs went, for a project's list of automations."""

    last_run_status: str | None
    last_run_error_code: str | None
    failure_streak: int


def run_health(runs: Sequence[ScheduledTaskRun], last_run_status: str | None) -> RunHealth:
    """Summarize an automation's recent runs.

    :param runs: Its recent runs, newest first.
    :param last_run_status: The status of its latest run, as the store reports it.
    """
    return RunHealth(
        last_run_status=last_run_status,
        last_run_error_code=(
            next((run.error_code for run in runs if run.status == "failed"), None)
            if last_run_status == "failed"
            else None
        ),
        failure_streak=failure_streak(runs),
    )
