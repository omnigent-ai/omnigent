"""E2E: an agent's peer message or new child session survives a short rate limit on the write.

A real host daemon and the runners it launch reach the e2e ``live_server`` through an
in-test front door; the mock LLM scripts the agent's tool calls. While armed, the door
answers one runner write with HTTP 429 and ``Retry-After`` for 20 s, counted from the
first request it refuses, the way a server or platform rate limiter would. A 429 means the
server did not take the request, so the runner can wait it out and send it again:

- ``sys_session_message``: the sender's ``POST /v1/sessions/{target}/events``. The target
  gets the message once, after the limit lifts, and the tool reports it queued.
- ``sys_session_create``: the child create ``POST /v1/sessions``. One child session is
  created after the limit lifts, and the tool returns its id.

Each re-send waits at least the server's ``Retry-After``.

Run with::

    .venv/bin/python -m pytest tests/e2e/test_session_tools_rate_limited_e2e.py -v --timeout 600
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
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import httpx
import pytest

from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from tests._helpers.host import isolated_host
from tests.e2e.conftest import (
    configure_mock_llm,
    get_mock_requests,
    lookup_agent_id,
    poll_session_until_terminal,
    register_inline_agent,
    send_user_message_to_session,
)
from tests.e2e.helpers import final_assistant_text

# The runner-compat CI pins an older runner; this needs 0.26.0's waits on rate-limited sends.
pytestmark = pytest.mark.min_runner_version("0.26.0")

# How long the write stays rate limited, counted from the first refused request.
_LIMIT_WINDOW_S = 20.0
_RETRY_AFTER_S = 3
# Long enough for a runner that waits the limit out to get through once it lifts.
_DELIVERY_TIMEOUT_S = 90.0


@dataclass(frozen=True)
class _Attempt:
    """One matching request the door saw.

    :param at: Monotonic arrival time, e.g. ``12345.678``.
    :param limited: Whether the door answered it with 429.
    """

    at: float
    limited: bool


def _rate_limited_response(retry_after_s: int) -> bytes:
    """Build the door's 429 answer, in the server's rate-limit error shape."""
    body = json.dumps(
        {
            "error": {
                "code": "rate_limited",
                "message": f"Too many requests; retry in {retry_after_s} s.",
                "limit": {
                    "name": "session_writes",
                    "scope": "user",
                    "retry_after_s": retry_after_s,
                },
            }
        }
    ).encode()
    return (
        b"HTTP/1.1 429 Too Many Requests\r\n"
        + f"retry-after: {retry_after_s}\r\n".encode()
        + b"content-type: application/json\r\n"
        + f"content-length: {len(body)}\r\n".encode()
        + b"connection: close\r\n\r\n"
        + body
    )


_Matcher = Callable[[str, str, dict[str, str]], bool]


class _RateLimitingDoor:
    """TCP front door for the server that can answer one kind of request with 429.

    Plain HTTP requests are forwarded with ``Connection: close``, so every request opens
    its own connection and the door reads each request's head. WebSocket upgrades (the
    host and runner tunnels) are piped byte for byte. While armed, a request the matcher
    accepts is answered with 429 until ``window_s`` after the first one refused; its body
    is read first, so the client sees the 429 rather than a reset.
    """

    def __init__(self, backend_host: str, backend_port: int, *, retry_after_s: int) -> None:
        self._backend = (backend_host, backend_port)
        self._response = _rate_limited_response(retry_after_s)
        self._matcher: _Matcher | None = None
        self._first_limited_at: float | None = None
        self._attempts: list[_Attempt] = []
        self._lock = threading.Lock()
        door = self

        class _Handler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                door._handle(self.request)

        class _Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._server = _Server(("127.0.0.1", 0), _Handler)
        self.port = self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def arm(self, matcher: _Matcher) -> None:
        """Rate-limit requests *matcher* accepts, from the first one onward."""
        with self._lock:
            self._matcher = matcher
            self._first_limited_at = None
            self._attempts = []

    def attempts(self) -> list[_Attempt]:
        """Return the matching requests seen since :meth:`arm`, in arrival order."""
        with self._lock:
            return list(self._attempts)

    def _classify(self, method: str, path: str, headers: dict[str, str]) -> bool | None:
        """Record a matching request; return whether to refuse it, or ``None`` if unmatched."""
        with self._lock:
            if self._matcher is None or not self._matcher(method, path, headers):
                return None
            now = time.monotonic()
            if self._first_limited_at is None:
                self._first_limited_at = now
            limited = now - self._first_limited_at < _LIMIT_WINDOW_S
            self._attempts.append(_Attempt(at=now, limited=limited))
            return limited

    def _handle(self, client: socket.socket) -> None:
        backend: socket.socket | None = None
        try:
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = client.recv(65536)
                if not chunk:
                    return
                data += chunk
            head, _, rest = data.partition(b"\r\n\r\n")
            request_line, *header_lines = head.split(b"\r\n")
            method, _, target = request_line.decode("latin-1").partition(" ")
            path = target.split(" ", 1)[0].split("?", 1)[0]
            headers = {}
            for line in header_lines:
                name, _, value = line.decode("latin-1").partition(":")
                headers[name.strip().lower()] = value.strip()
            if self._classify(method, path, headers):
                length = int(headers.get("content-length", "0") or 0)
                while len(rest) < length:
                    chunk = client.recv(65536)
                    if not chunk:
                        break
                    rest += chunk
                client.sendall(self._response)
                with contextlib.suppress(OSError):
                    client.shutdown(socket.SHUT_WR)
                return
            if "upgrade" not in headers:
                header_lines = [
                    line
                    for line in header_lines
                    if not line.lower().startswith((b"connection:", b"keep-alive:"))
                ] + [b"Connection: close"]
            backend = socket.create_connection(self._backend)
            backend.sendall(b"\r\n".join([request_line, *header_lines]) + b"\r\n\r\n" + rest)
            upstream = threading.Thread(target=self._pipe, args=(client, backend), daemon=True)
            upstream.start()
            self._pipe(backend, client)
            upstream.join()
        except OSError:
            pass
        finally:
            for sock in (client, backend):
                if sock is not None:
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


@dataclass
class _Stack:
    """The live server's client, the mock LLM, a host behind the door and its agent."""

    http: httpx.Client
    mock: str
    door: _RateLimitingDoor
    host_id: str
    agent_id: str
    workspace: Path
    host_home: Path


