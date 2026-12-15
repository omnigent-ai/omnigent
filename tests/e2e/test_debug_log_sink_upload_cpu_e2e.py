"""E2E server-CPU budget: the debug-log sink's uploads at a production row rate.

With the ``OMNIGENT_DEBUG_LOG_*`` variables set, the server ships every log row it
writes, plus a start and an end audit row for every HTTP request, to a ZeroBus
ingest endpoint. A daemon thread uploads queued rows in batches of up to
``_BATCH_MAX_RECORDS``. At the few rows per second a busy server writes, rows
arrive one or two at a time, so each upload POST carries very few rows, and the
fixed cost of a POST (request build, socket round trip, response parse, on both
ends) is paid again for almost every row.

This boots a real ``omnigent server`` on SQLite with the sink pointed at a local
ingest stand-in: a separate process that mints the OAuth token, accepts the insert
POSTs like the ZeroBus REST endpoint, and records each POST's rows and receive
time. The test paces a request mix (session snapshot, its items, the session list,
an occasional create) at about 13 rows per second, a busy production server's
rate, and measures the CPU of the server and the stand-in together, per request,
net of what both burn while idle. A second server from the same tree, with the
sink off, gets the same paced mix in alternating segments; its CPU per request
normalizes for how fast the shared machine runs the same work at the time. That
control never touches the sink, so the code under test can't move it. (With the
sink on, every request writes audit rows, so no request to the same server could
serve as a control.)

Correctness always runs: every request succeeds; the stand-in receives exactly the
rows the server queued, each once, byte-identical, and in queue order, including
rows queued just before the server is stopped; inside the server, uploads start
once what is left of the linger after the sender takes the batch's first row has
passed (the linger counts from when that row was logged), with the p95 excess over
that within ``IN_SINK_EXCESS_P95_S``;
as a coarse end-to-end guard, each row written from the measured window on reaches
the stand-in within ``LINGER_BOUND_S`` plus ``DELAY_EPSILON_S`` of its creation
(startup rows are left out of both checks: while the server starts up, the sender
thread waits on the interpreter like every other thread); and no POST
carries more than ``_BATCH_MAX_RECORDS`` rows, after a burst that queues more than
that. The test stops the server with SIGTERM, as a deployment does. That exit skips
the interpreter's exit hooks (uvicorn re-raises the signal once its graceful
shutdown ends), so the sink's own shutdown drain never runs then, and a row still
waiting to be uploaded when the process ends is lost: every row queued before the
signal must arrive, and rows written during the shutdown must not be held back.
Three smaller servers cover the other stops: one stopped with SIGTERM
``QUIET_BEFORE_STOP_S`` after its last request, so no batch is waiting and the rows
it writes during the shutdown start one of their own, which must reach the stand-in
within ``SHUTDOWN_UPLOAD_BOUND_S``; one served by a bare uvicorn server (nothing marks
its shutdown before the app's own), stopped with SIGTERM; and one stopped with
SIGINT, whose exit does run the sink's drain. A test-owned bootstrap,
identical on every branch, writes each row to a file as the sink queues it.

Two mechanism checks always run too: at this row rate the sink sends at most
``MAX_POSTS_PER_REQUEST`` POSTs per request and at least ``MIN_ROWS_PER_POST`` rows
per POST (after checking that the paced generator reached its rate, so a slow
runner fails for that reason instead), and a state probe shows the control server
runs no sink and no uploader thread, while the measured server runs both.

The budget is a constant, identical on every branch. CPU time depends on the
machine, so the budget assertion runs only with ``OMNIGENT_CPU_BUDGETS=1``, which
also lengthens the windows:

    OMNIGENT_CPU_BUDGETS=1 .venv/bin/python -m pytest \
        tests/e2e/test_debug_log_sink_upload_cpu_e2e.py -q -s -p no:randomly
"""

from __future__ import annotations

import json
import os
import signal
import statistics
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests._helpers.cpu_budget import (
    cpu_budgets_enabled,
    process_tree_cpu_s,
    requires_cpu_budgets,
    server_pid,
)
from tests._helpers.live_server import isolated_local_server, terminate_process

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="reads /proc for server CPU accounting",
)

_REPO = Path(__file__).resolve().parents[2]

FULL_LOAD = cpu_budgets_enabled()
# Paced request rate. Each request writes a start and an end audit row, and some
# write log rows too, so this is about 13 rows per second, a busy server's rate.
REQUESTS_PER_S = 5.7
# The measured window is this many paced segments on the sink's server, each
# followed by the same segment on the sink-off control server.
SEGMENTS = 5 if FULL_LOAD else 2
SEGMENT_REQUESTS = 60 if FULL_LOAD else 50
WINDOW_REQUESTS = SEGMENTS * SEGMENT_REQUESTS
WARMUP_REQUESTS = 40 if FULL_LOAD else 10
IDLE_WINDOW_S = 10.0 if FULL_LOAD else 2.0
SESSIONS = 6
# Concurrent requests that queue more rows than one upload may carry.
BURST_REQUESTS = 80
BURST_WORKERS = 16
# Requests sent right before the server is stopped, whose rows must still ship.
SHUTDOWN_BURST_REQUESTS = 20
# Paced requests the smaller stopped servers answer before their stop.
SIGINT_REQUESTS = 10
# Quiet time before a stop that lands with no batch waiting, so rows the server
# writes once the signal arrives start a batch of their own.
QUIET_BEFORE_STOP_S = 0.75
# Quiet time before the shutdown burst, so earlier rows have all been uploaded.
SETTLE_S = 2.0

