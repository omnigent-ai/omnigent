"""E2E: a read whose client gave up does no more work once the database recovers.

When the database stalls, browser tabs time out and retry, and session streams
reconnect. Each abandoned attempt used to keep running on the server: its
remaining ``asyncio.to_thread`` reads waited in the shared executor queue and
ran once the stall ended, for clients that were already gone, ahead of live
users' requests.

The server is real (uvicorn over TCP) and its store code is unchanged. A
bootstrap stalls the database itself: a SQLAlchemy ``before_cursor_execute``
hook blocks every SQL statement that names one session while a hold file
exists. It logs each such statement with the time its database session (pool
checkout) began. The test then:

- opens 64 raw-socket requests for that session (``GET /v1/sessions/{id}`` or
  its ``/stream``), which all wait on the stalled statements or the executor
  queue behind them;
- closes every socket after 0.5 s, as a client timeout does, and gives the
  server a moment to see the disconnects;
- releases the hold and counts database sessions that *begin* afterwards and
  touch that session, i.e. store calls made for the abandoned requests.

Expected: none. Abandoned requests were cancelled at the disconnect, so their
queued and later reads never start; a store call that was already running in a
thread finishes its own statements. Before the fix, every abandoned request
carried on with its reads after the stall. A patient request for another
session must still answer normally.

Run: uv run --no-sync pytest tests/e2e/test_abandoned_read_cancellation_e2e.py -v -s
"""

from __future__ import annotations

import socket
import time
import uuid
from contextlib import suppress
from pathlib import Path

import httpx
import pytest

from tests._helpers.live_server import isolated_local_server

_REPO = Path(__file__).resolve().parents[2]
_ALICE = "alice@example.test"
_ABANDONED = 64
_CLIENT_TIMEOUT_S = 0.5
# Time for the server to see every disconnect, and for any surviving work to start.
_DISCONNECT_SETTLE_S = 1.0
# After the release, wait until no watched statement has started for this long.
_QUIET_S = 1.5
_QUIET_TIMEOUT_S = 30.0

# Installed before the CLI starts. Statements that name the watched session log
# their start (time, whether the database was stalled, which SQL); while the hold
# file exists they block in their worker thread, as a stalled database would.
_STALLED_DB_BOOTSTRAP = """
import os
import threading
import time

from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.pool import Pool

_WATCH = os.environ["E2E_WATCH_FILE"]
_HOLD = os.environ["E2E_HOLD_FILE"]
_LOG = os.environ["E2E_STATEMENT_LOG"]
_lock = threading.Lock()
_call = threading.local()


def _watched():
    # Session ids are bound as their 16 raw bytes.
    try:
        with open(_WATCH) as watch:
            return bytes.fromhex(watch.read().strip())
    except (FileNotFoundError, ValueError):
        return None


def _names(parameters, session_id):
    values = parameters.values() if isinstance(parameters, dict) else parameters or ()
    return any(
        isinstance(value, (bytes, memoryview)) and bytes(value) == session_id for value in values
    )


@event.listens_for(Pool, "checkout")
def _begin(dbapi_connection, connection_record, connection_proxy):
    # One store call's database session: its statements share this start.
    _call.begun = time.time()


@event.listens_for(Engine, "before_cursor_execute")
def _stall(conn, cursor, statement, parameters, context, executemany):
    session_id = _watched()
    if session_id is None or executemany or not _names(parameters, session_id):
        return
    stalled = os.path.exists(_HOLD)
    begun = getattr(_call, "begun", 0.0)
    call = f"{threading.get_ident()}@{begun:.6f}"
    with _lock, open(_LOG, "a") as log:
        log.write(f"{time.time():.6f} {int(stalled)} {begun:.6f} {call}\\n")
    while os.path.exists(_HOLD):
        time.sleep(0.01)


from omnigent.cli import main

main()
"""


