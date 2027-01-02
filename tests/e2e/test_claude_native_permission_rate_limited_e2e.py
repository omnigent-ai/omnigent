"""E2E: a rate-limited claude-native permission prompt is waited out, then shown on the web.

When Claude Code needs permission for a tool, or asks the user a question
(``AskUserQuestion``), it runs Omnigent's PermissionRequest hook, which posts the request
to ``POST /v1/sessions/{id}/hooks/permission-request``. The server parks it, and the web
UI shows a card. If a rate limiter refuses that POST with 429, the request wasn't taken:
the hook must wait the limit out and send it again, so the card shows once the limit
lifts. It must not give up, which leaves a tool call at a prompt only Claude Code's own
terminal shows and turns a question into "ask in chat".

The test runs a real server and runner, with the runner reaching the server only through
a TCP door. A stub ``claude`` stands in for Claude Code, so there are no model calls. The
runner launches the session's Claude pane, which writes the real bridge directory and
Claude settings. The test then runs the exact PermissionRequest hook command from those
settings, with the JSON that Claude Code writes to the hook's stdin, and answers the card
through the server's resolve route, as the web UI does. While armed, the door answers the
hook's POST with 429 and a ``Retry-After``.

Run with::

    .venv/bin/python -m pytest tests/e2e/test_claude_native_permission_rate_limited_e2e.py -v
"""

from __future__ import annotations

import contextlib
import itertools
import json
import os
import re
import shlex
import shutil
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.native_session import create_native_session
from tests._helpers.server_runner import server_runner
from tests.e2e.test_claude_native_delivery_timeout_e2e import _FAKE_CLAUDE_TUI

# The hook waits out a rate-limited permission request from 0.26.0; the runner-compat CI
# pins older runners, which ship older hooks.
pytestmark = [
    pytest.mark.posix_only,
    pytest.mark.min_runner_version("0.26.0"),
    pytest.mark.skipif(shutil.which("tmux") is None, reason="requires tmux"),
]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_HOOK = re.compile(r"/v1/sessions/[0-9a-f]{32}/hooks/permission-request")
_LIMIT_S = 20.0
_RETRY_AFTER_S = 5
_CONNECTION_HEADERS = re.compile(
    rb"^(connection|keep-alive):[^\r\n]*\r\n", re.IGNORECASE | re.MULTILINE
)
_CONTENT_LENGTH = re.compile(rb"^content-length:\s*(\d+)", re.IGNORECASE | re.MULTILINE)
_QUESTION = "Which file should I read first?"
# Per tool: the input Claude Code sends, and the content the web UI resolves the card with.
_PROMPTS: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {
    "Bash": ({"command": "ls /etc"}, {"decision": "allow"}),
    "AskUserQuestion": (
        {
            "questions": [
                {
                    "question": _QUESTION,
                    "header": "File",
                    "options": [
                        {"label": "README.md", "description": "The project overview"},
                        {"label": "setup.py", "description": "The build script"},
                    ],
                    "multiSelect": False,
                }
            ]
        },
        {_QUESTION: "README.md"},
    ),
}


def _claude_stub(tui: Path) -> str:
    """A ``claude`` that answers the runner's probes and runs a fake TUI that idles."""
    return (
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ]; then echo "2.1.296 (Claude Code)"; exit 0; fi\n'
        'case "$1" in -p|--print) exit 0 ;; -*) ;; ?*) exit 0 ;; esac\n'
        f"exec {shlex.quote(sys.executable)} {shlex.quote(str(tui))} unused-trigger 0\n"
    )