# Rows per upload POST may not exceed the sink's batch cap.
BATCH_CAP = 100
# At a busy server's row rate, uploads must share POSTs: one row per POST costs the
# server and the ingest service a full request each. Measured over the window.
MAX_POSTS_PER_REQUEST = 1.0
MIN_ROWS_PER_POST = 2.5
# How long the sink may hold a row before uploading it, plus slack for the POST
# itself and a loaded machine.
LINGER_BOUND_S = 0.25
DELAY_EPSILON_S = 0.5
# Once the server is shutting down, a row may not wait for company: each must reach
# the endpoint within this long of its creation, well under the linger.
SHUTDOWN_UPLOAD_BOUND_S = 0.2
# A slow ingest endpoint's time per insert: longer than a test server's shutdown,
# and short enough that an upload in flight plus the one the shutdown starts fit
# well inside the server's bounded wait for them (2 s).
SLOW_INSERT_S = 0.6
# Inside the server, a batch's upload should start once what is left of the linger
# after the sender takes its first row has passed (the linger counts from when that
# row was logged). The excess over that is thread wakeup and interpreter hand-off;
# its p95 over at least this many uploads may not pass the bound. Rare scheduler
# stalls, which an unlingering sender sees too, are left to the end-to-end check.
MIN_CHECKED_UPLOADS = 50
IN_SINK_EXCESS_P95_S = 0.05
# The paced generator must reach this share of REQUESTS_PER_S for the per-POST
# checks to mean anything.
MIN_PACED_RATE_SHARE = 0.9

# Server plus stand-in CPU per paced request, net of idle, divided by the sink-off
# control server's CPU per request of the same paced mix. Set before the proof runs at
# the geometric midpoint of 6 separately started calibration runs' extremes (3 per
# sender, interleaved, with the recorder's bookkeeping kept out of the window): the
# unbatched sender's lowest (1.332) and the batched sender's highest (1.121).
CPU_RATIO_BUDGET = 1.222

_ROWS_FILE_ENV = "E2E_SINK_ROWS_FILE"
_POSTS_FILE_ENV = "E2E_SINK_POSTS_FILE"
_STATE_FILE_ENV = "E2E_SERVER_STATE_FILE"
_REPORT_ENV = "E2E_DEBUG_LOG_SINK_REPORT"
_TOKEN = "stand-in-token"
_TABLE = "main.default.debug_logs"

# Test-owned row recorder, run in the server before the CLI; identical on every
# branch. As emit captures each row it appends the row's id and creation time to a
# file, in queue order (emit captures and enqueues a row under the handler lock);
# outside the CPU-budget window the line is written before the row is queued, so it
# survives an exit that skips the interpreter's exit hooks (inside that window the
# lines are held and written when it ends, before any stop). As the sender redacts a
# row it takes, it appends the digest of the row exactly as it will be sent. For
# each upload it also writes when the sender took the batch's first row, when that
# row was logged, and when the POST started, so the test can see what the sender
# itself adds.
_ROW_RECORDER_BOOTSTRAP = r"""
import hashlib as _hashlib
import json as _json
import os as _os
import time as _time

import signal as _signal
import threading as _threading

import omnigent as _omnigent
import omnigent.debug_logging as _dl

_out = _os.open(
    _os.environ["E2E_SINK_ROWS_FILE"], _os.O_WRONLY | _os.O_CREAT | _os.O_APPEND, 0o600
)
_os.write(_out, ("imported_from " + _omnigent.__file__ + "\n").encode())
_capture_row = _dl._capture_row
_redact_row = _dl._redact_row


# While the CPU budget is measured, the recorder only keeps each row (an append
# under a lock) and writes nothing: the first SIGUSR2 starts that, the next one
# writes the kept lines in order, digests included, before the state probe
# answers. Outside that window it writes each line at once. The sender never
# changes a row after redacting it (it serializes the batch as is), so a digest
# taken later is the digest of the row as sent.
_lock = _threading.Lock()
_deferred = []
_deferring = [False]


def _line(kind, log_id, value):
    if kind == "D":
        canonical = _json.dumps(value, sort_keys=True, separators=(",", ":"))
        value = _hashlib.sha256(canonical.encode()).hexdigest()
    return f"{kind} {log_id} {value}\n".encode()


def _record(kind, log_id, value):
    with _lock:
        if _deferring[0]:
            _deferred.append((kind, log_id, value))
        else:
            _os.write(_out, _line(kind, log_id, value))


# A row is queued once it is captured on the thread that logged ("Q"); it is
# redacted, exactly as it will be sent, on the sender thread as it is taken ("D").
# A row lost before it is taken has a "Q" line and no "D" line.
def _recording_capture_row(record, source):
    row = _capture_row(record, source)
    _record("Q", row["log_id"], row["client_time"])
    return row


def _recording_redact_row(row):
    row = _redact_row(row)
    _record("D", row["log_id"], row)
    return row


_dl._capture_row = _recording_capture_row
_dl._redact_row = _recording_redact_row

_posts = _os.open(
    _os.environ["E2E_SINK_POSTS_FILE"], _os.O_WRONLY | _os.O_CREAT | _os.O_APPEND, 0o600
)
_taken = {}
_collect = _dl.DebugLogHandler._collect_batch


def _timed_collect(self, wait, *args, **kwargs):
    called = _time.time()
    batch = _collect(self, wait, *args, **kwargs)
    if batch and isinstance(batch[0].get("client_time"), int):
        created = batch[0]["client_time"] / 1_000_000
        # A first row already queued is taken at the call; a later one, once logged.
        _taken[batch[0]["log_id"]] = (max(called, created), created)
    return batch


_post = _dl.ZerobusLogHandler._post


_deferred_posts = []


def _timed_post(self, batch):
    if batch and batch[0].get("log_id") in _taken:
        taken, created = _taken.pop(batch[0]["log_id"])
        timing = (taken, created, _time.time(), len(batch))
        with _lock:
            if _deferring[0]:
                _deferred_posts.append(timing)
            else:
                _os.write(_posts, ("%.6f %.6f %.6f %d\n" % timing).encode())
    return _post(self, batch)


_dl.DebugLogHandler._collect_batch = _timed_collect
_dl.ZerobusLogHandler._post = _timed_post

_state_probe = _signal.getsignal(_signal.SIGUSR2)


def _toggle_deferring(signum):
    with _lock:
        if _deferring[0]:
            for entry in _deferred:
                _os.write(_out, _line(*entry))
            for timing in _deferred_posts:
                _os.write(_posts, ("%.6f %.6f %.6f %d\n" % timing).encode())
            _os.write(_out, f"F {len(_deferred)} {len(_deferred_posts)}\n".encode())
            _deferred.clear()
            _deferred_posts.clear()
        _deferring[0] = not _deferring[0]
    # The state probe answers last, so once it has answered the toggle is done.
    if callable(_state_probe):
        _state_probe(signum, None)


# Python runs signal handlers on the main thread, which also logs rows and may hold
# the lock at that moment, so the toggle runs on a thread of its own.
def _on_sigusr2(signum, frame):
    _threading.Thread(
        target=_toggle_deferring, args=(signum,), name="e2e-recorder-toggle", daemon=True
    ).start()


_signal.signal(_signal.SIGUSR2, _on_sigusr2)

from omnigent.cli import main

main()
"""

