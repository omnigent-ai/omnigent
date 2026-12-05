"""E2E: host daemons back off from a rate-limited tunnel instead of retrying in lockstep.

Journey: several hosts are connected to a server behind a front door. The server
"restarts": every host tunnel gets a 1012 (service restart) close at the same instant,
and the front door then rate-limits the reconnect wave with HTTP 429. Most hosts are
told ``Retry-After: 6``; one gets ``Retry-After: 1``, what the platform's own limiter
sends, and one gets no hint.

Expected:
- Hosts closed at the same instant don't all reconnect at the same instant.
- A host told ``Retry-After`` never retries sooner than that.
- With a 1 s hint or none, the host backs off past its 3 s network-blip cap.
- Every host reconnects on its own once the limit lifts.

Run with::

    .venv/bin/python -m pytest tests/e2e/test_host_tunnel_rate_limit_backoff.py -v
"""

from __future__ import annotations

import contextlib
import itertools
import re
import socket
import socketserver
import struct
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

import httpx
import pytest

from tests._helpers.host import isolated_host
from tests.e2e.conftest import POLL_INTERVAL_S

_RETRY_AFTER_S = 6
# The platform limiter's hint: a floor for the wait, which must still back off.
_SHORT_RETRY_AFTER_S = 1
# Hosts told _RETRY_AFTER_S; two more get _SHORT_RETRY_AFTER_S and no Retry-After.
_HINTED_HOSTS = 3
# Long enough for a hint-less host to climb past the 3 s blip cap several times.
_LIMIT_WINDOW_S = 20.0
_RECOVERY_TIMEOUT_S = 60.0
# Upgrade timestamps come from one clock in this process; allow for its granularity.
_CLOCK_SLACK_S = 0.05
_TUNNEL_PATH = re.compile(r"^/v1/hosts/([^/?]+)/tunnel")
# The wait a host announces after the restart close, e.g. "1012 ... Reconnecting in 0.5s".
_RESTART_WAIT = re.compile(r"1012.*Reconnecting in ([0-9.]+)s")


def _frame_size(buffer: bytes) -> int | None:
    """Return the byte length of the WebSocket frame at the start of *buffer*, if complete."""
    if len(buffer) < 2:
        return None
    length, offset = buffer[1] & 0x7F, 2
    if length == 126:
        if len(buffer) < 4:
            return None
        length, offset = int.from_bytes(buffer[2:4], "big"), 4
    elif length == 127:
        if len(buffer) < 10:
            return None
        length, offset = int.from_bytes(buffer[2:10], "big"), 10
    if buffer[1] & 0x80:
        offset += 4
    size = offset + length
    return size if len(buffer) >= size else None


class _Tunnel:
    """One piped host tunnel; frames toward the host go out whole, so a close can follow."""

    def __init__(self, client: socket.socket, backend: socket.socket) -> None:
        self.client = client
        self.backend = backend
        self._send_lock = threading.Lock()
        self._closed = False

    def send(self, data: bytes) -> bool:
        with self._send_lock:
            if self._closed:
                return False
            self.client.sendall(data)
            return True

    def close_with(self, code: int, reason: str) -> None:
        """Send a server close frame between whole frames, then drop both sockets."""
        payload = struct.pack("!H", code) + reason.encode()
        with self._send_lock:
            if self._closed:
                return
            self._closed = True
            with contextlib.suppress(OSError):
                self.client.sendall(bytes([0x88, len(payload)]) + payload)
        threading.Timer(0.5, self._drop).start()

    def _drop(self) -> None:
        for sock in (self.client, self.backend):
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)


