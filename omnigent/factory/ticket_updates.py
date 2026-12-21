"""Authorized ticket watermarks on the Factory browser updates socket.

Local writes wake a socket promptly. Its normal rescan also sees writes from other
replicas, using bounded primary-key reads without loading activity or ticket text.

A deployment that pushes other replicas' writes as activity hints turns that rescan
off. One sweep per process then rereads every open socket's watched tickets about
once a minute, batched by project, as a safety net for a lost hint.

A per-project socket may also opt in to project change frames with ``changes`` on its
watch message. ``settings_changed`` goes only to the project's owner. A process-wide
scanner finds settings writes made on other servers.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import logging
import math
import time
from collections import OrderedDict, defaultdict
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass
from itertools import islice
from typing import Any, TypeVar

from fastapi import APIRouter, WebSocketException, status
from starlette.websockets import WebSocket, WebSocketDisconnect

from omnigent.db.db_models import current_workspace_id
from omnigent.debug_logging import current_user_id_scope, set_current_user_id
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.access import (
    FactoryAccess,
    gated_project,
    may_read_project,
    project_access,
)
from omnigent.factory.board_scan import seconds_or_off
from omnigent.factory.project_settings import settings_digest
from omnigent.factory.runtime import (
    FactoryRuntime,
    SettingsHint,
    TicketActivityHint,
    factory_background_context,
)
from omnigent.factory.ticket_store import EVENT_PAGE_MAX, parse_id
from omnigent.server.routes.scheduled_task_permissions import request_from_agent

RESCAN_INTERVAL_S = 4.0
HEARTBEAT_INTERVAL_S = 30.0
MAX_WATCHED_TICKETS = 10
MAX_WATCH_ENTRIES = 2 * MAX_WATCHED_TICKETS
SWEEP_INTERVAL_S = 60.0
# One sweep pass's budgets, covering its preparation, reads and handovers; the rest wait
# for later passes, in turn.
SWEEP_PROJECTS_PER_PASS = 100
SWEEP_SOCKETS_PER_PASS = 1000
SWEEP_USERS_PER_PASS = 500
# The shortest gap between two project change frames of one kind on one socket.
PROJECT_CHANGE_GAP_S = 1.0
CHANGE_SETTINGS = "settings"
CHANGE_KINDS = frozenset((CHANGE_SETTINGS,))
CHANGE_FRAME_TYPES = {CHANGE_SETTINGS: "settings_changed"}
_logger = logging.getLogger(__name__)


class _Unknown:
    """No owner observed yet for a project, as opposed to an observed ``None`` owner."""


UNKNOWN_OWNER = _Unknown()


class ProjectSubscriptionEnded(Exception):
    """A settings subscription ends; the socket closes with *code* and the client reconnects."""

    def __init__(self, code: int) -> None:
        super().__init__(code)
        self.code = code


class OwnerUnresolvedError(Exception):
    """A socket's first read of a project failed before any owner was observed.

    With the rescan off the sweep skips such a project, so the socket closes and the
    client's reconnect resends its watch, which reads the project again.
    """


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
        # project -> (tickets the sweep read, their positions, the watch generation it
        # read for), until the socket sends them.
        self._swept: dict[str, tuple[frozenset[str], dict[str, int], int]] = {}
        self._read_needed = False
        # Bumped by every new watch and every full read, so an older sweep result is dropped.
        self._generation = 0
        # Each watched project's owner, from this socket's last read that saw it; the
        # sweep checks the background gate as that owner before reading anything.
        # ``None`` is a valid owner (an unauthenticated single-user server); a project
        # missing here has no owner observed yet.
        self._owners: dict[str, str | None] = {}
        self._sweep: TicketSweep | None = None
        # Whether this socket's rescan is off, so only the process sweep would reread it.
        self.sweep_mode = False
        # The watch generation whose unknown owners this socket last asked a read for.
        self._owner_read_generation = -1
        self._unsubscribe = runtime.on_ticket_activity(self._hinted)
        self._unsubscribe_settings = runtime.on_settings_changed(self._settings_hinted)
        # Opted-in project changes, and those pending or last sent per kind.
        self._changes: frozenset[str] = frozenset()
        self._pending_changes: set[str] = set()
        self._last_change_sent: dict[str, float] = {}
        self._ended_code: int | None = None

    def _hinted(self, hint: TicketActivityHint) -> None:
        if hint.workspace_id == self._workspace:
            with contextlib.suppress(RuntimeError):
                self._loop.call_soon_threadsafe(
                    self._changed, hint, context=factory_background_context()
                )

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

    def _settings_hinted(self, hint: SettingsHint) -> None:
        if hint.workspace_id == self._workspace:
            with contextlib.suppress(RuntimeError):
                self._loop.call_soon_threadsafe(
                    self._settings_changed, hint, context=factory_background_context()
                )

    def _settings_changed(self, hint: SettingsHint) -> None:
        if not self._closed and self._project_id == hint.project_id:
            if CHANGE_SETTINGS in self._changes:
                self.mark_change(CHANGE_SETTINGS)

    def mark_change(self, kind: str) -> None:
        self._pending_changes.add(kind)
        self._wake.set()

    @property
    def project_id(self) -> str | None:
        return self._project_id

    def set_changes(self, kinds: Any) -> None:
        """Replace this socket's opted-in project change kinds; only on a per-project socket."""
        if not isinstance(kinds, list) or self._project_id is None:
            self._changes = frozenset()
        else:
            self._changes = frozenset(kind for kind in kinds if kind in CHANGE_KINDS)
        self._pending_changes &= self._changes

    @property
    def ended_code(self) -> int | None:
        return self._ended_code

    def end(self, code: int) -> None:
        """End this subscription; its serve loop closes the socket with *code*."""
        if self._ended_code is None:
            self._ended_code = code
        self._wake.set()

    def accepted_changes(self) -> list[str]:
        """The change kinds this socket accepted, for its watch's acknowledgment."""
        return sorted(self._changes)

    def scan_key(self) -> tuple[int, str] | None:
        """The (workspace, project) whose settings the process scanner reads for this socket."""
        if self._project_id is None or CHANGE_SETTINGS not in self._changes or self._closed:
            return None
        return (self._workspace, self._project_id)

    def take_project_changes(self, now: float) -> tuple[list[str], float | None]:
        """The change kinds to send now, and the wait before a pending one may go.

        A kind sent less than ``PROJECT_CHANGE_GAP_S`` ago waits, so a burst of writes
        yields at most one frame per gap.
        """
        ready: list[str] = []
        wait: float | None = None
        for kind in sorted(self._pending_changes):
            last = self._last_change_sent.get(kind)
            if last is None or now - last >= PROJECT_CHANGE_GAP_S:
                ready.append(kind)
            else:
                remaining = PROJECT_CHANGE_GAP_S - (now - last)
                wait = remaining if wait is None else min(wait, remaining)
        for kind in ready:
            self._pending_changes.discard(kind)
            self._last_change_sent[kind] = now
        if wait is not None:
            self._loop.call_later(wait, self._wake.set)
        return ready, wait

    def offer(
        self,
        project_id: str,
        ticket_ids: frozenset[str],
        positions: dict[str, int],
        generation: int,
    ) -> None:
        """Hand over a sweep's read of *ticket_ids* in *project_id*; the socket sends it.

        Called on the loop, so a slow client never holds up the sweep for other sockets.
        A read taken before a newer watch or full read is dropped: that one is fresher.
        """
        if self._closed or generation != self._generation:
            return
        self._swept[project_id] = (ticket_ids, positions, generation)
        self._wake.set()

    @property
    def generation(self) -> int:
        return self._generation

    def watched_ids(self, project_id: str) -> list[str]:
        return [ticket_id for project, ticket_id in self._watched if project == project_id]

    @property
    def workspace_id(self) -> int:
        return self._workspace

    @property
    def user_id(self) -> str | None:
        return self._user_id

    def in_context(self, call: Callable[..., _T], *args: Any) -> _T:
        """Run *call* in this socket's request context, as its own rescan would."""
        return self._context.copy().run(call, *args)

    def request_read(self) -> None:
        """Ask this socket's own task for one full read; on the loop only."""
        if not self._closed:
            self._read_needed = True
            self._wake.set()

    def request_owner_read(self) -> None:
        """Ask for one read to find unknown owners, at most once per watch."""
        if self.owners_unknown() and self._owner_read_generation != self._generation:
            self._owner_read_generation = self._generation
            self.request_read()

    def observed_owners(self) -> set[str | None]:
        """Owners observed for this socket's watched projects; unknown ones are left out."""
        return {
            owner
            for project_id in self.watched_projects()
            if not isinstance(owner := self.owner_of(project_id), _Unknown)
        }

    @property
    def runtime(self) -> FactoryRuntime:
        return self._runtime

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
        self._generation += 1
        kept = {project_id for project_id, _ticket in watched}
        self._owners = {
            project: owner for project, owner in self._owners.items() if project in kept
        }
        if self._sweep is not None:
            self._sweep.rewatched(self)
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
        if read:
            self._generation += 1
        try:
            for project_id, ticket_ids in self.watched_projects().items():
                if read:
                    try:
                        positions, owner = await asyncio.to_thread(
                            self._read_positions, project_id, ticket_ids
                        )
                    except Exception as error:
                        if self.sweep_mode and project_id not in self._owners:
                            # With the rescan off, nothing would read this project again: the
                            # sweep skips a project with no owner observed. Closing lets the
                            # client's reconnect resend the watch, which reads it again.
                            raise OwnerUnresolvedError(project_id) from error
                        _logger.warning(
                            "Ticket activity read failed; retrying next scan", exc_info=True
                        )
                        continue
                    # Recorded here on the loop: the worker never touches this socket's state.
                    self.saw_owner(project_id, owner)
                    covered = frozenset(ticket_ids)
                elif project_id in swept and swept[project_id][2] == self._generation:
                    covered, positions, _generation = swept[project_id]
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
                        # A project with nothing left to watch leaves the sweep's index.
                        if self._sweep is not None:
                            self._sweep.rewatched(self)
                    elif snapshot or previous is None or position > previous:
                        yield {"type": "ticket_activity", **frame, "position": position}
                        self._watched[key] = position
        finally:
            if read:
                # A sweep pass that captured the generation while this read was in flight
                # read older state; bumping again drops it, including anything it already
                # handed over.
                self._generation += 1
                self._swept = {}

    def _read_positions(
        self, project_id: str, ticket_ids: list[str]
    ) -> tuple[dict[str, int], str | _Unknown | None]:
        """Positions of *ticket_ids*, and the owner the access check saw.

        Runs on a worker thread, so it reads none of this socket's loop-owned state. A
        denied read returns no positions (the tickets become removals) and
        ``UNKNOWN_OWNER``. It rechecks access even on idle ticks, so revocation does not
        wait for a write.
        """
        try:
            caller = project_access(self._runtime, project_id, self._user_id)
        except OmnigentError as error:
            if error.code != ErrorCode.NOT_FOUND:
                raise
            return {}, UNKNOWN_OWNER
        positions = self._runtime.tickets.newest_positions(project_id, ticket_ids)
        return positions, caller.project.user_id

    def saw_owner(self, project_id: str, owner_id: str | _Unknown | None) -> None:
        """Record *project_id*'s observed owner if it's still watched; on the loop only."""
        if isinstance(owner_id, _Unknown):
            return
        if any(project == project_id for project, _ in self._watched):
            self._owners[project_id] = owner_id

    def owner_snapshot(self) -> dict[str, str | _Unknown | None]:
        """Each watched project's observed owner (``UNKNOWN_OWNER`` if none); on the loop."""
        return {project_id: self.owner_of(project_id) for project_id in self.watched_projects()}

    def remove_projects(self, project_ids: set[str]) -> list[dict[str, Any]]:
        """Drop every watched ticket of *project_ids* and return their removal frames.

        On the loop and without a read: used when Factory itself is off for a project, so
        the panel learns of it while the rescan is off and no hint will come.
        """
        frames = []
        for project_id, ticket_id in list(self._watched):
            if project_id in project_ids:
                del self._watched[(project_id, ticket_id)]
                frames.append(
                    {"type": "ticket_removed", "project_id": project_id, "ticket_id": ticket_id}
                )
        if frames:
            self._owners = {p: o for p, o in self._owners.items() if p not in project_ids}
            self._swept = {p: r for p, r in self._swept.items() if p not in project_ids}
            if self._sweep is not None:
                self._sweep.rewatched(self)
        return frames

    def owners_unknown(self) -> bool:
        """Whether a watched project has no owner observed yet."""
        return any(project not in self._owners for project, _ in self._watched)

    def owner_of(self, project_id: str) -> str | _Unknown | None:
        """The project's observed owner (possibly ``None``), or ``UNKNOWN_OWNER``."""
        return self._owners.get(project_id, UNKNOWN_OWNER)

    async def wait(self) -> None:
        await self._wake.wait()
        self._wake.clear()

    def close(self) -> None:
        self._closed = True
        self._unsubscribe()
        self._unsubscribe_settings()

    def attach(self, sweep: TicketSweep | None) -> None:
        self._sweep = sweep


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


