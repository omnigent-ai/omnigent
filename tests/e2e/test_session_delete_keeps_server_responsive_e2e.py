"""E2E: deleting a long session doesn't freeze the server for everyone else.

``DELETE /v1/sessions/{id}`` removes the session's items, search rows, labels,
metadata and journal in a few database transactions. When those run on the
server's event loop, every other request and socket message waits until the
delete commits, which takes seconds for a long session.

The server is real and runs on SQLite. The test imports a session at the
import API's 100,000-item cap through ``POST /v1/imports``, the way a long
local transcript arrives. Then it deletes the session while two probes play
another open tab: the snapshot GET the chat view reads for a second session,
and a ``watch`` round trip on the sidebar's ``/v1/sessions/updates`` socket.
Every probe call that overlaps the delete must answer within the limit.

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
_ITEMS = 100_000
# A healthy call takes milliseconds even while the delete runs; with the delete
# on the event loop the overlapping call waits for all of it (seconds).
_MAX_PROBE_LATENCY_S = 0.5
_MIN_PROBE_CALLS = 5


def _import_session(client: httpx.Client, item_count: int) -> str:
    """Import a transcript of ``item_count`` alternating user/assistant messages."""
    filler = "lorem ipsum dolor sit amet " * 8
    items = []
    for turn in range(item_count):
        role = "user" if turn % 2 == 0 else "assistant"
        data = {
            "role": role,
            "content": [
                {
                    "type": "input_text" if role == "user" else "output_text",
                    "text": f"turn {turn} {filler}",
                }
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


def test_deleting_a_long_session_keeps_other_requests_fast(tmp_path: Path) -> None:
    with (
        isolated_local_server(tmp_path, cwd=_REPO) as base_url,
        httpx.Client(base_url=base_url, trust_env=False, timeout=300.0) as client,
    ):
        long_session = _import_session(client, _ITEMS)
        other_session = _import_session(client, 2)
        with (
            rest_probe(base_url, f"/v1/sessions/{other_session}") as snapshot_call,
            session_updates_probe(base_url, [other_session]) as watch_call,
            ResponsivenessProbe(snapshot_call, name="snapshot") as snapshot,
            ResponsivenessProbe(watch_call, name="watch") as watch,
        ):
            snapshot.wait_for_samples(5)
            watch.wait_for_samples(5)
            started = ResponsivenessProbe.mark()
            deleted = client.delete(f"/v1/sessions/{long_session}")
            ended = ResponsivenessProbe.mark()
            windows = [
                snapshot.window(started, ended, label="GET /v1/sessions/{id} during DELETE"),
                watch.window(started, ended, label="WS /v1/sessions/updates watch during DELETE"),
            ]

        # Positive evidence: the long session existed and the delete removed it.
        deleted.raise_for_status()
        assert client.get(f"/v1/sessions/{long_session}").status_code == 404
        assert client.get(f"/v1/sessions/{other_session}").status_code == 200

    print(json.dumps({"delete_s": round(ended - started, 3), "items": _ITEMS}))
    for window in windows:
        print(json.dumps(window.as_dict()))
    for window in windows:
        assert_responsive(window, max_latency_s=_MAX_PROBE_LATENCY_S, min_samples=_MIN_PROBE_CALLS)
