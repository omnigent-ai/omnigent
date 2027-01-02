"""Database polling, startup leases, and recovery; see README.md for callback contracts."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import time
from collections.abc import Awaitable, Callable, Collection, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, replace
from typing import Any, Literal

from cachetools import LRUCache

from omnigent.db.db_models import workspace_scope
from omnigent.debug_logging import current_session_id_scope, debug_event, log_attributes_scope
from omnigent.entities import ScheduledTask, ScheduledTaskRun
from omnigent.server.proactive_agent import is_proactive_task
from omnigent.server.scheduled import session_triggers
from omnigent.server.scheduled.config import DEFAULT_SCHEDULER_CONFIG, ScheduledTaskSchedulerConfig
from omnigent.server.scheduled.rrule import RRuleSearchError, RRuleValidationError, validate_rrule
from omnigent.server.scheduled.run_reconciler import STALE_RUN_MAX_AGE_SECONDS
from omnigent.server.scheduled.schedule import (
    fire_offset_seconds,
    host_ownership_key,
    is_event_trigger_key,
    is_queued_trigger_key,
    is_trigger_automation,
    manual_trigger_key,
    next_scheduled_time,
    occurrence_host_id,
    retry_attempt,
    scheduled_trigger_key,
    timer_interval,
)
from omnigent.server.scheduled.telemetry import (
    run_log_context,
    scheduled_run_scope,
    startup_failure_stage,
)
from omnigent.stores.scheduled_task_store.dispatch import (
    DeletedTaskCursor,
    DispatchCursor,
    ScheduledTaskDispatchStore,
    TaskCursor,
)

_logger = logging.getLogger(__name__)


def _run_attributes(run: ScheduledTaskRun) -> dict[str, object]:
    return {
        "task_id": run.scheduled_task_id,
        "run_id": run.id,
        "task_workspace_id": run.workspace_id,
        "scheduled_at": run.scheduled_at,
        "trigger_key": run.trigger_key,
    }


def _run_event(event_name: str, run: ScheduledTaskRun, **attributes: object) -> dict[str, object]:
    """Structured debug-log event for one scheduled run, keyed by its session when known."""
    return debug_event(
        event_name,
        session_id=run.conversation_id,
        # Explicit so a clashing attribute raises and type checks don't match **attributes.
        turn_id=None,
        user_id=None,
        **_run_attributes(run),
        **attributes,
    )


def _log_safely(log: Callable[[], None]) -> None:
    """Run a deferred event log; a logging failure must never change scheduling."""
    try:
        log()
    except Exception:
        with contextlib.suppress(Exception):
            _logger.exception("Could not log a scheduler event")


def _log_event(log: Callable[..., None], message: str, *args: object, **kwargs: object) -> None:
    """Log a scheduler event at its call site; a logging failure must never change scheduling."""
    try:
        # Attribute the record to the caller rather than to this helper.
        log(message, *args, stacklevel=2, **kwargs)
    except Exception:
        with contextlib.suppress(Exception):
            _logger.exception("Could not log a scheduler event")


def _log_recovery_result(
    run: ScheduledTaskRun, status: str, transition: asyncio.Future[ScheduledTaskRun | None]
) -> None:
    if transition.cancelled() or transition.exception() is not None:
        # The sweep logs failures it awaits; _log_late_recovery_failure covers the rest.
        return
    # None means the run was no longer the expired startup recovery inspected.
    outcome = status if transition.result() is not None else "superseded"
    _logger.info(
        "Recovery recorded outcome %s for run %s",
        outcome,
        run.id,
        extra=_run_event("scheduled_run_recovered", run, outcome=outcome),
    )


def _log_late_recovery_failure(
    run: ScheduledTaskRun, transition: asyncio.Future[ScheduledTaskRun | None]
) -> None:
    error = None if transition.cancelled() else transition.exception()
    if error is not None:
        _logger.error(
            "Recovery update for run %s failed after its sweep timed out; "
            "a later sweep will check the run again",
            run.id,
            exc_info=(type(error), error, error.__traceback__),
            extra=_run_event("scheduled_run_recovered", run, outcome="error"),
        )


def _claimed_event(
    task: ScheduledTask, run: ScheduledTaskRun, *, claimed_at: int
) -> dict[str, object]:
    return _run_event(
        "scheduled_run_claimed",
        run,
        target=task.execution_target,
        host_id=run.host_id,
        claim_delay_seconds=_seconds(claimed_at - run.scheduled_at),
    )


_CLAIM_FAILURE_MESSAGE = (
    "Could not prepare a scheduled run for task %s; will check the task again on a later poll"
)


def _claim_failure_event(task: ScheduledTask) -> dict[str, object]:
    return debug_event(
        "scheduled_task_operation_failed",
        operation="claim",
        task_id=task.id,
        task_workspace_id=task.workspace_id,
        scheduled_at=task.next_run_at,
        trigger_key=scheduled_trigger_key(task.next_run_at)
        if task.next_run_at is not None
        else None,
        failure_stage="claim",
    )


def _seconds(value: float) -> float:
    # Clock skew between replicas must not produce a negative delay.
    return round(max(0.0, float(value)), 3)


class StartupLeaseLost(RuntimeError):
    """Startup must stop; the executor can no longer prove a live claim."""


class StartupLease:
    """Serialize heartbeats and executor checkpoints for one locally owned startup."""

    def __init__(
        self,
        store: ScheduledTaskDispatchStore,
        run: ScheduledTaskRun,
        *,
        now: Callable[[], float],
        lease_seconds: int,
        target: str | None = None,
        followers: Sequence[ScheduledTaskRun] = (),
        on_delivered: Callable[[float], None] | None = None,
        failure_backoff: Callable[[], bool] | None = None,
    ) -> None:
        self.run = run
        # Told when the executor reports the prompt delivered, before that is recorded.
        self._on_delivered = on_delivered
        # Whether a task that keeps failing to start is slowed or paused, asked at each outcome.
        self._failure_backoff = failure_backoff
        # Event runs claimed with *run*: they share its lease and get its outcome.
        self.followers = list(followers)
        self._store = store
        self._now = now
        self._lease_seconds = lease_seconds
        self._target = target
        self._lock = asyncio.Lock()
        self._writes: set[asyncio.Task[None]] = set()

    def _followers(self) -> dict[str, Any]:
        """The ``followers`` argument for a store write, left out when there are none.

        Only an event group passes it, so a store written before it serves other runs.
        """
        return {"followers": [run.id for run in self.followers]} if self.followers else {}

    def _failure_backoff_argument(self, status: str) -> dict[str, Any]:
        """The ``failure_backoff`` argument for a store write, left out while it is off.

        Called in the write's thread, since a deployment's flag may be remote. A store
        written before it never gets it while it is off.
        """
        if status == "starting" or self._failure_backoff is None or not self._failure_backoff():
            return {}
        return {"failure_backoff": True}

    async def check(self) -> None:
        """Confirm and renew the lease before advancing startup; raise if it was lost."""
        await self._write(
            lambda: self._store.renew_starting_run(
                self.run.id,
                now=self._now,
                lease_seconds=self._lease_seconds,
                **self._followers(),
            ),
            renewing=True,
        )

    async def leave_out(
        self, runs: Sequence[ScheduledTaskRun], *, error: str, error_code: str
    ) -> None:
        """Finish *runs*, some of this startup's runs but not all of them, as ``skipped``.

        When the run the lease is for is among them, the first remaining one takes its
        place, so the startup goes on for the rest. All of it happens under the lease
        lock, against the runs' snapshots as the latest renewal left them.

        :raises StartupLeaseLost: If the lease no longer matches.
        """
        dropped = {run.id for run in runs}

        async def apply() -> None:
            group = [self.run, *self.followers]
            leaving = [run for run in group if run.id in dropped]
            remaining = [run for run in group if run.id not in dropped]
            if not remaining:
                raise ValueError("leave_out must leave at least one of the startup's runs")

            def skip_all() -> list[ScheduledTaskRun | None]:
                return [
                    self._store.transition_starting_run(
                        run, now=self._now, status="skipped", error=error, error_code=error_code
                    )
                    for run in leaving
                ]

            with workspace_scope(self.run.workspace_id):
                results = await asyncio.to_thread(skip_all)
            for run, result in zip(leaving, results, strict=True):
                if run.id == self.run.id and (result is None or result.status != "skipped"):
                    # The lease moved on; recovery checks the runs.
                    raise StartupLeaseLost(
                        f"Cannot leave run {run.id} out of its startup: its lease has "
                        "changed or expired."
                    )
                # A run claimed with it that recovery already took is no longer this one's.
            self.run, self.followers = remaining[0], remaining[1:]

        await self._locked(apply)

    async def attach_session(self, conversation_id: str) -> None:
        """Persist the session before dispatch so crash recovery can inspect it."""
        # Measured at the call, so database time is not counted as fire delay.
        recorded_at = self._now()

        def log_session(previous: ScheduledTaskRun) -> None:
            # Checked under the lease lock, so concurrent calls log each session once.
            if previous.conversation_id != conversation_id:
                _logger.info(
                    "Recorded session %s for scheduled run %s",
                    conversation_id,
                    self.run.id,
                    extra=_run_event(
                        "scheduled_run_session_attached",
                        self.run,
                        target=self._target,
                        session_delay_seconds=_seconds(recorded_at - self.run.scheduled_at),
                    ),
                )

        await self._transition("starting", conversation_id=conversation_id, committed=log_session)

    async def begin_dispatch(self) -> None:
        """Record that the prompt is about to leave this executor; raise if the lease was lost.

        Recovery takes an interrupted startup as unsent only while this was never recorded.
        """
        await self._write(
            lambda: self._store.renew_starting_run(
                self.run.id,
                now=self._now,
                lease_seconds=self._lease_seconds,
                dispatching=True,
                **self._followers(),
            ),
            renewing=True,
        )

    async def finish(
        self,
        status: str,
        *,
        conversation_id: str | None = None,
        error: str | None = None,
        error_code: str | None = None,
        failure_stage: str | None = None,
        retryable: bool = False,
    ) -> None:
        """Record prompt delivery or a known startup failure, with a live lease.

        ``succeeded`` is for a prompt delivered into a continued session, whose
        run does not wait for the turn it joins. A ``failed`` startup, or one
        ``skipped`` because its host is offline, is *retryable* only when its
        prompt never reached the agent; the task's retry settings then decide
        whether it runs again.
        """
        if status not in {"running", "succeeded", "failed", "skipped"}:
            raise ValueError(
                f"Cannot finish startup with status {status!r}. "
                "Use 'running' after sending the prompt, 'succeeded' after delivering it "
                "into a continued session, 'failed' for a known failure, "
                "or 'skipped' when execution is intentionally skipped."
            )

        finished_at = self._now()
        on_delivered = self._on_delivered
        if status in ("succeeded", "running") and on_delivered is not None:
            # The prompt is in; recording it can take a while, or fail.
            _log_safely(lambda: on_delivered(finished_at))
        await self._transition(
            status,
            conversation_id=conversation_id,
            error=error,
            error_code=error_code,
            retryable=retryable,
            committed=lambda _previous: self._log_startup_ended(
                status, error_code=error_code, failure_stage=failure_stage, finished_at=finished_at
            ),
        )

    async def hand_back_timer_firing(
        self, host_id: str | None, *, due_at: int | None = None
    ) -> None:
        """Return this timer firing unsent, for the replica that owns *host_id* to claim.

        The run records ``skipped``: ``timer_host_moved``, or ``timer_cancelled`` when the
        timer was cancelled first, which leaves nothing to claim.

        :param host_id: The host the timer's session moved to, e.g. ``"host_2"``, or
            ``None`` for the workspace's default route.
        :param due_at: The earliest time the timer is due again, as a Unix time, or ``None``.
        :raises StartupLeaseLost: If the run's lease no longer matches.
        """
        finished_at = self._now()
        await self._write(
            lambda: self._store.hand_back_timer_firing(
                self.run, now=self._now, host_id=host_id, due_at=due_at
            ),
            committed=lambda _previous: self._log_startup_ended(
                "skipped",
                error_code=self.run.error_code,
                failure_stage=None,
                finished_at=finished_at,
            ),
        )

    async def defer_timer_firing(
        self, retry_at: int, *, deadline: int, error: str, error_code: str
    ) -> bool:
        """Return this timer firing unsent, due again at *retry_at* on the same host.

        The run records ``skipped`` with *error_code*, or ``timer_cancelled`` when the timer
        was cancelled first, which leaves nothing to claim.

        :param retry_at: When the timer is due again, as a Unix time.
        :param deadline: The latest it may be due again, as a Unix time.
        :param error: Why the firing went unsent.
        :param error_code: Its code, e.g. ``"owner_identity_unavailable"``.
        :returns: ``False`` if the write would make the timer due after *deadline*; nothing
            is written, and the run is still starting for the caller to finish.
        :raises StartupLeaseLost: If the run's lease no longer matches.
        """
        finished_at = self._now()

        def log_deferred(_previous: ScheduledTaskRun) -> None:
            if self.run.status != "starting":
                self._log_startup_ended(
                    "skipped",
                    error_code=self.run.error_code,
                    failure_stage=None,
                    finished_at=finished_at,
                )

        await self._write(
            lambda: self._store.defer_timer_firing(
                self.run,
                now=self._now,
                retry_at=retry_at,
                deadline=deadline,
                error=error,
                error_code=error_code,
            ),
            committed=log_deferred,
        )
        return self.run.status != "starting"

    def _log_startup_ended(
        self, status: str, *, error_code: str | None, failure_stage: str | None, finished_at: float
    ) -> None:
        """Log how this run's startup ended, once that outcome is committed.

        :param status: The run's outcome, e.g. ``"skipped"``.
        :param error_code: Its error code, e.g. ``"timer_host_moved"``, or ``None``.
        :param failure_stage: The stage that failed, or ``None`` to derive it from the code.
        :param finished_at: When the outcome was decided, as a Unix time.
        """
        _logger.info(
            "Scheduled run %s startup ended with status %s",
            self.run.id,
            status,
            extra=_run_event(
                "scheduled_run_startup_ended",
                self.run,
                target=self._target,
                outcome=status,
                error_code=error_code,
                failure_stage=failure_stage or startup_failure_stage(error_code),
                startup_delay_seconds=_seconds(finished_at - self.run.scheduled_at),
                prompt_delay_seconds=_seconds(finished_at - self.run.scheduled_at)
                if status in ("running", "succeeded")
                else None,
                task_paused=True if self.run.paused_task else None,
            ),
        )

    def _when_writes_settle(self, callback: Callable[[], None]) -> None:
        """Run *callback* once in-flight lease writes finish, or now if there are none."""
        pending = list(self._writes)
        if not pending:
            _log_safely(callback)
            return
        settled = asyncio.gather(*pending, return_exceptions=True)
        settled.add_done_callback(lambda _: _log_safely(callback))

    async def _transition(
        self,
        status: str,
        *,
        conversation_id: str | None = None,
        error: str | None = None,
        error_code: str | None = None,
        retryable: bool = False,
        committed: Callable[[ScheduledTaskRun], None] | None = None,
    ) -> None:
        await self._write(
            lambda: self._store.transition_starting_run(
                self.run,
                now=self._now,
                status=status,
                conversation_id=conversation_id,
                error=error,
                error_code=error_code,
                retryable=retryable,
                **self._followers(),
                **self._failure_backoff_argument(status),
            ),
            committed=committed,
        )

    async def _write(
        self,
        operation: Callable[[], ScheduledTaskRun | None],
        *,
        renewing: bool = False,
        committed: Callable[[ScheduledTaskRun], None] | None = None,
    ) -> None:
        async def apply() -> None:
            previous = self.run
            with workspace_scope(self.run.workspace_id):
                run = await asyncio.to_thread(operation)
            if run is None or (
                renewing
                and (
                    run.status != "starting"
                    or run.lease_expires_at is None
                    or run.lease_expires_at <= self._now()
                )
            ):
                raise StartupLeaseLost(
                    f"Cannot update startup for run {self.run.id}: the run or its lease "
                    "has changed or expired. Stop further startup actions and let recovery "
                    "check the run."
                )
            if previous.follows_hand_back and run.id == previous.id:
                # The claim's mark isn't stored, so the reread run lacks it.
                run = replace(run, follows_hand_back=True)
            self.run = run
            if run.status != "starting":
                self.followers = []
            elif self.followers:
                # They share its lease; the session reaches them only with the outcome.
                self.followers = [
                    replace(follower, lease_expires_at=run.lease_expires_at)
                    for follower in self.followers
                ]
            # Runs even if the caller was cancelled, so committed outcomes are logged.
            if committed is not None:
                _log_safely(lambda: committed(previous))

        await self._locked(apply)

    async def _locked(self, body: Callable[[], Awaitable[None]]) -> None:
        """Run *body* under the lease lock, to the end even if the caller is cancelled."""

        async def apply() -> None:
            try:
                await body()
            finally:
                self._lock.release()

        # Waiting callers can cancel. Once acquired, the shielded write owns the
        # lock until its database call and snapshot update finish.
        await self._lock.acquire()
        write = asyncio.create_task(apply())
        self._writes.add(write)
        write.add_done_callback(self._write_done)
        try:
            await asyncio.shield(write)
        except asyncio.CancelledError:
            write.add_done_callback(self._log_cancelled_write_failure)
            raise

    def _log_cancelled_write_failure(self, write: asyncio.Task[None]) -> None:
        if write.cancelled():
            return
        error = write.exception()
        if error is not None and not isinstance(error, StartupLeaseLost):
            _logger.error(
                "Lease write failed for run %s after its caller was cancelled",
                self.run.id,
                exc_info=(type(error), error, error.__traceback__),
            )

    def _write_done(self, write: asyncio.Task[None]) -> None:
        self._writes.discard(write)
        if not write.cancelled():
            write.exception()  # Retrieve errors even if the caller was cancelled.


ClaimedFire = Callable[[ScheduledTask, StartupLease], Awaitable[None]]
# What recovery found; ``unsent`` is a failed startup whose prompt never reached the agent.
RecoveryResult = Literal["running", "succeeded", "failed", "unsent"]
ReconcileStartup = Callable[[ScheduledTaskRun], Awaitable[RecoveryResult | None]]
# Receives host ownership keys and returns the subset this replica owns.
OwnedHosts = Callable[[Sequence[str]], Awaitable[Collection[str]]]
# Acts as the task's owner for the calls one startup or recovery makes.
FireIdentity = Callable[[ScheduledTask], AbstractAsyncContextManager[object]]
# Checked at the start of each poll; raising counts as off.
DispatchEnabled = Callable[[], bool]
# Read before each wait between polls.
PollInterval = Callable[[], float]
# Read at each poll: the seconds past its scheduled time over which a task's fire is
# spread; 0 or less claims every due occurrence at the first poll.
FireStagger = Callable[[], float]
# Given the current time and the trigger's poll delay in seconds, when a trigger
# automation's busy session should next be checked, skipping this poll unrecorded; ``None``
# polls now. Asked only for trigger automations.
BusyUntil = Callable[[ScheduledTask, int, int], Awaitable[int | None]]
# Whether the session an automation continues is still busy with an earlier prompt. Asked
# only for automations whose ``overlap_mode`` isn't ``allow`` and that have no unfinished run.
SessionBusy = Callable[[ScheduledTask], Awaitable[bool]]
# Whether the session an automation continues waits on an approval or a question. Asked
# only for automations whose ``overlap_mode`` is ``allow`` and that continue a session.
SessionAwaitsAnswer = Callable[[ScheduledTask], Awaitable[bool]]

# With a busy check, the server tries to poll a trigger automation this often instead of
# following the trigger's saved schedule.
TRIGGER_POLL_SECONDS = 2 * 60
# Events wait while the session their automation continues is busy, but no longer than
# this after they were recorded; then they're delivered anyway.
EVENT_HOLD_MAX_SECONDS = 5 * 60
# The most of a task's pending events one claim takes, which one prompt delivers.
EVENT_GROUP_LIMIT = 50
# After a group's prompt reaches its continued session, the task's other events wait
# this long at most for the session to show the turn, before they're held only while it
# shows busy.
EVENT_HANDOFF_SECONDS = 30


@dataclass
class _Delivery:
    """A group of a task's events on its way into the session the task continues.

    :param leader: The id of the run the group was claimed through, which owns this
        reservation: only its own startup changes or ends it.
    :param handoff_ends: ``None`` while the group prepares, until its prompt is reported
        delivered or its startup ends; then when the handoff ends.
    """

    leader: str
    handoff_ends: float | None = None


class FireIdentityRevoked(Exception):
    """Raised by a ``fire_identity`` when the owner can no longer be acted for.

    Retrying can't fix it, so the startup fails and an active task is paused.
    Other errors are treated as temporary: a startup fails with
    ``owner_identity_unavailable``, and recovery checks the run again later.
    """


_RECOVERY_RESULTS = ("running", "succeeded", "failed", "unsent")


async def _owns_every_host(keys: Sequence[str]) -> Collection[str]:
    return keys


def _always_enabled() -> bool:
    return True


@dataclass(frozen=True)
class ScheduledTaskDispatchHooks:
    """Execution, recovery, host-ownership, and owner-identity callbacks; see README.md.

    Leave ``on_fire`` and ``on_expired`` unset to use the built-in executor,
    which acts as the owner through ``fire_identity`` when one is given.

    The built-in executor delivers a task's pending events together: a claim takes the
    others with the claimed run (``StartupLease.followers``), and they get its outcome.
    A custom ``on_fire`` gets one event run per claim, as before, unless it sets
    ``delivers_event_groups`` to say it sends every follower's event too.
    """

    on_fire: ClaimedFire | None = None
    on_expired: ReconcileStartup | None = None
    owned_hosts: OwnedHosts = _owns_every_host
    fire_identity: FireIdentity | None = None
    dispatch_enabled: DispatchEnabled = _always_enabled
    poll_interval: PollInterval | None = None
    fire_stagger: FireStagger | None = None
    delivers_event_groups: bool = False
    trigger_poll_policy: Callable[[], Callable[[ScheduledTask], int]] | None = None

    @property
    def groups_events(self) -> bool:
        """Whether the scheduler may claim a task's events together for this executor."""
        return self.on_fire is None or self.delivers_event_groups

    def __post_init__(self) -> None:
        if (self.on_fire is None) != (self.on_expired is None):
            raise ValueError(
                "Pass both on_fire and on_expired to replace the built-in executor, "
                "or neither to use it."
            )
        if self.on_fire is not None and self.fire_identity is not None:
            raise ValueError(
                "fire_identity applies only to the built-in executor. A custom on_fire "
                "and on_expired must act as the owner themselves."
            )


