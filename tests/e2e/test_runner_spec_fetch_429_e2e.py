"""E2E: a turn whose agent-spec fetch is rate limited is answered once the limit lifts.

A host-launched runner keeps the agent spec its session started with, and fetches
it again (``GET /v1/sessions/{id}/agent/contents``) for a turn whose agent revision
changed, as after the agent is reinstalled. When the server, or a proxy in front of
it, rate limits that fetch with HTTP 429, the runner must wait the limit out and run
the turn, rather than fail the turn and leave the message unanswered.

The test puts a real TCP proxy in front of the e2e ``live_server`` and connects a
real host daemon through it, so the host and its runner reach the server only
through the proxy. The proxy forwards every plain HTTP request with
``Connection: close``, so it sees each request's head, and pipes WebSocket
upgrades (the tunnels) unchanged. While a limit lasts, it answers the spec fetch
with 429 and ``Retry-After: 1``. A first turn shows the path works; the agent is
then reinstalled, and a second turn is sent while the spec fetch is limited for 20 s.

Run with::

    .venv/bin/python -m pytest tests/e2e/test_runner_spec_fetch_429_e2e.py -v
"""

from __future__ import annotations

import contextlib
import json
import re
import socket
import socketserver
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlparse

import httpx
import pytest

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.host import isolated_host
from tests._helpers.polling import poll_until
from tests.e2e.conftest import (
    build_agent_bundle,
    configure_mock_llm,
    poll_session_until_terminal,
    send_user_message_to_session,
)
from tests.e2e.helpers import final_assistant_text
from tests.e2e.test_runner_token_mint_429_e2e import _runner_log_tail

pytestmark = [
    # Runners wait out a rate-limited spec fetch from 0.26.0; the runner-compat CI pins older ones.
    pytest.mark.min_runner_version("0.26.0"),
    # The agent is installed and reinstalled with POST /v1/agents, which servers have from 0.18.0.
    pytest.mark.min_server_version("0.18.0"),
]

_LIMIT_S = 20.0
_RETRY_AFTER_S = 1
_SPEC_FETCH = re.compile(r"/v1/sessions/(?P<session_id>[^/?\s]+)/agent/contents")
_CONNECTION_HEADERS = re.compile(
    rb"^(connection|keep-alive):[^\r\n]*\r\n", re.IGNORECASE | re.MULTILINE
)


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


class _SpecFetchLimiter:
    """Forward TCP to the server, answering the agent-spec fetch with 429 while a limit lasts."""

    def __init__(self, backend_host: str, backend_port: int) -> None:
        self._backend = (backend_host, backend_port)
        self._limit_ends_at = 0.0
        self._lock = threading.Lock()
        self.fetches: list[tuple[float, str, bool]] = []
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

    def limit(self, duration_s: float) -> None:
        """Answer spec fetches with 429 for the next *duration_s* seconds."""
        with self._lock:
            self._limit_ends_at = time.monotonic() + duration_s

    def _handle(self, client: socket.socket) -> None:
        head = b""
        with contextlib.suppress(OSError):
            client.settimeout(30.0)
            while b"\r\n\r\n" not in head and len(head) < 65536 and (chunk := client.recv(65536)):
                head += chunk
        method, _, rest = head.split(b"\r\n", 1)[0].decode("latin-1").partition(" ")
        fetch = _SPEC_FETCH.fullmatch(rest.split(" ", 1)[0].split("?", 1)[0])
        if method == "GET" and fetch is not None:
            with self._lock:
                limited = time.monotonic() < self._limit_ends_at
                self.fetches.append((time.monotonic(), fetch["session_id"], limited))
            if limited:
                with contextlib.suppress(OSError):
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


def _write_agent(agent_dir: Path, prompt: str) -> Path:
    """An openai-agents agent with a sub-agent tool, like the bundled hello_world example."""
    agent_dir.mkdir(exist_ok=True)
    (agent_dir / f"{agent_dir.name}.yaml").write_text(
        f"name: {agent_dir.name}\n"
        f"prompt: {prompt}\n"
        "executor:\n"
        "  harness: openai-agents\n"
        "  model: gpt-5.4\n"
        "tools:\n"
        "  researcher:\n"
        "    type: agent\n"
        "    prompt: You research questions and report findings.\n"
        "    executor:\n"
        "      harness: openai-agents\n"
        "      model: gpt-5.4\n"
    )
    return agent_dir


