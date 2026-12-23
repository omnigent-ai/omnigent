"""E2E: listing agents after a restart, with a slow artifact store, doesn't freeze the server.

``GET /v1/agents`` describes every agent from its spec, which it loads through the
agent cache. After a restart the cache is cold, so each load reads the agent's
bundle from the artifact store. If those reads run on the server's event loop, a
slow artifact store turns the first agent listing after every restart or deploy
into a stall of every request and socket message the server handles.

The server is real; the database is SQLite. A bootstrap fault makes the local
artifact store slow: once the test writes the delay file, every bundle read waits
that long, in whichever thread runs it, and records whether that thread was the
server's event loop. The test restarts the server and removes the extracted agent
bundles so the cache is cold, then lists the server's agents (the packaged
built-ins) while a probe GETs ``/health`` back to back. No bundle read may run on the loop, and
every probe call that overlaps the listing must answer within the limit.

Run:
    uv run --no-sync pytest \
        tests/e2e/test_agent_list_cold_cache_keeps_server_responsive_e2e.py -v -s
"""

from __future__ import annotations

import json
import shutil
import time
from pathlib import Path

import httpx

from tests._helpers.loop_responsiveness import ResponsivenessProbe, assert_responsive, rest_probe
from tests._helpers.server_runner import server_runner

_REPO = Path(__file__).resolve().parents[2]
# Installed before the CLI starts. Reading the delay file per call keeps setup
# fast: the delay applies only after the test writes the file.
_SLOW_ARTIFACT_READS_BOOTSTRAP = """
import os
import threading
import time

import uvicorn.server

from omnigent.stores.artifact_store.local import LocalArtifactStore

_DELAY_FILE = os.environ["E2E_ARTIFACT_READ_DELAY_FILE"]
_HITS_FILE = os.environ["E2E_ARTIFACT_READ_HITS_FILE"]
_loop_threads = set()
_get = LocalArtifactStore.get


def _slow_get(self, key, *args, **kwargs):
    try:
        with open(_DELAY_FILE) as delay:
            seconds = float(delay.read())
    except FileNotFoundError:
        seconds = 0.0
    if seconds:
        where = "loop" if threading.get_ident() in _loop_threads else "worker"
        with open(_HITS_FILE, "a") as hits:
            hits.write(f"{time.time()} {where}\\n")
        time.sleep(seconds)
    return _get(self, key, *args, **kwargs)


LocalArtifactStore.get = _slow_get

_serve = uvicorn.server.Server.serve


async def _serve_noting_loop_thread(self, *args, **kwargs):
    _loop_threads.add(threading.get_ident())
    return await _serve(self, *args, **kwargs)


uvicorn.server.Server.serve = _serve_noting_loop_thread

from omnigent.cli import main

main()
"""
_ARTIFACT_READ_DELAY_S = 0.3
# Packaged built-in agents the listing must describe from their specs.
_MIN_AGENTS = 3
# A healthy call answers in milliseconds while the listing loads specs; bundle
# reads on the loop hold every call for the sum of their delays.
_MAX_PROBE_LATENCY_S = 0.5
_MIN_PROBE_CALLS = 5


def _hits(path: Path) -> list[tuple[float, str]]:
    """The fault's record of each slowed bundle read: ``(wall time, loop|worker)``."""
    if not path.exists():
        return []
    rows = (line.split() for line in path.read_text().splitlines() if line.strip())
    return [(float(at), where) for at, where in rows]


def test_listing_agents_after_a_restart_with_a_slow_artifact_store_keeps_other_requests_fast(
    tmp_path: Path,
) -> None:
    delay_file = tmp_path / "artifact-read-delay-seconds"
    hits_file = tmp_path / "artifact-read-hits"
    with server_runner(
        tmp_path / "stack",
        server_bootstrap=_SLOW_ARTIFACT_READS_BOOTSTRAP,
        server_env={
            "E2E_ARTIFACT_READ_DELAY_FILE": str(delay_file),
            "E2E_ARTIFACT_READ_HITS_FILE": str(hits_file),
        },
        server_cwd=_REPO,
        health_timeout=300,
    ) as stack:
        # A restart empties the in-memory spec cache; removing the extracted bundles
        # makes the next load of each agent read its bundle from the artifact store.
        stack.restart_server()
        shutil.rmtree(stack.artifact_location / ".cache", ignore_errors=True)
        with (
            httpx.Client(base_url=stack.base_url, trust_env=False, timeout=120.0) as client,
            rest_probe(stack.base_url, "/health") as health_call,
            ResponsivenessProbe(health_call, name="health") as health,
        ):
            health.wait_for_samples(5)
            delay_file.write_text(str(_ARTIFACT_READ_DELAY_S))
            started, started_wall = ResponsivenessProbe.mark(), time.time()
            try:
                listed = client.get("/v1/agents", params={"limit": 100})
                ended, ended_wall = ResponsivenessProbe.mark(), time.time()
            finally:
                delay_file.unlink(missing_ok=True)
            window = health.window(started, ended, label="GET /health while listing agents")

    # Positive evidence: the agents came back described from their specs (the
    # harness comes from the spec), read through the slow artifact store during
    # the request.
    listed.raise_for_status()
    agents = listed.json()["data"]
    described = [agent["name"] for agent in agents if agent.get("harness")]
    assert len(described) >= _MIN_AGENTS, agents
    during = [where for at, where in _hits(hits_file) if started_wall <= at <= ended_wall]
    assert len(during) >= _MIN_AGENTS, f"expected >= {_MIN_AGENTS} slowed bundle reads: {during}"
    print(json.dumps({"bundle_reads": during, **window.as_dict()}))
    on_loop = during.count("loop")
    assert on_loop == 0, (
        f"artifact-store bundle reads on the event loop while listing agents: {on_loop} "
        f"(expected 0); all reads: {during}\n{window.describe()}"
    )
    assert_responsive(window, max_latency_s=_MAX_PROBE_LATENCY_S, min_samples=_MIN_PROBE_CALLS)
