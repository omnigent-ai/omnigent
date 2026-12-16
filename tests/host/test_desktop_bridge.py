"""Tests for the host's desktop bridge to a local VNC server."""

from __future__ import annotations

import asyncio
import contextlib
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable

import pytest
from websockets.asyncio.server import ServerConnection, serve

from omnigent.host.desktop_bridge import (
    MAX_MESSAGE_BYTES,
    WS_CLOSE_VNC_UNREACHABLE,
    desktop_vnc_addr_from_env,
    open_desktop_bridge,
    parse_vnc_addr,
    pump_desktop_bridge,
)
from omnigent.host.frames import DESKTOP_TICKET_HEADER
from omnigent.process_logging import redact_log_text

_GREETING = b"RFB 003.008\n"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("127.0.0.1:5900", ("127.0.0.1", 5900)),
        (" localhost:5901 ", ("localhost", 5901)),
        ("[::1]:5900", ("::1", 5900)),
        ("localhost", None),
        (":5900", None),
        ("host:0", None),
        ("host:65536", None),
        ("host:abc", None),
        ("[]:5900", None),
        ("", None),
    ],
)
def test_parse_vnc_addr(raw: str, expected: tuple[str, int] | None) -> None:
    assert parse_vnc_addr(raw) == expected


def test_vnc_addr_from_env_reads_the_setting() -> None:
    assert desktop_vnc_addr_from_env({"OMNIGENT_DESKTOP_VNC_ADDR": "127.0.0.1:5900"}) == (
        "127.0.0.1",
        5900,
    )
    assert desktop_vnc_addr_from_env({}) is None


class _FakeDataSocket:
    """The server side of the data socket, as the bridge sees it."""

    def __init__(self, *, block_sends: bool = False) -> None:
        self.sent: list[bytes] = []
        self.incoming: asyncio.Queue[bytes | None] = asyncio.Queue()
        self.closed: tuple[int, str] | None = None
        self.closed_event = asyncio.Event()
        self.send_started = asyncio.Event()
        self._unblock = asyncio.Event()
        if not block_sends:
            self._unblock.set()

    async def send(self, data: bytes) -> None:
        self.send_started.set()
        await self._unblock.wait()
        self.sent.append(data)

    async def recv(self) -> bytes:
        from websockets.exceptions import ConnectionClosedOK

        item = await self.incoming.get()
        if item is None:
            raise ConnectionClosedOK(None, None)
        return item

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed = (code, reason)
        self.closed_event.set()


class _CountingReader:
    def __init__(self, reader: asyncio.StreamReader) -> None:
        self._reader = reader
        self.reads = 0

    async def read(self, n: int) -> bytes:
        self.reads += 1
        return await self._reader.read(n)


VncHandler = Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]


@contextlib.asynccontextmanager
async def _vnc_server(handler: VncHandler) -> AsyncIterator[tuple[str, int]]:
    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    try:
        yield server.sockets[0].getsockname()[:2]
    finally:
        server.close()
        await server.wait_closed()


