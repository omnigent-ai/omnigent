"""A bounded, request-seeded ticket fill queue, with one worker per runtime."""

from __future__ import annotations

import asyncio
import contextvars
import logging
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from typing import TYPE_CHECKING

from omnigent.db.db_models import current_workspace_id, workspace_scope
from omnigent.entities import Project
from omnigent.factory.ticket_store import encode_ticket_filter_readiness, ticket_filters_ready

if TYPE_CHECKING:
    from omnigent.factory.runtime import FactoryRuntime

_logger = logging.getLogger(__name__)
PENDING_PROJECTS_MAX = 100
FAILURE_RETRY_SECONDS = 30.0


class TicketFilterBackfill:
    """Queue only already-authorized projects; failed passes restart on their next visit."""

    def __init__(
        self, factory: FactoryRuntime, *, monotonic: Callable[[], float] = time.monotonic
    ) -> None:
        self._factory = factory
        self._pending: deque[tuple[int, str, str | None]] = deque()
        self._keys: set[tuple[int, str]] = set()
        self._task: asyncio.Task[None] | None = None
        self._closed = False
        self._monotonic = monotonic
        self._retry_after: OrderedDict[tuple[int, str], float] = OrderedDict()

    def enqueue(self, project: Project) -> None:
        """Runs on the request's event loop, after its access gate, without a query."""
        if (
            self._closed
            or not self._factory.enabled_for(project.user_id)
            or ticket_filters_ready(project.config)
        ):
            return
        key = (current_workspace_id(), project.id)
        if key in self._keys or len(self._keys) >= PENDING_PROJECTS_MAX:
            return
        if self._retry_after.get(key, 0) > self._monotonic():
            return
        if encode_ticket_filter_readiness(project.config) is None:
            return
        self._retry_after.pop(key, None)
        self._keys.add(key)
        self._pending.append((*key, project.user_id))
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), context=contextvars.Context())

    def close(self) -> None:
        """Stop between batches, allowing an in-flight database transaction to finish."""
        self._closed = True

    async def stop(self) -> None:
        """Join the worker before the server releases its stores."""
        self.close()
        if self._task is not None:
            await self._task

    async def _run(self) -> None:
        while self._pending and not self._closed:
            workspace, project_id, owner = self._pending.popleft()
            try:
                after = None
                while not self._closed:
                    with workspace_scope(workspace):
                        progress = await asyncio.to_thread(
                            self._factory.tickets.backfill_filter_columns,
                            project_id,
                            after=after,
                            enabled=lambda owner=owner: (
                                self._factory.may_be_enabled() and self._factory.enabled_for(owner)
                            ),
                            enabled_for=self._factory.enabled_for,
                        )
                    if progress is None or progress.ready:
                        break
                    after = progress.next_cursor
            except Exception:
                key = (workspace, project_id)
                self._retry_after[key] = self._monotonic() + FAILURE_RETRY_SECONDS
                if len(self._retry_after) > PENDING_PROJECTS_MAX:
                    self._retry_after.popitem(last=False)
                _logger.exception("Ticket filter backfill deferred")
            finally:
                self._keys.discard((workspace, project_id))
        if self._closed:
            self._pending.clear()
            self._keys.clear()