_SweepEntry = tuple[SocketTickets, int, list[str]]


def _owner_background_enabled(runtime: FactoryRuntime, owner_id: str | None) -> bool:
    """The deployment's Factory background gate, as *owner_id* and no viewer.

    A per-user rollout answers the gate per user, so a viewer's identity would decide it
    for everyone on the project; the owner's answer is the project's.
    """

    def gate() -> bool:
        with current_user_id_scope(owner_id):
            return runtime.background_enabled()

    return contextvars.Context().run(gate)


def _factory_off_projects(
    runtime: FactoryRuntime, owners: dict[str, str | _Unknown | None]
) -> set[str]:
    """Watched projects whose Factory is off, from the runtime's query-free gates.

    Unlike the background gate (which only pauses the sweep), these mean the viewer may
    no longer read the project: off for the deployment, every project; off for an owner,
    that owner's projects. Projects with no owner observed are left to a read.
    """

    def check() -> set[str]:
        if not runtime.may_be_enabled():
            return set(owners)
        return {
            project_id
            for project_id, owner in owners.items()
            if not isinstance(owner, _Unknown) and not runtime.enabled_for(owner)
        }

    return contextvars.Context().run(check)


def _read_project(
    runtime: FactoryRuntime, project_id: str, entries: list[_SweepEntry]
) -> tuple[str | _Unknown | None, list[tuple[SocketTickets, int, frozenset[str], dict[str, int]]]]:
    """Read one project for its swept sockets: its gates once, each user's access once,
    and positions for the union of their tickets in ``EVENT_PAGE_MAX`` batches.

    A socket gets only what was read for it: a denied user's tickets as removals, an
    allowed user's tickets whose batch read succeeded. A failed batch or access check
    leaves the rest for the next pass without losing results already computed.

    Runs on a worker thread and touches no socket's loop-owned state: it returns the
    owner it read (``UNKNOWN_OWNER`` when the project is gone) for the loop to record.
    """
    reader = entries[0][0]
    try:
        project, is_active = reader.in_context(gated_project, runtime, project_id)
    except OmnigentError as error:
        if error.code != ErrorCode.NOT_FOUND:
            raise
        project, is_active = None, False
    owner: str | _Unknown | None = UNKNOWN_OWNER if project is None else project.user_id
    if project is not None and not _owner_background_enabled(runtime, project.user_id):
        # Background work is off for this project's owner: nothing is read or sent.
        return owner, []
    allowed: dict[str | None, bool | None] = {}
    for member, _generation, _ids in entries:
        if member.user_id in allowed:
            continue
        if project is None:
            allowed[member.user_id] = False
            continue
        try:
            allowed[member.user_id] = member.in_context(
                may_read_project, runtime, project, is_active, member.user_id
            )
        except Exception:
            _logger.warning("Ticket activity sweep access check failed", exc_info=True)
            allowed[member.user_id] = None
    wanted = sorted(
        {ticket for member, _g, ids in entries if allowed[member.user_id] for ticket in ids}
    )
    positions: dict[str, int] = {}
    read: set[str] = set()
    if wanted:
        positions_reader = next(member for member, _g, _ids in entries if allowed[member.user_id])
        for start in range(0, len(wanted), EVENT_PAGE_MAX):
            batch = wanted[start : start + EVENT_PAGE_MAX]
            try:
                positions.update(
                    positions_reader.in_context(
                        runtime.tickets.newest_positions, project_id, batch
                    )
                )
            except Exception:
                _logger.warning(
                    "Ticket activity sweep read failed; retrying next pass", exc_info=True
                )
                continue
            read.update(batch)
    results = []
    for member, generation, ids in entries:
        verdict = allowed[member.user_id]
        if verdict is None:
            continue
        if verdict:
            results.append((member, generation, frozenset(ids) & read, positions))
        else:
            results.append((member, generation, frozenset(ids), {}))
    return owner, results


