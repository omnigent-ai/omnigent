"""Stop a finished scheduled run's runner once its session settles.

A run's session keeps its runner, harness and helper processes after its turn
ends, until the runner's own idle timeout. Automations that fire often, and role
automations that open a new side chat on every run, would otherwise pile those
processes up on the host. Only sessions the scheduler created are released, and
not one that someone starts using once the run has settled. A later message or
the next run starts the runner again, as after a host restart.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.stores.conversation_store import (
    PERSON_CONTINUED_LABEL_KEY as PERSON_CONTINUED_LABEL_KEY,
)
from omnigent.stores.conversation_store import (
    SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY,
    runner_seen_is_fresh,
)

if TYPE_CHECKING:
    from omnigent.entities import Conversation
    from omnigent.stores.conversation_store import ConversationStore
    from omnigent.stores.scheduled_task_store import ScheduledTaskStore

_logger = logging.getLogger(__name__)

DEFAULT_RELEASE_SECONDS = 120.0
# Seconds between settle checks, and how many settled checks in a row a release needs.
POLL_SECONDS = 15.0
SETTLED_POLLS = 2
# A run still busy after this long is left to the runner's own idle timeout.
WAIT_SECONDS = 6 * 60 * 60
_RUNNER_PAGE = 200


def created_by_scheduler(conv: Conversation) -> bool:
    """Whether the scheduler created *conv* for a run, rather than a person picking it."""
    return SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY in (conv.labels or {})


class RunnerRelease:
    """Waits for each finished run's session to settle, then stops its runner.

    :param conversations: Conversation store.
    :param scheduled_tasks: Scheduled-task store, to tell whether a new run started.
    :param settled: Whether a session and every session on its runner are idle.
    :param owns_runner: Whether stopping the session's host runner affects only it.
    :param stop: Stops the session's harness and its host runner.
    """

    def __init__(
        self,
        conversations: ConversationStore,
        scheduled_tasks: ScheduledTaskStore,
        *,
        settled: Callable[[Conversation], Awaitable[bool]],
        owns_runner: Callable[[Conversation], Awaitable[bool]],
        stop: Callable[[Conversation], Awaitable[bool]],
        poll_seconds: float = POLL_SECONDS,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._conversations = conversations
        self._scheduled_tasks = scheduled_tasks
        self._settled = settled
        self._owns_runner = owns_runner
        self._stop = stop
        self._poll_seconds = poll_seconds
        self._sleep = sleep
        self._monotonic = monotonic
        self._pending: WorkspaceScopedCache[str, asyncio.Task[bool]] = WorkspaceScopedCache()

    def schedule(self, conversation_id: str, *, delay: float | None = None) -> None:
        """Release *conversation_id*'s runner once it settles; a repeat request keeps the first."""
        current = self._pending.get(conversation_id)
        if current is not None and not current.done():
            return
        task = asyncio.create_task(
            self.release_when_settled(
                conversation_id, delay=DEFAULT_RELEASE_SECONDS if delay is None else delay
            ),
            name=f"scheduled-run-release:{conversation_id}",
        )
        self._pending[conversation_id] = task

        def _done(finished: asyncio.Task[bool]) -> None:
            if self._pending.get(conversation_id) is finished:
                del self._pending[conversation_id]
            if not finished.cancelled() and finished.exception() is not None:
                _logger.warning(
                    "Releasing the runner of scheduled run session %s failed",
                    conversation_id,
                    exc_info=finished.exception(),
                    extra={"session_id": conversation_id},
                )

        task.add_done_callback(_done)

    def cancel_all(self) -> None:
        """Drop every waiting release, as on server shutdown."""
        for task in self._pending.all_values():
            task.cancel()

    def pending(self, conversation_id: str) -> bool:
        """Whether a release is waiting for *conversation_id* to settle."""
        task = self._pending.get(conversation_id)
        return task is not None and not task.done()

    async def release_when_settled(self, conversation_id: str, *, delay: float) -> bool:
        """Stop the runner after the session stays settled for *delay* seconds.

        :returns: ``True`` when the runner was stopped.
        """
        settled_at: tuple[int, int | None] | None = None
        settled_since: float | None = None
        deadline = self._monotonic() + WAIT_SECONDS
        settled_polls = 0
        runner_id: str | None = None
        while True:
            conv = await asyncio.to_thread(self._conversations.get_conversation, conversation_id)
            if not self.releasable(conv):
                return False
            assert conv is not None
            if runner_id is not None and conv.runner_id != runner_id:
                return False
            runner_id = conv.runner_id
            fingerprint = (conv.updated_at, conv.next_position)
            if await self._run_open(conversation_id) or not await self._settled(conv):
                settled_at = None
                settled_since = None
                settled_polls = 0
            else:
                if settled_at != fingerprint or settled_since is None:
                    settled_at = fingerprint
                    settled_since = self._monotonic()
                    settled_polls = 0
                settled_polls += 1
                if settled_polls >= SETTLED_POLLS and self._monotonic() - settled_since >= delay:
                    if not await self._owns_runner(conv) or not await self._runner_is_its_own(
                        conv
                    ):
                        return False
                    latest = await asyncio.to_thread(
                        self._conversations.get_conversation, conversation_id
                    )
                    if (
                        not self.releasable(latest)
                        or latest is None
                        or latest.runner_id != runner_id
                    ):
                        return False
                    if (
                        not await self._run_open(conversation_id)
                        and (latest.updated_at, latest.next_position) == settled_at
                        and await self._settled(latest)
                    ):
                        break
                    settled_at = None
                    settled_since = None
                    settled_polls = 0
            if self._monotonic() >= deadline:
                return False
            wait = self._poll_seconds
            if settled_since is not None:
                wait = max(self._poll_seconds, delay - (self._monotonic() - settled_since))
            await self._sleep(min(wait, deadline - self._monotonic()))
        stopped = await self._stop(conv)
        _logger.info(
            "Released runner %s of finished scheduled run session %s (confirmed=%s)",
            conv.runner_id,
            conversation_id,
            stopped,
            extra={"session_id": conversation_id},
        )
        return stopped

    @staticmethod
    def releasable(conv: Conversation | None) -> bool:
        """Whether *conv* is a live, scheduler-created session nobody is answering a prompt in."""
        return (
            conv is not None
            and not conv.archived
            and bool(conv.host_id)
            and bool(conv.runner_id)
            and created_by_scheduler(conv)
            and PERSON_CONTINUED_LABEL_KEY not in conv.labels
            and runner_seen_is_fresh(conv.runner_last_seen)
            and not conv.pending_elicitation_count
        )

    async def _run_open(self, conversation_id: str) -> bool:
        store = self._scheduled_tasks
        if await asyncio.to_thread(store.get_running_run_by_conversation, conversation_id):
            return True
        return await asyncio.to_thread(store.has_starting_run_for_conversation, conversation_id)

    async def _runner_is_its_own(self, conv: Conversation) -> bool:
        """Whether only *conv* and its own sub-agents use its runner."""
        assert conv.runner_id is not None
        after: str | None = None
        while True:
            page = await asyncio.to_thread(
                self._conversations.list_runner_session_statuses,
                conv.runner_id,
                after=after,
                limit=_RUNNER_PAGE,
            )
            for session_id, _status in page:
                if session_id == conv.id:
                    continue
                other = await asyncio.to_thread(self._conversations.get_conversation, session_id)
                if other is not None:
                    if other.root_conversation_id == conv.id:
                        continue
                    ancestor = other
                    seen = {other.id}
                    while ancestor.parent_conversation_id not in (None, conv.id):
                        parent_id = ancestor.parent_conversation_id
                        if parent_id is None or parent_id in seen:
                            return False
                        seen.add(parent_id)
                        parent = await asyncio.to_thread(
                            self._conversations.get_conversation, parent_id
                        )
                        if parent is None:
                            return False
                        ancestor = parent
                    if ancestor.parent_conversation_id != conv.id:
                        return False
            if len(page) < _RUNNER_PAGE:
                return True
            after = page[-1][0]


