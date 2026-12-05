"""Authorized ticket watermarks on the shared browser updates socket.

Local writes wake a socket promptly. Its normal rescan also sees writes from other
replicas, using bounded primary-key reads without loading activity or ticket text.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections import defaultdict
from collections.abc import AsyncGenerator
from typing import Any

from starlette.websockets import WebSocket

from omnigent.db.db_models import current_workspace_id
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.access import project_access
from omnigent.factory.runtime import FactoryRuntime, TicketActivityChange
from omnigent.factory.ticket_store import parse_id
from omnigent.server.routes.scheduled_task_permissions import request_from_agent

MAX_WATCHED_TICKETS = 10
_logger = logging.getLogger(__name__)


class SocketTickets:
    """One loop-owned, bounded ticket watch set; writer threads only set its wake."""

    def __init__(self, runtime: FactoryRuntime, user_id: str | None) -> None:
        self._runtime = runtime
        self._user_id = user_id
        self._workspace = current_workspace_id()
        self._loop = asyncio.get_running_loop()
        self._wake = asyncio.Event()
        self._watched: dict[tuple[str, str], int | None] = {}
        self._closed = False
        self._unsubscribe = runtime.on_ticket_events(self._written)

    def _written(self, change: TicketActivityChange) -> None:
        if change.workspace_id == self._workspace:
            with contextlib.suppress(RuntimeError):
                self._loop.call_soon_threadsafe(self._changed, change)

    def _changed(self, change: TicketActivityChange) -> None:
        if not self._closed and (change.project_id, change.ticket_id) in self._watched:
            self._wake.set()

    def watch(self, message: dict[str, Any]) -> bool:
        if "tickets" not in message:
            return False
        tickets = message.get("tickets", [])
        watched: dict[tuple[str, str], int | None] = {}
        if isinstance(tickets, list):
            for ticket in tickets:
                if not isinstance(ticket, dict):
                    continue
                raw_project, raw_ticket = ticket.get("project_id"), ticket.get("ticket_id")
                if not isinstance(raw_project, str) or not isinstance(raw_ticket, str):
                    continue
                project_id = parse_id(raw_project)
                ticket_id = parse_id(raw_ticket)
                if project_id is not None and ticket_id is not None:
                    watched[(project_id, ticket_id)] = None
                if len(watched) == MAX_WATCHED_TICKETS:
                    break
        self._watched = watched
        return True

    async def frames(self, *, snapshot: bool = False) -> AsyncGenerator[dict[str, Any], None]:
        projects: dict[str, list[str]] = defaultdict(list)
        for project_id, ticket_id in self._watched:
            projects[project_id].append(ticket_id)
        for project_id, ticket_ids in projects.items():
            try:
                positions = await asyncio.to_thread(self._read_positions, project_id, ticket_ids)
            except Exception:
                _logger.warning("Ticket activity read failed; retrying next scan", exc_info=True)
                continue
            for ticket_id in ticket_ids:
                key = (project_id, ticket_id)
                previous = self._watched[key]
                position = positions.get(ticket_id)
                frame: dict[str, Any] = {"project_id": project_id, "ticket_id": ticket_id}
                if position is None:
                    yield {"type": "ticket_removed", **frame}
                    del self._watched[key]
                elif snapshot or previous is None or position > previous:
                    yield {"type": "ticket_activity", **frame, "position": position}
                    self._watched[key] = position

    def _read_positions(self, project_id: str, ticket_ids: list[str]) -> dict[str, int]:
        # Recheck even on idle ticks, so revocation does not wait for a write.
        try:
            project_access(self._runtime, project_id, self._user_id)
        except OmnigentError as error:
            if error.code != ErrorCode.NOT_FOUND:
                raise
            return {}
        return self._runtime.tickets.newest_positions(project_id, ticket_ids)

    async def wait(self) -> None:
        await self._wake.wait()
        self._wake.clear()

    def close(self) -> None:
        self._closed = True
        self._unsubscribe()


def socket_tickets(
    websocket: WebSocket, user_id: str | None, message: dict[str, Any]
) -> SocketTickets | None:
    """Create a watcher only while Factory is available to browser connections."""
    if not isinstance(message.get("tickets"), list) or not message["tickets"]:
        return None
    runtime = getattr(websocket.app.state, "factory", None)
    if runtime is None or not runtime.may_be_enabled() or request_from_agent(websocket):
        return None
    return SocketTickets(runtime, user_id)
