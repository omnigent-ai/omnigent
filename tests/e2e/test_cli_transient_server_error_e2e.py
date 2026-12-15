"""E2E: a 502, 503, 504 or dropped connection is reported as a transient failure, not a crash.

The tests run a real server (``isolated_local_server``) behind an in-test HTTP proxy and
the real ``omnigent`` CLI, entered through ``main()`` as the console script does. The
proxy fails every ``/v1/`` request the CLI sends: it answers with a gateway or
availability status, or resets the connection without answering.

That is the server, or a gateway in front of it, failing for a moment. Each command must
say so and exit with the retryable code. It must not write a crash report, show an issue
link or a traceback, or tell the user to stop their hosts with ``omnigent stop``.

Run with::

    .venv/bin/python -m pytest tests/e2e/test_cli_transient_server_error_e2e.py -v
"""

from __future__ import annotations

import json
import socket
import struct
import subprocess
import sys
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from tests._helpers.live_server import isolated_local_server, isolated_process_env

# sysexits.h EX_TEMPFAIL: try again later.
_TEMPFAIL_EXIT_CODE = 75
_HOP_HEADERS = {"connection", "content-length", "content-encoding", "transfer-encoding", "host"}


class _FailingProxy:
    """HTTP proxy in front of the server that fails every ``/v1/`` request.

    :param backend_url: The server's URL, e.g. ``"http://127.0.0.1:6767"``.
    :param fault: ``"502"``, ``"503"`` or ``"504"`` to answer with that status, or
        ``"reset"`` to reset the connection without answering.
    """

    def __init__(self, backend_url: str, fault: str) -> None:
        self._backend_url = backend_url.rstrip("/")
        self._backend = httpx.Client(timeout=60.0, trust_env=False)
        self._fault = fault
        self._lock = threading.Lock()
        #: ``"METHOD path"`` of each request the proxy failed.
        self.failed: list[str] = []
        proxy = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:
                proxy._serve(self)

            do_POST = do_PUT = do_PATCH = do_DELETE = do_GET

            def log_message(self, format: str, *args: object) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def _serve(self, handler: BaseHTTPRequestHandler) -> None:
        length = int(handler.headers.get("content-length") or 0)
        body = handler.rfile.read(length) if length else b""
        if not handler.path.startswith("/v1/"):
            self._forward(handler, body)
            return
        with self._lock:
            self.failed.append(f"{handler.command} {handler.path.split('?', 1)[0]}")
        if self._fault == "reset":
            # SO_LINGER 0: close() sends a TCP RST, as a crashed or restarting gateway does.
            handler.connection.setsockopt(
                socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
            )
            handler.close_connection = True
            handler.connection.close()
            return
        status = int(self._fault)
        payload = json.dumps({"error": {"code": "unavailable", "message": "Try again."}})
        self._respond(handler, status, {"content-type": "application/json"}, payload.encode())

    def _forward(self, handler: BaseHTTPRequestHandler, body: bytes) -> None:
        """Send *handler*'s request, whose *body* was already read, on and relay the answer."""
        headers = {k: v for k, v in handler.headers.items() if k.lower() not in _HOP_HEADERS}
        # Always the test's own server: the request path is appended to its fixed origin.
        upstream = self._backend.request(
            handler.command, f"{self._backend_url}{handler.path}", headers=headers, content=body
        )
        kept = {k: v for k, v in upstream.headers.items() if k.lower() not in _HOP_HEADERS}
        self._respond(handler, upstream.status_code, kept, upstream.content)

    @staticmethod
    def _respond(
        handler: BaseHTTPRequestHandler, status: int, headers: dict[str, str], body: bytes
    ) -> None:
        handler.send_response(status)
        for name, value in headers.items():
            handler.send_header(name, value)
        handler.send_header("content-length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._backend.close()


def _seed_claude_chat(home: Path) -> None:
    """Write one Claude Code transcript under *home* for ``omnigent import`` to find."""
    project = home / ".claude" / "projects" / "-repo"
    project.mkdir(parents=True, exist_ok=True)
    rows = [
        {
            "type": "user",
            "uuid": "u-1",
            "cwd": "/repo",
            "message": {"role": "user", "content": "inspect TODO.md"},
        },
        {
            "type": "assistant",
            "uuid": "a-1",
            "parentUuid": "u-1",
            "cwd": "/repo",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "done"}]},
        },
    ]
    (project / f"{uuid.uuid4()}.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
    )


def _run_cli(home: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run ``omnigent <args>`` headlessly through ``main()``, with CLI state under *home*."""
    home.mkdir(parents=True, exist_ok=True)
    return subprocess.run(
        [sys.executable, "-c", "from omnigent.cli import main\n\nmain()\n", *args],
        env=isolated_process_env(home, {"TERM": "dumb", "COLUMNS": "200"}, None),
        cwd=home,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
    )


@pytest.mark.timeout(180)
@pytest.mark.parametrize("fault", ["502", "503", "504", "reset"])
@pytest.mark.parametrize("command", ["session export", "usage", "attach", "import"])
def test_cli_reports_a_transient_server_failure_without_crashing(
    tmp_path: Path, command: str, fault: str
) -> None:
    """Every ``/v1/`` request fails: the command reports a transient failure and exits 75.

    ``session export`` and ``usage`` leave the HTTP error to ``main()``. ``attach`` and
    ``import`` report the server's answer themselves. None of them may treat the failure
    as a crash or blame stale host processes.
    """
    home = tmp_path / "cli-home"
    session_id = f"conv_{uuid.uuid4().hex}"
    args = {
        "session export": ["session", "export", "--id", session_id],
        "usage": ["usage"],
        "attach": ["attach", session_id],
        "import": ["import", "--harness", "claude", "--last", "1", "--no-host"],
    }[command]
    if command == "session export":
        args += ["--output", str(tmp_path / "export.jsonl")]
    if command == "import":
        _seed_claude_chat(home)
    with isolated_local_server(tmp_path / "server") as base_url:
        proxy = _FailingProxy(base_url, fault)
        try:
            result = _run_cli(home, *args, "--server", proxy.url)
        finally:
            proxy.close()

    output = result.stdout + result.stderr
    # Positive evidence: the CLI's request reached the proxy and was failed.
    assert proxy.failed, f"the CLI sent no /v1/ request; output:\n{output}"

    failures = []
    crash_reports = sorted((home / ".omnigent" / "crashes").glob("crash-*"))
    if crash_reports or "File an issue" in output or "Traceback" in output:
        failures.append(f"the failure was reported as a crash (crash reports: {crash_reports})")
    if "omnigent stop" in output:
        failures.append("the failure was blamed on stale host processes")
    if fault == "reset":
        if "reach" not in output.lower():
            failures.append("no message saying the server couldn't be reached")
        # attach's own "couldn't reach a server" error keeps its exit code 1.
        expected_exit = 1 if command == "attach" else _TEMPFAIL_EXIT_CODE
    else:
        if f"Server unavailable ({fault})" not in output:
            failures.append(f"no 'Server unavailable ({fault})' message")
        expected_exit = _TEMPFAIL_EXIT_CODE
    if result.returncode != expected_exit:
        failures.append(f"exit code {result.returncode}, expected {expected_exit}")
    assert not failures, (
        "\n".join(failures)
        + f"\nfailed requests: {proxy.failed}\nexit code {result.returncode}; output:\n{output}"
    )
