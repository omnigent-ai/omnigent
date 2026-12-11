"""Ingress proxy that rate-limits runner tunnel upgrades, leaving other traffic alone."""

from __future__ import annotations

import contextlib
import math
import re
import socket
import socketserver
import threading
import time

_RUNNER_TUNNEL_PATH = re.compile(r"^/v1/runners/[^/?]+/tunnel(?:\?|$)")


class RunnerTunnelLimiter:
    """TCP proxy in front of a server that can rate-limit runner tunnel upgrades.

    Forwards every connection byte for byte. During a limit it answers runner
    tunnel WebSocket upgrades with 429 and a ``Retry-After`` for the rest of the
    limit, or a fixed one; starting one also drops the open runner tunnels. Host
    tunnels and plain HTTP pass through, so a host stays connected while its
    runners can't. ``upgrades`` records each runner tunnel upgrade as
    ``(monotonic time, throttled)``.

    :param backend_host: Server host, e.g. ``"127.0.0.1"``.
    :param backend_port: Server port, e.g. ``18501``.
    """

    def __init__(self, backend_host: str, backend_port: int) -> None:
        self._backend = (backend_host, backend_port)
        self._lock = threading.Lock()
        self._limit_ends_at = 0.0
        self._retry_after_s: int | None = None
        self._runner_tunnels: set[socket.socket] = set()
        self.throttled_upgrades = 0
        self.upgrades: list[tuple[float, bool]] = []
        proxy = self

        class _Handler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                proxy._handle(self.request)

        class _Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._server = _Server(("127.0.0.1", 0), _Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @staticmethod
    def _close(sock: socket.socket) -> None:
        with contextlib.suppress(OSError):
            sock.shutdown(socket.SHUT_RDWR)
        with contextlib.suppress(OSError):
            sock.close()

    def _pipe(self, source: socket.socket, destination: socket.socket) -> None:
        try:
            while chunk := source.recv(65536):
                destination.sendall(chunk)
        except OSError:
            pass  # a dropped tunnel or teardown closed a socket mid-read
        finally:
            self._close(source)
            self._close(destination)

    def _handle(self, client: socket.socket) -> None:
        head = b""
        client.settimeout(30.0)
        with contextlib.suppress(OSError):
            while b"\r\n\r\n" not in head and len(head) < 65536 and (chunk := client.recv(65536)):
                head += chunk
        request_line = head.split(b"\r\n", 1)[0].decode("latin-1").split(" ")
        runner_tunnel = (
            len(request_line) > 1
            and _RUNNER_TUNNEL_PATH.match(request_line[1]) is not None
            and b"upgrade: websocket" in head.lower()
        )
        with self._lock:
            now = time.monotonic()
            remaining_s = self._limit_ends_at - now
            throttled = runner_tunnel and remaining_s > 0
            self.throttled_upgrades += throttled
            if runner_tunnel:
                self.upgrades.append((now, throttled))
            retry_after_s = (
                self._retry_after_s if self._retry_after_s is not None else math.ceil(remaining_s)
            )
        if throttled:
            body = b'{"error":{"code":"rate_limited","message":"too many runner tunnel upgrades"}}'
            with contextlib.suppress(OSError):
                client.sendall(
                    b"HTTP/1.1 429 Too Many Requests\r\nRetry-After: %d\r\n"
                    b"Content-Type: application/json\r\nContent-Length: %d\r\n"
                    b"Connection: close\r\n\r\n%s" % (retry_after_s, len(body), body)
                )
            self._close(client)
            return
        try:
            upstream = socket.create_connection(self._backend, timeout=10.0)
        except OSError:
            self._close(client)
            return
        client.settimeout(None)
        upstream.settimeout(None)
        tracked = {client, upstream} if runner_tunnel else set()
        with self._lock:
            self._runner_tunnels |= tracked
        try:
            upstream.sendall(head)
            forward = threading.Thread(target=self._pipe, args=(client, upstream), daemon=True)
            forward.start()
            self._pipe(upstream, client)
            forward.join(timeout=1.0)
        except OSError:
            self._close(client)
            self._close(upstream)
        finally:
            with self._lock:
                self._runner_tunnels -= tracked

    def limit_runner_tunnels(self, duration_s: float, *, retry_after_s: int | None = None) -> None:
        """Drop the open runner tunnels and reject their upgrades for *duration_s*.

        :param retry_after_s: A fixed ``Retry-After`` for each refusal, as a platform
            limiter sends, e.g. ``2``; by default the rest of the limit.
        """
        with self._lock:
            self._limit_ends_at = time.monotonic() + duration_s
            self._retry_after_s = retry_after_s
            live = list(self._runner_tunnels)
        for sock in live:
            self._close(sock)

    def close(self) -> None:
        """End any limit, drop open runner tunnels and stop the proxy."""
        self.limit_runner_tunnels(0)
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5.0)
