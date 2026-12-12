"""E2E: the event-loop watchdog reports a 2.5 s stall, once per minute, with its stack.

The server's watchdog thread logs ``server_event_loop_stalled`` with the loop
thread's stack when the loop stops advancing. Production loops mostly stall for
1-5 s, so the report has to fire well below 5 s, still at most once per minute.

The server and its debug-log sink are real. The sink ships rows to a local
endpoint that speaks the ingest contract, so the test sees exactly the row the
log table would. A bootstrap starts a task on the server's loop that, when the
test drops a trigger file, holds the loop for 2.5 s in a named function. The
test blocks the loop twice within a minute while a probe GETs ``/health``, then
expects one stall report whose stack names the blocking function: the second
stall falls inside the report interval.

Run: uv run --no-sync pytest tests/e2e/test_event_loop_watchdog_short_stall_e2e.py -v -s
"""

from __future__ import annotations

import http.server
import json
import os
import threading
import time
from pathlib import Path

from tests._helpers.live_server import isolated_local_server
from tests._helpers.loop_responsiveness import ResponsivenessProbe, rest_probe

_REPO = Path(__file__).resolve().parents[2]
# Installed before the CLI starts; the blocker task waits for the test's trigger.
_LOOP_BLOCK_BOOTSTRAP = """
import asyncio
import logging
import os
import time

import uvicorn.server

_TRIGGER = os.environ["E2E_LOOP_BLOCK_TRIGGER"]
_DONE = os.environ["E2E_LOOP_BLOCK_DONE"]
_log = logging.getLogger("omnigent.e2e_loop_block")


def _hold_the_event_loop_for_the_test(seconds):
    time.sleep(seconds)


async def _block_on_request():
    held = marks = 0
    while True:
        await asyncio.sleep(0.05)
        try:
            with open(_TRIGGER) as trigger:
                request = trigger.read()
        except FileNotFoundError:
            continue
        os.unlink(_TRIGGER)
        if request == "mark":
            marks += 1
            _log.warning("e2e loop mark %d", marks)
            continue
        seconds = float(request)
        started = time.monotonic()
        _hold_the_event_loop_for_the_test(seconds)
        held += 1
        elapsed = time.monotonic() - started
        _log.warning("e2e loop block %d done after %.3fs", held, elapsed)
        with open(_DONE, "a") as done:
            done.write(f"{elapsed}\\n")


_serve = uvicorn.server.Server.serve


async def _serve_with_blocker(self, *args, **kwargs):
    asyncio.get_running_loop().create_task(_block_on_request())
    return await _serve(self, *args, **kwargs)


uvicorn.server.Server.serve = _serve_with_blocker

from omnigent.cli import main

main()
"""
_BLOCK_S = 2.5
_BLOCKS = 2
_ROW_TIMEOUT_S = 60.0
_BLOCKING_FRAME = "_hold_the_event_loop_for_the_test"
_STALL_EVENT = "server_event_loop_stalled"
# The watchdog's report interval: a stall reported before the test's blocks holds
# back the next report for this long.
_REPORT_INTERVAL_S = 60.0


class _IngestCapture:
    """Local endpoint for the debug-log sink: token mint plus row inserts."""

    def __init__(self) -> None:
        self._rows: list[dict[str, object]] = []
        self._lock = threading.Lock()
        rows, lock = self._rows, self._lock

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                if self.path.endswith("/oidc/v1/token"):
                    payload = json.dumps({"access_token": "e2e-token", "expires_in": 3600})
                elif "/tables/" in self.path:
                    with lock:
                        rows.extend(json.loads(body))
                    payload = "{}"
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                data = payload.encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_args: object) -> None:
                return

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def rows(self) -> list[dict[str, object]]:
        with self._lock:
            return list(self._rows)

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


def _request(trigger: Path, request: str) -> None:
    """Hand the bootstrap task one request: a block length in seconds, or ``mark``."""
    staged = trigger.with_name(trigger.name + ".tmp")
    staged.write_text(request)
    os.replace(staged, trigger)


