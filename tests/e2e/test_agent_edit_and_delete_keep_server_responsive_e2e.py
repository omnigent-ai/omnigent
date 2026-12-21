"""E2E: editing or deleting a user agent while the disk is slow doesn't freeze the server.

Editing an agent's configuration (``PATCH /v1/agents/{id}``) and deleting it
(``DELETE /v1/agents/{id}``) evict the agent from the agent cache, which deletes
the agent's extracted bundle from disk. If that deletion runs on the server's
event loop, a slow disk, or a big bundle, turns each edit or delete into a stall
of every request and socket message the server handles.

The server is real; the database is SQLite. A bootstrap fault makes deleting the
agent cache slow: once the test writes the delay file, every ``shutil.rmtree`` of
a directory under the agent cache waits that long, in whichever thread runs it,
and records whether that thread was the server's event loop. Nothing else is
slowed. The test installs a user agent, then edits and deletes it while a probe
GETs ``/health`` back to back. The cache deletion must not run on the loop, and
every probe call that overlaps each request must answer within the limit.

Run:
    uv run --no-sync pytest \
        tests/e2e/test_agent_edit_and_delete_keep_server_responsive_e2e.py -v -s
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from pathlib import Path

import httpx
import yaml

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.live_server import isolated_local_server
from tests._helpers.loop_responsiveness import (
    ProbeWindow,
    ResponsivenessProbe,
    assert_responsive,
    rest_probe,
)
from tests._helpers.session import bundle_files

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
_CACHE_DELETE_DELAY_S = 2.0
# A healthy call answers in milliseconds meanwhile; a cache deletion on the loop
# holds every call for the whole delay.
_MAX_PROBE_LATENCY_S = 0.5
_MIN_PROBE_CALLS = 5
_INTERNAL = {"Origin": OMNIGENT_INTERNAL_WS_ORIGIN}


def _hits(path: Path) -> list[tuple[float, str]]:
    """The fault's record of each slowed cache deletion: ``(wall time, loop|worker)``."""
    if not path.exists():
        return []
    rows = (line.split() for line in path.read_text().splitlines() if line.strip())
    return [(float(at), where) for at, where in rows]


def _install_agent(client: httpx.Client) -> str:
    """Install a user agent from a small bundle; return its id. Install extracts it."""
    config = {
        "spec_version": 1,
        "name": "slow-disk-agent",
        "description": "before",
        "prompt": "Answer the user.",
        "executor": {
            "type": "omnigent",
            "model": "slow-disk-agent",
            "config": {"harness": "openai-agents"},
            "auth": {"type": "api_key", "api_key": "unused", "base_url": "http://127.0.0.1:9/v1"},
        },
    }
    files = {"config.yaml": yaml.safe_dump(config).encode()}
    files.update({f"notes/n{i:02d}.md": f"note {i}\n".encode() for i in range(20)})
    installed = client.post(
        "/v1/agents",
        files={"bundle": ("agent.tar.gz", bundle_files(files), "application/gzip")},
        headers=_INTERNAL,
    )
    installed.raise_for_status()
    return str(installed.json()["id"])


def _while_cache_deletes_are_slow(
    health: ResponsivenessProbe,
    delay_file: Path,
    label: str,
    request: Callable[[], httpx.Response],
) -> tuple[httpx.Response, ProbeWindow, float, float]:
    delay_file.write_text(str(_CACHE_DELETE_DELAY_S))
    started, started_wall = ResponsivenessProbe.mark(), time.time()
    try:
        response = request()
        ended, ended_wall = ResponsivenessProbe.mark(), time.time()
    finally:
        delay_file.unlink(missing_ok=True)
    return response, health.window(started, ended, label=label), started_wall, ended_wall


def test_editing_and_deleting_an_agent_with_a_slow_disk_keeps_other_requests_fast(
    tmp_path: Path,
) -> None:
    delay_file = tmp_path / "cache-delete-delay-seconds"
    hits_file = tmp_path / "cache-delete-hits"
    with (
        isolated_local_server(
            tmp_path / "server",
            bootstrap=_SLOW_CACHE_DELETE_BOOTSTRAP,
            env={
                "E2E_CACHE_DELETE_DELAY_FILE": str(delay_file),
                "E2E_CACHE_DELETE_HITS_FILE": str(hits_file),
            },
            cwd=_REPO,
        ) as base_url,
        httpx.Client(base_url=base_url, trust_env=False, timeout=120.0) as client,
    ):
        agent_id = _install_agent(client)
        with (
            rest_probe(base_url, "/health") as health_call,
            ResponsivenessProbe(health_call, name="health") as health,
        ):
            health.wait_for_samples(5)
            edit = _while_cache_deletes_are_slow(
                health,
                delay_file,
                "GET /health while editing the agent",
                lambda: client.patch(
                    f"/v1/agents/{agent_id}", json={"description": "after"}, headers=_INTERNAL
                ),
            )
            # Reload the edited agent so its bundle is extracted again for the delete.
            client.get(f"/v1/agents/{agent_id}").raise_for_status()
            health.wait_for_samples(5)
            delete = _while_cache_deletes_are_slow(
                health,
                delay_file,
                "GET /health while deleting the agent",
                lambda: client.delete(
                    f"/v1/agents/{agent_id}", params={"force": "true"}, headers=_INTERNAL
                ),
            )
            gone = client.get(f"/v1/agents/{agent_id}")

    hits = _hits(hits_file)
    failures = []
    for name, (response, window, started_wall, ended_wall) in (("edit", edit), ("delete", delete)):
        # Positive evidence: the request succeeded and deleted the cache through the
        # slow fault during the request.
        response.raise_for_status()
        during = [where for at, where in hits if started_wall <= at <= ended_wall]
        assert during, f"{name}: no agent-cache deletion reached the slow fault"
        print(json.dumps({"request": name, "cache_deletes": during, **window.as_dict()}))
        on_loop = during.count("loop")
        if on_loop:
            failures.append(
                f"{name}: agent-cache deletions on the event loop: {on_loop} (expected 0); "
                f"all: {during}\n{window.describe()}"
            )
            continue
        try:
            assert_responsive(
                window, max_latency_s=_MAX_PROBE_LATENCY_S, min_samples=_MIN_PROBE_CALLS
            )
        except AssertionError as exc:
            failures.append(f"{name}: {exc}")
    assert edit[0].json()["description"] == "after", edit[0].text
    assert gone.status_code == 404, gone.text
    assert not failures, "\n".join(failures)
