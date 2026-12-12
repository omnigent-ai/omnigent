"""Fan-out of space data changes to the sockets watching each space.

Each committed change gets the space's next sequence number on the owner, at the commit point.
The hub keeps a ring of recent changes per space, so a socket that joins a snapshot taken
earlier can catch up on what it missed.

Loop ownership: subscribing, unsubscribing, the ring, and all fan-out run on the event loop, so
subscriber state needs no lock. Threads reach the loop through ``call_soon_threadsafe``. Only
sequence assignment, which happens in the committing thread, takes a lock, and the loop never does.

Fan-out is chunked, yielding the loop between chunks. A socket whose queue overflows is told to
take a fresh snapshot; if it overflows again before that, it is closed.
"""

from __future__ import annotations

import asyncio
import threading
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from typing import Any, Final

__all__ = [
    "CLOSE_MOVED",
    "CLOSE_TOO_MANY",
    "FANOUT_CHUNK",
    "MAX_QUEUED_EVENTS",
    "MAX_RING_SPACES",
    "MAX_SUBSCRIPTIONS_PER_VIEWER",
    "RING_SIZE",
    "SpaceUpdateHub",
    "Subscriber",
]

# Close codes of the space update socket: 4409 means the space moved (reconnect with the routing
# key); 4429 means the viewer has too many sockets open.
CLOSE_MOVED: Final = 4409
CLOSE_TOO_MANY: Final = 4429
MAX_SUBSCRIPTIONS_PER_VIEWER: Final = 64
MAX_QUEUED_EVENTS: Final = 1024
# Recent changes kept per space for catch-up. A joiner older than these gets its own snapshot.
RING_SIZE: Final = 1024
# Spaces that keep a ring at once. Each ring holds up to RING_SIZE changes.
MAX_RING_SPACES: Final = 256
# Sockets served per loop turn when fanning a change out.
FANOUT_CHUNK: Final = 64


@dataclass(eq=False)
class Subscriber:
    """One socket's place in the hub. Its queue holds ``(kind, payload)`` pairs."""

    space_id: str
    user_id: str
    queue: asyncio.Queue[tuple[str, Any]] = field(
        default_factory=lambda: asyncio.Queue(maxsize=MAX_QUEUED_EVENTS)
    )
    # Set when the queue overflowed and a ``resync`` was queued; changes are dropped until then.
    overflowed: bool = False


