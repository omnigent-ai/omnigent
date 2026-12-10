"""Unit tests for the WSTunnelTransport httpx transport adapter.

Tests handle_async_request, _TunneledByteStream iteration and aclose,
and error paths — all using a fake registry (no real WebSockets).
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from omnigent.runner.transports.ws_tunnel.frames import (
    HelloFrame,
    RequestCancelFrame,
    RequestFrame,
    ResponseBodyFrame,
    ResponseEndFrame,
    ResponseHeadFrame,
    decode_frame,
)
from omnigent.runner.transports.ws_tunnel.registry import TunnelRegistry
from omnigent.runner.transports.ws_tunnel.transport import (
    CANCEL_ON_ABANDON,
    WSTunnelTransport,
    _TunneledByteStream,
)


class _NoopWS:
    """Minimal WebSocket fake."""

    async def send_text(self, data: str) -> None:
        pass

    async def receive_text(self) -> str:
        return await asyncio.Future()


def _hello() -> HelloFrame:
    return HelloFrame(runner_version="0.1.0", frame_protocol_version=1, harnesses=[], envs=[])


def _make_request(method: str = "GET", path: str = "/health") -> httpx.Request:
    """Build a minimal httpx.Request for testing."""
    return httpx.Request(method, f"http://runner{path}")


# ── handle_async_request: offline runner ────────────────


@pytest.mark.asyncio
async def test_handle_async_request_raises_connect_error_when_offline() -> None:
    """Offline runner raises httpx.ConnectError."""
    reg = TunnelRegistry()
    transport = WSTunnelTransport(reg, "r1")

    with pytest.raises(httpx.ConnectError, match="offline"):
        await transport.handle_async_request(_make_request())


@pytest.mark.asyncio
async def test_handle_async_request_raises_connect_error_on_race() -> None:
    """Runner going offline between get() and open_request() raises ConnectError."""
    reg = TunnelRegistry()
    reg.register("r1", _NoopWS(), _hello())
    transport = WSTunnelTransport(reg, "r1")

    # Deregister between get and open_request — simulate a race.
    reg.deregister("r1")

    with pytest.raises(httpx.ConnectError, match="offline"):
        await transport.handle_async_request(_make_request())


@pytest.mark.asyncio
async def test_handle_async_request_rejects_replaced_generation() -> None:
    reg = TunnelRegistry()
    old = reg.register("r1", _NoopWS(), _hello())
    transport = WSTunnelTransport(reg, "r1")
    request = _make_request()
    request.extensions["runner_tunnel_generation"] = old.generation
    new = reg.register("r1", _NoopWS(), _hello())

    with pytest.raises(ConnectionError, match="before request was sent"):
        await transport.handle_async_request(request)
    assert not new.in_flight
    assert new.outbound_queue.empty()


# ── handle_async_request: successful response ──────────


@pytest.mark.asyncio
async def test_wait_for_runner_resolves_on_register_and_times_out_when_absent() -> None:
    """wait_for_runner parks until the runner registers, else returns False at the deadline."""
    reg = TunnelRegistry()
    transport = WSTunnelTransport(reg, "r1")

    assert await transport.wait_for_runner(0.05) is False

    waiter = asyncio.ensure_future(transport.wait_for_runner(5.0))
    await asyncio.sleep(0)
    reg.register("r1", _NoopWS(), _hello())
    assert await asyncio.wait_for(waiter, timeout=1.0) is True


@pytest.mark.asyncio
async def test_handle_async_request_returns_response() -> None:
    """A full request/response cycle through the transport."""
    reg = TunnelRegistry()
    reg.register("r1", _NoopWS(), _hello())
    transport = WSTunnelTransport(reg, "r1")

    # Start the request in a task.
    request = _make_request()
    task = asyncio.create_task(transport.handle_async_request(request))

    # Wait for the request to be opened in the registry.
    await asyncio.sleep(0.01)

    # Find the open request and feed it a response.
    session = reg.get("r1")
    assert session is not None
    assert len(session.in_flight) == 1
    req_id = next(iter(session.in_flight))

    reg.route_response_frame(
        "r1", ResponseHeadFrame(id=req_id, status=200, headers=[["content-type", "text/plain"]])
    )
    reg.route_response_frame("r1", ResponseBodyFrame(id=req_id, body="hello", encoding="utf-8"))
    reg.route_response_frame("r1", ResponseEndFrame(id=req_id))

    response = await task
    assert response.status_code == 200
    assert response.extensions["omnigent_runner_connection"] == {
        "runner_id": "r1",
        "runner_version": session.hello.runner_version,
        "connection_id": session.hello.connection_id,
        "generation": session.generation,
    }

    # Drain the streaming body.
    body = b""
    async for chunk in response.stream:
        body += chunk
    assert body == b"hello"

    # After iteration, the request should be closed.
    assert req_id not in session.in_flight
    replacement = reg.register("r1", _NoopWS(), _hello())
    assert response.extensions["omnigent_runner_connection"]["generation"] == session.generation
    assert replacement.generation != session.generation


@pytest.mark.asyncio
async def test_handle_async_request_with_body() -> None:
    """POST requests encode the body into the request frame."""
    reg = TunnelRegistry()
    reg.register("r1", _NoopWS(), _hello())
    transport = WSTunnelTransport(reg, "r1")

    request = httpx.Request(
        "POST",
        "http://runner/v1/sessions/s1/events",
        content=b'{"role":"user"}',
        headers={"content-type": "application/json"},
    )
    task = asyncio.create_task(transport.handle_async_request(request))
    await asyncio.sleep(0.01)

    session = reg.get("r1")
    assert session is not None
    req_id = next(iter(session.in_flight))

    reg.route_response_frame("r1", ResponseHeadFrame(id=req_id, status=201))
    reg.route_response_frame("r1", ResponseEndFrame(id=req_id))

    response = await task
    assert response.status_code == 201


@pytest.mark.asyncio
async def test_response_end_before_head_aborts_request_and_releases_slot() -> None:
    """An end frame without a head must not leave the transport waiting forever."""
    reg = TunnelRegistry()
    session = reg.register("r1", _NoopWS(), _hello())
    transport = WSTunnelTransport(reg, "r1")

    task = asyncio.create_task(transport.handle_async_request(_make_request("GET", "/bad")))
    for _ in range(100):
        if session.in_flight:
            break
        await asyncio.sleep(0)
    else:
        pytest.fail("request did not open before the bounded test window")

    req_id = next(iter(session.in_flight))
    assert reg.route_response_frame("r1", ResponseEndFrame(id=req_id)) is True

    with pytest.raises(httpx.RemoteProtocolError, match=r"before response\.head"):
        await asyncio.wait_for(task, timeout=0.2)
    assert req_id not in session.in_flight


# ── _TunneledByteStream: abort propagation ─────────────


@pytest.mark.asyncio
async def test_tunneled_byte_stream_propagates_abort() -> None:
    """A tunnel disconnect mid-stream raises the abort error.

    The stream checks ``aborted_with`` after each ``get()``, so even
    a queued body chunk that arrived before the abort is not yielded
    once the abort flag is set — the ConnectionError surfaces
    immediately.
    """
    reg = TunnelRegistry()
    reg.register("r1", _NoopWS(), _hello())
    state = reg.open_request("r1", "req1")

    stream = _TunneledByteStream(reg, "r1", "req1", state)

    # Simulate head arriving then tunnel aborting.
    reg.route_response_frame("r1", ResponseHeadFrame(id="req1", status=200))
    reg.route_response_frame("r1", ResponseBodyFrame(id="req1", body="chunk1", encoding="utf-8"))

    # Now deregister to abort.
    reg.deregister("r1")

    chunks: list[bytes] = []
    with pytest.raises(ConnectionError, match="tunnel closed"):
        async for chunk in stream:
            chunks.append(chunk)

    # The abort flag is checked after get() returns, so the queued chunk
    # is discarded and the error raises before any yield.
    assert chunks == []


# ── _TunneledByteStream: aclose sends cancel ───────────


@pytest.mark.asyncio
async def test_tunneled_byte_stream_aclose_cleans_up() -> None:
    """aclose() closes the request in the registry."""
    reg = TunnelRegistry()
    session = reg.register("r1", _NoopWS(), _hello())
    state = reg.open_request("r1", "req1")

    stream = _TunneledByteStream(reg, "r1", "req1", state)
    await stream.aclose()

    assert "req1" not in session.in_flight


# ── WSTunnelTransport.aclose ────────────────────────────


@pytest.mark.asyncio
async def test_transport_aclose_is_noop() -> None:
    """Transport aclose is a safe no-op."""
    reg = TunnelRegistry()
    transport = WSTunnelTransport(reg, "r1")
    await transport.aclose()  # Should not raise.


@pytest.mark.parametrize(
    ("method", "path", "reported"),
    [
        pytest.param("POST", "/v1/sessions/conv_1/events", True, id="session-event"),
        pytest.param("GET", "/v1/sessions/conv_1/events", False, id="read"),
        pytest.param("POST", "/v1/sessions/conv_1/resources", False, id="other-post"),
    ],
)
@pytest.mark.asyncio
async def test_session_event_sends_report_work_dispatched(
    method: str, path: str, reported: bool
) -> None:
    """Only a session event sent to the runner counts as new work for keepalive."""
    dispatched: list[str] = []
    reg = TunnelRegistry(on_work_dispatched=dispatched.append)
    reg.register("r1", _NoopWS(), _hello())
    frame_sent = asyncio.Event()
    send_text = reg.send_text

    async def _send_text(*args: object, **kwargs: object) -> None:
        await send_text(*args, **kwargs)  # type: ignore[arg-type]
        frame_sent.set()

    reg.send_text = _send_text  # type: ignore[method-assign]
    task = asyncio.create_task(
        WSTunnelTransport(reg, "r1").handle_async_request(_make_request(method, path))
    )
    try:
        # The hook runs right after the request frame is handed to the tunnel.
        await asyncio.wait_for(frame_sent.wait(), timeout=1)
        await asyncio.sleep(0)
        assert dispatched == (["r1"] if reported else [])
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_failing_work_dispatched_hook_does_not_fail_the_request() -> None:
    def _boom(_runner_id: str) -> None:
        raise RuntimeError("keepalive down")

    reg = TunnelRegistry(on_work_dispatched=_boom)
    reg.register("r1", _NoopWS(), _hello())
    task = asyncio.create_task(
        WSTunnelTransport(reg, "r1").handle_async_request(
            _make_request("POST", "/v1/sessions/conv_1/events")
        )
    )
    async with asyncio.timeout(1):
        while not (session := reg.get("r1")) or not session.in_flight:
            await asyncio.sleep(0.001)
    req_id = next(iter(session.in_flight))
    reg.route_response_frame("r1", ResponseHeadFrame(id=req_id, status=202, headers=[]))
    reg.route_response_frame("r1", ResponseEndFrame(id=req_id))
    assert (await task).status_code == 202


# ── A request abandoned before its head ─────────────────


class _RecordingWS:
    """The server's end of a tunnel that keeps every frame it writes."""

    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send_text(self, data: str) -> None:
        self.sent.append(data)

    async def receive_text(self) -> str:
        return await asyncio.Future()


