"""A read's handler stops when its client disconnects; writes and responses are untouched."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Awaitable, Callable

import pytest
from starlette.types import Message, Receive, Scope, Send

from omnigent.inner._subprocess_lifecycle import to_thread_joined
from omnigent.server.request_cancellation import (
    CANCEL_ON_DISCONNECT_ENV,
    ClientDisconnectCancellationMiddleware,
    cancel_on_disconnect_enabled,
)


class _Client:
    """One connection: a request body, then a disconnect when the test says so."""

    def __init__(self) -> None:
        self.gone = asyncio.Event()
        self.sent: list[Message] = []
        self._requested = False

    async def receive(self) -> Message:
        if not self._requested:
            self._requested = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await self.gone.wait()
        return {"type": "http.disconnect"}

    async def send(self, message: Message) -> None:
        self.sent.append(message)


def _scope(method: str = "GET") -> Scope:
    return {"type": "http", "method": method, "path": "/v1/sessions/s1", "headers": []}


async def _respond(send: Send) -> None:
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


async def _serve(
    app: Callable[[Scope, Receive, Send], Awaitable[None]],
    client: _Client,
    *,
    method: str = "GET",
    enabled: bool = True,
) -> asyncio.Task[None]:
    middleware = ClientDisconnectCancellationMiddleware(app, enabled=enabled)
    task = asyncio.create_task(middleware(_scope(method), client.receive, client.send))
    await asyncio.sleep(0)
    return task


async def test_disconnect_cancels_a_read_and_its_queued_thread_hop() -> None:
    hop_ran = threading.Event()
    cancelled = asyncio.Event()
    entered = asyncio.Event()

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        entered.set()
        try:
            await asyncio.sleep(3600)  # the held read
            await asyncio.to_thread(hop_ran.set)  # a hop still waiting its turn
        except asyncio.CancelledError:
            cancelled.set()
            raise
        await _respond(send)

    client = _Client()
    task = await _serve(app, client)
    await entered.wait()
    client.gone.set()
    await asyncio.wait_for(task, 5)  # returns normally: our cancellation is swallowed
    assert cancelled.is_set()
    assert not hop_ran.is_set()
    assert client.sent == []
    current = asyncio.current_task()
    assert current is not None and current.cancelling() == 0


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
async def test_a_write_keeps_running_after_its_client_leaves(method: str) -> None:
    release = asyncio.Event()

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        await release.wait()
        await _respond(send)

    client = _Client()
    task = await _serve(app, client, method=method)
    client.gone.set()
    await asyncio.sleep(0.05)
    assert not task.done()
    release.set()
    await asyncio.wait_for(task, 5)
    assert [m["type"] for m in client.sent] == ["http.response.start", "http.response.body"]


async def test_disabled_passes_reads_through() -> None:
    release = asyncio.Event()

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        await release.wait()
        await _respond(send)

    client = _Client()
    task = await _serve(app, client, enabled=False)
    client.gone.set()
    await asyncio.sleep(0.05)
    assert not task.done()
    release.set()
    await asyncio.wait_for(task, 5)
    assert len(client.sent) == 2


async def test_a_started_stream_gets_the_disconnect_instead_of_a_cancel() -> None:
    seen: list[str] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"event", "more_body": True})
        # A streaming response's own listener reads until the disconnect.
        while (message := await receive())["type"] != "http.disconnect":
            seen.append(message["type"])
        seen.append("http.disconnect")
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    client = _Client()
    task = await _serve(app, client)
    await asyncio.sleep(0.01)
    client.gone.set()
    await asyncio.wait_for(task, 5)
    assert seen == ["http.request", "http.disconnect"]
    assert client.sent[-1] == {"type": "http.response.body", "body": b"", "more_body": False}


async def test_work_after_a_completed_response_is_not_cancelled() -> None:
    finished = asyncio.Event()

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        await _respond(send)
        await asyncio.sleep(0.05)  # a background task after the response
        finished.set()

    client = _Client()
    task = await _serve(app, client)
    client.gone.set()
    await asyncio.wait_for(task, 5)
    assert finished.is_set()


async def test_a_joined_hop_still_finishes_when_the_read_is_cancelled() -> None:
    started, release = threading.Event(), threading.Event()
    finished = threading.Event()

    def write() -> None:
        started.set()
        release.wait(5)
        finished.set()

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        await to_thread_joined(write)
        await _respond(send)

    client = _Client()
    task = await _serve(app, client)
    await asyncio.to_thread(started.wait, 5)
    client.gone.set()
    await asyncio.sleep(0.05)
    assert not task.done()  # the joined hop holds the request until it finishes
    release.set()
    await asyncio.wait_for(task, 5)
    assert finished.is_set()
    assert client.sent == []


async def test_an_outer_cancellation_still_propagates() -> None:
    entered = asyncio.Event()

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        entered.set()
        await asyncio.sleep(3600)

    client = _Client()
    task = await _serve(app, client)
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_an_outer_layer_that_already_cancels_on_disconnect_wraps_it_cleanly() -> None:
    # Shape of a deployment that owns the disconnect in its own outer middleware:
    # it reads receive itself and cancels the request task, passing inward a
    # receive that never reports the disconnect.
    cancels = 0

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        nonlocal cancels
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            cancels += 1
            raise

    inner = ClientDisconnectCancellationMiddleware(app)
    client = _Client()

    async def outer(scope: Scope, receive: Receive, send: Send) -> None:
        handoff: asyncio.Queue[Message] = asyncio.Queue(maxsize=1)
        application = asyncio.create_task(inner(scope, handoff.get, send))

        async def watch() -> None:
            while (message := await receive())["type"] != "http.disconnect":
                await handoff.put(message)
            application.cancel()

        watcher = asyncio.create_task(watch())
        try:
            await application
        except asyncio.CancelledError:
            pass
        finally:
            watcher.cancel()

    task = asyncio.create_task(outer(_scope(), client.receive, client.send))
    await asyncio.sleep(0.01)
    client.gone.set()
    await asyncio.wait_for(task, 5)
    assert cancels == 1


@pytest.mark.parametrize(
    ("value", "enabled"), [(None, True), ("1", True), ("0", False), ("off", False)]
)
def test_kill_switch(monkeypatch: pytest.MonkeyPatch, value: str | None, enabled: bool) -> None:
    if value is None:
        monkeypatch.delenv(CANCEL_ON_DISCONNECT_ENV, raising=False)
    else:
        monkeypatch.setenv(CANCEL_ON_DISCONNECT_ENV, value)
    assert cancel_on_disconnect_enabled() is enabled
