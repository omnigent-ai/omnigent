"""Loopback HTTP endpoint that accepts requests and never answers them."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from dataclasses import dataclass, field


@dataclass
class SilentHttpServer:
    """A running silent endpoint.

    :param base_url: Client base URL, e.g. ``"http://127.0.0.1:54321"``.
    :param request_lines: Raw request lines received, one per request, e.g.
        ``b"GET /v1/sessions/conv_abc/items?limit=1000 HTTP/1.1\\r\\n"``.
    """

    base_url: str
    request_lines: list[bytes] = field(default_factory=list)


@contextlib.asynccontextmanager
async def silent_http_server() -> AsyncIterator[SilentHttpServer]:
    """Yield a server that reads each request line and then holds the connection open.

    ``httpx.MockTransport`` ignores client timeouts, so a stalled upstream needs a
    real socket for the client's own read timeout to decide when a request ends.
    """
    release = asyncio.Event()
    writers: list[asyncio.StreamWriter] = []
    request_lines: list[bytes] = []

    async def hold(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writers.append(writer)
        request_lines.append(await reader.readline())
        await release.wait()

    server = await asyncio.start_server(hold, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        yield SilentHttpServer(base_url=f"http://127.0.0.1:{port}", request_lines=request_lines)
    finally:
        release.set()
        for writer in writers:
            writer.close()
        server.close()
        await server.wait_closed()
