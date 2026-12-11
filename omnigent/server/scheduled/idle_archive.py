"""Archive automation-created sessions once they have been idle long enough."""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable
from contextlib import suppress

from omnigent.db.db_models import workspace_scope
from omnigent.db.utils import now_epoch
from omnigent.entities import Conversation
from omnigent.stores.conversation_store import (
    CREATED_BY_SESSION_LABEL_KEY,
    FAMILY_PIN_LABEL_PREFIX,
    PINNED_LABEL_KEY,
    SCHEDULED_TASK_ORIGIN_LABEL_KEY,
    SCHEDULED_TASK_RUN_LABEL_KEY,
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


def sweep_interval_seconds(idle_seconds: int, poll_seconds: float) -> float:
    """Half the idle window, never faster than a scheduler poll or slower than 30 minutes."""
    return max(poll_seconds, min(idle_seconds / 2, _MAX_SWEEP_INTERVAL_S))


def session_is_pinned(session: Conversation) -> bool:
    """Whether any user pinned the session to their sidebar or one of its families.

    Pins are per-user keys, so a pin by anyone the session is shared with must
    protect it — the sweep cannot know which user's view matters.
    """
    return any(
        key == PINNED_LABEL_KEY
        or key.startswith((f"{PINNED_LABEL_KEY}.", FAMILY_PIN_LABEL_PREFIX))
        for key in session.labels
    )


def session_is_busy(session: Conversation) -> bool:
    """Whether the session is mid-turn, waiting on input, or holding background work."""
    return (
        session.live_status in ("running", "waiting")
        or (session.pending_elicitation_count or 0) > 0
        or session.background_work_running is True
    )


def _created_by_automation(session: Conversation) -> bool:
    """Whether the session itself was started by an automation firing."""
    return (
        SCHEDULED_TASK_ORIGIN_LABEL_KEY in session.labels
        or SCHEDULED_TASK_RUN_LABEL_KEY in session.labels
    )


class AutomationIdleArchiver:
    """Archive automation-created sessions that have been idle for a configured span.

    Each sweep pages the idle-session scan in bounded keyset batches. A session
    is archived when it, or any session its ``created_by`` chain roots in, was
    created by an automation, and every unarchived member of that chain is
    idle, not busy, not pinned for any user, and not continued by any
    scheduled task. The sessions an automation started through the
    session-create tool are those chain members: they carry no automation label
    of their own, only their creator's id.

    Archiving is one ordinary archive-flag write: reversible by unarchiving,
    no teardown, and no pin is ever removed — pinned sessions are skipped
    instead. Runs on every server replica like the managed-sandbox reaper:
    sweeps are idempotent and jittered so replicas do not sweep together. The
    loop is only started when the deployment configures a positive idle window,
    so the disabled default adds no load.
    """

    def __init__(
        self,
        *,
        conversations: ConversationStore,
        scheduled_tasks: ScheduledTaskStore,
        idle_seconds: int,
        sweep_interval_s: float,
        clock: Callable[[], int] = now_epoch,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        session_page_size: int = _SESSION_PAGE_SIZE,
        task_page_size: int = _TASK_PAGE_SIZE,
    ) -> None:
        """
        Configure the archiver without starting its loop.

        :param conversations: Store whose idle sessions are swept.
        :param scheduled_tasks: Store whose continuation targets are protected.
        :param idle_seconds: Idle age at which a session may be archived.
        :param sweep_interval_s: Average seconds between this replica's sweeps.
        :param clock: Returns the current epoch second for each sweep.
        :param sleep: Awaits a delay in seconds. Tests substitute a recorder.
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
        self._clock = clock
        self._sleep = sleep
        self._session_page_size = session_page_size
        self._task_page_size = task_page_size
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        """Start this server process's retention loop."""
        if self._task is not None and not self._task.done():
            return
        self._task = asyncio.create_task(self._run(), name="automation-idle-archive")

    async def shutdown(self) -> None:
        """Stop the retention loop and wait for cancellation to settle."""
        task = self._task
        self._task = None
        if task is None:
            return
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    async def sweep_once(self, *, now: int | None = None) -> int:
        """Run one complete cross-workspace sweep and return the archive count."""
        reference = self._clock() if now is None else now
        idle_before = reference - self._idle_seconds
        target_cache: dict[int, frozenset[str] | None] = {}
        archived = 0
        cursor: tuple[int, int, str] | None = None
        while True:
            try:
                page = await asyncio.to_thread(
                    self._conversations.scan_idle_sessions_page,
                    idle_before=idle_before,
                    after=cursor,
                    limit=self._session_page_size,
                )
            except NotImplementedError:
                _logger.warning(
                    "The conversation store cannot scan idle sessions; "
                    "automation retention keeps them"
                )
                return archived
            if not page:
                return archived
            workspace_id, last = page[-1]
            cursor = (workspace_id, last.updated_at, last.id)
            archived += await self._sweep_page(page, idle_before=idle_before, cache=target_cache)
            if len(page) < self._session_page_size:
                return archived

    async def _run(self) -> None:
        # Spread the first sweeps of replicas that started together across one
        # interval, like the managed-sandbox reaper.
        await self._sleep(random.uniform(0, self._sweep_interval_s))
        while True:
            try:
                archived = await self.sweep_once()
                if archived:
                    _logger.info("Idle automation retention archived %s session(s)", archived)
            except asyncio.CancelledError:
                raise
            except Exception:
                _logger.exception("Idle automation retention sweep failed; retrying later")
            await self._sleep(
                self._sweep_interval_s
                * random.uniform(1 - _SWEEP_INTERVAL_JITTER, 1 + _SWEEP_INTERVAL_JITTER)
            )

    async def _sweep_page(
        self,
        page: list[tuple[int, Conversation]],
        *,
        idle_before: int,
        cache: dict[int, frozenset[str] | None],
    ) -> int:
        """Decide and archive one scan page, grouped by the row's workspace."""
        by_workspace: dict[int, list[Conversation]] = {}
        for workspace_id, session in page:
            by_workspace.setdefault(workspace_id, []).append(session)
        archived = 0
        for workspace_id, sessions in by_workspace.items():
            candidates = [
                session
                for session in sessions
                if _created_by_automation(session)
                or CREATED_BY_SESSION_LABEL_KEY in session.labels
            ]
            if not candidates:
                continue
            with workspace_scope(workspace_id):
                # One continuation-target read per touched workspace per sweep;
                # a task saved after this snapshot is the sweep's noted race.
                targets = self._continuation_targets(workspace_id, cache)
                if targets is None:
                    continue  # The store can't prove a session is unprotected.
                fetched: dict[str, Conversation | None] = {}
                for session in candidates:
                    if not self._chain_allows_archive(
                        session, idle_before=idle_before, targets=targets, fetched=fetched
                    ):
                        continue
                    archived += await self._archive_if_still_idle(session, idle_before=idle_before)
        return archived

    def _continuation_targets(
        self, workspace_id: int, cache: dict[int, frozenset[str] | None]
    ) -> frozenset[str] | None:
        """Sessions any task in the workspace continues; ``None`` if the store can't scan.

        The scan pages the task table by primary key, so a workspace with many
        tasks costs several bounded reads once per sweep, not one per session.
        The cache lives for one sweep only: a task saved between sweeps must
        protect its target on the next one.
        """
        if workspace_id in cache:
            return cache[workspace_id]
        targets: set[str] = set()
        cursor: str | None = None
        try:
            while True:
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

    def _chain_allows_archive(
        self,
        session: Conversation,
        *,
        idle_before: int,
        targets: frozenset[str],
        fetched: dict[str, Conversation | None],
    ) -> bool:
        """Whether *session* and every member of its creator chain may be archived.

        Follows the ``created_by`` label up to the chain's root. The root must
        be an automation firing's session; interactive roots leave their
        created sessions alone. Each unarchived member in between must itself
        be archivable — a busy, pinned, continued or recently active member
        protects everything below it, matching a person's own reading of the
        tree.
        """
        chain: list[Conversation] = []
        seen = {session.id}
        current = session
        for _ in range(_MAX_CREATOR_LOOKUPS):
            creator_id = current.labels.get(CREATED_BY_SESSION_LABEL_KEY)
            if not creator_id:
                break
            if creator_id in seen:
                return False  # A cyclic chain cannot be verified.
            seen.add(creator_id)
            if creator_id not in fetched:
                fetched[creator_id] = self._conversations.get_conversation(creator_id)
            ancestor = fetched[creator_id]
            if ancestor is None:
                return False  # A missing ancestor proves nothing; keep the session.
            chain.append(ancestor)
            current = ancestor
        else:
            return False  # Deeper than the provenance walk can verify.
        if not _created_by_automation(current):
            return False
        for member in chain:
            if member.archived:
                continue
            if self._member_is_protected(member, idle_before=idle_before, targets=targets):
                return False
        return not self._member_is_protected(session, idle_before=idle_before, targets=targets)

    def _member_is_protected(
        self, session: Conversation, *, idle_before: int, targets: frozenset[str]
    ) -> bool:
        """Why a session must not be archived: busy, pinned, continued, or recent."""
        return (
            session_is_busy(session)
            or session_is_pinned(session)
            or session.id in targets
            or session.updated_at > idle_before
        )

    async def _archive_if_still_idle(self, session: Conversation, *, idle_before: int) -> int:
        """Re-read the session and archive it only if it is still idle and unpinned.

        The scan snapshot can be moments stale; a session that resumed, was
        pinned or was archived in between is left for the next sweep.
        """
        try:
            current = await asyncio.to_thread(self._conversations.get_conversation, session.id)
            if current is None or current.archived:
                return 0
            if current.updated_at > idle_before or session_is_busy(current):
                return 0
            if session_is_pinned(current):
                return 0
            updated = await asyncio.to_thread(
                self._conversations.update_conversation, session.id, archived=True
            )
        except Exception:
            _logger.exception(
                "Idle automation retention failed to archive session %s; continuing",
                session.id,
            )
            return 0
        return 1 if updated is not None else 0