@pytest.fixture
def stack(live_server: str, http_client: httpx.Client, tmp_path: Path, mock_llm_server_url: str):
    parsed = urlparse(live_server)
    assert parsed.hostname is not None and parsed.port is not None
    door = _RateLimitingDoor(parsed.hostname, parsed.port, retry_after_s=_RETRY_AFTER_S)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    try:
        with isolated_host(
            tmp_path / "host",
            f"http://127.0.0.1:{door.port}",
            env={"OPENAI_BASE_URL": f"{mock_llm_server_url}/v1", "OPENAI_API_KEY": "mock-key"},
            ready=lambda host: host.wait_online(http_client, timeout=60),
        ) as host:
            agent_name = register_inline_agent(
                http_client,
                name=f"rate-limited-tools-{uuid.uuid4().hex[:6]}",
                harness="openai-agents",
                model="gpt-5.4",
                profile="",
                prompt="Follow the user's instruction exactly.",
                mock_llm_base_url=f"{mock_llm_server_url}/v1",
                # Registers sys_session_create for agents by id.
                extra_config={"spawn": True},
            )
            yield _Stack(
                http=http_client,
                mock=mock_llm_server_url,
                door=door,
                host_id=host.host_id,
                agent_id=lookup_agent_id(http_client, agent_name),
                workspace=workspace,
                host_home=host.home,
            )
    finally:
        door.close()


def _session_on_host(stack: _Stack, label: str) -> str:
    """Create a session on the host behind the door and finish one turn on it."""
    marker = f"READY_{label}_{uuid.uuid4().hex}"
    configure_mock_llm(stack.mock, [{"text": marker}], match=marker)
    created = stack.http.post(
        "/v1/sessions",
        json={
            "agent_id": stack.agent_id,
            "host_id": stack.host_id,
            "workspace": str(stack.workspace),
            "title": label,
        },
    )
    assert created.is_success, f"create failed: HTTP {created.status_code} {created.text}"
    session_id = created.json()["id"]
    response_id = send_user_message_to_session(
        stack.http, session_id=session_id, content=f"Reply with exactly {marker}."
    )
    body = poll_session_until_terminal(
        stack.http, session_id=session_id, response_id=response_id, timeout=120
    )
    assert marker in final_assistant_text(body), f"{label} never answered: {body}"
    return session_id


def _run_tool_call(stack: _Stack, sender: str, name: str, arguments: dict) -> tuple[dict, str]:
    """Have *sender* call tool *name* once; return its turn and the tool's output."""
    trigger = f"CALL_{name}_{uuid.uuid4().hex}"
    call_id = f"call_{uuid.uuid4().hex[:12]}"
    done = f"TOOL_TURN_DONE_{uuid.uuid4().hex}"
    configure_mock_llm(
        stack.mock,
        [
            {
                "tool_calls": [
                    {"call_id": call_id, "name": name, "arguments": json.dumps(arguments)}
                ]
            },
            {"text": done},
        ],
        match=trigger,
        required_tools=[name],
    )
    response_id = send_user_message_to_session(
        stack.http, session_id=sender, content=f"{trigger} call the tool."
    )
    body = poll_session_until_terminal(
        stack.http, session_id=sender, response_id=response_id, timeout=180
    )
    outputs = [
        entry.get("output")
        for request in get_mock_requests(stack.mock)
        for entry in request.get("input", [])
        if isinstance(entry, dict)
        and entry.get("type") == "function_call_output"
        and entry.get("call_id") == call_id
    ]
    output = outputs[-1] if outputs else ""
    return body, output if isinstance(output, str) else json.dumps(output)


