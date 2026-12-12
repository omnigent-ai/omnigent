"""Archive automation-created sessions once they have been idle long enough."""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Callable

from omnigent.db.db_models import workspace_scope
from omnigent.db.utils import now_epoch
from omnigent.entities import Conversation
from omnigent.stores.conversation_store import (
    CREATED_BY_SESSION_LABEL_KEY,
    SCHEDULED_TASK_ORIGIN_LABEL_KEY,
    ConversationStore,
)
from omnigent.stores.scheduled_task_store import ScheduledTaskStore

_logger = logging.getLogger(__name__)

_SESSION_PAGE_SIZE = 200
_TASK_PAGE_SIZE = 500
# Mirrors the provenance walk's cap: a creator chain this deep (or cyclic) is
# treated as unverifiable and its sessions are kept.
_MAX_CREATOR_LOOKUPS = 32
_SWEEP_INTERVAL_JITTER = 0.1
_MAX_SWEEP_INTERVAL_S = 1800.0
# The only label keys the sweep reads; label sets have no growth-independent
# cap, so every label read is restricted to these exact keys.
_PROVENANCE_LABEL_KEYS = (
    SCHEDULED_TASK_ORIGIN_LABEL_KEY,
    CREATED_BY_SESSION_LABEL_KEY,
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


def _created_by_automation(session: Conversation) -> bool:
    """Whether the session itself was created by an automation firing.

    Only the creation-time origin label counts. The run label is also stamped
    on the human-created sessions a continue-mode task is retargeted onto, so
    it proves the session ran automation work, not that an automation made it.
    """
    return SCHEDULED_TASK_ORIGIN_LABEL_KEY in session.labels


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
        task_page_size: int = _TASK_PAGE_SIZE,
    ) -> None:
        """
        Configure the archiver; :meth:`poll_due` drives it.

        :param conversations: Store whose idle sessions are swept.
        :param scheduled_tasks: Store whose continuation targets are protected.
        :param idle_seconds: Idle age at which a session may be archived.
        :param sweep_interval_s: Average seconds between this replica's sweeps.
        :param enabled: Live gate checked before any I/O and between pages.
        :param clock: Returns the current epoch second for each check.
        :param session_page_size: Sessions read per idle-scan page.
        :param task_page_size: Task rows read per continuation-target page.
        """
        if idle_seconds <= 0:
            raise ValueError("idle_seconds must be positive")
        if sweep_interval_s <= 0:
            raise ValueError("sweep_interval_s must be positive")
        if session_page_size <= 0 or task_page_size <= 0:
            raise ValueError("page sizes must be positive")
        self._conversations = conversations
        self._scheduled_tasks = scheduled_tasks
        self._idle_seconds = idle_seconds
        self._sweep_interval_s = sweep_interval_s
        self._enabled = enabled
        self._clock = clock
        self._session_page_size = session_page_size
        self._task_page_size = task_page_size
        self._sweep_task: asyncio.Task[int] | None = None
        self._next_sweep_at: int | None = None
        self._conditional_archive_supported = True

    async def poll_due(self) -> None:
        """Start a sweep when the gate is open and one is due.

        The scheduler's poll loop calls this; the archiver keeps no timer, so
        an enabled deployment adds no load while the flag is closed, and the
        flag turning on starts retention at the next poll. The first due check
        only arms a random part of one interval, spreading replicas that open
        the gate together; a still-running sweep holds the next one.
        """
        if not self._enabled():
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

    async def shutdown(self) -> None:
        """Stop an in-flight sweep and wait for it to settle without raising.

        A sweep that already failed with an ordinary database error is logged
        here instead of re-raising: shutdown runs inside the lifespan's
        cleanup sequence, and a retention failure must not skip the rest of it.
        """
        task = self._sweep_task
        self._sweep_task = None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:
            _logger.warning("Idle automation retention sweep failed", exc_info=True)

    async def sweep_once(self, *, now: int | None = None) -> int:
        """Run one complete cross-workspace sweep and return the archive count.

        The gate is checked before every page, so a sweep that starts while
        the flag is on stops at the next page when it closes — one bounded
        batch of work, not a whole-table walk, is all that can outrun it.
        """
        reference = self._clock() if now is None else now
        idle_before = reference - self._idle_seconds
        target_cache: dict[int, frozenset[str] | None] = {}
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
            archived += await self.sweep_page(
                page, idle_before=idle_before, target_cache=target_cache
            )
            if len(page) < self._session_page_size:
                if archived:
                    _logger.info("Idle automation retention archived %s session(s)", archived)
                return archived

    async def sweep_page(
        self,
        page: list[tuple[int, Conversation]],
        *,
        idle_before: int,
        target_cache: dict[int, frozenset[str] | None],
    ) -> int:
        """Decide and archive one scan page, grouped by the row's workspace.

        Every store read runs on a worker thread: the continuation targets in
        one call, the creator chains of the page's candidates in one bulk read
        per chain level. The decision over the hydrated rows is then pure
        Python, and each archive is one conditional store write.
        """
        by_workspace: dict[int, list[Conversation]] = {}
        for workspace_id, session in page:
            by_workspace.setdefault(workspace_id, []).append(session)
        archived = 0
        for workspace_id, sessions in by_workspace.items():
            # The scan returns raw primary-key batches; the eligibility rules
            # are applied here. Sub-agent children are listed under their
            # parent, archived rows are already out, and a session newer than
            # the window has had activity.
            candidates = [
                session
                for session in sessions
                if session.parent_conversation_id is None
                and not session.archived
                and session.updated_at <= idle_before
                and (
                    _created_by_automation(session)
                    or CREATED_BY_SESSION_LABEL_KEY in session.labels
                )
            ]
            if not candidates:
                continue
            with workspace_scope(workspace_id):
                targets = await asyncio.to_thread(
                    self._continuation_targets, workspace_id, target_cache, self._enabled
                )
                if targets is None:
                    # The store can't prove a session unprotected, or the gate
                    # closed mid-pagination: a partial continuation-target set
                    # must never authorize archiving, so the workspace waits.
                    continue
                fetched = await asyncio.to_thread(self._hydrate_creator_chains, candidates)
                allowed = self._select_archivable(
                    candidates, idle_before=idle_before, targets=targets, fetched=fetched
                )
                for session, chain in allowed:
                    archived += await self._archive_session(
                        session, chain, idle_before=idle_before
                    )
        return archived

    def _continuation_targets(
        self,
        workspace_id: int,
        cache: dict[int, frozenset[str] | None],
        gate: Callable[[], bool],
    ) -> frozenset[str] | None:
        """Sessions any task in the workspace continues; ``None`` if archiving must not run.

        The scan pages the task table by primary key, so a workspace with many
        tasks costs several bounded reads once per sweep, not one per session,
        with the live gate checked before every page: closing it mid-pagination
        aborts without a usable target set, so no later page archives on a
        partial one. The cache lives for one sweep only: a task saved between
        sweeps must protect its target on the next one.
        """
        if workspace_id in cache:
            return cache[workspace_id]
        targets: set[str] = set()
        cursor: str | None = None
        try:
            while True:
                if not gate():
                    return None
                page, cursor = self._scheduled_tasks.scan_continuation_targets(
                    after=cursor, limit=self._task_page_size
                )
                targets.update(page)
                if cursor is None:
                    break
        except NotImplementedError:
            _logger.warning(
                "The scheduled task store cannot scan continuation targets; "
                "idle automation sessions are kept"
            )
            cache[workspace_id] = None
            return None
        result = frozenset(targets)
        cache[workspace_id] = result
        return result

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
        targets: frozenset[str],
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
            chain = self._archivable_chain(
                session, idle_before=idle_before, targets=targets, fetched=fetched
            )
            if chain is not None:
                picked.append((session, chain))
        return picked

    def _archivable_chain(
        self,
        session: Conversation,
        *,
        idle_before: int,
        targets: frozenset[str],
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
            if self._member_is_protected(member, idle_before=idle_before, targets=targets):
                return None
        return chain

    def _member_is_protected(
        self, session: Conversation, *, idle_before: int, targets: frozenset[str]
    ) -> bool:
        """Why a session must not be archived: busy, continued, or recent.

        Pins are not decided here — the scan reads only the bounded provenance
        keys — but by the conditional write's locked label probes.
        """
        return (
            session_is_busy(session) or session.id in targets or session.updated_at > idle_before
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