class TicketSweep:
    """One process's safety-net reread for the updates sockets whose rescan is off.

    It runs only while such a socket is open and Factory may be on in the deployment, and
    reads a project only while the deployment's Factory background gate is on for that
    project's owner, so a viewer's identity never decides it for others. Members are
    indexed by ``(workspace, project)`` as they join, leave or change
    their watch, so a pass never walks every member. Each pass takes projects in turn,
    at most ``SWEEP_PROJECTS_PER_PASS`` of them, ``SWEEP_SOCKETS_PER_PASS`` sockets and
    ``SWEEP_USERS_PER_PASS`` users; the rest wait for later passes. Per project it
    checks the gates once and access once per user, reads positions in batches, then
    hands each socket its part to send.
    """

    def __init__(self, state: Any) -> None:
        self._state = state
        self._projects_of: dict[SocketTickets, set[tuple[int, str]]] = {}
        # (workspace, project) -> its member sockets, rotated as passes take them.
        self._index: dict[tuple[int, str], OrderedDict[SocketTickets, None]] = {}
        # Projects in turn: each pass takes from the front and moves them to the back.
        self._turns: OrderedDict[tuple[int, str], None] = OrderedDict()
        self._task: asyncio.Task[None] | None = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def has(self, tickets: SocketTickets) -> bool:
        return tickets in self._projects_of

    def join(self, tickets: SocketTickets) -> None:
        if tickets not in self._projects_of:
            self._projects_of[tickets] = set()
            tickets.attach(self)
            self.rewatched(tickets)
            # A watch whose first read failed before joining has no owner yet, and the
            # sweep skips it; one read now finds the owner or closes for a reconnect.
            tickets.request_owner_read()
        if not self.running:
            # A clean context: the first member's request must not decide gates for others.
            self._task = asyncio.create_task(
                self._run(), name="factory-updates-sweep", context=contextvars.Context()
            )

    def leave(self, tickets: SocketTickets) -> None:
        if tickets in self._projects_of:
            for key in self._projects_of.pop(tickets):
                self._unindex(key, tickets)
            tickets.attach(None)
        if not self._projects_of and self._task is not None:
            self._task.cancel()
            self._task = None

    def rewatched(self, tickets: SocketTickets) -> None:
        """Reindex *tickets* after its watch changed; at most its watch limit of keys."""
        old = self._projects_of.get(tickets)
        if old is None:
            return
        new = {(tickets.workspace_id, project_id) for project_id in tickets.watched_projects()}
        for key in old - new:
            self._unindex(key, tickets)
        for key in new - old:
            self._index.setdefault(key, OrderedDict())[tickets] = None
            self._turns.setdefault(key, None)
        self._projects_of[tickets] = new

    def _unindex(self, key: tuple[int, str], tickets: SocketTickets) -> None:
        members = self._index.get(key)
        if members is None:
            return
        members.pop(tickets, None)
        if not members:
            del self._index[key]
            self._turns.pop(key, None)

    async def _run(self) -> None:
        while self._projects_of:
            seconds = await _sweep_seconds(self._state)
            await asyncio.sleep(SWEEP_INTERVAL_S if seconds is None else seconds)
            if seconds is None or not self._projects_of:
                continue
            try:
                await self.sweep()
            except Exception:
                _logger.warning("Factory updates sweep failed; retrying next pass", exc_info=True)

    def _take(self) -> list[tuple[tuple[int, str], list[_SweepEntry]]]:
        """This pass's work, within its budgets; takes projects and sockets in turn."""
        work = []
        sockets_left, users_left = SWEEP_SOCKETS_PER_PASS, SWEEP_USERS_PER_PASS
        for _ in range(min(len(self._turns), SWEEP_PROJECTS_PER_PASS)):
            if sockets_left <= 0 or users_left <= 0:
                break
            key = next(iter(self._turns))
            self._turns.move_to_end(key)
            members = self._index[key]
            taken: list[SocketTickets] = []
            users: set[str | None] = set()
            for member in islice(members, sockets_left):
                if not member.watched_ids(key[1]):
                    continue
                if member.user_id not in users:
                    if len(users) >= users_left:
                        break
                    users.add(member.user_id)
                taken.append(member)
            for member in taken:
                members.move_to_end(member)
            sockets_left -= len(taken)
            users_left -= len(users)
            if taken:
                work.append((key, [(m, m.generation, m.watched_ids(key[1])) for m in taken]))
        return work

    async def sweep(self) -> None:
        runtime = getattr(self._state, "factory", None)
        # The deployment-wide kill switch, with no user: off means Factory is off for all.
        if runtime is None or not await asyncio.to_thread(runtime.may_be_enabled):
            return
        for (_workspace, project_id), entries in self._take():
            owner = next(
                (
                    seen
                    for member, _g, _ids in entries
                    if (seen := member.owner_of(project_id)) is not UNKNOWN_OWNER
                ),
                UNKNOWN_OWNER,
            )
            # Fail closed: with no owner observed yet, the owner's gate is unknown, so the
            # project waits for its sockets' own read rather than costing a project read.
            if isinstance(owner, _Unknown):
                continue
            if await asyncio.to_thread(_factory_off_projects, runtime, {project_id: owner}):
                # Factory is off for the owner: the viewers may no longer read the project.
                for member, generation, ids in entries:
                    member.offer(project_id, frozenset(ids), {}, generation)
                continue
            if not await asyncio.to_thread(_owner_background_enabled, runtime, owner):
                continue
            try:
                owner, results = await asyncio.to_thread(
                    _read_project, runtime, project_id, entries
                )
            except Exception:
                _logger.warning(
                    "Ticket activity sweep read failed; retrying next pass", exc_info=True
                )
                continue
            # Back on the loop: record the owner against each socket's current watch.
            for member, _generation, _ids in entries:
                member.saw_owner(project_id, owner)
            for member, generation, ticket_ids, positions in results:
                member.offer(project_id, ticket_ids, positions, generation)


