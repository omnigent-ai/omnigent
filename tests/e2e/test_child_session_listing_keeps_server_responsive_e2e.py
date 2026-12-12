"""E2E: listing a thousand sub-agent sessions doesn't hold the event loop.

The web sub-agent panel and a runner recovering its children list a parent's
child sessions through ``GET /v1/sessions/{id}/child_sessions``, up to 1,000
per page. Building a summary for every child and encoding the page with
FastAPI's ``jsonable_encoder`` ran on the event loop, so each listing held the
loop for tens of milliseconds while every other request and socket message on
the server waited.

The server is real and nothing is slowed. A parent session gets 1,000 child
sessions through the real create API, then lists them five times in a row. A
server bootstrap reports the event-loop thread's CPU time. Every listing must
carry every child, and in the CPU lane (``OMNIGENT_CPU_BUDGETS=1``) the
listings must cost the loop less than the budget on average.

Run:
    uv run --no-sync pytest \\
        tests/e2e/test_child_session_listing_keeps_server_responsive_e2e.py -v -s
"""

from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest
import yaml

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.cpu_budget import cpu_budgets_enabled
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bundle_files, post_session_bundle

_REPO = Path(__file__).resolve().parents[2]
# Installed before the CLI starts: notes the event-loop thread and reports its CPU
# time, and the whole process's, to a file every 50 ms.
_LOOP_CPU_BOOTSTRAP = """
import json
import os
import threading
import time

import uvicorn.server

_STATS_FILE = os.environ["E2E_LOOP_CPU_FILE"]
_loop = []
_serve = uvicorn.server.Server.serve


async def _serve_noting_loop_thread(self, *args, **kwargs):
    _loop.append(threading.get_ident())
    return await _serve(self, *args, **kwargs)


uvicorn.server.Server.serve = _serve_noting_loop_thread


def _report():
    while True:
        if _loop:
            # A per-thread CPU clock isn't available on every platform (e.g. macOS).
            getcpuclockid = getattr(time, "pthread_getcpuclockid", None)
            loop_cpu_s = time.clock_gettime(getcpuclockid(_loop[0])) if getcpuclockid else None
            stats = {"loop_cpu_s": loop_cpu_s, "process_cpu_s": time.process_time()}
            with open(_STATS_FILE + ".tmp", "w") as out:
                out.write(json.dumps(stats))
            os.replace(_STATS_FILE + ".tmp", _STATS_FILE)
        time.sleep(0.05)


threading.Thread(target=_report, daemon=True).start()

from omnigent.cli import main

main()
"""
_CHILDREN = 1_000
_LISTINGS = 5
# The loop's CPU for one 1,000-child listing, averaged over the listings.
# Building the summaries and encoding the page on the loop took 38-54 ms.
_MAX_LOOP_CPU_PER_LISTING_S = 0.025
_INTERNAL = {"Origin": OMNIGENT_INTERNAL_WS_ORIGIN}


def _cpu_stats(path: Path) -> tuple[float | None, float]:
    """The server's loop-thread and process CPU seconds, read after the reporter's next write."""
    time.sleep(0.15)
    stats = json.loads(path.read_text())
    return stats["loop_cpu_s"], stats["process_cpu_s"]


def _bundle() -> bytes:
    """A minimal agent bundle for the parent and its children."""
    config = {
        "spec_version": 1,
        "name": "orchestrator",
        "prompt": "Delegate the work to workers.",
        "executor": {
            "type": "omnigent",
            "model": "orchestrator",
            "config": {"harness": "openai-agents"},
            "auth": {"type": "api_key", "api_key": "unused", "base_url": "http://127.0.0.1:9/v1"},
        },
    }
    return bundle_files({"config.yaml": yaml.safe_dump(config).encode()})


@pytest.mark.min_server_version("0.26.0")
def test_listing_a_thousand_child_sessions_costs_the_loop_little(tmp_path: Path) -> None:
    bundle = _bundle()
    stats_file = tmp_path / "loop-cpu.json"
    with (
        server_runner(
            tmp_path / "stack",
            server_bootstrap=_LOOP_CPU_BOOTSTRAP,
            server_env={"E2E_LOOP_CPU_FILE": str(stats_file)},
            server_cwd=_REPO,
        ) as stack,
        httpx.Client(base_url=stack.base_url, trust_env=False, timeout=120.0) as client,
    ):
        parent = post_session_bundle(client.post, "/v1/sessions", bundle, headers=_INTERNAL)
        assert parent.status_code == 201, parent.text[:500]
        parent_id = str(parent.json()["session_id"])
        listing = f"/v1/sessions/{parent_id}/child_sessions"

        def create_child(i: int) -> int:
            with httpx.Client(base_url=stack.base_url, trust_env=False, timeout=120.0) as own:
                metadata = {"parent_session_id": parent_id, "title": f"worker:w-{i:04d}"}
                return post_session_bundle(
                    own.post, "/v1/sessions", bundle, metadata=metadata, headers=_INTERNAL
                ).status_code

        with ThreadPoolExecutor(8) as pool:
            created = list(pool.map(create_child, range(_CHILDREN)))
        assert created.count(201) == _CHILDREN, f"children created: {created.count(201)}"
        # One listing first, so the timed ones measure the listing, not first use.
        warm = client.get(listing, params={"limit": _CHILDREN})
        assert warm.status_code == 200, warm.text[:500]
        loop_before, process_before = _cpu_stats(stats_file)
        started = time.monotonic()
        responses = [client.get(listing, params={"limit": _CHILDREN}) for _ in range(_LISTINGS)]
        took_s = time.monotonic() - started
        loop_after, process_after = _cpu_stats(stats_file)

    if loop_before is None or loop_after is None:
        pytest.skip("no per-thread CPU clock on this platform")
    loop_cpu_s = (loop_after - loop_before) / _LISTINGS
    process_cpu_s = (process_after - process_before) / _LISTINGS
    print(
        json.dumps(
            {
                "listings": _LISTINGS,
                "listing_bytes": len(responses[0].content),
                "took_s": round(took_s, 3),
                "loop_cpu_ms_per_listing": round(loop_cpu_s * 1000, 1),
                "process_cpu_ms_per_listing": round(process_cpu_s * 1000, 1),
            }
        )
    )
    expected = {f"worker:w-{i:04d}" for i in range(_CHILDREN)}
    problems = []
    # Positive evidence: each listing is the whole set of children.
    for i, response in enumerate(responses, start=1):
        if response.status_code != 200:
            problems.append(f"listing {i}: HTTP {response.status_code} {response.text[:300]}")
            continue
        titles = {row["title"] for row in response.json()["data"]}
        if titles != expected:
            problems.append(f"listing {i}: {len(titles & expected)} of {_CHILDREN} children")
    # A CPU budget is calibrated per machine, so it runs in the CPU lane only.
    if cpu_budgets_enabled() and loop_cpu_s > _MAX_LOOP_CPU_PER_LISTING_S:
        problems.append(
            f"each listing cost the event loop {loop_cpu_s * 1000:.1f} ms of CPU on average "
            f"(budget {_MAX_LOOP_CPU_PER_LISTING_S * 1000:.0f} ms)"
        )
    assert not problems, "\n\n".join(problems)
