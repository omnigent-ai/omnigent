"""Runner and host tunnel clients: large messages go out uncompressed, small ones deflated."""

from __future__ import annotations

import base64
import os

import websockets.asyncio.client
import websockets.asyncio.server
from websockets import frames
from websockets.extensions.permessage_deflate import (
    PerMessageDeflate,
    ServerPerMessageDeflateFactory,
)

from omnigent.util.tunnel_deflate import (
    TUNNEL_CLIENT_DEFLATE_MAX_MESSAGE_BYTES,
    LargeMessagesUncompressedDeflate,
    tunnel_client_extensions,
)


def _negotiate() -> tuple[PerMessageDeflate, PerMessageDeflate]:
    """Run the tunnel client's offer through websockets' default server negotiation."""
    [client_factory] = tunnel_client_extensions()
    offered = client_factory.get_request_params()
    response_params, server = ServerPerMessageDeflateFactory().process_request_params(offered, [])
    client = client_factory.process_response_params(response_params, [])
    assert isinstance(client, PerMessageDeflate)
    assert isinstance(server, PerMessageDeflate)
    return client, server


def _envelope(raw: bytes) -> bytes:
    """A Files-panel read reply: the file as base64 in a JSON envelope."""
    content = base64.b64encode(raw).decode()
    return (
        f'{{"type":"response.body","body":{{"encoding":"base64","content":"{content}"}}}}'.encode()
    )


def _event(seq: int) -> bytes:
    """A small, compressible tunnel message, like a streamed event."""
    return (
        f'{{"type":"event","seq":{seq},"data":{{"delta":"the quick brown fox {seq}"}}}}'.encode()
    )


def test_large_messages_go_out_raw_and_small_ones_compressed() -> None:
    client, server = _negotiate()
    assert isinstance(client, LargeMessagesUncompressedDeflate)

    large_binary = _envelope(os.urandom(3 << 20))
    large_text = (b'{"line": "def handler(request): return request.body"}\n' * 4096)[
        : TUNNEL_CLIENT_DEFLATE_MAX_MESSAGE_BYTES + 1
    ]
    # Interleave so each small message's back-references span the large ones.
    payloads = [_event(1), large_binary, _event(2), large_text, _event(3), _event(4) * 200]
    for payload in payloads:
        frame = client.encode(frames.Frame(frames.OP_TEXT, payload))
        if len(payload) > TUNNEL_CLIENT_DEFLATE_MAX_MESSAGE_BYTES:
            assert not frame.rsv1
            assert bytes(frame.data) == payload
        else:
            assert frame.rsv1
            if len(payload) > 1024:
                assert len(frame.data) < len(payload) // 4
        assert bytes(server.decode(frame, max_size=None).data) == payload


def test_message_at_the_cap_is_still_compressed() -> None:
    client, server = _negotiate()
    payload = (_event(5) * 2000)[:TUNNEL_CLIENT_DEFLATE_MAX_MESSAGE_BYTES]
    frame = client.encode(frames.Frame(frames.OP_TEXT, payload))
    assert frame.rsv1
    assert bytes(server.decode(frame, max_size=None).data) == payload


def test_continuation_frames_follow_their_message() -> None:
    client, server = _negotiate()
    first = os.urandom(TUNNEL_CLIENT_DEFLATE_MAX_MESSAGE_BYTES + 1)
    raw_start = client.encode(frames.Frame(frames.OP_BINARY, first, fin=False))
    raw_end = client.encode(frames.Frame(frames.OP_CONT, b"tail", fin=True))
    assert not raw_start.rsv1 and not raw_end.rsv1
    assert bytes(raw_end.data) == b"tail"
    small = client.encode(frames.Frame(frames.OP_TEXT, _event(6), fin=False))
    small_end = client.encode(frames.Frame(frames.OP_CONT, _event(7), fin=True))
    assert small.rsv1

    def receive(*parts: frames.Frame) -> bytes:
        return b"".join(bytes(server.decode(part, max_size=None).data) for part in parts)

    assert receive(raw_start, raw_end) == first + b"tail"
    assert receive(small, small_end) == _event(6) + _event(7)


async def test_live_connection_negotiates_deflate_and_delivers_every_message() -> None:
    """Against websockets' default server, as the server's uvicorn protocol uses."""
    received: list[str] = []

    async def handler(ws: websockets.asyncio.server.ServerConnection) -> None:
        async for message in ws:
            assert isinstance(message, str)
            received.append(message)
            await ws.send("ack")

    payloads = [
        _event(1).decode(),
        _envelope(os.urandom(2 << 20)).decode(),
        _event(2).decode(),
        _envelope(os.urandom(1000)).decode(),
        _event(3).decode(),
    ]
    async with websockets.asyncio.server.serve(handler, "127.0.0.1", 0, max_size=None) as srv:
        port = next(iter(srv.sockets)).getsockname()[1]
        async with websockets.asyncio.client.connect(
            f"ws://127.0.0.1:{port}", extensions=tunnel_client_extensions(), max_size=None
        ) as ws:
            [extension] = ws.protocol.extensions
            assert isinstance(extension, LargeMessagesUncompressedDeflate)
            for payload in payloads:
                await ws.send(payload)
                assert await ws.recv() == "ack"
    assert received == payloads