def _retry_gap_failures(attempts: list[_Attempt]) -> list[str]:
    """Check each re-send after a 429 waited at least the server's ``Retry-After``."""
    gaps = [
        later.at - earlier.at for earlier, later in itertools.pairwise(attempts) if earlier.limited
    ]
    if gaps and min(gaps) < 0.9 * _RETRY_AFTER_S:
        return [
            f"a re-send came {min(gaps):.2f}s after a 429; expected at least "
            f"{0.9 * _RETRY_AFTER_S:.2f}s (Retry-After: {_RETRY_AFTER_S})"
        ]
    return []


def _timeline(attempts: list[_Attempt]) -> str:
    if not attempts:
        return "  (none)"
    return "\n".join(
        f"  +{attempt.at - attempts[0].at:6.2f}s {'429' if attempt.limited else 'forwarded'}"
        for attempt in attempts
    )


def _runner_log_tail(host_home: Path) -> str:
    logs = sorted((host_home / ".omnigent" / "logs" / "runner").glob("runner-*.log"))
    return "\n".join(f"--- {log.name}\n{log.read_text(errors='replace')[-2000:]}" for log in logs)


@pytest.mark.timeout(420)
def test_rate_limited_peer_message_is_delivered_once_after_the_limit(stack: _Stack) -> None:
    target = _session_on_host(stack, "peer-target")
    sender = _session_on_host(stack, "peer-sender")
    message = f"PEER_MESSAGE_{uuid.uuid4().hex}"
    # The target answers the message once it arrives.
    configure_mock_llm(stack.mock, [{"text": "TARGET_GOT_IT"}], match=message)
    events_path = re.compile(rf"^/v1/sessions/{re.escape(target)}/events$")
    stack.door.arm(
        lambda method, path, headers: (
            method == "POST"
            and bool(events_path.match(path))
            and headers.get(ORCHESTRATION_SOURCE_HEADER.lower()) == sender
        )
    )

    turn, output = _run_tool_call(
        stack, sender, "sys_session_message", {"session_id": target, "message": message}
    )
    deadline = time.monotonic() + _DELIVERY_TIMEOUT_S
    delivered: list[dict] = []
    while time.monotonic() < deadline:
        items = stack.http.get(f"/v1/sessions/{target}/items", params={"limit": 100}).json()
        delivered = [item for item in items.get("data", []) if message in json.dumps(item)]
        if delivered:
            break
        time.sleep(1)
    attempts = stack.door.attempts()
    diagnostics = (
        f"\nsender's POSTs to the target's events:\n{_timeline(attempts)}"
        f"\ntool output: {output}\nsender turn: {turn.get('status')} {turn.get('error')}"
        f"\n{_runner_log_tail(stack.host_home)}"
    )
    # Positive evidence: the sender's runner hit the rate-limited write.
    assert any(attempt.limited for attempt in attempts), (
        "the sender's message never hit the rate limit, so the test did not exercise it"
        + diagnostics
    )

    failures = []
    if not delivered:
        failures.append(
            f"the target never got the message within {_DELIVERY_TIMEOUT_S:.0f}s of the call"
        )
    if len([item for item in delivered if item.get("type") == "message"]) > 1:
        failures.append(f"the target got the message more than once: {delivered}")
    if '"queued"' not in output or "unconfirmed" in output:
        failures.append(f"the tool didn't report the message as accepted: {output}")
    failures += _retry_gap_failures(attempts)
    assert not failures, "\n".join(failures) + diagnostics


@pytest.mark.timeout(420)
def test_rate_limited_child_session_create_is_created_once_after_the_limit(stack: _Stack) -> None:
    parent = _session_on_host(stack, "create-parent")
    title = f"CHILD_{uuid.uuid4().hex}"
    stack.door.arm(lambda method, path, headers: method == "POST" and path == "/v1/sessions")

    turn, output = _run_tool_call(
        stack, parent, "sys_session_create", {"agent_id": stack.agent_id, "title": title}
    )
    attempts = stack.door.attempts()
    try:
        result = json.loads(output)
    except ValueError:
        result = {}
    child_id = result.get("conversation_id") if isinstance(result, dict) else None
    diagnostics = (
        f"\nthe runner's create POSTs:\n{_timeline(attempts)}"
        f"\ntool output: {output}\nparent turn: {turn.get('status')} {turn.get('error')}"
        f"\n{_runner_log_tail(stack.host_home)}"
    )
    # Positive evidence: the parent's runner hit the rate-limited create.
    assert any(attempt.limited for attempt in attempts), (
        "the child create never hit the rate limit, so the test did not exercise it" + diagnostics
    )

    failures = []
    if not isinstance(child_id, str) or not child_id:
        failures.append(f"the tool didn't return the new child session: {output}")
    else:
        child = stack.http.get(f"/v1/sessions/{child_id}")
        if not child.is_success or child.json().get("parent_session_id") != parent:
            failures.append(f"the child session isn't the parent's: HTTP {child.status_code}")
    forwarded = [attempt for attempt in attempts if not attempt.limited]
    if len(forwarded) > 1:
        failures.append(f"the create reached the server {len(forwarded)} times; expected once")
    failures += _retry_gap_failures(attempts)
    assert not failures, "\n".join(failures) + diagnostics