def _refusal_response(status: int, retry_after_s: int) -> bytes:
    if status == 503:
        return (
            b"HTTP/1.1 503 Service Unavailable\r\n"
            + f"retry-after: {retry_after_s}\r\n".encode()
            + b"content-length: 0\r\n"
            + b"connection: close\r\n\r\n"
        )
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
    """Forward TCP to the server; refuse the permission hook's POST (429 or 503) while armed."""

    def __init__(self, backend_port: int) -> None:
        self._backend = ("127.0.0.1", backend_port)
        self._until = 0.0
        self._retry_after_s = 5
        self._status = 429
        self._lock = threading.Lock()
        # (when, refused) for every permission hook POST.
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

    def limit(self, seconds: float, *, retry_after_s: int, status: int = 429) -> None:
        with self._lock:
            self._until = time.monotonic() + seconds
            self._retry_after_s = retry_after_s
            self._status = status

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
                status = self._status
                self.hook_posts.append((now, refused))
            if refused:
                with contextlib.suppress(OSError):
                    # Read the rest of the body first: closing with unread bytes sends a
                    # reset, and the hook would see a transport error, not the refusal.
                    _, _, body = head.partition(b"\r\n\r\n")
                    length = _CONTENT_LENGTH.search(head)
                    remaining = int(length.group(1)) - len(body) if length else 0
                    while remaining > 0 and (chunk := client.recv(min(65536, remaining))):
                        remaining -= len(chunk)
                    client.sendall(_refusal_response(status, retry_after_s))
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
    hook_command: str
    workspace: Path

    def pending(self) -> list[dict[str, Any]]:
        resp = self.client.get(
            f"/v1/sessions/{self.session_id}", params={"include_items": "false"}
        )
        resp.raise_for_status()
        return list(resp.json().get("pending_elicitations") or [])

    def permission_prompt(
        self, tool_name: str, *, limit_s: float | None, status: int = 429
    ) -> dict[str, Any]:
        """Run the hook as Claude Code does for *tool_name*; answer its card when it shows."""
        tool_input, answer = _PROMPTS[tool_name]
        payload = {
            "session_id": "00000000-0000-4000-8000-000000000001",
            "transcript_path": "/dev/null",
            "cwd": str(self.workspace),
            "hook_event_name": "PermissionRequest",
            "tool_name": tool_name,
            "tool_input": tool_input,
            "permission_suggestions": [],
        }
        started = time.monotonic()
        if limit_s is not None:
            self.door.limit(limit_s, retry_after_s=_RETRY_AFTER_S, status=status)
        with tempfile.TemporaryFile("w+") as stdin:
            stdin.write(json.dumps(payload))
            stdin.seek(0)
            hook = subprocess.Popen(
                ["bash", "-c", self.hook_command],
                cwd=self.workspace,
                stdin=stdin,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
        card_at: float | None = None
        deadline = started + (limit_s or 0.0) + 45.0
        while time.monotonic() < deadline and hook.poll() is None:
            if card_at is None and (pending := self.pending()):
                card_at = round(time.monotonic() - started, 1)
                resolved = self.client.post(
                    f"/v1/sessions/{self.session_id}/elicitations/"
                    f"{pending[0]['elicitation_id']}/resolve",
                    json={"action": "accept", "content": answer},
                )
                assert resolved.status_code < 300, resolved.text
            time.sleep(0.5)
        self.door.lift()
        try:
            stdout, stderr = hook.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            hook.kill()
            stdout, stderr = hook.communicate()
        decision: Any = None
        with contextlib.suppress(ValueError, TypeError, KeyError):
            decision = json.loads(stdout)["hookSpecificOutput"]["decision"]
        decision = decision if isinstance(decision, dict) else {}
        return {
            "card_at_s": card_at,
            "hook_exit_s": round(time.monotonic() - started, 1),
            # What Claude Code got: the verdict, and for a question the user's answers.
            "behavior": decision.get("behavior"),
            "answers": (decision.get("updatedInput") or {}).get("answers"),
            "hook_output": stdout.strip()[:240],
            "hook_stderr": stderr.strip()[-240:],
            "hook_posts": [
                (round(at - started, 1), refused)
                for at, refused in self.door.hook_posts
                if at >= started
            ],
        }


def _permission_hook_command(bridge_dir: Path) -> str | None:
    """The PermissionRequest hook command from the bridge's Claude settings."""
    for path in sorted(bridge_dir.rglob("*.json")):
        with contextlib.suppress(OSError, ValueError):
            settings = json.loads(path.read_text())
            groups = (settings.get("hooks") or {}).get("PermissionRequest") or []
            for group in groups:
                for hook in group.get("hooks", []):
                    if "permission-request" in hook.get("command", ""):
                        return hook["command"]
    return None


@contextmanager
def _claude_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Session]:
    """A claude-native session whose pane launched on a runner behind the hook door."""
    tui = tmp_path / "claude-tui.py"
    tui.write_text(_FAKE_CLAUDE_TUI)
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    stub = stub_bin / "claude"
    stub.write_text(_claude_stub(tui))
    stub.chmod(0o755)
    with (
        # A short TMPDIR keeps the bridge's Unix sockets under the path-length limit.
        tempfile.TemporaryDirectory(prefix="omni-perm-") as native_tmp,
        contextlib.ExitStack() as resources,
    ):
        monkeypatch.setenv("TMPDIR", native_tmp)
        stack = resources.enter_context(server_runner(tmp_path / "stack", poll_interval=0.1))
        client = resources.enter_context(
            httpx.Client(base_url=stack.base_url, timeout=30, trust_env=False)
        )
        door = _HookDoor(stack.port)
        resources.callback(door.close)
        stack.start_runner(
            cwd=_REPO_ROOT,
            env={
                "RUNNER_SERVER_URL": door.url,
                "PATH": f"{stub_bin}{os.pathsep}{os.environ.get('PATH', '')}",
            },
        )
        session_id = create_native_session(
            client,
            stack.base_url,
            harness="claude",
            metadata={"workspace": str(stack.workspace)},
        )["session_id"]
        client.patch(
            f"/v1/sessions/{session_id}", json={"runner_id": stack.runner_id}
        ).raise_for_status()
        launched = client.post(
            f"/v1/sessions/{session_id}/resources/terminals",
            json={"terminal": "claude", "session_key": "main", "ensure_native_terminal": True},
            headers={"Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
            timeout=90,
        )
        assert launched.status_code == 200, f"the Claude pane didn't launch: {launched.text}"
        command: str | None = None
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and command is None:
            for config in Path(native_tmp).rglob("permission_hook.json"):
                command = _permission_hook_command(config.parent)
            if command is None:
                time.sleep(0.5)
        assert command is not None, "the bridge never wrote Claude's PermissionRequest hook"
        yield _Session(client, session_id, door, command, Path(stack.workspace))
        with contextlib.suppress(httpx.HTTPError):
            client.delete(f"/v1/sessions/{session_id}")


@pytest.mark.timeout(420)
@pytest.mark.parametrize("tool_name", ["Bash", "AskUserQuestion"])
def test_a_rate_limited_permission_prompt_shows_its_card_after_the_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool_name: str
) -> None:
    with _claude_session(tmp_path, monkeypatch) as session:
        control = session.permission_prompt(tool_name, limit_s=None)
        limited = session.permission_prompt(tool_name, limit_s=_LIMIT_S)
    print(f"{tool_name} control: {control}\n{tool_name} limited: {limited}")
    # A tool approval reaches Claude Code as a bare allow; a question also carries the
    # answers the user gave on the card.
    expected = ("allow", _PROMPTS[tool_name][1] if tool_name == "AskUserQuestion" else None)
    # The rig works: without a limit the card shows, and the answer reaches Claude Code.
    assert control["card_at_s"] is not None, control
    assert (control["behavior"], control["answers"]) == expected, control
    assert limited["hook_posts"] and limited["hook_posts"][0][1], (
        f"the hook's request never met the limit: {limited}"
    )
    assert (
        limited["card_at_s"] is not None and (limited["behavior"], limited["answers"]) == expected
    ), (
        "a 429 on the permission request ended the hook without a card, leaving a tool "
        f"call at Claude Code's terminal-only prompt or a question for chat: {limited}"
    )
    assert limited["card_at_s"] >= _LIMIT_S - 1, (
        f"the card showed while the limit was still up: {limited}"
    )


@pytest.mark.timeout(420)
def test_a_503_retry_after_on_the_permission_prompt_is_waited_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 503's ``Retry-After`` is a floor on the hook's re-POST, as a 429's is."""
    with _claude_session(tmp_path, monkeypatch) as session:
        unavailable = session.permission_prompt("Bash", limit_s=_LIMIT_S, status=503)
    print(f"503 Retry-After: {unavailable}")
    refused = [at for at, was_refused in unavailable["hook_posts"] if was_refused]
    assert refused, f"the hook's request never met the 503: {unavailable}"
    # Each 503 told the hook to come back in 5 s; the posts' times are rounded to 0.1 s.
    gaps = [round(later - earlier, 1) for earlier, later in itertools.pairwise(refused)]
    assert len(refused) >= 2 and min(gaps) >= _RETRY_AFTER_S - 0.1, (
        f"the hook re-POSTed sooner than the 503's Retry-After of {_RETRY_AFTER_S} s "
        f"(gaps {gaps} s): {unavailable}"
    )
    assert unavailable["card_at_s"] is not None and unavailable["behavior"] == "allow", (
        f"the hook gave up instead of showing the card once the 503s stopped: {unavailable}"
    )
