"""Archive older automation run sessions without deleting their history."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from omnigent.db.account_authority import account_authority_scope
from omnigent.db.db_models import workspace_scope
from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.server.host_registry import host_owner_scope
from omnigent.stores.conversation_store import SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY

if TYPE_CHECKING:
    from omnigent.entities import Conversation, ScheduledTask
    from omnigent.stores.conversation_store import ConversationStore
    from omnigent.stores.scheduled_task_store import ScheduledTaskStore

_logger = logging.getLogger(__name__)

KEEP = 5
SWEEP_SECONDS = 600.0
RECENT_SECONDS = 60 * 60
TASK_PAGE = 20
RUN_PAGE = 100
RUN_PAGES_MAX = 5
ARCHIVE_MAX = 50


@dataclass
class SweepResult:
    """The sessions archived during a bounded sweep pass."""

    archived: list[str] = field(default_factory=list)


@dataclass
class _RunCursor:
    after: str | None = None
    kept: set[str] = field(default_factory=set)


@dataclass
class _CandidateFailures:
    count: int = 0
    first_error: str = ""


def archivable(conv: Conversation | None, now: float) -> bool:
    """Whether a scheduler-created session is idle and quiet enough for a pin check."""
    return (
        conv is not None
        and SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY in (conv.labels or {})
        and not conv.archived
        and conv.live_status not in ("running", "waiting")
        and not conv.pending_elicitation_count
        and not conv.background_work_running
        and conv.updated_at <= now - RECENT_SECONDS
    )


class SessionRetention:
    """Visit a bounded page of automations and a bounded slice of each one's runs."""

    def __init__(
        self,
        conversations: ConversationStore,
        scheduled_tasks: ScheduledTaskStore,
        *,
        archive: Callable[[ScheduledTask, Conversation], Awaitable[bool]],
        identity: Callable[[ScheduledTask], Any] | None = None,
        keep_project: Callable[[str], bool] | None = None,
    ) -> None:
        self._conversations = conversations
        self._scheduled_tasks = scheduled_tasks
        self._archive = archive
        self._identity = identity
        self._keep_project = keep_project
        self._after_task: tuple[int, str] | None = None
        self._runs: WorkspaceScopedCache[str, _RunCursor] = WorkspaceScopedCache()

    async def sweep(self, *, now: float) -> SweepResult:
        """Process one task page, continuing older run pages on later visits."""
        result = SweepResult()
        targets = await asyncio.to_thread(
            self._scheduled_tasks.list_retention_targets, after=self._after_task, limit=TASK_PAGE
        )
        failures = _CandidateFailures()
        try:
            for workspace_id, task_id in targets:
                self._after_task = (workspace_id, task_id)
                try:
                    with workspace_scope(workspace_id):
                        task = await asyncio.to_thread(self._scheduled_tasks.get, task_id)
                        if task is None or task.kind != "automation":
                            continue
                        async with self._owner(task):
                            await self._sweep_task(task, now, result, failures)
                except Exception:
                    _logger.exception("Session retention deferred for automation %s", task_id)
                if len(result.archived) >= ARCHIVE_MAX:
                    return result
            if len(targets) < TASK_PAGE:
                self._after_task = None
            return result
        finally:
            if failures.count:
                _logger.warning(
                    "Session retention deferred for %d candidates; first failure: %s",
                    failures.count,
                    failures.first_error,
                )

    @contextlib.asynccontextmanager
    async def _owner(self, task: ScheduledTask) -> AsyncIterator[None]:
        async with contextlib.AsyncExitStack() as stack:
            if self._identity is not None:
                await stack.enter_async_context(self._identity(task))
            stack.enter_context(account_authority_scope(task.user_id, task.account_generation))
            stack.enter_context(host_owner_scope(task.user_id, task.account_generation))
            yield

    async def _sweep_task(
        self, task: ScheduledTask, now: float, result: SweepResult, failures: _CandidateFailures
    ) -> None:
        cursor = self._runs.setdefault(task.id, _RunCursor())
        newest, newest_after = await asyncio.to_thread(
            self._scheduled_tasks.list_runs, task.id, limit=RUN_PAGE
        )
        protected = set(
            list(dict.fromkeys(run.conversation_id for run in newest if run.conversation_id))[
                :KEEP
            ]
        )
        protected.update(cursor.kept)
        if task.session_id:
            protected.add(task.session_id)
        for page_number in range(RUN_PAGES_MAX):
            if cursor.after is None and page_number == 0:
                runs, after = newest, newest_after
            else:
                runs, after = await asyncio.to_thread(
                    self._scheduled_tasks.list_runs,
                    task.id,
                    limit=RUN_PAGE,
                    after_id=cursor.after,
                )
            for run in runs:
                session_id = run.conversation_id
                if not session_id:
                    continue
                if len(cursor.kept) < KEEP:
                    cursor.kept.add(session_id)
                    protected.add(session_id)
                if session_id in protected:
                    continue
                try:
                    if await self._archive_candidate(task, session_id, now):
                        result.archived.append(session_id)
                except Exception as exc:  # noqa: BLE001 — one store failure must not stop a pass
                    if not failures.count:
                        failures.first_error = f"{type(exc).__name__}: {exc}"
                    failures.count += 1
                if len(result.archived) >= ARCHIVE_MAX:
                    return
            cursor.after = after
            if after is None:
                self._runs.pop(task.id, None)
                break

    async def _archive_candidate(self, task: ScheduledTask, session_id: str, now: float) -> bool:
        conv = await asyncio.to_thread(
            self._conversations.get_conversation,
            session_id,
            label_keys=(SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY,),
        )
        if (
            not archivable(conv, now)
            or await asyncio.to_thread(self._conversations.has_pins, session_id)
            or await self._run_open(session_id)
        ):
            return False
        assert conv is not None
        if (
            conv.project_id
            and self._keep_project is not None
            and await asyncio.to_thread(self._keep_project, conv.project_id)
        ):
            return False
        current = await asyncio.to_thread(self._scheduled_tasks.get, task.id)
        if current is None or current.session_id == session_id:
            return False
        if not await self._archive(task, conv):
            return False
        current = await asyncio.to_thread(self._scheduled_tasks.get, task.id)
        if current is not None and current.session_id == session_id:
            await asyncio.to_thread(self._conversations.restore_retention_archive, session_id)
            return False
        return True

    async def _run_open(self, session_id: str) -> bool:
        store = self._scheduled_tasks
        return bool(
            await asyncio.to_thread(store.get_running_run_by_conversation, session_id)
            or await asyncio.to_thread(store.has_starting_run_for_conversation, session_id)
        )

    async def run(self) -> None:
        """Sweep every ten minutes until the server shuts down."""
        while True:
            await asyncio.sleep(SWEEP_SECONDS)
            try:
                await self.sweep(now=time.time())
            except Exception:
                _logger.exception("Session retention sweep deferred")


def for_app(
    app: Any,
    conversations: ConversationStore,
    *,
    identity: Callable[[ScheduledTask], Any] | None = None,
) -> SessionRetention:
    """Use the owner-authorized archive without stopping the session's runner."""
    from starlette.requests import Request

    from omnigent.server.auth import RESERVED_USER_LOCAL

    async def archive(task: ScheduledTask, conv: Conversation) -> bool:
        request = Request({"type": "http", "app": app, "headers": []})
        return await app.state.session_archive(
            request, task.user_id or RESERVED_USER_LOCAL, conv.id, expected=conv
        )

    factory = getattr(app.state, "factory", None)
    return SessionRetention(
        conversations,
        app.state.scheduled_task_store,
        archive=archive,
        identity=identity,
        keep_project=factory.session_events_open if factory is not None else None,
    )
