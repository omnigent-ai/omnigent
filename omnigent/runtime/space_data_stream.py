"""Fan-out of space data changes to the sockets watching each space.

The hub is owned by the event loop. Subscribing, unsubscribing and every fan-out run on the loop,
so the subscriber table needs no lock. Threads that commit writes or change access reach the hub
through ``call_soon_threadsafe``, and a change reaches only the sockets that may see it: a
viewer-scoped change goes only to the viewer who made it, and a revocation goes only to the user
it names.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, Final

__all__ = [
    "CLOSE_MOVED",
    "CLOSE_TOO_MANY",
    "MAX_QUEUED_EVENTS",
    "MAX_SUBSCRIPTIONS_PER_VIEWER",
    "SpaceUpdateHub",
    "Subscriber",
]

# Close codes of the space update socket: 4409 means the space moved (reconnect with the routing
# key); 4429 means the viewer has too many sockets open.
CLOSE_MOVED: Final = 4409
CLOSE_TOO_MANY: Final = 4429
MAX_SUBSCRIPTIONS_PER_VIEWER: Final = 64
MAX_QUEUED_EVENTS: Final = 1024


@dataclass(eq=False)
class Subscriber:
    """One socket's place in the hub. Its queue holds ``(kind, payload)`` pairs."""

    space_id: str
    viewer_key: str
    user_id: str
    queue: asyncio.Queue[tuple[str, Any]] = field(
        default_factory=lambda: asyncio.Queue(maxsize=MAX_QUEUED_EVENTS)
    )
    overflowed: bool = False


class SpaceUpdateHub:
    """Subscribers by space; loop-owned (see the module docstring)."""

    def __init__(self, *, max_per_viewer: int = MAX_SUBSCRIPTIONS_PER_VIEWER) -> None:
        self._max_per_viewer = max_per_viewer
        self._loop: asyncio.AbstractEventLoop | None = None
        self._by_space: dict[str, set[Subscriber]] = {}
        self._per_viewer: dict[str, int] = {}

    def subscribe(self, space_id: str, viewer_key: str, user_id: str) -> Subscriber | None:
        """Register a socket for *space_id*; ``None`` when the viewer is at their cap.

        Must be called on the event loop.
        """
        self._loop = asyncio.get_running_loop()
        if self._per_viewer.get(viewer_key, 0) >= self._max_per_viewer:
            return None
        subscriber = Subscriber(space_id, viewer_key, user_id)
        self._by_space.setdefault(space_id, set()).add(subscriber)
        self._per_viewer[viewer_key] = self._per_viewer.get(viewer_key, 0) + 1
        return subscriber

    def unsubscribe(self, subscriber: Subscriber) -> None:
        """Remove a socket. Must be called on the event loop."""
        subscribers = self._by_space.get(subscriber.space_id)
        if subscribers is None or subscriber not in subscribers:
            return
        subscribers.discard(subscriber)
        if not subscribers:
            del self._by_space[subscriber.space_id]
        remaining = self._per_viewer.get(subscriber.viewer_key, 0) - 1
        if remaining > 0:
            self._per_viewer[subscriber.viewer_key] = remaining
        else:
            self._per_viewer.pop(subscriber.viewer_key, None)

    def publish(self, space_id: str, scope: str, change: dict[str, Any], viewer_key: str) -> None:
        """Deliver a committed change to the sockets that may see it. Safe from any thread."""
        self._to_loop(self._deliver_change, space_id, scope, change, viewer_key)

    def close_space(self, space_id: str, code: int = CLOSE_MOVED) -> None:
        """End every socket on *space_id* with *code*. Safe from any thread."""
        self._to_loop(self._deliver_all, space_id, ("close", code))

    def revoke_user(self, space_id: str, user_id: str) -> None:
        """Tell a user's sockets on *space_id* that their access ended. Safe from any thread."""
        self._to_loop(self._deliver_user, space_id, user_id, ("revoked", None))

    def _to_loop(self, function: Any, *arguments: Any) -> None:
        loop = self._loop
        if loop is None:
            return
        try:
            loop.call_soon_threadsafe(function, *arguments)
        except RuntimeError:
            # The loop closed; its sockets are gone and unsubscribed themselves.
            return

    def _deliver_change(
        self, space_id: str, scope: str, change: dict[str, Any], viewer_key: str
    ) -> None:
        event = ("change", {"scope": scope, **change})
        for subscriber in tuple(self._by_space.get(space_id, ())):
            if scope == "shared" or subscriber.viewer_key == viewer_key:
                _offer(subscriber, event)

    def _deliver_all(self, space_id: str, event: tuple[str, Any]) -> None:
        for subscriber in tuple(self._by_space.get(space_id, ())):
            _offer(subscriber, event)

    def _deliver_user(self, space_id: str, user_id: str, event: tuple[str, Any]) -> None:
        for subscriber in tuple(self._by_space.get(space_id, ())):
            if subscriber.user_id == user_id:
                _offer(subscriber, event)


def _offer(subscriber: Subscriber, event: tuple[str, Any]) -> None:
    """Queue an event for a socket. A full queue ends the socket: the client re-reads."""
    if subscriber.overflowed:
        return
    try:
        subscriber.queue.put_nowait(event)
    except asyncio.QueueFull:
        subscriber.overflowed = True
        while not subscriber.queue.empty():
            subscriber.queue.get_nowait()
        subscriber.queue.put_nowait(("close", CLOSE_MOVED))
