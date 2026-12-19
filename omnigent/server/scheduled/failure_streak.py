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

# Prefix of the session label holding one automation's streak, ``<count>:<first at>:<last at>``.
FAILURE_STREAK_LABEL_PREFIX = "omnigent.scheduled_failure_streak."
# The error code of the run that paused its automation.
REPEATED_FAILURES_ERROR_CODE = "continued_session_failing"

# Require an hour as well as five failures so short upstream incidents do not pause
# frequent automations.
PAUSE_AFTER_FAILURES = 5
PAUSE_AFTER_SECONDS = 60 * 60
# Also turns the pause on when ``1``, ``true`` or ``on``, besides the
# ``automation_failure_pause`` feature; a server that predates both ignores it.
PAUSE_ENABLED_ENV = "OMNIGENT_SCHEDULED_FAILURE_PAUSE"
# Overrides the hour, read on each check; tests set ``0``.
PAUSE_AFTER_SECONDS_ENV = "OMNIGENT_SCHEDULED_FAILURE_PAUSE_SECONDS"


def failure_pause_enabled(intent: str | None, feature_on: bool) -> bool:
    """Whether runs count failures and pause their automation.

    The ``automation_failure_pause`` feature decides; :data:`PAUSE_ENABLED_ENV` turns it
    on only while the feature is left to its default, so an explicit ``off`` still wins.

    :param intent: The deployment's intent for the feature (``"on"``, ``"off"`` or
        ``"automatic"``), or ``None`` without flags.
    :param feature_on: Whether the server's current flags enable it.
    """
    if intent == "off":
        return False
    return feature_on or os.environ.get(PAUSE_ENABLED_ENV, "").strip().lower() in {
        "1",
        "true",
        "on",
    }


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

    def label_value(self) -> str:
        """The streak as stored in its :func:`streak_label_key` label."""
        return f"{self.count}:{self.first_at}:{self.last_at}"

    def after_pause(self) -> FailureStreak:
        """The streak once its automation paused: empty, but past the failures it counted."""
        return FailureStreak(self.task_id, 0, self.last_at, self.last_at)


def streak_label_key(task_id: str) -> str:
    """The session label holding *task_id*'s streak; each automation has its own."""
    return f"{FAILURE_STREAK_LABEL_PREFIX}{task_id}"


def parse_streak(task_id: str, value: str | None) -> FailureStreak | None:
    """*task_id*'s streak from its label value, or ``None`` when there is none."""
    parts = (value or "").split(":")
    if len(parts) != 3:
        return None
    try:
        count, first_at, last_at = (int(part) for part in parts)
    except ValueError:
        return None
    return FailureStreak(task_id, count, first_at, last_at)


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
    :param previous: Its streak so far, from :func:`parse_streak`, or ``None``.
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