# Test-owned state probe, run in each server before the CLI; identical on every
# branch. On SIGUSR2 (which the server doesn't use) it writes whether the debug-log
# sink is enabled and the names of the process's threads; it costs nothing until then.
_STATE_PROBE_PREFIX = r"""
import json as _probe_json
import os as _probe_os
import signal as _probe_signal
import threading as _probe_threading

import omnigent.debug_logging as _probe_dl


def _probe_report(signum, frame):
    state = {
        "sink_enabled": _probe_dl.debug_sink_enabled(),
        "threads": sorted(thread.name for thread in _probe_threading.enumerate()),
    }
    path = _probe_os.environ["E2E_SERVER_STATE_FILE"]
    with open(path + ".tmp", "w") as out:
        _probe_json.dump(state, out)
    _probe_os.replace(path + ".tmp", path)


_probe_signal.signal(_probe_signal.SIGUSR2, _probe_report)
"""
_CLI_MAIN = "from omnigent.cli import main\n\nmain()\n"

# Serves the app like a launcher that runs a bare uvicorn server, which marks no
# shutdown before the app's own lifespan shutdown. Test-owned, identical on every branch.
_BARE_UVICORN_PREFIX = r"""
import uvicorn.server as _uvicorn_server

import omnigent.server.graceful_shutdown as _graceful

_graceful.ShutdownSignalingServer = _uvicorn_server.Server
"""

# Local ZeroBus stand-in: mints the token and accepts insert POSTs over HTTP/1.1
# keep-alive, as the sink's client uses. It parses each body, as the ingest service
# must, and keeps the rows in memory; GET /_dump returns them with digests.
_STAND_IN = r"""
import hashlib
import json
import os
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOKEN = sys.argv[2]
# Seconds each insert takes, like a slow ingest endpoint; a row counts as received
# only if its client is still connected once that time is up.
INSERT_DELAY_S = float(sys.argv[3]) if len(sys.argv) > 3 else 0.0
lock = threading.Lock()
posts = []
mints = [0]


def digest(row):
    canonical = json.dumps(row, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def reply(self, status, body):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        received = time.time()
        if self.path == "/oidc/v1/token":
            with lock:
                mints[0] += 1
            self.reply(200, json.dumps({"access_token": TOKEN, "expires_in": 3600}).encode())
        elif self.path.startswith("/zerobus/v1/tables/") and self.path.endswith("/insert"):
            if self.headers.get("Authorization") != "Bearer " + TOKEN:
                self.reply(401, b"{}")
                return
            rows = json.loads(body)
            if INSERT_DELAY_S:
                time.sleep(INSERT_DELAY_S)
                if not self.client_still_connected():
                    return  # the client died mid-upload: these rows never landed
            with lock:
                posts.append((received, len(body), rows))
            self.reply(200, b"{}")
        else:
            self.reply(404, b"{}")

    def client_still_connected(self):
        self.connection.setblocking(False)
        try:
            return self.connection.recv(1, socket.MSG_PEEK) != b""
        except BlockingIOError:
            return True
        except OSError:
            return False
        finally:
            self.connection.setblocking(True)

    def do_GET(self):
        if self.path != "/_dump":
            self.reply(404, b"{}")
            return
        with lock:
            snapshot = list(posts)
            minted = mints[0]
        dumped = [
            {
                "received": received,
                "bytes": size,
                "rows": [
                    [row["log_id"], digest(row), row["client_time"], row.get("event_name")]
                    for row in rows
                ],
            }
            for received, size, rows in snapshot
        ]
        self.reply(200, json.dumps({"mints": minted, "posts": dumped}).encode())


server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
server.daemon_threads = True
port_file = sys.argv[1]
with open(port_file + ".tmp", "w") as out:
    out.write(str(server.server_address[1]))
os.replace(port_file + ".tmp", port_file)
server.serve_forever()
"""


@dataclass
class StandIn:
    """The running ingest stand-in."""

    url: str
    pid: int

    def dump(self) -> dict[str, Any]:
        response = httpx.get(f"{self.url}/_dump", timeout=30, trust_env=False)
        response.raise_for_status()
        return response.json()


