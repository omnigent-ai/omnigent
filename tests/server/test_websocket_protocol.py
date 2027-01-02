"""The server's uvicorn WebSocket protocol: terminal attach compression level by route."""

from __future__ import annotations

import pytest
import uvicorn
from uvicorn.server import ServerState
from websockets.datastructures import Headers
from websockets.extensions.permessage_deflate import PerMessageDeflate

from omnigent.server.websocket_protocol import (
    TERMINAL_ATTACH_DEFLATE_LEVEL,
    OmnigentWebSocketProtocol,
)
from omnigent.util.tunnel_limits import uvicorn_tunnel_kwargs

# What browsers send when they open a WebSocket.
_BROWSER_OFFER = Headers(
    {"Sec-WebSocket-Extensions": "permessage-deflate; client_max_window_bits"}
)


async def _app(scope: object, receive: object, send: object) -> None:
    """Never called: these tests stop at the handshake's extension negotiation."""


async def _negotiate(
    path: str, *, deflate: bool = True
) -> tuple[str | None, list[PerMessageDeflate]]:
    """Negotiate a browser's offer on *path* with the launchers' uvicorn settings."""
    config = uvicorn.Config(_app, ws_per_message_deflate=deflate, **uvicorn_tunnel_kwargs())
    config.load()
    assert config.ws_protocol_class is OmnigentWebSocketProtocol
    protocol = config.ws_protocol_class(config=config, server_state=ServerState(), app_state={})
    protocol.scope = {"path": path}  # type: ignore[typeddict-item]
    header, extensions = protocol.process_extensions(_BROWSER_OFFER, protocol.available_extensions)
    assert all(isinstance(extension, PerMessageDeflate) for extension in extensions)
    return header, extensions  # type: ignore[return-value]


@pytest.mark.parametrize(
    "path",
    [
        "/v1/sessions/conv_abc/resources/terminals/terminal_bash_s1/attach",
        # Behind a base path, uvicorn's scope path keeps the prefix.
        "/absproxy/8080/v1/sessions/conv_abc/resources/terminals/terminal_bash_s1/attach",
    ],
)
async def test_terminal_attach_compresses_at_level_one(path: str) -> None:
    header, extensions = await _negotiate(path)
    assert header == "permessage-deflate"
    assert [extension.compress_settings for extension in extensions] == [{"level": 1}]
    assert TERMINAL_ATTACH_DEFLATE_LEVEL == 1


@pytest.mark.parametrize(
    "path",
    [
        "/v1/runners/runner_1/tunnel",
        "/v1/sessions/conv_abc/resources/chrome_browser/attach",
        "/v1/sessions/conv_abc/resources/terminals/terminal_bash_s1/attach/extra",
    ],
)
async def test_other_routes_keep_uvicorn_default_compression(path: str) -> None:
    header, extensions = await _negotiate(path)
    assert header == "permessage-deflate"
    assert [extension.compress_settings for extension in extensions] == [{}]


async def test_compression_turned_off_stays_off_for_terminals() -> None:
    header, extensions = await _negotiate(
        "/v1/sessions/conv_abc/resources/terminals/terminal_bash_s1/attach", deflate=False
    )
    assert (header, extensions) == (None, [])


@pytest.mark.parametrize(
    ("path", "offered"),
    [
        ("/v1/sessions/conv_abc/resources/terminals/terminal_bash_s1/attach", True),
        ("/v1/runners/runner_1/tunnel", False),
        ("/v1/sessions/conv_abc/resources/chrome_browser/attach", False),
    ],
)
async def test_only_terminal_attach_sockets_offer_the_reset_hook(
    monkeypatch: pytest.MonkeyPatch, path: str, offered: bool
) -> None:
    """Terminal attach scopes carry the reset hook; it aborts that socket's transport."""
    from uvicorn.protocols.websockets.websockets_impl import WebSocketProtocol

    from omnigent.server.websocket_protocol import TRANSPORT_ABORT_EXTENSION

    seen: list[dict[str, object]] = []

    async def run_app(self: WebSocketProtocol) -> None:
        seen.append(dict(self.scope["extensions"]))  # type: ignore[arg-type]

    monkeypatch.setattr(WebSocketProtocol, "run_asgi", run_app)
    config = uvicorn.Config(_app, **uvicorn_tunnel_kwargs())
    config.load()
    protocol = config.ws_protocol_class(config=config, server_state=ServerState(), app_state={})
    protocol.scope = {"path": path, "extensions": {"websocket.http.response": {}}}  # type: ignore[typeddict-item]

    class _Transport:
        aborted = False

        def is_closing(self) -> bool:
            return self.aborted

        def abort(self) -> None:
            self.aborted = True

        def get_extra_info(self, name: str, default: object = None) -> object:
            return default

    transport = _Transport()
    protocol.transport = transport  # type: ignore[assignment]
    await protocol.run_asgi()

    assert (TRANSPORT_ABORT_EXTENSION in seen[0]) is offered
    if offered:
        seen[0][TRANSPORT_ABORT_EXTENSION]["abort"]()  # type: ignore[index]
        assert transport.aborted


async def test_the_reset_hook_closes_a_tcp_viewer_with_a_reset() -> None:
    """On TCP the hook sets a zero linger before aborting, so close() drops unsent output."""
    import socket
    import struct
    import sys

    # Windows declares struct linger's fields as u_short; elsewhere they are int.
    linger_format = "HH" if sys.platform == "win32" else "ii"
    config = uvicorn.Config(_app, **uvicorn_tunnel_kwargs())
    config.load()
    protocol = config.ws_protocol_class(config=config, server_state=ServerState(), app_state={})
    listener = socket.create_server(("127.0.0.1", 0))
    client = socket.create_connection(listener.getsockname())
    server_side, _ = listener.accept()
    lingers: list[tuple[int, int]] = []

    class _Transport:
        aborted = False

        def is_closing(self) -> bool:
            return self.aborted

        def abort(self) -> None:
            lingers.append(
                struct.unpack(
                    linger_format,
                    server_side.getsockopt(
                        socket.SOL_SOCKET,
                        socket.SO_LINGER,
                        struct.calcsize(linger_format),
                    ),
                )
            )
            self.aborted = True

        def get_extra_info(self, name: str, default: object = None) -> object:
            return server_side if name == "socket" else default

    try:
        protocol.transport = _Transport()  # type: ignore[assignment]
        protocol._abort_transport()
    finally:
        for sock in (server_side, client, listener):
            sock.close()

    assert lingers == [(1, 0)]
