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
# Drop counts per (queue kind, session id); cleared when the session is torn down.
_dropped_counts: dict[tuple[str, str], int] = {}


def bounded_put(
    queue: asyncio.Queue[Any], item: Any, *, cap: int, what: str, session_id: str | None
) -> None:
    """Put *item*, dropping the oldest first when *queue* is at *cap*, with a warning."""
    if queue.qsize() >= cap:
        with contextlib.suppress(asyncio.QueueEmpty):
            queue.get_nowait()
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


def forget_bounded_queue_drops(session_id: str) -> None:
    """Clear a torn-down session's drop counts so the dict only holds live sessions."""
    for key in [key for key in _dropped_counts if key[1] == session_id]:
        del _dropped_counts[key]
