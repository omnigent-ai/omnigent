"""E2E: CLI commands wait out a server rate limit, and report a limit or a ban without crashing.

The tests run a real server (``isolated_local_server``) behind an in-test HTTP proxy and
the real ``omnigent`` CLI, entered through ``main()`` as the console script does. The
proxy answers the CLI's requests on one route with a rejection, the first few times or
every time, and forwards everything else.

- A 429 is retryable. The command waits out ``Retry-After`` (or a backoff), says so on
  stderr and re-sends the request, writes included, so it succeeds once the limit lifts
  with no user action.
- A limit the command can't wait out ends with a "rate limited, retry in N s" message
  and the rate-limit exit code: no crash report, issue link or ``omnigent stop`` advice.
- The administrator ban (403 ``Execution is temporarily disabled by an administrator.``)
  is terminal: the command prints that message and exits with the ban exit code after one
  request, with no retry, sign-in prompt or crash report.

Run with::

    .venv/bin/python -m pytest tests/e2e/test_cli_server_rejection_e2e.py -v
"""

from __future__ import annotations

import itertools
import json
import re
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from tests._helpers.live_server import isolated_local_server, isolated_process_env

_BAN_DETAIL = "Execution is temporarily disabled by an administrator."
# Retry-After on 429s the command can wait out.
_SHORT_HINT_S = 1
# Retry-After past the CLI's 60 s retry budget, so the command reports the limit at once.
_LONG_HINT_S = 120
# sysexits.h: EX_TEMPFAIL (try again later) and EX_NOPERM (permission denied).
_RATE_LIMITED_EXIT_CODE = 75
_BANNED_EXIT_CODE = 77
_HOP_HEADERS = {"connection", "content-length", "content-encoding", "transfer-encoding", "host"}


@dataclass(frozen=True)
class _Rejection:
    """A response the proxy sends instead of forwarding one route.

    :param method: HTTP method to match, e.g. ``"GET"``.
    :param route: Path regex to match, e.g. ``r"/v1/sessions/[^/]+"``.
    :param status: Status to answer with, e.g. ``429``.
    :param headers: Extra response headers, e.g. ``{"retry-after": "1"}``.
    :param body: JSON body to answer with.
    :param times: Reject only the first this many matching requests, then forward them;
        ``None`` rejects every one.
    """

    method: str
    route: str
    status: int
    headers: dict[str, str]
    body: dict[str, object]
    times: int | None = None


class _RejectingProxy:
    """HTTP proxy in front of the server that answers one route with a rejection."""

    def __init__(self, backend_url: str, rejection: _Rejection) -> None:
        self._backend_url = backend_url.rstrip("/")
        self._backend = httpx.Client(timeout=60.0, trust_env=False)
        self._rejection = rejection
        self._lock = threading.Lock()
        # Monotonic times of the matching requests the proxy rejected and forwarded.
        self.rejected: list[float] = []
        self.forwarded: list[float] = []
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
        path = handler.path.split("?", 1)[0]
        rejection = self._rejection
        if handler.command == rejection.method and re.fullmatch(rejection.route, path):
            with self._lock:
                reject = rejection.times is None or len(self.rejected) < rejection.times
                (self.rejected if reject else self.forwarded).append(time.monotonic())
            if reject:
                payload = json.dumps(rejection.body).encode()
                self._respond(handler, rejection.status, rejection.headers, payload)
                return
        self._forward(handler, body)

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


def _rate_limit(method: str, route: str, retry_after_s: int, times: int | None) -> _Rejection:
    """The server's 429 for *route*, in its documented shape."""
    body: dict[str, object] = {
        "error": {
            "code": "rate_limited",
            "message": f"Too many requests; retry in {retry_after_s} s.",
            "limit": {"name": "requests", "scope": "user", "retry_after_s": retry_after_s},
        }
    }
    headers = {"retry-after": str(retry_after_s), "content-type": "application/json"}
    return _Rejection(method, route, 429, headers, body, times)


def _ban(method: str, route: str) -> _Rejection:
    """The administrator ban's 403 for *route*."""
    headers = {"content-type": "application/json"}
    return _Rejection(method, route, 403, headers, {"detail": _BAN_DETAIL})


