"""Helpers for driving ASGI apps under test with real task cancellation."""

from __future__ import annotations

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
) -> None:
    """Run a DELETE against *client*'s app as a task on its serving loop and cancel it
    once *held* fires; the request's committed work continues past the cancellation.

    The app's routes and its loop-owned state live on the TestClient's portal loop, so
    the request runs there; cancelling the caller's task reproduces a client that
    disconnects mid-request.
    """

    async def delete() -> None:
        transport = httpx.ASGITransport(app=client.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as requester:
            await requester.delete(path, headers=headers or {})

    handle = client.portal.start_task_soon(delete)
    if not held.wait(10):
        raise AssertionError("the request never reached its held operation")
    client.portal.call(handle.cancel)
    release.set()
    # The cancelled task settles silently; the caller's outcome is not what is tested.
    with contextlib.suppress(BaseException):
        if hasattr(handle, "result"):
            handle.result(10)
