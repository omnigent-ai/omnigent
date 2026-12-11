"""Force-close asyncio subprocess transports before loop teardown.

``asyncio.subprocess.Process.wait()`` returns when the subprocess exits,
but the transport is only marked ``_closed`` when something calls
``transport.close()`` explicitly. If the test event loop closes first,
GC later calls ``BaseSubprocessTransport.__del__`` which does
``self._loop.call_soon(...)`` on a closed loop and raises
``RuntimeError('Event loop is closed')``.

``_transport`` is a stable private attr on
``asyncio.subprocess.Process`` across CPython 3.10+.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from . import _proc

logger = logging.getLogger(__name__)


async def subprocess_exited(proc: asyncio.subprocess.Process, *, timeout: float = 0.25) -> bool:
    """Allow child-exit notification to catch up with EOF, with a bounded wait."""
    if proc.returncode is None:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=timeout)
    return proc.returncode is not None


async def terminate_subprocess(
    proc: Any,  # type: ignore[explicit-any]
    *,
    terminate_timeout: float,
    kill_timeout: float,
    label: str,
    terminate_tree: Callable[[Any], None] = _proc.terminate_tree,  # type: ignore[explicit-any]
    kill_tree: Callable[[Any], None] = _proc.kill_tree,  # type: ignore[explicit-any]
) -> bool:
    """Terminate a process tree and wait only within explicit bounds.

    Returns whether the direct child was reaped. A false result means SIGKILL
    was sent but the child did not become waitable before the final deadline;
    callers must close its transport and continue cleanup rather than hang.
    """
    if getattr(proc, "returncode", None) is None:
        terminate_tree(proc)
        try:
            await asyncio.wait_for(proc.wait(), timeout=terminate_timeout)
        except TimeoutError:
            kill_tree(proc)
            try:
                await asyncio.wait_for(proc.wait(), timeout=kill_timeout)
            except TimeoutError:
                logger.error(
                    "%s pid=%s did not reap within %.2fs after SIGKILL",
                    label,
                    getattr(proc, "pid", None),
                    kill_timeout,
                )
                return False
        else:
            # The direct child exiting does not prove its process group or
            # detached descendants are empty.
            kill_tree(proc)
    else:
        # A dead leader does not prove that descendants in its owned process
        # group exited. Keep the tree broadcast as a best-effort final sweep.
        kill_tree(proc)
        try:
            await asyncio.wait_for(proc.wait(), timeout=kill_timeout)
        except TimeoutError:
            logger.error(
                "%s pid=%s remained unreaped after leader exit",
                label,
                getattr(proc, "pid", None),
            )
            return False
    return True


def close_subprocess_transport(proc: Any) -> None:  # type: ignore[explicit-any]
    """Force-close ``proc._transport``. Safe on missing/already-closed."""
    transport = getattr(proc, "_transport", None)
    if transport is None:
        return
    is_closing = getattr(transport, "is_closing", None)
    if callable(is_closing) and is_closing():
        return
    with contextlib.suppress(Exception):
        transport.close()


def close_anyio_subprocess_transport(anyio_proc: Any) -> None:  # type: ignore[explicit-any]
    """Unwrap an anyio ``Process`` to its underlying asyncio process and close its transport."""
    inner = getattr(anyio_proc, "_process", None)
    if inner is None:
        return
    close_subprocess_transport(inner)


async def terminate_direct_subprocess(
    proc: Any,  # type: ignore[explicit-any]
    *,
    terminate_timeout: float,
    kill_timeout: float,
) -> bool:
    """Terminate only *proc* and reap it without touching its process group.

    This is for disposable client processes such as ``tmux attach``. Their
    parent tmux server and pane are owned elsewhere and must never receive a
    group signal.

    :param proc: An asyncio subprocess handle for the disposable client.
    :param terminate_timeout: Seconds to wait after ``proc.terminate()``.
    :param kill_timeout: Seconds to wait after ``proc.kill()``.
    :returns: ``True`` when the direct child was reaped.
    """
    reaped = getattr(proc, "returncode", None) is not None
    try:
        if not reaped:
            with contextlib.suppress(Exception):
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=terminate_timeout)
            except Exception:  # noqa: BLE001 - force-kill is the bounded backstop
                if getattr(proc, "returncode", None) is None:
                    with contextlib.suppress(Exception):
                        proc.kill()
                    with contextlib.suppress(asyncio.TimeoutError):
                        await asyncio.wait_for(proc.wait(), timeout=kill_timeout)
            reaped = getattr(proc, "returncode", None) is not None
        return reaped
    finally:
        close_subprocess_transport(proc)


async def await_cleanup_task(task: asyncio.Future[Any]) -> None:  # type: ignore[explicit-any]
    """Await cleanup despite repeated caller cancellation, then propagate errors."""
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
    task.result()


async def await_joined[T](awaitable: Awaitable[T]) -> T:
    """Await *awaitable*; if the caller is cancelled first, let it finish.

    A cancelled await leaves a thread, or a multi-write store operation, running, so
    work that undoes the caller's effects must not start until it has finished.
    """
    task = asyncio.ensure_future(awaitable)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        with contextlib.suppress(Exception):
            await await_cleanup_task(task)
        raise


async def to_thread_joined[T](func: Callable[..., T], /, *args: Any, **kwargs: Any) -> T:
    """Run *func* in a thread through :func:`await_joined`."""
    return await await_joined(asyncio.to_thread(func, *args, **kwargs))


__all__ = [
    "await_cleanup_task",
    "await_joined",
    "close_anyio_subprocess_transport",
    "close_subprocess_transport",
    "terminate_direct_subprocess",
    "terminate_subprocess",
    "to_thread_joined",
]
