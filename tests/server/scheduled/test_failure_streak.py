"""Tests for counting a continued session's consecutive non-transient turn failures."""

from __future__ import annotations

import pytest

from omnigent.server.scheduled.failure_streak import (
    PAUSE_AFTER_FAILURES,
    PAUSE_AFTER_SECONDS,
    FailureStreak,
    advance_streak,
    non_transient_failure_reason,
    parse_streak,
    streak_label_key,
)


@pytest.mark.parametrize(
    ("code", "message", "reason"),
    [
        ("native_turn_error", "API Error: 401 Invalid Token", "authentication failed"),
        (
            "native_turn_error",
            "Not logged in · Please run /login",
            "authentication failed",
        ),
        (
            "native_turn_error",
            "Your apiKeyHelper script is failing · Run /status to see the script's error output",
            "authentication failed",
        ),
        ("databricks_sign_in_pending", "waiting for a sign-in", "sign-in required"),
        (
            "RuntimeError",
            "inner executor error: The Claude Code terminal is no longer running",
            "the agent's terminal is gone",
        ),
        ("rate_limit_exceeded", "API Error: 429 Too Many Requests", None),
        ("native_turn_error", "API Error: 529 Overloaded", None),
        ("runner_process_crash", "the runner exited", None),
    ],
)
def test_non_transient_failure_reason(code: str, message: str, reason: str | None) -> None:
    assert non_transient_failure_reason(code, message) == reason


def _advance(
    previous: FailureStreak | None, error_at: int | str, message: str = "401 Invalid Token"
):
    return advance_streak(
        "task_a",
        previous,
        error_code="native_turn_error",
        error_message=message,
        error_at=str(error_at),
    )


def test_streak_counts_each_new_failure_once_and_pauses_after_an_hour() -> None:
    streak = _advance(None, 1000)
    assert streak == FailureStreak("task_a", 1, 1000, 1000)
    # No turn ran since: the same failure isn't counted again.
    assert _advance(streak, 1000) == streak
    step = PAUSE_AFTER_SECONDS // (PAUSE_AFTER_FAILURES - 1)
    for index in range(2, PAUSE_AFTER_FAILURES + 1):
        streak = _advance(streak, 1000 + step * (index - 1))
        assert streak is not None and streak.count == index
    assert streak.pauses


def test_streak_needs_an_hour_as_well_as_the_count() -> None:
    streak = FailureStreak("task_a", PAUSE_AFTER_FAILURES - 1, 1000, 1100)
    advanced = _advance(streak, 1200)
    assert advanced is not None and advanced.count == PAUSE_AFTER_FAILURES
    assert not advanced.pauses


@pytest.mark.parametrize(
    ("error_at", "message"),
    [("", ""), ("2000", "API Error: 503 Service Unavailable")],
)
def test_a_cleared_or_transient_failure_ends_the_streak(error_at: str, message: str) -> None:
    assert _advance(FailureStreak("task_a", 3, 1000, 1500), error_at, message) is None


def test_a_paused_streak_counts_only_failures_after_the_pause() -> None:
    paused = FailureStreak("task_a", 5, 1000, 5000).after_pause()
    assert _advance(paused, 5000) == paused
    assert _advance(paused, 6000) == FailureStreak("task_a", 1, 6000, 6000)


def test_a_streak_round_trips_through_its_own_label() -> None:
    streak = FailureStreak("task_a", 2, 1000, 1500)
    assert streak_label_key("task_a") != streak_label_key("task_b")
    assert parse_streak("task_a", streak.label_value()) == streak
    assert parse_streak("task_a", "") is None
    assert parse_streak("task_a", "x:1:2") is None
