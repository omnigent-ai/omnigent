"""Pull-based delivery of space data changes to the sockets watching each space.

Each space on the owner has a log of its committed changes, but only while a socket watches it. A
commit gets the space's next sequence number in the committing thread, then appends to the log on
the event loop and wakes the log's waiters. A commit for an unwatched space creates nothing.
Committing does no per-socket work and never copies the set of subscribers.

Each socket pulls. Its sender holds a cursor ``(log, seq)`` and reads the entries after it,
filtered to its subscribed collections and to its user's viewer-scope entries. A socket that
falls behind what the log still retains, or whose log was evicted, asks for a fresh snapshot.

A log carries an incarnation: a random id chosen when the log is created. Eviction drops a log, and
the next log for the space is a new incarnation, so a cursor from before never reads as a gap.

Waiters are woken in chunks of :data:`WAKE_CHUNK` per loop turn, and a log has at most one pending
wake pass, so one commit does not wake every socket of a popular space in a single callback.

Threads and the loop share ``_lock``, which guards the sequence numbers, the logs, and the watcher
counts. It is held only for dictionary and counter updates, never across an await or a store call.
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
    "WAKE_CHUNK",
    "Cursor",
    "HubBusy",
    "SpaceLog",
    "SpaceUpdateHub",
    "Subscriber",
]

# Close codes of the space update socket: 4409 means the space moved (reconnect with the routing
# key); 4429 means the viewer has too many sockets open, or the process is at its log capacity.
CLOSE_MOVED: Final = 4409
CLOSE_TOO_MANY: Final = 4429
MAX_SUBSCRIPTIONS_PER_VIEWER: Final = 64
# Entries a log retains. A cursor that falls further behind than this is resynced.
RING_SIZE: Final = 1024
# Spaces (and viewer logs) that keep a log at once. Only watched spaces may hold one.
MAX_LOGGED_SPACES: Final = 256
# Waiters woken per loop turn, so one commit never wakes every socket of a space at once.
WAKE_CHUNK: Final = 64


class HubBusy(Exception):
    """Every logged space is watched, so this process cannot start another log."""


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
    # Futures of senders waiting for the next entry. Loop only.
    waiters: list[asyncio.Future[None]] = field(default_factory=list)
    wake_pending: bool = False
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

    ``notice`` is set when the socket must look at ``closed`` or ``revoked``; the sender
    clears nothing, and checks both each time it runs.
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
        self._lock = threading.Lock()
        self._logs: OrderedDict[str, SpaceLog] = OrderedDict()
        self._viewer_logs: OrderedDict[tuple[str, str], SpaceLog] = OrderedDict()
        # Live sockets per space; a watched space's logs are never evicted for capacity.
        self._watchers: dict[str, int] = {}
        # Loop only. Traversed on ownership loss and revocation, never on a commit.
        self._by_space: dict[str, set[Subscriber]] = {}
        self._by_user: dict[tuple[str, str], set[Subscriber]] = {}
        self._per_user: dict[str, int] = {}

    # -- threads ----------------------------------------------------------------------------

    def cursor(self, space_id: str, user_id: str) -> Cursor:
        """The cursor a snapshot for *user_id* on *space_id* reflects, creating logs as needed.

        Read before the snapshot's records, so every change at or below the cursor is in them.

        :raises HubBusy: when every logged space is watched, so no log can be made.
        """
        with self._lock:
            log = self._log_locked(space_id)
            viewer = self._viewer_log_locked(space_id, user_id)
            return Cursor(space=log, viewer=viewer, seq=log.counter)

    def publish(self, space_id: str, scope: str, change: dict[str, Any], user_id: str) -> None:
        """Assign the next sequence number to a committed change and append it. Any thread.

        A space with no log is unwatched: nothing is recorded, and a later cursor reads the store.
        The append is scheduled while the lock is held, so the loop appends in sequence order.
        """
        with self._lock:
            log = self._logs.get(space_id)
            if log is None:
                return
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
            if self._watchers.get(space_id, 0):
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
        if log is not None:
            self._logs.move_to_end(space_id)
            return log
        if len(self._logs) >= self._max_spaces and not self._evict_unwatched_locked(self._logs):
            raise HubBusy("every logged space has a live socket")
        log = self._logs[space_id] = SpaceLog(incarnation=secrets.token_hex(8))
        return log

    def _viewer_log_locked(self, space_id: str, user_id: str) -> SpaceLog:
        key = (space_id, user_id)
        log = self._viewer_logs.get(key)
        if log is not None:
            return log
        if len(self._viewer_logs) >= self._max_spaces and not self._evict_unwatched_locked(
            self._viewer_logs
        ):
            raise HubBusy("every logged viewer has a live socket")
        log = self._viewer_logs[key] = SpaceLog(incarnation=secrets.token_hex(8))
        return log

    def _evict_unwatched_locked(self, logs: OrderedDict[Any, SpaceLog]) -> bool:
        """Drop the least recently used log whose space has no live socket. False if none is."""
        for key in logs:
            space_id = key if isinstance(key, str) else key[0]
            if self._watchers.get(space_id, 0):
                continue
            evicted = logs.pop(key)
            evicted.evicted = True
            self._to_loop(self._wake, evicted)
            return True
        return False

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
        self._per_user[user_id] = self._per_user.get(user_id, 0) + 1
        with self._lock:
            self._watchers[space_id] = self._watchers.get(space_id, 0) + 1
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
                # The viewer's last socket on the space left: its viewer log is no longer used.
                with self._lock:
                    viewer = self._viewer_logs.pop(key, None)
                    if viewer is not None:
                        viewer.evicted = True
                        self._wake(viewer)
        remaining = self._per_user.get(subscriber.user_id, 0) - 1
        if remaining > 0:
            self._per_user[subscriber.user_id] = remaining
        else:
            self._per_user.pop(subscriber.user_id, None)
        with self._lock:
            left = self._watchers.get(subscriber.space_id, 0) - 1
            if left > 0:
                self._watchers[subscriber.space_id] = left
                return False
            self._watchers.pop(subscriber.space_id, None)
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
        """Wake the log's waiters in chunks, at most one pending pass per log. Loop only."""
        if not log.waiters or log.wake_pending or self._loop is None:
            return
        log.wake_pending = True
        self._loop.call_soon(self._wake_chunk, log)

    def _wake_chunk(self, log: SpaceLog) -> None:
        chunk, log.waiters = log.waiters[:WAKE_CHUNK], log.waiters[WAKE_CHUNK:]
        for waiter in chunk:
            if not waiter.done():
                waiter.set_result(None)
        if log.waiters and self._loop is not None:
            self._loop.call_soon(self._wake_chunk, log)
        else:
            log.wake_pending = False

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
