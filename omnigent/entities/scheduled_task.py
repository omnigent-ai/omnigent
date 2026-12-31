"""Scheduled-task entities — persisted in the ``scheduled_tasks`` and
``scheduled_task_runs`` tables.

A :class:`ScheduledTask` is a saved, scheduled instruction that fires an agent
session on a recurring schedule (``rrule``). A
:class:`ScheduledTaskRun` records one firing of a task (its run history). This
module holds the plain dataclasses the store converts ORM rows into; the store
owns the JSON (de)serialization of the Text-backed columns.

Naming: the user-facing product name for this feature is "Automations"
(web UI display copy only). The domain model, DB tables
(``scheduled_tasks`` / ``scheduled_task_runs``), stores, REST paths
(``/v1/scheduled-tasks``), agent tools (``sys_scheduled_task_*``), and
these types deliberately keep the name "scheduled task". Keep code,
comments, and schema on "scheduled task"; only presentation strings say
"Automations".
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, get_args

from pydantic import BaseModel, ConfigDict

# The most automatic retries of a failed startup a task can have, and how many a
# create that leaves them out gets on a server that supports retries.
MAX_SCHEDULED_TASK_RETRIES = 5
DEFAULT_SCHEDULED_TASK_RETRIES = 2

# The project an agent-created automation's new sessions are filed into when the
# call names none; the web dialog's DEFAULT_AUTOMATION_PROJECT uses the same name.
DEFAULT_AUTOMATION_PROJECT_NAME = "Omnigent Automation"


def create_uses_default_automation_project(args: Mapping[str, object]) -> bool:
    """Whether a ``sys_scheduled_task_create`` call leaves its project to the default.

    It names no project (``project_id: null`` opts out) and doesn't continue a session.
    """
    return (
        "project_name" not in args and "project_id" not in args and args.get("session_id") is None
    )


# The most policies a task can give the sessions its runs start.
MAX_SCHEDULED_TASK_POLICIES = 16
# The longest name one of them can have.
SCHEDULED_TASK_POLICY_NAME_MAX_CHARS = 128


@dataclass(frozen=True)
class ScheduledTaskPolicy:
    """
    A policy a scheduled task gives every session its runs start.

    :param name: The policy's name in the session, unique within the task,
        e.g. ``"no_mail_send"``.
    :param handler: Dotted path of a handler in the policy registry, e.g.
        ``"omnigent.policies.builtins.safety.block_skills"``.
    :param factory_params: Arguments for a handler that is a factory, e.g.
        ``{"blocked": ["deploy"]}``. ``None`` for a handler called as it is.
    """

    name: str
    handler: str
    factory_params: Mapping[str, Any] | None = None


# What a due occurrence can do while the task's previous run is still going.
ScheduledTaskOverlapMode = Literal["allow", "skip", "queue"]
SCHEDULED_TASK_OVERLAP_MODES: tuple[str, ...] = get_args(ScheduledTaskOverlapMode)


class ScheduledRunLogContext(BaseModel):
    """Occurrence identity retained with a saved prompt across replica changes."""

    model_config = ConfigDict(frozen=True)

    task_id: str
    run_id: str
    task_workspace_id: int
    scheduled_at: int
    trigger_key: str | None = None
    target: str
    session_mode: str


@dataclass
class ScheduledTask:
    """
    A scheduled task persisted in the ``scheduled_tasks`` table.

    A task runs on a recurring ``rrule``, or on events when it has a
    ``trigger_config``. An event-triggered task keeps a rule too: servers that
    read ``trigger_config`` skip its occurrences, and older ones still run them.

    :param id: Primary key from the store's allocator; by default a bare 32-char hex UUID.
    :param workspace_id: Tenant partition key that owns this row.
    :param name: Human-readable task name, e.g. ``"nightly triage"``.
    :param prompt: The instruction dispatched to the agent on each firing.
    :param rrule: The required RFC 5545 recurrence rule for the recurring
        trigger, e.g. ``"FREQ=DAILY;BYHOUR=9;BYMINUTE=0"``. Evaluated in
        ``timezone``.
    :param user_id: User the spawned session's ``LEVEL_OWNER`` grant is
        written for, e.g. ``"alice@example.com"``. ``None`` in single-user mode.
    :param agent_id: The agent bound to this task, e.g. ``"ag_..."``.
    :param timezone: IANA timezone the trigger is evaluated in,
        e.g. ``"America/Los_Angeles"``.
    :param created_at: Unix epoch seconds at row creation.
    :param model_override: Per-task LLM model override, e.g.
        ``"claude-opus-4-7"``. ``None`` means use the agent default.
    :param reasoning_effort: Per-task reasoning-effort hint, e.g. ``"high"``.
        ``None`` means use the agent default.
    :param permission_mode: Harness-specific permission or execution mode.
        The fire path translates it into that harness's launch options.
        ``None`` means use the agent's configured default.
    :param mcp_services: MCP services every fired session starts with, as the
        deployment's service names, e.g. ``("github", "linear")``. The server's
        session MCP selection turns them into session labels at fire time.
        Empty means fired sessions get no MCP selection.
    :param max_cost_usd: Optional per-firing cost budget in USD. When set, the
        fire path attaches a ``cost_budget`` policy to each spawned session that
        blocks all models once cumulative spend reaches this limit. ``None``
        means no per-firing cost cap (the session runs unconstrained unless the
        agent spec or server-wide defaults impose one).
    :param policies: Policies every session a run starts is given before its
        prompt is sent, and a continued session is given again on each run. A
        session one of them launches with ``sys_session_create`` is given them
        too, and sub-agents inherit them. Empty means none.
    :param notifications: Whether the sessions its runs start, and the sessions
        those runs launch, notify ``user_id``. ``False`` starts them muted;
        sessions already started keep their own mute.
    :param max_retries: How many times a run whose startup failed before its
        prompt reached the agent is started again, e.g. ``3``. ``0`` (the
        default) never retries.
    :param overlap_mode: What a due occurrence does while the task's previous
        run is still going: ``"allow"`` (default) starts it anyway, ``"skip"``
        records it as a skipped run, and ``"queue"`` starts it once the previous
        run finishes, keeping at most one queued.
    :param session_mode: ``"new"`` (default) starts a new session per firing;
        ``"continue"`` sends each firing's prompt into ``session_id``.
    :param session_id: The session a ``"continue"`` task sends its prompt to.
        ``None`` until its first firing creates one, unless the owner picked an
        existing session.
    :param source_session_id: The session each firing copies. Every run starts a
        new session that begins with that session's history. ``None`` for a
        task whose runs start empty.
    :param workflow_id: The saved workflow every run starts as a run of, e.g.
        ``"0123456789abcdef0123456789abcdef"``. ``prompt`` holds the message that
        runs it. ``None`` for a task saved without one, whose prompt may still
        run a workflow in the form older servers wrote (see
        :func:`~omnigent.server.scheduled.workflow_automations.task_workflow_id`).
    :param workspace: Connected-host directory or managed-sandbox repository URL.
        ``None`` uses the execution target's default workspace.
    :param base_branch: Create a random worktree from this ref for each new
        session. ``None`` runs in the selected workspace; ``"HEAD"`` opts in.
    :param execution_target: ``"connected_host"`` for a pinned host, or
        ``"managed_sandbox"`` for a fresh sandbox per occurrence.
    :param host_id: Specific connected host to run on. ``None`` only for legacy
        or invalid rows.
    :param state: Lifecycle state — one of ``"active"``, ``"paused"``,
        ``"deleted"``, or ``"completed"`` once a schedule has no remaining
        occurrences. Defaults to ``"active"``.
    :param last_run_at: Unix epoch seconds of the most recent firing, or
        ``None`` if it has never fired.
    :param last_run_conversation_id: Conversation used by the most recent
        firing, or ``None``.
    :param updated_at: Unix epoch seconds of the last write, or ``None`` if the
        row has never been updated.
    :param trigger_config: The event trigger, e.g. ``{"provider": "omnigent",
        "events": ["turn.completed"]}``, or ``None`` for a scheduled task. Each
        provider validates its own shape.
    :param kind: ``"automation"``, ``"reminder"`` for a one-time message an
        agent set for its own session, or ``"timer"`` for a wake an agent set with
        ``sys_timer_set``. Clients list both apart from automations, and only a
        timer is scheduled and fired differently.
    :param owner_team: The team that owns the task, e.g. ``"platform"``, while ``user_id``
        stays the person who created it. Set only when the task is created. ``None`` for a
        personal task and for every task saved before the field existed.
    """

    id: str
    name: str
    prompt: str
    rrule: str
    user_id: str | None
    agent_id: str
    timezone: str
    created_at: int
    workspace_id: int = 0
    model_override: str | None = None
    reasoning_effort: str | None = None
    permission_mode: str | None = None
    mcp_services: tuple[str, ...] = ()
    max_cost_usd: float | None = None
    policies: tuple[ScheduledTaskPolicy, ...] = ()
    notifications: bool = True
    max_retries: int = 0
    overlap_mode: str = "allow"
    session_mode: str = "new"
    kind: str = "automation"
    session_id: str | None = None
    source_session_id: str | None = None
    workflow_id: str | None = None
    workspace: str | None = None
    base_branch: str | None = None
    execution_target: str = "connected_host"
    host_id: str | None = None
    state: str = "active"
    last_run_at: int | None = None
    last_run_conversation_id: str | None = None
    updated_at: int | None = None
    account_generation: str | None = None
    next_run_at: int | None = None
    project_id: str | None = None
    delegation_ref: str | None = None
    trigger_config: dict[str, Any] | None = None
    webhook_id: str | None = field(default=None, compare=False, repr=False)
    owner_team: str | None = None

    @property
    def continues_session(self) -> bool:
        """Whether the next firing sends its prompt into an existing session."""
        return self.session_mode == "continue" and self.session_id is not None


@dataclass
class ScheduledTaskRun:
    """
    A single firing of a scheduled task, persisted in the ``scheduled_task_runs``
    table.

    :param id: UUID primary key (bare 32-char hex string, no dashes).
    :param scheduled_task_id: The ID of the task this run belongs to; by default a
        bare 32-char hex UUID.
    :param status: Lifecycle state — one of ``"scheduled"``, ``"starting"``, ``"running"``,
        ``"succeeded"``, ``"failed"``, ``"skipped"``.
    :param scheduled_at: Unix epoch seconds. Persistent dispatch records the
        occurrence's scheduled time; legacy timers record when the fire worker
        began handling the firing, before dispatch.
    :param conversation_id: Conversation created by this firing, or ``None``
        before dispatch / after the conversation is deleted.
    :param fired_at: Unix epoch seconds dispatch began, or ``None``.
    :param finished_at: Unix epoch seconds the run reached a terminal state,
        or ``None``.
    :param error: Failure detail when ``status == "failed"``; ``None`` otherwise.
    :param error_code: Short failure classification (e.g. ``"timeout"``,
        ``"rate_limited"``) for future retry logic; ``None`` unless
        ``status == "failed"``.
    :param prompt_dispatch: ``"not_started"`` from the claim until the run's
        prompt is about to leave its executor, then ``"started"``. ``None`` on a
        run that was never claimed, or was claimed by a release that doesn't
        record it.
    :param follows_hand_back: Set by a timer's claim when its previous firing was handed
        back to another route (``timer_host_moved``), or deferred after one; never stored.
    :param paused_task: Set when recording this run's failure also paused its task; never stored.
    """

    id: str
    scheduled_task_id: str
    status: str
    scheduled_at: int
    conversation_id: str | None = None
    fired_at: int | None = None
    finished_at: int | None = None
    error: str | None = None
    error_code: str | None = None
    workspace_id: int = 0
    trigger_key: str | None = None
    host_id: str | None = None
    lease_expires_at: int | None = None
    prompt_dispatch: str | None = None
    follows_hand_back: bool = field(default=False, compare=False)
    paused_task: bool = field(default=False, compare=False)


# The error codes a run gets when its agent reports it blocked or failed.
AGENT_REPORTED_ERROR_CODES: dict[str, str] = {
    "blocked": "agent_reported_blocked",
    "failed": "agent_reported_failed",
}
# Fits a 256-character label value after the run id and outcome.
AGENT_REPORTED_REASON_MAX_CHARS = 200


def encode_agent_reported_outcome(run_id: str, outcome: str, reason: str) -> str:
    """The label value for a run's reported outcome, e.g. ``"<run id> blocked <reason>"``."""
    return f"{run_id} {outcome} {reason}"


def agent_reported_failure(value: str | None, run_id: str) -> tuple[str, str] | None:
    """The ``(error_code, reason)`` a label value reports for *run_id*, if any."""
    parts = (value or "").split(" ", 2)
    if len(parts) != 3 or parts[0] != run_id or parts[1] not in AGENT_REPORTED_ERROR_CODES:
        return None
    reason = parts[2]
    if (
        not reason.strip()
        or len(reason) > AGENT_REPORTED_REASON_MAX_CHARS
        or "\r" in reason
        or "\n" in reason
    ):
        return None
    return AGENT_REPORTED_ERROR_CODES[parts[1]], reason
