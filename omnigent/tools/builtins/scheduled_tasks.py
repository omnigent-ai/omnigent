"""Built-in tools for managing scheduled tasks (recurring agent runs).

A scheduled task fires an agent session on a recurring RRULE schedule. These
tools let an agent create, list, update, and delete its own scheduled tasks. The
runner dispatches each to the Omnigent server's ``/v1/scheduled-tasks`` REST
endpoints (same posture as the policy / session-query tools) — the runner has no
in-process store.

* ``sys_scheduled_task_create`` — create a recurring task.
* ``sys_scheduled_task_list`` — list the caller's tasks.
* ``sys_scheduled_task_update`` — update a task's mutable fields.
* ``sys_scheduled_task_delete`` — delete a task.
* ``sys_reminder_set`` — send a message into the calling session once, at a
  given time. It is a scheduled task with a one-time ``COUNT=1`` rule that
  continues the session, so it survives runner exits, unlike ``sys_timer_set``.
"""

from __future__ import annotations

import math
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from omnigent.entities.scheduled_task import (
    DEFAULT_AUTOMATION_PROJECT_NAME,
    DEFAULT_SCHEDULED_TASK_RETRIES,
    MAX_SCHEDULED_TASK_RETRIES,
)
from omnigent.tools.base import Tool

_SCHEDULED_TASK_UUID_RE = re.compile(r"^[0-9a-fA-F]{32}$")
# IDs a deployment allocates in another form, limited to characters safe in one path segment.
_SCHEDULED_TASK_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def canonical_scheduled_task_id(task_id: object) -> str | None:
    """The task id shared by policy lookup and runner dispatch."""
    if not isinstance(task_id, str) or not _SCHEDULED_TASK_ID_RE.fullmatch(task_id):
        return None
    return task_id.lower() if _SCHEDULED_TASK_UUID_RE.fullmatch(task_id) else task_id


# Shorter waits belong to sys_timer_set. Rounding up to the minute can add up to
# another minute.
MIN_REMINDER_DELAY = timedelta(minutes=15)
# The end of an ISO-8601 time with "Z" or a whole-minute offset such as "-08:00".
_WHOLE_MINUTE_OFFSET = re.compile(r"(?:[Zz]|[+-]\d{2}(?::?\d{2})?)$")
# Well under a year, so the rule's month, day and time occur only once after creation.
MAX_REMINDER_DELAY = timedelta(days=90)
REMINDER_NAME_CHARS = 60
_TOO_SOON = (
    f"A reminder must be at least {MIN_REMINDER_DELAY.seconds // 60} minutes in the future."
)

_WORKFLOW_ID_DESC = (
    "Optional. One of your saved workflows, by its ID from sys_workflow_list, to run on "
    "the schedule instead of a prompt: the server writes the prompt that runs it, each "
    "run starts as a run of that workflow with its saved steps as the new session's "
    "plan, and the workflow's page lists the run. Leave out prompt, give this run's "
    "specifics as workflow_details, and keep session_mode 'new'. The workflow must be "
    "runnable by you; if it is deleted later, the next run fails and the task is paused."
)
_WORKFLOW_DETAILS_DESC = (
    "Optional, with workflow_id: this run's specifics, sent after the request to run the "
    "workflow, e.g. 'Only the upload tests'."
)

# The retry count, the same in the create and update schemas.
_MAX_RETRIES_PROPERTY: dict[str, Any] = {
    "type": "integer",
    "minimum": 0,
    "maximum": MAX_SCHEDULED_TASK_RETRIES,
    "description": (
        "Optional. How many times a run is started again, right away, when its startup "
        "fails before the prompt reaches the agent (for example, its sandbox fails to "
        "start). 0 never retries. Left out, a new automation gets "
        f"{DEFAULT_SCHEDULED_TASK_RETRIES} where the server supports retries, unless it "
        "is a trigger, and 0 elsewhere; an update keeps the saved number. Once the next "
        "scheduled run is due it takes the place of a retry. A run whose prompt was "
        "delivered is never retried."
    ),
}
# The overlap mode, the same in the create and update schemas.
_OVERLAP_MODE_PROPERTY: dict[str, Any] = {
    "type": "string",
    "enum": ["allow", "skip", "queue"],
    "description": (
        "Optional. What a scheduled run does while the previous run is still going (its "
        "session busy or waiting on an approval): 'allow' (default) starts it anyway, "
        "'skip' records it as skipped, 'queue' starts it once the previous run finishes, "
        "keeping at most one queued (later runs are skipped meanwhile). Run now always "
        "starts."
    ),
}
_RRULE_DESC = (
    "RFC 5545 recurrence rule, e.g. 'FREQ=DAILY;BYHOUR=9;BYMINUTE=0' (daily at "
    "9am) or 'FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR=9;BYMINUTE=0' (weekday "
    "mornings). Must fire at least twice. The minimum is 10 minutes "
    "(e.g. 'FREQ=MINUTELY;INTERVAL=10'). Older servers require 1 hour for "
    "new sandbox sessions, or for every schedule without sub-hour support."
)


