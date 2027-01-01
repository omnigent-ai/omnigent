"""Standalone sandbox-side connector and loopback relay for fixed-destination TCP routes."""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import logging
import os
import socket
import struct
import sys
import threading
import time
from collections.abc import Awaitable, Callable, Sequence

SOCKET_ENV = "OMNIGENT_TCP_EGRESS_SOCKET"
TOKEN_ENV = "OMNIGENT_TCP_EGRESS_TOKEN"
CONNECT_ENV = "OMNIGENT_TCP_CONNECT"
MAX_FRAME = 65536
HANDSHAKE_MAX_REQUEST = 2048
_CONNECT_TIMEOUT_S = 10.0
_HANDSHAKE_TIMEOUT_S = 25.0

logger = logging.getLogger(__name__)


def encode_handshake(token: str, route_name: str) -> bytes:
    """Encode the length-prefixed JSON handshake sent to the parent broker."""
    payload = json.dumps({"token": token, "route": route_name}).encode()
    if len(payload) > HANDSHAKE_MAX_REQUEST:
        raise OSError("TCP egress request is too large")
    return struct.pack("!I", len(payload)) + payload


def encode_frame(kind: bytes, data: bytes) -> bytes:
    """Encode one framed broker payload."""
    if len(data) > MAX_FRAME:
        raise OSError("TCP egress frame exceeds size limit")
    return kind + struct.pack("!I", len(data)) + data


class TcpEgressRelayHandle:
    """Running background loopback TCP relay listeners for named TCP egress routes."""

    def __init__(
        self,
        bound: list[tuple[str, socket.socket]],
        unix_socket_path: str,
        token: str,
    ) -> None:
        self._bound = bound
        self._unix_socket_path = unix_socket_path
        self._token = token
        # Set once startup either begins serving or fails; inspect _startup_error to distinguish.
        self._startup_finished = threading.Event()
        self._startup_error: BaseException | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop_event: asyncio.Event | None = None
        self._stopped = False
        self._thread = threading.Thread(target=self._run, name="tcp-egress-relay", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def _run(self) -> None:
        loop: asyncio.AbstractEventLoop | None = None
        try:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            stop_event = asyncio.Event()
            self._loop = loop
            self._stop_event = stop_event
            loop.run_until_complete(
                _serve_relays(
                    self._bound,
                    self._unix_socket_path,
                    self._token,
                    self._startup_finished,
                    stop_event,
                )
            )
        except BaseException as exc:
            if not self._startup_finished.is_set():
                self._startup_error = exc
            logger.exception("TCP egress loopback relay crashed")
        finally:
            for _, listener in self._bound:
                with contextlib.suppress(OSError):
                    listener.close()
            self._startup_finished.set()
            if loop is not None:
                loop.close()

    def wait_ready(self, timeout: float = 10.0) -> None:
        """Wait until listeners are serving, raising if startup failed or timed out."""
        if not self._startup_finished.wait(timeout=timeout):
            self.stop()
            raise TimeoutError("TCP egress loopback relay did not become ready")
        if self._startup_error is not None:
            self.stop()
            raise OSError(
                f"TCP egress loopback relay failed to start: {self._startup_error}"
            ) from self._startup_error

    def stop(self) -> None:
        """Stop all loopback listeners and wait briefly for the relay thread to exit."""
        if self._stopped:
            return
        self._stopped = True
        # Wait briefly so _loop and _stop_event are published before signaling shutdown.
        self._startup_finished.wait(timeout=2)
        loop = self._loop
        stop_event = self._stop_event
        if loop is not None and stop_event is not None and loop.is_running():
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(stop_event.set)
        self._thread.join(timeout=3)


def _extract_binding(binding: object) -> tuple[str, str, int]:
    name = getattr(binding, "name", None)
    loopback_ip = getattr(binding, "loopback_ip", None)
    port = getattr(binding, "port", None)
    if not isinstance(name, str) or not name or len(name) > 64 or "\0" in name:
        raise ValueError("TCP egress loopback binding requires a valid route name")
    if not isinstance(loopback_ip, str):
        raise ValueError("TCP egress loopback binding requires a loopback IPv4 address")
    try:
        parsed_ip = ipaddress.IPv4Address(loopback_ip)
    except ValueError as exc:
        raise ValueError("TCP egress loopback binding requires a loopback IPv4 address") from exc
    if not parsed_ip.is_loopback:
        raise ValueError("TCP egress loopback binding must use a loopback IPv4 address")
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("TCP egress loopback binding requires a valid TCP port")
    return name, str(parsed_ip), port


def start_tcp_egress_relays(
    bindings: Sequence[object],
    unix_socket_path: str | os.PathLike[str],
    token: str,
) -> TcpEgressRelayHandle:
    """Bind loopback TCP listeners synchronously and bridge each route to the broker socket."""
    sock_path = os.fspath(unix_socket_path)
    if not sock_path or not token:
        raise ValueError("TCP egress loopback relay requires broker socket path and token")
    parsed_bindings = [_extract_binding(binding) for binding in bindings]
    if not parsed_bindings:
        raise ValueError("TCP egress loopback relay requires at least one binding")

    bound: list[tuple[str, socket.socket]] = []
    try:
        for route_name, loopback_ip, port in parsed_bindings:
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                listener.bind((loopback_ip, port))
                listener.listen(64)
            except OSError as exc:
                listener.close()
                raise OSError(
                    f"TCP egress relay cannot bind {loopback_ip}:{port} "
                    f"for route {route_name!r}: {exc}"
                ) from exc
            listener.setblocking(False)
            bound.append((route_name, listener))
        handle = TcpEgressRelayHandle(bound, sock_path, token)
        handle.start()
        return handle
    except BaseException:
        for _, listener in bound:
            with contextlib.suppress(OSError):
                listener.close()
        raise


async def _serve_relays(
    bound: Sequence[tuple[str, socket.socket]],
    unix_socket_path: str,
    token: str,
    startup_finished: threading.Event,
    stop_event: asyncio.Event,
) -> None:
    active: set[asyncio.Task[None]] = set()
    servers: list[asyncio.AbstractServer] = []

    def _make_handler(
        route_name: str,
    ) -> Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]:
        async def _handle(
            client_reader: asyncio.StreamReader,
            client_writer: asyncio.StreamWriter,
        ) -> None:
            current = asyncio.current_task()
            if current is not None:
                active.add(current)
                current.add_done_callback(active.discard)
            await _bridge_client(client_reader, client_writer, unix_socket_path, token, route_name)

        return _handle

    try:
        for route_name, listener in bound:
            servers.append(await asyncio.start_server(_make_handler(route_name), sock=listener))
        startup_finished.set()
        await stop_event.wait()
    finally:
        for server in servers:
            server.close()
        for task in list(active):
            task.cancel()
        if active:
            await asyncio.gather(*active, return_exceptions=True)
        for server in servers:
            with contextlib.suppress(Exception):
                await server.wait_closed()
        for _, listener in bound:
            with contextlib.suppress(OSError):
                listener.close()


