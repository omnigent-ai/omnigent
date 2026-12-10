"""E2E: file uploads to a slow database don't freeze the server for everyone else.

``POST /v1/sessions/{id}/resources/files`` records the file row, stores the
bytes, then appends a ``session.resource.created`` item to the session. If
those synchronous store calls run on the server's event loop, a slow database
turns each upload into a stall of every request and socket message the server
handles.

The server is real and runs on SQLite. A bootstrap fault makes the database
slow to record uploads: once the test writes the delay file, every ``INSERT``
into the ``files`` or ``conversation_items`` table waits that long before it
runs, in whichever thread runs it, as a loaded database would. Everything else
stays fast. Four users attach a file to their own chats at once while two
probes play another open tab: the snapshot GET the chat view reads for a
second session, and a ``watch`` round trip on the sidebar's
``/v1/sessions/updates`` socket. Every probe call that overlaps the uploads
must answer within the limit.

Run: uv run --no-sync pytest tests/e2e/test_loop_responsiveness_upload_e2e.py -v -s
"""

from __future__ import annotations

import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

from tests._helpers.live_server import isolated_local_server
from tests._helpers.loop_responsiveness import (
    ResponsivenessProbe,
    assert_responsive,
    rest_probe,
    session_updates_probe,
)

_REPO = Path(__file__).resolve().parents[2]
# Installed before the CLI starts. Reading the delay file per statement keeps
# setup fast: the delay applies only after the test writes the file.
_SLOW_UPLOAD_WRITES_BOOTSTRAP = """
import os
import time

from sqlalchemy import event
from sqlalchemy.engine import Engine

_DELAY_FILE = os.environ["E2E_UPLOAD_WRITE_DELAY_FILE"]
# An upload's file row and its resource-event item; the search index stays fast.
_SLOW_TABLES = {"files", "conversation_items"}


@event.listens_for(Engine, "before_cursor_execute")
def _slow_upload_writes(conn, cursor, statement, parameters, context, executemany):
    words = statement.split(None, 3)
    if len(words) < 3 or [w.upper() for w in words[:2]] != ["INSERT", "INTO"]:
        return
    if words[2].strip('"`(').lower() not in _SLOW_TABLES:
        return
    try:
        with open(_DELAY_FILE) as delay:
            time.sleep(float(delay.read()))
    except FileNotFoundError:
        pass


from omnigent.cli import main

main()
"""
_INSERT_DELAY_S = 1.5
_UPLOADS = 4
_UPLOAD = (b"attached notes, line after line\n" * 2048)[: 64 * 1024]
# Each upload makes two slow writes. On the event loop they are one contiguous
# block of 2 x the delay, so an overlapping call waits at least that long.
# A healthy call answers in tens of milliseconds meanwhile.
_MAX_PROBE_LATENCY_S = 1.0
_MIN_PROBE_CALLS = 5


def _import_session(client: httpx.Client, tag: str) -> str:
    """Import a two-message Claude transcript; return its session id."""
    items = [
        {
            "type": "message",
            "response_id": "turn-0",
            "data": {"role": "user", "content": [{"type": "input_text", "text": f"{tag} hi"}]},
        },
        {
            "type": "message",
            "response_id": "turn-0",
            "data": {
                "role": "assistant",
                "agent": "claude-native-ui",
                "content": [{"type": "output_text", "text": f"{tag} hello"}],
            },
        },
    ]
    response = client.post(
        "/v1/imports",
        json={
            "source": "claude",
            "external_session_id": f"upload-loop-{tag}-{uuid.uuid4().hex}",
            "items": items,
        },
    )
    response.raise_for_status()
    return str(response.json()["session_id"])


def _upload(base_url: str, session_id: str) -> httpx.Response:
    with httpx.Client(base_url=base_url, trust_env=False, timeout=120.0) as client:
        return client.post(
            f"/v1/sessions/{session_id}/resources/files",
            files={"file": ("notes.txt", _UPLOAD, "text/plain")},
        )


def test_uploads_to_a_slow_database_keep_other_requests_fast(tmp_path: Path) -> None:
    delay_file = tmp_path / "upload-write-delay-seconds"
    with (
        isolated_local_server(
            tmp_path / "server",
            bootstrap=_SLOW_UPLOAD_WRITES_BOOTSTRAP,
            env={"E2E_UPLOAD_WRITE_DELAY_FILE": str(delay_file)},
            cwd=_REPO,
        ) as base_url,
        httpx.Client(base_url=base_url, trust_env=False, timeout=120.0) as client,
    ):
        chats = [_import_session(client, f"chat{index}") for index in range(_UPLOADS)]
        other = _import_session(client, "other")
        with (
            rest_probe(base_url, f"/v1/sessions/{other}") as snapshot_call,
            session_updates_probe(base_url, [other, *chats]) as watch_call,
            ResponsivenessProbe(snapshot_call, name="snapshot") as snapshot,
            ResponsivenessProbe(watch_call, name="watch") as watch,
            ThreadPoolExecutor(_UPLOADS) as pool,
        ):
            snapshot.wait_for_samples(5)
            watch.wait_for_samples(5)
            delay_file.write_text(str(_INSERT_DELAY_S))
            started = ResponsivenessProbe.mark()
            uploads = list(pool.map(lambda chat: _upload(base_url, chat), chats))
            ended = ResponsivenessProbe.mark()
            delay_file.unlink()
            windows = [
                snapshot.window(started, ended, label="GET /v1/sessions/{id} during uploads"),
                watch.window(started, ended, label="WS /v1/sessions/updates watch during uploads"),
            ]

        # Positive evidence: every upload waited on both of its slow writes, and
        # each chat holds its file, bytes intact, with its resource event.
        assert ended - started >= 2 * _INSERT_DELAY_S, ended - started
        for chat, upload in zip(chats, uploads, strict=True):
            assert upload.status_code == 201, upload.text
            file_id = upload.json()["id"]
            files = client.get(f"/v1/sessions/{chat}/resources/files").json()["data"]
            assert [(f["id"], f["metadata"]["bytes"]) for f in files] == [(file_id, len(_UPLOAD))]
            content = client.get(f"/v1/sessions/{chat}/resources/files/{file_id}/content")
            assert content.content == _UPLOAD
            events = client.get(
                f"/v1/sessions/{chat}/items", params={"type": "resource_event"}
            ).json()["data"]
            assert [event["resource_id"] for event in events] == [file_id]

    print(json.dumps({"uploads": len(uploads), "uploads_s": round(ended - started, 3)}))
    for window in windows:
        print(json.dumps(window.as_dict()))
    for window in windows:
        assert_responsive(window, max_latency_s=_MAX_PROBE_LATENCY_S, min_samples=_MIN_PROBE_CALLS)
