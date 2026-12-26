"""The server's uvicorn WebSocket protocol: large tunnel messages go out uncompressed."""

from __future__ import annotations

import os

import pytest
import uvicorn
from uvicorn.server import ServerState
from websockets import frames
from websockets.datastructures import Headers
from websockets.extensions.permessage_deflate import (
    ClientPerMessageDeflateFactory,
    PerMessageDeflate,
)
from websockets.headers import parse_extension

from omnigent.server.websocket_protocol import (
    TUNNEL_DEFLATE_MAX_MESSAGE_BYTES,
    OmnigentWebSocketProtocol,
)
from omnigent.util.tunnel_limits import uvicorn_tunnel_kwargs

# What the runner's and host's ``websockets.connect`` sends by default.
_CLIENT_FACTORY = ClientPerMessageDeflateFactory(compress_settings={"memLevel": 5})
_CLIENT_OFFER = Headers({"Sec-WebSocket-Extensions": "permessage-deflate; client_max_window_bits"})


async def _app(scope: object, receive: object, send: object) -> None:
    """Never called: these tests stop at the handshake's extension negotiation."""


def _negotiate(path: str, *, deflate: bool = True) -> tuple[str | None, list[PerMessageDeflate]]:
    """Negotiate a tunnel client's offer on *path* with the launchers' uvicorn settings."""
    config = uvicorn.Config(_app, ws_per_message_deflate=deflate, **uvicorn_tunnel_kwargs())
    config.load()
    assert config.ws_protocol_class is OmnigentWebSocketProtocol
    protocol = config.ws_protocol_class(config=config, server_state=ServerState(), app_state={})
    protocol.scope = {"path": path}  # type: ignore[typeddict-item]
    header, extensions = protocol.process_extensions(_CLIENT_OFFER, protocol.available_extensions)
    assert all(isinstance(extension, PerMessageDeflate) for extension in extensions)
    return header, extensions  # type: ignore[return-value]


def _client_side(header: str) -> PerMessageDeflate:
    """The runner's matching extension for the server's response *header*."""
    [(_, params)] = parse_extension(header)
    return _CLIENT_FACTORY.process_response_params(params, [])


def _send(server: PerMessageDeflate, payload: bytes) -> frames.Frame:
    return server.encode(frames.Frame(frames.OP_TEXT, payload))


def _receive(client: PerMessageDeflate, frame: frames.Frame) -> bytes:
    return bytes(client.decode(frame, max_size=None).data)


def _text(size: int, seed: int) -> bytes:
    """Compressible JSON-ish text, like a tunnel ``RequestFrame`` carrying source code."""
    line = f'{{"seq": {seed}, "line": "def handler_{seed}(request): return request.body"}}\n'
    return (line.encode() * (size // len(line) + 1))[:size]


@pytest.mark.parametrize(
    "path",
    [
        "/v1/runners/runner_1/tunnel",
        "/v1/hosts/host_1/tunnel",
        # Behind a base path, uvicorn's scope path keeps the prefix.
        "/absproxy/8080/v1/runners/runner_1/tunnel",
    ],
)
async def test_tunnels_send_large_messages_raw_and_small_ones_compressed(path: str) -> None:
    header, [server] = _negotiate(path)
    assert header is not None and header.startswith("permessage-deflate")
    client = _client_side(header)

    small = _text(4096, 1)
    large_text = _text(TUNNEL_DEFLATE_MAX_MESSAGE_BYTES + 1, 2)
    large_binary = os.urandom(3 << 20)
    # Interleave so each small message's back-references span the large ones.
    for payload in (small, large_text, small, large_binary, _text(8192, 3), large_text, small):
        frame = _send(server, payload)
        if len(payload) > TUNNEL_DEFLATE_MAX_MESSAGE_BYTES:
            assert not frame.rsv1
            assert bytes(frame.data) == payload
        else:
            assert frame.rsv1
            assert len(frame.data) < len(payload) // 4
        assert _receive(client, frame) == payload


async def test_message_at_the_cap_is_still_compressed() -> None:
    header, [server] = _negotiate("/v1/runners/runner_1/tunnel")
    assert header is not None
    payload = _text(TUNNEL_DEFLATE_MAX_MESSAGE_BYTES, 4)
    frame = _send(server, payload)
    assert frame.rsv1
    assert _receive(_client_side(header), frame) == payload


async def test_continuation_frames_follow_their_message() -> None:
    header, [server] = _negotiate("/v1/hosts/host_1/tunnel")
    assert header is not None
    client = _client_side(header)
    large = _text(TUNNEL_DEFLATE_MAX_MESSAGE_BYTES + 10, 5)
    first = server.encode(frames.Frame(frames.OP_TEXT, large, fin=False))
    rest = server.encode(frames.Frame(frames.OP_CONT, b"tail", fin=True))
    assert (first.rsv1, rest.rsv1) == (False, False)
    assert bytes(first.data) + bytes(rest.data) == large + b"tail"
    # A small fragmented message after it is compressed across both of its frames.
    head = server.encode(frames.Frame(frames.OP_TEXT, b"x" * 100, fin=False))
    tail = server.encode(frames.Frame(frames.OP_CONT, b"y" * 100, fin=True))
    assert head.rsv1 and not tail.rsv1
    assert _receive(client, first) == large
    assert _receive(client, rest) == b"tail"
    assert _receive(client, head) + _receive(client, tail) == b"x" * 100 + b"y" * 100


async def test_control_frames_pass_through() -> None:
    _, [server] = _negotiate("/v1/runners/runner_1/tunnel")
    ping = frames.Frame(frames.OP_PING, b"x" * 100)
    assert server.encode(ping) is ping


@pytest.mark.parametrize(
    "path",
    [
        "/v1/sessions/updates",
        "/v1/sessions/conv_abc/resources/terminals/terminal_bash_s1/attach",
        "/v1/runners/runner_1/tunnel/extra",
    ],
)
async def test_other_routes_compress_every_message(path: str) -> None:
    header, [server] = _negotiate(path)
    assert header is not None
    payload = _text(TUNNEL_DEFLATE_MAX_MESSAGE_BYTES * 4, 6)
    frame = _send(server, payload)
    assert frame.rsv1
    assert _receive(_client_side(header), frame) == payload


async def test_compression_turned_off_stays_off_for_tunnels() -> None:
    assert _negotiate("/v1/runners/runner_1/tunnel", deflate=False) == (None, [])