async def _sweep_eligible(tickets: SocketTickets) -> bool:
    """Whether the sweep has work for *tickets*: an observed owner whose gate is on.

    Checked at the socket's heartbeat, not on a timer of its own, so with every watched
    owner's background gate off the socket leaves the sweep and, once no member is left,
    the sweep's task stops.
    """
    owners = tickets.observed_owners()
    if not owners:
        return False
    runtime = tickets.runtime
    # The deployment kill switch with no user, then each owner's gate as that owner.
    if not await asyncio.to_thread(contextvars.Context().run, runtime.may_be_enabled):
        return False
    for owner in owners:
        if await asyncio.to_thread(_owner_background_enabled, runtime, owner):
            return True
    return False


def _read_settings_state(
    runtime: FactoryRuntime, project_id: str, reader: SocketTickets
) -> tuple[str | None, str] | None:
    """The project's owner and settings digest, or ``None`` when Factory is off for it.

    Runs on a worker thread in the reader's request context, with the same project read
    as the socket's own access check.
    """
    try:
        project, _is_active = reader.in_context(gated_project, runtime, project_id)
    except OmnigentError as error:
        if error.code != ErrorCode.NOT_FOUND:
            raise
        return None
    return project.user_id, settings_digest(project.config)


def _owner_check(runtime: FactoryRuntime, project_id: str, user_id: str | None) -> bool:
    """Whether *user_id* owns *project_id* live. A denial or a missing project is ``False``.

    Any other error propagates: an operational failure is not an authorization answer.
    """
    try:
        project_access(runtime, project_id, user_id, owner_only=True)
    except OmnigentError:
        return False
    return True