class _RateLimitingFrontDoor:
    """TCP front door for the live server that can restart and rate-limit host tunnels.

    While open, each connection is piped to the server; host tunnels are forwarded
    frame by frame toward the host. ``limit()`` closes every live tunnel with a real
    1012 frame at one instant, then answers each new request with HTTP 429 and
    ``Retry-After: 6`` or the host's own hint (``None``: no header). Every tunnel
    upgrade attempt is recorded with its arrival time.
    """

    def __init__(self, backend_host: str, backend_port: int) -> None:
        self._backend = (backend_host, backend_port)
        self._lock = threading.Lock()
        self._limited = False
        self._hints: dict[str, int | None] = {}
        self._tunnels: set[_Tunnel] = set()
        # (monotonic seconds, host id, answered status)
        self.attempts: list[tuple[float, str, int]] = []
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
        client.settimeout(None)
        request_line = head.split(b"\r\n", 1)[0].decode("latin-1", "replace")
        parts = request_line.split(" ")
        match = _TUNNEL_PATH.match(parts[1]) if len(parts) > 1 else None
        host_id = match.group(1) if match else None
        with self._lock:
            limited = self._limited
            hint = self._hints.get(host_id or "", _RETRY_AFTER_S)
            if host_id is not None:
                self.attempts.append((time.monotonic(), host_id, 429 if limited else 101))
        if limited:
            body = b'{"error":{"code":"rate_limited","message":"Too many requests."}}'
            headers = [
                b"HTTP/1.1 429 Too Many Requests",
                b"content-type: application/json",
                b"content-length: " + str(len(body)).encode(),
                b"connection: close",
            ]
            if hint is not None:
                headers.append(b"retry-after: " + str(hint).encode())
            with contextlib.suppress(OSError):
                client.sendall(b"\r\n".join(headers) + b"\r\n\r\n" + body)
            client.close()
            return
        try:
            backend = socket.create_connection(self._backend, timeout=10.0)
        except OSError:
            client.close()
            return
        backend.settimeout(None)
        tunnel = _Tunnel(client, backend) if host_id is not None else None
        if tunnel is not None:
            with self._lock:
                self._tunnels.add(tunnel)
        try:
            backend.sendall(head)
            target = self._pump_frames if tunnel is not None else self._pipe
            args = (tunnel,) if tunnel is not None else (backend, client)
            pump = threading.Thread(target=target, args=args, daemon=True)
            pump.start()
            self._pipe(client, backend)
            pump.join(timeout=5.0)
        except OSError:
            pass
        finally:
            if tunnel is not None:
                with self._lock:
                    self._tunnels.discard(tunnel)
            for sock in (client, backend):
                with contextlib.suppress(OSError):
                    sock.close()

    @staticmethod
    def _pipe(src: socket.socket, dst: socket.socket) -> None:
        try:
            while data := src.recv(65536):
                dst.sendall(data)
        except OSError:
            pass
        finally:
            with contextlib.suppress(OSError):
                dst.shutdown(socket.SHUT_WR)

    @staticmethod
    def _pump_frames(tunnel: _Tunnel) -> None:
        """Forward the upgrade response, then whole frames, from the server to the host."""
        buffer = b""
        upgraded = False
        try:
            while data := tunnel.backend.recv(65536):
                buffer += data
                if not upgraded:
                    end = buffer.find(b"\r\n\r\n")
                    if end < 0:
                        continue
                    if not tunnel.send(buffer[: end + 4]):
                        return
                    buffer, upgraded = buffer[end + 4 :], True
                while (size := _frame_size(buffer)) is not None:
                    if not tunnel.send(buffer[:size]):
                        return
                    buffer = buffer[size:]
        except OSError:
            pass

    def limit(self, *, hints: dict[str, int | None]) -> float:
        """Close every live tunnel with 1012 at one instant and start answering 429."""
        with self._lock:
            self._limited = True
            self._hints = dict(hints)
            tunnels = list(self._tunnels)
            closed_at = time.monotonic()
        for tunnel in tunnels:
            tunnel.close_with(1012, "service restart")
        return closed_at

    def open(self) -> float:
        with self._lock:
            self._limited = False
            return time.monotonic()

    def attempts_for(self, host_id: str, since: float) -> list[tuple[float, int]]:
        with self._lock:
            return [
                (at, status) for at, hid, status in self.attempts if hid == host_id and at >= since
            ]

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def _online_hosts(client: httpx.Client) -> set[str]:
    resp = client.get("/v1/hosts")
    if resp.status_code != 200:
        return set()
    return {h["host_id"] for h in resp.json().get("hosts", []) if h["status"] == "online"}


