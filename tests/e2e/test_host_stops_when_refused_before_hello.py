"""E2E: a host refused at admission stops, even when the server closes before reading its hello.

Journey: a host connects to a server through a front door that bans it the way the managed
server does. The door accepts the tunnel upgrade and, in the same write, sends the server's
non-retryable ``host.connection_error`` frame (stage ``admission``) and a 4004 close, then
holds the TCP connection open for 2 s. Every other request reaches the real server.

Expected: the host reads the server's reason and exits with ``HOST_FATAL_EXIT_CODE`` after
one attempt, instead of treating the close as a network drop and reconnecting forever.

Run with::

    .venv/bin/python -m pytest tests/e2e/test_host_stops_when_refused_before_hello.py -v
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import re
import socket
import socketserver
import struct
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

import pytest

from omnigent.host import HOST_FATAL_EXIT_CODE
from tests._helpers.host import isolated_host

_BAN = "Execution is temporarily disabled by an administrator."
_TUNNEL_PATH = re.compile(r"^/v1/hosts/[^/?]+/tunnel")
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
# How long the door keeps the TCP connection after its close frame, as the managed path does.
_HOLD_S = 2.0
_WATCH_S = 30.0


def _server_frame(opcode: int, payload: bytes) -> bytes:
    """Encode one unmasked server-to-client WebSocket frame."""
    size = len(payload)
    header = bytes([0x80 | opcode])
    header += bytes([size]) if size < 126 else bytes([126]) + struct.pack("!H", size)
    return header + payload


class _BanningFrontDoor:
    """TCP front door that refuses host tunnels at admission and pipes everything else.

    A tunnel upgrade gets the 101, the admission-error frame and a 4004 close in one write,
    so the close reaches the host before it sends its hello. Each upgrade is counted.
    """

    def __init__(self, backend_host: str, backend_port: int) -> None:
        self._backend = (backend_host, backend_port)
        self._lock = threading.Lock()
        self.upgrades = 0
        door = self

        class _Handler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                door._handle(self.request)

        class _Server(socketserver.ThreadingTCPServer):
            daemon_threads = True
            allow_reuse_address = True

        self._server = _Server(("127.0.0.1", 0), _Handler)
        self.port = self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def _handle(self, client: socket.socket) -> None:
        client.settimeout(10.0)
        head = b""
        try:
            while b"\r\n\r\n" not in head and len(head) < 65536:
                chunk = client.recv(65536)
                if not chunk:
                    return
                head += chunk
        except OSError:
            return
        lines = head.split(b"\r\n\r\n", 1)[0].decode("latin-1").split("\r\n")
        parts = lines[0].split(" ")
        headers = {
            key.strip().lower(): value.strip()
            for key, _, value in (line.partition(":") for line in lines[1:])
        }
        is_tunnel = (
            len(parts) > 1
            and _TUNNEL_PATH.match(parts[1]) is not None
            and headers.get("upgrade", "").lower() == "websocket"
        )
        if is_tunnel:
            self._refuse(client, headers.get("sec-websocket-key", ""))
            return
        self._pipe_to_backend(client, head)

    def _refuse(self, client: socket.socket, key: str) -> None:
        with self._lock:
            self.upgrades += 1
        accept = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode()).digest()).decode()
        refusal = json.dumps(
            {
                "kind": "host.connection_error",
                "stage": "admission",
                "error": _BAN,
                "retryable": False,
            }
        ).encode()
        response = (
            "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
        ).encode()
        response += _server_frame(0x1, refusal)
        response += _server_frame(0x8, struct.pack("!H", 4004) + _BAN.encode())
        with contextlib.suppress(OSError):
            client.sendall(response)
            time.sleep(_HOLD_S)
        client.close()

    def _pipe_to_backend(self, client: socket.socket, head: bytes) -> None:
        try:
            backend = socket.create_connection(self._backend, timeout=10.0)
        except OSError:
            client.close()
            return
        client.settimeout(None)
        backend.settimeout(None)

        def pump(src: socket.socket, dst: socket.socket) -> None:
            with contextlib.suppress(OSError):
                while data := src.recv(65536):
                    dst.sendall(data)
            with contextlib.suppress(OSError):
                dst.shutdown(socket.SHUT_WR)

        try:
            backend.sendall(head)
            reply = threading.Thread(target=pump, args=(backend, client), daemon=True)
            reply.start()
            pump(client, backend)
            reply.join(timeout=10.0)
        except OSError:
            pass
        finally:
            for sock in (client, backend):
                with contextlib.suppress(OSError):
                    sock.close()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@pytest.mark.timeout(120)
# Released hosts before this fix reconnect on this refusal, so the compat run skips them.
@pytest.mark.min_runner_version("0.25.0")
def test_host_refused_at_admission_stops_even_when_closed_before_its_hello(
    live_server: str,
    tmp_path: Path,
) -> None:
    """The host exits with its fatal code after one refused attempt and names the reason."""
    parsed = urlparse(live_server)
    assert parsed.hostname is not None and parsed.port is not None
    door = _BanningFrontDoor(parsed.hostname, parsed.port)
    try:
        door_url = f"http://127.0.0.1:{door.port}"
        # No runner launches here; skip the host's prewarmed runner zygote.
        env = {"OMNIGENT_RUNNER_ZYGOTE": "0"}
        with isolated_host(tmp_path / "host", door_url, env=env) as host:
            deadline = time.monotonic() + _WATCH_S
            while host.proc.poll() is None and time.monotonic() < deadline:
                time.sleep(0.25)
            exit_code = host.proc.poll()
            log = host.log_path.read_text(errors="replace")
    finally:
        door.close()

    # Positive evidence that the host reached the refusal.
    assert door.upgrades >= 1, log[-3000:]
    assert exit_code == HOST_FATAL_EXIT_CODE, (
        f"host exit code {exit_code} (None = still running) after {door.upgrades} tunnel "
        f"upgrades in {_WATCH_S:.0f} s; it never read the server's admission error:\n"
        f"{log[-3000:]}"
    )
    assert door.upgrades == 1, door.upgrades
    assert f"Host connection failed during admission: {_BAN}" in log, log[-3000:]
