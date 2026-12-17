"""E2E: re-creating a reaped codex-native pane waits out a short 429 on its launch-config read.

A codex-native pane launches from the session-init envelope, which the runner caches
for only 60 s. After the native-pane idle reaper reclaims the idle pane, a terminal
ensure (``POST /v1/sessions/{id}/resources/terminals`` with ``ensure_native_terminal``)
has to read the launch config from ``GET /v1/sessions/{id}``. If the server rate limits
that read with HTTP 429, the runner must wait a short limit out and re-create the pane.
A limit longer than the runner can wait must come back as a rate limit that says when to
retry, not as "Native Codex terminal failed to start ... see the runner log".

The test runs a real server and runner, the real ``codex`` CLI in tmux, and the mock
LLM as codex's model provider. The runner reaches the server only through a TCP door.
The door pipes the runner's WebSocket tunnel unchanged, and forwards each plain HTTP
request with ``Connection: close`` so it sees every request head. While a limit is
armed, for a time or for a number of reads, the door answers the runner's
``GET /v1/sessions/<id>`` with 429 and a ``Retry-After``. The runner reaps a pane 70 s
after its 120 s output-busy window, checking every 60 s, so the test first waits about
4 min for the reap.

Run with::

    .venv/bin/python -m pytest tests/e2e/test_codex_native_launch_config_429_e2e.py -v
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
from tests._helpers.polling import poll_until
from tests._helpers.server_runner import server_runner

# Runners wait out a rate-limited launch-config read from 0.26.0, and servers pass its
# 429 and Retry-After on from 0.26.0; the compat CI pins older ones.
pytestmark = [
    pytest.mark.posix_only,
    pytest.mark.min_server_version("0.26.0"),
    pytest.mark.min_runner_version("0.26.0"),
    pytest.mark.skipif(
        shutil.which("codex") is None or shutil.which("tmux") is None,
        reason="requires real Codex and tmux binaries",
    ),
]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_MODEL = "gpt-5.4-mini"
_REAP_AFTER_IDLE_S = 70
_SESSION_READ = re.compile(r"/v1/sessions/[0-9a-f]{32}")
_CONNECTION_HEADERS = re.compile(
    rb"^(connection|keep-alive):[^\r\n]*\r\n", re.IGNORECASE | re.MULTILINE
)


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


class _SessionReadDoor:
    """Forward TCP to the server, answering the runner's session reads with 429 while armed."""

    def __init__(self, backend_port: int) -> None:
        self._backend = ("127.0.0.1", backend_port)
        self._until = 0.0
        self._refuse_reads = 0
        self._retry_after_s = 1
        self._lock = threading.Lock()
        # (when, refused) for every runner GET /v1/sessions/<id>.
        self.reads: list[tuple[float, bool]] = []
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

    def limit(self, seconds: float, *, retry_after_s: int) -> float:
        """Answer session reads with 429 for *seconds*; return when the limit started."""
        with self._lock:
            started = time.monotonic()
            self._until = started + seconds
            self._retry_after_s = retry_after_s
        return started

    def refuse_reads(self, count: int, *, retry_after_s: int) -> float:
        """Answer the next *count* session reads with 429; return when that started."""
        with self._lock:
            started = time.monotonic()
            self._refuse_reads = count
            self._retry_after_s = retry_after_s
        return started

    def lift(self) -> None:
        with self._lock:
            self._until = 0.0
            self._refuse_reads = 0

    def refused_since(self, started: float) -> list[float]:
        with self._lock:
            return [at for at, refused in self.reads if refused and at >= started]

    def _handle(self, client: socket.socket) -> None:
        head = b""
        with contextlib.suppress(OSError):
            client.settimeout(30.0)
            while b"\r\n\r\n" not in head and len(head) < 65536 and (chunk := client.recv(65536)):
                head += chunk
        method, _, rest = head.split(b"\r\n", 1)[0].decode("latin-1").partition(" ")
        if method == "GET" and _SESSION_READ.fullmatch(rest.split(" ", 1)[0].split("?", 1)[0]):
            now = time.monotonic()
            with self._lock:
                refused = now < self._until or self._refuse_reads > 0
                self._refuse_reads = max(0, self._refuse_reads - 1)
                retry_after_s = self._retry_after_s
                self.reads.append((now, refused))
            if refused:
                with contextlib.suppress(OSError):
                    client.sendall(_rate_limited_response(retry_after_s))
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
class _ReapedSession:
    client: httpx.Client
    session_id: str
    door: _SessionReadDoor
    runner_log: Path

    def log(self) -> str:
        return self.runner_log.read_text(errors="replace") if self.runner_log.exists() else ""

    def ensure(self) -> httpx.Response:
        return self.client.post(
            f"/v1/sessions/{self.session_id}/resources/terminals",
            json={"terminal": "codex", "session_key": "main", "ensure_native_terminal": True},
            timeout=90,
        )

    def ensure_during_limit(self, seconds: float) -> dict[str, Any]:
        """Ensure the terminal while session reads are limited for *seconds*."""
        return self._ensure_limited(self.door.limit(seconds, retry_after_s=1))

    def ensure_refusing_reads(self, count: int) -> dict[str, Any]:
        """Ensure the terminal while the next *count* session reads are refused."""
        return self._ensure_limited(self.door.refuse_reads(count, retry_after_s=1))

    def _ensure_limited(self, limited_at: float) -> dict[str, Any]:
        resp = self.ensure()
        answered_s = time.monotonic() - limited_at
        self.door.lift()
        error = resp.json().get("error", {}) if resp.status_code >= 400 else {}
        return {
            "status": resp.status_code,
            "code": error.get("code"),
            "message": error.get("message", ""),
            "terminal": resp.json().get("id") if resp.status_code == 200 else None,
            "retry_after": resp.headers.get("retry-after"),
            "answered_s": round(answered_s, 1),
            "refused_at_s": [
                round(at - limited_at, 1) for at in self.door.refused_since(limited_at)
            ],
        }