@pytest.mark.timeout(240)
# Released hosts before this fix retry early and in lockstep, so the compat run skips them.
@pytest.mark.min_runner_version("0.25.0")
def test_hosts_honor_retry_after_and_spread_reconnects_when_rate_limited(
    live_server: str,
    http_client: httpx.Client,
    tmp_path: Path,
    mock_llm_server_url: str,
) -> None:
    """Restart-closed, rate-limited hosts spread out, follow the hint and back off."""
    parsed = urlparse(live_server)
    assert parsed.hostname is not None and parsed.port is not None
    door = _RateLimitingFrontDoor(parsed.hostname, parsed.port)
    try:
        door_url = f"http://127.0.0.1:{door.port}"
        assert httpx.get(f"{door_url}/health", timeout=10.0).status_code == 200
        env = {
            "OPENAI_BASE_URL": f"{mock_llm_server_url}/v1",
            "OPENAI_API_KEY": "mock-key",
            # No runner launches here; skip each host's prewarmed runner zygote.
            "OMNIGENT_RUNNER_ZYGOTE": "0",
        }
        with contextlib.ExitStack() as stack:
            hosts = [
                stack.enter_context(isolated_host(tmp_path / f"host-{index}", door_url, env=env))
                for index in range(_HINTED_HOSTS + 2)
            ]
            ids = [host.host_id for host in hosts]
            short_hint_id, no_hint_id = ids[-2:]
            deadline = time.monotonic() + 90.0
            while not set(ids) <= _online_hosts(http_client):
                assert time.monotonic() < deadline, "hosts never came online via the front door"
                for host in hosts:
                    assert host.proc.poll() is None, host.log_path.read_text()[-2000:]
                time.sleep(POLL_INTERVAL_S)

            closed_at = door.limit(hints={short_hint_id: _SHORT_RETRY_AFTER_S, no_hint_id: None})
            time.sleep(_LIMIT_WINDOW_S)
            opened_at = door.open()

            deadline = opened_at + _RECOVERY_TIMEOUT_S
            while not set(ids) <= _online_hosts(http_client):
                assert time.monotonic() < deadline, (
                    "hosts did not reconnect after the limit lifted: "
                    f"online={_online_hosts(http_client)}, expected={ids}"
                )
                time.sleep(POLL_INTERVAL_S)
            for host in hosts:
                assert host.proc.poll() is None, (
                    f"host exited during the limit:\n{host.log_path.read_text()[-2000:]}"
                )

            history = {host_id: door.attempts_for(host_id, closed_at) for host_id in ids}
            # Positive evidence that the restart and the limit were exercised.
            for host_id, attempts in history.items():
                assert any(status == 429 for _at, status in attempts), (host_id, attempts)

            failures: list[str] = []
            # Each host's own announced wait; arrival times alone also carry scheduler noise.
            restart_waits = [
                float(match.group(1))
                for host in hosts
                if (match := _RESTART_WAIT.search(host.log_path.read_text()))
            ]
            assert len(restart_waits) == len(hosts), restart_waits
            if len(set(restart_waits)) == 1:
                first_reconnects = sorted(
                    attempts[0][0] - closed_at for attempts in history.values()
                )
                failures.append(
                    "hosts closed by one restart all waited the same "
                    f"{restart_waits[0]} s before reconnecting (arrived "
                    f"{[round(at, 3) for at in first_reconnects]} s after the close)"
                )
            hints = dict.fromkeys(ids[:-2], _RETRY_AFTER_S)
            hints[short_hint_id] = _SHORT_RETRY_AFTER_S
            for host_id, hint in hints.items():
                attempts = history[host_id]
                early = [
                    round(later - earlier, 2)
                    for (earlier, status), (later, _next) in itertools.pairwise(attempts)
                    if status == 429 and later - earlier < hint - _CLOCK_SLACK_S
                ]
                if early:
                    failures.append(
                        f"host {host_id[:8]} retried {early} s after a 429 that said "
                        f"Retry-After: {hint}"
                    )
            for host_id, told in (
                (short_hint_id, f"told Retry-After: {_SHORT_RETRY_AFTER_S}"),
                (no_hint_id, "without Retry-After"),
            ):
                gaps = [
                    later - earlier
                    for (earlier, status), (later, _next) in itertools.pairwise(history[host_id])
                    if status == 429
                ]
                if not gaps or max(gaps) < 5.0:
                    failures.append(
                        f"{told}, host {host_id[:8]} never backed off past its 3 s blip cap: "
                        f"gaps after 429s = {[round(gap, 2) for gap in gaps]} s"
                    )
            assert not failures, "\n".join(failures)
    finally:
        door.close()