async def _greet_then_echo(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    writer.write(_GREETING)
    await writer.drain()
    while data := await reader.read(4096):
        writer.write(data)
        await writer.drain()
    writer.close()


async def _connect(addr: tuple[str, int]) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    return await asyncio.open_connection(*addr)


async def _until(predicate: Callable[[], bool], timeout: float = 2.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.005)


async def test_bridge_carries_the_vnc_greeting_and_echo() -> None:
    async with _vnc_server(_greet_then_echo) as addr:
        ws = _FakeDataSocket()
        reader, writer = await _connect(addr)
        bridge = asyncio.create_task(pump_desktop_bridge(ws, reader, writer))  # type: ignore[arg-type]

        await _until(lambda: b"".join(ws.sent) == _GREETING)
        ws.incoming.put_nowait(b"client hello")
        await _until(lambda: b"".join(ws.sent) == _GREETING + b"client hello")
        ws.incoming.put_nowait(None)  # the server closed the data socket
        await asyncio.wait_for(bridge, 2)

    assert writer.is_closing()


async def test_vnc_eof_closes_data_socket() -> None:
    async def greet_and_hang_up(
        _reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        writer.write(_GREETING)
        await writer.drain()
        writer.close()

    async with _vnc_server(greet_and_hang_up) as addr:
        ws = _FakeDataSocket()
        reader, writer = await _connect(addr)
        await asyncio.wait_for(pump_desktop_bridge(ws, reader, writer), 2)  # type: ignore[arg-type]

    assert ws.sent == [_GREETING]
    assert ws.closed == (1000, "VNC server closed the connection")


async def test_messages_never_exceed_64_kib() -> None:
    payload = bytes(range(256)) * 800  # 200 KiB

    async def flood(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(payload)
        await writer.drain()
        writer.close()

    async with _vnc_server(flood) as addr:
        ws = _FakeDataSocket()
        reader, writer = await _connect(addr)
        await asyncio.wait_for(pump_desktop_bridge(ws, reader, writer), 2)  # type: ignore[arg-type]

    assert b"".join(ws.sent) == payload
    assert max(len(chunk) for chunk in ws.sent) <= MAX_MESSAGE_BYTES


async def test_a_server_that_stops_reading_stalls_then_closes_the_bridge() -> None:
    async def flood(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(ConnectionError):
            while True:
                writer.write(b"x" * 65536)
                await writer.drain()

    async with _vnc_server(flood) as addr:
        ws = _FakeDataSocket(block_sends=True)
        reader, writer = await _connect(addr)
        counting = _CountingReader(reader)
        bridge = asyncio.create_task(
            pump_desktop_bridge(ws, counting, writer, write_timeout_s=0.2)  # type: ignore[arg-type]
        )
        await asyncio.wait_for(ws.send_started.wait(), 2)
        await asyncio.sleep(0.05)  # custom-lint: disable=sleep-then-assert -- a no-read window
        # Backpressure: while the one send waits, the bridge reads nothing more.
        assert counting.reads == 1
        await asyncio.wait_for(bridge, 2)

    assert ws.sent == []
    assert ws.closed == (1011, "desktop stream stalled")
    assert writer.is_closing()


async def test_the_data_socket_closing_closes_the_vnc_connection() -> None:
    disconnected = asyncio.Event()

    async def wait_for_eof(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.read()
        disconnected.set()
        writer.close()

    async with _vnc_server(wait_for_eof) as addr:
        ws = _FakeDataSocket()
        reader, writer = await _connect(addr)
        bridge = asyncio.create_task(pump_desktop_bridge(ws, reader, writer))  # type: ignore[arg-type]
        ws.incoming.put_nowait(None)
        await asyncio.wait_for(bridge, 2)
        await asyncio.wait_for(disconnected.wait(), 2)


@contextlib.asynccontextmanager
async def _data_route() -> AsyncIterator[tuple[str, list[ServerConnection], asyncio.Queue]]:
    connections: list[ServerConnection] = []
    closes: asyncio.Queue[tuple[int | None, str | None]] = asyncio.Queue()

    async def handler(connection: ServerConnection) -> None:
        connections.append(connection)
        with contextlib.suppress(Exception):
            async for message in connection:
                await connection.send(message)
        await closes.put((connection.close_code, connection.close_reason))

    async with serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        yield f"ws://127.0.0.1:{port}/v1/hosts/h/desktop/data", connections, closes


async def test_open_bridge_presents_the_ticket_and_relays() -> None:
    async with _vnc_server(_greet_then_echo) as addr, _data_route() as (url, connections, _):
        bridge = asyncio.create_task(
            open_desktop_bridge(
                url=url, headers={"Origin": "omnigent://internal"}, ticket="t" * 43, vnc_addr=addr
            )
        )
        await _until(lambda: bool(connections))
        request = connections[0].request
        assert request is not None
        assert request.headers[DESKTOP_TICKET_HEADER] == "t" * 43
        assert request.headers["Origin"] == "omnigent://internal"
        await connections[0].close()
        await asyncio.wait_for(bridge, 2)


async def test_an_unreachable_vnc_server_closes_with_a_reason() -> None:
    async with _vnc_server(_greet_then_echo) as addr:
        pass  # closed: nothing listens on the port now
    async with _data_route() as (url, _connections, closes):
        await asyncio.wait_for(
            open_desktop_bridge(url=url, headers={}, ticket="t", vnc_addr=addr), 5
        )
        code, reason = await asyncio.wait_for(closes.get(), 2)

    assert (code, reason) == (WS_CLOSE_VNC_UNREACHABLE, "VNC server not reachable")


def test_the_ticket_header_is_redacted_from_websocket_debug_logs() -> None:
    # websockets.client logs each request header at DEBUG as "> Name: value".
    ticket = secrets.token_urlsafe(32)

    redacted = redact_log_text(f"> {DESKTOP_TICKET_HEADER}: {ticket}")

    assert ticket not in redacted
