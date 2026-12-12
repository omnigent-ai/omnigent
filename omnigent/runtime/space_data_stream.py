"""In-process fan-out of space data changes to the sockets watching each space.

A write committed by this process is published here as ``(space, scope, change)``. Each
``WS /v1/spaces/{app_id}/updates`` socket subscribes to one space and receives the changes
for it. A viewer-scoped change goes only to sockets of the viewer who made it.

Publishing is thread-safe, because space writes run in worker threads and sockets live on the
event loop. Events published while nobody is subscribed are dropped; a socket that connects
later catches up from the change log.

A socket whose queue overflows, a space the process loses, and a closing server all end the
socket with a close code. The client reconnects and catches up from its cursor.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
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
    loop: asyncio.AbstractEventLoop
    queue: asyncio.Queue[tuple[str, Any]] = field(
        default_factory=lambda: asyncio.Queue(maxsize=MAX_QUEUED_EVENTS)
    )
    overflowed: bool = False


class SpaceUpdateHub:
    """Subscribers by space, and the publish and close fan-out (see the module docstring)."""

    def __init__(self, *, max_per_viewer: int = MAX_SUBSCRIPTIONS_PER_VIEWER) -> None:
        self._max_per_viewer = max_per_viewer
        self._lock = threading.Lock()
        self._by_space: dict[str, set[Subscriber]] = {}
        self._per_viewer: dict[str, int] = {}

    def subscribe(self, space_id: str, viewer_key: str) -> Subscriber | None:
        """Register a socket for *space_id*; ``None`` when the viewer is at their cap.

        Must be called on the event loop the socket runs on.
        """
        subscriber = Subscriber(space_id, viewer_key, asyncio.get_running_loop())
        with self._lock:
            if self._per_viewer.get(viewer_key, 0) >= self._max_per_viewer:
                return None
            self._by_space.setdefault(space_id, set()).add(subscriber)
            self._per_viewer[viewer_key] = self._per_viewer.get(viewer_key, 0) + 1
        return subscriber

    def unsubscribe(self, subscriber: Subscriber) -> None:
        with self._lock:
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
        """Deliver one change to the sockets that may see it. Safe from any thread.

        A viewer-scoped change (*scope* ``"viewer"``) goes only to sockets of *viewer_key*.
        """
        self._deliver(
            space_id,
            lambda subscriber: scope == "shared" or subscriber.viewer_key == viewer_key,
            ("change", {"scope": scope, **change}),
        )

    def close_space(self, space_id: str, code: int = CLOSE_MOVED) -> None:
        """End every socket on *space_id* with *code*. Safe from any thread."""
        self._deliver(space_id, lambda _subscriber: True, ("close", code))

    def _deliver(
        self,
        space_id: str,
        wanted: Callable[[Subscriber], bool],
        event: tuple[str, Any],
    ) -> None:
        with self._lock:
            targets = [sub for sub in self._by_space.get(space_id, ()) if wanted(sub)]
        for subscriber in targets:
            try:
                subscriber.loop.call_soon_threadsafe(_offer, subscriber, event)
            except RuntimeError:
                # The socket's loop closed; its handler is gone and unsubscribes itself.
                continue


def _offer(subscriber: Subscriber, event: tuple[str, Any]) -> None:
    """Put an event on a socket's queue, on its loop. A full queue ends the socket instead."""
    if subscriber.overflowed:
        return
    try:
        subscriber.queue.put_nowait(event)
    except asyncio.QueueFull:
        subscriber.overflowed = True
        # Drop what is queued; the client reconnects and catches up from its cursor.
        while not subscriber.queue.empty():
            subscriber.queue.get_nowait()
        subscriber.queue.put_nowait(("close", CLOSE_MOVED))
