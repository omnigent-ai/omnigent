"""Shared persisted schedule calculations and occurrence identities."""

from __future__ import annotations

import logging
import re
import uuid
from datetime import UTC, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from omnigent.entities import ScheduledTask
from omnigent.server.scheduled.rrule import (
    RRuleSearchError,
    RRuleValidationError,
    get_next_fire_time,
    is_one_time_rule,
)

_logger = logging.getLogger(__name__)


def task_timezone(task: ScheduledTask) -> ZoneInfo:
    """The task's IANA timezone, or UTC when it is missing or unknown."""
    try:
        return ZoneInfo(task.timezone or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        _logger.warning(
            "Unknown timezone %r for task %s; defaulting to UTC", task.timezone, task.id
        )
        return ZoneInfo("UTC")


def next_scheduled_time(task: ScheduledTask, after: int) -> int | None:
    """Next occurrence; search-budget errors propagate so callers preserve the cursor."""
    if task.state != "active":
        return None
    if task.kind == "timer":
        try:
            return next_timer_time(task, after)
        except RRuleValidationError:
            _logger.warning("Invalid timer schedule for task %s", task.id, exc_info=True)
            return None
    timezone = task_timezone(task)
    try:
        occurrence = get_next_fire_time(
            task.rrule,
            datetime.fromtimestamp(after, UTC),
            timezone,
            anchor=datetime.fromtimestamp(task.created_at, UTC),
        )
    except RRuleSearchError:
        raise
    except RRuleValidationError:
        _logger.warning("Invalid schedule for task %s", task.id, exc_info=True)
        return None
    return int(occurrence.timestamp()) if occurrence is not None else None


# A timer saves its whole-second interval, plus COUNT=1 when it fires once.
_TIMER_RULE = re.compile(r"FREQ=SECONDLY;INTERVAL=([1-9][0-9]*)(;COUNT=1)?")


def timer_rule(interval_seconds: int, *, repeat: bool) -> str:
    """
    The rule a timer saves, e.g. ``"FREQ=SECONDLY;INTERVAL=120"``.

    :param interval_seconds: Whole seconds between firings, e.g. ``120``.
    :param repeat: ``False`` adds ``COUNT=1``, so the timer fires once.
    :returns: The rule string :func:`timer_interval` and :func:`next_timer_time` read.
    """
    return f"FREQ=SECONDLY;INTERVAL={interval_seconds}" + ("" if repeat else ";COUNT=1")


def timer_interval(rule: str) -> int:
    """
    A timer rule's interval in whole seconds.

    :param rule: A rule from :func:`timer_rule`, e.g. ``"FREQ=SECONDLY;INTERVAL=120"``.
    :returns: The interval, e.g. ``120``.
    :raises RRuleValidationError: If *rule* is not a timer rule within the timer limit.
    """
    from omnigent.tools.builtins.timer import MAX_TIMER_SECONDS

    match = _TIMER_RULE.fullmatch(rule)
    if match is None or int(match.group(1)) > MAX_TIMER_SECONDS:
        raise RRuleValidationError(f"Invalid timer rule {rule!r}")
    return int(match.group(1))


# A timer's name says which client set it: the web composer's /loop saves
# ``Loop: <prompt>``; an agent's sys_timer_set saves ``Timer: <note>``.
LOOP_TIMER_NAME = "Loop"
# The longest interval a /loop repeats at: seven days, as the composer offers.
LOOP_MAX_INTERVAL_SECONDS = 7 * 24 * 60 * 60


def timer_origin(name: str) -> str:
    """``"loop"`` for a timer the composer's ``/loop`` set, else ``"agent"``."""
    return "loop" if name.startswith(f"{LOOP_TIMER_NAME}: ") else "agent"


def next_timer_time(task: ScheduledTask, after: int) -> int | None:
    """
    A timer's next firing strictly after *after*, skipping firings already missed.

    Firings fall at ``created_at + k * interval`` for ``k >= 1``, so a repeating
    timer keeps its phase across restarts; a one-shot timer has only the first.

    :param task: A ``kind="timer"`` task; ``created_at`` is its schedule anchor.
    :param after: Unix epoch seconds, e.g. the time of the claim being made.
    :returns: Unix epoch seconds of the next firing, or ``None`` once a one-shot fired.
    :raises RRuleValidationError: If the task's rule is not a timer rule.
    """
    interval = timer_interval(task.rrule)
    first = task.created_at + interval
    if after < first:
        return first
    if is_one_time_rule(task.rrule):
        return None
    return first + ((after - first) // interval + 1) * interval


SCHEDULED_TRIGGER_PREFIX = "schedule:"
CATCH_UP_TRIGGER_PREFIX = "catch_up:"


def scheduled_trigger_key(scheduled_at: int) -> str:
    """Canonical occurrence key, distinct from manual requests and event deliveries."""
    return f"{SCHEDULED_TRIGGER_PREFIX}{scheduled_at}"


def manual_trigger_key(authorized_session_id: str | None = None) -> str:
    """A fresh key for one Run now request; each request is its own occurrence."""
    key = f"manual:{uuid.uuid4().hex}"
    return f"{key}:session:{authorized_session_id}" if authorized_session_id else key


_RETRY_TRIGGER_PREFIX = "retry:"


def is_queued_trigger_key(trigger_key: str | None) -> bool:
    """Whether a pending run keyed *trigger_key* is an occurrence queued behind its previous run.

    Only a task whose ``overlap_mode`` is ``queue`` leaves a scheduled occurrence pending;
    every other occurrence is claimed or skipped when it comes due.
    """
    return trigger_key is not None and trigger_key.startswith("schedule:")


# Executor failures from before the prompt could reach the agent that a later attempt
# can get past. Ones a retry would repeat, such as a rejected permission mode, are left out.
RETRYABLE_STARTUP_ERROR_CODES = frozenset(
    {
        "host_offline",
        "no_online_host",
        "host_registry_unavailable",
        "default_workspace_unresolved",
        "owner_identity_unavailable",
        "owner_grant_failed",
        "session_create_failed",
        "worktree_create_failed",
        "managed_sandbox_unavailable",
        "sandbox_create_failed",
        "sandbox_registration_timeout",
        "launch_failed",
        "session_cleanup_failed",
    }
)


def retry_attempt(trigger_key: str | None) -> int:
    """Which retry of its occurrence a run with *trigger_key* is; ``0`` for the first try."""
    if trigger_key is None or not trigger_key.startswith(_RETRY_TRIGGER_PREFIX):
        return 0
    attempt = trigger_key[len(_RETRY_TRIGGER_PREFIX) :].partition(":")[0]
    return int(attempt) if attempt.isdigit() else 0


def original_trigger_key(trigger_key: str) -> str:
    """The key of the occurrence a run with *trigger_key* tries: its own unless it is a retry."""
    if retry_attempt(trigger_key) == 0:
        return trigger_key
    return trigger_key[len(_RETRY_TRIGGER_PREFIX) :].partition(":")[2]


def retry_trigger_key(trigger_key: str) -> str:
    """The key of the next retry of the occurrence a run with *trigger_key* tried.

    Retries of one occurrence keep its original key, e.g. ``schedule:1700000000``
    retries as ``retry:1:schedule:1700000000``, then ``retry:2:schedule:1700000000``.
    """
    attempt = retry_attempt(trigger_key) + 1
    return f"{_RETRY_TRIGGER_PREFIX}{attempt}:{original_trigger_key(trigger_key)}"


def manual_session_id(trigger_key: str | None) -> str | None:
    """The authorized session pinned to a manual request, including its retries."""
    key = original_trigger_key(trigger_key or "")
    parts = key.split(":")
    return parts[3] if len(parts) == 4 and parts[0] == "manual" and parts[2] == "session" else None


def trigger_kind(trigger_key: str) -> str | None:
    """What started a run keyed *trigger_key*, e.g. ``"retry"``; ``None`` for any other key."""
    for kind in ("schedule", "manual", "retry"):
        if trigger_key.startswith(f"{kind}:"):
            return kind
    return None


# A catch-up window runs from an hour to a week after the missed firing.
CATCH_UP_WINDOW_MIN_SECONDS = 3600
CATCH_UP_WINDOW_MAX_SECONDS = 7 * 86400


def catch_up_trigger_key(missed_at: int) -> str:
    """The one catch-up run for the firing missed at ``missed_at``."""
    return f"{CATCH_UP_TRIGGER_PREFIX}{missed_at}"


def run_trigger(trigger_key: str | None) -> str | None:
    """What started a run: ``schedule``, ``manual`` or ``catch_up``; None for legacy runs."""
    for prefix, trigger in (
        (SCHEDULED_TRIGGER_PREFIX, "schedule"),
        ("manual:", "manual"),
        (CATCH_UP_TRIGGER_PREFIX, "catch_up"),
    ):
        if trigger_key is not None and trigger_key.startswith(prefix):
            return trigger
    return None


def caught_up_scheduled_at(trigger_key: str | None) -> int | None:
    """The missed firing a catch-up run stands in for, or None for other runs."""
    if trigger_key is None or not trigger_key.startswith(CATCH_UP_TRIGGER_PREFIX):
        return None
    try:
        return int(trigger_key.removeprefix(CATCH_UP_TRIGGER_PREFIX))
    except ValueError:
        return None


# Namespace for task IDs that are not UUIDs, such as ones a deployment allocates.
_NON_UUID_TASK_ID_NAMESPACE = uuid.UUID("8220eb40-f537-40d8-882a-419033fcd6ad")


def _task_id_namespace(task_id: str) -> uuid.UUID:
    """The UUIDv5 namespace a task's sandbox host IDs derive from: the ID itself if a UUID."""
    try:
        return uuid.UUID(task_id)
    except ValueError:
        return uuid.uuid5(_NON_UUID_TASK_ID_NAMESPACE, task_id)


def sandbox_host_id(task_id: str, workspace_id: int, trigger_key: str) -> str:
    """The fresh sandbox identity for one occurrence, from fields no task edit changes."""
    # UUIDv5 lets every replica derive the same sandbox host ID for this task occurrence.
    return uuid.uuid5(_task_id_namespace(task_id), f"{workspace_id}:{trigger_key}").hex


def continued_sandbox_host_id(task_id: str, workspace_id: int) -> str:
    """The one sandbox identity every run of a task that continues a session uses.

    Derived only from fields no task edit changes, so every run routes to the
    replica holding that sandbox's connection, and a session reset keeps it.
    """
    return uuid.uuid5(_task_id_namespace(task_id), f"{workspace_id}:continue").hex


def joins_session_sandbox(task: ScheduledTask) -> bool:
    """Whether *task* is a reminder for a session that already runs in a sandbox.

    The reminder records that sandbox as its host and wakes it, never starting one.
    """
    return (
        task.kind == "reminder"
        and task.execution_target == "managed_sandbox"
        and task.host_id is not None
    )


def continued_task_sandbox_host_id(task: ScheduledTask) -> str:
    """The sandbox host every run of a sandbox *task* that continues a session goes to."""
    if task.host_id is not None and joins_session_sandbox(task):
        return task.host_id
    return continued_sandbox_host_id(task.id, task.workspace_id)


def occurrence_host_id(task: ScheduledTask, trigger_key: str) -> str | None:
    """Pin a host, or derive the occurrence's sandbox identity from tenant and task."""
    if task.execution_target != "managed_sandbox":
        return task.host_id
    if task.session_mode == "continue":
        return continued_task_sandbox_host_id(task)
    return sandbox_host_id(task.id, task.workspace_id, trigger_key)


def host_ownership_key(workspace_id: int, host_id: str | None) -> str:
    """Key a replica's ownership check by host, or by workspace for a task with no host."""
    return host_id if host_id is not None else str(workspace_id)


# The services trigger templates watch, as their prompts name them.
TRIGGER_SERVICE_NAMES = ("Jira", "Slack", "GitHub", "Linear", "PagerDuty", "Google Calendar")
# A task doesn't record its template, so, like the web form (``isTriggerPrompt`` in
# web/src/components/scheduled/triggerTemplates.ts), recognize the opening sentence.
_TRIGGER_PROMPT_OPENINGS = tuple(
    f"This automation watches {source} and starts one Omnigent session"
    for source in TRIGGER_SERVICE_NAMES
)
# The trigger form saves its state as the prompt's first line; the model never sees it.
# Keep in sync with TRIGGER_HEADER_PATTERN in web/src/components/scheduled/triggerTemplates.ts.
_TRIGGER_HEADER = re.compile(r"<!-- omnigent-trigger v\d+ [^\n]* -->\n")


def strip_trigger_header(prompt: str) -> str:
    """Return ``prompt`` without the trigger form's header line, if it has one."""
    match = _TRIGGER_HEADER.match(prompt)
    return prompt[match.end() :] if match else prompt


def is_trigger_prompt(prompt: str) -> bool:
    """Whether ``prompt`` was rendered from a trigger template, by its opening sentence."""
    return strip_trigger_header(prompt).startswith(_TRIGGER_PROMPT_OPENINGS)


def fits_reminder(task: ScheduledTask) -> bool:
    """Whether a task can be a reminder: a one-time message into a known session."""
    return (
        task.session_mode == "continue"
        and task.session_id is not None
        and is_one_time_rule(task.rrule)
    )


def is_trigger_automation(task: ScheduledTask) -> bool:
    """Whether a task was set up from a trigger template and polls for new items."""
    if task.session_mode != "continue":
        return False
    return is_trigger_prompt(task.prompt)
