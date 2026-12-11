"""E2E: forking a session or changing its model with a slow agent store doesn't freeze the server.

A fork's response names the new session's harness, and a model change checks
whether the session runs a native terminal harness. Unless a label settles it,
both read the session's agent from the agent store and load its spec. If that
read runs on the server's event loop, a slow database turns each fork or model
change into a stall of every request and socket message the server handles.

The server is real and runs on SQLite. A bootstrap fault makes the agents table
slow: once the test writes the delay file, every read from it waits that long, in
whichever thread runs it, and records whether that thread was the server's event
loop. Nothing else is slowed. Each test switches the fault on and forks a session,
or changes its model, while a probe GETs ``/health`` back to back. No agent read
may run on the loop, and every probe call that overlaps the request must answer
within the limit.

Run: uv run --no-sync pytest tests/e2e/test_session_fork_keeps_server_responsive_e2e.py -v -s
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
import yaml

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.live_server import isolated_local_server
from tests._helpers.loop_responsiveness import (
    ProbeWindow,
    ResponsivenessProbe,
    assert_responsive,
    rest_probe,
)
from tests._helpers.session import bundle_files, post_session_bundle

_REPO = Path(__file__).resolve().parents[2]
# Installed before the CLI starts. Reading the delay file per statement keeps
# setup fast: the delay applies only after the test writes the file.
_SLOW_AGENT_READS_BOOTSTRAP = """
import os
import re
import threading
import time

import uvicorn.server
from sqlalchemy import event
from sqlalchemy.engine import Engine

_DELAY_FILE = os.environ["E2E_AGENT_READ_DELAY_FILE"]
_HITS_FILE = os.environ["E2E_AGENT_READ_HITS_FILE"]
_AGENT_READ = re.compile(r"^\\s*SELECT\\b.*\\bFROM agents\\b", re.IGNORECASE | re.DOTALL)
_loop_threads = set()


@event.listens_for(Engine, "before_cursor_execute")
def _slow_agent_reads(conn, cursor, statement, parameters, context, executemany):
    if not _AGENT_READ.search(statement):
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
_AGENT_READ_DELAY_S = 2.0
# A healthy call answers in milliseconds while the request runs; an agent read on
# the loop holds every call for the whole delay.
_MAX_PROBE_LATENCY_S = 0.5
_MIN_PROBE_CALLS = 5


@dataclass(frozen=True)
class _SlowAgentServer:
    """A running server with the agents-table fault installed."""

    base_url: str
    delay_file: Path
    hits_file: Path


@pytest.fixture(scope="module")
def server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[_SlowAgentServer]:
    """Yield one server for the module; each test switches the fault on itself."""
    root = tmp_path_factory.mktemp("slow-agent-store")
    delay_file = root / "agent-read-delay-seconds"
    hits_file = root / "agent-read-hits"
    with isolated_local_server(
        root / "server",
        bootstrap=_SLOW_AGENT_READS_BOOTSTRAP,
        env={
            "E2E_AGENT_READ_DELAY_FILE": str(delay_file),
            "E2E_AGENT_READ_HITS_FILE": str(hits_file),
        },
        cwd=_REPO,
    ) as base_url:
        yield _SlowAgentServer(base_url, delay_file, hits_file)


def _create_session(client: httpx.Client) -> str:
    """Create a session from an uploaded openai-agents bundle; return its id."""
    name = f"fork-loop-{uuid.uuid4().hex[:6]}"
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
    """The fault's record of each slowed agent read: ``(wall time, loop|worker)``."""
    if not path.exists():
        return []
    rows = (line.split() for line in path.read_text().splitlines() if line.strip())
    return [(float(at), where) for at, where in rows]


def _with_slow_agent_reads(
    server: _SlowAgentServer, label: str, request: Callable[[], httpx.Response]
) -> tuple[httpx.Response, list[str], ProbeWindow]:
    """Run *request* with the fault on while a probe GETs ``/health``.

    :returns: The response, where each slowed agent read ran during it
        (``"loop"`` or ``"worker"``), and the probe calls that overlapped it.
    """
    with (
        rest_probe(server.base_url, "/health") as health_call,
        ResponsivenessProbe(health_call, name="health") as health,
    ):
        health.wait_for_samples(5)
        server.delay_file.write_text(str(_AGENT_READ_DELAY_S))
        started, started_wall = ResponsivenessProbe.mark(), time.time()
        try:
            response = request()
            ended, ended_wall = ResponsivenessProbe.mark(), time.time()
        finally:
            server.delay_file.unlink(missing_ok=True)
        window = health.window(started, ended, label=f"GET /health while {label}")
    during = [where for at, where in _hits(server.hits_file) if started_wall <= at <= ended_wall]
    return response, during, window


def _assert_no_agent_reads_on_loop(label: str, during: list[str], window: ProbeWindow) -> None:
    assert during, f"no agent read reached the slow agents table while {label}"
    print(json.dumps({"agent_reads": during, **window.as_dict()}))
    on_loop = during.count("loop")
    assert on_loop == 0, (
        f"agent-store reads on the event loop while {label}: {on_loop} (expected 0); "
        f"all reads: {during}\n{window.describe()}"
    )
    assert_responsive(window, max_latency_s=_MAX_PROBE_LATENCY_S, min_samples=_MIN_PROBE_CALLS)


def test_forking_a_session_with_a_slow_agent_store_keeps_other_requests_fast(
    server: _SlowAgentServer,
) -> None:
    with httpx.Client(base_url=server.base_url, trust_env=False, timeout=120.0) as client:
        source_id = _create_session(client)
        forked, during, window = _with_slow_agent_reads(
            server,
            "forking a session",
            lambda: client.post(f"/v1/sessions/{source_id}/fork", json={"title": "Forked"}),
        )

    # Positive evidence: the fork was created and still names its harness, read
    # through the slow table during the request.
    assert forked.status_code == 201, forked.text
    fork = forked.json()
    assert fork["id"] != source_id, fork
    assert fork["harness"] == "openai-agents", fork
    _assert_no_agent_reads_on_loop("forking a session", during, window)


def test_changing_a_sessions_model_with_a_slow_agent_store_keeps_other_requests_fast(
    server: _SlowAgentServer,
) -> None:
    with httpx.Client(base_url=server.base_url, trust_env=False, timeout=120.0) as client:
        session_id = _create_session(client)
        changed, during, window = _with_slow_agent_reads(
            server,
            "changing a session's model",
            lambda: client.patch(f"/v1/sessions/{session_id}", json={"model_override": "gpt-5"}),
        )
        session = client.get(f"/v1/sessions/{session_id}")

    # Positive evidence: the model change was saved, and the request read the slow
    # table while it ran.
    assert changed.status_code == 200, changed.text
    session.raise_for_status()
    assert session.json()["model_override"] == "gpt-5", session.json()
    _assert_no_agent_reads_on_loop("changing a session's model", during, window)
