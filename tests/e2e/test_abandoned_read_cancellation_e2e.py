"""E2E: a read whose client gave up does no more work once the database recovers.

When the database stalls, browser tabs time out and retry, and session streams
reconnect. Each abandoned attempt used to keep running on the server: its
remaining ``asyncio.to_thread`` reads waited in the shared executor queue and
ran once the stall ended, for clients that were already gone, ahead of live
users' requests.

The server is real (uvicorn over TCP). A bootstrap wraps the conversation
store's ``get_conversation`` so reads of one session block while a hold file
exists, and logs when each read of that session starts. The test then:

- opens 64 raw-socket requests for that session (``GET /v1/sessions/{id}`` or
  its ``/stream``), which all wait on the held reads or the executor queue;
- closes every socket after 0.5 s, as a client timeout does, and gives the
  server a moment to see the disconnects;
- releases the hold and counts reads of that session that *start* afterwards.

Expected: none. Abandoned requests were cancelled at the disconnect, so their
queued reads never start; only reads already running in a thread finish.
Before the fix, every queued read ran after release. A patient request for
another session must still answer normally.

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
_AFTER_RELEASE_SETTLE_S = 3.0

# Installed before the CLI starts. Reads of the watched session log their start
# time; while the hold file exists they block in their worker thread, as a
# stalled database would.
_HELD_READS_BOOTSTRAP = """
import os
import threading
import time

from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

_WATCH = os.environ["E2E_WATCH_FILE"]
_HOLD = os.environ["E2E_HOLD_FILE"]
_LOG = os.environ["E2E_READ_LOG"]
_lock = threading.Lock()
_get_conversation = SqlAlchemyConversationStore.get_conversation


def _watched(conversation_id):
    try:
        with open(_WATCH) as watch:
            return conversation_id == watch.read().strip()
    except FileNotFoundError:
        return False


def get_conversation(self, conversation_id, *args, **kwargs):
    if _watched(conversation_id):
        with _lock, open(_LOG, "a") as log:
            log.write(f"{time.time():.6f}\\n")
        while os.path.exists(_HOLD):
            time.sleep(0.01)
    return _get_conversation(self, conversation_id, *args, **kwargs)


SqlAlchemyConversationStore.get_conversation = get_conversation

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


def _read_starts(log: Path) -> list[float]:
    if not log.exists():
        return []
    return [float(line) for line in log.read_text().split()]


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
    watch, hold, log = tmp_path / "watch", tmp_path / "hold", tmp_path / "reads.log"
    env: dict[str, str | None] = {
        "OMNIGENT_LOCAL_SINGLE_USER": "0",
        "E2E_WATCH_FILE": str(watch),
        "E2E_HOLD_FILE": str(hold),
        "E2E_READ_LOG": str(log),
    }
    with (
        isolated_local_server(
            tmp_path / "server", env=env, bootstrap=_HELD_READS_BOOTSTRAP, cwd=_REPO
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
            in_flight = len(_read_starts(log))
            released_at = time.time()
        finally:
            hold.unlink(missing_ok=True)
        time.sleep(_AFTER_RELEASE_SETTLE_S)

        started_after_release = sum(1 for at in _read_starts(log) if at > released_at)
        patient_started = time.monotonic()
        patient = client.get(f"/v1/sessions/{patient_session}")
        patient_ms = (time.monotonic() - patient_started) * 1000
        print(
            f"\n[{route}] abandoned={_ABANDONED} reads in flight at release={in_flight} "
            f"reads started after release={started_after_release} patient GET={patient_ms:.0f} ms"
        )
        # The stall really held requests in the store (not an empty run).
        assert in_flight >= 1, "no request reached the held store read"
        assert started_after_release == 0, (
            f"{started_after_release} reads started after the stall ended, for clients that "
            f"had already disconnected ({in_flight} were already running in a thread)"
        )
        assert patient.status_code == 200, patient.text
