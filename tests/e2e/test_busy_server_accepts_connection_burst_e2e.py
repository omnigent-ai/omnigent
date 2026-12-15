"""E2E: a busy server accepts a burst of new connections within a bound.

uvloop's libuv accepts one connection per loop wake. While real traffic keeps
every loop iteration busy, a burst of fresh connections (browsers and runner
or host tunnels reconnecting after a blip or a restart) waits one busy
iteration per connection in the kernel's listen queue: seconds, although each
request takes milliseconds once accepted and timer lag stays low.

The server is the real ``omnigent server``. Two client processes keep it busy
with keep-alive clients polling ``GET /v1/sessions``, the web UI sidebar's
read. Then the test opens a burst of fresh connections at once, sends
``GET /health`` on each and times connect to first response byte. Every one
must answer within the bound, and the load must still be running when the
burst lands, so the pass is not an idle-server pass.

Run: uv run --no-sync pytest tests/e2e/test_busy_server_accepts_connection_burst_e2e.py -v -s
"""

from __future__ import annotations

import json
import selectors
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest

from tests._helpers.live_server import isolated_local_server, terminate_process

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="uvloop (and its one-accept-per-wake rule) is POSIX-only"
)

_LOAD_PROCESSES = 2
_LOAD_CONNECTIONS_PER_PROCESS = 32
_BURST = 200
# Accepted promptly, the whole burst answers in well under a second on a
# loaded box. One accept per busy iteration takes several seconds.
_MAX_FIRST_BYTE_S = 2.0

# Keep-alive clients that each send the next request as soon as the last one
# answers; prints how many responses it read when stdin closes.
_LOAD_CLIENT = r"""
import asyncio, sys

host, port, conns, path = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), sys.argv[4]
request = f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n".encode()
done = 0


async def client(stop):
    global done
    reader, writer = await asyncio.open_connection(host, port)
    while not stop.is_set():
        writer.write(request)
        head = await reader.readuntil(b"\r\n\r\n")
        length = 0
        for line in head.split(b"\r\n"):
            if line.lower().startswith(b"content-length:"):
                length = int(line.split(b":", 1)[1])
        await reader.readexactly(length)
        if not head.startswith(b"HTTP/1.1 200"):
            raise SystemExit(f"load request failed: {head[:80]!r}")
        done += 1
    writer.close()


async def main():
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    loop.add_reader(sys.stdin.fileno(), stop.set)
    print("ready", flush=True)
    await asyncio.gather(*(client(stop) for _ in range(conns)))
    print(done, flush=True)


asyncio.run(main())
"""


def _burst_first_byte_s(host: str, port: int, count: int, timeout_s: float) -> list[float]:
    """Open ``count`` connections at once; return connect-to-first-byte per connection."""
    request = f"GET /health HTTP/1.1\r\nHost: {host}:{port}\r\nConnection: close\r\n\r\n".encode()
    selector = selectors.DefaultSelector()
    started: dict[socket.socket, float] = {}
    try:
        for _ in range(count):
            sock = socket.create_connection((host, port), timeout=5)
            # The handshake completes in the kernel; the request waits in the
            # socket until the server accepts and reads it.
            started[sock] = time.monotonic()
            sock.sendall(request)
            sock.setblocking(False)
            selector.register(sock, selectors.EVENT_READ)
        waits: list[float] = []
        deadline = time.monotonic() + timeout_s
        while len(waits) < count and time.monotonic() < deadline:
            for key, _ in selector.select(timeout=0.5):
                sock = key.fileobj
                assert isinstance(sock, socket.socket)
                first = sock.recv(64)
                waits.append(time.monotonic() - started[sock])
                assert first.startswith(b"HTTP/1.1 200"), first
                selector.unregister(sock)
        missing = count - len(waits)
        return waits + [float("inf")] * missing
    finally:
        selector.close()
        for sock in started:
            sock.close()


def test_busy_server_accepts_a_connection_burst_promptly(tmp_path: Path) -> None:
    with isolated_local_server(tmp_path) as base_url:
        url = urlsplit(base_url)
        host, port = url.hostname or "127.0.0.1", url.port or 80
        with httpx.Client(base_url=base_url, trust_env=False, timeout=30) as api:
            assert api.get("/v1/sessions").status_code == 200

        loaders = [
            subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    _LOAD_CLIENT,
                    host,
                    str(port),
                    str(_LOAD_CONNECTIONS_PER_PROCESS),
                    "/v1/sessions",
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
            )
            for _ in range(_LOAD_PROCESSES)
        ]
        try:
            for loader in loaders:
                assert loader.stdout is not None
                assert loader.stdout.readline().strip() == "ready"
            time.sleep(3.0)  # let the polling reach steady state
            burst_started = time.monotonic()
            waits = sorted(_burst_first_byte_s(host, port, _BURST, timeout_s=60))
            burst_s = time.monotonic() - burst_started
            for loader in loaders:
                assert loader.poll() is None, "load client exited before the burst finished"
        finally:
            served = []
            for loader in loaders:
                try:
                    # Closing stdin stops the client; it then prints its count.
                    out, _ = loader.communicate(timeout=30)
                    served.append(int(out.split()[-1]))
                except (subprocess.TimeoutExpired, ValueError, IndexError):
                    served.append(-1)
                finally:
                    terminate_process(loader)

        p50, p99, worst = waits[len(waits) // 2], waits[int(len(waits) * 0.99)], waits[-1]
        print(
            json.dumps(
                {
                    "label": "busy_server_connection_burst",
                    "burst": _BURST,
                    "first_byte_p50_s": round(p50, 3),
                    "first_byte_p99_s": round(p99, 3),
                    "first_byte_max_s": round(worst, 3),
                    "max_ms": round(worst * 1000, 1),
                    "burst_wall_s": round(burst_s, 3),
                    "load_responses": served,
                }
            )
        )
        assert all(count > 0 for count in served), f"load clients served nothing: {served}"
        assert worst <= _MAX_FIRST_BYTE_S, (
            f"{_BURST} new connections to a busy server: slowest first byte {worst:.2f} s "
            f"(p50 {p50:.2f} s, p99 {p99:.2f} s), bound {_MAX_FIRST_BYTE_S} s; "
            "connections are waiting in the listen queue"
        )
