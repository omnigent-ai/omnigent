"""E2E: a codex-native command approval refused by a 429 is waited out, then shown to the user.

When Codex asks to run a command in "Ask for approval" mode, the runner posts the request
to ``POST /v1/sessions/{id}/hooks/codex-elicitation-request``. The server parks it and the
web UI shows an approval card. If a rate limiter refuses that POST with 429, the request
wasn't taken: the runner must wait the limit out and send it again, so the card shows once
the limit lifts. It must not answer for the user: a "decline" reaches the model as
"rejected by user", and the command never runs.

The test runs a real server and runner, the real ``codex`` CLI in tmux in "Ask for
approval" mode, and the mock LLM, scripted to call ``exec_command`` with
``require_escalated`` so Codex asks first. The runner reaches the server only through a
TCP door that pipes its WebSocket tunnel unchanged and forwards each plain HTTP request
with ``Connection: close``, so it sees every request head. While armed, the door answers
the runner's hook POST with 429 and a ``Retry-After``. The test approves each card through
the server's resolve route, as the web UI does.

Run with::

    .venv/bin/python -m pytest tests/e2e/test_codex_native_approval_rate_limited_e2e.py -v
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import socket
import socketserver
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests._helpers.native_session import create_native_session
from tests._helpers.server_runner import server_runner
from tests.e2e.conftest import configure_mock_llm, get_mock_requests

# Runners wait out a rate-limited approval hook from 0.26.0; the runner-compat CI pins
# older ones.
pytestmark = [
    pytest.mark.posix_only,
    pytest.mark.min_runner_version("0.26.0"),
    pytest.mark.skipif(
        shutil.which("codex") is None or shutil.which("tmux") is None,
        reason="requires real Codex and tmux binaries",
    ),
]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_MODEL = "gpt-5.4-mini"
_HOOK = re.compile(r"/v1/sessions/[0-9a-f]{32}/hooks/codex-elicitation-request")
_LIMIT_S = 20.0
_CONNECTION_HEADERS = re.compile(
    rb"^(connection|keep-alive):[^\r\n]*\r\n", re.IGNORECASE | re.MULTILINE
)
_CONTENT_LENGTH = re.compile(rb"^content-length:\s*(\d+)", re.IGNORECASE | re.MULTILINE)


def _rate_limited_response(retry_after_s: int) -> bytes:
    body = json.dumps(
        {
            "error": {
                "code": "rate_limited",
                "message": f"Too many requests; retry in {retry_after_s} s.",
                "limit": {"name": "requests", "scope": "user", "retry_after_s": retry_after_s},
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


class _HookDoor:
    """Forward TCP to the server; answer the runner's approval hook POST with 429 while armed."""

    def __init__(self, backend_port: int) -> None:
        self._backend = ("127.0.0.1", backend_port)
        self._until = 0.0
        self._retry_after_s = 5
        self._lock = threading.Lock()
        # (when, refused) for every runner hook POST.
        self.hook_posts: list[tuple[float, bool]] = []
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

    def limit(self, seconds: float, *, retry_after_s: int) -> None:
        with self._lock:
            self._until = time.monotonic() + seconds
            self._retry_after_s = retry_after_s

    def lift(self) -> None:
        with self._lock:
            self._until = 0.0

    def _handle(self, client: socket.socket) -> None:
        head = b""
        with contextlib.suppress(OSError):
            client.settimeout(30.0)
            while b"\r\n\r\n" not in head and len(head) < 65536 and (chunk := client.recv(65536)):
                head += chunk
        if not head:
            client.close()
            return
        method, _, rest = head.split(b"\r\n", 1)[0].decode("latin-1").partition(" ")
        if method == "POST" and _HOOK.fullmatch(rest.split(" ", 1)[0].split("?", 1)[0]):
            now = time.monotonic()
            with self._lock:
                refused = now < self._until
                retry_after_s = self._retry_after_s
                self.hook_posts.append((now, refused))
            if refused:
                with contextlib.suppress(OSError):
                    # Read the rest of the body first: closing with unread bytes sends a
                    # reset, and the runner would see a transport error, not the 429.
                    _, _, body = head.partition(b"\r\n\r\n")
                    length = _CONTENT_LENGTH.search(head)
                    remaining = int(length.group(1)) - len(body) if length else 0
                    while remaining > 0 and (chunk := client.recv(min(65536, remaining))):
                        remaining -= len(chunk)
                    client.sendall(_rate_limited_response(retry_after_s))
                    client.shutdown(socket.SHUT_WR)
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


