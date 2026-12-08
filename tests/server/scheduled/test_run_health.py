"""An automation's latest outcome and failure streak, from its recent runs."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from omnigent.server.scheduled.run_health import RunHealth, failure_streak, run_health


def _run(status: str, error_code: str | None = None) -> Any:
    return SimpleNamespace(status=status, error_code=error_code)


def test_a_streak_counts_failures_since_the_last_success_and_ignores_skips() -> None:
    runs = [_run("failed"), _run("skipped"), _run("failed"), _run("succeeded"), _run("failed")]
    assert failure_streak(runs) == 2
    assert failure_streak([_run("running"), _run("succeeded")]) == 0
    assert failure_streak([]) == 0


def test_run_health_reports_the_failure_only_while_the_latest_run_failed() -> None:
    runs = [_run("failed", "launch_failed"), _run("failed", "timeout"), _run("succeeded")]
    assert run_health(runs, "failed") == RunHealth(
        last_run_status="failed", last_run_error_code="launch_failed", failure_streak=2
    )
    still_running = run_health([_run("running"), *runs], "running")
    assert still_running == RunHealth(
        last_run_status="running", last_run_error_code=None, failure_streak=2
    )
    assert run_health([], None) == RunHealth(
        last_run_status=None, last_run_error_code=None, failure_streak=0
    )
