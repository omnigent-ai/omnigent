"""The scheduled-task fire path — the real ``on_fire`` the scheduler invokes.

When :class:`~omnigent.server.scheduled.scheduler.ScheduledTaskScheduler` decides
a task is due it calls ``on_fire(workspace_id, scheduled_task_id)``. This module
supplies the real callback (the scheduler ships only a no-op placeholder). A
firing:

#. **Re-reads the row.** The armed timer is never trusted: the row is re-read by
   id, and a row that vanished (deleted between arming and firing) or is no
   longer ``active`` (paused/deleted) is a logged no-op.
#. **Resolves and validates the launch target.** A task that pinned no
   ``host_id`` resolves the owner's most-recently-active live host at fire time;
   a task that pinned no ``workspace`` (research / summaries / chat-only) starts
   the runner in the host's home directory. A pinned host that is missing or
   offline — and an owner with no live host at all — records a failed/skipped
   run instead of a running run.
#. **Creates a session** bound to the task's agent, carrying the resolved
   ``workspace`` / ``host_id`` and the stored ``model_override`` /
   ``reasoning_effort``.
#. **Grants ownership.** The spawned session gets a ``LEVEL_OWNER`` grant for the
   task's ``user_id`` — or :data:`RESERVED_USER_LOCAL` when it is NULL
   (single-user / OSS). Without the grant the run is invisible. It is then shared
   with the automation's grantees (:mod:`~omnigent.server.scheduled.run_sharing`).
#. **Launches the runner and dispatches the prompt** so the agent actually runs
   (a seeded prompt with no launched runner would just sit as history). The
   message ends with :data:`UNATTENDED_RUN_NOTE`, since no one watches the run;
   the note opens with the run time.
#. **Records the run** — stamps ``last_run_at`` + ``last_run_conversation_id`` on
   the task row and writes a ``scheduled_task_runs`` history row.

A task with ``session_mode = "continue"`` skips host resolution and session
creation once it has a ``session_id``: the prompt goes into that session
instead, waking its runner the way a user message would, after the session's
sharing is synced to the automation's grantees. Its first firing creates the
session as usual and records it as the task's ``session_id``.

**Fire-and-forget.** The re-read + state guard run synchronously so an obviously
dead fire costs nothing, but the session creation / launch is dispatched onto a
background :func:`asyncio.create_task` and ``on_fire`` returns immediately. If it
blocked on full session startup the scheduler could not re-arm the task's timer
for the fire's duration. A strong reference to each in-flight task is held until
it completes (``loop.create_task`` only keeps a weak one). Any failure in the
background work is caught and logged: a failed fire must never crash the
scheduler, and the current retry policy is simply "the next occurrence fires
normally".

**Execution target.** Scheduled tasks run on a ``connected_host`` (pin/resolve
the owner's own machine) or in a ``managed_sandbox`` — a FRESH server-provisioned
sandbox minted per fire, using the normal runner-idle and provider keepalive
lifecycle. A managed fire saves its prompt in the session before provisioning
starts; the host's replica delivers it once the sandbox connects, so a restart
mid-provision doesn't lose it, and the fire doesn't hold its overlap guard while
the sandbox starts. Future execution modes include branch selection and
replay/backfill.

**Persistent dispatch.** With ``automations_v2``, the database scheduler claims
each occurrence and :class:`ClaimedRunExecutor` runs the same steps on that
claimed run instead of inserting a new one. It records the session on the run
before launching, and ends startup once the prompt is sent (connected host) or
saved with the sandbox's host bound to the session (managed sandbox). Its
recovery callback decides interrupted startups from the session's state.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import Enum
from typing import TYPE_CHECKING, Any, Literal, Protocol
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from starlette.datastructures import Headers

from omnigent._wrapper_labels import UI_MODE_LABEL_KEY, UI_MODE_TERMINAL_VALUE
from omnigent.db.account_authority import account_authority_scope, account_checks_enabled
from omnigent.db.db_models import workspace_scope
from omnigent.debug_logging import set_current_session_id
from omnigent.entities import Agent, Conversation, Project, ScheduledTask, ScheduledTaskRun
from omnigent.entities.workflow import Workflow
from omnigent.errors import ErrorCode, OmnigentError, WrongReplicaError
from omnigent.factory.managed_tasks import start_failed_reason, target_provider, watcher_target
from omnigent.factory.slack_manager_fire import (
    clear_manager_checkpoint_after_send,
    exhausted_first_start,
    initializing_first_start_retry,
    manager_factory,
    manager_fire_preflight,
    manager_poll_held,
    record_first_start_failure,
    skip_disabled_manager_fire,
)
from omnigent.factory.slack_trigger import manager_marker_policy
from omnigent.factory.team import TEAM_EXECUTION_UNAVAILABLE, is_team_host
from omnigent.inner._subprocess_lifecycle import await_joined
from omnigent.mcp_selection import mcp_selection_revision
from omnigent.native.permission_modes import (
    APPROVAL_SKIPPING_PERMISSION_MODES,
    PERMISSION_LAUNCH_ARGS,
    genie_session_permission_mode,
)
from omnigent.scheduled_context import current_scheduled_run
from omnigent.server.auth import (
    LEVEL_EDIT,
    LEVEL_OWNER,
    LEVEL_READ,
    RESERVED_USER_LOCAL,
    RESERVED_USER_PUBLIC,
)
from omnigent.server.bundles import bind_agent_for_user
from omnigent.server.feature_flags import Feature, deployment_gate_enabled
from omnigent.server.host_registry import host_owner_scope
from omnigent.server.managed_hosts import (
    MANAGED_REPO_LABEL_KEYS,
    is_repo_workspace,
    managed_repo_labels,
    parse_repo_workspace,
    read_managed_repo_workspaces,
    read_provider_recovery_hint,
    sandbox_route_host_id,
)
from omnigent.server.permissions import check_session_access, project_session_access_scope
from omnigent.server.proactive_agent import fire_skip_reason, is_proactive_task
from omnigent.server.project_session_cleanup import (
    guarded_launch_read,
    project_fence_options,
)
from omnigent.server.routes._session_create_validation import (
    validate_existing_host_workspace,
    validate_session_agent,
    validate_session_model_metadata,
)
from omnigent.server.routes._sessions.common import (
    _CLAUDE_NATIVE_LAUNCH_PERMISSION_MODE_LABEL_KEY,
    _CLAUDE_NATIVE_OWNER_PERMISSION_MODES,
    _CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY,
)
from omnigent.server.routes._sessions.helpers import (
    _announce_session_added,
    _session_status_from_cache,
)
from omnigent.server.scheduled import session_triggers
from omnigent.server.scheduled.dispatch_scheduler import (
    TRIGGER_POLL_SECONDS,
    FireIdentity,
    FireIdentityRevoked,
    RecoveryResult,
    StartupLease,
)
from omnigent.server.scheduled.harness_settings import (
    _scheduled_agent_executor,
    factory_scheduled_launch_args,
    forget_unrecorded_legacy_run_session,
    inherited_approval_skipping_problem,
    launch_args_contain,
    note_unrecorded_legacy_run_session,
    permission_mode_launch_options,
    role_source_launch_options,
    validate_scheduled_permission_mode,
)
from omnigent.server.scheduled.rrule import is_one_time_rule
from omnigent.server.scheduled.run_reconciler import STALE_RUN_MAX_AGE_SECONDS
from omnigent.server.scheduled.run_sharing import (
    delete_task_grants,
    is_managed_run_session,
    share_new_run_session,
    sync_continued_session,
)
from omnigent.server.scheduled.schedule import (
    DEFERRED_START_DEADLINE_S,
    DEFERRED_START_STEPS_S,
    HOST_OFFLINE_ERROR_CODES,
    RATE_LIMITED_STARTUP_ERROR_CODE,
    RETRYABLE_STARTUP_ERROR_CODES,
    continued_sandbox_host_id,
    continued_task_sandbox_host_id,
    deferred_start_delay_s,
    is_event_trigger_key,
    is_scheduled_trigger_key,
    is_trigger_automation,
    joins_session_sandbox,
    manual_session_id,
    original_trigger_key,
    strip_trigger_header,
    task_timezone,
    timer_interval,
    timer_origin,
)
from omnigent.server.scheduled.source_session import (
    MANAGER_RECOVERY,
    SourceCopyIncompleteError,
    SourceHistoryUnsupportedError,
    carries_native_history,
    copy_session,
    last_finished_response_id,
    run_copy_dropped_label_keys,
    run_prompt_text,
)
from omnigent.server.scheduled.task_policies import (
    COST_BUDGET_POLICY_NAME,
    AutomationPoliciesDisabled,
    TaskPoliciesNotSet,
    TaskPolicyConflict,
    keep_task_policies_on_session,
    sync_task_policies,
)
from omnigent.server.scheduled.telemetry import (
    current_fire_stage,
    fire_stage,
    log_delivery,
    log_prompt_sent,
    log_session_created,
    run_log_context,
    scheduled_run_scope,
    start_fire_stage,
    startup_failure_stage,
)
from omnigent.server.scheduled.workflow_automations import task_workflow_id
from omnigent.server.schemas import SessionEventInput
from omnigent.server.session_journal import (
    WorkflowNotFoundError,
    initialize_workflow_plan,
    load_workflow_for_run,
)
from omnigent.server.session_mcp_selection import (
    SessionMcpSelection,
    mcp_selection_for,
    run_sandbox,
    session_mcp_label_keys,
)
from omnigent.server.workflows import workflows_enabled
from omnigent.stores.conversation_store import (
    CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY,
    LOOP_TIMER_LABEL_KEY,
    LOOP_TIMER_SUPERSEDED_LABEL_KEY,
    SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY,
    SCHEDULED_TASK_ORIGIN_LABEL_KEY,
    SCHEDULED_TASK_POLICIES_LABEL_KEY,
    SCHEDULED_TASK_RUN_LABEL_KEY,
    SCHEDULED_TASK_WORKTREE_SOURCE_LABEL_KEY,
    STARTUP_SETTLED_BY_LABEL,
    TIMER_WAKE_FAILURE_LABEL_PREFIX,
    ConversationNotFoundError,
    failed_unbound_startup,
    muted_labels,
    runner_seen_is_fresh,
)
from omnigent.stores.host_store import host_is_live
from omnigent.util.session_lifecycle import blocked_on_asks_person, is_session_closed

if TYPE_CHECKING:
    from omnigent.factory.team import FactoryTeam
    from omnigent.server.managed_hosts import ManagedLaunch, ManagedLaunchTracker
    from omnigent.server.routes._sessions.orchestration import ObservedManagedHost
    from omnigent.spec import ExecutorSpec
    from omnigent.stores.host_store import Host

_logger = logging.getLogger(__name__)


@dataclass
class _PromptSendProgress:
    """How far a run's dispatch has got with its prompt."""

    # Records, on the run, that the prompt is about to leave this executor.
    record: Callable[[], Awaitable[None]]
    started: bool = False
    # A failure a retry would only repeat, such as a wake the server is backing off from.
    retry_would_repeat: bool = False

    async def begin(self) -> None:
        """Record the dispatch, then mark the send as begun."""
        await self.record()
        self.started = True


# Set around a run's dispatch; ``_send_prompt`` marks it just before sending.
# A shared object rather than a flag, so a mark made in a child task is still seen.
_PROMPT_SEND_PROGRESS: ContextVar[_PromptSendProgress | None] = ContextVar(
    "scheduled_prompt_send_progress", default=None
)

# How long to wait for a freshly launched runner to connect before giving up on
# dispatching the prompt this fire. The session + grant are already persisted, so
# a timeout leaves an owner-visible session the runner can still pick up later.
_RUNNER_CONNECT_TIMEOUT_S = 30.0

# The path stat'd on the resolved host to derive a fallback workspace for a task
# that pinned no workspace (research / summaries / chat-only). The runner still
# needs a real cwd and the DB check constraint
# ``ck_conversations_workspace_required_for_host`` requires a workspace once a
# host is bound. Only the host knows its own ``HOME``, so the server sends this
# tilde and stores the absolute ``canonical_path`` the host resolves it to (never
# the literal ``~`` — see ``_resolve_default_workspace``).
_DEFAULT_WORKSPACE = "~"

# Strong references to in-flight background fire tasks. ``loop.create_task`` holds
# only a weak reference, so without this a fire could be garbage-collected
# mid-flight; each task is discarded from the set when it completes.
# custom-lint: disable-next=workspace-scoped-cache -- set of Task objects
_PENDING_FIRES: set[asyncio.Task[None]] = set()

# Fire path overlap guard keyed by tenant + task. The scheduler's job.running
# only covers its short on_fire callback; this covers the background
# create/grant/dispatch work that continues after on_fire returns. A managed
# fire releases it once its prompt is saved and its launch has started.
# custom-lint: disable-next=workspace-scoped-cache -- already keyed by (workspace_id, task_id)
_IN_FLIGHT_TASKS: set[tuple[int, str]] = set()


# ``launch_dispatch(conv, task)`` — launch the runner for a freshly created
# session and dispatch the task's prompt so the agent runs. Injectable so the
# orchestration can be unit-tested without a live host/runner.
LaunchDispatch = Callable[[Conversation, ScheduledTask], Awaitable[None]]
ConnectedHostPreflight = Callable[[ScheduledTask], Awaitable[None]]


@dataclass(frozen=True)
class _LaunchErrorCodes:
    """Error codes for a managed launch that fails before or after its host is bound."""

    before_binding: str
    after_binding: str


# Legacy timers keep one code for every managed launch failure.
_LEGACY_LAUNCH_ERRORS = _LaunchErrorCodes("launch_failed", "launch_failed")
# Claimed runs record the failure stage: creating the sandbox, or starting its runner.
_STAGED_LAUNCH_ERRORS = _LaunchErrorCodes("sandbox_create_failed", "runner_start_failed")

# How long a claimed managed fire waits for its sandbox to register and bind.
SANDBOX_REGISTRATION_TIMEOUT_S = 12 * 60
# How long an abandoned launch gets to stop before its sandbox is torn down.
_ABANDONED_LAUNCH_SETTLE_S = 30.0

# ``launch_start(conv, task, host_id, error_codes)`` — start provisioning a sandbox
# in the background once the managed fire's prompt is saved. ``host_id`` is the
# host identity the sandbox registers under, or ``None`` to mint one.
ManagedLaunchStart = Callable[
    [Conversation, ScheduledTask, str | None, _LaunchErrorCodes], asyncio.Task[None]
]


class _FireResult(Enum):
    STARTED = "started"
    INACTIVE = "inactive"
    IN_FLIGHT = "in_flight"


class _CannotLaunchScheduledFire(RuntimeError):
    """A fire cannot start because its target or launch settings are not usable.

    *offline_host* marks a refusal only because the task's host, or every host it could
    use, has no connection here. *host_id* names the host for a ``host_offline`` refusal.
    """

    def __init__(
        self,
        message: str,
        *,
        error_code: str,
        status: Literal["failed", "skipped"] = "failed",
        offline_host: bool = False,
        host_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.status = status
        self.offline_host = offline_host
        self.host_id = host_id


@dataclass
class FireDeps:
    """The server dependencies the fire path needs, captured at wiring time.

    Mirrors how the scheduler captures its store: the ``on_fire`` factory grabs
    these off ``app.state`` once and closes over them, so a firing never needs a
    FastAPI request.
    """

    scheduled_task_store: Any
    agent_store: Any
    conversation_store: Any
    permission_store: Any | None
    host_store: Any | None
    host_registry: Any | None
    policy_store: Any | None = None
    agent_cache: Any | None = None
    runner_router: Any | None = None
    tunnel_registry: Any | None = None
    # The server's bulk runner liveness (what ``/health`` reports), keyed by session id.
    # ``None`` treats every runner-bound session as live.
    liveness_lookup: Callable[[list[str]], dict[str, Any]] | None = None
    file_store: Any | None = None
    artifact_store: Any | None = None
    # Managed-sandbox execution target. Both are needed to provision a fresh
    # sandbox per fire; ``None`` when the server has no ``sandbox:`` config, in
    # which case a ``managed_sandbox`` task records a failed run.
    sandbox_config: Any | None = None
    managed_launches: Any | None = None
    # Saves a managed fire's prompt until its sandbox connects. Present whenever
    # managed launches are supported.
    startup_inputs: Any | None = None
    # ``app.state``, read per fire for the default-public-sessions policy.
    # ``None`` (tests, embedders) leaves every fired session private.
    app_state: Any | None = None
    # Confirms a task's project still exists before filing the session into it.
    project_store: Any | None = None
    # Who owns a single-user task's projects and open tabs: "local" behind an
    # auth provider, ``None`` on a server without one.
    single_user_owner: str | None = RESERVED_USER_LOCAL
    # Embedders may retain immediate failure; the app supplies the configured grace.
    host_reconnect_grace_s: float = 0.0


@dataclass
class _FireDispatch:
    """The launch seams a fire may use, selected per task by ``execution_target``.

    ``connected`` / ``connected_preflight`` drive the connected-host flow;
    ``managed`` saves the prompt and ``managed_start`` provisions a fresh
    sandbox after the run is recorded; ``reuse`` wakes the runner of an
    existing conversation. A test that injects a single ``launch_dispatch``
    gets it as ``connected``, ``managed`` and ``reuse`` (with no preflight or
    start), so the injected fake serves whichever path the task takes.
    """

    connected: LaunchDispatch
    connected_preflight: ConnectedHostPreflight | None
    managed: LaunchDispatch
    managed_start: ManagedLaunchStart | None = None
    # ``None`` uses the real seam that wakes the session's runner.
    reuse: LaunchDispatch | None = None


class _FireRecorder(Protocol):
    """How one fire records its progress and outcome.

    Legacy timers insert a new run row when the fire ends. Persistent dispatch
    records progress on the run it already claimed, under a startup lease.
    """

    @property
    def run_id(self) -> str:
        """The run's ID, known before the run row exists for legacy timers."""
        ...

    @property
    def managed_host_id(self) -> str | None:
        """The sandbox host id this fire's managed session is created with and launched under."""
        ...

    @property
    def scheduled_occurrence(self) -> bool:
        """Whether this fire is a scheduled occurrence, not a Run now request or an event."""
        ...

    async def check(self) -> None:
        """Raise before an external action if the fire may no longer proceed."""
        ...

    async def session_created(self, conversation_id: str) -> None:
        """Record the fired session before it is launched, so recovery can find it."""
        ...

    async def dispatching(self) -> None:
        """Record that the fire's prompt is about to leave this executor."""
        ...

    async def finish(
        self,
        status: str,
        *,
        conversation_id: str | None = None,
        error: str | None = None,
        error_code: str | None = None,
    ) -> None:
        """Record the fire's startup outcome."""
        ...

    async def hand_off_managed(
        self, conv: Conversation, task: ScheduledTask, start: ManagedLaunchStart | None
    ) -> None:
        """Start the sandbox for a managed fire whose prompt is saved, and record the result."""
        ...


class _NewRunRecorder:
    """Legacy timers: insert one run row once the fire's outcome is known."""

    def __init__(
        self, deps: FireDeps, task: ScheduledTask, scheduled_at: int, *, scheduled: bool
    ) -> None:
        self._deps = deps
        self._task = task
        self._scheduled_at = scheduled_at
        self._scheduled = scheduled
        # Chosen now so the session can name its run before the row is written.
        self._run_id = _new_id()
        self._session_id: str | None = None
        # No run row carries an id, so a fresh managed fire chooses one here.
        self._fresh_host_id = uuid.uuid4().hex

    @property
    def managed_host_id(self) -> str | None:
        if self._task.execution_target != "managed_sandbox":
            return None
        if self._task.session_mode == "continue":
            return continued_task_sandbox_host_id(self._task)
        return self._fresh_host_id

    @property
    def run_id(self) -> str:
        return self._run_id

    @property
    def scheduled_occurrence(self) -> bool:
        return self._scheduled

    async def check(self) -> None:
        return None

    async def session_created(self, conversation_id: str) -> None:
        # The run row is written only after the prompt is sent, so workers the
        # turn starts first still need to count as this run's.
        self._session_id = conversation_id
        note_unrecorded_legacy_run_session(conversation_id, self._task.id)

    async def dispatching(self) -> None:
        return None

    async def finish(
        self,
        status: str,
        *,
        conversation_id: str | None = None,
        error: str | None = None,
        error_code: str | None = None,
    ) -> None:
        try:
            await _record_run(
                self._deps,
                self._task,
                conversation_id,
                self._scheduled_at,
                status=status,
                error=error,
                error_code=error_code,
                run_id=self._run_id,
            )
        finally:
            self.release()

    def release(self) -> None:
        """Stop counting the fired session as this run's before a run row exists."""
        if self._session_id is not None:
            forget_unrecorded_legacy_run_session(self._session_id)

    async def hand_off_managed(
        self, conv: Conversation, task: ScheduledTask, start: ManagedLaunchStart | None
    ) -> None:
        await self.finish("running", conversation_id=conv.id)
        if start is None:
            return
        # Started only after the run exists, so a fast launch failure has a
        # running run to fail.
        try:
            start(conv, task, self.managed_host_id, _LEGACY_LAUNCH_ERRORS)
        except Exception as exc:
            _logger.exception(
                "scheduled fire: managed launch did not start for task %s (session %s)",
                task.id,
                conv.id,
            )
            reason = f"managed sandbox failed to launch: {exc}"
            await _fail_running_run(self._deps, conv.id, reason, "launch_failed")
            if self._deps.startup_inputs is not None:
                await self._deps.startup_inputs.record_launch_failure(conv.id, reason)


def _scheduled_session_title(task: ScheduledTask) -> str:
    if is_trigger_automation(task):
        return f"[automation job] {task.name}"
    if task.session_mode == "continue":
        return task.name
    # Every run of a new-session task would otherwise share the task's name,
    # leaving the sidebar with a column of identical titles.
    return f"{task.name} ({format_run_time(time.time(), task_timezone(task))})"


def format_run_time(epoch_seconds: float, timezone: ZoneInfo) -> str:
    """Render a fire time like ``2026-11-13 09:05`` in the task's timezone."""
    return f"{datetime.fromtimestamp(epoch_seconds, timezone):%Y-%m-%d %H:%M}"


# Follows the prompt in every message a fire sends. No one watches a run, so a
# question or a permission request stalls it instead of reaching a person. Only
# the sent message carries it: the task keeps the prompt its owner wrote, so the
# automation pages never show it. The chat hides it by exact text, so a change
# here or to its run-time line also goes in web/src/lib/systemMessage.ts.
_AUTOMATION_NOTE_PREFIX = (
    "<omnigent-automation-context>\n"
    "Note: an Omnigent automation sent this message, and no one is watching this run. "
    "No one can answer questions, approve requests or give input, so work toward the "
    "goal above on your own. Don't ask questions, wait for confirmation or stop to "
    "request permission. When something is unclear, make a reasonable assumption only "
    "if it is easy to reverse and within the user's authorization. Record each "
    "assumption, its basis and how easily it can be changed. For decisions that are "
    "hard to reverse, involve significant trade-offs or would likely surprise the user, "
    "record the options and your recommendation, and defer the affected work. Continue "
    "independent work that does not depend on those decisions. If an action is denied or "
    "requires unavailable approval, skip that action and explain the blocker. Continue "
    "independent work and permitted alternatives. Do not change permission settings to "
    "get past the restriction. "
)
_JOURNAL_STEPS = (
    "If you have the sys_journal tools, start by reading your "
    "journal with sys_journal_read; if the session has no plan, write one with "
    "sys_journal_write_plan (one step is fine); and before your final reply, write a "
    "status for each step you worked on with sys_journal_write_status. "
)
_AUTOMATION_NOTE_SUFFIX = (
    "Lead your final "
    "reply with unresolved decisions and assumptions, prioritizing those the user is most "
    "likely to want to change, then summarize what you did and anything you couldn't do.\n"
    "</omnigent-automation-context>"
)

UNATTENDED_RUN_NOTE = _AUTOMATION_NOTE_PREFIX + _JOURNAL_STEPS + _AUTOMATION_NOTE_SUFFIX

# A trigger check runs every couple of minutes and usually finds nothing, so it keeps
# no journal. The chat hides this text as the first EARLIER_AUTOMATION_CONTEXT_NOTES.
TRIGGER_UNATTENDED_RUN_NOTE = _AUTOMATION_NOTE_PREFIX + _AUTOMATION_NOTE_SUFFIX


_AUTOMATION_CONTEXT_OPEN = "<omnigent-automation-context>\n"


def unattended_run_note(
    sent_at: float, *, scheduled: bool = False, trigger_check: bool = False
) -> str:
    """:data:`UNATTENDED_RUN_NOTE`, opening with the labeled occurrence or send time.

    The run time saves the agent a clock lookup; the chat hides this line with the note.
    A trigger check passes ``trigger_check`` for the variant without the journal steps.
    """
    seconds = int(sent_at)
    run_time = f"{datetime.fromtimestamp(seconds, UTC):%Y-%m-%dT%H:%M:%SZ}"
    label = "Scheduled occurrence time" if scheduled else "Run time"
    note = TRIGGER_UNATTENDED_RUN_NOTE if trigger_check else UNATTENDED_RUN_NOTE
    return note.replace(
        _AUTOMATION_CONTEXT_OPEN,
        f"{_AUTOMATION_CONTEXT_OPEN}{label}: {run_time} (Unix time {seconds}).\n",
        1,
    )


def _scheduled_input_identity() -> dict[str, str]:
    """Keep the same input identity when a persisted scheduled run is recovered."""
    run = current_scheduled_run()
    if run is None:
        return {}
    key = f"scheduled-input:{run.task_workspace_id}:{run.run_id}:{run.trigger_key}"
    return {"stable_id": uuid.uuid5(uuid.NAMESPACE_URL, key).hex}


def _prompt_event(prompt: str, *, trigger_check: bool = False) -> SessionEventInput:
    """Build the user-message event that carries a task's prompt to the runner."""
    run = current_scheduled_run()
    at = run.scheduled_at if run is not None else time.time()
    note = unattended_run_note(at, scheduled=run is not None, trigger_check=trigger_check)
    text = f"{strip_trigger_header(prompt).rstrip()}\n\n{note}"
    return SessionEventInput(
        type="message",
        data={
            "role": "user",
            "content": [{"type": "input_text", "text": text}],
            **_scheduled_input_identity(),
        },
    )


def _task_event(task: ScheduledTask) -> SessionEventInput:
    """The message a firing sends: a loop's or task's prompt, or a timer's hidden wake."""
    if task.kind != "timer":
        return _prompt_event(run_prompt_text(task), trigger_check=is_trigger_automation(task))
    if timer_origin(task.name) == "loop":
        # A /loop tick is the prompt itself, shown in the transcript and tagged so
        # the web can label it as the loop's rather than the user's.
        return SessionEventInput(
            type="message",
            data={
                "role": "user",
                **_scheduled_input_identity(),
                "origin": "loop",
                "content": [{"type": "input_text", "text": task.prompt}],
            },
        )
    # Hidden from transcripts, but still a user message, so it starts or steers a turn.
    return SessionEventInput(
        type="message",
        data={
            "role": "user",
            **_scheduled_input_identity(),
            "is_meta": True,
            "content": [{"type": "input_text", "text": task.prompt}],
        },
    )


def build_on_missed(deps: FireDeps) -> Callable[[ScheduledTask, int], Awaitable[None]]:
    """Report a gap in legacy timers once, without replaying agent work."""
    from omnigent.server.scheduled.rrule import get_next_fire_time

    async def on_missed(task: ScheduledTask, observed_at: int) -> None:
        with workspace_scope(task.workspace_id):
            store = deps.scheduled_task_store
            current = await asyncio.to_thread(store.get, task.id)
            if current is None or current.state != "active" or current.kind == "timer":
                return
            # Later firings must not move this observation's accounting watermark.
            runs, _ = await asyncio.to_thread(
                store.list_runs, task.id, limit=1, scheduled_through=observed_at
            )
            after = max(task.created_at, task.updated_at or 0, task.last_run_at or 0)
            if runs:
                latest = runs[0]
                after = max(after, latest.scheduled_at, latest.fired_at or 0)
                if latest.error_code == "schedule_missed":
                    after = max(after, latest.finished_at or 0)
            missed = get_next_fire_time(
                task.rrule, datetime.fromtimestamp(after, UTC), task_timezone(task)
            )
            if missed is None or missed.timestamp() > observed_at:
                return
            scheduled_at = int(missed.timestamp())
            run_id = uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"scheduled-missed:{task.workspace_id}:{task.id}:{scheduled_at}",
            ).hex
            if await asyncio.to_thread(store.get_run, run_id) is not None:
                return
            try:
                await asyncio.to_thread(
                    store.create_run,
                    run_id,
                    task.id,
                    "failed",
                    scheduled_at,
                    finished_at=observed_at,
                    error=(
                        f"Scheduled occurrences from {missed.isoformat()} through "
                        f"{datetime.fromtimestamp(observed_at, UTC).isoformat()} were missed "
                        "while the scheduler was unavailable. No catch-up run was launched."
                    ),
                    error_code="schedule_missed",
                )
            except IntegrityError:
                if await asyncio.to_thread(store.get_run, run_id) is None:
                    raise

    return on_missed


