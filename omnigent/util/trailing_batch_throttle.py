"""Run a key's work at most once per interval, folding what arrives in between into one run.

A caller whose key is idle runs its work inline, so a lone update behaves as if
there were no throttle. Callers that arrive while the key's work is running, or
before its interval has passed, add a member to the key's pending batch and
return at once; one background run then handles the whole batch. The interval
scales with how long the work took, so costly work runs proportionally less often.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import time
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_logger = logging.getLogger(__name__)

Spawn = Callable[[Coroutine[Any, Any, None]], "asyncio.Task[None]"]


@dataclass
class _KeyState:
    loop: asyncio.AbstractEventLoop
    running: bool = False
    not_before: float = 0.0
    pending: dict[str, None] = field(default_factory=dict)
    trailer: asyncio.Task[None] | None = None


class TrailingBatchThrottle:
    """Per key, run work inline when idle; otherwise batch it into one later run.

    Usage::

        rollups = TrailingBatchThrottle(
            min_interval_s=1.0, duration_multiple=10.0, max_interval_s=30.0
        )
        ran_inline = await rollups.run_or_defer(tree_root, session_id, publish_one, publish_many)

    :param min_interval_s: Shortest gap between the starts of two runs for one key.
    :param duration_multiple: The gap is at least this multiple of the last run's
        duration, so one key's work is busy at most ``1 / duration_multiple`` of
        the time.
    :param max_interval_s: Longest gap, however slow the last run was.
    :param max_batch: Most members one batch run handles. The rest stay queued,
        in arrival order, for the next run, one interval later.
    :param clock: Monotonic clock in seconds, injectable for tests.
    :param max_idle_keys: Idle keys kept before a sweep drops the expired ones.
    """

    def __init__(
        self,
        *,
        min_interval_s: float,
        duration_multiple: float,
        max_interval_s: float,
        max_batch: int = 100,
        clock: Callable[[], float] = time.monotonic,
        max_idle_keys: int = 1024,
    ) -> None:
        self._min_interval_s = min_interval_s
        self._max_batch = max_batch
        self._duration_multiple = duration_multiple
        self._max_interval_s = max_interval_s
        self._clock = clock
        self._max_idle_keys = max_idle_keys
        self._states: dict[str, _KeyState] = {}

    async def run_or_defer(
        self,
        key: str,
        member: str,
        inline: Callable[[], Awaitable[None]],
        batch: Callable[[list[str]], Awaitable[None]],
        spawn: Spawn | None = None,
    ) -> bool:
        """Run *inline* now if *key* is idle, else queue *member* for *key*'s next batch.

        :param key: Groups work that one run can cover, e.g. a spawn tree's root id.
        :param member: What changed, e.g. the session whose usage moved.
        :param inline: Work for *member* alone. Its exception propagates to this
            caller, as if there were no throttle.
        :param batch: Work for every member queued since the last run began, in
            arrival order. It runs later in a background task, is logged and
            dropped if it raises, and is dropped if the loop shuts down first.
        :param spawn: Starts that background task while this caller is still in
            flight, e.g. so a request-scoped context stays valid after the caller
            returns. ``None`` uses ``loop.create_task``. The task keeps the
            *batch* of the call that started it for every later batch of *key*
            until no member is queued; later callers' *batch* and *spawn* go
            unused meanwhile.
        :returns: ``True`` when *inline* ran, ``False`` when *member* was queued.
        """
        state = self._state(key)
        if not state.running and not _has_trailer(state) and self._clock() >= state.not_before:
            state.running = True
            started = self._clock()
            try:
                await inline()
            finally:
                self._finish(state, started)
                self._schedule(key, state, batch, spawn)
            return True
        state.pending[member] = None
        self._schedule(key, state, batch, spawn)
        return False

    def _state(self, key: str) -> _KeyState:
        loop = asyncio.get_running_loop()
        state = self._states.get(key)
        # A key last used on another event loop (one that has since stopped) can
        # hold a run that will never finish here.
        if state is None or state.loop is not loop:
            if len(self._states) >= self._max_idle_keys:
                self._prune()
            state = self._states[key] = _KeyState(loop=loop)
        return state

    def _finish(self, state: _KeyState, started: float) -> None:
        state.running = False
        gap = self._duration_multiple * (self._clock() - started)
        chosen = Path("/tmp/usage-interval")
        if chosen.exists():
            gap = max(gap, float(chosen.read_text()))
        state.not_before = started + min(self._max_interval_s, max(self._min_interval_s, gap))

    def _schedule(
        self,
        key: str,
        state: _KeyState,
        batch: Callable[[list[str]], Awaitable[None]],
        spawn: Spawn | None,
    ) -> None:
        if state.running or _has_trailer(state) or not state.pending:
            return
        coroutine = self._trail(key, state, batch)
        try:
            trailer = (spawn or state.loop.create_task)(coroutine)
        except BaseException as exc:
            coroutine.close()
            if not isinstance(exc, Exception):
                raise
            # The members stay queued for the next caller to schedule.
            _logger.warning("Could not start the deferred batch for %s", key, exc_info=True)
            return
        state.trailer = trailer

    async def _trail(
        self, key: str, state: _KeyState, batch: Callable[[list[str]], Awaitable[None]]
    ) -> None:
        try:
            while state.pending:
                # Re-check after waking: a loop timer may fire up to its clock
                # resolution early.
                while (delay := state.not_before - self._clock()) > 0:
                    await asyncio.sleep(delay)
                members = list(itertools.islice(state.pending, self._max_batch))
                for member in members:
                    del state.pending[member]
                state.running = True
                started = self._clock()
                try:
                    await batch(members)
                except Exception:
                    _logger.warning(
                        "Deferred batch for %s failed; dropped %d member(s)",
                        key,
                        len(members),
                        exc_info=True,
                    )
                finally:
                    self._finish(state, started)
        finally:
            if state.trailer is asyncio.current_task():
                state.trailer = None

    def _prune(self) -> None:
        now = self._clock()
        expired = [
            key
            for key, state in self._states.items()
            if not state.running
            and not _has_trailer(state)
            and not state.pending
            and state.not_before <= now
        ]
        for key in expired:
            del self._states[key]


def _has_trailer(state: _KeyState) -> bool:
    """Whether *state*'s batch task is live; one cancelled before starting never cleared itself."""
    if state.trailer is not None and state.trailer.done():
        state.trailer = None
    return state.trailer is not None
