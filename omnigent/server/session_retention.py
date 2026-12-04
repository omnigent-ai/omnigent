"""Archive a project's old automation run sessions and old Leads.

Every scheduled run that opens its own session, and every Lead rollover, leaves a
session behind. The sweep keeps the newest few per automation and per Lead chain
and archives the rest. Archiving is reversible and also stops the session's
runner. Nothing here deletes a session.
"""

from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from omnigent.server.scheduled.run_release import created_by_scheduler
from omnigent.stores.conversation_store import LEAD_PREDECESSOR_LABEL_KEY, PINNED_LABEL_KEY

if TYPE_CHECKING:
    from omnigent.entities import Conversation, ScheduledTask
    from omnigent.stores.conversation_store import ConversationStore
    from omnigent.stores.scheduled_task_store import ScheduledTaskStore

_logger = logging.getLogger(__name__)

KEEP_ENV = "OMNIGENT_SESSION_RETENTION_KEEP"
DEFAULT_KEEP = 5
SWEEP_SECONDS_ENV = "OMNIGENT_SESSION_RETENTION_SWEEP_SECONDS"
DEFAULT_SWEEP_SECONDS = 600.0
# A session someone touched this recently is left alone, whatever its age in the list.
RECENT_SECONDS = 60 * 60
# Bounds on one sweep's reads and writes per project; later sweeps continue the work.
RUN_PAGE = 100
RUN_PAGES_MAX = 5
LEAD_CHAIN_MAX = 200
ARCHIVE_MAX = 50
_BUSY_STATUSES = ("running", "waiting")


def keep_count() -> int:
    """How many run sessions per automation, and old Leads per project, to keep; ``0`` is off."""
    raw = os.environ.get(KEEP_ENV, "").strip()
    if not raw:
        return DEFAULT_KEEP
    try:
        return max(int(raw), 0)
    except ValueError:
        _logger.warning("%s=%r is not a whole number; using %s", KEEP_ENV, raw, DEFAULT_KEEP)
        return DEFAULT_KEEP


def sweep_seconds() -> float:
    """Seconds between one project's sweeps."""
    raw = os.environ.get(SWEEP_SECONDS_ENV, "").strip()
    if not raw:
        return DEFAULT_SWEEP_SECONDS
    try:
        return max(float(raw), 0.0)
    except ValueError:
        _logger.warning(
            "%s=%r is not a number; using %s", SWEEP_SECONDS_ENV, raw, DEFAULT_SWEEP_SECONDS
        )
        return DEFAULT_SWEEP_SECONDS


@dataclass
class SweepResult:
    """What one project's sweep did, for logs and tests."""

    archived: list[str] = field(default_factory=list)
    released: list[str] = field(default_factory=list)


def run_sessions(scheduled_tasks: ScheduledTaskStore, task_id: str) -> list[str]:
    """The task's run sessions, newest first, each once, from a bounded slice of its runs."""
    seen: dict[str, None] = {}
    after: str | None = None
    for _ in range(RUN_PAGES_MAX):
        runs, after = scheduled_tasks.list_runs(task_id, limit=RUN_PAGE, after_id=after)
        for run in runs:
            if run.conversation_id:
                seen.setdefault(run.conversation_id, None)
        if after is None:
            break
    return list(seen)


def previous_leads(conversations: ConversationStore, main_session_id: str) -> list[str]:
    """The Leads the current one replaced, newest first, following rollover links."""
    chain: list[str] = []
    seen = {main_session_id}
    current = conversations.get_conversation(main_session_id)
    while current is not None and len(chain) < LEAD_CHAIN_MAX:
        previous = (current.labels or {}).get(LEAD_PREDECESSOR_LABEL_KEY)
        if not previous or previous in seen:
            break
        seen.add(previous)
        chain.append(previous)
        current = conversations.get_conversation(previous)
    return chain


def pinned(conv: Conversation) -> bool:
    """Whether anyone pinned *conv*."""
    return any(
        key == PINNED_LABEL_KEY or key.startswith(PINNED_LABEL_KEY + ".")
        for key in (conv.labels or {})
    )


def archivable(conv: Conversation | None, project_id: str, now: float) -> bool:
    """Whether *conv* is idle, unpinned and quiet enough to archive."""
    return (
        conv is not None
        and not conv.archived
        and conv.project_id == project_id
        and not pinned(conv)
        and conv.live_status not in _BUSY_STATUSES
        and not conv.pending_elicitation_count
        and not conv.background_work_running
        and conv.updated_at <= now - RECENT_SECONDS
    )


