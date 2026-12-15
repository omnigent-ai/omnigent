"""E2E: a slow database delete doesn't freeze the server for everyone else.

``DELETE /v1/sessions/{id}`` removes the session's items, search rows, labels,
metadata and journal in a few database transactions. If those run on the
server's event loop, a slow database turns one user's delete into a stall of
every request and socket message the server handles.

The server is real and runs on SQLite. A bootstrap fault makes the database
slow to delete rows: once the test writes the delay file, every ``DELETE``
statement waits that long before it runs, in whichever thread runs it, as a
loaded database would. Reads stay fast. The test deletes an imported session
while two probes play another open tab: the snapshot GET the chat view reads
for a second session, and a ``watch`` round trip on the sidebar's
``/v1/sessions/updates`` socket. Every probe call that overlaps the delete must
answer within the limit.

Run: uv run --no-sync pytest tests/e2e/test_session_delete_keeps_server_responsive_e2e.py -v -s
"""

from __future__ import annotations

import json
import uuid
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
_SLOW_DELETES_BOOTSTRAP = """
import os
import time

from sqlalchemy import event
from sqlalchemy.engine import Engine

_DELAY_FILE = os.environ["E2E_DELETE_DELAY_FILE"]


@event.listens_for(Engine, "before_cursor_execute")
def _slow_deletes(conn, cursor, statement, parameters, context, executemany):
    if statement.lstrip()[:6].upper() != "DELETE":
        return
    try:
        with open(_DELAY_FILE) as delay:
            time.sleep(float(delay.read()))
    except FileNotFoundError:
        pass


from omnigent.cli import main

main()
"""
_DELETE_DELAY_S = 0.5
# A session delete runs about a dozen DELETE statements, so it takes several
# seconds at this delay. A healthy call answers in milliseconds meanwhile; with
# the delete on the event loop, the overlapping call waits for all of it.
_MAX_PROBE_LATENCY_S = 1.0
_MIN_PROBE_CALLS = 5


def _import_session(client: httpx.Client, item_count: int) -> str:
    """Import a transcript of ``item_count`` alternating user/assistant messages."""
    items = []
    for turn in range(item_count):
        role = "user" if turn % 2 == 0 else "assistant"
        data = {
            "role": role,
            "content": [
                {"type": "input_text" if role == "user" else "output_text", "text": f"turn {turn}"}
            ],
        }
        if role == "assistant":
            data["agent"] = "claude-native-ui"
        items.append({"type": "message", "response_id": f"turn-{turn // 2}", "data": data})
    response = client.post(
        "/v1/imports",
        json={
            "source": "claude",
            "external_session_id": f"delete-loop-{uuid.uuid4().hex}",
            "items": items,
        },
    )
    response.raise_for_status()
    body = response.json()
    assert body["item_count"] == item_count, body
    return str(body["session_id"])


def test_a_slow_database_delete_keeps_other_requests_fast(tmp_path: Path) -> None:
    delay_file = tmp_path / "delete-delay-seconds"
    with (
        isolated_local_server(
            tmp_path / "server",
            bootstrap=_SLOW_DELETES_BOOTSTRAP,
            env={"E2E_DELETE_DELAY_FILE": str(delay_file)},
            cwd=_REPO,
        ) as base_url,
        httpx.Client(base_url=base_url, trust_env=False, timeout=120.0) as client,
    ):
        doomed = _import_session(client, 200)
        other = _import_session(client, 2)
        with (
            rest_probe(base_url, f"/v1/sessions/{other}") as snapshot_call,
            session_updates_probe(base_url, [other]) as watch_call,
            ResponsivenessProbe(snapshot_call, name="snapshot") as snapshot,
            ResponsivenessProbe(watch_call, name="watch") as watch,
        ):
            snapshot.wait_for_samples(5)
            watch.wait_for_samples(5)
            delay_file.write_text(str(_DELETE_DELAY_S))
            started = ResponsivenessProbe.mark()
            deleted = client.delete(f"/v1/sessions/{doomed}")
            ended = ResponsivenessProbe.mark()
            delay_file.unlink()
            windows = [
                snapshot.window(started, ended, label="GET /v1/sessions/{id} during DELETE"),
                watch.window(started, ended, label="WS /v1/sessions/updates watch during DELETE"),
            ]

        # Positive evidence: the slow delete really ran and removed the session.
        deleted.raise_for_status()
        assert ended - started >= 3 * _DELETE_DELAY_S, ended - started
        assert client.get(f"/v1/sessions/{doomed}").status_code == 404
        assert client.get(f"/v1/sessions/{other}").status_code == 200

    print(json.dumps({"delete_s": round(ended - started, 3)}))
    for window in windows:
        print(json.dumps(window.as_dict()))
    for window in windows:
        assert_responsive(window, max_latency_s=_MAX_PROBE_LATENCY_S, min_samples=_MIN_PROBE_CALLS)
