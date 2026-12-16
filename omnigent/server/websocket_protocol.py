"""uvicorn's WebSocket protocol, with cheaper compression for terminal output.

Browsers always offer permessage-deflate, and uvicorn answers every WebSocket
with zlib's default level. A terminal attach socket carries the pane's output to
each viewer separately, so the server compresses every viewer's copy on its event
loop. zlib level 1 takes a fraction of that CPU, for somewhat larger frames. Every
other route keeps uvicorn's negotiation unchanged.

Terminal attach sockets also get an ASGI scope extension,
:data:`TRANSPORT_ABORT_EXTENSION`, that lets the route drop a viewer's connection
together with the output already buffered for it (see ``terminal_attach``).
"""

from __future__ import annotations

import contextlib
import re
import socket
import struct
import sys
from collections.abc import Sequence
from typing import Final

from uvicorn.protocols.websockets.websockets_impl import WebSocketProtocol
from websockets.datastructures import Headers
from websockets.extensions.base import Extension, ServerExtensionFactory
from websockets.extensions.permessage_deflate import ServerPerMessageDeflateFactory

TERMINAL_ATTACH_DEFLATE_LEVEL: Final[int] = 1
_TERMINAL_ATTACH_PATH: Final = re.compile(r"/v1/sessions/[^/]+/resources/terminals/[^/]+/attach$")
_TERMINAL_ATTACH_EXTENSIONS: Final[Sequence[ServerExtensionFactory]] = (
    ServerPerMessageDeflateFactory(compress_settings={"level": TERMINAL_ATTACH_DEFLATE_LEVEL}),
)


# ASGI scope extension on terminal attach sockets: ``{"abort": callable}``. Calling it
# resets the connection at once, discarding output still buffered for the viewer,
# where a close frame would queue behind all of it.
TRANSPORT_ABORT_EXTENSION: Final[str] = "omnigent.websocket.abort"
# ``struct linger {l_onoff=1, l_linger=0}``: close() sends a reset and drops unsent data.
# Windows declares its fields as u_short.
_RESET_ON_CLOSE: Final[bytes] = struct.pack("HH" if sys.platform == "win32" else "ii", 1, 0)


class OmnigentWebSocketProtocol(WebSocketProtocol):
    """Compress terminal attach output at zlib level 1; leave every other route as uvicorn does."""

    async def run_asgi(self) -> None:
        """Run the app, offering terminal attach routes a way to abort the connection."""
        scope = getattr(self, "scope", None)
        if scope is not None and _TERMINAL_ATTACH_PATH.search(scope.get("path", "")):
            scope.setdefault("extensions", {})[TRANSPORT_ABORT_EXTENSION] = {
                "abort": self._abort_transport
            }
        await super().run_asgi()

    def _abort_transport(self) -> None:
        transport = self.transport
        if transport is None or transport.is_closing():
            return
        sock = transport.get_extra_info("socket")
        if sock is not None and sock.family in (socket.AF_INET, socket.AF_INET6):
            # A zero linger makes the close a reset: the kernel discards what it still
            # holds for the viewer instead of flushing it ahead of the FIN. Behind TLS,
            # the TCP socket underneath is reset the same way.
            with contextlib.suppress(OSError):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, _RESET_ON_CLOSE)
        transport.abort()

    def process_extensions(  # type: ignore[override]
        self,
        headers: Headers,
        available_extensions: Sequence[ServerExtensionFactory] | None,
    ) -> tuple[str | None, list[Extension]]:
        """Negotiate extensions for this handshake, after uvicorn has built its scope.

        :param headers: The client's handshake request headers.
        :param available_extensions: What the server offers; empty when the launcher
            turned compression off, which then stays off for terminals too.
        :returns: The response's extensions header and the accepted extensions.
        """
        path = (getattr(self, "scope", None) or {}).get("path", "")
        if available_extensions and _TERMINAL_ATTACH_PATH.search(path):
            available_extensions = _TERMINAL_ATTACH_EXTENSIONS
        return WebSocketProtocol.process_extensions(headers, available_extensions)
