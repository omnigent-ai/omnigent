"""Loud caps for the runner's per-session queues that nothing may be reading.

Output events wait in a per-session queue for the server's stream, and sub-agent
results wait in an inbox for their session. Both normally drain; the caps only stop
memory growing without bound when a reader is gone, and say so when they drop.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import weakref
from collections.abc import Callable
from typing import Any

_logger = logging.getLogger(__name__)

EVENT_QUEUE_CAP = 50_000
INBOX_CAP = 1_000
# Drop counts per (queue kind, session id); cleared when the session is torn down.
_dropped_counts: dict[tuple[str, str], int] = {}
# Queues of torn-down sessions; a late put to one (e.g. a cancellation report) is not counted.
_retired_queues: weakref.WeakSet[asyncio.Queue[Any]] = weakref.WeakSet()


def bounded_put(
    queue: asyncio.Queue[Any],
    item: Any,
    *,
    cap: int,
    what: str,
    session_id: str | None,
    on_evict: Callable[[Any], None] | None = None,
) -> None:
    """Put *item*, dropping the oldest first when *queue* is at *cap*, with a warning.

    *on_evict* receives the dropped item so its owner can release what it still holds.
    """
    if queue.qsize() >= cap:
        with contextlib.suppress(asyncio.QueueEmpty):
            evicted = queue.get_nowait()
            if on_evict is not None:
                on_evict(evicted)
        if queue not in _retired_queues:
            key = (what, session_id or "")
            dropped = _dropped_counts[key] = _dropped_counts.get(key, 0) + 1
            if dropped == 1 or dropped % 1_000 == 0:
                _logger.warning(
                    "Session %s's %s is full at %d; dropped its oldest item (%d so far)",
                    session_id,
                    what,
                    cap,
                    dropped,
                    extra={"session_id": session_id},
                )
    queue.put_nowait(item)


def retire_bounded_queue(queue: asyncio.Queue[Any]) -> None:
    """Stop counting drops on a torn-down session's queue, which may still be written to."""
    _retired_queues.add(queue)


def forget_bounded_queue_drops(session_id: str) -> None:
    """Clear a torn-down session's drop counts so the dict only holds live sessions."""
    for key in [key for key in _dropped_counts if key[1] == session_id]:
        del _dropped_counts[key]
