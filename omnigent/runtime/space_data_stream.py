"""Pull-based delivery of space data changes to the sockets watching each space.

The hub belongs to the event loop. Its state (logs, watcher counts, subscribers, sequence numbers)
is read and written only on the loop, so it takes no lock. Worker threads reach it through
``loop.call_soon_threadsafe``: a commit hands its change over, and the loop assigns the sequence
number and appends it. A cursor is taken on the loop before a snapshot reads the store, so every
change at or below the cursor was committed before the read.

Each space has a log of its committed changes, but only while a socket watches it. A commit for an
unwatched space records nothing. A log carries an incarnation: a random id chosen when the log is
created. Eviction drops a log, and the next log for the space is a new incarnation, so a cursor
from before never reads as a gap.

Each socket pulls. Its sender holds a cursor ``(log, seq)`` and reads the entries after it,
filtered to its subscribed collections and to its user's viewer-scope entries. A socket that falls
behind what the log still retains, or whose log was evicted, asks for a fresh snapshot.

Waiters are woken in chunks of :data:`WAKE_CHUNK` per loop turn, with at most one pending wake
pass per log. Closing or revoking a space's sockets is chunked the same way, so no callback
touches every socket of a popular space at once.

While push is on, a connected socket costs a heartbeat every 30 s, which also re-reads the
feature flag, and a reconnect with a fresh snapshot at its lifetime bound (ten minutes by
default). A socket waiting for its space to be ready polls nothing: it wakes on a change for
the space, a known deadline or its heartbeat. A revoke re-checks each distinct viewer watching
the space once. While the feature is off no socket is accepted, so none of this runs.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import secrets
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from typing import Any, Final

__all__ = [
    "CLOSE_MOVED",
    "CLOSE_REVISION_REPLACED",
    "CLOSE_TOO_MANY",
    "MAX_LOGGED_SPACES",
    "MAX_SUBSCRIBERS_PER_SPACE",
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
# key); 4412 means the subscribe named a revision another publication replaced, which the close
# reason names (subscribe again once the page loads the published one); 4429 means the viewer
# has too many sockets open, or the process is at its log capacity.
CLOSE_MOVED: Final = 4409
CLOSE_REVISION_REPLACED: Final = 4412
CLOSE_TOO_MANY: Final = 4429
MAX_SUBSCRIPTIONS_PER_VIEWER: Final = 64
# Entries a log retains. A cursor that falls further behind than this is resynced.
RING_SIZE: Final = 1024
# The space logs, and separately the viewer logs, a process keeps at once: each map is bounded
# by this. Only watched spaces hold them: a watched space keeps its space log, and each distinct
# viewer watching it a viewer log. One user's sockets on distinct spaces (at most
# MAX_SUBSCRIPTIONS_PER_VIEWER) take that many of each, so a few such users can fill both. It is
# a per-process memory bound: a socket refused past it (4429) falls back to client re-reads.
# An entry names a collection and a record (identifiers of at most 64 characters), a version and
# a revision; at those bounds it retains about 0.9 KB (measured), so all the logs together, each
# full at RING_SIZE, retain at most about 430 MiB, and typical entries about two thirds of that.
MAX_LOGGED_SPACES: Final = 256
# Waiters woken, and sockets closed, per loop turn.
WAKE_CHUNK: Final = 64
# How long a worker thread waits for the loop to answer a question about its sockets.
LOOP_ANSWER_TIMEOUT_SECONDS: Final = 5.0
# Sockets one space may hold in this process. A close or revocation walks them, so the bound keeps
# that walk to a fixed size; a socket past it is refused with 4429.
MAX_SUBSCRIBERS_PER_SPACE: Final = 1024


class HubBusy(Exception):
    """Every logged space is watched, so this process cannot start another log."""


@dataclass(eq=False)
class SpaceLog:
    """One space's log, or one viewer's slice of it (see the module docstring)."""

    incarnation: str
    # The last sequence number assigned.
    counter: int = 0
    # The last sequence number appended.
    head: int = 0
    # Entries at or below this sequence are no longer retained.
    dropped_through: int = 0
    entries: deque[dict[str, Any]] = field(default_factory=deque)
    # Futures of senders waiting for the next entry.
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
    checks both each time it runs. ``registered_at`` is the monotonic time of the
    registration, so an ownership change can reach only the sockets that predate it.
    """

    space_id: str
    user_id: str
    registered_at: float = 0.0
    # The viewer's log key (its registration, not only its username); the user ID by default.
    viewer_key: str = ""
    # The workspace the socket's account belongs to: one user ID names a different account in
    # each workspace, so ending one account must not reach another's sockets.
    workspace_id: int = 0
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
        max_subscribers_per_space: int = MAX_SUBSCRIBERS_PER_SPACE,
    ) -> None:
        self._max_per_viewer = max_per_viewer
        self._max_subscribers_per_space = max_subscribers_per_space
        self._ring_size = ring_size
        self._max_spaces = max_spaces
        self._loop: asyncio.AbstractEventLoop | None = None
        self._logs: OrderedDict[str, SpaceLog] = OrderedDict()
        self._viewer_logs: OrderedDict[tuple[str, str], SpaceLog] = OrderedDict()
        # Live sockets per space; a watched space's logs are never evicted for capacity.
        self._watchers: dict[str, int] = {}
        self._by_space: dict[str, set[Subscriber]] = {}
        self._by_user: dict[tuple[str, str], set[Subscriber]] = {}
        # Sockets per (space, viewer key): a viewer log is released when its last one leaves.
        self._by_viewer: dict[tuple[str, str], set[Subscriber]] = {}
        # The spaces an account, (workspace ID, user ID), has a socket on, so one account's
        # invalidation visits only those; and its socket count, for the per-viewer cap.
        self._spaces_of_user: dict[tuple[int, str], set[str]] = {}
        self._per_user: dict[tuple[int, str], int] = {}
        # Account endings applied so far (see :meth:`account_endings`).
        self._account_endings = 0

    # -- handing work to the loop (any thread) --------------------------------------------

    def publish(self, space_id: str, scope: str, change: dict[str, Any], viewer_key: str) -> None:
        """Hand a committed change to the loop, which assigns its sequence number. Any thread.

        Called after the change is committed, so a cursor taken later covers it. *viewer_key*
        names the writer's viewer log (its registration, not only its username), so a name
        registered again never reads the earlier registration's viewer changes.
        """
        self._to_loop(self._publish, space_id, scope, change, viewer_key)

    def close_space(self, space_id: str, code: int = CLOSE_MOVED) -> None:
        """Drop the space's logs and close its sockets with *code*. Any thread."""
        self._to_loop(self._close_space, space_id, code)

    def revoke_user(self, space_id: str, user_id: str) -> None:
        """Tell a user's sockets on *space_id* that their access ended. Any thread."""
        self._to_loop(self._revoke, space_id, user_id)

    def revoke_user_sockets(self, user_id: str, workspace_id: int = 0) -> None:
        """Tell the account's sockets on every space that their access ended: *user_id* in
        *workspace_id* only, never the same user ID's account in another workspace. Any
        thread."""
        self._to_loop(self._revoke_user_sockets, user_id, workspace_id)

    def watching_users(self, space_id: str) -> list[str]:
        """The distinct users with a live socket on *space_id*. Any thread, off the loop.

        The hub's state lives on the event loop, so this round-trips to it; a space with
        no socket answers empty, so callers add no work when nothing watches it.
        """
        loop = self._loop
        if loop is None:
            return []
        try:
            if asyncio.get_running_loop() is loop:
                return self._users_of(space_id)
        except RuntimeError:
            pass
        answer: concurrent.futures.Future[list[str]] = concurrent.futures.Future()

        def copy_back() -> None:
            try:
                answer.set_result(self._users_of(space_id))
            except BaseException as error:  # reported to the waiting caller
                answer.set_exception(error)

        try:
            loop.call_soon_threadsafe(copy_back)
        except RuntimeError:
            return []  # the loop is closed: it serves no socket any more
        try:
            return answer.result(timeout=LOOP_ANSWER_TIMEOUT_SECONDS)
        except concurrent.futures.TimeoutError:
            # The loop did not answer in time. Rather than skip what the caller checks, every
            # socket on the space reconnects, once the loop runs again, and is checked anew.
            self.reconnect_space(space_id)
            return []

    def _users_of(self, space_id: str) -> list[str]:
        """The distinct users with a live socket on *space_id*. Loop only."""
        return sorted({subscriber.user_id for subscriber in self._by_space.get(space_id, ())})

    def _revoke_user_sockets(self, user_id: str, workspace_id: int) -> None:
        """Revoke the user's sockets on every space they hold, by the user's own index.

        Loop only; the index holds at most the user's socket cap of spaces."""
        self._account_endings += 1
        for space_id in tuple(self._spaces_of_user.get((workspace_id, user_id), ())):
            for subscriber in tuple(self._by_user.get((space_id, user_id), ())):
                if subscriber.workspace_id == workspace_id:
                    subscriber.revoked = True
                    subscriber.notice.set()

    def account_endings(self) -> int:
        """The account endings applied so far. Loop only; binds the serving loop, so an ending
        posted from now on is applied there and counted, also before any socket registers.

        A socket compares it across its admission: an ending applied in between found no
        registered socket of its to close."""
        self._loop = asyncio.get_running_loop()
        return self._account_endings

    def has_sockets(self, space_id: str) -> bool:
        """Whether *space_id* has a live socket in this process. Loop only; in memory."""
        return bool(self._by_space.get(space_id))

    def reconnect_space(self, space_id: str) -> None:
        """Reconnect this space's current subscribers: close each with 4409, so it re-subscribes
        and is re-checked. Any thread."""
        self._to_loop(self._close_space, space_id, CLOSE_MOVED, False)

    def reconnect_space_registered_before(self, space_id: str, before: float) -> None:
        """Close with 4409 only the sockets registered before *before*, so each
        re-subscribes and is re-checked. Any thread.

        A socket that arrives after an ownership notification waits out that change's
        grace itself, so the change must not reach it.
        """
        self._to_loop(self._close_registered_before, space_id, before)

    def _close_registered_before(self, space_id: str, before: float) -> None:
        """Close the space's pre-*before* sockets with 4409. Loop only."""
        older = tuple(
            subscriber
            for subscriber in self._by_space.get(space_id, ())
            if subscriber.registered_at <= before
        )
        self._close_chunk(older, 0, CLOSE_MOVED)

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

    def cursor(self, space_id: str, viewer_key: str) -> Cursor:
        """The cursor a snapshot for the viewer *viewer_key* on *space_id* reflects, creating
        logs as needed.

        Taken on the loop before the snapshot reads the store, so every change at or below the
        cursor is in the store read.

        :raises HubBusy: when every logged space is watched, so no log can be made.
        """
        log = self._log(space_id)
        viewer = self._viewer_log(space_id, viewer_key)
        return Cursor(space=log, viewer=viewer, seq=log.counter)

    def subscribe(
        self,
        space_id: str,
        user_id: str,
        viewer_key: str | None = None,
        workspace_id: int = 0,
    ) -> Subscriber | None:
        """Register a socket; ``None`` when the account is at its cap. *viewer_key* names the
        viewer log the socket reads (the user ID when omitted); *workspace_id* is the account's
        workspace."""
        self._loop = asyncio.get_running_loop()
        account = (workspace_id, user_id)
        if self._per_user.get(account, 0) >= self._max_per_viewer:
            return None
        if len(self._by_space.get(space_id, ())) >= self._max_subscribers_per_space:
            # Bounds the sockets one close or revocation walks.
            return None
        subscriber = Subscriber(
            space_id,
            user_id,
            registered_at=time.monotonic(),
            viewer_key=viewer_key or user_id,
            workspace_id=workspace_id,
        )
        self._by_space.setdefault(space_id, set()).add(subscriber)
        self._by_viewer.setdefault((space_id, subscriber.viewer_key), set()).add(subscriber)
        self._by_user.setdefault((space_id, user_id), set()).add(subscriber)
        self._spaces_of_user.setdefault(account, set()).add(space_id)
        self._per_user[account] = self._per_user.get(account, 0) + 1
        self._watchers[space_id] = self._watchers.get(space_id, 0) + 1
        return subscriber

    def unsubscribe(self, subscriber: Subscriber) -> bool:
        """Remove a socket. Returns whether its space now has no sockets."""
        spaces = self._by_space.get(subscriber.space_id)
        if spaces is not None:
            spaces.discard(subscriber)
            if not spaces:
                del self._by_space[subscriber.space_id]
        account = (subscriber.workspace_id, subscriber.user_id)
        key = (subscriber.space_id, subscriber.user_id)
        users = self._by_user.get(key)
        if users is not None:
            users.discard(subscriber)
            if not users:
                del self._by_user[key]
            if not any(other.workspace_id == subscriber.workspace_id for other in users):
                # The account's last socket on the space left: nothing to invalidate there.
                spaces = self._spaces_of_user.get(account)
                if spaces is not None:
                    spaces.discard(subscriber.space_id)
                    if not spaces:
                        del self._spaces_of_user[account]
        viewer_key = (subscriber.space_id, subscriber.viewer_key)
        viewers = self._by_viewer.get(viewer_key)
        if viewers is not None:
            viewers.discard(subscriber)
            if not viewers:
                del self._by_viewer[viewer_key]
                # The viewer's last socket on the space left: its viewer log is no longer used.
                viewer = self._viewer_logs.pop(viewer_key, None)
                if viewer is not None:
                    viewer.evicted = True
                    self._wake(viewer)
        remaining = self._per_user.get(account, 0) - 1
        if remaining > 0:
            self._per_user[account] = remaining
        else:
            self._per_user.pop(account, None)
        left = self._watchers.get(subscriber.space_id, 0) - 1
        if left > 0:
            self._watchers[subscriber.space_id] = left
            return False
        self._watchers.pop(subscriber.space_id, None)
        return True

    def evict_if_idle(self, space_id: str) -> None:
        """Drop the space's logs when no socket is on it."""
        if self._watchers.get(space_id, 0):
            return
        log = self._logs.pop(space_id, None)
        if log is not None:
            log.evicted = True
            self._wake(log)
        self._drop_viewer_logs(space_id)

    def _log(self, space_id: str) -> SpaceLog:
        log = self._logs.get(space_id)
        if log is not None:
            self._logs.move_to_end(space_id)
            return log
        if len(self._logs) >= self._max_spaces and not self._evict_unwatched(self._logs):
            raise HubBusy("every logged space has a live socket")
        log = self._logs[space_id] = SpaceLog(incarnation=secrets.token_hex(8))
        return log

    def _viewer_log(self, space_id: str, viewer_key: str) -> SpaceLog:
        key = (space_id, viewer_key)
        log = self._viewer_logs.get(key)
        if log is not None:
            return log
        if len(self._viewer_logs) >= self._max_spaces and not self._evict_unwatched(
            self._viewer_logs
        ):
            raise HubBusy("every logged viewer has a live socket")
        log = self._viewer_logs[key] = SpaceLog(incarnation=secrets.token_hex(8))
        return log

    def _evict_unwatched(self, logs: OrderedDict[Any, SpaceLog]) -> bool:
        """Drop the least recently used log whose space has no live socket. False if none is."""
        for key in logs:
            space_id = key if isinstance(key, str) else key[0]
            if self._watchers.get(space_id, 0):
                continue
            evicted = logs.pop(key)
            evicted.evicted = True
            self._wake(evicted)
            return True
        return False

    def _drop_viewer_logs(self, space_id: str) -> None:
        for key in [key for key in self._viewer_logs if key[0] == space_id]:
            evicted = self._viewer_logs.pop(key)
            evicted.evicted = True
            self._wake(evicted)

    def _publish(self, space_id: str, scope: str, change: dict[str, Any], viewer_key: str) -> None:
        """Assign the next sequence number to a committed change and append it. Loop only.

        A space with no log is unwatched: nothing is recorded, and a later cursor reads the store.
        """
        log = self._logs.get(space_id)
        if log is None:
            return
        log.counter += 1
        event = {
            "seq": log.counter,
            "scope": scope,
            "viewer": viewer_key if scope == "viewer" else None,
            "incarnation": log.incarnation,
            **change,
        }
        if scope == "shared":
            target: SpaceLog | None = log
        else:
            target = self._viewer_logs.get((space_id, viewer_key))
        if target is not None and not target.evicted:
            target.entries.append(event)
            if len(target.entries) > self._ring_size:
                dropped = target.entries.popleft()
                target.dropped_through = max(target.dropped_through, dropped["seq"])
        log.head = log.counter
        self._wake(log)

    def _wake(self, log: SpaceLog) -> None:
        """Wake the log's waiters in chunks, at most one pending pass per log."""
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

    def _close_space(self, space_id: str, code: int, drop_logs: bool = True) -> None:
        """Close the space's sockets with *code*, in chunks; drop its logs when asked."""
        log = self._logs.pop(space_id, None) if drop_logs else self._logs.get(space_id)
        if log is not None and drop_logs:
            log.closed = code
            log.evicted = True
        if drop_logs:
            self._drop_viewer_logs(space_id)
        self._close_chunk(tuple(self._by_space.get(space_id, ())), 0, code)
        if log is not None:
            self._wake(log)

    def _close_chunk(self, subscribers: tuple[Subscriber, ...], start: int, code: int) -> None:
        end = start + WAKE_CHUNK
        for subscriber in subscribers[start:end]:
            subscriber.closed = code
            subscriber.notice.set()
        if end < len(subscribers) and self._loop is not None:
            self._loop.call_soon(self._close_chunk, subscribers, end, code)

    def _revoke(self, space_id: str, user_id: str) -> None:
        for subscriber in tuple(self._by_user.get((space_id, user_id), ())):
            subscriber.revoked = True
            subscriber.notice.set()