async def _abandon_post(
    transport: WSTunnelTransport, body: bytes, *, cancel_on_abandon: bool = True
) -> None:
    """A POST whose caller gives up before the runner answers, as a deadline does."""
    extensions = {CANCEL_ON_ABANDON: True} if cancel_on_abandon else {}
    request = httpx.Request("POST", "http://runner/files", content=body, extensions=extensions)
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.05):
            await transport.handle_async_request(request)


@pytest.mark.asyncio
async def test_a_request_abandoned_while_queued_is_never_written_and_frees_its_body() -> None:
    """A slow tunnel mustn't keep an abandoned upload's bytes, or still deliver them."""
    from omnigent.server.routes.runner_tunnel import _sender_loop

    ws = _RecordingWS()
    reg = TunnelRegistry()
    session = reg.register("r1", ws, _hello())
    transport = WSTunnelTransport(reg, "r1")

    await _abandon_post(transport, b"x" * 1_000_000)

    assert session.in_flight == {}
    queued = [session.outbound_queue.get_nowait() for _ in range(session.outbound_queue.qsize())]
    # The request's frame is emptied in the queue; only the cancel is left to write.
    assert len(queued) == 2 and queued[0].data == ""
    for frame in [*queued, None]:
        session.outbound_queue.put_nowait(frame)
    await _sender_loop(ws, session)  # type: ignore[arg-type]
    assert [type(decode_frame(sent)) for sent in ws.sent] == [RequestCancelFrame]


