"""E2E: a sub-agent's wake to its parent outlasts a short 429, so the parent continues by itself.

When a parent's async sub-agent (dispatched with ``sys_session_send``) finishes, the
runner wakes the parent with ``POST /v1/sessions/{parent}/events``. If the server, or
a proxy in front of it, rate limits that POST with HTTP 429, the runner must wait the
limit out and wake the parent once it lifts. Otherwise the parent shows "working"
with the child's result unread until a person types.

The test puts a real TCP proxy in front of the e2e ``live_server`` and connects a
real host daemon through it, so the host and its runners reach the server only
through the proxy. The proxy forwards each plain HTTP request with
``Connection: close``, so it sees every request head, and pipes WebSocket upgrades
(the tunnels) unchanged. The parent's own turns stream over its tunnel, so the
runner's only REST POST to the parent's events is the wake.

Two parents on the same host each dispatch a ``researcher`` child:

- a control parent with no fault, which wakes within seconds of its child finishing;
- a held parent whose wake POSTs the proxy answers with 429 and ``Retry-After: 2``,
  from before the dispatch until 10 s after the first refused wake. It must then
  wake by itself, with no user message, and read its child's result.

Run with::

    .venv/bin/python -m pytest tests/e2e/test_subagent_wake_429_e2e.py -v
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
from pathlib import Path
from urllib.parse import urlparse

import httpx
import pytest

from tests._helpers.host import isolated_host
from tests._helpers.polling import poll_until
from tests.e2e.conftest import (
    configure_mock_llm,
    lookup_agent_id,
    send_user_message_to_session,
    upload_agent,
)

# Runners wait out a rate-limited sub-agent wake from 0.26.0; the runner-compat CI pins older ones.
pytestmark = pytest.mark.min_runner_version("0.26.0")

_RETRY_AFTER_S = 2
# How long the limit lasts after the first refused wake.
_HOLD_AFTER_FIRST_REFUSAL_S = 10.0
# How long the held parent has to wake by itself once the limit lifts.
_WAKE_AFTER_LIFT_S = 90.0
_WAKE_POST = re.compile(r"/v1/sessions/(?P<session_id>[^/?\s]+)/events")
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


class _WakeLimiter:
    """Forward TCP to the server, answering one parent's ``POST …/events`` with 429 while held."""

    def __init__(self, backend_host: str, backend_port: int) -> None:
        self._backend = (backend_host, backend_port)
        self._held: str | None = None
        self._lock = threading.Lock()
        # (when, session id, refused, carries a wake's stable_id)
        self.wake_posts: list[tuple[float, str, bool, bool]] = []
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

    def hold(self, session_id: str | None) -> None:
        """Answer *session_id*'s event POSTs with 429 until called again with ``None``."""
        with self._lock:
            self._held = session_id

    def refused(self, session_id: str) -> list[float]:
        """When the proxy refused *session_id*'s wake POSTs."""
        with self._lock:
            return [
                at
                for at, sid, refused, wake in self.wake_posts
                if sid == session_id and refused and wake
            ]

    def sent(self, session_id: str) -> list[float]:
        """When the proxy let *session_id*'s event POSTs through."""
        with self._lock:
            return [
                at for at, sid, refused, _ in self.wake_posts if sid == session_id and not refused
            ]

    def _handle(self, client: socket.socket) -> None:
        head = b""
        with contextlib.suppress(OSError):
            client.settimeout(30.0)
            while b"\r\n\r\n" not in head and len(head) < 65536 and (chunk := client.recv(65536)):
                head += chunk
        method, _, rest = head.split(b"\r\n", 1)[0].decode("latin-1").partition(" ")
        post = _WAKE_POST.fullmatch(rest.split(" ", 1)[0].split("?", 1)[0])
        if method == "POST" and post is not None:
            at = time.monotonic()
            with self._lock:
                limited = post["session_id"] == self._held
            headers, _, body = head.partition(b"\r\n\r\n")
            if limited:
                # Read the whole body first: closing with unread bytes resets the
                # connection, and the runner would see a reset instead of the 429.
                length = _CONTENT_LENGTH.search(headers)
                with contextlib.suppress(OSError):
                    while length is not None and len(body) < int(length[1]):
                        if not (chunk := client.recv(65536)):
                            break
                        body += chunk
            with self._lock:
                self.wake_posts.append((at, post["session_id"], limited, b'"stable_id"' in body))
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


