"""Front door for a server that answers chosen HTTP requests with 429, as a rate limiter would."""

from __future__ import annotations

import contextlib
import json
import socket
import socketserver
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass


@dataclass(frozen=True)
class LimitedRequest:
    """One request the door's matcher accepted.

    :param at: Monotonic arrival time, e.g. ``12345.678``.
    :param limited: Whether the door answered it with 429.
    """

    at: float
    limited: bool


@dataclass(frozen=True)
class DoorRequest:
    """What the door's matcher sees of one plain HTTP request.

    :param method: e.g. ``"POST"``.
    :param path: Path without the query string, e.g. ``"/v1/sessions/abc/events"``.
    :param headers: Header names lowercased, e.g. ``{"content-type": "application/json"}``.
    :param body: The full request body.
    """

    method: str
    path: str
    headers: dict[str, str]
    body: bytes

    def json_type(self) -> object:
        """The ``type`` field of a JSON object body, or ``None``."""
        try:
            payload = json.loads(self.body or b"{}")
        except ValueError:
            return None
        return payload.get("type") if isinstance(payload, dict) else None


def rate_limited_response(retry_after_s: int, *, limit_name: str = "control") -> bytes:
    """Build a 429 in the server's rate-limit error shape.

    :param retry_after_s: Seconds for ``Retry-After``, e.g. ``3``.
    :param limit_name: The ``limit.name`` in the body, e.g. ``"control"``.
    :returns: The full HTTP response bytes.
    """
    body = json.dumps(
        {
            "error": {
                "code": "rate_limited",
                "message": f"Too many requests; retry in {retry_after_s} s.",
                "limit": {"name": limit_name, "scope": "user", "retry_after_s": retry_after_s},
            }
        }
    ).encode()
    return (
        b"HTTP/1.1 429 Too Many Requests\r\n"
        + f"retry-after: {retry_after_s}\r\n".encode()
        + b"content-type: application/json\r\n"
        + f"content-length: {len(body)}\r\n".encode()
        + b"connection: close\r\n\r\n"
        + body
    )


def server_error_response(status: int = 500, reason: str = "Internal Server Error") -> bytes:
    """Build a plain server error, for a door that fails requests instead of limiting them.

    :param status: The status code, e.g. ``500``.
    :param reason: The reason phrase, e.g. ``"Internal Server Error"``.
    :returns: The full HTTP response bytes.
    """
    body = json.dumps({"error": {"code": "internal_error", "message": reason}}).encode()
    return (
        f"HTTP/1.1 {status} {reason}\r\n".encode()
        + b"content-type: application/json\r\n"
        + f"content-length: {len(body)}\r\n".encode()
        + b"connection: close\r\n\r\n"
        + body
    )


class RequestRateLimiter:
    """TCP front door for a server that can answer chosen requests with 429.

    Plain HTTP requests are forwarded with ``Connection: close``, so each request opens
    its own connection and the door reads every request's head and body. WebSocket
    upgrades (host and runner tunnels) are piped byte for byte. Once armed, a request the
    matcher accepts is answered with 429 until *window_s* after the first one refused;
    its body is read first, so the client sees the 429 rather than a reset.

    :param backend_host: Server host, e.g. ``"127.0.0.1"``.
    :param backend_port: Server port, e.g. ``18501``.
    :param retry_after_s: ``Retry-After`` on each 429, e.g. ``3``.
    :param window_s: How long the limit lasts from the first refused request, e.g. ``20.0``.
    :param response: What to answer refused requests with instead of the 429, e.g.
        :func:`server_error_response`.
    """

    def __init__(
        self,
        backend_host: str,
        backend_port: int,
        *,
        retry_after_s: int,
        window_s: float,
        response: bytes | None = None,
    ) -> None:
        self._backend = (backend_host, backend_port)
        self._response = response if response is not None else rate_limited_response(retry_after_s)
        self._window_s = window_s
        self._matcher: Callable[[DoorRequest], bool] | None = None
        self._first_limited_at: float | None = None
        self._requests: list[LimitedRequest] = []
        self._lock = threading.Lock()
        door = self

        class _Handler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                door._handle(self.request)

        class _Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._server = _Server(("127.0.0.1", 0), _Handler)
        self.port = self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def arm(self, matcher: Callable[[DoorRequest], bool]) -> None:
        """Rate-limit requests *matcher* accepts, starting at the first one."""
        with self._lock:
            self._matcher = matcher
            self._first_limited_at = None
            self._requests = []

    def requests(self) -> list[LimitedRequest]:
        """The matching requests seen since :meth:`arm`, in arrival order."""
        with self._lock:
            return list(self._requests)

    def _classify(self, request: DoorRequest) -> bool:
        """Record a matching request and return whether to refuse it."""
        with self._lock:
            if self._matcher is None or not self._matcher(request):
                return False
            now = time.monotonic()
            if self._first_limited_at is None:
                self._first_limited_at = now
            limited = now - self._first_limited_at < self._window_s
            self._requests.append(LimitedRequest(at=now, limited=limited))
            return limited

    def _handle(self, client: socket.socket) -> None:
        backend: socket.socket | None = None
        try:
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = client.recv(65536)
                if not chunk:
                    return
                data += chunk
            head, _, rest = data.partition(b"\r\n\r\n")
            request_line, *header_lines = head.split(b"\r\n")
            method, _, target = request_line.decode("latin-1").partition(" ")
            headers = {}
            for line in header_lines:
                name, _, value = line.decode("latin-1").partition(":")
                headers[name.strip().lower()] = value.strip()
            if "upgrade" not in headers:
                length = int(headers.get("content-length", "0") or 0)
                while len(rest) < length:
                    chunk = client.recv(65536)
                    if not chunk:
                        break
                    rest += chunk
                path = target.split(" ", 1)[0].split("?", 1)[0]
                if self._classify(DoorRequest(method, path, headers, rest)):
                    client.sendall(self._response)
                    with contextlib.suppress(OSError):
                        client.shutdown(socket.SHUT_WR)
                    return
                header_lines = [
                    line
                    for line in header_lines
                    if not line.lower().startswith((b"connection:", b"keep-alive:"))
                ] + [b"Connection: close"]
            backend = socket.create_connection(self._backend)
            backend.sendall(b"\r\n".join([request_line, *header_lines]) + b"\r\n\r\n" + rest)
            upstream = threading.Thread(target=self._pipe, args=(client, backend), daemon=True)
            upstream.start()
            self._pipe(backend, client)
            upstream.join()
        except OSError:
            pass
        finally:
            for sock in (client, backend):
                if sock is not None:
                    with contextlib.suppress(OSError):
                        sock.close()

    @staticmethod
    def _pipe(src: socket.socket, dst: socket.socket) -> None:
        try:
            while data := src.recv(65536):
                dst.sendall(data)
        except OSError:
            # Either peer closing tears the pipe down; the caller closes both ends.
            pass
        finally:
            with contextlib.suppress(OSError):
                dst.shutdown(socket.SHUT_WR)

    def close(self) -> None:
        """Stop accepting connections."""
        self._server.shutdown()
        self._server.server_close()
