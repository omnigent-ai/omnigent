"""Scheduled-task store — persists scheduled tasks and their run history.

A scheduled task is a saved instruction that fires an agent session on a
recurring schedule. This store owns the ``scheduled_tasks``
table and its ``scheduled_task_runs`` history table.
"""

from __future__ import annotations

import builtins
import json
import uuid
from abc import ABC, abstractmethod
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from omnigent.entities import ScheduledTask, ScheduledTaskRun
from omnigent.entities.scheduled_task import ScheduledTaskPolicy
from omnigent.errors import ErrorCode, OmnigentError

# Sentinel meaning "caller did not supply this argument; leave the column unchanged."
# Distinct from None, which means "set the column to NULL."
_UNSET: Any = object()


# Width of the ``scheduled_tasks.mcp_services`` column.
MCP_SERVICES_MAX_STORED_CHARS = 4096


def encode_mcp_services(services: tuple[str, ...]) -> str | None:
    """Serialize a task's MCP services for its column; empty stores NULL.

    SQLite does not enforce the column width, so the limit is checked here,
    on every write path.
    """
    if not services:
        return None
    encoded = json.dumps(list(services))
    if len(encoded) > MCP_SERVICES_MAX_STORED_CHARS:
        raise OmnigentError("Too many MCP services selected", code=ErrorCode.INVALID_INPUT)
    return encoded


def decode_mcp_services(raw: str | None) -> tuple[str, ...]:
    """Read a task's MCP services column back; NULL is no selection."""
    if not raw:
        return ()
    return tuple(json.loads(raw))


def encode_task_policies(policies: tuple[ScheduledTaskPolicy, ...]) -> str | None:
    """Serialize a task's policies for its column; empty stores NULL.

    The column holds the compressed value. Both its serialized and its
    compressed size are limited, checked here on every write path: arguments
    that compress well would otherwise fit the column and expand on every read.
    """
    if not policies:
        return None
    # Imported here: runners and hosts import this package and must not load the database.
    from omnigent.db.compression import encode as compress_text
    from omnigent.db.db_models import (
        SCHEDULED_TASK_POLICIES_MAX_SERIALIZED_BYTES,
        SCHEDULED_TASK_POLICIES_MAX_STORED_BYTES,
    )

    encoded = json.dumps(
        [
            {"name": policy.name, "handler": policy.handler}
            | (
                {}
                if policy.factory_params is None
                else {"factory_params": dict(policy.factory_params)}
            )
            for policy in policies
        ],
        separators=(",", ":"),
        sort_keys=True,
    )
    too_large = len(encoded.encode("utf-8")) > SCHEDULED_TASK_POLICIES_MAX_SERIALIZED_BYTES
    stored = None if too_large else compress_text(encoded)
    if too_large or (
        stored is not None and len(stored) > SCHEDULED_TASK_POLICIES_MAX_STORED_BYTES
    ):
        raise OmnigentError(
            "The automation's policies are too large to save", code=ErrorCode.INVALID_INPUT
        )
    return encoded


def decode_task_policies(raw: str | None) -> tuple[ScheduledTaskPolicy, ...]:
    """Read a task's policies column back; NULL is no policies."""
    if not raw:
        return ()
    return tuple(
        ScheduledTaskPolicy(
            name=item["name"], handler=item["handler"], factory_params=item.get("factory_params")
        )
        for item in json.loads(raw)
    )


# How :meth:`ScheduledTaskStore.adopt_session` resolved: the task now continues
# the session, another session got there first, or the task changed under the run.
AdoptOutcome = Literal["adopted", "taken", "stale"]

# How :meth:`ScheduledTaskStore.record_event_run` resolved: a new pending run, an
# occurrence already recorded, the task's per-minute cap reached, a task changed since
# it was read, or a task no longer active with an event trigger.
EventRunOutcome = Literal["recorded", "duplicate", "rate_limited", "stale", "inactive"]
# Encoded trigger configs stay well below their column's 16,383 stored bytes once sealed.
MAX_TRIGGER_CONFIG_CHARS = 12_000


@dataclass(frozen=True)
class AutomationFailure:
    """Latest failure without a session, or one its agent reported, without raw details."""

    task_id: str
    task_name: str
    run_id: str
    scheduled_at: int
    finished_at: int | None
    error_code: str | None
    # The run's own text, only for a failure its agent reported or that paused the automation.
    reason: str | None = None


@dataclass(frozen=True)
class LatestRunSummary:
    """A task's latest run, as the task list shows it."""

    status: str
    error_code: str | None