@dataclass
class _Session:
    client: httpx.Client
    session_id: str
    door: _HookDoor
    workspace: Path
    mock_url: str

    def pending(self) -> list[dict[str, Any]]:
        resp = self.client.get(
            f"/v1/sessions/{self.session_id}", params={"include_items": "false"}
        )
        resp.raise_for_status()
        return list(resp.json().get("pending_elicitations") or [])

    def tool_output(self, call_id: str) -> str | None:
        for request in reversed(get_mock_requests(self.mock_url)):
            for item in request.get("input") or []:
                if (
                    isinstance(item, dict)
                    and item.get("type") == "function_call_output"
                    and item.get("call_id") == call_id
                ):
                    output = item.get("output")
                    return output if isinstance(output, str) else json.dumps(output)
        return None

    def approval_turn(self, name: str, *, limit_s: float | None) -> dict[str, Any]:
        """Ask Codex to run an escalated command; approve its card as soon as it shows."""
        marker = f"APPROVAL_{name.upper()}_{os.getpid()}"
        call_id = f"call_{name}"
        target = self.workspace / f"{marker}.txt"
        arguments = {
            "cmd": f"touch {target}",
            "yield_time_ms": 30_000,
            "sandbox_permissions": "require_escalated",
            "justification": f"task {marker}",
        }
        configure_mock_llm(
            self.mock_url,
            [
                {
                    "tool_calls": [
                        {
                            "call_id": call_id,
                            "name": "exec_command",
                            "arguments": json.dumps(arguments),
                        }
                    ]
                },
                {"text": f"finished {marker}"},
            ],
            match=marker,
        )
        started = time.monotonic()
        if limit_s is not None:
            self.door.limit(limit_s, retry_after_s=5)
        self.client.post(
            f"/v1/sessions/{self.session_id}/events",
            json={
                "type": "message",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": f"run {marker}"}],
                },
            },
        ).raise_for_status()
        card_at: float | None = None
        output: str | None = None
        # A card can take a few retries to show after the lift; the runner's answer for the
        # user, if it makes one, comes back as the tool output without any card.
        deadline = started + (limit_s or 0.0) + 45.0
        while time.monotonic() < deadline:
            now = time.monotonic()
            if limit_s is not None and now - started >= limit_s:
                self.door.lift()
            if card_at is None and (pending := self.pending()):
                card_at = round(now - started, 1)
                resolved = self.client.post(
                    f"/v1/sessions/{self.session_id}/elicitations/"
                    f"{pending[0]['elicitation_id']}/resolve",
                    json={"action": "accept"},
                )
                assert resolved.status_code < 300, resolved.text
            output = self.tool_output(call_id)
            if output is not None:
                break
            time.sleep(0.5)
        self.door.lift()
        return {
            "card_at_s": card_at,
            "command_ran": target.exists(),
            "tool_output": (output or "")[:240] or None,
            "hook_posts": [
                (round(at - started, 1), refused)
                for at, refused in self.door.hook_posts
                if at >= started
            ],
        }


