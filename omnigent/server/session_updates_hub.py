"""One shared tick for all of a user's ``WS /v1/sessions/updates`` sockets.

Every interval, each updates socket re-checks the sessions it watches so a
change made anywhere (this replica, another replica, or the passage of time for
liveness) reaches the sidebar within one interval. A user with several tabs
holds several sockets that mostly watch the same rows, so the sockets of one
user on this process share a hub: on each tick the first socket to arrive reads
the union of their watch-sets once, and the others use that result.

The hub owns no task. The read runs in the task of whichever member socket
reached the tick first, inside that socket's own request context, so no work
outlives the socket that started it. If that socket goes away mid-read, one
waiting member runs the read itself for the same tick. The next tick is due one
interval after a read ends, as for a lone socket, so a slow read pushes it back.

The hub also keeps, per watched row, what the row was last built from and the
resulting payload, so a tick rebuilds only rows whose inputs moved.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any

import cachetools

from omnigent.db.workspace_cache import WorkspaceScopedCache

# The clock and sleep the schedule uses; tests replace them to step time exactly.
_monotonic = time.monotonic
_sleep = asyncio.sleep

# Hubs one process keeps at once; past this the least recently joined is
# dropped from the registry (its sockets keep using it, unshared).
_MAX_HUBS = 4096

TickDumps = dict[str, dict[str, Any] | None]


class SessionUpdatesHub:
    """Shared tick state for one user's updates sockets in one workspace.

    :ivar rows: Per watched session id, the inputs its payload was last
        built from and that payload, e.g. ``{"conv_abc": (inputs, {...})}``.
        Pruned to the watched rows on every tick.
    """

    def __init__(self) -> None:
        self._members: dict[object, Callable[[], list[str]]] = {}
        self._tick: float | None = None
        self._result: asyncio.Future[tuple[float, TickDumps]] | None = None
        self._interval = 0.0
        self._due: float | None = None
        self.rows: dict[str, tuple[Any, dict[str, Any]]] = {}

    def watched(self) -> list[str]:
        """The union of the members' watch-sets, in first-watched order."""
        return list(dict.fromkeys(cid for watched in self._members.values() for cid in watched()))

    async def wait_for_tick(self, interval: float, last: float | None) -> float:
        """
        Sleep until this hub's next tick, one interval after its last read ended.

        :param interval: Seconds from the end of one read to the next tick, e.g. ``4.0``.
        :param last: The tick this member last woke for, or ``None`` on its first.
            The next one is at least one interval later, even when no read
            moved the schedule because nothing was watched.
        :returns: The tick's scheduled monotonic time, the same for every
            member waking for the same read.
        """
        self._interval = interval
        while True:
            now = _monotonic()
            reading = self._result is not None and not self._result.done()
            if self._due is None:
                self._due = now + interval
            due = self._due if last is None else max(self._due, last + interval)
            if not reading and due + interval <= now:
                # This member's tick is a whole interval stale (no read moved the
                # schedule): restart the schedule, never replay missed ticks.
                self._due = due = now + interval
            if due > now:
                await _sleep(due - now)
            elif reading and self._result is not None and (self._tick or 0.0) < due:
                # An earlier tick's read is still running: wait for it, then take
                # the schedule it sets. A read for this tick is shared in tick().
                await asyncio.wait({self._result})
            else:
                return due

    async def tick(
        self, tick: float, read: Callable[[list[str]], Awaitable[TickDumps]]
    ) -> tuple[float, TickDumps]:
        """
        Return this tick's payloads, reading them once for all members.

        :param tick: The tick's scheduled time, the same for every member
            waking for it, e.g. ``3600.0``.
        :param read: Reads the payloads for a list of watched ids. Called by
            the first member to reach the tick, in that member's task.
        :returns: When the read started (monotonic), so a member can tell it
            from data it read itself afterwards, and ``{session_id: payload or
            None}`` for every id watched then; ``None`` marks a row the user
            can't read.
        :raises Exception: Whatever the read raised, for every member.
        """
        while True:
            result = self._result
            # A read in flight, or one for this tick or a later one, serves this tick too.
            if result is not None and (
                not result.done() or (self._tick is not None and self._tick >= tick)
            ):
                if not result.done():
                    # Our own cancellation still propagates out of wait().
                    await asyncio.wait({result})
                if not result.cancelled():
                    return result.result()
                if self._result is not result:
                    # Another member already took over the cancelled read.
                    continue
                # The member that started this read went away; read here instead.
            result = asyncio.get_running_loop().create_future()
            self._tick, self._result = tick, result
            started = _monotonic()
            try:
                dumps = await read(self.watched())
            except asyncio.CancelledError:
                result.cancel()
                raise
            except BaseException as error:
                self._due = _monotonic() + self._interval
                result.set_exception(error)
                # Members waiting on it re-raise it; don't warn when none are.
                result.exception()
                raise
            self._due = _monotonic() + self._interval
            result.set_result((started, dumps))
            return started, dumps


# Keyed by (user discovery key, admin view, event loop): a hub's tick result is
# a future of one loop, so sockets served by different loops never share one.
_hubs: WorkspaceScopedCache[tuple[str, bool, asyncio.AbstractEventLoop], SessionUpdatesHub] = (
    WorkspaceScopedCache(lambda: cachetools.LRUCache(maxsize=_MAX_HUBS))
)


def join_hub(
    key: tuple[str, bool], watched: Callable[[], list[str]]
) -> tuple[SessionUpdatesHub, Callable[[], None]]:
    """
    Join the hub for *key* on the running loop for the duration of one socket.

    :param key: Who may share a tick: the user's discovery key and whether the
        socket sees the admin view, e.g. ``("alice@example.com", True)``.
    :param watched: Returns the socket's current watch-set.
    :returns: The shared hub, and the call that leaves it when the socket
        closes. The hub leaves the registry with its last member.
    """
    scoped = (*key, asyncio.get_running_loop())
    member = object()
    hub = _hubs.get(scoped)
    if hub is None:
        hub = SessionUpdatesHub()
        _hubs[scoped] = hub
    hub._members[member] = watched

    def leave() -> None:
        hub._members.pop(member, None)
        if not hub._members and _hubs.get(scoped) is hub:
            _hubs.pop(scoped, None)

    return hub, leave