def _install(http_client: httpx.Client, agent_dir: Path) -> str:
    """Install (or reinstall) *agent_dir* as the caller's agent; return its id."""
    response = http_client.post(
        "/v1/agents",
        headers={"Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
        files={"bundle": ("agent.tar.gz", build_agent_bundle(agent_dir), "application/gzip")},
    )
    assert response.is_success, f"install failed: HTTP {response.status_code} {response.text}"
    return response.json()["id"]


def _message(marker: str) -> dict[str, object]:
    text = f"Reply with exactly the literal string {marker} and nothing else."
    return {
        "type": "message",
        "data": {"role": "user", "content": [{"type": "input_text", "text": text}]},
    }


def _replied(http_client: httpx.Client, session_id: str, marker: str) -> bool:
    session = http_client.get(f"/v1/sessions/{session_id}").json()
    return session.get("status") == "idle" and any(
        (item.get("data") or {}).get("role") == "assistant" and marker in json.dumps(item)
        for item in session.get("items", [])
    )


def _turn(http_client: httpx.Client, session_id: str, marker: str) -> dict:
    response_id = send_user_message_to_session(
        http_client,
        session_id=session_id,
        content=f"Reply with exactly the literal string {marker} and nothing else.",
    )
    return poll_session_until_terminal(
        http_client, session_id=session_id, response_id=response_id, timeout=150
    )


@pytest.mark.timeout(300)
def test_turn_with_a_rate_limited_spec_fetch_is_answered_after_the_limit(
    live_server: str,
    http_client: httpx.Client,
    tmp_path: Path,
    mock_llm_server_url: str,
) -> None:
    run = uuid.uuid4().hex[:8].upper()
    markers = {label: f"SPEC_429_{label}_{run}" for label in ("WARM", "HELD")}
    for marker in markers.values():
        configure_mock_llm(mock_llm_server_url, [{"text": marker}], match=marker)
    parsed = urlparse(live_server)
    assert parsed.hostname is not None and parsed.port is not None
    proxy = _SpecFetchLimiter(parsed.hostname, parsed.port)
    try:
        with isolated_host(
            tmp_path / "host",
            proxy.url,
            env={"OPENAI_BASE_URL": f"{mock_llm_server_url}/v1", "OPENAI_API_KEY": "mock-key"},
            ready=lambda host: host.wait_online(http_client, timeout=60),
        ) as host:
            agent_dir = tmp_path / f"spec-429-agent-{uuid.uuid4().hex[:6]}"
            agent_id = _install(
                http_client, _write_agent(agent_dir, "Follow the user's instruction exactly.")
            )
            workspace = tmp_path / "workspace"
            workspace.mkdir()
            # The session starts with its first message, as the web composer's new chat does.
            created = http_client.post(
                "/v1/sessions",
                json={
                    "agent_id": agent_id,
                    "host_id": host.host_id,
                    "workspace": str(workspace),
                    "initial_items": [_message(markers["WARM"])],
                },
            )
            assert created.is_success, f"create failed: HTTP {created.status_code} {created.text}"
            session_id = created.json()["id"]

            # Positive control: that first turn, with no limit in the way, is answered.
            poll_until(lambda: _replied(http_client, session_id, markers["WARM"]), timeout_s=120)

            # The runner keeps the spec its session started with; a reinstall gives the agent
            # a new revision, so the next turn has to fetch the bundle again.
            reinstalled = _install(
                http_client, _write_agent(agent_dir, "Follow the user's instructions exactly.")
            )
            assert reinstalled == agent_id
            proxy.limit(_LIMIT_S)
            limited_at = time.monotonic()
            held = _turn(http_client, session_id, markers["HELD"])
            answered_after_s = time.monotonic() - limited_at
            runner_log = _runner_log_tail(host.home)
    finally:
        proxy.close()

    limited = [at for at, sid, was_limited in proxy.fetches if sid == session_id and was_limited]
    reply = final_assistant_text(held)
    print(
        f"held turn: status={held['status']} after {answered_after_s:.1f}s; "
        f"{len(limited)} spec fetches answered 429; error={held.get('error')}"
    )
    assert limited, "the runner never hit the rate-limited spec fetch" + runner_log[-3000:]
    assert held["status"] == "completed" and markers["HELD"] in reply, (
        f"the turn failed while its spec fetch was rate limited, instead of waiting it out: "
        f"status={held['status']!r}, error={held.get('error')}, reply={reply!r}\n"
        + runner_log[-3000:]
    )
    # It waited out the limit rather than racing it.
    assert answered_after_s >= _LIMIT_S - 1, answered_after_s
