"""Loud caps for the runner's per-session queues that nothing may be reading.

Output events wait in a per-session queue for the server's stream, and sub-agent
results wait in an inbox for their session. Both normally drain; the caps only stop
memory growing without bound when a reader is gone, and say so when they drop.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any

_logger = logging.getLogger(__name__)

EVENT_QUEUE_CAP = 50_000
INBOX_CAP = 1_000
_dropped: dict[tuple[str, str], int] = {}
# How many queues' drop counts are kept at once.
_MAX_TRACKED = 1_024


def bounded_put(
    queue: asyncio.Queue[Any], item: Any, *, cap: int, what: str, session_id: str | None
) -> None:
    """Put *item*, dropping the oldest first when *queue* is at *cap*, with a warning."""
    if queue.qsize() >= cap:
        with contextlib.suppress(asyncio.QueueEmpty):
            queue.get_nowait()
        key = (what, session_id or "")
        if key not in _dropped and len(_dropped) >= _MAX_TRACKED:
            # Keep the counts bounded: forget the longest-tracked queue.
            del _dropped[next(iter(_dropped))]
        dropped = _dropped[key] = _dropped.get(key, 0) + 1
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
