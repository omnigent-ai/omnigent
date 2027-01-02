"""uvicorn's WebSocket protocol, with cheaper compression for terminals and tunnels.

Browsers always offer permessage-deflate, and uvicorn answers every WebSocket
with zlib's default level. A terminal attach socket carries the pane's output to
each viewer separately, so the server compresses every viewer's copy on its event
loop. zlib level 1 takes a fraction of that CPU, for somewhat larger frames.

Runners and hosts also offer permessage-deflate when they dial their tunnel, so the
server compressed each whole message it sends down a tunnel inside ``send_text``,
on its event loop, at about 30–40 ms per MB. A large file save or an image attached
to a chat message is a single tunnel message of several to tens of MB, which stopped
every other request and socket for up to seconds. On the tunnel routes a message
larger than :data:`TUNNEL_DEFLATE_MAX_MESSAGE_BYTES` goes out uncompressed (RSV1
clear), which RFC 7692 allows on a connection that negotiated compression. Every
runner and host websockets release (10.4 and later) passes such a message through
without touching its inflate window. Smaller messages, nearly all of the tunnel's
traffic, stay compressed, and so does everything runners and hosts send the server.

Every other route keeps uvicorn's negotiation unchanged.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Final

from uvicorn.protocols.websockets.websockets_impl import WebSocketProtocol
from websockets import frames
from websockets.datastructures import Headers
from websockets.extensions.base import Extension, ServerExtensionFactory
from websockets.extensions.permessage_deflate import (
    PerMessageDeflate,
    ServerPerMessageDeflateFactory,
)
from websockets.typing import ExtensionParameter

TERMINAL_ATTACH_DEFLATE_LEVEL: Final[int] = 1
_TERMINAL_ATTACH_PATH: Final = re.compile(r"/v1/sessions/[^/]+/resources/terminals/[^/]+/attach$")
_TERMINAL_ATTACH_EXTENSIONS: Final[Sequence[ServerExtensionFactory]] = (
    ServerPerMessageDeflateFactory(compress_settings={"level": TERMINAL_ATTACH_DEFLATE_LEVEL}),
)


# Compressing this much at zlib's default level costs the loop about 2–3 ms.
TUNNEL_DEFLATE_MAX_MESSAGE_BYTES: Final[int] = 64 * 1024
_TUNNEL_PATH: Final = re.compile(r"/v1/(?:runners|hosts)/[^/]+/tunnel$")


class _LargeMessagesUncompressedDeflate(PerMessageDeflate):
    """permessage-deflate that sends messages above a size uncompressed."""

    def __init__(self, base: PerMessageDeflate, max_compressed_bytes: int) -> None:
        super().__init__(
            base.remote_no_context_takeover,
            base.local_no_context_takeover,
            base.remote_max_window_bits,
            base.local_max_window_bits,
            base.compress_settings,
        )
        self._max_compressed_bytes = max_compressed_bytes
        # Whether the message being sent went out uncompressed, so its continuation
        # frames do too.
        self._sending_uncompressed = False

    def encode(self, frame: frames.Frame) -> frames.Frame:
        """Compress *frame* unless it belongs to a message too large to compress on the loop.

        :param frame: An outgoing frame.
        :returns: The frame to write: compressed with RSV1 set on a message's first
            frame, or *frame* unchanged for control frames and large messages.
        """
        if frame.opcode in frames.CTRL_OPCODES:
            return frame
        if frame.opcode is not frames.OP_CONT:
            self._sending_uncompressed = len(frame.data) > self._max_compressed_bytes
        if self._sending_uncompressed:
            # The encoder never sees this message, and the peer's decoder skips a
            # message without RSV1, so both keep the same LZ77 window.
            return frame
        return super().encode(frame)


class _TunnelDeflateFactory(ServerPerMessageDeflateFactory):
    """uvicorn's permessage-deflate negotiation, sending large messages uncompressed."""

    def process_request_params(
        self,
        params: Sequence[ExtensionParameter],
        accepted_extensions: Sequence[Extension],
    ) -> tuple[list[ExtensionParameter], PerMessageDeflate]:
        """Negotiate as uvicorn does, then cap the size of the messages it compresses.

        :param params: The client's offered permessage-deflate parameters.
        :param accepted_extensions: Extensions already accepted for this handshake.
        :returns: The response parameters and the connection's extension.
        """
        response, extension = super().process_request_params(params, accepted_extensions)
        return response, _LargeMessagesUncompressedDeflate(
            extension, TUNNEL_DEFLATE_MAX_MESSAGE_BYTES
        )


_TUNNEL_EXTENSIONS: Final[Sequence[ServerExtensionFactory]] = (_TunnelDeflateFactory(),)


class OmnigentWebSocketProtocol(WebSocketProtocol):
    """Compress terminal output at level 1 and send large tunnel messages raw; else as uvicorn."""

    def process_extensions(  # type: ignore[override]
        self,
        headers: Headers,
        available_extensions: Sequence[ServerExtensionFactory] | None,
    ) -> tuple[str | None, list[Extension]]:
        """Negotiate extensions for this handshake, after uvicorn has built its scope.

        :param headers: The client's handshake request headers.
        :param available_extensions: What the server offers; empty when the launcher
            turned compression off, which then stays off for terminals and tunnels too.
        :returns: The response's extensions header and the accepted extensions.
        """
        path = (getattr(self, "scope", None) or {}).get("path", "")
        if available_extensions and _TERMINAL_ATTACH_PATH.search(path):
            available_extensions = _TERMINAL_ATTACH_EXTENSIONS
        elif available_extensions and _TUNNEL_PATH.search(path):
            available_extensions = _TUNNEL_EXTENSIONS
        return WebSocketProtocol.process_extensions(headers, available_extensions)