@contextmanager
def _approval_session(tmp_path: Path, mock_llm_server_url: str) -> Iterator[_Session]:
    """A launched codex-native pane whose Codex asks before running an escalated command."""
    config = tmp_path / "config"
    source = tmp_path / "codex-source"
    config.mkdir()
    source.mkdir()
    (source / "config.toml").write_text(
        f'model = "{_MODEL}"\n'
        'model_provider = "approval-429"\n'
        'approval_policy = "on-request"\n'
        'sandbox_mode = "workspace-write"\n'
        "features.plugins = false\n"
        "check_for_update_on_startup = false\n"
        "[model_providers.approval-429]\n"
        'name = "Approval 429 test"\n'
        f'base_url = "{mock_llm_server_url}/v1"\n'
        'wire_api = "responses"\n'
        "requires_openai_auth = false\n"
        "supports_websockets = false\n"
    )
    (config / "config.yaml").write_text(
        json.dumps(
            {
                "runner": {"idle_timeout_s": 0},
                "providers": {
                    "approval-429": {
                        "kind": "cli-config",
                        "cli": "codex",
                        "model_provider": "approval-429",
                        "default": True,
                    }
                },
            }
        )
    )
    base_env = {
        key: value
        for key, value in os.environ.items()
        if key in {"PATH", "LANG", "LC_ALL", "TMPDIR", "SSL_CERT_FILE", "SSL_CERT_DIR"}
    }
    native_env = {"OMNIGENT_CONFIG_HOME": str(config), "CODEX_HOME": str(source)}
    with (
        server_runner(
            tmp_path / "stack",
            base_env=base_env,
            server_env=native_env,
            server_cwd=_REPO_ROOT,
            poll_interval=0.1,
        ) as stack,
        httpx.Client(
            base_url=stack.base_url,
            timeout=30,
            trust_env=False,
            headers={"x-omnigent-background-session-titles": "off"},
        ) as client,
    ):
        door = _HookDoor(stack.port)
        session_id: str | None = None
        try:
            stack.start_runner(
                cwd=_REPO_ROOT,
                env={
                    **native_env,
                    "RUNNER_SERVER_URL": door.url,
                    "OMNIGENT_PROCESS_LOG_FILE": str(tmp_path / "runner-process.log"),
                    "OMNIGENT_LOG_LEVEL": "INFO",
                },
            )
            created = create_native_session(
                client,
                stack.base_url,
                harness="codex",
                model=_MODEL,
                metadata={"workspace": str(stack.workspace)},
            )
            session_id = created["session_id"]
            client.patch(
                f"/v1/sessions/{session_id}", json={"runner_id": stack.runner_id}
            ).raise_for_status()
            launched = client.post(
                f"/v1/sessions/{session_id}/resources/terminals",
                json={"terminal": "codex", "session_key": "main", "ensure_native_terminal": True},
                timeout=90,
            )
            assert launched.status_code == 200, f"codex pane didn't launch: {launched.text}"
            yield _Session(client, session_id, door, Path(stack.workspace), mock_llm_server_url)
        finally:
            if session_id is not None:
                with contextlib.suppress(httpx.HTTPError):
                    client.delete(f"/v1/sessions/{session_id}")
            door.close()


@pytest.mark.timeout(600)
def test_a_rate_limited_codex_approval_shows_its_card_after_the_limit(
    tmp_path: Path, mock_llm_server_url: str
) -> None:
    with _approval_session(tmp_path, mock_llm_server_url) as session:
        control = session.approval_turn("control", limit_s=None)
        limited = session.approval_turn("limited", limit_s=_LIMIT_S)
    print(f"control: {control}\nlimited: {limited}")
    # The rig works: without a limit the card shows, the approval lands and the command runs.
    assert control["card_at_s"] is not None and control["command_ran"], control
    assert limited["hook_posts"] and limited["hook_posts"][0][1], (
        f"the runner's approval request never met the limit: {limited}"
    )
    assert limited["card_at_s"] is not None and limited["command_ran"], (
        "a 429 on the approval request was answered for the user instead of waited out: "
        f"no card, and the model was told {limited['tool_output']!r}. {limited}"
    )
    assert limited["card_at_s"] >= _LIMIT_S - 1, (
        f"the card showed while the limit was still up: {limited}"
    )