_release: RunnerRelease | None = None
_loop: asyncio.AbstractEventLoop | None = None


def configure(release: RunnerRelease | None) -> None:
    """Install (or clear) the server's releaser; call it on the server's event loop."""
    global _release, _loop
    if _release is not None and _release is not release:
        _release.cancel_all()
    _release = release
    _loop = asyncio.get_running_loop() if release is not None else None


def schedule(conversation_id: str, *, delay: float | None = None) -> None:
    """Release *conversation_id*'s runner once it settles; a no-op until configured."""
    if _release is not None:
        _release.schedule(conversation_id, delay=delay)


def pending(conversation_id: str) -> bool:
    """Whether a release is already waiting for *conversation_id*."""
    return _release is not None and _release.pending(conversation_id)


def schedule_from_thread(conversation_id: str) -> None:
    """:func:`schedule` from a worker thread, keeping the caller's workspace scope."""
    loop = _loop
    if _release is None or loop is None or loop.is_closed():
        return
    context = contextvars.copy_context()
    loop.call_soon_threadsafe(schedule, conversation_id, context=context)


def for_app(
    app: Any,
    conversations: ConversationStore,
    scheduled_tasks: ScheduledTaskStore,
    *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> RunnerRelease:
    """Build the releaser a server app uses, stopping runners through its host tunnels."""
    from omnigent.runtime import pending_inputs
    from omnigent.server.routes import sessions as facade
    from omnigent.server.routes._sessions.common import (
        _session_background_task_count_cache,
        _session_status_cache,
    )
    from omnigent.server.routes._sessions.helpers import _owns_host_runner
    from omnigent.server.routes._sessions.orchestration import (
        _session_is_starting,
        _stop_host_runner_intentionally,
    )

    state = app.state

    async def settled(conv: Conversation) -> bool:
        if not conv.runner_id:
            return False
        after: str | None = None
        while True:
            page = await asyncio.to_thread(
                conversations.list_runner_session_statuses,
                conv.runner_id,
                after=after,
                limit=_RUNNER_PAGE,
            )
            for session_id, status in [(conv.id, conv.live_status), *page]:
                related = await asyncio.to_thread(conversations.get_conversation, session_id)
                if (
                    related is None
                    or _session_status_cache.get(session_id, status) in ("running", "waiting")
                    or _session_is_starting(session_id)
                    or related.pending_elicitation_count
                    or related.background_work_running
                    or _session_background_task_count_cache.get(session_id)
                    or pending_inputs.pending_ids(session_id)
                ):
                    return False
            if len(page) < _RUNNER_PAGE:
                return True
            after = page[-1][0]

    async def owns_runner(conv: Conversation) -> bool:
        return await _owns_host_runner(conv, conversations)

    async def stop(conv: Conversation) -> bool:
        assert conv.host_id is not None and conv.runner_id is not None
        # Ends the native pane first; the transcript stays with the harness for a resume.
        try:
            await facade._stop_session_via_runner(conv.id, getattr(state, "runner_router", None))
        except Exception:  # Stopping the runner below ends the pane too.
            _logger.debug(
                "Could not end the pane of %s before releasing its runner",
                conv.id,
                exc_info=True,
                extra={"session_id": conv.id},
            )
        return await _stop_host_runner_intentionally(
            conv.id,
            conv.host_id,
            conv.runner_id,
            getattr(state, "host_registry", None),
            conversations,
            host_session_recoverer=getattr(state, "host_session_recoverer", None),
        )

    return RunnerRelease(
        conversations,
        scheduled_tasks,
        settled=settled,
        owns_runner=owns_runner,
        stop=stop,
        sleep=sleep,
        monotonic=monotonic,
    )
