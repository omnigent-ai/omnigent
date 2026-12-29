"""E2E: an idle session's stuck forwarder post slows to a slow lane, and still lands.

Drives a real server, a real claude-native parent session and the forwarder loop runners run as
its own process, through an in-test door. The retry budget is shortened by
``OMNIGENT_NATIVE_POST_RETRY_BUDGET_S`` and the slow lane by
``OMNIGENT_NATIVE_POST_IDLE_RETRY_S``. The parent is idle: nothing else posts while one
sub-agent's start fails with 500 for several budgets.

With no other post getting through, no healthy time accrues, so the start can't be given up.
Once it has failed for the budget it must retry only in the slow lane, not at the 30 s backoff
cap forever, and it must still land once the server takes it: no dead letter, no drop error.
"""

from __future__ import annotations

import itertools
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from tests._helpers.live_server import isolated_local_server
from tests._helpers.native_bridge import isolated_subprocess_bridge_root
from tests._helpers.native_session import create_native_session
from tests.e2e.test_claude_native_forwarder_stuck_post_budget_e2e import (
    _FIRST_FAILURE_TIMEOUT_S,
    _GIVE_UP_LOG,
    _HOP_HEADERS,
    _SUBAGENT_ID,
    _bridge_dir,
    _dead_letters,
    _forwarder,
    _http,
    _write_claude_transcript,
)

pytestmark = pytest.mark.min_runner_version("0.26.0")

_BUDGET_S = 20
# The slow lane retries every 60 s give or take 25%, so at least 45 s apart; the backoff cap
# spaces retries at most 30 s apart.
_IDLE_RETRY_S = 60
_SLOW_GAP_S = 40.0
# Retries from a failure this long after the first are in the slow lane; the margin covers
# the door seeing the first failure slightly after the forwarder does.
_SLOW_FROM_S = _BUDGET_S + 2.0
# The start fails for over seven budgets, then the server takes it.
_OUTAGE_S = 150.0
_WATCH_S = 300.0


class _StartDoor:
    """Forward every request to the server, but fail one sub-agent's start with 500 for
    *outage_s* from its first failure; then let it through. Records the start's failed and
    accepted posts."""

    def __init__(self, origin: str, outage_s: float) -> None:
        self._origin = origin
        self._outage_s = outage_s
        self._upstream = httpx.Client(trust_env=False, timeout=60.0)
        self._lock = threading.Lock()
        self.failed_starts: list[float] = []
        self.accepted_starts: list[float] = []
        door = self

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                door._relay(self)

            do_POST = do_PUT = do_PATCH = do_DELETE = do_GET

            def log_message(self, format: str, *args: object) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    @staticmethod
    def _is_start(handler: BaseHTTPRequestHandler, body: bytes) -> bool:
        if handler.command != "POST" or not handler.path.endswith("/events") or not body:
            return False
        try:
            event = json.loads(body)
        except ValueError:
            return False
        data = event.get("data") if isinstance(event, dict) else None
        return (
            isinstance(event, dict)
            and event.get("type") == "external_subagent_start"
            and isinstance(data, dict)
            and data.get("subagent_id") == _SUBAGENT_ID
        )

    def _relay(self, handler: BaseHTTPRequestHandler) -> None:
        body = handler.rfile.read(int(handler.headers.get("content-length") or 0))
        now = time.monotonic()
        is_start = self._is_start(handler, body)
        with self._lock:
            first = self.failed_starts[0] if self.failed_starts else None
            failing = is_start and (first is None or now - first < self._outage_s)
            if failing:
                self.failed_starts.append(now)
        if failing:
            payload = json.dumps({"detail": "Internal Server Error"}).encode()
            handler.send_response(500)
            handler.send_header("content-type", "application/json")
            handler.send_header("content-length", str(len(payload)))
            handler.end_headers()
            handler.wfile.write(payload)
            return
        headers = {k: v for k, v in handler.headers.items() if k.lower() not in _HOP_HEADERS}
        response = self._upstream.request(
            handler.command, self._origin + handler.path, headers=headers, content=body
        )
        if is_start and response.is_success:
            with self._lock:
                self.accepted_starts.append(now)
        handler.send_response(response.status_code)
        for name, value in response.headers.items():
            if name.lower() not in _HOP_HEADERS:
                handler.send_header(name, value)
        handler.send_header("content-length", str(len(response.content)))
        handler.end_headers()
        handler.wfile.write(response.content)

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._upstream.close()