def _write_agent(root: Path) -> Path:
    """An openai-agents parent with an async ``researcher`` sub-agent, like the Scout rig's."""
    agent_dir = root / f"wake-429-agent-{uuid.uuid4().hex[:6]}"
    agent_dir.mkdir()
    (agent_dir / f"{agent_dir.name}.yaml").write_text(
        f"name: {agent_dir.name}\n"
        "prompt: You are a friendly assistant. Say hello and answer questions.\n"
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
        "os_env:\n"
        "  type: caller_process\n"
        "  cwd: .\n"
        "  sandbox:\n"
        "    type: none\n"
    )
    return agent_dir


def _items_text(http_client: httpx.Client, session_id: str) -> str:
    response = http_client.get(f"/v1/sessions/{session_id}/items", params={"limit": 100})
    response.raise_for_status()
    return json.dumps(response.json().get("data", []))


def _status(http_client: httpx.Client, session_id: str) -> str | None:
    return http_client.get(f"/v1/sessions/{session_id}").json().get("status")


def _within(predicate: Callable[[], object], timeout_s: float) -> bool:
    try:
        poll_until(predicate, timeout_s=timeout_s)
    except AssertionError:
        return False
    return True


class _Parent:
    """One parent session that dispatches a ``researcher`` child and is woken when it finishes."""

    def __init__(self, label: str, run: str, mock_llm_server_url: str) -> None:
        # Equal-length tokens: the mock serves the longest match, then the rightmost.
        self.warm, self.parent, self.child = (f"wk{k}{label}{run}" for k in "WPC")
        self.warmed = f"warm-{label}-{run}"
        self.woke = f"woke-and-read-{label}-{run}"
        self.result = f"child-result-{label}-{run}"
        configure_mock_llm(mock_llm_server_url, [{"text": self.warmed}], match=self.warm)
        dispatch = {"agent": "researcher", "title": f"wk{label}{run}", "args": f"{self.child} go"}
        configure_mock_llm(
            mock_llm_server_url,
            [
                {
                    "tool_calls": [
                        {
                            "call_id": f"call_wk{label}{run}",
                            "name": "sys_session_send",
                            "arguments": json.dumps(dispatch),
                        }
                    ]
                },
                {"text": f"dispatched-{label}-{run}"},
                {
                    "tool_calls": [
                        {
                            "call_id": f"call_rd{label}{run}",
                            "name": "sys_read_inbox",
                            "arguments": "{}",
                        }
                    ]
                },
                {"text": self.woke},
            ],
            match=self.parent,
            required_tools=["sys_session_send"],
        )
        # The child holds its reply, so the held parent's limit is in place before it finishes.
        configure_mock_llm(
            mock_llm_server_url,
            [{"text": self.result, "delay": 15}],
            match=self.child,
            required_tools=[],
        )

    def start(
        self, http_client: httpx.Client, agent_id: str, host_id: str, workspace: Path
    ) -> str:
        warm = {
            "type": "message",
            "data": {
                "role": "user",
                "content": [{"type": "input_text", "text": f"{self.warm} hi"}],
            },
        }
        created = http_client.post(
            "/v1/sessions",
            json={
                "agent_id": agent_id,
                "host_id": host_id,
                "workspace": str(workspace),
                "initial_items": [warm],
            },
        )
        assert created.is_success, f"create failed: HTTP {created.status_code} {created.text}"
        session_id = created.json()["id"]
        # The first turn runs before any fault, so the runner is up and idle.
        poll_until(
            lambda: (
                _status(http_client, session_id) == "idle"
                and self.warmed in _items_text(http_client, session_id)
            ),
            timeout_s=120,
        )
        return session_id

    def dispatch(self, http_client: httpx.Client, session_id: str) -> None:
        send_user_message_to_session(
            http_client,
            session_id=session_id,
            content=f"{self.parent} please dispatch the researcher",
        )

    def woke_and_read(self, http_client: httpx.Client, session_id: str) -> bool:
        items = _items_text(http_client, session_id)
        return self.woke in items and self.result in items


