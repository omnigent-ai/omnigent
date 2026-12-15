"""E2E: with ``transient_error_retries`` on, a runner rides out a gateway error on a read.

A host-launched runner fetches its session's agent spec
(``GET /v1/sessions/{id}/agent/contents``) through
:func:`omnigent.util.http_retry.wait_out_rate_limits` for a turn when it holds no current
copy, as on the first turn after the session's agent is reinstalled. During a server
rollout, the gateway in front of the server answers that read with a 502, or the
connection is reset before a response arrives. With the ``transient_error_retries``
feature on in the runner's process, the runner must wait the failure out within the
helper's budget and run the turn, as it already does for a 429, rather than fail the turn
and leave the message unanswered. With the feature off, the turn still fails at once, as
before.

The test puts a real TCP proxy in front of the e2e ``live_server`` and connects a real
host daemon through it, so the host and its runner reach the server only through the
proxy. The proxy forwards every plain HTTP request with ``Connection: close``, so it sees
each request's head, and pipes WebSocket upgrades (the tunnels) unchanged. While a fault
lasts, it answers the spec fetch with a 502 or resets the connection. A first turn shows
the path works; then the agent is edited and reinstalled, and a second turn is sent while
the spec fetch fails for 30 s.

Run with::

    .venv/bin/python -m pytest tests/e2e/test_runner_spec_fetch_transient_error_e2e.py -v
"""

from __future__ import annotations

import contextlib
import json
import re
import socket
import socketserver
import struct
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlparse

import httpx
import pytest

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

# Runners ride out a transient spec-fetch failure from 0.26.0; the runner-compat CI pins
# older ones. Reinstalling an agent through ``POST /v1/agents`` needs a 0.18.0 server.
pytestmark = [pytest.mark.min_runner_version("0.26.0"), pytest.mark.min_server_version("0.18.0")]

_FAULT_S = 30.0
_SPEC_FETCH = re.compile(r"/v1/sessions/(?P<session_id>[^/?\s]+)/agent/contents")
_CONNECTION_HEADERS = re.compile(
    rb"^(connection|keep-alive):[^\r\n]*\r\n", re.IGNORECASE | re.MULTILINE
)
_BAD_GATEWAY = json.dumps({"error": {"code": "unavailable", "message": "upstream unavailable"}})


def _bad_gateway_response() -> bytes:
    body = _BAD_GATEWAY.encode()
    return (
        b"HTTP/1.1 502 Bad Gateway\r\n"
        b"content-type: application/json\r\n"
        + f"content-length: {len(body)}\r\n".encode()
        + b"connection: close\r\n\r\n"
        + body
    )