@contextmanager
def _reaped_codex_session(tmp_path: Path, mock_llm_server_url: str) -> Iterator[_ReapedSession]:
    """A codex-native session whose first pane launched, then was reaped as idle."""
    config = tmp_path / "config"
    source = tmp_path / "codex-source"
    config.mkdir()
    source.mkdir()
    (source / "config.toml").write_text(
        f'model = "{_MODEL}"\n'
        'model_provider = "launch-429"\n'
        "features.plugins = false\n"
        "check_for_update_on_startup = false\n"
        "[model_providers.launch-429]\n"
        'name = "Launch 429 test"\n'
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
                    "launch-429": {
                        "kind": "cli-config",
                        "cli": "codex",
                        "model_provider": "launch-429",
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
    runner_log = tmp_path / "runner-process.log"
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
        door = _SessionReadDoor(stack.port)
        session_id: str | None = None
        try:
            stack.start_runner(
                cwd=_REPO_ROOT,
                env={
                    **native_env,
                    "RUNNER_SERVER_URL": door.url,
                    "OMNIGENT_NATIVE_PANE_IDLE_TIMEOUT_S": str(_REAP_AFTER_IDLE_S),
                    "OMNIGENT_PROCESS_LOG_FILE": str(runner_log),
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
            reaped = _ReapedSession(client, session_id, door, runner_log)
            client.patch(
                f"/v1/sessions/{session_id}", json={"runner_id": stack.runner_id}
            ).raise_for_status()
            first = reaped.ensure()
            assert first.status_code == 200, f"first launch failed: {first.text}"
            # The pane sits idle and unattended until the reaper reclaims it. A pane
            # counts as busy for 120 s after its last output, then must idle 70 s, and
            # the reaper scans every 60 s, so the reap comes up to about 4 min in.
            poll_until(
                lambda: f"reaping idle native pane for conversation {session_id}" in reaped.log(),
                timeout_s=360,
                interval_s=1.0,
            )
            # Let the reaper finish closing the pane.
            settled_at = time.monotonic() + 5
            poll_until(lambda: time.monotonic() >= settled_at, timeout_s=10)
            yield reaped
        finally:
            if session_id is not None:
                with contextlib.suppress(httpx.HTTPError):
                    client.delete(f"/v1/sessions/{session_id}")
            door.close()


def _launch_lines(log: str) -> list[str]:
    keys = ("launch-config fetch", "Could not fetch Codex launch config", "rate limited")
    return [line[:240] for line in log.splitlines() if any(key in line for key in keys)]


@pytest.mark.timeout(900)
def test_reaped_codex_pane_waits_out_a_short_429_and_names_a_long_one(
    tmp_path: Path, mock_llm_server_url: str
) -> None:
    with _reaped_codex_session(tmp_path, mock_llm_server_url) as session:
        # Longer than the runner waits: the ensure must say the server rate limited it,
        # and pass on the limit's own Retry-After.
        long = session.ensure_during_limit(30.0)
        # Three refused reads, then the limit lifts. That's within what the runner waits
        # (the server gives the runner 10 s), so the pane must come back.
        short = session.ensure_refusing_reads(3)
        launch_log = _launch_lines(session.log())
    print(f"long limit: {long}\nshort limit: {short}\n" + "\n".join(launch_log))
    assert long["refused_at_s"] and short["refused_at_s"], (
        "the runner never read the launch config during a limit"
    )
    problems = []
    if not (
        long["status"] == 429
        and long["code"] == "rate_limited"
        and "rate limited by the server" in long["message"]
        and "runner log" not in long["message"]
        and long["retry_after"] == "1"
    ):
        problems.append(f"a limit longer than the runner's wait wasn't named as one: {long}")
    if not (short["status"] == 200 and short["terminal"] == "terminal_codex_main"):
        problems.append(f"the reaped pane wasn't re-created through a short 429: {short}")
    assert not problems, "\n".join(problems)
