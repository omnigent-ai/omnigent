"""E2E regression: a rate-limited runner token mint must not fail a new session's first turn.

A host-launched runner authenticates its server callbacks with a short-lived
owner token minted from ``POST /v1/runners/{id}/token``. When the server (or a
proxy in front of it) rate-limits that endpoint with HTTP 429, the runner must
wait the limit out: honor ``Retry-After`` when present, back off otherwise, and
deliver the session's first message once the limit lifts.

The reported failure: the runner treated the 429 as "no token", failed every
server request at once ("Could not load the agent spec (RequestError)"), re-sent
the mint on each request (about nine times in half a second, ignoring
``Retry-After``), and the session's first turn failed for good.

The test puts a real TCP proxy in front of the e2e ``live_server`` and connects
a real host daemon through it, so the host and every runner it launches reach
the server only through the proxy. Once armed, the proxy answers the mint route
with 429 for a window that starts at the first mint it sees, and forwards all
other traffic, tunnels included, unchanged. The test then creates a session on
that host and sends one message.

Run with::

    .venv/bin/python -m pytest tests/e2e/test_runner_token_mint_429_e2e.py -v
"""

from __future__ import annotations

import contextlib
import itertools
import json
import re
import socket
import socketserver
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import httpx
import pytest

from tests._helpers.host import isolated_host
from tests.e2e.conftest import (
    configure_mock_llm,
    lookup_agent_id,
    poll_session_until_terminal,
    send_user_message_to_session,
    upload_agent,
)
from tests.e2e.helpers import final_assistant_text

# How long the mint stays rate limited, counted from the first limited mint.
# Long enough that a runner which honors the limit must retry several times.
_LIMIT_WINDOW_S = 10.0

# Without Retry-After, clients back off starting around a second. Retrying a
# 429 sooner than this is hammering (the reported runner retried in ~0.01 s).
_MIN_RETRY_GAP_WITHOUT_HINT_S = 0.25

_MINT_ROUTE = re.compile(r"/v1/runners/(?P<runner_id>[^/?\s]+)/token")


@dataclass(frozen=True)
class _MintAttempt:
    """One ``POST /v1/runners/{id}/token`` request the proxy saw.

    :param at: Monotonic arrival time, e.g. ``12345.678``.
    :param runner_id: Runner id from the request path.
    :param limited: Whether the proxy answered it with 429.
    """

    at: float
    runner_id: str
    limited: bool


def _rate_limited_response(retry_after_s: int | None) -> bytes:
    """Build the proxy's 429 answer, with or without ``Retry-After``."""
    if retry_after_s is None:
        headers, body = b"", b"rate limited"
    else:
        headers = f"retry-after: {retry_after_s}\r\n".encode()
        body = json.dumps(
            {
                "error": {
                    "code": "rate_limited",
                    "message": f"Too many requests for runner_token; retry in {retry_after_s} s.",
                    "limit": {
                        "name": "runner_token",
                        "scope": "user",
                        "retry_after_s": retry_after_s,
                    },
                }
            }
        ).encode()
    return (
        b"HTTP/1.1 429 Too Many Requests\r\n"
        + headers
        + b"content-type: application/json\r\n"
        + f"content-length: {len(body)}\r\n".encode()
        + b"connection: close\r\n\r\n"
        + body
    )


class _MintLimitingProxy:
    """Forward TCP to the server, answering the runner token mint with 429 while armed.

    The proxy reads each connection's first request head. The runner sends
    every mint on a fresh connection, so each mint is the first request on its
    connection; anything else on that connection, and every other connection
    (HTTP and WebSocket alike), is piped byte for byte.
    """

    def __init__(
        self,
        backend_host: str,
        backend_port: int,
        *,
        retry_after_s: int | None,
        window_s: float,
    ) -> None:
        self._backend = (backend_host, backend_port)
        self._response = _rate_limited_response(retry_after_s)
        self._window_s = window_s
        self._armed = False
        self._first_limited_at: float | None = None
        self._attempts: list[_MintAttempt] = []
        self._lock = threading.Lock()
        proxy = self

        class _Handler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                proxy._handle(self.request)

        class _Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._server = _Server(("127.0.0.1", 0), _Handler)
        self.port: int = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def arm(self) -> None:
        """Start limiting: the window opens at the next mint."""
        with self._lock:
            self._armed = True

    def attempts(self) -> list[_MintAttempt]:
        """Return every mint request seen so far, in arrival order."""
        with self._lock:
            return list(self._attempts)

    def _record_mint(self, runner_id: str) -> bool:
        """Record one mint and decide whether to limit it."""
        now = time.monotonic()
        with self._lock:
            limited = self._armed and (
                self._first_limited_at is None or now < self._first_limited_at + self._window_s
            )
            if limited and self._first_limited_at is None:
                self._first_limited_at = now
            self._attempts.append(_MintAttempt(now, runner_id, limited))
            return limited

    def _handle(self, client: socket.socket) -> None:
        head = b""
        try:
            client.settimeout(30.0)
            while b"\r\n\r\n" not in head and len(head) < 65536:
                chunk = client.recv(65536)
                if not chunk:
                    break
                head += chunk
        except OSError:
            client.close()
            return
        method, _, rest = head.split(b"\r\n", 1)[0].decode("latin-1").partition(" ")
        route = _MINT_ROUTE.fullmatch(rest.split(" ", 1)[0].split("?", 1)[0])
        if method == "POST" and route is not None and self._record_mint(route["runner_id"]):
            with contextlib.suppress(OSError):
                client.sendall(self._response)
            client.close()
            return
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
            # Either peer closing tears the pipe down; the caller closes both ends.
            pass
        finally:
            with contextlib.suppress(OSError):
                dst.shutdown(socket.SHUT_WR)

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def _write_agent(tmp_path: Path) -> Path:
    """Create a minimal openai-agents agent that the mock model answers."""
    agent_dir = tmp_path / "mint-429-agent"
    agent_dir.mkdir()
    (agent_dir / "mint-429-agent.yaml").write_text(
        "\n".join(
            [
                "name: mint-429-agent",
                "description: Minimal agent for the runner token mint 429 e2e test.",
                "executor:",
                "  harness: openai-agents",
                "  model: gpt-5.4",
                "prompt: |",
                "  You are a terse smoke-test assistant.",
                "  Follow the user's instruction exactly.",
                "",
            ]
        )
    )
    return agent_dir


