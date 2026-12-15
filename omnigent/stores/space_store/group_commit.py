"""Group commit for create-only file writes.

Writes that reach the owner together run their file creates in one flush, concurrently. A
caller returns only after its own operation has run, and a failure reaches only the caller
whose operation failed.

A write that finds no flush in progress runs at once, so a lone write is not delayed. When a
flush is in progress, the next write waits up to ``linger_seconds`` and joins the batch the
next flush takes.

The benefit is for stores whose creates are slow round trips (a remote workspace filesystem,
about 0.5–3 s each): a burst of writes overlaps them on a bounded pool (``workers``, at most
``max_batch`` per flush) instead of queueing them one after another, while the concurrency the
store sees stays bounded: at most ``workers`` operations run at once, a lone write on its own
caller's thread included. It does not merge writes into one durable commit. On the local store a
lone write runs at once, and the linger applies only while a flush is already running.
"""

from __future__ import annotations

import contextvars
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait
from typing import Any, TypeVar

__all__ = ["GroupCommit"]

_T = TypeVar("_T")

DEFAULT_LINGER_SECONDS = 0.05
DEFAULT_MAX_BATCH = 64
DEFAULT_WORKERS = 8


class _Slot:
    """One caller's operation and its outcome."""

    __slots__ = ("context", "done", "error", "operation", "result")

    def __init__(self, operation: Callable[[], Any]) -> None:
        self.operation = operation
        # The caller's context (its write deadline and ownership fence), captured here, where the
        # caller is; a pool thread would otherwise run the operation without it.
        self.context = contextvars.copy_context()
        self.result: Any = None
        self.error: Exception | None = None
        self.done = threading.Event()


class GroupCommit:
    """Runs operations in shared, concurrent batches; see the module docstring."""

    def __init__(
        self,
        *,
        linger_seconds: float = DEFAULT_LINGER_SECONDS,
        max_batch: int = DEFAULT_MAX_BATCH,
        workers: int = DEFAULT_WORKERS,
    ) -> None:
        self._linger = linger_seconds
        self._max_batch = max_batch
        self._lock = threading.Lock()
        self._open: list[_Slot] | None = None
        self._flushing = 0
        # Created on the first batch that needs it, so a process with the feature off starts
        # no threads.
        self._workers = workers
        self._pool: ThreadPoolExecutor | None = None
        self._pool_lock = threading.Lock()
        # One budget for every operation, run inline or on the pool.
        self._running = threading.BoundedSemaphore(workers)

    def run(self, operation: Callable[[], _T]) -> _T:
        """Run *operation* in a batch and return its result, or raise its error."""
        slot = _Slot(operation)
        with self._lock:
            if self._open is None or len(self._open) >= self._max_batch:
                batch: list[_Slot] = [slot]
                self._open = batch
                leads = True
            else:
                batch = self._open
                batch.append(slot)
                leads = False
        if leads:
            with self._lock:
                busy = self._flushing > 0
            if busy and self._linger > 0:
                time.sleep(self._linger)
            with self._lock:
                if self._open is batch:
                    self._open = None
                self._flushing += 1
            try:
                self._execute(batch)
            finally:
                with self._lock:
                    self._flushing -= 1
        slot.done.wait()
        if slot.error is not None:
            raise slot.error
        return slot.result  # type: ignore[return-value]

    def _execute(self, batch: list[_Slot]) -> None:
        if len(batch) == 1:
            self._run(batch[0])
            return
        futures = []
        try:
            executor = self._executor()
            for slot in batch:
                futures.append(executor.submit(self._run, slot))
        except Exception as error:  # noqa: BLE001 - every caller in the batch hears of it
            # Submission failed part way: the callers never submitted get this error, and the
            # submitted ones are waited for below, so no caller is left waiting.
            for slot in batch[len(futures) :]:
                slot.error = error
                slot.done.set()
        wait(futures)

    def _run(self, slot: _Slot) -> None:
        with self._running:
            _run_slot(slot)

    def _executor(self) -> ThreadPoolExecutor:
        with self._pool_lock:
            if self._pool is None:
                self._pool = ThreadPoolExecutor(
                    max_workers=self._workers, thread_name_prefix="space-commit"
                )
            return self._pool


def _run_slot(slot: _Slot) -> None:
    try:
        slot.result = slot.context.run(slot.operation)
    except Exception as error:  # noqa: BLE001 - any failure belongs to this caller alone
        slot.error = error
    finally:
        slot.done.set()
