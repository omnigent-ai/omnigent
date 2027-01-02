"""REST CRUD for scheduled tasks (``/v1/scheduled-tasks``).

A scheduled task is a saved instruction that fires an agent session on a
recurring RRULE schedule. These endpoints let a client create, list, read,
update, and delete tasks; the live :class:`ScheduledTaskScheduler` is kept in
sync on every mutation so a change takes effect without a restart.

Ownership mirrors hosts: tasks are scoped to the calling user (``"local"`` when
auth is disabled). People an automation is shared with can also read it, its runs
and their steps; every change stays with its owner. The RRULE is validated on
create/update with :func:`validate_rrule` — an invalid rule (bad syntax,
never-fires, fires-once, or below the minimum-interval floor) is a 400. With the
database scheduler and the ``one_time_automations`` release feature, an explicit
``COUNT=1`` is accepted as a one-time schedule such as a reminder.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import time
import uuid
import weakref
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from datetime import UTC, datetime
from typing import Annotated, Any, Literal, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from omnigent.automation_permissions import (
    APPROVAL_SKIP_ERROR,
    AutomationDecisionInput,
    automation_target,
    is_plain_automation_pause,
    resolve_automation_input,
)
from omnigent.db.account_authority import account_generation, current_account_user
from omnigent.entities import Agent, Conversation, Project, ScheduledTask, ScheduledTaskRun
from omnigent.entities.scheduled_task import (
    AGENT_REPORTED_REASON_MAX_CHARS,
    DEFAULT_SCHEDULED_TASK_RETRIES,
    MAX_SCHEDULED_TASK_POLICIES,
    MAX_SCHEDULED_TASK_RETRIES,
    SCHEDULED_TASK_POLICY_NAME_MAX_CHARS,
    ScheduledTaskOverlapMode,
    ScheduledTaskPolicy,
    encode_agent_reported_outcome,
)
from omnigent.entities.workflow import Workflow
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.managed_tasks import (
    manager_mutation_guard,
    manager_ownership_policy,
    request_managed_tasks,
)
from omnigent.inner._subprocess_lifecycle import await_cleanup_task, await_joined
from omnigent.native.permission_modes import APPROVAL_SKIPPING_PERMISSION_MODES
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.runtime import pending_elicitations
from omnigent.runtime.telemetry import telemetry_guarded
from omnigent.server.agent_session_scope import (
    AUTOMATION_SOURCE_LABEL_KEYS,
    SESSION_SCOPE_LABEL_KEYS,
    AgentSource,
    agent_scope_enabled,
    require_automation_scope,
    require_session_scope,
)
from omnigent.server.auth import LEVEL_EDIT, LEVEL_OWNER, RESERVED_USER_LOCAL, AuthProvider
from omnigent.server.bundles import agent_for_user
from omnigent.server.feature_flags import DeploymentGate, Feature, deployment_gate_enabled
from omnigent.server.managed_hosts import parse_repo_workspace
from omnigent.server.proactive_agent import (
    PROACTIVE_AGENT_IDS,
    is_proactive_task,
    reject_proactive_agent_id,
)
from omnigent.server.project_session_cleanup import (
    project_fence_options,
)
from omnigent.server.routes._agent_origin import require_agent_origin, resolve_agent_origin
from omnigent.server.routes._auth_helpers import require_access_and_level, require_user
from omnigent.server.routes._host_launch import resolve_host_owner
from omnigent.server.routes._request_host_check import check_request_host
from omnigent.server.routes._session_create_validation import (
    validate_existing_host_workspace,
    validate_session_agent,
    validate_session_model_metadata,
)
from omnigent.server.routes._sessions.helpers import (
    SessionLiveness,
    _read_state_entry,
    _session_status_from_cache,
)
from omnigent.server.routes._sessions.orchestration import _list_status_with_starting
from omnigent.server.routes.scheduled_task_permissions import (
    ScheduledTaskViewerRole,
    agent_shared_target_guard,
    display_names_or_ids,
    owns_scheduled_task,
    project_automation_read_allowed,
    readable_automation_project,
    register_scheduled_task_permissions_routes,
    request_from_agent,
    require_agent_keeps_shared_target,
    scheduled_task_shareable,
    scheduled_task_sharing_supported,
    scheduled_task_viewer_role,
    without_legacy_sandbox_workspace,
)
from omnigent.server.routes.session_policies import require_registered_policy_handler
from omnigent.server.scheduled import session_triggers, webhooks
from omnigent.server.scheduled.harness_settings import (
    owned_project_continuation,
    owned_task_update_allowed,
    role_source_launch_options,
    scheduled_agent_harness,
    validate_scheduled_permission_mode,
    validate_scheduled_permission_support,
)
from omnigent.server.scheduled.rrule import (
    RRuleSearchError,
    RRuleValidationError,
    is_one_time_rule,
    validate_rrule,
)
from omnigent.server.scheduled.run_reconciler import force_fail_stale_runs
from omnigent.server.scheduled.run_sharing import delete_task_grants
from omnigent.server.scheduled.run_stats import (
    DEFAULT_RUN_STATS_DAYS,
    MAX_RUN_STATS_DAYS,
    MAX_RUN_STATS_RUNS,
    daily_run_counts,
    run_stats_days,
)
from omnigent.server.scheduled.schedule import (
    LOOP_MAX_INTERVAL_SECONDS,
    LOOP_TIMER_NAME,
    continued_sandbox_host_id,
    continued_task_sandbox_host_id,
    encode_event_trigger,
    fits_reminder,
    is_trigger_automation,
    is_trigger_prompt,
    joins_session_sandbox,
    occurrence_host_id,
    reserves_event_trigger_header,
    retry_attempt,
    timer_origin,
    timer_rule,
)
from omnigent.server.scheduled.session_triggers import (
    EVENT_TRIGGER_RULE,
    SESSION_TRIGGER_PROVIDER,
    UNMUTABLE_EVENTS,
    OmnigentEventType,
    SessionTriggerConfig,
    apply_trigger_subscription_update,
    parse_session_trigger,
    widened_conditions,
)
from omnigent.server.scheduled.task_policies import (
    COST_BUDGET_POLICY_NAME,
    keep_task_policies_on_session,
)
from omnigent.server.scheduled.telemetry import log_task_created
from omnigent.server.scheduled.workflow_automations import (
    CONTINUED_SESSION_MESSAGE,
    is_bare_saved_workflow_run,
    normalize_workflow_details,
    saved_workflow_id,
    saved_workflow_run,
    saved_workflow_run_message,
    skill_prefix,
    task_workflow_id,
    workflow_session_reuse_error,
    workflow_skill_prefix,
)
from omnigent.server.schemas import _DOTTED_PATH_RE
from omnigent.server.session_mcp_selection import (
    MAX_SESSION_MCP_SERVICES,
    SessionMcpSelection,
    mcp_selection_for,
    run_sandbox,
    session_mcp_services,
)
from omnigent.server.workflows import require_workflows
from omnigent.stores import AgentStore, ConversationStore, PermissionStore
from omnigent.stores.artifact_store import ArtifactStore
from omnigent.stores.conversation_store import (
    LOOP_TIMER_LABEL_KEY,
    LOOP_TIMER_SUPERSEDED_LABEL_KEY,
    PROJECT_IDENTITY_LABEL_KEY,
    SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY,
    SCHEDULED_TASK_OUTCOME_LABEL_KEY,
    SCHEDULED_TASK_POLICIES_LABEL_KEY,
    SCHEDULED_TASK_RUN_LABEL_KEY,
    LoopSessionSupersededError,
)
from omnigent.stores.permission_store import MAX_SHARED_SCHEDULED_TASKS_PAGE_SIZE
from omnigent.stores.policy_store import PolicyStore
from omnigent.stores.project_store import ProjectStore, factory_config_enabled
from omnigent.stores.scheduled_task_store import (
    MAX_TRIGGER_CONFIG_CHARS,
    AutomationFailure,
    LatestRunSummary,
    ScheduledTaskFirstRunMismatchError,
    ScheduledTaskStore,
    encode_mcp_services,
    encode_task_policies,
)
from omnigent.tools.browser_agent_tools import (
    BROWSER_AGENT_TOOLS_CREATION_LABEL_KEYS,
    browser_agent_tools_creation_labels,
)
from omnigent.tools.builtins.timer import (
    resolve_durable_timer_min_seconds,
    validate_timer_set_args,
)
from omnigent.util.session_lifecycle import is_session_closed
from omnigent.util.uuid import normalize_uuid

_logger = logging.getLogger(__name__)

_AGENT_READ_PROJECT_LIMIT = 100
_AGENT_READ_LOOKUP_TIMEOUT_SECONDS = 2.0


@telemetry_guarded
def _count_agent_read_fallback(outcome: str) -> None:
    from opentelemetry import metrics

    metrics.get_meter("omnigent.server").create_counter(
        "omnigent.scheduled_tasks.agent_read_fallbacks",
        description="Scheduled task reads without a verified source, by scope outcome.",
    ).add(1, {"outcome": outcome})


# Execution targets a task may run on. ``connected_host`` pins/resolves the
# owner's own machine; ``managed_sandbox`` provisions a FRESH server-managed
# sandbox per fire, using the server's normal sandbox lifecycle.
_VALID_EXECUTION_TARGETS = frozenset({"connected_host", "managed_sandbox"})
_MANAGED_SANDBOX_WITH_HOST_MSG = (
    "a managed_sandbox task runs in a fresh sandbox each fire; do not set host_id"
)
_SESSION_ID_WITHOUT_CONTINUE_MSG = "session_id requires session_mode 'continue'"
_SOURCE_SESSION_CONTINUE_MSG = (
    "an automation with source_session_id starts each run in a new session; "
    "session_mode must be 'new'"
)
_PROMPT_OR_WORKFLOW_MSG = "prompt is required unless workflow_id names a saved workflow to run"
_DETAILS_WITHOUT_WORKFLOW_MSG = "workflow_details needs a saved workflow; send workflow_id"
_PROMPT_WITH_WORKFLOW_MSG = (
    "with workflow_id or workflow_details, leave out prompt, or on an update resend it "
    "unchanged: the server writes the message that runs the workflow, and "
    "workflow_details carries this run's specifics"
)
# Only an explicit workflow_id null detaches a workflow, so a reworded prompt can't.
_WORKFLOW_PROMPT_OWNED_MSG = (
    "this automation runs a saved workflow, so the server writes its prompt: change the "
    "run's specifics with workflow_details, or send workflow_id null with a new prompt to "
    "stop running the workflow"
)
_WORKFLOW_CHANGED_MSG = "The automation's prompt or saved workflow changed. Reload and try again."
_WORKFLOW_PROMPT_WRAPPED_MSG = (
    "this automation's prompt runs its saved workflow inside other text, so the server "
    "can't rewrite its specifics: send the whole prompt as it should run, or send "
    "workflow_id null with a new prompt"
)
_STOP_WORKFLOW_NEEDS_PROMPT_MSG = (
    "workflow_id null stops running the saved workflow, so it needs a new prompt that runs none"
)
# A continued session cannot follow a change to these, so the next run starts a new one.
_SESSION_BOUND_FIELDS = frozenset(
    {"agent_id", "host_id", "workspace", "base_branch", "execution_target", "mcp_services"}
)
# Where a task runs. An update that changes one moves a reminder off its session's sandbox.
_PLACEMENT_FIELDS = frozenset({"execution_target", "host_id", "workspace", "base_branch"})
_UNKEYED_SANDBOX_REMINDER_MSG = (
    "Reminders can't be set in this session on this server: its sandbox doesn't route by "
    "its own host, so a reminder's run couldn't reach it."
)
_SESSION_SANDBOX_REMINDER_MSG = (
    "This reminder runs in its session's sandbox, so it must stay a one-time reminder "
    "for that session: an automation can't continue a session in a sandbox it didn't "
    "start. Create an automation instead."
)


class ScheduledRunOutcomeRequest(BaseModel):
    """A scheduled run's agent reporting the run as blocked or failed."""

    model_config = ConfigDict(extra="forbid")

    outcome: Literal["blocked", "failed"]
    reason: Annotated[
        str,
        Field(
            min_length=1,
            max_length=AGENT_REPORTED_REASON_MAX_CHARS,
            pattern=r"^[^\r\n]*\S[^\r\n]*$",
        ),
    ]


class AutomationFailurePage(BaseModel):
    """Failures from one bounded page of owned automations."""

    data: list[AutomationFailure]
    next_cursor: str | None


class ScheduledTaskRunStatsDay(BaseModel):
    """How many of a scheduled task's runs were scheduled on one day, by outcome."""

    date: str = Field(description="The day, as an ISO date in the response's timezone")
    succeeded: int
    failed: int
    skipped: int
    in_progress: int = Field(description="Runs that are queued, starting or running")


class ScheduledTaskRunStats(BaseModel):
    """A scheduled task's runs per day over a range of days ending today."""

    timezone: str = Field(description="The IANA timezone the days are in")
    days: list[ScheduledTaskRunStatsDay] = Field(
        description="One entry per day, oldest first, including days without runs"
    )
    truncated: bool = Field(
        description=(
            "Whether the range holds more runs than one read counts. The days then "
            "start at the oldest run counted, and that day is counted in part"
        )
    )


class ScheduledTaskPolicyInput(BaseModel):
    """One policy a task gives the sessions its runs start."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=SCHEDULED_TASK_POLICY_NAME_MAX_CHARS)
    # The dotted path of a handler in ``GET /v1/policy-registry``.
    handler: str = Field(pattern=_DOTTED_PATH_RE, max_length=512)
    # Arguments for a handler that is a factory; left out for one called as it is.
    factory_params: dict[str, Any] | None = None


# 9999-12-31T23:59:59Z, the last second ``datetime`` can format.
_MAX_FIRST_RUN_AT = 253402300799
_RESERVED_PROMPT_MSG = (
    "prompt can't start with '<!-- omnigent-event-trigger'; that line is reserved for "
    "trigger_config"
)
_RRULE_OR_TRIGGER_MSG = "An automation needs an rrule (a schedule) or a trigger_config (events)"
_TRIGGER_WITH_RRULE_MSG = (
    "An event-triggered automation takes no rrule; the server keeps its own rule for "
    "servers that cannot read the trigger"
)


class CreateScheduledTaskRequest(BaseModel):
    """Body for ``POST /v1/scheduled-tasks``."""

    model_config = ConfigDict(extra="forbid")

    name: str
    # The message every run sends. Left out with ``workflow_id``, whose run message the
    # server writes.
    prompt: str | None = None
    # A schedule. Left out with ``trigger_config``, for which the server sets a rule
    # that servers without event triggers run instead.
    rrule: str | None = None
    # An event trigger, e.g. {"provider": "omnigent", "events": ["turn.completed"]}.
    trigger_config: dict[str, Any] | None = None
    agent_id: str
    # Only explicit null opts into the owner's recorded zone; omission stays UTC.
    timezone: str | None = "UTC"
    model_override: str | None = None
    reasoning_effort: str | None = None
    # Native-harness permission or execution mode; validated against the agent.
    permission_mode: str | None = None
    # MCP services every session the task creates starts with, as the
    # deployment's service names; validated against the owner's connections.
    mcp_services: list[str] = Field(default_factory=list, max_length=MAX_SESSION_MCP_SERVICES)
    max_cost_usd: float | None = Field(default=None, gt=0)
    # Policies every session a run starts is given before its prompt is sent. Any
    # needs ``scheduled_task_policies`` in ``/v1/info``.
    policies: list[ScheduledTaskPolicyInput] = Field(
        default_factory=list, max_length=MAX_SCHEDULED_TASK_POLICIES
    )
    # False mutes, for the owner, the sessions its runs start and any sessions those launch.
    notifications: bool = True
    # Retries of a run whose startup failed before its prompt reached the agent. Above 0
    # needs retry support; left out, ``_new_task_max_retries`` picks the default.
    max_retries: int | None = Field(default=None, ge=0, le=MAX_SCHEDULED_TASK_RETRIES)
    # What a due occurrence does while the previous run is still going; a mode must
    # be in ``scheduled_task_overlap_modes`` in ``/v1/info``.
    overlap_mode: ScheduledTaskOverlapMode = "allow"
    # "continue" sends every run's prompt into one session: ``session_id`` when
    # given, else the session the first run creates. A prompt that runs a saved
    # workflow needs "new" (see ``workflow_session_reuse_error``).
    session_mode: Literal["new", "continue"] = "new"
    session_id: str | None = Field(default=None, min_length=1)
    # Unpinned connected-host tasks resolve an online host and its home at fire time.
    # Omission or null selects the default; empty strings are invalid.
    workspace: str | None = Field(default=None, min_length=1)
    base_branch: str | None = Field(default=None, min_length=1, max_length=255)
    host_id: str | None = Field(default=None, min_length=1)
    # ``managed_sandbox`` runs the task in a fresh server-provisioned sandbox
    # (no host_id, optional repository URL); default keeps connected-host behavior.
    execution_target: str = "connected_host"
    # One of the caller's projects to file fired sessions into.
    project_id: str | None = None
    # A session the caller owns. Create copies it, and every run starts a new
    # session from that copy; responses carry the copy's id here.
    source_session_id: str | None = Field(default=None, min_length=1)
    # Expected first-run epoch; reject the create if the schedule resolves differently.
    first_run_at: int | None = Field(default=None, gt=0, le=_MAX_FIRST_RUN_AT)
    # "reminder" marks a one-time message into session_id, which clients can list
    # apart from automations.
    kind: Literal["automation", "reminder"] = "automation"
    # A saved workflow every run starts as a run of, in a new session each time.
    workflow_id: str | None = Field(default=None, min_length=1)
    # This run's specifics, sent after the workflow's run request; only with workflow_id.
    workflow_details: str | None = None

    @model_validator(mode="after")
    def _validate_create(self) -> CreateScheduledTaskRequest:
        if self.prompt is not None and reserves_event_trigger_header(self.prompt):
            raise ValueError(_RESERVED_PROMPT_MSG)
        if self.trigger_config is not None:
            if self.rrule is not None and self.rrule != EVENT_TRIGGER_RULE:
                raise ValueError(_TRIGGER_WITH_RRULE_MSG)
            if self.first_run_at is not None or self.kind != "automation":
                raise ValueError("An event-triggered automation has no first run or kind")
            self.rrule = EVENT_TRIGGER_RULE
        elif self.rrule is None:
            raise ValueError(_RRULE_OR_TRIGGER_MSG)
        if self.workflow_id is None:
            if self.prompt is None:
                raise ValueError(_PROMPT_OR_WORKFLOW_MSG)
            if self.workflow_details is not None:
                raise ValueError(_DETAILS_WITHOUT_WORKFLOW_MSG)
        elif self.prompt is not None:
            raise ValueError(_PROMPT_WITH_WORKFLOW_MSG)
        if self.execution_target not in _VALID_EXECUTION_TARGETS:
            raise ValueError("execution_target must be 'connected_host' or 'managed_sandbox'")
        if self.execution_target == "managed_sandbox" and self.host_id is not None:
            raise ValueError(_MANAGED_SANDBOX_WITH_HOST_MSG)
        if self.session_id is not None and self.session_mode != "continue":
            raise ValueError(_SESSION_ID_WITHOUT_CONTINUE_MSG)
        if self.source_session_id is not None and self.session_mode != "new":
            raise ValueError(_SOURCE_SESSION_CONTINUE_MSG)
        if self.kind == "reminder" and (
            self.session_id is None or not is_one_time_rule(self.rrule)
        ):
            raise ValueError(
                "kind 'reminder' needs a one-time (COUNT=1) rule that continues a given session_id"
            )
        _validate_worktree_target(
            self.base_branch, self.execution_target, self.host_id, self.workspace
        )
        return self


class SetDefaultTimezoneRequest(BaseModel):
    """Body for ``PUT /v1/scheduled-tasks/default-timezone``."""

    model_config = ConfigDict(extra="forbid")

    timezone: str


class UpdateScheduledTaskRequest(BaseModel):
    """Body for ``PATCH /v1/scheduled-tasks/{id}``. Unset fields are unchanged."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    prompt: str | None = None
    rrule: str | None = None
    # Switches the task to events; null switches it back to a schedule, given in ``rrule``.
    trigger_config: dict[str, Any] | None = None
    # Rebinding the agent switches the harness the task fires with. The
    # per-agent settings below do not survive the switch — see the PATCH
    # handler, which clears any the caller does not resend.
    agent_id: str | None = Field(default=None, min_length=1)
    timezone: str | None = None
    model_override: str | None = None
    reasoning_effort: str | None = None
    permission_mode: str | None = None
    # Replaces the task's MCP services; [] clears them.
    mcp_services: list[str] | None = Field(default=None, max_length=MAX_SESSION_MCP_SERVICES)
    max_cost_usd: float | None = Field(default=None, gt=0)  # null clears the cap
    # Replaces the task's policies; [] clears them.
    policies: list[ScheduledTaskPolicyInput] | None = Field(
        default=None, max_length=MAX_SCHEDULED_TASK_POLICIES
    )
    # Applies to sessions started afterward; existing sessions keep their mute.
    notifications: bool | None = None
    max_retries: int | None = Field(default=None, ge=0, le=MAX_SCHEDULED_TASK_RETRIES)
    overlap_mode: ScheduledTaskOverlapMode | None = None
    session_mode: Literal["new", "continue"] | None = None
    # Null makes a continue-mode task's next run start a new session.
    session_id: str | None = Field(default=None, min_length=1)
    workspace: str | None = Field(default=None, min_length=1)
    base_branch: str | None = Field(default=None, min_length=1, max_length=255)
    host_id: str | None = Field(default=None, min_length=1)
    execution_target: str | None = Field(default=None, min_length=1)
    state: str | None = None
    project_id: str | None = None  # null unfiles future runs
    # Runs this saved workflow from now on; the server writes the prompt. Null stops
    # running it and needs a new ``prompt``.
    workflow_id: str | None = Field(default=None, min_length=1)
    # The run's specifics for the task's saved workflow; null clears them.
    workflow_details: str | None = None

    @model_validator(mode="after")
    def _validate_patch(self) -> UpdateScheduledTaskRequest:
        """Keep the public update surface to active/paused connected-host runs."""
        if self.state is not None and self.state not in {"active", "paused"}:
            raise ValueError("state must be 'active' or 'paused'; use DELETE to delete a task")
        if "host_id" in self.model_fields_set and self.host_id is None:
            raise ValueError("host_id cannot be null")
        if self.execution_target is not None and self.execution_target not in (
            _VALID_EXECUTION_TARGETS
        ):
            raise ValueError("execution_target must be 'connected_host' or 'managed_sandbox'")
        if self.execution_target == "managed_sandbox" and "host_id" in self.model_fields_set:
            raise ValueError(_MANAGED_SANDBOX_WITH_HOST_MSG)
        if "agent_id" in self.model_fields_set and self.agent_id is None:
            raise ValueError("agent_id cannot be null")
        if self.prompt is not None and reserves_event_trigger_header(self.prompt):
            raise ValueError(_RESERVED_PROMPT_MSG)
        return self


# Tries to merge a subscription update before a run of concurrent edits is a conflict.
_SUBSCRIPTION_UPDATE_ATTEMPTS = 3


_SubscriptionId = Annotated[str, Field(min_length=1, max_length=64)]


