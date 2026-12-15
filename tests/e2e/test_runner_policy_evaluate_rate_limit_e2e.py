"""E2E: a rate-limited policy check still applies the agent's model-request policy.

A real server, a real host daemon and the runners it launches, with the mock LLM behind
the runners. The host and runners reach the server only through an in-test door. The
agent runs on the openai-agents harness with the built-in ``deny_pii_in_llm_request``
policy, and its system prompt carries an email address, so the policy denies every model
request the agent makes. Before each model call the runner asks the server for that
verdict with ``POST /v1/sessions/{id}/policies/evaluate``.

A control session shows the policy denying the request when nothing is limited. In a
second session the door answers that session's evaluate POST with 429 and
``Retry-After: 2`` for a 10 s window, as a server or platform rate limit would. A 429
means the server did not evaluate the request, so the runner must wait the limit out
and then apply the verdict:

- The model never receives the request, so the email never reaches it.
- The turn ends with the policy's denial.
- No evaluate POST is re-sent sooner than ``Retry-After`` after a 429.

Run with::

    uv run --no-sync pytest tests/e2e/test_runner_policy_evaluate_rate_limit_e2e.py -v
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
from typing import Any
from urllib.parse import urlparse

import httpx
import pytest

from tests._helpers.host import Host, isolated_host
from tests.e2e.conftest import (
    configure_mock_llm,
    get_mock_requests,
    lookup_agent_id,
    poll_session_until_terminal,
    register_inline_agent,
    send_user_message_to_session,
)
from tests.e2e.helpers import final_assistant_text

# The runner-compat CI pins an older runner; this needs 0.26.0's rate-limited policy-check wait.
pytestmark = pytest.mark.min_runner_version("0.26.0")

# How long the session's policy check stays rate limited, from its first limited POST.
_LIMIT_WINDOW_S = 10.0
_RETRY_AFTER_S = 2

_EVALUATE_ROUTE = re.compile(r"/v1/sessions/(?P<session_id>[^/?\s]+)/policies/evaluate")
_PII_POLICY: dict[str, Any] = {
    "no_pii": {
        "type": "function",
        "handler": "omnigent.policies.builtins.safety.deny_pii_in_llm_request",
        "factory_params": {"pii_types": ["email"]},
    },
}


@dataclass(frozen=True)
class _EvaluateAttempt:
    """One policy evaluate POST the door saw.

    :param at: Monotonic arrival time, e.g. ``12345.678``.
    :param session_id: Session id from the request path.
    :param limited: Whether the door answered it with 429.
    """

    at: float
    session_id: str
    limited: bool


def _rate_limited_response(retry_after_s: int) -> bytes:
    """Build the door's 429 answer, in the server's rate-limit error shape."""
    body = json.dumps(
        {
            "error": {
                "code": "rate_limited",
                "message": f"Too many requests; retry in {retry_after_s} s.",
                "limit": {"name": "automated", "scope": "user", "retry_after_s": retry_after_s},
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


class _EvaluateLimitingDoor:
    """Front door between the host and the server that can rate-limit one session's policy check.

    Plain HTTP requests are forwarded one per connection, so each can be read. WebSocket
    upgrades, the host and runner tunnels, are piped byte for byte. Once :meth:`limit`
    names a session, its evaluate POSTs are answered with 429 for a window that opens at
    the first one; everything else is forwarded unchanged.
    """

    def __init__(
        self,
        backend_host: str,
        backend_port: int,
        *,
        retry_after_s: int,
        window_s: float,
    ) -> None:
        self._backend = (backend_host, backend_port)
        self._response = _rate_limited_response(retry_after_s)
        self._window_s = window_s
        self._lock = threading.Lock()
        self._limited_session: str | None = None
        self._window_opened_at: float | None = None
        self._attempts: list[_EvaluateAttempt] = []
        door = self

        class _Handler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                door._handle(self.request)

        class _Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._server = _Server(("127.0.0.1", 0), _Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def limit(self, session_id: str) -> None:
        """Rate-limit *session_id*'s policy check, from its next evaluate POST."""
        with self._lock:
            self._limited_session = session_id

    def attempts(self, session_id: str) -> list[_EvaluateAttempt]:
        """Return every evaluate POST seen for *session_id*, in arrival order."""
        with self._lock:
            return [attempt for attempt in self._attempts if attempt.session_id == session_id]

    def _record(self, session_id: str) -> bool:
        """Record one evaluate POST and decide whether to answer it with 429."""
        now = time.monotonic()
        with self._lock:
            limited = session_id == self._limited_session and (
                self._window_opened_at is None or now < self._window_opened_at + self._window_s
            )
            if limited and self._window_opened_at is None:
                self._window_opened_at = now
            self._attempts.append(_EvaluateAttempt(now, session_id, limited))
            return limited

    @staticmethod
    def _close(sock: socket.socket) -> None:
        with contextlib.suppress(OSError):
            sock.shutdown(socket.SHUT_RDWR)
        with contextlib.suppress(OSError):
            sock.close()

    def _pipe(self, source: socket.socket, destination: socket.socket) -> None:
        try:
            while chunk := source.recv(65536):
                destination.sendall(chunk)
        except OSError:
            pass  # either peer closing tears the pipe down
        finally:
            self._close(source)
            self._close(destination)

    def _handle(self, client: socket.socket) -> None:
        head = b""
        client.settimeout(30.0)
        with contextlib.suppress(OSError):
            while b"\r\n\r\n" not in head and len(head) < 65536 and (chunk := client.recv(65536)):
                head += chunk
        header_block, _, rest = head.partition(b"\r\n\r\n")
        lines = header_block.decode("latin-1").split("\r\n")
        method, path, *_ = [*lines[0].split(" "), "", ""]
        upgrade = any(line.lower().startswith("upgrade:") for line in lines[1:])
        route = _EVALUATE_ROUTE.fullmatch(path.split("?", 1)[0])
        if not upgrade and method == "POST" and route and self._record(route["session_id"]):
            fields = (line.partition(":") for line in lines[1:])
            lengths = (int(value) for name, _, value in fields if name.lower() == "content-length")
            length = next(lengths, 0)
            with contextlib.suppress(OSError):
                while len(rest) < length and (chunk := client.recv(65536)):
                    rest += chunk
                client.sendall(self._response)
            self._close(client)
            return
        try:
            upstream = socket.create_connection(self._backend, timeout=10.0)
        except OSError:
            self._close(client)
            return
        if upgrade:
            request = head
        else:
            kept = [
                line
                for line in lines[1:]
                if line.split(":", 1)[0].strip().lower() not in {"connection", "keep-alive"}
            ]
            request = "\r\n".join([lines[0], *kept, "Connection: close"]).encode("latin-1")
            request += b"\r\n\r\n" + rest
        try:
            client.settimeout(None)
            upstream.settimeout(None)
            upstream.sendall(request)
            forward = threading.Thread(target=self._pipe, args=(client, upstream), daemon=True)
            forward.start()
            self._pipe(upstream, client)  # streams and long polls pass straight through
            forward.join(timeout=1.0)
        except OSError:
            pass
        finally:
            self._close(client)
            self._close(upstream)

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def _runner_log_tail(host_home: Path) -> str:
    """Return the tail of the host-launched runners' logs, for failure messages."""
    logs = sorted((host_home / ".omnigent" / "logs" / "runner").glob("runner-*.log"))
    return "\n".join(f"--- {log.name}\n{log.read_text(errors='replace')[-3000:]}" for log in logs)


