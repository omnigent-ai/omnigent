"""Shared persisted schedule calculations and occurrence identities."""

from __future__ import annotations

import hashlib
import json
import logging
import random
import re
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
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


def scheduled_trigger_key(scheduled_at: int) -> str:
    """Canonical occurrence key, distinct from manual requests and event deliveries."""
    return f"schedule:{scheduled_at}"


# Event-triggered runs are keyed ``event:<provider>:<occurrence>``, unique per task, so a
# redelivered event records no second run.
EVENT_TRIGGER_KEY_PREFIX = "event:"
# The column is 256 characters; an occurrence must fit after the prefix and provider.
_MAX_TRIGGER_KEY_CHARS = 256


def event_trigger_key(provider: str, occurrence: str) -> str:
    """The occurrence key of one provider event, distinct from schedules and Run now."""
    key = f"{EVENT_TRIGGER_KEY_PREFIX}{provider}:{occurrence}"
    if len(key) > _MAX_TRIGGER_KEY_CHARS:
        raise ValueError(
            f"event occurrence key is longer than {_MAX_TRIGGER_KEY_CHARS} characters"
        )
    return key


def is_event_trigger_key(trigger_key: str | None) -> bool:
    """Whether a run was recorded for a provider event, or retries one that was."""
    return trigger_key is not None and original_trigger_key(trigger_key).startswith(
        EVENT_TRIGGER_KEY_PREFIX
    )


def fire_offset_seconds(task_id: str, window_s: float) -> int:
    """A task's stable fire-stagger delay within *window_s* seconds; 0 when it is 0.

    The sha256 of the task ID keeps one task's offset identical across
    processes and replicas; ``hash()`` is randomized per process and must not
    be used. Callers clamp *window_s* so an offset never reaches the task's
    next occurrence.
    """
    window = int(window_s)
    if window <= 0:
        return 0
    return int.from_bytes(hashlib.sha256(task_id.encode("utf-8")).digest()[:8], "big") % window


def manual_trigger_key(authorized_session_id: str | None = None) -> str:
    """A fresh key for one Run now request; each request is its own occurrence."""
    key = f"manual:{uuid.uuid4().hex}"
    return f"{key}:session:{authorized_session_id}" if authorized_session_id else key


# Only the exact key manual_trigger_key makes without a session, so no other key a
# deployment starts with ``manual:`` counts as a person's.
_PERSON_RUN_NOW_KEY = re.compile(r"manual:[0-9a-f]{32}")


def is_person_run_now_key(trigger_key: str | None) -> bool:
    """Whether the run keyed *trigger_key* is a Run now its requester waits on.

    The key records only whether it was made with an agent session's scoped
    credentials; such a Run now, or a retry of any, has nobody waiting.
    """
    return trigger_key is not None and _PERSON_RUN_NOW_KEY.fullmatch(trigger_key) is not None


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
        "session_policies_failed",
        "worktree_create_failed",
        "managed_sandbox_unavailable",
        "sandbox_create_failed",
        "sandbox_registration_timeout",
        "launch_failed",
        "session_cleanup_failed",
        "rate_limited",
    }
)

# A repeating task's scheduled run records these skipped, not failed: its next slot runs
# once the host is back.
HOST_OFFLINE_ERROR_CODES = frozenset({"host_offline", "no_online_host"})

# Failed starts that repeat until a person changes the session or host the automation uses,
# so it is paused once they keep happening. Any other failure may clear by itself.
PAUSING_STARTUP_ERROR_CODES = frozenset(
    {
        "continued_session_archived",
        "continued_session_context_full",
        "continued_session_incompatible",
        "host_not_found",
    }
)
# From this many failed starts in a row, the next scheduled run waits.
FAILURE_BACKOFF_COUNT = 3
FAILURE_BACKOFF_BASE_S = 5 * 60
FAILURE_BACKOFF_MAX_S = 4 * 60 * 60
# A frequent automation reaches the count within minutes, so its failures must also span
# this long before it is paused.
FAILURE_PAUSE_COUNT = 5
FAILURE_PAUSE_MIN_SPAN_S = 60 * 60


def failure_backoff_s(failures: int) -> int:
    """Seconds the next scheduled run waits after *failures* in a row; 0 for the first few."""
    if failures < FAILURE_BACKOFF_COUNT:
        return 0
    doublings = failures - FAILURE_BACKOFF_COUNT
    return min(FAILURE_BACKOFF_BASE_S * 2**doublings, FAILURE_BACKOFF_MAX_S)


def is_scheduled_trigger_key(trigger_key: str | None) -> bool:
    """Whether a run tries a scheduled occurrence, not a Run now request or an event."""
    return (
        trigger_key is not None and trigger_kind(original_trigger_key(trigger_key)) == "schedule"
    )


# A startup whose runner launched but couldn't connect while its host reported it alive,
# as under a rate limit. It never started, so it is deferred with backoff, not dropped.
RATE_LIMITED_STARTUP_ERROR_CODE = "rate_limited"
# Jittered waits before each deferred start, and how long after the occurrence they stop.
DEFERRED_START_STEPS_S = (30, 60, 120, 240, 300)
DEFERRED_START_DEADLINE_S = 30 * 60


def deferred_start_delay_s(attempt: int, *, jitter: Callable[[], float] = random.random) -> float:
    """Seconds before deferred start *attempt* (1-based): half to all of its step."""
    step = DEFERRED_START_STEPS_S[min(attempt, len(DEFERRED_START_STEPS_S)) - 1]
    return step / 2 + jitter() * step / 2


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