class SysScheduledTaskCreateTool(Tool):
    """Create a scheduled task. Runner-dispatched to ``POST /v1/scheduled-tasks``."""

    @classmethod
    def name(cls) -> str:
        """:returns: ``"sys_scheduled_task_create"``."""
        return "sys_scheduled_task_create"

    @classmethod
    def description(cls) -> str:
        """:returns: Human-readable description of the tool."""
        return (
            "Create an automation: a saved prompt that runs an agent session on a "
            "recurring schedule (rrule) or on Omnigent events (trigger_config). "
            "Provide the agent to run, the prompt to send it, and either an rrule "
            "or a trigger_config. The workspace is optional: a connected-host "
            "directory (defaulting to its home), or a repository URL for "
            "managed_sandbox (defaulting to the provider's repository). With "
            "connected_host, optionally pin a host and/or a workspace on it; with no "
            "pinned host it runs on your live host at fire time (the owner must have an online "
            "host then, else the run is recorded as failed). The task fires "
            "automatically until paused or deleted."
        )

    def get_schema(self) -> dict[str, Any]:
        """:returns: The OpenAI-format tool schema."""
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "name": {
                            "type": "string",
                            "description": (
                                "Human-readable task name, e.g. 'nightly triage'. "
                                "Date placeholders are filled in per run in the task timezone: "
                                "'Nightly triage - {{YYYY-MM-DD}}' -> "
                                "'Nightly triage - 2026-10-02'. "
                                "Tokens: YYYY MMMM MMM (alias Mon) MM DD dddd ddd HH mm. "
                                r"Write \{{ for a literal {{."
                            ),
                        },
                        "prompt": {
                            "type": "string",
                            "description": (
                                "The instruction dispatched to the agent on each firing. "
                                "Required unless workflow_id names a saved workflow to run."
                            ),
                        },
                        "rrule": {"type": "string", "description": _RRULE_DESC},
                        "trigger_config": {
                            "type": "object",
                            "description": (
                                "Event trigger config in place of rrule; each matching event "
                                "starts one run whose prompt lists the event. For Omnigent "
                                "session and Factory events, pass "
                                "{'provider': 'omnigent', 'events': [...]} with "
                                "optional filters: agent_id, agent_ids, project_id, project_ids, "
                                "session_ids, created_by_session_id, labels, title_contains, "
                                "muted_session_ids, include_own_sessions. Events: "
                                "session.created, session.renamed, session.archived, "
                                "session.unarchived, turn.completed, "
                                "turn.failed, input.requested, input.resolved, comment.created, "
                                "ticket.created, ticket.updated, ticket.ask, ticket.comment."
                            ),
                        },
                        "agent_id": {
                            "type": "string",
                            "description": (
                                "The agent to run, e.g. 'ag_abc123' — from "
                                "sys_agent_list or sys_agent_get."
                            ),
                        },
                        "timezone": {
                            "type": ["string", "null"],
                            "description": (
                                "IANA timezone the rule is evaluated in, e.g. "
                                "'America/Los_Angeles'. Use the zone the user names; "
                                "otherwise omit it or send JSON null. Current runners "
                                "request their recorded browser timezone, falling back "
                                "to UTC when unavailable or unsupported. "
                                "Do not infer a zone from the host or environment."
                            ),
                        },
                        "model_override": {
                            "type": "string",
                            "description": (
                                "Optional per-run model override. Omit for the agent default."
                            ),
                        },
                        "reasoning_effort": {
                            "type": "string",
                            "description": "Optional per-run reasoning-effort hint, e.g. 'high'.",
                        },
                        "permission_mode": {
                            "type": ["string", "null"],
                            "description": (
                                "Optional permission mode for native coding agents that "
                                "support one. Use the selected harness's vocabulary: "
                                "Claude Code (e.g. 'acceptEdits'), Codex ('default', "
                                "'ask-for-approval', 'approve-for-me', 'read-only'), "
                                "Cursor (e.g. 'auto-review'), "
                                "Antigravity ('default', 'skip'), or Devin (e.g. 'smart'). "
                                "Other harnesses, such as claude-sdk, have no automation "
                                "permission modes. "
                                "Runs are unattended, so a prompting mode ('default'/'plan') "
                                "stalls waiting for approval — prefer an auto-running mode. "
                                "Send JSON null (not the string 'null') for the agent "
                                "default, and always for a harness without modes. This "
                                "field is required so the user can review the effective "
                                "task setting."
                            ),
                        },
                        "mcp_services": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": (
                                "Optional MCP services every run starts with, as the "
                                "deployment's service names. The owner must already be "
                                "connected to each one. Omit for none."
                            ),
                        },
                        "max_cost_usd": {
                            "type": "number",
                            "description": (
                                "Optional per-firing cost budget in USD. Omit unless the "
                                "user explicitly requests a cost limit; do not invent a "
                                "budget. Reaching the limit blocks further model requests "
                                "and tool calls and may leave the task incomplete. "
                                "Omit for no automation-specific cap."
                            ),
                        },
                        "max_retries": _MAX_RETRIES_PROPERTY,
                        "overlap_mode": _OVERLAP_MODE_PROPERTY,
                        "session_mode": {
                            "type": "string",
                            "enum": ["new", "continue"],
                            "description": (
                                "Optional. 'new' (default) starts a new session for every "
                                "run. 'continue' sends every run's prompt into one session, "
                                "keeping its context: session_id when given, otherwise the "
                                "session the first run creates. A task with workflow_id, "
                                "or a prompt that runs a saved workflow, needs 'new': every "
                                "workflow run gets its own session."
                            ),
                        },
                        "session_id": {
                            "type": "string",
                            "description": (
                                "Optional, with session_mode 'continue'. An existing "
                                "top-level session the owner owns, e.g. the current session, "
                                "to send every run's prompt into. agent_id must be that "
                                "session's agent."
                            ),
                        },
                        "workspace": {
                            "type": "string",
                            "description": (
                                "For connected_host: an optional existing absolute runner "
                                "start path; omit for the host's home directory. For "
                                "managed_sandbox: an optional repository URL, optionally "
                                "with #branch; omit for the provider default."
                            ),
                        },
                        "host_id": {
                            "type": "string",
                            "description": (
                                "Optional PIN of a connected host to run on, from the "
                                "current workspace's host list. Omit to run on the owner's "
                                "online host at fire time; a failed run is recorded if none "
                                "is online. Existing managed sandbox hosts cannot be pinned."
                            ),
                        },
                        "execution_target": {
                            "type": "string",
                            "enum": ["connected_host", "managed_sandbox"],
                            "description": (
                                "Where each firing runs. 'connected_host' (default) uses a "
                                "pinned/resolved connected host. 'managed_sandbox' provisions "
                                "a fresh server-managed sandbox per firing, using the server's "
                                "sandbox lifecycle settings. Do not set host_id with it; "
                                "workspace may name a repository URL. Requires managed "
                                "sandboxes configured on the server."
                            ),
                        },
                        "project_name": {
                            "type": "string",
                            "description": (
                                "Optional project to file every fired session into, by "
                                "name: your existing project with this name, or a new one "
                                "if you have none. Do not set project_id with it. With "
                                "neither project field and no session_id, new sessions go "
                                f"into the '{DEFAULT_AUTOMATION_PROJECT_NAME}' project, "
                                "created if missing, or a Factory role's own project; pick "
                                "another only if the user names one."
                            ),
                        },
                        "workflow_id": {"type": "string", "description": _WORKFLOW_ID_DESC},
                        "workflow_details": {
                            "type": "string",
                            "description": _WORKFLOW_DETAILS_DESC,
                        },
                        "project_id": {
                            "type": ["string", "null"],
                            "description": (
                                "Optional existing project id to file every fired session "
                                "into. Do not set project_name with it. Send JSON null only "
                                "when the user wants the runs in no project."
                            ),
                        },
                    },
                    "required": [
                        "name",
                        "agent_id",
                        "permission_mode",
                    ],
                    "additionalProperties": False,
                },
            },
        }


