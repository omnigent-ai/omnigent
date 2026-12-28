"""Run the default executor's jobs in order of the HTTP request that submitted them."""

from __future__ import annotations

import asyncio
import heapq
import itertools
import math
import queue
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from typing import Any

from starlette.types import ASGIApp, Receive, Scope, Send

REQUEST_PRIORITY_HORIZON_SECONDS = 60.0

_request_started_at: ContextVar[float | None] = ContextVar(
    "omnigent_request_started_at", default=None
)


def _order_key() -> float:
    now = time.monotonic()
    started_at = _request_started_at.get()
    if started_at is None or now - started_at > REQUEST_PRIORITY_HORIZON_SECONDS:
        return now
    return started_at


class _OldestRequestFirstQueue:
    def __init__(self) -> None:
        self._heap: list[tuple[float, int, Any]] = []
        self._sequence = itertools.count()
        self._ready = threading.Condition(threading.Lock())

    def put(self, item: Any) -> None:
        key = math.inf if item is None else _order_key()
        with self._ready:
            heapq.heappush(self._heap, (key, next(self._sequence), item))
            self._ready.notify()

    def get(self, block: bool = True, timeout: float | None = None) -> Any:
        with self._ready:
            if block:
                if not self._ready.wait_for(lambda: self._heap, timeout):
                    raise queue.Empty
            elif not self._heap:
                raise queue.Empty
            return heapq.heappop(self._heap)[2]

    def get_nowait(self) -> Any:
        return self.get(block=False)


class OldestRequestFirstExecutor(ThreadPoolExecutor):
    """Thread pool that serves jobs of the oldest in-flight HTTP request first.

    A request with several ``asyncio.to_thread`` hops then waits in the queue
    about once instead of once per hop. Other jobs are keyed by submit time.
    """

    def __init__(self, max_workers: int | None = None, thread_name_prefix: str = "") -> None:
        super().__init__(max_workers=max_workers, thread_name_prefix=thread_name_prefix)
        self._work_queue = _OldestRequestFirstQueue()  # type: ignore[assignment]


def install_request_ordered_executor(loop: asyncio.AbstractEventLoop) -> None:
    """Make ``loop``'s default executor serve the oldest request first."""
    loop.set_default_executor(OldestRequestFirstExecutor(thread_name_prefix="asyncio"))


class RequestOrderMiddleware:
    """Stamp each HTTP request's arrival time for :class:`OldestRequestFirstExecutor`."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        token = _request_started_at.set(time.monotonic())
        try:
            await self.app(scope, receive, send)
        finally:
            _request_started_at.reset(token)
