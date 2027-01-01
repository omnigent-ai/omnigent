"""Persistence contract for the database scheduler and its fire executor."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Protocol, runtime_checkable

from omnigent.entities import ScheduledTask, ScheduledTaskRun

# Ordered exactly like the due-task and expired-startup indexes.
DispatchCursor = tuple[int, int, str]
TaskCursor = tuple[int, str]
# Resume both the task scan and an unfinished page scan within that task.
DeletedTaskCursor = tuple[int, str, tuple[int, str] | None]


@runtime_checkable
class ScheduledTaskDispatchStore(Protocol):
    """Global discovery/reset; per-task mutations require the row's workspace scope."""

    def configure_dispatch(self, enabled: bool) -> None:
        """Select persisted cursor maintenance before serving requests."""
        ...

    def configure_trigger_polling(
        self,
        seconds: int | Callable[[ScheduledTask], int] | None,
    ) -> None:
        """Set how soon a saved trigger automation first polls; ``None`` keeps its schedule."""
        ...

    def check_dispatch_support(self) -> None:
        """Raise if the backend cannot provide atomic multi-statement claims."""
        ...

    def reset_dispatch_cursors(self) -> None:
        """Clear all persisted cursors and skip pending runs before starting legacy timers."""
        ...

    def list_uninitialized_tasks(
        self, *, after: TaskCursor | None = None, limit: int = 100
    ) -> list[ScheduledTask]: ...

    def purge_deleted_tasks(
        self,
        *,
        after: DeletedTaskCursor | None = None,
        limit: int = 100,
        on_purged: Callable[[ScheduledTask], None] | None = None,
    ) -> DeletedTaskCursor | None:
        """Clean bounded run pages, returning progress within and across deleted tasks."""
        ...

    def initialize_next_run_at(self, task: ScheduledTask, next_run_at: int) -> bool:
        """Initialize a legacy NULL schedule only if the task is still unchanged."""
        ...

    def pause_invalid_schedule(self, task: ScheduledTask) -> bool:
        """Pause only if the active task still matches the rejected snapshot.

        Skips the task's waiting retry, queued occurrence and Run now requests, as
        ``update`` does when it pauses a task, including its ``CONFLICT`` when more
        Run now requests are waiting, or keep arriving, than one pause can cancel.
        """
        ...

    def complete_schedule(self, task: ScheduledTask) -> bool:
        """Mark an active schedule with no remaining occurrence completed, if unchanged."""
        ...

    def list_due_tasks(
        self, now: int, *, after: DispatchCursor | None = None, limit: int = 100
    ) -> list[ScheduledTask]: ...

    def claim_scheduled_run(
        self,
        task: ScheduledTask,
        *,
        now: int,
        next_run_at: int | None,
        host_id: str | None,
        lease_seconds: int,
        running_since: int | None = None,
    ) -> ScheduledTaskRun | None:
        """Advance an unchanged task and insert its unique starting run atomically.

        A ``None`` next run marks the task completed.

        An already-recorded occurrence advances the cursor but returns None,
        as does a changed task. Neither case starts another run. A retry of an
        earlier run that has not started is recorded as ``skipped``
        (``retry_superseded``).

        With *running_since*, for a task whose overlap check found no run going,
        the claim asks :meth:`has_unfinished_run` again under the task lock. If a
        run has started since, such as a retry another replica claimed, or only
        stale runs it cannot read past are in the way, which it fails, this
        returns None and leaves the occurrence due for the next poll to decide.

        A timer runs one firing at a time: while its previous run is unfinished, this
        returns None and changes nothing. Otherwise it first deletes the timer's
        finished runs, so a timer keeps only its newest one. When that run was handed
        back (``timer_host_moved``), or was an identity deferral of the firing after one
        (``owner_identity_unavailable_after_move``), the claimed run has
        ``follows_hand_back`` set.
        """
        ...

    def skip_scheduled_occurrence(
        self, task: ScheduledTask, *, now: int, next_run_at: int
    ) -> bool:
        """Advance an unchanged task past its due occurrence without recording a run.

        Returns False, changing nothing, if the task changed since it was listed.
        """
        ...

    def has_unfinished_run(self, scheduled_task_id: str, *, running_since: int) -> bool:
        """Whether a run of the task is ``starting``, ``running``, or a waiting Run now request.

        Asked before a due or queued occurrence of a task whose ``overlap_mode``
        isn't ``allow``. A ``running`` run that fired at or before *running_since*
        (or, with no fire time, was scheduled then) is stale and doesn't count, and
        neither does a retry that has not started or a queued occurrence. The read
        is bounded, so a full page of stale ``running`` runs could hide a newer one.
        This fails that page, as the stale-run backstop would, and answers True
        until a later call can tell.
        """
        ...

    def skip_overlapping_occurrence(
        self,
        task: ScheduledTask,
        *,
        now: int,
        next_run_at: int,
        host_id: str | None,
        running_since: int | None,
        error_code: str = "previous_run_active",
    ) -> ScheduledTaskRun | None:
        """Advance an unchanged task past its due occurrence, recording it as ``skipped``.

        For a task whose ``overlap_mode`` is ``skip`` while its previous run is still
        going: the run gets ``error_code`` ``previous_run_active``, or *error_code* when
        another reason to skip applies, and a retry still waiting is superseded as a
        claim would. With *running_since*, the write first checks again, under the task
        lock, that :meth:`has_unfinished_run` still holds. It records nothing if that run
        ended meanwhile, or if only stale runs it cannot read past are in the way, which
        it fails. Pass ``None`` when the session the task continues is what is busy.
        Returns None then, and if the task changed since it was listed; an occurrence
        that already has a run only advances.
        """
        ...

    def queue_overlapping_occurrence(
        self, task: ScheduledTask, *, now: int, next_run_at: int | None, host_id: str | None
    ) -> ScheduledTaskRun | None:
        """Advance an unchanged task past its due occurrence, queuing it behind the previous run.

        For a task whose ``overlap_mode`` is ``queue`` while its previous run is still
        going: the occurrence is recorded as a pending ``scheduled`` run under its
        schedule key, which the scheduler claims once the previous run is no longer
        going. If the task already has one queued, the occurrence is recorded as
        ``skipped`` (``queue_full``) instead. ``next_run_at=None`` completes the
        task: its last occurrence is queued or skipped the same way, and a queued
        run still starts afterwards. Returns None if the task changed since it was
        listed; an occurrence that already has a run only advances.
        """
        ...

    def has_queued_run(self, task: ScheduledTask) -> bool:
        """Whether an occurrence of *task* is queued behind its previous run."""
        ...

    def get_run_task(self, run: ScheduledTaskRun) -> ScheduledTask | None:
        """The task *run* belongs to, or ``None`` once it is deleted."""
        ...

    def request_manual_run(
        self, task: ScheduledTask, *, now: int, trigger_key: str, host_id: str | None
    ) -> ScheduledTaskRun | None:
        """Record a Run now request as a pending ``scheduled`` run, for any undeleted task.

        Returns None if the task no longer exists or was deleted.
        """
        ...

    def list_pending_runs(
        self, *, after: TaskCursor | None = None, limit: int = 100
    ) -> list[ScheduledTaskRun]:
        """Pending runs across workspaces, keyset-paged by ``(workspace_id, id)``."""
        ...

    def list_pending_runs_page(
        self,
        *,
        after: TaskCursor | None = None,
        limit: int = 100,
        max_examined: int = 10_000,
    ) -> tuple[list[ScheduledTaskRun], TaskCursor | None]:
        """Bounded pending-run discovery returning ``(runs, next_raw_cursor)``."""
        ...

    def claim_pending_run(
        self,
        run: ScheduledTaskRun,
        *,
        now: int,
        lease_seconds: int,
        queued_task: ScheduledTask | None = None,
    ) -> tuple[ScheduledTask, ScheduledTaskRun] | None:
        """Start a pending run under a lease, returning the task snapshot to fire.

        Returns None if another replica already claimed it. A retry is claimed
        whatever its ``scheduled_at``, which only orders it after the run it
        retries. A retry or queued occurrence is recorded
        as ``skipped`` instead when its task is paused (``task_paused``), and a
        retry when its task now allows fewer retries (``retry_cancelled``) or has
        its next occurrence due (``retry_superseded``). A run whose task was
        deleted is recorded as ``skipped`` instead. A run whose host changed with
        the task's target gets the new host and stays pending. Both return None.

        A queued occurrence needs *queued_task*, the task as the caller read it
        (:meth:`get_run_task`) to decide that the occurrence no longer waits. It stays
        pending, and this returns None, if the task has changed since, or if its
        mode is still ``queue`` and :meth:`has_unfinished_run` holds under the task
        lock. Starting it supersedes a retry still waiting.
        """
        ...

    def claim_pending_event_runs(
        self,
        run: ScheduledTaskRun,
        *,
        now: int,
        lease_seconds: int,
        limit: int,
    ) -> tuple[ScheduledTask, ScheduledTaskRun, list[ScheduledTaskRun]] | None:
        """Claim the event run *run* as :meth:`claim_pending_run` does, with its task's
        other pending events, so one prompt delivers them all.

        Up to ``limit - 1`` more of the task's pending first tries of events recorded for
        the same host join it, oldest first, under its lease: they are ``starting`` with
        its ``lease_expires_at``. The caller passes their ids as ``followers`` to
        :meth:`renew_starting_run` and :meth:`transition_starting_run`, which give them
        the claimed run's lease and outcome. An event's first try stays pending, and this
        returns None, while a retry of another of the task's events waits for that host:
        the retry delivers it.

        :returns: The task snapshot, the claimed run and the runs claimed with it.
        """
        ...

    def renew_starting_run(
        self,
        run_id: str,
        *,
        now: Callable[[], float],
        lease_seconds: int,
        dispatching: bool = False,
        followers: Sequence[str] = (),
    ) -> ScheduledTaskRun | None:
        """Renew only an unexpired startup, reading now after locking.

        Returns the current row even if no renewal occurred. Callers must check
        status and lease expiry; a non-None result alone does not confirm renewal.

        With *dispatching*, a renewed run's ``prompt_dispatch`` becomes ``"started"``:
        its prompt is about to leave the executor. Every claim records
        ``"not_started"``, which is the only proof recovery accepts that a run
        without a session never sent its prompt. A renewal gives the same lease and
        dispatch state to *followers*, the runs claimed with this one that still
        share its lease.
        """
        ...

    def list_expired_starting_runs(
        self, now: int, *, after: DispatchCursor | None = None, limit: int = 100
    ) -> list[ScheduledTaskRun]: ...

    def transition_starting_run(
        self,
        run: ScheduledTaskRun,
        *,
        now: Callable[[], float],
        status: str,
        expired: bool = False,
        conversation_id: str | None = None,
        error: str | None = None,
        error_code: str | None = None,
        retryable: bool = False,
        followers: Sequence[str] = (),
        failure_backoff: bool = False,
    ) -> ScheduledTaskRun | None:
        """Finish startup conditionally on its lease still matching this snapshot.

        A ``failed`` startup marked *retryable* never got its prompt to the agent; nor did
        a ``skipped`` one, such as a run whose host was offline. The same write
        records the occurrence's next retry, a pending run the scheduler
        starts on its next poll, dated after the run it retries. None is recorded if
        the task has no retry left or already has one waiting, or if its next
        occurrence is already due or a later one already has a run.

        Executors use an unexpired lease. Reconcilers use ``expired=True`` only
        after checking whether the prompt was sent: preserve a started run,
        record ``succeeded`` if its session already finished, otherwise fail it.
        Never infer prompt delivery solely from lease expiry.

        Deleting a task prevents future claims; it does not cancel an existing
        claim. Startup and recovery may still record progress for that run.

        *followers*, the runs claimed with this one that still share its lease, get its
        outcome in the same write when it finishes: its status, error and session, except
        that a prompt that started a session leaves them ``succeeded``. While it stays
        ``starting`` they get nothing, not even its session, so recovery takes each of them
        as undelivered on any release. After a *retryable* failure, if a retry now waits,
        they are pending again instead, for that retry to deliver; without one they fail
        with it.

        With *failure_backoff*, the same write puts off the next run of a task whose
        scheduled runs keep failing to start, or pauses it when only a person can clear the
        cause and sets ``paused_task`` on the result. A run that starts ends the wait. The
        rules are in the scheduler's README. Passed only while the
        ``automation_failure_backoff`` feature is on, which needs a store that accepts it.
        """
        ...

    def hand_back_timer_firing(
        self,
        run: ScheduledTaskRun,
        *,
        now: Callable[[], float],
        host_id: str | None,
        due_at: int | None = None,
    ) -> ScheduledTaskRun | None:
        """Return a claimed timer firing unsent, for the replica that owns *host_id* to claim.

        Under the task lock and the run's live startup lease, the timer takes *host_id*
        (``None`` for the workspace's default route) and is due at *due_at*, or a second
        after the commit when that is earlier or not given, so the next claim gets its own
        trigger key. A one-shot that its claim completed is active again. The run records
        ``skipped`` (``timer_host_moved``), or ``timer_cancelled`` when the timer was deleted
        first.

        :param run: The claimed firing, e.g. a ``StartupLease``'s run.
        :param now: The clock the commit reads, e.g. ``time.time``.
        :param host_id: The host the timer's session moved to, e.g. ``"host_2"``, or
            ``None`` for the workspace's default route.
        :param due_at: The earliest time the timer is due again, as a Unix time, or ``None``.
        :returns: The finished run, or ``None`` when the run's lease no longer matches.
        """
        ...

    def defer_timer_firing(
        self,
        run: ScheduledTaskRun,
        *,
        now: Callable[[], float],
        retry_at: int,
        deadline: int,
        error: str,
        error_code: str,
    ) -> ScheduledTaskRun | None:
        """Return a claimed timer firing unsent, due again at *retry_at* on the same host.

        Under the task lock and the run's live startup lease, as ``hand_back_timer_firing``,
        but the timer keeps its host. A one-shot that its claim completed is active again.
        The run records ``skipped`` with *error* and *error_code*, or ``timer_cancelled``
        when the timer was deleted first.

        :param run: The claimed firing, e.g. a ``StartupLease``'s run.
        :param now: The clock the commit reads, e.g. ``time.time``.
        :param retry_at: When the timer is due again, as a Unix time; at least a second
            after the commit, so the next claim gets its own trigger key.
        :param deadline: The latest the timer may be due again, as a Unix time. If the
            commit would make it due later, nothing is written.
        :param error: Why the firing went unsent, e.g. ``"Could not act as the timer's owner."``.
        :param error_code: Its code, e.g. ``"owner_identity_unavailable"``.
        :returns: The finished run; the run still ``starting``, for the caller to finish,
            when the timer would be due after *deadline*; or ``None`` when the run's lease
            no longer matches.
        """
        ...
