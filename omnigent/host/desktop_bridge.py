"""Bridge a server desktop data socket to the host's local VNC server.

The host advertises ``desktop_vnc_v1`` only when ``OMNIGENT_DESKTOP_VNC_ADDR``
names a ``host:port``. The bridge is an opaque byte pipe: RFB is negotiated
end to end by the browser's noVNC and the VNC server.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import ssl
from collections.abc import Mapping
from typing import Any, Final

import websockets.asyncio.client
from websockets.exceptions import ConnectionClosed

from omnigent.host.frames import DESKTOP_TICKET_HEADER

_logger = logging.getLogger(__name__)

DESKTOP_VNC_ADDR_ENV: Final = "OMNIGENT_DESKTOP_VNC_ADDR"
MAX_MESSAGE_BYTES: Final = 64 * 1024
VNC_CONNECT_TIMEOUT_S: Final = 5.0
WRITE_TIMEOUT_S: Final = 30.0
DATA_SOCKET_OPEN_TIMEOUT_S: Final = 10.0
WS_CLOSE_VNC_UNREACHABLE: Final = 4502
# Browser input, e.g. a large clipboard paste, can exceed one outbound chunk.
MAX_INBOUND_MESSAGE_BYTES: Final = 4 * 1024 * 1024


def parse_vnc_addr(raw: str) -> tuple[str, int] | None:
    """
    Parse a VNC server address.

    :param raw: ``host:port``, e.g. ``"127.0.0.1:5900"`` or ``"[::1]:5900"``.
    :returns: ``(host, port)``, or ``None`` when *raw* isn't a usable address.
    """
    host, sep, port_text = raw.strip().rpartition(":")
    if not sep:
        return None
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if not host or not port_text.isdigit():
        return None
    port = int(port_text)
    if not 0 < port < 65536:
        return None
    return host, port


def desktop_vnc_addr_from_env(environ: Mapping[str, str] | None = None) -> tuple[str, int] | None:
    """
    Read the host's VNC server address setting.

    :param environ: Environment to read; defaults to the process environment.
    :returns: The parsed address, or ``None`` when unset or malformed.
    """
    raw = (os.environ if environ is None else environ).get(DESKTOP_VNC_ADDR_ENV)
    return parse_vnc_addr(raw) if raw else None


async def pump_desktop_bridge(
    ws: Any,
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    *,
    write_timeout_s: float = WRITE_TIMEOUT_S,
) -> None:
    """
    Pump bytes between the data socket *ws* and the VNC connection until either ends.

    Each send is awaited before the next read, so a server that stops reading
    stops the bridge reading VNC; a send or write past *write_timeout_s* closes both.
    """

    async def vnc_to_socket() -> tuple[int, str]:
        while data := await reader.read(MAX_MESSAGE_BYTES):
            await asyncio.wait_for(ws.send(data), write_timeout_s)
        return 1000, "VNC server closed the connection"

    async def socket_to_vnc() -> tuple[int, str]:
        while True:
            message = await ws.recv()
            if isinstance(message, str):
                continue  # RFB is binary; nothing sends text here
            writer.write(message)
            await asyncio.wait_for(writer.drain(), write_timeout_s)

    tasks = {asyncio.create_task(vnc_to_socket()), asyncio.create_task(socket_to_vnc())}
    close: tuple[int, str] | None = (1011, "desktop stream ended")
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            error = task.exception()
            if isinstance(error, ConnectionClosed):
                close = None  # the server closed the data socket
            elif isinstance(error, TimeoutError):
                close = (1011, "desktop stream stalled")
            elif error is None:
                close = task.result()
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(BaseException):
                await task
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()
    if close is not None:
        with contextlib.suppress(Exception):
            await ws.close(code=close[0], reason=close[1])


async def open_desktop_bridge(
    *,
    url: str,
    headers: Mapping[str, str],
    ticket: str,
    vnc_addr: tuple[str, int],
    ssl_context: ssl.SSLContext | None = None,
    connect_timeout_s: float = VNC_CONNECT_TIMEOUT_S,
) -> None:
    """
    Dial the server's data socket with *ticket*, then bridge it to the VNC server.

    :param url: The data socket URL, e.g.
        ``"wss://omni.example.com/v1/hosts/<id>/desktop/data?omnigent_slice_key=<id>"``.
    :param headers: The host's tunnel credential headers.
    :param ticket: The single-use ticket from ``host.desktop_open``; never logged.
    :param vnc_addr: The VNC server, e.g. ``("127.0.0.1", 5900)``.
    """
    async with websockets.asyncio.client.connect(
        url,
        additional_headers={**headers, DESKTOP_TICKET_HEADER: ticket},
        max_size=MAX_INBOUND_MESSAGE_BYTES,
        ssl=ssl_context,
        open_timeout=DATA_SOCKET_OPEN_TIMEOUT_S,
    ) as ws:
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(*vnc_addr), connect_timeout_s
            )
        except (OSError, TimeoutError) as exc:
            _logger.warning(
                "Desktop viewer couldn't reach the VNC server at %s:%s: %s", *vnc_addr, exc
            )
            await ws.close(code=WS_CLOSE_VNC_UNREACHABLE, reason="VNC server not reachable")
            return
        await pump_desktop_bridge(ws, reader, writer)