class SessionRetention:
    """Sweeps one project at a time; see the module docstring.

    :param conversations: Conversation store.
    :param scheduled_tasks: Scheduled-task store.
    :param projects: Project store, for the project's role sessions.
    :param tickets: Ticket store, for sessions working on unfinished tickets.
    :param archive: Archives a session and stops its runner.
    :param release: Releases a kept run session's runner once it settles.
    """

    def __init__(
        self,
        conversations: ConversationStore,
        scheduled_tasks: ScheduledTaskStore,
        projects: Any,
        tickets: Any,
        *,
        archive: Any,
        release: Any,
    ) -> None:
        self._conversations = conversations
        self._scheduled_tasks = scheduled_tasks
        self._projects = projects
        self._tickets = tickets
        self._archive = archive
        self._release = release

    async def sweep(
        self, project: Any, automations: dict[str, ScheduledTask], *, now: float
    ) -> SweepResult:
        """Archive the project's sessions past the keep count; see :func:`archivable`."""
        result = SweepResult()
        keep = keep_count()
        if keep <= 0:
            return result
        protected = await self._protected(project, automations)
        # Session ID -> whether it must be one the scheduler created (a run, not a Lead).
        candidates: dict[str, bool] = {}
        kept_runs: list[str] = []
        for task in automations.values():
            sessions = await asyncio.to_thread(run_sessions, self._scheduled_tasks, task.id)
            sessions = [session for session in sessions if session not in protected]
            kept_runs.extend(sessions[:keep])
            candidates.update(dict.fromkeys(sessions[keep:], True))
        if project.main_session_id:
            leads = await asyncio.to_thread(
                previous_leads, self._conversations, project.main_session_id
            )
            for lead in leads[keep:]:
                if lead not in protected:
                    candidates.setdefault(lead, False)
        for session_id, run_only in candidates.items():
            if len(result.archived) >= ARCHIVE_MAX:
                break
            conv = await asyncio.to_thread(self._conversations.get_conversation, session_id)
            if not archivable(conv, project.id, now) or await self._run_open(session_id):
                continue
            assert conv is not None
            # A run that continued someone's own chat records it too; only archive its own.
            if run_only and not created_by_scheduler(conv):
                continue
            await self._archive(session_id)
            result.archived.append(session_id)
        for session_id in kept_runs:
            # A release lost to a server restart, or skipped because someone kept using
            # the session, gets another chance once the session has been quiet a while.
            if await self._release(session_id, now):
                result.released.append(session_id)
        if result.archived:
            _logger.info(
                "Session retention: project %s: archived %d old sessions",
                project.id,
                len(result.archived),
            )
        return result

    async def _protected(self, project: Any, automations: dict[str, ScheduledTask]) -> set[str]:
        """Sessions the sweep never archives: the Lead, roles, continued and ticket sessions."""
        protected = {task.session_id for task in automations.values() if task.session_id}
        if project.main_session_id:
            protected.add(project.main_session_id)
        identities = await asyncio.to_thread(
            self._projects.list_identities, project.id, user_id=project.user_id
        )
        protected.update(i.active_session_id for i in identities if i.active_session_id)
        protected.update(await self._open_ticket_sessions(project))
        return protected

    async def _open_ticket_sessions(self, project: Any) -> set[str]:
        """Sessions linked to a ticket that is not in the project's completed stage."""
        links = await asyncio.to_thread(
            self._tickets.ticket_session_links, project.id, user_id=project.user_id
        )
        if not links:
            return set()
        stages = await asyncio.to_thread(
            self._tickets.ticket_stage_ages, project.id, user_id=project.user_id
        )
        definitions = await asyncio.to_thread(
            self._tickets.stages, project.id, user_id=project.user_id
        )
        complete = {
            stage["id"] for stage in definitions.get("stages", []) if stage.get("is_complete")
        }
        stage_of = {ticket_id: stage_id for ticket_id, stage_id, _ in stages}
        return {
            session_id
            for ticket_id, session_id, _ in links
            if stage_of.get(ticket_id) not in complete
        }

    async def _run_open(self, session_id: str) -> bool:
        store = self._scheduled_tasks
        if await asyncio.to_thread(store.get_running_run_by_conversation, session_id):
            return True
        return await asyncio.to_thread(store.has_starting_run_for_conversation, session_id)


def for_app(app: Any) -> SessionRetention | None:
    """Build the sweep for a server app, or ``None`` when projects or automations are off."""
    from omnigent.server.routes._sessions.helpers import _prune_session_read_state
    from omnigent.server.routes._sessions.orchestration import _spawn_archive_stop
    from omnigent.server.scheduled import run_release

    state = app.state
    notifications = getattr(state, "project_ticket_notifications", None)
    scheduled_tasks = getattr(state, "scheduled_task_store", None)
    if notifications is None or scheduled_tasks is None:
        return None
    conversations = notifications.inputs.conversations

    async def archive(session_id: str) -> None:
        await asyncio.to_thread(conversations.update_conversation, session_id, archived=True)
        _prune_session_read_state(session_id)
        _spawn_archive_stop(
            session_id,
            conversations,
            getattr(state, "runner_router", None),
            getattr(state, "host_registry", None),
            host_store=getattr(state, "host_store", None),
            sandbox_config=getattr(state, "sandbox_config", None),
            host_session_recoverer=getattr(state, "host_session_recoverer", None),
        )

    async def release(session_id: str, now: float) -> bool:
        conv = await asyncio.to_thread(conversations.get_conversation, session_id)
        if (
            run_release.release_seconds() <= 0
            or conv is None
            or not run_release.RunnerRelease.releasable(conv)
            or conv.updated_at > now - RECENT_SECONDS
            or run_release.pending(session_id)
        ):
            return False
        run_release.schedule(session_id, delay=0)
        return True

    return SessionRetention(
        conversations,
        scheduled_tasks,
        notifications.projects,
        notifications.tickets,
        archive=archive,
        release=release,
    )
