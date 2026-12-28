"""E2E: ``omnigent run`` waits out a rate-limited request, and stops at once on a ban.

A real server with a registered agent and its runner (``_start_local_server``), and the
real ``omnigent`` CLI, entered through ``main()`` as the console script does. The CLI
reaches the server through an in-test door: an HTTP proxy that answers one route (the
prompt's send, or a lookup the CLI makes before it) with a rejection the first few
times, or every time, and forwards everything else, event streams included.

- A 429 is retryable. ``omnigent run`` waits out ``Retry-After``, says so on stderr and
  re-sends, so the prompt is answered once the limit lifts, with no user action. That
  holds for the send and for the start-up lookups before it: the session that
  ``--resume`` reads, and the agent that ``--agent`` names.
- The administrator ban (403 ``Execution is temporarily disabled by an administrator.``)
  is terminal: the run fails after one send, with no retry.

Run with::

    .venv/bin/python -m pytest tests/e2e/test_run_rate_limit_retry_e2e.py -v
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
import yaml

from tests._helpers.live_server import isolated_process_env
from tests.e2e.conftest import configure_mock_llm, find_free_port, reset_mock_llm

_BAN_DETAIL = "Execution is temporarily disabled by an administrator."
# The prompt's send: the user's message posted to its session.
_SEND_ROUTE = r"/v1/sessions/[^/]+/events"
# Start-up lookups: the session --resume reads, and the agent list --agent is checked in.
_SESSION_ROUTE = r"/v1/sessions/[^/]+"
_AGENTS_ROUTE = r"/v1/agents"
_RETRY_AFTER_S = 1
_RATE_LIMIT_HEADERS = {"retry-after": str(_RETRY_AFTER_S), "content-type": "application/json"}
_RATE_LIMIT_BODY = {
    "error": {
        "code": "rate_limited",
        "message": f"Too many requests; retry in {_RETRY_AFTER_S} s.",
        "limit": {"name": "requests", "scope": "user", "retry_after_s": _RETRY_AFTER_S},
    }
}
_RETRY_LINE = re.compile(r"Rate limited by the server; retrying in \d+ s\.")
# Hop-by-hop headers the door sets itself.
_HOP_HEADERS = {"connection", "content-length", "transfer-encoding", "keep-alive", "host"}


@dataclass
class _Door:
    """An HTTP proxy in front of the server that answers one route with a rejection.

    :param backend_url: The server's base URL; every forwarded request goes there.
    :param status: Status to answer the route with, e.g. ``429``.
    :param headers: Headers of that answer, e.g. ``{"retry-after": "1"}``.
    :param body: JSON body of that answer.
    :param times: Answer only the first this many matching requests, then forward them;
        ``None`` answers every one.
    :param route: Method and path pattern of the route to answer.
    :param after: Forward this many matching requests before answering any, e.g. to
        let an earlier lookup of the same route through.
    """

    backend_url: str
    status: int
    headers: dict[str, str]
    body: dict[str, object]
    times: int | None
    route: tuple[str, str] = ("POST", _SEND_ROUTE)
    after: int = 0
    rejected: list[float] = field(default_factory=list)
    forwarded: list[float] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._backend = httpx.Client(timeout=None, trust_env=False)
        self._lock = threading.Lock()
        self._matched = 0
        door = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:
                door._serve(self)

            do_POST = do_PUT = do_PATCH = do_DELETE = do_GET

            def log_message(self, format: str, *args: object) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def _serve(self, handler: BaseHTTPRequestHandler) -> None:
        length = int(handler.headers.get("content-length") or 0)
        content = handler.rfile.read(length) if length else b""
        path = handler.path.split("?", 1)[0]
        if handler.command == self.route[0] and re.fullmatch(self.route[1], path):
            with self._lock:
                self._matched += 1
                reject = self._matched > self.after and (
                    self.times is None or len(self.rejected) < self.times
                )
                (self.rejected if reject else self.forwarded).append(time.monotonic())
            if reject:
                payload = json.dumps(self.body).encode()
                handler.send_response(self.status)
                for name, value in self.headers.items():
                    handler.send_header(name, value)
                handler.send_header("content-length", str(len(payload)))
                handler.end_headers()
                handler.wfile.write(payload)
                return
        headers = {k: v for k, v in handler.headers.items() if k.lower() not in _HOP_HEADERS}
        # Always the test's own server: the request path is appended to its fixed origin.
        request = self._backend.build_request(
            handler.command, f"{self.backend_url}{handler.path}", headers=headers, content=content
        )
        upstream = self._backend.send(request, stream=True)
        try:
            # Streamed through as it arrives, so the CLI's event stream stays live.
            handler.send_response(upstream.status_code)
            for name, value in upstream.headers.items():
                if name.lower() not in _HOP_HEADERS:
                    handler.send_header(name, value)
            handler.send_header("connection", "close")
            handler.end_headers()
            for chunk in upstream.iter_raw():
                handler.wfile.write(chunk)
                handler.wfile.flush()
        except OSError:
            pass  # the CLI hung up, e.g. closing its stream after the reply
        finally:
            upstream.close()
            handler.close_connection = True

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._backend.close()


@dataclass(frozen=True)
class _Server:
    base_url: str
    agent_name: str
    marker: str


@pytest.fixture
def server(
    mock_llm_server_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[_Server]:
    """A local server with one registered openai-agents agent on the mock LLM, and its runner."""
    from omnigent.chat import _start_local_server, _stop_local_server, _wait_for_server

    suffix = uuid.uuid4().hex[:6]
    agent_name = f"rate-limited-run-{suffix}"
    model = f"mock-{suffix}"
    marker = f"RATE_LIMITED_RUN_OK_{suffix}"
    # Restored at teardown: a later in-process test on this worker must not resolve models
    # against the mock LLM.
    monkeypatch.setenv("OPENAI_API_KEY", "mock-key")
    monkeypatch.setenv("OPENAI_BASE_URL", f"{mock_llm_server_url}/v1")
    agent_yaml = tmp_path / f"{agent_name}.yaml"
    agent_yaml.write_text(
        yaml.safe_dump(
            {
                "name": agent_name,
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
    reset_mock_llm(mock_llm_server_url)
    configure_mock_llm(mock_llm_server_url, [{"text": marker}] * 4, key=model)
    port = find_free_port()
    started = _start_local_server(agent_yaml, port, ephemeral=True)
    try:
        _wait_for_server(port, started)
        yield _Server(f"http://127.0.0.1:{port}", agent_name, marker)
    finally:
        _stop_local_server(started)


def _run(
    home: Path, server_url: str, *args: str
) -> tuple[subprocess.CompletedProcess[str], float]:
    """Run ``omnigent run *args`` against *server_url*, with CLI state isolated under *home*."""
    home.mkdir(parents=True, exist_ok=True)
    env = isolated_process_env(home, {"TERM": "dumb"}, None)
    started = time.monotonic()
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "from omnigent.cli import main\n\nmain()\n",
            *("run", "--server", server_url, *args),
        ],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=240,
    )
    return proc, time.monotonic() - started


def test_run_waits_out_a_rate_limited_send_and_answers(server: _Server, tmp_path: Path) -> None:
    door = _Door(server.base_url, 429, _RATE_LIMIT_HEADERS, _RATE_LIMIT_BODY, times=2)
    try:
        proc, elapsed = _run(
            tmp_path / "cli-home",
            door.url,
            "--agent",
            server.agent_name,
            "-p",
            "Say hello briefly.",
        )
    finally:
        door.close()
    output = proc.stdout + proc.stderr
    print(
        f"exit {proc.returncode} in {elapsed:.1f}s; sends rejected {len(door.rejected)}, "
        f"forwarded {len(door.forwarded)}\n{output}"
    )

    assert door.rejected, f"the run never sent its prompt through the door:\n{output}"
    assert proc.returncode == 0, f"the rate-limited run failed instead of waiting:\n{output}"
    assert server.marker in proc.stdout, output
    # Two rejected sends, then one that went through; each wait was told and honored the hint.
    assert (len(door.rejected), len(door.forwarded)) == (2, 1), output
    assert len(_RETRY_LINE.findall(proc.stderr)) == 2, output
    gaps = [
        later - earlier
        for earlier, later in zip(
            door.rejected, [*door.rejected[1:], door.forwarded[0]], strict=True
        )
    ]
    assert all(gap >= _RETRY_AFTER_S for gap in gaps), gaps
    assert "Traceback (most recent call last)" not in output, output


@pytest.mark.parametrize(
    ("flag", "route"),
    [("--resume", _SESSION_ROUTE), ("--agent", _AGENTS_ROUTE)],
    ids=["resume-session-lookup", "agent-lookup"],
)
def test_run_waits_out_rate_limited_startup_lookups(
    server: _Server, tmp_path: Path, mock_llm_server_url: str, flag: str, route: str
) -> None:
    home = tmp_path / "cli-home"
    # Positive control, and the session to resume: a run with no door.
    first, _ = _run(home, server.base_url, "--agent", server.agent_name, "-p", "Say hello.")
    assert first.returncode == 0 and server.marker in first.stdout, first.stdout + first.stderr
    sessions = httpx.get(
        f"{server.base_url}/v1/sessions", params={"visibility": "all"}, trust_env=False
    ).json()["data"]
    assert len(sessions) == 1, sessions
    token = f"LOOKUP_WAITED_{uuid.uuid4().hex[:8].upper()}"
    configure_mock_llm(mock_llm_server_url, [{"text": f"ACK {token}"}], match=token)
    door = _Door(
        server.base_url,
        429,
        _RATE_LIMIT_HEADERS,
        _RATE_LIMIT_BODY,
        times=2,
        route=("GET", route),
    )
    target = sessions[0]["id"] if flag == "--resume" else server.agent_name
    try:
        proc, elapsed = _run(home, door.url, flag, target, "-p", f"Reply with {token}")
    finally:
        door.close()
    output = proc.stdout + proc.stderr
    print(
        f"run {flag}: exit {proc.returncode} in {elapsed:.1f}s; lookups rejected "
        f"{len(door.rejected)}, forwarded {len(door.forwarded)}\n{output}"
    )

    assert door.rejected, f"the run never made the lookup through the door:\n{output}"
    assert proc.returncode == 0, (
        f"`run {flag}` failed at a rate-limited start-up lookup instead of waiting:\n{output}"
    )
    assert f"ACK {token}" in proc.stdout, output
    # Both rejected lookups were waited out, each wait told, and re-sent after the hint.
    assert len(door.rejected) == 2, output
    assert len(_RETRY_LINE.findall(proc.stderr)) == 2, output
    gaps = [door.rejected[1] - door.rejected[0], door.forwarded[0] - door.rejected[1]]
    assert all(gap >= _RETRY_AFTER_S for gap in gaps), gaps
    assert "Traceback (most recent call last)" not in output, output


def test_run_stops_at_a_ban_without_retrying(server: _Server, tmp_path: Path) -> None:
    door = _Door(
        server.base_url,
        403,
        {"content-type": "application/json"},
        {"detail": _BAN_DETAIL},
        times=None,
    )
    try:
        proc, _ = _run(
            tmp_path / "cli-home",
            door.url,
            "--agent",
            server.agent_name,
            "-p",
            "Say hello briefly.",
        )
    finally:
        door.close()
    output = proc.stdout + proc.stderr

    assert proc.returncode != 0, output
    assert len(door.rejected) == 1, f"the banned send was retried:\n{output}"
    assert not _RETRY_LINE.search(proc.stderr), output
    assert server.marker not in proc.stdout, output
