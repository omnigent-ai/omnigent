"""uvicorn's WebSocket protocol, with cheaper compression for terminal output.

Browsers always offer permessage-deflate, and uvicorn answers every WebSocket
with zlib's default level. A terminal attach socket carries the pane's output to
each viewer separately, so the server compresses every viewer's copy on its event
loop. zlib level 1 takes a fraction of that CPU, for somewhat larger frames. Every
other route keeps uvicorn's negotiation unchanged.
"""

from __future__ import annotations

import asyncio
import logging
import re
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


class OmnigentWebSocketProtocol(WebSocketProtocol):
    """Compress terminal attach output at zlib level 1; leave every other route as uvicorn does."""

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

    def connection_open(self) -> None:
        """Enter the data transfer phase and release per-connection state once it closes."""
        super().connection_open()
        self.close_connection_task.add_done_callback(self._release_closed_connection_state)

    def _release_closed_connection_state(self, _task: asyncio.Task[None]) -> None:
        """Free a closed socket's zlib state now rather than at the next full GC."""
        for extension in self.extensions:
            for codec in ("encoder", "decoder"):
                if hasattr(extension, codec):
                    delattr(extension, codec)
        self.extensions = []
        if isinstance(self.logger, logging.LoggerAdapter):
            self.logger = self.logger.logger
