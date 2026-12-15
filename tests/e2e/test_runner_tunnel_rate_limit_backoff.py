"""E2E: the runner tunnel backs off from rate limits and short-lived closes.

Journey: a runner is connected to a server behind a front door that starts limiting
tunnel reconnects in the three ways a limiter or load-shedding proxy does:

1. HTTP 429 with ``Retry-After: 6`` on the upgrade.
2. Accepting the upgrade, then closing with 1013 and a JSON ``retry_after_s: 6`` reason.
3. Accepting the upgrade, then closing normally (1000) 200 ms later.
4. HTTP 429 with ``Retry-After: 1``, what the platform's own limiter sends.

Expected: the runner waits at least the server's hint after 1, 2 and 4, its delay
keeps growing under 3 and 4 instead of restarting at 0.5 s after every short-lived
connection or settling at the 1 s hint, and it reconnects on its own once the limit
lifts.

Run with::

    .venv/bin/python -m pytest tests/e2e/test_runner_tunnel_rate_limit_backoff.py -v
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import itertools
import json
import re
import socket
import socketserver
import struct
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest

from tests._helpers.server_runner import ServerRunner, server_runner

_HINT_S = 6
# The platform limiter's hint: a floor for the wait, which must still back off.
_SHORT_HINT_S = 1
_HINTED_WINDOW_S = 16.0
_CLOSE_WINDOW_S = 20.0
_RECOVERY_TIMEOUT_S = 60.0
# Long enough for the runner to count the reconnected tunnel as healthy again.
_STABLE_S = 7.0
_CLOCK_SLACK_S = 0.05
_TUNNEL_PATH = re.compile(r"^/v1/runners/[^/?]+/tunnel")
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


@dataclass(frozen=True)
class _Limit:
    """How the front door answers tunnel upgrades: reject with *status*, or accept then close."""

    reject: bool
    retry_after_s: int | None = None
    status: int = 429
    close_code: int = 1000
    close_reason: str = ""
    close_after_s: float = 0.0


class _TunnelFrontDoor:
    """TCP front door for the server that can limit runner tunnel upgrades.

    Every connection is piped byte-for-byte to the server unless a limit is set and
    the request is a runner tunnel upgrade; then the door answers it itself, with a
    429 or with an accepted WebSocket it closes. ``limit()`` also severs every live
    tunnel at once. Each tunnel upgrade attempt is recorded with its arrival time.
    """

    def __init__(self, backend_port: int) -> None:
        self._backend_port = backend_port
        self._lock = threading.Lock()
        self._limit: _Limit | None = None
        self._live: set[socket.socket] = set()
        self.attempts: list[tuple[float, str]] = []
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
        lines = head.split(b"\r\n\r\n", 1)[0].decode("latin-1", "replace").split("\r\n")
        parts = lines[0].split(" ")
        tunnel = len(parts) > 1 and _TUNNEL_PATH.match(parts[1]) is not None
        with self._lock:
            limit = self._limit if tunnel else None
            if tunnel:
                outcome = (
                    "open" if limit is None else (str(limit.status) if limit.reject else "closed")
                )
                self.attempts.append((time.monotonic(), outcome))
        if limit is not None:
            headers = {
                name.strip().lower(): value.strip()
                for name, _, value in (line.partition(":") for line in lines[1:])
            }
            with contextlib.suppress(OSError):
                self._answer(client, limit, headers.get("sec-websocket-key", ""))
            client.close()
            return
        client.settimeout(None)
        try:
            backend = socket.create_connection(("127.0.0.1", self._backend_port), timeout=10.0)
        except OSError:
            client.close()
            return
        backend.settimeout(None)
        with self._lock:
            if tunnel:
                self._live.update((client, backend))
        try:
            backend.sendall(head)
            pump = threading.Thread(target=self._pipe, args=(backend, client), daemon=True)
            pump.start()
            self._pipe(client, backend)
            pump.join(timeout=5.0)
        except OSError:
            pass
        finally:
            with self._lock:
                self._live.discard(client)
                self._live.discard(backend)
            for sock in (client, backend):
                with contextlib.suppress(OSError):
                    sock.close()

    @staticmethod
    def _answer(client: socket.socket, limit: _Limit, key: str) -> None:
        if limit.reject and limit.status == 502:
            # What an ingress answers while the app behind it is down.
            body = b"Bad Gateway"
            lines = [
                b"HTTP/1.1 502 Bad Gateway",
                b"content-type: text/plain",
                b"content-length: " + str(len(body)).encode(),
                b"connection: close",
            ]
            client.sendall(b"\r\n".join(lines) + b"\r\n\r\n" + body)
            return
        if limit.reject:
            body = b'{"error":{"code":"rate_limited","message":"Too many requests."}}'
            lines = [
                b"HTTP/1.1 429 Too Many Requests",
                b"content-type: application/json",
                b"content-length: " + str(len(body)).encode(),
                b"connection: close",
            ]
            if limit.retry_after_s is not None:
                lines.append(b"retry-after: " + str(limit.retry_after_s).encode())
            client.sendall(b"\r\n".join(lines) + b"\r\n\r\n" + body)
            return
        accept = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode()).digest())
        client.sendall(
            b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
            b"Connection: Upgrade\r\nSec-WebSocket-Accept: " + accept + b"\r\n\r\n"
        )
        time.sleep(limit.close_after_s)
        payload = struct.pack("!H", limit.close_code) + limit.close_reason.encode()
        client.sendall(bytes([0x88, len(payload)]) + payload)
        # Let the runner answer the close handshake before the socket goes away.
        client.settimeout(2.0)
        with contextlib.suppress(OSError):
            client.recv(1024)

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

    def limit(self, limit: _Limit) -> float:
        """Apply *limit* to tunnel upgrades and sever the live tunnel at one instant."""
        with self._lock:
            self._limit = limit
            live = list(self._live)
            started = time.monotonic()
        for sock in live:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
        return started

    def lift(self) -> None:
        with self._lock:
            self._limit = None

    def attempts_between(self, start: float, end: float) -> list[tuple[float, str]]:
        with self._lock:
            return [(at, outcome) for at, outcome in self.attempts if start <= at <= end]

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def _runner_online(base_url: str, runner_id: str) -> bool:
    resp = httpx.get(f"{base_url}/v1/runners/{runner_id}/status", timeout=5.0)
    return resp.status_code == 200 and resp.json().get("online") is True


@pytest.mark.timeout(360)
# Released runners before this fix retry early, so the compat run skips them.
@pytest.mark.min_runner_version("0.26.0")
def test_runner_tunnel_honors_hints_and_backs_off_from_short_lived_closes(
    tmp_path: Path,
) -> None:
    """Rate-limited and short-lived tunnels slow the runner down until the limit lifts."""
    hint_reason = json.dumps(
        {"code": "rate_limited", "limit": "ws_connect", "retry_after_s": _HINT_S},
        separators=(",", ":"),
    )
    # (name, how the door limits, how long, the hint the runner is given)
    scenarios: list[tuple[str, _Limit, float, int | None]] = [
        (
            "429 + Retry-After",
            _Limit(reject=True, retry_after_s=_HINT_S),
            _HINTED_WINDOW_S,
            _HINT_S,
        ),
        (
            "1013 + retry_after_s",
            _Limit(reject=False, close_code=1013, close_reason=hint_reason, close_after_s=0.1),
            _HINTED_WINDOW_S,
            _HINT_S,
        ),
        ("1000 after 200 ms", _Limit(reject=False, close_after_s=0.2), _CLOSE_WINDOW_S, None),
        (
            "429 + Retry-After: 1",
            _Limit(reject=True, retry_after_s=_SHORT_HINT_S),
            _CLOSE_WINDOW_S,
            _SHORT_HINT_S,
        ),
    ]
    with server_runner(tmp_path / "stack") as stack:
        door = _TunnelFrontDoor(stack.port)
        try:
            stack.start_runner(env={"RUNNER_SERVER_URL": f"http://127.0.0.1:{door.port}"})
            assert _runner_online(stack.base_url, stack.runner_id)
            time.sleep(_STABLE_S)
            history: dict[str, list[tuple[float, str]]] = {}
            for name, limit, window_s, _hint_s in scenarios:
                started = door.limit(limit)
                time.sleep(window_s)
                door.lift()
                lifted = time.monotonic()
                deadline = lifted + _RECOVERY_TIMEOUT_S
                while not _runner_online(stack.base_url, stack.runner_id):
                    assert time.monotonic() < deadline, (
                        f"runner did not reconnect after the {name} limit lifted:\n"
                        f"{stack.log_tail()}"
                    )
                    time.sleep(0.5)
                history[name] = door.attempts_between(started, time.monotonic())
                assert stack.runner is not None and stack.runner.poll() is None, stack.log_tail()
                time.sleep(_STABLE_S)
        finally:
            door.close()

    failures: list[str] = []
    for name, _limit, _window_s, hint_s in scenarios:
        attempts = history[name]
        limited = [outcome for _at, outcome in attempts if outcome != "open"]
        # Positive evidence that this scenario's limit met the runner.
        assert limited, (name, attempts)
        assert attempts[-1][1] == "open", (name, attempts)
        gaps = [
            (round(later - earlier, 2), outcome)
            for (earlier, outcome), (later, _next) in itertools.pairwise(attempts)
        ]
        during = [gap for gap, outcome in gaps if outcome != "open"]
        if hint_s is not None:
            early = [gap for gap in during if gap < hint_s - _CLOCK_SLACK_S]
            if early:
                failures.append(f"{name}: retried {early} s after being told to wait {hint_s} s")
        # With no hint or a short one, the runner's own delay has to grow.
        if (hint_s is None or hint_s < 3) and (
            len(limited) > 10 or max(during, default=0.0) < 3.0
        ):
            failures.append(
                f"{name}: {len(limited)} limited attempts in {_CLOSE_WINDOW_S:.0f} s, "
                f"gaps {during} s; the delay never grew past 3 s"
            )
    assert not failures, "\n".join(failures)


# A long front-door outage: every tunnel upgrade is answered 502, as an ingress does
# while the app behind it is down.
_OUTAGE_S = 60.0
# Consecutive recycles the runner retries promptly before backing off.
_PROMPT_RECYCLES = 10
# The prompt recycle redial waits 0.5-3 s; a gap past this one came from the backoff.
_PROMPT_GAP_MAX_S = 3.0
_BACKOFF_GAP_MIN_S = 4.5
# The prompt cadence alone makes about 34 attempts in a minute; backing off makes about 18.
_OUTAGE_MAX_ATTEMPTS = 25
# The longest backed-off wait is 10 s plus 50% jitter.
_OUTAGE_RECOVERY_S = 20.0


def _wait_online(stack: ServerRunner, what: str) -> float:
    """Wait until the runner is online again; return when it was, on the monotonic clock."""
    deadline = time.monotonic() + _RECOVERY_TIMEOUT_S
    while not _runner_online(stack.base_url, stack.runner_id):
        assert time.monotonic() < deadline, (
            f"runner did not reconnect after {what}:\n{stack.log_tail()}"
        )
        time.sleep(0.1)
    return time.monotonic()


@pytest.mark.timeout(300)
# Released runners before this fix redial a sustained 502 promptly forever.
@pytest.mark.min_runner_version("0.26.0")
def test_runner_tunnel_backs_off_from_a_sustained_502_and_still_recycles_promptly(
    tmp_path: Path,
) -> None:
    """A minute of 502 upgrades slows the runner down; a lone 1012 recycle stays prompt."""
    with server_runner(tmp_path / "stack") as stack:
        door = _TunnelFrontDoor(stack.port)
        try:
            stack.start_runner(env={"RUNNER_SERVER_URL": f"http://127.0.0.1:{door.port}"})
            assert _runner_online(stack.base_url, stack.runner_id)
            time.sleep(_STABLE_S)

            started = door.limit(_Limit(reject=True, status=502))
            time.sleep(_OUTAGE_S)
            outage = door.attempts_between(started, time.monotonic())
            door.lift()
            lifted = time.monotonic()
            recovered = _wait_online(stack, "the 502 outage")
            assert stack.runner is not None and stack.runner.poll() is None, stack.log_tail()

            # Long enough to count as a healthy tunnel, which ends the recycle streak.
            time.sleep(_STABLE_S)
            kicked = door.limit(
                _Limit(reject=False, close_code=1012, close_reason="service restart")
            )
            deadline = kicked + 10.0
            while not [
                a for a in door.attempts_between(kicked, time.monotonic()) if a[1] != "open"
            ]:
                assert time.monotonic() < deadline, (
                    f"no tunnel attempt after the kick:\n{stack.log_tail()}"
                )
                time.sleep(0.02)
            door.lift()
            _wait_online(stack, "the 1012 recycle")
            kick = door.attempts_between(kicked, time.monotonic())
        finally:
            door.close()

    failed = [at for at, outcome in outage if outcome == "502"]
    gaps = [round(later - earlier, 2) for earlier, later in itertools.pairwise(failed)]
    prompt, backed_off = gaps[: _PROMPT_RECYCLES - 1], gaps[_PROMPT_RECYCLES:]
    failures: list[str] = []
    # Positive evidence that the outage met the runner, and that a short one is unchanged.
    if len(failed) <= _PROMPT_RECYCLES:
        failures.append(f"only {len(failed)} attempts met the outage: {gaps}")
    if any(gap > _PROMPT_GAP_MAX_S + 0.3 for gap in prompt):
        failures.append(f"the first {_PROMPT_RECYCLES} recycles were not prompt: {prompt}")
    if len(failed) > _OUTAGE_MAX_ATTEMPTS or max(backed_off, default=0.0) < _BACKOFF_GAP_MIN_S:
        failures.append(
            f"{len(failed)} attempts in {_OUTAGE_S:.0f} s of 502s; gaps after the "
            f"{_PROMPT_RECYCLES}th: {backed_off} s; the redial never backed off"
        )
    if recovered - lifted > _OUTAGE_RECOVERY_S:
        failures.append(f"back online {recovered - lifted:.1f} s after the outage lifted")
    closed = [at for at, outcome in kick if outcome == "closed"]
    reopened = [at for at, outcome in kick if outcome == "open" and closed and at > closed[0]]
    if not closed or not reopened or reopened[0] - closed[0] > _PROMPT_GAP_MAX_S + 0.3:
        failures.append(f"a 1012 recycle after a healthy tunnel was not prompt: {kick}")
    assert not failures, "\n".join(failures)