def build_on_fire(
    deps: FireDeps,
    *,
    launch_dispatch: LaunchDispatch | None = None,
) -> Callable[[int, str], Awaitable[bool]]:
    """Build the real ``on_fire`` callback bound to server ``deps``.

    :param deps: Server stores/registries the fire path operates on.
    :param launch_dispatch: Seam that launches the runner and dispatches the
        prompt for a created session. Defaults to the real connected-host
        implementation; tests inject a fake.
    :returns: An ``async on_fire(workspace_id, scheduled_task_id)`` suitable for
        :class:`ScheduledTaskScheduler`. False tells it to remove an inactive
        task's timer; an overlapping fire keeps its next occurrence armed.
    """
    fire_dispatch = _build_fire_dispatch(deps, launch_dispatch)

    async def on_fire(workspace_id: int, scheduled_task_id: str) -> bool:
        result = await _trigger_fire(
            deps,
            workspace_id,
            scheduled_task_id,
            fire_dispatch,
            require_active=True,
        )
        return result is not _FireResult.INACTIVE

    return on_fire


# A trigger's session must be quiet this long after its last change before it is polled,
# since an agent can pause between steps.
BUSY_QUIET_SECONDS = 2 * 60
# While its session looks busy, a trigger automation still gets a prompt this often, so a
# stale "running" status cannot stall it.
BUSY_SKIP_MAX_SECONDS = 10 * 60


async def _continued_session_activity(deps: FireDeps, task: ScheduledTask) -> Any | None:
    """The persisted activity of the session *task* continues, or ``None`` if it has none.

    The scheduler polls without the owner's identity, which only a fire assumes, so it
    reads session activity, which needs no caller access check. The fire itself still
    checks the session before it sends anything.
    """
    session_id = task.session_id
    if task.session_mode != "continue" or session_id is None:
        return None
    activity = await asyncio.to_thread(deps.conversation_store.get_session_activity, [session_id])
    return activity.get(session_id)


def session_is_busy(session_id: str, session: Any) -> bool:
    """Whether a session shows a turn in progress, or waits on an approval or a question."""
    from omnigent.server.routes._sessions.helpers import _session_status_from_cache

    running = _session_status_from_cache(session_id, session.live_status) == "running"
    # A native session can report idle while it waits on an approval or a question.
    waiting = session.runner_id is not None and bool(session.pending_elicitation_count)
    return running or waiting


def _session_awaits_answer(session: Any) -> bool:
    """Whether a native session waits on an approval or a question from a live runner.

    Such a session can report idle while it waits, so it is checked apart from its status.
    A terminal prompt with no web card (Claude Code's own question or permission dialog)
    shows only as the reason its agent is parked, ``blocked_on``. A provider retry also
    sets ``blocked_on`` while its turn works on, so it doesn't count. A dead runner's
    prompts died with it, though its persisted count stays until it reconnects.
    """
    if session.runner_id is None or not runner_seen_is_fresh(session.runner_last_seen):
        return False
    if session.pending_elicitation_count:
        return True
    return blocked_on_asks_person(getattr(session, "blocked_on", None))


def build_session_busy(deps: FireDeps) -> Callable[[ScheduledTask], Awaitable[bool]]:
    """Build the persistent scheduler's check of whether a task's continued session is busy.

    A run that continues a session finishes once its prompt is delivered, so the session
    itself shows whether that prompt is still being worked on.
    """

    async def session_busy(task: ScheduledTask) -> bool:
        session = await _continued_session_activity(deps, task)
        return session is not None and session_is_busy(task.session_id or "", session)

    return session_busy


def build_session_awaits_answer(deps: FireDeps) -> Callable[[ScheduledTask], Awaitable[bool]]:
    """Build the persistent scheduler's check of whether a task's continued session waits.

    Unlike :func:`build_session_busy`, a turn in progress doesn't count: a prompt sent
    behind it still queues. Only an unanswered approval or question keeps the session
    from taking it, since nothing runs until a person answers.
    """

    async def session_awaits_answer(task: ScheduledTask) -> bool:
        session = await _continued_session_activity(deps, task)
        return session is not None and _session_awaits_answer(session)

    return session_awaits_answer


def build_busy_until(deps: FireDeps) -> Callable[[ScheduledTask, int, int], Awaitable[int | None]]:
    """Build the persistent scheduler's check for when to poll a trigger automation.

    The check returns ``None`` to poll now, or the time to check again. A continue task
    with a recorded session waits while the session is busy: until
    :data:`BUSY_QUIET_SECONDS` after its last change if it is idle, or *recheck_s* from
    now, the trigger's poll delay as the scheduler passes it, while it shows as running
    (a turn in progress, or waiting on an approval or question), has an approval or
    question pending, or the previous poll is still being delivered. It never waits past
    :data:`BUSY_SKIP_MAX_SECONDS` after the latest poll went out.
    """

    async def busy_until(task: ScheduledTask, now: int, recheck_s: int) -> int | None:
        if manager_poll_held(deps.app_state, task):
            # Factory is off: move the poll on without recording a skipped run.
            return now + TRIGGER_POLL_SECONDS
        session = await _continued_session_activity(deps, task)
        if session is None:
            return None
        runs, _ = await asyncio.to_thread(deps.scheduled_task_store.list_runs, task.id, limit=1)
        latest = runs[0] if runs else None
        # The previous poll may still be on its way in, e.g. while a sandbox starts.
        delivering = latest is not None and latest.status in ("scheduled", "starting")
        if session_is_busy(task.session_id or "", session) or delivering:
            until = now + recheck_s
        else:
            until = session.updated_at + BUSY_QUIET_SECONDS
        if until <= now:
            return None
        # The latest poll went out at the task's last firing or when its newest run started,
        # whichever is later; either can be later than the poll was due.
        sent_times = [task.last_run_at]
        if latest is not None:
            sent_times.append(
                latest.fired_at if latest.fired_at is not None else latest.scheduled_at
            )
        sent_at = max((t for t in sent_times if t is not None), default=None)
        if sent_at is None:
            return None
        backstop = sent_at + BUSY_SKIP_MAX_SECONDS
        return min(until, backstop) if backstop > now else None

    return busy_until


def build_run_now(
    deps: FireDeps,
    *,
    launch_dispatch: LaunchDispatch | None = None,
) -> Callable[..., Awaitable[bool]]:
    """Build the manual "run now" trigger — an immediate fire of a task.

    Legacy timers only: reuses :func:`_run_fire_for_task` and its process-local
    ``_IN_FLIGHT_TASKS`` overlap guard. With ``automations_v2``, Run now is a
    claimed run started through the database scheduler instead.
    Unlike :func:`build_on_fire`, a paused task is runnable here
    (``require_active=False``). A deleted or missing task is still a no-op.

    Fire-and-forget like the scheduler path: the session create + launch runs in
    the background and the returned callback resolves as soon as the fire is
    accepted. The caller (the ``POST /run`` route) therefore returns ``202
    Accepted`` rather than the finished run.

    :returns: ``async run_now(workspace_id, scheduled_task_id) -> bool`` that
        returns ``True`` if a fire was started, ``False`` if it was skipped
        (row gone, or a fire for that task is already in flight).
    """
    deps = replace(deps, host_reconnect_grace_s=0)
    fire_dispatch = _build_fire_dispatch(deps, launch_dispatch)

    async def run_now(
        workspace_id: int, scheduled_task_id: str, *, authorized_session_id: str | None = None
    ) -> bool:
        result = await _trigger_fire(
            deps,
            workspace_id,
            scheduled_task_id,
            fire_dispatch,
            require_active=False,
            authorized_session_id=authorized_session_id,
        )
        return result is _FireResult.STARTED

    return run_now


def _build_fire_dispatch(deps: FireDeps, launch_dispatch: LaunchDispatch | None) -> _FireDispatch:
    """Build the per-target launch seams shared by the scheduler and run-now.

    A test-injected ``launch_dispatch`` is used for BOTH targets (no preflight),
    so a fake fire can exercise either the connected-host or managed-sandbox
    branch. The real path builds the connected-host dispatch/preflight plus the
    managed-sandbox dispatch.
    """
    if launch_dispatch is not None:
        return _FireDispatch(
            connected=launch_dispatch,
            connected_preflight=None,
            managed=launch_dispatch,
            reuse=launch_dispatch,
        )
    return _FireDispatch(
        connected=_make_connected_host_dispatch(deps),
        connected_preflight=_make_connected_host_preflight(deps),
        managed=_make_managed_sandbox_dispatch(deps),
        reuse=_make_reuse_dispatch(deps),
        managed_start=_make_managed_sandbox_start(deps),
    )


async def _trigger_fire(
    deps: FireDeps,
    workspace_id: int,
    scheduled_task_id: str,
    fire_dispatch: _FireDispatch,
    *,
    require_active: bool,
    authorized_session_id: str | None = None,
) -> _FireResult:
    """Synchronously guard a fire, then dispatch the run in the background.

    Shared by the scheduled fire path (``require_active=True``) and the manual
    run-now trigger (``require_active=False``). The re-read + guard run
    synchronously so an obviously dead fire costs nothing; the create/launch is
    fire-and-forget so the caller (scheduler timer or ``POST /run`` route)
    returns immediately.

    :returns: Whether work started, the task is inactive, or a fire is already
        in flight. Only an inactive task should lose its recurring timer.
    """
    # Re-read the row: never trust the caller. A deleted (or, for the scheduled
    # path, non-active) row is a logged no-op done synchronously.
    with workspace_scope(workspace_id):
        task = await asyncio.to_thread(deps.scheduled_task_store.get, scheduled_task_id)
        if task is None:
            _logger.info("scheduled fire: task %s no longer exists — skipping", scheduled_task_id)
            return _FireResult.INACTIVE
        if task.state == "deleted" or (require_active and task.state != "active"):
            _logger.info(
                "scheduled fire: task %s is %s (not active) — skipping",
                scheduled_task_id,
                task.state,
            )
            return _FireResult.INACTIVE

    key = (workspace_id, scheduled_task_id)
    if key in _IN_FLIGHT_TASKS:
        _logger.info("scheduled fire: task %s already in flight — skipping", scheduled_task_id)
        return _FireResult.IN_FLIGHT
    _IN_FLIGHT_TASKS.add(key)

    # Fire-and-forget: the session create + launch runs in the background so the
    # caller returns immediately (the scheduler re-arms the timer now; the route
    # returns 202).
    fire_task = asyncio.create_task(
        _run_fire(
            deps,
            workspace_id,
            scheduled_task_id,
            fire_dispatch,
            require_active,
            authorized_session_id,
        ),
        name=f"scheduled-fire-{scheduled_task_id}",
    )
    _PENDING_FIRES.add(fire_task)
    fire_task.add_done_callback(_PENDING_FIRES.discard)
    fire_task.add_done_callback(lambda _task: _IN_FLIGHT_TASKS.discard(key))
    return _FireResult.STARTED


async def _run_fire(
    deps: FireDeps,
    workspace_id: int,
    scheduled_task_id: str,
    fire_dispatch: _FireDispatch,
    require_active: bool = True,
    authorized_session_id: str | None = None,
) -> None:
    """Background body of a firing: create session, grant, launch, record run.

    Wrapped so any failure is logged rather than propagated — a failed fire must
    not crash the scheduler. ``require_active`` mirrors the synchronous guard:
    the scheduled path requires an active row, run-now allows a paused row.
    """
    with workspace_scope(workspace_id):
        task = await asyncio.to_thread(deps.scheduled_task_store.get, scheduled_task_id)
        if task is None:
            _logger.info("scheduled fire: task %s no longer exists — skipping", scheduled_task_id)
            return
        if task.state == "deleted" or (require_active and task.state != "active"):
            _logger.info(
                "scheduled fire: task %s is %s (not active) — skipping",
                scheduled_task_id,
                task.state,
            )
            return

        if authorized_session_id is not None and (
            task.session_id != authorized_session_id or task.session_mode != "continue"
        ):
            return
        # Only the scheduled path requires an active task; Run now fires a paused one too.
        recorder = _NewRunRecorder(deps, task, int(time.time()), scheduled=require_active)
        try:
            with (
                account_authority_scope(task.user_id, task.account_generation),
                host_owner_scope(task.user_id, task.account_generation),
            ):
                await _run_fire_for_task(
                    deps,
                    task,
                    fire_dispatch,
                    recorder,
                    authorized_session_id=authorized_session_id,
                )
        except Exception:
            _logger.exception("scheduled fire: task %s failed", task.id)
        finally:
            # A fire that fails before recording its run must not leave its session counted.
            recorder.release()


async def _refused_team_task(task: ScheduledTask, recorder: _FireRecorder) -> bool:
    """Refuse team runs before entering the owner's identity or using credentials."""
    if not task.owner_team:
        return False
    await recorder.finish(
        "failed", error=TEAM_EXECUTION_UNAVAILABLE, error_code="team_execution_unavailable"
    )
    return True


async def _run_fire_for_task(
    deps: FireDeps,
    task: ScheduledTask,
    fire_dispatch: _FireDispatch,
    recorder: _FireRecorder,
    *,
    authorized_session_id: str | None = None,
) -> None:
    """Run a task, routed by ``execution_target``, recording progress on *recorder*.

    ``managed_sandbox`` provisions a fresh sandbox per fire (never reusing an
    existing one); ``connected_host`` runs the resolve/validate/launch flow
    below. Any other target records a skipped run. Unexpected errors propagate:
    the legacy caller logs them, and persistent dispatch leaves the claimed run
    for recovery.
    """
    if await skip_disabled_manager_fire(deps.app_state, task, recorder.finish):
        return
    if await _refused_team_task(task, recorder):
        return
    # A deleted / rotated owner registration fires nothing — managed or
    # connected — and disables the task.
    start_fire_stage("owner_identity")
    if await _owner_is_deleted(deps, task):
        await _disable_for_deleted_owner(deps, task, recorder)
        return
    if _automations_off_for_owner(deps, task):
        _logger.info("scheduled fire: task %s skipped: automations are off for its owner", task.id)
        await recorder.finish(
            "skipped",
            error="Automations are off for this automation's owner; this run was skipped.",
            error_code="automations_disabled",
        )
        return
    manager_project, manager_problem = await manager_fire_preflight(
        deps.app_state, deps.scheduled_task_store, task, recorder.check
    )
    if manager_problem is not None:
        await recorder.finish("skipped", error=manager_problem[0], error_code=manager_problem[1])
        return
    if is_proactive_task(task):
        skip = await asyncio.to_thread(fire_skip_reason, deps.app_state, deps.agent_store, task)
        if skip is not None:
            _logger.info("scheduled fire: proactive task %s skipped: %s", task.id, skip)
            await recorder.finish("skipped", error=skip, error_code="proactive_agent_off")
            return
    managed = task.execution_target == "managed_sandbox"
    if not managed and task.execution_target != "connected_host":
        _logger.info(
            "scheduled fire: task %s target %r is not supported — skipping",
            task.id,
            task.execution_target,
        )
        await recorder.finish(
            "skipped",
            error=f"execution_target {task.execution_target!r} not supported yet",
            error_code="unsupported_target",
        )
        return

    if (
        task.continues_session
        and not is_one_time_rule(task.rrule)
        and authorized_session_id is None
    ):
        # A one-time task, such as a reminder, belongs to its session: with the
        # session gone it fails instead of running in a new one without its context.
        await recorder.check()
        try:
            task = await _release_replaceable_session(deps, task)
        except _CannotLaunchScheduledFire as exc:
            # A poll that lands mid-start is not an attempt, so it does not count toward the cap.
            not_an_attempt = ("first_start_in_progress", "first_start_attempts_exhausted")
            status = "skipped" if exc.error_code in not_an_attempt else "failed"
            await recorder.finish(
                status,
                conversation_id=task.session_id,
                error=str(exc),
                error_code=exc.error_code,
            )
            return
    if task.continues_session:
        if not managed:
            try:
                await _await_host_reconnect(deps, task)
            except _CannotLaunchScheduledFire as exc:
                await recorder.finish(exc.status, error=str(exc), error_code=exc.error_code)
                return
        await _continue_session(
            deps, task, fire_dispatch.reuse or _make_reuse_dispatch(deps), recorder
        )
        return

    if task.source_session_id is not None:
        start_fire_stage("session_validation", session_id=task.source_session_id)
        problem = await _source_session_problem(deps, task)
        if problem is not None:
            reason, error_code = problem
            _logger.warning(
                "scheduled fire: task %s cannot start from its source session: %s", task.id, reason
            )
            await recorder.finish("failed", error=reason, error_code=error_code)
            if error_code == "source_session_missing":
                # Every later run would fail the same way.
                await asyncio.to_thread(deps.scheduled_task_store.update, task.id, state="paused")
            return

    try:
        start_fire_stage("workflow_validation")
        # An automation saved continuing one session keeps sending its prompt as before.
        workflow = None if task.session_mode == "continue" else await _task_workflow(deps, task)
    except _CannotLaunchScheduledFire as exc:
        _logger.warning("scheduled fire: task %s cannot start its workflow: %s", task.id, exc)
        await recorder.finish("failed", error=str(exc), error_code=exc.error_code)
        if exc.error_code == "workflow_missing":
            # Every later run would fail the same way.
            await asyncio.to_thread(deps.scheduled_task_store.update, task.id, state="paused")
        return

    dispatch = fire_dispatch.managed if managed else fire_dispatch.connected
    preflight = None if managed else fire_dispatch.connected_preflight

    # Resolve this fire's host/workspace without changing the stored task.
    # A managed launch starts hostless and binds a fresh sandbox afterward.
    try:
        start_fire_stage("host_validation")
        effective = await _resolve_effective_task(deps, task)
    except _CannotLaunchScheduledFire as exc:
        await _finish_launch_refusal(deps, task, recorder, exc)
        return

    start_fire_stage("input_validation")
    input_error = None if managed else _validate_connected_host_inputs(effective)
    if input_error is not None:
        error, error_code = input_error
        _logger.warning("scheduled fire: task %s cannot run: %s", task.id, error)
        await recorder.finish("failed", error=error, error_code=error_code)
        return

    if preflight is not None:
        try:
            start_fire_stage("host_validation")
            await preflight(effective)
        except _CannotLaunchScheduledFire as exc:
            await _finish_launch_refusal(deps, task, recorder, exc)
            return

    # Check connected-host workspaces, including the resolved HOME default,
    # against the agent's cwd boundary. A new sandbox has no workspace yet.
    validate_workspace = preflight is not None and effective.workspace is not None
    start_fire_stage("input_validation")
    validation = await _validate_fire_session_inputs(
        deps, effective, validate_workspace=validate_workspace
    )
    if isinstance(validation, tuple):
        error, error_code = validation
        _logger.warning("scheduled fire: task %s failed validation: %s", task.id, error)
        await recorder.finish("failed", error=error, error_code=error_code)
        return

    hand_off = managed
    if managed and task.session_mode == "continue":
        joined = await _continued_host_binding(deps, task)
        if joined is not None:
            # The task keeps one sandbox host. A new session joins it in an
            # earlier session's workspace, waking or relaunching it the way a
            # user message would, instead of provisioning a second sandbox.
            effective = replace(effective, host_id=joined[0], workspace=joined[1])
            dispatch = fire_dispatch.reuse or _make_reuse_dispatch(deps)
            hand_off = False

    if task.policies and not _automation_policies_enabled(deps):
        await recorder.finish(
            "failed", error=_POLICIES_DISABLED_ERROR, error_code="automation_policies_disabled"
        )
        return
    await recorder.check()
    # Before this run provisions its sandbox, so the new sandbox gets quota an earlier one freed.
    await _free_earlier_run_sandboxes(deps, task, recorder.run_id)
    try:
        start_fire_stage("session_create")
        effective, agent, persisted_agent_id = await _own_task_agent_binding(deps, effective)
        mcp_selection = await _run_mcp_selection(
            deps, task, effective.host_id or recorder.managed_host_id
        )
        conv = await _create_session(
            deps,
            effective,
            agent=agent,
            manager_project=manager_project,
            labels={
                **_session_labels(task, mcp_selection, recorder.managed_host_id),
                SCHEDULED_TASK_RUN_LABEL_KEY: recorder.run_id,
                SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY: recorder.run_id,
                **({SCHEDULED_TASK_POLICIES_LABEL_KEY: task.id} if task.policies else {}),
            },
            workflow=workflow,
        )
        log_session_created(conv.id)
    except _CannotLaunchScheduledFire as exc:
        await _finish_launch_refusal(deps, task, recorder, exc)
        if exc.error_code == "workflow_missing":
            await asyncio.to_thread(deps.scheduled_task_store.update, task.id, state="paused")
        return
    except Exception:
        _logger.exception("scheduled fire: failed to create session for task %s", task.id)
        await recorder.finish(
            "failed", error="session creation failed", error_code="session_create_failed"
        )
        return
    try:
        start_fire_stage("owner_grant", session_id=conv.id)
        await _grant_owner(deps, effective, conv.id)
    except Exception:
        _logger.exception(
            "scheduled fire: owner grant failed for task %s (session %s)",
            task.id,
            conv.id,
        )
        await _discard_session(deps, conv)
        await recorder.finish(
            "failed",
            error="owner grant failed",
            error_code="owner_grant_failed",
        )
        return
    try:
        if task.policies:
            start_fire_stage("session_policies", session_id=conv.id)
            await sync_task_policies(deps.policy_store, task.id, task.policies, conv.id)
    except (TaskPoliciesNotSet, TaskPolicyConflict):
        _logger.exception(
            "scheduled fire: could not set task %s's policies on session %s", task.id, conv.id
        )
        # A session without the automation's policies must not run or be continued.
        await _discard_session(deps, conv)
        await recorder.finish(
            "failed",
            error="could not set the automation's policies on the session",
            error_code="session_policies_failed",
        )
        return
    try:
        # Attach the cap before binding a session that later runs could continue.
        if task.max_cost_usd is not None:
            start_fire_stage("budget_validation", session_id=conv.id)
            await _attach_cost_budget(deps, task, conv.id)
    except _BudgetNotSet:
        _logger.exception(
            "scheduled fire: could not set task %s's cost budget on session %s",
            task.id,
            conv.id,
        )
        await _discard_session(deps, conv)
        await recorder.finish(
            "failed",
            error="could not set the automation's cost budget on the session",
            error_code="cost_budget_failed",
        )
        return
    # Recorded only once its owner can use it, so another run that finds it can continue it.
    # Compared as stored: ``effective`` carries this fire's resolved host.
    stored = replace(task, agent_id=persisted_agent_id, updated_at=effective.updated_at)
    try:
        # A connected-host session pins its host, so every later run routes there.
        start_fire_stage("session_record", session_id=conv.id)
        await _keep_first_session(
            deps, stored, conv.id, host_id=None if managed else effective.host_id
        )
    except _SessionTaken as exc:
        await _discard_session(deps, conv)
        await _continue_session(
            deps,
            replace(stored, session_id=exc.session_id),
            fire_dispatch.reuse or _make_reuse_dispatch(deps),
            recorder,
        )
        return
    except _SessionNotRecorded as exc:
        # Running anyway would put this run's work in a session later runs never see.
        if exc.certain:
            await _discard_session(deps, conv)
        await recorder.finish(
            "failed",
            error="could not record the session this automation continues",
            error_code="session_record_failed",
        )
        return
    await recorder.session_created(conv.id)

    _announce_session_added(
        effective.user_id if effective.user_id is not None else deps.single_user_owner, conv.id
    )
    session_triggers.notify("session.created", conv.id, occurrence="created")

    # Default-public access is optional decoration on top of the owner
    # grant, so a failure here must not cancel an otherwise-ready run — the
    # session simply stays private.
    try:
        await _grant_default_public(deps, effective, conv.id)
    except Exception:
        _logger.exception(
            "scheduled fire: default-public grant failed for task %s (session %s); "
            "continuing with a private session",
            task.id,
            conv.id,
        )
    # Before dispatch, so recipients can follow the run from its first turn.
    start_fire_stage("session_sharing", session_id=conv.id)
    await share_new_run_session(
        effective,
        conv,
        permission_store=deps.permission_store,
        app_state=deps.app_state,
        host_registry=deps.host_registry,
    )

    await recorder.check()
    try:
        start_fire_stage("sandbox_create" if managed else "runner_start", session_id=conv.id)
        await dispatch(conv, effective)
    except Exception as exc:
        # The session + grant are already persisted and owner-visible, so a
        # launch/dispatch failure still records a run — just a failed one.
        _logger.exception(
            "scheduled fire: launch/dispatch failed for task %s (session %s)",
            task.id,
            conv.id,
        )
        await recorder.finish("failed", conversation_id=conv.id, **_launch_failure(exc))
        return

    if hand_off:
        await recorder.hand_off_managed(
            conv, replace(effective, workspace=task.workspace), fire_dispatch.managed_start
        )
    else:
        await recorder.finish("running", conversation_id=conv.id)
    _logger.info("scheduled fire: task %s fired session %s", task.id, conv.id)


async def _disable_for_deleted_owner(
    deps: FireDeps, task: ScheduledTask, recorder: _FireRecorder
) -> None:
    _logger.warning(
        "scheduled fire: task %s owner %r registration is inactive; disabling task",
        task.id,
        task.user_id,
    )
    await asyncio.to_thread(deps.scheduled_task_store.update, task.id, state="deleted")
    scheduler = getattr(deps.app_state, "scheduled_task_scheduler", None)
    if scheduler is not None and not getattr(
        deps.app_state, "scheduled_task_dispatch_enabled", False
    ):
        scheduler.remove(task.id)
    await delete_task_grants(deps.permission_store, task.id)
    await recorder.finish(
        "failed",
        error=f"owner {task.user_id!r} registration is no longer active; task disabled",
        error_code="owner_deleted",
    )


