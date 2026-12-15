"""Shared reads for the relay host-offline probe at a runner outage's grace expiry.

Every relay of a dropped runner asks the probe the same question at the same deadline:
is the runner's disconnect task holding this session's turn for an offline host? The
relays share the probe's reads instead of each issuing its own:

* :class:`InflightBatch` batches per-id lookups issued while an earlier batch is in
  flight, so each id is read after its caller asked, in one call per batch;
* :class:`InflightShare` shares one in-flight await per key. Nothing outlives the
  flight, so a later caller starts a fresh read.

A batch or shared read runs in a waiting caller's own coroutine, so it uses that
caller's context (workspace, user and, in managed deployments, background lease).
"""

from __future__ import annotations

import asyncio
import itertools
from collections.abc import Awaitable, Callable, Hashable, Mapping
from typing import Generic, TypeVar

K = TypeVar("K", bound=Hashable)
V = TypeVar("V")
T = TypeVar("T")


class _Waiter(Generic[V]):
    """One caller of :class:`InflightBatch`: its row, and its turn to lead a batch."""

    __slots__ = ("leading", "result", "turn")

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self.result: asyncio.Future[V | None] = loop.create_future()
        # Resolved when the previous leader hands this caller the next batch.
        self.turn: asyncio.Future[None] = loop.create_future()
        self.leading = False


class InflightBatch(Generic[V]):
    """Coalesce per-id reads into batched calls, one batch in flight per scope.

    One caller leads each batch. When it finishes it hands the next batch to a
    single waiting caller, so a batch wakes only the callers it served and that
    successor: every caller waits a bounded number of times however many queue.

    :param read: Batched read, e.g. ``ConversationStore.get_session_connectivity``.
        Ids it omits resolve to ``None``.
    :param max_batch: Most ids per call, so a large outage keeps an indexed plan.
    """

    def __init__(
        self, read: Callable[[list[str]], Mapping[str, V]], *, max_batch: int = 200
    ) -> None:
        self._read = read
        self._max_batch = max_batch
        self._pending: dict[Hashable, dict[str, list[_Waiter[V]]]] = {}
        # Scopes whose next batch is in flight or handed to a caller.
        self._busy: set[Hashable] = set()

    async def get(self, scope: Hashable, item: str) -> V | None:
        """Read *item* in the next batch for *scope*; ``None`` when it is absent.

        :param scope: Callers whose reads may share one call, e.g. a workspace id.
        :param item: The id to read, e.g. ``"conv_abc123"``.
        :returns: The row for *item*, or ``None`` when the read omitted it.
        :raises Exception: Whatever the batched read raised.
        """
        loop = asyncio.get_running_loop()
        waiter: _Waiter[V] = _Waiter(loop)
        self._pending.setdefault(scope, {}).setdefault(item, []).append(waiter)
        try:
            if scope not in self._busy:
                self._busy.add(scope)
                await self._lead(scope, waiter)
            while not waiter.result.done():
                await asyncio.wait(
                    {waiter.result, waiter.turn}, return_when=asyncio.FIRST_COMPLETED
                )
                if not waiter.result.done():
                    # Handed the next batch: lead it.
                    waiter.turn = loop.create_future()
                    await self._lead(scope, waiter)
        except asyncio.CancelledError:
            # Done now, so a leader that already took it never hands it back.
            waiter.result.cancel()
            self._discard(scope, item, waiter)
            if waiter.turn.done() and not waiter.leading:
                self._hand_off(scope)  # handed a batch it will not lead: pass it on
            raise
        return waiter.result.result()

    def _discard(self, scope: Hashable, item: str, waiter: _Waiter[V]) -> None:
        waiting = self._pending.get(scope, {}).get(item)
        if waiting is not None and waiter in waiting:
            waiting.remove(waiter)
            if not waiting:
                del self._pending[scope][item]
                if not self._pending[scope]:
                    del self._pending[scope]

    def _hand_off(self, scope: Hashable) -> None:
        """Give the next batch to the longest-waiting caller, or free the scope."""
        for waiting in self._pending.get(scope, {}).values():
            for waiter in waiting:
                if not waiter.result.done() and not waiter.turn.done():
                    waiter.turn.set_result(None)
                    return
        self._busy.discard(scope)

    async def _lead(self, scope: Hashable, leader: _Waiter[V]) -> None:
        leader.leading = True
        try:
            pending = self._pending.get(scope)
            if not pending:
                return
            items = list(itertools.islice(pending, self._max_batch))
            taken = {item: pending.pop(item) for item in items}
            if not pending:
                del self._pending[scope]
            try:
                rows = await asyncio.to_thread(self._read, items)
            except asyncio.CancelledError:
                # The leader went away: hand back the ids someone still waits for.
                for item, waiters in taken.items():
                    live = [w for w in waiters if not w.result.done()]
                    if live:
                        self._pending.setdefault(scope, {}).setdefault(item, []).extend(live)
                raise
            except Exception as exc:  # noqa: BLE001 — every waiter of this batch sees it
                for waiters in taken.values():
                    for waiter in waiters:
                        if not waiter.result.done():
                            waiter.result.set_exception(exc)
                            waiter.result.exception()  # retrieved, even if its caller left
            else:
                for item, waiters in taken.items():
                    for waiter in waiters:
                        if not waiter.result.done():
                            waiter.result.set_result(rows.get(item))
        finally:
            leader.leading = False
            self._hand_off(scope)


class InflightShare(Generic[K]):
    """Share one in-flight await per key; a finished result is never reused."""

    def __init__(self) -> None:
        self._flights: dict[K, asyncio.Future[object]] = {}

    async def run(self, key: K, start: Callable[[], Awaitable[T]]) -> T:
        """Await *start()*, or the identical call already in flight for *key*.

        :param key: What makes two calls identical, e.g. ``("host", 0, "host_abc")``.
        :param start: Starts the read; called only when nothing is in flight for *key*.
        :returns: The read's result.
        :raises Exception: Whatever the shared read raised.
        """
        while (flight := self._flights.get(key)) is not None:
            try:
                return await asyncio.shield(flight)  # type: ignore[return-value]
            except asyncio.CancelledError:
                current = asyncio.current_task()
                if not flight.cancelled() or (current is not None and current.cancelling()):
                    raise  # this caller was cancelled, alone or with the leader
                # Only the leader was cancelled: start over, leading if nobody else does.
        flight = asyncio.get_running_loop().create_future()
        self._flights[key] = flight
        try:
            result = await start()
        except asyncio.CancelledError:
            flight.cancel()
            raise
        except BaseException as exc:
            flight.set_exception(exc)
            flight.exception()  # retrieved, even with no other waiter
            raise
        else:
            flight.set_result(result)
            return result
        finally:
            if self._flights.get(key) is flight:
                del self._flights[key]
