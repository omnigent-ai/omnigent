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


class InflightBatch(Generic[V]):
    """Coalesce per-id reads into batched calls, one batch in flight per scope.

    :param read: Batched read, e.g. ``ConversationStore.get_session_connectivity``.
        Ids it omits resolve to ``None``.
    :param max_batch: Most ids per call, so a large outage keeps an indexed plan.
    """

    def __init__(
        self, read: Callable[[list[str]], Mapping[str, V]], *, max_batch: int = 200
    ) -> None:
        self._read = read
        self._max_batch = max_batch
        self._pending: dict[Hashable, dict[str, list[asyncio.Future[V | None]]]] = {}
        self._busy: set[Hashable] = set()
        self._wakeups: dict[Hashable, asyncio.Future[None]] = {}

    async def get(self, scope: Hashable, item: str) -> V | None:
        """Read *item* in the next batch for *scope*; ``None`` when it is absent.

        :param scope: Callers whose reads may share one call, e.g. a workspace id.
        :param item: The id to read, e.g. ``"conv_abc123"``.
        :returns: The row for *item*, or ``None`` when the read omitted it.
        :raises Exception: Whatever the batched read raised.
        """
        loop = asyncio.get_running_loop()
        future: asyncio.Future[V | None] = loop.create_future()
        self._pending.setdefault(scope, {}).setdefault(item, []).append(future)
        try:
            while not future.done():
                if scope not in self._busy:
                    await self._lead(scope)
                    continue
                wakeup = self._wakeups.get(scope)
                if wakeup is None:
                    wakeup = self._wakeups[scope] = loop.create_future()
                await asyncio.wait({future, wakeup}, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            # Done now, so a leader that already took it never hands it back.
            future.cancel()
            self._discard(scope, item, future)
            raise
        return future.result()

    def _discard(self, scope: Hashable, item: str, future: asyncio.Future[V | None]) -> None:
        waiting = self._pending.get(scope, {}).get(item)
        if waiting is not None and future in waiting:
            waiting.remove(future)
            if not waiting:
                del self._pending[scope][item]
                if not self._pending[scope]:
                    del self._pending[scope]

    async def _lead(self, scope: Hashable) -> None:
        pending = self._pending.get(scope)
        if not pending:
            return
        items = list(itertools.islice(pending, self._max_batch))
        taken = {item: pending.pop(item) for item in items}
        if not pending:
            del self._pending[scope]
        self._busy.add(scope)
        try:
            rows = await asyncio.to_thread(self._read, items)
        except asyncio.CancelledError:
            # The leader went away: hand back the ids someone still waits for.
            for item, futures in taken.items():
                waiting = [f for f in futures if not f.done()]
                if waiting:
                    self._pending.setdefault(scope, {}).setdefault(item, []).extend(waiting)
            raise
        except Exception as exc:  # noqa: BLE001 — every waiter of this batch sees it
            for futures in taken.values():
                for future in futures:
                    if not future.done():
                        future.set_exception(exc)
                        future.exception()  # retrieved, even if its waiter left
        else:
            for item, futures in taken.items():
                for future in futures:
                    if not future.done():
                        future.set_result(rows.get(item))
        finally:
            self._busy.discard(scope)
            wakeup = self._wakeups.pop(scope, None)
            if wakeup is not None and not wakeup.done():
                wakeup.set_result(None)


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