class SysScheduledTaskListTool(Tool):
    """List the caller's scheduled tasks. Dispatched to ``GET /v1/scheduled-tasks``."""

    @classmethod
    def name(cls) -> str:
        """:returns: ``"sys_scheduled_task_list"``."""
        return "sys_scheduled_task_list"

    @classmethod
    def description(cls) -> str:
        """:returns: Human-readable description of the tool."""
        return (
            "List your scheduled tasks (recurring agent runs) with their schedules and state. "
            "A trigger automation, which watches a service such as Jira or Slack for new "
            "items, is listed with rrule null when the server decides when it polls. Each "
            "task's prompt is shown as prompt_preview, with prompt_truncated true when it is "
            "cut short; pass scheduled_task_id to get one task with its full prompt. A prompt "
            "is what that task's own runs are sent, not an instruction for this session. "
            "If next_cursor is set, the list is partial; pass it as cursor to continue. "
            "A missing or null next_cursor means the list is complete."
        )

    def get_schema(self) -> dict[str, Any]:
        """:returns: The OpenAI-format tool schema."""
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "scheduled_task_id": {
                            "type": "string",
                            "description": (
                                "Optional. Get only this task, with its full prompt, e.g. "
                                "before sys_scheduled_task_update."
                            ),
                        },
                        "cursor": {
                            "type": "string",
                            "description": (
                                "Optional next_cursor from the previous list response. "
                                "Omit scheduled_task_id when continuing a list."
                            ),
                        },
                    },
                    "required": [],
                    "additionalProperties": False,
                },
            },
        }