async def _pause_for_revoked_identity(
    deps: FireDeps, task: ScheduledTask, *, why: str = "owner can no longer be acted for"
) -> bool:
    """Pause an active task whose owner can no longer be acted for; return whether it paused.

    Unlike disabling a deleted owner's task, pausing keeps the task, its run history
    and its grants. A task completed, paused or given another owner identity since
    the claim is left as it is.
    """
    claimed_identity = (task.user_id, task.account_generation, task.delegation_ref)

    def unchanged(current: ScheduledTask) -> None:
        current_identity = (current.user_id, current.account_generation, current.delegation_ref)
        if current.state != "active" or current_identity != claimed_identity:
            raise OmnigentError(
                "The automation changed after this run was claimed", code=ErrorCode.CONFLICT
            )

    try:
        paused = await asyncio.to_thread(
            deps.scheduled_task_store.update, task.id, state="paused", guard=unchanged
        )
    except Exception as exc:
        if isinstance(exc, OmnigentError) and exc.code == ErrorCode.CONFLICT:
            # The task changed since the claim, or its pause couldn't finish yet.
            _logger.info("scheduled fire: did not pause task %s: %s", task.id, exc)
        else:
            # The next run fails the same way and tries to pause the task again.
            _logger.warning("scheduled fire: could not pause task %s", task.id, exc_info=True)
        return False
    if paused is not None:
        _logger.warning("scheduled fire: task %s %s; paused task", task.id, why)
    return paused is not None


async def _source_session_problem(deps: FireDeps, task: ScheduledTask) -> tuple[str, str] | None:
    """Why a run can't start from the task's source session, with an error code, or ``None``."""
    assert task.source_session_id is not None  # guarded by the caller
    conv = await asyncio.to_thread(
        deps.conversation_store.get_conversation, task.source_session_id
    )
    if conv is None:
        return (
            "the session this automation starts from was deleted, so the automation is paused",
            "source_session_missing",
        )
    if deps.permission_store is not None and not await asyncio.to_thread(
        deps.permission_store.check_access,
        task.user_id or RESERVED_USER_LOCAL,
        conv.id,
        LEVEL_OWNER,
    ):
        return (
            "the automation's owner no longer owns the session it starts from",
            "source_session_incompatible",
        )
    return None


async def _task_workflow(deps: FireDeps, task: ScheduledTask) -> Workflow | None:
    """The saved workflow each run of *task* starts as a run of, or ``None`` if it runs none.

    :raises _CannotLaunchScheduledFire: ``workflows_disabled``, ``workflow_missing``
        when the owner can no longer run it, or ``workflow_invalid``.
    """
    workflow_id = await asyncio.to_thread(task_workflow_id, task)
    if workflow_id is None:
        return None
    return await _load_task_workflow(deps, task, workflow_id)


async def _load_task_workflow(deps: FireDeps, task: ScheduledTask, workflow_id: str) -> Workflow:
    """Authorize the saved workflow at the point its contents are needed."""
    if not workflows_enabled(deps.app_state):
        raise _CannotLaunchScheduledFire(
            "this automation runs a saved workflow, but workflows are disabled on this server",
            error_code="workflows_disabled",
        )
    try:
        return await load_workflow_for_run(
            deps.conversation_store,
            workflow_id,
            user_id=task.user_id,
            permission_store=deps.permission_store,
        )
    except WorkflowNotFoundError as exc:
        raise _CannotLaunchScheduledFire(
            "the saved workflow this automation runs was deleted or is no longer shared "
            "with its owner, so the automation is paused",
            error_code="workflow_missing",
        ) from exc
    except OmnigentError as exc:
        raise _CannotLaunchScheduledFire(
            f"the saved workflow this automation runs can't start: {exc}",
            error_code="workflow_invalid",
        ) from exc


async def _start_workflow_run(
    deps: FireDeps, task: ScheduledTask, conv: Conversation, workflow: Workflow
) -> None:
    """Write *workflow*'s steps as the new session's plan, as a manual launch does.

    :raises _CannotLaunchScheduledFire: With ``workflow_plan_failed``, whose message
        leaves out the storage error, which can carry SQL; the server log keeps it.
    """
    # Host reconnects and session preparation may outlive a workflow grant.
    workflow = await _load_task_workflow(deps, task, workflow.id)
    try:
        await initialize_workflow_plan(
            deps.conversation_store, conv, workflow, user_id=task.user_id
        )
    # Any storage failure, not only the journal's own errors; cancellation still propagates.
    except Exception as exc:
        _logger.exception(
            "scheduled fire: task %s could not write workflow %s's plan", task.id, workflow.id
        )
        raise _CannotLaunchScheduledFire(
            "could not start the run of the saved workflow",
            error_code="workflow_plan_failed",
        ) from exc


async def _release_replaceable_session(deps: FireDeps, task: ScheduledTask) -> ScheduledTask:
    """Drop a continued session that was deleted or never started, so this run starts a new one.

    Not called for one-time (``COUNT=1``) tasks, which fail instead. Only a
    session that no longer exists, or the task's sandbox session whose first
    launch failed, is replaced: nothing ever ran in the latter. One the owner
    archived or that no longer fits the task still fails the run, so a change
    they made is never undone silently. The new session is recorded like a first
    run's, and a managed sandbox is provisioned again when the earlier session's
    workspace is gone (see :func:`_continued_host_binding`).
    """
    session_id = task.session_id
    assert session_id is not None  # guarded by the caller
    start_fire_stage("session_validation", session_id=session_id)
    conv = await asyncio.to_thread(deps.conversation_store.get_conversation, session_id)
    if (
        conv is not None
        and conv.host_id is None
        and manager_factory(deps.app_state, task) is not None
        and await asyncio.to_thread(_active_attach_run, deps, conv.id) is not None
    ):
        # A poll during a manager's start leaves its session for that start to bind.
        raise _CannotLaunchScheduledFire(
            "The watcher's sandbox is still starting",
            error_code="first_start_in_progress",
        )
    # A marked first start that failed before its host bound, or whose first prompt was failed
    # before it ran (Factory off at delivery), starts again with a fresh session.
    retry = (
        conv is not None
        and await initializing_first_start_retry(deps.app_state, task, preflight=True)
        and (conv.host_id is None or await asyncio.to_thread(_first_prompt_failed, deps, conv.id))
    )
    target = watcher_target(task.prompt) if retry else None
    if target is not None and (reason := await _give_up_first_start(deps, task, marked=True)):
        # Attempts that ended in recovery or after binding count too; none launches past the cap.
        raise _CannotLaunchScheduledFire(
            start_failed_reason(target_provider(target), reason),
            error_code="first_start_attempts_exhausted",
        )
    if conv is not None and not retry and not await _sandbox_never_started(deps, task, conv):
        return task
    if watcher_target(task.prompt) is not None and not retry:
        # A watcher's session is only replaced through Repair, never silently.
        raise _CannotLaunchScheduledFire(
            "The watcher's session is missing; use Repair",
            error_code="manager_session_missing",
        )
    if conv is not None and not await _discard_session(deps, conv):
        # Keep the task's reference until deletion succeeds, including across a restart.
        raise _CannotLaunchScheduledFire(
            "the previous failed sandbox session could not be removed; retry cleanup "
            "before starting another session",
            error_code="session_cleanup_failed",
        )
    _logger.info(
        "scheduled fire: task %s continues %s session %s; starting a new one",
        task.id,
        "deleted" if conv is None else "unstarted",
        session_id,
    )
    await asyncio.to_thread(deps.scheduled_task_store.release_session, task.id, session_id)
    # Another run may have recorded its replacement first; continue that one.
    stored = await asyncio.to_thread(deps.scheduled_task_store.get, task.id)
    if stored is None or stored.state == "deleted":
        return task
    return replace(task, session_id=stored.session_id)


def _first_prompt_failed(deps: FireDeps, conversation_id: str) -> bool:
    """Whether the session's first saved prompt was failed, so nothing in it ever ran."""
    inputs, _ = deps.conversation_store.list_pending_inputs_page(conversation_id, limit=1)
    return bool(inputs) and inputs[0].status == "failed"


def _active_attach_run(deps: FireDeps, conversation_id: str) -> Any | None:
    """The run of this session that still holds its manager's start, if any."""
    return deps.scheduled_task_store.get_in_flight_run_for_conversation(
        conversation_id, running_since=int(time.time()) - STALE_RUN_MAX_AGE_SECONDS
    )


async def _sandbox_never_started(deps: FireDeps, task: ScheduledTask, conv: Conversation) -> bool:
    """Whether *conv* is the task's sandbox session left hostless by a failed first launch."""
    if task.execution_target != "managed_sandbox" or not failed_unbound_startup(conv):
        return False
    # A run abandoning its unregistered sandbox fails the prompt before tearing the
    # sandbox down; until that run finishes, no replica may start a replacement.
    if await asyncio.to_thread(
        deps.scheduled_task_store.has_starting_run_for_conversation, conv.id
    ):
        return False
    problem = await continued_session_problem(
        task,
        conv,
        host_store=deps.host_store,
        permission_store=deps.permission_store,
        liveness_lookup=deps.liveness_lookup,
    )
    return problem is None


async def _continue_session(
    deps: FireDeps,
    task: ScheduledTask,
    dispatch: LaunchDispatch,
    recorder: _FireRecorder,
) -> None:
    """Send the task's prompt into the session it continues.

    The prompt goes in the way a user's message would, also while the session is
    busy with an earlier turn, and the run succeeds once it is delivered. Never
    falls back to a new session: one that cannot take the prompt records a
    failed run telling the owner how to start a new one. (A session that was
    deleted or never started is dropped earlier, by
    :func:`_release_replaceable_session`.)
    """
    session_id = task.session_id
    assert session_id is not None  # guarded by the caller
    # Only a first start's prompt carries a Repair record; a continuing run never does.
    MANAGER_RECOVERY.set(None)
    start_fire_stage("session_validation", session_id=session_id)
    conv = await asyncio.to_thread(deps.conversation_store.get_conversation, session_id)
    if conv is not None and conv.agent_id == _task_credential_free_copy_id(task):
        # The first run's session runs the task's credential-free copy while the task keeps
        # naming the source agent, so this run continues that copy.
        task = replace(task, agent_id=conv.agent_id)
    agent = (
        await asyncio.to_thread(deps.agent_store.get, task.agent_id)
        if conv is not None and conv.agent_id == task.agent_id
        else None
    )
    agents_by_id = {agent.id: agent} if agent is not None and agent.bundle_location else {}
    problem = await continued_session_problem(
        task,
        conv,
        host_store=deps.host_store,
        permission_store=deps.permission_store,
        agents_by_id=agents_by_id,
        liveness_lookup=deps.liveness_lookup,
    )
    if problem is not None:
        reason, error_code = problem
        _logger.warning("scheduled fire: task %s cannot continue its session: %s", task.id, reason)
        await recorder.finish(
            "failed", error=f"{reason}; {_recovery_hint(task)}", error_code=error_code
        )
        return
    assert conv is not None
    inherited = await _inherited_permission_problem(deps, task, agent, continued=True)
    if inherited is not None:
        reason, error_code = inherited
        await recorder.finish(
            "failed", conversation_id=session_id, error=reason, error_code=error_code
        )
        return

    await recorder.check()
    start_fire_stage("budget_validation", session_id=session_id)
    spent_usd = await asyncio.to_thread(_session_cost_usd, deps, session_id)
    try:
        await _attach_cost_budget(deps, task, session_id, spent_usd=spent_usd, replace=True)
    except _BudgetNotSet:
        _logger.exception(
            "scheduled fire: task %s could not set the cost cap on session %s",
            task.id,
            session_id,
        )
        await recorder.finish(
            "failed",
            conversation_id=session_id,
            error="could not set the automation's cost cap on the session; any cap it "
            "already had stays in place",
            error_code="continued_session_budget_failed",
        )
        return
    except _BudgetConflict:
        _logger.warning(
            "scheduled fire: task %s session %s already has a cost cap it did not set",
            task.id,
            session_id,
        )
        await recorder.finish(
            "failed",
            conversation_id=session_id,
            error="the session already has a cost cap this automation did not set; remove it "
            f"from the session's policies, or {_recovery_hint(task)}",
            error_code="continued_session_budget_conflict",
        )
        return
    try:
        await _sync_continued_session_policies(deps, task, conv)
    except AutomationPoliciesDisabled:
        await recorder.finish(
            "failed",
            conversation_id=session_id,
            error=_POLICIES_DISABLED_ERROR,
            error_code="automation_policies_disabled",
        )
        return
    except TaskPolicyConflict as exc:
        _logger.warning(
            "scheduled fire: task %s session %s already has a policy named %r it did not set",
            task.id,
            session_id,
            exc.name,
        )
        await recorder.finish(
            "failed",
            conversation_id=session_id,
            error=f"the session already has a policy named {exc.name!r} this automation did "
            f"not set; remove it from the session's policies, or {_recovery_hint(task)}",
            error_code="continued_session_policy_conflict",
        )
        return
    except TaskPoliciesNotSet:
        _logger.exception(
            "scheduled fire: could not set task %s's policies on session %s", task.id, session_id
        )
        await recorder.finish(
            "failed",
            conversation_id=session_id,
            error="could not set the automation's policies on the session",
            error_code="session_policies_failed",
        )
        return
    start_fire_stage("session_sharing", session_id=session_id)
    await sync_continued_session(
        task,
        conv,
        # A run changes the session's sharing only once the automation is shared.
        forced=False,
        permission_store=deps.permission_store,
        app_state=deps.app_state,
        host_registry=deps.host_registry,
    )
    progress = _PromptSendProgress(recorder.dispatching)
    progress_token = _PROMPT_SEND_PROGRESS.set(progress)
    # Stamped before the prompt goes in, so the journal entries the session records
    # are attributed to this run on any replica, even after a restart. A task, so
    # a cancelled fire can still learn whether the write landed.
    stamp = asyncio.ensure_future(
        asyncio.to_thread(
            deps.conversation_store.update_scheduled_run_label,
            session_id,
            recorder.run_id,
            action="begin",
        )
    )
    try:
        await asyncio.shield(stamp)
        conv.labels[SCHEDULED_TASK_RUN_LABEL_KEY] = recorder.run_id
        start_fire_stage("runner_start", session_id=session_id)
        await dispatch(conv, task)
    except BaseException as exc:
        await _settle_run_label(deps, session_id, recorder.run_id, stamp, sent=progress.started)
        if not isinstance(exc, Exception):
            raise
        if await _skip_offline_host_run(
            deps, task, recorder, exc, host_id=conv.host_id, conversation_id=session_id
        ):
            return
        if _is_unreachable_session(exc):
            _logger.warning(
                "scheduled fire: continued session %s is unreachable for task %s: %s",
                session_id,
                task.id,
                exc,
            )
        else:
            _logger.exception(
                "scheduled fire: dispatch into continued session %s failed for task %s",
                session_id,
                task.id,
            )
        # A retry wakes the same session, which the server refuses while it backs off.
        progress.retry_would_repeat = _relaunch_backing_off(deps, session_id)
        await recorder.finish("failed", conversation_id=session_id, **_launch_failure(exc))
        return
    else:
        await _settle_run_label(deps, session_id, recorder.run_id, stamp, sent=True)
        await clear_manager_checkpoint_after_send(deps.app_state)
    finally:
        _PROMPT_SEND_PROGRESS.reset(progress_token)
    await recorder.finish("succeeded", conversation_id=session_id)
    _logger.info("scheduled fire: task %s continued session %s", task.id, session_id)


_POLICIES_DISABLED_ERROR = (
    "this automation has policies, and automation policies are turned off on this server; "
    "it runs again once they are back on, or once its policies are removed"
)


def _automation_policies_enabled(deps: FireDeps) -> bool:
    """Whether runs may read and write automation policies, read live from the flags."""
    flags = getattr(deps.app_state, "feature_flags", None)
    return flags is not None and flags.enabled(Feature.AUTOMATION_POLICIES)


async def _sync_continued_session_policies(
    deps: FireDeps, task: ScheduledTask, conv: Conversation
) -> None:
    """Bring the session's task policies up to date before this run's prompt.

    Setting them fails closed. Removing them is retried by the next run while the
    session's label still names the task, since a policy too many only restricts;
    once another task holds the label they stay until removed by hand. Does
    nothing for a session no task keeps policies on, or while the feature is off.

    :raises AutomationPoliciesDisabled: The task has policies and the feature is off.
    :raises TaskPolicyConflict: See :func:`sync_task_policies`.
    :raises TaskPoliciesNotSet: The task's policies could not be set.
    """
    marked = conv.labels.get(SCHEDULED_TASK_POLICIES_LABEL_KEY) == task.id
    if not task.policies and not marked:
        return
    if not _automation_policies_enabled(deps):
        if task.policies:
            raise AutomationPoliciesDisabled
        return
    start_fire_stage("session_policies", session_id=conv.id)
    try:
        await keep_task_policies_on_session(
            deps.conversation_store,
            deps.policy_store,
            task.id,
            task.policies,
            conv.id,
            held_by=conv.labels.get(SCHEDULED_TASK_POLICIES_LABEL_KEY),
        )
    except TaskPolicyConflict:
        raise
    except Exception as exc:
        if task.policies:
            raise TaskPoliciesNotSet from exc
        _logger.warning(
            "scheduled fire: could not remove task %s's dropped policies from session %s; "
            "the next run retries",
            task.id,
            conv.id,
            exc_info=True,
        )


async def _settle_run_label(
    deps: FireDeps,
    session_id: str,
    run_id: str,
    stamp: asyncio.Future[None],
    *,
    sent: bool,
) -> None:
    """Settle tentative attribution after dispatch or a failure before sending.

    Waits for an outstanding *stamp* first, and is shielded, so a cancelled
    fire still settles the write. Once sending began, delivery is uncertain
    and later failed attempts must be able to restore this run's label.
    """

    async def settle() -> None:
        await asyncio.wait([stamp])
        if stamp.cancelled() or stamp.exception() is not None:
            return  # The stamp never landed.
        try:
            await asyncio.to_thread(
                deps.conversation_store.update_scheduled_run_label,
                session_id,
                run_id,
                action="commit" if sent else "rollback",
            )
        except Exception:
            _logger.exception(
                "scheduled fire: could not settle the run label on session %s",
                session_id,
            )

    await asyncio.shield(asyncio.ensure_future(settle()))


_NEW_SESSION_HINT = "edit the automation to start a new session on its next run"
# A one-time task, such as a reminder, has no next run to change.
_ONE_TIME_HINT = "it has no later run; set a new reminder or create a new automation"


def _recovery_hint(task: ScheduledTask) -> str:
    """What the owner can do about a continued run that failed."""
    return _ONE_TIME_HINT if is_one_time_rule(task.rrule) else _NEW_SESSION_HINT


UNATTENDED_PERMISSION_ERROR_CODE = "permission_mode_not_allowed"
CONTEXT_FULL_ERROR_CODE = "continued_session_context_full"

# Launch flags that start a native CLI without an approval gate, for sessions whose
# live mode has no label; Codex's full bypass is what spec-derived args emit for ``yolo``.
_APPROVAL_SKIPPING_LAUNCH_ARGS: tuple[tuple[str, ...], ...] = (
    *(
        tuple(args)
        for modes in PERMISSION_LAUNCH_ARGS.values()
        for mode, args in modes.items()
        if mode in APPROVAL_SKIPPING_PERMISSION_MODES and args
    ),
    ("--dangerously-skip-permissions",),
    ("--dangerously-bypass-approvals-and-sandbox",),
    ("--ask-for-approval", "never"),
)
_APPROVAL_SKIPPING_VALUE_OPTIONS = frozenset(
    arg for needle in _APPROVAL_SKIPPING_LAUNCH_ARGS for arg in needle[:-1] if arg.startswith("--")
)


def _launch_args_approval_skipping_mode(
    launch_args: Sequence[str], *, harness: str | None = None
) -> str | None:
    """Check original arguments first, then permission options using equals spellings."""
    from omnigent.harness_aliases import canonicalize_harness

    if canonicalize_harness(harness) == "genie":
        # Genie reads its own flag; with none, a session runs with full access.
        genie_mode = genie_session_permission_mode(launch_args)
        return genie_mode if genie_mode in APPROVAL_SKIPPING_PERMISSION_MODES else None
    options = list(launch_args)
    for needle in _APPROVAL_SKIPPING_LAUNCH_ARGS:
        if launch_args_contain(options, needle):
            return " ".join(needle)
    # Add equals spellings without removing any match from the original arguments.
    launch_args = [
        part
        for arg in options
        for part in (
            arg.split("=", 1)
            if arg.partition("=")[0] in _APPROVAL_SKIPPING_VALUE_OPTIONS
            else [arg]
        )
    ]
    for needle in _APPROVAL_SKIPPING_LAUNCH_ARGS:
        if launch_args_contain(launch_args, needle):
            return " ".join(needle)
    # An unresolved harness keeps the conservative policy check.
    if canonicalize_harness(harness) in (
        None,
        "codex-native",
    ) and _codex_effective_policy_skips_approval(options):
        return "--ask-for-approval never"
    return None


def _codex_effective_policy_skips_approval(options: Sequence[str]) -> bool:
    """Whether Codex, reading *options* as it does at launch and resume, never asks.

    This reuses Codex's own normalization, precedence and config decoding, so a legacy
    Full Access profile counts too. Settings it can't read, whether conflicting or too
    deeply nested to parse, count as skipping.
    """
    from omnigent.harnesses.codex_native.app_server import _codex_resume_permission_params
    from omnigent.harnesses.codex_native.launch_args import codex_config_profile

    try:
        # A file profile's policy is only known at launch, so it can't be shown to ask.
        if codex_config_profile(options) is not None:
            return True
        return dict(_codex_resume_permission_params(options)).get("approvalPolicy") == "never"
    except (ValueError, RecursionError):
        return True


def launch_args_skip_approval(launch_args: Sequence[str], *, harness: str | None = None) -> bool:
    """Whether *launch_args* start a native CLI without an approval gate."""
    return _launch_args_approval_skipping_mode(launch_args, harness=harness) is not None


class _Unresolved(Enum):
    """A harness the caller hasn't resolved; ``None`` is a resolved, unknown one."""

    HARNESS = "unresolved"


def session_approval_skipping_mode(
    conv: Conversation,
    *,
    agents_by_id: Mapping[str, Agent] | None = None,
    harness: str | _Unresolved | None = _Unresolved.HARNESS,
) -> str | None:
    """The approval-skipping permission mode *conv* is running in, or ``None``.

    The Claude label tracks the live mode, including switches made inside the
    CLI, so it wins over the launch flags it may have replaced. Without a live
    label, check every original argument first, then permission options using
    the equals spelling, then Codex's own reading of its approval policy.

    :param harness: *conv*'s harness when the caller already resolved it, so the
        session's agent isn't read again.
    """
    claude_mode = conv.labels.get(_CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY)
    if claude_mode:
        return claude_mode if claude_mode in APPROVAL_SKIPPING_PERMISSION_MODES else None
    if conv.labels.get(CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY) == "1":
        return "bypass"
    from omnigent.server.routes._sessions.helpers import _resolve_harness

    launch_args = getattr(conv, "terminal_launch_args", None) or ()
    if harness is _Unresolved.HARNESS:
        harness = _resolve_harness(conv, agents_by_id=agents_by_id)
    # An unflagged Genie session runs with full access, so its empty args skip approval.
    if not launch_args and harness != "genie":
        return None
    return _launch_args_approval_skipping_mode(launch_args, harness=harness)


def _asks_for_approval(task: ScheduledTask) -> bool:
    """Whether *task* selects a permission mode that keeps approval."""
    return (
        task.permission_mode is not None
        and task.permission_mode not in APPROVAL_SKIPPING_PERMISSION_MODES
    )


async def _inherited_permission_problem(
    deps: FireDeps, task: ScheduledTask, agent: Any, *, continued: bool = False
) -> tuple[str, str] | None:
    """Why *task* may not run in its agent's default permission mode.

    A new session applies the task's own mode over that default, so any selected mode
    opts out of it. A continued session wakes in its own mode, the agent's default, so
    only a task that selects a mode keeping approval objects to one that skips it.
    """
    opted_in = not _asks_for_approval(task) if continued else task.permission_mode is not None
    if opted_in:
        return None
    problem = await inherited_approval_skipping_problem(agent, deps.agent_cache)
    return None if problem is None else (problem, UNATTENDED_PERMISSION_ERROR_CODE)


def _relaunch_approval_skipping_mode(conv: Conversation) -> str | None:
    """The approval-skipping mode a stopped Claude Code session relaunches in, or ``None``.

    The runner relaunches from the saved args and owner memory, so the mode is what those
    resolve to, not the unreadable pane label.
    """
    from omnigent.harnesses.claude_native.bridge import (  # noqa: FlagLocalImports
        claude_effective_permission_mode,
    )

    mode = claude_effective_permission_mode(
        conv.terminal_launch_args, conv.labels.get(_CLAUDE_NATIVE_LAUNCH_PERMISSION_MODE_LABEL_KEY)
    )
    return mode if mode in APPROVAL_SKIPPING_PERMISSION_MODES else None


def _runner_is_live(
    conv: Conversation, liveness_lookup: Callable[[list[str]], dict[str, Any]] | None
) -> bool:
    """Whether *conv*'s runner is up, judged as ``/health`` judges it.

    ``runner_id`` outlives a stop or crash until the next launch replaces it, so the
    binding alone does not mean a runner is reading the pane.
    """
    if getattr(conv, "runner_id", None) is None:
        return False
    if liveness_lookup is None:
        return True
    entry = liveness_lookup([conv.id]).get(conv.id)
    return entry is None or entry.runner_online


async def continued_session_problem(
    task: ScheduledTask,
    conv: Conversation | None,
    *,
    host_store: Any | None,
    permission_store: Any | None,
    agents_by_id: Mapping[str, Agent] | None = None,
    liveness_lookup: Callable[[list[str]], dict[str, Any]] | None = None,
) -> tuple[str, str] | None:
    """Why ``conv`` cannot take *task*'s prompts, with an error code, or ``None`` if it can.

    Checked when the owner picks a session and again on every firing, since the
    session and the task can both change in between. A session whose last turn
    overflowed its context window cannot take prompts until it is compacted.
    """
    return await asyncio.to_thread(
        check_continued_session,
        task,
        conv,
        host_store=host_store,
        permission_store=permission_store,
        agents_by_id=agents_by_id,
        liveness_lookup=liveness_lookup,
    )


def continued_session_label_keys() -> tuple[str, ...]:
    """The labels :func:`check_continued_session` reads, for a bounded session read.

    Keep this in step with that function and its placement check.
    """
    from omnigent.server.routes._host_worktree import WORKTREE_ROOT_LABEL_KEY
    from omnigent.server.routes._sessions.common import (
        _LAST_TASK_ERROR_CODE_LABEL_KEY,
        _LAST_TASK_ERROR_MESSAGE_LABEL_KEY,
    )

    return (
        _CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY,
        _CLAUDE_NATIVE_LAUNCH_PERMISSION_MODE_LABEL_KEY,
        CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY,
        SCHEDULED_TASK_ORIGIN_LABEL_KEY,
        SCHEDULED_TASK_WORKTREE_SOURCE_LABEL_KEY,
        WORKTREE_ROOT_LABEL_KEY,
        *MANAGED_REPO_LABEL_KEYS,
        # Only the code and message decide whether the session's context is full.
        _LAST_TASK_ERROR_CODE_LABEL_KEY,
        _LAST_TASK_ERROR_MESSAGE_LABEL_KEY,
    )


