"""Per-session FIFO for session writes, shared by the single and bulk session PATCH routes.

A write request takes one ticket for every session id it touches, in one synchronous
step at arrival, before it awaits anything. Each session id has its own FIFO queue, so
a later arrival can never overtake an earlier one on any id it shares with it, and the
ticket is held through the commit. Because a ticket only ever waits on tickets that
arrived before it, two multi-id requests cannot deadlock, whatever their id sets.

Scope: this is in-process only. Replicas do not share the queues, so across replicas
the last commit wins, as it did before this module existed.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections import deque
from collections.abc import Awaitable, Callable, Iterable

from omnigent.inner._subprocess_lifecycle import await_joined

# custom-lint: disable-next=workspace-scoped-cache -- keyed by unique session id; order only
_queues: dict[str, deque[asyncio.Future[None]]] = {}


def _advance(queue: deque[asyncio.Future[None]]) -> None:
    """Wake the first live waiter once the head has left, skipping cancelled waiters."""
    while queue and queue[0].cancelled():
        queue.popleft()
    if queue and not queue[0].done():
        queue[0].set_result(None)


class SessionWriteTicket:
    """One request's place in the queue of every session id it names."""

    def __init__(self, waiters: list[tuple[str, asyncio.Future[None]]]) -> None:
        self._waiters = waiters

    async def wait(self) -> None:
        """Return once this ticket is at the head of every queue it is in."""
        for _key, waiter in self._waiters:
            await waiter

    def release(self) -> None:
        """Leave every queue, waking the next waiter on each. Safe after a cancelled wait."""
        for key, waiter in self._waiters:
            queue = _queues.get(key)
            if queue is None:
                continue
            was_head = queue[0] is waiter
            with contextlib.suppress(ValueError):
                queue.remove(waiter)
            if was_head:
                _advance(queue)
            if not queue:
                del _queues[key]


def enqueue_session_writes(session_ids: Iterable[str]) -> SessionWriteTicket:
    """Take a place behind every earlier arrival on each id. Synchronous: call it before any await.

    Ids are deduplicated, so a ticket never waits behind itself.
    """
    loop = asyncio.get_running_loop()
    waiters: list[tuple[str, asyncio.Future[None]]] = []
    for key in dict.fromkeys(session_ids):
        queue = _queues.setdefault(key, deque())
        waiter: asyncio.Future[None] = loop.create_future()
        queue.append(waiter)
        if len(queue) == 1:
            waiter.set_result(None)
        waiters.append((key, waiter))
    return SessionWriteTicket(waiters)


async def run_in_session_write_order[T](
    session_ids: Iterable[str], write: Callable[[], Awaitable[T]]
) -> T:
    """Run *write* holding a place in every named session's queue, taken on arrival.

    The place is taken before this coroutine first suspends, so awaiting it directly keeps
    arrival order. A caller cancelled mid-write still waits for the write, including any
    worker thread it started, to finish before the place passes to the next arrival.
    """
    ticket = enqueue_session_writes(session_ids)
    try:
        await ticket.wait()
        return await await_joined(write())
    finally:
        ticket.release()
