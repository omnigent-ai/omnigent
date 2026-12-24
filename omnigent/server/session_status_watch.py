from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import Iterable

from omnigent.db.workspace_cache import WorkspaceScopedCache

_watchers: WorkspaceScopedCache[str, set[SessionStatusWatch]] = WorkspaceScopedCache()
_lock = threading.Lock()


def publish(session_id: str) -> None:
    with _lock:
        watchers = _watchers.get(session_id)
        if not watchers:
            return
        targets = tuple(watchers)
    for watcher in targets:
        watcher.notify(session_id)


class SessionStatusWatch:
    def __init__(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._ids: frozenset[str] = frozenset()
        self._pending: set[str] = set()
        self._wake = asyncio.Event()

    @property
    def ids(self) -> frozenset[str]:
        return self._ids

    def watch(self, session_ids: Iterable[str]) -> None:
        ids = frozenset(session_ids)
        if ids == self._ids:
            return
        with _lock:
            for session_id in self._ids - ids:
                watchers = _watchers.get(session_id)
                if watchers is not None:
                    watchers.discard(self)
                    if not watchers:
                        _watchers.pop(session_id, None)
            for session_id in ids - self._ids:
                _watchers.setdefault(session_id, set()).add(self)
        self._ids = ids
        self._pending &= ids

    def close(self) -> None:
        self.watch(())

    def notify(self, session_id: str) -> None:
        with contextlib.suppress(RuntimeError):
            self._loop.call_soon_threadsafe(self._mark, session_id)

    def _mark(self, session_id: str) -> None:
        if session_id in self._ids:
            self._pending.add(session_id)
            self._wake.set()

    async def changed(self, timeout: float) -> list[str]:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._wake.wait(), max(timeout, 0))
        self._wake.clear()
        changed = list(self._pending)
        self._pending.clear()
        return changed
