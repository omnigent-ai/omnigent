"""Authorized ticket watermarks on the Factory browser updates socket.

Local writes wake a socket promptly. Its normal rescan also sees writes from other
replicas, using bounded primary-key reads without loading activity or ticket text.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import time
from collections import defaultdict
from collections.abc import AsyncGenerator
from itertools import islice
from typing import Any

from fastapi import APIRouter, WebSocketException, status
from starlette.websockets import WebSocket, WebSocketDisconnect

from omnigent.db.db_models import current_workspace_id
from omnigent.debug_logging import set_current_user_id
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.access import FactoryAccess, project_access
from omnigent.factory.board_scan import seconds_or_off
from omnigent.factory.runtime import FactoryRuntime, TicketActivityHint
from omnigent.factory.ticket_store import parse_id
from omnigent.server.routes.scheduled_task_permissions import request_from_agent

RESCAN_INTERVAL_S = 4.0
HEARTBEAT_INTERVAL_S = 30.0
MAX_WATCHED_TICKETS = 10
MAX_WATCH_ENTRIES = 2 * MAX_WATCHED_TICKETS
_logger = logging.getLogger(__name__)


class SocketTickets:
    """One loop-owned, bounded ticket watch set; writer threads only set its wake."""

    def __init__(
        self, runtime: FactoryRuntime, user_id: str | None, *, project_id: str | None = None
    ) -> None:
        self._runtime = runtime
        self._user_id = user_id
        self._project_id = project_id
        self._workspace = current_workspace_id()
        self._loop = asyncio.get_running_loop()
        self._wake = asyncio.Event()
        self._watched: dict[tuple[str, str], int | None] = {}
        self._closed = False
        self._unsubscribe = runtime.on_ticket_activity(self._hinted)

    def _hinted(self, hint: TicketActivityHint) -> None:
        if hint.workspace_id == self._workspace:
            with contextlib.suppress(RuntimeError):
                self._loop.call_soon_threadsafe(self._changed, hint)

    def _changed(self, hint: TicketActivityHint) -> None:
        if self._closed:
            return
        if any(
            project_id == hint.project_id
            and (hint.ticket_ids is None or ticket_id in hint.ticket_ids)
            for project_id, ticket_id in self._watched
        ):
            self._wake.set()

    def watch(self, message: dict[str, Any]) -> bool:
        if "tickets" not in message:
            return False
        tickets = message.get("tickets", [])
        watched: dict[tuple[str, str], int | None] = {}
        if isinstance(tickets, list):
            # Drop the tail even if foreign or malformed entries leave room for more tickets.
            for ticket in islice(tickets, MAX_WATCH_ENTRIES):
                if not isinstance(ticket, dict):
                    continue
                raw_project, raw_ticket = ticket.get("project_id"), ticket.get("ticket_id")
                if not isinstance(raw_project, str) or not isinstance(raw_ticket, str):
                    continue
                project_id = parse_id(raw_project)
                ticket_id = parse_id(raw_ticket)
                if self._project_id is not None and project_id != self._project_id:
                    continue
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


async def _rescan_seconds(state: Any) -> float | None:
    """The deployment's rescan interval, read off the event loop, or ``RESCAN_INTERVAL_S``.

    A deployment may set ``app.state.factory_updates_rescan_seconds`` to a callable. Each
    socket reads it when it starts and again every ``HEARTBEAT_INTERVAL_S``. A negative
    value turns the rescan off (``None``): local writes still wake the socket and
    heartbeats continue. Zero, a non-number or a failed read keeps the default.
    """
    read = getattr(state, "factory_updates_rescan_seconds", None)
    if read is None:
        return RESCAN_INTERVAL_S
    try:
        return seconds_or_off(await asyncio.to_thread(read), RESCAN_INTERVAL_S)
    except Exception:
        _logger.warning("Could not read the Factory updates rescan interval", exc_info=True)
        return RESCAN_INTERVAL_S


def create_updates_router(access: FactoryAccess) -> APIRouter:
    """Serve bounded ticket watches independently of session-list reads.

    A watch replaces the ticket set; omitting tickets preserves it. Each watch
    acknowledges with an empty snapshot, followed by authorized activity or
    removal frames. Reconnecting clients resend their watches for fresh positions.
    """
    router = APIRouter()

    @router.websocket("/factory/updates")
    async def factory_updates(websocket: WebSocket) -> None:
        await serve(websocket)

    @router.websocket("/projects/{project_id}/factory/updates")
    async def project_factory_updates(websocket: WebSocket, project_id: str) -> None:
        parsed_project_id = parse_id(project_id)
        if parsed_project_id is None:
            raise WebSocketException(code=status.WS_1008_POLICY_VIOLATION)
        await serve(websocket, project_id=parsed_project_id)

    async def serve(websocket: WebSocket, *, project_id: str | None = None) -> None:
        runtime = getattr(websocket.app.state, "factory", None)
        if runtime is None or not runtime.may_be_enabled() or request_from_agent(websocket):
            raise WebSocketException(code=status.WS_1008_POLICY_VIOLATION)
        user_id = access.auth_provider.get_user_id(websocket) if access.auth_provider else None
        if access.permission_store is not None and user_id is None:
            raise WebSocketException(
                code=status.WS_1008_POLICY_VIOLATION, reason="authentication required"
            )
        set_current_user_id(user_id)
        await websocket.accept()
        tickets = SocketTickets(runtime, user_id, project_id=project_id)
        emit_lock = asyncio.Lock()
        last_sent = time.monotonic()

        async def send(frame: dict[str, Any]) -> None:
            nonlocal last_sent
            from omnigent.runtime import telemetry

            telemetry.record_message_payload(frame)
            telemetry.inject_trace_context(frame)
            await websocket.send_text(json.dumps(frame))
            last_sent = time.monotonic()

        async def emit(*, snapshot: bool = False) -> None:
            async with contextlib.aclosing(tickets.frames(snapshot=snapshot)) as frames:
                async for frame in frames:
                    await send(frame)

        async def reader() -> None:
            while True:
                try:
                    message = json.loads(await websocket.receive_text())
                except json.JSONDecodeError:
                    continue
                if not isinstance(message, dict) or message.get("type") != "watch":
                    continue
                async with emit_lock:
                    # Acknowledge the watch before its ticket watermarks, as on the session socket.
                    await send({"type": "snapshot", "items": []})
                    if tickets.watch(message):
                        await emit(snapshot=True)

        async def ticker() -> None:
            # Each read is due a fixed time after the previous read started, whatever it took.
            read_at = time.monotonic()
            interval = await _rescan_seconds(websocket.app.state)
            last_scan = time.monotonic()
            while True:
                # A slow rescan must not hold back the heartbeat the client's watchdog expects.
                due = min(
                    math.inf if interval is None else last_scan + interval,
                    last_sent + HEARTBEAT_INTERVAL_S,
                    read_at + HEARTBEAT_INTERVAL_S,
                )
                await asyncio.sleep(max(0.0, due - time.monotonic()))
                if time.monotonic() - read_at >= HEARTBEAT_INTERVAL_S:
                    read_at = time.monotonic()
                    interval = await _rescan_seconds(websocket.app.state)
                async with emit_lock:
                    if interval is not None and time.monotonic() - last_scan >= interval:
                        await emit()
                        last_scan = time.monotonic()
                    if time.monotonic() - last_sent >= HEARTBEAT_INTERVAL_S:
                        await send({"type": "heartbeat"})

        async def wakes() -> None:
            while True:
                await tickets.wait()
                async with emit_lock:
                    await emit()

        tasks = {asyncio.create_task(run()) for run in (reader, ticker, wakes)}
        try:
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            for task in done:
                error = task.exception()
                if error is not None and not isinstance(error, WebSocketDisconnect):
                    _logger.warning("Factory updates task failed", exc_info=error)
        finally:
            tickets.close()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            with contextlib.suppress(RuntimeError):
                await websocket.close()

    return router
