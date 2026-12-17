"""Size the server's asyncio default executor to its database connection budget.

Store calls run through ``asyncio.to_thread``, which uses the loop's default
executor. Python creates that executor lazily with ``min(32, cpu + 4)``
threads, which is far below the server's 220-connection database pool. When
statements slow down (lock waits, a slow or distant database), every queued
call holds a thread for its whole database time; once 32 are busy, every other
request's store call waits in the executor's queue even though the event loop
and the pool are idle. Sizing the executor to the pool's connection budget,
plus Python's 32 threads for work that holds no connection (files, network,
CPU), removes that cap; the pool's own limit stays the bound on database
concurrency.

Threads start only on demand, so an idle server does not pay for the larger
pool.
"""

from __future__ import annotations

import asyncio
import os
from concurrent.futures import ThreadPoolExecutor

from omnigent.db.utils import connection_budget

SERVER_THREADPOOL_MAX_WORKERS_ENV_VAR = "OMNIGENT_SERVER_THREADPOOL_MAX_WORKERS"
# Python's own cap for the lazily created executor, kept on top of the
# connection budget for jobs that hold no connection, so threads waiting on the
# database never take the last thread that file or network work needs.
_NON_DATABASE_THREADS = 32
# The default server pool budget (200 + 20), used when the pool settings leave
# the connection count unbounded.
_UNBOUNDED_POOL_CONNECTION_BUDGET = 220


def server_threadpool_max_workers(db_uri: str) -> int:
    """Return the server's default-executor size for *db_uri*.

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


def install_server_default_executor(max_workers: int) -> ThreadPoolExecutor:
    """Install a *max_workers*-thread default executor on the running loop.

    Call it before anything offloads work, so Python's 32-thread default is
    never created. ``asyncio.run`` shuts the executor down when the loop closes.

    :param max_workers: Thread cap, e.g. from :func:`server_threadpool_max_workers`.
    :returns: The installed executor.
    """
    executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="asyncio")
    asyncio.get_running_loop().set_default_executor(executor)
    return executor
