"""Wake session-list watchers when a watched session publishes a list-visible event.

``WS /v1/sessions/updates`` re-reads its watched rows on a fixed interval. A
watcher registered here is also woken when :func:`notify` sees an event that
can change a session-list row (status, title, pending prompts, a child's
status), so a change published on this process reaches the sidebar after one
read instead of up to a full interval later. The interval read still covers
changes made on other processes.
"""

from __future__ import annotations

import asyncio
import threading
from dataclasses import dataclass, field

from omnigent.db.workspace_cache import WorkspaceScopedCache

LIST_EVENT_TYPES = frozenset(
    {
        "session.status",
        "session.title",
        "session.child_session.updated",
        "response.elicitation_request",
        "response.elicitation_resolved",
    }
)

_lock = threading.Lock()
_watchers_by_session: WorkspaceScopedCache[str, set[Watcher]] = WorkspaceScopedCache()


@dataclass(eq=False)
class Watcher:
    """One socket's wake signal and the session ids it watches."""

    loop: asyncio.AbstractEventLoop
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    session_ids: frozenset[str] = frozenset()


def watch(watcher: Watcher, session_ids: frozenset[str]) -> None:
    """Replace the session ids that wake *watcher*; an empty set unregisters it."""
    with _lock:
        for session_id in watcher.session_ids - session_ids:
            watchers = _watchers_by_session.get(session_id)
            if watchers is not None:
                watchers.discard(watcher)
                if not watchers:
                    _watchers_by_session.pop(session_id, None)
        for session_id in session_ids - watcher.session_ids:
            _watchers_by_session.setdefault(session_id, set()).add(watcher)
        watcher.session_ids = session_ids


def notify(session_id: str, event_type: object) -> None:
    """Wake every watcher of *session_id* when *event_type* can change its list row."""
    if event_type not in LIST_EVENT_TYPES:
        return
    with _lock:
        watchers = list(_watchers_by_session.get(session_id, ()))
    for watcher in watchers:
        if watcher.loop.is_closed():
            continue
        try:
            watcher.loop.call_soon_threadsafe(watcher.wake.set)
        except RuntimeError:
            continue