@pytest.mark.timeout(420)
def test_parent_wakes_by_itself_after_its_wake_was_rate_limited(
    live_server: str,
    http_client: httpx.Client,
    tmp_path: Path,
    mock_llm_server_url: str,
) -> None:
    run = uuid.uuid4().hex[:8]
    control = _Parent("CTRL", run, mock_llm_server_url)
    held = _Parent("HELD", run, mock_llm_server_url)
    parsed = urlparse(live_server)
    assert parsed.hostname is not None and parsed.port is not None
    proxy = _WakeLimiter(parsed.hostname, parsed.port)
    try:
        with isolated_host(
            tmp_path / "host",
            proxy.url,
            env={"OPENAI_BASE_URL": f"{mock_llm_server_url}/v1", "OPENAI_API_KEY": "mock-key"},
            ready=lambda host: host.wait_online(http_client, timeout=60),
        ) as host:
            agent_id = lookup_agent_id(
                http_client, upload_agent(http_client, _write_agent(tmp_path))
            )
            workspace = tmp_path / "workspace"
            workspace.mkdir()

            # Positive control: with no fault, the parent wakes and reads its child's result.
            control_id = control.start(http_client, agent_id, host.host_id, workspace)
            control.dispatch(http_client, control_id)
            control_woke = _within(lambda: control.woke_and_read(http_client, control_id), 90)
            assert control_woke, "the control parent never woke: " + _items_text(
                http_client, control_id
            )

            held_id = held.start(http_client, agent_id, host.host_id, workspace)
            proxy.hold(held_id)
            held.dispatch(http_client, held_id)
            # The child finishes and its wake to the parent is refused.
            refused = _within(lambda: proxy.refused(held_id), 120)
            assert refused, "the runner never sent the held parent's wake"
            first_refusal = proxy.refused(held_id)[0]
            poll_until(
                lambda: time.monotonic() >= first_refusal + _HOLD_AFTER_FIRST_REFUSAL_S,
                timeout_s=_HOLD_AFTER_FIRST_REFUSAL_S + 5,
            )
            proxy.hold(None)
            lifted_at = time.monotonic()
            woke = _within(lambda: held.woke_and_read(http_client, held_id), _WAKE_AFTER_LIFT_S)
            woke_after_s = time.monotonic() - lifted_at
            status = _status(http_client, held_id)
    finally:
        proxy.close()

    refusals = proxy.refused(held_id)
    after_lift = proxy.sent(held_id)
    gaps = [round(b - a, 2) for a, b in itertools.pairwise(refusals)]
    print(
        f"held parent: woke={woke} {woke_after_s:.1f}s after the lift, status={status}; "
        f"{len(refusals)} wake POSTs refused (gaps {gaps} s), "
        f"{len(after_lift)} sent after the lift"
    )
    assert woke, (
        f"the parent never woke by itself within {_WAKE_AFTER_LIFT_S:.0f}s of the limit lifting: "
        f"status={status!r}, {len(refusals)} wake POSTs refused with gaps {gaps} s, "
        f"{len(after_lift)} sent after the lift"
    )
    # The wake that got through came after the lift, rather than racing the limit.
    assert after_lift and after_lift[0] >= lifted_at, (after_lift, lifted_at)
