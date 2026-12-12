"""Archive automation-created sessions once they have been idle long enough."""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Callable
from contextlib import suppress

from omnigent.db.db_models import workspace_scope
from omnigent.db.utils import now_epoch
from omnigent.entities import Conversation
from omnigent.errors import OmnigentError
from omnigent.stores.conversation_store import (
    CONTINUED_BY_AUTOMATION_LABEL_KEY,
    CREATED_BY_SESSION_LABEL_KEY,
    SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY,
    ConversationStore,
)
from omnigent.stores.scheduled_task_store import ScheduledTaskStore

_logger = logging.getLogger(__name__)

_SESSION_PAGE_SIZE = 200
_BACKFILL_PAGE_SIZE = 200
# Mirrors the provenance walk's cap: a creator chain this deep (or cyclic) is
# treated as unverifiable and its sessions are kept.
_MAX_CREATOR_LOOKUPS = 32
_SWEEP_INTERVAL_JITTER = 0.1
_MAX_SWEEP_INTERVAL_S = 1800.0
# The only label keys the sweep reads; label sets have no growth-independent
# cap, so every label read is restricted to these exact keys.
_PROVENANCE_LABEL_KEYS = (
    SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY,
    CREATED_BY_SESSION_LABEL_KEY,
    CONTINUED_BY_AUTOMATION_LABEL_KEY,
)


def sweep_interval_seconds(idle_seconds: int, poll_seconds: float) -> float:
    """Half the idle window, never faster than a scheduler poll or slower than 30 minutes."""
    return max(poll_seconds, min(idle_seconds / 2, _MAX_SWEEP_INTERVAL_S))


def session_is_busy(session: Conversation) -> bool:
    """Whether the session is mid-turn, waiting on input, or holding background work."""
    return (
        session.live_status in ("running", "waiting")
        or (session.pending_elicitation_count or 0) > 0
        or session.background_work_running is True
    )


def _continues_exempt(session: Conversation) -> bool:
    """Whether no automation has ever continued this session.

    The marker is stamped at task save and at each firing, so a session any
    automation has run in — or been pointed at while retention was on — stays
    in the list for good.
    """
    return CONTINUED_BY_AUTOMATION_LABEL_KEY not in session.labels


def _created_by_automation(session: Conversation) -> bool:
    """Whether the session itself was created by an automation firing.

    Only the initial-run label, stamped when a firing creates its session,
    counts: the origin label is inherited by a person's fork of that session,
    and the per-run label is also stamped on the human-created sessions a
    continue-mode task is retargeted onto, so neither proves creation.
    """
    return SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY in session.labels