class UpdateTriggerSubscriptionRequest(BaseModel):
    """Body for ``PATCH /v1/scheduled-tasks/{id}/trigger-subscription``.

    Updates only the filter and mute conditions of an ``omnigent`` event
    trigger. Prompt, permission mode, execution target, schedule, state, and
    ``include_own_sessions`` cannot be changed through this endpoint.
    """

    model_config = ConfigDict(extra="forbid")

    # Inputs are bounded here, before the merge iterates them: the trigger's own limits
    # apply only to the merged result, which duplicates in the input could keep small.
    events: list[OmnigentEventType] | None = Field(default=None, max_length=64)
    agent_ids: list[_SubscriptionId] | None = Field(default=None, max_length=64)
    project_ids: list[_SubscriptionId] | None = Field(default=None, max_length=64)
    session_ids: list[_SubscriptionId] | None = Field(default=None, max_length=128)
    created_by_session_id: str | None = None
    labels: dict[str, str] | None = Field(default=None, max_length=16)
    title_contains: str | None = None
    muted_session_ids: list[_SubscriptionId] | None = Field(default=None, max_length=256)
    mute_session_ids: list[_SubscriptionId] | None = Field(default=None, max_length=256)
    unmute_session_ids: list[_SubscriptionId] | None = Field(default=None, max_length=256)

    @model_validator(mode="after")
    def _validate_subscription_patch(self) -> UpdateTriggerSubscriptionRequest:
        if not self.model_fields_set:
            raise ValueError("Provide at least one subscription or mute field to update")
        if "muted_session_ids" in self.model_fields_set and (
            "mute_session_ids" in self.model_fields_set
            or "unmute_session_ids" in self.model_fields_set
        ):
            raise ValueError(
                "Pass either muted_session_ids or mute_session_ids/unmute_session_ids, not both"
            )
        return self


def retries_supported(request: Request) -> bool:
    """Whether tasks may save ``max_retries`` above 0.

    Gated by the ``automation_retries`` release feature, because an older database
    scheduler polling the same database starts a waiting retry even once the
    task's next occurrence is due.
    """
    return bool(getattr(request.app.state, "automation_retries_enabled", False))


def _require_retry_support(request: Request, max_retries: int) -> None:
    if max_retries > 0 and not retries_supported(request):
        raise OmnigentError(
            "max_retries needs automation retries, which this server does not enable",
            code=ErrorCode.INVALID_INPUT,
        )


def _new_task_max_retries(request: Request, body: CreateScheduledTaskRequest) -> int:
    """The retries a new task gets: the request's, or the default for one that leaves them out."""
    if body.max_retries is None:
        # A trigger polls again within minutes, and a reminder is completed without a retry.
        polls = body.session_mode == "continue" and is_trigger_prompt(body.prompt or "")
        retried = body.kind == "automation" and not polls and retries_supported(request)
        return DEFAULT_SCHEDULED_TASK_RETRIES if retried else 0
    _require_retry_support(request, body.max_retries)
    return body.max_retries


def overlap_modes_supported(request: Request) -> bool:
    """Whether tasks may save an ``overlap_mode`` other than ``allow``.

    Gated by the ``automation_overlap_mode`` release feature, because an older
    database scheduler polling the same database would start every occurrence.
    """
    return bool(getattr(request.app.state, "automation_overlap_mode_enabled", False))


def queue_mode_supported(request: Request) -> bool:
    """Whether tasks may save the ``queue`` mode.

    Gated by the ``automation_overlap_queue`` release feature as well, because a
    database scheduler from before queuing would start a queued run at once.
    """
    return bool(getattr(request.app.state, "automation_overlap_queue_enabled", False))


def _require_overlap_mode_support(request: Request, overlap_mode: str) -> None:
    if overlap_mode != "allow" and not overlap_modes_supported(request):
        raise OmnigentError(
            "overlap_mode needs automation overlap modes, which this server does not enable",
            code=ErrorCode.INVALID_INPUT,
        )
    if overlap_mode == "queue" and not queue_mode_supported(request):
        raise OmnigentError(
            "overlap_mode 'queue' needs automation overlap queuing, which this server "
            "does not enable",
            code=ErrorCode.INVALID_INPUT,
        )


def policies_supported(request: Request) -> bool:
    """Whether tasks may save policies.

    Gated by the ``automation_policies`` release feature, read on each request,
    because an older scheduler sharing the database starts a run's session
    without them.
    """
    flags = getattr(request.app.state, "feature_flags", None)
    return flags is not None and flags.enabled(Feature.AUTOMATION_POLICIES)


def _validate_worktree_target(
    base_branch: str | None, execution_target: str, host_id: str | None, workspace: str | None
) -> None:
    if base_branch is not None and (
        execution_target != "connected_host" or host_id is None or workspace is None
    ):
        raise ValueError("random worktree requires a connected host and repository workspace")


def _next_run_at(task: ScheduledTask, request: Request) -> str | None:
    if getattr(request.app.state, "scheduled_task_dispatch_enabled", False):
        return (
            datetime.fromtimestamp(task.next_run_at, UTC).isoformat()
            if task.next_run_at is not None
            else None
        )
    scheduler = getattr(request.app.state, "scheduled_task_scheduler", None)
    return scheduler.next_run_at(task.id) if scheduler is not None else None


def _task_workflow(task: ScheduledTask) -> tuple[str | None, str | None]:
    """The saved workflow *task*'s runs start as runs of, and the specifics they carry.

    :returns: ``(workflow_id, details)``, or ``(None, None)`` for a task without one.
    """
    run = saved_workflow_run(task.prompt)
    return (None, None) if run is None else (run.workflow_id, run.details)


def _hides_trigger_rrule(request: Request) -> bool:
    """Whether trigger automations' rules are withheld from responses.

    With automations v2 the server decides when a trigger polls; the legacy timers
    poll it on its saved rule, so they return it.
    """
    return getattr(request.app.state, "scheduled_task_dispatch_enabled", False)


async def _encoded_task_list(build: Callable[[], dict[str, Any]]) -> JSONResponse:
    """Build and encode a list of tasks in a thread.

    Each task carries its policies with their arguments, so projecting and
    serializing a page is work that grows with its content.

    :param build: Makes the response body; called in the thread.
    :returns: The encoded response.
    """
    return await asyncio.to_thread(lambda: JSONResponse(jsonable_encoder(build())))