def _import_session(client: httpx.Client) -> str:
    response = client.post(
        "/v1/imports",
        json={
            "source": "claude",
            "external_session_id": f"abandoned-{uuid.uuid4().hex}",
            "items": [
                {
                    "type": "message",
                    "response_id": "turn-0",
                    "data": {"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
                }
            ],
        },
    )
    response.raise_for_status()
    return response.json()["session_id"]


def _statements(log: Path) -> list[tuple[float, bool, float, str]]:
    """(start time, stalled, its database session's start, that session) per statement."""
    if not log.exists():
        return []
    rows = [line.split() for line in log.read_text().splitlines() if line.strip()]
    return [(float(at), flag == "1", float(begun), call) for at, flag, begun, call in rows]


def _wait_until_quiet(log: Path, *, since: float) -> None:
    """Return once no watched statement has started for ``_QUIET_S`` after *since*."""
    deadline = time.monotonic() + _QUIET_TIMEOUT_S
    while time.monotonic() < deadline:
        last = max([since, *(at for at, _, _, _ in _statements(log))])
        if time.time() - last >= _QUIET_S:
            return
        time.sleep(0.1)
    raise AssertionError(f"statements kept starting for {_QUIET_TIMEOUT_S}s after the release")


def _open_abandoned_request(base_url: str, path: str) -> socket.socket:
    host, port = base_url.removeprefix("http://").rsplit(":", 1)
    sock = socket.create_connection((host, int(port)), timeout=10)
    sock.sendall(
        f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nX-Forwarded-Email: {_ALICE}\r\n"
        "Accept: text/event-stream, application/json\r\n\r\n".encode()
    )
    return sock


@pytest.mark.parametrize("route", ["session", "stream"])
def test_abandoned_reads_do_not_run_after_the_stall(tmp_path: Path, route: str) -> None:
    watch, hold, log = tmp_path / "watch", tmp_path / "hold", tmp_path / "statements.log"
    env: dict[str, str | None] = {
        "OMNIGENT_LOCAL_SINGLE_USER": "0",
        "E2E_WATCH_FILE": str(watch),
        "E2E_HOLD_FILE": str(hold),
        "E2E_STATEMENT_LOG": str(log),
    }
    with (
        isolated_local_server(
            tmp_path / "server", env=env, bootstrap=_STALLED_DB_BOOTSTRAP, cwd=_REPO
        ) as base_url,
        httpx.Client(
            base_url=base_url, headers={"X-Forwarded-Email": _ALICE}, trust_env=False, timeout=30
        ) as client,
    ):
        held_session = _import_session(client)
        patient_session = _import_session(client)
        path = f"/v1/sessions/{held_session}" + ("/stream" if route == "stream" else "")
        hold.touch()
        watch.write_text(held_session)
        sockets: list[socket.socket] = []
        try:
            sockets = [_open_abandoned_request(base_url, path) for _ in range(_ABANDONED)]
            time.sleep(_CLIENT_TIMEOUT_S)
            for sock in sockets:
                with suppress(OSError):
                    sock.shutdown(socket.SHUT_RDWR)
                sock.close()
            time.sleep(_DISCONNECT_SETTLE_S)
            released_at = time.time()
        finally:
            hold.unlink(missing_ok=True)
        # Abandoned work resumes once the stalled statements see the release, so the
        # quiet window starts at the release, never before it.
        _wait_until_quiet(log, since=released_at)
        patient_started = time.monotonic()
        patient = client.get(f"/v1/sessions/{patient_session}")
        patient_ms = (time.monotonic() - patient_started) * 1000

        # Read the log last, after the whole post-release observation window.
        statements = _statements(log)
        in_flight = len({call for _, stalled, _, call in statements if stalled})
        # A store call already running may finish its own statements after the release;
        # a database session that begins afterwards is new work for a gone client.
        started_after_release = len(
            {call for _, _, begun, call in statements if begun > released_at}
        )
        print(
            f"\n[{route}] abandoned={_ABANDONED} store calls stalled at release={in_flight} "
            f"store calls begun after release={started_after_release} "
            f"patient GET={patient_ms:.0f} ms"
        )
        # The stall really held requests in the store (not an empty run).
        assert in_flight >= 1, "no request reached the stalled database"
        assert started_after_release == 0, (
            f"{started_after_release} store calls for the session began after the stall ended, "
            f"for clients that had already disconnected ({in_flight} were already running)"
        )
        assert patient.status_code == 200, patient.text
