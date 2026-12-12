"""Pull-based delivery of space data changes to the sockets watching each space.

Each space on the owner has a log of its committed changes. A commit gets the space's next
sequence number in the committing thread, then appends to the log on the event loop and wakes the
space's waiters. Committing does no per-socket work and never copies the set of subscribers.

Each socket pulls. Its sender holds a cursor ``(log, seq)`` and reads the entries after it,
filtered to its subscribed collections and to its user's viewer-scope entries. A socket that
falls behind what the log still retains, or whose log was evicted, asks for a fresh snapshot.

A log carries an incarnation: a random id chosen when the log is created. Eviction drops a log, and
the next log for the space is a new incarnation, so a cursor from before never reads as a gap.

Threads take ``_lock`` only to assign sequence numbers and to create, evict or close logs. The
event loop never takes it: it appends entries and wakes waiters, and it reads only what it holds.
"""

from __future__ import annotations

import asyncio
import secrets
import threading
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from typing import Any, Final

__all__ = [
    "CLOSE_MOVED",
    "CLOSE_TOO_MANY",
    "MAX_LOGGED_SPACES",
    "MAX_SUBSCRIPTIONS_PER_VIEWER",
    "RING_SIZE",
    "Cursor",
    "SpaceLog",
    "SpaceUpdateHub",
    "Subscriber",
]

# Close codes of the space update socket: 4409 means the space moved (reconnect with the routing
# key); 4429 means the viewer has too many sockets open.
CLOSE_MOVED: Final = 4409
CLOSE_TOO_MANY: Final = 4429
MAX_SUBSCRIPTIONS_PER_VIEWER: Final = 64
# Entries a log retains. A cursor that falls further behind than this is resynced.
RING_SIZE: Final = 1024
# Spaces (and viewer logs) that keep a log at once.
MAX_LOGGED_SPACES: Final = 256


@dataclass(eq=False)
class SpaceLog:
    """One space's log, or one viewer's slice of it (see the module docstring)."""

    incarnation: str
    # The last sequence number handed out (thread side, under the hub lock).
    counter: int = 0
    # The last sequence number appended (loop side).
    head: int = 0
    # Entries at or below this sequence are no longer retained.
    dropped_through: int = 0
    entries: deque[dict[str, Any]] = field(default_factory=deque)
    arrived: asyncio.Event = field(default_factory=asyncio.Event)
    # Set when the log is dropped; its waiters resync or close.
    evicted: bool = False
    closed: int | None = None


@dataclass(frozen=True)
class Cursor:
    """A socket's place in a space: the space log, its viewer's log, and the sequence read."""

    space: SpaceLog
    viewer: SpaceLog
    seq: int


@dataclass(eq=False)
class Subscriber:
    """One socket's registration. Loop only, except ``notice``, which any task may wait on.

    ``notice`` is set when the socket must look at ``closed`` or ``revoked``, and when a subscribe
    arrives while the socket is waiting; the sender clears it when it looks.
    """

    space_id: str
    user_id: str
    revoked: bool = False
    closed: int | None = None
    notice: asyncio.Event = field(default_factory=asyncio.Event)


