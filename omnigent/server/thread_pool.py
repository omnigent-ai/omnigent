"""Size the thread pool that ``asyncio.to_thread`` runs on.

Almost every store call in the server goes through ``asyncio.to_thread``, which
uses the event loop's default executor rather than AnyIO's thread limiter. Python
caps that executor at ``min(32, cpu_count + 4)`` threads, well below the database
pool, so under load requests queue for a thread before their queries even start.
Set ``OMNIGENT_SERVER_THREADS`` to choose the size.
"""

from __future__ import annotations

import asyncio
import logging
import os
from concurrent.futures import ThreadPoolExecutor

_logger = logging.getLogger(__name__)

SERVER_THREADS_ENV = "OMNIGENT_SERVER_THREADS"
DEFAULT_SERVER_THREADS = 64


def server_thread_count(database_uri: object) -> int | None:
    """The default executor's size, or ``None`` to keep Python's own default.

    SQLite keeps Python's default: its pool holds 40 connections and it serializes
    writes, so more threads would only wait on the pool.

    :param database_uri: The server's database URI, e.g. ``"postgresql+psycopg://…"``.
        Anything that isn't a URI string keeps Python's default.
    :returns: The number of threads, or ``None``.
    """
    raw = os.environ.get(SERVER_THREADS_ENV, "").strip()
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            _logger.warning("Ignoring %s=%r: not a whole number", SERVER_THREADS_ENV, raw)
    if not isinstance(database_uri, str) or not database_uri or database_uri.startswith("sqlite"):
        return None
    return DEFAULT_SERVER_THREADS


def install_default_executor(
    loop: asyncio.AbstractEventLoop, database_uri: object
) -> ThreadPoolExecutor | None:
    """Give *loop* a default executor sized by :func:`server_thread_count`.

    :param loop: The server's running event loop.
    :param database_uri: The server's database URI.
    :returns: The installed executor, or ``None`` when Python's default is kept.
    """
    workers = server_thread_count(database_uri)
    if workers is None:
        return None
    executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="omnigent-io")
    loop.set_default_executor(executor)
    _logger.info("Server thread pool: %d threads", workers)
    return executor
