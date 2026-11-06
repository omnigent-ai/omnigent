"""Large request bodies sent over the runner tunnel as binary chunks.

The server's real outbound queue and sender loop talk to the runner's real frame
handler through an in-memory WebSocket pair, so the frames, their order, the
capability gate and the runner's reassembly are the production code.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.websockets import WebSocketState

from omnigent.runner.transports.ws_tunnel.frames import (
    BODY_CHUNK_MAX_BYTES,
    CAP_REQUEST_BODY_CHUNKS,
    CHUNKED_BODY_ENCODING,
    HelloFrame,
    RequestCancelFrame,
    RequestFrame,
    ResponseBodyFrame,
    ResponseEndFrame,
    ResponseHeadFrame,
    body_chunk_slices,
    decode_body_chunk,
    decode_frame,
    encode_body_chunks,
    encode_frame,
)
from omnigent.runner.transports.ws_tunnel.registry import TunnelRegistry
from omnigent.runner.transports.ws_tunnel.serve import PendingRequestBody, _handle_tunnel_frame
from omnigent.runner.transports.ws_tunnel.transport import WSTunnelTransport
from omnigent.server.routes.runner_tunnel import _sender_loop

_RUNNER_ID = "runner-chunks-1"
# Just over two chunks, so a body splits into three messages.
_LARGE = 2 * BODY_CHUNK_MAX_BYTES + 12_345


def _echo_app() -> FastAPI:
    """A runner app that reports the body each request carried."""
    app = FastAPI()

    @app.put("/echo")
    async def echo(request: Request) -> JSONResponse:
        body = await request.body()
        return JSONResponse({"length": len(body), "sha256": hashlib.sha256(body).hexdigest()})

    return app


class _ServerSocket:
    """The server's end: what its sender loop writes goes to the runner, in order."""

    application_state = WebSocketState.CONNECTED
    client_state = WebSocketState.CONNECTED

    def __init__(self, to_runner: asyncio.Queue[str | bytes]) -> None:
        self._to_runner = to_runner

    async def send_text(self, data: str) -> None:
        await self._to_runner.put(data)

    async def send_bytes(self, data: bytes) -> None:
        await self._to_runner.put(data)


@dataclass
class _Tunnel:
    """A tunneled client plus what the runner saw, for assertions."""

    client: httpx.AsyncClient
    registry: TunnelRegistry
    received: list[str | bytes] = field(default_factory=list)
    pending_bodies: dict[str, PendingRequestBody] = field(default_factory=dict)
    dispatch_tasks: dict[str, asyncio.Task[None]] = field(default_factory=dict)


@contextlib.asynccontextmanager
async def _tunnel(*, runner_accepts_chunks: bool) -> AsyncIterator[_Tunnel]:
    """Connect a server registry to a runner whose hello does or doesn't accept chunks."""
    registry = TunnelRegistry()
    to_runner: asyncio.Queue[str | bytes] = asyncio.Queue()
    to_server: asyncio.Queue[str] = asyncio.Queue()
    server_ws = _ServerSocket(to_runner)
    hello = HelloFrame(
        runner_version="0.1.0-test",
        frame_protocol_version=1,
        capabilities=[CAP_REQUEST_BODY_CHUNKS] if runner_accepts_chunks else [],
    )
    session = registry.register(_RUNNER_ID, server_ws, hello)  # type: ignore[arg-type]
    client = httpx.AsyncClient(
        transport=WSTunnelTransport(registry, _RUNNER_ID), base_url="http://runner"
    )
    tunnel = _Tunnel(client=client, registry=registry)
    app = _echo_app()

    async def send_to_server(text: str) -> None:
        await to_server.put(text)

    async def runner_loop() -> None:
        while True:
            raw = await to_runner.get()
            tunnel.received.append(raw)
            await _handle_tunnel_frame(
                app,
                raw,
                send_to_server,
                tunnel.dispatch_tasks,
                {},
                # An older runner has no chunk handling at all.
                pending_bodies=tunnel.pending_bodies if runner_accepts_chunks else None,
            )

    async def server_receive_loop() -> None:
        while True:
            registry.route_response_frame(_RUNNER_ID, decode_frame(await to_server.get()))

    tasks = [
        asyncio.create_task(_sender_loop(server_ws, session)),  # type: ignore[arg-type]
        asyncio.create_task(runner_loop()),
        asyncio.create_task(server_receive_loop()),
    ]
    try:
        yield tunnel
    finally:
        await client.aclose()
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task


def _body(size: int, seed: int = 0) -> bytes:
    return bytes((index * 31 + seed) % 251 for index in range(size))


def _expected(body: bytes) -> dict[str, object]:
    return {"length": len(body), "sha256": hashlib.sha256(body).hexdigest()}


