"""How a scheduled run ended, beyond its lifecycle ``status``.

``status`` says only whether a run finished, and an idle edge records ``succeeded`` even
after a Stop or a denied prompt. The execution outcome names how the run's turn, or its
startup, ended, from the signals the server holds when it settles the run:

- ``completed``: the harness confirmed the turn finished.
- ``idle_unconfirmed``: the session went idle without that signal. Most harnesses report
  only this.
- ``interrupted``: the turn was cancelled, or the session went idle while this replica
  held a Stop for it.
- ``policy_denied``: an input policy refused the run's prompt.
- ``runner_lost``: the runner exited, never started or disconnected before the turn ended.
- ``auth_required``: the turn or startup needed the owner to sign in again.
- ``sandbox_boot_failed``: creating, registering or starting the sandbox failed.
- ``startup_failed``: another startup failure.
- ``turn_failed``: any other failure on the run's session, including a saved prompt that
  could not be delivered and a failure the agent reported.

The delivery stage names the last transition the run's row recorded. Neither changes
``status``, ``error_code`` or retries. An MCP tool error inside a turn is not an outcome:
the agent may recover and finish.
"""

from __future__ import annotations

from typing import Final

from omnigent.runner.launch_failure import RUNNER_PROCESS_CRASH
from omnigent.runtime.disconnect_outcome import RUN_INTERRUPTION_ERROR_CODES
from omnigent.server.scheduled.telemetry import startup_failure_stage

COMPLETED: Final = "completed"
IDLE_UNCONFIRMED: Final = "idle_unconfirmed"
INTERRUPTED: Final = "interrupted"
POLICY_DENIED: Final = "policy_denied"
TURN_FAILED: Final = "turn_failed"
RUNNER_LOST: Final = "runner_lost"
AUTH_REQUIRED: Final = "auth_required"
SANDBOX_BOOT_FAILED: Final = "sandbox_boot_failed"
STARTUP_FAILED: Final = "startup_failed"

_RUNNER_LOST_CODES: Final = RUN_INTERRUPTION_ERROR_CODES | {
    # The runner disappeared before the turn reached a terminal state.
    "incomplete",
    "runner_failed_to_start",
    RUNNER_PROCESS_CRASH,
}
_AUTH_CODES: Final = frozenset({"codex_reauth_required", "reauthorization_required"})
_SANDBOX_STAGES: Final = frozenset({"sandbox_create", "sandbox_registration", "runner_start"})

# Delivery stages.
STAGE_SESSION_RUNNING: Final = "session_running"
STAGE_PROMPT_DELIVERED: Final = "prompt_delivered"
STAGE_STARTUP_FAILED: Final = "startup_failed"
# An idle or failed edge on the run's session settled it.
STAGE_TURN_ENDED: Final = "turn_ended"


def turn_end_outcome(
    run_status: str,
    *,
    turn_completed: bool = False,
    error_code: str | None = None,
    hint: str | None = None,
) -> str:
    """Classify how a running run's turn ended.

    :param run_status: The status the run settles to, after any failure its agent reported,
        so ``completed`` never labels a failed run.
    :param turn_completed: The harness confirmed the turn finished.
    :param error_code: The failure code of a failed run, e.g. ``"runner_disconnected"``.
    :param hint: Why the session went idle, ``"interrupted"`` or ``"policy_denied"``, if
        known. Ignored for a failed run.
    """
    if run_status == "failed":
        if error_code in _RUNNER_LOST_CODES:
            return RUNNER_LOST
        if error_code in _AUTH_CODES:
            return AUTH_REQUIRED
        return TURN_FAILED
    # A denial ends the turn before any harness sees it.
    if hint == POLICY_DENIED:
        return POLICY_DENIED
    if turn_completed:
        return COMPLETED
    if hint == INTERRUPTED:
        return INTERRUPTED
    return IDLE_UNCONFIRMED


def startup_outcome(status: str, error_code: str | None) -> str | None:
    """How a starting run's move to *status* ended it: only a failed startup has an outcome."""
    if status != "failed":
        return None
    if error_code in _AUTH_CODES:
        return AUTH_REQUIRED
    if startup_failure_stage(error_code) in _SANDBOX_STAGES and error_code != "rate_limited":
        return SANDBOX_BOOT_FAILED
    return STARTUP_FAILED


def startup_stage(status: str) -> str | None:
    """The delivery stage a starting run records as it moves to *status*, if any."""
    return {
        "running": STAGE_SESSION_RUNNING,
        "succeeded": STAGE_PROMPT_DELIVERED,
        "failed": STAGE_STARTUP_FAILED,
    }.get(status)