def _owner_live(runtime: FactoryRuntime, owner_id: str | None) -> bool:
    """Whether Factory and its background work are on for *owner_id*. Runs no query."""
    return runtime.enabled_for(owner_id) and _owner_background_enabled(runtime, owner_id)


@dataclass
class _Eviction:
    """Sockets a project's pass ends: all of them, or all but *owner*'s after a transfer.

    *remaining* counts the member visits still owed across passes.
    """

    code: int
    owner: str | None
    keep_owner: bool
    remaining: int


class ProjectChangeScanner:
    """One process's settings reader for the project sockets that opted in to them.

    A settings write on another server changes the stored settings digest. A project is
    read only while its last-read owner has Factory and background work on, checked in
    memory. A read that finds the project missing or inactive, or a gate that is off,
    ends that project's subscriptions. A change, or a project's first read, marks the
    owner's sockets, and an owner change ends the former owner's. Both walk members in a
    per-pass budget that resumes next pass. It runs only while an opted-in socket is open.
    """

    def __init__(self, state: Any) -> None:
        self._state = state
        self._members: dict[tuple[int, str], OrderedDict[SocketTickets, None]] = {}
        self._key_of: dict[SocketTickets, tuple[int, str]] = {}
        # Each project's owner and digest from its last read.
        self._owner: dict[tuple[int, str], str | None] = {}
        self._digests: dict[tuple[int, str], str] = {}
        # Member visits still owed after a change, per project, in turn.
        self._owed: OrderedDict[tuple[int, str], int] = OrderedDict()
        # Projects whose sockets are ending, in turn, with what to end.
        self._evicting: OrderedDict[tuple[int, str], _Eviction] = OrderedDict()
        # Projects in turn: each pass takes from the front and moves them to the back.
        self._turns: OrderedDict[tuple[int, str], None] = OrderedDict()
        self._task: asyncio.Task[None] | None = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def update(self, tickets: SocketTickets) -> None:
        """Join, move or leave *tickets* after its opt-in changed; on the loop only."""
        wanted = tickets.scan_key()
        if wanted != self._key_of.get(tickets):
            self._detach(tickets)
            if wanted is not None:
                self._attach(tickets, wanted)
        self._reconcile()

    def leave(self, tickets: SocketTickets) -> None:
        """Remove *tickets* whether or not its key is still current; on the loop only."""
        self._detach(tickets)
        self._reconcile()

    def _attach(self, tickets: SocketTickets, key: tuple[int, str]) -> None:
        self._key_of[tickets] = key
        self._members.setdefault(key, OrderedDict())[tickets] = None
        self._turns.setdefault(key, None)

    def _detach(self, tickets: SocketTickets) -> None:
        key = self._key_of.pop(tickets, None)
        if key is None:
            return
        members = self._members[key]
        members.pop(tickets, None)
        if not members:
            self._forget(key)

    def _forget(self, key: tuple[int, str]) -> None:
        del self._members[key]
        self._owner.pop(key, None)
        self._digests.pop(key, None)
        self._owed.pop(key, None)
        self._evicting.pop(key, None)
        self._turns.pop(key, None)

    def _end_all(self, key: tuple[int, str]) -> None:
        self._evicting[key] = _Eviction(
            status.WS_1000_NORMAL_CLOSURE, None, False, len(self._members[key])
        )
        self._owed.pop(key, None)

    def _evict_others(self, key: tuple[int, str], owner: str | None) -> None:
        self._evicting[key] = _Eviction(
            status.WS_1000_NORMAL_CLOSURE, owner, True, len(self._members[key])
        )

    def _reconcile(self) -> None:
        if not self._members:
            if self._task is not None:
                self._task.cancel()
                self._task = None
        elif not self.running:
            self._task = asyncio.create_task(
                self._run(), name="factory-project-change-scanner", context=contextvars.Context()
            )

    async def _run(self) -> None:
        while self._members:
            seconds = await _rescan_seconds(self._state)
            # A deployment with its rescan off still gets the slower sweep cadence here.
            await asyncio.sleep(SWEEP_INTERVAL_S if seconds is None else seconds)
            if not self._members:
                break
            try:
                await self.scan()
            except Exception:
                _logger.warning("Project change scan failed; retrying next tick", exc_info=True)

    def _drain_turns(self) -> None:
        """End every member, in bounded passes, while Factory is off for the deployment."""
        budget = SWEEP_SOCKETS_PER_PASS
        for _ in range(min(len(self._turns), SWEEP_PROJECTS_PER_PASS)):
            if budget <= 0 or not self._turns:
                break
            key = next(iter(self._turns))
            self._turns.move_to_end(key)
            members = self._members.get(key)
            while members and budget > 0:
                member = next(iter(members))
                budget -= 1
                self._detach(member)
                member.end(status.WS_1000_NORMAL_CLOSURE)

    async def scan(self) -> None:
        runtime = getattr(self._state, "factory", None)
        if runtime is None:
            return
        if not await asyncio.to_thread(runtime.may_be_enabled):
            # No Factory query runs here: the subscriptions end, and a later scan that finds
            # Factory on reads them again.
            self._drain_turns()
            return
        taken: list[tuple[int, str]] = []
        for _ in range(min(len(self._turns), SWEEP_PROJECTS_PER_PASS)):
            key = next(iter(self._turns))
            self._turns.move_to_end(key)
            taken.append(key)
        for key in taken:
            if key in self._evicting or not self._members.get(key):
                continue
            owner = self._owner.get(key, UNKNOWN_OWNER)
            # A known owner's gate answers in memory; an off gate reads nothing and ends it.
            if not isinstance(owner, _Unknown) and not await asyncio.to_thread(
                _owner_live, runtime, owner
            ):
                self._end_all(key)
                continue
            reader = next(iter(self._members[key]))
            try:
                state = await asyncio.to_thread(_read_settings_state, runtime, key[1], reader)
            except Exception:
                _logger.warning("Project settings scan read failed", exc_info=True)
                continue
            if state is None:
                # Missing, inactive or off: its sockets close, and a reconnect is refused.
                self._end_all(key)
                continue
            read_owner, digest = state
            if isinstance(owner, _Unknown) or owner != read_owner:
                self._evict_others(key, read_owner)
            self._owner[key] = read_owner
            previous, self._digests[key] = self._digests.get(key), digest
            # A project's first read marks its owner too, so no write before the baseline is lost.
            if previous is None or previous != digest:
                self._owed[key] = len(self._members[key])
        await self._fan_out(runtime)

    async def _fan_out(self, runtime: FactoryRuntime) -> None:
        """Walk members owed a mark or an end, at most ``SWEEP_SOCKETS_PER_PASS`` per pass."""
        budget = SWEEP_SOCKETS_PER_PASS
        for key in list(islice(self._evicting, SWEEP_PROJECTS_PER_PASS)):
            if budget <= 0:
                break
            eviction = self._evicting[key]
            members = self._members.get(key)
            if not members:
                self._evicting.pop(key, None)
                continue
            while eviction.remaining > 0 and budget > 0 and members:
                member = next(iter(members))
                members.move_to_end(member)
                eviction.remaining -= 1
                budget -= 1
                if eviction.keep_owner and member.user_id == eviction.owner:
                    continue
                self._detach(member)
                member.end(eviction.code)
            if eviction.remaining <= 0 or key not in self._members:
                self._evicting.pop(key, None)
            else:
                self._evicting.move_to_end(key)
        budget = SWEEP_SOCKETS_PER_PASS
        for key in list(islice(self._owed, SWEEP_PROJECTS_PER_PASS)):
            if budget <= 0:
                break
            members = self._members.get(key)
            owner = self._owner.get(key, UNKNOWN_OWNER)
            if members is None or isinstance(owner, _Unknown):
                self._owed.pop(key, None)
                continue
            if not await asyncio.to_thread(_owner_live, runtime, owner):
                self._owed.pop(key, None)
                continue
            owed = self._owed[key]
            while owed > 0 and budget > 0 and members:
                member = next(iter(members))
                members.move_to_end(member)
                owed -= 1
                budget -= 1
                if member.user_id == owner:
                    member.mark_change(CHANGE_SETTINGS)
            if owed > 0:
                self._owed[key] = owed
                self._owed.move_to_end(key)
            else:
                self._owed.pop(key, None)