def check_continued_session(
    task: ScheduledTask,
    conv: Conversation | None,
    *,
    host_store: Any | None,
    permission_store: Any | None,
    agents_by_id: Mapping[str, Agent] | None = None,
    liveness_lookup: Callable[[list[str]], dict[str, Any]] | None = None,
    hosts_by_id: Mapping[str, Host] | None = None,
) -> tuple[str, str] | None:
    """Check a stored continuation from a worker, shared by firing and manager health.

    :param hosts_by_id: Prefetched hosts to read instead of *host_store*.
    """
    if conv is None:
        return "the session no longer exists", "continued_session_missing"
    # Ownership first: nothing else about a session the owner cannot see is told.
    if permission_store is not None and not permission_store.check_access(
        task.user_id or RESERVED_USER_LOCAL, conv.id, LEVEL_OWNER
    ):
        return "the automation's owner does not own the session", "continued_session_forbidden"
    if conv.archived:
        return "the session is archived", "continued_session_archived"
    if conv.parent_conversation_id is not None:
        return "the session is a sub-agent's session", "continued_session_incompatible"
    if conv.agent_id != task.agent_id:
        return "the session runs a different agent", "continued_session_incompatible"
    # A task without a mode wakes the session in whatever mode it is in.
    unknown_mode = conv.labels.get(_CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY) == "unknown"
    if unknown_mode and _asks_for_approval(task) and _runner_is_live(conv, liveness_lookup):
        # Only a live runner's unreadable pane leaves its mode unknown.
        return "the session's permission mode is unknown", UNATTENDED_PERMISSION_ERROR_CODE
    session_mode: str | None = None
    if _asks_for_approval(task):
        if unknown_mode:
            # A stopped session relaunches from its args and owner memory, never from the pane.
            session_mode = _relaunch_approval_skipping_mode(conv)
        else:
            session_mode = session_approval_skipping_mode(conv, agents_by_id=agents_by_id)
    if session_mode is not None:
        return (
            f"the session is in permission mode {session_mode!r}, which skips approval, but the "
            f"automation selects {task.permission_mode!r}, which asks for it; switch the session "
            "to a mode that asks for approval, or clear the automation's mode",
            UNATTENDED_PERMISSION_ERROR_CODE,
        )
    problem = continued_session_placement_problem(
        task, conv, host_store=host_store, hosts_by_id=hosts_by_id
    )
    if problem is not None:
        return problem
    from omnigent.server.routes._sessions.helpers import _last_task_error_from_labels

    # Classify the stored error as the session's snapshot does. Another prompt
    # would fail the same way and only add to the full history.
    last_error = _last_task_error_from_labels(conv.labels)
    if last_error is not None and last_error["code"] == "context_length_exceeded":
        return (
            "the session's context window is full, so every prompt fails until /compact "
            "runs in it",
            CONTEXT_FULL_ERROR_CODE,
        )
    return None


def continued_session_placement_problem(
    task: ScheduledTask,
    conv: Conversation,
    *,
    host_store: Any | None,
    hosts_by_id: Mapping[str, Host] | None = None,
) -> tuple[str, str] | None:
    """Share continuation placement checks, including the task's own worktree exception."""
    # A pin the task changed since would otherwise be ignored silently: the
    # session keeps running where it was created.
    from omnigent.server.routes._host_worktree import (
        WORKTREE_ROOT_LABEL_KEY,
        recorded_worktree_root,
        worktree_root_fingerprint,
    )

    fingerprint = conv.labels.get(WORKTREE_ROOT_LABEL_KEY)
    own_worktree = (
        task.base_branch is not None
        and conv.labels.get(SCHEDULED_TASK_ORIGIN_LABEL_KEY) == task.id
        and task.workspace is not None
        and conv.labels.get(SCHEDULED_TASK_WORKTREE_SOURCE_LABEL_KEY)
        == worktree_root_fingerprint(task.workspace)
        and conv.git_branch is not None
        and conv.workspace is not None
        and fingerprint is not None
        and recorded_worktree_root(conv.workspace, fingerprint) is not None
    )
    if task.base_branch is not None and not own_worktree:
        return (
            "the session does not use this automation’s random worktree",
            "continued_session_incompatible",
        )
    if (task.host_id is not None and task.host_id != conv.host_id) or (
        task.execution_target != "managed_sandbox"
        and task.workspace is not None
        and task.workspace != conv.workspace
        and not own_worktree
    ):
        return (
            "the session runs on a different host or workspace than the automation pins",
            "continued_session_incompatible",
        )
    # A reminder joining its session's sandbox is held to the host pin above instead.
    if task.execution_target == "managed_sandbox" and not joins_session_sandbox(task):
        if read_managed_repo_workspaces(conv.labels) != _sandbox_workspaces(task):
            return "the session uses a different repository", "continued_session_incompatible"
        if conv.host_id is None:
            # Hostless only while the task's own first run provisions its sandbox.
            # The origin label is server-set, so no other session can claim it.
            if conv.labels.get(SCHEDULED_TASK_ORIGIN_LABEL_KEY) != task.id:
                return "the session does not run in a sandbox", "continued_session_incompatible"
        elif conv.host_id != continued_sandbox_host_id(task.id, task.workspace_id):
            # A continue task routes by its own sandbox host, so a session on another
            # sandbox would be unreachable from the replica running the task.
            return (
                "the session runs in a sandbox this automation did not start",
                "continued_session_incompatible",
            )
    if hosts_by_id is not None:
        host = hosts_by_id.get(conv.host_id) if conv.host_id is not None else None
    else:
        host = (
            host_store.get_host(conv.host_id)
            if host_store is not None and conv.host_id is not None
            else None
        )
    if host is not None:
        if task.execution_target == "managed_sandbox" and not _task_owns_host(task, host):
            return (
                "the session runs in a sandbox the automation's owner does not own",
                "host_not_owned",
            )
        # A team task's pinned host that its owner doesn't own is its team's lasting host.
        in_sandbox = host.sandbox_provider is not None and (
            task.owner_team is None or _task_owns_host(task, host)
        )
        if in_sandbox != (task.execution_target == "managed_sandbox"):
            where = "in a sandbox" if in_sandbox else "on a connected host"
            return (
                f"the session runs {where}, unlike the automation's execution target",
                "continued_session_incompatible",
            )
    return None


class _SessionNotRecorded(Exception):
    """Recording a first firing's session on its task failed.

    ``certain`` means the task was re-read and does not hold the session, so
    the session is safe to delete.
    """

    def __init__(self, *, certain: bool) -> None:
        super().__init__()
        self.certain = certain


class _SessionTaken(Exception):
    """Another run already recorded the session a continue task's first firing created."""

    def __init__(self, session_id: str) -> None:
        super().__init__()
        self.session_id = session_id


async def _keep_first_session(
    deps: FireDeps, task: ScheduledTask, session_id: str, *, host_id: str | None
) -> bool:
    """Record the session a continue task's first firing created as the one it continues.

    Recorded only once the session exists and its owner can use it, so a run
    never finds a recorded session it cannot continue. ``False`` for a ``"new"`` task, or
    when the task changed since this firing read it: the run then uses a
    session the task does not keep, and the next firing starts one for the
    edited task.

    :raises _SessionTaken: Another first firing recorded its session first.
    :raises _SessionNotRecorded: The write failed, and re-reading the task did
        not show it landed.
    """
    if task.session_mode != "continue":
        return False
    try:
        outcome = await asyncio.to_thread(
            deps.scheduled_task_store.adopt_session,
            task.id,
            session_id,
            snapshot=task,
            host_id=host_id,
        )
    except Exception:
        _logger.exception(
            "scheduled fire: could not record the session task %s continues", task.id
        )
        # The write may have committed before the error reached here.
        try:
            stored = await asyncio.to_thread(deps.scheduled_task_store.get, task.id)
        except Exception:
            _logger.exception("scheduled fire: could not re-read task %s", task.id)
            raise _SessionNotRecorded(certain=False) from None
        if stored is not None and stored.session_id == session_id:
            return True
        raise _SessionNotRecorded(certain=True) from None
    if outcome == "taken":
        try:
            stored = await asyncio.to_thread(deps.scheduled_task_store.get, task.id)
        except Exception:
            _logger.exception("scheduled fire: could not re-read task %s", task.id)
            raise _SessionNotRecorded(certain=True) from None
        if stored is None or stored.state == "deleted" or not stored.continues_session:
            raise _SessionNotRecorded(certain=True)
        assert stored.session_id is not None
        raise _SessionTaken(stored.session_id)
    if outcome == "stale":
        _logger.info(
            "scheduled fire: task %s changed during its first run; not keeping its session",
            task.id,
        )
        return False
    return True


async def _discard_session(deps: FireDeps, conv: Conversation) -> bool:
    """Remove an unused session, reporting whether cleanup completed.

    Deleting the session also drops its owner grant.
    """
    from omnigent.server.routes._host_worktree import (
        WORKTREE_ROOT_LABEL_KEY,
        recorded_worktree_root,
    )
    from omnigent.server.routes._sessions.helpers import _remove_session_worktree_best_effort

    try:
        if conv.host_id and conv.workspace and conv.git_branch:
            fingerprint = conv.labels.get(WORKTREE_ROOT_LABEL_KEY)
            root = recorded_worktree_root(conv.workspace, fingerprint)
            if fingerprint is not None and root is not None:
                await _remove_session_worktree_best_effort(
                    host_id=conv.host_id,
                    worktree_path=root,
                    branch=conv.git_branch,
                    delete_branch=True,
                    host_registry=deps.host_registry,
                    reason="scheduled-unused-session",
                    expected_root_fingerprint=fingerprint,
                )
        # A run's copy has file rows; blobs its source still uses stay.
        if deps.file_store is not None:
            orphaned = await asyncio.to_thread(deps.file_store.delete_all_for_session, conv.id)
            if deps.artifact_store is not None:
                for blob_key in orphaned:
                    try:
                        await asyncio.to_thread(deps.artifact_store.delete, blob_key)
                    except Exception:
                        # A blob that won't delete must not keep the session.
                        _logger.warning(
                            "scheduled fire: could not delete blob %s", blob_key, exc_info=True
                        )
        await deps.conversation_store.delete_conversation(conv.id)
        return True
    except Exception:
        _logger.exception("scheduled fire: could not delete the unused session %s", conv.id)
        return False


async def _continued_host_binding(deps: FireDeps, task: ScheduledTask) -> tuple[str, str] | None:
    """The continue task's sandbox host, with a workspace a new session can use there.

    The workspace is the one the task's last run used on that host. ``None``
    when the host does not exist yet or no earlier session on it is known; the
    fire then provisions the sandbox, or replaces it under the same identity.
    """
    if deps.host_store is None or task.last_run_conversation_id is None:
        return None
    host_id = continued_sandbox_host_id(task.id, task.workspace_id)
    host = await asyncio.to_thread(deps.host_store.get_host, host_id)
    if host is None or host.sandbox_provider is None:
        return None
    if not _task_owns_host(task, host):
        return None
    earlier = await asyncio.to_thread(
        deps.conversation_store.get_conversation, task.last_run_conversation_id
    )
    if earlier is None or earlier.host_id != host_id or earlier.workspace is None:
        return None
    if read_managed_repo_workspaces(earlier.labels) != _sandbox_workspaces(task):
        return None
    return host_id, earlier.workspace


def _session_cost_usd(deps: FireDeps, conversation_id: str) -> float:
    """The session's spend so far, as the cost-budget policy counts it."""
    from omnigent.runtime.policies.builder import _policy_usage_seed

    spent = _policy_usage_seed(conversation_id, deps.conversation_store).get("total_cost_usd")
    return float(spent) if isinstance(spent, (int, float)) else 0.0


def _automations_off_for_owner(deps: FireDeps, task: ScheduledTask) -> bool:
    """Whether the automations gate, read in the owner's fire scope, is off for *task*.

    The gate also hides the routes that pause and delete a task, so a task its owner
    can't stop doesn't run. Proactive tasks and Factory managers have their own gates.
    """
    if is_proactive_task(task) or watcher_target(task.prompt) is not None:
        return False
    # The per-caller gate alone: a running scheduler already has automations on.
    gate = getattr(deps.app_state, "automations", None)
    return gate is not None and not deployment_gate_enabled(gate, "automations")


async def _owner_is_deleted(deps: FireDeps, task: ScheduledTask) -> bool:
    """True when the task's captured owner registration is no longer active.

    A NULL owner (single-user / OSS) always resolves to
    :data:`RESERVED_USER_LOCAL` and is never considered deleted; without a
    permission store there is no account to check against.
    """
    if task.user_id is None or deps.permission_store is None:
        return False
    owner = await asyncio.to_thread(deps.permission_store.get_user, task.user_id)
    if owner is None:
        return True
    # External auth does not capture a generation; accounts mode stays strict.
    if task.account_generation is None and not account_checks_enabled():
        return False
    return owner.account_generation != task.account_generation


async def _resolve_effective_task(
    deps: FireDeps, task: ScheduledTask, pinned: _PinnedHost | None = None
) -> ScheduledTask:
    """Resolve the host/workspace the fire actually launches against.

    A managed-sandbox task starts hostless, even if a legacy row has a stale
    host/workspace. The regular managed launch binds a fresh sandbox afterward.

    For connected-host tasks, this fills omitted values for this one fire:

    * ``host_id`` unset → the owner's most-recently-active ONLINE host. No live
      host (or no host store/registry) raises :class:`_CannotLaunchScheduledFire`
      so the caller records a failed run instead of silently no-oping.
    * ``workspace`` unset → the launch host's home directory, canonicalized to an
      absolute realpath via a ``host.stat`` round-trip, so the runner launches
      with a real cwd and the stored row never holds a literal ``~``. This HOME
      default applies whether the host was pinned or resolved above.

    A pinned ``host_id`` is left untouched — not re-resolved — and its liveness is
    enforced by the existing preflight, not here. The resolved values are never
    written back to the stored row; the next fire re-resolves the live host.
    *pinned* is that host's authorization, if the caller already has it.
    """
    if task.execution_target == "managed_sandbox":
        if deps.sandbox_config is None or not deps.sandbox_config.managed_launch_supported:
            raise _CannotLaunchScheduledFire(
                "managed sandboxes are not configured on this server",
                error_code="managed_sandbox_unavailable",
            )
        if task.session_mode == "continue" and deps.host_store is not None:
            host = await _read_host_row(
                deps, continued_sandbox_host_id(task.id, task.workspace_id)
            )
            if host is not None and not _task_owns_host(task, host):
                raise _CannotLaunchScheduledFire(
                    f"sandbox host {host.host_id!r} is not owned by the scheduled task owner",
                    error_code="host_not_owned",
                )
        return replace(task, host_id=None, workspace=None)

    host_id = await _await_host_reconnect(deps, task)
    if host_id is None:
        host_id = task.host_id
        if host_id is None:
            host_id = await _resolve_owner_host(deps, task)
    workspace = task.workspace
    if workspace is None:
        # Authorize a PINNED host's ownership BEFORE the home-dir stat below.
        # ``_resolve_default_workspace`` issues a ``host.stat`` RPC to the host,
        # and the ownership check otherwise lives in the preflight, which runs
        # AFTER resolution — so a task pinning another owner's host would dispatch
        # a stat to a host it doesn't own before being rejected. A host resolved
        # above (``task.host_id`` was None) is by construction the owner's own, so
        # only the pinned case needs this pre-RPC check.
        scope: contextlib.AbstractContextManager[None] = contextlib.nullcontext()
        if task.host_id is not None:
            scope = (pinned or await _authorize_task_host(deps, task, host_id)).scope()
        # Canonicalize the host's home dir to an ABSOLUTE realpath rather than
        # persisting the literal ``~``. ``conv.workspace`` is contracted to be an
        # already-resolved absolute path (many consumers do plain ``Path`` math /
        # ``startswith('/')`` on it without expanding ``~``), so a stat round-trip
        # here mirrors how the normal session-create path stores canonical_path.
        with scope:
            workspace = await _resolve_default_workspace(deps, host_id)
    if host_id is task.host_id and workspace is task.workspace:
        return task
    return replace(task, host_id=host_id, workspace=workspace)


def _online_owner_hosts(deps: FireDeps, task: ScheduledTask) -> list[str]:
    """Snapshot eligible live candidates in activity order on this replica."""
    registry = deps.host_registry
    if registry is None:
        return []
    owner = task.user_id or RESERVED_USER_LOCAL
    connections = ((host_id, registry.get(host_id)) for host_id in registry.online_host_ids())
    eligible = (
        (host_id, conn)
        for host_id, conn in connections
        if conn is not None
        and (conn.owner == owner or (task.user_id is None and conn.owner is None))
        and (task.user_id is None or conn.account_generation == task.account_generation)
        and not conn.registered_with_managed_token
    )
    return [
        host_id
        for host_id, _ in sorted(
            eligible, key=lambda candidate: candidate[1].last_frame_at, reverse=True
        )
    ]


async def _await_host_reconnect(deps: FireDeps, task: ScheduledTask) -> str | None:
    """Wait briefly for an eligible host and return its reusable selection."""
    flags = getattr(deps.app_state, "feature_flags", None)
    if flags is None or not flags.enabled(Feature.SERVING_CAPACITY):
        return None
    registry, store = deps.host_registry, deps.host_store
    grace_s = deps.host_reconnect_grace_s
    if registry is None or store is None or grace_s <= 0:
        return None

    async def available_host() -> str | None:
        if task.host_id is not None:
            return task.host_id if registry.get(task.host_id) is not None else None
        try:
            return await _resolve_owner_host(deps, task)
        except _CannotLaunchScheduledFire as exc:
            if exc.error_code != "no_online_host":
                raise
            return None

    # Reuse unpinned selection's keyed authorization instead of reading it twice.
    host_id = await available_host()
    if host_id is not None:
        return host_id
    if task.host_id is not None:
        await _authorize_pinned_host(
            deps,
            task.user_id,
            task.account_generation,
            task.host_id,
            team=await _task_team(deps, task),
        )
    _logger.info("scheduled fire: task %s waiting up to %.0fs for its host", task.id, grace_s)
    before_wait = await asyncio.to_thread(deps.scheduled_task_store.get, task.id)
    deadline = time.monotonic() + grace_s
    while (remaining := deadline - time.monotonic()) > 0:
        await asyncio.sleep(min(1.0, remaining))
        host_id = await available_host()
        if host_id is not None:
            break
    current = await asyncio.to_thread(deps.scheduled_task_store.get, task.id)
    if current is None or before_wait is None or current.state == "deleted":
        raise _CannotLaunchScheduledFire(
            "The automation was deleted while waiting for its host.",
            error_code="task_unavailable",
            status="skipped",
        )
    # Scheduling cursors and accounting timestamps do not change launch settings.
    current = replace(
        current,
        next_run_at=before_wait.next_run_at,
        last_run_at=before_wait.last_run_at,
        last_run_conversation_id=before_wait.last_run_conversation_id,
        updated_at=before_wait.updated_at,
    )
    if current != before_wait:
        raise _CannotLaunchScheduledFire(
            "The automation changed while waiting for its host; this run was skipped.",
            error_code="task_changed",
            status="skipped",
        )
    if is_proactive_task(current):
        skip = await asyncio.to_thread(fire_skip_reason, deps.app_state, deps.agent_store, current)
        if skip is not None:
            raise _CannotLaunchScheduledFire(
                skip, error_code="proactive_agent_off", status="skipped"
            )
    return host_id


async def _resolve_owner_host(deps: FireDeps, task: ScheduledTask) -> str:
    """Pick the owner's most-recently-active online host for an unpinned task.

    Discovery uses this replica's live connections. Each candidate is checked
    once by its unique key, so refusals cannot restart an unbounded search.

    Server-managed sandbox hosts (``sandbox_provider`` set) are skipped: they
    are launch targets the server creates on demand, not machines a
    connected-host automation should silently reuse (a warm sandbox from an
    interactive session would leak its state into the run and break once it is
    gone). An automation that wants a sandbox uses ``execution_target =
    "managed_sandbox"``, which mints a fresh one.
    """
    if deps.host_store is None or deps.host_registry is None:
        raise _CannotLaunchScheduledFire(
            "connected host registry/store is not configured",
            error_code="host_registry_unavailable",
        )
    # A connected host the owner can't use is a fault to show, not an offline host. An
    # existing sandbox is never used, so it counts as no host.
    refused_connected_host = False
    for host_id in _online_owner_hosts(deps, task):
        try:
            await _authorize_pinned_host(deps, task.user_id, task.account_generation, host_id)
        except _CannotLaunchScheduledFire as exc:
            _logger.debug("scheduled fire: task %s skips host %s: %s", task.id, host_id, exc)
            refused_connected_host |= exc.error_code != "existing_sandbox_not_allowed"
            continue
        if deps.host_registry.get(host_id) is not None:
            return host_id
    raise _CannotLaunchScheduledFire(
        "no online host is available for the scheduled task owner",
        error_code="no_online_host",
        offline_host=not refused_connected_host,
    )


async def _resolve_default_workspace(deps: FireDeps, host_id: str) -> str:
    """Canonicalize the host's home directory to an absolute realpath.

    Sends a ``host.stat`` for :data:`_DEFAULT_WORKSPACE` (``~``) to the resolved
    host — the host expands the tilde against its own ``HOME`` and returns the
    absolute ``canonical_path``, the same value the normal session-create path
    stores. Raises :class:`_CannotLaunchScheduledFire` if the host is gone or
    can't resolve its home dir, so the caller records an honest failed run.
    """
    from omnigent.server.routes._workspace_validation import (
        WorkspaceValidationError,
        _ask_host_stat,
    )

    if deps.host_registry is None:
        raise _CannotLaunchScheduledFire(
            "connected host registry is not configured",
            error_code="host_registry_unavailable",
        )
    host_conn = deps.host_registry.get(host_id)
    if host_conn is None:
        raise _CannotLaunchScheduledFire(
            f"connected host {host_id!r} is not online on this server",
            error_code="host_offline",
            offline_host=True,
            host_id=host_id,
        )
    try:
        stat = await _ask_host_stat(
            host_registry=deps.host_registry,
            host_conn=host_conn,
            path=_DEFAULT_WORKSPACE,
        )
    except WorkspaceValidationError as exc:
        raise _CannotLaunchScheduledFire(
            f"could not resolve a default workspace on host {host_id!r}: {exc}",
            error_code="default_workspace_unresolved",
        ) from exc
    canonical = stat.get("canonical_path")
    if not stat.get("exists") or not isinstance(canonical, str):
        raise _CannotLaunchScheduledFire(
            f"host {host_id!r} did not resolve a home directory for the default workspace",
            error_code="default_workspace_unresolved",
        )
    return canonical


async def _permission_mode_launch_options(
    deps: FireDeps,
    task: ScheduledTask,
    *,
    agent: Agent | None,
    harness: str | None,
    executor: ExecutorSpec | None,
    source: Conversation | None = None,
    factory_active: bool = False,
) -> tuple[list[str] | None, dict[str, str]]:
    """Translate a saved mode, failing if its harness or launch options cannot be resolved."""
    if source is not None:
        try:
            role_options = await role_source_launch_options(
                source,
                agent,
                task.permission_mode,
                deps.agent_cache,
                harness_override=harness,
                factory_active=factory_active,
            )
        except OmnigentError as exc:
            raise _CannotLaunchScheduledFire(
                exc.message, error_code="permission_mode_not_allowed"
            ) from exc
        if role_options is not None:
            return role_options
    if task.permission_mode is None and harness == "genie":
        # Nobody watches an automation's runs, so a Genie one with no saved mode lets
        # Genie's reviewer approve, rather than run unflagged with full access.
        return list(PERMISSION_LAUNCH_ARGS["genie"]["approve-for-me"]), {}
    if task.permission_mode is None and not factory_active:
        return None, {}
    if task.permission_mode is None:
        return factory_scheduled_launch_args(harness, executor, source), {}
    if harness is None:
        raise _CannotLaunchScheduledFire(
            "Cannot resolve the agent's harness to apply the saved permission setting. "
            "Restore access to the agent and retry.",
            error_code="permission_harness_unresolved",
        )
    options = permission_mode_launch_options(harness, task.permission_mode)
    if options is None:
        raise _CannotLaunchScheduledFire(
            f"Saved permission setting {task.permission_mode!r} is not supported by {harness!r}. "
            "Edit the automation to choose a supported permission or clear the override.",
            error_code="permission_mode_unsupported",
        )
    return options


async def _spec_reasoning_effort(deps: FireDeps, task: ScheduledTask) -> str | None:
    """Read ``executor.reasoning_effort`` from the task's agent spec.

    A task with no explicit effort inherits the spec default; a load failure
    uses the harness default. The spec value is validated at load time.
    """
    if deps.agent_cache is None:
        return None
    try:
        agent = await asyncio.to_thread(deps.agent_store.get, task.agent_id)
        if agent is None or getattr(agent, "bundle_location", None) is None:
            return None
        loaded = await asyncio.to_thread(
            deps.agent_cache.load,
            agent.id,
            agent.bundle_location,
            expand_env=agent.operator_authored,
        )
        executor = getattr(loaded.spec, "executor", None)
        return getattr(executor, "reasoning_effort", None) if executor else None
    except Exception:
        _logger.exception(
            "scheduled fire: could not resolve reasoning_effort for task %s; "
            "using harness default",
            task.id,
        )
        return None


async def _presentation_labels(
    deps: FireDeps, task: ScheduledTask, *, agent: Agent | None, harness: str | None
) -> dict[str, str]:
    """Resolve the terminal-first presentation labels for a fired session.

    The interactive New Chat path stamps ``omnigent.ui = "terminal"`` (plus the
    matching ``omnigent.wrapper`` for registered wrappers) at create time so the web
    UI's Chat/Terminal switcher is available; the fire path bypasses that path
    and must stamp the same labels itself, or an automation-created session on a
    terminal harness renders Chat-only with no way to reach its live terminal.

    Two harness shapes get a terminal:

    * A native CLI harness or legacy wrapper — the terminal is the main view.
    * A non-native SDK agent whose runner auto-creates the ``omnigent`` REPL
      terminal — host-bound only (an in-process session has no runner to host
      a terminal), mirroring ``_repl_terminal_ui_labels``.

    Fail-safe: any resolution error omits the labels rather than guessing, so
    the session falls back to Chat-only rather than breaking the fire.
    """
    from omnigent.native.native_coding_agents import (
        native_coding_agent_for_agent_name,
        native_coding_agent_for_harness,
    )
    from omnigent.server.routes.sessions import _repl_terminal_ui_labels

    try:
        if agent is None:
            return {}
        wrapper = native_coding_agent_for_agent_name(agent.name)
        native_agent = native_coding_agent_for_harness(harness)
        if wrapper is not None:
            # Legacy SDK-backed wrappers still own native startup input.
            return (native_agent or wrapper).presentation_labels
        if native_agent is not None:
            return {UI_MODE_LABEL_KEY: UI_MODE_TERMINAL_VALUE}
        # Non-native SDK session: it only gets a REPL terminal when a runner
        # hosts it, so a task with no resolved host stays Chat-only. Resolving
        # the harness for that branch needs the cache.
        if task.host_id is None or deps.agent_cache is None:
            return {}
        return await asyncio.to_thread(
            _repl_terminal_ui_labels,
            agent=agent,
            agent_cache=deps.agent_cache,
            harness_override=harness,
        )
    except Exception:
        _logger.exception(
            "scheduled fire: could not resolve presentation labels for task %s; "
            "session will render Chat-only",
            task.id,
        )
        return {}


async def _own_task_agent(
    deps: FireDeps, task: ScheduledTask
) -> tuple[ScheduledTask, Agent | None]:
    """Move a task saved on another user's agent onto its owner's own copy, once.

    Tasks get the copy when created; this covers ones saved before that.
    """
    run_task, agent, _ = await _own_task_agent_binding(deps, task)
    return run_task, agent


def _task_credential_free_copy_id(task: ScheduledTask) -> str:
    """The id of the one credential-free copy of the task's agent that its fires share."""
    return uuid.uuid5(
        uuid.NAMESPACE_URL, f"omnigent-redacted-agent-copy:{task.id}:{task.agent_id}"
    ).hex


