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
import time
import weakref
from collections.abc import Awaitable, Callable
from typing import Any, Literal

from omnigent.util.dedicated_executor import DedicatedExecutor

from . import _proc

logger = logging.getLogger(__name__)

_PROCESS_CENSUS_CONCURRENCY = 4
_PROCESS_SIGNAL_BATCH_SIZE = 64
_PROCESS_CENSUS_EXECUTOR = DedicatedExecutor(
    max_workers=_PROCESS_CENSUS_CONCURRENCY, thread_name_prefix="subprocess-census"
)
_process_census_slots: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, weakref.ReferenceType[asyncio.BoundedSemaphore]
] = weakref.WeakKeyDictionary()


def _census_slots() -> asyncio.BoundedSemaphore:
    loop = asyncio.get_running_loop()
    reference = _process_census_slots.get(loop)
    slots = reference() if reference is not None else None
    if slots is None:
        slots = asyncio.BoundedSemaphore(_PROCESS_CENSUS_CONCURRENCY)
        _process_census_slots[loop] = weakref.ref(slots)
    return slots


async def _await_owned[T](awaitable: Awaitable[T], on_cancel: Callable[[], None]) -> T:
    """Mark an owner closing before joining its in-flight spawn or observation."""
    task = asyncio.ensure_future(awaitable)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        on_cancel()
        with contextlib.suppress(Exception):
            await await_joined(task)
        raise


async def _capture_and_stage_process_tree(
    proc: asyncio.subprocess.Process,
    owner: _proc.ProcessTreeOwner,
    *,
    phase: Literal["registration", "cleanup"],
    deadline: float | None = None,
) -> None:
    if owner.pid is None or not _proc.process_tree_owner_current(proc, owner):
        return
    started = time.monotonic()
    snapshot = await _PROCESS_CENSUS_EXECUTOR.run(
        _proc.capture_process_tree, owner.pid, owner.root_birth, deadline=deadline
    )
    applied = _proc.apply_process_tree_snapshot(proc, owner, snapshot)
    with contextlib.suppress(Exception):
        from omnigent.debug_logging import audit_event_logger, debug_event, debug_sink_enabled

        if debug_sink_enabled():
            audit_event_logger().info(
                "Native probe process census",
                extra=debug_event(
                    "native_probe_process_census",
                    phase=phase,
                    elapsed_ms=max(0.0, (time.monotonic() - started) * 1000),
                    applied=applied,
                    complete=snapshot.complete,
                    closing=owner.closing,
                    process_count=len(snapshot.identities),
                ),
            )


async def _kill_owned_process_tree(
    proc: asyncio.subprocess.Process, owner: _proc.ProcessTreeOwner
) -> None:
    owner.closing = True
    deadline = time.monotonic() + _proc._CENSUS_MAX_SECONDS
    for iteration in range(_proc._CENSUS_MAX_ITERATIONS):
        if not _proc.process_tree_owner_current(proc, owner):
            break
        if iteration and time.monotonic() >= deadline:
            break
        before = len(owner.identities)
        if proc.returncode is None:
            try:
                await _capture_and_stage_process_tree(
                    proc, owner, phase="cleanup", deadline=deadline
                )
            except Exception:
                logger.debug("Process cleanup census failed", exc_info=True)
                owner.census_complete = False
        identities = tuple(owner.identities.items())
        group = None
        for start in range(0, len(identities), _PROCESS_SIGNAL_BATCH_SIZE):
            if not _proc.process_tree_owner_current(proc, owner):
                break
            group = _proc.signal_process_tree_group(
                proc,
                owner,
                force=True,
                identities=identities[start : start + _PROCESS_SIGNAL_BATCH_SIZE],
            )
            if group is not None:
                break
            if start + _PROCESS_SIGNAL_BATCH_SIZE < len(identities):
                await asyncio.sleep(0)
        for start in range(0, len(identities), _PROCESS_SIGNAL_BATCH_SIZE):
            if not _proc.process_tree_owner_current(proc, owner):
                break
            _proc.signal_process_tree_identities(
                proc,
                owner,
                identities[start : start + _PROCESS_SIGNAL_BATCH_SIZE],
                force=True,
            )
            if start + _PROCESS_SIGNAL_BATCH_SIZE < len(identities):
                await asyncio.sleep(0)
        if group is None and not identities:
            _proc.signal_process_tree_fallback(proc, owner, force=True)
        if len(owner.identities) == before or time.monotonic() >= deadline:
            break
        await asyncio.sleep(0.01)
    with contextlib.suppress(Exception):
        await asyncio.wait_for(proc.wait(), timeout=1.0)