def _runner_log_tail(host_home: Path) -> str:
    """Return the tail of the host-launched runners' logs, for failure messages."""
    logs = sorted((host_home / ".omnigent" / "logs" / "runner").glob("runner-*.log"))
    return "\n".join(f"--- {log.name}\n{log.read_text(errors='replace')[-3000:]}" for log in logs)


@pytest.mark.timeout(180)
@pytest.mark.parametrize("retry_after_s", [3, None], ids=["retry-after-3s", "no-retry-after"])
def test_rate_limited_token_mint_does_not_fail_first_turn(
    live_server: str,
    http_client: httpx.Client,
    tmp_path: Path,
    mock_llm_server_url: str,
    retry_after_s: int | None,
) -> None:
    """A new session's first message completes after a mint rate limit lifts.

    Journey: a host behind a proxy launches a runner for a new session while
    the proxy rate-limits the runner token mint. Expected: the runner retries
    the mint no sooner than ``Retry-After`` (or with backoff when there is no
    hint), and the user's first message completes once the limit lifts, with
    no resend. Actual (bug): the turn fails in under a second with
    ``spec_resolver_failed``, after the runner re-sent the mint about nine
    times in half a second.
    """
    marker = f"MINT_429_FIRST_TURN_OK_{uuid.uuid4().hex}"
    configure_mock_llm(mock_llm_server_url, [{"text": marker}], match=marker)
    parsed = urlparse(live_server)
    assert parsed.hostname is not None and parsed.port is not None
    proxy = _MintLimitingProxy(
        parsed.hostname, parsed.port, retry_after_s=retry_after_s, window_s=_LIMIT_WINDOW_S
    )
    host_root = tmp_path / "host"
    try:
        with isolated_host(
            host_root,
            f"http://127.0.0.1:{proxy.port}",
            env={"OPENAI_BASE_URL": f"{mock_llm_server_url}/v1", "OPENAI_API_KEY": "mock-key"},
            ready=lambda host: host.wait_online(http_client, timeout=60),
        ) as host:
            agent_name = upload_agent(http_client, _write_agent(tmp_path))
            agent_id = lookup_agent_id(http_client, agent_name)
            workspace = tmp_path / "workspace"
            workspace.mkdir()

            proxy.arm()
            created = http_client.post(
                "/v1/sessions",
                json={"agent_id": agent_id, "host_id": host.host_id, "workspace": str(workspace)},
            )
            assert created.is_success, f"create failed: HTTP {created.status_code} {created.text}"
            session_id = created.json()["id"]
            response_id = send_user_message_to_session(
                http_client,
                session_id=session_id,
                content=f"Reply with exactly the literal string {marker} and nothing else.",
            )
            body = poll_session_until_terminal(
                http_client, session_id=session_id, response_id=response_id, timeout=120
            )
            runner_id = http_client.get(f"/v1/sessions/{session_id}").json().get("runner_id")
            runner_log = _runner_log_tail(host.home)
    finally:
        proxy.close()

    attempts = [attempt for attempt in proxy.attempts() if attempt.runner_id == runner_id]
    timeline = [
        f"+{attempt.at - attempts[0].at:6.2f}s {'429' if attempt.limited else 'forwarded'}"
        for attempt in attempts
    ]
    diagnostics = (
        f"\nrunner {runner_id} mint attempts:\n  "
        + "\n  ".join(timeline)
        + f"\nturn error: {body.get('error')}\n{runner_log}"
    )
    # Positive evidence: the session's own runner hit the rate-limited mint.
    assert any(attempt.limited for attempt in attempts), (
        "the session's runner never hit the rate-limited mint, so the test did not "
        f"exercise the reported path; all mints: {proxy.attempts()}" + diagnostics
    )

    failures = []
    # Symptoms 1 and 3: the first turn fails at once and never recovers.
    reply = final_assistant_text(body)
    if body["status"] != "completed" or marker not in reply:
        failures.append(
            f"the first turn did not complete on its own after the mint limit lifted: "
            f"status={body['status']!r}, reply={reply!r}"
        )
    # Symptom 2: each 429 is retried at once, ignoring Retry-After.
    retry_gaps = [
        later.at - earlier.at for earlier, later in itertools.pairwise(attempts) if earlier.limited
    ]
    min_gap = 0.9 * retry_after_s if retry_after_s is not None else _MIN_RETRY_GAP_WITHOUT_HINT_S
    if not retry_gaps:
        failures.append("the runner never retried the mint after its 429")
    elif min(retry_gaps) < min_gap:
        failures.append(
            f"the runner retried a 429 mint after {min(retry_gaps):.2f}s; expected at least "
            f"{min_gap:.2f}s (Retry-After: {retry_after_s})"
        )
    assert not failures, "\n".join(failures) + diagnostics