@contextmanager
def _stand_in(tmp_path: Path, *, insert_delay_s: float = 0.0) -> Iterator[StandIn]:
    port_file = tmp_path / "stand-in.port"
    log = (tmp_path / "stand-in.log").open("w")
    proc = subprocess.Popen(
        [sys.executable, "-I", "-c", _STAND_IN, str(port_file), _TOKEN, str(insert_delay_s)],
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    try:
        deadline = time.monotonic() + 30
        while not port_file.exists():
            assert proc.poll() is None, "ingest stand-in exited before listening"
            assert time.monotonic() < deadline, "ingest stand-in never listened"
            time.sleep(0.05)
        yield StandIn(url=f"http://127.0.0.1:{port_file.read_text()}", pid=proc.pid)
    finally:
        terminate_process(proc)
        log.close()


def _sink_env(stand_in: StandIn, rows_file: Path) -> dict[str, str]:
    return {
        "OMNIGENT_DEBUG_LOG_CLIENT_ID": "e2e-client",
        "OMNIGENT_DEBUG_LOG_CLIENT_SECRET": "e2e-secret",
        "OMNIGENT_DEBUG_LOG_WORKSPACE_URL": stand_in.url,
        "OMNIGENT_DEBUG_LOG_ENDPOINT": f"{stand_in.url}/zerobus/v1/tables/{_TABLE}/insert",
        _ROWS_FILE_ENV: str(rows_file),
        _POSTS_FILE_ENV: str(rows_file.with_name("sink-posts.txt")),
    }


def _server_state(pid: int, state_file: Path) -> dict[str, Any]:
    """Ask a server's state probe for its sink and thread state."""
    state_file.unlink(missing_ok=True)
    os.kill(pid, signal.SIGUSR2)
    deadline = time.monotonic() + 30
    while not state_file.exists():
        assert time.monotonic() < deadline, f"server {pid} never answered its state probe"
        time.sleep(0.05)
    return json.loads(state_file.read_text())


def _cpu_s(pids: list[int]) -> float:
    return sum(process_tree_cpu_s(pid) for pid in pids)


def _idle_rate(pids: list[int], window_s: float) -> float:
    cpu, started = _cpu_s(pids), time.monotonic()
    time.sleep(window_s)
    return (_cpu_s(pids) - cpu) / (time.monotonic() - started)


def _hold_excess(post: tuple[float, float, float, int]) -> float:
    """How much later than the rest of the linger an upload started, in seconds."""
    taken, created, started, _size = post
    return (started - taken) - max(0.0, LINGER_BOUND_S - (taken - created))


def _spread(seconds: list[float]) -> dict[str, float]:
    """p50, p95 and max of *seconds*, in milliseconds."""
    return {
        "p50": round(1000 * statistics.median(seconds), 1),
        "p95": round(1000 * _percentile(seconds, 0.95), 1),
        "max": round(1000 * max(seconds), 1),
    }


def _percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(fraction * len(ordered)))]


@dataclass
class Request:
    """One sent request and how it went."""

    name: str
    status: int
    latency_s: float


@dataclass
class Measured:
    """Everything the module's tests assert on."""

    requests: list[Request]
    queued: list[list[Any]]
    imported_from: str
    posts: list[dict[str, Any]]
    mints: int
    window_started: float
    window_ended: float
    window_requests: int
    shutdown_burst_started: float
    stopped_at: float
    control_state: dict[str, Any]
    sink_state: dict[str, Any]
    sink_posts: list[tuple[float, float, float, int]]
    report: dict[str, Any] = field(default_factory=dict)


def _request_mix(session_ids: list[str], agent_id: str) -> Iterator[tuple[str, Callable]]:
    """The paced mix: what an open chat view and the sidebar ask for, plus creates."""
    index = 0
    while True:
        session_id = session_ids[index % len(session_ids)]
        slot = index % 10
        if slot in (0, 2, 5, 7):
            yield "get_session", lambda c, s=session_id: c.get(f"/v1/sessions/{s}")
        elif slot in (1, 4, 6):
            yield "list_items", lambda c, s=session_id: c.get(f"/v1/sessions/{s}/items")
        elif slot in (3, 8):
            yield (
                "list_sessions",
                lambda c: c.get("/v1/sessions", params={"limit": 20, "visibility": "all"}),
            )
        else:
            yield (
                "create_session",
                lambda c: c.post("/v1/sessions", json={"agent_id": agent_id}),
            )
        index += 1


def _send(client: httpx.Client, name: str, call: Callable) -> Request:
    started = time.monotonic()
    response = call(client)
    return Request(name=name, status=response.status_code, latency_s=time.monotonic() - started)


def _paced(client: httpx.Client, mix: Iterator[tuple[str, Callable]], count: int) -> list[Request]:
    sent = []
    started = time.monotonic()
    for index in range(count):
        delay = started + index / REQUESTS_PER_S - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        name, call = next(mix)
        sent.append(_send(client, name, call))
    return sent


def _agent_id(client: httpx.Client, name: str) -> str:
    response = client.get("/v1/agents", params={"limit": 100})
    response.raise_for_status()
    ids = [agent["id"] for agent in response.json()["data"] if agent["name"] == name]
    assert ids, f"no {name!r} agent registered"
    return str(ids[0])


def _stop(pid: int, sig: signal.Signals, timeout_s: float = 30.0) -> None:
    """Signal the server and wait until it has exited (a zombie counts as exited)."""
    os.kill(pid, sig)
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        except OSError:
            return
        if state in ("Z", "X"):
            return
        assert time.monotonic() < deadline, f"the server did not exit after {sig.name}"
        time.sleep(0.05)


