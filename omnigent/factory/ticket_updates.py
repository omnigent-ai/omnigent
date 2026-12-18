"""Authorized ticket watermarks on the Factory browser updates socket.

Local writes wake a socket promptly. Its normal rescan also sees writes from other
replicas, using bounded primary-key reads without loading activity or ticket text.

A deployment that pushes other replicas' writes as activity hints turns that rescan
off. One sweep per process then rereads every open socket's watched tickets about
once a minute, batched by project, as a safety net for a lost hint.
"""

from __future__ import annotations

import asyncio
import bisect
import contextlib
import contextvars
import json
import logging
import math
import time
from collections import defaultdict
from collections.abc import AsyncGenerator, Callable
from itertools import islice
from typing import Any, TypeVar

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
SWEEP_INTERVAL_S = 60.0
# Projects one sweep pass reads; the rest wait for the next pass.
SWEEP_PROJECTS_PER_PASS = 100
_logger = logging.getLogger(__name__)
_T = TypeVar("_T")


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
        # The request's context, so the sweep reads as this socket's own rescan would.
        self._context = contextvars.copy_context()
        # project -> (tickets the sweep read, their positions), until the socket sends them.
        self._swept: dict[str, tuple[frozenset[str], dict[str, int]]] = {}
        self._read_needed = False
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
            self._read_needed = True
            self._wake.set()

    def offer(
        self, project_id: str, ticket_ids: frozenset[str], positions: dict[str, int]
    ) -> None:
        """Hand over a sweep's read of *ticket_ids* in *project_id*; the socket sends it.

        Called on the loop, so a slow client never holds up the sweep for other sockets.
        """
        if self._closed:
            return
        self._swept[project_id] = (ticket_ids, positions)
        self._wake.set()

    @property
    def workspace_id(self) -> int:
        return self._workspace

    @property
    def user_id(self) -> str | None:
        return self._user_id

    def in_context(self, call: Callable[..., _T], *args: Any) -> _T:
        """Run *call* in this socket's request context, as its own rescan would."""
        return self._context.copy().run(call, *args)

    def take_read_needed(self) -> bool:
        needed, self._read_needed = self._read_needed, False
        return needed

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

    def watched_projects(self) -> dict[str, list[str]]:
        projects: dict[str, list[str]] = defaultdict(list)
        for project_id, ticket_id in self._watched:
            projects[project_id].append(ticket_id)
        return projects

    async def frames(
        self, *, snapshot: bool = False, read: bool = True
    ) -> AsyncGenerator[dict[str, Any], None]:
        """Frames for watched tickets whose position moved or that went away.

        With *read*, every watched project is read now and any pending sweep result is
        dropped as older. Without it, only what the sweep handed over is sent.
        """
        swept, self._swept = self._swept, {}
        for project_id, ticket_ids in self.watched_projects().items():
            if read:
                try:
                    positions = await asyncio.to_thread(
                        self._read_positions, project_id, ticket_ids
                    )
                except Exception:
                    _logger.warning(
                        "Ticket activity read failed; retrying next scan", exc_info=True
                    )
                    continue
                covered = frozenset(ticket_ids)
            elif project_id in swept:
                covered, positions = swept[project_id]
            else:
                continue
            for ticket_id in ticket_ids:
                key = (project_id, ticket_id)
                # A ticket watched after the sweep read its project waits for the next read.
                if ticket_id not in covered or key not in self._watched:
                    continue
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
        if not self.may_read(project_id):
            return {}
        return self._runtime.tickets.newest_positions(project_id, ticket_ids)

    def may_read(self, project_id: str) -> bool:
        """Whether this socket's user may still read *project_id*; ``False`` means removed."""
        try:
            project_access(self._runtime, project_id, self._user_id)
        except OmnigentError as error:
            if error.code != ErrorCode.NOT_FOUND:
                raise
            return False
        return True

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


async def _sweep_seconds(state: Any) -> float | None:
    """The deployment's sweep interval, or ``SWEEP_INTERVAL_S``; ``None`` turns it off.

    A deployment may set ``app.state.factory_updates_sweep_seconds`` to a callable, read
    off the event loop before each pass. A negative value turns the sweep off; zero, a
    non-number or a failed read keeps the default.
    """
    read = getattr(state, "factory_updates_sweep_seconds", None)
    if read is None:
        return SWEEP_INTERVAL_S
    try:
        return seconds_or_off(await asyncio.to_thread(read), SWEEP_INTERVAL_S)
    except Exception:
        _logger.warning("Could not read the Factory updates sweep interval", exc_info=True)
        return SWEEP_INTERVAL_S