@pytest.mark.asyncio
async def test_a_large_body_follows_its_request_frame_as_chunks() -> None:
    """The request frame goes first, then the raw body in bounded binary messages."""
    body = _body(_LARGE)
    async with _tunnel(runner_accepts_chunks=True) as tunnel:
        response = await tunnel.client.put("/echo", content=body)

    assert response.json() == _expected(body)
    first, *rest = tunnel.received
    frame = decode_frame(first)  # type: ignore[arg-type]
    assert isinstance(frame, RequestFrame)
    assert (frame.encoding, frame.body, frame.body_length) == (
        CHUNKED_BODY_ENCODING,
        None,
        len(body),
    )
    assert len(rest) == 3 and all(isinstance(message, bytes) for message in rest)
    chunks = [decode_body_chunk(message) for message in rest]  # type: ignore[arg-type]
    assert all(chunk is not None and chunk.request_id == frame.id for chunk in chunks)
    assert [chunk.last for chunk in chunks if chunk] == [False, False, True]
    assert max(len(message) for message in rest) <= BODY_CHUNK_MAX_BYTES + 64
    assert tunnel.pending_bodies == {}


@pytest.mark.asyncio
async def test_two_concurrent_large_bodies_both_arrive_intact() -> None:
    """Concurrent large requests on one tunnel each get exactly their own bytes."""
    bodies = [_body(_LARGE, seed=1), _body(_LARGE + 777, seed=2)]
    async with _tunnel(runner_accepts_chunks=True) as tunnel:
        responses = await asyncio.gather(
            *(tunnel.client.put("/echo", content=body) for body in bodies)
        )
    assert [response.json() for response in responses] == [_expected(body) for body in bodies]
    assert tunnel.pending_bodies == {}


@pytest.mark.asyncio
async def test_a_runner_without_the_capability_gets_the_body_inside_the_frame() -> None:
    """A new server sends an older runner today's single JSON request frame."""
    body = b'{"content": "' + b"x" * _LARGE + b'"}'
    async with _tunnel(runner_accepts_chunks=False) as tunnel:
        response = await tunnel.client.put(
            "/echo", content=body, headers={"content-type": "application/json"}
        )
    assert response.json() == _expected(body)
    assert len(tunnel.received) == 1 and isinstance(tunnel.received[0], str)
    frame = decode_frame(tunnel.received[0])
    assert isinstance(frame, RequestFrame)
    assert (frame.encoding, frame.body_length) == ("utf-8", None)


@pytest.mark.asyncio
async def test_a_small_body_still_rides_inside_the_frame() -> None:
    body = b'{"content": "hello"}'
    async with _tunnel(runner_accepts_chunks=True) as tunnel:
        response = await tunnel.client.put(
            "/echo", content=body, headers={"content-type": "application/json"}
        )
    assert response.json() == _expected(body)
    assert len(tunnel.received) == 1 and isinstance(tunnel.received[0], str)


@pytest.mark.asyncio
async def test_closing_a_request_before_it_is_written_drops_its_queued_chunks() -> None:
    """An abandoned upload's chunks leave the queue unsent, as its frame does."""
    registry = TunnelRegistry()
    hello = HelloFrame(
        runner_version="0.1.0-test",
        frame_protocol_version=1,
        capabilities=[CAP_REQUEST_BODY_CHUNKS],
    )
    session = registry.register(_RUNNER_ID, _ServerSocket(asyncio.Queue()), hello)  # type: ignore[arg-type]
    request_id = "a" * 32
    state = registry.open_request(_RUNNER_ID, request_id, cancel_on_abandon=True)
    chunks = body_chunk_slices(request_id, _body(_LARGE))
    frame = encode_frame(
        RequestFrame(
            id=request_id,
            method="PUT",
            path="/echo",
            encoding=CHUNKED_BODY_ENCODING,
            body_length=_LARGE,
        )
    )
    await registry.send_request(session, frame, chunks, request_id=request_id)

    queued = [session.outbound_queue.get_nowait() for _ in range(session.outbound_queue.qsize())]
    assert [item.data for item in queued if item] == [frame, *chunks]

    registry.close_request(_RUNNER_ID, request_id, session=session)
    assert all(item is not None and not item.data for item in queued)
    assert state.body_frames == []


async def _ignore(_text: str) -> None:
    return None


