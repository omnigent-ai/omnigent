"""Helpers for synchronous work that must finish before a request exits."""

from __future__ import annotations

import asyncio
from typing import Any, Callable, TypeVar

T = TypeVar("T")


async def request_scoped_thread(fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Wait for an in-flight worker before propagating request cancellation."""
    task = asyncio.create_task(asyncio.to_thread(fn, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # Cancelling the await does not stop the thread. Keep the request scope
        # alive until its store operation has finished.
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not task.cancelled():
            task.exception()
        raise
