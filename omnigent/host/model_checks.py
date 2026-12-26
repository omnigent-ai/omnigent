"""Answer the launch picker from a host's harness model checks without waiting them out.

A model check runs the harness CLI and can take a minute or hang. The picker
polls, so a check that keeps failing must not start the CLI again for every
poll, and a poll must get an answer before the server stops waiting for it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Generic, TypeVar

_logger = logging.getLogger(__name__)

#: The check is still running; ask again after ``retry_after_s``.
PROBE_PENDING = "probe_pending"
#: The harness CLI did not answer the check in time.
PROBE_TIMEOUT = "probe_timeout"
#: The check failed for any other reason; the host log has the details.
PROBE_FAILED = "probe_failed"
#: The harness has no catalog a host can list before launch.
UNSUPPORTED_HARNESS = "unsupported_harness"

_Value = TypeVar("_Value")
#: A check returns its value, or ``None`` and the failure reason.
ModelCheck = Callable[[], Awaitable[tuple[_Value | None, str]]]


@dataclass(frozen=True)
class ModelCheckAnswer(Generic[_Value]):
    """What a picker request learns about one harness's model check.

    :param value: The check's result once it has succeeded, else ``None``.
    :param reason: ``None`` with a value; otherwise :data:`PROBE_PENDING`,
        :data:`PROBE_TIMEOUT` or :data:`PROBE_FAILED`.
    :param retry_after_s: When asking again could get a different answer.
    """

    value: _Value | None
    reason: str | None = None
    retry_after_s: float | None = None


@dataclass(frozen=True)
class _Failure:
    reason: str
    backoff_s: float
    retry_at: float


class ModelChecks(Generic[_Value]):
    """One in-flight check per key, and a doubling backoff after each failure.

    During a backoff a request answers with the last failure at once, unless a
    check is running, which it joins. ``refresh`` starts a check during the
    backoff (or joins the running one). Only a success clears the backoff, so a
    failed retry leaves every client on the backoff it extends.
    """

    def __init__(
        self,
        *,
        answer_within_s: float,
        pending_retry_s: float,
        backoff_initial_s: float,
        backoff_max_s: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._answer_within_s = answer_within_s
        self._pending_retry_s = pending_retry_s
        self._backoff_initial_s = backoff_initial_s
        self._backoff_max_s = backoff_max_s
        self._clock = clock
        self._tasks: dict[str, asyncio.Task[_Value | None]] = {}
        self._failures: dict[str, _Failure] = {}

    async def answer(
        self,
        key: str,
        check: ModelCheck[_Value],
        *,
        refresh: bool = False,
        wait_for_result: bool = False,
    ) -> ModelCheckAnswer[_Value]:
        """Answer within ``answer_within_s``: the result, "pending", or the last failure.

        :param key: The harness whose check this is, e.g. ``"claude-native"``.
        :param check: Runs the check; joined when one is already running.
        :param refresh: Start the check even during a failure backoff.
        :param wait_for_result: Wait for the check to finish instead of
            answering "pending", for a caller that can't read that answer.
        :returns: The answer for this request.
        """
        backing_off = self._backing_off(key)
        if backing_off is not None and not refresh and key not in self._tasks:
            return backing_off
        task = self._start(key, check)
        timeout = None if wait_for_result else self._answer_within_s
        done, _ = await asyncio.wait({task}, timeout=timeout)
        if not done:
            return ModelCheckAnswer(None, PROBE_PENDING, self._pending_retry_s)
        return self._settled(key, task)

    async def settle(self, key: str, check: ModelCheck[_Value]) -> _Value | None:
        """Run or join the check and wait for its result; ``None`` during a backoff."""
        if self._backing_off(key) is not None and key not in self._tasks:
            return None
        task = self._start(key, check)
        await asyncio.wait({task})
        return self._settled(key, task).value

    async def shutdown(self) -> None:
        """Cancel running checks so their CLI processes stop with the host."""
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._tasks.clear()

    def _backing_off(self, key: str) -> ModelCheckAnswer[_Value] | None:
        failure = self._failures.get(key)
        if failure is None:
            return None
        remaining = failure.retry_at - self._clock()
        if remaining <= 0:
            return None
        return ModelCheckAnswer(None, failure.reason, remaining)

    def _start(self, key: str, check: ModelCheck[_Value]) -> asyncio.Task[_Value | None]:
        task = self._tasks.get(key)
        if task is None:
            task = asyncio.create_task(self._run(key, check), name=f"host-model-check-{key}")
            self._tasks[key] = task
        return task

    async def _run(self, key: str, check: ModelCheck[_Value]) -> _Value | None:
        try:
            value, reason = await check()
        except Exception:  # a check that raises is a failed check, never a crash
            _logger.warning("Host model check crashed for %s", key, exc_info=True)
            value, reason = None, PROBE_FAILED
        finally:
            self._tasks.pop(key, None)
        if value is not None:
            self._failures.pop(key, None)
            return value
        previous = self._failures.get(key)
        backoff = (
            self._backoff_initial_s
            if previous is None
            else min(previous.backoff_s * 2, self._backoff_max_s)
        )
        self._failures[key] = _Failure(reason, backoff, self._clock() + backoff)
        _logger.info("Host model check for %s failed (%s); next in %.0fs", key, reason, backoff)
        return None

    def _settled(self, key: str, task: asyncio.Task[_Value | None]) -> ModelCheckAnswer[_Value]:
        value = None if task.cancelled() else task.result()
        if value is not None:
            return ModelCheckAnswer(value)
        failure = self._failures.get(key)
        if failure is None:  # cancelled at shutdown
            return ModelCheckAnswer(None, PROBE_FAILED, self._backoff_initial_s)
        return ModelCheckAnswer(None, failure.reason, max(0.0, failure.retry_at - self._clock()))
