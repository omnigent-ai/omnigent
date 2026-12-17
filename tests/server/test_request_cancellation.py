"""A read's handler stops when its client disconnects; writes and responses are untouched."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor

import pytest
from starlette.types import Message, Receive, Scope, Send

from omnigent.inner._subprocess_lifecycle import to_thread_joined
from omnigent.server.feature_flags import DeploymentGate
from omnigent.server.request_cancellation import ClientDisconnectCancellationMiddleware

App = Callable[[Scope, Receive, Send], Awaitable[None]]


class _Client:
    """One connection: a request body, then a disconnect when the test says so."""

    def __init__(self) -> None:
        self.gone = asyncio.Event()
        # Set once the disconnect has been handed to the middleware. The watcher acts
        # on it in that same step, so awaiting this is a deterministic sync point.
        self.delivered = asyncio.Event()
        self.sent: list[Message] = []
        self._requested = False

    async def receive(self) -> Message:
        if not self._requested:
            self._requested = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await self.gone.wait()
        self.delivered.set()
        return {"type": "http.disconnect"}

    async def send(self, message: Message) -> None:
        self.sent.append(message)

    async def leave(self) -> None:
        self.gone.set()
        await self.delivered.wait()


def _scope(method: str = "GET", path: str = "/v1/sessions/s1") -> Scope:
    return {"type": "http", "method": method, "path": path, "headers": []}


async def _respond(send: Send) -> None:
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


def _serve(
    app: App,
    client: _Client,
    *,
    method: str = "GET",
    path: str = "/v1/sessions/s1",
    enabled: DeploymentGate = True,
) -> asyncio.Task[None]:
    middleware = ClientDisconnectCancellationMiddleware(app, enabled=enabled)
    return asyncio.create_task(middleware(_scope(method, path), client.receive, client.send))


async def test_disconnect_cancels_a_read_and_its_queued_thread_job() -> None:
    # One worker, held busy, so the handler's next thread job really is queued.
    pool = ThreadPoolExecutor(max_workers=1)
    busy, queued_ran = threading.Event(), threading.Event()
    pool.submit(busy.wait, 5)
    submitted = asyncio.Event()

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        job = asyncio.get_running_loop().run_in_executor(pool, queued_ran.set)
        submitted.set()
        await job
        await _respond(send)

    client = _Client()
    task = _serve(app, client)
    await submitted.wait()
    await client.leave()
    await asyncio.wait_for(task, 5)  # returns normally: our cancellation is swallowed
    busy.set()
    pool.shutdown(wait=True)
    assert not queued_ran.is_set()
    assert client.sent == []
    assert task.cancelling() == 0


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/v1/sessions/s1"),
        ("PATCH", "/v1/sessions/s1"),
        ("DELETE", "/v1/sessions/s1"),
        ("PUT", "/v1/sessions/s1/labels"),
        # GETs that write: an OAuth callback stores credentials, a repo list may
        # refresh them.
        ("GET", "/v1/connections/github/callback"),
        ("GET", "/v1/connections/github/repos"),
        ("GET", "/v1/sessions/s1/labels"),
    ],
)
async def test_other_requests_keep_running_after_their_client_leaves(
    method: str, path: str
) -> None:
    entered = asyncio.Event()
    seen: list[str] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        seen.append((await receive())["type"])
        entered.set()
        # Still running once the client is gone, and told so by the server.
        seen.append((await receive())["type"])
        await _respond(send)

    client = _Client()
    task = _serve(app, client, method=method, path=path)
    await entered.wait()
    client.gone.set()
    await asyncio.wait_for(task, 5)
    assert seen == ["http.request", "http.disconnect"]
    assert [m["type"] for m in client.sent] == ["http.response.start", "http.response.body"]


# ``/v1/sessions/s1`` is covered by the queued-job test above.
@pytest.mark.parametrize("path", ["/v1/sessions", "/v1/sessions/s1/stream"])
async def test_each_session_read_route_is_cancelled(path: str) -> None:
    entered = asyncio.Event()

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        entered.set()
        await asyncio.Event().wait()

    client = _Client()
    task = _serve(app, client, path=path)
    await entered.wait()
    await client.leave()
    await asyncio.wait_for(task, 5)
    assert client.sent == []


async def test_turning_the_gate_off_applies_to_new_and_in_flight_reads() -> None:
    gate = {"on": True}
    entered = asyncio.Event()
    release = asyncio.Event()
    seen: list[str] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        entered.set()
        await release.wait()
        seen.append((await receive())["type"])
        await _respond(send)

    middleware = ClientDisconnectCancellationMiddleware(app, enabled=lambda: gate["on"])

    def serve(client: _Client) -> asyncio.Task[None]:
        return asyncio.create_task(middleware(_scope(), client.receive, client.send))

    # Off while a read waits: no cancel, and the app still gets its request message.
    in_flight = _Client()
    task = serve(in_flight)
    await entered.wait()
    gate["on"] = False
    await in_flight.leave()
    release.set()
    await asyncio.wait_for(task, 5)
    assert len(in_flight.sent) == 2
    assert seen == ["http.request"]

    # Off for a new read: it passes straight through.
    release.clear()
    entered.clear()
    passed_through = _Client()
    task = serve(passed_through)
    await entered.wait()
    passed_through.gone.set()
    release.set()
    await asyncio.wait_for(task, 5)
    assert len(passed_through.sent) == 2

    # Back on, on the same middleware: the next abandoned read is cancelled again.
    release.clear()
    entered.clear()
    gate["on"] = True
    cancelled = _Client()
    task = serve(cancelled)
    await entered.wait()
    await cancelled.leave()
    await asyncio.wait_for(task, 5)
    assert cancelled.sent == []


async def test_a_started_stream_gets_the_disconnect_instead_of_a_cancel() -> None:
    seen: list[str] = []
    streaming = asyncio.Event()

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"event", "more_body": True})
        streaming.set()
        # A streaming response's own listener reads until the disconnect.
        while (message := await receive())["type"] != "http.disconnect":
            seen.append(message["type"])
        seen.append("http.disconnect")
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    client = _Client()
    task = _serve(app, client)
    await streaming.wait()
    await client.leave()
    await asyncio.wait_for(task, 5)
    assert seen == ["http.request", "http.disconnect"]
    assert client.sent[-1] == {"type": "http.response.body", "body": b"", "more_body": False}


async def test_work_after_a_completed_response_is_not_cancelled() -> None:
    responded, finish = asyncio.Event(), asyncio.Event()
    finished = False

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        nonlocal finished
        await _respond(send)
        responded.set()
        await finish.wait()  # a background task after the response
        finished = True

    client = _Client()
    task = _serve(app, client)
    await responded.wait()
    await client.leave()
    finish.set()
    await asyncio.wait_for(task, 5)
    assert finished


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
    task = _serve(app, client)
    await asyncio.to_thread(started.wait, 5)
    await client.leave()
    assert not task.done()  # the joined hop holds the request until it finishes
    release.set()
    await asyncio.wait_for(task, 5)
    assert finished.is_set()
    assert client.sent == []


async def test_an_outer_cancellation_still_propagates() -> None:
    entered = asyncio.Event()

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        entered.set()
        await asyncio.Event().wait()

    client = _Client()
    task = _serve(app, client)
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_an_outer_cancellation_alongside_ours_still_propagates() -> None:
    entered = asyncio.Event()
    cancels = 0

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        nonlocal cancels
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancels += 1
            raise

    client = _Client()
    task = _serve(app, client)
    await entered.wait()
    # The client leaves and the server tears the request down in the same moment:
    # ours is swallowed, the outer one is not.
    client.gone.set()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cancels == 1


async def test_an_outer_layer_that_already_cancels_on_disconnect_wraps_it_cleanly() -> None:
    # Shape of a deployment that owns the disconnect in its own outer middleware:
    # it reads receive itself and cancels the request task, passing inward a
    # receive that never reports the disconnect.
    cancels = 0
    entered = asyncio.Event()

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        nonlocal cancels
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancels += 1
            raise

    inner = ClientDisconnectCancellationMiddleware(app)
    client = _Client()
    handoff: asyncio.Queue[Message] = asyncio.Queue(maxsize=1)
    application = asyncio.create_task(inner(_scope(), handoff.get, client.send))

    async def watch() -> None:
        while (message := await client.receive())["type"] != "http.disconnect":
            await handoff.put(message)
        application.cancel()

    watcher = asyncio.create_task(watch())
    await entered.wait()
    client.gone.set()
    await asyncio.wait_for(watcher, 5)
    with pytest.raises(asyncio.CancelledError):
        await application
    # The outer cancellation reached the handler once and was not swallowed.
    assert application.cancelled()
    assert cancels == 1
