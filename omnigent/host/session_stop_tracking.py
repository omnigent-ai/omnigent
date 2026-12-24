"""In-memory teardown evidence for exact session and runner generations."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from time import monotonic

from cachetools import TTLCache

from omnigent.inner._subprocess_lifecycle import await_joined


class SessionStopTracking:
    """Keep active generations and bounded completed stops without polling."""

    def __init__(self, *, timer: Callable[[], float] = monotonic) -> None:
        self._active: dict[tuple[str, str], str] = {}
        self._stopped: TTLCache[tuple[str, str], bool] = TTLCache(
            maxsize=1024, ttl=3600, timer=timer
        )

    def started(self, session_id: str, runner_id: str) -> None:
        key = (session_id, runner_id)
        self._stopped.pop(key, None)
        self._active[key] = "running"

    def stopping(self, session_id: str, runner_id: str) -> None:
        key = (session_id, runner_id)
        if key in self._active:
            self._active[key] = "teardown_in_progress"

    def completed(self, session_id: str, runner_id: str) -> None:
        key = (session_id, runner_id)
        if self._active.pop(key, None) is not None:
            self._stopped[key] = True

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
                self._active.pop((session_id, runner_id), None)

        return await await_joined(complete())

    def status(self, session_id: str, runner_id: str) -> str:
        key = (session_id, runner_id)
        return self._active.get(key, "stopped" if key in self._stopped else "unknown")
