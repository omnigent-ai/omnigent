"""E2E: a busy server accepts a burst of new connections within a bound.

uvloop's libuv accepts one connection per loop wake. While real traffic keeps
every loop iteration busy, a burst of fresh connections (browsers and runner
or host tunnels reconnecting after a blip or a restart) waits one busy
iteration per connection in the kernel's listen queue: seconds, although each
request takes milliseconds once accepted and timer lag stays low.

The server is the real ``omnigent server`` with ``serving_capacity`` on (the
fix's ``accept_drain`` follows it; main has no such feature and serves the
same). Two client processes keep it busy with keep-alive clients polling
``GET /v1/sessions``, the web UI sidebar's read. ``serving_capacity`` would
also let identical in-flight polls share one read; these clients stand in for
many different users, whose polls are never shared, so the test turns that
sharing off (``OMNIGENT_POLL_SINGLE_FLIGHT=0``, on both sides). Then the test opens a burst of
fresh connections at once, sends ``GET /health`` on each and times connect to
first response byte. Every one must answer within the bound, and every load
client must keep completing requests while the burst is measured, so the pass
is not an idle-server pass.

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
from tests._helpers.polling import poll_until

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
# answers. Each line on stdin asks for the number of responses read so far;
# closing stdin stops the clients.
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

    def on_stdin():
        if sys.stdin.readline():
            print(done, flush=True)
        else:
            stop.set()

    loop.add_reader(sys.stdin.fileno(), on_stdin)
    print("ready", flush=True)
    await asyncio.gather(*(client(stop) for _ in range(conns)))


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


def _responses(loader: subprocess.Popen[str]) -> int:
    """How many responses *loader* has read so far."""
    assert loader.stdin is not None and loader.stdout is not None
    loader.stdin.write("?\n")
    loader.stdin.flush()
    return int(loader.stdout.readline())


def test_busy_server_accepts_a_connection_burst_promptly(tmp_path: Path) -> None:
    env = {"OMNIGENT_FEATURES": "serving_capacity", "OMNIGENT_POLL_SINGLE_FLIGHT": "0"}
    with isolated_local_server(tmp_path, env=env) as base_url:
        url = urlsplit(base_url)
        host, port = url.hostname or "127.0.0.1", url.port or 80
        with httpx.Client(base_url=base_url, trust_env=False, timeout=30) as api:
            listed = api.get("/v1/sessions", params={"visibility": "all"})
            assert listed.status_code == 200

        loaders = [
            subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    _LOAD_CLIENT,
                    host,
                    str(port),
                    str(_LOAD_CONNECTIONS_PER_PROCESS),
                    "/v1/sessions?visibility=all",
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
            # Steady state: every client process is getting answers.
            poll_until(lambda: all(_responses(loader) >= 200 for loader in loaders), timeout_s=60)
            before = [_responses(loader) for loader in loaders]
            burst_started = time.monotonic()
            waits = sorted(_burst_first_byte_s(host, port, _BURST, timeout_s=60))
            burst_s = time.monotonic() - burst_started
            # Requests the load completed while the burst was being measured.
            served = [
                _responses(loader) - start for loader, start in zip(loaders, before, strict=True)
            ]
        finally:
            for loader in loaders:
                try:
                    loader.communicate(timeout=30)  # closing stdin stops the clients
                except subprocess.TimeoutExpired:
                    pass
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
                    "load_responses_during_burst": served,
                }
            )
        )
        assert all(count > 0 for count in served), (
            f"a load client completed nothing during the burst: {served}"
        )
        assert worst <= _MAX_FIRST_BYTE_S, (
            f"{_BURST} new connections to a busy server: slowest first byte {worst:.2f} s "
            f"(p50 {p50:.2f} s, p99 {p99:.2f} s), bound {_MAX_FIRST_BYTE_S} s; "
            "connections are waiting in the listen queue"
        )