async def _own_task_agent_binding(
    deps: FireDeps, task: ScheduledTask
) -> tuple[ScheduledTask, Agent | None, str]:
    """:func:`_own_task_agent`, also returning the agent id the store holds for the task.

    A credential-free copy (``OMNIGENT_OWNER_ONLY_AGENT_CREDENTIALS``) is used for this run
    only and never recorded, so turning the setting off makes the next run take the owner's
    verbatim copy, as before.
    """
    agent = await asyncio.to_thread(deps.agent_store.get, task.agent_id)
    if agent is None:
        return task, None, task.agent_id

    def caller_owns_source() -> bool:
        # The OWNER of the agent's session keeps its bundle verbatim.
        return (
            deps.permission_store is not None
            and agent.session_id is not None
            and check_session_access(
                task.user_id,
                agent.session_id,
                LEVEL_OWNER,
                deps.permission_store,
                deps.conversation_store,
            )
        )

    bound, redacted = await asyncio.to_thread(
        bind_agent_for_user,
        deps.agent_store,
        deps.artifact_store,
        agent,
        task.user_id,
        caller_owns_source=caller_owns_source,
        # A credential-free copy serves every fire of this task, so fires reuse it rather
        # than add an agent.
        redacted_copy_id=_task_credential_free_copy_id(task),
    )
    if bound.id == agent.id:
        return task, bound, task.agent_id
    if redacted:
        return replace(task, agent_id=bound.id), bound, task.agent_id
    stored = await asyncio.to_thread(deps.scheduled_task_store.update, task.id, agent_id=bound.id)
    # The write moved updated_at; later checks of the snapshot compare against it.
    moved = replace(
        task,
        agent_id=bound.id,
        updated_at=stored.updated_at if stored is not None else task.updated_at,
    )
    return moved, bound, bound.id


async def _agent_revision(deps: FireDeps, conv: Conversation) -> str | None:
    """The bundle the kickoff runs, so the runner can tell when it later changes."""
    agent = await asyncio.to_thread(deps.agent_store.get, conv.agent_id) if conv.agent_id else None
    return (
        mcp_selection_revision(agent.bundle_location, conv.labels) if agent is not None else None
    )


async def _fire_project(deps: FireDeps, task: ScheduledTask) -> Project | None:
    """Return the project to file a fired session into, or ``None``.

    A deleted project leaves the session unfiled and is cleared from the task.
    """
    if task.project_id is None or deps.project_store is None:
        # Without a store the id can't be verified, so file nothing.
        return None
    owner = task.user_id if task.user_id is not None else deps.single_user_owner
    project = await asyncio.to_thread(deps.project_store.get, task.project_id, user_id=owner)
    if project is None:
        _logger.warning(
            "scheduled fire: task %s project %s no longer exists; leaving the session unfiled",
            task.id,
            task.project_id,
        )
        # Clear only if the task still names this project; never fail the run.
        try:
            await asyncio.to_thread(
                deps.scheduled_task_store.clear_project_id, task.id, task.project_id
            )
        except Exception:
            _logger.exception("scheduled fire: task %s could not clear its project", task.id)
        return None
    return project


def _sandbox_workspaces(task: ScheduledTask) -> list[str]:
    """Repository selection, excluding stale directory pins from legacy sandbox tasks."""
    if (
        task.execution_target == "managed_sandbox"
        and task.workspace is not None
        and is_repo_workspace(task.workspace)
    ):
        return [task.workspace]
    return []


async def _run_mcp_selection(
    deps: FireDeps, task: ScheduledTask, host_id: str | None
) -> SessionMcpSelection:
    """The selection of the sandbox a run's session lands in, or the registry's."""
    sandbox = await asyncio.to_thread(
        run_sandbox, deps.sandbox_config, deps.host_store, task.execution_target, host_id
    )
    return mcp_selection_for(sandbox)


def _session_labels(
    task: ScheduledTask,
    mcp_selection: SessionMcpSelection | None = None,
    managed_host_id: str | None = None,
) -> dict[str, str]:
    """Labels a fired session starts with.

    The task's MCP services become its selection's labels, so every run starts
    with the same services. A managed fire's session records the
    sandbox host id it was launched under, so the host routes by that id from
    its first connection and a relaunch keeps the same replica. A task with no
    services writes no selection labels, so a copied session keeps its own. A
    task with notifications off mutes each one for its owner.
    """
    selection_labels = (
        (mcp_selection or mcp_selection_for(None)).session_labels(task.mcp_services)
        if task.mcp_services
        else {}
    )
    labels = {
        **selection_labels,
        SCHEDULED_TASK_ORIGIN_LABEL_KEY: task.id,
        **managed_repo_labels(_sandbox_workspaces(task)),
    }
    if task.execution_target == "managed_sandbox" and managed_host_id is not None:
        from omnigent.server.managed_hosts import REQUESTED_HOST_ID_LABEL_KEY

        labels[REQUESTED_HOST_ID_LABEL_KEY] = managed_host_id
    if (target := watcher_target(task.prompt)) is not None:
        from omnigent.factory.session_messaging import MANAGER_TARGET_LABEL

        # Marks a watcher's session from its first fire, before any forward does.
        labels[MANAGER_TARGET_LABEL] = f"{target.project_id}:{target.connection_id}"
    if not task.notifications:
        labels.update(muted_labels(task.user_id))
    return labels


async def _create_session(
    deps: FireDeps,
    task: ScheduledTask,
    *,
    labels: dict[str, str],
    workflow: Workflow | None,
    manager_project: Project | None = None,
    manager_project_active: bool = False,
    agent: Agent | None = None,
) -> Conversation:
    # Host operations and database threads can commit after caller cancellation.
    creation = asyncio.create_task(
        _create_session_resources(
            deps,
            task,
            labels=labels,
            workflow=workflow,
            manager_project=manager_project,
            manager_project_active=manager_project_active,
            agent=agent,
        )
    )
    try:
        return await asyncio.shield(creation)
    except asyncio.CancelledError:

        async def settle_and_discard() -> None:
            try:
                conv = await creation
            except Exception:
                _logger.exception("scheduled fire: cancelled session creation failed")
            else:
                await _discard_session(deps, conv)

        cleanup = asyncio.create_task(settle_and_discard())
        while not cleanup.done():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.shield(cleanup)
        cleanup.result()
        raise


async def _create_session_resources(
    deps: FireDeps,
    task: ScheduledTask,
    *,
    labels: dict[str, str],
    workflow: Workflow | None,
    manager_project: Project | None = None,
    manager_project_active: bool = False,
    agent: Agent | None = None,
) -> Conversation:
    """Create a conversation bound to the task's agent, carrying the stored spec.

    :param labels: The session's labels, including the run's
        ``SCHEDULED_TASK_RUN_LABEL_KEY``, which the workflow plan records.
    :param workflow: The saved workflow the session starts as a run of, if any: its
        steps become the session's plan before the prompt is sent.
    :raises _CannotLaunchScheduledFire: With ``workflow_plan_failed`` if the plan
        can't be written; the session is discarded.
    """
    from omnigent.server.routes._host_worktree import (
        WORKTREE_ROOT_LABEL_KEY,
        WorktreeHostUnavailableError,
        WorktreeProxyError,
        create_worktree_on_host,
        worktree_root_fingerprint,
    )

    if agent is None:
        agent = await asyncio.to_thread(deps.agent_store.get, task.agent_id)
    project = await _fire_project(deps, task)
    source = (
        await asyncio.to_thread(deps.conversation_store.get_conversation, task.source_session_id)
        if task.source_session_id is not None
        else None
    )
    harness, executor = await _scheduled_agent_executor(agent, deps.agent_cache)
    factory = getattr(deps.app_state, "factory", None)
    owner = task.user_id if task.user_id is not None else deps.single_user_owner
    check_factory = (
        task.permission_mode is None
        and (task.project_id is not None or manager_project is not None)
        and factory is not None
        and factory.may_be_enabled()
        and factory.enabled_for(owner)
    )
    # Link and Repair already checked the unfiled manager's target in the route.
    target = project if task.project_id is not None else manager_project
    factory_active = (
        check_factory
        and target is not None
        and (
            (manager_project_active and task.project_id is None)
            or await asyncio.to_thread(factory.project_active, target)
        )
    )
    launch_args, permission_labels = await _permission_mode_launch_options(
        deps,
        task,
        agent=agent,
        harness=harness,
        executor=executor,
        source=source,
        factory_active=factory_active,
    )
    workspace = task.workspace
    labels = {**labels, **permission_labels}
    task_mode = task.permission_mode
    if (
        task_mode is not None
        and task_mode in _CLAUDE_NATIVE_OWNER_PERMISSION_MODES
        and launch_args == ["--permission-mode", task_mode]
    ):
        labels[_CLAUDE_NATIVE_LAUNCH_PERMISSION_MODE_LABEL_KEY] = task_mode
    worktree = None
    if task.base_branch is not None:
        if task.execution_target != "connected_host" or not task.host_id or not workspace:
            raise ValueError("random worktree requires a connected host and repository workspace")
        host_conn = deps.host_registry.get(task.host_id) if deps.host_registry else None
        if host_conn is None:
            raise _CannotLaunchScheduledFire(
                "connected host is not online",
                error_code="host_offline",
                offline_host=True,
                host_id=task.host_id,
            )
        assert deps.host_registry is not None
        try:
            worktree = await create_worktree_on_host(
                host_registry=deps.host_registry,
                host_conn=host_conn,
                repo_path=workspace,
                branch_name=f"worktree-{uuid.uuid4().hex[:12]}",
                base_branch=task.base_branch,
            )
        except WorktreeHostUnavailableError as exc:
            raise _CannotLaunchScheduledFire(str(exc), error_code="host_offline") from exc
        except WorktreeProxyError as exc:
            raise _CannotLaunchScheduledFire(
                str(exc), error_code="worktree_create_failed"
            ) from exc
        labels[SCHEDULED_TASK_WORKTREE_SOURCE_LABEL_KEY] = worktree_root_fingerprint(workspace)
        workspace = worktree.workspace or worktree.worktree_path
        labels[WORKTREE_ROOT_LABEL_KEY] = worktree_root_fingerprint(worktree.worktree_path)
    conv: Conversation | None = None
    try:
        if task.source_session_id is not None:
            conv = await _copy_source_session_for_run(
                deps,
                task,
                agent=agent,
                source=source,
                harness=harness,
                labels=labels,
                launch_args=launch_args,
                workspace=workspace,
                git_branch=worktree.branch if worktree else None,
                project_id=project.id if project else None,
            )
        else:
            conv = await asyncio.to_thread(
                deps.conversation_store.create_conversation,
                agent_id=task.agent_id,
                title=_scheduled_session_title(task),
                host_id=task.host_id,
                workspace=workspace,
                git_branch=worktree.branch if worktree else None,
                terminal_launch_args=launch_args,
                labels=labels,
                project_id=project.id if project else None,
                **project_fence_options(factory, task.user_id),
            )
        reasoning_effort = task.reasoning_effort
        if reasoning_effort is None:
            reasoning_effort = await _spec_reasoning_effort(deps, task)
        if task.model_override is not None or reasoning_effort is not None:
            updated: Conversation | None = await asyncio.to_thread(
                deps.conversation_store.update_conversation,
                conv.id,
                model_override=task.model_override,
                reasoning_effort=reasoning_effort,
            )
            if updated is not None:
                conv = updated
            else:
                _logger.warning(
                    "scheduled fire: task %s session %s launch settings were not saved",
                    task.id,
                    conv.id,
                )
        # Mirror the interactive path's terminal labels after reloading overrides
        # so the returned conversation carries the Chat/Terminal presentation.
        labels = await _presentation_labels(deps, task, agent=agent, harness=harness)
        if labels:
            await asyncio.to_thread(deps.conversation_store.set_labels, conv.id, labels)
            conv.labels.update(labels)
        if workflow is not None:
            await _start_workflow_run(deps, task, conv, workflow)
        return conv
    except Exception:
        if conv is not None:
            await _discard_session(deps, conv)
        elif worktree is not None:
            from omnigent.server.routes._sessions.helpers import (
                _remove_session_worktree_best_effort,
            )

            assert task.host_id is not None
            await _remove_session_worktree_best_effort(
                host_id=task.host_id,
                worktree_path=worktree.worktree_path,
                branch=worktree.branch,
                delete_branch=True,
                host_registry=deps.host_registry,
                reason="scheduled-create-rollback",
            )
        raise


async def _copy_source_session_for_run(
    deps: FireDeps,
    task: ScheduledTask,
    *,
    agent: Agent | None,
    source: Conversation | None,
    harness: str | None,
    labels: dict[str, str],
    launch_args: list[str] | None,
    workspace: str | None,
    git_branch: str | None,
    project_id: str | None,
) -> Conversation:
    """Start a run's session as a copy of the task's source session.

    The copy takes the task's agent, permission launch args and project, and
    rebuilds any native transcript from its own copied items. A connected-host
    run binds the resolved host and workspace; a sandbox run stays hostless
    until its managed launch binds one.
    """
    assert task.source_session_id is not None  # guarded by the caller
    if agent is None:
        raise _CannotLaunchScheduledFire(
            "the automation's agent no longer exists", error_code="source_session_incompatible"
        )
    try:
        carry = carries_native_history(harness)
    except SourceHistoryUnsupportedError as exc:
        raise _CannotLaunchScheduledFire(
            str(exc), error_code="source_session_incompatible"
        ) from exc
    # Its owner can chat in the source too; a turn still running stays out of the run.
    running = (
        source is not None
        and _session_status_from_cache(source.id, source.live_status) == "running"
    )
    up_to = await asyncio.to_thread(
        last_finished_response_id,
        deps.conversation_store,
        task.source_session_id,
        running=running,
    )
    if up_to is None:
        # A cutoff of None copies everything, a turn still running included.
        raise _CannotLaunchScheduledFire(
            "no finished reply was found in the session this automation starts from",
            error_code="source_session_incompatible",
        )
    from omnigent.inner.native_attachments import FILESYSTEM_ATTACHMENT_HARNESSES
    from omnigent.server.routes.sessions.routes_core import _require_attachment_compatible_history

    if harness not in FILESYSTEM_ATTACHMENT_HARNESSES:
        try:
            # The source can gain attachments after Create; the run's agent must open them.
            await asyncio.to_thread(
                _require_attachment_compatible_history,
                task.source_session_id,
                agent,
                deps.conversation_store,
                deps.file_store,
                up_to_response_id=up_to,
                target_harness=harness,
            )
        except OmnigentError as exc:
            raise _CannotLaunchScheduledFire(
                exc.message, error_code="source_session_incompatible"
            ) from exc
    from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY

    agent_changed = source is not None and source.agent_id != task.agent_id
    if (
        source is not None
        and not agent_changed
        and source.project_id == project_id
        and PROJECT_IDENTITY_LABEL_KEY in source.labels
    ):
        labels = {**labels, PROJECT_IDENTITY_LABEL_KEY: source.labels[PROJECT_IDENTITY_LABEL_KEY]}
    dropped = run_copy_dropped_label_keys(
        source.labels if source is not None else {}, agent_changed=agent_changed
    )
    if task.mcp_services and source is not None:
        # The task's own MCP services replace the copy's rather than adding to
        # them, whichever selection wrote the copy's.
        dropped = dropped | session_mcp_label_keys(deps.sandbox_config, source.labels)
    try:
        conv = await asyncio.to_thread(
            copy_session,
            conversation_store=deps.conversation_store,
            file_store=deps.file_store,
            artifact_store=deps.artifact_store,
            source_id=task.source_session_id,
            title=_scheduled_session_title(task),
            agent_id=task.agent_id,
            created_by=task.user_id or RESERVED_USER_LOCAL,
            project_id=project_id,
            **project_fence_options(getattr(deps.app_state, "factory", None), task.user_id),
            carry_history_into_native=carry,
            labels=labels,
            dropped_label_keys=dropped,
            up_to_response_id=up_to,
            copy_model_settings=False,
            # The copy's provider binding belongs to its agent; another agent resolves its own.
            copy_inference_snapshot=not agent_changed,
            # The run plans and tracks its own work, as a run in a new session
            # does; its copied history still shows the source's plan.
            copy_journal=False,
            terminal_launch_args=launch_args,
            override_terminal_launch_args=True,
        )
    except HTTPException as exc:
        # The deployment's attachment policy refuses a file the session holds.
        raise _CannotLaunchScheduledFire(
            str(exc.detail), error_code="source_session_incompatible"
        ) from exc
    except SourceCopyIncompleteError as exc:
        # The run never receives this copy, so its cleanup can't delete it.
        await _discard_session(deps, exc.copy)
        raise
    if task.host_id is not None:
        try:
            conv = await asyncio.to_thread(
                deps.conversation_store.set_host_id, conv.id, task.host_id, workspace, git_branch
            )
        except Exception:
            # The caller never receives this session, so its cleanup can't delete it.
            await _discard_session(deps, conv)
            raise
    return conv


_COST_BUDGET_HANDLER = "omnigent.policies.builtins.cost.cost_budget"
_COST_BUDGET_POLICY_NAME = COST_BUDGET_POLICY_NAME


def _cost_budget_policy_id(task_id: str, conversation_id: str) -> str:
    """The id a task's cost cap has in a session, so its later fires find it by key.

    Scoped to the task as well, so an automation only ever changes its own cap,
    never one another automation continuing the same session set.
    """
    return uuid.uuid5(
        uuid.NAMESPACE_URL, f"omnigent:{_COST_BUDGET_POLICY_NAME}:{task_id}:{conversation_id}"
    ).hex


class _BudgetConflict(Exception):
    """The session already has a cost cap that is not this task's."""


class _BudgetNotSet(Exception):
    """A session's cap could not be set; a task with a budget must not run uncapped."""


async def _attach_cost_budget(
    deps: FireDeps,
    task: ScheduledTask,
    conversation_id: str,
    *,
    spent_usd: float = 0.0,
    replace: bool = False,
) -> None:
    """Attach a cost_budget policy to a session spawned by a scheduled task.

    The budget is per fire, and the policy gates cumulative session spend, so a
    continued session's cap is set to ``spent_usd`` plus the budget. With
    ``replace``, the cap an earlier fire set under the session's fixed id is
    updated in place, so a failed write leaves it in force; a budget since
    cleared deletes it.

    A configured budget must be attached before the run proceeds. A missing
    policy store is only tolerated for an uncapped task or clearing a budget.

    :raises _BudgetConflict: With ``replace``, when the session already has a
        cap under another id: another automation's, or one set before caps had
        a fixed id. That cap would keep applying, so the run should not go on.
    :raises _BudgetNotSet: When the cap could not be set.
    """
    if task.max_cost_usd is None and not replace:
        return
    if deps.policy_store is None:
        if task.max_cost_usd is not None:
            raise _BudgetNotSet("policy store is unavailable for the configured cost budget")
        return
    from omnigent.runtime.policies.builder import invalidate_session_policy_specs_cache

    policy_id = _cost_budget_policy_id(task.id, conversation_id)
    cap = None if task.max_cost_usd is None else {"max_cost_usd": spent_usd + task.max_cost_usd}
    try:
        if cap is None:
            await asyncio.to_thread(deps.policy_store.delete, policy_id, conversation_id)
        elif not replace or (
            await asyncio.to_thread(
                deps.policy_store.update,
                policy_id,
                conversation_id,
                factory_params=cap,
                enabled=True,
            )
            is None
        ):
            try:
                await asyncio.to_thread(
                    deps.policy_store.create,
                    policy_id=policy_id,
                    session_id=conversation_id,
                    name=_COST_BUDGET_POLICY_NAME,
                    type="python",
                    handler=_COST_BUDGET_HANDLER,
                    factory_params=cap,
                    enabled=True,
                )
            except IntegrityError:
                # The name is taken. Under the fixed id it is another run's cap
                # from moments ago; under any other id it is not this task's.
                if not replace:
                    raise
                if (
                    await asyncio.to_thread(deps.policy_store.get, policy_id, conversation_id)
                    is None
                ):
                    raise _BudgetConflict from None
        if replace:
            invalidate_session_policy_specs_cache(conversation_id)
    except _BudgetConflict:
        raise
    except Exception as exc:
        raise _BudgetNotSet from exc


async def _grant_owner(deps: FireDeps, task: ScheduledTask, conversation_id: str) -> None:
    """Write the LEVEL_OWNER grant so the run is visible to its owner.

    A NULL ``user_id`` (single-user / OSS) resolves to
    :data:`RESERVED_USER_LOCAL`, whose row is created on demand. A real owner's
    row is never (re)created here — a deleted account must stay deleted. When
    ``permission_store`` is ``None`` (no auth configured) this is a no-op — the
    session is still accessible because auth is disabled system-wide.
    """
    if deps.permission_store is None:
        return
    if task.user_id is None:
        await asyncio.to_thread(deps.permission_store.ensure_user, RESERVED_USER_LOCAL)
        owner = RESERVED_USER_LOCAL
    else:
        owner = task.user_id
    await asyncio.to_thread(deps.permission_store.grant, owner, conversation_id, LEVEL_OWNER)


async def _grant_default_public(deps: FireDeps, task: ScheduledTask, conversation_id: str) -> None:
    """Add the default ``__public__`` read grant when the server policy covers
    this run. Best-effort: default-public access is not required for the run to
    proceed, so the caller isolates any failure here rather than failing the run.
    """
    if deps.permission_store is None or deps.app_state is None:
        return
    from omnigent.server.sharing_settings import new_session_starts_public

    if manager_marker_policy(task.prompt, "private"):
        return
    managed = is_managed_run_session(task, task.host_id, deps.host_registry)
    if not new_session_starts_public(deps.app_state, managed=managed, workspace=task.workspace):
        return
    await asyncio.to_thread(deps.permission_store.ensure_user, RESERVED_USER_PUBLIC)
    await asyncio.to_thread(
        deps.permission_store.grant, RESERVED_USER_PUBLIC, conversation_id, LEVEL_READ
    )


async def _record_run(
    deps: FireDeps,
    task: ScheduledTask,
    conversation_id: str | None,
    scheduled_at: int,
    *,
    status: str,
    error: str | None = None,
    error_code: str | None = None,
    run_id: str | None = None,
) -> None:
    """Stamp last_run_* on the task and write a scheduled_task_runs row."""
    await asyncio.to_thread(
        _record_run_sync,
        deps,
        task,
        conversation_id,
        scheduled_at,
        status,
        error=error,
        error_code=error_code,
        run_id=run_id,
    )


def _record_run_sync(
    deps: FireDeps,
    task: ScheduledTask,
    conversation_id: str | None,
    scheduled_at: int,
    status: str,
    *,
    error: str | None = None,
    error_code: str | None = None,
    run_id: str | None = None,
) -> None:
    """Synchronous run recording body for ``asyncio.to_thread`` callers."""
    now = _stamp_last_run_sync(deps, task, conversation_id)
    deps.scheduled_task_store.create_run(
        run_id or _new_id(),
        task.id,
        status,
        scheduled_at,
        conversation_id=conversation_id,
        fired_at=now,
        error=error,
        error_code=error_code,
    )


def _stamp_last_run_sync(deps: FireDeps, task: ScheduledTask, conversation_id: str | None) -> int:
    """Stamp ``last_run_at`` (and the fired session, if any) on the task; return the time."""
    now = int(time.time())
    update_fields: dict[str, Any] = {"last_run_at": now}
    if conversation_id is not None:
        update_fields["last_run_conversation_id"] = conversation_id
    deps.scheduled_task_store.update(task.id, **update_fields)
    return now


async def _validate_fire_session_inputs(
    deps: FireDeps,
    task: ScheduledTask,
    *,
    validate_workspace: bool,
    pinned: _PinnedHost | None = None,
) -> Agent | tuple[str, str]:
    """Return the validated agent or a failure reason and code. *pinned* is the task's host
    authorization, if the caller already has it.

    :raises _CannotLaunchScheduledFire: When a team task's host isn't its team's.
    """
    try:
        owner = task.user_id
        agent = await validate_session_agent(
            user_id=owner,
            agent_id=task.agent_id,
            agent_store=deps.agent_store,
            permission_store=deps.permission_store,
            conversation_store=deps.conversation_store,
        )
        validate_session_model_metadata(
            model_override=task.model_override,
            reasoning_effort=task.reasoning_effort,
        )
        # The agent's default could change after the task was saved.
        inherited = await _inherited_permission_problem(deps, task, agent)
        if inherited is not None:
            return inherited
        validate_scheduled_permission_mode(task.permission_mode)
        # An unresolvable or incompatible mode fails session creation.
        if validate_workspace:
            if task.host_id is None or task.workspace is None:
                return (
                    "scheduled tasks connected-host execution requires host_id and workspace",
                    "missing_execution_input",
                )
            host_owner = owner
            scope: contextlib.AbstractContextManager[None] = contextlib.nullcontext()
            if task.owner_team is not None:
                # A team task's host is its team's, checked here, not its owner's.
                pinned = pinned or await _authorize_task_host(deps, task, task.host_id)
                scope = pinned.scope()
                host_owner = None
            with scope:
                await validate_existing_host_workspace(
                    user_id=host_owner,
                    host_id=task.host_id,
                    workspace=task.workspace,
                    agent=agent,
                    agent_cache=deps.agent_cache,
                    host_store=deps.host_store,
                    host_registry=deps.host_registry,
                    host=pinned.host if pinned is not None else None,
                )
    except OmnigentError as exc:
        return exc.message, exc.code
    except _CannotLaunchScheduledFire:
        raise
    except Exception:
        _logger.exception("scheduled fire: unexpected validation failure for task %s", task.id)
        return "scheduled task validation failed", ErrorCode.INTERNAL_ERROR
    return agent


def _validate_connected_host_inputs(task: ScheduledTask) -> tuple[str, str] | None:
    """Return a failure reason/code when a task lacks connected-host inputs."""
    if not isinstance(task.host_id, str) or not task.host_id.strip():
        return "scheduled tasks connected-host execution requires host_id", "missing_host_id"
    if not isinstance(task.workspace, str) or not task.workspace.strip():
        return (
            "scheduled tasks connected-host execution requires an existing workspace",
            "missing_workspace",
        )
    return None


def _task_owns_host(task: ScheduledTask, host: Any) -> bool:
    """Whether the host belongs to the task owner's current account."""
    if task.user_id is None:
        return True
    return host.user_id == task.user_id and host.account_generation == task.account_generation


async def _read_host_row(deps: FireDeps, host_id: str) -> Any:
    """Read a host row or record a launch refusal on store failure."""
    assert deps.host_store is not None
    try:
        return await asyncio.to_thread(deps.host_store.get_host, host_id)
    except Exception as exc:
        _logger.exception("scheduled fire: could not read sandbox host %s", host_id)
        raise _CannotLaunchScheduledFire(
            "could not read the automation's sandbox host registration",
            error_code="host_store_failed",
        ) from exc


async def _authorize_pinned_host(
    deps: FireDeps,
    owner: str | None,
    generation: str | None,
    host_id: str,
    *,
    allow_sandbox: bool = False,
    team: FactoryTeam | None = None,
) -> Host:
    """Verify a host belongs to the task owner (local store read, no host RPC).

    Shared by the preflight and by :func:`_resolve_effective_task`'s pre-stat
    check so a task pinning another owner's host is rejected before any RPC
    reaches that host. ``get_host`` is a local DB lookup — it never contacts the
    host. When ``user_id`` is ``None`` (single-user / auth disabled) the owner
    check is skipped, matching the preflight and the rest of the server.
    """
    if deps.host_store is None:
        raise _CannotLaunchScheduledFire(
            "connected host registry/store is not configured",
            error_code="host_registry_unavailable",
        )
    host = await asyncio.to_thread(deps.host_store.get_host, host_id)
    return _require_pinned_host(
        host, owner, generation, host_id, allow_sandbox=allow_sandbox, team=team
    )