async def communicate_isolated_process(
    spawn: Callable[[], Awaitable[asyncio.subprocess.Process]],
    *,
    deadline: float,
    input: bytes | None = None,
) -> tuple[int | None, bytes, bytes]:
    """Own a bounded probe through joined spawn, census, communicate and cleanup.

    The active deadline includes admission and registration. Cancellation can
    wait for an uninterruptible census; its worker never blocks the event loop.
    """
    slots = _census_slots()
    admitted = False
    completed = False
    closing = False
    proc: asyncio.subprocess.Process | None = None
    owner: _proc.ProcessTreeOwner | None = None
    original_pid: int | None = None
    original_transport: object | None = None
    original_popen: object | None = None
    handle_changed = False

    def mark_closing() -> None:
        nonlocal closing
        closing = True
        if owner is not None:
            owner.closing = True

    async def spawn_owned() -> None:
        nonlocal proc, owner, original_pid, original_transport, original_popen
        proc = await spawn()
        original_pid = proc.pid
        original_transport = getattr(proc, "_transport", None)
        extra_info = getattr(original_transport, "get_extra_info", None)
        if callable(extra_info):
            original_popen = extra_info("subprocess")
        owner = _proc.claim_process_tree(proc, lifecycle=True)
        _proc.seed_process_tree(proc, owner)
        _proc.begin_process_tree(proc)
        owner.closing |= closing

    def handle_structure_current() -> bool:
        return (
            proc is not None
            and proc.pid == original_pid
            and getattr(proc, "_transport", None) is original_transport
        )

    def handle_signal_allowed() -> bool:
        nonlocal handle_changed
        if not handle_structure_current():
            handle_changed = True
        if handle_changed or proc is None:
            return False
        if owner is not None:
            try:
                if not _proc.process_handle_identity_current(proc, owner):
                    handle_changed = True
            except Exception:
                # Missing OS identity leaves only the captured handle contract.
                logger.debug("Owned subprocess birth lookup failed", exc_info=True)
        return not handle_changed

    def handle_close_allowed() -> bool:
        if not handle_structure_current() or proc is None:
            return False
        if proc.returncode is not None or handle_signal_allowed():
            return True
        poll = getattr(original_popen, "poll", None)
        if callable(poll):
            # poll() updates the captured Popen before close can send a signal.
            with contextlib.suppress(Exception):
                return poll() is not None
        return False

    async def cleanup() -> None:
        if proc is None:
            return
        try:
            try:
                if owner is not None and not completed:
                    await _kill_owned_process_tree(proc, owner)
            finally:
                if not completed:
                    # Exact-handle ownership survives tree-metadata invalidation.
                    await terminate_direct_subprocess(
                        proc,
                        terminate_timeout=0.25,
                        kill_timeout=1.0,
                        signal_allowed=handle_signal_allowed,
                        close_allowed=handle_close_allowed,
                    )
                elif handle_close_allowed():
                    close_subprocess_transport(proc)
                if not handle_close_allowed():
                    logger.error("Owned subprocess handle changed before transport cleanup")
        finally:
            if owner is not None:
                _proc.finish_process_tree(proc, owner, release_lifecycle=True)

    try:
        async with asyncio.timeout_at(deadline):
            await slots.acquire()
            admitted = True
            if asyncio.get_running_loop().time() >= deadline:
                raise TimeoutError
            await _await_owned(spawn_owned(), mark_closing)
            assert proc is not None and owner is not None
            await _await_owned(
                _capture_and_stage_process_tree(proc, owner, phase="registration"), mark_closing
            )
            if asyncio.get_running_loop().time() >= deadline:
                raise TimeoutError
            stdout, stderr = await proc.communicate(input)
            completed = True
            return proc.returncode, stdout, stderr
    finally:
        if admitted:
            mark_closing()
            try:
                await await_joined(cleanup())
            finally:
                slots.release()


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
    signal_allowed: Callable[[], bool] | None = None,
    close_allowed: Callable[[], bool] | None = None,
) -> bool:
    """Terminate only *proc* and reap it without touching its process group.

    This is for disposable client processes such as ``tmux attach``. Their
    parent tmux server and pane are owned elsewhere and must never receive a
    group signal.

    :param proc: An asyncio subprocess handle for the disposable client.
    :param terminate_timeout: Seconds to wait after ``proc.terminate()``.
    :param kill_timeout: Seconds to wait after ``proc.kill()``.
    :param signal_allowed: Optional ownership check immediately before each signal.
    :param close_allowed: Optional ownership check before closing the transport.
    :returns: ``True`` when the direct child was reaped.
    """
    reaped = getattr(proc, "returncode", None) is not None
    try:
        if not reaped:
            with contextlib.suppress(Exception):
                if signal_allowed is None or signal_allowed():
                    proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=terminate_timeout)
            except Exception:  # noqa: BLE001 - force-kill is the bounded backstop
                if getattr(proc, "returncode", None) is None:
                    with contextlib.suppress(Exception):
                        if signal_allowed is None or signal_allowed():
                            proc.kill()
                    with contextlib.suppress(asyncio.TimeoutError):
                        await asyncio.wait_for(proc.wait(), timeout=kill_timeout)
            reaped = getattr(proc, "returncode", None) is not None
        return reaped
    finally:
        if close_allowed is None or close_allowed():
            close_subprocess_transport(proc)


async def await_cleanup_task(task: asyncio.Task[Any]) -> None:  # type: ignore[explicit-any]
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
    "communicate_isolated_process",
    "terminate_direct_subprocess",
    "terminate_subprocess",
    "to_thread_joined",
]
