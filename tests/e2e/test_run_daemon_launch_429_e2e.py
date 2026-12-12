"""E2E: ``omnigent run`` waits out a rate-limited runner launch on this machine's host.

``omnigent run <agent.yaml> --server <url> -p TEXT`` uploads the agent as a session
and has the server launch a runner on this machine's host daemon
(``POST /v1/hosts/{id}/runners``). It then polls ``GET /v1/runners/{id}/status``
until the runner's tunnel is up. When the server, or a proxy in front of it, rate
limits those requests with HTTP 429, the run must wait the limit out, honoring
``Retry-After``, and then answer. It must not fail on the first 429 and tell the user
to stop their host processes.

The test runs a real ``omnigent host`` and the real ``omnigent run`` CLI in one
isolated home, so the CLI treats that host as this machine's. Both reach the e2e
``live_server`` only through a real TCP proxy. The proxy forwards each plain HTTP
request with ``Connection: close``, so it sees every request head, and pipes WebSocket
upgrades (the tunnels) unchanged. The first request on the limited route opens a 10 s
window, and the proxy answers every request on that route with 429 and
``Retry-After: 2`` until the window closes.

Run with::

    .venv/bin/python -m pytest tests/e2e/test_run_daemon_launch_429_e2e.py -v
"""

from __future__ import annotations

import contextlib
import itertools
import json
import re
import socket
import socketserver
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlparse

import httpx
import pytest
import yaml

from tests._helpers.host import isolated_host
from tests._helpers.live_server import isolated_process_env
from tests.e2e.conftest import configure_mock_llm

# The CLI waits out a rate-limited runner launch from 0.26.0; the runner-compat CI pins
# older hosts and runners.
pytestmark = pytest.mark.min_runner_version("0.26.0")

_RETRY_AFTER_S = 2
_WINDOW_S = 10.0
_LAUNCH = ("POST", re.compile(r"/v1/hosts/[^/?\s]+/runners"))
_STATUS = ("GET", re.compile(r"/v1/runners/[^/?\s]+/status"))
_RETRY_LINE = re.compile(r"Rate limited by the server; retrying in \d+ s\.")
_STALE_HOST_HINT = "stale host processes may be the cause"
_CLI = [sys.executable, "-c", "from omnigent.cli import main\n\nmain()\n"]
_CONNECTION_HEADERS = re.compile(
    rb"^(connection|keep-alive):[^\r\n]*\r\n", re.IGNORECASE | re.MULTILINE
)
_CONTENT_LENGTH = re.compile(rb"^content-length:\s*(\d+)\s*$", re.IGNORECASE | re.MULTILINE)


def _rate_limited_response() -> bytes:
    body = json.dumps(
        {
            "error": {
                "code": "rate_limited",
                "message": f"Too many requests; retry in {_RETRY_AFTER_S} s.",
                "limit": {"name": "requests", "scope": "user", "retry_after_s": _RETRY_AFTER_S},
            }
        }
    ).encode()
    return (
        b"HTTP/1.1 429 Too Many Requests\r\n"
        + f"retry-after: {_RETRY_AFTER_S}\r\n".encode()
        + b"content-type: application/json\r\n"
        + f"content-length: {len(body)}\r\n".encode()
        + b"connection: close\r\n\r\n"
        + body
    )


