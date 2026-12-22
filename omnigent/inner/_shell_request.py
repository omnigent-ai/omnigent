"""Results and cancellation ownership shared by shell request launchers."""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass
from typing import Protocol, TypeVar

from ._bounded_output import CapturedOutput
from .async_utils import run_sync_cleanup


@dataclass(frozen=True)
class ShellRequestResult:
    """Bounded text output, or bytes from legacy request producers."""

    stdout: bytes | CapturedOutput
    stderr: bytes | CapturedOutput
    exit_code: int | None
    timed_out: bool
    encoding: str | None = None


class RequestCancelled(RuntimeError):
    """The owner cancelled the request; an admitted command is never replayable."""


class CancellableShellRequest(Protocol):
    def cancel(self) -> None: ...


_Result = TypeVar("_Result")


async def run_shell_worker(
    request: CancellableShellRequest, run: Callable[[], _Result]
) -> _Result:
    """Join the resource-owning worker before propagating caller cancellation."""
    result: Future[_Result] = Future()

    def work() -> None:
        try:
            result.set_result(run())
        except BaseException as exc:  # noqa: BLE001 — forward the owned worker's failure
            result.set_exception(exc)

    # Start before awaiting so loop-wide cancellation cannot discard the owner.
    worker = threading.Thread(target=work, name="os-env-shell-request", daemon=True)
    worker.start()
    wrapped = asyncio.wrap_future(result)
    try:
        return await asyncio.shield(wrapped)
    except BaseException:
        try:
            request.cancel()
        finally:
            with contextlib.suppress(BaseException):
                await run_sync_cleanup(worker.join, component="os_env_shell_request")
            wrapped.cancel()
            if not wrapped.cancelled():
                wrapped.exception()
        raise