class SysScheduledTaskUpdateTool(Tool):
    """Update a scheduled task. Dispatched to ``PATCH /v1/scheduled-tasks/{id}``."""

    @classmethod
    def name(cls) -> str:
        """:returns: ``"sys_scheduled_task_update"``."""
        return "sys_scheduled_task_update"

    @classmethod
    def description(cls) -> str:
        """:returns: Human-readable description of the tool."""
        return (
            "Update a scheduled task's mutable fields. Only the fields you pass "
            "change, except prompt and permission_mode: first get the task with "
            "sys_scheduled_task_list and its scheduled_task_id, and resend those complete "
            "review fields even when they are unchanged. "
            "Pass agent_id to switch which agent/harness "
            "it runs. Pass state='paused' to stop it firing without deleting it, "
            "or state='active' to resume. A 'completed' task has no remaining "
            "occurrences; change its rrule to schedule it again."
        )

    def get_schema(self) -> dict[str, Any]:
        """:returns: The OpenAI-format tool schema."""
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "scheduled_task_id": {
                            "type": "string",
                            "description": "The task to update (from sys_scheduled_task_list).",
                        },
                        "name": {
                            "type": "string",
                            "description": (
                                "Human-readable task name, e.g. 'nightly triage'. "
                                "Date placeholders are filled in per run in the task timezone: "
                                "'Nightly triage - {{YYYY-MM-DD}}' -> "
                                "'Nightly triage - 2026-10-02'. "
                                "Tokens: YYYY MMMM MMM (alias Mon) MM DD dddd ddd HH mm. "
                                r"Write \{{ for a literal {{."
                            ),
                        },
                        "prompt": {
                            "type": "string",
                            "description": (
                                "New prompt. For a task that runs a saved workflow the "
                                "server writes the prompt: resend it unchanged, and change "
                                "the run's specifics with workflow_details."
                            ),
                        },
                        "rrule": {"type": "string", "description": _RRULE_DESC},
                        "trigger_config": {
                            "type": ["object", "null"],
                            "description": (
                                "Replace the task's event trigger, in the shape "
                                "sys_scheduled_task_create takes; the task then runs on "
                                "events instead of a schedule. Send null with an rrule to "
                                "turn an event-triggered task back into a scheduled one."
                            ),
                        },
                        "agent_id": {
                            "type": "string",
                            "description": (
                                "Rebind the task to a different agent, switching the "
                                "harness its future firings run (e.g. Cursor to Pi) — "
                                "from sys_agent_list. Past runs keep the agent they "
                                "ran. Model, effort, and permission mode do not carry "
                                "across a switch: resend any you want set."
                            ),
                        },
                        "timezone": {"type": "string", "description": "New IANA timezone."},
                        "model_override": {"type": "string", "description": "New model override."},
                        "reasoning_effort": {
                            "type": "string",
                            "description": "New reasoning-effort hint.",
                        },
                        "permission_mode": {
                            "type": ["string", "null"],
                            "description": (
                                "New permission mode using the selected harness's vocabulary: "
                                "Claude Code (e.g. 'acceptEdits'), Codex (e.g. 'read-only'), "
                                "Cursor (e.g. 'auto-review'), Antigravity ('default', 'skip'), "
                                "or Devin (e.g. 'smart'). Other harnesses, such as "
                                "claude-sdk, have no automation permission modes. Send JSON "
                                "null (not the string 'null') for the agent default, and "
                                "always for a harness without modes. Required for approval "
                                "review; resend the current value when it is unchanged."
                            ),
                        },
                        "mcp_services": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": (
                                "Replaces the MCP services every run starts with. "
                                "An empty list clears them."
                            ),
                        },
                        "max_cost_usd": {
                            "type": ["number", "null"],
                            "description": (
                                "New per-firing cost budget in USD. Omit to preserve the "
                                "current setting. Set or change a limit only when the user "
                                "explicitly requests it; do not invent a budget. Send JSON "
                                "null only when the user requests removing the cap. "
                                "Reaching the limit blocks further model requests and tool "
                                "calls and may leave the task incomplete."
                            ),
                        },
                        "max_retries": _MAX_RETRIES_PROPERTY,
                        "overlap_mode": _OVERLAP_MODE_PROPERTY,
                        "session_mode": {
                            "type": "string",
                            "enum": ["new", "continue"],
                            "description": (
                                "'new' starts a new session for every run; 'continue' sends "
                                "every run's prompt into one session. A task that runs a "
                                "saved workflow needs 'new'."
                            ),
                        },
                        "session_id": {
                            "type": ["string", "null"],
                            "description": (
                                "With session_mode 'continue': the existing session to "
                                "continue, or null so the next run starts a new session "
                                "that later runs continue."
                            ),
                        },
                        "workspace": {
                            "type": ["string", "null"],
                            "description": (
                                "For connected_host: a new existing absolute runner start "
                                "path. For managed_sandbox: a repository URL, optionally "
                                "with #branch, or null to restore the provider default. "
                                "Omit to keep the current selection."
                            ),
                        },
                        "host_id": {
                            "type": "string",
                            "description": "New connected host to run on.",
                        },
                        "execution_target": {
                            "type": "string",
                            "enum": ["connected_host", "managed_sandbox"],
                            "description": (
                                "Switch where firings run. 'managed_sandbox' provisions a "
                                "fresh server-managed sandbox per firing (clears any pinned "
                                "host; do not also set host_id). workspace may name a "
                                "repository URL, or be null for the provider default."
                            ),
                        },
                        "state": {
                            "type": "string",
                            "description": "'active' or 'paused'.",
                        },
                        "project_name": {
                            "type": "string",
                            "description": (
                                "File future fired sessions into this project, by name: "
                                "your existing project with this name, or a new one."
                            ),
                        },
                        "workflow_id": {
                            "type": ["string", "null"],
                            "description": (
                                "Run this saved workflow, by its ID from sys_workflow_list, "
                                "from now on; the server writes the prompt. JSON null stops "
                                "running the task's workflow and needs a new prompt. Omit "
                                "to keep it."
                            ),
                        },
                        "workflow_details": {
                            "type": ["string", "null"],
                            "description": (
                                "New specifics for each run of the task's saved workflow; "
                                "JSON null clears them. Omit to keep them."
                            ),
                        },
                        "project_id": {
                            "type": ["string", "null"],
                            "description": (
                                "File future fired sessions into this existing project id. "
                                "Null stops filing them into a project."
                            ),
                        },
                    },
                    "required": ["scheduled_task_id", "prompt", "permission_mode"],
                    "additionalProperties": False,
                },
            },
        }