def _run_cli(home: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run ``omnigent <args>`` headlessly through ``main()``, with CLI state under *home*."""
    home.mkdir(parents=True, exist_ok=True)
    return subprocess.run(
        [sys.executable, "-c", "from omnigent.cli import main\n\nmain()\n", *args],
        # Wide enough that a table row never wraps.
        env=isolated_process_env(home, {"TERM": "dumb", "COLUMNS": "200"}, None),
        cwd=home,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
    )


def _crash_failures(home: Path, output: str) -> list[str]:
    """Report a crash report, issue link, traceback or stale-host advice in a CLI run."""
    failures = []
    crash_reports = sorted((home / ".omnigent" / "crashes").glob("crash-*"))
    if crash_reports or "File an issue" in output or "Traceback" in output:
        failures.append(f"the rejection was reported as a crash (crash reports: {crash_reports})")
    if "omnigent stop" in output:
        failures.append("the rejection was blamed on stale host processes")
    return failures


@pytest.mark.timeout(180)
@pytest.mark.parametrize("command", ["usage", "agent add"])
def test_cli_resends_a_rate_limited_request_until_it_succeeds(
    tmp_path: Path, command: str
) -> None:
    """Two 429s, then the limit lifts: the command succeeds on its own.

    ``usage`` is a read. ``agent add`` is a write, an upload the server applies exactly
    once, so the installed agent is at version 1. Each re-send waits at least the
    server's ``Retry-After``, and each wait is announced on stderr.
    """
    home = tmp_path / "cli-home"
    if command == "usage":
        method, route, args = "GET", r"/v1/usage", ["usage"]
        name = ""
    else:
        name = f"retry-probe-{uuid.uuid4().hex[:8]}"
        agent_dir = tmp_path / name
        agent_dir.mkdir()
        (agent_dir / "config.yaml").write_text(
            f"spec_version: 1\nname: {name}\n"
            "executor:\n  type: omnigent\n  config:\n    harness: openai-agents\n"
        )
        method, route, args = "POST", r"/v1/agents", ["agent", "add", str(agent_dir)]
    with isolated_local_server(tmp_path / "server") as base_url:
        proxy = _RejectingProxy(base_url, _rate_limit(method, route, _SHORT_HINT_S, times=2))
        try:
            result = _run_cli(home, *args, "--server", proxy.url)
        finally:
            proxy.close()
        installed = _run_cli(home, "agent", "list", "--server", base_url) if name else None

    output = result.stdout + result.stderr
    # Positive evidence: the CLI's request hit the limit.
    assert proxy.rejected, f"the CLI never sent {method} {route}; output:\n{output}"

    failures = _crash_failures(home, output)
    if result.returncode != 0:
        failures.append(f"exit code {result.returncode}, expected 0 once the limit lifted")
    if (len(proxy.rejected), len(proxy.forwarded)) != (2, 1):
        failures.append(
            f"the request was sent {len(proxy.rejected)} time(s) into the limit and "
            f"{len(proxy.forwarded)} after it; expected 2 and 1, a re-send after each 429"
        )
    attempts = sorted(proxy.rejected + proxy.forwarded)
    gaps = [later - earlier for earlier, later in itertools.pairwise(attempts)]
    if gaps and min(gaps) < 0.9 * _SHORT_HINT_S:
        failures.append(f"re-sent {min(gaps):.2f}s after a 429 with Retry-After: {_SHORT_HINT_S}")
    retrying = [line for line in result.stderr.splitlines() if "retrying in" in line]
    if len(retrying) != 2:
        failures.append(f"expected 2 'rate limited, retrying in N s' lines, got {retrying}")
    if installed is not None:
        rows = [line.split() for line in installed.stdout.splitlines() if name in line]
        if installed.returncode != 0 or len(rows) != 1 or "1" not in rows[0]:
            failures.append(f"{name} is not installed exactly once, at version 1:\n{installed}")
    assert not failures, (
        "\n".join(failures) + f"\nexit code {result.returncode}; output:\n{output}"
    )


@pytest.mark.timeout(180)
@pytest.mark.parametrize("kind", ["rate_limited", "banned"])
@pytest.mark.parametrize("command", ["session export", "session create"])
def test_cli_reports_a_server_rejection_without_crashing(
    tmp_path: Path, command: str, kind: str
) -> None:
    """A limit the command can't wait out, or the ban, ends with a calm message and exit code.

    The 429's ``Retry-After`` is past the CLI's retry budget, so the command reports it at
    once. ``session export`` leaves an unhandled HTTP error to ``main()``; ``session
    create`` reports the server's answer itself. Both must classify a 429 as rate limiting
    and the ban 403 as terminal, never as a crash or a stale-host problem.
    """
    if command == "session export":
        method, route = "GET", r"/v1/sessions/[^/]+"
        args = ["session", "export", "--id", f"conv_{uuid.uuid4().hex}"]
        args += ["--output", str(tmp_path / "export.jsonl")]
    else:
        method, route = "POST", r"/v1/sessions"
        args = ["session", "create", "--agent-id", f"ag_{uuid.uuid4().hex}"]
        args += ["--host-id", uuid.uuid4().hex, "--workspace", str(tmp_path / "work"), "-m", "hi"]
    rejection = (
        _rate_limit(method, route, _LONG_HINT_S, times=None)
        if kind == "rate_limited"
        else _ban(method, route)
    )
    home = tmp_path / "cli-home"
    with isolated_local_server(tmp_path / "server") as base_url:
        proxy = _RejectingProxy(base_url, rejection)
        try:
            result = _run_cli(home, *args, "--server", proxy.url)
        finally:
            proxy.close()

    output = result.stdout + result.stderr
    # Positive evidence: the CLI sent the request the proxy rejected.
    assert proxy.rejected, f"the CLI never sent {method} {route}; output:\n{output}"

    failures = _crash_failures(home, output)
    if len(proxy.rejected) != 1:
        failures.append(f"the rejected request was sent {len(proxy.rejected)} times, not once")
    if kind == "rate_limited":
        if result.returncode != _RATE_LIMITED_EXIT_CODE:
            failures.append(
                f"exit code {result.returncode}, expected {_RATE_LIMITED_EXIT_CODE} (rate limited)"
            )
        if "rate limit" not in output.lower() or f"{_LONG_HINT_S} s" not in output:
            failures.append(f"no 'rate limited, retry in {_LONG_HINT_S} s' message")
    else:
        if result.returncode != _BANNED_EXIT_CODE:
            failures.append(
                f"exit code {result.returncode}, expected {_BANNED_EXIT_CODE} (banned)"
            )
        if _BAN_DETAIL not in output:
            failures.append("the administrator's message was not shown")
        if "omnigent login" in output:
            failures.append("the ban was treated as a sign-in problem")
    assert not failures, (
        "\n".join(failures) + f"\nexit code {result.returncode}; output:\n{output}"
    )