@pytest.mark.timeout(480)
def test_an_idle_parents_stuck_start_retries_in_the_slow_lane_and_still_lands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The start fails for over seven 20 s budgets while nothing else posts.

    Past the budget the forwarder re-posts it only in the 60 s slow lane, never at the 30 s
    backoff cap, and never gives it up: once the server takes it, it lands exactly once.
    """
    transcript = _write_claude_transcript(tmp_path / "claude")
    with (
        isolated_subprocess_bridge_root(monkeypatch) as bridge_root,
        isolated_local_server(tmp_path / "server") as base_url,
    ):
        parent_id = str(create_native_session(_http, base_url, harness="claude")["session_id"])
        door = _StartDoor(base_url, _OUTAGE_S)
        try:
            bridge = _bridge_dir(bridge_root / "launch", transcript)
            with _forwarder(
                door.url,
                parent_id,
                bridge,
                tmp_path / "runner-home",
                bridge_root.parent.parent,
                _BUDGET_S,
                extra_env={"OMNIGENT_NATIVE_POST_IDLE_RETRY_S": str(_IDLE_RETRY_S)},
            ) as log:
                deadline = time.monotonic() + _FIRST_FAILURE_TIMEOUT_S
                while not door.failed_starts and time.monotonic() < deadline:
                    time.sleep(0.2)
                end = (
                    door.failed_starts[0] if door.failed_starts else time.monotonic()
                ) + _WATCH_S
                while time.monotonic() < end and not door.accepted_starts:
                    time.sleep(0.5)
                # Watch a little longer for a duplicate post of the landed start.
                time.sleep(3.0)
            dead = [
                letter
                for letter in _dead_letters(bridge)
                if letter.get("event_type") == "external_subagent_start"
            ]
            log_text = log.read_text(errors="replace")
        finally:
            door.close()

    first = door.failed_starts[0] if door.failed_starts else 0.0
    posts = door.failed_starts + door.accepted_starts[:1]
    gaps = [(earlier - first, later - earlier) for earlier, later in itertools.pairwise(posts)]
    diagnostics = (
        f"\nfailed starts at {[round(at - first, 1) for at in door.failed_starts]} s; "
        f"accepted at {[round(at - first, 1) for at in door.accepted_starts]} s; "
        f"gaps {[round(gap, 1) for _, gap in gaps]} s; dead letters {dead}; "
        f"drop log lines {log_text.count(_GIVE_UP_LOG)}"
        f"\n--- forwarder log tail\n{log_text[-3000:]}"
    )
    print(diagnostics)
    # Positive evidence: the forwarder kept re-posting the start past the budget.
    assert door.failed_starts and door.failed_starts[-1] - first > _SLOW_FROM_S, (
        "the start didn't keep failing past the budget" + diagnostics
    )

    failures = []
    late = [(at, gap) for at, gap in gaps if at >= _SLOW_FROM_S]
    fast = [f"{gap:.1f} s after {at:.1f} s" for at, gap in late if gap < _SLOW_GAP_S]
    if not late:
        failures.append("no re-post after the budget to check")
    if fast:
        failures.append(
            f"past its {_BUDGET_S} s budget the start was re-posted {', '.join(fast)}, not in "
            f"the {_IDLE_RETRY_S} s slow lane: an idle session's stuck post retries at the "
            "backoff cap forever"
        )
    if dead or log_text.count(_GIVE_UP_LOG):
        failures.append("the start was given up instead of landing")
    if len(door.accepted_starts) != 1:
        failures.append(
            f"the start reached the server {len(door.accepted_starts)} time(s) after the "
            "server took it, not once"
        )
    assert not failures, "\n".join(failures) + diagnostics