class ScheduledTaskFirstRunMismatchError(ValueError):
    """A new task's first run would not fall at the time its creator required.

    Raised by :meth:`ScheduledTaskStore.create` before anything is saved, for
    example when a one-time reminder is created after its minute has passed and
    its rule would next match a year later.
    """

    def __init__(self, expected: int, actual: int | None) -> None:
        self.expected = expected
        self.actual = actual
        super().__init__(f"first run would be at {actual}, not {expected}")


class ScheduledTaskStore(ABC):
    """
    Abstract base for scheduled-task persistence.

    Manages the lifecycle of scheduled tasks (CRUD) and their run history.
    """

    def __init__(self, storage_location: str) -> None:
        """
        Initialize the scheduled-task store.

        :param storage_location: Backend-specific storage URI,
            e.g. ``"sqlite:///chat.db"`` for SQLAlchemy.
        """
        self.storage_location = storage_location

    # ── Scheduled tasks ──────────────────────────────────────────

    def allocate_scheduled_task_id(self, *, user_id: str | None, name: str) -> str:
        """
        Return the ID for a task the create route is about to save with :meth:`create`.

        Called in a worker thread before the task exists, since the ID labels the
        task's source-session copy and derives its sandbox host IDs. If creation then
        fails before the row is written, the route calls
        :meth:`release_scheduled_task_id`. A deployment that allocates IDs in another
        form, e.g. an external object's ID, must translate them for every ID column
        itself: the SQL store keeps them as 16-byte UUIDs in ``scheduled_tasks.id``,
        ``scheduled_task_runs.scheduled_task_id`` and
        ``scheduled_task_shares.scheduled_task_id``. The runner's agent tools only
        accept IDs matching ``[A-Za-z0-9_-]{1,128}``.

        :param user_id: The task's owner; ``None`` in single-user mode.
        :param name: The task's name, e.g. ``"nightly triage"``.
        :returns: A new task ID; by default a bare 32-char hex UUID4.
        """
        del user_id, name
        return uuid.uuid4().hex

    def release_scheduled_task_id(self, scheduled_task_id: str) -> None:
        """
        Give back an ID from :meth:`allocate_scheduled_task_id` whose task was never saved.

        Called in a worker thread at most once per ID, when :meth:`create` raised or
        was never reached; never after it returned. A ``create`` that raises after its
        commit succeeded (a dropped connection, say) leaves a saved task with the ID,
        so a deployment should first check that no saved task has it. Best-effort: the
        route logs what this raises and returns the original error. A no-op by default.

        :param scheduled_task_id: The allocated ID.
        """
        del scheduled_task_id

    @abstractmethod
    def create(
        self,
        scheduled_task_id: str,
        name: str,
        prompt: str,
        rrule: str,
        user_id: str | None,
        agent_id: str,
        timezone: str,
        *,
        model_override: str | None = None,
        reasoning_effort: str | None = None,
        permission_mode: str | None = None,
        mcp_services: tuple[str, ...] = (),
        max_cost_usd: float | None = None,
        policies: tuple[ScheduledTaskPolicy, ...] = (),
        notifications: bool = True,
        max_retries: int = 0,
        overlap_mode: str = "allow",
        session_mode: str = "new",
        session_id: str | None = None,
        source_session_id: str | None = None,
        workflow_id: str | None = None,
        workspace: str | None = None,
        base_branch: str | None = None,
        host_id: str | None = None,
        project_id: str | None = None,
        execution_target: str = "connected_host",
        state: str = "active",
        delegation_ref: str | None = None,
        trigger_config: dict[str, Any] | None = None,
        first_run_at: int | None = None,
        kind: str = "automation",
        schedule_anchor: int | None = None,
        owner_team: str | None = None,
    ) -> ScheduledTask:
        """
        Insert a new scheduled task.

        :param scheduled_task_id: Unique task ID, e.g. from
            :meth:`allocate_scheduled_task_id`.
        :param name: Human-readable task name.
        :param prompt: The instruction dispatched to the agent on each firing.
        :param rrule: The required RFC 5545 recurrence rule for the recurring
            trigger, e.g. ``"FREQ=DAILY;BYHOUR=9;BYMINUTE=0"``.
        :param user_id: User the spawned session's ``LEVEL_OWNER`` grant
            is written for; ``None`` in single-user mode.
        :param agent_id: The agent bound to this task.
        :param timezone: IANA timezone the trigger is evaluated in.
        :param model_override: Optional LLM model override.
        :param reasoning_effort: Optional reasoning-effort hint.
        :param permission_mode: Optional native-harness permission mode
            (Claude Code), e.g. ``"acceptEdits"``.
        :param mcp_services: MCP service names every fired session starts with.
        :param max_cost_usd: Optional per-firing cost budget in USD.
        :param policies: Policies every session a run starts is given.
        :param notifications: Whether the sessions the task's runs start notify
            ``user_id``; ``False`` starts them muted.
        :param max_retries: How many times a run whose startup failed before
            its prompt reached the agent is started again; ``0`` never retries.
        :param overlap_mode: What a due occurrence does while the previous run
            is still going: ``"allow"`` starts it anyway, ``"skip"`` skips it, and
            ``"queue"`` starts it once the previous run finishes (at most one waits).
        :param session_mode: ``"new"`` (default) starts a new session per
            firing; ``"continue"`` sends each firing's prompt into one session.
        :param session_id: The existing session a ``"continue"`` task sends
            its prompt to; ``None`` lets its first firing create one.
        :param source_session_id: The session each firing's new session starts
            as a copy of, or ``None`` for runs that start empty.
        :param workflow_id: The saved workflow every run starts as a run of, or
            ``None`` for a task saved without one.
        :param workspace: Runner start path (source repo / working dir).
        :param host_id: The connected host to pin the run to.
        :param project_id: First-class project each fired session is filed
            into, or ``None`` to leave fired sessions unfiled.
        :param execution_target: ``"connected_host"`` (default) or
            ``"managed_sandbox"`` (a fresh server-provisioned sandbox per fire).
        :param state: Lifecycle state — ``active``/``paused``/``deleted``.
            Defaults to ``"active"``. Persistent dispatch sets ``completed``
            once a schedule has no remaining occurrences.
        :param delegation_ref: Names the authorization grant a deployment uses to
            act as the owner when the task fires; never a credential.
        :param trigger_config: The event trigger the task runs on, already
            validated by its provider. Servers that read it skip the task's rule.
        :param first_run_at: Epoch seconds the first run must fall at, checked
            against the schedule computed from the task's recorded creation timestamp, in
            the same write. ``None`` skips the check. A timer requires it and saves it as
            its next run as given.
        :param kind: ``"automation"`` (default), ``"reminder"`` for a one-time
            (``COUNT=1``) task that continues ``session_id``, or ``"timer"`` for a
            ``sys_timer_set`` wake into ``session_id`` (see
            :func:`omnigent.server.scheduled.schedule.timer_rule`).
        :param schedule_anchor: Epoch seconds recorded as the task's creation
            timestamp, which anchors its interval phase and ``COUNT``; ``None`` uses
            now. A copy passes its original's so it runs on the same occurrences.
            The first run is still the next occurrence after now.
        :param owner_team: The team that owns the task, or ``None`` for a personal task.
            ``user_id`` stays its creator. It is written only here; no update changes it.
        :returns: The newly created :class:`ScheduledTask`.
        :raises ScheduledTaskFirstRunMismatchError: If ``first_run_at`` is set and
            the first run differs; nothing is saved.
        :raises ValueError: If ``state`` or ``kind`` is not a recognized value, or a
            reminder's rule, session mode or session doesn't fit one, or a timer has no
            session or first run time.
        """
        ...

    @abstractmethod
    def get(self, scheduled_task_id: str) -> ScheduledTask | None:
        """
        Return a scheduled task by id, or ``None`` if not found.

        :param scheduled_task_id: Opaque task identifier.
        :returns: The :class:`ScheduledTask` if found, else ``None``.
        """
        ...

    def get_many(self, scheduled_task_ids: builtins.list[str]) -> dict[str, ScheduledTask]:
        """
        Return the scheduled tasks with these ids, deleted ones included.

        The default reads each id; stores override it with one bounded read.

        :param scheduled_task_ids: Task ids, e.g. one page of a list.
        :returns: The tasks found, by id; missing ids are absent.
        """
        found = (self.get(task_id) for task_id in dict.fromkeys(scheduled_task_ids))
        return {task.id: task for task in found if task is not None}

    @abstractmethod
    def list(
        self,
        *,
        owner_user_id: str | None = None,
        exclude_agent_ids: frozenset[str] = frozenset(),
        kinds: Collection[str] | None = None,
    ) -> list[ScheduledTask]:
        """
        List non-deleted scheduled tasks ordered by ``created_at ASC, id ASC``.

        :param owner_user_id: When given, return only tasks owned by this user.
        :param exclude_agent_ids: Leave out tasks bound to these agents.
        :param kinds: When given, return only tasks of these kinds, e.g.
            ``("automation",)``; ``None`` returns every kind.
        :returns: List of :class:`ScheduledTask` instances.
        """
        ...

    @abstractmethod
    def list_owner_page(
        self,
        owner_user_id: str | None,
        *,
        after: tuple[int, str] | None = None,
        limit: int = 100,
        kinds: Collection[str] | None = None,
    ) -> tuple[builtins.list[ScheduledTask], tuple[int, str] | None, int]:
        """Return live tasks, a raw-page cursor, and examined rows (including deleted).

        A full raw page may have a continuation even when no more rows remain.
        """
        ...

    def list_inbox_failures(
        self,
        *,
        owner_user_id: str | None,
        generation: str | None = None,
        check_generation: bool = False,
        after: tuple[int, str] | None = None,
        limit: int = 50,
        exclude_agent_ids: frozenset[str] = frozenset(),
    ) -> tuple[builtins.list[AutomationFailure], tuple[int, str] | None]:
        """Page owned tasks and return their latest failures without a session.

        A failure the run's agent reported shows even with a session, with its reason.

        The cursor advances over examined tasks, including healthy/deleted tasks,
        so an empty page can still have a continuation. Legacy stores return empty.
        Tasks bound to ``exclude_agent_ids`` are left out.
        """
        del owner_user_id, generation, check_generation, after, limit, exclude_agent_ids
        return [], None

    def list_for_agent(
        self, agent_id: str, *, after: str | None = None, limit: int = 100
    ) -> tuple[builtins.list[ScheduledTask], str | None]:
        """Page the non-deleted tasks bound to *agent_id*, across owners, by id.

        :param agent_id: The agent, e.g. a built-in agent's fixed id.
        :param after: Continue after this task id, from a previous page.
        :param limit: Most tasks to examine, 1 to 500.
        :returns: The page and the id to continue after, or ``None`` at the end.
            The cursor advances over examined deleted tasks too, so a page can be
            empty and still continue. Stores without an agent index return empty.
        """
        del agent_id, after, limit
        return [], None

    @abstractmethod
    def list_active_all_workspaces(self) -> builtins.list[ScheduledTask]:
        """
        List active scheduled tasks across every workspace.

        Scheduler startup runs outside a request workspace scope, so it cannot
        rely on ``current_workspace_id()`` without missing tenant-scoped rows.
        The scheduler arms each task independently, so the order is unspecified.

        :returns: Every active task, each once.
        """
        ...

    @abstractmethod
    def update(
        self,
        scheduled_task_id: str,
        *,
        name: str | None = None,
        prompt: str | None = None,
        rrule: str | None = None,
        agent_id: str | None = None,
        timezone: str | None = None,
        model_override: str | None = _UNSET,
        reasoning_effort: str | None = _UNSET,
        permission_mode: str | None = _UNSET,
        mcp_services: tuple[str, ...] | None = None,
        max_cost_usd: float | None = _UNSET,
        policies: tuple[ScheduledTaskPolicy, ...] | None = None,
        notifications: bool | None = None,
        max_retries: int | None = None,
        overlap_mode: str | None = None,
        session_mode: str | None = None,
        session_id: str | None = _UNSET,
        workflow_id: str | None = _UNSET,
        workspace: str | None = _UNSET,
        base_branch: str | None = _UNSET,
        host_id: str | None = _UNSET,
        project_id: str | None = _UNSET,
        execution_target: str | None = None,
        state: str | None = None,
        last_run_at: int | None = None,
        last_run_conversation_id: str | None = _UNSET,
        expected_schedule: ScheduledTask | None = None,
        trigger_config: dict[str, Any] | None = _UNSET,
        guard: Callable[[ScheduledTask], None] | None = None,
    ) -> ScheduledTask | None:
        """
        Update mutable fields of a task.

        Most parameters use ``None`` to mean "leave unchanged". For the per-task overrides
        (``model_override``, ``reasoning_effort``, ``permission_mode``), ``base_branch``,
        ``host_id``, ``project_id``, ``max_cost_usd``, ``session_id``, ``workflow_id``, and
        ``last_run_conversation_id``, the sentinel default means "not provided / leave unchanged";
        passing ``None`` explicitly sets the column to NULL — so resetting an override to the agent
        default actually clears it (e.g. turning a set ``bypassPermissions`` back off), and
        clearing a host binding or nulling out a deleted last-run conversation.

        Passing ``rrule`` updates the recurring trigger; ``None``
        leaves it unchanged. Passing a ``trigger_config`` makes the task event
        triggered; an explicit ``None`` removes the trigger, so the task runs on
        its rule again. ``mcp_services``
        replaces the task's MCP services (an empty tuple clears them); ``None``
        leaves them unchanged. ``policies`` replaces the task's policies the same way.

        Passing ``agent_id`` rebinds the task to a different agent, which
        switches the harness its future firings run. The fire path reads
        ``agent_id`` fresh on every firing and each firing owns its own
        conversation, so past runs keep the agent they actually ran.

        ``expected_schedule`` guards the recurrence, session mode, execution
        target, agent, MCP services and permission mode read before validation. A mismatch raises
        a conflict before any changes are saved; callers must reload and
        revalidate before retrying.

        ``guard`` is called with the task as locked for this update, before any
        change. Whatever it raises aborts the update with nothing saved, except what
        a pause's separate writes below skipped. It runs while the task row is
        locked, so it should do bounded work.

        Pausing the task, or setting ``max_retries`` below the attempt of a retry
        that is waiting to start, records that retry as ``skipped`` in the same write.
        Pausing also skips an occurrence queued behind the task's previous run, and
        so does changing ``overlap_mode`` from ``queue`` to ``skip``. Pausing an
        unpaused task also skips all its waiting Run now requests by the time it
        commits; later ones still start. With more than a bounded page waiting, the
        pause is retried after separate writes skip them a page at a time. Each of
        those writes checks ``guard``, ``expected_schedule`` and the accounts too,
        so a rejected pause usually skips nothing, but one rejected after some of
        them committed keeps their skips. A pause that keeps finding new requests
        raises a ``CONFLICT`` :class:`OmnigentError` without pausing, also keeping
        those skips; pausing again carries on.

        Returns ``None`` if the task does not exist.

        :param scheduled_task_id: Opaque task identifier.
        :returns: The updated :class:`ScheduledTask`, or ``None`` if not found.
        """
        ...

    @abstractmethod
    def adopt_session(
        self,
        scheduled_task_id: str,
        session_id: str,
        *,
        snapshot: ScheduledTask,
        host_id: str | None = None,
    ) -> AdoptOutcome:
        """
        Record the session a ``"continue"`` task's first firing created.

        Leaves the task unchanged when another session was recorded first
        (``"taken"``), or when the task is no longer a ``"continue"`` task or
        was edited since the firing read it (``"stale"``), so a concurrent run,
        pick or edit wins.

        :param scheduled_task_id: Opaque task identifier.
        :param session_id: The session the firing created.
        :param snapshot: The stored task as the firing read it.
        :param host_id: The connected host the session runs on, pinned on a task
            that has none: the session cannot move, so every later run routes
            to that host.
        :returns: How the adoption resolved.
        """
        ...

    @abstractmethod
    def release_session(self, scheduled_task_id: str, session_id: str) -> bool:
        """
        Forget the session a ``"continue"`` task continues, if it is still *session_id*.

        Used when that session was deleted, so the next firing starts a new one
        and records it with :meth:`adopt_session`. Does not touch ``updated_at``:
        this is housekeeping, and a firing compares that field with its own read
        of the task before it records the session it created.

        :param scheduled_task_id: Opaque task identifier.
        :param session_id: The session the caller found missing.
        :returns: ``True`` if the task held *session_id* and no longer does;
            ``False`` if the task is gone or already holds another session.
        """
        ...

    @abstractmethod
    def delete(
        self,
        scheduled_task_id: str,
        *,
        guard: Callable[[ScheduledTask], None] | None = None,
        drain_history: bool = True,
    ) -> bool:
        """
        Delete a scheduled task. Idempotent.

        Unfinished claimed runs may retain the task in the deleted state until
        cleanup or completion finishes. Such tasks cannot be edited or fired.

        :param scheduled_task_id: Opaque task identifier.
        :param guard: Validate the current task under its row lock before deletion.
            Raising leaves the task and history unchanged.
        :param drain_history: When false, purge at most one history page. Call again
            until the tombstone is gone, even without the persistent scheduler.
        :returns: ``True`` if newly deleted; ``False`` if missing or already deleted.
        """
        ...

    def list_event_triggered_tasks(
        self, *, provider: str, after: str | None = None, limit: int = 500
    ) -> tuple[builtins.list[ScheduledTask], str | None]:
        """The active tasks for one trigger provider among a page of the workspace's tasks.

        Pass the returned cursor as ``after`` for the next page; ``None`` means the last
        page was read. Stores without event triggers return no tasks, so no event fires.
        """
        del provider, after, limit
        return [], None

    def record_event_run(
        self,
        task: ScheduledTask,
        *,
        now: int,
        trigger_key: str,
        host_id: str | None,
        max_runs_per_minute: int,
    ) -> EventRunOutcome:
        """Record a pending run for one provider event, under the task lock.

        The run waits for the host owner's scheduler to claim it, like a Run now
        request. ``trigger_key`` is the event's occurrence key, which also names
        the event, so the run stores no other event data. Runs are unique per key,
        so a redelivered event is a ``"duplicate"``. Once the task has
        ``max_runs_per_minute`` runs from the last minute, a further event is
        dropped as ``"rate_limited"``, and one ``skipped`` run per minute records
        that. A task no longer active with an event trigger records nothing
        (``"inactive"``); one whose trigger or continued session changed since
        *task* was read records nothing either (``"stale"``), so the caller can
        match the event against the task as stored.

        :param task: The matched task, as listed.
        :param now: Unix epoch seconds the event is recorded at.
        :param trigger_key: The event's occurrence key.
        :param host_id: The run's host, as for any occurrence of the task.
        :param max_runs_per_minute: The task's per-minute cap on runs.
        :returns: How the event was recorded. Stores without event triggers
            return ``"inactive"``.
        """
        del task, now, trigger_key, host_id, max_runs_per_minute
        return "inactive"

    def record_event_runs(
        self,
        task: ScheduledTask,
        *,
        events: Sequence[tuple[str, int]],
        now: int,
        max_runs_per_minute: int,
    ) -> dict[str, EventRunOutcome]:
        """Record pending runs for several events of one task together.

        As :meth:`record_event_run` for each event, in one write under the task lock:
        each event still gets its own run, keyed by its occurrence key, and the
        per-minute cap counts the batch, so events past it are ``"rate_limited"``. Once
        the write records a run, the task's finished event runs beyond its newest few
        hundred are deleted. A task that is no longer active, or that changed since
        *task* was read, records none of them (``"inactive"`` or ``"stale"`` for all).

        :param task: The matched task, as listed.
        :param events: Each event's occurrence key and the Unix epoch seconds it was
            matched at, which becomes its run's ``scheduled_at``.
        :param now: Unix epoch seconds the batch is recorded at, which the cap counts from.
        :param max_runs_per_minute: The task's per-minute cap on runs.
        :returns: Each key's outcome. This default records them one at a time.
        """
        from omnigent.server.scheduled.schedule import occurrence_host_id

        return {
            key: self.record_event_run(
                task,
                now=now,
                trigger_key=key,
                host_id=occurrence_host_id(task, key),
                max_runs_per_minute=max_runs_per_minute,
            )
            for key, _ in events
        }

    def get_default_timezone(self, user_id: str | None) -> str | None:
        """
        Return the IANA timezone a user's clients last reported.

        :param user_id: The owner; ``None`` in single-user mode.
        :returns: The recorded zone, or ``None`` when unsupported, unset, or invalid.
        """
        del user_id
        return None

    def set_default_timezone(self, user_id: str | None, timezone: str) -> None:
        """
        Record the IANA timezone used when a new task explicitly requests the default.

        :param user_id: The owner; ``None`` in single-user mode.
        :param timezone: A validated IANA timezone name.
        :raises NotImplementedError: If this store does not persist timezone preferences.
        """
        raise NotImplementedError("this store does not persist timezone preferences")

    # ── Runs ─────────────────────────────────────────────────────

    @abstractmethod
    def create_run(
        self,
        run_id: str,
        scheduled_task_id: str,
        status: str,
        scheduled_at: int,
        *,
        conversation_id: str | None = None,
        fired_at: int | None = None,
        finished_at: int | None = None,
        error: str | None = None,
        error_code: str | None = None,
    ) -> ScheduledTaskRun:
        """
        Insert a new scheduled-task-run row.

        :param run_id: Pre-generated unique run id (a UUID string).
        :param scheduled_task_id: The task this run belongs to.
        :param status: One of ``scheduled``/``running``/``succeeded``/
            ``failed``/``skipped``.
        :param scheduled_at: Unix epoch seconds the firing was scheduled for.
        :param conversation_id: Optional conversation created by this firing.
        :param fired_at: Optional Unix epoch seconds dispatch began.
        :param finished_at: Optional Unix epoch seconds of terminal state.
        :param error: Optional failure detail.
        :param error_code: Optional short failure classification for future
            retry logic (e.g. ``"timeout"``, ``"rate_limited"``).
        :returns: The newly created :class:`ScheduledTaskRun`.
        """
        ...

    def get_run(self, run_id: str) -> ScheduledTaskRun | None:
        """Read one run by ID in the current workspace."""
        raise NotImplementedError

    @abstractmethod
    def list_runs(
        self,
        scheduled_task_id: str,
        *,
        limit: int = 100,
        after_id: str | None = None,
        scheduled_through: int | None = None,
    ) -> tuple[builtins.list[ScheduledTaskRun], str | None]:
        """
        List one page of a task's runs ordered by ``scheduled_at DESC, id DESC``
        (most recent first).

        Cursor-paginated so run history is never silently truncated: returns
        ``(runs, next_cursor)`` where ``next_cursor`` is the id to pass as
        ``after_id`` for the next page, or ``None`` when the last page is
        reached.

        :param scheduled_task_id: The task whose runs to return.
        :param limit: Maximum number of runs per page. Defaults to 100.
        :param scheduled_through: Include only occurrences scheduled at or before
            this epoch. Uses the task/time index without scanning newer history.
        :param after_id: Return runs ordered after this run id (exclusive).
        :returns: ``(runs, next_cursor)``.
        """
        ...

    def list_run_statuses(
        self,
        scheduled_task_id: str,
        *,
        since: int,
        until: int,
        limit: int,
    ) -> builtins.list[tuple[int, str]]:
        """
        Return the time and status of a task's newest runs scheduled in ``[since, until)``.

        Powers the run history chart. The read must stop at *limit* runs,
        however many the range or the task's history holds.

        :param scheduled_task_id: The task whose runs to read.
        :param since: Epoch seconds the range starts at (inclusive).
        :param until: Epoch seconds the range ends at (exclusive).
        :param limit: The most runs to return.
        :returns: ``(scheduled_at, status)`` of up to *limit* runs, the ones
            scheduled latest in the range, newest first.
        :raises NotImplementedError: If this store does not serve the chart.
        """
        raise NotImplementedError

    def list_failed_runs_for_tasks(
        self, scheduled_task_ids: builtins.list[str], *, since: int, limit: int
    ) -> builtins.list[ScheduledTaskRun]:
        """Return up to *limit* ``failed`` runs of these tasks, newest first.

        :param scheduled_task_ids: The tasks whose runs to read in this workspace.
        :param since: Earliest ``scheduled_at`` to include, in epoch seconds.
        :param limit: The most runs to return across all tasks.
        :raises NotImplementedError: If this store does not serve the read.
        """
        raise NotImplementedError

    @abstractmethod
    def clear_project_id(self, scheduled_task_id: str, project_id: str) -> bool:
        """
        Clear the task's ``project_id`` only while it still equals *project_id*.

        A single conditional write, so a concurrent update that moved the task to
        another project is never overwritten.

        :param scheduled_task_id: The task to update.
        :param project_id: The project id expected on the row, e.g. a deleted one.
        :returns: ``True`` if the column was cleared.
        """
        ...

    @abstractmethod
    def update_run(
        self,
        run_id: str,
        *,
        status: str,
        finished_at: int,
        error: str | None = None,
        error_code: str | None = None,
    ) -> ScheduledTaskRun | None:
        """
        Transition a still-``running`` run to a terminal status.

        Idempotent and conditional: the update only applies to a run whose
        current status is ``running`` (guarded by ``WHERE status = running``),
        so a run already advanced to a terminal state (a fire-time
        ``skipped``/``failed``, or a prior reconciliation) is never clobbered
        and two concurrent sweeps cannot double-transition it.

        :param run_id: The run to transition.
        :param status: The terminal status to set — ``succeeded`` or
            ``failed``.
        :param finished_at: Unix epoch seconds the run reached the terminal
            state.
        :param error: Optional failure detail (only for ``failed``).
        :param error_code: Optional short failure classification (only for
            ``failed``), e.g. ``"incomplete"``.
        :returns: The updated :class:`ScheduledTaskRun` if a ``running`` run
            was transitioned; ``None`` if no matching ``running`` run existed
            (not found, or already terminal).
        """
        ...

    @abstractmethod
    def has_active_run(self, scheduled_task_id: str, conversation_id: str) -> bool:
        """
        Whether the task has a ``starting`` or ``running`` run in a conversation.

        A claimed run records its session while still ``starting``, before the
        prompt is sent, so this also covers a run whose turn has just begun.
        Workspace-scoped like :meth:`get_running_run_by_conversation`, and backed
        by the same ``ix_scheduled_task_runs_conversation_status`` index.

        :param scheduled_task_id: The task whose run to look for.
        :param conversation_id: The conversation the run fired, e.g. ``"conv_1"``.
        :returns: ``True`` if such a run exists.
        """
        ...

    @abstractmethod
    def get_in_flight_run_for_conversation(
        self, conversation_id: str, *, running_since: int
    ) -> ScheduledTaskRun | None:
        """
        Return the conversation's ``starting`` or ``running`` run, or ``None``.

        A ``starting`` run is held until recovery settles it. A ``running`` run is held when
        it began after *running_since*, the stale-run cutoff, which bounds both statuses.
        """
        ...

    @abstractmethod
    def list_failed_runs(
        self, scheduled_task_id: str, *, limit: int
    ) -> builtins.list[ScheduledTaskRun]:
        """
        Return up to *limit* of a task's ``failed`` runs, most recent first.

        The limit bounds the read, so counting a task's failed attempts never loads its history.
        """
        ...

    @abstractmethod
    def get_running_run_by_conversation(self, conversation_id: str) -> ScheduledTaskRun | None:
        """
        Return the ``running`` run for a conversation, or ``None``.

        The event-driven completion hook (fired when a conversation's turn
        reaches a terminal state) uses this reverse lookup to find the
        scheduled-task run to transition. Workspace-scoped like every other
        store read (filters on ``current_workspace_id()``), so the caller must
        run it inside the run's ``workspace_scope``. Backed by the
        ``ix_scheduled_task_runs_conversation_status`` index on
        ``(workspace_id, conversation_id, status, id)``.

        A conversation has at most one ``running`` run (only the run that
        created a session waits for its turn; a continued run is finished once
        its prompt is delivered), so this returns a single row rather than a
        list.

        :param conversation_id: The fired conversation to look up.
        :returns: The matching ``running`` :class:`ScheduledTaskRun`, or
            ``None`` if the conversation has no run, or its run is already
            terminal.
        """
        ...

    @abstractmethod
    def has_starting_run_for_conversation(self, conversation_id: str) -> bool:
        """
        Whether a run that recorded this conversation is still ``starting``.

        A run keeps that status until it settles its launch, including the
        teardown of a sandbox that never registered, so a fire on any replica
        can tell the session's launch is still owned. Workspace-scoped like
        every other store read; backed by
        ``ix_scheduled_task_runs_conversation_status``.

        :param conversation_id: The session to look up.
        :returns: ``True`` if any ``starting`` run records the session.
        """
        ...

    @abstractmethod
    def list_stale_running_runs_for_tasks(
        self,
        scheduled_task_ids: builtins.list[str],
    ) -> builtins.list[ScheduledTaskRun]:
        """Return a page of these tasks' running runs past the stale-run age.

        Read at most ``_RUNNING_RUN_PAGE_SIZE`` (100), workspace-scoped and ordered
        ``scheduled_at DESC, id DESC`` within the page. Failing them removes them
        from the next read, so later reads reach the rest. Empty ids return an empty list.
        """
        ...

    def list_latest_run_status_for_tasks(
        self,
        scheduled_task_ids: builtins.list[str],
    ) -> dict[str, str]:
        """Return ``{task_id: status}`` for each task's latest run.

        See :meth:`list_latest_runs_for_tasks`.
        """
        return {
            task_id: run.status
            for task_id, run in self.list_latest_runs_for_tasks(scheduled_task_ids).items()
        }

    @abstractmethod
    def list_latest_runs_for_tasks(
        self,
        scheduled_task_ids: builtins.list[str],
    ) -> dict[str, LatestRunSummary]:
        """
        Return each task's MOST RECENT run status and error code, reading one run per task.

        Powers the Tasks-list completion badge: the route resolves the owner's
        tasks, then this returns ``{task_id: summary}`` for the single latest run
        per task, so a page of N tasks costs one query per 500 tasks instead of N
        per-row ``/runs`` fetches. A task with no runs is simply absent from the map (the
        caller renders "never run").

        "Latest" uses the same ``(scheduled_at DESC, id DESC)`` ordering as
        :meth:`list_runs`, so the reported status matches the run that would head
        that task's history — and, crucially, a run-now firing (which creates a
        new run with a ``scheduled_at`` at/after the last scheduled fire) becomes
        the reported status as soon as it is recorded. Callers should force-fail
        stale ``running`` runs BEFORE calling this so a dead orphan reports
        ``failed`` rather than a stuck ``running``. A retry that never started
        (``skipped``) is passed over, however many there are: the task reports its
        newest run that is not one. A retry skipped because its host was offline is
        not passed over; it is the latest run.

        Workspace-scoped (filters on ``current_workspace_id()``) like every other
        read; an empty id list returns an empty map without a query.

        :param scheduled_task_ids: Task ids (already owner-scoped by the caller).
        :returns: ``{scheduled_task_id: summary}`` for tasks that have at least one run.
        """
        ...