class PersistentTaskScheduler:
    """Poll due tasks, supervise bounded concurrent startups, and recover expired leases."""

    def __init__(
        self,
        store: ScheduledTaskDispatchStore,
        on_fire: ClaimedFire,
        on_expired: ReconcileStartup,
        *,
        on_purge: Callable[[ScheduledTask], None] | None = None,
        owned_hosts: OwnedHosts = _owns_every_host,
        dispatch_enabled: DispatchEnabled = _always_enabled,
        poll_interval: PollInterval | None = None,
        fire_stagger: FireStagger | None = None,
        trigger_poll_policy: Callable[[], Callable[[ScheduledTask], int]] | None = None,
        busy_until: BusyUntil | None = None,
        session_busy: SessionBusy | None = None,
        session_awaits_answer: SessionAwaitsAnswer | None = None,
        groups_events: bool = False,
        now: Callable[[], float] = time.time,
        poll_seconds: float = DEFAULT_SCHEDULER_CONFIG.poll_seconds,
        renewal_seconds: float = DEFAULT_SCHEDULER_CONFIG.renewal_seconds,
        lease_seconds: int = DEFAULT_SCHEDULER_CONFIG.lease_seconds,
        batch_size: int = DEFAULT_SCHEDULER_CONFIG.batch_size,
        max_startups: int = DEFAULT_SCHEDULER_CONFIG.max_startups,
        recovery_seconds: float = DEFAULT_SCHEDULER_CONFIG.recovery_seconds,
        failure_backoff: Callable[[], bool] | None = None,
    ) -> None:
        config = ScheduledTaskSchedulerConfig(
            poll_seconds=poll_seconds,
            renewal_seconds=renewal_seconds,
            lease_seconds=lease_seconds,
            batch_size=batch_size,
            max_startups=max_startups,
            recovery_seconds=recovery_seconds,
        )
        store.check_dispatch_support()
        store.configure_dispatch(True)
        store.configure_trigger_polling(TRIGGER_POLL_SECONDS if busy_until is not None else None)
        self._trigger_poll_seconds: Callable[[ScheduledTask], int] = lambda _task: (
            TRIGGER_POLL_SECONDS
        )
        self._trigger_poll_policy = trigger_poll_policy
        self._store = store
        self._on_fire = on_fire
        self._on_expired = on_expired
        self._on_purge = on_purge
        self._owned_hosts = owned_hosts
        self._dispatch_enabled = dispatch_enabled
        self._poll_interval = poll_interval
        self._fire_stagger = fire_stagger
        self._busy_until = busy_until
        self._session_busy = session_busy
        self._session_awaits_answer = session_awaits_answer
        self._failure_backoff = failure_backoff
        # Whether *on_fire* delivers the events claimed with a run (its lease's followers);
        # otherwise each event run is claimed alone.
        self._groups_events = groups_events
        # Tasks this replica is delivering a group of events into their continued session,
        # one group at a time; see _event_run_held. This replica owns the host, so it makes
        # every claim of them.
        self._delivering: dict[tuple[int, str], _Delivery] = {}
        self._now = now
        self._poll_seconds = config.poll_seconds
        self._renewal_seconds = config.renewal_seconds
        self._lease_seconds = config.lease_seconds
        self._batch_size = config.batch_size
        self._max_startups = config.max_startups
        self._recovery_seconds = config.recovery_seconds
        self._loop: asyncio.Task[None] | None = None
        self._recovery: asyncio.Task[None] | None = None
        self._startups: dict[tuple[int, str], asyncio.Task[None]] = {}
        self._last_observed_due: LRUCache[tuple[int, str], int] = LRUCache(maxsize=4096)
        # Rules that passed validation. A rule's verdict never changes.
        self._valid_rules: LRUCache[str, None] = LRUCache(maxsize=4096)
        # (occurrence, window, claimable at) of occurrences waiting out their stagger offset.
        self._stagger_deferred: LRUCache[tuple[int, str], tuple[int, float, int]] = LRUCache(
            maxsize=4096
        )
        self._poll_lock = asyncio.Lock()
        # Set to cut the wait before the next poll short; see :meth:`wake`.
        self._wake = asyncio.Event()
        self._wake_loop: asyncio.AbstractEventLoop | None = None
        self._stopped = False
        self._initialization_cursor: TaskCursor | None = None
        self._cleanup_cursor: DeletedTaskCursor | None = None
        self._recovery_cursor: DispatchCursor | None = None
        self._recovery_cutoff: int | None = None
        self._pending_cursor: TaskCursor | None = None

    @property
    def is_started(self) -> bool:
        return self._loop is not None

    async def start(self) -> None:
        """Start a self-retrying poll loop; a DB outage must not disable scheduling."""
        async with self._poll_lock:
            if self._loop is None:
                self._stopped = False
                self._wake_loop = asyncio.get_running_loop()
                self._loop = asyncio.create_task(self._run(), name="scheduled-task-poller")

    def wake(self) -> None:
        """Claim pending runs now, e.g. once a held event can go out.

        Safe from any thread. A wake runs one pass of :meth:`_claim_pending`, one page of
        pending runs as a poll reads, and nothing else: due tasks, recovery and
        initialization stay on the periodic poll, whose time a wake doesn't move. Passes
        and polls stay serialized, and a wake while one is under way starts one pass
        after it.
        """
        loop = self._wake_loop
        if loop is None or self._stopped:
            return
        with contextlib.suppress(RuntimeError):
            # A closed loop is a stopped server.
            loop.call_soon_threadsafe(self._wake.set)

    async def stop(self) -> None:
        """Stop polling and cancel local startups; unfinished claims remain recoverable."""
        self._stopped = True
        loop = self._loop
        if loop is not None:
            loop.cancel()
            await asyncio.gather(loop, return_exceptions=True)
        startups = list(self._startups.values())
        if self._recovery is not None:
            startups.append(self._recovery)
        for task in startups:
            task.cancel()
        await asyncio.gather(*startups, return_exceptions=True)
        self._startups.clear()
        self._delivering.clear()
        self._loop = None
        self._recovery = None
        self._recovery_cursor = None
        self._recovery_cutoff = None
        self._pending_cursor = None

    async def _run(self) -> None:
        clock = asyncio.get_running_loop()
        next_poll = clock.time()
        while True:
            if clock.time() >= next_poll:
                try:
                    await self.poll_once()
                except Exception:
                    _logger.exception(
                        "Could not check scheduled tasks for work; "
                        "will check again on the next poll",
                        extra=debug_event("scheduled_task_operation_failed", operation="poll"),
                    )
                next_poll = clock.time() + self._next_poll_delay()
                continue
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), next_poll - clock.time())
            if self._wake.is_set():
                self._wake.clear()
                try:
                    await self._claim_pending_once()
                except Exception:
                    _logger.exception(
                        "Could not claim pending runs after a wake; the next poll does",
                        extra=debug_event("scheduled_task_operation_failed", operation="wake"),
                    )

    async def _claim_pending_once(self) -> None:
        """A wake's pass: one page of pending runs, as a poll claims them, under its lock."""
        async with self._poll_lock:
            # Only trigger events wake the scheduler; one queued before they were turned
            # off reads nothing, and the periodic poll carries on as before.
            if self._stopped or not self._dispatching() or not session_triggers.enabled():
                return
            await self._claim_pending()

    def _next_poll_delay(self) -> float:
        """Return the live poll interval, or the configured one if it is unusable."""
        if self._poll_interval is None:
            return self._poll_seconds
        try:
            delay = float(self._poll_interval())
        except Exception:
            _logger.exception(
                "Could not read the poll interval; waiting %s seconds", self._poll_seconds
            )
            return self._poll_seconds
        if not math.isfinite(delay) or delay <= 0:
            _logger.warning(
                "Ignoring poll interval %r, which is not a positive number; waiting %s seconds",
                delay,
                self._poll_seconds,
            )
            return self._poll_seconds
        return delay

    def _failure_backoff_enabled(self) -> bool:
        """Whether a task that keeps failing to start is slowed; a failing check says no."""
        if self._failure_backoff is None:
            return False
        try:
            return bool(self._failure_backoff())
        except Exception:
            _logger.warning(
                "Could not check whether failing automations are slowed; leaving this one as is",
                exc_info=True,
                extra=debug_event(
                    "scheduled_task_operation_failed", operation="failure_backoff_check"
                ),
            )
            return False

    def _dispatching(self) -> bool:
        """Whether polls may read and start work; a failing check turns dispatch off."""
        try:
            return bool(self._dispatch_enabled())
        except Exception:
            _logger.exception(
                "Could not check whether dispatch is enabled; skipping this poll",
                extra=debug_event("scheduled_task_operation_failed", operation="dispatch_check"),
            )
            return False

    async def poll_once(self) -> None:
        """Serialize due-task polling and start recovery in the background if idle."""
        async with self._poll_lock:
            if self._stopped or not self._dispatching():
                return
            if self._trigger_poll_policy is not None:
                try:
                    policy = await asyncio.to_thread(self._trigger_poll_policy)
                except Exception:
                    _logger.warning(
                        "Could not refresh trigger poll policy; using its default", exc_info=True
                    )
                    policy = None
                self._trigger_poll_seconds = (
                    policy if callable(policy) else lambda _task: TRIGGER_POLL_SECONDS
                )
                if self._busy_until is not None:
                    # Writes until the next scan use these delays without reading the policy.
                    self._store.configure_trigger_polling(self.trigger_poll_seconds)
            if self._recovery is None or self._recovery.done():
                self._recovery = asyncio.create_task(
                    self._recover(), name="scheduled-task-recovery"
                )
            try:
                await self._initialize()
            except Exception:
                _logger.exception(
                    "Could not read tasks needing a next run time; retrying next poll",
                    extra=debug_event("scheduled_task_operation_failed", operation="initialize"),
                )
            await self._claim_due()
            await self._claim_pending()

    async def run_now(
        self, task: ScheduledTask, *, authorized_session_id: str | None = None
    ) -> ScheduledTaskRun | None:
        """Record a Run now request for the host's owner to start on its next poll.

        Starting it inside the request would tie the startup to the request's
        context, which request cancellation tears down when the response ends.
        Returns the recorded run, or None if the task was deleted.
        """
        trigger_key = manual_trigger_key(authorized_session_id)
        host_id = occurrence_host_id(task, trigger_key)
        with workspace_scope(task.workspace_id):
            return await asyncio.to_thread(
                self._store.request_manual_run,
                task,
                now=int(self._now()),
                trigger_key=trigger_key,
                host_id=host_id,
            )

    async def _claim_pending(self) -> None:
        """Start Run now requests, retries and queued occurrences on this replica's hosts.

        One page per poll: the cursor persists across polls and wraps at the end, so
        requests owned by other replicas cost each poll at most one page. A queued
        occurrence stays pending while the previous run is going.
        """
        if self._stopped or len(self._startups) >= self._max_startups:
            return
        from omnigent.server.feature_flags import bounded_store_reads_p1_enabled

        next_raw_cursor: TaskCursor | None = None
        if bounded_store_reads_p1_enabled() and hasattr(self._store, "list_pending_runs_page"):
            runs, next_raw_cursor = await asyncio.to_thread(
                self._store.list_pending_runs_page,
                after=self._pending_cursor,
                limit=self._batch_size,
            )
            bounded_page = True
        else:
            runs = await asyncio.to_thread(
                self._store.list_pending_runs, after=self._pending_cursor, limit=self._batch_size
            )
            bounded_page = False
        owned = await self._owned_host_keys(
            [host_ownership_key(run.workspace_id, run.host_id) for run in runs],
            operation="claim",
        )
        # Whether each task's continued session is busy, read once per poll.
        busy: dict[tuple[int, str], bool] = {}
        # Runs this poll already claimed with another, which need no claim of their own.
        grouped: set[tuple[int, str]] = set()
        for run in runs:
            if self._stopped or len(self._startups) >= self._max_startups:
                # Resume here next poll, so no request is skipped.
                return
            self._pending_cursor = (run.workspace_id, run.id)
            try:
                if host_ownership_key(run.workspace_id, run.host_id) not in owned:
                    continue
                # A retry is saved up to a second after it's due: an ordinary one after the run
                # it retries, a deferred one after its backoff. So it starts once due, not early.
                if retry_attempt(run.trigger_key) > 0 and run.scheduled_at > self._now() + 1:
                    continue
                if (
                    self._groups_events
                    and is_event_trigger_key(run.trigger_key)
                    and session_triggers.enabled()
                ):
                    if (run.workspace_id, run.id) in grouped:
                        continue
                    if not await self._event_run_held(run, busy):
                        grouped.update(
                            (follower.workspace_id, follower.id)
                            for follower in await self._start_events(run)
                        )
                    continue
                # With triggers off, or a fire that sends one run's event, an event run
                # is claimed alone, as before; while off, its fire skips it.
                waits, queued_task = False, None
                if is_queued_trigger_key(run.trigger_key):
                    waits, queued_task = await self._queued_run_waits(run)
                if not waits:
                    await self._start_pending(run, queued_task)
            except Exception:
                _logger.exception(
                    "Could not start a requested run %s; will check it again on a later poll",
                    run.id,
                    extra=_run_event("scheduled_task_operation_failed", run, operation="claim"),
                )
        if bounded_page:
            self._pending_cursor = next_raw_cursor
        elif len(runs) < self._batch_size:
            self._pending_cursor = None

    async def _start_pending(
        self, run: ScheduledTaskRun, queued_task: ScheduledTask | None
    ) -> None:
        now = int(self._now())
        with workspace_scope(run.workspace_id):
            claimed = await asyncio.to_thread(
                self._store.claim_pending_run,
                run,
                now=now,
                lease_seconds=self._lease_seconds,
                queued_task=queued_task,
            )
        if claimed is None:
            return
        task, run = claimed
        self._start(task, run)
        _log_event(
            _logger.info,
            "Claimed requested run %s for task %s",
            run.id,
            task.id,
            extra=_claimed_event(task, run, claimed_at=now),
        )

    async def _event_run_held(
        self, run: ScheduledTaskRun, busy: dict[tuple[int, str], bool]
    ) -> bool:
        """Whether an event run waits for the session its automation continues to be free.

        It waits while that session is busy, but at most :data:`EVENT_HOLD_MAX_SECONDS`
        from when it was recorded. Typed into a busy native session, the prompt would
        queue ahead of what its user types next.

        A task starts one group at a time: while one of its groups prepares, until its
        prompt is reported delivered or its startup ends, the rest wait whatever their
        age. The startup is bounded by its lease. After that, the handoff counts as busy
        until the session shows the turn or :data:`EVENT_HANDOFF_SECONDS` pass. The
        5-minute limit lets events past a busy session and the handoff, not past the
        task's own startup.
        """
        key = (run.workspace_id, run.scheduled_task_id)
        delivery = self._delivering.get(key)
        if delivery is not None and delivery.handoff_ends is None:
            return True
        if self._session_busy is None or run.scheduled_at <= self._now() - EVENT_HOLD_MAX_SECONDS:
            return False
        if delivery is not None and self._now() >= (delivery.handoff_ends or 0):
            self._end_handoff(key, delivery)
            delivery = None
        if key not in busy:
            with workspace_scope(run.workspace_id):
                task = await asyncio.to_thread(self._store.get_run_task, run)
                busy[key] = task is not None and await self._session_busy(task)
        if delivery is not None and busy[key]:
            # The session shows the turn: the hold goes on as an ordinary busy one.
            self._end_handoff(key, delivery)
        return busy[key] or delivery is not None

    def _end_handoff(self, key: tuple[int, str], delivery: _Delivery) -> None:
        """Forget *delivery*, unless a newer group's reservation has taken its place."""
        if self._delivering.get(key) is delivery:
            del self._delivering[key]

    async def _start_events(self, run: ScheduledTaskRun) -> list[ScheduledTaskRun]:
        """Claim an event run with its task's other pending events, and start them as one.

        :returns: The runs claimed with it.
        """
        now = int(self._now())
        with workspace_scope(run.workspace_id):
            claimed = await asyncio.to_thread(
                self._store.claim_pending_event_runs,
                run,
                now=now,
                lease_seconds=self._lease_seconds,
                limit=EVENT_GROUP_LIMIT,
            )
        if claimed is None:
            return []
        task, run, followers = claimed
        reservation = None
        if task.session_mode == "continue" and task.session_id is not None:
            # Until the session shows this turn, the task's other events must not go in too.
            reservation = (run.workspace_id, run.scheduled_task_id)
            self._delivering[reservation] = _Delivery(leader=run.id)
        self._start(task, run, followers, reservation=reservation)
        _log_event(
            _logger.info,
            "Claimed event run %s with %d more for task %s",
            run.id,
            len(followers),
            task.id,
            extra=_claimed_event(task, run, claimed_at=now),
        )
        return followers

    async def _initialize(self) -> None:
        tasks = await asyncio.to_thread(
            self._store.list_uninitialized_tasks,
            after=self._initialization_cursor,
            limit=self._batch_size,
        )
        for task in tasks:
            self._initialization_cursor = (task.workspace_id, task.id)
            try:
                if not await self._validate_schedule(task):
                    continue
                next_run = await self._next_occurrence(task, int(self._now()))
                with workspace_scope(task.workspace_id):
                    if next_run is None:
                        await asyncio.to_thread(self._store.complete_schedule, task)
                    else:
                        await asyncio.to_thread(self._store.initialize_next_run_at, task, next_run)
            except Exception:
                _logger.exception(
                    "Could not initialize the next run time for task %s; "
                    "will check it again on a later scan",
                    task.id,
                    extra=debug_event(
                        "scheduled_task_operation_failed",
                        operation="initialize",
                        task_id=task.id,
                        task_workspace_id=task.workspace_id,
                    ),
                )
        if len(tasks) < self._batch_size:
            self._initialization_cursor = None

    async def _next_occurrence(self, task: ScheduledTask, now: int) -> int | None:
        """The saved schedule's next occurrence, or sooner for a trigger the server can check.

        A trigger uses the live poll delay (default ``TRIGGER_POLL_SECONDS``), never past
        its saved schedule's next occurrence, so ``COUNT`` or ``UNTIL`` still ends it.
        """
        occurrence = await asyncio.to_thread(next_scheduled_time, task, now)
        if occurrence is not None and self._busy_until is not None and is_trigger_automation(task):
            delay = await asyncio.to_thread(self.trigger_poll_seconds, task)
            return min(occurrence, now + delay)
        return occurrence

    async def _skip_busy_occurrence(self, task: ScheduledTask, *, now: int, next_run: int) -> bool:
        """Move a busy trigger automation's due poll to its next check, recording no run.

        The next check is no later than *next_run*, the schedule's next occurrence. Returns
        True when this occurrence must not be claimed. A failed busy check returns False, so
        the occurrence is sent as it would be without skipping.
        """
        if self._busy_until is None or not is_trigger_automation(task):
            return False
        assert task.next_run_at is not None
        try:
            recheck_s = await asyncio.to_thread(self.trigger_poll_seconds, task)
            with workspace_scope(task.workspace_id):
                until = await self._busy_until(task, now, recheck_s)
        except Exception:
            _logger.exception(
                "Could not check whether task %s's session is busy; sending its prompt", task.id
            )
            return False
        if until is None or until <= now:
            return False
        until = min(until, next_run)
        with workspace_scope(task.workspace_id):
            advanced = await asyncio.to_thread(
                self._store.skip_scheduled_occurrence, task, now=now, next_run_at=until
            )
        _log_event(
            _logger.info,
            "Skipped occurrence %s of task %s: its session is still busy",
            task.next_run_at,
            task.id,
            extra=debug_event(
                "scheduled_run_skipped_busy",
                task_id=task.id,
                task_workspace_id=task.workspace_id,
                scheduled_at=task.next_run_at,
                trigger_key=scheduled_trigger_key(task.next_run_at),
                target=task.execution_target,
                next_check_at=until,
                advanced=advanced,
            ),
        )
        # A task that changed since it was listed is re-read on the next poll.
        return True

    async def _defer_overlapping_occurrence(
        self, task: ScheduledTask, *, now: int, next_run: int | None, host_id: str | None
    ) -> Literal["deferred", "idle", "unchecked"]:
        """Skip or queue a due occurrence while the automation's previous run is going.

        Asked only for an automation whose ``overlap_mode`` is ``skip`` or ``queue``;
        trigger automations have their own busy check. A ``queue`` task with an
        occurrence already queued defers this one too, so the queued one starts first.
        ``deferred`` means this occurrence must not be claimed, and ``idle`` that nothing
        was going, which its claim checks again. Any other task, a ``skip`` task's last
        occurrence, and a failed check, is ``unchecked``: the occurrence starts.
        """
        if (
            task.overlap_mode not in ("skip", "queue")
            or task.kind != "automation"
            or is_trigger_automation(task)
        ):
            return "unchecked"
        queues = task.overlap_mode == "queue"
        if next_run is None and not queues:
            # Skipping the last occurrence would complete the task without running it.
            return "unchecked"
        assert task.next_run_at is not None
        try:
            going: str | None = None
            if queues:
                with workspace_scope(task.workspace_id):
                    if await asyncio.to_thread(self._store.has_queued_run, task):
                        going = "queued"
            going = going or await self._previous_run_going(task, now)
        except Exception:
            _logger.exception(
                "Could not check whether task %s's previous run is still going; starting "
                "this occurrence",
                task.id,
            )
            return "unchecked"
        if going is None:
            return "idle"
        with workspace_scope(task.workspace_id):
            if queues:
                run = await asyncio.to_thread(
                    self._store.queue_overlapping_occurrence,
                    task,
                    now=now,
                    next_run_at=next_run,
                    host_id=host_id,
                )
            else:
                assert next_run is not None
                run = await asyncio.to_thread(
                    self._store.skip_overlapping_occurrence,
                    task,
                    now=now,
                    next_run_at=next_run,
                    host_id=host_id,
                    # A run can end before the skip is written, so the write checks it again.
                    running_since=now - STALE_RUN_MAX_AGE_SECONDS if going == "run" else None,
                )
        if run is None:
            # The task changed, its run just ended or only stale runs were in the way; the
            # next poll decides again.
            return "deferred"
        queued = run.status == "scheduled"
        _log_event(
            _logger.info,
            "%s occurrence %s of task %s: %s",
            "Queued" if queued else "Skipped",
            task.next_run_at,
            task.id,
            "another occurrence is already queued"
            if run.error_code == "queue_full"
            else "its previous run is still going",
            extra=debug_event(
                "scheduled_run_queued" if queued else "scheduled_run_skipped_overlap",
                task_id=task.id,
                task_workspace_id=task.workspace_id,
                scheduled_at=task.next_run_at,
                trigger_key=scheduled_trigger_key(task.next_run_at),
                target=task.execution_target,
                run_id=run.id,
                error_code=run.error_code,
            ),
        )
        return "deferred"

    async def _skip_occurrence_awaiting_answer(
        self, task: ScheduledTask, *, now: int, next_run: int | None, host_id: str | None
    ) -> bool:
        """Skip a due occurrence whose continued session waits on an approval or a question.

        Asked only for a non-trigger automation that continues a session under ``allow``.
        Nothing in the session runs until a person answers, so the occurrence is recorded as
        ``skipped`` with ``session_awaiting_answer`` rather than delivered behind the wait.
        A schedule's last occurrence always starts, as under ``skip``, and a failed check
        starts the occurrence. Returns True when this occurrence must not be claimed.
        """
        if (
            self._session_awaits_answer is None
            or task.overlap_mode != "allow"
            or task.kind != "automation"
            or task.session_mode != "continue"
            or task.session_id is None
            or is_trigger_automation(task)
            or next_run is None
        ):
            return False
        assert task.next_run_at is not None
        try:
            with workspace_scope(task.workspace_id):
                awaiting = await self._session_awaits_answer(task)
        except Exception:
            _logger.exception(
                "Could not check whether task %s's session is waiting for an answer; "
                "starting this occurrence",
                task.id,
            )
            return False
        if not awaiting:
            return False
        with workspace_scope(task.workspace_id):
            run = await asyncio.to_thread(
                self._store.skip_overlapping_occurrence,
                task,
                now=now,
                next_run_at=next_run,
                host_id=host_id,
                running_since=None,
                error_code="session_awaiting_answer",
            )
        if run is None:
            # The task changed since it was listed; the next poll decides again.
            return True
        _log_event(
            _logger.info,
            "Skipped occurrence %s of task %s: its session is waiting for an answer",
            task.next_run_at,
            task.id,
            extra=debug_event(
                "scheduled_run_skipped_awaiting_answer",
                task_id=task.id,
                task_workspace_id=task.workspace_id,
                scheduled_at=task.next_run_at,
                trigger_key=scheduled_trigger_key(task.next_run_at),
                target=task.execution_target,
                run_id=run.id,
                error_code=run.error_code,
            ),
        )
        return True

    async def _previous_run_going(
        self, task: ScheduledTask, now: int
    ) -> Literal["run", "session"] | None:
        """What keeps the task's previous run going: a run of it, or the session it continues."""
        with workspace_scope(task.workspace_id):
            if await asyncio.to_thread(
                self._store.has_unfinished_run,
                task.id,
                running_since=now - STALE_RUN_MAX_AGE_SECONDS,
            ):
                return "run"
            if self._session_busy is not None and await self._session_busy(task):
                return "session"
        return None

    async def _queued_run_waits(self, run: ScheduledTaskRun) -> tuple[bool, ScheduledTask | None]:
        """Whether a queued occurrence stays queued, and the task that decision was made on.

        It waits while its task still queues and the previous run is going. A paused or
        deleted task's queued run doesn't wait: the claim records it as skipped. One
        whose task now allows overlap starts; a task moved to ``skip`` has none left,
        since that edit skips it. A failed check starts it, as for an occurrence that
        comes due.
        """
        with workspace_scope(run.workspace_id):
            task = await asyncio.to_thread(self._store.get_run_task, run)
        if (
            task is None
            or task.state not in ("active", "completed")
            or task.overlap_mode != "queue"
        ):
            return False, task
        try:
            return await self._previous_run_going(task, int(self._now())) is not None, task
        except Exception:
            _logger.exception(
                "Could not check whether queued run %s can start; starting it", run.id
            )
            return False, task

    async def _validate_schedule(self, task: ScheduledTask) -> bool:
        try:
            if task.kind == "timer":
                # A timer keeps its own whole-second interval, not an automation's minimum.
                timer_interval(task.rrule)
            elif task.rrule not in self._valid_rules:
                await asyncio.to_thread(
                    validate_rrule,
                    task.rrule,
                    # COUNT counts from creation here, so a one-time rule fires once.
                    allow_single_fire=True,
                )
                self._valid_rules[task.rrule] = None
        except RRuleSearchError:
            raise
        except RRuleValidationError:
            with workspace_scope(task.workspace_id):
                paused = await asyncio.to_thread(self._store.pause_invalid_schedule, task)
            if paused:
                _logger.warning("Paused task %s with an invalid schedule", task.id, exc_info=True)
            return False
        return True

    async def _recover(self) -> None:
        try:
            await self._reconcile()
        except Exception:
            _logger.exception(
                "Could not check runs with expired startup leases; "
                "recovery will try again on the next poll",
                extra=debug_event("scheduled_task_operation_failed", operation="recovery"),
            )
        try:
            self._cleanup_cursor = await asyncio.to_thread(
                self._store.purge_deleted_tasks,
                after=self._cleanup_cursor,
                limit=self._batch_size,
                **({"on_purged": self._on_purge} if self._on_purge is not None else {}),
            )
        except Exception:
            _logger.exception(
                "Could not finish deleted-task cleanup; retrying next poll",
                extra=debug_event("scheduled_task_operation_failed", operation="cleanup"),
            )

    async def _reconcile(self) -> None:
        # Keep the cutoff fixed until the scan wraps so new expirations cannot
        # indefinitely postpone retrying uncertain outcomes from earlier pages.
        if self._recovery_cutoff is None:
            self._recovery_cutoff = int(self._now())
        runs = await asyncio.to_thread(
            self._store.list_expired_starting_runs,
            self._recovery_cutoff,
            after=self._recovery_cursor,
            limit=self._batch_size,
        )
        owned = await self._owned_host_keys(
            [host_ownership_key(run.workspace_id, run.host_id) for run in runs],
            operation="recovery",
            timeout=self._recovery_seconds,
        )
        for run in runs:
            assert run.lease_expires_at is not None
            self._recovery_cursor = (run.lease_expires_at, run.workspace_id, run.id)
            transition: asyncio.Future[ScheduledTaskRun | None] | None = None
            try:
                async with asyncio.timeout(self._recovery_seconds):
                    if host_ownership_key(run.workspace_id, run.host_id) in owned:
                        local = self._startups.get((run.workspace_id, run.id))
                        if local is not None:
                            local.cancel()
                            await asyncio.gather(local, return_exceptions=True)
                        with (
                            workspace_scope(run.workspace_id),
                            log_attributes_scope(**_run_attributes(run)),
                            current_session_id_scope(run.conversation_id),
                        ):
                            status = await self._on_expired(run)
                            if status is None:
                                _log_event(
                                    _logger.info,
                                    "Recovery could not yet determine the outcome of run %s",
                                    run.id,
                                    extra=_run_event(
                                        "scheduled_run_recovered", run, outcome="uncertain"
                                    ),
                                )
                            else:
                                if status not in _RECOVERY_RESULTS:
                                    raise ValueError(
                                        f"Invalid recovery result {status!r}. "
                                        "Expected 'running', 'succeeded', 'failed', 'unsent', "
                                        "or None to check again later."
                                    )
                                unsent = status == "unsent"
                                status = "failed" if unsent else status
                                transition = asyncio.ensure_future(
                                    asyncio.to_thread(
                                        self._store.transition_starting_run,
                                        run,
                                        now=self._now,
                                        status=status,
                                        expired=True,
                                        error="Run startup did not complete before its lease "
                                        "expired; recovery marked the run as failed."
                                        if status == "failed"
                                        else None,
                                        error_code="startup_expired"
                                        if status == "failed"
                                        else None,
                                        retryable=unsent,
                                    )
                                )
                                # Logged on completion, even if this sweep times out first.
                                transition.add_done_callback(
                                    lambda done, run=run, status=status: _log_safely(
                                        lambda: _log_recovery_result(run, status, done)
                                    )
                                )
                                await asyncio.shield(transition)
            except TimeoutError:
                _log_event(
                    _logger.warning,
                    "Recovery timed out for run %s; an in-flight database update may "
                    "still complete. If the run remains starting, a later sweep "
                    "will check it again",
                    run.id,
                    extra=_run_event("scheduled_run_recovered", run, outcome="timeout"),
                )
                if transition is not None:
                    self._report_late_recovery_failure(run, transition)
            except asyncio.CancelledError:
                # Stopping cancels the sweep; the shielded update may still fail later.
                if transition is not None:
                    self._report_late_recovery_failure(run, transition)
                raise
            except Exception:
                _logger.exception(
                    "Could not finish recovery for run %s after its startup lease expired; "
                    "will check the run again on a later poll",
                    run.id,
                    extra=_run_event("scheduled_run_recovered", run, outcome="error"),
                )
        if len(runs) < self._batch_size:
            self._recovery_cursor = None
            self._recovery_cutoff = None

    @staticmethod
    def _report_late_recovery_failure(
        run: ScheduledTaskRun, transition: asyncio.Future[ScheduledTaskRun | None]
    ) -> None:
        # Nothing awaits the update any more, so its failure is logged here.
        transition.add_done_callback(
            lambda done: _log_safely(lambda: _log_late_recovery_failure(run, done))
        )

    def trigger_poll_seconds(self, task: ScheduledTask) -> int:
        """Seconds until a trigger automation's next check, from the latest scan's policy.

        A delay that raises, or is not a positive whole number of seconds, is
        ``TRIGGER_POLL_SECONDS``: zero or less would leave the trigger overdue at every poll.
        """
        try:
            seconds = self._trigger_poll_seconds(task)
        except Exception:
            _logger.warning(
                "Could not read the trigger poll delay of task %s; using its default",
                task.id,
                exc_info=True,
            )
            return TRIGGER_POLL_SECONDS
        if isinstance(seconds, int) and not isinstance(seconds, bool) and seconds > 0:
            return seconds
        _logger.warning(
            "Ignoring trigger poll delay %r of task %s, which is not a positive whole number",
            seconds,
            task.id,
        )
        return TRIGGER_POLL_SECONDS

    def _fire_stagger_seconds(self) -> float:
        """Return the live fire-stagger window, or 0 if there is none or it is unusable."""
        if self._fire_stagger is None:
            return 0
        try:
            window = float(self._fire_stagger())
        except Exception:
            _logger.exception("Could not read the fire stagger; claiming without one")
            return 0
        return window if math.isfinite(window) and window > 0 else 0

    @staticmethod
    def _staggered(task: ScheduledTask) -> bool:
        """Whether a task's starts are staggered: only a scheduled automation's are.

        A reminder or session timer was asked for at one moment, and a trigger
        automation's next check is a poll the scheduler sets itself, so none of
        them is aligned to a shared minute.
        """
        return task.kind == "automation" and not is_trigger_automation(task)

    @staticmethod
    def _stagger_ready_at(
        task: ScheduledTask, *, next_run: int | None, stagger_seconds: float
    ) -> int:
        """When a due occurrence may be claimed: its time plus a deterministic stagger offset.

        Only a task ``_staggered`` accepts is delayed. The window is clamped to
        half the gap to the following occurrence, so a short-interval task is
        never staggered past its next run. The offset moves only the claim,
        never the occurrence's recorded time.
        """
        assert task.next_run_at is not None
        if stagger_seconds <= 0 or not PersistentTaskScheduler._staggered(task):
            return task.next_run_at
        window = stagger_seconds
        if next_run is not None:
            window = min(window, (next_run - task.next_run_at) // 2)
        return task.next_run_at + fire_offset_seconds(task.id, window)

    def _deferred_by_stagger(
        self, task: ScheduledTask, *, now: int, stagger_seconds: float
    ) -> bool:
        """Whether an earlier poll already found this occurrence's stagger offset still ahead.

        A deferred occurrence stays due for its whole window, so this keeps later
        polls from validating it, checking its ownership and searching its
        schedule again before it can be claimed. An edit can make the task one
        that is never staggered without moving its occurrence, so the task as it
        is read now decides, not the deferral remembered for it.
        """
        deferred = self._stagger_deferred.get((task.workspace_id, task.id))
        return (
            deferred is not None
            and deferred[:2] == (task.next_run_at, stagger_seconds)
            and now < deferred[2]
            and self._staggered(task)
        )

    async def _claim_due(self) -> None:
        cutoff = int(self._now())
        stagger_seconds = self._fire_stagger_seconds()
        cursor: DispatchCursor | None = None
        while not self._stopped and len(self._startups) < self._max_startups:
            tasks = await asyncio.to_thread(
                self._store.list_due_tasks, cutoff, after=cursor, limit=self._batch_size
            )
            if not tasks:
                return
            assert tasks[-1].next_run_at is not None
            cursor = (tasks[-1].next_run_at, tasks[-1].workspace_id, tasks[-1].id)
            candidates: list[tuple[ScheduledTask, str | None]] = []
            for task in tasks:
                if self._stopped:
                    return
                assert task.next_run_at is not None
                if self._deferred_by_stagger(task, now=cutoff, stagger_seconds=stagger_seconds):
                    continue
                try:
                    if await self._validate_schedule(task):
                        host_id = occurrence_host_id(task, scheduled_trigger_key(task.next_run_at))
                        candidates.append((task, host_id))
                except Exception:
                    _logger.exception(
                        _CLAIM_FAILURE_MESSAGE, task.id, extra=_claim_failure_event(task)
                    )
            owned = await self._owned_host_keys(
                [host_ownership_key(task.workspace_id, host_id) for task, host_id in candidates],
                operation="claim",
            )
            for task, host_id in candidates:
                if host_ownership_key(task.workspace_id, host_id) not in owned:
                    continue
                assert task.next_run_at is not None
                observation_key = (task.workspace_id, task.id)
                if self._last_observed_due.get(observation_key) != task.next_run_at:
                    self._last_observed_due[observation_key] = task.next_run_at
                    _log_event(
                        _logger.info,
                        "Observed due occurrence %s of task %s",
                        task.next_run_at,
                        task.id,
                        extra=debug_event(
                            "scheduled_run_occurrence_observed",
                            task_id=task.id,
                            task_workspace_id=task.workspace_id,
                            scheduled_at=task.next_run_at,
                            trigger_key=scheduled_trigger_key(task.next_run_at),
                            target=task.execution_target,
                            observed_at=cutoff,
                            rrule=task.rrule,
                            timezone=task.timezone,
                            schedule_anchor=task.created_at,
                        ),
                    )
            for task, host_id in candidates:
                if self._stopped or len(self._startups) >= self._max_startups:
                    return
                if host_ownership_key(task.workspace_id, host_id) not in owned:
                    continue
                assert task.next_run_at is not None
                try:
                    now = int(self._now())
                    next_run = await self._next_occurrence(task, now)
                    if self._stopped:
                        return
                    if task.trigger_config is not None and next_run is not None:
                        # An event-triggered task's rule is for servers that can't read its
                        # trigger; this one runs it on events only.
                        with workspace_scope(task.workspace_id):
                            await asyncio.to_thread(
                                self._store.skip_scheduled_occurrence,
                                task,
                                now=now,
                                next_run_at=next_run,
                            )
                        continue
                    ready_at = self._stagger_ready_at(
                        task, next_run=next_run, stagger_seconds=stagger_seconds
                    )
                    if now < ready_at:
                        # Its stagger offset has not elapsed; a later poll claims it.
                        self._stagger_deferred[(task.workspace_id, task.id)] = (
                            task.next_run_at,
                            stagger_seconds,
                            ready_at,
                        )
                        continue
                    _log_event(
                        _logger.info,
                        "Attempting occurrence %s of task %s",
                        task.next_run_at,
                        task.id,
                        extra=debug_event(
                            "scheduled_run_claim_attempted",
                            task_id=task.id,
                            task_workspace_id=task.workspace_id,
                            scheduled_at=task.next_run_at,
                            trigger_key=scheduled_trigger_key(task.next_run_at),
                            target=task.execution_target,
                        ),
                    )
                    # A skip only defers a poll, so the last occurrence of a schedule that ends
                    # is always sent.
                    if next_run is not None and await self._skip_busy_occurrence(
                        task, now=now, next_run=next_run
                    ):
                        continue
                    if await self._skip_occurrence_awaiting_answer(
                        task, now=now, next_run=next_run, host_id=host_id
                    ):
                        continue
                    overlap = await self._defer_overlapping_occurrence(
                        task, now=now, next_run=next_run, host_id=host_id
                    )
                    if overlap == "deferred":
                        continue
                    # A run can start after the check, such as a retry another replica
                    # claims, so the claim checks again. Only then is the store asked to.
                    recheck = (
                        {"running_since": now - STALE_RUN_MAX_AGE_SECONDS}
                        if overlap == "idle"
                        else {}
                    )
                    with workspace_scope(task.workspace_id):
                        run = await asyncio.to_thread(
                            self._store.claim_scheduled_run,
                            task,
                            now=now,
                            next_run_at=next_run,
                            host_id=host_id,
                            lease_seconds=self._lease_seconds,
                            **recheck,
                        )
                    if run is None:
                        _log_event(
                            _logger.info,
                            "Skipped occurrence %s of task %s: it was already claimed, "
                            "the task changed after it was listed, or its claim could not "
                            "confirm that no run of it is going",
                            task.next_run_at,
                            task.id,
                            extra=debug_event(
                                "scheduled_run_claim_skipped",
                                task_id=task.id,
                                task_workspace_id=task.workspace_id,
                                scheduled_at=task.next_run_at,
                                trigger_key=scheduled_trigger_key(task.next_run_at),
                                target=task.execution_target,
                            ),
                        )
                    else:
                        self._start(task, run)
                        _log_event(
                            _logger.info,
                            "Claimed scheduled run %s for task %s",
                            run.id,
                            task.id,
                            extra=_claimed_event(task, run, claimed_at=now),
                        )
                except Exception:
                    _logger.exception(
                        _CLAIM_FAILURE_MESSAGE, task.id, extra=_claim_failure_event(task)
                    )

    def _start(
        self,
        task: ScheduledTask,
        run: ScheduledTaskRun,
        followers: Sequence[ScheduledTaskRun] = (),
        *,
        reservation: tuple[int, str] | None = None,
    ) -> None:
        """Start a claimed run, with any claimed with it; once stopping, leave it for recovery.

        Callers log the claim afterwards, so a failing log cannot keep the run
        from starting.
        """
        if self._stopped:
            if reservation is not None:
                self._release(reservation, run.id)
            return
        key = (run.workspace_id, run.id)
        startup = asyncio.create_task(self._execute(task, run, followers, reservation=reservation))
        self._startups[key] = startup
        startup.add_done_callback(lambda _, key=key: self._startups.pop(key, None))

    async def _owned_host_keys(
        self, keys: list[str], *, operation: str, timeout: float | None = None
    ) -> set[str]:
        """Ask once per page which keys this replica owns; on failure, own none of them."""
        requested = set(keys)
        if not requested:
            return set()
        try:
            async with asyncio.timeout(timeout):
                return set(await self._owned_hosts(sorted(requested))) & requested
        except Exception:
            _logger.exception(
                "Could not check which of %d hosts this server owns; "
                "will check them again on a later poll",
                len(requested),
                extra=debug_event("scheduled_task_operation_failed", operation=operation),
            )
            return set()

    async def _execute(
        self,
        task: ScheduledTask,
        run: ScheduledTaskRun,
        followers: Sequence[ScheduledTaskRun] = (),
        *,
        reservation: tuple[int, str] | None = None,
    ) -> None:
        delivered = False
        # The reservation this startup owns, claimed through its first leader.
        leader = run.id

        def on_delivered(at: float) -> None:
            nonlocal delivered
            delivered = True
            delivery = self._delivering.get(reservation) if reservation is not None else None
            if (
                delivery is not None
                and delivery.leader == leader
                and delivery.handoff_ends is None
            ):
                # The handoff runs from when the prompt went in, not from the write.
                delivery.handoff_ends = at + EVENT_HANDOFF_SECONDS

        lease = StartupLease(
            self._store,
            run,
            now=self._now,
            lease_seconds=self._lease_seconds,
            target=task.execution_target,
            followers=followers,
            on_delivered=on_delivered if reservation is not None else None,
            # A proactive task is hidden from its owner, who could not resume it.
            failure_backoff=None if is_proactive_task(task) else self._failure_backoff_enabled,
        )
        # Logged only if startup ends without a final status from the executor.
        outcome = "unfinished"
        with (
            workspace_scope(run.workspace_id),
            scheduled_run_scope(run_log_context(task, run)),
        ):
            fire = asyncio.create_task(self._fire(task, lease))
            heartbeat = asyncio.create_task(self._heartbeat(lease))
            try:
                done, _ = await asyncio.wait(
                    {fire, heartbeat}, return_when=asyncio.FIRST_COMPLETED
                )
                for finished in done:
                    finished.result()
                if heartbeat in done:
                    await fire
            except StartupLeaseLost:
                outcome = "lease_lost"
                _logger.warning(
                    "Startup lease lost for run %s (status=%s); stopping local startup work",
                    run.id,
                    lease.run.status,
                )
            except asyncio.CancelledError:
                outcome = "cancelled"
                raise
            except Exception:
                outcome = "interrupted"
                # Recovery inspects runs still marked starting after lease expiry.
                _logger.exception(
                    "Startup interrupted for run %s (status=%s); "
                    "stopping local startup work and lease renewals",
                    run.id,
                    lease.run.status,
                )
            finally:
                fire.cancel()
                heartbeat.cancel()
                await asyncio.gather(fire, heartbeat, return_exceptions=True)
                if reservation is not None:
                    self._end_delivery(reservation, leader, lease.run, delivered=delivered)

                def log_unfinished() -> None:
                    if lease.run.status == "starting":
                        _logger.info(
                            "Scheduled run %s startup ended without a result (%s); "
                            "recovery will check it after its lease expires",
                            lease.run.id,
                            outcome,
                            extra=_run_event(
                                "scheduled_run_startup_ended",
                                lease.run,
                                target=task.execution_target,
                                outcome=outcome,
                            ),
                        )

                # A cancelled finish can still commit; log only if it did not.
                lease._when_writes_settle(log_unfinished)

    def _end_delivery(
        self,
        reservation: tuple[int, str],
        leader: str,
        run: ScheduledTaskRun,
        *,
        delivered: bool,
    ) -> None:
        """End a group's startup, whose prompt may have gone in, on its own reservation.

        A prompt the executor reported delivered started its handoff then, which this
        leaves as it is: running out at :data:`EVENT_HANDOFF_SECONDS` after delivery, or
        already ended by the session showing the turn. A startup whose dispatch began
        without that report may have delivered anyway: the session may have taken the
        prompt before the send timed out or the lease was lost. Its handoff starts now.
        Only a startup that never began dispatch is known to have sent nothing, and
        releases at once. A reservation a newer group holds is left alone.
        """
        delivery = self._delivering.get(reservation)
        if delivered or delivery is None or delivery.leader != leader:
            return
        if run.status in ("succeeded", "running") or run.prompt_dispatch != "not_started":
            delivery.handoff_ends = self._now() + EVENT_HANDOFF_SECONDS
        else:
            del self._delivering[reservation]

    def _release(self, reservation: tuple[int, str], leader: str) -> None:
        """Drop the reservation *leader*'s group holds, if it still holds it."""
        delivery = self._delivering.get(reservation)
        if delivery is not None and delivery.leader == leader:
            del self._delivering[reservation]

    async def _fire(self, task: ScheduledTask, lease: StartupLease) -> None:
        await lease.check()
        await self._on_fire(task, lease)
        if lease.run.status == "starting":
            _logger.warning(
                "on_fire returned while run %s still has status 'starting'; "
                "no final startup outcome was recorded. "
                "This run remains available for recovery after its lease expires",
                lease.run.id,
            )

    async def _heartbeat(self, lease: StartupLease) -> None:
        while lease.run.status == "starting":
            remaining = (lease.run.lease_expires_at or 0) - self._now()
            await asyncio.sleep(max(0, min(self._renewal_seconds, remaining)))
            if lease.run.status != "starting":
                return
            try:
                remaining = (lease.run.lease_expires_at or 0) - self._now()
                if remaining <= 0:
                    raise StartupLeaseLost(f"Startup lease expired for run {lease.run.id}")
                async with asyncio.timeout(remaining):
                    await lease.check()
            except StartupLeaseLost:
                # Finish may have won the lock while this heartbeat was waiting.
                if lease.run.status != "starting":
                    return
                raise
            except Exception as exc:
                if lease.run.status != "starting":
                    return
                if (lease.run.lease_expires_at or 0) <= self._now():
                    raise StartupLeaseLost(
                        f"Startup lease expired for run {lease.run.id} while renewal was failing"
                    ) from exc
                _log_event(
                    _logger.warning,
                    "Could not renew the startup lease for run %s; retrying while its "
                    "last confirmed lease remains valid",
                    lease.run.id,
                    exc_info=True,
                    extra=_run_event(
                        "scheduled_task_operation_failed", lease.run, operation="lease_renewal"
                    ),
                )