@pytest.mark.asyncio
async def test_a_request_abandoned_after_it_was_written_asks_the_runner_to_stop() -> None:
    reg = TunnelRegistry()
    session = reg.register("r1", _NoopWS(), _hello())
    transport = WSTunnelTransport(reg, "r1")

    async def take_the_request() -> str:
        return (await session.outbound_queue.get()).data

    written = asyncio.create_task(take_the_request())
    await _abandon_post(transport, b"png")

    request_frame = decode_frame(await written)
    cancel = decode_frame(session.outbound_queue.get_nowait().data)
    assert isinstance(request_frame, RequestFrame)
    assert isinstance(cancel, RequestCancelFrame)
    assert cancel.id == request_frame.id
    assert session.in_flight == {}


@pytest.mark.asyncio
async def test_an_abandoned_session_stop_cannot_cancel_its_replacement_request() -> None:
    reg = TunnelRegistry()
    session = reg.register("r1", _NoopWS(), _hello())
    transport = WSTunnelTransport(reg, "r1")
    stop = httpx.Request(
        "POST",
        "http://runner/v1/sessions/session_1/events",
        json={"type": "stop_session"},
        extensions={CANCEL_ON_ABANDON: True},
    )

    stop_task = asyncio.create_task(transport.handle_async_request(stop))
    stop_frame = decode_frame((await session.outbound_queue.get()).data)
    assert isinstance(stop_frame, RequestFrame)
    stop_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await stop_task
    cancel = decode_frame(session.outbound_queue.get_nowait().data)
    assert isinstance(cancel, RequestCancelFrame) and cancel.id == stop_frame.id

    replacement_task = asyncio.create_task(
        transport.handle_async_request(_make_request("POST", "/v1/sessions/session_1/events"))
    )
    replacement = decode_frame((await session.outbound_queue.get()).data)
    assert isinstance(replacement, RequestFrame) and replacement.id != cancel.id
    reg.route_response_frame("r1", ResponseHeadFrame(id=replacement.id, status=204, headers=[]))
    reg.route_response_frame("r1", ResponseEndFrame(id=replacement.id))
    response = await replacement_task
    assert response.status_code == 204
    await response.aclose()


@pytest.mark.asyncio
async def test_a_request_that_didnt_ask_is_still_delivered_after_its_caller_gives_up() -> None:
    """A session event given up on the server must still reach the runner, as before."""
    reg = TunnelRegistry()
    session = reg.register("r1", _NoopWS(), _hello())
    transport = WSTunnelTransport(reg, "r1")

    await _abandon_post(transport, b"event", cancel_on_abandon=False)

    queued = [session.outbound_queue.get_nowait() for _ in range(session.outbound_queue.qsize())]
    assert [type(decode_frame(frame.data)) for frame in queued] == [RequestFrame]
    assert session.in_flight == {}