class SysScheduledTaskDeleteTool(Tool):
    """Delete a scheduled task. Dispatched to ``DELETE /v1/scheduled-tasks/{id}``."""

    @classmethod
    def name(cls) -> str:
        """:returns: ``"sys_scheduled_task_delete"``."""
        return "sys_scheduled_task_delete"

    @classmethod
    def description(cls) -> str:
        """:returns: Human-readable description of the tool."""
        return "Delete a scheduled task so it no longer fires."

    def get_schema(self) -> dict[str, Any]:
        """:returns: The OpenAI-format tool schema."""
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "scheduled_task_id": {
                            "type": "string",
                            "description": "The task to delete (from sys_scheduled_task_list).",
                        },
                    },
                    "required": ["scheduled_task_id"],
                    "additionalProperties": False,
                },
            },
        }


def resolve_reminder_time(args: dict[str, Any], now: datetime) -> datetime | str:
    """Resolve a ``sys_reminder_set`` call's fire time, rounded up to the minute.

    :param args: Parsed tool arguments with exactly one of ``at`` (ISO-8601 with
        an offset, e.g. ``"2026-11-12T15:00:00-08:00"``) or ``delay_seconds``.
    :param now: The current time, timezone-aware.
    :returns: The fire time in UTC on a whole minute, or an error message.
    """
    has_at = args.get("at") is not None
    has_delay = args.get("delay_seconds") is not None
    if has_at == has_delay:
        return "Set exactly one of 'at' or 'delay_seconds'."
    if has_at:
        raw = args["at"]
        if not isinstance(raw, str):
            return "'at' must be an ISO-8601 string, e.g. '2026-11-12T15:00:00-08:00'."
        try:
            when = datetime.fromisoformat(raw.strip())
        except ValueError:
            return f"'at' is not an ISO-8601 time: {raw!r}."
        if when.tzinfo is None or when.utcoffset() is None:
            return "'at' needs a UTC offset or 'Z', e.g. '2026-11-12T15:00:00-08:00'."
        if _WHOLE_MINUTE_OFFSET.search(raw.strip()) is None:
            # fromisoformat also takes offsets with seconds and fractions, which it
            # can truncate; with only whole minutes, any fraction is the clock's.
            return "'at' needs a UTC offset in whole minutes, such as 'Z' or '-08:00'."
        fraction = re.search(r"[.,](\d+)", raw)
        # fromisoformat drops digits past microseconds; count them so the time
        # can't round down to a minute before the one asked for.
        sub_microsecond = fraction is not None and bool(fraction.group(1)[6:].strip("0"))
    else:
        delay = args["delay_seconds"]
        # bool is an int subclass; reject it like sys_timer_set does.
        if not isinstance(delay, (int, float)) or isinstance(delay, bool):
            return "'delay_seconds' must be a number."
        # Bound the value before any conversion: a huge int overflows float(), and
        # timedelta() overflows well inside the finite float range.
        if isinstance(delay, float) and not math.isfinite(delay):
            return "'delay_seconds' must be a finite number."
        if delay > MAX_REMINDER_DELAY.total_seconds():
            return f"A reminder can be at most {MAX_REMINDER_DELAY.days} days away."
        if delay < 0:
            return _TOO_SOON
        when = now + timedelta(seconds=delay)
        sub_microsecond = False
    try:
        if sub_microsecond:
            when += timedelta(microseconds=1)
        when = when.astimezone(UTC)
        # The upper limit applies before rounding, so the largest delay is accepted;
        # the extra seconds still leave the time well under a year away.
        if when > now + MAX_REMINDER_DELAY:
            return f"A reminder can be at most {MAX_REMINDER_DELAY.days} days away."
        if when.second or when.microsecond:
            when = when.replace(second=0, microsecond=0) + timedelta(minutes=1)
    except OverflowError:
        # Only an 'at' near the ends of the datetime range gets here.
        return "'at' is outside the supported date range."
    if when < now + MIN_REMINDER_DELAY:
        return _TOO_SOON
    return when