async def _open_broker_route(
    unix_socket_path: str,
    token: str,
    route_name: str,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter] | None:
    try:
        broker_reader, broker_writer = await asyncio.wait_for(
            asyncio.open_unix_connection(unix_socket_path),
            timeout=_CONNECT_TIMEOUT_S,
        )
    except (OSError, TimeoutError) as exc:
        logger.warning("Cannot connect to TCP egress broker socket %s: %s", unix_socket_path, exc)
        return None
    try:
        broker_writer.write(encode_handshake(token, route_name))
        await broker_writer.drain()
        status = await asyncio.wait_for(broker_reader.readexactly(1), timeout=_HANDSHAKE_TIMEOUT_S)
        if status != b"\x00":
            reason = b""
            with contextlib.suppress(OSError, TimeoutError):
                reason = await asyncio.wait_for(broker_reader.read(1024), timeout=0.25)
            logger.warning(
                "TCP egress broker rejected route %r: %s",
                route_name,
                reason.decode(errors="replace") or "denied",
            )
            broker_writer.close()
            return None
        return broker_reader, broker_writer
    except BaseException as exc:
        with contextlib.suppress(Exception):
            broker_writer.close()
        if isinstance(exc, (asyncio.IncompleteReadError, OSError, TimeoutError)):
            return None
        raise


async def _forward_client_to_broker(
    client_reader: asyncio.StreamReader,
    broker_writer: asyncio.StreamWriter,
) -> None:
    try:
        while True:
            chunk = await client_reader.read(MAX_FRAME)
            if not chunk:
                break
            broker_writer.write(encode_frame(b"I", chunk))
            await broker_writer.drain()
        broker_writer.write(encode_frame(b"Z", b""))
        await broker_writer.drain()
    except (ConnectionError, OSError):
        with contextlib.suppress(Exception):
            broker_writer.close()