class SpaceUpdateHub:
    """Logs by space and viewer, subscriber registrations, and the loop-side append."""

    def __init__(
        self,
        *,
        max_per_viewer: int = MAX_SUBSCRIPTIONS_PER_VIEWER,
        ring_size: int = RING_SIZE,
        max_spaces: int = MAX_LOGGED_SPACES,
    ) -> None:
        self._max_per_viewer = max_per_viewer
        self._ring_size = ring_size
        self._max_spaces = max_spaces
        self._loop: asyncio.AbstractEventLoop | None = None
        # Taken by threads only (commit, cursor, eviction, close); never by the event loop.
        self._lock = threading.Lock()
        self._logs: OrderedDict[str, SpaceLog] = OrderedDict()
        self._viewer_logs: OrderedDict[tuple[str, str], SpaceLog] = OrderedDict()
        # Loop only. Traversed on ownership loss and revocation, never on a commit.
        self._by_space: dict[str, set[Subscriber]] = {}
        self._by_user: dict[tuple[str, str], set[Subscriber]] = {}
        self._per_user: dict[str, int] = {}
        self._space_sockets: dict[str, int] = {}

    # -- threads ----------------------------------------------------------------------------

    def cursor(self, space_id: str, user_id: str) -> Cursor:
        """The cursor a snapshot for *user_id* on *space_id* reflects, creating logs as needed.

        Read before the snapshot's records, so every change at or below the cursor is in them.
        """
        with self._lock:
            log = self._log_locked(space_id)
            viewer = self._viewer_log_locked(space_id, user_id)
            return Cursor(space=log, viewer=viewer, seq=log.counter)

    def publish(self, space_id: str, scope: str, change: dict[str, Any], user_id: str) -> None:
        """Assign the next sequence number to a committed change and append it. Any thread.

        The append is scheduled while the lock is held, so the loop appends in sequence order.
        """
        with self._lock:
            log = self._log_locked(space_id)
            log.counter += 1
            event = {
                "seq": log.counter,
                "scope": scope,
                "user": user_id if scope == "viewer" else None,
                "incarnation": log.incarnation,
                **change,
            }
            self._to_loop(self._apply, space_id, log, event)

    def close_space(self, space_id: str, code: int = CLOSE_MOVED) -> None:
        """Drop the space's log and close its sockets with *code*. Any thread."""
        with self._lock:
            log = self._logs.pop(space_id, None)
            if log is not None:
                log.closed = code
                log.evicted = True
            # Sockets can be registered before their log exists (during authentication), so
            # they are notified whether or not there is one.
            self._to_loop(self._close_subscribers, space_id, code, log)
            self._drop_viewer_logs_locked(space_id)

    def evict_if_idle(self, space_id: str) -> None:
        """Drop the space's log when no socket is on it. Runs in a worker thread."""
        with self._lock:
            if self._space_sockets.get(space_id, 0):
                return
            log = self._logs.pop(space_id, None)
            if log is not None:
                log.evicted = True
                self._to_loop(self._wake, log)
            self._drop_viewer_logs_locked(space_id)

    def revoke_user(self, space_id: str, user_id: str) -> None:
        """Tell a user's sockets on *space_id* that their access ended. Any thread."""
        self._to_loop(self._revoke, space_id, user_id)

    def reconnect_space(self, space_id: str) -> None:
        """Close every socket on *space_id* with 4409 so each re-subscribes and is re-checked.

        Used when any access to the space changes, including through a group: the hub
        indexes sockets by user, so it cannot tell which ones a change reaches. Any thread.
        """
        self._to_loop(self._close_subscribers, space_id, CLOSE_MOVED, None)

    # -- lock-protected helpers (hold ``_lock``) -------------------------------------------

    def _log_locked(self, space_id: str) -> SpaceLog:
        log = self._logs.get(space_id)
        if log is None:
            log = self._logs[space_id] = SpaceLog(
                incarnation=secrets.token_hex(8),
                arrived=asyncio.Event(),
            )
            while len(self._logs) > self._max_spaces:
                evicted_space, evicted = self._logs.popitem(last=False)
                evicted.evicted = True
                self._to_loop(self._wake, evicted)
                self._drop_viewer_logs_locked(evicted_space)
        else:
            self._logs.move_to_end(space_id)
        return log

    def _viewer_log_locked(self, space_id: str, user_id: str) -> SpaceLog:
        key = (space_id, user_id)
        log = self._viewer_logs.get(key)
        if log is None:
            log = self._viewer_logs[key] = SpaceLog(
                incarnation=secrets.token_hex(8), arrived=asyncio.Event()
            )
            while len(self._viewer_logs) > self._max_spaces:
                _key, evicted = self._viewer_logs.popitem(last=False)
                evicted.evicted = True
                self._to_loop(self._wake, evicted)
        return log

    def _drop_viewer_logs_locked(self, space_id: str) -> None:
        for key in [key for key in self._viewer_logs if key[0] == space_id]:
            evicted = self._viewer_logs.pop(key)
            evicted.evicted = True
            self._to_loop(self._wake, evicted)

    def _to_loop(self, function: Any, *arguments: Any) -> None:
        loop = self._loop
        if loop is None:
            return
        try:
            loop.call_soon_threadsafe(function, *arguments)
        except RuntimeError:
            # The loop closed; its sockets are gone.
            return

    # -- the loop -------------------------------------------------------------------------

    def subscribe(self, space_id: str, user_id: str) -> Subscriber | None:
        """Register a socket; ``None`` when the user is at their cap. Loop only."""
        self._loop = asyncio.get_running_loop()
        if self._per_user.get(user_id, 0) >= self._max_per_viewer:
            return None
        subscriber = Subscriber(space_id, user_id)
        self._by_space.setdefault(space_id, set()).add(subscriber)
        self._by_user.setdefault((space_id, user_id), set()).add(subscriber)
        self._space_sockets[space_id] = self._space_sockets.get(space_id, 0) + 1
        self._per_user[user_id] = self._per_user.get(user_id, 0) + 1
        return subscriber

    def unsubscribe(self, subscriber: Subscriber) -> bool:
        """Remove a socket. Returns whether its space now has no sockets. Loop only."""
        spaces = self._by_space.get(subscriber.space_id)
        if spaces is not None:
            spaces.discard(subscriber)
            if not spaces:
                del self._by_space[subscriber.space_id]
        key = (subscriber.space_id, subscriber.user_id)
        users = self._by_user.get(key)
        if users is not None:
            users.discard(subscriber)
            if not users:
                del self._by_user[key]
        remaining = self._per_user.get(subscriber.user_id, 0) - 1
        if remaining > 0:
            self._per_user[subscriber.user_id] = remaining
        else:
            self._per_user.pop(subscriber.user_id, None)
        left = self._space_sockets.get(subscriber.space_id, 0) - 1
        if left > 0:
            self._space_sockets[subscriber.space_id] = left
            return False
        self._space_sockets.pop(subscriber.space_id, None)
        return True

    def _apply(self, space_id: str, log: SpaceLog, event: dict[str, Any]) -> None:
        """Append a committed change to its log and wake the space's waiters. Loop only."""
        seq = event["seq"]
        if event["scope"] == "shared":
            target: SpaceLog | None = log
        else:
            target = self._viewer_logs.get((space_id, event["user"]))
        if target is not None and not target.evicted:
            target.entries.append(event)
            if len(target.entries) > self._ring_size:
                dropped = target.entries.popleft()
                target.dropped_through = max(target.dropped_through, dropped["seq"])
        log.head = seq
        self._wake(log)

    def _wake(self, log: SpaceLog) -> None:
        """Wake everyone waiting on *log*: a fresh event replaces the one that was set."""
        arrived = log.arrived
        log.arrived = asyncio.Event()
        arrived.set()

    def _close_subscribers(self, space_id: str, code: int, log: SpaceLog | None) -> None:
        for subscriber in tuple(self._by_space.get(space_id, ())):
            subscriber.closed = code
            subscriber.notice.set()
        if log is not None:
            self._wake(log)

    def _revoke(self, space_id: str, user_id: str) -> None:
        for subscriber in tuple(self._by_user.get((space_id, user_id), ())):
            subscriber.revoked = True
            subscriber.notice.set()