def _read_project(
    runtime: FactoryRuntime, project_id: str, members: dict[SocketTickets, list[str]]
) -> dict[SocketTickets, tuple[frozenset[str], dict[str, int]]]:
    """One access check per user and one position read for every socket on *project_id*."""
    allowed: dict[str | None, bool] = {}
    for member in members:
        if member.user_id not in allowed:
            allowed[member.user_id] = member.in_context(member.may_read, project_id)
    wanted = sorted(
        {ticket for member, ids in members.items() if allowed[member.user_id] for ticket in ids}
    )
    positions: dict[str, int] = {}
    if wanted:
        reader = next(member for member in members if allowed[member.user_id])
        positions = reader.in_context(runtime.tickets.newest_positions, project_id, wanted)
    return {
        member: (frozenset(ids), positions if allowed[member.user_id] else {})
        for member, ids in members.items()
    }


class TicketSweep:
    """One process's safety-net reread for the updates sockets whose rescan is off.

    It runs only while such a socket is open. Each pass groups their watched tickets by
    project, checks access once per user and reads positions once per project, then
    hands each socket its part to send. A pass reads at most ``SWEEP_PROJECTS_PER_PASS``
    projects; the next pass continues after the last one.
    """

    def __init__(self, state: Any) -> None:
        self._state = state
        self._members: dict[SocketTickets, None] = {}
        self._task: asyncio.Task[None] | None = None
        self._after: tuple[int, str] | None = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def join(self, tickets: SocketTickets) -> None:
        self._members[tickets] = None
        if not self.running:
            self._task = asyncio.create_task(self._run(), name="factory-updates-sweep")

    def leave(self, tickets: SocketTickets) -> None:
        self._members.pop(tickets, None)
        if not self._members and self._task is not None:
            self._task.cancel()
            self._task = None

    async def _run(self) -> None:
        while self._members:
            seconds = await _sweep_seconds(self._state)
            await asyncio.sleep(SWEEP_INTERVAL_S if seconds is None else seconds)
            if seconds is None or not self._members:
                continue
            try:
                await self.sweep()
            except Exception:
                _logger.warning("Factory updates sweep failed; retrying next pass", exc_info=True)

    async def sweep(self) -> None:
        groups: dict[tuple[int, str], dict[SocketTickets, list[str]]] = defaultdict(dict)
        for member in list(self._members):
            for project_id, ticket_ids in member.watched_projects().items():
                groups[(member.workspace_id, project_id)][member] = ticket_ids
        keys = sorted(groups)
        start = 0 if self._after is None else bisect.bisect_right(keys, self._after)
        batch = keys[start : start + SWEEP_PROJECTS_PER_PASS]
        self._after = batch[-1] if batch and start + len(batch) < len(keys) else None
        for key in batch:
            members = groups[key]
            runtime = next(iter(members))._runtime
            try:
                results = await asyncio.to_thread(_read_project, runtime, key[1], members)
            except Exception:
                _logger.warning(
                    "Ticket activity sweep read failed; retrying next pass", exc_info=True
                )
                continue
            for member, (ticket_ids, positions) in results.items():
                member.offer(key[1], ticket_ids, positions)


def _sweep_for(state: Any) -> TicketSweep:
    sweep = getattr(state, "factory_updates_sweep", None)
    if sweep is None:
        sweep = TicketSweep(state)
        state.factory_updates_sweep = sweep
    return sweep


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

        async def emit(*, snapshot: bool = False, read: bool = True) -> None:
            async with contextlib.aclosing(tickets.frames(snapshot=snapshot, read=read)) as frames:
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

        sweep = _sweep_for(websocket.app.state)

        def follow(interval: float | None) -> None:
            # With the rescan off, the process's sweep rereads this socket's tickets.
            if interval is None:
                sweep.join(tickets)
            else:
                sweep.leave(tickets)

        async def ticker() -> None:
            # Each read is due a fixed time after the previous read started, whatever it took.
            read_at = time.monotonic()
            interval = await _rescan_seconds(websocket.app.state)
            follow(interval)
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
                    follow(interval)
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
                    # A hint rereads; a sweep's handover is sent without another read.
                    await emit(read=tickets.take_read_needed())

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
            sweep.leave(tickets)
            tickets.close()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            with contextlib.suppress(RuntimeError):
                await websocket.close()

    return router