def _read_queued(rows_file: Path) -> tuple[str, list[list[Any]]]:
    """The server's import path and its queued rows as ``[log_id, digest, client_time]``.

    Rows are in queue order. A row the sender never took has no digest (``None``).
    """
    lines = rows_file.read_text().splitlines()
    assert lines and lines[0].startswith("imported_from "), "the row recorder never ran"
    queued: dict[str, int] = {}
    digests: dict[str, str] = {}
    for kind, log_id, value in (line.split() for line in lines[1:]):
        if kind == "F":  # the end of a CPU-budget window's held lines
            continue
        if kind == "Q":
            queued[log_id] = int(value)
        else:
            digests[log_id] = value
    rows = [[log_id, digests.get(log_id), created] for log_id, created in queued.items()]
    return lines[0].removeprefix("imported_from "), rows


def _paced_segment(
    client: httpx.Client, mix: Iterator[tuple[str, Callable]], pids: list[int]
) -> tuple[list[Request], dict[int, float], float, float]:
    """One paced segment: its requests, each of *pids*' CPU, its wall and paced seconds.

    The window includes the linger bound after the last request, so the segment's
    last rows upload before its CPU is read; the paced seconds don't.
    """
    cpu_before = {p: process_tree_cpu_s(p) for p in pids}
    started = time.monotonic()
    sent = _paced(client, mix, SEGMENT_REQUESTS)
    paced = time.monotonic() - started
    time.sleep(LINGER_BOUND_S + DELAY_EPSILON_S)
    wall = time.monotonic() - started
    return sent, {p: process_tree_cpu_s(p) - cpu_before[p] for p in pids}, wall, paced


