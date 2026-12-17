"""Count a continued session's consecutive non-transient turn failures for its automation.

A run that continues a session succeeds once its prompt is delivered; the turn it starts
can still fail. When the session's turns keep failing for a reason that won't clear by
itself, such as a rejected token or a sign-in nobody completes, every later occurrence
fails the same way. :func:`advance_streak` counts those failures across occurrences, and
the fire pauses the automation once the count reaches :data:`PAUSE_AFTER_FAILURES`.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

# The session label holding each automation's streak; see :func:`read_streaks`.
FAILURE_STREAK_LABEL_KEY = "omnigent.scheduled_failure_streak"
# The error code of the run that paused its automation.
REPEATED_FAILURES_ERROR_CODE = "continued_session_failing"

# Five failed turns in a row, spanning at least an hour, pause the automation. One or two
# failures are often a blip, and an upstream token-service hiccup can fail every turn
# for tens of minutes and then clear by itself, so a frequent automation needs the hour
# too. Past that the failure is the session's state, not an incident.
PAUSE_AFTER_FAILURES = 5
PAUSE_AFTER_SECONDS = 60 * 60
# Overrides the hour, read on each check; tests set ``0``.
PAUSE_AFTER_SECONDS_ENV = "OMNIGENT_SCHEDULED_FAILURE_PAUSE_SECONDS"


def pause_after_seconds() -> int:
    """How long a streak must span before it pauses its automation, in seconds."""
    try:
        return max(0, int(os.environ.get(PAUSE_AFTER_SECONDS_ENV, PAUSE_AFTER_SECONDS)))
    except ValueError:
        return PAUSE_AFTER_SECONDS


# Codes that already say the agent can't act until someone signs in again.
_SIGN_IN_CODES = frozenset(
    {
        "databricks_sign_in_pending",
        "codex_reauth_required",
        "codex_provider_auth_failed",
    }
)
# Lowercased fragments of native turn errors that need a person to fix.
_AUTH_FRAGMENTS = (
    "invalid token",
    "/login",
    "apikeyhelper",
    "authentication_failed",
    "authentication_error",
    "authentication required",
    "not logged in",
    "not authenticated",
    "401 unauthorized",
    "invalid api key",
)
_TERMINAL_GONE_FRAGMENTS = (
    "terminal is no longer running",
    "terminal has exited",
)


def non_transient_failure_reason(code: str, message: str) -> str | None:
    """Why a failed turn will keep failing until someone acts, or ``None`` if it may clear.

    Only sign-in and authentication failures and a terminal that is gone count. Rate
    limits, upstream errors, host restarts and anything unrecognized return ``None``.

    :param code: The turn's error code, e.g. ``"native_turn_error"``.
    :param message: Its error text, e.g. ``"API Error: 401 Invalid Token"``.
    :returns: A short reason, e.g. ``"sign-in required"``, or ``None``.
    """
    if code in _SIGN_IN_CODES:
        return "sign-in required"
    lowered = message.lower()
    if any(fragment in lowered for fragment in _AUTH_FRAGMENTS):
        return "authentication failed"
    if any(fragment in lowered for fragment in _TERMINAL_GONE_FRAGMENTS):
        return "the agent's terminal is gone"
    return None


@dataclass(frozen=True)
class FailureStreak:
    """Consecutive failed turns an automation's runs found in the session it continues.

    :param task_id: The automation counting them, e.g. ``"task_abc"``.
    :param count: How many failed turns in a row; ``0`` after a pause, when only
        *last_at* matters, so a failure from before the pause isn't counted again.
    :param first_at: Unix time of the first of them.
    :param last_at: Unix time of the latest, so it is counted once.
    """

    task_id: str
    count: int
    first_at: int
    last_at: int

    @property
    def pauses(self) -> bool:
        """Whether the automation should pause now."""
        return (
            self.count >= PAUSE_AFTER_FAILURES
            and self.last_at - self.first_at >= pause_after_seconds()
        )

    def after_pause(self) -> FailureStreak:
        """The streak once its automation paused: empty, but past the failures it counted."""
        return FailureStreak(self.task_id, 0, self.last_at, self.last_at)


def read_streaks(value: str | None) -> dict[str, FailureStreak]:
    """Each automation's streak in a :data:`FAILURE_STREAK_LABEL_KEY` value, by task id.

    Several automations can continue one session, so the label holds one
    ``<task id>:<count>:<first at>:<last at>`` entry per automation, separated by ``;``.
    """
    streaks: dict[str, FailureStreak] = {}
    for entry in (value or "").split(";"):
        parts = entry.rsplit(":", 3)
        if len(parts) != 4 or not parts[0]:
            continue
        try:
            streaks[parts[0]] = FailureStreak(parts[0], *(int(part) for part in parts[1:]))
        except ValueError:
            continue
    return streaks


def write_streaks(streaks: dict[str, FailureStreak]) -> str:
    """The :data:`FAILURE_STREAK_LABEL_KEY` value for *streaks*; ``""`` when there are none."""
    return ";".join(
        f"{streak.task_id}:{streak.count}:{streak.first_at}:{streak.last_at}"
        for streak in sorted(streaks.values(), key=lambda streak: streak.task_id)
    )


def advance_streak(
    task_id: str,
    previous: FailureStreak | None,
    *,
    error_code: str,
    error_message: str,
    error_at: str,
) -> FailureStreak | None:
    """Count the session's latest failed turn into *task_id*'s streak.

    The session's last failure is cleared once a later turn starts, so a session whose
    last turn didn't fail, or failed for a reason that may clear, ends the streak. A
    failure already counted, because no turn ran since, leaves it as it is.

    :param task_id: The automation about to run, e.g. ``"task_abc"``.
    :param previous: Its streak so far, from :func:`read_streaks`, or ``None``.
    :param error_code: The session's last turn error code, or ``""`` when none.
    :param error_message: That error's text, or ``""``.
    :param error_at: When it failed, as a Unix time string, or ``""``.
    :returns: The streak to store, or ``None`` when there is none.
    """
    if not error_at or non_transient_failure_reason(error_code, error_message) is None:
        return None
    try:
        failed_at = int(error_at)
    except ValueError:
        return None
    if previous is not None and failed_at <= previous.last_at:
        return previous
    if previous is None or previous.count == 0:
        return FailureStreak(task_id, 1, failed_at, failed_at)
    return FailureStreak(task_id, previous.count + 1, previous.first_at, failed_at)
