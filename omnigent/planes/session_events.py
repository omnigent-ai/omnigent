"""A bounded, best-effort sender for session-plane events."""

import asyncio
import contextlib
import logging
import threading
from collections import defaultdict, deque
from collections.abc import Callable
from itertools import batched

from omnigent.db.db_models import current_workspace_id, workspace_scope
from omnigent.planes.api import (
    SessionEvent,
    SessionEvents,
    SessionEventsRequest,
    SessionEventsUnsupported,
)

_logger = logging.getLogger(__name__)
QUEUE_MAX = 1_000
BATCH_MAX = 50
FLUSH_SECONDS = 1.0
SEND_TIMEOUT_SECONDS = 2.0


class SessionEventSender:
    """Keep recent events while a slow or unreachable project plane catches up.

    Producers may run on hook threads. Only the owning event loop drains the queue.
    A failed batch is discarded; it is never retried and cannot count costs twice.
    """

    def __init__(
        self,
        receiver: SessionEvents,
        *,
        enabled: Callable[[str], bool] | None = None,
        fallback: SessionEvents | None = None,
    ) -> None:
        self._receiver = receiver
        self._enabled = enabled
        self._fallback = fallback
        self._probe_target: tuple[int, str] | None = None
        self._queue: deque[tuple[int, str, SessionEvent]] = deque()
        self._lock = threading.Lock()
        self._flush_lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task[None] | None = None
        self._closed = False
        self.dropped = 0
        self.lost = 0

    def start(self) -> None:
        """Start the timer on the server's event loop."""
        self._loop = asyncio.get_running_loop()
        self._task = asyncio.create_task(self._run(), name="plane-session-events")

    def enqueue(self, project_id: str, event: SessionEvent) -> None:
        """Queue an already gated event without waiting for the remote plane."""
        with self._lock:
            if self._closed:
                return
            if len(self._queue) == QUEUE_MAX:
                self._queue.popleft()
                self.dropped += 1
            self._queue.append((current_workspace_id(), project_id, event))
            ready = len(self._queue) >= BATCH_MAX
        loop = self._loop
        if ready and loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(self._wake.set)

    def remote_ready(self, project_id: str | None) -> bool:
        """Keep local dispatch until a background probe advertises event support."""
        if project_id is None:
            return False
        self._probe_target = (current_workspace_id(), project_id)
        ready = self._receiver.ready()
        if not ready and self._loop is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._wake.set)
        return ready

    async def flush(self) -> None:
        """Send the current queue in bounded batches grouped by workspace and project."""
        async with self._flush_lock:
            target = self._probe_target
            self._probe_target = None
            if target is not None:
                workspace, project = target
                try:
                    with workspace_scope(workspace):
                        if self._enabled is None or await asyncio.to_thread(
                            self._enabled, project
                        ):
                            await self._receiver.probe(project)
                except Exception:
                    _logger.exception("Session event capability refresh failed")
            with self._lock:
                pending = list(self._queue)
                self._queue.clear()
            groups: dict[tuple[int, str], list[SessionEvent]] = defaultdict(list)
            retained: list[tuple[int, str, SessionEvent]] = []
            for workspace, project, event in pending:
                groups[workspace, project].append(event)
            for (workspace, project), events in groups.items():
                for batch in batched(events, BATCH_MAX):
                    try:
                        with workspace_scope(workspace):
                            if self._enabled is not None and not await asyncio.to_thread(
                                self._enabled, project
                            ):
                                break
                        async with asyncio.timeout(SEND_TIMEOUT_SECONDS):
                            await self._receiver.send(
                                project,
                                SessionEventsRequest(workspace_id=workspace, events=list(batch)),
                            )
                    except SessionEventsUnsupported:
                        if self._fallback is None:
                            retained.extend((workspace, project, event) for event in batch)
                            _logger.warning("Unsupported session event batch retained for retry")
                        else:
                            try:
                                await self._fallback.send(
                                    project,
                                    SessionEventsRequest(
                                        workspace_id=workspace, events=list(batch)
                                    ),
                                )
                            except Exception:
                                self.lost += len(batch)
                                _logger.exception("Local session event fallback failed")
                    except Exception:
                        self.lost += len(batch)
                        _logger.warning("A session event batch was lost", exc_info=True)
            with self._lock:
                if not self._closed:
                    self._queue.extendleft(reversed(retained))
                    while len(self._queue) > QUEUE_MAX:
                        self._queue.popleft()
                        self.dropped += 1

    async def _run(self) -> None:
        while True:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), FLUSH_SECONDS)
            self._wake.clear()
            await self.flush()

    def close(self) -> None:
        """Discard queued hints at shutdown; their effects are allowed to be lost."""
        with self._lock:
            self._closed = True
            self._queue.clear()
        loop, task = self._loop, self._task
        if loop is not None and task is not None and not loop.is_closed():
            loop.call_soon_threadsafe(task.cancel)

    async def stop(self) -> None:
        """Stop the timer and wait for an in-flight send to be cancelled."""
        self.close()
        if self._task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