@pytest.fixture(scope="module")
def measured(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Measured]:
    tmp_path = tmp_path_factory.mktemp("debug-log-sink-cpu")
    rows_file = tmp_path / "queued-rows.txt"
    control_state_file = tmp_path / "control-state.json"
    sink_state_file = tmp_path / "sink-state.json"
    load_start = os.getloadavg()
    requests: list[Request] = []
    with (
        _stand_in(tmp_path) as stand_in,
        isolated_local_server(
            tmp_path / "control",
            bootstrap=_STATE_PROBE_PREFIX + _CLI_MAIN,
            env={_STATE_FILE_ENV: str(control_state_file)},
            cwd=_REPO,
        ) as control_url,
        httpx.Client(base_url=control_url, timeout=60, trust_env=False) as control,
    ):
        control_pid = server_pid(tmp_path / "control" / "chat.db")
        with (
            isolated_local_server(
                tmp_path / "server",
                bootstrap=_STATE_PROBE_PREFIX + _ROW_RECORDER_BOOTSTRAP,
                env={**_sink_env(stand_in, rows_file), _STATE_FILE_ENV: str(sink_state_file)},
                cwd=_REPO,
            ) as base_url,
            httpx.Client(base_url=base_url, timeout=60, trust_env=False) as client,
        ):
            pid = server_pid(tmp_path / "server" / "chat.db")
            measured_pids = [pid, stand_in.pid]
            agent_id = _agent_id(client, "claude-native-ui")
            session_ids = []
            for _ in range(SESSIONS):
                created = client.post("/v1/sessions", json={"agent_id": agent_id})
                assert created.status_code == 201, created.text
                session_ids.append(str(created.json()["id"]))
            mix = _request_mix(session_ids, agent_id)
            requests += _paced(client, mix, WARMUP_REQUESTS)
            control_agent_id = _agent_id(control, "claude-native-ui")
            control_sessions = []
            for _ in range(SESSIONS):
                created = control.post("/v1/sessions", json={"agent_id": control_agent_id})
                assert created.status_code == 201, created.text
                control_sessions.append(str(created.json()["id"]))
            control_mix = _request_mix(control_sessions, control_agent_id)
            control_requests = _paced(control, control_mix, WARMUP_REQUESTS)

            # The recorder holds its per-row writes from here until the state probe
            # below, so the measured CPU is the server's and the stand-in's own.
            _server_state(pid, sink_state_file)
            control_idle_before = _idle_rate([control_pid], IDLE_WINDOW_S)
            idle_before = _idle_rate(measured_pids, IDLE_WINDOW_S)
            spent = dict.fromkeys(measured_pids, 0.0)
            wall = 0.0
            paced = 0.0
            control_spent = 0.0
            control_wall = 0.0
            window: list[Request] = []
            segment_loadavg = []
            window_started = time.time()
            for _ in range(SEGMENTS):
                segment_loadavg.append(round(os.getloadavg()[0], 1))
                sent, cpu, segment_wall, segment_paced = _paced_segment(client, mix, measured_pids)
                window += sent
                wall += segment_wall
                paced += segment_paced
                for p in measured_pids:
                    spent[p] += cpu[p]
                sent, cpu, segment_wall, _ = _paced_segment(control, control_mix, [control_pid])
                control_requests += sent
                control_wall += segment_wall
                control_spent += cpu[control_pid]
            window_ended = time.time()
            idle_after = _idle_rate(measured_pids, IDLE_WINDOW_S)
            control_idle_after = _idle_rate([control_pid], IDLE_WINDOW_S)
            requests += window + control_requests
            control_state = _server_state(control_pid, control_state_file)
            sink_state = _server_state(pid, sink_state_file)

            # More rows than one upload may carry, queued at once.
            with ThreadPoolExecutor(BURST_WORKERS) as pool:
                burst = list(
                    pool.map(
                        lambda s: _send(client, "burst", lambda c: c.get(f"/v1/sessions/{s}")),
                        [session_ids[i % SESSIONS] for i in range(BURST_REQUESTS)],
                    )
                )
            requests += burst
            time.sleep(SETTLE_S)
            shutdown_burst_started = time.time()
            for _ in range(SHUTDOWN_BURST_REQUESTS):
                name, call = next(mix)
                requests.append(_send(client, name, call))
            stopped_at = time.time()
            _stop(pid, signal.SIGTERM)
        dump = stand_in.dump()

    imported_from, queued = _read_queued(rows_file)
    held = [line.split() for line in rows_file.read_text().splitlines() if line.startswith("F ")]
    assert len(held) == 1 and int(held[0][1]) > 0, f"the recorder held no window rows: {held}"
    sink_posts = [
        (float(taken), float(created), float(started), int(size))
        for taken, created, started, size in (
            line.split() for line in rows_file.with_name("sink-posts.txt").read_text().splitlines()
        )
    ]
    posts = dump["posts"]
    in_window = [p for p in posts if window_started <= p["received"] <= window_ended]
    window_rows = sum(len(p["rows"]) for p in in_window)
    server_cpu = spent[pid]
    stand_in_cpu = spent[stand_in.pid]
    idle = (idle_before + idle_after) / 2
    total_net = server_cpu + stand_in_cpu - idle * wall
    control_idle = (control_idle_before + control_idle_after) / 2
    control_per_request = (control_spent - control_idle * control_wall) / WINDOW_REQUESTS
    per_request = total_net / WINDOW_REQUESTS
    latencies = [r.latency_s for r in window]
    delays = [
        post["received"] - row[2] / 1e6
        for post in posts
        for row in post["rows"]
        if row[2] / 1e6 < shutdown_burst_started - SETTLE_S / 2
    ]
    report = {
        "full_load": FULL_LOAD,
        "loadavg_start": load_start,
        "loadavg_end": os.getloadavg(),
        "segment_loadavg_1m": segment_loadavg,
        "imported_from": imported_from,
        "window_requests": WINDOW_REQUESTS,
        "window_wall_s": round(wall, 3),
        "requests_per_s": round(WINDOW_REQUESTS / wall, 3),
        "paced_requests_per_s": round(WINDOW_REQUESTS / paced, 3),
        "window_posts": len(in_window),
        "window_rows": window_rows,
        "rows_per_s": round(window_rows / wall, 2),
        "posts_per_request": round(len(in_window) / WINDOW_REQUESTS, 3),
        "rows_per_post": round(window_rows / max(1, len(in_window)), 2),
        "server_cpu_ms_per_request": round(1000 * server_cpu / WINDOW_REQUESTS, 3),
        "stand_in_cpu_ms_per_request": round(1000 * stand_in_cpu / WINDOW_REQUESTS, 3),
        "idle_cores": round(idle, 5),
        "total_net_cpu_ms_per_request": round(1000 * per_request, 3),
        "control_cpu_ms_per_request": round(1000 * control_per_request, 3),
        "control_idle_cores": round(control_idle, 5),
        "cpu_ratio": round(per_request / control_per_request, 4),
        "cpu_ratio_budget": CPU_RATIO_BUDGET,
        "latency_ms_p50": round(1000 * statistics.median(latencies), 2),
        "latency_ms_p95": round(1000 * _percentile(latencies, 0.95), 2),
        "delay_ms_p50": round(1000 * statistics.median(delays), 1),
        "delay_ms_p95": round(1000 * _percentile(delays, 0.95), 1),
        "delay_ms_max": round(1000 * max(delays), 1),
        "delay_from_window_ms": _spread(
            [
                post["received"] - row[2] / 1e6
                for post in posts
                for row in post["rows"]
                if window_started <= row[2] / 1e6 < shutdown_burst_started - SETTLE_S / 2
            ]
        ),
        "first_row_age_at_post_ms": _spread(
            [started - created for _, created, started, _ in sink_posts]
        ),
        "sink_hold_after_take_ms": _spread(
            [started - taken for taken, _, started, _ in sink_posts]
        ),
        "window_started": window_started,
        "sink_uploads_in_window": len([p for p in sink_posts if p[1] >= window_started]),
        "sink_hold_excess_in_window_ms": _spread(
            [_hold_excess(p) for p in sink_posts if p[1] >= window_started]
        ),
        "max_rows_per_post": max(len(p["rows"]) for p in posts),
        "max_post_bytes": max(p["bytes"] for p in posts),
        "recorder_lines_held_in_window": int(held[0][1]),
        "rows_total": len(queued),
        "posts_total": len(posts),
    }
    print(json.dumps(report))
    if report_path := os.environ.get(_REPORT_ENV):
        Path(report_path).write_text(json.dumps(report, indent=2))
    yield Measured(
        requests=requests,
        queued=queued,
        imported_from=imported_from,
        posts=posts,
        mints=dump["mints"],
        window_started=window_started,
        window_ended=window_ended,
        window_requests=WINDOW_REQUESTS,
        shutdown_burst_started=shutdown_burst_started,
        stopped_at=stopped_at,
        control_state=control_state,
        sink_state=sink_state,
        sink_posts=sink_posts,
        report=report,
    )


def _received(measured: Measured) -> list[list[Any]]:
    return [row for post in measured.posts for row in post["rows"]]


def test_every_request_succeeds(measured: Measured) -> None:
    """Every request the test sent got a 2xx answer."""
    failed = [(r.name, r.status) for r in measured.requests if not 200 <= r.status < 300]
    assert not failed, failed


def test_every_queued_row_reaches_the_endpoint_once_in_order(measured: Measured) -> None:
    """The stand-in got exactly the rows the server queued: once each, unchanged, in order."""
    assert measured.imported_from.startswith(str(_REPO / "omnigent")), measured.imported_from
    assert measured.mints >= 1, "the sink never minted a token"
    received = _received(measured)
    events = {row[3] for row in received}
    assert {"get_session", "list_session_items", "list_sessions", "create_session"} <= events
    sent_ids = [row[0] for row in received]
    assert len(sent_ids) == len(set(sent_ids)), "a row was uploaded more than once"
    assert [row[:2] for row in received] == [row[:2] for row in measured.queued]