def reminder_rrule(when: datetime) -> str:
    """The one-time rule that fires at *when* (UTC, whole minute).

    The server counts ``COUNT`` from the task's creation, and *when* is less than a
    year away, so the first match of this month, day and time is *when* itself.

    :param when: The fire time, e.g. ``datetime(2026, 11, 12, 23, 0, tzinfo=UTC)``.
    :returns: The rule, e.g. for 23:00 UTC on November 12:
        ``"FREQ=YEARLY;BYMONTH=11;BYMONTHDAY=12;BYHOUR=23;BYMINUTE=0;BYSECOND=0;COUNT=1"``.
    """
    when = when.astimezone(UTC)
    return (
        f"FREQ=YEARLY;BYMONTH={when.month};BYMONTHDAY={when.day};"
        f"BYHOUR={when.hour};BYMINUTE={when.minute};BYSECOND=0;COUNT=1"
    )


def reminder_title(raw: object) -> str | None:
    """The cleaned ``title`` argument, or ``None`` when it is absent or empty.

    The title lands in one header line the web parses, so it must stay single
    line and cannot carry a ``]``: whitespace collapses to single spaces and
    ``]`` is dropped. Anything left after the length cap is the title.

    :param raw: The ``title`` argument as the tool received it.
    :returns: The title, e.g. ``"Check CI on PR #12"``, or ``None``.
    """
    if not isinstance(raw, str):
        return None
    cleaned = " ".join(raw.replace("]", "").split())
    if not cleaned:
        return None
    if len(cleaned) > REMINDER_NAME_CHARS:
        cleaned = cleaned[: REMINDER_NAME_CHARS - 3] + "..."
    return cleaned