async def _task_team(deps: FireDeps, task: ScheduledTask) -> FactoryTeam | None:
    """The verified team a team task runs for, read through its project, or None for a
    personal task.

    :raises _CannotLaunchScheduledFire: When the task's team isn't its project's team now.
    """
    if task.owner_team is None:
        return None
    from omnigent.factory.managed_tasks import watcher_target
    from omnigent.factory.team import factory_team

    target = watcher_target(task.prompt)
    factory = getattr(deps.app_state, "factory", None)
    team = None
    if factory is not None and target is not None:
        project = await asyncio.to_thread(factory.project, target.project_id, refresh_gate=False)
        if project is not None:
            team = await asyncio.to_thread(factory_team, factory, project)
    if team is None or team.owner_team != task.owner_team:
        raise _CannotLaunchScheduledFire(
            "the automation's team is not its project's verified team",
            error_code="host_not_owned",
        )
    return team


@dataclass(frozen=True)
class _PinnedHost:
    """A task's authorized pinned host, and the verified team it runs for, if any."""

    host: Host
    team: FactoryTeam | None

    def scope(self) -> contextlib.AbstractContextManager[None]:
        """Scope team RPCs to the team's verified registration; preserve personal callers'."""
        if self.team is None:
            return contextlib.nullcontext()
        return host_owner_scope(self.team.principal_id, self.host.account_generation)


async def _authorize_task_host(deps: FireDeps, task: ScheduledTask, host_id: str) -> _PinnedHost:
    """Authorize *task*'s pinned host, with the verified team it runs for, once a request."""
    team = await _task_team(deps, task)
    host = await _authorize_pinned_host(
        deps, task.user_id, task.account_generation, host_id, team=team
    )
    return _PinnedHost(host, team)


def _owner_may_use_host(host: Host, owner: str | None, team: FactoryTeam | None) -> bool:
    """Whether *owner*'s work may run on *host*: a project's verified *team* host for a team
    project, never the owner's own, and the owner's own host for any other."""
    if team is not None:
        return is_team_host(team, host.host_id, host.user_id)
    return owner is None or host.user_id == owner


def _require_pinned_host(
    host: Host | None,
    owner: str | None,
    generation: str | None,
    host_id: str,
    *,
    allow_sandbox: bool = False,
    team: FactoryTeam | None = None,
) -> Host:
    """Apply the same authorization to a host already read by its primary key.

    Only a caller that resolved a project's verified *team* passes it. *generation* is the
    owner's registration, which the owner's own host must carry. A team host must carry no
    account registration at all.
    """
    if host is None:
        raise _CannotLaunchScheduledFire(
            f"connected host {host_id!r} was not found",
            error_code="host_not_found",
        )
    if not _owner_may_use_host(host, owner, team):
        raise _CannotLaunchScheduledFire(
            f"connected host {host_id!r} is not owned by the scheduled task owner",
            error_code="host_not_owned",
        )
    expected = None if team is not None else generation
    if owner is not None and host.account_generation != expected:
        raise _CannotLaunchScheduledFire(
            f"connected host {host_id!r} belongs to a different account registration",
            error_code="host_authority_revoked",
        )
    # A team's verified host, checked above, is its project's lasting host, not a sandbox run.
    if host.sandbox_provider is not None and not allow_sandbox and team is None:
        raise _CannotLaunchScheduledFire(
            "automations cannot use an existing sandbox; select a new sandbox for each run",
            error_code="existing_sandbox_not_allowed",
        )

    return host


def _make_connected_host_preflight(deps: FireDeps) -> ConnectedHostPreflight:
    """Build a preflight check for the connected-host execution target."""

    async def _preflight(task: ScheduledTask) -> None:
        if deps.host_registry is None or deps.host_store is None:
            raise _CannotLaunchScheduledFire(
                "connected host registry/store is not configured",
                error_code="host_registry_unavailable",
            )

        host_id = task.host_id
        assert host_id is not None  # guarded by _validate_connected_host_inputs
        # Existence + ownership (local store read; no RPC to the host).
        await _authorize_pinned_host(deps, task.user_id, task.account_generation, host_id)
        if deps.host_registry.get(host_id) is None:
            raise _CannotLaunchScheduledFire(
                f"connected host {host_id!r} is not online on this server",
                error_code="host_offline",
                offline_host=True,
                host_id=host_id,
            )

    return _preflight


def _new_id() -> str:
    """A bare 32-char hex UUID, matching the store's id convention."""
    return uuid.uuid4().hex


class RunnerConnectRateLimited(RuntimeError):
    """A launched runner that its host still reports alive never connected, as under a limit."""


_RATE_LIMITED_START_ERROR = (
    "the runner started but couldn't connect to the server (likely rate limited); "
    "the run starts again once it can"
)


def _deferred_starts_enabled(deps: FireDeps) -> bool:
    """Whether the database scheduler defers a startup a rate limit kept from connecting."""
    flags = getattr(deps.app_state, "feature_flags", None)
    return (
        bool(getattr(deps.app_state, "scheduled_task_dispatch_enabled", False))
        and flags is not None
        and flags.enabled(Feature.AUTOMATION_DEFERRED_STARTS)
    )


async def _raise_if_runner_alive(deps: FireDeps, host_conn: Any, runner_id: str | None) -> None:
    """Raise :class:`RunnerConnectRateLimited` when *runner_id* still runs on its host.

    Off with ``automation_deferred_starts``: the launch fails as before, and the host
    isn't asked.
    """
    from omnigent.server.routes.sessions import _query_host_runner_status

    # A deployment's gate may read a remote flag service, so it's read off the event loop.
    if not await asyncio.to_thread(_deferred_starts_enabled, deps):
        return
    if host_conn is None or runner_id is None or deps.host_registry is None:
        return
    if await _query_host_runner_status(host_conn, deps.host_registry, runner_id) == "alive":
        raise RunnerConnectRateLimited(f"runner {runner_id} is running but couldn't connect")


async def _stop_unused_runner(
    deps: FireDeps, session_id: str, host_id: str, runner_id: str
) -> None:
    """Stop the runner a run launched for its own new session that never got the prompt."""
    from omnigent.server.routes.sessions import _stop_session_host_runner

    await _stop_session_host_runner(session_id, host_id, runner_id, deps.host_registry)


class _SessionUnreachableError(_CannotLaunchScheduledFire):
    """A continued session's runner cannot be reached or woken for this automation."""

    def __init__(self, message: str, *, error_code: str = "launch_failed") -> None:
        super().__init__(message, error_code=error_code)


def _is_unreachable_session(exc: Exception) -> bool:
    """Unreachable sessions are expected until the owner reconnects or wakes them."""
    return isinstance(exc, _SessionUnreachableError) or (
        isinstance(exc, OmnigentError) and exc.code == ErrorCode.RUNNER_UNAVAILABLE
    )


async def _is_offline_user_host(deps: FireDeps, host_id: str | None) -> bool:
    """Check both the local tunnel and persisted liveness of a connected host."""
    from omnigent.server.routes._host_launch import host_liveness_ttl_s
    from omnigent.stores.host_store import host_is_live

    if host_id is None or deps.host_store is None:
        return False
    host_registry, host_store = deps.host_registry, deps.host_store

    def _check() -> bool:
        # The registry's lock is shared with worker threads, so the check runs off the loop.
        if host_registry is not None and host_registry.get(host_id) is not None:
            return False
        # Read after the failure, not reused from before it, so a reconnect during it is seen.
        host = host_store.get_host(host_id)
        return (
            host is not None
            and host.sandbox_provider is None
            and not host_is_live(host, ttl_s=host_liveness_ttl_s())
        )

    try:
        return await asyncio.to_thread(_check)
    except Exception:
        _logger.warning(
            "scheduled fire: could not check whether host %s is offline", host_id, exc_info=True
        )
        return False


async def _owner_hosts_are_offline(deps: FireDeps, task: ScheduledTask) -> bool:
    """Whether none of the owner's user hosts' rows, read now, is live on any server.

    One read on ``uq_hosts_workspace_user_id_name`` (at most 21 rows) per refused
    unpinned run. More rows, or a failed read, isn't offline: the run fails as before.
    """
    from omnigent.server.routes._host_launch import host_liveness_ttl_s

    if deps.host_store is None:
        return False
    owner = task.user_id or RESERVED_USER_LOCAL
    host_store = deps.host_store

    def _may_be_online() -> bool:
        # The same liveness window as a single host's check.
        return host_store.owner_may_have_online_host(
            owner, user_hosts_only=True, ttl_s=host_liveness_ttl_s()
        )

    try:
        return not await asyncio.to_thread(_may_be_online)
    except Exception:
        _logger.warning(
            "scheduled fire: could not check whether task %s's hosts are offline",
            task.id,
            exc_info=True,
        )
        return False


async def _offline_on_every_server(
    deps: FireDeps, task: ScheduledTask, exc: _CannotLaunchScheduledFire
) -> bool:
    """Whether the pinned host *exc* found offline, or every owner host, is offline everywhere.

    An unpinned task's chosen host can go offline while another owner host is live.
    """
    if exc.error_code == "host_offline" and task.host_id is not None:
        return await _is_offline_user_host(deps, exc.host_id)
    return await _owner_hosts_are_offline(deps, task)


_OFFLINE_HOST_SKIP_ERRORS = {
    "host_offline": "The host was offline, so this run was skipped.",
    "no_online_host": "No host was online, so this run was skipped.",
}


def _skips_runs_while_host_offline(task: ScheduledTask, recorder: _FireRecorder) -> bool:
    """Whether an offline host makes this run skipped instead of failed.

    A repeating task's next slot runs once the host is back. A one-time task, a Run now
    request and an event have no later slot for this run, so theirs still fail.
    """
    return recorder.scheduled_occurrence and not is_one_time_rule(task.rrule)


async def _record_offline_host_skip(
    task: ScheduledTask,
    recorder: _FireRecorder,
    *,
    error_code: str,
    reason: str,
    conversation_id: str | None = None,
) -> None:
    _logger.info("scheduled fire: task %s skipped: %s", task.id, reason)
    await recorder.finish(
        "skipped",
        conversation_id=conversation_id,
        error=_OFFLINE_HOST_SKIP_ERRORS[error_code],
        error_code=error_code,
    )


async def _finish_launch_refusal(
    deps: FireDeps, task: ScheduledTask, recorder: _FireRecorder, exc: _CannotLaunchScheduledFire
) -> None:
    """Record a fire that could not launch: skipped if only its host is offline, else *exc*."""
    if (
        exc.offline_host
        and exc.error_code in HOST_OFFLINE_ERROR_CODES
        and _skips_runs_while_host_offline(task, recorder)
        # Missing from this replica's connections; the host rows say whether it's offline.
        and await _offline_on_every_server(deps, task, exc)
    ):
        await _record_offline_host_skip(task, recorder, error_code=exc.error_code, reason=str(exc))
        return
    _logger.warning("scheduled fire: task %s cannot launch: %s", task.id, exc)
    await recorder.finish(exc.status, error=str(exc), error_code=exc.error_code)


async def _skip_offline_host_run(
    deps: FireDeps,
    task: ScheduledTask,
    recorder: _FireRecorder,
    exc: Exception,
    *,
    host_id: str | None,
    conversation_id: str,
) -> bool:
    """Skip, rather than fail, a run whose session can't be woken because its host is offline.

    :returns: ``True`` when the run was recorded as skipped.
    """
    if not _skips_runs_while_host_offline(task, recorder):
        return False
    if not isinstance(exc, _SessionUnreachableError) or not await _is_offline_user_host(
        deps, host_id
    ):
        return False
    await _record_offline_host_skip(
        task,
        recorder,
        error_code="host_offline",
        reason=f"its host {host_id} is offline",
        conversation_id=conversation_id,
    )
    return True


def _launch_failure(exc: Exception) -> dict[str, str]:
    """The error and code a failed launch or dispatch records; a rate-limited start is deferred."""
    if isinstance(exc, _CannotLaunchScheduledFire):
        return {"error": str(exc), "error_code": exc.error_code}
    if isinstance(exc, RunnerConnectRateLimited):
        return {"error": _RATE_LIMITED_START_ERROR, "error_code": RATE_LIMITED_STARTUP_ERROR_CODE}
    return {"error": "runner launch/dispatch failed", "error_code": "launch_failed"}


def _make_connected_host_dispatch(deps: FireDeps) -> LaunchDispatch:
    """Build the real connected-host launch+dispatch seam.

    Uses the task's pinned ``host_id``, launches a runner on it, waits for the
    runner to connect, and dispatches the task's prompt so the agent runs.
    """

    async def _dispatch(conv: Conversation, task: ScheduledTask) -> None:
        from omnigent.server.routes._host_launch import resolve_host_launch
        from omnigent.server.routes.sessions import (
            _launch_runner_on_host,
            _wait_for_runner_client,
        )

        with fire_stage("runner_start", session_id=conv.id):
            if deps.host_registry is None or deps.host_store is None:
                raise RuntimeError("connected host registry/store is not configured")

            owner = task.user_id or RESERVED_USER_LOCAL
            host_id = task.host_id
            if host_id is None or deps.host_registry.get(host_id) is None:
                raise RuntimeError(f"connected host {host_id!r} is not online")

            # Authorize + resolve the live host connection (owner check skipped when
            # auth is disabled, consistent with single-user behavior).
            target = await asyncio.to_thread(
                resolve_host_launch,
                user_id=owner,
                host_id=host_id,
                session_id=conv.id,
                host_store=deps.host_store,
                host_registry=deps.host_registry,
                conversation_store=deps.conversation_store,
                permission_store=deps.permission_store,
            )

            attempt = await _launch_runner_on_host(
                target.conv,
                deps.conversation_store,
                deps.host_registry,
                target.conn,
            )
            if attempt.error is not None:
                raise RuntimeError(f"host launch failed: {attempt.error}")

            runner_client = await _wait_for_runner_client(
                conv.id,
                deps.runner_router,
                deps.tunnel_registry,
                runner_id=attempt.runner_id,
                timeout_s=_RUNNER_CONNECT_TIMEOUT_S,
            )
            if runner_client is None:
                try:
                    await _raise_if_runner_alive(deps, target.conn, attempt.runner_id)
                except RunnerConnectRateLimited:
                    # A deferred try launches its own runner, so stop this one, which never
                    # got the prompt, rather than leave it redialing through the limit.
                    await _stop_unused_runner(deps, conv.id, host_id, attempt.runner_id)
                    raise
                raise RuntimeError("runner did not connect before timeout")

            # Re-read the row: the launch wrote runner_id, and the session-init
            # handshake wants the current agent binding.
            fresh = await asyncio.to_thread(deps.conversation_store.get_conversation, conv.id)
        await _send_prompt(deps, fresh or conv, runner_client, task)

    return _dispatch


# The first run records its session a moment before it starts the sandbox
# launch; a run continuing the session meanwhile waits this long for it.
_LAUNCH_START_WAIT_S = 30.0
_LAUNCH_START_POLL_S = 0.25


async def _await_launch_start(
    deps: FireDeps, conv: Conversation
) -> tuple[Conversation, ManagedLaunch | None]:
    """Wait for a hostless sandbox session's launch to begin, or its host to bind.

    Returns the session as last read and its launch, if one is in flight.
    """
    if deps.managed_launches is None:
        return conv, None
    deadline = time.monotonic() + _LAUNCH_START_WAIT_S
    while True:
        launch = deps.managed_launches.get(conv.id)
        if launch is not None or time.monotonic() >= deadline:
            return conv, launch
        await asyncio.sleep(_LAUNCH_START_POLL_S)
        conv = await asyncio.to_thread(deps.conversation_store.get_conversation, conv.id) or conv
        if conv.host_id is not None:
            return conv, None


def _relaunch_backing_off(deps: FireDeps, session_id: str) -> bool:
    """Whether the server won't wake the session's sandbox for an automation yet.

    After a managed launch fails, automation runs are refused a new one until its
    backoff passes; see :meth:`ManagedLaunchTracker.unattended_backoff`.
    """
    tracker = deps.managed_launches
    return tracker is not None and tracker.unattended_backoff(session_id) is not None


async def _refuse_timer_wake_without_host_here(
    deps: FireDeps, conv: Conversation, host: Host | None
) -> ObservedManagedHost | None:
    """Refuse a timer's wake, before any wake, when this replica can't hold its host.

    A host connected to another replica raises a replay-safe :class:`WrongReplicaError`,
    classified as the runner router does: absent from this replica's registry, and live
    in the store (or no store is wired). A self-hosted host live nowhere raises
    :class:`_SessionUnreachableError`, as the wake ladder would without anything to wake.
    A managed host whose provider reports its sandbox stopped, or whose wake is in
    flight, is left to the ladder: its row can still read live, and it is woken as usual.
    So is any managed host when the deployment doesn't shard host traffic: as for a
    client request, no other replica is taken to hold it, and a live row with no tunnel
    here is a dead daemon for the ladder to wake.
    The host row is read at most once, and not at all when *host* is the row this
    dispatch already loaded, so the ladder never runs after a read that settled it.

    :returns: The host as read here, row or no row, for the ladder to reuse; ``None``
        when nothing was read.
    """
    from omnigent.server.routes import _host_launch
    from omnigent.server.routes._sessions.orchestration import (
        ObservedManagedHost,
        observe_managed_host_connected_elsewhere,
    )

    host_id = conv.host_id
    if (
        host_id is None
        or deps.host_registry is None
        or deps.host_registry.get(host_id) is not None
    ):
        return None
    if (
        conv.runner_id is not None
        and deps.tunnel_registry is not None
        and conv.runner_id in deps.tunnel_registry
    ):
        return None
    elsewhere = WrongReplicaError(
        f"host {host_id} is connected to another replica", host_id=host_id, replay_safe=True
    )
    if deps.host_store is None:
        raise elsewhere
    if host is None or host.host_id != host_id:
        host = await asyncio.to_thread(deps.host_store.get_host, host_id)
    if host is None:
        return ObservedManagedHost(host_id, None)
    if host.sandbox_provider is None:
        if host_is_live(host, ttl_s=_host_launch.host_liveness_ttl_s()):
            raise elsewhere
        raise _SessionUnreachableError("The session's runner could not be reached or restarted.")
    if not _host_launch._deployment_is_sharded():
        return ObservedManagedHost(host_id, host)
    connected, observed = await observe_managed_host_connected_elsewhere(
        conv, host, deps.app_state
    )
    if connected:
        raise elsewhere
    return observed


def _make_reuse_dispatch(deps: FireDeps) -> LaunchDispatch:
    """Build the seam that sends a task's prompt into an existing session.

    Wakes the session's runner through the same ladder a user message uses
    (live runner, relaunch on its online host, or wake its managed sandbox); a
    session whose runner cannot be woken raises so the fire records a failure.
    No user waits on the run, so a sandbox whose recent launches failed is not
    woken again until its backoff passes.
    """

    async def _dispatch(conv: Conversation, task: ScheduledTask) -> None:
        from omnigent.server.routes.sessions import (
            _await_settled_managed_launch,
            ensure_runner_connected,
        )

        if task.kind == "timer":
            # Before any runner is woken, as for a message to the session.
            await _check_timer_wake(deps, task, conv)
        with fire_stage("runner_start", session_id=conv.id):
            launch = None
            if conv.host_id is None and task.execution_target == "managed_sandbox":
                conv, launch = await _await_launch_start(deps, conv)
            if launch is not None:
                # The first run's sandbox is still provisioning. Wait for it the way a
                # user's message does, then read the host and workspace it bound.
                await _await_settled_managed_launch(launch, conv, deps.conversation_store)
                conv = (
                    await asyncio.to_thread(deps.conversation_store.get_conversation, conv.id)
                    or conv
                )
            if task.execution_target == "managed_sandbox" and conv.host_id != (
                continued_task_sandbox_host_id(task)
            ):
                # A sandbox automation's prompt never goes to a runner outside its
                # sandbox, such as a local one a hostless session may have.
                raise _SessionUnreachableError(
                    f"session {conv.id} is not bound to the automation's sandbox"
                )
            host = None
            if task.execution_target == "managed_sandbox":
                host = (
                    await _read_host_row(deps, conv.host_id)
                    if deps.host_store is not None and conv.host_id is not None
                    else None
                )
                if host is None:
                    raise _CannotLaunchScheduledFire(
                        "the automation's sandbox host was not found", error_code="host_not_found"
                    )
                if not _task_owns_host(task, host):
                    raise _CannotLaunchScheduledFire(
                        f"sandbox host {host.host_id!r} is not owned by the scheduled task owner",
                        error_code="host_not_owned",
                    )
            observed_host = None
            if task.kind == "timer" and await asyncio.to_thread(_timer_host_retries_enabled, deps):
                # Before the wake: waking a host connected elsewhere would restart it,
                # and every retry would restart it again.
                observed_host = await _refuse_timer_wake_without_host_here(deps, conv, host)
            runner_client, conv = await ensure_runner_connected(
                session_id=conv.id,
                conv=conv,
                app_state=deps.app_state,
                conversation_store=deps.conversation_store,
                runner_router=deps.runner_router,
                unattended=True,
                observed_host=observed_host,
            )
            if runner_client is None:
                host_conn = (
                    deps.host_registry.get(conv.host_id)
                    if deps.host_registry is not None and conv.host_id is not None
                    else None
                )
                await _raise_if_runner_alive(deps, host_conn, conv.runner_id)
                if (
                    task.kind == "automation"
                    and task.execution_target == "connected_host"
                    and await _is_offline_user_host(deps, conv.host_id)
                ):
                    raise _SessionUnreachableError(
                        "Reconnect the session's host and run the automation again.",
                        error_code="host_offline",
                    )
                raise _SessionUnreachableError(
                    "The session's runner could not be reached or restarted."
                )
        await _send_prompt(deps, conv, runner_client, task)

    return _dispatch


async def _send_prompt(
    deps: FireDeps, conv: Conversation, runner_client: Any, task: ScheduledTask
) -> None:
    """Initialize the runner's session if needed and dispatch the task's prompt."""
    from omnigent.server.routes.sessions import (
        _dispatch_session_event_to_runner,
        _ensure_runner_session_initialized,
    )

    with fire_stage("runner_start", session_id=conv.id):
        await _ensure_runner_session_initialized(
            conv.id, conv, runner_client, deps.conversation_store
        )
    with fire_stage("prompt_prepare", session_id=conv.id):
        agent_revision = await _agent_revision(deps, conv)
    with fire_stage("prompt_send", session_id=conv.id):
        progress = _PROMPT_SEND_PROGRESS.get()
        if progress is not None:
            # From here a failure may come after the runner took the prompt.
            await progress.begin()
        dispatch_id = uuid.uuid4().hex
        log_delivery(
            "scheduled_run_prompt_dispatch_started", session_id=conv.id, dispatch_id=dispatch_id
        )
        result = await _dispatch_session_event_to_runner(
            conv.id,
            conv,
            _task_event(task),
            deps.conversation_store,
            runner_client,
            agent_name=None,
            file_store=deps.file_store,
            artifact_store=deps.artifact_store,
            created_by=task.user_id or RESERVED_USER_LOCAL,
            user_authored=False,
            factory=getattr(deps.app_state, "factory", None),
            runner_router=deps.runner_router,
            agent_revision=agent_revision,
        )
        if result.accepted:
            log_prompt_sent(conv.id, dispatch_id=dispatch_id)
        else:
            log_delivery(
                "scheduled_run_prompt_not_accepted",
                session_id=conv.id,
                dispatch_id=dispatch_id,
                failure_stage="prompt_send",
                outcome="not_sent",
            )
            if task.kind == "timer":
                # The timer's run must say its wake never went in; nothing resends it.
                raise RuntimeError(f"session {conv.id} did not accept the timer's wake")


def _make_managed_sandbox_dispatch(deps: FireDeps) -> LaunchDispatch:
    """Build the managed-sandbox seam that saves the task's prompt in the session.

    The prompt is saved as the session's first startup input, the same way
    ``POST /v1/sessions`` saves an ``initial_input``. The replica holding the
    sandbox host's tunnel delivers it through normal dispatch once the host
    connects, re-checking the owner's access then.
    """

    async def _dispatch(conv: Conversation, task: ScheduledTask) -> None:
        from omnigent.server.background_session_titles import BACKGROUND_SESSION_TITLES_HEADER

        if deps.startup_inputs is None:
            raise RuntimeError("managed sandboxes are not configured")
        progress = _PROMPT_SEND_PROGRESS.get()
        if progress is not None:
            # Once saved, the prompt is delivered without this executor.
            await progress.record()
        try:
            # No browser preference applies to a fire; keep the server default.
            await deps.startup_inputs.enqueue(
                conv.id,
                _prompt_event(run_prompt_text(task), trigger_check=is_trigger_automation(task)),
                user_id=task.user_id or RESERVED_USER_LOCAL,
                headers=Headers({BACKGROUND_SESSION_TITLES_HEADER: "on"}),
                user_authored=False,
            )
        except BaseException:
            if progress is not None:
                # The save may have landed all the same, and nothing fences it here.
                progress.started = True
            raise

    return _dispatch


def _make_managed_sandbox_start(deps: FireDeps) -> ManagedLaunchStart:
    """Build the seam that provisions a FRESH sandbox for a managed fire.

    Reuses the ``host_type="managed"`` pipeline ``POST /v1/sessions`` uses:
    :func:`_run_managed_launch` provisions the sandbox (``relaunch_host`` left
    unset), binds a clean ``$HOME/workspace`` + a new host to the session and
    launches the runner. It runs as a tracked background task, so a launch
    failure fails both the saved prompt and the fire's run.
    """

    def _start(
        conv: Conversation,
        task: ScheduledTask,
        host_id: str | None,
        error_codes: _LaunchErrorCodes,
    ) -> asyncio.Task[None]:
        from omnigent.server.routes.sessions import (
            _publish_sandbox_status,
            _run_managed_launch,
            _start_managed_launch_task,
        )

        if deps.sandbox_config is None or deps.managed_launches is None or deps.host_store is None:
            raise RuntimeError("managed sandboxes are not configured")
        tracker = deps.managed_launches
        tracker.begin(conv.id)
        # Kept, because a later launch of the session replaces the tracker's entry.
        begun = tracker.get(conv.id)
        _publish_sandbox_status(
            conv.id, "provisioning", provider=deps.sandbox_config.default.provider
        )

        async def _launch() -> None:
            try:
                # A continue task's sandbox host outlives a session reset; a new
                # sandbox generation replaces it rather than a second host row.
                existing = (
                    await asyncio.to_thread(deps.host_store.get_host, host_id)
                    if host_id is not None
                    else None
                )
                if existing is not None and not _task_owns_host(task, existing):
                    raise _CannotLaunchScheduledFire(
                        f"sandbox host {host_id!r} is not owned by the scheduled task owner",
                        error_code="host_not_owned",
                    )
                await _run_managed_launch(
                    session_id=conv.id,
                    owner=task.user_id or RESERVED_USER_LOCAL,
                    sandbox_config=deps.sandbox_config,
                    repos=tuple(
                        parse_repo_workspace(value) for value in _sandbox_workspaces(task)
                    ),
                    tracker=tracker,
                    conversation_store=deps.conversation_store,
                    host_store=deps.host_store,
                    host_registry=deps.host_registry,
                    tunnel_registry=deps.tunnel_registry,
                    provider=None,
                    agent_store=deps.agent_store,
                    agent_id=task.agent_id,
                    host_id=host_id,
                    relaunch_host=existing
                    if existing is not None and existing.sandbox_provider is not None
                    else None,
                    sandbox_profiles=getattr(deps.app_state, "sandbox_profiles", None),
                    adopt_default_profile=True,
                    original_launch=guarded_launch_read(
                        getattr(deps.app_state, "factory", None), conv
                    ),
                )
            except Exception as exc:
                reason = f"managed sandbox failed to launch: {exc}"
                # A failure before _run_managed_launch never reaches its own
                # tracker.fail, so settle here; waiters would otherwise block on
                # a launch that can no longer finish.
                launch = tracker.get(conv.id)
                if launch is not None and not launch.settled.is_set():
                    tracker.fail(conv.id, reason)
                    _publish_sandbox_status(conv.id, "failed", reason)
                await _end_failed_first_start(
                    deps,
                    task,
                    conv.id,
                    reason,
                    exc.error_code
                    if isinstance(exc, _CannotLaunchScheduledFire)
                    else _launch_error_code(tracker, conv.id, begun, error_codes),
                    launch=begun,
                )
                raise
            if begun is not None and begun.error is not None:
                await _end_failed_first_start(
                    deps,
                    task,
                    conv.id,
                    f"managed sandbox launch failed: {begun.error}",
                    _launch_error_code(tracker, conv.id, begun, error_codes),
                    launch=begun,
                )
            elif await _manager_removed(deps, task):
                # Unlink removed the watcher before this sandbox registered; stop it here.
                await _terminate_run_sandbox(deps, host_id, conv.id)
                reason = "The Slack link was removed while its manager was starting"
                await _fail_running_run(deps, conv.id, reason, "manager_unlinked")
                # A failed launch also fails the saved prompt and a claimed run past its bind.
                raise RuntimeError(reason)

        return _start_managed_launch_task(
            conv.id,
            _launch(),
            conversation_store=deps.conversation_store,
            host_store=deps.host_store,
            sandbox_config=deps.sandbox_config,
            tracker=tracker,
            startup=deps.startup_inputs,
            sandbox_profiles=getattr(deps.app_state, "sandbox_profiles", None),
        )

    return _start


