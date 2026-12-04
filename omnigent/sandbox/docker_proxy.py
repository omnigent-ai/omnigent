"""A bounded Unix HTTP gateway for a sandbox's private Docker daemon."""

from __future__ import annotations

import contextlib
import http.client
import http.server
import io
import json
import selectors
import socket
import socketserver
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from _typeshed import WriteableBuffer

from omnigent.sandbox.docker_policy import DockerPolicy, strict_json

_MAX_BODY = 64 * 1024 * 1024
_MAX_ADMISSION_RECORDS = 4096
_MAX_ADMISSION_BYTES = 16 * 1024 * 1024


def _admission_budget(directory: Path, mounts: list[dict[str, Any]]) -> None:
    """Bound trusted bind metadata stored outside the engine's private tmpfs."""
    size = len(json.dumps(mounts).encode())
    records = list(directory.iterdir())
    if (
        len(records) >= _MAX_ADMISSION_RECORDS
        or size > 65536
        or sum(path.stat().st_size for path in records) + size > _MAX_ADMISSION_BYTES
    ):
        raise ValueError("Docker admission metadata limit reached; start a fresh environment")


class DockerProxy(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """Keep the engine socket private and admit each client operation."""

    daemon_threads = True
    block_on_close = False

    def __init__(self, path: Path, engine: Path, policy: DockerPolicy, admissions: Path) -> None:
        self.engine = engine
        self.policy = policy
        self.admissions = admissions
        self._slots = threading.BoundedSemaphore(32)
        self._connections: set[socket.socket] = set()
        self._connection_lock = threading.Lock()
        self._closing = False
        self.admission_lock = threading.Lock()
        super().__init__(str(path), _Handler)
        path.chmod(0o600)

    def process_request(self, request: Any, client_address: Any) -> None:
        assert isinstance(request, socket.socket)
        if not self._slots.acquire(blocking=False):
            request.close()
            return
        with self._connection_lock:
            if self._closing:
                self._slots.release()
                request.close()
                return
            self._connections.add(request)
        try:
            super().process_request(request, client_address)
        except BaseException:
            with self._connection_lock:
                self._connections.discard(request)
            request.close()
            self._slots.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        assert isinstance(request, socket.socket)
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self._connection_lock:
                self._connections.discard(request)
            self._slots.release()

    @contextlib.contextmanager
    def upstream_connection(self) -> Iterator[socket.socket]:
        with socket.socket(socket.AF_UNIX) as upstream:
            with self._connection_lock:
                if self._closing:
                    raise OSError("The private Docker sandbox engine is closing")
                self._connections.add(upstream)
            try:
                yield upstream
            finally:
                with self._connection_lock:
                    self._connections.discard(upstream)

    def server_close(self) -> None:
        with self._connection_lock:
            self._closing = True
            for connection in self._connections:
                with contextlib.suppress(OSError):
                    connection.shutdown(socket.SHUT_RDWR)
                # shutdown alone may leave an unconnected Unix socket usable.
                with contextlib.suppress(OSError):
                    connection.close()
        super().server_close()


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    rbufsize = 0

    @property
    def proxy(self) -> DockerProxy:
        assert isinstance(self.server, DockerProxy)
        return self.server

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(30)

    def log_message(self, format: str, *args: object) -> None:
        pass

    def _body(self) -> bytes:
        lengths = self.headers.get_all("Content-Length", [])
        encodings = self.headers.get_all("Transfer-Encoding", [])
        if len(lengths) > 1 or len(encodings) > 1 or (lengths and encodings):
            raise ValueError("Ambiguous Docker request framing")
        if encodings:
            if encodings != ["chunked"]:
                raise ValueError("Unsupported Docker request transfer encoding")
            result = bytearray()
            while True:
                line = self.rfile.readline(128)
                size = int(line.strip(), 16)
                if size < 0 or len(result) + size > _MAX_BODY:
                    raise ValueError("Docker request exceeds the sandbox context limit")
                if size == 0:
                    if self.rfile.readline(3) != b"\r\n":
                        raise ValueError("Docker request trailers are not supported")
                    return bytes(result)
                result.extend(self._exact(size))
                if self._exact(2) != b"\r\n":
                    raise ValueError("Malformed Docker request chunk")
        size = int(lengths[0]) if lengths else 0
        if size < 0 or size > _MAX_BODY:
            raise ValueError("Docker request exceeds the sandbox context limit")
        return self._exact(size)

    def _exact(self, size: int) -> bytes:
        result = bytearray()
        while len(result) < size:
            data = self.rfile.read(size - len(result))
            if not data:
                raise ValueError("Truncated Docker request")
            result.extend(data)
        return bytes(result)

    def _request(self) -> None:
        self.close_connection = True
        self._response_started = False
        try:
            body = self._body()
            path, body, mounts = self.proxy.policy.admit(self.command, self.path, body)
            admission = (
                self.proxy.admission_lock
                if path == "/containers/create"
                else contextlib.nullcontext()
            )
            with admission, self.proxy.upstream_connection() as upstream:
                if path == "/containers/create":
                    _admission_budget(self.proxy.admissions, mounts)
                upstream.settimeout(600)
                upstream.connect(str(self.proxy.engine))
                upgrade = self.headers.get("Upgrade", "")
                if upgrade not in {"", "tcp", "h2c"}:
                    raise ValueError("Unsupported Docker connection upgrade")
                headers = [f"{self.command} {self.path} HTTP/1.1", "Host: docker"]
                for name, value in self.headers.items():
                    if "\r" in value or "\n" in value:
                        raise ValueError("Folded Docker request headers are not supported")
                    if name.lower() not in {
                        "host",
                        "content-length",
                        "transfer-encoding",
                        "connection",
                        "upgrade",
                    }:
                        headers.append(f"{name}: {value}")
                headers.extend(
                    [
                        f"Content-Length: {len(body)}",
                        "Connection: Upgrade" if upgrade else "Connection: close",
                    ]
                )
                if upgrade:
                    headers.append(f"Upgrade: {upgrade}")
                upstream.sendall(("\r\n".join(headers) + "\r\n\r\n").encode("latin-1") + body)
                # Admitted waits and streams may be idle until the environment closes.
                upstream.settimeout(None)
                response = bytearray()
                while not response.endswith(b"\r\n\r\n"):
                    chunk = upstream.recv(1)
                    if not chunk or len(response) > 65536:
                        raise ValueError("Invalid Docker daemon response")
                    response.extend(chunk)
                if path == "/containers/create":
                    parsed = http.client.HTTPResponse(
                        cast(socket.socket, _ResponseSocket(upstream, bytes(response)))
                    )
                    parsed.begin()
                    result = parsed.read(1024 * 1024)
                    if parsed.status == 201:
                        identifier = strict_json(result).get("Id")
                        if (
                            not isinstance(identifier, str)
                            or len(identifier) != 64
                            or any(character not in "0123456789abcdef" for character in identifier)
                        ):
                            raise ValueError("Invalid Docker container identifier")
                        (self.proxy.admissions / identifier).write_text(json.dumps(mounts))
                    self.send_response(parsed.status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(result)))
                    self.send_header("Connection", "close")
                    self._response_started = True
                    self.end_headers()
                    self.wfile.write(result)
                else:
                    self._response_started = True
                    self.wfile.write(response)
                    if bytes(response).split(b" ", 2)[1] == b"101":
                        self._relay(upstream)
                    else:
                        while data := upstream.recv(65536):
                            self.wfile.write(data)
        except (
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            IndexError,
            UnicodeError,
        ) as error:
            self._error(403, str(error))
        except (OSError, http.client.HTTPException):
            self._error(503, "The private Docker sandbox engine is unavailable")

    def _relay(self, upstream: socket.socket) -> None:
        with selectors.DefaultSelector() as selector:
            selector.register(self.connection, selectors.EVENT_READ, upstream)
            selector.register(upstream, selectors.EVENT_READ, self.connection)
            while selector.get_map():
                for key, _ in selector.select(timeout=600):
                    source = key.fileobj
                    assert isinstance(source, socket.socket)
                    data = source.recv(65536)
                    if data:
                        key.data.sendall(data)
                    else:
                        selector.unregister(key.fileobj)
                        with contextlib.suppress(OSError):
                            key.data.shutdown(socket.SHUT_WR)

    def _error(self, status: int, message: str) -> None:
        if self._response_started:
            return
        data = json.dumps({"message": message}).encode()
        with contextlib.suppress(OSError):
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Connection", "close")
            self._response_started = True
            self.end_headers()
            self.wfile.write(data)

    do_GET = _request
    do_HEAD = _request
    do_POST = _request
    do_DELETE = _request
    do_PUT = _request


class _ResponseSocket:
    """Replay already-read headers to the standard HTTP response decoder."""

    def __init__(self, connection: socket.socket, prefix: bytes) -> None:
        self.connection = connection
        self.prefix = prefix

    def makefile(self, _mode: str) -> io.BufferedReader:
        return io.BufferedReader(_PrefixedReader(self.connection, self.prefix))


class _PrefixedReader(io.RawIOBase):
    def __init__(self, connection: socket.socket, prefix: bytes) -> None:
        self.connection = connection
        self.prefix = prefix

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: WriteableBuffer) -> int:
        view = memoryview(buffer).cast("B")
        if self.prefix:
            data, self.prefix = self.prefix[: len(view)], self.prefix[len(view) :]
        else:
            data = self.connection.recv(len(view))
        view[: len(data)] = data
        return len(data)
