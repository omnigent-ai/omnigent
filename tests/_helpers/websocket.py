"""Timed receives for Starlette's in-process WebSocket test sessions."""

from __future__ import annotations

import json
import time
from typing import Any

import anyio
from starlette.testclient import WebSocketTestSession


def receive_json_before(socket: WebSocketTestSession, deadline: float) -> dict[str, Any]:
    """Receive a text JSON frame before an absolute monotonic deadline."""

    async def receive() -> Any:
        # Starlette's synchronous receive has no timeout; cancel its async stream read.
        with anyio.fail_after(max(0, deadline - time.monotonic())):
            return await socket._send_rx.receive()

    message = socket.portal.call(receive)
    socket._raise_on_close(message)
    return json.loads(message["text"])
