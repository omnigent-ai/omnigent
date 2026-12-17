"""Size the server's asyncio default executor to its database connection budget.

Store calls run through ``asyncio.to_thread``, which uses the loop's default
executor. Python creates that executor lazily with ``min(32, cpu + 4)``
threads, which is far below the server's 220-connection database pool. When
statements slow down (lock waits, a slow or distant database), every queued
call holds a thread for its whole database time; once 32 are busy, every other
request's store call waits in the executor's queue even though the event loop
and the pool are idle.

The launchers install :class:`ServerDefaultExecutor`. With the default-off
``database_sized_executor`` feature off it is exactly Python's default
executor. With it on, new jobs go to a second pool sized to the pool's
connection budget plus Python's 32 threads for work that holds no connection
(files, network, CPU), so the pool's own limit, not the thread count, bounds
database concurrency. The flag is read on every job, so it turns on and off
live; jobs already running finish where they started. Threads start only on
demand, so neither pool costs anything while it is idle.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, TypeVar

from omnigent.db.utils import connection_budget
from omnigent.server.feature_flags import database_sized_executor_enabled

_T = TypeVar("_T")

SERVER_THREADPOOL_MAX_WORKERS_ENV_VAR = "OMNIGENT_SERVER_THREADPOOL_MAX_WORKERS"
# Python's own cap for the lazily created executor, added on top of the
# connection budget as headroom for jobs that hold no connection (files,
# network, CPU). It is not reserved: database jobs share the sized pool and can
# occupy these threads while they wait for a connection.
_NON_DATABASE_THREADS = 32
# The default server pool budget (200 + 20), used when the pool settings leave
# the connection count unbounded.
_UNBOUNDED_POOL_CONNECTION_BUDGET = 220


def server_threadpool_max_workers(db_uri: str) -> int:
    """Return the size of the server's database-sized executor for *db_uri*.

    ``OMNIGENT_SERVER_THREADPOOL_MAX_WORKERS`` sets it explicitly. Otherwise it
    is the engine's connection budget (``pool_size + max_overflow``: 220 by
    default, 40 on SQLite, 220 when the pool is unbounded) plus 32 threads for
    work that holds no connection: 252 by default, 72 on SQLite.

    :param db_uri: The server's database URL, e.g. ``"sqlite:///omnigent.db"``.
    :returns: A positive worker count.
    :raises RuntimeError: If the override or a pool setting is invalid.
    """
    raw = os.environ.get(SERVER_THREADPOOL_MAX_WORKERS_ENV_VAR)
    if raw is not None and raw.strip():
        try:
            workers = int(raw)
        except ValueError as exc:
            raise RuntimeError(
                f"{SERVER_THREADPOOL_MAX_WORKERS_ENV_VAR} must be a positive integer"
            ) from exc
        if workers < 1:
            raise RuntimeError(
                f"{SERVER_THREADPOOL_MAX_WORKERS_ENV_VAR} must be a positive integer"
            )
        return workers
    budget = connection_budget(db_uri)
    if budget is None:
        budget = _UNBOUNDED_POOL_CONNECTION_BUDGET
    return budget + _NON_DATABASE_THREADS


class ServerDefaultExecutor(ThreadPoolExecutor):
    """Python's default executor, plus a database-sized pool for new jobs while *enabled*.

    :param sized_workers: Threads in the database-sized pool, e.g. ``252``.
    :param enabled: Read on every job; ``True`` sends the job to the sized pool.
    """

    def __init__(self, sized_workers: int, enabled: Callable[[], bool]) -> None:
        # No max_workers: the same min(32, cpu + 4) asyncio would create lazily.
        super().__init__(thread_name_prefix="asyncio")
        self._sized = ThreadPoolExecutor(
            max_workers=sized_workers, thread_name_prefix="asyncio_sized"
        )
        self._enabled = enabled

    def submit(self, fn: Callable[..., _T], /, *args: Any, **kwargs: Any) -> Future[_T]:
        if self._enabled():
            return self._sized.submit(fn, *args, **kwargs)
        return super().submit(fn, *args, **kwargs)

    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
        super().shutdown(wait=wait, cancel_futures=cancel_futures)
        self._sized.shutdown(wait=wait, cancel_futures=cancel_futures)


def install_server_default_executor(max_workers: int) -> ServerDefaultExecutor:
    """Install the server's default executor on the running loop.

    Call it before anything offloads work, so asyncio never creates its own.
    ``asyncio.run`` shuts it down when the loop closes.

    :param max_workers: Size of the database-sized pool, e.g. from
        :func:`server_threadpool_max_workers`.
    :returns: The installed executor.
    """
    executor = ServerDefaultExecutor(max_workers, database_sized_executor_enabled)
    asyncio.get_running_loop().set_default_executor(executor)
    return executor
