"""E2E: creating a session on a slow database doesn't freeze the server for everyone else.

``POST /v1/sessions`` stores the new session in two database transactions: the
session row with its labels, then its metadata row. If those run on the server's
event loop, a slow database turns one user's create into a stall of every request
and socket message the server handles.

The server is real and runs on SQLite. A bootstrap fault makes the database slow
to store a session: once the test writes the delay file, every ``INSERT`` into
the session, label and metadata tables waits that long before it runs, in
whichever thread runs it, as a loaded database would. Other statements stay
fast. The test creates sessions while two probes play another open tab: the
snapshot GET the chat view reads for an existing session, and a ``watch`` round
trip on the sidebar's ``/v1/sessions/updates`` socket. Every probe call that
overlaps a create must answer within the limit.

Run: uv run --no-sync pytest tests/e2e/test_session_create_keeps_server_responsive_e2e.py -v -s
"""

from __future__ import annotations

import json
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
_SLOW_SESSION_INSERTS_BOOTSTRAP = r"""
import os
import re
import time

from sqlalchemy import event
from sqlalchemy.engine import Engine

_DELAY_FILE = os.environ["E2E_INSERT_DELAY_FILE"]
_SESSION_INSERT = re.compile(
    r"\s*INSERT INTO (conversations|conversation_labels|omnigent_conversation_metadata)\b",
    re.IGNORECASE,
)


@event.listens_for(Engine, "before_cursor_execute")
def _slow_session_inserts(conn, cursor, statement, parameters, context, executemany):
    if not _SESSION_INSERT.match(statement):
        return
    try:
        with open(_DELAY_FILE) as delay:
            time.sleep(float(delay.read()))
    except FileNotFoundError:
        pass


from omnigent.cli import main

main()
"""
_INSERT_DELAY_S = 1.25
# A create inserts the session, its labels and its metadata, so it takes about
# 3.75 s at this delay. A healthy call answers in milliseconds meanwhile; with
# the inserts on the event loop, the overlapping call waits for all of them.
_MAX_PROBE_LATENCY_S = 1.0
_MIN_PROBE_CALLS = 5
_CREATES = 2


def _agent_id(client: httpx.Client, name: str) -> str:
    """The id of the registered agent called *name*."""
    response = client.get("/v1/agents", params={"limit": 100})
    response.raise_for_status()
    ids = [agent["id"] for agent in response.json()["data"] if agent["name"] == name]
    assert ids, f"no {name!r} agent registered"
    return str(ids[0])


def test_a_slow_database_session_create_keeps_other_requests_fast(tmp_path: Path) -> None:
    delay_file = tmp_path / "insert-delay-seconds"
    with (
        isolated_local_server(
            tmp_path / "server",
            bootstrap=_SLOW_SESSION_INSERTS_BOOTSTRAP,
            env={"E2E_INSERT_DELAY_FILE": str(delay_file)},
            cwd=_REPO,
        ) as base_url,
        httpx.Client(base_url=base_url, trust_env=False, timeout=120.0) as client,
    ):
        create_body = {"agent_id": _agent_id(client, "claude-native-ui")}
        other = client.post("/v1/sessions", json=create_body)
        other.raise_for_status()
        other_id = str(other.json()["id"])
        with (
            rest_probe(base_url, f"/v1/sessions/{other_id}") as snapshot_call,
            session_updates_probe(base_url, [other_id]) as watch_call,
            ResponsivenessProbe(snapshot_call, name="snapshot") as snapshot,
            ResponsivenessProbe(watch_call, name="watch") as watch,
        ):
            snapshot.wait_for_samples(5)
            watch.wait_for_samples(5)
            delay_file.write_text(str(_INSERT_DELAY_S))
            started = ResponsivenessProbe.mark()
            created: list[tuple[httpx.Response, float]] = []
            for _ in range(_CREATES):
                create_started = ResponsivenessProbe.mark()
                response = client.post("/v1/sessions", json=create_body)
                created.append((response, ResponsivenessProbe.mark() - create_started))
            ended = ResponsivenessProbe.mark()
            delay_file.unlink()
            windows = [
                snapshot.window(started, ended, label="GET /v1/sessions/{id} during creates"),
                watch.window(started, ended, label="WS /v1/sessions/updates watch during creates"),
            ]

        # Positive evidence: each slow create really ran and stored a session.
        created_ids = []
        for response, create_s in created:
            assert response.status_code == 201, response.text
            # At least the session and metadata inserts waited out the delay.
            assert create_s >= 2 * _INSERT_DELAY_S, create_s
            created_ids.append(str(response.json()["id"]))
        assert len(set(created_ids) | {other_id}) == _CREATES + 1, created_ids
        for session_id in created_ids:
            assert client.get(f"/v1/sessions/{session_id}").status_code == 200

    print(json.dumps({"create_s": [round(create_s, 3) for _, create_s in created]}))
    for window in windows:
        print(json.dumps(window.as_dict()))
    for window in windows:
        assert_responsive(window, max_latency_s=_MAX_PROBE_LATENCY_S, min_samples=_MIN_PROBE_CALLS)