class _FlakySpecFetchDoor:
    """Forward TCP to the server, failing the agent-spec fetch while a fault lasts.

    :param fault: ``"502"`` answers the fetch with a 502; ``"reset"`` resets the
        connection after reading the request, before any response.
    """

    def __init__(self, backend_host: str, backend_port: int, fault: str) -> None:
        self._backend = (backend_host, backend_port)
        self._fault = fault
        self._fault_ends_at = 0.0
        self._lock = threading.Lock()
        self.fetches: list[tuple[float, str, bool]] = []
        door = self

        class _Handler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                door._handle(self.request)

        class _Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._server = _Server(("127.0.0.1", 0), _Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def fail_for(self, duration_s: float) -> None:
        """Fail spec fetches for the next *duration_s* seconds."""
        with self._lock:
            self._fault_ends_at = time.monotonic() + duration_s

    def _fail(self, client: socket.socket) -> None:
        with contextlib.suppress(OSError):
            if self._fault == "502":
                client.sendall(_bad_gateway_response())
            else:
                # Linger 0: close() sends an RST, as a gateway dropping the connection does.
                client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        client.close()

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
                failing = time.monotonic() < self._fault_ends_at
                self.fetches.append((time.monotonic(), fetch["session_id"], failing))
            if failing:
                self._fail(client)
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


def _write_agent(root: Path) -> Path:
    """An openai-agents agent with a sub-agent tool, like the bundled hello_world example."""
    agent_dir = root / f"spec-5xx-agent-{uuid.uuid4().hex[:6]}"
    agent_dir.mkdir()
    (agent_dir / f"{agent_dir.name}.yaml").write_text(
        f"name: {agent_dir.name}\n"
        "prompt: Follow the user's instruction exactly.\n"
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
    """Install, or reinstall, *agent_dir* as the user's agent, as ``omnigent agent add`` does."""
    response = http_client.post(
        "/v1/agents",
        files={"bundle": ("agent.tar.gz", build_agent_bundle(agent_dir), "application/gzip")},
    )
    assert response.is_success, f"install failed: HTTP {response.status_code} {response.text}"
    return str(response.json()["id"])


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


def _turn_during_fault(
    *,
    fault: str,
    features: str | None,
    live_server: str,
    http_client: httpx.Client,
    tmp_path: Path,
    mock_llm_server_url: str,
) -> tuple[dict, float, list[float], str, str]:
    """Run a warm turn, reinstall the agent, then send a turn while its spec fetch fails.

    :returns: The held turn's response, seconds from the fault's start to its end, the
        times of the failed fetches, its marker, and the runner log's tail.
    """
    run = uuid.uuid4().hex[:8].upper()
    markers = {label: f"SPEC_5XX_{label}_{run}" for label in ("WARM", "HELD")}
    for marker in markers.values():
        configure_mock_llm(mock_llm_server_url, [{"text": marker}], match=marker)
    parsed = urlparse(live_server)
    assert parsed.hostname is not None and parsed.port is not None
    door = _FlakySpecFetchDoor(parsed.hostname, parsed.port, fault)
    env = {"OPENAI_BASE_URL": f"{mock_llm_server_url}/v1", "OPENAI_API_KEY": "mock-key"}
    if features is not None:
        env["OMNIGENT_FEATURES"] = features
    try:
        with isolated_host(
            tmp_path / "host",
            door.url,
            env=env,
            ready=lambda host: host.wait_online(http_client, timeout=60),
        ) as host:
            agent_dir = _write_agent(tmp_path)
            agent_id = _install(http_client, agent_dir)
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

            # Positive control: that first turn, whose spec fetch goes through, is answered.
            poll_until(lambda: _replied(http_client, session_id, markers["WARM"]), timeout_s=120)

            # The runner keeps the spec it loaded for that turn. Reinstalling the edited agent
            # gives the next turn a new revision, so the runner must fetch the spec again.
            spec = agent_dir / f"{agent_dir.name}.yaml"
            spec.write_text(spec.read_text().replace("exactly.", "exactly and briefly.", 1))
            assert _install(http_client, agent_dir) == agent_id

            door.fail_for(_FAULT_S)
            started = time.monotonic()
            held = _turn(http_client, session_id, markers["HELD"])
            answered_after_s = time.monotonic() - started
            runner_log = _runner_log_tail(host.home)
    finally:
        door.close()
    failed = [at - started for at, sid, failing in door.fetches if sid == session_id and failing]
    print(
        f"{fault} (features={features!r}): held turn {held['status']} after "
        f"{answered_after_s:.1f}s; {len(failed)} failed spec fetches at "
        f"{[round(at, 1) for at in failed]}; error={held.get('error')}"
    )
    assert failed, "the runner never hit the failing spec fetch" + runner_log[-3000:]
    return held, answered_after_s, failed, markers["HELD"], runner_log


@pytest.mark.timeout(300)
@pytest.mark.parametrize("fault", ["502", "reset"])
def test_turn_with_a_transient_spec_fetch_failure_is_answered_after_it_ends(
    fault: str,
    live_server: str,
    http_client: httpx.Client,
    tmp_path: Path,
    mock_llm_server_url: str,
) -> None:
    held, answered_after_s, _failed, marker, runner_log = _turn_during_fault(
        fault=fault,
        features="transient_error_retries",
        live_server=live_server,
        http_client=http_client,
        tmp_path=tmp_path,
        mock_llm_server_url=mock_llm_server_url,
    )
    reply = final_assistant_text(held)
    assert held["status"] == "completed" and marker in reply, (
        f"the turn failed while its spec fetch hit a {fault}, instead of waiting it out: "
        f"status={held['status']!r}, error={held.get('error')}, reply={reply!r}\n"
        + runner_log[-3000:]
    )
    # It waited the failure out rather than racing it.
    assert answered_after_s >= _FAULT_S - 1, answered_after_s


@pytest.mark.timeout(300)
def test_without_the_feature_a_spec_fetch_502_still_fails_the_turn(
    live_server: str,
    http_client: httpx.Client,
    tmp_path: Path,
    mock_llm_server_url: str,
) -> None:
    held, answered_after_s, failed, _marker, runner_log = _turn_during_fault(
        fault="502",
        features=None,
        live_server=live_server,
        http_client=http_client,
        tmp_path=tmp_path,
        mock_llm_server_url=mock_llm_server_url,
    )
    assert held["status"] != "completed", (
        f"the turn completed under a 502 with transient_error_retries off: {held.get('error')}\n"
        + runner_log[-3000:]
    )
    # The 502 isn't waited out: every failed fetch came well before the fault ended.
    assert max(failed) < _FAULT_S / 2, failed
    assert answered_after_s < _FAULT_S, answered_after_s