async def _manager_removed(deps: FireDeps, task: ScheduledTask) -> bool:
    """Whether a watcher was deleted while its sandbox launched."""
    # Not gated on Factory: a removal that already ran still needs this launch stopped.
    if watcher_target(task.prompt) is None:
        return False
    current = await asyncio.to_thread(deps.scheduled_task_store.get, task.id)
    return current is None or current.state == "deleted"


async def _end_failed_first_start(
    deps: FireDeps,
    task: ScheduledTask,
    session_id: str,
    error: str,
    error_code: str,
    *,
    launch: ManagedLaunch | None = None,
) -> None:
    """Fail a launch's run; only stop the sandbox provisioned by this attempt."""
    marked = await initializing_first_start_retry(deps.app_state, task)
    host_id = continued_sandbox_host_id(task.id, task.workspace_id) if marked else None
    hosts = deps.host_store
    host = await asyncio.to_thread(hosts.get_host, host_id) if host_id and hosts else None
    started = launch.started_sandbox_id if launch is not None else None
    if host is not None and started is not None and host.sandbox_id == started:
        # Stopped only as read here: a host that registered again since is refused.
        await _terminate_run_sandbox(deps, host_id, session_id, host=host)
    await _fail_running_run(deps, session_id, error, error_code)
    if marked:
        await _give_up_first_start(deps, task, marked=True)


async def _give_up_first_start(
    deps: FireDeps, task: ScheduledTask, *, marked: bool | None = None
) -> str | None:
    """Once a marked first start is out of attempts, pause it and keep why.

    *marked* is the caller's own marker read, if it made one. Returns why it gave up, if it did.
    """
    if not (marked or await initializing_first_start_retry(deps.app_state, task)):
        return None
    reason = await asyncio.to_thread(exhausted_first_start, deps.scheduled_task_store, task)
    if reason is None:
        return None
    # The last attempt has failed: the watcher waits for Repair instead of retrying.
    await asyncio.to_thread(deps.scheduled_task_store.update, task.id, state="paused")
    await record_first_start_failure(deps.app_state, task, reason)
    return reason


def cleanup_deleted_watcher(deps: FireDeps, task: ScheduledTask) -> None:
    """Stop an orphaned sandbox during the existing deleted-task purge."""
    if task.execution_target != "managed_sandbox":
        return
    factory = manager_factory(deps.app_state, task)
    if factory is not None and factory.slack_manager_teardown is not None:
        factory.slack_manager_teardown(task)


async def terminate_watcher_sandbox(deps: FireDeps, task: ScheduledTask) -> bool:
    """Terminate the sandbox under a watcher's derived host id, if the owner's automation host."""
    if deps.host_store is None:
        return False
    host_id = continued_sandbox_host_id(task.id, task.workspace_id)
    host = await asyncio.to_thread(deps.host_store.get_host, host_id)
    owner = task.user_id or RESERVED_USER_LOCAL
    if host is None or host.sandbox_provider is None or host.user_id != owner:
        return False
    await _terminate_run_sandbox(deps, host_id, task.session_id, host=host)
    return True


def _never_bound(
    tracker: ManagedLaunchTracker | None, session_id: str, launch: ManagedLaunch | None
) -> bool:
    """Whether *launch*, the one a run began, shows that its host never bound.

    A binding is recorded on the session's current launch, so one that another launch
    has replaced, or that succeeded and was forgotten, shows nothing.
    """
    return (
        launch is not None
        and tracker is not None
        and tracker.get(session_id) is launch
        and not launch.bound.is_set()
    )


def _launch_error_code(
    tracker: ManagedLaunchTracker | None,
    session_id: str,
    launch: ManagedLaunch | None,
    codes: _LaunchErrorCodes,
) -> str:
    """The code for a failure of *launch*, the one the failing run began."""
    never_bound = _never_bound(tracker, session_id, launch)
    return codes.before_binding if never_bound else codes.after_binding


def _claim_launch(
    tracker: ManagedLaunchTracker | None, session_id: str, run_id: str
) -> ManagedLaunch | None:
    """Mark the session's launch, the one a run's start just began, as *run_id*'s."""
    launch = tracker.get(session_id) if tracker is not None else None
    if launch is not None:
        launch.scheduled_run_id = run_id
    return launch


def _launch_of(
    tracker: ManagedLaunchTracker | None, session_id: str, run_id: str
) -> ManagedLaunch | None:
    """The launch *run_id* began, or ``None`` once the session's entry is another launch's."""
    launch = tracker.get(session_id) if tracker is not None else None
    return launch if launch is not None and launch.scheduled_run_id == run_id else None


async def _fail_running_run(
    deps: FireDeps, conversation_id: str, error: str, error_code: str
) -> None:
    """Fail a fired session's still-``running`` run; a terminal run is left as is."""

    def _transition() -> bool:
        run = deps.scheduled_task_store.get_running_run_by_conversation(conversation_id)
        if run is None:
            return False
        updated = deps.scheduled_task_store.update_run(
            run.id,
            status="failed",
            finished_at=int(time.time()),
            error=error,
            error_code=error_code,
        )
        return updated is not None

    if await asyncio.to_thread(_transition):
        log_delivery(
            "scheduled_run_stage_failed",
            session_id=conversation_id,
            failure_stage=startup_failure_stage(error_code),
            error_code=error_code,
        )


class _ClaimedRunRecorder:
    """Persistent dispatch: record progress on the claimed run, under its startup lease."""

    def __init__(
        self,
        deps: FireDeps,
        task: ScheduledTask,
        lease: StartupLease,
        *,
        registration_timeout_s: float = SANDBOX_REGISTRATION_TIMEOUT_S,
    ) -> None:
        self._deps = deps
        self._task = task
        self._lease = lease
        self._registration_timeout_s = registration_timeout_s
        self.follows_hand_back = lease.run.follows_hand_back

    @property
    def run_id(self) -> str:
        return self._lease.run.id

    @property
    def scheduled_at(self) -> int:
        """When the claimed run was scheduled, as a Unix time."""
        return self._lease.run.scheduled_at

    @property
    def managed_host_id(self) -> str | None:
        return self._lease.run.host_id

    @property
    def scheduled_occurrence(self) -> bool:
        return is_scheduled_trigger_key(self._lease.run.trigger_key)

    async def check(self) -> None:
        await self._lease.check()

    async def session_created(self, conversation_id: str) -> None:
        set_current_session_id(conversation_id)
        await self._lease.attach_session(conversation_id)

    async def dispatching(self) -> None:
        if self._task.kind != "timer":
            # A timer's wake is never retried, so its ticks skip this write.
            await self._lease.begin_dispatch()

    async def hand_back_timer_firing(
        self, host_id: str | None, *, due_at: int | None = None
    ) -> None:
        """Return a timer's firing unsent, for the replica that owns *host_id* to claim."""
        await self._lease.hand_back_timer_firing(host_id, due_at=due_at)

    async def defer_timer_firing(
        self, retry_at: int, *, deadline: int, error: str, error_code: str
    ) -> bool:
        """Return a timer's firing unsent, due again at *retry_at* on the same host.

        :returns: ``False``, with nothing written, if the write would make it due after
            *deadline*.
        """
        return await self._lease.defer_timer_firing(
            retry_at, deadline=deadline, error=error, error_code=error_code
        )

    async def finish(
        self,
        status: str,
        *,
        conversation_id: str | None = None,
        error: str | None = None,
        error_code: str | None = None,
        prompt_may_be_taken: bool = False,
    ) -> None:
        progress = _PROMPT_SEND_PROGRESS.get()
        await self._lease.finish(
            status,
            conversation_id=conversation_id,
            error=error,
            error_code=error_code,
            # Never retry a prompt the runner may already have taken.
            # A run skipped for an offline host is retried as its failure would have been.
            retryable=error_code in RETRYABLE_STARTUP_ERROR_CODES
            and (status == "failed" or error_code in HOST_OFFLINE_ERROR_CODES)
            and not prompt_may_be_taken
            and (progress is None or not (progress.started or progress.retry_would_repeat)),
            failure_stage=(
                (startup_failure_stage(error_code) if error_code != "launch_failed" else None)
                or current_fire_stage()
            )
            if status == "failed"
            else None,
        )
        if self._task.kind == "timer":
            # A timer's newest run is its summary; writing its task would race its next claim.
            return
        # The outcome is already recorded; a failed stamp only leaves the task's
        # last-run summary stale.
        try:
            await asyncio.to_thread(
                _stamp_last_run_sync, self._deps, self._task, self._lease.run.conversation_id
            )
        except Exception:
            _logger.exception(
                "scheduled fire: could not stamp the last run on task %s", self._task.id
            )

    async def hand_off_managed(
        self, conv: Conversation, task: ScheduledTask, start: ManagedLaunchStart | None
    ) -> None:
        if start is None:
            await self.finish("running", conversation_id=conv.id)
            return
        await self.check()
        # The sandbox registers under the run's host ID, so host-ID routing sends
        # its connection back to the replica that owns this run.
        tracker = self._deps.managed_launches
        try:
            launch_task = start(conv, task, self._lease.run.host_id, _STAGED_LAUNCH_ERRORS)
        except Exception as exc:
            _logger.exception(
                "scheduled fire: managed launch did not start for task %s (session %s)",
                task.id,
                conv.id,
            )
            reason = f"managed sandbox failed to launch: {exc}"
            await self._fail_saved_prompt(conv.id, reason)
            await self.finish(
                "failed",
                conversation_id=conv.id,
                error=reason,
                error_code=_STAGED_LAUNCH_ERRORS.before_binding,
            )
            return
        # The tracker keeps one launch per session. This run goes by its own from here on,
        # and marks it for recovery: a later launch of the session shows nothing about it.
        launch = _claim_launch(tracker, conv.id, self._lease.run.id)
        # The saved prompt alone is not a handoff: until the session records its
        # host, no other replica can finish the launch or deliver the prompt.
        try:
            async with asyncio.timeout(self._registration_timeout_s):
                error = await _wait_for_managed_binding(self._deps, conv.id, launch_task, launch)
        except TimeoutError:
            await self._abandon_unregistered_sandbox(conv.id, launch_task, launch)
            await _give_up_first_start(self._deps, task)
            return
        if error is not None:
            # Before a retry can be recorded, so that it never finds this prompt still
            # waiting. The launch fails it as well, but only once it has settled.
            await self._fail_saved_prompt(conv.id, error)
            await self.finish(
                "failed",
                conversation_id=conv.id,
                error=error,
                error_code=_launch_error_code(tracker, conv.id, launch, _STAGED_LAUNCH_ERRORS),
            )
            await _give_up_first_start(self._deps, task)
            return
        await self.finish("running", conversation_id=conv.id)
        # The runner launch after binding can fail before this write commits,
        # while the launch's own check still found no running run to fail.
        error = _managed_launch_failure(launch, launch_task)
        if error is not None:
            await _fail_running_run(
                self._deps, conv.id, error, _STAGED_LAUNCH_ERRORS.after_binding
            )

    async def _fail_saved_prompt(
        self, conversation_id: str, reason: str | Callable[[], Awaitable[str]]
    ) -> str:
        if self._deps.startup_inputs is not None:
            return await self._deps.startup_inputs.record_launch_failure(conversation_id, reason)
        return await reason() if callable(reason) else reason

    async def _abandon_unregistered_sandbox(
        self,
        conversation_id: str,
        launch_task: asyncio.Task[None],
        launch: ManagedLaunch | None,
    ) -> None:
        """Fail a sandbox that never registered: its prompt, its launch, then the sandbox."""
        reason = f"the sandbox did not register within {self._registration_timeout_s:g} seconds"
        # Use the active provider's recovery guidance before cancellation releases it.
        tracker = self._deps.managed_launches
        hint_callback = launch.host_online_failure_hint if launch is not None else None

        async def failure_reason() -> str:
            hint = await read_provider_recovery_hint(hint_callback)
            return f"{reason} — {hint}" if hint else reason

        # Fence queued inputs before diagnostics yield; late registration cannot deliver them.
        reason = await self._fail_saved_prompt(conversation_id, failure_reason)
        launch_task.cancel()
        await asyncio.wait({launch_task}, timeout=_ABANDONED_LAUNCH_SETTLE_S)
        try:
            await _terminate_run_sandbox(self._deps, self._lease.run.host_id, conversation_id)
        finally:
            # A launch cancelled before it binds never settles its tracker entry.
            still_tracked = tracker is not None and tracker.get(conversation_id) is launch
            if launch is not None and still_tracked and not launch.settled.is_set():
                tracker.fail(conversation_id, reason)
        # A host that bound, even as this wait ran out, may have taken the saved prompt.
        # Only a launch that has ended with its record unbound shows none did.
        never_bound = launch_task.done() and _never_bound(tracker, conversation_id, launch)
        await self.finish(
            "failed",
            conversation_id=conversation_id,
            error=reason,
            error_code="sandbox_registration_timeout",
            prompt_may_be_taken=not never_bound,
        )


async def _wait_for_managed_binding(
    deps: FireDeps,
    session_id: str,
    launch_task: asyncio.Task[None],
    launch: ManagedLaunch | None,
) -> str | None:
    """Wait for a managed launch to bind its host; return why it did not, or ``None``.

    Leaves the launch running: once bound, it finishes on its own.
    """
    waiters: list[asyncio.Future[Any]] = []
    if launch is not None:
        waiters = [
            asyncio.ensure_future(launch.bound.wait()),
            asyncio.ensure_future(launch.settled.wait()),
        ]
    try:
        await asyncio.wait([*waiters, launch_task], return_when=asyncio.FIRST_COMPLETED)
    finally:
        for waiter in waiters:
            waiter.cancel()
    conv = await asyncio.to_thread(deps.conversation_store.get_conversation, session_id)
    if conv is not None and conv.host_id is not None:
        return None
    return (
        _managed_launch_failure(launch, launch_task)
        or "managed sandbox launch ended before its host connected"
    )


def _managed_launch_failure(
    launch: ManagedLaunch | None, launch_task: asyncio.Task[None]
) -> str | None:
    """Why a managed launch failed, if it has; ``None`` while it is running or succeeded."""
    if launch is not None and launch.error is not None:
        return f"managed sandbox launch failed: {launch.error}"
    if launch_task.done() and not launch_task.cancelled() and launch_task.exception() is not None:
        return f"managed sandbox failed to launch: {launch_task.exception()}"
    return None


# How far back recovery reads a fired session's transcript for its prompt and reply.
_RECOVERY_TRANSCRIPT_ITEMS = 50


@dataclass(frozen=True)
class _TranscriptEvidence:
    """What a fired session's newest transcript items show about its first turn."""

    # The prompt reached the agent: it is in the transcript, or the agent produced output.
    delivered: bool
    # The newest item after the prompt, apart from runner bookkeeping, is the agent's reply.
    answered: bool


def _transcript_evidence(items: list[Any]) -> _TranscriptEvidence:
    """Read items newest first. Runner bookkeeping such as ``resource_event`` is not evidence."""
    answered = agent_output = False
    for item in items:
        role = getattr(item.data, "role", None) if item.type == "message" else None
        if role == "user":
            return _TranscriptEvidence(delivered=True, answered=answered)
        if role == "assistant" and not agent_output:
            answered = True
        if item.type != "resource_event":
            agent_output = True
    return _TranscriptEvidence(delivered=agent_output, answered=answered)


def _delivered_run_outcome(
    conv: Conversation, evidence: _TranscriptEvidence
) -> Literal["running", "succeeded", "failed"]:
    """Outcome of a run whose prompt reached the agent.

    ``live_status`` alone cannot prove the turn finished: a session can read
    ``idle`` with its prompt saved but never run. Only an idle session whose
    newest output is the agent's reply has finished.
    """
    if conv.live_status == "failed":
        return "failed"
    if conv.live_status == "idle" and evidence.answered:
        return "succeeded"
    return "running"


def _undelivered_outcome(run: ScheduledTaskRun) -> Literal["failed", "unsent"]:
    """Outcome of an interrupted startup with no sign that its prompt arrived.

    Only the run's own record that its dispatch never began proves the prompt was not
    sent. A session shows nothing of a prompt sent to a harness that writes its own
    transcript, and a run claimed by a release without that record proves nothing.
    """
    return "unsent" if run.prompt_dispatch == "not_started" else "failed"


async def _timer_session_problem(
    deps: FireDeps, task: ScheduledTask, conv: Conversation | None
) -> str | None:
    """Why a timer can no longer wake *conv*, its session, or ``None`` if it can.

    A timer wakes the session in whatever permission mode the session is in.
    """
    if conv is None:
        return "the session no longer exists"
    if conv.archived:
        return "the session is archived"
    if is_session_closed(conv.labels, conv.title, conversation_id=conv.id):
        return "the session is closed to new messages"
    if deps.permission_store is not None and not await asyncio.to_thread(
        check_session_access,
        task.user_id or RESERVED_USER_LOCAL,
        conv.id,
        LEVEL_EDIT,
        deps.permission_store,
        deps.conversation_store,
        conversation=conv,
    ):
        return "the timer's owner can no longer send messages to the session"
    return None


def _timer_host_retries_enabled(deps: FireDeps) -> bool:
    """Whether a timer wake refused by another replica's host fires again later."""
    flags = getattr(deps.app_state, "feature_flags", None)
    return flags is not None and flags.enabled(Feature.TIMER_HOST_RETRIES)


def _timer_wake_failure_pause_enabled(deps: FireDeps) -> bool:
    """Whether a repeating timer whose wakes keep reaching no runner is paused."""
    flags = getattr(deps.app_state, "feature_flags", None)
    return flags is not None and flags.enabled(Feature.TIMER_WAKE_FAILURE_PAUSE)


def _timer_identity_retries_enabled(deps: FireDeps) -> bool:
    """Whether a one-shot timer whose owner couldn't be acted for fires again later."""
    flags = getattr(deps.app_state, "feature_flags", None)
    return flags is not None and flags.enabled(Feature.TIMER_IDENTITY_RETRIES)


def _timer_identity_retry_at(task: ScheduledTask, now: float) -> int | None:
    """When a one-shot timer fires again after its owner couldn't be acted for, or ``None``.

    The wait grows with how late the timer already is, over the deferred-start steps,
    and the firing gives up once the next try would land ``DEFERRED_START_DEADLINE_S``
    after the timer was due. A repeating timer's next firing is its retry, and other
    tasks keep their own retry settings, so both get ``None``.

    :param task: The claimed task, e.g. a ``kind="timer"`` task with ``COUNT=1``.
    :param now: The time of the failed firing, as a Unix time.
    :returns: When the timer is due again, as a Unix time, or ``None``.
    """
    if task.kind != "timer" or not is_one_time_rule(task.rrule):
        return None
    due = task.created_at + timer_interval(task.rrule)
    attempt = 1 + sum(now - due >= step for step in DEFERRED_START_STEPS_S)
    retry_at = math.ceil(now + deferred_start_delay_s(attempt))
    return retry_at if retry_at <= _timer_identity_deadline(task) else None


def _timer_identity_deadline(task: ScheduledTask) -> int:
    """The latest a one-shot timer may be due again after its owner couldn't be acted for.

    :param task: A ``kind="timer"`` task with ``COUNT=1``.
    :returns: ``DEFERRED_START_DEADLINE_S`` after the timer was due, as a Unix time.
    """
    return task.created_at + timer_interval(task.rrule) + DEFERRED_START_DEADLINE_S


# How long a firing handed back to the workspace's default route waits before it is claimed.
# A replica without this route hands it back to the session's host, so the wait bounds that.
WORKSPACE_ROUTE_HAND_BACK_DELAY_S = 30


def timer_route_host_id(host_store: Any | None, conv: Conversation) -> str | None:
    """The host a timer for *conv* is saved and claimed under; see ``sandbox_route_host_id``.

    The session's host row is read only on a host-sharded deployment, where it can decide
    the route. A session without a host has no route to choose.

    :param host_store: The host store, or ``None`` when the deployment has none.
    :param conv: The timer's session.
    :returns: The host id, or ``None`` for the workspace's default route.
    """
    from omnigent.server.routes._host_launch import _deployment_is_sharded

    if conv.host_id is None or host_store is None or not _deployment_is_sharded():
        return conv.host_id
    return sandbox_route_host_id(
        conv.labels, conv.host_id, host_store.get_host(conv.host_id), sharded=True
    )


def timer_fire_route_host_id(
    host_store: Any | None, host_registry: Any | None, conv: Conversation, claimed: str | None
) -> str | None:
    """The route a firing of *conv*'s timer, claimed under *claimed*, runs from.

    An unkeyed sandbox's tunnel usually connects to the workspace's default route, but a
    wake routed by the host's id moves it to the host's own route. So while the host is
    live, the firing follows its tunnel: it stays on a replica that holds it and otherwise
    goes to the sandbox's other route. An offline sandbox wakes from the default route.

    :param host_store: The host store, or ``None`` when the deployment has none.
    :param host_registry: This replica's connected hosts, or ``None`` when not wired.
    :param conv: The timer's session.
    :param claimed: The route the firing was claimed under.
    :returns: The host id, or ``None`` for the workspace's default route.
    """
    from omnigent.server.routes._host_launch import _deployment_is_sharded
    from omnigent.stores.host_store import host_is_live

    if conv.host_id is None or host_store is None or not _deployment_is_sharded():
        return conv.host_id
    # One read of the host row serves both the route and the liveness check.
    host = host_store.get_host(conv.host_id)
    route = sandbox_route_host_id(conv.labels, conv.host_id, host, sharded=True)
    if route is not None or claimed not in (None, conv.host_id):
        return route
    if host_registry is not None and host_registry.get(conv.host_id) is not None:
        return claimed
    if host is not None and host_is_live(host):
        return conv.host_id if claimed is None else None
    return None


# A timer's wake reached a replica that doesn't hold its session's host connection.
_HOST_ON_ANOTHER_REPLICA = "host_on_another_replica"


