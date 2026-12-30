"""A fake viewer WebSocket for the runner's Chrome browser bridge."""

from __future__ import annotations

import asyncio
import json
from typing import Any


class FakeChromeBrowserViewer:
    """A viewer WebSocket that records what the bridge sends."""

    def __init__(self) -> None:
        self._inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.messages: list[dict[str, Any]] = []
        self.frames: list[bytes] = []
        self.closed: tuple[int, str | None] | None = None

    async def receive(self) -> dict[str, Any]:
        return await self._inbox.get()

    async def send_text(self, data: str) -> None:
        self.messages.append(json.loads(data))

    async def send_bytes(self, data: bytes) -> None:
        self.frames.append(data)

    async def close(self, code: int = 1000, reason: str | None = None) -> None:
        self.closed = (code, reason)

    def say(self, **message: Any) -> None:
        self._inbox.put_nowait({"type": "websocket.receive", "text": json.dumps(message)})

    def disconnect(self) -> None:
        self._inbox.put_nowait({"type": "websocket.disconnect"})

    def of_type(self, kind: str) -> list[dict[str, Any]]:
        return [message for message in self.messages if message["type"] == kind]


def decode_viewer_frame(frame: bytes) -> tuple[dict[str, Any], bytes]:
    """Split a binary frame the bridge sent into its JSON header and JPEG."""
    header_length = int.from_bytes(frame[:4], "big")
    return json.loads(frame[4 : 4 + header_length]), frame[4 + header_length :]