async def _forward_broker_to_client(
    broker_reader: asyncio.StreamReader,
    client_writer: asyncio.StreamWriter,
    route_name: str,
) -> None:
    try:
        while True:
            header = await broker_reader.readexactly(5)
            kind = header[:1]
            length = struct.unpack("!I", header[1:])[0]
            if length > MAX_FRAME:
                return
            body = await broker_reader.readexactly(length) if length else b""
            if kind == b"O":
                client_writer.write(body)
                await client_writer.drain()
            elif kind == b"Z" and not body:
                with contextlib.suppress(OSError, RuntimeError):
                    if client_writer.can_write_eof():
                        client_writer.write_eof()
            elif kind == b"X" and length == 4:
                return
            elif kind == b"D":
                logger.warning(
                    "TCP egress broker terminated route %r: %s",
                    route_name,
                    body.decode(errors="replace"),
                )
                return
            else:
                return
    except (asyncio.IncompleteReadError, ConnectionError, OSError):
        return


async def _bridge_client(
    client_reader: asyncio.StreamReader,
    client_writer: asyncio.StreamWriter,
    unix_socket_path: str,
    token: str,
    route_name: str,
) -> None:
    broker_writer: asyncio.StreamWriter | None = None
    try:
        opened = await _open_broker_route(unix_socket_path, token, route_name)
        if opened is None:
            return
        broker_reader, broker_writer = opened
        upstream_task = asyncio.create_task(
            _forward_client_to_broker(client_reader, broker_writer)
        )
        try:
            await _forward_broker_to_client(broker_reader, client_writer, route_name)
        finally:
            if not upstream_task.done():
                upstream_task.cancel()
            await asyncio.gather(upstream_task, return_exceptions=True)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("TCP egress loopback relay handler crashed")
    finally:
        for writer in (client_writer, broker_writer):
            if writer is not None:
                with contextlib.suppress(Exception):
                    writer.close()


def read_exact(sock: socket.socket, length: int, *, deadline: float | None = None) -> bytes:
    data = bytearray()
    while len(data) < length:
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("TCP egress request timed out")
            sock.settimeout(remaining)
        chunk = sock.recv(length - len(data))
        if not chunk:
            raise OSError("TCP egress broker disconnected")
        data.extend(chunk)
    return bytes(data)


def read_frame(sock: socket.socket) -> tuple[bytes, bytes]:
    header = read_exact(sock, 5)
    length = struct.unpack("!I", header[1:])[0]
    if length > MAX_FRAME:
        raise OSError("TCP egress frame exceeds size limit")
    return header[:1], read_exact(sock, length)


def write_frame(sock: socket.socket, kind: bytes, data: bytes) -> None:
    sock.sendall(encode_frame(kind, data))


def main(argv: list[str] | None = None) -> int:
    """Expose a byte stream on stdin/stdout for a single named route."""
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1 or not args[0] or len(args[0]) > 64:
        print("Usage: omnigent-egress-connect <route-name>", file=sys.stderr)
        return 2
    path = os.environ.get(SOCKET_ENV)
    token = os.environ.get(TOKEN_ENV)
    if not path or not token:
        print("TCP egress broker is unavailable", file=sys.stderr)
        return 1
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(_CONNECT_TIMEOUT_S)
            sock.connect(path)
            sock.sendall(encode_handshake(token, args[0]))
            sock.settimeout(_HANDSHAKE_TIMEOUT_S)
            if read_exact(sock, 1) != b"\x00":
                print(sock.recv(1024).decode(errors="replace"), file=sys.stderr)
                return 1
            sock.settimeout(None)

            def send_input() -> None:
                try:
                    while chunk := os.read(sys.stdin.fileno(), MAX_FRAME):
                        write_frame(sock, b"I", chunk)
                    write_frame(sock, b"Z", b"")
                except OSError:
                    pass

            threading.Thread(target=send_input, daemon=True).start()
            while True:
                kind, body = read_frame(sock)
                if kind == b"O":
                    remaining = memoryview(body)
                    while remaining:
                        remaining = remaining[os.write(sys.stdout.fileno(), remaining) :]
                elif kind == b"D":
                    print(body.decode(errors="replace"), file=sys.stderr)
                    return 1
                elif kind == b"Z" and not body:
                    os.close(sys.stdout.fileno())
                elif kind == b"X" and len(body) == 4:
                    return struct.unpack("!i", body)[0]
                else:
                    raise OSError("TCP egress broker sent an invalid frame")
    except OSError as exc:
        print(f"TCP egress connection failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