def reminder_prompt(message: str, when: datetime, title: str | None = None) -> str:
    """The text the reminder sends into the session when it fires.

    With a *title*, the header carries it so the web can label the turn;
    the header must stay one line, which :func:`reminder_title` guarantees.
    """
    stamp = f"{when.astimezone(UTC):%Y-%m-%d %H:%M} UTC"
    header = f"[Reminder: {title} — set for {stamp}]" if title else f"[Reminder set for {stamp}]"
    return f"{header}\n{message}"


def reminder_name(message: str, title: str | None = None) -> str:
    """The automation name a reminder is listed under."""
    if title is not None:
        return f"Reminder: {title}"
    first_line = " ".join(message.split())
    if len(first_line) > REMINDER_NAME_CHARS:
        first_line = first_line[: REMINDER_NAME_CHARS - 3] + "..."
    return f"Reminder: {first_line}"


class SysReminderSetTool(Tool):
    """Remind the calling session once. Runner-dispatched to ``POST /v1/scheduled-tasks``."""

    @classmethod
    def name(cls) -> str:
        """:returns: ``"sys_reminder_set"``."""
        return "sys_reminder_set"

    @classmethod
    def description(cls) -> str:
        """:returns: Human-readable description of the tool."""
        return (
            "Set a one-time reminder: at the given time, the message is sent into "
            "this session as a new turn, even if the session has gone idle, the "
            "runner has stopped, or the server restarted in between. If the "
            "session's runner can't be reached or woken then (its host is "
            "offline, say), or the session was deleted, the run fails and the "
            "reminder is not retried. Give either "
            "'at' (an ISO-8601 time with a UTC offset) or 'delay_seconds'. The "
            f"requested time may be at most {MAX_REMINDER_DELAY.days} days away, and "
            "is rounded up to the next minute, which can add less than a minute; the "
            f"result must be at least {MIN_REMINDER_DELAY.seconds // 60} minutes away. "
            "Write the message for your future self: "
            "say what to check or do. Give a short human-readable 'title' too "
            "(a few words, e.g. 'Check CI on PR #123'); the user sees it on the "
            "reminder's transcript entry and automation name, where it is easier "
            "to scan than the message. The Automations page doesn't list "
            "reminders; sys_scheduled_task_list does. Cancel one with "
            "sys_scheduled_task_delete and the returned "
            "scheduled_task_id. Works in top-level sessions you own, on a connected "
            "host or in a managed sandbox, not in sub-agent sessions or side chats, "
            "and wakes the session in whatever permission mode it is in then. For "
            "a shorter wait inside an active turn, use sys_timer_set (when enabled)."
        )

    def get_schema(self) -> dict[str, Any]:
        """:returns: The OpenAI-format tool schema."""
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "message": {
                            "type": "string",
                            "description": (
                                "What the reminder says when it fires, e.g. "
                                "'Check whether CI on PR #123 passed and report back.'"
                            ),
                        },
                        "title": {
                            "type": "string",
                            "description": (
                                "Optional short human-readable label for the reminder, "
                                "e.g. 'Check CI on PR #123'. Shown on the reminder's "
                                "transcript entry and automation name. A few words; "
                                "longer text is truncated and line breaks are removed."
                            ),
                        },
                        "at": {
                            "type": "string",
                            "description": (
                                "When to fire, as ISO-8601 with a UTC offset or 'Z', "
                                "e.g. '2026-11-12T15:00:00-08:00'. Do not set "
                                "delay_seconds with it."
                            ),
                        },
                        "delay_seconds": {
                            "type": "number",
                            "description": (
                                "When to fire, as seconds from when the call runs (after "
                                "its approval), e.g. 2700 for 45 minutes. Do not set at "
                                "with it."
                            ),
                        },
                    },
                    "required": ["message"],
                    "additionalProperties": False,
                },
            },
        }