def _to_response(
    task: ScheduledTask,
    *,
    shareable: bool,
    hide_trigger_rrule: bool,
    last_run: LatestRunSummary | None = None,
    next_run_at: str | None = None,
    viewer_role: ScheduledTaskViewerRole = "owner",
    owner_display_name: str | None = None,
    managed_by: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Serialize a :class:`ScheduledTask` to a JSON-safe dict.

    :param shareable: Whether the automation itself can be shared, from
        :func:`scheduled_task_shareable`.
    :param hide_trigger_rrule: Send a trigger automation's ``rrule`` as ``None``, from
        :func:`_hides_trigger_rrule`.
    :param last_run: The task's most recent run, or ``None`` when it has never run. Its
        status (``succeeded`` / ``failed`` / ``skipped`` / ``running`` / ``scheduled``)
        and error code are surfaced so the Tasks list can render a completion badge
        without an extra per-row ``/runs`` fetch.
    :param next_run_at: ISO-8601 timestamp of the task's next scheduled fire as
        computed by the live scheduler (the server's authoritative anchor), or
        ``None`` when the task is paused / not armed. Deliberately server-sourced
        — the client must never recompute next-run (it can't match the server
        anchor for INTERVAL>1 rules).
    :param viewer_role: ``"owner"``, or ``"viewer"`` for someone it is shared with,
        who may only read it.
    :param owner_display_name: The owner's name for a viewer; ``None`` for the owner.
    """
    workflow_id, workflow_details = _task_workflow(task)
    return {
        "managed_by": managed_by,
        "id": task.id,
        "name": task.name,
        "prompt": task.prompt,
        "rrule": None if hide_trigger_rrule and is_trigger_automation(task) else task.rrule,
        "trigger_config": (
            {"provider": webhooks.PROVIDER}
            if webhooks.is_webhook(task.trigger_config)
            else task.trigger_config
        ),
        **({"webhook_id": task.webhook_id} if task.webhook_id and viewer_role == "owner" else {}),
        # JSON key preserved for API/UI stability; the DB column + entity
        # attribute are now ``user_id``.
        "owner_user_id": task.user_id,
        "agent_id": task.agent_id,
        "timezone": task.timezone,
        "created_at": task.created_at,
        "model_override": task.model_override,
        "reasoning_effort": task.reasoning_effort,
        "permission_mode": task.permission_mode,
        "mcp_services": list(task.mcp_services),
        "max_cost_usd": task.max_cost_usd,
        "policies": [
            {"name": policy.name, "handler": policy.handler}
            | (
                {}
                if policy.factory_params is None
                else {"factory_params": dict(policy.factory_params)}
            )
            for policy in task.policies
        ],
        "notifications": task.notifications,
        "max_retries": task.max_retries,
        "overlap_mode": task.overlap_mode,
        "session_mode": task.session_mode,
        "session_id": task.session_id,
        "source_session_id": task.source_session_id,
        "workflow_id": workflow_id,
        "workflow_details": workflow_details,
        "kind": task.kind,
        "workspace": task.workspace,
        "base_branch": task.base_branch,
        "host_id": task.host_id,
        "execution_target": task.execution_target,
        "project_id": task.project_id,
        "state": task.state,
        "last_run_at": task.last_run_at,
        "last_run_status": last_run.status if last_run is not None else None,
        "last_run_error_code": last_run.error_code if last_run is not None else None,
        "last_run_conversation_id": task.last_run_conversation_id,
        "next_run_at": next_run_at,
        "updated_at": task.updated_at,
        "viewer_role": viewer_role,
        "owner_display_name": owner_display_name,
        "shareable": shareable,
    }


# Bounds each run's free-text failure detail in run lists; the session transcript
# keeps the same cap for a launch failure's reason.
_RUN_ERROR_DETAIL_MAX_CHARS = 1000


def _run_to_response(
    run: ScheduledTaskRun,
    *,
    conversation_updated_at: int | None = None,
    conversation_status: str | None = None,
    viewer_last_seen: int | None = None,
    viewer_unread: bool | None = None,
    session_cost_usd: float | None = None,
    conversation_pending_approvals: int = 0,
    include_error_detail: bool = True,
) -> dict[str, Any]:
    """Serialize a :class:`ScheduledTaskRun` to a JSON-safe dict.

    ``error_code`` carries the queryable failure classification. The free-text
    ``error`` is sent as ``error_detail``, capped at
    :data:`_RUN_ERROR_DETAIL_MAX_CHARS`, so the run list can say why a run failed,
    e.g. the sandbox provider's recovery steps for a sandbox that never connected.
    Each session field defaults to its value for a run with no session.

    :param conversation_updated_at: The conversation's ``updated_at`` epoch
        seconds, or ``None`` for runs without a conversation. Embedded so the
        frontend can call ``isConversationUnseen`` with no per-row fetch.
    :param conversation_status: The session's status as ``GET /v1/sessions``
        reports it (``"idle"``, ``"running"`` or ``"failed"``; waiting and
        booting read as running), without that list's sub-agent roll-up. ``None``
        for runs without a conversation.
    :param viewer_last_seen: When the caller last saw the conversation (epoch
        seconds), or ``None`` if never or for runs without a conversation. Same
        value as ``viewer_last_seen`` in ``GET /v1/sessions``.
    :param viewer_unread: The caller's ``viewer_unread`` flag for the
        conversation (in-memory read-state explicit-unread), or ``None`` for
        runs without a conversation. Hydrates ``useUnseenConversations`` on load
        so the frontend never needs a separate session fetch.
    :param session_cost_usd: Current cumulative session cost, or ``None`` when
        unreported. Runs continuing the same session share this total.
    :param conversation_pending_approvals: Current session approval/question count.
    :param include_error_detail: ``False`` leaves ``error_detail`` null, for a caller
        who sees only the run's outcome.
    """
    return {
        "id": run.id,
        "scheduled_task_id": run.scheduled_task_id,
        "status": run.status,
        "scheduled_at": run.scheduled_at,
        "conversation_id": run.conversation_id,
        "fired_at": run.fired_at,
        "finished_at": run.finished_at,
        "error_code": run.error_code,
        # 0 for an occurrence's first try, then 1, 2, ... for its automatic retries.
        "retry_attempt": retry_attempt(run.trigger_key),
        "error_detail": (
            run.error[:_RUN_ERROR_DETAIL_MAX_CHARS] if include_error_detail and run.error else None
        ),
        "conversation_updated_at": conversation_updated_at,
        "conversation_status": conversation_status,
        "viewer_last_seen": viewer_last_seen,
        "viewer_unread": viewer_unread,
        "session_cost_usd": session_cost_usd,
        "conversation_pending_approvals": conversation_pending_approvals,
    }


def one_time_schedules_supported(request: Request) -> bool:
    """Whether creation accepts single-fire rules; see :func:`validate_rrule`.

    Also gated by the ``one_time_automations`` release feature, because an older
    database scheduler polling the same database would pause such a task.
    """
    return bool(getattr(request.app.state, "one_time_automations_enabled", False))


def _session_triggers_enabled(request: Request) -> bool:
    """Whether this server currently accepts event-triggered automations."""
    feature_flags = getattr(request.app.state, "feature_flags", None)
    if feature_flags is not None:
        return bool(
            getattr(request.app.state, "scheduled_task_dispatch_enabled", False)
            and feature_flags.enabled(Feature.SESSION_TRIGGERS)
        )
    return bool(getattr(request.app.state, "scheduled_task_session_triggers_enabled", False))


def _validate_trigger_or_400(
    request: Request,
    trigger_config: dict[str, Any],
    *,
    session_mode: str,
    execution_target: str,
) -> dict[str, Any]:
    """Validate an event trigger and return it as stored, or raise a 400."""
    if execution_target == "managed_sandbox" and session_mode == "new":
        # Schedules may start a new sandbox at most hourly; events have no such bound.
        raise OmnigentError(
            "An event-triggered automation on a managed sandbox must continue one session "
            "(session_mode 'continue').",
            code=ErrorCode.INVALID_INPUT,
        )
    if webhooks.is_webhook(trigger_config):
        if trigger_config != {"provider": webhooks.PROVIDER} or session_mode != "continue":
            raise HTTPException(400, "A webhook must continue one session without extra options")
        return trigger_config
    if not _session_triggers_enabled(request):
        raise OmnigentError(
            "Event-triggered automations are not enabled on this server "
            "(features automations_v2 and session_triggers).",
            code=ErrorCode.INVALID_INPUT,
        )
    provider = trigger_config.get("provider")
    if provider != SESSION_TRIGGER_PROVIDER:
        raise OmnigentError(
            f"Unsupported trigger provider {provider!r}; this server supports "
            f"{SESSION_TRIGGER_PROVIDER!r}.",
            code=ErrorCode.INVALID_INPUT,
        )
    try:
        config = SessionTriggerConfig.model_validate(trigger_config)
    except ValidationError as exc:
        details = "; ".join(
            f"{'.'.join(str(part) for part in error['loc']) or 'trigger_config'}: {error['msg']}"
            for error in exc.errors()
        )
        raise OmnigentError(
            f"invalid trigger_config: {details}", code=ErrorCode.INVALID_INPUT
        ) from exc
    stored = config.model_dump(exclude_none=True)
    if len(encode_event_trigger(stored)) > MAX_TRIGGER_CONFIG_CHARS:
        raise OmnigentError(
            f"trigger_config is larger than {MAX_TRIGGER_CONFIG_CHARS} characters",
            code=ErrorCode.INVALID_INPUT,
        )
    return stored


async def require_scoped_trigger_projects(request: Request, trigger: dict[str, Any]) -> None:
    """A project-scoped agent's event trigger must hear only its own projects.

    Without a project filter, a trigger hears every session and ticket its owner can
    read, which would reach past the agent's project.
    """
    scope = getattr(request.app.state, "agent_session_scope", None)
    if scope is None or not agent_scope_enabled(request):
        return
    source = await asyncio.to_thread(scope.source, request)
    if source is None:
        return
    own = {project for _, project in source.sessions if project is not None}
    projects = SessionTriggerConfig.model_validate(trigger).effective_project_ids()
    if projects is not None and await asyncio.to_thread(
        scope.ordinary_scope, request, source, *sorted(projects)
    ):
        return
    if source.unresolved or not own or projects is None or not projects <= own:
        raise OmnigentError(
            "A project-scoped agent's event trigger must set project_ids to its own projects",
            code=ErrorCode.FORBIDDEN,
        )


async def _validate_rrule_or_400(rrule: str, *, allow_single_fire: bool) -> None:
    """Raise a 400 ``OmnigentError`` if the RRULE is invalid."""
    try:
        await asyncio.to_thread(validate_rrule, rrule, allow_single_fire=allow_single_fire)
    except RRuleValidationError as exc:
        raise OmnigentError(f"invalid rrule: {exc}", code=ErrorCode.INVALID_INPUT) from exc


def _validate_timezone_or_400(timezone: str) -> None:
    """Raise a 400 ``OmnigentError`` if *timezone* is not a valid IANA timezone."""
    try:
        ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, KeyError, ValueError, OSError) as exc:
        raise OmnigentError(
            f"invalid timezone {timezone!r}: must be a valid IANA timezone name",
            code=ErrorCode.INVALID_INPUT,
        ) from exc


def _resolve_create_timezone(
    body: CreateScheduledTaskRequest, store: ScheduledTaskStore, user_id: str | None
) -> str:
    """Resolve an explicit request for the owner's default without changing legacy creates."""
    timezone = body.timezone
    if timezone is None:
        timezone = store.get_default_timezone(user_id) or "UTC"
    _validate_timezone_or_400(timezone)
    return timezone


async def _workflow_reuse_problem(
    prompt: str, session_mode: str, workflow_id: str | None = None
) -> str | None:
    """Why an automation that runs a saved workflow can't reuse a session, if it would.

    Runs in a thread: reading a prompt edited outside the form can take a pass over all of it.
    """
    return await asyncio.to_thread(workflow_session_reuse_error, prompt, session_mode, workflow_id)


def _refuse_workflow_reuse(problem: str | None) -> None:
    if problem is not None:
        raise OmnigentError(problem, code=ErrorCode.INVALID_INPUT)


def _workflow_reuse_change(
    task: ScheduledTask, requested: dict[str, Any]
) -> tuple[str, str, str | None] | None:
    """The prompt, session mode and saved workflow an update leaves *task* with, if it
    changes them or the session; None otherwise.

    An automation saved before workflows needed new sessions keeps running until an
    update changes what it runs or the session it uses.
    """
    prompt = task.prompt if requested.get("prompt") is None else requested["prompt"]
    session_mode = requested.get("session_mode", task.session_mode)
    workflow_before = task_workflow_id(task)
    workflow_id = requested.get("workflow_id", workflow_before)
    if (
        prompt == task.prompt
        and session_mode == task.session_mode
        and workflow_id == workflow_before
        and requested.get("session_id", task.session_id) == task.session_id
    ):
        return None
    return prompt, session_mode, workflow_id


def _breaks_workflow_prompt(locked: ScheduledTask, fields: dict[str, Any]) -> bool:
    """Whether writing *fields* over *locked* would leave its saved workflow with a prompt
    that doesn't run it, as an edit checked before a concurrent attach could."""
    workflow_id = fields.get("workflow_id", locked.workflow_id)
    if workflow_id is None:
        return False
    prompt = fields["prompt"] if fields.get("prompt") is not None else locked.prompt
    return saved_workflow_id(prompt) != workflow_id


def _align_stored_workflow(existing: ScheduledTask, fields: dict[str, Any]) -> bool:
    """Store the workflow the prompt an update leaves runs, if the update sets none and the
    stored one differs, as after a server that doesn't store workflows rewrote the prompt.

    :returns: Whether *fields* now sets ``workflow_id``, read from the snapshot.
    """
    if "workflow_id" in fields:
        return False
    prompt = fields["prompt"] if fields.get("prompt") is not None else existing.prompt
    workflow_id = saved_workflow_id(prompt)
    if workflow_id == existing.workflow_id:
        return False
    fields["workflow_id"] = workflow_id
    return True


_AGENT_AUTOMATION_ACTION = "Agent automation changes"


def _inbox_cursor_task_id(task_id: str) -> str:
    """An Inbox cursor's task ID: bare hex if a UUID, else as the store allocated it.

    :raises ValueError: If the ID is empty.
    """
    if not task_id:
        raise ValueError("missing task ID")
    try:
        return uuid.UUID(task_id).hex
    except ValueError:
        return task_id


def _timestamp_cursor(value: str | None, detail: str) -> tuple[int, str] | None:
    """Parse a ``timestamp:task_id`` cursor from a previous page.

    :raises HTTPException: 422 with *detail* when the cursor is malformed.
    """
    if value is None:
        return None
    try:
        timestamp, task_id = value.split(":", 1)
        cursor = (int(timestamp), _inbox_cursor_task_id(task_id))
        if not 0 <= cursor[0] <= 2**63 - 1:
            raise ValueError("invalid timestamp")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=detail) from exc
    return cursor


# Page size of GET /scheduled-tasks when ``after`` is given without ``limit``, the
# most one page may ask for, and the batch an unpaged request reads its tasks in.
_TASK_LIST_DEFAULT_PAGE_SIZE = 50
_TASK_LIST_MAX_PAGE_SIZE = 200
_TASK_LIST_READ_BATCH_SIZE = 500


class CloneScheduledTaskRequest(BaseModel):
    """Optional body for ``POST /v1/scheduled-tasks/{id}/clone``."""

    model_config = ConfigDict(extra="forbid")

    # The automation's own host, which clients send so the request routes to that
    # host's replica; the copy keeps the original's host either way.
    host_id: str | None = None


# The scheduled_tasks.name column's length.
_TASK_NAME_MAX_CHARS = 256
_CLONE_NAME_SUFFIX = " (copy)"


def _clone_name(name: str) -> str:
    """*name* with the copy suffix, shortened to fit the name column."""
    return name[: _TASK_NAME_MAX_CHARS - len(_CLONE_NAME_SUFFIX)] + _CLONE_NAME_SUFFIX


def _clone_request(task: ScheduledTask) -> CreateScheduledTaskRequest:
    """The create body that copies *task*'s settings, leaving its continued session behind."""
    return CreateScheduledTaskRequest(
        name=_clone_name(task.name),
        prompt=task.prompt,
        rrule=task.rrule,
        trigger_config=task.trigger_config,
        agent_id=task.agent_id,
        timezone=task.timezone,
        model_override=task.model_override,
        reasoning_effort=task.reasoning_effort,
        permission_mode=task.permission_mode,
        mcp_services=list(task.mcp_services),
        max_cost_usd=task.max_cost_usd,
        policies=[
            ScheduledTaskPolicyInput(
                name=policy.name,
                handler=policy.handler,
                factory_params=(
                    None if policy.factory_params is None else dict(policy.factory_params)
                ),
            )
            for policy in task.policies
        ],
        notifications=task.notifications,
        max_retries=task.max_retries,
        # The request model rejects a mode this release doesn't accept.
        overlap_mode=cast(ScheduledTaskOverlapMode, task.overlap_mode),
        session_mode="continue" if task.session_mode == "continue" else "new",
        workspace=task.workspace,
        base_branch=task.base_branch,
        host_id=task.host_id,
        execution_target=task.execution_target,
        project_id=task.project_id,
        source_session_id=task.source_session_id,
    )


def create_scheduled_tasks_router(
    store: ScheduledTaskStore,
    *,
    agent_store: AgentStore,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None = None,
    agent_cache: Any | None = None,
    auth_provider: AuthProvider | None = None,
    artifact_store: ArtifactStore | None = None,
    file_store: Any | None = None,
    project_store: ProjectStore | None = None,
    policy_store: PolicyStore | None = None,
    automations: DeploymentGate = True,
    liveness_lookup: Callable[[list[str]], dict[str, SessionLiveness]] | None = None,
) -> APIRouter:
    """Build the scheduled-tasks router.

    Mounted with ``prefix="/v1"`` so paths are ``/v1/scheduled-tasks[/{id}]``.

    :param store: The shared :class:`ScheduledTaskStore`.
    :param artifact_store: Holds the copy a task gets of another user's agent.
    :param file_store: Copies a source session's uploaded files into the
        session its runs start from. ``None`` copies none.
    :param project_store: Checks the project fired sessions are filed into.
        ``None`` rejects tasks that set a project.
    :param policy_store: Holds the session policies a task's runs set. ``None``
        rejects tasks that set policies.
    :param automations: Per-request gate; every route returns 404 while it is off.
    :param liveness_lookup: Shared bulk session liveness; masks stale approval counts.
    :param auth_provider: Auth provider used to identify the requesting user.
        ``None`` disables auth (owner resolves to ``"local"``).
    :returns: A configured :class:`APIRouter`.
    """

    def require_automations() -> None:
        if not deployment_gate_enabled(automations, "automations"):
            raise HTTPException(status_code=404, detail="not found")

    router = APIRouter(dependencies=[Depends(require_automations)])

    def _owner(request: Request) -> str:
        """Resolve the calling user, mapping the auth-disabled case to
        ``RESERVED_USER_LOCAL`` so single-user rows are always owned."""
        user_id = require_user(request, auth_provider)
        return user_id if user_id is not None else RESERVED_USER_LOCAL

    def _agent_read_source(request: Request, owner: str) -> AgentSource:
        """Resolve only verified named origins and retain their resolved ancestry."""
        cache: dict[str, Conversation | None] = {}
        request.state.agent_task_read_cache = cache
        request.state.agent_task_read_sessions = frozenset()
        request.state.agent_task_read_verified = False
        if ORCHESTRATION_SOURCE_HEADER not in request.headers:
            return AgentSource((), unresolved=True)
        origin = resolve_agent_origin(
            request,
            owner=owner,
            auth_provider=auth_provider,
            conversation_store=conversation_store,
            permission_store=permission_store,
            extra_label_keys=SESSION_SCOPE_LABEL_KEYS,
            conversation_cache=cache,
        )
        if origin.source is None:
            return AgentSource((), unresolved=True)
        request.state.agent_task_read_verified = True
        cache[origin.source.id] = origin.source
        resolved, project_id = request.app.state.agent_session_scope.filed_project(
            origin.source.id, loaded=origin.source, cache=cache
        )
        if not resolved:
            return AgentSource((), unresolved=True)
        request.state.agent_task_read_sessions = frozenset({origin.source.id, *cache})
        return AgentSource(((origin.source.id, project_id),))

    async def _agent_read_scope(request: Request, owner: str) -> AgentSource | None:
        if hasattr(request.state, "agent_task_read_scope"):
            return request.state.agent_task_read_scope
        source = await asyncio.to_thread(_agent_read_source, request, owner)
        if not request.state.agent_task_read_verified:
            # Temporary compatibility fallback until runner tokens carry a signed agent mark.
            outcome = "unknown"
            try:
                factory = getattr(request.app.state, "factory", None)
                if getattr(factory, "factory_team", None) is not None:
                    # A project-to-team hook cannot rule out a shared caller by owner ID.
                    outcome = "team_scope_unknown"
                elif project_store is not None:
                    projects, has_more = await asyncio.wait_for(
                        asyncio.to_thread(
                            project_store.list_page,
                            user_id=_project_owner(owner),
                            limit=_AGENT_READ_PROJECT_LIMIT,
                        ),
                        timeout=_AGENT_READ_LOOKUP_TIMEOUT_SECONDS,
                    )
                    if has_more is False and not any(
                        factory_config_enabled(p.config) for p in projects
                    ):
                        source = None
                        outcome = "owner_view"
                    else:
                        outcome = "factory_or_incomplete"
            except Exception as exc:  # noqa: BLE001 -- Fail closed without logging database parameters.
                outcome = "lookup_error"
                _logger.info(
                    "Scheduled task source fallback: %s (%s)", outcome, type(exc).__name__
                )
            else:
                _logger.info("Scheduled task source fallback: %s", outcome)
            _count_agent_read_fallback(outcome)
        request.state.agent_task_read_scope = source
        return source

    def _agent_visible_tasks(
        request: Request, source: AgentSource, tasks: list[ScheduledTask]
    ) -> list[ScheduledTask]:
        if source.unresolved or not source.sessions:
            return []
        projects = {project for _, project in source.sessions if project is not None}
        if not projects:
            return tasks
        own_sessions = request.state.agent_task_read_sessions
        visible = {
            task.id
            for task in tasks
            if task.project_id in projects or task.session_id in own_sessions
        }
        scope = request.app.state.agent_session_scope
        candidates = [task for task in tasks if task.id not in visible]
        if candidates and scope.ordinary_scope(request, source):
            filings = scope.filed_projects(
                {task.session_id for task in candidates if task.session_id is not None},
                cache=request.state.agent_task_read_cache,
            )
            destinations = {task.project_id for task in candidates if task.project_id is not None}
            destinations.update(
                project for resolved, project in filings.values() if resolved and project
            )
            scope._ordinary_projects(request, destinations)
            visible.update(
                task.id
                for task in candidates
                if (filing := filings.get(task.session_id, (task.session_id is None, None)))[0]
                and scope.ordinary_scope(request, source, task.project_id, filing[1])
            )
        return [task for task in tasks if task.id in visible]

    def _scheduler(request: Request) -> Any | None:
        """The live scheduler off app state, or ``None`` if not running."""
        return getattr(request.app.state, "scheduled_task_scheduler", None)

    # Registration locks, one per task id. The legacy scheduler's jobs live in
    # this process, so keeping a task's persistence and its scheduler sync in
    # order only needs a process-local lock per task. Weak values keep the
    # registry from growing with the number of tasks ever touched.
    _task_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()

    def _task_lock(task_id: str) -> asyncio.Lock:
        """The lock serializing one task's persistence against its scheduler sync.

        A write settles on a worker, so between its commit and the route's
        registration an edit or delete of the same row can register newer
        state; registering a stale snapshot afterwards would replace it, since
        the scheduler drops an existing job before adding another.
        """
        lock = _task_locks.get(task_id)
        if lock is None:
            lock = asyncio.Lock()
            _task_locks[task_id] = lock
        return lock

    async def _validate_launch_inputs(
        request: Request,
        *,
        owner: str,
        agent_id: str,
        host_id: str | None,
        workspace: str | None,
        model_override: str | None,
        reasoning_effort: str | None,
        execution_target: str = "connected_host",
        project: Project | None,
        body_host_id: str | None,
        joins_session_sandbox: bool = False,
    ) -> tuple[Agent, str | None, str | None, str | None]:
        """Validate inputs that scheduled tasks persist into future sessions.

        A reminder that *joins_session_sandbox* starts no sandbox, so
        the checks for starting one are skipped.

        Workspace is always optional. When it is unset the canonical workspace
        persists as ``None`` and the fire path defaults it to the launch host's
        home directory — this holds whether the host was pinned or is resolved
        from the owner's live hosts at fire time. Only a workspace pinned WITHOUT
        a host is an error (a path with no machine is meaningless). When both a
        host and a workspace are supplied, the workspace is validated against the
        host boundary here so a bad pin fails fast at create.

        A ``managed_sandbox`` target accepts a repository URL instead of a host
        directory. The server must be able to launch a sandbox, so
        an unconfigured server rejects the task at create instead of failing every
        fire.
        """
        user_id = None if owner == RESERVED_USER_LOCAL else owner
        agent = await validate_session_agent(
            user_id=user_id,
            agent_id=agent_id,
            agent_store=agent_store,
            permission_store=permission_store,
            conversation_store=conversation_store,
        )
        validated_model, validated_effort = validate_session_model_metadata(
            model_override=model_override,
            reasoning_effort=reasoning_effort,
        )
        if joins_session_sandbox:
            return agent, None, validated_model, validated_effort
        if execution_target == "managed_sandbox":
            sandbox_config = getattr(request.app.state, "sandbox_config", None)
            if sandbox_config is None or not sandbox_config.managed_launch_supported:
                raise OmnigentError(
                    "managed sandboxes are not configured on this server",
                    code=ErrorCode.INVALID_INPUT,
                )
            target = sandbox_config.default
            if sandbox_config.factory_allowed_providers is not None:
                factory_active = False
                if project is not None:
                    factory = getattr(request.app.state, "factory", None)
                    factory_active = (
                        factory is not None
                        and factory.may_be_enabled()
                        and await asyncio.to_thread(factory.project_active, project)
                    )
                provider, _ = await asyncio.to_thread(
                    sandbox_config.factory_provider,
                    None,
                    owner,
                    project.id if project else None,
                    factory_active=factory_active,
                    catalog=getattr(request.app.state, "sandbox_profiles", None),
                )
                target = sandbox_config.for_provider(provider)
                assert target is not None
            # A default profile is authorized again at fire time.
            if target.manages_profiles and (
                getattr(request.app.state, "sandbox_profiles", None) is None
                or target.default_profile_id is None
            ):
                raise OmnigentError(
                    "Scheduled fresh sandboxes cannot select a profile yet; "
                    "use a connected host or a default provider without profiles "
                    "or with a default profile",
                    code=ErrorCode.INVALID_INPUT,
                )
            if workspace is not None:
                try:
                    parse_repo_workspace(workspace)
                except ValueError as exc:
                    raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
            return agent, workspace, validated_model, validated_effort
        if host_id is not None:
            host_store = getattr(request.app.state, "host_store", None)
            if host_store is not None:
                host = await asyncio.to_thread(
                    resolve_host_owner,
                    user_id=user_id,
                    host_id=host_id,
                    host_store=host_store,
                )
                if host.sandbox_provider is not None:
                    raise OmnigentError(
                        "automations cannot use an existing sandbox; "
                        "select a new sandbox for each run",
                        code=ErrorCode.INVALID_INPUT,
                    )
        if body_host_id is not None:
            await check_request_host(
                request, None if auth_provider is None else owner, body_host_id
            )
        if workspace is None:
            # The fire resolves an omitted workspace to the authorized host's HOME.
            return agent, None, validated_model, validated_effort
        if host_id is None:
            raise OmnigentError(
                "host_id required when workspace is set",
                code=ErrorCode.INVALID_INPUT,
            )
        canonical_workspace = await validate_existing_host_workspace(
            user_id=user_id,
            host_id=host_id,
            workspace=workspace,
            agent=agent,
            agent_cache=agent_cache,
            host_store=getattr(request.app.state, "host_store", None),
            host_registry=getattr(request.app.state, "host_registry", None),
        )
        return agent, canonical_workspace, validated_model, validated_effort

    def _project_owner(owner: str) -> str | None:
        # Match /v1/projects owner scoping ("local" in single-user mode).
        return None if auth_provider is None else owner

    async def _launch_project(
        owner: str,
        project_id: str | None,
        *,
        assigned: bool = True,
        loaded: Project | None = None,
    ) -> Project | None:
        """Authorize an assigned project. A deleted stored project leaves the run unfiled."""
        if project_id is None:
            return None
        if project_store is None:
            if not assigned:
                return None
            raise OmnigentError(
                "projects are not available on this server", code=ErrorCode.NOT_FOUND
            )
        if (
            loaded is not None
            and loaded.id == project_id
            and loaded.user_id == _project_owner(owner)
        ):
            return loaded
        project = await asyncio.to_thread(
            project_store.get, project_id, user_id=_project_owner(owner)
        )
        if project is None and assigned:
            raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
        return project

    def _automation_session_loader(
        *, full_session_id: str | None = None
    ) -> Callable[[str], Conversation | None]:
        """Share source snapshots within one phase, including a required full validation row."""
        sessions: dict[str, Conversation | None] = {}

        def load_session(session_id: str) -> Conversation | None:
            if session_id not in sessions:
                sessions[session_id] = conversation_store.get_conversation(
                    session_id,
                    label_keys=None
                    if session_id == full_session_id
                    else AUTOMATION_SOURCE_LABEL_KEYS,
                )
            return sessions[session_id]

        return load_session

    def _check_agent_mode(
        request: Request,
        target: dict[str, Any],
        project: Project | None,
        *,
        stored: ScheduledTask | None = None,
        check_mode: bool = True,
        harmless: bool = False,
        loaded_session: Conversation | None = None,
        loaded_agent: Agent | None = None,
        load_session: Callable[[str], Conversation | None] | None = None,
    ) -> AutomationDecisionInput | None:
        factory = getattr(request.app.state, "factory", None)
        if harmless or factory is None:
            return None
        check_mode = check_mode and (
            stored is None
            or target.get("permission_mode", stored.permission_mode) != stored.permission_mode
        )
        if project is None:
            if (
                check_mode
                and target.get("permission_mode") in APPROVAL_SKIPPING_PERMISSION_MODES
                and factory.may_be_enabled()
            ):
                scope = request.app.state.agent_session_scope
                origin = scope.automation_origin(request)
                if origin is not None and origin.source is not None:
                    resolved, project_id = scope.filed_project(
                        origin.source.id, loaded=origin.source
                    )
                    if not resolved:
                        raise OmnigentError(APPROVAL_SKIP_ERROR, code=ErrorCode.INVALID_INPUT)
                    if project_id is not None:
                        ordinary = request.scope.get("agent_scope_ordinary_projects", {}).get(
                            project_id
                        )
                        if ordinary is None:
                            # A filing whose project row is gone can't prove it's ordinary.
                            filed = factory.project(project_id, refresh_gate=False)
                            ordinary = filed is not None and not factory_config_enabled(
                                filed.config
                            )
                        if not ordinary:
                            raise OmnigentError(APPROVAL_SKIP_ERROR, code=ErrorCode.INVALID_INPUT)
            return None
        if not factory.enabled_for(project.user_id):
            return None
        origin = request.app.state.agent_session_scope.automation_origin(request)
        if origin is None or origin.source is None:
            return None

        if not origin.source.labels.get(PROJECT_IDENTITY_LABEL_KEY):
            if check_mode and target.get("permission_mode") in APPROVAL_SKIPPING_PERMISSION_MODES:
                raise OmnigentError(APPROVAL_SKIP_ERROR, code=ErrorCode.INVALID_INPUT)
            return None

        def load_spec(agent_id: str) -> Any:
            agent = (
                loaded_agent
                if loaded_agent is not None and loaded_agent.id == agent_id
                else agent_store.get(agent_id)
            )
            if agent is None or agent_cache is None:
                raise OmnigentError(
                    "Cannot resolve the agent's default permission mode",
                    code=ErrorCode.INVALID_INPUT,
                )
            return agent_cache.load_spec(
                agent.id, agent.bundle_location, expand_env=agent.operator_authored
            )

        try:
            decision = resolve_automation_input(
                origin.source,
                target,
                stored=stored,
                load_session=load_session
                if load_session is not None
                else lambda session_id: conversation_store.get_conversation(
                    session_id, label_keys=AUTOMATION_SOURCE_LABEL_KEYS
                ),
                load_spec=load_spec,
                loaded_session=loaded_session,
            )
        except LookupError as error:
            raise OmnigentError(
                "Automation session or agent not found", code=ErrorCode.NOT_FOUND
            ) from error
        covered = decision.may_manage(origin.source, project.id, current_role=True)
        if (covered and decision.refuses_mode) or (
            check_mode and target.get("permission_mode") in APPROVAL_SKIPPING_PERMISSION_MODES
        ):
            raise OmnigentError(APPROVAL_SKIP_ERROR, code=ErrorCode.INVALID_INPUT)
        return decision

    async def _bind_agent(agent: Agent, owner_id: str | None) -> Agent:
        """A task runs another user's agent from its owner's own copy, taken now."""
        return await asyncio.to_thread(
            agent_for_user, agent_store, artifact_store, agent, owner_id
        )

    def _require_owned(scheduled_task_id: str, owner: str | None) -> ScheduledTask:
        """Load a task the caller owns, or raise 404.

        A task owned by someone else 404s (not 403) so tasks aren't
        enumerable across users.
        """
        task = store.get(scheduled_task_id)
        # Proactive tasks are framework-owned and never shown to their owner.
        if task is None or is_proactive_task(task) or not owns_scheduled_task(task, owner):
            raise OmnigentError("Scheduled task not found", code=ErrorCode.NOT_FOUND)
        return task

    _reject_proactive_agent = reject_proactive_agent_id

    def _refuse_timer(task: ScheduledTask) -> None:
        """Raise a 400 for a timer: it keeps the schedule its agent set until cancelled.

        Its session's own sharing decides who can use it, so it has no grants either.
        """
        if task.kind == "timer":
            raise OmnigentError(
                "A timer can't be run, edited or shared; cancel it and set a new one",
                code=ErrorCode.INVALID_INPUT,
            )

    async def _require_readable(
        request: Request, scheduled_task_id: str
    ) -> tuple[ScheduledTask, ScheduledTaskViewerRole]:
        """Load a task its owner or a recipient may read, or raise ``_require_owned``'s 404.

        Only read routes use this; every change stays owner-only.
        """
        owner = _owner(request)
        caller_id = None if owner == RESERVED_USER_LOCAL else owner
        task = await asyncio.to_thread(store.get, scheduled_task_id)
        # Proactive tasks stay hidden here too, as in ``_require_owned``.
        role = (
            await asyncio.to_thread(
                scheduled_task_viewer_role,
                request,
                task,
                caller_id,
                permission_store,
                include_project=True,
            )
            if task is not None and not is_proactive_task(task)
            else None
        )
        if task is None or role is None:
            raise OmnigentError("Scheduled task not found", code=ErrorCode.NOT_FOUND)
        return task, role

    async def _owner_display_names(tasks: list[ScheduledTask]) -> dict[str, str]:
        """Display names for the owners of tasks shown to a recipient, in one batch."""
        owners = sorted({task.user_id for task in tasks if task.user_id is not None})
        if not owners or permission_store is None:
            return {}
        return await asyncio.to_thread(display_names_or_ids, permission_store, owners)

    async def _task_mcp_selection(
        request: Request, execution_target: str, host_id: str | None
    ) -> SessionMcpSelection:
        """The selection a task's next run uses: its sandbox's provider's, or the registry's.

        *host_id* is the existing sandbox the next run joins, if any, as for a fire.
        """
        state = request.app.state
        sandbox = await asyncio.to_thread(
            run_sandbox,
            getattr(state, "sandbox_config", None),
            getattr(state, "host_store", None),
            execution_target,
            host_id,
        )
        return mcp_selection_for(sandbox)

    async def _validated_policies(
        request: Request, policies: list[ScheduledTaskPolicyInput]
    ) -> tuple[ScheduledTaskPolicy, ...]:
        """Check the policies a task is saved with; none need no support."""
        if not policies:
            return ()
        if policy_store is None or not policies_supported(request):
            raise OmnigentError(
                "policies needs automation policies, which this server does not enable",
                code=ErrorCode.INVALID_INPUT,
            )
        names: set[str] = set()
        for policy in policies:
            if policy.name in names:
                raise OmnigentError(
                    f"Two policies are named '{policy.name}'; give each its own name",
                    code=ErrorCode.INVALID_INPUT,
                )
            if policy.name == COST_BUDGET_POLICY_NAME:
                raise OmnigentError(
                    f"The policy name '{policy.name}' is reserved for the automation's "
                    "cost budget; choose another",
                    code=ErrorCode.INVALID_INPUT,
                )
            names.add(policy.name)
            await require_registered_policy_handler(policy.handler, policy.factory_params)
        validated = tuple(
            ScheduledTaskPolicy(
                name=policy.name, handler=policy.handler, factory_params=policy.factory_params
            )
            for policy in policies
        )
        # Rejects a list too large for the column before anything is written. Off the
        # loop: serializing the arguments takes time that grows with their size.
        await asyncio.to_thread(encode_task_policies, validated)
        return validated

    async def _update_continued_session_policies(
        existing: ScheduledTask, updated: ScheduledTask, policies_changed: bool
    ) -> None:
        """Bring the sessions an update affects up to date with the task's policies.

        The session the task continues gets a changed list now, not at its next run,
        and a session it no longer continues stops holding its policies. Best effort:
        a run of the task brings its session up to date in any case.
        """
        if existing.session_id is not None and existing.session_id != updated.session_id:
            if existing.policies:
                await _set_session_task_policies(updated.id, existing.session_id, ())
        elif policies_changed and updated.session_id is not None:
            await _set_session_task_policies(updated.id, updated.session_id, updated.policies)

    async def _set_session_task_policies(
        task_id: str, session_id: str, policies: tuple[ScheduledTaskPolicy, ...]
    ) -> None:
        assert policy_store is not None
        try:
            held_by = None
            if policies:
                session = await asyncio.to_thread(
                    conversation_store.get_conversation,
                    session_id,
                    label_keys=(SCHEDULED_TASK_POLICIES_LABEL_KEY,),
                )
                if session is None:
                    return
                held_by = session.labels.get(SCHEDULED_TASK_POLICIES_LABEL_KEY)
            # The label goes on after the policies and comes off last, and only while it
            # is still this task's, so the task's next run retries a change that failed.
            await keep_task_policies_on_session(
                conversation_store, policy_store, task_id, policies, session_id, held_by=held_by
            )
        except Exception:
            _logger.warning(
                "scheduled task %s: could not update its policies on session %s",
                task_id,
                session_id,
                exc_info=True,
            )

    async def _validated_mcp_services(
        request: Request,
        services: list[str],
        agent: Agent,
        owner: str,
        execution_target: str,
        host_id: str | None = None,
    ) -> tuple[str, ...]:
        """Check *services* with the selection of where the task's next run lands."""
        if not services:
            return ()
        spec = None
        if agent_cache is not None:
            try:
                spec = (
                    await asyncio.to_thread(
                        agent_cache.load,
                        agent.id,
                        agent.bundle_location,
                        expand_env=agent.operator_authored,
                    )
                ).spec
            except (KeyError, AttributeError, ValueError, ImportError, OSError):
                # The fire path reports an unloadable agent; skip only the spec check.
                spec = None
        selection = await _task_mcp_selection(request, execution_target, host_id)
        validated = await asyncio.to_thread(
            selection.validate, request, services, spec=spec, user_id=owner
        )
        # Rejects a list too long for the column before anything is written.
        encode_mcp_services(validated)
        return validated

    async def _require_continuable(
        request: Request,
        task: ScheduledTask,
        *,
        load_session: Callable[[str], Conversation | None] | None = None,
        cache: dict[str, Any] | None = None,
    ) -> Conversation:
        """Return a picked session *task* can continue; reject it otherwise, hiding one
        the owner cannot see."""
        from omnigent.server.scheduled.fire import continued_session_problem

        assert task.session_id is not None
        await require_session_scope(request, task.session_id, cache=cache)
        conv = await asyncio.to_thread(
            load_session if load_session is not None else conversation_store.get_conversation,
            task.session_id,
        )
        problem = await continued_session_problem(
            task,
            conv,
            host_store=getattr(request.app.state, "host_store", None),
            permission_store=permission_store,
            liveness_lookup=liveness_lookup,
        )
        if problem is None:
            assert conv is not None
            return conv
        reason, error_code = problem
        if error_code in ("continued_session_missing", "continued_session_forbidden"):
            raise OmnigentError("Session not found", code=ErrorCode.NOT_FOUND)
        raise OmnigentError(
            f"cannot continue this session: {reason}", code=ErrorCode.INVALID_INPUT
        )

    async def _reminder_session_sandbox(
        request: Request, body: CreateScheduledTaskRequest, owner: str
    ) -> str | None:
        """The sandbox host a new reminder joins: the one its owned session runs in.

        ``None`` for any other task, a reminder that pins its own target, host or
        workspace, or a session the owner does not own or that runs outside a sandbox.

        :raises OmnigentError: On a deployment that shards hosts by id, for a sandbox
            that doesn't route by its own id: the reminder's run is claimed by the
            replica owning that id, which the sandbox may not connect to.
        """
        if (
            (body.kind != "reminder" and not webhooks.is_webhook(body.trigger_config))
            or body.session_id is None
            or body.host_id is not None
            or body.workspace is not None
            or body.base_branch is not None
            or (
                "execution_target" in body.model_fields_set
                and body.execution_target != "managed_sandbox"
            )
        ):
            return None
        if permission_store is not None and not await asyncio.to_thread(
            permission_store.check_access, owner, body.session_id, LEVEL_OWNER
        ):
            return None
        conv = await asyncio.to_thread(conversation_store.get_conversation, body.session_id)
        host_store = getattr(request.app.state, "host_store", None)
        if conv is None or conv.host_id is None or host_store is None:
            return None
        host = await asyncio.to_thread(host_store.get_host, conv.host_id)
        if host is None or host.sandbox_provider is None:
            return None
        from omnigent.server.managed_hosts import sandbox_route_host_id
        from omnigent.server.routes._host_launch import _deployment_is_sharded

        route = sandbox_route_host_id(
            conv.labels, conv.host_id, host, sharded=_deployment_is_sharded()
        )
        if route is None:
            raise OmnigentError(_UNKEYED_SANDBOX_REMINDER_MSG, code=ErrorCode.INVALID_INPUT)
        return route

    def _require_mcp_services_fit_session(
        request: Request, session: Conversation, services: tuple[str, ...]
    ) -> None:
        """Reject saved *services* the continued *session* does not run.

        Continuing reuses the session as it is, so a run could not add them. An
        empty selection asks for nothing beyond what the session already has.
        """
        if not services:
            return
        running = session_mcp_services(
            getattr(request.app.state, "sandbox_config", None), session.labels
        )
        if set(services) != set(running):
            raise OmnigentError(
                "The picked session runs different MCP services. Select the ones it "
                "runs, or start a new session on every run.",
                code=ErrorCode.INVALID_INPUT,
            )

    async def _require_source_session(
        source_id: str, owner: str, *, cloned_task_id: str | None = None
    ) -> tuple[Conversation, str]:
        """A session *owner* can start an automation from, hiding one they can't see.

        :param cloned_task_id: The automation being cloned, whose own source copy may
            be copied again for the clone.
        :returns: The session and its last finished response, which its copy stops at.
        """
        from omnigent.stores.conversation_store import (
            SCHEDULED_TASK_SOURCE_LABEL_KEY,
            SIDE_CHAT_LABEL_KEY,
        )

        conv = await asyncio.to_thread(conversation_store.get_conversation, source_id)
        if conv is None or (
            permission_store is not None
            and not await asyncio.to_thread(
                permission_store.check_access, owner, source_id, LEVEL_OWNER
            )
        ):
            raise OmnigentError("Session not found", code=ErrorCode.NOT_FOUND)
        if conv.parent_conversation_id is not None or conv.labels.get(SIDE_CHAT_LABEL_KEY):
            raise OmnigentError(
                "An automation can't start from a sub-agent's session or a side chat",
                code=ErrorCode.INVALID_INPUT,
            )
        source_of = conv.labels.get(SCHEDULED_TASK_SOURCE_LABEL_KEY)
        if source_of and (cloned_task_id is None or source_of != cloned_task_id):
            raise OmnigentError(
                "An automation already runs from this session", code=ErrorCode.INVALID_INPUT
            )
        if conv.agent_id is None:
            raise OmnigentError("The session has no agent to copy", code=ErrorCode.INVALID_INPUT)
        # Its copy would carry the hidden proactive agent into a user automation.
        if normalize_uuid(conv.agent_id) in PROACTIVE_AGENT_IDS:
            raise OmnigentError(
                "An automation can't start from a proactive agent's session",
                code=ErrorCode.INVALID_INPUT,
            )
        from omnigent.server.scheduled.source_session import last_finished_response_id

        # Runs start from the history through the last finished reply, so there must be one.
        up_to = await asyncio.to_thread(
            last_finished_response_id,
            conversation_store,
            conv.id,
            running=_session_status_from_cache(conv.id, conv.live_status) == "running",
        )
        if up_to is None:
            raise OmnigentError(
                "The session has no finished reply to start an automation from yet",
                code=ErrorCode.INVALID_INPUT,
            )
        return conv, up_to

    async def _validate_task_harness(
        agent: Agent,
        permission_mode: str | None,
        *,
        continues_session: bool = False,
        one_time_session: Conversation | None = None,
        existing: ScheduledTask | None = None,
        source: Conversation | None = None,
        up_to_response_id: str | None = None,
    ) -> None:
        """Check permissions and copied history against the same launch target."""
        harness = await validate_scheduled_permission_support(
            permission_mode=permission_mode,
            agent=agent,
            agent_cache=agent_cache,
            continues_session=continues_session,
            one_time_session=one_time_session,
            source=source,
        )
        if source is None or (existing is not None and existing.agent_id == agent.id):
            return

        from omnigent.inner.native_attachments import FILESYSTEM_ATTACHMENT_HARNESSES
        from omnigent.server.routes.sessions.routes_core import (
            _require_attachment_compatible_history,
        )
        from omnigent.server.scheduled.source_session import (
            SourceHistoryUnsupportedError,
            carries_native_history,
        )

        try:
            carries_native_history(harness)
        except SourceHistoryUnsupportedError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
        if harness in FILESYSTEM_ATTACHMENT_HARNESSES:
            return
        await asyncio.to_thread(
            _require_attachment_compatible_history,
            source.id,
            agent,
            conversation_store,
            file_store,
            up_to_response_id=up_to_response_id,
            target_harness=harness,
        )

    async def _copy_source_session(
        source: Conversation,
        *,
        up_to: str,
        task_id: str,
        name: str,
        owner: str,
        project_id: str | None,
        browser_labels: dict[str, str],
        request: Request | None = None,
    ) -> Conversation:
        """Copy *source*, through its last finished reply, for the task's runs to start from."""
        # Its threads can commit after the request is cancelled; the copy is deleted once they do.
        setup = asyncio.create_task(
            _copy_and_own_source(
                source,
                up_to=up_to,
                task_id=task_id,
                name=name,
                owner=owner,
                project_id=project_id,
                browser_labels=browser_labels,
                request=request,
            )
        )
        try:
            return await asyncio.shield(setup)
        except asyncio.CancelledError:

            async def settle_and_discard() -> None:
                # A setup that failed has already deleted its copy.
                with contextlib.suppress(Exception):
                    await _delete_session_quietly((await setup).id)

            cleanup = asyncio.create_task(settle_and_discard())
            while not cleanup.done():
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.shield(cleanup)
            raise

    async def _copy_and_own_source(
        source: Conversation,
        *,
        up_to: str,
        task_id: str,
        name: str,
        owner: str,
        project_id: str | None,
        browser_labels: dict[str, str],
        request: Request | None = None,
    ) -> Conversation:
        """Copy *source* and grant its owner the copy, deleting the copy if either fails."""
        from omnigent.server.scheduled.source_session import (
            SourceCopyIncompleteError,
            SourceHistoryUnsupportedError,
            carries_native_history,
            copy_session,
            source_copy_title,
        )
        from omnigent.stores.conversation_store import SCHEDULED_TASK_SOURCE_LABEL_KEY

        # _require_source_session rejects a session without an agent.
        assert source.agent_id is not None
        source_agent = await asyncio.to_thread(agent_store.get, source.agent_id)
        source_harness = await scheduled_agent_harness(source_agent, agent_cache)
        try:
            carry = carries_native_history(source_harness)
        except SourceHistoryUnsupportedError:
            carry = False
        role_options = await role_source_launch_options(
            source,
            source_agent,
            None,
            agent_cache,
            harness_override=source.harness_override,
            preserve_source_permissions=True,
        )
        try:
            copy = await asyncio.to_thread(
                copy_session,
                conversation_store=conversation_store,
                file_store=file_store,
                artifact_store=artifact_store,
                source_id=source.id,
                title=source_copy_title(source.title, name),
                # The copy keeps the session's agent; each run binds the task's own.
                agent_id=source.agent_id,
                created_by=owner,
                project_id=project_id,
                **project_fence_options(
                    getattr(request.app.state, "factory", None) if request is not None else None,
                    owner,
                ),
                carry_history_into_native=carry,
                # The copy, and so every run copied from it, takes its browser
                # tools from the creating request, not from the source.
                labels={
                    SCHEDULED_TASK_SOURCE_LABEL_KEY: task_id,
                    **browser_labels,
                    **(role_options[1] if role_options is not None else {}),
                },
                dropped_label_keys=BROWSER_AGENT_TOOLS_CREATION_LABEL_KEYS,
                up_to_response_id=up_to,
                terminal_launch_args=role_options[0] if role_options is not None else None,
                override_terminal_launch_args=role_options is not None,
            )
        except SourceCopyIncompleteError as exc:
            await _delete_session_quietly(exc.copy.id)
            raise OmnigentError(
                "Could not copy every file of the session. Try again.",
                code=ErrorCode.INTERNAL_ERROR,
            ) from exc
        try:
            if permission_store is not None:
                await asyncio.to_thread(permission_store.ensure_user, owner)
                await asyncio.to_thread(permission_store.grant, owner, copy.id, LEVEL_OWNER)
        except Exception:
            await _delete_session_quietly(copy.id)
            raise
        return copy

    async def _delete_session_quietly(session_id: str) -> None:
        """Delete an unused copy with its file rows; blobs another session still uses stay."""
        try:
            if file_store is not None:
                orphaned = await asyncio.to_thread(file_store.delete_all_for_session, session_id)
                if artifact_store is not None:
                    for blob_key in orphaned:
                        try:
                            await asyncio.to_thread(artifact_store.delete, blob_key)
                        except Exception:
                            # A blob that won't delete must not keep the copy.
                            _logger.warning("could not delete blob %s", blob_key, exc_info=True)
            await conversation_store.delete_conversation(session_id)
        except Exception:
            _logger.exception("could not delete the unused session copy %s", session_id)

    @contextlib.asynccontextmanager
    async def _allocated_task_id(owner_id: str | None, name: str) -> AsyncIterator[str]:
        """Allocate a new task's ID, releasing it if the block fails, cancellation included.

        The block must end once the store saves the task, so a saved task keeps its ID.
        """
        # An allocator may create an external object, which a cancel must not leak.
        allocating = asyncio.create_task(
            asyncio.to_thread(store.allocate_scheduled_task_id, user_id=owner_id, name=name)
        )
        try:
            task_id = await asyncio.shield(allocating)
        except asyncio.CancelledError:

            async def settle_and_release() -> None:
                # A failed allocation has no ID to release.
                with contextlib.suppress(Exception):
                    await _release_task_id_quietly(await allocating)

            await await_cleanup_task(asyncio.create_task(settle_and_release()))
            raise
        try:
            yield task_id
        except BaseException:
            await _release_task_id_quietly(task_id)
            raise

    async def _release_task_id_quietly(task_id: str) -> None:
        """Release an unused task ID, finishing through cancellations; failures are only logged."""
        releasing = asyncio.create_task(
            asyncio.to_thread(store.release_scheduled_task_id, task_id)
        )
        try:
            await await_cleanup_task(releasing)
        except Exception:
            # The original error still reaches the client.
            _logger.exception("could not release the unused scheduled task ID %s", task_id)

    async def _save_allocated_task(
        **fields: Any,
    ) -> tuple[ScheduledTask, asyncio.CancelledError | None]:
        """Settle a save before its ID can be released, deferring cancellation to the caller."""
        saving = asyncio.create_task(asyncio.to_thread(store.create, **fields))
        try:
            return await asyncio.shield(saving), None
        except asyncio.CancelledError as cancelled:
            try:
                await await_cleanup_task(saving)
            except Exception as exc:
                raise cancelled from exc
            return saving.result(), cancelled

    async def _require_mode_fits_session(
        request: Request,
        task: ScheduledTask,
        *,
        load_session: Callable[[str], Conversation | None] | None = None,
    ) -> Conversation | None:
        """Reject a mode change that leaves *task*'s continued session unable to take prompts.

        Other session problems are left to the next firing, which records them.
        """
        from omnigent.server.scheduled.fire import (
            UNATTENDED_PERMISSION_ERROR_CODE,
            continued_session_problem,
        )

        assert task.session_id is not None
        conv = await asyncio.to_thread(
            load_session if load_session is not None else conversation_store.get_conversation,
            task.session_id,
        )
        problem = await continued_session_problem(
            task,
            conv,
            host_store=getattr(request.app.state, "host_store", None),
            permission_store=permission_store,
            liveness_lookup=liveness_lookup,
        )
        if problem is not None and problem[1] == UNATTENDED_PERMISSION_ERROR_CODE:
            raise OmnigentError(
                f"cannot continue this session: {problem[0]}", code=ErrorCode.INVALID_INPUT
            )
        return conv if problem is None or problem[1] != "continued_session_forbidden" else None

    async def _require_runnable_workflow(request: Request, prompt: str, owner: str) -> None:
        """Refuse a schedule's prompt that runs a saved workflow its owner can't run.

        Every run starts as a run of the workflow the prompt names, so none could start.

        :param prompt: The automation's prompt, e.g.
            ``'/workflow Run the saved workflow "Triage" (ID 0123456789abcdef0123456789abcdef).'``
        :param owner: The automation's owner, e.g. ``"alice@example.com"``.
        :raises OmnigentError: If workflows are off, or the owner can't run that workflow.
        """
        workflow_id = await asyncio.to_thread(saved_workflow_id, prompt)
        if workflow_id is not None:
            await _runnable_workflow(request, workflow_id, owner)

    async def _runnable_workflow(request: Request, workflow_id: str, owner: str) -> Workflow:
        """The saved workflow *workflow_id*, if its owner can start runs of it.

        :param workflow_id: The workflow, e.g. ``"0123456789abcdef0123456789abcdef"``.
        :param owner: The automation's owner, e.g. ``"alice@example.com"``.
        :raises OmnigentError: If workflows are off, or the owner can't run that workflow.
        """
        from omnigent.server.session_journal import load_workflow_for_run

        require_workflows(request)
        return await load_workflow_for_run(
            conversation_store, workflow_id, user_id=owner, permission_store=permission_store
        )

    async def _apply_workflow_update(
        request: Request, existing: ScheduledTask, fields: dict[str, Any], owner: str
    ) -> bool:
        """Turn an update's ``workflow_id`` and ``workflow_details`` into the prompt it saves.

        While a task runs a saved workflow the server writes its prompt, and only
        ``workflow_id`` null stops running it, so a reworded prompt can't. A prompt in the
        exact form that runs a workflow, as older clients write it, saves that workflow.

        :param fields: The update's set fields; ``workflow_details`` is consumed, and
            ``prompt`` and ``workflow_id`` are set to what the task saves.
        :returns: Whether ``prompt`` or ``workflow_id`` came from the snapshot rather than
            the request, so they mustn't land on a row that has changed since.
        """
        if fields.get("prompt") == existing.prompt:
            # Resent unchanged, as the agent tool does, it mustn't undo a concurrent edit.
            fields.pop("prompt")
        current = await asyncio.to_thread(task_workflow_id, existing)
        saved_run = (
            await asyncio.to_thread(saved_workflow_run, existing.prompt)
            if current is not None
            else None
        )
        saved_details = saved_run.details if saved_run is not None else ""
        details_given = "workflow_details" in fields
        details = normalize_workflow_details(fields.pop("workflow_details", None) or "")
        prompt = fields.get("prompt")
        prompt_changed = prompt is not None and prompt != existing.prompt
        if "workflow_id" in fields and fields["workflow_id"] is None:
            if details_given:
                raise OmnigentError(_DETAILS_WITHOUT_WORKFLOW_MSG, code=ErrorCode.INVALID_INPUT)
            if (current is not None and not prompt_changed) or (
                prompt is not None
                and prompt_changed
                and await asyncio.to_thread(saved_workflow_id, prompt)
            ):
                raise OmnigentError(_STOP_WORKFLOW_NEEDS_PROMPT_MSG, code=ErrorCode.INVALID_INPUT)
            return False
        if "workflow_id" in fields or details_given:
            target = fields.get("workflow_id") or current
            if target is None:
                raise OmnigentError(_DETAILS_WITHOUT_WORKFLOW_MSG, code=ErrorCode.INVALID_INPUT)
            if prompt_changed:
                raise OmnigentError(_PROMPT_WITH_WORKFLOW_MSG, code=ErrorCode.INVALID_INPUT)
            if target != current or (details_given and details != saved_details):
                if current is not None and not is_bare_saved_workflow_run(existing.prompt):
                    raise OmnigentError(_WORKFLOW_PROMPT_WRAPPED_MSG, code=ErrorCode.INVALID_INPUT)
                workflow = await _runnable_workflow(request, target, owner)
                agent = await _target_agent(existing, fields, owner)
                derived = "workflow_id" not in fields or not details_given
                fields["prompt"] = await _workflow_run_message(
                    agent, workflow, details if details_given else saved_details
                )
                fields["workflow_id"] = workflow.id
                return derived
            # Unchanged, so other edits save without the workflow, which may be gone.
            fields["workflow_id"] = current
        if (
            saved_run is not None
            and not prompt_changed
            and fields.get("agent_id") not in (None, existing.agent_id)
            and is_bare_saved_workflow_run(existing.prompt)
        ):
            harness = await scheduled_agent_harness(
                await _target_agent(existing, fields, owner), agent_cache
            )
            prefix = workflow_skill_prefix(harness)
            # Only a harness that invokes the workflow skill another way needs a new prompt.
            if skill_prefix(existing.prompt) != prefix:
                fields["prompt"] = saved_workflow_run_message(
                    prefix, saved_run.name, saved_run.workflow_id, saved_run.details
                )
                fields["workflow_id"] = saved_run.workflow_id
                return True
        if not prompt_changed or prompt is None:
            return "workflow_id" in fields
        run = await asyncio.to_thread(saved_workflow_run, prompt)
        if run is not None:
            fields["workflow_id"] = run.workflow_id
        elif current is not None:
            raise OmnigentError(_WORKFLOW_PROMPT_OWNED_MSG, code=ErrorCode.INVALID_INPUT)
        return False

    async def _target_agent(existing: ScheduledTask, fields: dict[str, Any], owner: str) -> Agent:
        """The agent an update leaves *existing* bound to."""
        return await validate_session_agent(
            user_id=None if owner == RESERVED_USER_LOCAL else owner,
            agent_id=fields.get("agent_id") or existing.agent_id,
            agent_store=agent_store,
            permission_store=permission_store,
            conversation_store=conversation_store,
        )

    async def _workflow_run_message(agent: Agent, workflow: Workflow, details: str) -> str:
        """The prompt that runs *workflow*, with the skill prefix *agent*'s harness uses."""
        harness = await scheduled_agent_harness(agent, agent_cache)
        return saved_workflow_run_message(
            workflow_skill_prefix(harness), workflow.name, workflow.id, details
        )

    async def _with_webhook_ids(
        request: Request, tasks: list[ScheduledTask]
    ) -> list[ScheduledTask]:
        ids = [t.id for t in tasks if webhooks.is_webhook(t.trigger_config) and not t.webhook_id]
        if not ids or not await asyncio.to_thread(webhooks.enabled, request.app.state):
            return tasks
        hooks = await asyncio.to_thread(store.get_webhook_ids, ids, _owner(request))
        return [replace(t, webhook_id=hooks[t.id]) if t.id in hooks else t for t in tasks]

    async def _webhook_sender(request: Request, owner: str) -> str:
        state = request.app.state
        if (
            not auth_provider
            or owner == RESERVED_USER_LOCAL
            or not getattr(state, "scheduled_task_dispatch_enabled", False)
            or not await asyncio.to_thread(webhooks.enabled, state)
        ):
            raise HTTPException(404, "Webhook unavailable")
        resolve = getattr(state, "automation_webhook_sender", None)
        sender = owner if resolve is None else await resolve(request, owner)
        if not isinstance(sender, str) or not sender or sender == RESERVED_USER_LOCAL:
            raise HTTPException(403, "No authorized webhook sender")
        return sender

    @router.post("/webhooks/{webhook_id}", status_code=202)
    async def deliver_webhook(webhook_id: str, request: Request) -> JSONResponse:
        caller = _owner(request)
        if (
            caller == RESERVED_USER_LOCAL
            or not getattr(request.app.state, "scheduled_task_dispatch_enabled", False)
            or not await asyncio.to_thread(webhooks.enabled, request.app.state)
        ):
            raise HTTPException(404, "Webhook unavailable")
        if len(webhook_id) != 32 or any(c not in "0123456789abcdef" for c in webhook_id):
            raise HTTPException(404, "Unknown webhook")
        task = await asyncio.to_thread(store.get_webhook_task, webhook_id)
        if (
            task is None
            or task.trigger_config is None
            or not task.user_id
            or not webhooks.is_webhook(task.trigger_config)
        ):
            raise HTTPException(404, "Unknown webhook")
        sender = await _webhook_sender(request, task.user_id)
        if caller != sender or task.trigger_config.get("sender") != sender:
            raise HTTPException(403, "Sender not authorized")
        if not task.session_id or not task.continues_session:
            raise HTTPException(410, "The original session is unavailable")
        await require_automation_scope(request, task.session_id, task.project_id)
        payload, key = await webhooks.read_delivery(request)
        trigger_key = webhooks.key_for_delivery(webhook_id, task.session_id, key)
        if key is not None:
            prior = await asyncio.to_thread(store.webhook_events, task, webhook_id, [trigger_key])
            if prior:
                if webhooks.canonical(prior[0]) != webhooks.canonical(payload):
                    raise HTTPException(409, "This key identifies a different event")
                return JSONResponse({"accepted": True}, status_code=200)
        scheduler = _scheduler(request)
        if scheduler is None:
            raise HTTPException(503, "Scheduler unavailable", headers={"Retry-After": "5"})
        try:
            await _require_continuable(request, task)
        except OmnigentError as exc:
            if exc.code in (ErrorCode.NOT_FOUND, ErrorCode.INVALID_INPUT):
                raise HTTPException(410, "The original session is unavailable") from None
            raise
        outcome = await asyncio.to_thread(
            store.record_event_run,
            task,
            now=int(time.time()),
            trigger_key=trigger_key,
            host_id=occurrence_host_id(task, trigger_key),
            max_runs_per_minute=session_triggers.max_event_runs_per_minute(task),
            event_payload=payload,
        )
        if outcome == "duplicate":
            return JSONResponse({"accepted": True}, status_code=200)
        if outcome == "conflict":
            raise HTTPException(409, "This key identifies a different event")
        if outcome == "rate_limited":
            raise HTTPException(429, "Webhook rate limit", headers={"Retry-After": "60"})
        if outcome != "recorded":
            raise HTTPException(410, "Webhook no longer active")
        scheduler.wake()
        return JSONResponse({"accepted": True}, status_code=202)

    @router.post("/scheduled-tasks")
    async def create_scheduled_task(
        request: Request,
        body: CreateScheduledTaskRequest,
    ) -> dict[str, Any]:
        """Create a scheduled task and arm it on the live scheduler."""
        return await _create_task(request, body)

    @router.post("/scheduled-tasks/guarded", include_in_schema=False)
    async def guarded_task_create(
        request: Request, body: CreateScheduledTaskRequest
    ) -> dict[str, Any]:
        """Require a verified runner origin and recheck an owned project continuation."""
        return await _create_task(request, body, guarded=True)

    @router.post("/scheduled-tasks/{scheduled_task_id}/clone")
    async def clone_scheduled_task(
        request: Request,
        scheduled_task_id: str,
        body: CloneScheduledTaskRequest | None = None,
    ) -> dict[str, Any]:
        """Copy an owned automation under a new ID, without its runs or continued session.

        Needs the database scheduler: the legacy timer re-anchors an interval
        schedule whenever it arms one, so it can't run the clone on the original's days.
        """
        if not getattr(request.app.state, "scheduled_task_dispatch_enabled", False):
            raise OmnigentError(
                "Cloning an automation needs automations_v2, which this server does not enable",
                code=ErrorCode.INVALID_INPUT,
            )
        owner = _owner(request)
        task = await asyncio.to_thread(
            _require_owned, scheduled_task_id, None if owner == RESERVED_USER_LOCAL else owner
        )
        if task.kind != "automation":
            raise OmnigentError("Only an automation can be cloned", code=ErrorCode.INVALID_INPUT)
        await asyncio.to_thread(manager_ownership_policy, request, task, "clone")
        if body is not None and body.host_id is not None and body.host_id != task.host_id:
            raise OmnigentError(
                "host_id must be the automation's own host", code=ErrorCode.INVALID_INPUT
            )
        try:
            create = _clone_request(task)
        except ValidationError as exc:
            raise OmnigentError(
                f"This automation can't be cloned: {exc.errors()[0]['msg']}",
                code=ErrorCode.INVALID_INPUT,
            ) from exc
        if create.project_id is not None and (
            project_store is None
            or await asyncio.to_thread(
                project_store.get, create.project_id, user_id=_project_owner(owner)
            )
            is None
        ):
            # A run files nothing into a deleted project, so the copy starts unfiled.
            create = create.model_copy(update={"project_id": None})
        # Settings saved before their release feature was turned off are not copied.
        if not retries_supported(request):
            create = create.model_copy(update={"max_retries": 0})
        if not overlap_modes_supported(request) or (
            create.overlap_mode == "queue" and not queue_mode_supported(request)
        ):
            create = create.model_copy(update={"overlap_mode": "allow"})
        # Policies are kept: a copy without them would run unguarded, so while their
        # feature is off the create below refuses it instead.
        return await _create_task(request, create, cloned_from=task)

    async def _create_task(
        request: Request,
        body: CreateScheduledTaskRequest,
        *,
        cloned_from: ScheduledTask | None = None,
        guarded: bool = False,
    ) -> dict[str, Any]:
        """Create a task from *body*; a clone may copy *cloned_from*'s source copy and pause."""
        owner = _owner(request)
        if body.host_id is not None and body.execution_target != "connected_host":
            await check_request_host(
                request, None if auth_provider is None else owner, body.host_id
            )
        agent_source_id = await asyncio.to_thread(
            require_agent_origin,
            request,
            action=_AGENT_AUTOMATION_ACTION,
            extra_label_keys=AUTOMATION_SOURCE_LABEL_KEYS,
            owner=owner,
            auth_provider=auth_provider,
            conversation_store=conversation_store,
            permission_store=permission_store,
            required=guarded,
        )
        scope = request.app.state.agent_session_scope
        origin = await asyncio.to_thread(scope.automation_origin, request)
        factory = getattr(request.app.state, "factory", None)
        project = None
        if (
            body.project_id is not None
            and origin is not None
            and origin.source is not None
            and body.project_id == origin.source.project_id
            and origin.source.labels.get(PROJECT_IDENTITY_LABEL_KEY)
            and factory is not None
            and factory.enabled_for(owner)
        ):
            project = await _launch_project(owner, body.project_id)
        automation_project = await asyncio.to_thread(
            request.app.state.agent_session_scope.automation_project, request, project
        )
        await require_automation_scope(
            request,
            body.session_id,
            body.project_id,
            rrule=body.rrule,
            session_mode=body.session_mode,
            agent_id=body.agent_id,
            source_session_id=body.source_session_id,
            automation_project=automation_project,
        )
        _reject_proactive_agent(body.agent_id)
        workflow: Workflow | None = None
        if body.workflow_id is not None:
            # Each of its runs is a run of the workflow, in a session of its own.
            if body.session_mode == "continue":
                raise OmnigentError(CONTINUED_SESSION_MESSAGE, code=ErrorCode.INVALID_INPUT)
            workflow = await _runnable_workflow(request, body.workflow_id, owner)
        else:
            # The request model requires a prompt without workflow_id.
            typed_prompt = body.prompt or ""
            _refuse_workflow_reuse(await _workflow_reuse_problem(typed_prompt, body.session_mode))
            await _require_runnable_workflow(request, typed_prompt, owner)
        assert body.rrule is not None  # the request model sets an event trigger's rule
        await _validate_rrule_or_400(
            body.rrule, allow_single_fire=one_time_schedules_supported(request)
        )
        trigger_config = (
            None
            if body.trigger_config is None
            else _validate_trigger_or_400(
                request,
                body.trigger_config,
                session_mode=body.session_mode,
                execution_target=body.execution_target,
            )
        )
        if webhooks.is_webhook(trigger_config):
            if not body.session_id or body.session_mode != "continue" or body.workflow_id:
                raise HTTPException(400, "A webhook needs the original session and a prompt")
            if guarded or body.permission_mode in APPROVAL_SKIPPING_PERMISSION_MODES:
                raise HTTPException(403, "A webhook requires approval")
            trigger_config = {
                "provider": webhooks.PROVIDER,
                "sender": await _webhook_sender(request, owner),
            }
        elif trigger_config is not None:
            await require_scoped_trigger_projects(request, trigger_config)
        if body.first_run_at is not None and not one_time_schedules_supported(request):
            # Only the database scheduler saves the next run the check compares.
            raise OmnigentError(
                "first_run_at needs one-time automations, which this server does not enable",
                code=ErrorCode.INVALID_INPUT,
            )
        max_retries = _new_task_max_retries(request, body)
        _require_overlap_mode_support(request, body.overlap_mode)
        owner_id = None if owner == RESERVED_USER_LOCAL else owner
        timezone = await asyncio.to_thread(_resolve_create_timezone, body, store, owner_id)
        permission_mode = validate_scheduled_permission_mode(body.permission_mode)
        # A reminder runs where its session does, so one in a sandbox wakes that sandbox.
        joined_sandbox = await _reminder_session_sandbox(request, body, owner)
        execution_target = "managed_sandbox" if joined_sandbox else body.execution_target
        if project is None:
            if (
                automation_project is not None
                and body.project_id == automation_project.id
                and (_project_owner(owner) is None or automation_project.user_id == owner)
            ):
                project = automation_project
            else:
                project = await _launch_project(owner, body.project_id)
        # Clone is the one case where a copied saved host is checked, since it creates a new task.
        agent, workspace, model_override, reasoning_effort = await _validate_launch_inputs(
            request,
            owner=owner,
            agent_id=body.agent_id,
            host_id=body.host_id,
            workspace=body.workspace,
            model_override=body.model_override,
            reasoning_effort=body.reasoning_effort,
            execution_target=execution_target,
            project=project,
            body_host_id=body.host_id if body.execution_target == "connected_host" else None,
            joins_session_sandbox=joined_sandbox is not None,
        )
        if body.source_session_id is None and body.session_id is None:
            await _validate_task_harness(agent, permission_mode)
        if workflow is not None:
            prompt = await _workflow_run_message(agent, workflow, body.workflow_details or "")
            workflow_id: str | None = workflow.id
        else:
            prompt = body.prompt or ""
            # A client that writes the run message itself saves the workflow it names.
            workflow_id = await asyncio.to_thread(saved_workflow_id, prompt)
        # Known before the task exists, since a sandbox session must run on the
        # sandbox host derived from it.
        # The task's registration lock spans the save's allocation context: it
        # is held from before the save commits until after the scheduler sync,
        # so an edit or delete of the new row cannot register its newer state
        # in between (add drops an existing job before adding another).
        # Allocation rollback ends when the save's context exits, so a
        # post-save failure cannot release a persisted task's ID.
        registration: asyncio.Lock | None = None
        try:
            async with _allocated_task_id(owner_id, body.name) as task_id:
                host_id = joined_sandbox or body.host_id
                mcp_services = await _validated_mcp_services(
                    request, body.mcp_services, agent, owner, execution_target, joined_sandbox
                )
                policies = await _validated_policies(request, body.policies)
                source = None
                source_up_to = ""
                if body.source_session_id is not None:
                    await require_session_scope(request, body.source_session_id, "read")
                    source, source_up_to = await _require_source_session(
                        body.source_session_id,
                        owner,
                        cloned_task_id=cloned_from.id if cloned_from is not None else None,
                    )
                    await _validate_task_harness(
                        agent,
                        permission_mode,
                        source=source,
                        up_to_response_id=source_up_to,
                    )
                bound = agent
                picked = None
                if body.session_id is not None:
                    # A picked session keeps the agent it runs, so the task takes no copy.
                    picked = await _require_continuable(
                        request,
                        ScheduledTask(
                            id=task_id,
                            name=body.name,
                            prompt=prompt,
                            rrule=body.rrule,
                            user_id=owner_id,
                            agent_id=agent.id,
                            timezone=timezone,
                            created_at=0,
                            workspace=workspace,
                            base_branch=body.base_branch,
                            host_id=host_id,
                            execution_target=execution_target,
                            permission_mode=permission_mode,
                            session_mode=body.session_mode,
                            session_id=body.session_id,
                            kind=body.kind,
                            trigger_config=trigger_config,
                        ),
                    )
                    await _validate_task_harness(
                        agent,
                        permission_mode,
                        continues_session=True,
                        one_time_session=picked if is_one_time_rule(body.rrule) else None,
                    )
                    _require_mcp_services_fit_session(request, picked, mcp_services)
                    # The session cannot move, so the task routes every run to its host.
                    if host_id is None and execution_target != "managed_sandbox":
                        host_id = picked.host_id
                await asyncio.to_thread(
                    _check_agent_mode,
                    request,
                    automation_target(body),
                    automation_project,
                    loaded_session=picked or source,
                    loaded_agent=agent,
                )
                if body.session_id is None:
                    bound = await _bind_agent(agent, owner_id)
                project_id = project.id if project else None
                source_copy: Conversation | None = None
                # Acquired before the save, so the commit and the registration
                # below are one critical section for this task.
                lock = _task_lock(task_id)
                await lock.acquire()
                registration = lock
                try:
                    if guarded and (
                        agent_source_id is None
                        or body.session_mode != "continue"
                        or permission_mode in APPROVAL_SKIPPING_PERMISSION_MODES
                        or not await asyncio.to_thread(
                            owned_project_continuation,
                            agent_source_id,
                            body.session_id,
                            owner=owner_id,
                            project_id=project_id,
                            agent_id=agent.id,
                            conversations=conversation_store,
                            permissions=permission_store,
                        )
                    ):
                        raise OmnigentError(
                            "The continued session changed. Retry for review.",
                            code=ErrorCode.CONFLICT,
                        )
                    if source is not None:
                        source_copy = await _copy_source_session(
                            source,
                            up_to=source_up_to,
                            task_id=task_id,
                            name=body.name,
                            owner=owner,
                            project_id=project_id,
                            browser_labels={
                                **browser_agent_tools_creation_labels(request.headers),
                                **(
                                    {
                                        PROJECT_IDENTITY_LABEL_KEY: source.labels[
                                            PROJECT_IDENTITY_LABEL_KEY
                                        ]
                                    }
                                    if automation_project is not None
                                    and origin is not None
                                    and origin.source is not None
                                    and source.labels.get(PROJECT_IDENTITY_LABEL_KEY)
                                    == origin.source.labels.get(PROJECT_IDENTITY_LABEL_KEY)
                                    and source.project_id == project_id
                                    and bound.id == source.agent_id
                                    and PROJECT_IDENTITY_LABEL_KEY in source.labels
                                    else {}
                                ),
                            },
                            request=request,
                        )
                    task, cancellation = await _save_allocated_task(
                        scheduled_task_id=task_id,
                        name=body.name,
                        prompt=prompt,
                        rrule=body.rrule,
                        user_id=owner_id,
                        agent_id=bound.id,
                        timezone=timezone,
                        model_override=model_override,
                        reasoning_effort=reasoning_effort,
                        permission_mode=permission_mode,
                        mcp_services=mcp_services,
                        max_cost_usd=body.max_cost_usd,
                        policies=policies,
                        notifications=body.notifications,
                        max_retries=max_retries,
                        overlap_mode=body.overlap_mode,
                        session_mode=body.session_mode,
                        session_id=body.session_id,
                        source_session_id=source_copy.id if source_copy is not None else None,
                        workflow_id=workflow_id,
                        workspace=workspace,
                        base_branch=body.base_branch,
                        host_id=host_id,
                        project_id=project_id,
                        execution_target=execution_target,
                        trigger_config=trigger_config,
                        first_run_at=body.first_run_at,
                        kind=body.kind,
                        # A clone of a paused automation stays paused, so it can't run unasked.
                        state=(
                            "paused"
                            if cloned_from is not None and cloned_from.state == "paused"
                            else "active"
                        ),
                        # An interval schedule's phase follows the creation time, so a
                        # clone keeps the original's to run on the same days.
                        schedule_anchor=cloned_from.created_at
                        if cloned_from is not None
                        else None,
                    )
                except BaseException as exc:

                    async def cleanup_failed_create() -> None:
                        if source_copy is not None:
                            await _delete_session_quietly(source_copy.id)
                        if bound.id != agent.id:
                            await asyncio.to_thread(agent_store.delete, bound.id)

                    try:
                        await await_joined(cleanup_failed_create())
                    finally:
                        if isinstance(exc, asyncio.CancelledError):
                            raise exc
                    if isinstance(exc, ScheduledTaskFirstRunMismatchError):
                        actual = (
                            datetime.fromtimestamp(exc.actual, UTC).isoformat()
                            if exc.actual is not None
                            else "never"
                        )
                        raise OmnigentError(
                            "The schedule's first run would be "
                            f"{actual}, not "
                            f"{datetime.fromtimestamp(exc.expected, UTC).isoformat()} "
                            "as requested: the request may have arrived after that time, the "
                            "client's clock may be behind the server's, or the rule may not match "
                            "it. The task was not created.",
                            code=ErrorCode.INVALID_INPUT,
                        ) from exc
                    if isinstance(exc, RRuleSearchError):
                        raise OmnigentError(
                            "Could not calculate the next run time for this schedule. "
                            "The task was not created.",
                            code=ErrorCode.INVALID_INPUT,
                        ) from exc
                    raise
            scheduler = _scheduler(request)
            try:
                if source_copy is not None:
                    from omnigent.server.routes._sessions.helpers import (
                        _announce_session_added,
                    )

                    # Surface the copy in the owner's open sidebars, keyed as they subscribe.
                    _announce_session_added(require_user(request, auth_provider), source_copy.id)
                log_task_created(
                    task,
                    owner=owner,
                    source=request.headers.get("x-omnigent-automation-source"),
                    template=request.headers.get("x-omnigent-automation-template"),
                )
                if scheduler is not None and not getattr(
                    request.app.state, "scheduled_task_dispatch_enabled", False
                ):
                    scheduler.add(task)
                session_triggers.invalidate_tasks()
            finally:
                # A deferred cancellation outranks a finalization failure: the
                # caller is cancelled, and the committed row keeps its ID.
                if cancellation is not None:
                    raise cancellation
            # A freshly created task has no runs (last_run_status is None); its
            # next_run_at comes from the legacy timer or the persisted schedule.
            return _to_response(
                task,
                shareable=scheduled_task_shareable(permission_store, task.id),
                hide_trigger_rrule=_hides_trigger_rrule(request),
                next_run_at=_next_run_at(task, request),
            )
        finally:
            if registration is not None:
                registration.release()

    @router.put("/scheduled-tasks/default-timezone")
    async def set_default_timezone(
        request: Request,
        body: SetDefaultTimezoneRequest,
    ) -> dict[str, str]:
        """Record the caller's local zone for tasks that explicitly request the default."""
        owner = _owner(request)
        _validate_timezone_or_400(body.timezone)
        try:
            await asyncio.to_thread(
                store.set_default_timezone,
                None if owner == RESERVED_USER_LOCAL else owner,
                body.timezone,
            )
        except NotImplementedError as exc:
            raise HTTPException(
                status_code=501, detail="default timezone is not supported"
            ) from exc
        return {"timezone": body.timezone}

    @router.get("/scheduled-tasks", response_model=dict[str, Any])
    async def list_scheduled_tasks(
        request: Request,
        kind: Literal["automation", "all"] = Query(default="automation"),
        limit: int | None = Query(default=None, ge=1, le=_TASK_LIST_MAX_PAGE_SIZE),
        after: str | None = Query(
            default=None, max_length=256, description="Cursor: a previous page's next_cursor"
        ),
    ) -> JSONResponse:
        """List the caller's scheduled tasks, oldest first.

        Lists automations unless *kind* is ``all``, so the reminders and timers agents
        set for their own sessions stay off the Automations page. The kind filter runs
        in the query, so listing automations never reads an agent's timers. There is no
        reminders-only view; a selective view needs an indexed, paginated query first.

        With *limit* or *after*, returns one page (default 50) and its ``next_cursor``;
        a page can be short, or empty while ``next_cursor`` is set. Without either,
        a scoped agent request reads at most 500 raw tasks and may return a partial
        list when ``next_cursor`` is set; pass it as *after* to continue. Other
        callers receive every task, read in bounded batches, with ``next_cursor`` null.
        Under agent scope, filed callers see matching projects, their verified
        session chain, and ordinary-project targets allowed by session scope.
        Unfiled callers retain the owner's view. Unverified callers retain it only
        when a bounded lookup rules out Factory and shared team callers. The raw-page
        cursor also advances past tasks hidden by project scope.

        Lazy-on-read stale backstop: before returning, force-fail any of this
        owner's runs still ``running`` past the 6h max age (``incomplete``), so
        a future Tasks-list "last-run status" badge never shows a stale orphan
        as ``running``. Pure age check — one indexed, owner-scoped query for the
        owner's running runs, then a conditional ``update_run``; NO per-run
        conversation I/O. Young in-flight runs are untouched, and completion of
        a normal run is handled event-driven (the ``_publish_status`` hook), not
        here.
        """
        owner = _owner(request)
        owner_id = None if owner == RESERVED_USER_LOCAL else owner
        cursor = _timestamp_cursor(after, "Invalid scheduled tasks cursor")
        source = None
        if agent_scope_enabled(request):
            source = await _agent_read_scope(request, owner)
            if source is not None and source.unresolved:
                return JSONResponse({"scheduled_tasks": [], "next_cursor": None})
        paged = limit is not None or after is not None
        page_size = (
            (limit or _TASK_LIST_DEFAULT_PAGE_SIZE) if paged else _TASK_LIST_READ_BATCH_SIZE
        )
        tasks: list[ScheduledTask] = []
        while True:
            page, cursor, _ = await asyncio.to_thread(
                store.list_owner_page,
                owner_id,
                after=cursor,
                limit=page_size,
                kinds=None if kind == "all" else ("automation",),
            )
            if source is not None:
                page = await asyncio.to_thread(_agent_visible_tasks, request, source, page)
            tasks.extend(
                t
                for t in page
                if t.agent_id not in PROACTIVE_AGENT_IDS and owns_scheduled_task(t, owner_id)
            )
            if paged or source is not None or cursor is None:
                break
        tasks = await _with_webhook_ids(request, tasks)
        task_ids = [t.id for t in tasks]
        stale = await asyncio.to_thread(store.list_stale_running_runs_for_tasks, task_ids)
        # Force-fail stale orphans FIRST so the completion badge below reports a
        # dead run as ``failed`` rather than a stuck ``running``.
        await asyncio.to_thread(force_fail_stale_runs, store, stale)
        latest_runs = await asyncio.to_thread(store.list_latest_runs_for_tasks, task_ids)
        hide_trigger_rrule = _hides_trigger_rrule(request)
        ownership = await asyncio.to_thread(request_managed_tasks, request, tasks)
        return await _encoded_task_list(
            lambda: {
                "scheduled_tasks": [
                    _to_response(
                        t,
                        managed_by=ownership.get(t.id),
                        shareable=scheduled_task_shareable(permission_store, t.id),
                        hide_trigger_rrule=hide_trigger_rrule,
                        last_run=latest_runs.get(t.id),
                        next_run_at=_next_run_at(t, request),
                    )
                    for t in tasks
                ],
                "next_cursor": f"{cursor[0]}:{cursor[1]}" if cursor is not None else None,
            }
        )

    @router.get("/scheduled-tasks/inbox", response_model=AutomationFailurePage)
    async def list_automation_inbox(
        request: Request,
        limit: int = Query(default=50, ge=1, le=100),
        # Room for a timestamp and a task ID in any form the store allocates.
        after: str | None = Query(default=None, max_length=256),
    ) -> AutomationFailurePage:
        """Latest sessionless failures for callers without a project restriction."""
        owner = _owner(request)
        if agent_scope_enabled(request):
            source = await _agent_read_scope(request, owner)
            if source is not None and (
                source.unresolved or any(project is not None for _, project in source.sessions)
            ):
                raise OmnigentError(
                    "Automation Inbox requires a verified unfiled source session",
                    code=ErrorCode.FORBIDDEN,
                )
        owner_id = None if owner == RESERVED_USER_LOCAL else owner
        cursor = _timestamp_cursor(after, "Invalid automation Inbox cursor")
        # One query per listed automation: keep it off the event loop.
        failures, next_cursor = await asyncio.to_thread(
            store.list_inbox_failures,
            owner_user_id=owner_id,
            generation=account_generation(owner_id or RESERVED_USER_LOCAL),
            check_generation=current_account_user() is not None,
            after=cursor,
            limit=limit,
            exclude_agent_ids=PROACTIVE_AGENT_IDS,
        )
        return AutomationFailurePage(
            data=failures,
            next_cursor=f"{next_cursor[0]}:{next_cursor[1]}" if next_cursor else None,
        )

    @router.get("/scheduled-tasks/shared", response_model=dict[str, Any])
    async def list_shared_scheduled_tasks(
        request: Request,
        limit: int = Query(default=50, ge=1, le=MAX_SHARED_SCHEDULED_TASKS_PAGE_SIZE),
        project_id: str | None = Query(default=None, max_length=64),
        after: str | None = Query(
            default=None, max_length=256, description="Cursor: a previous page's next_cursor"
        ),
    ) -> JSONResponse:
        """List one page of the automations other users shared with the caller.

        With project_id, list the project's owner-filed automations using live project
        read access. Each page examines at most limit physical owner rows, including
        deleted and unrelated rows; empty pages can have a continuation.

        A grant to the caller or to any of their groups counts, and each automation is
        listed once, ordered by ID. Deleted automations, reminders and the caller's own
        automations are left out, so a page can be short, or empty while
        ``next_cursor`` is set. Each item has the list's shape with ``viewer_role``
        ``"viewer"`` and the owner's ``owner_display_name``. Empty on a server that
        cannot share automations and for the local user. Unlike the owner's list, this
        doesn't fail stale running runs, so it reads one run per automation.

        :param limit: Max automations to return (1–100, default 50).
        :param after: Cursor, a previous page's ``next_cursor``.
        :returns: ``{"scheduled_tasks": [...], "next_cursor": str|null}``.
        :raises OmnigentError: 403 for an agent's request; 422 for a malformed cursor.
        """
        if request_from_agent(request):
            raise OmnigentError(
                "Agents cannot list the automations shared with you",
                code=ErrorCode.FORBIDDEN,
            )
        owner = _owner(request)
        if owner == RESERVED_USER_LOCAL or not scheduled_task_sharing_supported(
            request.app.state, permission_store
        ):
            return JSONResponse({"scheduled_tasks": [], "next_cursor": None})
        assert permission_store is not None
        if project_id is not None:
            project = await asyncio.to_thread(
                readable_automation_project, request, project_id, owner
            )
            if project is None:
                raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
            if project.user_id == owner:
                return JSONResponse({"scheduled_tasks": [], "next_cursor": None})
            project_cursor = None
            try:
                if after is not None:
                    stamp, task_id = after.split(":", 1)
                    project_cursor = (int(stamp), _inbox_cursor_task_id(task_id))
                    if not 0 <= project_cursor[0] <= 2**63 - 1:
                        raise ValueError("invalid timestamp")
            except ValueError as exc:
                raise HTTPException(
                    status_code=422, detail="Invalid project automations cursor"
                ) from exc

            def read_project_page() -> tuple[dict[str, ScheduledTask], str | None]:
                with request.app.state.factory_owner_scope(project.user_id):
                    candidates, continuation, _ = store.list_owner_page(
                        project.user_id, after=project_cursor, limit=limit, kinds=("automation",)
                    )
                    loaded = {
                        task.id: task
                        for task in candidates
                        if task.project_id == project.id
                        and owns_scheduled_task(task, project.user_id)
                        and project_automation_read_allowed(request, task)
                    }
                return loaded, f"{continuation[0]}:{continuation[1]}" if continuation else None

            loaded, next_cursor = await asyncio.to_thread(read_project_page)
            task_ids = list(loaded)
        else:
            try:
                cursor = uuid.UUID(after).hex if after is not None else None
            except ValueError as exc:
                raise HTTPException(
                    status_code=422, detail="Invalid shared automations cursor"
                ) from exc
            principals = await asyncio.to_thread(permission_store.caller_principals, owner)
            task_ids, next_cursor = await asyncio.to_thread(
                permission_store.list_scheduled_tasks_shared_with,
                principals,
                limit=limit,
                after_scheduled_task_id=cursor,
            )
            loaded = await asyncio.to_thread(store.get_many, task_ids)
        tasks = [
            task
            for task_id in task_ids
            if (task := loaded.get(task_id)) is not None
            and task.state != "deleted"
            and task.kind == "automation"
            and task.user_id != owner
            and not is_proactive_task(task)
        ]
        ids = [task.id for task in tasks]
        # Reads one run per automation; a stale running run fails when its history is read.
        latest_runs = await asyncio.to_thread(store.list_latest_runs_for_tasks, ids)
        names = await _owner_display_names(tasks)
        hide_trigger_rrule = _hides_trigger_rrule(request)
        ownership = await asyncio.to_thread(request_managed_tasks, request, tasks)
        return await _encoded_task_list(
            lambda: {
                "scheduled_tasks": [
                    _to_response(
                        task,
                        managed_by=ownership.get(task.id),
                        shareable=scheduled_task_shareable(permission_store, task.id),
                        hide_trigger_rrule=hide_trigger_rrule,
                        last_run=latest_runs.get(task.id),
                        next_run_at=_next_run_at(task, request),
                        viewer_role="viewer",
                        owner_display_name=names.get(task.user_id or "", task.user_id),
                    )
                    for task in tasks
                ],
                "next_cursor": next_cursor,
            }
        )

    @router.get("/scheduled-tasks/{scheduled_task_id}")
    async def get_scheduled_task(
        request: Request,
        scheduled_task_id: str,
    ) -> dict[str, Any]:
        """Fetch a scheduled task the caller owns or that is shared with them.

        Anyone else gets 404. ``viewer_role`` says which, and a recipient also gets the
        owner's ``owner_display_name``. Agent scope permits matching projects,
        verified own-session targets and ordinary-project scope. Unfiled callers
        retain the owner's view; unverified callers require a bounded Factory check.
        """
        task, role = await _require_readable(request, scheduled_task_id)
        if agent_scope_enabled(request):
            source = await _agent_read_scope(request, _owner(request))
            if source is not None and not await asyncio.to_thread(
                _agent_visible_tasks, request, source, [task]
            ):
                raise OmnigentError("Scheduled task not found", code=ErrorCode.NOT_FOUND)
        stale = await asyncio.to_thread(store.list_stale_running_runs_for_tasks, [task.id])
        await asyncio.to_thread(force_fail_stale_runs, store, stale)
        latest_runs = await asyncio.to_thread(store.list_latest_runs_for_tasks, [task.id])
        owner_name = None
        if role == "owner":
            [task] = await _with_webhook_ids(request, [task])
        if role == "viewer":
            owner_name = (await _owner_display_names([task])).get(task.user_id or "", task.user_id)
        return _to_response(
            task,
            shareable=scheduled_task_shareable(permission_store, task.id),
            hide_trigger_rrule=_hides_trigger_rrule(request),
            last_run=latest_runs.get(task.id),
            next_run_at=_next_run_at(task, request),
            viewer_role=role,
            owner_display_name=owner_name,
            managed_by=(await asyncio.to_thread(request_managed_tasks, request, [task])).get(
                task.id
            ),
        )

    @router.get("/scheduled-tasks/{scheduled_task_id}/runs")
    async def list_scheduled_task_runs(
        request: Request,
        scheduled_task_id: str,
        limit: int = Query(default=100, ge=1, le=1000),
        after: str | None = Query(default=None),
    ) -> dict[str, Any]:
        """List the run history of a scheduled task the caller owns or that is shared with them.

        Anyone else gets 404, as for ``GET /scheduled-tasks/{id}``, so runs aren't
        enumerable across users. Runs come
        back most-recent-first (``scheduled_at DESC``); an empty history is an
        empty list.

        Someone it is shared with gets every run's times, status, ``error_code`` and
        ``conversation_id``, but none of its session's data: ``error_detail``, the
        ``conversation_*`` and ``viewer_*`` fields and ``session_cost_usd`` are null and
        ``conversation_pending_approvals`` is 0, since they may not be able to open
        that session.

        Cursor-paginated so history is never silently truncated: pass ``limit``
        (1-1000, default 100) and ``after`` (a prior page's ``next_cursor``).
        The response is ``{"runs": [...], "next_cursor": <id or null>}``; a
        ``null`` cursor marks the last page.

        Lazy-on-read backstop: before listing, force-fail any of this task's
        runs still ``running`` past the 6h max age (``incomplete``). Completion
        itself is event-driven (the ``_publish_status`` hook); this only
        catches a genuine orphan — a run whose terminal event never fired (host
        died mid-turn) — so the "every run eventually terminal" invariant holds
        without a background poll or startup sweep. Pure age check (no
        conversation I/O); a young in-flight run is untouched, and the
        conditional ``update_run`` never clobbers an already-terminal row.
        """
        _, role = await _require_readable(request, scheduled_task_id)
        runs, next_cursor = await asyncio.to_thread(
            store.list_runs, scheduled_task_id, limit=limit, after_id=after
        )
        if role != "viewer":
            for session_id in dict.fromkeys(run.conversation_id for run in runs):
                if session_id is not None:
                    await require_session_scope(request, session_id, "read")
        runs = await asyncio.to_thread(force_fail_stale_runs, store, runs)
        if role == "viewer":
            return {
                "runs": [_run_to_response(r, include_error_detail=False) for r in runs],
                "next_cursor": next_cursor,
            }
        # Read state is keyed by the caller's raw identity, as the session
        # read-state routes key it.
        viewer_id = require_user(request, auth_provider)
        # Batch-fetch conversation metadata for runs that produced a session so
        # the frontend can compute unread dots without per-row session GETs.
        # Runs without a conversation_id (skipped/failed) contribute null fields.
        conv_ids = [r.conversation_id for r in runs if r.conversation_id is not None]
        sessions = (
            await asyncio.to_thread(conversation_store.get_session_activity, conv_ids)
            if conv_ids
            else {}
        )
        live_counts = pending_elicitations.counts_for(list(sessions))
        # Only runner-bound sessions need the persisted cross-replica mirror.
        pending_counts = {
            sid: max(live_counts.get(sid, 0), session.pending_elicitation_count or 0)
            if session.runner_id is not None
            else live_counts.get(sid, 0)
            for sid, session in sessions.items()
        }
        pending_ids = [sid for sid, count in pending_counts.items() if count]
        liveness = (
            await asyncio.to_thread(liveness_lookup, pending_ids)
            if liveness_lookup is not None and pending_ids
            else {}
        )
        run_rows = []
        for r in runs:
            session = sessions.get(r.conversation_id) if r.conversation_id is not None else None
            if r.conversation_id is not None and session is not None:
                last_seen, explicit_unread, _ = _read_state_entry(viewer_id, r.conversation_id)
                pending_approvals = pending_counts[r.conversation_id]
                live = liveness.get(r.conversation_id)
                # A disconnected runner's persisted count can outlive its approval requests.
                if live is not None and not live.runner_online:
                    pending_approvals = 0
                # Runs sharing a continued session report its live activity only on
                # the run it's attributed to now; earlier runs keep their own outcome.
                is_current_run = session.current_run_id in (None, r.id)
                run_rows.append(
                    _run_to_response(
                        r,
                        conversation_updated_at=session.updated_at,
                        conversation_status=_list_status_with_starting(
                            _session_status_from_cache(r.conversation_id, session.live_status),
                            r.conversation_id,
                        )
                        if is_current_run
                        else None,
                        viewer_last_seen=last_seen,
                        viewer_unread=explicit_unread,
                        session_cost_usd=session.total_cost_usd,
                        conversation_pending_approvals=pending_approvals if is_current_run else 0,
                    )
                )
            else:
                run_rows.append(_run_to_response(r))
        return {
            "runs": run_rows,
            "next_cursor": next_cursor,
        }

    @router.get(
        "/scheduled-tasks/{scheduled_task_id}/run-steps",
        dependencies=[Depends(require_workflows)],
    )
    async def list_scheduled_task_run_steps(
        request: Request,
        scheduled_task_id: str,
        limit: int = Query(default=20, ge=1, le=50),
        after: str | None = Query(default=None),
    ) -> dict[str, Any]:
        """The plan steps of one page of a scheduled task's runs, for their timelines.

        Pages and authorizes like ``GET /scheduled-tasks/{id}/runs``, most recent first. Each
        run that wrote a plan lists its latest plan within that invocation and
        each step's newest status entry. The first plan's ID still guards actions.
        The response is ``{"runs": [{"run_id", "plan_id", "plan_graph_revision",
        "workflow_id", "plan_name", "is_current", "steps", "statuses"}], "next_cursor"}``.
        Plans are session content, so someone it is shared with always gets
        ``{"runs": [], "next_cursor": null}``.
        """
        from omnigent.server.session_journal import entry_to_response, open_store

        _, role = await _require_readable(request, scheduled_task_id)
        if role == "viewer":
            return {"runs": [], "next_cursor": None}
        runs, next_cursor = await asyncio.to_thread(
            store.list_runs, scheduled_task_id, limit=limit, after_id=after
        )
        journal = open_store(conversation_store)
        served = [run for run in runs if run.conversation_id is not None]
        for session_id in dict.fromkeys(run.conversation_id for run in served):
            assert session_id is not None
            await require_session_scope(request, session_id, "read")
        if journal is None or not served:
            return {"runs": [], "next_cursor": next_cursor}
        plans = await asyncio.to_thread(
            journal.run_start_plans, [(run.id, run.conversation_id or "") for run in served]
        )
        found = [(run, plan) for run, plan in zip(served, plans, strict=True) if plan is not None]
        latest_plans = await asyncio.to_thread(
            journal.run_latest_plans, [plan for _, plan in found]
        )
        revisions = await asyncio.to_thread(journal.plan_graph_revisions, latest_plans)
        statuses = await asyncio.to_thread(journal.plan_step_statuses, latest_plans)
        current_plans = await asyncio.to_thread(
            journal.current_run_plan_ids, [plan for _, plan in found]
        )
        sessions = await asyncio.to_thread(
            conversation_store.get_conversations, [plan.conversation_id for _, plan in found]
        )
        return {
            "runs": [
                {
                    "run_id": run.id,
                    "plan_id": plan.id,
                    "plan_graph_revision": revision,
                    "workflow_id": plan.workflow_id,
                    "plan_name": plan.content.get("name"),
                    "is_current": (
                        plan.id in current_plans
                        and (session := sessions.get(plan.conversation_id)) is not None
                        and session.labels.get(SCHEDULED_TASK_RUN_LABEL_KEY) == run.id
                        and not session.archived
                    ),
                    "steps": latest_plan.content.get("steps", []),
                    "statuses": [
                        entry_to_response(entry).model_dump(mode="json")
                        for entry in step_statuses.values()
                    ],
                }
                for (run, plan), latest_plan, revision, step_statuses in zip(
                    found, latest_plans, revisions, statuses, strict=True
                )
            ],
            "next_cursor": next_cursor,
        }

    @router.get("/scheduled-tasks/{scheduled_task_id}/run-pull-requests")
    async def list_scheduled_task_run_pull_requests(
        request: Request,
        scheduled_task_id: str,
        limit: int = Query(default=20, ge=1, le=50),
        after: str | None = Query(default=None),
    ) -> dict[str, Any]:
        """List stored PRs for a page of runs; shared viewers receive no session content."""
        from omnigent.server import session_pull_requests as server_prs

        _, role = await _require_readable(request, scheduled_task_id)
        empty: dict[str, Any] = {"runs": [], "refresh_pending": False, "next_cursor": None}
        if role == "viewer":
            return empty
        runs, next_cursor = await asyncio.to_thread(
            store.list_runs, scheduled_task_id, limit=limit, after_id=after
        )
        pull_request_store = server_prs.open_store(conversation_store)
        served = [run for run in runs if run.conversation_id is not None]
        for session_id in dict.fromkeys(run.conversation_id for run in served):
            assert session_id is not None
            await require_session_scope(request, session_id, "read")
        if pull_request_store is None or not served:
            return {**empty, "next_cursor": next_cursor}
        conversation_ids = list(dict.fromkeys(run.conversation_id or "" for run in served))
        stored = await asyncio.to_thread(pull_request_store.read_many, conversation_ids)
        # Only user links and legacy PRs need the session's initial run. A recorded
        # null run means the PR came from chat and belongs to no run.
        need_initial_run = [
            session_id
            for session_id, prs in stored.items()
            if any(not entry.run_recorded for entry in prs.entries)
        ]
        initial_runs = (
            await asyncio.to_thread(pull_request_store.initial_run_ids, need_initial_run)
            if need_initial_run
            else {}
        )
        now = time.time()
        refreshing: set[str] = set()
        rows: list[dict[str, Any]] = []
        for run in served:
            conversation_id = run.conversation_id or ""
            prs = stored.get(conversation_id)
            if prs is None:
                continue
            picked = server_prs.run_pull_requests(
                run.id, prs, created_session=initial_runs.get(conversation_id) == run.id
            )
            # A continued session can also hold stale PRs from chat or other pages.
            if conversation_id not in refreshing and server_prs.has_stale_state(
                replace(prs, entries=picked), now=now
            ):
                server_prs.request_refresh(conversation_id)
                refreshing.add(conversation_id)
            if picked:
                rows.append(
                    {
                        "run_id": run.id,
                        "pull_requests": [server_prs.entry_payload(entry) for entry in picked],
                    }
                )
        return {"runs": rows, "refresh_pending": bool(refreshing), "next_cursor": next_cursor}

    @router.get(
        "/scheduled-tasks/{scheduled_task_id}/run-stats", response_model=ScheduledTaskRunStats
    )
    async def get_scheduled_task_run_stats(
        request: Request,
        scheduled_task_id: str,
        days: int = Query(default=DEFAULT_RUN_STATS_DAYS, ge=1, le=MAX_RUN_STATS_DAYS),
        timezone: str | None = Query(
            default=None,
            max_length=64,
            description="IANA timezone whose calendar days to count in; the task's by default",
        ),
    ) -> ScheduledTaskRunStats:
        """Count a scheduled task's runs per day and outcome, for its run history chart.

        Authorizes like ``GET /scheduled-tasks/{id}/runs``: the owner and anyone it
        is shared with, who already see each run's time and status. Covers the last
        ``days`` calendar days (1-90, default 28) in ``timezone``, today included,
        and counts every run by the day it was scheduled for, retries and Run now
        requests included. A run that is queued, starting or running counts as
        ``in_progress``.

        One read counts at most the 10,000 runs scheduled latest in the range. If
        the range holds more, ``truncated`` is true and ``days`` starts at the day
        of the oldest run counted.

        Unlike the run list, this doesn't fail stale running runs; one counts as
        ``in_progress`` until a read of the task or its runs fails it.

        :raises OmnigentError: 404 for a task the caller can't read; 400 for a
            timezone that isn't a valid IANA name.
        :raises HTTPException: 501 if the store doesn't serve the chart.
        """
        task, _ = await _require_readable(request, scheduled_task_id)
        zone_name = timezone or task.timezone
        _validate_timezone_or_400(zone_name)
        dates, starts = run_stats_days(time.time(), ZoneInfo(zone_name), days)
        try:
            # One run past the limit tells a full range from a truncated one.
            runs = await asyncio.to_thread(
                store.list_run_statuses,
                task.id,
                since=starts[0],
                until=starts[-1],
                limit=MAX_RUN_STATS_RUNS + 1,
            )
        except NotImplementedError as exc:
            raise HTTPException(
                status_code=501, detail="run statistics are not supported"
            ) from exc
        day_counts, truncated = daily_run_counts(runs, dates, starts, MAX_RUN_STATS_RUNS)
        return ScheduledTaskRunStats.model_validate(
            {"timezone": zone_name, "days": day_counts, "truncated": truncated}
        )

    @router.post("/scheduled-tasks/{scheduled_task_id}/run", status_code=202)
    async def run_scheduled_task_now(
        request: Request,
        scheduled_task_id: str,
    ) -> dict[str, Any]:
        """Trigger an immediate fire of one of the caller's scheduled tasks.

        A manual override that reuses the SHARED scheduled-fire path (the same
        ``on_fire`` machinery — session create, owner grant, runner launch,
        prompt dispatch, run recording). Legacy timers fire through
        ``app.state.scheduled_task_run_now`` and share its process-local overlap
        guard. With ``automations_v2``, the request is recorded as a pending run
        that the host's owning replica claims and starts like any occurrence, so
        Run now gets the same lease, recovery, and host routing. Each request is
        its own run; it may overlap a scheduled one.

        Paused tasks ARE runnable here — run-now is an explicit manual override,
        so it does not require the ``active`` state the scheduler enforces.

        Fire-and-forget: like the scheduler, the session create + launch runs in
        the background, so this returns ``202 Accepted`` with the task id rather
        than the finished run. The new run row appears in the task's ``/runs``
        history and in the LIST endpoint's ``last_run_status``. Legacy timers
        return ``409`` when a fire for this task is already in flight. Both return
        ``503`` when the scheduler subsystem is not running.
        The database scheduler also returns ``run_id`` to identify the queued run.
        """
        owner = _owner(request)
        owner_id = None if owner == RESERVED_USER_LOCAL else owner
        task = await asyncio.to_thread(_require_owned, scheduled_task_id, owner_id)
        _refuse_timer(task)
        if webhooks.is_webhook(task.trigger_config):
            raise HTTPException(400, "A webhook requires an event")
        restricted = await require_automation_scope(request, task.session_id, task.project_id)
        await asyncio.to_thread(manager_mutation_guard, request, task, "run")
        authorized_session = task.session_id if restricted else None
        if getattr(request.app.state, "scheduled_task_dispatch_enabled", False):
            scheduler = _scheduler(request)
            if scheduler is None:
                raise OmnigentError(
                    "scheduled task scheduler is not running",
                    code=ErrorCode.RUNNER_UNAVAILABLE,
                )
            run = (
                await scheduler.run_now(task, authorized_session_id=authorized_session)
                if authorized_session
                else await scheduler.run_now(task)
            )
            if run is None:
                raise OmnigentError("Scheduled task not found", code=ErrorCode.NOT_FOUND)
            return {"triggered": True, "id": task.id, "run_id": run.id}
        run_now = getattr(request.app.state, "scheduled_task_run_now", None)
        if run_now is None:
            raise OmnigentError(
                "scheduled task scheduler is not running",
                code=ErrorCode.RUNNER_UNAVAILABLE,
            )
        started = (
            await run_now(task.workspace_id, task.id, authorized_session_id=authorized_session)
            if authorized_session
            else await run_now(task.workspace_id, task.id)
        )
        if not started:
            # The row exists (we just loaded it) and paused is allowed, so the
            # only skip reason is an already-in-flight fire for this task.
            raise OmnigentError(
                "a run for this scheduled task is already in flight",
                code=ErrorCode.CONFLICT,
            )
        return {"triggered": True, "id": task.id}

    @router.patch("/scheduled-tasks/{scheduled_task_id}")
    async def update_scheduled_task(
        request: Request,
        scheduled_task_id: str,
        body: UpdateScheduledTaskRequest,
    ) -> dict[str, Any]:
        """Update mutable fields of a task and re-sync the scheduler."""
        return await _update_task(request, scheduled_task_id, body, guarded=False)

    @router.patch("/scheduled-tasks/{scheduled_task_id}/guarded", include_in_schema=False)
    async def guarded_task_update(
        request: Request,
        scheduled_task_id: str,
        body: UpdateScheduledTaskRequest,
    ) -> dict[str, Any]:
        """Runner-only PATCH with an extra condition for an edit without a human review."""
        return await _update_task(request, scheduled_task_id, body, guarded=True)

    async def _update_task(
        request: Request,
        scheduled_task_id: str,
        body: UpdateScheduledTaskRequest,
        *,
        guarded: bool,
    ) -> dict[str, Any]:
        owner = _owner(request)
        agent_source_id = await asyncio.to_thread(
            require_agent_origin,
            request,
            action=_AGENT_AUTOMATION_ACTION,
            extra_label_keys=AUTOMATION_SOURCE_LABEL_KEYS,
            owner=owner,
            auth_provider=auth_provider,
            conversation_store=conversation_store,
            permission_store=permission_store,
            required=guarded,
        )
        owner_id = None if owner == RESERVED_USER_LOCAL else owner
        stored = await asyncio.to_thread(_require_owned, scheduled_task_id, owner_id)
        if webhooks.is_webhook(stored.trigger_config):
            if body.model_fields_set - {"state", "name", "prompt"}:
                raise HTTPException(400, "A webhook cannot change its original session or trigger")
            if body.state == "active":
                sender = await _webhook_sender(request, owner)
                if (stored.trigger_config or {}).get("sender") != sender:
                    raise HTTPException(403, "Webhook sender changed")
        elif webhooks.is_webhook(body.trigger_config):
            raise HTTPException(400, "Create a separate automation for a webhook")
        automation_scope_cache: dict[str, Any] = {}
        target_session_id = (
            body.session_id if "session_id" in body.model_fields_set else stored.session_id
        )
        full_session_id = (
            target_session_id
            if (body.session_mode or stored.session_mode) == "continue"
            and (
                "permission_mode" in body.model_fields_set
                or body.session_id is not None
                or (guarded and target_session_id != agent_source_id)
            )
            else None
        )
        load_automation_session = _automation_session_loader(full_session_id=full_session_id)
        automation_project = await asyncio.to_thread(
            request.app.state.agent_session_scope.automation_project, request
        )
        await require_automation_scope(
            request,
            stored.session_id,
            stored.project_id,
            rrule=stored.rrule,
            session_mode=stored.session_mode,
            agent_id=stored.agent_id,
            source_session_id=stored.source_session_id,
            automation_project=automation_project,
            existing_target=True,
            load_session=load_automation_session,
            cache=automation_scope_cache,
        )
        manager_guard = await asyncio.to_thread(manager_mutation_guard, request, stored, "edit")
        _refuse_timer(stored)
        _reject_proactive_agent(body.agent_id)
        existing = without_legacy_sandbox_workspace(stored)
        legacy_workspace = existing.workspace != stored.workspace
        if body.timezone is not None:
            _validate_timezone_or_400(body.timezone)
        # Policies stay out of the dump: their arguments are unchecked until validated,
        # and copying them here would be work on the loop that grows with their size.
        fields = body.model_dump(exclude_unset=True, exclude={"policies"})
        for name in ("session_mode", "mcp_services", "max_retries", "overlap_mode"):
            if fields.get(name) is None:
                fields.pop(name, None)

        # Keep the original PATCH for the locked check. Derived fields can depend on
        # the snapshot (for example, a fresh run clears the previous continuation).
        requested = fields.copy() if guarded else {}
        if guarded and "policies" in body.model_fields_set:
            raise OmnigentError("Policy changes require review.", code=ErrorCode.FORBIDDEN)

        def check_target(task: ScheduledTask) -> None:
            if not guarded:
                return
            if (
                agent_source_id is None
                or not owns_scheduled_task(task, owner_id)
                or task.permission_mode != existing.permission_mode
                or task.session_id != existing.session_id
                or task.session_mode != existing.session_mode
                or task.agent_id != existing.agent_id
                or task.project_id != existing.project_id
                or not owned_task_update_allowed(
                    task,
                    requested,
                    agent_source_id,
                    conversations=conversation_store,
                    permissions=permission_store,
                )
            ):
                raise OmnigentError(
                    "The task or its permission mode changed. Retry the edit for review.",
                    code=ErrorCode.CONFLICT,
                )

        if body.policies is not None:
            fields["policies"] = await _validated_policies(request, body.policies)
        _require_retry_support(request, fields.get("max_retries", 0))
        _require_overlap_mode_support(request, fields.get("overlap_mode", "allow"))
        derives_workflow_prompt = await _apply_workflow_update(request, existing, fields, owner)
        if await asyncio.to_thread(_align_stored_workflow, existing, fields):
            derives_workflow_prompt = True
        # Whether a new agent needs the prompt's skill prefix rewritten was decided on the
        # snapshot, so a workflow attached since then conflicts too.
        if fields.get("agent_id") not in (None, existing.agent_id):
            derives_workflow_prompt = True
        target_session_mode = fields.get("session_mode", existing.session_mode)
        # The caller's own changes, before the ones derived below.
        requested_session = {
            name: fields[name]
            for name in ("prompt", "session_mode", "session_id", "workflow_id")
            if name in fields
        }
        # Checked on this snapshot, then again on the locked row for a concurrent edit.
        workflow_checks: dict[tuple[str, str, str | None], str | None] = {}
        snapshot_change = _workflow_reuse_change(existing, requested_session)
        if snapshot_change is not None:
            workflow_checks[snapshot_change] = await _workflow_reuse_problem(*snapshot_change)
            _refuse_workflow_reuse(workflow_checks[snapshot_change])
        if body.prompt is not None and body.prompt != existing.prompt:
            await _require_runnable_workflow(request, body.prompt, owner)
        joined_reminder = joins_session_sandbox(existing)
        if joined_reminder:
            for name in _PLACEMENT_FIELDS:
                # Resending where the reminder runs doesn't move it.
                if name in fields and fields[name] == getattr(existing, name):
                    del fields[name]
        # A reminder in its session's sandbox stays there unless the update moves it.
        keeps_session_sandbox = joined_reminder and not _PLACEMENT_FIELDS.intersection(fields)
        if joined_reminder and not keeps_session_sandbox:
            # Moved, it no longer runs on the session's sandbox host.
            fields.setdefault("host_id", None)
        target_execution = fields.get("execution_target") or existing.execution_target
        if fields.get("trigger_config") is not None:
            if body.rrule is not None:
                raise OmnigentError(_TRIGGER_WITH_RRULE_MSG, code=ErrorCode.INVALID_INPUT)
            fields["trigger_config"] = _validate_trigger_or_400(
                request,
                fields["trigger_config"],
                session_mode=target_session_mode,
                execution_target=target_execution,
            )
            await require_scoped_trigger_projects(request, fields["trigger_config"])
            # The scheduled task becomes an event-triggered one, which keeps the server's rule.
            fields["rrule"] = EVENT_TRIGGER_RULE
        elif "trigger_config" in fields:
            if existing.trigger_config is not None and body.rrule is None:
                raise OmnigentError(
                    "Removing the event trigger needs the rrule of the schedule that replaces it",
                    code=ErrorCode.INVALID_INPUT,
                )
        elif existing.trigger_config is not None:
            if body.rrule == existing.rrule:
                # An editor resends the rule it was shown; unchanged, it's no edit.
                fields.pop("rrule", None)
            elif body.rrule is not None:
                raise OmnigentError(
                    "An event-triggered automation has no schedule; set trigger_config to null "
                    "with an rrule to give it one",
                    code=ErrorCode.INVALID_INPUT,
                )
            if {"session_mode", "execution_target"}.intersection(fields):
                _validate_trigger_or_400(
                    request,
                    existing.trigger_config,
                    session_mode=target_session_mode,
                    execution_target=target_execution,
                )
        if body.rrule is not None:
            await _validate_rrule_or_400(
                body.rrule, allow_single_fire=one_time_schedules_supported(request)
            )
        if target_session_mode == "new":
            if fields.get("session_id") is not None:
                raise OmnigentError(_SESSION_ID_WITHOUT_CONTINUE_MSG, code=ErrorCode.INVALID_INPUT)
            fields["session_id"] = None
        target_agent_id = fields.get("agent_id") or existing.agent_id
        agent_changed = target_agent_id != existing.agent_id
        if existing.source_session_id is not None and target_session_mode != "new":
            raise OmnigentError(_SOURCE_SESSION_CONTINUE_MSG, code=ErrorCode.INVALID_INPUT)
        new_copy: Agent | None = None
        if agent_changed:
            # A harness switch invalidates the per-agent settings stored beside
            # it: model ids and permission vocabularies belong to the harness.
            # Clear whichever the caller did not resend so a switched task never
            # fires the new harness with the old one's flags.
            for stale in ("model_override", "reasoning_effort", "permission_mode"):
                fields.setdefault(stale, None)
        if {"model_override", "reasoning_effort"}.intersection(fields):
            model_override, reasoning_effort = validate_session_model_metadata(
                model_override=fields.get("model_override", existing.model_override),
                reasoning_effort=fields.get("reasoning_effort", existing.reasoning_effort),
            )
            if "model_override" in fields:
                fields["model_override"] = model_override
            if "reasoning_effort" in fields:
                fields["reasoning_effort"] = reasoning_effort
        if "permission_mode" in fields:
            new_mode = validate_scheduled_permission_mode(fields["permission_mode"])
            fields["permission_mode"] = new_mode
        if "mcp_services" in fields or (
            existing.mcp_services
            and (
                agent_changed
                or target_execution != existing.execution_target
                or fields.get("session_mode", existing.session_mode) != existing.session_mode
            )
        ):
            # A rebound agent, or a change of where the next run lands (a sandbox
            # in place of a host, or a new sandbox in place of the one a continuing
            # task keeps), must still accept the services the task keeps.
            mcp_agent = await validate_session_agent(
                user_id=owner_id,
                agent_id=target_agent_id,
                agent_store=agent_store,
                permission_store=permission_store,
                conversation_store=conversation_store,
            )
            # A continuing sandbox task's next run joins the sandbox it already has.
            continues_in_sandbox = (
                target_execution == "managed_sandbox"
                and fields.get("session_mode", existing.session_mode) == "continue"
            )
            next_sandbox = (
                continued_task_sandbox_host_id(existing)
                if keeps_session_sandbox
                else continued_sandbox_host_id(existing.id, existing.workspace_id)
            )
            fields["mcp_services"] = await _validated_mcp_services(
                request,
                list(fields.get("mcp_services", existing.mcp_services)),
                mcp_agent,
                owner,
                target_execution,
                next_sandbox if continues_in_sandbox else None,
            )
        switching_to_managed = target_execution == "managed_sandbox"
        if (
            not switching_to_managed
            and "workspace" in fields
            and "workspace" in body.model_fields_set
            and fields.get("workspace") is None
        ):
            # Target-dependent validation retains the schema's original 422 response.
            raise RequestValidationError(
                [
                    {
                        "type": "value_error",
                        "loc": ("body",),
                        "msg": "Value error, workspace cannot be null",
                        "input": await request.json(),
                        "ctx": {"error": ValueError("workspace cannot be null")},
                    }
                ]
            )
        # Check the effective target even when the PATCH omits execution_target.
        if switching_to_managed and fields.get("host_id") is not None:
            raise OmnigentError(
                _MANAGED_SANDBOX_WITH_HOST_MSG,
                code=ErrorCode.INVALID_INPUT,
            )
        target_changed = target_execution != existing.execution_target
        if switching_to_managed and fields.get("base_branch") is None:
            fields["base_branch"] = None
        try:
            _validate_worktree_target(
                fields.get("base_branch", existing.base_branch),
                target_execution,
                fields.get("host_id", existing.host_id),
                fields.get("workspace", None if target_changed else existing.workspace),
            )
        except ValueError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
        harmless_pause = automation_project is not None and is_plain_automation_pause(
            body.model_dump(exclude_unset=True), existing
        )
        validate_placement = (
            agent_changed
            or bool({"workspace", "host_id", "execution_target"}.intersection(fields))
            or (
                "project_id" in fields
                and target_execution == "managed_sandbox"
                and (deployment := getattr(request.app.state, "sandbox_config", None)) is not None
                and deployment.factory_allowed_providers is not None
            )
        )
        mode = fields.get("permission_mode", existing.permission_mode)
        # A one-time continuation can gain or lose its fixed harness on an edit.
        one_time = is_one_time_rule(fields.get("rrule") or existing.rrule)
        fixed_session_id = fields.get("session_id", existing.session_id) if one_time else None
        previous_session_id = existing.session_id if is_one_time_rule(existing.rrule) else None
        fixed_session_changed = fixed_session_id != previous_session_id or (
            previous_session_id is not None and bool(_SESSION_BOUND_FIELDS.intersection(fields))
        )
        validate_harness = not harmless_pause and (
            validate_placement
            or "permission_mode" in fields
            or (mode is not None and fixed_session_changed)
        )
        check_in_launch_inputs = (
            validate_harness
            and validate_placement
            and target_execution == "connected_host"
            and not keeps_session_sandbox
            and fields.get("host_id", existing.host_id) is not None
        )
        if body.host_id is not None and not check_in_launch_inputs:
            await check_request_host(
                request, None if auth_provider is None else owner, body.host_id
            )
        project = None
        if "project_id" in fields or validate_placement:
            project = await _launch_project(
                owner,
                fields.get("project_id", existing.project_id),
                assigned="project_id" in fields,
                loaded=automation_project,
            )
            if "project_id" in fields and project is not None:
                fields["project_id"] = project.id
        agent = None
        if validate_harness:
            if validate_placement:
                agent, workspace, _, _ = await _validate_launch_inputs(
                    request,
                    owner=owner,
                    agent_id=target_agent_id,
                    host_id=None
                    if switching_to_managed
                    else fields.get("host_id", existing.host_id),
                    workspace=(
                        fields.get("workspace", None if target_changed else existing.workspace)
                    ),
                    model_override=fields.get("model_override", existing.model_override),
                    reasoning_effort=fields.get("reasoning_effort", existing.reasoning_effort),
                    execution_target=target_execution,
                    project=project,
                    body_host_id=body.host_id if check_in_launch_inputs else None,
                    joins_session_sandbox=keeps_session_sandbox,
                )
                if switching_to_managed and not keeps_session_sandbox:
                    # A sandbox has no pinned host; its workspace is a repository URL.
                    fields["host_id"] = None
                if "workspace" in fields or target_changed:
                    fields["workspace"] = workspace
            else:
                agent = await _target_agent(existing, fields, owner)
        if legacy_workspace:
            fields.setdefault("workspace", None)
        if "session_id" not in fields and any(
            name in fields and fields[name] != getattr(existing, name)
            for name in _SESSION_BOUND_FIELDS
        ):
            fields["session_id"] = None
        # The task as this update leaves it, for checks against the session it continues.
        continuing = replace(
            existing,
            **{
                name: fields[name]
                for name in (
                    "agent_id",
                    "host_id",
                    "workspace",
                    "base_branch",
                    "execution_target",
                    "permission_mode",
                    "session_mode",
                    "session_id",
                )
                if name in fields
            },
        )
        if guarded:
            await asyncio.to_thread(check_target, existing)
        if (
            automation_target(continuing) != automation_target(stored)
            or fields.get("project_id", existing.project_id) != stored.project_id
            or fields.get("rrule", existing.rrule) != stored.rrule
        ):
            await require_automation_scope(
                request,
                continuing.session_id,
                fields.get("project_id", existing.project_id),
                rrule=fields.get("rrule", existing.rrule),
                session_mode=continuing.session_mode,
                agent_id=continuing.agent_id,
                source_session_id=continuing.source_session_id,
                automation_project=automation_project,
                existing_target=True,
                load_session=load_automation_session,
                cache=automation_scope_cache,
            )
        continuation_loader = (
            load_automation_session
            if full_session_id is not None and full_session_id == continuing.session_id
            else None
        )
        picked = None
        if fields.get("session_id") is not None or (
            guarded and continuing.continues_session and continuing.session_id != agent_source_id
        ):
            picked = await _require_continuable(
                request, continuing, load_session=continuation_loader, cache=automation_scope_cache
            )
            _require_mcp_services_fit_session(
                request, picked, fields.get("mcp_services", existing.mcp_services)
            )
            # The session cannot move, so the task routes every run to its host.
            if (
                fields.get("host_id", existing.host_id) is None
                and fields.get("execution_target", existing.execution_target) != "managed_sandbox"
            ):
                fields["host_id"] = picked.host_id
        elif continuing.continues_session and (
            "permission_mode" in fields or (one_time and mode is not None and validate_harness)
        ):
            picked = await _require_mode_fits_session(
                request, continuing, load_session=continuation_loader
            )
        await asyncio.to_thread(
            _check_agent_mode,
            request,
            fields,
            automation_project,
            stored=existing,
            check_mode="permission_mode" in body.model_fields_set,
            harmless=harmless_pause,
            loaded_agent=agent,
            loaded_session=picked,
            load_session=load_automation_session,
        )
        if agent is not None:
            source = None
            if existing.source_session_id is not None:
                source = await asyncio.to_thread(
                    conversation_store.get_conversation, existing.source_session_id
                )
            await _validate_task_harness(
                agent,
                mode,
                source=source,
                continues_session=continuing.continues_session,
                one_time_session=picked if one_time else None,
                existing=existing,
            )
            # A picked session keeps the agent it runs, so the task takes no copy.
            if agent_changed and fields.get("session_id") is None:
                bound = await _bind_agent(agent, owner_id)
                fields["agent_id"] = bound.id
                new_copy = bound if bound.id != agent.id else None
        cancellation: asyncio.CancelledError | None = None
        # Rechecked under the task's lock, so a grant made meanwhile counts.
        shared_target_guard = agent_shared_target_guard(request, fields, permission_store)

        def guard(locked: ScheduledTask) -> None:
            check_target(locked)
            if manager_guard is not None:
                manager_guard(locked)
            if agent_scope_enabled(request):
                locked_scope_cache: dict[str, Any] = {}
                load_locked_session = _automation_session_loader()
                locked_project = (
                    request.app.state.agent_session_scope.automation_project(
                        request, automation_project, fresh=True
                    )
                    if automation_project is not None
                    else None
                )
                for target, rule in (
                    (automation_target(locked), locked.rrule),
                    ({**automation_target(locked), **fields}, fields.get("rrule", locked.rrule)),
                ):
                    request.app.state.agent_session_scope.require_automation(
                        request,
                        target["session_id"],
                        target["project_id"],
                        rrule=rule,
                        session_mode=target["session_mode"],
                        agent_id=target["agent_id"],
                        source_session_id=target["source_session_id"],
                        automation_project=locked_project,
                        existing_target=True,
                        load_session=load_locked_session,
                        cache=locked_scope_cache,
                    )
                _check_agent_mode(
                    request,
                    fields,
                    locked_project,
                    stored=locked,
                    check_mode="permission_mode" in body.model_fields_set,
                    harmless=is_plain_automation_pause(
                        body.model_dump(exclude_unset=True), locked
                    ),
                    load_session=load_locked_session,
                )
            if shared_target_guard is not None:
                shared_target_guard(locked)
            # Checked on the snapshot: if the prompt or workflow changed since, refuse what
            # the snapshot decided, and a write that would split the workflow from its prompt.
            if (locked.prompt, locked.workflow_id) != (existing.prompt, existing.workflow_id) and (
                derives_workflow_prompt or _breaks_workflow_prompt(locked, fields)
            ):
                raise OmnigentError(_WORKFLOW_CHANGED_MSG, code=ErrorCode.CONFLICT)
            # Another update may have changed the prompt or session mode since the snapshot.
            locked_change = _workflow_reuse_change(locked, requested_session)
            if locked_change is not None:
                if locked_change not in workflow_checks:
                    workflow_checks[locked_change] = workflow_session_reuse_error(*locked_change)
                _refuse_workflow_reuse(workflow_checks[locked_change])

        # Hold the task's registration lock from before the write commits
        # until the scheduler sync: between them the write settles on a
        # worker, and a create still finalizing this task must not be
        # overwritten by the snapshot this request registered afterwards
        # (update drops and re-adds the job; add does the same). A
        # cancellation while waiting must not leak the agent copy bound
        # above; the copy a successful update binds is kept.
        registration = _task_lock(scheduled_task_id)
        try:
            await registration.acquire()
        except BaseException as exc:
            if new_copy is not None:
                try:
                    await await_joined(asyncio.to_thread(agent_store.delete, new_copy.id))
                except Exception as cleanup_exc:
                    raise exc from cleanup_exc
            raise exc
        try:
            try:
                # Inside the try, so a refusal deletes the agent copy bound above.
                if (
                    keeps_session_sandbox
                    and existing.kind == "reminder"
                    and not fits_reminder(
                        replace(continuing, rrule=fields.get("rrule", existing.rrule))
                    )
                ):
                    raise OmnigentError(
                        _SESSION_SANDBOX_REMINDER_MSG, code=ErrorCode.INVALID_INPUT
                    )
                # On the derived fields, so a session the update clears counts as a change.
                await require_agent_keeps_shared_target(
                    request, fields, existing, permission_store
                )
                # Off the event loop: a deployment's store may call out while it writes.
                updating = asyncio.ensure_future(
                    asyncio.to_thread(
                        store.update,
                        scheduled_task_id,
                        expected_schedule=existing,
                        guard=guard,
                        **fields,
                    )
                )
                try:
                    updated = await asyncio.shield(updating)
                except asyncio.CancelledError as cancelled:
                    # The write runs on; settle it as usual, then let the cancel propagate.
                    cancellation = cancelled
                    await await_cleanup_task(updating)
                    updated = updating.result()
                if updated is None:
                    raise OmnigentError("Scheduled task not found", code=ErrorCode.NOT_FOUND)
            except Exception as exc:
                # The task never bound the copy, so nothing else uses it.
                try:
                    if new_copy is not None:
                        await await_joined(asyncio.to_thread(agent_store.delete, new_copy.id))
                finally:
                    if cancellation is not None:
                        raise cancellation from exc
                if isinstance(exc, RRuleSearchError):
                    raise OmnigentError(
                        "Could not calculate the next run time for this schedule. "
                        "Your changes were not saved.",
                        code=ErrorCode.INVALID_INPUT,
                    ) from exc
                raise
            scheduler = _scheduler(request)
            if scheduler is not None and not getattr(
                request.app.state, "scheduled_task_dispatch_enabled", False
            ):
                scheduler.update(updated)
            session_triggers.invalidate_tasks()
            if policy_store is not None:
                # Joined: a cancelled request must not leave this write running after
                # the lock is released, where a later update's write could precede it.
                await await_joined(
                    _update_continued_session_policies(existing, updated, "policies" in fields)
                )
            if cancellation is not None:
                raise cancellation
            [updated] = await _with_webhook_ids(request, [updated])
            latest_runs = await asyncio.to_thread(store.list_latest_runs_for_tasks, [updated.id])
            return _to_response(
                updated,
                shareable=scheduled_task_shareable(permission_store, updated.id),
                hide_trigger_rrule=_hides_trigger_rrule(request),
                last_run=latest_runs.get(updated.id),
                next_run_at=_next_run_at(updated, request),
            )
        finally:
            registration.release()

    @router.patch("/scheduled-tasks/{scheduled_task_id}/trigger-subscription")
    async def update_trigger_subscription(
        request: Request,
        scheduled_task_id: str,
        body: UpdateTriggerSubscriptionRequest,
    ) -> dict[str, Any]:
        """Update only the filter/mute conditions of an ``omnigent`` event trigger.

        When called from an agent session, the server requires a verified calling
        session and allows edits only to an ``omnigent`` trigger that continues
        that exact session. Safety events (:data:`UNMUTABLE_EVENTS`) can never be
        suppressed by per-session muting.
        """
        owner = _owner(request)
        owner_id = None if owner == RESERVED_USER_LOCAL else owner
        caller_session_id: str | None = None
        if request_from_agent(request):
            caller_session_id = await asyncio.to_thread(
                require_agent_origin,
                request,
                action="Trigger subscription updates",
                owner=owner,
                auth_provider=auth_provider,
                conversation_store=conversation_store,
                permission_store=permission_store,
                required=True,
            )
        stored = await asyncio.to_thread(_require_owned, scheduled_task_id, owner_id)
        _refuse_timer(stored)
        if not _session_triggers_enabled(request):
            raise OmnigentError(
                "Event-triggered automations are not enabled on this server "
                "(features automations_v2 and session_triggers).",
                code=ErrorCode.INVALID_INPUT,
            )

        def _check_target(task: ScheduledTask) -> SessionTriggerConfig:
            if caller_session_id is not None and (
                task.session_mode != "continue" or task.session_id != caller_session_id
            ):
                raise OmnigentError(
                    "A session may only update the trigger subscription of an omnigent "
                    "automation that continues it.",
                    code=ErrorCode.FORBIDDEN,
                )
            parsed = parse_session_trigger(task.trigger_config)
            if parsed is None:
                raise OmnigentError(
                    "This automation does not use an omnigent event trigger.",
                    code=ErrorCode.INVALID_INPUT,
                )
            return parsed

        _check_target(stored)
        # A project-scoped agent may not widen what an event trigger lets it hear of.
        await require_automation_scope(
            request, stored.session_id, stored.project_id, rrule=stored.rrule
        )
        patch_fields = body.model_dump(exclude_unset=True)
        updated: ScheduledTask | None = None
        # Merged into the trigger as read; a concurrent edit makes the write a conflict,
        # so the merge is redone on the trigger as it is then.
        for attempt in range(_SUBSCRIPTION_UPDATE_ATTEMPTS):
            current = (
                stored
                if attempt == 0
                else await asyncio.to_thread(_require_owned, scheduled_task_id, owner_id)
            )
            current_config = _check_target(current)
            try:
                next_config = apply_trigger_subscription_update(current_config, patch_fields)
            except (ValidationError, ValueError) as exc:
                raise OmnigentError(
                    f"invalid trigger subscription update: {exc}", code=ErrorCode.INVALID_INPUT
                ) from exc
            next_trigger = _validate_trigger_or_400(
                request,
                next_config.model_dump(exclude_none=True),
                session_mode=current.session_mode,
                execution_target=current.execution_target,
            )
            # The merged trigger, with any cleared filter, must stay in a scoped agent's projects.
            await require_scoped_trigger_projects(request, next_trigger)
            # This route needs no approval, so it only mutes and narrows; a wider trigger
            # starts unattended runs the person never approved.
            widened = widened_conditions(current_config, next_config)
            if widened:
                raise OmnigentError(
                    "This update would widen the trigger ("
                    + ", ".join(widened)
                    + "). Widening needs the person's approval: change trigger_config "
                    "with sys_scheduled_task_update instead.",
                    code=ErrorCode.FORBIDDEN,
                )

            def guard(locked: ScheduledTask) -> None:
                _check_target(locked)

            try:
                async with _task_lock(scheduled_task_id):
                    try:
                        # Joined, so a cancelled request still holds the lock until the
                        # write settles, and the cache is forgotten even then.
                        updated = await await_joined(
                            asyncio.to_thread(
                                store.update,
                                scheduled_task_id,
                                expected_schedule=current,
                                guard=guard,
                                trigger_config=next_trigger,
                            )
                        )
                    finally:
                        session_triggers.invalidate_tasks()
            except OmnigentError as exc:
                if exc.code != ErrorCode.CONFLICT or attempt + 1 == _SUBSCRIPTION_UPDATE_ATTEMPTS:
                    raise
                continue
            break
        if updated is None:
            raise OmnigentError("Scheduled task not found", code=ErrorCode.NOT_FOUND)
        return {
            "id": updated.id,
            "trigger_config": updated.trigger_config,
            "unmutable_events": sorted(UNMUTABLE_EVENTS),
        }

    @router.delete("/scheduled-tasks/{scheduled_task_id}")
    async def delete_scheduled_task(
        request: Request,
        scheduled_task_id: str,
    ) -> dict[str, Any]:
        """Check ownership, then delete the task and history in a worker thread.

        Remove the timer after deletion.
        """
        owner = _owner(request)
        owner_id = None if owner == RESERVED_USER_LOCAL else owner
        task = await asyncio.to_thread(_require_owned, scheduled_task_id, owner_id)
        automation_project = await asyncio.to_thread(
            request.app.state.agent_session_scope.automation_project, request
        )
        await require_automation_scope(
            request,
            task.session_id,
            task.project_id,
            session_mode=task.session_mode,
            agent_id=task.agent_id,
            source_session_id=task.source_session_id,
            automation_project=automation_project,
            existing_target=True,
        )
        manager_guard = await asyncio.to_thread(manager_mutation_guard, request, task, "delete")
        from omnigent.stores.conversation_store import SCHEDULED_TASK_SOURCE_LABEL_KEY

        copy_id = task.source_session_id
        if copy_id is not None and (
            await asyncio.to_thread(conversation_store.get_conversation, copy_id) is None
        ):
            copy_id = None

        def guard(locked: ScheduledTask) -> None:
            if manager_guard is not None:
                manager_guard(locked)
            if agent_scope_enabled(request):
                locked_project = (
                    request.app.state.agent_session_scope.automation_project(
                        request, automation_project, fresh=True
                    )
                    if automation_project is not None
                    else None
                )
                request.app.state.agent_session_scope.require_automation(
                    request,
                    locked.session_id,
                    locked.project_id,
                    session_mode=locked.session_mode,
                    agent_id=locked.agent_id,
                    source_session_id=locked.source_session_id,
                    automation_project=locked_project,
                    existing_target=True,
                )

        # Hold the task's registration lock from before the source session's
        # label is cleared until the scheduler forgets the task: the delete
        # settles on a worker, and a create still finalizing this task must
        # not re-arm what this request removed. A cancellation while waiting
        # leaves the label and the automation exactly as they were.
        async with _task_lock(scheduled_task_id):
            if copy_id is not None:
                # The copy stays, like a run's session, but no longer belongs to an automation.
                # Cleared first: if that fails, the automation and its label stay for a retry.
                await asyncio.to_thread(
                    conversation_store.delete_label, copy_id, SCHEDULED_TASK_SOURCE_LABEL_KEY
                )
            try:
                await asyncio.to_thread(store.delete, scheduled_task_id, guard=guard)
            except Exception:
                if copy_id is not None:
                    # The automation stays, so its copy goes on naming it.
                    with contextlib.suppress(Exception):
                        await asyncio.to_thread(
                            conversation_store.set_labels,
                            copy_id,
                            {SCHEDULED_TASK_SOURCE_LABEL_KEY: task.id},
                        )
                raise
            # After the task, so a grant racing the delete is refused rather than left behind.
            await delete_task_grants(permission_store, scheduled_task_id)
            scheduler = _scheduler(request)
            if scheduler is not None and not getattr(
                request.app.state, "scheduled_task_dispatch_enabled", False
            ):
                scheduler.remove(scheduled_task_id)
            session_triggers.invalidate_tasks()
            return {"deleted": True, "id": scheduled_task_id}

    def _load_owned_by_caller(request: Request, scheduled_task_id: str) -> ScheduledTask:
        owner = _owner(request)
        task = _require_owned(scheduled_task_id, None if owner == RESERVED_USER_LOCAL else owner)
        # A grant would also share the timer's session.
        _refuse_timer(task)
        return task

    register_scheduled_task_permissions_routes(
        router,
        load_owned_task=_load_owned_by_caller,
        conversation_store=conversation_store,
        permission_store=permission_store,
        auth_provider=auth_provider,
    )

    # Agent timers are a session primitive, so the per-request automations gate
    # doesn't hide them; they still need the database scheduler.
    timers = APIRouter()

    async def _timer_session(
        request: Request,
        session_id: str,
        *,
        label_keys: tuple[str, ...] | None = None,
    ) -> tuple[str | None, Conversation]:
        """Authorize timer access using the session's permissions.

        :returns: The timer owner, ``None`` for the local user as on every task, and
            the session.
        """
        user_id = require_user(request, auth_provider)
        access = await require_access_and_level(
            user_id,
            session_id,
            LEVEL_EDIT,
            permission_store,
            conversation_store,
            label_keys=label_keys,
        )
        conv = access.conversation or await asyncio.to_thread(
            conversation_store.get_conversation, session_id, label_keys=label_keys
        )
        if conv is None:
            raise OmnigentError("Session not found", code=ErrorCode.NOT_FOUND)
        return (None if user_id == RESERVED_USER_LOCAL else user_id), conv

    # A session remembers its running /loop in a label holding its timer's id,
    # changed by compare-and-swap, so clients arming or stopping at once, on any
    # replica, agree on which loop runs without listing timers.
    _LOOP_STOP_ATTEMPTS = 5
    _LOOP_SUPERSEDED = (
        "This chat continued in a new session, so a loop can't run here; run /loop there"
    )

    async def _running_loop(conv: Conversation, timer_id: str | None) -> ScheduledTask | None:
        """Load a live loop belonging to this session."""
        if not timer_id:
            return None
        task = await asyncio.to_thread(store.get, timer_id)
        if (
            task is None
            or task.kind != "timer"
            or task.state not in ("active", "paused")
            or task.session_id != conv.id
            or timer_origin(task.name) != "loop"
        ):
            return None
        return task

    # Called by the runner's timer tools, so hidden from the public API reference.
    @timers.post(
        "/sessions/{session_id}/timers",
        status_code=201,
        include_in_schema=False,
        # The reply is a saved timer, or a JSONResponse telling the runner to keep it.
        response_model=None,
    )
    async def set_session_timer(
        request: Request, session_id: str, body: dict[str, Any]
    ) -> dict[str, Any] | JSONResponse:
        """Save a ``sys_timer_set`` timer: a hidden wake into this session.

        One scheduled task holds the timer, so it survives runner and server restarts,
        and its ID is the ``timer_id``. The first firing falls on the whole second at or
        after ``seconds`` from now, so it never comes early; a repeating timer then fires
        every ``seconds`` rounded up to a whole second. Firings that come due while the
        server is down make one late firing when it is back, not one each. A sub-agent's
        or side chat's timer isn't saved: the reply, ``200`` with ``durable`` false and a
        ``reason``, tells the runner to keep it in memory.

        :param body: ``{"seconds": number, "repeat": bool, "note": str | null}``, checked
            like the tool's arguments, e.g. ``{"seconds": 120, "repeat": true}``, plus an
            optional ``origin``: ``"loop"`` marks the web composer's ``/loop`` timer, whose
            ``note`` (required) is the prompt each firing sends visibly and which replaces
            the running loop in this session (``docs/AUTOMATIONS.md``). A loop
            must repeat, at most every ``LOOP_MAX_INTERVAL_SECONDS``; any other origin
            is refused. An optional ``created_by`` names the user whose turn set the timer;
            a timer set by anyone other than the caller is not saved (``durable`` false).
        :returns: ``durable`` true, ``timer_id``, ``status`` ``"scheduled"``, the UTC
            ``fire_at`` of the first firing, ``interval_seconds`` for a repeating timer
            (else ``None``), the ``seconds``, ``repeat``, ``note`` and ``origin`` it was
            set with, and for a loop the ``replaced_timer_id`` it replaced (or ``None``).
        :raises OmnigentError: 400 for bad arguments, a delay under
            ``DURABLE_TIMER_MIN_SECONDS``, an archived or closed session, or a server with
            timers off (no database scheduler, or the ``session_timers`` feature off);
            403/404 as for posting a message.
        """
        if not getattr(request.app.state, "session_timers_enabled", False):
            raise OmnigentError(
                "Timers are off on this server: they need the database scheduler and the "
                "session_timers feature",
                code=ErrorCode.INVALID_INPUT,
            )
        unknown = sorted(set(body) - {"seconds", "repeat", "note", "origin", "created_by"})
        if unknown:
            raise OmnigentError(
                f"unknown timer fields: {', '.join(unknown)}", code=ErrorCode.INVALID_INPUT
            )
        origin = body.get("origin")
        created_by = body.get("created_by")
        if created_by is not None and not isinstance(created_by, str):
            raise OmnigentError("created_by must be a string", code=ErrorCode.INVALID_INPUT)
        if origin == "loop" and not request.app.state.feature_flags.enabled(Feature.SESSION_LOOPS):
            raise OmnigentError(
                "Loop creation is disabled on this server", code=ErrorCode.INVALID_INPUT
            )
        if origin is not None and origin != "loop":
            raise OmnigentError("origin must be 'loop'", code=ErrorCode.INVALID_INPUT)
        validated = validate_timer_set_args(
            {k: v for k, v in body.items() if k not in ("origin", "created_by")}
        )
        if isinstance(validated, str):
            raise OmnigentError(validated, code=ErrorCode.INVALID_INPUT)
        seconds, repeat, note = validated
        if origin is not None and not note:
            raise OmnigentError(
                "a loop needs a note: the prompt it repeats", code=ErrorCode.INVALID_INPUT
            )
        if origin is not None and note and reserves_event_trigger_header(note):
            raise OmnigentError(_RESERVED_PROMPT_MSG, code=ErrorCode.INVALID_INPUT)
        if origin is not None and not repeat:
            raise OmnigentError(
                "a loop repeats: repeat must be true", code=ErrorCode.INVALID_INPUT
            )
        if origin is not None and seconds > LOOP_MAX_INTERVAL_SECONDS:
            raise OmnigentError(
                f"a loop repeats at most every {LOOP_MAX_INTERVAL_SECONDS} seconds (7 days)",
                code=ErrorCode.INVALID_INPUT,
            )
        durable_min_seconds = resolve_durable_timer_min_seconds()
        if seconds < durable_min_seconds:
            raise OmnigentError(
                f"The server saves timers of at least {durable_min_seconds:g} seconds; "
                "the runner keeps shorter ones",
                code=ErrorCode.INVALID_INPUT,
            )
        user_id, conv = await _timer_session(request, session_id)
        if conv.archived:
            raise OmnigentError(
                "This session is archived, so it can't take timers",
                code=ErrorCode.INVALID_INPUT,
            )
        if is_session_closed(conv.labels, conv.title, conversation_id=conv.id):
            raise OmnigentError(
                "This session is closed to new messages, so it can't take timers",
                code=ErrorCode.INVALID_INPUT,
            )
        if origin is not None and LOOP_TIMER_SUPERSEDED_LABEL_KEY in conv.labels:
            raise OmnigentError(_LOOP_SUPERSEDED, code=ErrorCode.INVALID_INPUT)
        if conv.agent_id is None:
            raise OmnigentError(
                "This session has no agent for a timer to wake", code=ErrorCode.INVALID_INPUT
            )
        from omnigent.stores.conversation_store import SIDE_CHAT_LABEL_KEY

        if conv.parent_conversation_id is not None or conv.labels.get(SIDE_CHAT_LABEL_KEY):
            if origin == "loop":
                raise OmnigentError(
                    "Recurring prompts are not supported in sub-agents or side chats",
                    code=ErrorCode.INVALID_INPUT,
                )
            # It runs on another session's runner, so its timers stay in that runner.
            return JSONResponse(
                {"durable": False, "reason": "a sub-agent's or side chat's timers aren't saved"}
            )
        # A saved timer fires as its owner; another user's timer stays in the runner.
        if created_by and user_id is not None and created_by != user_id:
            return JSONResponse(
                {"durable": False, "reason": "a timer set in a collaborator's turn isn't saved"}
            )
        agent_id = conv.agent_id
        from omnigent.server.scheduled.fire import timer_route_host_id

        # The replica that claims the timer: the session's host, or the workspace's default
        # route for a sandbox that doesn't route by its own id.
        route_host_id = await asyncio.to_thread(
            timer_route_host_id, getattr(request.app.state, "host_store", None), conv
        )
        interval = max(1, math.ceil(seconds))
        fire_at = math.ceil(time.time() + seconds)

        async def save() -> tuple[ScheduledTask, asyncio.CancelledError | None]:
            async with _allocated_task_id(user_id, "Timer") as task_id:
                return await _save_allocated_task(
                    scheduled_task_id=task_id,
                    name=(
                        f"{LOOP_TIMER_NAME}: {note}"
                        if origin
                        else (f"Timer: {note}" if note else "Timer")
                    )[:256],
                    # What each firing sends the session: a loop's prompt as a message the
                    # transcript shows; an agent timer's hidden wake.
                    prompt=(note if origin else None)
                    or f"[System: timer {task_id} fired]" + (f"\nnote: {note!r}" if note else ""),
                    rrule=timer_rule(interval, repeat=repeat),
                    user_id=user_id,
                    agent_id=agent_id,
                    timezone="UTC",
                    session_mode="continue",
                    session_id=conv.id,
                    # Runs route to the replica that claims the session's route.
                    host_id=route_host_id,
                    first_run_at=fire_at,
                    kind="timer",
                    # Firings fall at the anchor plus whole intervals, the first at fire_at.
                    schedule_anchor=fire_at - interval,
                    # A candidate must not fire before the session names it.
                    state="paused" if origin else "active",
                )

        replaced: ScheduledTask | None = None
        task, cancellation = await save()

        async def activate() -> JSONResponse | None:
            nonlocal task, replaced
            if origin is not None:
                # Keep cleanup in the worker: cancelling the await cannot undo a committed arm.
                def record() -> str | None:
                    try:
                        return conversation_store.arm_loop(conv.id, task.id)
                    except LoopSessionSupersededError as exc:
                        store.delete(task.id)
                        raise OmnigentError(
                            _LOOP_SUPERSEDED, code=ErrorCode.INVALID_INPUT
                        ) from exc
                    except Exception:
                        # A lost commit acknowledgement leaves the outcome unknown. Only delete
                        # an unreferenced task. If the read fails too, leave the candidate paused.
                        key = LOOP_TIMER_LABEL_KEY
                        if conversation_store.get_labels(conv.id, (key,)).get(key) == task.id:
                            return None
                        store.delete(task.id)
                        raise

                previous_id = await asyncio.to_thread(record)
                try:
                    active = await asyncio.to_thread(store.update, task.id, state="active")
                except OmnigentError:
                    # Domain validation rejects before writing, so the result is definite.
                    raise
                except Exception:
                    _logger.warning("Could not confirm loop activation %s", task.id, exc_info=True)
                    return JSONResponse(
                        {"status": "unknown", "timer_id": task.id}, status_code=202
                    )
                if active is None:
                    raise OmnigentError(
                        "This loop was stopped or replaced", code=ErrorCode.CONFLICT
                    )
                task = active
                # The label names the new loop, so it is armed whatever happens next. Retiring
                # the loop it replaced is best-effort: one the label no longer names retires
                # itself at its next firing, which never sends.
                try:
                    replaced = await _running_loop(conv, previous_id)
                    if replaced is not None:
                        await asyncio.to_thread(store.delete, replaced.id)
                except Exception:
                    _logger.warning(
                        "loop %s replaced %s in session %s, which its next firing retires instead",
                        task.id,
                        previous_id,
                        conv.id,
                        exc_info=True,
                    )
            return None

        try:
            activation_response = await await_joined(activate())
        finally:
            if cancellation is not None:
                raise cancellation
        if activation_response is not None:
            return activation_response
        return {
            "durable": True,
            "timer_id": task.id,
            "status": "scheduled",
            "fire_at": datetime.fromtimestamp(task.next_run_at or fire_at, UTC).isoformat(),
            "interval_seconds": interval if repeat else None,
            "seconds": seconds,
            "repeat": repeat,
            "note": note,
            "origin": origin,
            **(
                {"replaced_timer_id": replaced.id if replaced is not None else None}
                if origin
                else {}
            ),
        }

    @timers.delete("/sessions/{session_id}/timers", include_in_schema=False)
    async def cancel_session_loop(
        request: Request, session_id: str, origin: str | None = None
    ) -> dict[str, Any]:
        """Stop this session's ``/loop``, if one runs.

        Only ``origin=loop`` is accepted, so ordinary agent timers are untouched.
        Any session editor can stop the loop. Repeating is safe.

        :returns: ``{"timer_id": "...", "status": "cancelled"}``. With a ``None``
            ``timer_id``: ``status`` ``"none"`` when the session remembered no loop,
            or ``"retired"`` when the one it remembered had already ended, e.g. at a
            firing after the session was superseded.
        :raises OmnigentError: 400 for any other ``origin``; 403/404 as for posting a
            message.
        """
        if origin != "loop":
            raise OmnigentError("origin must be 'loop'", code=ErrorCode.INVALID_INPUT)
        _, conv = await _timer_session(request, session_id, label_keys=())
        label = LOOP_TIMER_LABEL_KEY
        # Clear the label only while it still names the loop read, then cancel that loop;
        # an arm that moved the label meanwhile keeps its loop and the stop looks again.
        for _ in range(_LOOP_STOP_ATTEMPTS):
            named = await asyncio.to_thread(conversation_store.get_labels, conv.id, (label,))
            timer_id = named.get(label)
            if not timer_id:
                return {"timer_id": None, "status": "none"}
            cleared = await asyncio.to_thread(
                conversation_store.replace_label_if,
                conv.id,
                label,
                expected=timer_id,
                value=None,
            )
            if cleared:
                # The label no longer names the loop, so it is stopped: a firing it still
                # gets retires it without sending. Deleting it now is best-effort.
                try:
                    running = await _running_loop(conv, timer_id)
                    if running is None:
                        return {"timer_id": None, "status": "retired"}
                    await asyncio.to_thread(store.delete, running.id)
                except Exception:
                    _logger.warning(
                        "loop %s stopped in session %s but not deleted; its firing retires it",
                        timer_id,
                        conv.id,
                        exc_info=True,
                    )
                return {"timer_id": timer_id, "status": "cancelled"}
        raise OmnigentError("The loop kept changing; try again", code=ErrorCode.CONFLICT)

    @timers.delete("/sessions/{session_id}/timers/{timer_id}", include_in_schema=False)
    async def cancel_session_timer(
        request: Request, session_id: str, timer_id: str, origin: str | None = None
    ) -> dict[str, str]:
        """Cancel one of this session's timers by deleting its scheduled task.

        A firing still waiting to go out is suppressed; one already on its way still
        arrives. Repeating is safe: a cancelled, fired or unknown timer is a 404.

        :returns: ``{"timer_id": "...", "status": "cancelled"}``.
        Session editors can cancel any loop; other timers still require their creator.
        ``origin=loop`` limits cancellation to loops.

        :raises OmnigentError: 404 for a missing or mismatched timer, or another
            user's ordinary timer; 403/404 without session edit access.
        """
        if origin not in (None, "loop"):
            raise OmnigentError("origin must be 'loop'", code=ErrorCode.INVALID_INPUT)
        user_id, conv = await _timer_session(request, session_id)
        task = await asyncio.to_thread(store.get, timer_id)
        if (
            task is None
            or task.kind != "timer"
            or task.state == "deleted"
            or task.session_id != conv.id
            or (origin is not None and timer_origin(task.name) != origin)
            or (timer_origin(task.name) != "loop" and task.user_id != user_id)
            or not await asyncio.to_thread(store.delete, task.id)
        ):
            raise OmnigentError("Timer not found", code=ErrorCode.NOT_FOUND)
        if timer_origin(task.name) == "loop":
            # Forget the loop too, unless a newer one has taken its place.
            try:
                await asyncio.to_thread(
                    conversation_store.replace_label_if,
                    conv.id,
                    LOOP_TIMER_LABEL_KEY,
                    expected=task.id,
                    value=None,
                )
            except Exception:
                _logger.warning(
                    "cancelled loop %s is still named by session %s",
                    task.id,
                    conv.id,
                    exc_info=True,
                )
        return {"timer_id": task.id, "status": "cancelled"}

    def _continues_session(run: ScheduledTaskRun, conv: Conversation) -> bool:
        """Whether *run* sent its prompt into a session an earlier run created."""
        if conv.labels.get(SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY) == run.id:
            return False
        task = store.get(run.scheduled_task_id)
        return task is not None and task.continues_session

    # Called by the runner's sys_scheduled_run_report tool.
    @timers.post("/sessions/{session_id}/scheduled-run-outcome", include_in_schema=False)
    async def report_scheduled_run_outcome(
        request: Request, session_id: str, body: ScheduledRunOutcomeRequest
    ) -> dict[str, Any]:
        """Record the outcome the session's running scheduled run reports.

        The run's end then saves it as failed with this reason, so it shows in the Inbox.
        Reports aren't supported for a run that continues a session: that run ends
        when its prompt is delivered, before its agent can report.

        :returns: ``{"recorded": true, "run_id": ...}``, or ``{"recorded": false,
            "reason": ...}`` with ``"continued_session_not_supported"`` for such a
            run, else ``"no_running_run"`` outside a scheduled run.
        """
        label_keys = (SCHEDULED_TASK_RUN_LABEL_KEY, SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY)
        _, conv = await _timer_session(request, session_id, label_keys=label_keys)
        unsupported = {"recorded": False, "reason": "continued_session_not_supported"}
        run = await asyncio.to_thread(store.get_running_run_by_conversation, conv.id)
        if run is None:
            # The run the session last served may have ended at its prompt's delivery.
            last_run_id = conv.labels.get(SCHEDULED_TASK_RUN_LABEL_KEY)
            last_run = await asyncio.to_thread(store.get_run, last_run_id) if last_run_id else None
            if last_run is not None and await asyncio.to_thread(
                _continues_session, last_run, conv
            ):
                return unsupported
            return {"recorded": False, "reason": "no_running_run"}
        if await asyncio.to_thread(_continues_session, run, conv):
            return unsupported
        value = encode_agent_reported_outcome(run.id, body.outcome, body.reason.strip())
        await asyncio.to_thread(
            conversation_store.set_labels, conv.id, {SCHEDULED_TASK_OUTCOME_LABEL_KEY: value}
        )
        return {"recorded": True, "run_id": run.id}

    combined = APIRouter()
    combined.include_router(router)
    combined.include_router(timers)
    return combined