@pytest.mark.asyncio
async def test_the_runner_routes_interleaved_chunks_to_their_own_requests() -> None:
    """Chunks of two requests can interleave on the socket; each request gets its own."""
    app = _echo_app()
    sent: list[str] = []

    async def capture(text: str) -> None:
        sent.append(text)

    dispatch_tasks: dict[str, asyncio.Task[None]] = {}
    pending: dict[str, PendingRequestBody] = {}
    bodies = {"a" * 32: _body(_LARGE, seed=3), "b" * 32: _body(_LARGE, seed=4)}
    chunks = {
        request_id: encode_body_chunks(request_id, body) for request_id, body in bodies.items()
    }
    for request_id, body in bodies.items():
        frame = RequestFrame(
            id=request_id,
            method="PUT",
            path="/echo",
            encoding=CHUNKED_BODY_ENCODING,
            body_length=len(body),
        )
        await _handle_tunnel_frame(
            app, encode_frame(frame), capture, dispatch_tasks, {}, pending_bodies=pending
        )
    for index in range(3):
        for request_id in bodies:
            await _handle_tunnel_frame(
                app, chunks[request_id][index], capture, dispatch_tasks, {}, pending_bodies=pending
            )
    await asyncio.gather(*dispatch_tasks.values())

    bodies_by_id = {}
    for text in sent:
        frame = decode_frame(text)
        if isinstance(frame, ResponseBodyFrame):
            bodies_by_id[frame.id] = json.loads(frame.body)
    assert bodies_by_id == {request_id: _expected(body) for request_id, body in bodies.items()}
    assert pending == {}


@pytest.mark.asyncio
async def test_a_cancel_mid_upload_drops_the_runners_partial_body() -> None:
    app = _echo_app()
    dispatch_tasks: dict[str, asyncio.Task[None]] = {}
    pending: dict[str, PendingRequestBody] = {}
    request_id = "c" * 32
    chunks = encode_body_chunks(request_id, _body(_LARGE))
    frame = RequestFrame(
        id=request_id,
        method="PUT",
        path="/echo",
        encoding=CHUNKED_BODY_ENCODING,
        body_length=_LARGE,
    )
    await _handle_tunnel_frame(
        app, encode_frame(frame), _ignore, dispatch_tasks, {}, pending_bodies=pending
    )
    await _handle_tunnel_frame(app, chunks[0], _ignore, dispatch_tasks, {}, pending_bodies=pending)
    assert set(pending) == {request_id}

    cancel = encode_frame(RequestCancelFrame(id=request_id, reason="client_disconnected"))
    await _handle_tunnel_frame(app, cancel, _ignore, dispatch_tasks, {}, pending_bodies=pending)
    # Chunks still in flight after the cancel are dropped, and nothing is dispatched.
    for chunk in chunks[1:]:
        await _handle_tunnel_frame(app, chunk, _ignore, dispatch_tasks, {}, pending_bodies=pending)
    assert pending == {}
    assert dispatch_tasks == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("delta", [-1, 1], ids=["short", "long"])
async def test_a_body_that_does_not_match_its_announced_length_gets_a_400(delta: int) -> None:
    """A mismatch answers the request at once instead of leaving it waiting."""
    app = _echo_app()
    sent: list[str] = []

    async def capture(text: str) -> None:
        sent.append(text)

    dispatch_tasks: dict[str, asyncio.Task[None]] = {}
    pending: dict[str, PendingRequestBody] = {}
    request_id = "d" * 32
    body = _body(1000)
    frame = RequestFrame(
        id=request_id,
        method="PUT",
        path="/echo",
        encoding=CHUNKED_BODY_ENCODING,
        body_length=len(body) - delta,
    )
    await _handle_tunnel_frame(
        app, encode_frame(frame), capture, dispatch_tasks, {}, pending_bodies=pending
    )
    for chunk in encode_body_chunks(request_id, body):
        await _handle_tunnel_frame(app, chunk, capture, dispatch_tasks, {}, pending_bodies=pending)

    frames = [decode_frame(text) for text in sent]
    assert isinstance(frames[0], ResponseHeadFrame) and frames[0].status == 400
    assert isinstance(frames[1], ResponseBodyFrame)
    assert "length mismatch" in json.loads(frames[1].body)["error"]["message"]
    assert isinstance(frames[2], ResponseEndFrame)
    assert pending == {} and dispatch_tasks == {}


@pytest.mark.asyncio
async def test_a_runner_handles_a_text_frame_sent_as_binary_as_before() -> None:
    """Binary messages that aren't body chunks still decode as a JSON frame."""
    app = _echo_app()
    sent: list[str] = []

    async def capture(text: str) -> None:
        sent.append(text)

    dispatch_tasks: dict[str, asyncio.Task[None]] = {}
    frame = RequestFrame(id="e" * 32, method="PUT", path="/echo", body="hi", encoding="utf-8")
    await _handle_tunnel_frame(
        app, encode_frame(frame).encode(), capture, dispatch_tasks, {}, pending_bodies={}
    )
    await asyncio.gather(*dispatch_tasks.values())
    body = next(decode_frame(text) for text in sent if '"response.body"' in text)
    assert isinstance(body, ResponseBodyFrame)
    assert json.loads(body.body) == _expected(b"hi")
