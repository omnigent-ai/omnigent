"""Per-session FIFO for session writes, shared by the single and bulk session PATCH routes.

A write request takes a place in the queue of every session id it touches, in one
synchronous step when its handler starts, before it awaits anything. Each session id has
its own FIFO queue, so a later arrival can never overtake an earlier one on an id it
shares with it. A place is held through that id's write, and only that id's write: the
bulk route gives each place back as soon as its item is done. Because a place only waits
on places taken earlier, two multi-id requests cannot deadlock, whatever their id sets.

Order is handler-entry order. Route dependencies, such as an agent's scope check, run
before the handler, so a request still in them has no place yet.

Queues are keyed by workspace and session id, so equal ids in different workspaces never
share one. Scope: in-process only. Replicas do not share the queues, so across replicas
the last commit wins, as it did before this module existed.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections import deque
from collections.abc import Awaitable, Callable, Iterable

from omnigent.db.db_models import current_workspace_id
from omnigent.inner._subprocess_lifecycle import await_joined

_Key = tuple[int, str]

# custom-lint: disable-next=workspace-scoped-cache -- keyed by (workspace id, session id)
_queues: dict[_Key, deque[asyncio.Future[None]]] = {}


def _advance(queue: deque[asyncio.Future[None]]) -> None:
    """Wake the first live waiter once the head has left, skipping cancelled waiters."""
    while queue and queue[0].cancelled():
        queue.popleft()
    if queue and not queue[0].done():
        queue[0].set_result(None)


class SessionWriteTicket:
    """One request's place in the queue of every session id it names."""

    def __init__(self, waiters: dict[str, tuple[_Key, asyncio.Future[None]]]) -> None:
        self._waiters = waiters

    async def wait(self) -> None:
        """Return once this ticket is at the head of every queue it is in."""
        for _key, waiter in list(self._waiters.values()):
            await waiter

    async def run[T](self, session_id: str, write: Callable[[], Awaitable[T]]) -> T:
        """Wait for *session_id*'s turn, run *write*, then give that one place back.

        A caller cancelled mid-write still waits for the write, including any worker thread
        it started, to finish before the place passes to the next arrival.
        """
        entry = self._waiters.get(session_id)
        try:
            if entry is not None:
                await entry[1]
            return await await_joined(write())
        finally:
            self._release_one(session_id)

    def _release_one(self, session_id: str) -> None:
        entry = self._waiters.pop(session_id, None)
        if entry is None:
            return
        key, waiter = entry
        queue = _queues.get(key)
        if queue is None:
            return
        was_head = queue[0] is waiter
        with contextlib.suppress(ValueError):
            queue.remove(waiter)
        if was_head:
            _advance(queue)
        if not queue:
            del _queues[key]

    def release(self) -> None:
        """Leave every queue still held, waking the next waiter on each.

        Safe after a cancelled wait, and after :meth:`run` has given some places back.
        """
        for session_id in list(self._waiters):
            self._release_one(session_id)


def enqueue_session_writes(session_ids: Iterable[str]) -> SessionWriteTicket:
    """Take a place behind every earlier arrival on each id. Synchronous: call it before any await.

    Ids are deduplicated, so a ticket never waits behind itself.
    """
    loop = asyncio.get_running_loop()
    workspace_id = current_workspace_id()
    waiters: dict[str, tuple[_Key, asyncio.Future[None]]] = {}
    for session_id in dict.fromkeys(session_ids):
        key = (workspace_id, session_id)
        queue = _queues.setdefault(key, deque())
        waiter: asyncio.Future[None] = loop.create_future()
        queue.append(waiter)
        if len(queue) == 1:
            waiter.set_result(None)
        waiters[session_id] = (key, waiter)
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
