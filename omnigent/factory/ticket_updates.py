"""Authorized ticket watermarks on the Factory browser updates socket.

Local writes wake a socket promptly. Its normal rescan also sees writes from other
replicas, using bounded primary-key reads without loading activity or ticket text.

A deployment that pushes other replicas' writes as activity hints turns that rescan
off. One sweep per process then rereads every open socket's watched tickets about
once a minute, batched by project, as a safety net for a lost hint.

A per-project socket may also opt in to ``settings_changed`` frames with ``changes`` on its
watch message. They go only to the project's owner, for settings written on this server.

A socket is either a ticket socket or a settings socket, never both. Settings admission needs a
socket with no ticket watches. An admitted settings subscription ignores ticket interests until
a settings-only watch with ``changes: []`` unsubscribes it.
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
from itertools import islice
from typing import Any, TypeVar

from fastapi import APIRouter, WebSocketException, status
from starlette.websockets import WebSocket, WebSocketDisconnect

from omnigent.db.db_models import current_workspace_id
from omnigent.debug_logging import current_user_id_scope, debug_event, set_current_user_id
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.access import (
    FactoryAccess,
    FactoryCaller,
    gated_project,
    may_read_project,
    project_access,
)
from omnigent.factory.board_scan import seconds_or_off
from omnigent.factory.runtime import (
    FactoryRuntime,
    SettingsHint,
    TicketActivityHint,
    factory_background_context,
)
from omnigent.factory.ticket_store import EVENT_PAGE_MAX, parse_id
from omnigent.inner._subprocess_lifecycle import await_joined, to_thread_joined
from omnigent.server.feature_flags import Feature, deployment_gate_enabled
from omnigent.server.routes.scheduled_task_permissions import request_from_agent
from omnigent.stores.project_store import APPROVAL_MEMBERSHIP

RESCAN_INTERVAL_S = 4.0
# An idle socket's rescan wait doubles up to this many intervals, capped at its heartbeat.
IDLE_RESCAN_MAX_FACTOR = 8
HEARTBEAT_INTERVAL_S = 30.0
MAX_WATCHED_TICKETS = 10
MAX_WATCH_ENTRIES = 2 * MAX_WATCHED_TICKETS
BOARD_COALESCE_S = 1.0
BOARD_TICKET_IDS_MAX = 50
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
# Sockets visited per callback when one settings hint is dispatched to its project's sockets.
SETTINGS_DISPATCH_BATCH = 64
CHANGE_FRAME_TYPES = {CHANGE_SETTINGS: "settings_changed"}
# An application close: the project's settings subscription ended, and the client must not
# reconnect for it. Operational failures close with 1011 and reconnect instead.
SETTINGS_ENDED_CLOSE_CODE = 4020
_logger = logging.getLogger(__name__)


class _Unknown:
    """No owner observed yet for a project, as opposed to an observed ``None`` owner."""


UNKNOWN_OWNER = _Unknown()


class ProjectSubscriptionEnded(Exception):
    """Close a socket with *code*. 4020 ends the subscription; 1011 allows reconnecting."""

    def __init__(self, code: int) -> None:
        super().__init__(code)
        self.code = code


class OwnerUnresolvedError(Exception):
    """A socket's first read of a project failed before any owner was observed.

    With the rescan off the sweep skips such a project, so the socket closes and the
    client's reconnect resends its watch, which reads the project again.
    """


_T = TypeVar("_T")


class SocketBoard:
    """One authorized project subscription, coalescing hints without ticket reads."""

    def __init__(
        self,
        runtime: FactoryRuntime,
        user_id: str | None,
        project_id: str | None,
        enabled: Callable[[], bool],
        notify: Callable[[], None],
    ) -> None:
        self._runtime = runtime
        self._user_id = user_id
        self._project_id = project_id
        self._enabled = enabled
        self._notify = notify
        self._workspace = current_workspace_id()
        self._loop = asyncio.get_running_loop()
        self._active = False
        self._owner: str | None = None
        self._ids: dict[str, str | None] | None = {}
        self._wake = asyncio.Event()
        self._timer: asyncio.TimerHandle | None = None
        self._lifecycle = asyncio.Lock()

    def _allowed(self) -> bool:
        return deployment_gate_enabled(self._enabled, "factory_board_push") and (
            not self._active or self._runtime.enabled_for(self._owner)
        )

    def _authorize(
        self, authorizations: dict[str, FactoryCaller | None] | None = None
    ) -> FactoryCaller | None:
        if self._project_id is None or not self._allowed():
            return None
        try:
            if authorizations is not None and self._project_id in authorizations:
                caller = authorizations[self._project_id]
            else:
                caller = project_access(self._runtime, self._project_id, self._user_id)
        except OmnigentError as error:
            if authorizations is not None and error.code == ErrorCode.NOT_FOUND:
                authorizations[self._project_id] = None
            return None
        if authorizations is not None:
            # A disabled board gate says nothing about access to watched tickets.
            authorizations[self._project_id] = caller
        return caller if self._allowed() else None

    async def watch(
        self, message: dict[str, Any], authorizations: dict[str, FactoryCaller | None]
    ) -> bool:
        if "board" not in message:
            return False
        async with self._lifecycle:
            if message["board"] is not True or self._project_id is None:
                await self._close()
                return False
            if not await asyncio.to_thread(self._allowed):
                await self._close()
                return False
            caller = await asyncio.to_thread(self._authorize, authorizations)
            if caller is None:
                await self._close()
                return False
            self._owner = caller.project.user_id
            if not self._active:
                self._active = True
                # Join registration before cancellation lets teardown remove the listener.
                await to_thread_joined(
                    self._runtime.watch_ticket_activity,
                    self._hinted,
                    {(self._workspace, self._project_id)},
                )
            return True

    def _hinted(self, hint: TicketActivityHint) -> None:
        if hint.workspace_id == self._workspace:
            with contextlib.suppress(RuntimeError):
                self._loop.call_soon_threadsafe(
                    self._offer, hint, context=factory_background_context()
                )

    def _offer(self, hint: TicketActivityHint) -> None:
        if not self._active or hint.project_id != self._project_id:
            return
        if hint.ticket_ids is None or hint.ticket_stages is None:
            self._ids = None
        elif self._ids is not None:
            for ticket_id in islice(hint.ticket_ids, BOARD_TICKET_IDS_MAX + 1):
                if ticket_id not in hint.ticket_stages:
                    self._ids = None
                    break
                if (
                    ticket_id in self._ids
                    and self._ids[ticket_id] != hint.ticket_stages[ticket_id]
                ):
                    self._ids = None
                    break
                self._ids[ticket_id] = hint.ticket_stages[ticket_id]
            if self._ids is not None and len(self._ids) > BOARD_TICKET_IDS_MAX:
                self._ids = None
        if self._timer is None and not self._wake.is_set():
            self._timer = self._loop.call_later(BOARD_COALESCE_S, self._ready)

    def _ready(self) -> None:
        self._timer = None
        self._wake.set()
        self._notify()

    @property
    def active(self) -> bool:
        return self._active

    @property
    def ready(self) -> bool:
        return self._wake.is_set()

    async def frame(
        self, authorizations: dict[str, FactoryCaller | None] | None = None
    ) -> dict[str, Any] | None:
        # Capture one batch before the read; hints arriving during it form the next batch.
        ids, self._ids = self._ids, {}
        self._wake.clear()
        caller = await asyncio.to_thread(self._authorize, authorizations)
        if not self._active or caller is None:
            await self.close()
            return None
        self._owner = caller.project.user_id
        return {
            "type": "board_ticket_changed",
            "project_id": self._project_id,
            **(
                {"tickets": [{"id": key, "stage_id": ids[key]} for key in sorted(ids)]}
                if ids is not None
                else {"ticket_ids": None}
            ),
        }

    async def check_gate(self) -> bool:
        if self._active and not await asyncio.to_thread(self._allowed):
            await self.close()
            return True
        return False

    async def close(self) -> None:
        async with self._lifecycle:
            await self._close()

    async def _close(self) -> None:
        if self._active:
            self._active = False
            await to_thread_joined(self._runtime.watch_ticket_activity, self._hinted, ())
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        self._ids = {}
        self._wake.clear()


class SettingsDispatch:
    """Routes this process's settings hints to the admitted sockets of each project.

    One listener is registered with the runtime at app setup. Its writer-thread call reads
    only an immutable tuple of the event loops that have admitted sockets, and schedules
    :meth:`_dispatch` on each. The socket map is mutated only on the loop that admits or
    removes a socket, so admission and removal take no lock.

    A hint walks its project's sockets in batches of ``SETTINGS_DISPATCH_BATCH``, one batch per
    callback, rotating the front of the map so each socket is visited once per walk. A hint that
    arrives during a walk is kept, and the walk restarts once with it when the walk finishes.
    """

    def __init__(self) -> None:
        self._subscribers: dict[tuple[int, str], OrderedDict[SocketTickets, None]] = {}
        self._loop_counts: dict[asyncio.AbstractEventLoop, int] = {}
        self._loops: tuple[asyncio.AbstractEventLoop, ...] = ()
        # (loop, project) -> visits still owed by the walk in progress.
        self._walks: dict[tuple[asyncio.AbstractEventLoop, tuple[int, str]], int] = {}
        # The latest hint that arrived while a walk was in progress.
        self._again: dict[tuple[asyncio.AbstractEventLoop, tuple[int, str]], SettingsHint] = {}

    def on_hint(self, hint: SettingsHint) -> None:
        """Runs on the writer's thread; it touches no loop-owned state."""
        for loop in self._loops:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(self._dispatch, hint)

    def _dispatch(self, hint: SettingsHint) -> None:
        """Runs on one event loop: starts a walk for the hint's project, or keeps the hint."""
        here = asyncio.get_running_loop()
        walk = (here, (hint.workspace_id, hint.project_id))
        if walk in self._walks:
            self._again[walk] = hint
            return
        members = self._subscribers.get(walk[1])
        if not members:
            return
        self._walks[walk] = len(members)
        self._step(walk, hint)

    def _step(
        self, walk: tuple[asyncio.AbstractEventLoop, tuple[int, str]], hint: SettingsHint
    ) -> None:
        """Runs on the walk's loop: visits one batch, then schedules the next."""
        here, key = walk
        members = self._subscribers.get(key)
        owed = min(self._walks.get(walk, 0), len(members) if members else 0)
        if members and owed > 0:
            batch = min(SETTINGS_DISPATCH_BATCH, owed)
            for socket in list(islice(members, batch)):
                members.move_to_end(socket)
                if socket._loop is here:
                    socket.settings_written(hint)
            owed -= batch
            if owed > 0:
                self._walks[walk] = owed
                here.call_soon(self._step, walk, hint)
                return
        self._walks.pop(walk, None)
        again = self._again.pop(walk, None)
        if again is not None:
            # Its first batch runs in a callback of its own, so no callback exceeds one batch.
            here.call_soon(self._dispatch, again)

    def add(self, socket: SocketTickets, key: tuple[int, str]) -> None:
        """On the event loop that admitted *socket* only."""
        self._subscribers.setdefault(key, OrderedDict())[socket] = None
        loop = socket._loop
        self._loop_counts[loop] = self._loop_counts.get(loop, 0) + 1
        self._loops = tuple(self._loop_counts)

    def remove(self, socket: SocketTickets, key: tuple[int, str]) -> None:
        """On the event loop that admitted *socket* only."""
        members = self._subscribers.get(key)
        if members is not None:
            members.pop(socket, None)
            if not members:
                del self._subscribers[key]
        loop = socket._loop
        count = self._loop_counts.get(loop, 0) - 1
        if count > 0:
            self._loop_counts[loop] = count
        else:
            self._loop_counts.pop(loop, None)
        self._loops = tuple(self._loop_counts)


