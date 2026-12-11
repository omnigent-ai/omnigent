"""E2E: listing a session's policies while the database is slow doesn't freeze the server.

The web UI's agent panel lists the session's policies whenever it opens or
regains focus. If the policy store read runs on the server's event loop, a slow
database turns each of those requests into a stall of every request and socket
message the server handles.

The server is real and runs on SQLite. A bootstrap fault makes the ``policies``
table slow: once the test writes the delay file, every read from it waits that
long, in whichever thread runs it, and records whether that thread was the
server's event loop. Nothing else is slowed. The test attaches a policy to a
session, switches the fault on, and lists the session's policies while a probe
GETs ``/health`` back to back. The read must not run on the loop, and every
probe call that overlaps the request must answer within the limit.

Run: uv run --no-sync pytest tests/e2e/test_session_policies_keep_server_responsive_e2e.py -v -s
"""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path

import httpx
import yaml

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.live_server import isolated_local_server
from tests._helpers.loop_responsiveness import ResponsivenessProbe, assert_responsive, rest_probe
from tests._helpers.session import bundle_files, post_session_bundle

_REPO = Path(__file__).resolve().parents[2]
# Installed before the CLI starts. Reading the delay file per statement keeps
# setup fast: the delay applies only after the test writes the file.
_SLOW_POLICY_READS_BOOTSTRAP = """
import os
import re
import threading
import time

import uvicorn.server
from sqlalchemy import event
from sqlalchemy.engine import Engine

_DELAY_FILE = os.environ["E2E_POLICY_READ_DELAY_FILE"]
_HITS_FILE = os.environ["E2E_POLICY_READ_HITS_FILE"]
_POLICY_READ = re.compile(r"^\\s*SELECT\\b.*\\bFROM policies\\b", re.IGNORECASE | re.DOTALL)
_loop_threads = set()


@event.listens_for(Engine, "before_cursor_execute")
def _slow_policy_reads(conn, cursor, statement, parameters, context, executemany):
    if not _POLICY_READ.search(statement):
        return
    try:
        with open(_DELAY_FILE) as delay:
            seconds = float(delay.read())
    except FileNotFoundError:
        return
    where = "loop" if threading.get_ident() in _loop_threads else "worker"
    with open(_HITS_FILE, "a") as hits:
        hits.write(f"{time.time()} {where}\\n")
    time.sleep(seconds)


_serve = uvicorn.server.Server.serve


async def _serve_noting_loop_thread(self, *args, **kwargs):
    _loop_threads.add(threading.get_ident())
    return await _serve(self, *args, **kwargs)


uvicorn.server.Server.serve = _serve_noting_loop_thread

from omnigent.cli import main

main()
"""
_POLICY_READ_DELAY_S = 2.0
# A healthy call answers in milliseconds while the list runs; a policy read on the
# loop holds every call for the whole delay.
_MAX_PROBE_LATENCY_S = 0.5
_MIN_PROBE_CALLS = 5
_HANDLER = "omnigent.policies.builtins.safety.ask_on_os_tools"


def _create_session(client: httpx.Client) -> str:
    """Create a session from an uploaded openai-agents bundle; return its id."""
    name = f"policy-loop-{uuid.uuid4().hex[:6]}"
    config = {
        "spec_version": 1,
        "name": name,
        "prompt": "Answer the user.",
        "executor": {
            "type": "omnigent",
            "model": name,
            "config": {"harness": "openai-agents"},
            "auth": {"type": "api_key", "api_key": "unused", "base_url": "http://127.0.0.1:9/v1"},
        },
    }
    created = post_session_bundle(
        client.post,
        "/v1/sessions",
        bundle_files({"config.yaml": yaml.safe_dump(config).encode()}),
        headers={"Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
    )
    created.raise_for_status()
    return str(created.json()["session_id"])


def _hits(path: Path) -> list[tuple[float, str]]:
    """The fault's record of each slowed policy read: ``(wall time, loop|worker)``."""
    if not path.exists():
        return []
    rows = (line.split() for line in path.read_text().splitlines() if line.strip())
    return [(float(at), where) for at, where in rows]


def test_listing_session_policies_with_a_slow_database_keeps_other_requests_fast(
    tmp_path: Path,
) -> None:
    delay_file = tmp_path / "policy-read-delay-seconds"
    hits_file = tmp_path / "policy-read-hits"
    with (
        isolated_local_server(
            tmp_path / "server",
            bootstrap=_SLOW_POLICY_READS_BOOTSTRAP,
            env={
                "E2E_POLICY_READ_DELAY_FILE": str(delay_file),
                "E2E_POLICY_READ_HITS_FILE": str(hits_file),
            },
            cwd=_REPO,
        ) as base_url,
        httpx.Client(base_url=base_url, trust_env=False, timeout=120.0) as client,
    ):
        session_id = _create_session(client)
        attached = client.post(
            f"/v1/sessions/{session_id}/policies",
            json={"name": "ask-on-os", "type": "python", "handler": _HANDLER},
        )
        attached.raise_for_status()
        with (
            rest_probe(base_url, "/health") as health_call,
            ResponsivenessProbe(health_call, name="health") as health,
        ):
            health.wait_for_samples(5)
            delay_file.write_text(str(_POLICY_READ_DELAY_S))
            started, started_wall = ResponsivenessProbe.mark(), time.time()
            try:
                listed = client.get(f"/v1/sessions/{session_id}/policies")
                ended, ended_wall = ResponsivenessProbe.mark(), time.time()
            finally:
                delay_file.unlink(missing_ok=True)
            window = health.window(started, ended, label="GET /health while listing policies")

    # Positive evidence: the list came back with the attached policy, read through
    # the slow table during the request.
    listed.raise_for_status()
    names = [policy["name"] for policy in listed.json()["data"]]
    assert "ask-on-os" in names, names
    during = [where for at, where in _hits(hits_file) if started_wall <= at <= ended_wall]
    assert during, "no policy read reached the slow policies table during the request"
    print(json.dumps({"policy_reads": during, **window.as_dict()}))
    on_loop = during.count("loop")
    assert on_loop == 0, (
        f"policy-store reads on the event loop while listing policies: {on_loop} (expected 0); "
        f"all reads: {during}\n{window.describe()}"
    )
    assert_responsive(window, max_latency_s=_MAX_PROBE_LATENCY_S, min_samples=_MIN_PROBE_CALLS)
