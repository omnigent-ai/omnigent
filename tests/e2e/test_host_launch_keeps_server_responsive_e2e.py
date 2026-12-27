"""E2E: launching a runner on a host doesn't freeze the server while the agent store is slow.

When the server starts a runner on a connected host (an automation fire, a wake,
a relaunch, recovery), its launch request names the session's harness, which it
resolves from the agent store. If that read runs on the server's event loop, a
slow database turns every such launch into a stall of every request and socket
message the server handles.

The server, host, runner and automation scheduler are real; only the model is
scripted. A bootstrap fault makes the agents table slow: once the test writes the
delay file, every read from it waits that long, in whichever thread runs it, and
records whether that thread was the server's event loop. The test runs an
automation on the host now, which launches a runner for a new session, while a
probe GETs ``/health``. No agent read may run on the loop, and every probe call
must answer within the limit.

Run: uv run --no-sync pytest tests/e2e/test_host_launch_keeps_server_responsive_e2e.py -v -s
"""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path

import httpx
import pytest
import yaml

from tests._helpers.loop_responsiveness import (
    ProbeWindow,
    assert_responsive,
    out_of_process_probe,
)
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bundle_files, post_session_bundle
from tests.e2e.conftest import set_fallback_mock_llm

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
_AGENT_READ_DELAY_S = 1.5
# A healthy call answers in milliseconds while the launch runs; an agent read on
# the loop holds every call for the whole delay.
_MAX_PROBE_LATENCY_S = 0.4
_MIN_PROBE_CALLS = 5
_RUN_TIMEOUT_S = 120.0


def _run_now(client: httpx.Client, task_id: str) -> dict[str, object]:
    """Fire the automation and return its run once it has finished."""
    response = client.post(f"/v1/scheduled-tasks/{task_id}/run")
    assert response.status_code == 202, response.text
    run_id = response.json()["run_id"]
    deadline = time.monotonic() + _RUN_TIMEOUT_S
    while time.monotonic() < deadline:
        runs = client.get(f"/v1/scheduled-tasks/{task_id}/runs").json()["runs"]
        run = next((row for row in runs if row["id"] == run_id), None)
        if run is not None and run["status"] in {"succeeded", "failed"}:
            return run
        time.sleep(0.25)
    raise AssertionError(f"automation run {run_id} never finished")


def _hits(path: Path) -> list[tuple[float, str]]:
    """The fault's record of each slowed agent read: ``(wall time, loop|worker)``."""
    if not path.exists():
        return []
    rows = (line.split() for line in path.read_text().splitlines() if line.strip())
    return [(float(at), where) for at, where in rows]


@pytest.mark.posix_only
def test_an_automation_launch_on_a_host_with_a_slow_agent_store_keeps_other_requests_fast(
    tmp_path: Path, isolated_mock_llm_server_url: str
) -> None:
    mock_url = isolated_mock_llm_server_url
    set_fallback_mock_llm(mock_url, key="default", text="Done.")
    set_fallback_mock_llm(mock_url, key="_policy_llm_", text='{"action":"allow","reason":""}')
    delay_file = tmp_path / "agent-read-delay-seconds"
    hits_file = tmp_path / "agent-read-hits"
    with server_runner(
        tmp_path / "stack",
        server_bootstrap=_SLOW_AGENT_READS_BOOTSTRAP,
        server_env={
            "E2E_AGENT_READ_DELAY_FILE": str(delay_file),
            "E2E_AGENT_READ_HITS_FILE": str(hits_file),
        },
        server_cwd=_REPO,
    ) as stack:
        stack.start_host(cwd=_REPO)
        spec = {
            "name": f"host-launch-{uuid.uuid4().hex[:8]}",
            "prompt": "Answer the user.",
            "executor": {
                "harness": "openai-agents",
                "model": "gpt-4o",
                "auth": {
                    "type": "api_key",
                    "api_key": "mock-key",
                    "base_url": f"{mock_url}/v1",
                },
            },
            "skills_filter": "none",
        }
        with httpx.Client(
            base_url=stack.base_url, timeout=_RUN_TIMEOUT_S, trust_env=False
        ) as client:
            placement = {"host_id": stack.host_id, "workspace": str(stack.workspace)}
            # Registers the agent the automation runs.
            created = post_session_bundle(
                client.post,
                "/v1/sessions",
                bundle_files({"agent.yaml": yaml.safe_dump(spec).encode()}),
                metadata={"title": "Agent source", **placement},
            )
            created.raise_for_status()
            agent_id = client.get(f"/v1/sessions/{created.json()['session_id']}").json()[
                "agent_id"
            ]
            task = client.post(
                "/v1/scheduled-tasks",
                json={
                    "name": "Host launch",
                    "prompt": "Say done.",
                    "rrule": "FREQ=DAILY",
                    "timezone": "UTC",
                    "agent_id": agent_id,
                    **placement,
                },
            )
            assert task.status_code == 200, task.text
            # Keep pytest's own GIL and heap pauses out of the server latency measurement.
            with out_of_process_probe(
                f"{stack.base_url}/health",
                tmp_path / "health-subprocess.jsonl",
                interval_s=0.1,
            ) as samples:
                delay_file.write_text(str(_AGENT_READ_DELAY_S))
                started, started_wall = time.monotonic(), time.time()
                try:
                    run = _run_now(client, task.json()["id"])
                    ended, ended_wall = time.monotonic(), time.time()
                finally:
                    delay_file.unlink(missing_ok=True)
            window = ProbeWindow(
                "GET /health during the automation run",
                started,
                ended,
                tuple(s for s in samples if s.started <= ended and s.finished >= started),
            )

    # Positive evidence: the run launched a runner on the host and delivered its prompt,
    # and the launch read the slow agents table.
    assert run["status"] == "succeeded", run
    during = [where for at, where in _hits(hits_file) if started_wall <= at <= ended_wall]
    assert during, "no agent read reached the slow agents table during the run"
    print(json.dumps({"agent_reads": during, **window.as_dict()}))
    on_loop = during.count("loop")
    assert on_loop == 0, (
        f"agent-store reads on the event loop during the automation run: {on_loop} (expected 0); "
        f"all reads: {during}\n{window.describe()}"
    )
    assert_responsive(window, max_latency_s=_MAX_PROBE_LATENCY_S, min_samples=_MIN_PROBE_CALLS)