def _project_change_scanner_for(state: Any) -> ProjectChangeScanner:
    scanner = getattr(state, "factory_project_change_scanner", None)
    if scanner is None:
        scanner = ProjectChangeScanner(state)
        state.factory_project_change_scanner = scanner
    return scanner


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
                accepted = (
                    await admitted_changes(message["changes"]) if "changes" in message else None
                )
                async with emit_lock:
                    ack: dict[str, Any] = {"type": "snapshot", "items": []}
                    if accepted is not None:
                        tickets.set_changes(accepted)
                        scanner.update(tickets)
                        if project_id is not None:
                            # Tells the client which kinds this connection accepted, so a
                            # replica that predates them can't look subscribed.
                            ack["changes"] = tickets.accepted_changes()
                    # Acknowledge the watch before its ticket watermarks, as on the session socket.
                    await send(ack)
                    if tickets.watch(message):
                        await emit(snapshot=True)
                await rejoin()

        sweep = _sweep_for(websocket.app.state)
        scanner = _project_change_scanner_for(websocket.app.state)

        async def admitted_changes(requested: Any) -> list[str]:
            """The change kinds this watch may subscribe to; settings only for its owner."""
            if project_id is None or not isinstance(requested, list):
                return []
            if CHANGE_SETTINGS not in requested:
                return []
            try:
                owner = await asyncio.to_thread(
                    tickets.in_context, _owner_check, runtime, project_id, user_id
                )
            except Exception as error:
                # Not an answer: close, so the client's reconnect asks again.
                raise ProjectSubscriptionEnded(status.WS_1011_INTERNAL_ERROR) from error
            return [CHANGE_SETTINGS] if owner else []

        async def send_project_changes() -> None:
            kinds, _wait = tickets.take_project_changes(time.monotonic())
            for kind in kinds:
                project_id_ = tickets.project_id
                if project_id_ is None:
                    continue
                try:
                    owner = await asyncio.to_thread(
                        tickets.in_context, _owner_check, runtime, project_id_, user_id
                    )
                except Exception as error:
                    # The pending change isn't lost: the reconnect's ack refreshes settings.
                    raise ProjectSubscriptionEnded(status.WS_1011_INTERNAL_ERROR) from error
                if not owner:
                    # The viewer no longer owns the project; the client's reconnect sees no opt-in.
                    raise ProjectSubscriptionEnded(status.WS_1000_NORMAL_CLOSURE)
                await send({"type": CHANGE_FRAME_TYPES[kind], "project_id": project_id_})

        async def rejoin() -> None:
            # A read may have just observed an owner: with the rescan off, join now rather
            # than at the next heartbeat. Only after a read, never on a timer.
            if tickets.sweep_mode and not sweep.has(tickets) and await _sweep_eligible(tickets):
                sweep.join(tickets)

        async def follow(interval: float | None) -> None:
            # With the rescan off, the process's sweep rereads this socket's tickets, but
            # only while one of their owners' background gates is on.
            tickets.sweep_mode = interval is None
            if interval is None and await _sweep_eligible(tickets):
                sweep.join(tickets)
            else:
                sweep.leave(tickets)
                if interval is None:
                    # No owner observed yet: one read finds it, or closes for a reconnect.
                    tickets.request_owner_read()

        async def ticker() -> None:
            # Each read is due a fixed time after the previous read started, whatever it took.
            read_at = time.monotonic()
            interval = await _rescan_seconds(websocket.app.state)
            await follow(interval)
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
                    if interval is None:
                        # No rescan will recheck access: Factory turned off for a project
                        # (or the deployment) removes its tickets here, without a read.
                        factory_off = await asyncio.to_thread(
                            _factory_off_projects, runtime, tickets.owner_snapshot()
                        )
                        if factory_off:
                            async with emit_lock:
                                for frame in tickets.remove_projects(factory_off):
                                    await send(frame)
                    await follow(interval)
                async with emit_lock:
                    if interval is not None and time.monotonic() - last_scan >= interval:
                        await emit()
                        last_scan = time.monotonic()
                    if time.monotonic() - last_sent >= HEARTBEAT_INTERVAL_S:
                        await send({"type": "heartbeat"})

        async def wakes() -> None:
            while True:
                await tickets.wait()
                if tickets.ended_code is not None:
                    raise ProjectSubscriptionEnded(tickets.ended_code)
                async with emit_lock:
                    # A hint rereads; a sweep's handover is sent without another read.
                    await emit(read=tickets.take_read_needed())
                    await send_project_changes()
                await rejoin()

        tasks = {asyncio.create_task(run()) for run in (reader, ticker, wakes)}
        close_code = status.WS_1000_NORMAL_CLOSURE
        try:
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            for task in done:
                error = task.exception()
                if isinstance(error, ProjectSubscriptionEnded):
                    close_code = error.code
                elif isinstance(error, OwnerUnresolvedError):
                    # The client reconnects with backoff and resends its watch.
                    close_code = status.WS_1011_INTERNAL_ERROR
                    _logger.warning(
                        "Factory updates read failed before the project's owner was known; "
                        "closing for a reconnect",
                        exc_info=error,
                    )
                elif error is not None and not isinstance(error, WebSocketDisconnect):
                    _logger.warning("Factory updates task failed", exc_info=error)
        finally:
            sweep.leave(tickets)
            scanner.leave(tickets)
            tickets.close()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            with contextlib.suppress(RuntimeError):
                await websocket.close(code=close_code)

    return router
