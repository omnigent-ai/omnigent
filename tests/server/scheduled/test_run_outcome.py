"""How a scheduled run's end is classified, and the codes it is stored as."""

from __future__ import annotations

import pytest

from omnigent.db.enum_codecs import (
    SCHEDULED_TASK_RUN_DELIVERY_STAGE,
    SCHEDULED_TASK_RUN_EXECUTION_OUTCOME,
)
from omnigent.server.scheduled.run_outcome import (
    startup_outcome,
    startup_stage,
    turn_end_outcome,
)


@pytest.mark.parametrize(
    ("turn_completed", "hint", "expected"),
    [
        (True, None, "completed"),
        (False, None, "idle_unconfirmed"),
        (False, "interrupted", "interrupted"),
        # The turn finished before the Stop landed.
        (True, "interrupted", "completed"),
        (False, "policy_denied", "policy_denied"),
        (True, "policy_denied", "policy_denied"),
    ],
)
def test_an_idle_edge_is_classified_by_its_evidence(
    turn_completed: bool, hint: str | None, expected: str
) -> None:
    assert turn_end_outcome("succeeded", turn_completed=turn_completed, hint=hint) == expected


@pytest.mark.parametrize(
    ("error_code", "expected"),
    [
        ("incomplete", "runner_lost"),
        ("runner_disconnected", "runner_lost"),
        ("runner_interrupted", "runner_lost"),
        ("session_recovery_failed", "runner_lost"),
        ("runner_failed_to_start", "runner_lost"),
        ("runner_process_crash", "runner_lost"),
        ("codex_reauth_required", "auth_required"),
        # Also a failed token helper or a full disk, so not proof of an expired sign-in.
        ("codex_provider_auth_failed", "turn_failed"),
        ("agent_reported_blocked", "turn_failed"),
        (None, "turn_failed"),
    ],
)
def test_a_failed_turn_is_classified_by_its_code(error_code: str | None, expected: str) -> None:
    assert turn_end_outcome("failed", turn_completed=True, error_code=error_code) == expected


@pytest.mark.parametrize(
    ("status", "error_code", "outcome", "stage"),
    [
        ("running", None, None, "session_running"),
        ("succeeded", None, None, "prompt_delivered"),
        ("skipped", "timer_policy_denied", None, None),
        ("failed", "sandbox_create_failed", "sandbox_boot_failed", "startup_failed"),
        ("failed", "sandbox_registration_timeout", "sandbox_boot_failed", "startup_failed"),
        ("failed", "runner_start_failed", "sandbox_boot_failed", "startup_failed"),
        # Shares the runner-start stage, but no sandbox failed.
        ("failed", "rate_limited", "startup_failed", "startup_failed"),
        ("failed", "reauthorization_required", "auth_required", "startup_failed"),
        ("failed", "host_offline", "startup_failed", "startup_failed"),
    ],
)
def test_a_startup_is_classified_by_how_it_moves_on(
    status: str, error_code: str | None, outcome: str | None, stage: str | None
) -> None:
    assert (startup_outcome(status, error_code), startup_stage(status)) == (outcome, stage)


def test_stored_codes_never_change() -> None:
    assert SCHEDULED_TASK_RUN_EXECUTION_OUTCOME == {
        "completed": 1,
        "idle_unconfirmed": 2,
        "interrupted": 3,
        "policy_denied": 4,
        "turn_failed": 5,
        "runner_lost": 6,
        "auth_required": 7,
        "sandbox_boot_failed": 8,
        "startup_failed": 9,
    }
    assert SCHEDULED_TASK_RUN_DELIVERY_STAGE == {
        "session_running": 1,
        "prompt_delivered": 2,
        "startup_failed": 3,
        "turn_ended": 4,
    }
