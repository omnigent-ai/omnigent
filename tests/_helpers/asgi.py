"""Helpers for driving ASGI apps under test with real task cancellation."""

from __future__ import annotations

import concurrent.futures
import contextlib
import threading
from typing import Any

import httpx


def cancel_request_task(
    client: Any,
    path: str,
    *,
    held: threading.Event,
    release: threading.Event,
    headers: dict[str, str] | None = None,
    method: str = "DELETE",
    json: Any = None,
) -> None:
    """Run a request against *client*'s app as a task on its serving loop and cancel it
    once *held* fires; the request's committed work continues past the cancellation.

    The app's routes and its loop-owned state live on the TestClient's portal loop, so
    the request runs there; cancelling the caller's task reproduces a client that
    disconnects mid-request. *release* is set however this ends. The call returns once
    the task's future reports the cancellation, which can come before the task's own cleanup
    and before work it handed to a thread ends, so callers wait for the outcomes they assert.
    """

    async def send() -> None:
        transport = httpx.ASGITransport(app=client.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as requester:
            await requester.request(method, path, headers=headers or {}, json=json)

    handle = client.portal.start_task_soon(send)
    try:
        if not held.wait(10):
            raise AssertionError("the request never reached its held operation")
        client.portal.call(handle.cancel)
    finally:
        release.set()
        # A cancelled future answers at once; any other failure is the app's, and raised.
        with contextlib.suppress(concurrent.futures.CancelledError):
            handle.result(10)