def install_settings_dispatch(state: Any) -> None:
    """Register this process's one settings listener with its runtime, at app setup."""
    dispatch = SettingsDispatch()
    state.factory_settings_dispatch = dispatch
    state.factory.on_settings_changed(dispatch.on_hint)


class SocketTickets:
    """One loop-owned, bounded ticket watch set; writer threads only set its wake."""

    def __init__(
        self,
        runtime: FactoryRuntime,
        user_id: str | None,
        *,
        project_id: str | None = None,
        settings_dispatch: SettingsDispatch | None = None,
    ) -> None:
        self._runtime = runtime
        self._settings_dispatch = settings_dispatch
        self._user_id = user_id
        self._project_id = project_id
        self._workspace = current_workspace_id()
        self._loop = asyncio.get_running_loop()
        self._wake = asyncio.Event()
        self._watched: dict[tuple[str, str], tuple[int, str | None] | None] = {}
        self._closed = False
        # The request's context, so the sweep reads as this socket's own rescan would.
        self._context = contextvars.copy_context()
        # project -> (tickets the sweep read, their positions, the watch generation it
        # read for), until the socket sends them.
        self._swept: dict[str, tuple[frozenset[str], dict[str, int], int, str | None]] = {}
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
        # The (workspace, project) this socket is registered under, while it is a subscription.
        self._settings_key: tuple[int, str] | None = None
        # Opted-in project changes, and those pending or last sent per kind.
        self._changes: frozenset[str] = frozenset()
        # Each pending kind maps to the generation of its latest mark.
        self._pending_changes: dict[str, int] = {}
        self._last_change_sent: dict[str, float] = {}
        # The one deferred wake for the next gap, and the time it is due.
        self._gap_timer: asyncio.TimerHandle | None = None
        self._gap_deadline: float | None = None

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

    def settings_written(self, hint: SettingsHint) -> None:
        """A settings write to this socket's project; on the event loop, from the dispatch."""
        if not self._closed and self._project_id == hint.project_id:
            if CHANGE_SETTINGS in self._changes:
                self.mark_change(CHANGE_SETTINGS)

    def mark_change(self, kind: str) -> None:
        self._pending_changes[kind] = self._pending_changes.get(kind, 0) + 1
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
        self._pending_changes = {
            kind: generation
            for kind, generation in self._pending_changes.items()
            if kind in self._changes
        }
        self.sync_settings_registration()

    def has_ticket_watches(self) -> bool:
        return bool(self._watched)

    def settings_subscribed(self) -> bool:
        """Whether this socket is a live per-project settings subscription."""
        return (
            self._project_id is not None and CHANGE_SETTINGS in self._changes and not self._closed
        )

    def ready_project_changes(self, now: float) -> list[tuple[str, int]]:
        """The pending kinds whose gap has passed, each with the generation it was marked at.

        Nothing is recorded as sent here: :meth:`sent_project_change` does that once a frame is
        out, so the gap runs from transmission. A kind still in its gap arms the socket's one
        deferred wake.
        """
        ready: list[tuple[str, int]] = []
        due: float | None = None
        for kind, generation in sorted(self._pending_changes.items()):
            last = self._last_change_sent.get(kind)
            if last is None or now - last >= PROJECT_CHANGE_GAP_S:
                ready.append((kind, generation))
            else:
                waiting = last + PROJECT_CHANGE_GAP_S
                due = waiting if due is None else min(due, waiting)
        if due is not None:
            self._arm_gap_timer(due)
        return ready

    def sent_project_change(self, kind: str, generation: int, now: float) -> None:
        """Record a frame's transmission. A mark made during its ownership check stays pending."""
        if self._pending_changes.get(kind) == generation:
            del self._pending_changes[kind]
        self._last_change_sent[kind] = now

    def _arm_gap_timer(self, due: float) -> None:
        if self._gap_timer is not None and self._gap_deadline is not None:
            if self._gap_deadline <= due:
                return
        self._cancel_gap_timer()
        self._gap_deadline = due
        self._gap_timer = self._loop.call_later(
            max(0.0, due - time.monotonic()), self._gap_elapsed
        )

    def _gap_elapsed(self) -> None:
        self._gap_timer = None
        self._gap_deadline = None
        self._wake.set()

    def _cancel_gap_timer(self) -> None:
        if self._gap_timer is not None:
            self._gap_timer.cancel()
        self._gap_timer = None
        self._gap_deadline = None

    def offer(
        self,
        project_id: str,
        ticket_ids: frozenset[str],
        positions: dict[str, int],
        generation: int,
        membership: str | None = None,
    ) -> None:
        """Hand over a sweep's read of *ticket_ids* in *project_id*; the socket sends it.

        Called on the loop, so a slow client never holds up the sweep for other sockets.
        A read taken before a newer watch or full read is dropped: that one is fresher.
        """
        if self._closed or generation != self._generation:
            return
        self._swept[project_id] = (ticket_ids, positions, generation, membership)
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
        watched: dict[tuple[str, str], tuple[int, str | None] | None] = {}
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
        # Only hints for the projects this socket watches reach it.
        self._runtime.watch_ticket_activity(
            self._hinted, {(self._workspace, project_id) for project_id in kept}
        )
        if self._sweep is not None:
            self._sweep.rewatched(self)
        return True

    def watched_projects(self) -> dict[str, list[str]]:
        projects: dict[str, list[str]] = defaultdict(list)
        for project_id, ticket_id in self._watched:
            projects[project_id].append(ticket_id)
        return projects

    async def frames(
        self,
        *,
        snapshot: bool = False,
        read: bool = True,
        authorizations: dict[str, FactoryCaller | None] | None = None,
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
                        positions, owner, membership = await asyncio.to_thread(
                            self._read_positions, project_id, ticket_ids, authorizations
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
                    covered, positions, _generation, membership = swept[project_id]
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
                    elif (
                        snapshot
                        or previous is None
                        or position > previous[0]
                        or membership != previous[1]
                    ):
                        if membership is not None or (previous and previous[1] is not None):
                            frame["approval_membership"] = membership
                        yield {"type": "ticket_activity", **frame, "position": position}
                        self._watched[key] = (position, membership)
        finally:
            if read:
                # A sweep pass that captured the generation while this read was in flight
                # read older state; bumping again drops it, including anything it already
                # handed over.
                self._generation += 1
                self._swept = {}

    def _read_positions(
        self,
        project_id: str,
        ticket_ids: list[str],
        authorizations: dict[str, FactoryCaller | None] | None = None,
    ) -> tuple[dict[str, int], str | _Unknown | None, str | None]:
        """Positions of *ticket_ids*, and the owner the access check saw.

        Runs on a worker thread, so it reads none of this socket's loop-owned state. A
        denied read returns no positions (the tickets become removals) and
        ``UNKNOWN_OWNER``. It rechecks access even on idle ticks, so revocation does not
        wait for a write.
        """
        try:
            if authorizations is not None and project_id in authorizations:
                caller = authorizations[project_id]
                if caller is None:
                    return {}, UNKNOWN_OWNER, None
            else:
                caller = project_access(self._runtime, project_id, self._user_id)
                if authorizations is not None:
                    authorizations[project_id] = caller
        except OmnigentError as error:
            if error.code != ErrorCode.NOT_FOUND:
                raise
            if authorizations is not None:
                authorizations[project_id] = None
            return {}, UNKNOWN_OWNER, None
        positions = self._runtime.tickets.newest_positions(project_id, ticket_ids)
        return positions, caller.project.user_id, caller.project.config.get(APPROVAL_MEMBERSHIP)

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

    def notify(self) -> None:
        self._wake.set()

    def close(self) -> None:
        self._closed = True
        self._runtime.watch_ticket_activity(self._hinted, ())
        self.unregister_settings()

    def sync_settings_registration(self) -> None:
        """Register under this project while this is a settings subscription. On the loop."""
        project_id = self._project_id
        key = (self._workspace, project_id) if project_id and self.settings_subscribed() else None
        if key == self._settings_key:
            return
        self.unregister_settings()
        if key is not None and self._settings_dispatch is not None:
            self._settings_dispatch.add(self, key)
            self._settings_key = key

    def unregister_settings(self) -> None:
        """Remove the settings registration and the deferred wake, if any. On the loop."""
        self._cancel_gap_timer()
        key, self._settings_key = self._settings_key, None
        if key is not None and self._settings_dispatch is not None:
            self._settings_dispatch.remove(self, key)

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


def _rescan_wait_s(interval: float, factor: int, until_heartbeat: float) -> float:
    """An idle socket's wait before its next rescan: *factor* intervals, at most to its heartbeat.

    :param interval: The socket's rescan interval, e.g. ``RESCAN_INTERVAL_S``.
    :param factor: Doubles after each rescan that sent nothing, up to ``IDLE_RESCAN_MAX_FACTOR``.
    :param until_heartbeat: Seconds from the last rescan until the next heartbeat is due.
    :returns: Seconds after the last rescan; never less than one *interval*.
    """
    return min(interval * factor, max(interval, until_heartbeat))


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
) -> tuple[
    str | _Unknown | None,
    str | None,
    list[tuple[SocketTickets, int, frozenset[str], dict[str, int]]],
]:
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
        return owner, None, []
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
                    "Ticket activity sweep read failed; retrying next pass",
                    exc_info=True,
                    extra=debug_event("factory_activity_sweep_read_failed", project_id=project_id),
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
    return owner, project.config.get(APPROVAL_MEMBERSHIP) if project else None, results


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
                _logger.warning(
                    "Factory updates sweep failed; retrying next pass",
                    exc_info=True,
                    extra=debug_event("factory_updates_sweep_failed"),
                )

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
                owner, membership, results = await asyncio.to_thread(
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
                member.offer(project_id, ticket_ids, positions, generation, membership)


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


def _factory_on_for(runtime: FactoryRuntime, user_id: str | None) -> bool:
    """Whether Factory is on for the deployment and for *user_id*. Runs no query."""
    return runtime.may_be_enabled() and runtime.enabled_for(user_id)


def _owner_check(runtime: FactoryRuntime, project_id: str, user_id: str | None) -> bool:
    """Whether *user_id* owns *project_id* live. A denial or a missing project is ``False``.

    Any other error propagates: an operational failure is not an authorization answer.
    """
    try:
        project_access(runtime, project_id, user_id, owner_only=True)
    except OmnigentError:
        return False
    return True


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
        tickets = SocketTickets(
            runtime,
            user_id,
            project_id=project_id,
            settings_dispatch=getattr(websocket.app.state, "factory_settings_dispatch", None),
        )
        board = SocketBoard(
            runtime,
            user_id,
            project_id,
            lambda: websocket.app.state.feature_flags.enabled(Feature.FACTORY_BOARD_PUSH),
            tickets.notify,
        )
        emit_lock = asyncio.Lock()
        last_sent = time.monotonic()
        # A watch, ticket frame or project change returns the rescan to one interval.
        rescan_reset = asyncio.Event()

        async def send(frame: dict[str, Any]) -> None:
            nonlocal last_sent
            from omnigent.runtime import telemetry

            telemetry.record_message_payload(frame)
            telemetry.inject_trace_context(frame)
            await websocket.send_text(json.dumps(frame))
            last_sent = time.monotonic()

        async def emit(
            *,
            snapshot: bool = False,
            read: bool = True,
            authorizations: dict[str, FactoryCaller | None] | None = None,
        ) -> None:
            async with contextlib.aclosing(
                tickets.frames(snapshot=snapshot, read=read, authorizations=authorizations)
            ) as frames:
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
                # A settings subscription ignores ticket interests, so its socket reads no tickets.
                ignore_tickets = tickets.settings_subscribed() and (
                    bool(message.get("tickets")) or message.get("board") is True
                )
                accepted = await admitted_changes(message) if "changes" in message else None
                async with emit_lock:
                    if accepted is not None:
                        tickets.set_changes(accepted)
                    authorizations: dict[str, FactoryCaller | None] = {}
                    board_active = (
                        False
                        if tickets.settings_subscribed()
                        else await board.watch(message, authorizations)
                    )
                    # Acknowledge the watch first, then the board subscription so a handoff's
                    # reset cannot clear the board acknowledgement.
                    await send({"type": "snapshot", "items": []})
                    if "board" in message:
                        await send(
                            {
                                "type": "board_subscribed",
                                "project_id": project_id,
                                "active": board_active,
                            }
                        )
                    if not ignore_tickets and tickets.watch(message):
                        await emit(snapshot=True, authorizations=authorizations)
                        rescan_reset.set()
                await rejoin()

        sweep = _sweep_for(websocket.app.state)

        async def admitted_changes(message: dict[str, Any]) -> list[str] | None:
            """The change kinds this watch sets, or ``None`` to leave the subscription as it is.

            Settings are admitted for the project's owner, on a socket with no ticket watches.
            An empty list unsubscribes. A watch with ticket interests, or a settings request
            from a socket that is a ticket socket, is ignored and returns ``None``.
            """
            requested = message.get("changes")
            ticket_interest = bool(message.get("tickets")) or message.get("board") is True
            if ticket_interest or project_id is None or not isinstance(requested, list):
                return None if ticket_interest else []
            if CHANGE_SETTINGS not in requested:
                return []
            if tickets.has_ticket_watches() or board.active:
                return None
            # The viewer must be the owner, so the gate is read in memory before any project read.
            if not _factory_on_for(runtime, user_id):
                raise ProjectSubscriptionEnded(SETTINGS_ENDED_CLOSE_CODE)
            try:
                owner = await asyncio.to_thread(
                    tickets.in_context, _owner_check, runtime, project_id, user_id
                )
            except Exception as error:
                # Not an answer: close, so the client's reconnect asks again.
                raise ProjectSubscriptionEnded(status.WS_1011_INTERNAL_ERROR) from error
            if not owner:
                raise ProjectSubscriptionEnded(SETTINGS_ENDED_CLOSE_CODE)
            return [CHANGE_SETTINGS]

        async def send_project_changes() -> None:
            for kind, generation in tickets.ready_project_changes(time.monotonic()):
                project_id_ = tickets.project_id
                if project_id_ is None:
                    continue
                if not _factory_on_for(runtime, user_id):
                    # A hint pending after Factory went off: end, with no project read.
                    raise ProjectSubscriptionEnded(SETTINGS_ENDED_CLOSE_CODE)
                try:
                    owner = await asyncio.to_thread(
                        tickets.in_context, _owner_check, runtime, project_id_, user_id
                    )
                except Exception as error:
                    # 1011 reconnects, and the reconnect re-reads settings when it opens, so the
                    # missed change is picked up.
                    raise ProjectSubscriptionEnded(status.WS_1011_INTERNAL_ERROR) from error
                if not owner:
                    # The viewer no longer owns the project: the subscription ends for good.
                    raise ProjectSubscriptionEnded(SETTINGS_ENDED_CLOSE_CODE)
                await send({"type": CHANGE_FRAME_TYPES[kind], "project_id": project_id_})
                tickets.sent_project_change(kind, generation, time.monotonic())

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
            factor = 1

            def scan_wait() -> float:
                if interval is None:
                    return math.inf
                until_heartbeat = last_sent + HEARTBEAT_INTERVAL_S - last_scan
                return _rescan_wait_s(interval, factor, until_heartbeat)

            while True:
                # A slow rescan must not hold back the heartbeat the client's watchdog expects.
                due = min(
                    last_scan + scan_wait(),
                    last_sent + HEARTBEAT_INTERVAL_S,
                    read_at + HEARTBEAT_INTERVAL_S,
                )
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(rescan_reset.wait(), max(0.0, due - time.monotonic()))
                if rescan_reset.is_set():
                    # The watch or wake that set it just read: the next rescan is one interval on.
                    rescan_reset.clear()
                    factor = 1
                    last_scan = time.monotonic()
                if time.monotonic() - read_at >= HEARTBEAT_INTERVAL_S:
                    read_at = time.monotonic()
                    if await board.check_gate():
                        async with emit_lock:
                            await send(
                                {
                                    "type": "board_subscribed",
                                    "project_id": project_id,
                                    "active": False,
                                }
                            )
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
                    if interval is not None and time.monotonic() - last_scan >= scan_wait():
                        sent_before = last_sent
                        await emit()
                        last_scan = time.monotonic()
                        idle = last_sent == sent_before
                        factor = min(factor * 2, IDLE_RESCAN_MAX_FACTOR) if idle else 1
                    if time.monotonic() - last_sent >= HEARTBEAT_INTERVAL_S:
                        # Factory off for a settings subscription ends it; the check reads no data.
                        if tickets.settings_subscribed() and not _factory_on_for(runtime, user_id):
                            raise ProjectSubscriptionEnded(SETTINGS_ENDED_CLOSE_CODE)
                        await send({"type": "heartbeat"})

        async def wakes() -> None:
            while True:
                await tickets.wait()
                async with emit_lock:
                    authorizations: dict[str, FactoryCaller | None] = {}
                    sent_before = last_sent
                    # A hint rereads; a sweep's handover is sent without another read.
                    await emit(read=tickets.take_read_needed(), authorizations=authorizations)
                    if last_sent != sent_before:
                        rescan_reset.set()
                    # Board frames keep the socket alive but do not rescan watched tickets.
                    if board.ready:
                        frame = await board.frame(authorizations)
                        if frame is not None:
                            await send(frame)
                        else:
                            await send(
                                {
                                    "type": "board_subscribed",
                                    "project_id": project_id,
                                    "active": False,
                                }
                            )
                    sent_before = last_sent
                    await send_project_changes()
                    if last_sent != sent_before:
                        rescan_reset.set()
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
                    if error.code == status.WS_1011_INTERNAL_ERROR:
                        # The client reconnects with backoff; log the failed read behind it.
                        _logger.warning(
                            "Factory settings subscription read failed; closing for a reconnect",
                            exc_info=error.__cause__ or error,
                        )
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
            tickets.close()
            for task in tasks:
                task.cancel()
            try:
                await asyncio.gather(*tasks, return_exceptions=True)
            finally:
                # A reader can hold the board's lifecycle; its teardown runs after,
                # even if this is cancelled.
                await await_joined(board.close())
            with contextlib.suppress(RuntimeError):
                await websocket.close(code=close_code)

    return router
