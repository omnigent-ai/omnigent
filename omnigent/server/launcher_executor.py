"""Dedicated thread pool for sandbox-launcher lifecycle calls.

A launcher's lifecycle calls (``provision`` / ``resume`` / ``stop`` /
``terminate`` / ``start_host`` …) talk to the sandbox provider and can hold
their worker thread for minutes — a provisioning or stop poll waits on the
provider in a loop. Dispatched with ``asyncio.to_thread`` they occupy the
loop's default executor, which is the process's only general thread pool and
also serves every store and RPC call the server makes. Enough concurrent
launches starve that shared pool, delaying unrelated work process-wide.

This module gives those calls their own bounded pool — the same shape as
:mod:`omnigent.server.managed_host_keepalive`'s dedicated executor — so a slow
provider call can only ever block another launcher call.
"""

from __future__ import annotations

import asyncio
import contextvars
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

# asyncio's default executor is sized min(32, cpu + 4) (CPython 3.12), so 32
# concurrent launcher calls is the most the shared pool ever gave them; a
# smaller dedicated pool would throttle launches that interleave today. Workers
# spawn lazily, so a server that never launches a managed sandbox pays nothing.
MAX_LAUNCHER_WORKERS = 32

_executor = ThreadPoolExecutor(
    max_workers=MAX_LAUNCHER_WORKERS,
    thread_name_prefix="sandbox-launcher",
)


async def run_launcher_call[T](func: Callable[..., T], /, *args: Any, **kwargs: Any) -> T:
    """Run launcher call *func* on the dedicated pool.

    Semantics match :func:`asyncio.to_thread` exactly — the caller's
    ``contextvars`` are copied into the call (launchers read request-scoped
    workspace and flag context), the call's exception propagates to the
    awaiter, and cancelling the awaiting task cancels the wait while a call
    already started keeps running on its worker — so only the executor
    differs.
    """
    loop = asyncio.get_running_loop()
    ctx = contextvars.copy_context()
    return await loop.run_in_executor(_executor, lambda: ctx.run(func, *args, **kwargs))
