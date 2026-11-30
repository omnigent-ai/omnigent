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


SCHEDULED_TRIGGER_PREFIX = "schedule:"
CATCH_UP_TRIGGER_PREFIX = "catch_up:"


def scheduled_trigger_key(scheduled_at: int) -> str:
    """Canonical occurrence key, distinct from manual requests and event deliveries."""
    return f"{SCHEDULED_TRIGGER_PREFIX}{scheduled_at}"


def manual_trigger_key() -> str:
    """A fresh key for one Run now request; each request is its own occurrence."""
    return f"manual:{uuid.uuid4().hex}"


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


def occurrence_host_id(task: ScheduledTask, trigger_key: str) -> str | None:
    """Pin a host, or derive the occurrence's sandbox identity from tenant and task."""
    if task.execution_target != "managed_sandbox":
        return task.host_id
    if task.session_mode == "continue":
        return continued_sandbox_host_id(task.id, task.workspace_id)
    return sandbox_host_id(task.id, task.workspace_id, trigger_key)


def host_ownership_key(workspace_id: int, host_id: str | None) -> str:
    """Key a replica's ownership check by host, or by workspace for a task with no host."""
    return host_id if host_id is not None else str(workspace_id)


# The services trigger templates watch, as their prompts name them.
TRIGGER_SERVICE_NAMES = ("Jira", "Slack", "GitHub", "Linear", "PagerDuty")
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