def earlier_trigger_keys(trigger_key: str) -> list[str]:
    """The keys of the tries of its occurrence before a run with *trigger_key*, first one first."""
    attempt = retry_attempt(trigger_key)
    if attempt == 0:
        return []
    original = original_trigger_key(trigger_key)
    return [original, *(f"{_RETRY_TRIGGER_PREFIX}{n}:{original}" for n in range(1, attempt))]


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


def events_share_hosts(task: ScheduledTask) -> bool:
    """Whether a task's event runs can share one host: all but a fresh sandbox per event."""
    return not (task.execution_target == "managed_sandbox" and task.session_mode != "continue")


def host_ownership_key(workspace_id: int, host_id: str | None) -> str:
    """Key a replica's ownership check by host, or by workspace for a task with no host."""
    return host_id if host_id is not None else str(workspace_id)


# The services trigger templates watch, as their prompts name them.
TRIGGER_SERVICE_NAMES = ("Jira", "Slack", "GitHub", "Linear", "PagerDuty", "Google Calendar")
# A task doesn't record its template, so, like the web form (``isTriggerPrompt`` in
# web/src/components/scheduled/triggerTemplates.ts), recognize the opening sentence.
# The trigger form saves its state as the prompt's first line; the model never sees it.
# Keep in sync with TRIGGER_HEADER_PATTERN in web/src/components/scheduled/triggerTemplates.ts.
_TRIGGER_HEADER_PREFIX = "<!-- omnigent-trigger v"


def _trigger_header_end(prompt: str) -> int:
    """Recognize just the first line, even for malformed or very long saved prompts."""
    if not prompt.startswith(_TRIGGER_HEADER_PREFIX):
        return 0
    end = prompt.find("\n")
    if end < 0 or not prompt.endswith(" -->", 0, end):
        return 0
    start = len(_TRIGGER_HEADER_PREFIX)
    space = prompt.find(" ", start, end - len(" -->"))
    return end + 1 if space > start and prompt[start:space].isdecimal() else 0


# An event-triggered task keeps its trigger as the stored prompt's first line, so no
# column holds it. The store splits it off: tasks carry it as ``trigger_config``.
_EVENT_TRIGGER_HEADER = re.compile(r"<!-- omnigent-event-trigger v1 ([^\n]*) -->\n")
# Any line opening this way is reserved for the store, so prompt text can't pose as one.
EVENT_TRIGGER_HEADER_PREFIX = "<!-- omnigent-event-trigger"
TRIGGER_FORM_WITH_EVENT_TRIGGER_MSG = (
    "An automation made with the trigger form (such as a Slack manager) can't also have "
    "an event trigger."
)


def reserves_event_trigger_header(prompt: str) -> bool:
    """Whether *prompt* starts the way only a stored event trigger may."""
    return prompt.lstrip().startswith(EVENT_TRIGGER_HEADER_PREFIX)


def split_event_trigger(stored_prompt: str) -> tuple[dict[str, Any] | None, str]:
    """The event trigger a stored prompt starts with, if any, and the prompt after it.

    A header that doesn't hold a JSON object reads as no trigger and stays in the prompt.
    """
    match = _EVENT_TRIGGER_HEADER.match(stored_prompt)
    if match is None:
        return None, stored_prompt
    try:
        config = json.loads(match.group(1))
    except ValueError:
        return None, stored_prompt
    if not isinstance(config, dict):
        return None, stored_prompt
    return config, stored_prompt[match.end() :]


def join_event_trigger(trigger_config: dict[str, Any] | None, prompt: str) -> str:
    """The stored prompt for *prompt* with *trigger_config* as its first line.

    :raises ValueError: If *prompt* itself starts like a stored trigger, which would
        let prompt text pose as one.
    """
    if reserves_event_trigger_header(prompt):
        raise ValueError("A prompt can't start with an omnigent event-trigger line.")
    if trigger_config is None:
        return prompt
    if _trigger_header_end(prompt):
        # Readers find the trigger form's header, a Slack manager's marker among them,
        # only on the first line; an event header there would hide it from servers
        # that don't know event triggers, and their private-manager guards with it.
        raise ValueError(TRIGGER_FORM_WITH_EVENT_TRIGGER_MSG)
    return f"<!-- omnigent-event-trigger v1 {encode_event_trigger(trigger_config)} -->\n{prompt}"


def encode_event_trigger(trigger_config: dict[str, Any]) -> str:
    """*trigger_config* as the stored header holds it; size limits measure this text."""
    # Escaping < and > keeps a value such as "-->" from ending the comment early.
    return (
        json.dumps(trigger_config, separators=(",", ":"), sort_keys=True)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
    )


def strip_trigger_header(prompt: str) -> str:
    """Return ``prompt`` without the trigger form's header line, if it has one."""
    return prompt[_trigger_header_end(prompt) :]


def is_trigger_prompt(prompt: str) -> bool:
    """Whether ``prompt`` was rendered from a trigger template, by its opening sentence."""
    return trigger_service_name(prompt) is not None


def trigger_service_name(prompt: str) -> str | None:
    """The service named by a trigger-template prompt, without exposing its rules."""
    body = strip_trigger_header(prompt)
    return next(
        (
            source
            for source in TRIGGER_SERVICE_NAMES
            if body.startswith(f"This automation watches {source} and starts one Omnigent session")
        ),
        None,
    )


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
