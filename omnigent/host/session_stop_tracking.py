"""In-memory teardown evidence for exact session and runner generations.

"stopped" means the runner process for that launch generation has exited. Harness servers
and their tool children run in their own sessions and are stopped by their own teardown, so
"stopped" doesn't cover them.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from time import monotonic

from cachetools import LRUCache, TTLCache

from omnigent.inner._subprocess_lifecycle import await_joined


class SessionStopTracking:
    """Keep active generations and bounded completed stops without polling."""

    def __init__(self, *, timer: Callable[[], float] = monotonic) -> None:
        self._active: dict[tuple[str, str], str] = {}
        self._active_sessions_by_runner: dict[str, set[str]] = {}
        self._stopped: TTLCache[tuple[str, str], bool] = TTLCache(
            maxsize=1024, ttl=3600, timer=timer
        )
        self._confirmed_exits: LRUCache[tuple[str, str], bool] = LRUCache(maxsize=1024)
        self._unconfirmed: TTLCache[tuple[str, str], bool] = TTLCache(
            maxsize=1024, ttl=3600, timer=timer
        )

    def started(self, session_id: str, runner_id: str) -> None:
        key = (session_id, runner_id)
        self._stopped.pop(key, None)
        self._confirmed_exits.pop(key, None)
        self._unconfirmed.pop(key, None)
        self._active[key] = "running"
        self._active_sessions_by_runner.setdefault(runner_id, set()).add(session_id)

    def stopping(self, session_id: str, runner_id: str) -> None:
        key = (session_id, runner_id)
        if key in self._active:
            self._active[key] = "teardown_in_progress"

    def _remove_active(self, session_id: str, runner_id: str) -> bool:
        key = (session_id, runner_id)
        if self._active.pop(key, None) is not None:
            sessions = self._active_sessions_by_runner[runner_id]
            sessions.remove(session_id)
            if not sessions:
                self._active_sessions_by_runner.pop(runner_id)
            return True
        return False

    def completed(self, session_id: str, runner_id: str) -> None:
        key = (session_id, runner_id)
        was_active = self._remove_active(session_id, runner_id)
        was_unconfirmed = self._unconfirmed.pop(key, False)
        if was_active or was_unconfirmed:
            self._stopped[key] = True
            self._confirmed_exits[key] = True

    async def finish[Result](
        self,
        session_id: str,
        runner_id: str,
        teardown: Awaitable[Result],
        *,
        confirmed: Callable[[Result], bool] | None = None,
    ) -> Result:
        """Retain completion even when the request awaiting teardown disconnects."""

        async def complete() -> Result:
            try:
                result = await teardown
                if confirmed is None or confirmed(result):
                    self.completed(session_id, runner_id)
                return result
            finally:
                key = (session_id, runner_id)
                if self._remove_active(session_id, runner_id):
                    self._unconfirmed[key] = True

        return await await_joined(complete())

    def status(self, session_id: str, runner_id: str) -> str:
        key = (session_id, runner_id)
        return self._active.get(key, "stopped" if key in self._stopped else "unknown")

    def runner_may_be_running(self, runner_id: str) -> bool:
        """Include failed teardowns whose process exit was never confirmed."""
        return runner_id in self._active_sessions_by_runner or any(
            candidate == runner_id for _, candidate in self._unconfirmed
        )

    def has_confirmed_exit(self, session_id: str, runner_id: str) -> bool:
        """Retain only this host process's witnessed exits beyond the status TTL."""
        return self._confirmed_exits.get((session_id, runner_id), False)