class _RouteLimiter:
    """Forward TCP to the server, answering one route with 429 for a window after its first use."""

    def __init__(
        self, backend_host: str, backend_port: int, route: tuple[str, re.Pattern[str]]
    ) -> None:
        self._backend = (backend_host, backend_port)
        self._method, self._path = route
        self._window_ends_at: float | None = None
        self._lock = threading.Lock()
        # (when, refused) for every request on the route.
        self.requests: list[tuple[float, bool]] = []
        proxy = self

        class _Handler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                proxy._handle(self.request)

        class _Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._server = _Server(("127.0.0.1", 0), _Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    @property
    def refused(self) -> list[float]:
        with self._lock:
            return [at for at, refused in self.requests if refused]

    @property
    def window_ends_at(self) -> float | None:
        with self._lock:
            return self._window_ends_at

    def _handle(self, client: socket.socket) -> None:
        head = b""
        with contextlib.suppress(OSError):
            client.settimeout(30.0)
            while b"\r\n\r\n" not in head and len(head) < 65536 and (chunk := client.recv(65536)):
                head += chunk
        method, _, rest = head.split(b"\r\n", 1)[0].decode("latin-1").partition(" ")
        path = rest.split(" ", 1)[0].split("?", 1)[0]
        if method == self._method and self._path.fullmatch(path):
            now = time.monotonic()
            with self._lock:
                if self._window_ends_at is None:
                    self._window_ends_at = now + _WINDOW_S
                refused = now < self._window_ends_at
                self.requests.append((now, refused))
            if refused:
                # Read the whole body first: closing with unread bytes resets the
                # connection, and the client would see a reset instead of the 429.
                headers, _, body = head.partition(b"\r\n\r\n")
                length = _CONTENT_LENGTH.search(headers)
                with contextlib.suppress(OSError):
                    while length is not None and len(body) < int(length[1]):
                        if not (chunk := client.recv(65536)):
                            break
                        body += chunk
                    client.sendall(_rate_limited_response())
                client.close()
                return
        if b"upgrade: websocket" not in head.lower():
            # One request per connection, so the next request's head comes to us too.
            headers, sep, body = head.partition(b"\r\n\r\n")
            line, _, fields = headers.partition(b"\r\n")
            fields = _CONNECTION_HEADERS.sub(b"", fields + b"\r\n")
            head = line + b"\r\n" + fields + b"connection: close" + sep + body
        try:
            backend = socket.create_connection(self._backend, timeout=10.0)
        except OSError:
            client.close()
            return
        try:
            client.settimeout(None)
            backend.settimeout(None)
            backend.sendall(head)
            upstream = threading.Thread(target=self._pipe, args=(client, backend), daemon=True)
            upstream.start()
            self._pipe(backend, client)
            upstream.join()
        except OSError:
            pass
        finally:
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

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def _write_agent(tmp_path: Path, mock_llm_server_url: str) -> tuple[Path, str]:
    """An openai-agents agent on the mock LLM; returns its YAML and its reply marker."""
    suffix = uuid.uuid4().hex[:8]
    model = f"mock-launch-{suffix}"
    marker = f"LAUNCH_429_OK_{suffix}"
    configure_mock_llm(mock_llm_server_url, [{"text": marker}] * 4, key=model)
    agent_yaml = tmp_path / f"launch-429-{suffix}.yaml"
    agent_yaml.write_text(
        yaml.safe_dump(
            {
                "name": f"launch-429-{suffix}",
                "prompt": "You are a terse test assistant.",
                "executor": {
                    "harness": "openai-agents",
                    "model": model,
                    "profile": "",
                    "auth": {
                        "type": "api_key",
                        "api_key": "mock-key",
                        "base_url": f"{mock_llm_server_url}/v1",
                    },
                },
            }
        )
    )
    return agent_yaml, marker


@pytest.mark.timeout(420)
@pytest.mark.parametrize("route", [_LAUNCH, _STATUS], ids=["launch", "status-poll"])
def test_run_waits_out_a_rate_limited_runner_launch(
    live_server: str,
    http_client: httpx.Client,
    tmp_path: Path,
    mock_llm_server_url: str,
    route: tuple[str, re.Pattern[str]],
) -> None:
    agent_yaml, marker = _write_agent(tmp_path, mock_llm_server_url)
    parsed = urlparse(live_server)
    assert parsed.hostname is not None and parsed.port is not None
    proxy = _RouteLimiter(parsed.hostname, parsed.port, route)
    try:
        with isolated_host(
            tmp_path / "host",
            proxy.url,
            command=[*_CLI, "host", "--server", proxy.url, "--no-open", "--non-interactive"],
            env={"TERM": "dumb", "OPENAI_API_KEY": "mock-key"},
            ready=lambda host: host.wait_online(http_client, timeout=90),
        ) as host:
            # The CLI shares the host's home, so that host is this machine's.
            started = time.monotonic()
            proc = subprocess.run(
                [*_CLI, "run", "--server", proxy.url, str(agent_yaml), "-p", "hi"],
                env=isolated_process_env(host.home, {"TERM": "dumb"}, None),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=300,
            )
            elapsed = time.monotonic() - started
            host_log = host.log_path.read_text(errors="replace")
    finally:
        proxy.close()

    output = proc.stdout + proc.stderr
    refused = proxy.refused
    sent = [at for at, was_refused in proxy.requests if not was_refused]
    gaps = [round(b - a, 2) for a, b in itertools.pairwise([*refused, *sent[:1]])]
    print(
        f"{route[0]} {route[1].pattern}: exit {proc.returncode} in {elapsed:.1f}s; "
        f"{len(refused)} refused (gaps to the next send {gaps} s), {len(sent)} sent after\n"
        + output
    )
    assert refused, "the run never reached the rate-limited route:\n" + output + host_log[-3000:]
    assert _STALE_HOST_HINT not in output, (
        f"a 429 was answered with host-restart advice:\n{output}"
    )
    assert proc.returncode == 0, f"the run failed instead of waiting out the 429:\n{output}"
    assert marker in proc.stdout, output
    # Every re-send waited at least the server's Retry-After, and the user was told.
    assert all(gap >= _RETRY_AFTER_S - 0.05 for gap in gaps), gaps
    assert _RETRY_LINE.search(proc.stderr), output
    assert "Traceback (most recent call last)" not in output, output