def test_sigterm_stop_ships_rows_queued_just_before_it(measured: Measured) -> None:
    """Rows from requests answered right before a SIGTERM still reach the endpoint."""
    late = {row[0] for row in measured.queued if row[2] / 1e6 >= measured.shutdown_burst_started}
    assert len(late) >= 2 * SHUTDOWN_BURST_REQUESTS, len(late)
    received = {row[0] for row in _received(measured)}
    missing = late - received
    assert not missing, f"{len(missing)} of {len(late)} rows queued before SIGTERM were lost"


def test_rows_upload_within_the_linger_bound(measured: Measured) -> None:
    """Each row written from the measured window on reaches the endpoint soon after.

    Rows from server startup are left out, as in the in-sink check: while the
    server starts up, the sender thread waits on the interpreter like every other
    thread, and a startup upload can be held several hundred milliseconds.
    """
    settled_before = measured.shutdown_burst_started - SETTLE_S / 2
    received_at = {row[0]: post["received"] for post in measured.posts for row in post["rows"]}
    late = []
    for log_id, _digest, client_time in measured.queued:
        created = client_time / 1e6
        if not measured.window_started <= created < settled_before:
            continue
        delay = received_at.get(log_id, float("inf")) - created
        if delay > LINGER_BOUND_S + DELAY_EPSILON_S:
            late.append(round(delay, 3))
    assert not late, f"{len(late)} rows took longer than the bound: {sorted(late)[-10:]}"


def test_the_control_server_never_runs_the_sink(measured: Measured) -> None:
    """The CPU control has no debug-log sink and no uploader thread; the measured server does."""
    assert measured.sink_state["sink_enabled"] is True, measured.sink_state
    assert "omnigent-debug-log" in measured.sink_state["threads"], measured.sink_state
    assert measured.control_state["sink_enabled"] is False, measured.control_state
    assert "omnigent-debug-log" not in measured.control_state["threads"], measured.control_state


def test_the_sink_holds_a_batch_back_by_at_most_the_linger(measured: Measured) -> None:
    """Inside the server, uploads start once what is left of the linger has passed.

    The linger counts from when the batch's first row was logged, so a row that
    queued behind an earlier upload is held only for the rest of it. Judged on the
    p95 excess over that, from the measured window on (window, burst and shutdown):
    during server startup the sender thread waits on the interpreter like every
    other thread.
    """
    checked = [post for post in measured.sink_posts if post[1] >= measured.window_started]
    assert len(checked) >= MIN_CHECKED_UPLOADS, (
        f"only {len(checked)} uploads in the measured window; need {MIN_CHECKED_UPLOADS}"
    )
    excess = [_hold_excess(post) for post in checked]
    p95 = _percentile(excess, 0.95)
    assert p95 <= IN_SINK_EXCESS_P95_S, (
        f"p95 upload excess over the linger is {1000 * p95:.1f} ms, over "
        f"{1000 * IN_SINK_EXCESS_P95_S:.0f} ms; {json.dumps(_spread(excess))}"
    )


def test_uploads_share_posts_at_a_busy_servers_row_rate(measured: Measured) -> None:
    """At ~13 rows per second, the sink sends several rows per POST, not one each."""
    report = measured.report
    rate = report["paced_requests_per_s"]
    assert rate >= MIN_PACED_RATE_SHARE * REQUESTS_PER_S, (
        f"the paced generator reached only {rate:.2f} requests/s of its {REQUESTS_PER_S} target, "
        "so this runner is too slow to check rows per POST at a busy server's row rate"
    )
    assert report["posts_per_request"] <= MAX_POSTS_PER_REQUEST, json.dumps(report)
    assert report["rows_per_post"] >= MIN_ROWS_PER_POST, json.dumps(report)


def test_uploads_stay_within_the_batch_cap(measured: Measured) -> None:
    """No upload carries more than the sink's batch cap, even after a burst."""
    burst_rows = sum(
        1
        for row in measured.queued
        if measured.window_ended <= row[2] / 1e6 < measured.shutdown_burst_started
    )
    assert burst_rows > BATCH_CAP, burst_rows
    biggest = max(len(post["rows"]) for post in measured.posts)
    assert biggest <= BATCH_CAP, biggest


def test_rows_written_during_a_sigterm_shutdown_are_not_held_back(measured: Measured) -> None:
    """Rows the server writes while it shuts down reach the endpoint at once."""
    received_at = {row[0]: post["received"] for post in measured.posts for row in post["rows"]}
    during = [row for row in measured.queued if row[2] / 1e6 >= measured.stopped_at]
    assert during, "the server wrote no rows while shutting down"
    slow = [
        round(received_at.get(log_id, float("inf")) - client_time / 1e6, 3)
        for log_id, _digest, client_time in during
        if received_at.get(log_id, float("inf")) - client_time / 1e6 > SHUTDOWN_UPLOAD_BOUND_S
    ]
    assert not slow, f"{len(slow)} of {len(during)} shutdown rows were held back: {slow}"


@dataclass
class StopCase:
    """What a stopped server queued and what reached the stand-in."""

    sent: list[Request]
    imported_from: str
    queued: list[list[Any]]
    received: list[list[Any]]
    stopped_at: float