class AutomationIdleArchiver:
    """Archive automation-created sessions idle past a configured window.

    See the scheduled-task README's retention section for the full rules. The
    archiver adds no timer of its own: the scheduler's poll loop calls
    :meth:`poll_due`, which starts a sweep only while the live flag is open, so
    the flag can turn the work on and off at the next trigger. Store reads and
    writes run on worker threads; the decision between them is pure Python.
    """

    def __init__(
        self,
        *,
        conversations: ConversationStore,
        scheduled_tasks: ScheduledTaskStore,
        idle_seconds: int,
        sweep_interval_s: float,
        enabled: Callable[[], bool],
        clock: Callable[[], int] = now_epoch,
        session_page_size: int = _SESSION_PAGE_SIZE,
    ) -> None:
        """
        Configure the archiver; :meth:`poll_due` drives it.

        :param conversations: Store whose idle sessions are swept.
        :param scheduled_tasks: Store whose continue targets the backfill marks.
        :param idle_seconds: Idle age at which a session may be archived.
        :param sweep_interval_s: Average seconds between this replica's sweeps.
        :param enabled: Live gate checked before any I/O and between pages.
        :param clock: Returns the current epoch second for each check.
        :param session_page_size: Sessions read per idle-scan page.
        """
        if idle_seconds <= 0:
            raise ValueError("idle_seconds must be positive")
        if sweep_interval_s <= 0:
            raise ValueError("sweep_interval_s must be positive")
        if session_page_size <= 0:
            raise ValueError("page size must be positive")
        self._conversations = conversations
        self._scheduled_tasks = scheduled_tasks
        self._idle_seconds = idle_seconds
        self._sweep_interval_s = sweep_interval_s
        self._enabled = enabled
        self._clock = clock
        self._session_page_size = session_page_size
        self._sweep_task: asyncio.Task[int] | None = None
        self._next_sweep_at: int | None = None
        self._conditional_archive_supported = True
        # Backfill state is process-local: marking is idempotent, so a restart
        # or a fresh replica repeats pages without harm. The generation
        # invalidates a backfill whose closed-gate window it missed: a run
        # that observes a newer generation exits without touching state.
        self._backfill_done = False
        self._backfill_cursor: tuple[int, str] | None = None
        self._backfill_generation = 0
        self._backfill_task: asyncio.Task[None] | None = None

    async def poll_due(self) -> None:
        """Start a sweep when the gate is open and one is due.

        The scheduler's poll loop calls this; the archiver keeps no timer, so
        an enabled deployment adds no load while the flag is closed, and the
        flag turning on starts retention at the next poll. The first due check
        only arms a random part of one interval, spreading replicas that open
        the gate together; a still-running sweep holds the next one.
        """
        if not self._enabled():
            # A closed gate also hides saves from the marker writes, so a task
            # saved while it was closed carries no marker. The next open must
            # backfill again before any sweep: reset the done state, and the
            # re-run's idempotent marks cover everything the table holds. A
            # backfill still in flight never saw this window — the generation
            # bump makes it abandon its run without setting done.
            self._backfill_done = False
            self._backfill_cursor = None
            self._backfill_generation += 1
            return
        # No session is archived until every continue target saved before this
        # process ran carries the marker: the backfill marks them first, page
        # by page, resuming from its cursor if the gate closed on it.
        if not self._backfill_done:
            if self._backfill_task is not None and not self._backfill_task.done():
                return
            failed = (
                None
                if self._backfill_task is None or self._backfill_task.cancelled()
                else self._backfill_task.exception()
            )
            if failed is not None:
                _logger.warning("Idle retention backfill failed", exc_info=failed)
            self._backfill_task = asyncio.create_task(
                self._backfill_once(self._backfill_generation),
                name="automation-idle-backfill",
            )
            return
        now = self._clock()
        if self._next_sweep_at is None:
            self._next_sweep_at = now + int(random.uniform(0, self._sweep_interval_s))
            return
        if now < self._next_sweep_at:
            return
        # A still-running sweep holds the next one.
        if self._sweep_task is not None and not self._sweep_task.done():
            return
        # A completed sweep's failure is reported here: nothing else awaits
        # the task, so the exception would otherwise vanish with it.
        finished = self._sweep_task
        failed = None if finished is None or finished.cancelled() else finished.exception()
        if failed is not None:
            _logger.warning("Idle automation retention sweep failed", exc_info=failed)
        self._next_sweep_at = now + int(
            self._sweep_interval_s
            * random.uniform(1 - _SWEEP_INTERVAL_JITTER, 1 + _SWEEP_INTERVAL_JITTER)
        )
        self._sweep_task = asyncio.create_task(self.sweep_once(), name="automation-idle-archive")

    async def _backfill_once(self, generation: int) -> None:
        """Mark every continue target that exists before the first sweep.

        Raw primary-key batches over the task table, every filter applied
        here: each page holds one bounded query, and the cursor survives a
        closed gate so the next open poll resumes where this pass stopped.
        The closed-gate reset bumps the generation; a run that observes a
        newer one has missed a closed window's saves and exits without
        touching the cursor or done — the next open poll starts a fresh run.
        A task store that cannot scan fails closed — the backfill never
        finishes, so no sweep ever runs.
        """
        while True:
            if not self._enabled() or generation != self._backfill_generation:
                return
            try:
                page = await asyncio.to_thread(
                    self._scheduled_tasks.scan_tasks_page,
                    after=self._backfill_cursor,
                    limit=_BACKFILL_PAGE_SIZE,
                )
            except NotImplementedError:
                _logger.warning(
                    "The scheduled task store cannot be scanned; idle automation sessions are kept"
                )
                return
            for workspace_id, _task_id, session_id, state in page:
                if session_id is None or state == "deleted":
                    continue
                # An archived target stays archived; the task's next firing
                # reports it as before.
                with workspace_scope(workspace_id), suppress(OmnigentError):
                    await asyncio.to_thread(
                        self._conversations.note_continuation_target,
                        session_id,
                        None,  # The marker needs no hydrated row.
                    )
            if generation != self._backfill_generation:
                return  # A closed window intervened; a fresh run will finish.
            if len(page) < _BACKFILL_PAGE_SIZE:
                self._backfill_done = True
                self._backfill_cursor = None
                return
            self._backfill_cursor = (page[-1][0], page[-1][1])

    async def shutdown(self) -> None:
        """Stop an in-flight sweep or backfill and wait for it to settle.

        A task that already failed with an ordinary database error is logged
        here instead of re-raising: shutdown runs inside the lifespan's
        cleanup sequence, and a retention failure must not skip the rest of it.
        """
        for name, task in (
            ("sweep", self._sweep_task),
            ("backfill", self._backfill_task),
        ):
            if name == "sweep":
                self._sweep_task = None
            else:
                self._backfill_task = None
            if task is None:
                continue
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                _logger.warning("Idle automation retention %s failed", name, exc_info=True)

    async def sweep_once(self, *, now: int | None = None) -> int:
        """Run one complete cross-workspace sweep and return the archive count.

        The gate is checked before every page, so a sweep that starts while
        the flag is on stops at the next page when it closes — one bounded
        batch of work, not a whole-table walk, is all that can outrun it.
        """
        reference = self._clock() if now is None else now
        idle_before = reference - self._idle_seconds
        archived = 0
        cursor: tuple[int, str] | None = None
        while True:
            if not self._enabled():
                return archived
            try:
                page = await asyncio.to_thread(
                    self._conversations.scan_sessions_page,
                    after=cursor,
                    limit=self._session_page_size,
                )
            except NotImplementedError:
                _logger.warning(
                    "The conversation store cannot scan sessions; automation retention keeps them"
                )
                return archived
            if not page:
                return archived
            workspace_id, last = page[-1]
            cursor = (workspace_id, last.id)
            archived += await self.sweep_page(page, idle_before=idle_before)
            if len(page) < self._session_page_size:
                if archived:
                    _logger.info("Idle automation retention archived %s session(s)", archived)
                return archived

    async def sweep_page(
        self,
        page: list[tuple[int, Conversation]],
        *,
        idle_before: int,
    ) -> int:
        """Decide and archive one scan page, grouped by the row's workspace.

        Store reads run on worker threads: the creator chains of the page's
        candidates in one bulk read per chain level. The decision over the
        hydrated rows is then pure Python, and each archive is one conditional
        store write.
        """
        by_workspace: dict[int, list[Conversation]] = {}
        for workspace_id, session in page:
            by_workspace.setdefault(workspace_id, []).append(session)
        archived = 0
        for workspace_id, sessions in by_workspace.items():
            # The scan returns raw primary-key batches; the eligibility rules
            # are applied here. Sub-agent children are listed under their
            # parent, archived rows are already out, a session newer than the
            # window has had activity, and one any automation has continued
            # stays for good.
            candidates = [
                session
                for session in sessions
                if session.parent_conversation_id is None
                and not session.archived
                and session.updated_at <= idle_before
                and _continues_exempt(session)
                and (
                    _created_by_automation(session)
                    or CREATED_BY_SESSION_LABEL_KEY in session.labels
                )
            ]
            if not candidates:
                continue
            with workspace_scope(workspace_id):
                fetched = await asyncio.to_thread(self._hydrate_creator_chains, candidates)
                allowed = self._select_archivable(
                    candidates, idle_before=idle_before, fetched=fetched
                )
                for session, chain in allowed:
                    archived += await self._archive_session(
                        session, chain, idle_before=idle_before
                    )
        return archived

    def _hydrate_creator_chains(
        self, candidates: list[Conversation]
    ) -> dict[str, Conversation | None]:
        """Bulk-load every creator the candidates' chains reference, one read per level.

        Missing creators map to ``None``; a broken chain keeps its session.
        """
        fetched: dict[str, Conversation | None] = {}
        frontier = candidates
        for _ in range(_MAX_CREATOR_LOOKUPS):
            creator_ids = {
                session.labels[CREATED_BY_SESSION_LABEL_KEY]
                for session in frontier
                if CREATED_BY_SESSION_LABEL_KEY in session.labels
            } - fetched.keys()
            if not creator_ids:
                break
            # Only the provenance keys are needed; an all-label fetch would
            # examine an unbounded number of rows per session.
            found = self._conversations.get_conversations(
                list(creator_ids), label_keys=_PROVENANCE_LABEL_KEYS
            )
            for creator_id in creator_ids:
                fetched[creator_id] = found.get(creator_id)
            frontier = [session for session in found.values() if session is not None]
            if not frontier:
                break
        return fetched

    def _select_archivable(
        self,
        candidates: list[Conversation],
        *,
        idle_before: int,
        fetched: dict[str, Conversation | None],
    ) -> list[tuple[Conversation, list[Conversation]]]:
        """Pick the candidates whose whole creator chain may be archived now.

        Each pick carries its full verified creator chain, root first —
        archived members included — so the conditional write can re-check
        every creator under its locks, including one a person restored after
        the snapshot.
        """
        picked: list[tuple[Conversation, list[Conversation]]] = []
        for session in candidates:
            chain = self._archivable_chain(session, idle_before=idle_before, fetched=fetched)
            if chain is not None:
                picked.append((session, chain))
        return picked

    def _archivable_chain(
        self,
        session: Conversation,
        *,
        idle_before: int,
        fetched: dict[str, Conversation | None],
    ) -> list[Conversation] | None:
        """The session's creator chain if it and every member may be archived.

        Returns the creators root first — archived ones included, since the
        write re-decides their archive state under its locks — or ``None``
        when the session or any member is kept.

        Follows the ``created_by`` label up to the chain's root. The root must
        be an automation firing's session; interactive roots leave their
        created sessions alone. Each unarchived member in between must itself
        be archivable — a busy, continued or recently active member protects
        everything below it, matching a person's own reading of the tree.
        """
        chain: list[Conversation] = []
        seen = {session.id}
        current = session
        for _ in range(_MAX_CREATOR_LOOKUPS):
            creator_id = current.labels.get(CREATED_BY_SESSION_LABEL_KEY)
            if not creator_id:
                break
            if creator_id in seen:
                return None  # A cyclic chain cannot be verified.
            seen.add(creator_id)
            ancestor = fetched.get(creator_id)
            if ancestor is None:
                return None  # A missing ancestor proves nothing; keep the session.
            chain.append(ancestor)
            current = ancestor
        else:
            return None  # Deeper than the provenance walk can verify.
        if not _created_by_automation(current):
            return None
        unarchived = [member for member in chain if not member.archived]
        for member in [*unarchived, session]:
            if self._member_is_protected(member, idle_before=idle_before):
                return None
        return chain

    def _member_is_protected(self, session: Conversation, *, idle_before: int) -> bool:
        """Why a session must not be archived: busy, continued, or recent.

        Pins are not decided here — the scan reads only the bounded provenance
        keys — but by the conditional write's locked label probes.
        """
        return (
            session_is_busy(session)
            or not _continues_exempt(session)
            or session.updated_at > idle_before
        )

    async def _archive_session(
        self, session: Conversation, chain: list[Conversation], *, idle_before: int
    ) -> int:
        """Conditionally archive; the store refuses a session or creator that changed."""
        if not self._conditional_archive_supported:
            return 0
        try:
            updated = await asyncio.to_thread(
                self._conversations.archive_conversation_if_idle,
                session.id,
                idle_before=idle_before,
                chain_ids=tuple(member.id for member in chain),
            )
        except NotImplementedError:
            self._conditional_archive_supported = False
            _logger.warning(
                "The conversation store cannot archive conditionally; "
                "idle automation sessions are kept"
            )
            return 0
        except Exception:
            _logger.exception(
                "Idle automation retention failed to archive session %s; continuing",
                session.id,
            )
            return 0
        return 1 if updated is not None else 0