def _refused_timer_retry(
    task: ScheduledTask, occurrence: float, now: float
) -> tuple[int, int] | None:
    """When a timer firing whose host is on another replica tries again, and its deadline.

    The wait grows with how late the firing already is, over the deferred-start steps.
    A firing gives up ``DEFERRED_START_DEADLINE_S`` after it was due, and a repeating
    timer's also before its next firing, which wakes the session anyway. The firing is
    the claimed one, so a refusal that ends after the next tick has nothing left to try.

    :param task: The claimed task, a ``kind="timer"`` task.
    :param occurrence: When the claimed run was scheduled, as a Unix time: the firing's
        due time, or a retry's time within it.
    :param now: The time of the refused firing, as a Unix time.
    :returns: ``(retry_at, deadline)`` as Unix times, or ``None`` when no try fits.
    """
    interval = timer_interval(task.rrule)
    one_shot = is_one_time_rule(task.rrule)
    first = task.created_at + interval
    due = (
        first
        if one_shot or occurrence < first
        else first + int((occurrence - first) // interval) * interval
    )
    deadline = due + DEFERRED_START_DEADLINE_S
    if not one_shot:
        deadline = min(deadline, due + interval - 1)
    attempt = 1 + sum(now - due >= step for step in DEFERRED_START_STEPS_S)
    retry_at = math.ceil(now + deferred_start_delay_s(attempt))
    return (retry_at, deadline) if retry_at <= deadline else None


async def _retry_timer_wake_on_another_replica(
    deps: FireDeps,
    task: ScheduledTask,
    recorder: _ClaimedRunRecorder,
    conv: Conversation,
    refused: WrongReplicaError,
    now: float,
) -> bool:
    """Settle a wake refused because the session's host is connected to another replica.

    With ``timer_host_retries``, a wake refused before it left this replica is due again
    after a backoff, so the replica that holds the host can deliver it, and fails once
    that window has passed. One that may have reached the runner fails and is not sent
    again, so the session is never woken twice. With the feature off, the refusal is
    left to the caller and fails as any other.

    :returns: Whether the firing was settled here.
    """
    # A deployment's gate may read a remote flag service, so it's read off the loop.
    if not await asyncio.to_thread(_timer_host_retries_enabled, deps):
        return False
    progress = _PROMPT_SEND_PROGRESS.get()
    if not (refused.replay_safe or (progress is not None and not progress.started)):
        _logger.warning(
            "scheduled fire: timer %s's wake may have reached session %s before its host "
            "moved to another replica; not sending it again",
            task.id,
            conv.id,
        )
        await recorder.finish(
            "failed",
            conversation_id=conv.id,
            error="The session's host moved to another server while the wake was being "
            "sent. It may have arrived, so it was not sent again.",
            error_code=_HOST_ON_ANOTHER_REPLICA,
        )
        return True
    retry = _refused_timer_retry(task, recorder.scheduled_at, now)
    if retry is not None:
        retry_at, deadline = retry
        _logger.info(
            "scheduled fire: timer %s's host %s is on another replica; trying again at %d",
            task.id,
            refused.host_id,
            retry_at,
        )
        # The write checks the deadline again, since it can commit well after
        # *retry_at* was chosen; past it, the firing fails below.
        if await recorder.defer_timer_firing(
            retry_at,
            deadline=deadline,
            error="The session's host is connected to another server; the firing tries again.",
            error_code=_HOST_ON_ANOTHER_REPLICA,
        ):
            return True
    await recorder.finish(
        "failed",
        conversation_id=conv.id,
        error="The session's host is connected to another server, so the wake was not "
        "delivered." + ("" if is_one_time_rule(task.rrule) else " The next firing tries again."),
        error_code=_HOST_ON_ANOTHER_REPLICA,
    )
    return True


class TimerWakeRefused(Exception):
    """The session's input policies refused a timer's wake; the message is the reason."""


async def _check_timer_wake(deps: FireDeps, task: ScheduledTask, conv: Conversation) -> None:
    """Check a timer's wake against the session's input policies, as a message is checked.

    A refusal is recorded in the session as a message's is. A policy that asks for
    approval refuses the wake too: no one is there to approve it.

    :raises TimerWakeRefused: With the policy's reason, when the wake must not be sent.
    """
    from omnigent.server.routes.sessions import (
        _build_actor,
        _evaluate_input_policy,
        _persist_policy_deny_sentinel,
    )

    if conv.agent_id is None:
        return
    start_fire_stage("input_policy", session_id=conv.id)
    try:
        verdict = await _evaluate_input_policy(
            None,
            conv.id,
            conv,
            _task_event(task),
            deps.conversation_store,
            deps.agent_store,
            deps.runner_router,
            actor=_build_actor(task.user_id),
            file_store=deps.file_store,
            artifact_store=deps.artifact_store,
        )
    except Exception as exc:
        # As for a message, a policy that can't be checked refuses the input.
        _logger.warning("Input policy evaluation failed for timer %s", task.id, exc_info=True)
        verdict = {"reason": f"Denied by policy (policy evaluation error: {type(exc).__name__})."}
    if verdict is None:
        return
    reason = str(verdict.get("reason") or "Denied by policy")
    await _persist_policy_deny_sentinel(
        conv.id, conv, reason, deps.conversation_store, deps.agent_store
    )
    raise TimerWakeRefused(reason)


# Failed wakes in a row before a repeating timer is paused, and the least time they span.
# One failed sandbox launch holds off unattended retries for 15 minutes or more, so a
# frequent timer would otherwise reach the count on a single real failure.
_TIMER_WAKE_FAILURE_LIMIT = 5
_TIMER_WAKE_FAILURE_MIN_SPAN_S = 60 * 60


async def _count_failed_timer_wake(
    deps: FireDeps, task: ScheduledTask, conv: Conversation, now: float
) -> str | None:
    """Count a wake that reached no runner; return why to pause the timer, or ``None``.

    The count is a label on the timer's session, since a timer keeps only its newest run.
    If it can't be read or saved, the firing just fails as before.
    """
    key = TIMER_WAKE_FAILURE_LABEL_PREFIX + task.id
    count, first_at = 0, int(now)
    try:
        # A deployment's gate may read a remote flag service, so it's read off the loop.
        if not await asyncio.to_thread(_timer_wake_failure_pause_enabled, deps):
            return None
        with contextlib.suppress(ValueError):
            count, first_at = map(int, conv.labels.get(key, "").split(":"))
        count += 1
        if count < _TIMER_WAKE_FAILURE_LIMIT or now - first_at < _TIMER_WAKE_FAILURE_MIN_SPAN_S:
            await asyncio.to_thread(
                deps.conversation_store.set_labels,
                conv.id,
                {key: f"{count}:{first_at}"},
                require_conversation=True,
            )
            return None
        # Cleared before the pause, so a timer made active again starts a new count.
        await asyncio.to_thread(deps.conversation_store.delete_label, conv.id, key)
    except Exception:
        _logger.warning(
            "scheduled fire: could not count a failed wake of timer %s", task.id, exc_info=True
        )
        return None
    backoff = deps.managed_launches.unattended_backoff(conv.id) if deps.managed_launches else None
    cause = f" Last error: {backoff[0].error.rstrip('.')}." if backoff else ""
    return (
        f"Paused: {count} wakes in a row reached no runner.{cause} "
        "Once the session can run again, cancel this timer and set a new one."
    )


async def _pause_unreachable_timer(
    deps: FireDeps, task: ScheduledTask, recorder: _ClaimedRunRecorder, session_id: str, why: str
) -> bool:
    """Pause the timer and record *why* on its run; return whether it paused."""
    if not await _pause_for_revoked_identity(deps, task, why="kept reaching no runner"):
        return False
    await recorder.finish(
        "failed", conversation_id=session_id, error=why, error_code="timer_wake_paused"
    )
    return True


async def _fire_timer(
    deps: FireDeps,
    task: ScheduledTask,
    recorder: _ClaimedRunRecorder,
    dispatch: LaunchDispatch,
    now: Callable[[], float] = time.time,
) -> None:
    """Wake a timer's session with its hidden firing message, or a loop's with its prompt.

    A session that was deleted, archived or closed, or that the timer's owner can no
    longer send to, stops the timer instead: it is never woken or recreated. So does a
    ``/loop`` timer the session no longer names as its running loop, or whose
    session another has superseded: nothing else can reach it, so it retires. A session
    whose timer route moved gets the firing back unsent, for the replica that owns the
    new route to claim at its next poll; one handed back already waits for its next
    occurrence instead. A wake refused because the session's host is connected to
    another replica on the same route goes back unsent too, due again after a backoff,
    unless it may have reached the runner. The session's input policies check the wake as
    they would a message. A cancel stops later firings; one already on its way may still
    arrive. A wake that finds its host's tunnel on another replica's route, before its
    prompt is sent, gets the firing back the same way. With ``timer_wake_failure_pause``
    on, a repeating timer whose wakes keep reaching no runner is paused.
    """
    session_id = task.session_id
    assert session_id is not None  # a timer always names its session
    start_fire_stage("session_validation", session_id=session_id)
    conv = await asyncio.to_thread(deps.conversation_store.get_conversation, session_id)
    problem = await _timer_session_problem(deps, task, conv)
    if problem is not None:
        _logger.info("scheduled fire: timer %s stopped: %s", task.id, problem)
        await recorder.finish("skipped", error=problem, error_code="timer_session_unavailable")
        await asyncio.to_thread(deps.scheduled_task_store.delete, task.id)
        return
    assert conv is not None
    if timer_origin(task.name) == "loop" and (
        LOOP_TIMER_SUPERSEDED_LABEL_KEY in conv.labels
        or conv.labels.get(LOOP_TIMER_LABEL_KEY) != task.id
    ):
        # The session's labels, not the timer rows, say which loop runs,
        # and none runs in a session another one has superseded.
        _logger.info("scheduled fire: loop %s stopped: the session no longer runs it", task.id)
        await recorder.finish(
            "skipped", error="the session no longer runs this loop", error_code="loop_superseded"
        )
        await asyncio.to_thread(deps.scheduled_task_store.delete, task.id)
        return
    # Firings are claimed by the replica that owns the timer's saved route, which may no
    # longer serve the session; a session without a host keeps the saved one.
    if conv.host_id is not None:
        route = await asyncio.to_thread(
            timer_fire_route_host_id, deps.host_store, deps.host_registry, conv, task.host_id
        )
        if route != task.host_id and recorder.follows_hand_back:
            # Its tunnel is on neither route's replica, so wait for the next occurrence
            # rather than pass the firing back and forth.
            _logger.info("scheduled fire: timer %s was handed back already; skipped", task.id)
            await recorder.finish(
                "skipped",
                conversation_id=conv.id,
                error="the timer's session is on neither of its routes",
                error_code="timer_route_bounced",
            )
            return
        if route != task.host_id:
            _logger.info(
                "scheduled fire: timer %s follows its session to %s",
                task.id,
                route or "the workspace's default route",
            )
            # The workspace route waits a while: an older replica hands a firing back to the
            # session's host at once, and the wait bounds that bounce.
            due_at = (
                None
                if route is not None
                else math.ceil(time.time()) + WORKSPACE_ROUTE_HAND_BACK_DELAY_S
            )
            await recorder.hand_back_timer_firing(route, due_at=due_at)
            return
    try:
        await dispatch(conv, task)
    except TimerWakeRefused as refused:
        _logger.info("scheduled fire: a policy refused timer %s's wake: %s", task.id, refused)
        await recorder.finish(
            "skipped",
            conversation_id=conv.id,
            error=str(refused),
            error_code="timer_policy_denied",
        )
        return
    except Exception as exc:
        progress = _PROMPT_SEND_PROGRESS.get()
        if (
            isinstance(exc, WrongReplicaError)
            and exc.host_id != task.host_id
            and progress is not None
            and not progress.started
        ):
            # Unsent, so the replica that holds the host's tunnel claims it; a firing
            # already on that route fails instead of handing back to itself.
            if recorder.follows_hand_back:
                _logger.info("scheduled fire: timer %s was handed back already; skipped", task.id)
                await recorder.finish(
                    "skipped",
                    conversation_id=conv.id,
                    error="the timer's session is on neither of its routes",
                    error_code="timer_route_bounced",
                )
                return
            _logger.info("scheduled fire: timer %s handed back to host %s", task.id, exc.host_id)
            await recorder.hand_back_timer_firing(exc.host_id, due_at=None)
            return
        if isinstance(exc, WrongReplicaError) and await _retry_timer_wake_on_another_replica(
            deps, task, recorder, conv, exc, now()
        ):
            # The host is on this firing's own route but connected to another replica.
            return
        if await _skip_offline_host_run(
            deps, task, recorder, exc, host_id=conv.host_id, conversation_id=conv.id
        ):
            return
        _logger.exception("scheduled fire: timer %s could not wake session %s", task.id, conv.id)
        # A one-time timer has no later firing to stop.
        if not is_one_time_rule(task.rrule) and _is_unreachable_session(exc):
            why = await _count_failed_timer_wake(deps, task, conv, now())
            # Joined, so a cancelled firing can't pause the timer without recording why.
            if why is not None and await await_joined(
                _pause_unreachable_timer(deps, task, recorder, conv.id, why)
            ):
                return
        await recorder.finish(
            "failed",
            conversation_id=conv.id,
            error="runner launch/dispatch failed",
            error_code="launch_failed",
        )
        return
    failures_key = TIMER_WAKE_FAILURE_LABEL_PREFIX + task.id
    # Cleared with the feature off too, so turning it on never resumes an old count.
    if failures_key in conv.labels:
        try:
            await asyncio.to_thread(deps.conversation_store.delete_label, conv.id, failures_key)
        except Exception:
            _logger.warning(
                "scheduled fire: could not clear timer %s's failed wakes", task.id, exc_info=True
            )
    await recorder.finish("succeeded", conversation_id=conv.id)


class ClaimedRunExecutor:
    """Start runs the persistent scheduler claimed, and recover interrupted startups.

    Both run as the task's owner: the account and host-owner scopes the legacy
    fire path uses, plus an optional *fire_identity* (e.g. an assumed
    delegation) for deployments whose stores need the owner's credentials.
    """

    def __init__(
        self,
        deps: FireDeps,
        *,
        fire_identity: FireIdentity | None = None,
        launch_dispatch: LaunchDispatch | None = None,
        registration_timeout_s: float = SANDBOX_REGISTRATION_TIMEOUT_S,
        now: Callable[[], float] = time.time,
    ) -> None:
        self._deps = deps
        self._fire_identity = fire_identity
        self._fire_dispatch = _build_fire_dispatch(deps, launch_dispatch)
        self._registration_timeout_s = registration_timeout_s
        self._now = now

    async def fire(self, task: ScheduledTask, lease: StartupLease) -> None:
        """``on_fire``: start the claimed run and record its startup outcome."""
        recorder = _ClaimedRunRecorder(
            self._deps, task, lease, registration_timeout_s=self._registration_timeout_s
        )
        async with contextlib.AsyncExitStack() as stack:
            # The session access the owner's projects confer, as in a request.
            stack.enter_context(
                project_session_access_scope(getattr(self._deps.app_state, "factory", None))
            )
            # Lets a failed startup tell whether its prompt was ever sent, so only an
            # unsent one is retried.
            progress_token = _PROMPT_SEND_PROGRESS.set(_PromptSendProgress(recorder.dispatching))
            stack.callback(_PROMPT_SEND_PROGRESS.reset, progress_token)
            stack.enter_context(scheduled_run_scope(run_log_context(task, lease.run)))
            # Before acting as the owner or reading an event as them.
            if await _refused_team_task(task, recorder):
                return
            try:
                with fire_stage("owner_identity"):
                    await self._enter_owner_identity(stack, task)
            except FireIdentityRevoked:
                _logger.warning(
                    "scheduled fire: task %s owner can no longer be acted for",
                    task.id,
                    exc_info=True,
                )
                await self._fail_revoked_fire(task, recorder)
                return
            except Exception:
                _logger.warning(
                    "scheduled fire: could not act as the owner of task %s", task.id, exc_info=True
                )
                # No wake went out, and a lost one-shot timer can't be set again, so retry it.
                # Off with ``timer_identity_retries``: the firing fails as before. A
                # deployment's gate may read a remote flag service, so it's read off the loop.
                retry_at = _timer_identity_retry_at(task, self._now())
                if retry_at is not None and await asyncio.to_thread(
                    _timer_identity_retries_enabled, self._deps
                ):
                    # The write checks the deadline again, since it can commit well after
                    # *retry_at* was chosen; past it, the firing fails below.
                    if await recorder.defer_timer_firing(
                        retry_at,
                        deadline=_timer_identity_deadline(task),
                        error="Could not act as the timer's owner; the firing tries again.",
                        # Its own code keeps a hand-back's mark for the retry's claim.
                        error_code="owner_identity_unavailable_after_move"
                        if recorder.follows_hand_back
                        else "owner_identity_unavailable",
                    ):
                        return
                await recorder.finish(
                    "failed",
                    error="Could not act as the automation's owner. "
                    + (
                        "It has no later run, so set it again."
                        if is_one_time_rule(task.rrule)
                        else "The next run tries again."
                    ),
                    error_code="owner_identity_unavailable",
                )
                return
            if is_event_trigger_key(lease.run.trigger_key):
                if not session_triggers.enabled():
                    await recorder.finish(
                        "skipped",
                        error="Omnigent event triggers are off on this server, so the "
                        "event was not delivered.",
                        error_code="session_triggers_off",
                    )
                    return
                # Each run's key names its event; details are read now, as the owner,
                # once the event is checked to still be within the task's projects. The
                # runs claimed together go out in one prompt.
                runs = sorted(
                    [lease.run, *lease.followers], key=lambda run: (run.scheduled_at, run.id)
                )
                prompt, left_out = await asyncio.to_thread(
                    session_triggers.render_events_prompt,
                    task.prompt,
                    [run.trigger_key for run in runs],
                    owner_user_id=task.user_id,
                    status_lookup=_session_status_from_cache,
                    task=task,
                )
                if len(left_out) == len(runs):
                    await recorder.finish(
                        "skipped",
                        error=f"The event was not delivered: {left_out[-1][1]}.",
                        error_code="event_out_of_scope",
                    )
                    return
                if left_out:
                    await lease.leave_out(
                        [runs[position] for position, _ in left_out],
                        error=f"The event was not delivered: {left_out[0][1]}.",
                        error_code="event_out_of_scope",
                    )
                task = replace(task, prompt=prompt)
            if task.kind == "timer":
                await _fire_timer(
                    self._deps,
                    task,
                    recorder,
                    self._fire_dispatch.reuse or _make_reuse_dispatch(self._deps),
                    self._now,
                )
                return
            deps = self._deps
            if original_trigger_key(lease.run.trigger_key or "").startswith("manual:"):
                deps = replace(deps, host_reconnect_grace_s=0)
            await _run_fire_for_task(
                deps,
                task,
                self._fire_dispatch,
                recorder,
                authorized_session_id=manual_session_id(lease.run.trigger_key),
            )

    async def _fail_revoked_fire(self, task: ScheduledTask, recorder: _FireRecorder) -> None:
        # A deleted owner's identity is revoked too; disable the task as the
        # fire path does, instead of asking a deleted account to re-authorize.
        try:
            deleted = await _owner_is_deleted(self._deps, task)
        except Exception:
            _logger.warning(
                "scheduled fire: could not check the owner of task %s", task.id, exc_info=True
            )
            deleted = False
        if deleted:
            await _disable_for_deleted_owner(self._deps, task, recorder)
            return
        # Every later run would fail the same way. The check above can't always see
        # a removed owner, such as one whose lookup needs the identity that just failed.
        paused = await _pause_for_revoked_identity(self._deps, task)
        await recorder.finish(
            "failed",
            error=(
                "Could not act as the automation's owner, so the automation is paused. "
                "The owner must re-authorize it."
                if paused
                else "Could not act as the automation's owner. "
                "The owner must re-authorize the automation."
            ),
            error_code="reauthorization_required",
        )

    async def recover(self, run: ScheduledTaskRun) -> RecoveryResult | None:
        """``on_expired``: decide an interrupted startup from its session; never resend.

        ``unsent`` is a failure found with proof that the prompt never left its
        executor, the only one the task's retries may start again; without proof
        the result is ``failed``. A temporary failure to act as the owner
        propagates, so a later sweep checks the run again.
        """
        task = await asyncio.to_thread(self._deps.scheduled_task_store.get, run.scheduled_task_id)
        if task is not None and task.owner_team:
            # This server never runs a team task, so it has no startup of its own to inspect.
            return "failed"
        if task is not None and task.kind == "timer":
            # A timer's wake is never resent; an interrupted firing is lost, and the
            # finished run removes a spent one-shot timer.
            return "failed"
        async with contextlib.AsyncExitStack() as stack:
            if task is not None:
                try:
                    await self._enter_owner_identity(stack, task)
                except FireIdentityRevoked:
                    # Nothing can be inspected or cleaned up as the owner any more;
                    # an abandoned sandbox is left to the provider's lifetime cap.
                    _logger.warning(
                        "scheduled fire: task %s owner can no longer be acted for; "
                        "recording run %s failed without inspecting it",
                        task.id,
                        run.id,
                        exc_info=True,
                    )
                    return "failed"
            return await self._inspect_startup(run)

    async def _enter_owner_identity(
        self, stack: contextlib.AsyncExitStack, task: ScheduledTask
    ) -> None:
        if self._fire_identity is not None:
            await stack.enter_async_context(self._fire_identity(task))
        stack.enter_context(account_authority_scope(task.user_id, task.account_generation))
        stack.enter_context(host_owner_scope(task.user_id, task.account_generation))

    async def _inspect_startup(self, run: ScheduledTaskRun) -> RecoveryResult | None:
        from omnigent.server.scheduled.schedule import sandbox_host_id

        if run.conversation_id is None:
            # A run that continues a session records it only once its prompt is delivered.
            return _undelivered_outcome(run)
        conv = await asyncio.to_thread(
            self._deps.conversation_store.get_conversation, run.conversation_id
        )
        # Decided from the run, not the task: its target may have changed since
        # the claim. Only a sandbox run's host ID is derived, from its occurrence
        # or, for a task that continues a session, from the task.
        managed = run.trigger_key is not None and run.host_id in (
            sandbox_host_id(run.scheduled_task_id, run.workspace_id, run.trigger_key),
            continued_sandbox_host_id(run.scheduled_task_id, run.workspace_id),
        )
        if conv is None:
            if managed:
                await self._terminate_sandbox(run)
            return "failed"
        if managed:
            return await self._inspect_managed_startup(run, conv)
        evidence = await self._transcript_evidence(conv.id)
        if not evidence.delivered and conv.live_status not in ("running", "waiting"):
            # Nothing shows the prompt arrived, and recovery never sends it.
            return _undelivered_outcome(run)
        return _delivered_run_outcome(conv, evidence)

    async def _transcript_evidence(self, conversation_id: str) -> _TranscriptEvidence:
        page = await asyncio.to_thread(
            self._deps.conversation_store.list_items,
            conversation_id,
            limit=_RECOVERY_TRANSCRIPT_ITEMS,
            order="desc",
        )
        return _transcript_evidence(page.data)

    async def _inspect_managed_startup(
        self, run: ScheduledTaskRun, conv: Conversation
    ) -> RecoveryResult | None:
        from omnigent.server.startup_inputs import STARTUP_LABEL

        tracker = self._deps.managed_launches
        current = tracker.get(conv.id) if tracker is not None else None
        # The tracker keeps one launch per session. Only the one this run began shows
        # whether its host bound: a later launch of the session shows nothing about it.
        launch = _launch_of(tracker, conv.id, run.id)
        if conv.labels.get(STARTUP_LABEL) == "failed":
            # The launch failure is already recorded on the session. A sandbox
            # that bound anyway can never deliver the failed prompt.
            await self._terminate_sandbox(run)
            # A launch that failed after binding, or a failed move, leaves the same label,
            # so only this server's record of the run's launch shows its host never bound.
            never_bound = launch is not None and not launch.bound.is_set()
            unsent = never_bound and STARTUP_SETTLED_BY_LABEL not in conv.labels
            return "unsent" if unsent else "failed"
        if conv.host_id is not None:
            # The prompt was saved before the launch began; the host's replica
            # delivers it.
            pending = await asyncio.to_thread(
                self._deps.conversation_store.list_pending_inputs, conv.id
            )
            if any(item.status in ("in_progress", "incomplete") for item in pending):
                return "running"
            evidence = await self._transcript_evidence(conv.id)
            if not evidence.delivered and conv.live_status not in ("running", "waiting"):
                # Nothing is saved to deliver and nothing shows the prompt arrived.
                return _undelivered_outcome(run)
            return _delivered_run_outcome(conv, evidence)
        if current is not None and not current.settled.is_set():
            # Still provisioning on this server; a later sweep sees the binding.
            return None
        # A replica shutting down stops renewing at once, but keeps finishing
        # unbound launches for the deployment's shutdown drain.
        drain = getattr(self._deps.sandbox_config, "shutdown_drain_s", 0.0) or 0.0
        if run.lease_expires_at is not None and self._now() < run.lease_expires_at + drain:
            return None
        reason = (
            launch.error
            if launch is not None and launch.error is not None
            else "the sandbox launch stopped before its host connected"
        )
        await self._terminate_sandbox(run)
        if self._deps.startup_inputs is not None:
            await self._deps.startup_inputs.record_launch_failure(conv.id, reason)
        if launch is None:
            # Another server ran the launch, or a later launch has taken its place here.
            # It may have bound a host and dropped it again. A transcript without the
            # prompt proves nothing: one a native harness took may not be echoed yet.
            return _undelivered_outcome(run)
        # A launch this server saw bind has since rolled its host back.
        return "failed" if launch.bound.is_set() else "unsent"

    async def _terminate_sandbox(self, run: ScheduledTaskRun) -> None:
        # A continue task's sandbox outlives any one session: another session of
        # the task, such as one started after a reset, may be using it now, and
        # the task's next run reuses it. Recovery leaves it to the task and the
        # provider's lifetime cap.
        if run.host_id == continued_sandbox_host_id(run.scheduled_task_id, run.workspace_id):
            return
        await _terminate_run_sandbox(self._deps, run.host_id, run.conversation_id)


async def _terminate_run_sandbox(
    deps: FireDeps, host_id: str | None, conversation_id: str | None, *, host: Any = None
) -> None:
    """Tear down the sandbox under a run's host ID, or only the given *host* generation."""
    from omnigent.server.managed_hosts import terminate_managed_host

    if host_id is None or deps.host_store is None:
        return
    if host is None:
        host = await asyncio.to_thread(deps.host_store.get_host, host_id)
    # Only a server-managed sandbox is torn down, never a user's own host.
    if host is None or host.sandbox_provider is None:
        return
    if conversation_id is not None:
        with contextlib.suppress(ConversationNotFoundError):
            await asyncio.to_thread(
                deps.conversation_store.clear_host_binding,
                conversation_id,
                expected_host_id=host_id,
                expected_sandbox_id=host.sandbox_id,
                clear_profile=True,
            )
    await terminate_managed_host(host, deps.host_store, deps.sandbox_config, keep_if_bound=True)


# A new-session managed fire frees its task's earlier sandboxes before it provisions its own.
# A sandbox is retired only once its host has been offline for SANDBOX_CLEANUP_OFFLINE_S.
SANDBOX_CLEANUP_MAX_TEARDOWNS = 10
SANDBOX_CLEANUP_SCAN_RUNS = 100
# Bounds when a new retirement may start. A started retirement is never interrupted.
SANDBOX_CLEANUP_BUDGET_S = 5.0
SANDBOX_CLEANUP_OFFLINE_S = 30 * 60
# Read through a module attribute so tests can drive the budget boundary.
_budget_clock: Callable[[], float] = time.monotonic
_FINISHED_RUN_STATUSES = frozenset({"succeeded", "failed"})


async def _free_earlier_run_sandboxes(
    deps: FireDeps, task: ScheduledTask, current_run_id: str
) -> None:
    """Retire the sandboxes of a new-session managed task's earlier finished runs.

    Runs are freed newest first, before this fire provisions its own sandbox, so the
    provider's quota is available to the new launch. Does nothing unless the
    ``scheduled_run_sandbox_cleanup`` feature is enabled, which is checked before any
    read. Errors are logged and never fail the fire.
    """
    if task.session_mode != "new" or task.execution_target != "managed_sandbox":
        return
    try:
        # A failing flag provider is logged and disables cleanup for this fire only.
        if not deployment_gate_enabled(
            lambda: _cleanup_flag_on(deps), "scheduled_run_sandbox_cleanup"
        ):
            return
        if (
            deps.host_store is None
            or deps.conversation_store is None
            or deps.sandbox_config is None
        ):
            return
        await _free_earlier_run_sandboxes_now(deps, task, current_run_id)
    except Exception:
        _logger.exception("scheduled fire: task %s could not free earlier sandboxes", task.id)


def _cleanup_flag_on(deps: FireDeps) -> bool:
    """Whether the cleanup feature is enabled in this server's feature snapshot."""
    flags = getattr(deps.app_state, "feature_flags", None)
    return flags is not None and flags.enabled(Feature.SCHEDULED_RUN_SANDBOX_CLEANUP)


async def _free_earlier_run_sandboxes_now(
    deps: FireDeps, task: ScheduledTask, current_run_id: str
) -> None:
    host_store, conversation_store = deps.host_store, deps.conversation_store
    if host_store is None or conversation_store is None:
        return
    # Read one extra run: the current run is excluded before the window applies.
    listed, _ = await asyncio.to_thread(
        deps.scheduled_task_store.list_runs, task.id, limit=SANDBOX_CLEANUP_SCAN_RUNS + 1
    )
    earlier = [run for run in listed if run.id != current_run_id][:SANDBOX_CLEANUP_SCAN_RUNS]
    deadline = _budget_clock() + SANDBOX_CLEANUP_BUDGET_S
    offline_before = int(time.time()) - SANDBOX_CLEANUP_OFFLINE_S
    torn_down = 0
    for run in earlier:
        if torn_down >= SANDBOX_CLEANUP_MAX_TEARDOWNS:
            break
        if _budget_clock() >= deadline:
            _logger.warning(
                "scheduled fire: task %s reached its sandbox cleanup budget; the rest waits "
                "for a later fire",
                task.id,
            )
            break
        if run.status not in _FINISHED_RUN_STATUSES:
            continue
        try:
            # A recorded host is used as is. A legacy run records none, so its session's
            # current binding names the sandbox.
            host_id = run.host_id
            if host_id is None and run.conversation_id is not None:
                conv = await asyncio.to_thread(
                    conversation_store.get_conversation, run.conversation_id, label_keys=()
                )
                host_id = conv.host_id if conv is not None else None
            if host_id is None or host_id == continued_sandbox_host_id(
                run.scheduled_task_id, run.workspace_id
            ):
                continue
            host = await asyncio.to_thread(host_store.get_host, host_id)
            # Users' own hosts have no sandbox provider and are never torn down here.
            if host is None or host.sandbox_provider is None or not _task_owns_host(task, host):
                continue
            if await _retire_idle_run_sandbox(
                deps, host, run.conversation_id, offline_before, deadline
            ):
                torn_down += 1
        except Exception:
            _logger.exception(
                "scheduled fire: task %s could not free the sandbox of run %s",
                task.id,
                run.id,
            )


async def _retire_idle_run_sandbox(
    deps: FireDeps,
    host: Any,
    conversation_id: str | None,
    offline_before: int,
    deadline: float,
) -> bool:
    """Retire one run's sandbox if its host is offline, then terminate it.

    The store checks liveness under the host lock and tombstones the host, unbinding the
    session, in one transaction; termination starts only after that commit.
    """
    from omnigent.server.managed_hosts import terminate_managed_host

    tombstone = await asyncio.to_thread(
        deps.conversation_store.retire_idle_run_sandbox,
        host.host_id,
        expected_host=host,
        conversation_id=conversation_id,
        offline_before=offline_before,
        # Rechecked after the locks are taken, immediately before the commit.
        within_budget=lambda: _budget_clock() < deadline,
    )
    if tombstone is None or deps.host_store is None:
        return False
    await terminate_managed_host(
        tombstone, deps.host_store, deps.sandbox_config, keep_if_bound=True
    )
    return True