def _hold_loop(trigger: Path, done: Path, count: int) -> None:
    """Have the server hold its loop once, and wait until it lets go."""
    _request(trigger, str(_BLOCK_S))
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if done.exists() and len(done.read_text().split()) >= count:
            return
        time.sleep(0.05)
    raise AssertionError(f"the server never finished loop block {count}")


def _rows_through(capture: _IngestCapture, marker: str) -> list[dict[str, object]]:
    """All rows shipped up to the bootstrap's *marker* line; earlier records ship first."""
    deadline = time.monotonic() + _ROW_TIMEOUT_S
    while time.monotonic() < deadline:
        rows = capture.rows()
        if any(marker in str(row.get("message", "")) for row in rows):
            return rows
        time.sleep(0.2)
    shipped = len(capture.rows())
    raise AssertionError(f"debug-log sink never shipped {marker!r}; got {shipped} rows")


def test_a_short_loop_stall_is_reported_once_with_its_stack(tmp_path: Path) -> None:
    capture = _IngestCapture()
    trigger, done = tmp_path / "loop-block-trigger", tmp_path / "loop-block-done"
    try:
        with (
            isolated_local_server(
                tmp_path / "server",
                bootstrap=_LOOP_BLOCK_BOOTSTRAP,
                env={
                    "E2E_LOOP_BLOCK_TRIGGER": str(trigger),
                    "E2E_LOOP_BLOCK_DONE": str(done),
                    "OMNIGENT_DEBUG_LOG_CLIENT_ID": "e2e-client",
                    "OMNIGENT_DEBUG_LOG_CLIENT_SECRET": "e2e-secret",
                    "OMNIGENT_DEBUG_LOG_WORKSPACE_URL": capture.base_url,
                    "OMNIGENT_DEBUG_LOG_ENDPOINT": (
                        f"{capture.base_url}/zerobus/v1/tables/main.omnigent.debug_logs/insert"
                    ),
                },
                cwd=_REPO,
            ) as base_url,
            rest_probe(base_url, "/health") as health_call,
            ResponsivenessProbe(health_call, name="health") as health,
        ):
            health.wait_for_samples(5)
            # A stall the watchdog reported before the blocks (startup, CI contention)
            # holds back the next report; wait that interval out so block 1 is reported.
            _request(trigger, "mark")
            earlier = [
                row
                for row in _rows_through(capture, "e2e loop mark 1")
                if row.get("event_name") == _STALL_EVENT
            ]
            if earlier:
                last = max(int(row["client_time"]) for row in earlier) / 1_000_000
                time.sleep(max(0.0, last + _REPORT_INTERVAL_S + 1 - time.time()))
            windows = []
            for count in range(1, _BLOCKS + 1):
                started = ResponsivenessProbe.mark()
                _hold_loop(trigger, done, count)
                windows.append(
                    health.window(started, ResponsivenessProbe.mark(), label=f"block {count}")
                )
            rows = _rows_through(capture, f"e2e loop block {_BLOCKS} done")
    finally:
        capture.close()

    # Positive evidence: each block held the server's loop, so requests waited behind it.
    held = [float(seconds) for seconds in done.read_text().split()]
    assert len(held) == _BLOCKS and min(held) >= _BLOCK_S - 0.05, held
    for window in windows:
        assert window.max_s >= _BLOCK_S - 0.5, window.describe()

    stalls = [row for row in rows if row.get("event_name") == _STALL_EVENT]
    ours = [row for row in stalls if _BLOCKING_FRAME in str(row.get("stack_trace"))]
    print(json.dumps([{k: row.get(k) for k in ("message", "attributes")} for row in stalls]))
    assert len(ours) == 1, (
        f"watchdog stall reports for {_BLOCKS} loop blocks of {_BLOCK_S}s within a minute: "
        f"{len(ours)} (expected 1); all stall reports:\n"
        + "\n".join(f"{row.get('message')}\n{row.get('stack_trace')}" for row in stalls)
    )
    [stall] = ours
    assert str(stall.get("message", "")).startswith("Server event loop has not advanced"), stall