def _stop_case(
    tmp_path: Path,
    sig: signal.Signals,
    *,
    bare_uvicorn: bool = False,
    quiet_s: float = 0.0,
    insert_delay_s: float = 0.0,
) -> StopCase:
    """Pace a few requests at a server, send a quick burst, wait *quiet_s*, then send *sig*."""
    rows_file = tmp_path / "queued-rows.txt"
    prefix = _BARE_UVICORN_PREFIX if bare_uvicorn else ""
    with _stand_in(tmp_path, insert_delay_s=insert_delay_s) as stand_in:
        with (
            isolated_local_server(
                tmp_path / "server",
                bootstrap=prefix + _ROW_RECORDER_BOOTSTRAP,
                env=_sink_env(stand_in, rows_file),
                cwd=_REPO,
            ) as base_url,
            httpx.Client(base_url=base_url, timeout=60, trust_env=False) as client,
        ):
            pid = server_pid(tmp_path / "server" / "chat.db")
            agent_id = _agent_id(client, "claude-native-ui")
            created = client.post("/v1/sessions", json={"agent_id": agent_id})
            assert created.status_code == 201, created.text
            mix = _request_mix([str(created.json()["id"])], agent_id)
            sent = _paced(client, mix, SIGINT_REQUESTS)
            for _ in range(SHUTDOWN_BURST_REQUESTS):
                name, call = next(mix)
                sent.append(_send(client, name, call))
            time.sleep(quiet_s)
            stopped_at = time.time()
            _stop(pid, sig)
        dump = stand_in.dump()
    imported_from, queued = _read_queued(rows_file)
    received = [[*row, post["received"]] for post in dump["posts"] for row in post["rows"]]
    return StopCase(sent, imported_from, queued, received, stopped_at)


def _assert_every_row_shipped(case: StopCase) -> None:
    assert all(200 <= r.status < 300 for r in case.sent), [(r.name, r.status) for r in case.sent]
    assert case.imported_from.startswith(str(_REPO / "omnigent")), case.imported_from
    requests = SIGINT_REQUESTS + SHUTDOWN_BURST_REQUESTS
    assert len(case.queued) >= 2 * requests, len(case.queued)
    # Rows a linger could still be holding when the signal lands.
    recent = [row for row in case.queued if row[2] / 1e6 > case.stopped_at - LINGER_BOUND_S]
    assert recent, "no row was queued just before the stop"
    lost = {row[0] for row in case.queued} - {row[0] for row in case.received}
    assert not lost, f"{len(lost)} of {len(case.queued)} queued rows were lost"
    assert [row[:2] for row in case.received] == [row[:2] for row in case.queued]


def test_rows_written_after_a_quiet_sigterm_reach_the_endpoint_at_once(tmp_path: Path) -> None:
    """With no batch waiting when SIGTERM lands, the shutdown's own rows aren't held back.

    They start a batch of their own; uvicorn re-raises the signal once its graceful
    shutdown ends, which skips the sink's drain, so a row held for company is lost.
    """
    case = _stop_case(tmp_path, signal.SIGTERM, quiet_s=QUIET_BEFORE_STOP_S)
    assert all(200 <= r.status < 300 for r in case.sent), [(r.name, r.status) for r in case.sent]
    assert case.imported_from.startswith(str(_REPO / "omnigent")), case.imported_from
    lost = {row[0] for row in case.queued} - {row[0] for row in case.received}
    assert not lost, f"{len(lost)} of {len(case.queued)} queued rows were lost"
    assert [row[:2] for row in case.received] == [row[:2] for row in case.queued]
    after = [row for row in case.received if row[2] / 1e6 >= case.stopped_at]
    assert after, "the server wrote no rows while shutting down"
    slow = [
        round(received - created / 1e6, 3)
        for _log_id, _digest, created, _event, received in after
        if received - created / 1e6 > SHUTDOWN_UPLOAD_BOUND_S
    ]
    assert not slow, f"{len(slow)} of {len(after)} shutdown rows were held back: {slow}"


def test_sigterm_stop_of_a_bare_uvicorn_server_ships_every_queued_row(tmp_path: Path) -> None:
    """With no shutdown mark before the app's own shutdown, a SIGTERM still loses no row."""
    _assert_every_row_shipped(_stop_case(tmp_path, signal.SIGTERM, bare_uvicorn=True))


@pytest.mark.parametrize("bare_uvicorn", [False, True], ids=["launcher", "bare-uvicorn"])
def test_sigterm_stop_with_a_slow_ingest_endpoint_ships_every_queued_row(
    tmp_path: Path, bare_uvicorn: bool
) -> None:
    """A shutdown waits for the uploads it starts, so a slow endpoint loses no row either.

    Ending the linger at shutdown only starts the upload of rows held for company;
    uvicorn re-raises SIGTERM once its shutdown ends, which kills the daemon uploader,
    so a shutdown that ends before a slow upload does would lose them.
    """
    _assert_every_row_shipped(
        _stop_case(
            tmp_path, signal.SIGTERM, bare_uvicorn=bare_uvicorn, insert_delay_s=SLOW_INSERT_S
        )
    )


def test_sigint_stop_ships_every_queued_row(tmp_path: Path) -> None:
    """A Ctrl-C stop, whose exit runs the sink's shutdown drain, loses no row either."""
    _assert_every_row_shipped(_stop_case(tmp_path, signal.SIGINT))


@requires_cpu_budgets
def test_sink_upload_cpu_per_request_within_budget(measured: Measured) -> None:
    """Server plus stand-in CPU per paced request, against the control, stays in budget."""
    ratio = measured.report["cpu_ratio"]
    assert ratio <= CPU_RATIO_BUDGET, (
        f"CPU per request is {ratio:.3f}x the sink-off control's, over the "
        f"{CPU_RATIO_BUDGET} budget; {json.dumps(measured.report)}"
    )