class SpaceUpdateHub:
    """Subscribers, the per-space change ring, and fan-out (see the module docstring)."""

    def __init__(
        self,
        *,
        max_per_viewer: int = MAX_SUBSCRIPTIONS_PER_VIEWER,
        ring_size: int = RING_SIZE,
    ) -> None:
        self._max_per_viewer = max_per_viewer
        self._ring_size = ring_size
        self._loop: asyncio.AbstractEventLoop | None = None
        # Taken only by committing threads, never by the loop.
        self._sequence_lock = threading.Lock()
        self._sequences: dict[str, int] = {}
        self._by_space: dict[str, set[Subscriber]] = {}
        self._by_user: dict[tuple[str, str], set[Subscriber]] = {}
        self._per_user: dict[str, int] = {}
        # Rings for the most recently published spaces; a space past the cap has none, and its
        # joiners take their own snapshot.
        self._rings: OrderedDict[str, deque[dict[str, Any]]] = OrderedDict()
        self._highs: dict[str, int] = {}

    # -- threads --------------------------------------------------------------------------

    def current_seq(self, space_id: str) -> int:
        """The space's latest sequence number. Safe from any thread."""
        with self._sequence_lock:
            return self._sequences.get(space_id, 0)

    def publish(self, space_id: str, scope: str, change: dict[str, Any], user_id: str) -> None:
        """Assign the next sequence number to a committed change and deliver it. Any thread."""
        with self._sequence_lock:
            seq = self._sequences.get(space_id, 0) + 1
            self._sequences[space_id] = seq
        event = {
            "seq": seq,
            "scope": scope,
            "user": user_id if scope == "viewer" else None,
            **change,
        }
        self._to_loop(self._start_fanout, space_id, event)

    def close_space(self, space_id: str, code: int = CLOSE_MOVED) -> None:
        """End every socket on *space_id* with *code*. Any thread."""
        self._to_loop(self._close_space, space_id, code)

    def revoke_user(self, space_id: str, user_id: str) -> None:
        """Tell a user's sockets on *space_id* that their access ended. Any thread."""
        self._to_loop(self._revoke, space_id, user_id)

    def _to_loop(self, function: Any, *arguments: Any) -> None:
        loop = self._loop
        if loop is None:
            return
        try:
            loop.call_soon_threadsafe(function, *arguments)
        except RuntimeError:
            # The loop closed; its sockets are gone and unsubscribed themselves.
            return

    # -- the loop -------------------------------------------------------------------------

    def subscribe(self, space_id: str, user_id: str) -> Subscriber | None:
        """Register a socket for *space_id*; ``None`` when the user is at their cap. Loop only."""
        self._loop = asyncio.get_running_loop()
        if self._per_user.get(user_id, 0) >= self._max_per_viewer:
            return None
        subscriber = Subscriber(space_id, user_id)
        self._by_space.setdefault(space_id, set()).add(subscriber)
        self._by_user.setdefault((space_id, user_id), set()).add(subscriber)
        self._per_user[user_id] = self._per_user.get(user_id, 0) + 1
        return subscriber

    def unsubscribe(self, subscriber: Subscriber) -> None:
        """Remove a socket. Loop only."""
        spaces = self._by_space.get(subscriber.space_id)
        if spaces is None or subscriber not in spaces:
            return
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

    def replay_since(self, space_id: str, user_id: str, seq: int) -> list[dict[str, Any]] | None:
        """The changes a user may see with a sequence above *seq*, or ``None`` when the ring no
        longer reaches back to *seq*. Loop only."""
        if self._highs.get(space_id, 0) <= seq:
            return []
        ring = self._rings.get(space_id)
        if not ring or min(event["seq"] for event in ring) > seq + 1:
            return None
        return [
            event
            for event in ring
            if event["seq"] > seq and (event["scope"] == "shared" or event["user"] == user_id)
        ]

    def _start_fanout(self, space_id: str, event: dict[str, Any]) -> None:
        ring = self._rings.get(space_id)
        if ring is None:
            ring = self._rings[space_id] = deque(maxlen=self._ring_size)
            if len(self._rings) > MAX_RING_SPACES:
                evicted, _ring = self._rings.popitem(last=False)
                self._highs.pop(evicted, None)
        else:
            self._rings.move_to_end(space_id)
        ring.append(event)
        self._highs[space_id] = max(self._highs.get(space_id, 0), event["seq"])
        if event["scope"] == "shared":
            targets = list(self._by_space.get(space_id, ()))
        else:
            targets = list(self._by_user.get((space_id, event["user"]), ()))
        self._schedule(self._fan_out(targets, ("change", event)))

    async def _fan_out(self, targets: list[Subscriber], event: tuple[str, Any]) -> None:
        for start in range(0, len(targets), FANOUT_CHUNK):
            for subscriber in targets[start : start + FANOUT_CHUNK]:
                _offer(subscriber, event)
            await asyncio.sleep(0)

    def _close_space(self, space_id: str, code: int) -> None:
        self._schedule(self._fan_out(list(self._by_space.get(space_id, ())), ("close", code)))

    def _revoke(self, space_id: str, user_id: str) -> None:
        targets = list(self._by_user.get((space_id, user_id), ()))
        self._schedule(self._fan_out(targets, ("revoked", None)))

    def _schedule(self, coroutine: Any) -> None:
        assert self._loop is not None
        self._loop.create_task(coroutine)


def _offer(subscriber: Subscriber, event: tuple[str, Any]) -> None:
    """Queue an event for a socket. A full queue asks the socket for a fresh snapshot."""
    kind = event[0]
    if subscriber.overflowed and kind == "change":
        return
    try:
        subscriber.queue.put_nowait(event)
    except asyncio.QueueFull:
        if kind != "change":
            # A close or revocation must get through: drop what is queued to make room.
            while not subscriber.queue.empty():
                subscriber.queue.get_nowait()
            subscriber.queue.put_nowait(event)
            return
        subscriber.overflowed = True
        while not subscriber.queue.empty():
            subscriber.queue.get_nowait()
        subscriber.queue.put_nowait(("overflow", None))
