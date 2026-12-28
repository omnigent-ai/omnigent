"""E2E: reading and writing review comments while the database is slow doesn't freeze the server.

The web UI loads a session's review comments on every file view, review layer
and PR changes tab, and writes them whenever a user adds, edits or deletes one.
If those comment-store calls run on the server's event loop, a slow database
turns each of them into a stall of every request and socket message the server
handles.

The server is real and runs on SQLite. A bootstrap fault makes the database slow
for the comments table: once the test writes the delay file, every statement
that touches ``comments`` waits that long before it runs, in whichever thread
runs it, as a loaded database would. Everything else stays fast. The test lists
a session's comments, adds one, edits one and deletes one while a probe GETs
``/health`` back to back. Every probe call that overlaps each request must
answer within the limit. The probe touches no database; the sidebar's ``watch``
snapshot reads comment counts from the slowed table, so it waits on the database
whether or not the loop is free.

Run: uv run --no-sync pytest tests/e2e/test_session_comments_keep_server_responsive_e2e.py -v -s
"""

from __future__ import annotations

import json
import os
import time
import uuid
from collections.abc import Callable
from pathlib import Path

import httpx

from tests._helpers.live_server import isolated_local_server
from tests._helpers.loop_responsiveness import (
    ProbeWindow,
    ResponsivenessProbe,
    assert_responsive,
    rest_probe,
)

_REPO = Path(__file__).resolve().parents[2]
# Installed before the CLI starts. Reading the delay file per statement keeps
# setup fast: the delay applies only after the test writes the file.
_SLOW_COMMENTS_BOOTSTRAP = """
import os
import re
import time

from sqlalchemy import event
from sqlalchemy.engine import Engine

_DELAY_FILE = os.environ["E2E_COMMENTS_DELAY_FILE"]
_HITS_FILE = os.environ["E2E_COMMENTS_HITS_FILE"]
_SLOW = re.compile(r"\\bcomments\\b", re.IGNORECASE)


@event.listens_for(Engine, "before_cursor_execute")
def _slow_comments(conn, cursor, statement, parameters, context, executemany):
    if not _SLOW.search(statement):
        return
    try:
        with open(_DELAY_FILE) as delay:
            seconds = float(delay.read())
    except FileNotFoundError:
        return
    with open(_HITS_FILE, "a") as hits:
        hits.write(f"{time.time()}\\n")
    time.sleep(seconds)


from omnigent.cli import main

main()
"""
_COMMENTS_DELAY_S = 2.0
# Listing or adding runs one comments statement and editing or deleting runs
# two, so each request takes seconds at this delay. A healthy call answers in
# milliseconds meanwhile; with the store call on the event loop, an overlapping
# call waits for all of it.
_MAX_PROBE_LATENCY_S = 0.5
_MIN_PROBE_CALLS = 5
_SEEDED = 3


def _import_session(client: httpx.Client) -> str:
    """Import a two-message transcript to comment on; return its session id."""
    items = [
        {
            "type": "message",
            "response_id": "turn-0",
            "data": {"role": "user", "content": [{"type": "input_text", "text": "Review this."}]},
        },
        {
            "type": "message",
            "response_id": "turn-0",
            "data": {
                "role": "assistant",
                "agent": "claude-native-ui",
                "content": [{"type": "output_text", "text": "Done."}],
            },
        },
    ]
    response = client.post(
        "/v1/imports",
        json={
            "source": "claude",
            "external_session_id": f"comments-loop-{uuid.uuid4().hex}",
            "items": items,
        },
    )
    response.raise_for_status()
    return str(response.json()["session_id"])


def _add_comment(client: httpx.Client, session_id: str, text: str) -> httpx.Response:
    return client.post(
        f"/v1/sessions/{session_id}/comments",
        json={"path": "src/app.py", "body": text, "start_index": 0, "end_index": 4},
    )


def test_comment_requests_while_the_comments_table_is_slow_keep_other_requests_fast(
    tmp_path: Path,
) -> None:
    delay_file = tmp_path / "comments-delay-seconds"
    hits_file = tmp_path / "comments-delay-hits"
    with (
        isolated_local_server(
            tmp_path / "server",
            bootstrap=_SLOW_COMMENTS_BOOTSTRAP,
            env={
                "E2E_COMMENTS_DELAY_FILE": str(delay_file),
                "E2E_COMMENTS_HITS_FILE": str(hits_file),
            },
            cwd=_REPO,
        ) as base_url,
        httpx.Client(base_url=base_url, trust_env=False, timeout=120.0) as client,
    ):
        session_id = _import_session(client)
        comments_url = f"/v1/sessions/{session_id}/comments"
        seeded = []
        for index in range(_SEEDED):
            added = _add_comment(client, session_id, f"seeded {index}")
            added.raise_for_status()
            seeded.append(added.json()["id"])

        requests: list[tuple[str, int, Callable[[], httpx.Response]]] = [
            ("GET comments", 1, lambda: client.get(comments_url)),
            ("POST comment", 1, lambda: _add_comment(client, session_id, "added while slow")),
            (
                "PATCH comment",
                2,
                lambda: client.patch(f"{comments_url}/{seeded[0]}", json={"body": "edited"}),
            ),
            ("DELETE comment", 2, lambda: client.delete(f"{comments_url}/{seeded[1]}")),
        ]
        measured: list[tuple[str, int, httpx.Response, float, float, ProbeWindow]] = []
        with (
            rest_probe(base_url, "/health") as health_call,
            ResponsivenessProbe(health_call, name="health") as health,
        ):
            health.wait_for_samples(5)
            staged = delay_file.with_name(delay_file.name + ".tmp")
            staged.write_text(str(_COMMENTS_DELAY_S))
            os.replace(staged, delay_file)
            try:
                for label, slowed, send in requests:
                    started, started_wall = ResponsivenessProbe.mark(), time.time()
                    response = send()
                    ended, ended_wall = ResponsivenessProbe.mark(), time.time()
                    window = health.window(started, ended, label=f"GET /health during {label}")
                    measured.append((label, slowed, response, started_wall, ended_wall, window))
            finally:
                delay_file.unlink()

        # Positive evidence: every request did its work, and the fault slowed each
        # request's comments statements inside its own window.
        responses = {label: response for label, _, response, _, _, _ in measured}
        for response in responses.values():
            assert response.status_code == 200, response.text
        listed = {comment["id"] for comment in responses["GET comments"].json()}
        assert listed == set(seeded), listed
        added_id = responses["POST comment"].json()["id"]
        assert responses["PATCH comment"].json()["body"] == "edited"
        assert responses["DELETE comment"].json() == {"deleted": True}
        hits = [float(line) for line in hits_file.read_text().split()]
        for label, slowed, _, started_wall, ended_wall, window in measured:
            inside = sum(started_wall <= hit <= ended_wall for hit in hits)
            assert inside >= slowed, (label, inside, hits)
            assert window.end - window.start >= slowed * _COMMENTS_DELAY_S, (label, window)
        after = {comment["id"]: comment for comment in client.get(comments_url).json()}
        assert set(after) == {seeded[0], seeded[2], added_id}, after
        assert after[seeded[0]]["body"] == "edited"

    for *_, window in measured:
        print(json.dumps(window.as_dict()))
    for *_, window in measured:
        assert_responsive(window, max_latency_s=_MAX_PROBE_LATENCY_S, min_samples=_MIN_PROBE_CALLS)
