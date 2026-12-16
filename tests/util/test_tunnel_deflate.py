"""Runner and host tunnel clients: large incompressible messages go out raw, the rest deflated."""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path

import websockets.asyncio.client
import websockets.asyncio.server
from websockets import frames
from websockets.extensions.permessage_deflate import (
    PerMessageDeflate,
    ServerPerMessageDeflateFactory,
)

from omnigent.util.tunnel_deflate import (
    TUNNEL_CLIENT_DEFLATE_PROBE_MIN_BYTES,
    IncompressibleMessagesRawDeflate,
    looks_incompressible,
    tunnel_client_extensions,
)

_REPO = Path(__file__).resolve().parents[2]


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


def _source_text(size: int) -> bytes:
    """*size* bytes of this repo's Python source, as a text file read returns it."""
    parts: list[bytes] = []
    total = 0
    for path in sorted((_REPO / "omnigent").rglob("*.py")):
        parts.append(path.read_bytes())
        total += len(parts[-1])
        if total >= size:
            break
    content = b"".join(parts)[:size].decode(errors="replace")
    return json.dumps({"encoding": "utf-8", "content": content}).encode()


def _history(items: int) -> bytes:
    """A conversation-history-shaped JSON payload of tool calls and their outputs."""
    rows = [
        {
            "type": "function_call_output",
            "call_id": f"call_{i:06d}",
            "output": f"line {i}: def handler_{i}(request):\n    return request.body\n" * 8,
        }
        for i in range(items)
    ]
    return json.dumps({"input": rows}).encode()


def test_large_binary_goes_out_raw_and_text_stays_compressed() -> None:
    client, server = _negotiate()
    assert isinstance(client, IncompressibleMessagesRawDeflate)

    large_binary = _envelope(os.urandom(3 << 20))
    large_source = _source_text(2 << 20)
    large_history = _history(5000)
    assert len(large_source) > TUNNEL_CLIENT_DEFLATE_PROBE_MIN_BYTES
    assert len(large_history) > TUNNEL_CLIENT_DEFLATE_PROBE_MIN_BYTES
    # Interleave so each compressed message's back-references span the raw one.
    sends = [
        (_event(1), True),
        (large_binary, False),
        (_event(2), True),
        (large_source, True),
        (large_binary, False),
        (large_history, True),
        (_event(3) * 200, True),
    ]
    for payload, compressed in sends:
        frame = client.encode(frames.Frame(frames.OP_TEXT, payload))
        if compressed:
            assert frame.rsv1
            if len(payload) > 1024:
                assert len(frame.data) < len(payload) // 2
        else:
            assert not frame.rsv1
            assert bytes(frame.data) == payload
        assert bytes(server.decode(frame, max_size=None).data) == payload


def test_probe_judges_only_large_messages() -> None:
    # Incompressible but small: always compressed, as before.
    assert not looks_incompressible(os.urandom(TUNNEL_CLIENT_DEFLATE_PROBE_MIN_BYTES))
    assert looks_incompressible(os.urandom(TUNNEL_CLIENT_DEFLATE_PROBE_MIN_BYTES + 1))
    # A download chunk: 64 KiB of binary as base64 in a frame is just over the minimum.
    assert looks_incompressible(_envelope(os.urandom(64 * 1024)))
    assert not looks_incompressible(_source_text(TUNNEL_CLIENT_DEFLATE_PROBE_MIN_BYTES * 4))


def test_small_incompressible_message_is_still_compressed() -> None:
    client, server = _negotiate()
    payload = os.urandom(TUNNEL_CLIENT_DEFLATE_PROBE_MIN_BYTES)
    frame = client.encode(frames.Frame(frames.OP_BINARY, payload))
    assert frame.rsv1
    assert bytes(server.decode(frame, max_size=None).data) == payload


def test_continuation_frames_follow_their_message() -> None:
    client, server = _negotiate()
    first = os.urandom(TUNNEL_CLIENT_DEFLATE_PROBE_MIN_BYTES + 1)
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
            assert isinstance(extension, IncompressibleMessagesRawDeflate)
            for payload in payloads:
                await ws.send(payload)
                assert await ws.recv() == "ack"
    assert received == payloads