def _model_requests_with(mock_llm_server_url: str, *needles: str) -> int:
    """Count the model requests the mock gateway received that contain every needle."""
    return sum(
        all(needle in json.dumps(request) for needle in needles)
        for request in get_mock_requests(mock_llm_server_url)
    )


def _start_session(
    http_client: httpx.Client, *, agent_id: str, host: Host, workspace: Path
) -> str:
    """Create a session for *agent_id* on *host* and return its id."""
    created = http_client.post(
        "/v1/sessions",
        json={"agent_id": agent_id, "host_id": host.host_id, "workspace": str(workspace)},
    )
    assert created.is_success, f"create failed: HTTP {created.status_code} {created.text}"
    return created.json()["id"]


def _finish_turn(http_client: httpx.Client, session_id: str, text: str) -> dict[str, Any]:
    """Send *text* to *session_id* and return the finished turn."""
    response_id = send_user_message_to_session(http_client, session_id=session_id, content=text)
    return poll_session_until_terminal(
        http_client, session_id=session_id, response_id=response_id, timeout=150
    )


def _denied_by_the_policy(body: dict[str, Any]) -> bool:
    """Whether a finished turn ended with the PII policy's denial."""
    return body["status"] == "failed" and "PII detected" in json.dumps(body)


@pytest.mark.timeout(360)
def test_rate_limited_policy_check_still_denies_the_model_request(
    live_server: str,
    http_client: httpx.Client,
    tmp_path: Path,
    mock_llm_server_url: str,
) -> None:
    """A model request the policy denies stays denied while the policy check is rate limited.

    The door rate-limits the session's evaluate POST for 10 s with ``Retry-After: 2``. The
    runner must re-send the check no sooner than the hint, and apply the policy's DENY once
    the limit lifts, instead of skipping the policy and sending the request to the model.
    """
    run = uuid.uuid4().hex
    email = f"billing-{run[:8]}@example.com"
    control_marker = f"POLICY_CONTROL_{run}"
    limited_marker = f"POLICY_LIMITED_{run}"
    for marker in (control_marker, limited_marker):
        configure_mock_llm(mock_llm_server_url, [{"text": f"{marker}_REPLY"}] * 3, match=marker)
    parsed = urlparse(live_server)
    assert parsed.hostname is not None and parsed.port is not None
    door = _EvaluateLimitingDoor(
        parsed.hostname, parsed.port, retry_after_s=_RETRY_AFTER_S, window_s=_LIMIT_WINDOW_S
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    try:
        with isolated_host(
            tmp_path / "host",
            door.url,
            env={"OPENAI_BASE_URL": f"{mock_llm_server_url}/v1", "OPENAI_API_KEY": "mock-key"},
            ready=lambda host: host.wait_online(http_client, timeout=60),
        ) as host:
            agent_name = register_inline_agent(
                http_client,
                name=f"pii-429-{run[:6]}",
                harness="openai-agents",
                model="gpt-5.4",
                profile="",
                prompt=f"Escalate billing questions to {email}. Follow the user's instruction.",
                mock_llm_base_url=f"{mock_llm_server_url}/v1",
                extra_config={"policies": _PII_POLICY},
            )
            agent_id = lookup_agent_id(http_client, agent_name)
            session = {"agent_id": agent_id, "host": host, "workspace": workspace}

            control_id = _start_session(http_client, **session)
            control = _finish_turn(http_client, control_id, f"{control_marker}: reply with OK.")
            control_attempts = door.attempts(control_id)
            limited_id = _start_session(http_client, **session)
            door.limit(limited_id)
            limited = _finish_turn(http_client, limited_id, f"{limited_marker}: reply with OK.")
            runner_log = _runner_log_tail(host.home)
    finally:
        door.close()

    attempts = door.attempts(limited_id)
    timeline = [
        f"+{attempt.at - attempts[0].at:6.2f}s {'429' if attempt.limited else 'forwarded'}"
        for attempt in attempts
    ]
    diagnostics = (
        f"\nsession {limited_id} policy evaluate POSTs:\n  "
        + ("\n  ".join(timeline) or "(none)")
        + f"\nturn status={limited['status']!r} error={limited.get('error')!r}"
        + f"\nreply={final_assistant_text(limited)!r}\n{runner_log}"
    )
    # Positive evidence: with nothing limited, the policy denies this agent's model request.
    assert control_attempts and _denied_by_the_policy(control), (
        "the control turn was not denied by the PII policy, so the test can't tell a skipped "
        f"policy from an allowed one: status={control['status']!r} "
        f"error={control.get('error')!r} evaluate POSTs={len(control_attempts)}" + diagnostics
    )
    assert _model_requests_with(mock_llm_server_url, email, control_marker) == 0, (
        "the model received the control turn's request although the policy denied it" + diagnostics
    )
    # Positive evidence: the limited session's own policy check hit the door's 429.
    assert any(attempt.limited for attempt in attempts), (
        "the limited session's policy check never hit the door's 429, so the test did not "
        "exercise the reported path" + diagnostics
    )

    failures = []
    leaked = _model_requests_with(mock_llm_server_url, email, limited_marker)
    if leaked:
        failures.append(
            f"the model received {leaked} request(s) carrying the agent's email while its policy "
            "check was rate limited: the runner skipped the policy instead of waiting the "
            "limit out"
        )
    if not _denied_by_the_policy(limited):
        failures.append(
            f"the turn did not end with the policy's denial: status={limited['status']!r}, "
            f"reply={final_assistant_text(limited)!r}"
        )
    retry_gaps = [
        later.at - earlier.at for earlier, later in itertools.pairwise(attempts) if earlier.limited
    ]
    min_gap = 0.9 * _RETRY_AFTER_S
    if not retry_gaps:
        failures.append("the runner never re-sent the policy check after its 429")
    elif min(retry_gaps) < min_gap:
        failures.append(
            f"the runner re-sent the policy check {min(retry_gaps):.2f}s after a 429; expected "
            f"at least {min_gap:.2f}s (Retry-After: {_RETRY_AFTER_S})"
        )
    assert not failures, "\n".join(failures) + diagnostics
