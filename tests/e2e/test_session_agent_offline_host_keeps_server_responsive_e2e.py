"""E2E: opening a session's agent panel while its host is offline doesn't freeze the server.

``GET /v1/sessions/{id}/agent`` lists the host's interactive shells for a native
coding-agent session. When the host isn't connected to this server, the route
asks whether it is connected to another replica, which reads the host's row
from the host store. If that read runs on the server's event loop, a slow
database turns every agent-panel open for an offline host into a stall of every
request and socket message the server handles.

The server and host are real; the database is SQLite. The host gets a stand-in
``claude`` executable that only answers ``--version``, so it reports the Claude
CLI installed but signed out, which doesn't block creating a session, and no
real CLI runs. The test binds a Claude native session to the host, then stops
the host and waits until the server reports it offline. A bootstrap fault then
makes the ``hosts`` table slow: once the test writes the delay file, every read
from it waits that long, in whichever thread runs it, and records whether that
thread was the server's event loop.
The test opens the session's agent while a probe GETs ``/health`` back to back.
The host read must not run on the loop, and every probe call that overlaps the
request must answer within the limit.

Run:
    uv run --no-sync pytest \
        tests/e2e/test_session_agent_offline_host_keeps_server_responsive_e2e.py -v -s
"""

from __future__ import annotations

import json
import os
import stat
import time
from pathlib import Path

import httpx

from tests._helpers.live_server import terminate_process
from tests._helpers.loop_responsiveness import ResponsivenessProbe, assert_responsive, rest_probe
from tests._helpers.native_session import create_native_session
from tests._helpers.server_runner import server_runner

_REPO = Path(__file__).resolve().parents[2]
# Installed before the CLI starts. Reading the delay file per statement keeps
# setup fast: the delay applies only after the test writes the file.
_SLOW_HOST_READS_BOOTSTRAP = """
import os
import re
import threading
import time

import uvicorn.server
from sqlalchemy import event
from sqlalchemy.engine import Engine

_DELAY_FILE = os.environ["E2E_HOST_READ_DELAY_FILE"]
_HITS_FILE = os.environ["E2E_HOST_READ_HITS_FILE"]
_HOST_READ = re.compile(r"^\\s*SELECT\\b.*\\bFROM hosts\\b", re.IGNORECASE | re.DOTALL)
_loop_threads = set()


@event.listens_for(Engine, "before_cursor_execute")
def _slow_host_reads(conn, cursor, statement, parameters, context, executemany):
    if not _HOST_READ.search(statement):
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
_HOST_READ_DELAY_S = 2.0
# A healthy call answers in milliseconds while the agent loads; a host read on
# the loop holds every call for the whole delay.
_MAX_PROBE_LATENCY_S = 0.5
_MIN_PROBE_CALLS = 5
_OFFLINE_TIMEOUT_S = 60.0
# Answers the host's version probe; any other call (sign-in check, launch) fails.
_STAND_IN_CLAUDE = """#!/bin/sh
if [ "$1" = "--version" ]; then
    echo "2.1.999 (Claude Code)"
    exit 0
fi
exit 1
"""


def _stand_in_cli_dir(root: Path) -> Path:
    """A directory holding the stand-in ``claude`` executable."""
    bin_dir = root / "stand-in-bin"
    bin_dir.mkdir()
    claude = bin_dir / "claude"
    claude.write_text(_STAND_IN_CLAUDE)
    claude.chmod(claude.stat().st_mode | stat.S_IXUSR)
    return bin_dir


def _hits(path: Path) -> list[tuple[float, str]]:
    """The fault's record of each slowed host read: ``(wall time, loop|worker)``."""
    if not path.exists():
        return []
    rows = (line.split() for line in path.read_text().splitlines() if line.strip())
    return [(float(at), where) for at, where in rows]


def _wait_until_offline(client: httpx.Client, host_id: str) -> None:
    deadline = time.monotonic() + _OFFLINE_TIMEOUT_S
    while time.monotonic() < deadline:
        rows = client.get("/v1/hosts").json().get("hosts", [])
        row = next((r for r in rows if r.get("host_id") == host_id), None)
        if row is not None and row.get("status") != "online":
            return
        time.sleep(0.5)
    raise AssertionError(f"host {host_id} never went offline: {rows}")


def test_opening_an_offline_hosts_session_agent_with_a_slow_database_keeps_other_requests_fast(
    tmp_path: Path,
) -> None:
    delay_file = tmp_path / "host-read-delay-seconds"
    hits_file = tmp_path / "host-read-hits"
    with server_runner(
        tmp_path / "stack",
        server_bootstrap=_SLOW_HOST_READS_BOOTSTRAP,
        server_env={
            "E2E_HOST_READ_DELAY_FILE": str(delay_file),
            "E2E_HOST_READ_HITS_FILE": str(hits_file),
        },
        server_cwd=_REPO,
        health_timeout=120,
    ) as stack:
        stand_in = _stand_in_cli_dir(tmp_path)
        stack.start_host(env={"PATH": f"{stand_in}:{os.environ.get('PATH', '')}"}, cwd=_REPO)
        with httpx.Client(base_url=stack.base_url, trust_env=False, timeout=120.0) as client:
            session_id = create_native_session(
                client,
                stack.base_url,
                harness="claude",
                metadata={
                    "title": "Offline host",
                    "host_id": stack.host_id,
                    "workspace": str(stack.workspace),
                },
            )["session_id"]
            assert stack.host is not None
            terminate_process(stack.host)
            _wait_until_offline(client, stack.host_id)

            with (
                rest_probe(stack.base_url, "/health") as health_call,
                ResponsivenessProbe(health_call, name="health") as health,
            ):
                health.wait_for_samples(5)
                delay_file.write_text(str(_HOST_READ_DELAY_S))
                started, started_wall = ResponsivenessProbe.mark(), time.time()
                try:
                    agent = client.get(f"/v1/sessions/{session_id}/agent")
                    ended, ended_wall = ResponsivenessProbe.mark(), time.time()
                finally:
                    delay_file.unlink(missing_ok=True)
                window = health.window(started, ended, label="GET /health while loading the agent")

    # Positive evidence: the agent came back, and the host row was read through the
    # slow table during the request.
    agent.raise_for_status()
    assert agent.json().get("name"), agent.text
    during = [where for at, where in _hits(hits_file) if started_wall <= at <= ended_wall]
    assert during, "no host read reached the slow hosts table during the request"
    print(json.dumps({"host_reads": during, **window.as_dict()}))
    on_loop = during.count("loop")
    assert on_loop == 0, (
        f"host-store reads on the event loop while loading the session agent: {on_loop} "
        f"(expected 0); all reads: {during}\n{window.describe()}"
    )
    assert_responsive(window, max_latency_s=_MAX_PROBE_LATENCY_S, min_samples=_MIN_PROBE_CALLS)
