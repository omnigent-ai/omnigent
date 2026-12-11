"""E2E: replacing a session's agent bundle with a slow disk doesn't freeze the server.

``PUT /v1/sessions/{id}/agent`` stores a new bundle for the session's agent and
swaps the agent cache over to it: the cache extracts the new bundle, moves the
old extracted directory aside and deletes it. If that swap runs on the server's
event loop, a big bundle or a slow disk stalls every other request and socket
message for as long as the extraction and deletion take.

The server is real; the database is SQLite. A bootstrap fault makes the disk
slow: while the test's delay file exists, every ``shutil.rmtree`` of a directory
under the agent cache waits that long, in whichever thread runs it, and records
whether that thread was the server's event loop. The test creates a session from
a bundle, then replaces the session's agent with a new bundle while a probe GETs
``/health`` back to back. No cache deletion may run on the loop, every overlapping
probe call must answer within the limit, and the session must then serve the new
agent.

Run:
    uv run --no-sync pytest \
        tests/e2e/test_session_agent_replace_keeps_server_responsive_e2e.py -v -s
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import httpx
import yaml

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.loop_responsiveness import ResponsivenessProbe, assert_responsive, rest_probe
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bundle_files, post_session_bundle

_REPO = Path(__file__).resolve().parents[2]
# Installed before the CLI starts. Reading the delay file per call keeps setup
# fast: the delay applies only after the test writes the file.
_SLOW_CACHE_DELETE_BOOTSTRAP = """
import os
import shutil
import threading
import time

import uvicorn.server

_DELAY_FILE = os.environ["E2E_CACHE_DELETE_DELAY_FILE"]
_HITS_FILE = os.environ["E2E_CACHE_DELETE_HITS_FILE"]
_loop_threads = set()
_rmtree = shutil.rmtree


def _slow_cache_rmtree(path, *args, **kwargs):
    try:
        with open(_DELAY_FILE) as delay:
            seconds = float(delay.read())
    except FileNotFoundError:
        seconds = 0.0
    if seconds and os.sep + ".cache" + os.sep in os.fspath(path):
        where = "loop" if threading.get_ident() in _loop_threads else "worker"
        with open(_HITS_FILE, "a") as hits:
            hits.write(f"{time.time()} {where}\\n")
        time.sleep(seconds)
    return _rmtree(path, *args, **kwargs)


shutil.rmtree = _slow_cache_rmtree

_serve = uvicorn.server.Server.serve


async def _serve_noting_loop_thread(self, *args, **kwargs):
    _loop_threads.add(threading.get_ident())
    return await _serve(self, *args, **kwargs)


uvicorn.server.Server.serve = _serve_noting_loop_thread

from omnigent.cli import main

main()
"""
_CACHE_DELETE_DELAY_S = 1.5
# A healthy call answers in milliseconds meanwhile; a cache deletion on the loop
# holds every call for the whole delay.
_MAX_PROBE_LATENCY_S = 0.5
_MIN_PROBE_CALLS = 5
_INTERNAL = {"Origin": OMNIGENT_INTERNAL_WS_ORIGIN}


def _bundle(description: str) -> bytes:
    """A small agent bundle whose description names its version."""
    config = {
        "spec_version": 1,
        "name": "replaced-agent",
        "description": description,
        "prompt": "Answer the user.",
        "executor": {
            "type": "omnigent",
            "model": "replaced-agent",
            "config": {"harness": "openai-agents"},
            "auth": {"type": "api_key", "api_key": "unused", "base_url": "http://127.0.0.1:9/v1"},
        },
    }
    files = {"config.yaml": yaml.safe_dump(config).encode()}
    files.update({f"notes/n{i:02d}.md": f"{description} note {i}\n".encode() for i in range(20)})
    return bundle_files(files)


def _hits(path: Path) -> list[tuple[float, str]]:
    """The fault's record of each slowed cache deletion: ``(wall time, loop|worker)``."""
    if not path.exists():
        return []
    rows = (line.split() for line in path.read_text().splitlines() if line.strip())
    return [(float(at), where) for at, where in rows]


def test_replacing_a_session_agent_with_a_slow_disk_keeps_other_requests_fast(
    tmp_path: Path,
) -> None:
    delay_file = tmp_path / "cache-delete-delay-seconds"
    hits_file = tmp_path / "cache-delete-hits"
    with (
        server_runner(
            tmp_path / "stack",
            server_bootstrap=_SLOW_CACHE_DELETE_BOOTSTRAP,
            server_env={
                "E2E_CACHE_DELETE_DELAY_FILE": str(delay_file),
                "E2E_CACHE_DELETE_HITS_FILE": str(hits_file),
            },
            server_cwd=_REPO,
            health_timeout=300,
        ) as stack,
        httpx.Client(base_url=stack.base_url, trust_env=False, timeout=120.0) as client,
    ):
        created = post_session_bundle(
            client.post, "/v1/sessions", _bundle("before"), headers=_INTERNAL
        )
        created.raise_for_status()
        session_id = created.json()["session_id"]
        # Reading the agent extracts its bundle into the cache, so the swap has an
        # old directory to move aside and delete.
        agent = client.get(f"/v1/sessions/{session_id}/agent")
        agent.raise_for_status()
        assert agent.json()["description"] == "before", agent.text
        with (
            rest_probe(stack.base_url, "/health") as health_call,
            ResponsivenessProbe(health_call, name="health") as health,
        ):
            health.wait_for_samples(5)
            delay_file.write_text(str(_CACHE_DELETE_DELAY_S))
            started, started_wall = ResponsivenessProbe.mark(), time.time()
            try:
                replaced = client.put(
                    f"/v1/sessions/{session_id}/agent",
                    files={"bundle": ("agent.tar.gz", _bundle("after"), "application/gzip")},
                    headers=_INTERNAL,
                )
                ended, ended_wall = ResponsivenessProbe.mark(), time.time()
            finally:
                delay_file.unlink(missing_ok=True)
            window = health.window(
                started, ended, label="GET /health while replacing the session's agent"
            )
        served = client.get(f"/v1/sessions/{session_id}/agent")

    # Positive evidence: the replace succeeded, the session now serves the new
    # bundle, and the swap deleted cache directories through the slow fault.
    replaced.raise_for_status()
    assert replaced.json()["description"] == "after", replaced.text
    served.raise_for_status()
    assert served.json()["description"] == "after", served.text
    during = [where for at, where in _hits(hits_file) if started_wall <= at <= ended_wall]
    assert during, "no agent-cache deletion reached the slow fault during the replace"
    print(json.dumps(window.as_dict()))
    print(json.dumps({"cache_deletes": during}))
    on_loop = during.count("loop")
    assert on_loop == 0, (
        f"agent-cache deletions on the event loop while replacing the session's agent: "
        f"{on_loop} (expected 0); all: {during}\n{window.describe()}"
    )
    assert_responsive(window, max_latency_s=_MAX_PROBE_LATENCY_S, min_samples=_MIN_PROBE_CALLS)