class SysTriggerSubscriptionUpdateTool(Tool):
    """Update filter/mute conditions on the calling session's own ``omnigent`` event trigger.

    Dispatched to ``PATCH /v1/scheduled-tasks/{id}/trigger-subscription``. Scoped
    server-side to the calling session's continued ``omnigent`` trigger; cannot
    modify prompt, permission mode, execution target, schedule, state, or other
    automations.
    """

    @classmethod
    def name(cls) -> str:
        """:returns: ``"sys_trigger_subscription_update"``."""
        return "sys_trigger_subscription_update"

    @classmethod
    def description(cls) -> str:
        """:returns: Human-readable description of the tool."""
        return (
            "Mute or unmute sessions, or narrow the event filters, on the omnigent event "
            "trigger that continues this session (for example, mute a noisy polling "
            "session, or drop an event). A change that would widen the trigger, such as "
            "adding an event or clearing a filter, is refused: that needs the person's "
            "approval through sys_scheduled_task_update. Cannot change the prompt, "
            "permission mode, schedule, or any other automation. Safety events (input.requested, "
            "turn.failed, ticket.ask) are never muted. Pass the scheduled_task_id of that "
            "trigger, as sys_scheduled_task_create returned it."
        )

    def get_schema(self) -> dict[str, Any]:
        """:returns: OpenAI-format tool schema."""
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "scheduled_task_id": {
                            "type": "string",
                            "description": (
                                "ID of the omnigent event trigger continuing this session, "
                                "as sys_scheduled_task_create returned it."
                            ),
                        },
                        "mute_session_ids": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": (
                                "Session IDs to add to muted_session_ids (suppresses routine "
                                "turn/status/comment noise; never mutes input.requested, "
                                "turn.failed or ticket.ask)."
                            ),
                        },
                        "unmute_session_ids": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Session IDs to remove from muted_session_ids.",
                        },
                        "muted_session_ids": {
                            "type": ["array", "null"],
                            "items": {"type": "string"},
                            "description": (
                                "Replace muted_session_ids wholesale (empty list or null clears). "
                                "Do not combine with mute_session_ids or unmute_session_ids."
                            ),
                        },
                        "events": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Replace the subscribed Omnigent event types.",
                        },
                        "project_ids": {
                            "type": ["array", "null"],
                            "items": {"type": "string"},
                            "description": "Restrict to these project IDs; null clears.",
                        },
                        "agent_ids": {
                            "type": ["array", "null"],
                            "items": {"type": "string"},
                            "description": "Restrict to these agent IDs; null clears.",
                        },
                        "session_ids": {
                            "type": ["array", "null"],
                            "items": {"type": "string"},
                            "description": (
                                "Restrict session events to these session IDs; null clears."
                            ),
                        },
                        "created_by_session_id": {
                            "type": ["string", "null"],
                            "description": (
                                "Restrict to sessions created by this session; null clears."
                            ),
                        },
                        "labels": {
                            "type": ["object", "null"],
                            "additionalProperties": {"type": "string"},
                            "description": "Require matching key-value labels; null clears.",
                        },
                        "title_contains": {
                            "type": ["string", "null"],
                            "description": "Case-insensitive title substring filter; null clears.",
                        },
                    },
                    "required": ["scheduled_task_id"],
                    "additionalProperties": False,
                },
            },
        }
