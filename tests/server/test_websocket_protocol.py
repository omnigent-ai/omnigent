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
    assert [extension.compress_settings for extension in extensions] == [
        {"level": TERMINAL_ATTACH_DEFLATE_LEVEL}
    ]


@pytest.mark.parametrize(
    "path",
    [
        "/v1/sessions/updates",
        "/v1/runners/runner_1/tunnel",
        "/v1/hosts/host_1/tunnel",
        "/v1/dictation/stream",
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
