"""Defer agent-requested compaction until the calling session's turn ends."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Collection
from typing import Any

from fastapi.responses import Response

_logger = logging.getLogger(__name__)


class SessionCompactionBusy(Exception):
    """The session became busy before compaction acquired the ingest gate."""


class SessionCompactionQueue:
    """Keep one compaction request per session until its turn settles.

    The compact callback must check activity again under the runner's ingest
    gate and raise :class:`SessionCompactionBusy` if another turn started.
    """

    def __init__(
        self,
        *,
        compact: Callable[[str], Awaitable[Response]],
        busy: Callable[[str], bool],
        harness: Callable[[str], str | None],
        supported_harnesses: Collection[str],
        on_error: Callable[[str, Response | Exception], None],
        poll_interval_s: float = 0.25,
        turn_wait_timeout_s: float = 60 * 60,
    ) -> None:
        """Bind the runner's activity checks, control dispatch, and failure reporting."""
        self._compact = compact
        self._busy = busy
        self._harness = harness
        self._supported_harnesses = frozenset(supported_harnesses)
        self._on_error = on_error
        self._poll_interval_s = poll_interval_s
        self._turn_wait_timeout_s = turn_wait_timeout_s
        self._tasks: dict[str, asyncio.Task[None]] = {}

    @property
    def has_pending(self) -> bool:
        """Whether queued or dispatching compaction must keep the runner alive."""
        return bool(self._tasks)

    def request(self, session_id: str) -> dict[str, Any]:
        """Queue compaction without awaiting the turn that requested it."""
        if self._harness(session_id) not in self._supported_harnesses:
            return {
                "session_id": session_id,
                "error": "Compaction is unavailable for this harness.",
            }
        pending = self._tasks.get(session_id)
        if pending is not None and pending.cancelling():
            return {"session_id": session_id, "error": "Compaction is being cancelled."}
        already_queued = pending is not None
        if not already_queued:
            self._tasks[session_id] = asyncio.create_task(
                self._run(session_id), name=f"session-compact-{session_id}"
            )
        return {
            "session_id": session_id,
            "status": "queued",
            "already_queued": already_queued,
            "message": "Compaction runs after this turn ends. Finish the current turn now.",
        }

    async def _run(self, session_id: str) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._turn_wait_timeout_s
        try:
            while True:
                if loop.time() >= deadline:
                    raise TimeoutError("Compaction did not reach an idle turn.")
                if self._busy(session_id):
                    await asyncio.sleep(self._poll_interval_s)
                    continue
                if self._harness(session_id) not in self._supported_harnesses:
                    raise RuntimeError("Compaction is unavailable for this harness.")
                try:
                    response = await self._compact(session_id)
                except SessionCompactionBusy:
                    await asyncio.sleep(self._poll_interval_s)
                    continue
                if response.status_code != 200:
                    self._report_error(session_id, response)
                return
        except Exception as error:  # noqa: BLE001 - report background control failures.
            self._report_error(session_id, error)
        finally:
            if self._tasks.get(session_id) is asyncio.current_task():
                self._tasks.pop(session_id, None)

    def _report_error(self, session_id: str, error: Response | Exception) -> None:
        try:
            self._on_error(session_id, error)
        except Exception:
            _logger.exception(
                "Could not report deferred compaction failure", extra={"session_id": session_id}
            )

    async def cancel(self, session_id: str) -> None:
        """Cancel and await a session's queued or dispatching compaction."""
        task = self._tasks.get(session_id)
        if task is not None:
            if not task.cancelling():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            if self._tasks.get(session_id) is task:
                self._tasks.pop(session_id, None)

    async def cancel_all(self) -> None:
        """Cancel and await every retained compaction task during shutdown."""
        tasks = dict(self._tasks)
        for task in tasks.values():
            if not task.cancelling():
                task.cancel()
        await asyncio.gather(*tasks.values(), return_exceptions=True)
        for session_id, task in tasks.items():
            if self._tasks.get(session_id) is task:
                self._tasks.pop(session_id, None)
