"""E2E: listing a large set of workspace changes doesn't freeze the server.

The web Changes panel lists every changed and untracked file through
``GET /v1/sessions/{id}/resources/environments/{env}/changes``. The runner
answers with up to 10,000 entries, a few megabytes of JSON. If the server parses
that reply and renders it again for its own response, it holds the event loop
for the whole round trip, and every other request and socket message on the
server waits behind it.

The server and runner are real, and nothing is slowed. The workspace is a git
repository with 9,900 untracked build outputs, just under the runner's
10,000-entry listing cap. A few Changes panels list the changes at once while a probe GETs
``/health`` every 25 ms. The server must never keep its loop from running for
longer than the limit while it uses CPU itself, every probe call must answer
within a looser wall-clock limit, and each listing must carry every file. A CI
machine can pause the whole server for longer than the first limit; the server
uses almost no CPU then, which tells the pause apart from a regression. On
failure, correlate probe stages with server loop lag, GC pauses and listing
milestones.

Run:
    uv run --no-sync pytest \\
        tests/e2e/test_workspace_changes_keeps_server_responsive_e2e.py -v -s
"""

from __future__ import annotations

import gc
import json
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
import yaml

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.loop_responsiveness import (
    GC_BOOTSTRAP,
    GCRecorder,
    ProbeWindow,
    assert_responsive,
    out_of_process_probe,
)
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bind_session_runner, bundle_files, post_session_bundle

_REPO = Path(__file__).resolve().parents[2]
# Just under the runner's 10,000-entry listing cap, which leaves room for the
# few files the runner itself adds to the workspace.
_FILE_COUNT = 9_900
_LISTINGS = 3
# Server CPU time, on any thread, while the loop is late. Healthy is a few milliseconds.
# Parsing and rendering one 10,000-entry listing on the loop takes well over 100 ms.
_MAX_LOOP_HOLD_CPU_S = 0.05
# Catches a loop blocked without using CPU. Machine pauses have reached 0.15 s here.
_MAX_PROBE_LATENCY_S = 0.5
_MIN_PROBE_CALLS = 5

_SERVER_BOOTSTRAP = (
    GC_BOOTSTRAP
    + """
import asyncio
import json
import os
import uvicorn

main_loop = uvicorn.Server.main_loop


async def monitored_loop(server):
    loop = asyncio.get_running_loop()
    recorder = GCRecorder()
    lag = []
    loop_holds = []
    previous_thread_cpu = time.thread_time()
    previous_process_cpu = time.process_time()

    def tick(due):
        nonlocal timer, previous_thread_cpu, previous_process_cpu
        now = time.monotonic()
        thread_cpu = time.thread_time()
        process_cpu = time.process_time()
        if now - due >= 0.001:
            # High thread CPU means a busy loop; high process CPU alone points to other threads.
            # Low CPU in both suggests the process was descheduled.
            name = (
                f"loop lag thread-cpu {(thread_cpu - previous_thread_cpu) * 1000:.1f} ms "
                f"process-cpu {(process_cpu - previous_process_cpu) * 1000:.1f} ms"
            )
            lag.append((name, due, now))
            loop_holds.append((process_cpu - previous_process_cpu, due, now))
        previous_thread_cpu = thread_cpu
        previous_process_cpu = process_cpu
        timer = loop.call_later(0.005, tick, now + 0.005)

    timer = loop.call_soon(tick, time.monotonic())
    gc.callbacks.append(recorder)
    try:
        await main_loop(server)
    finally:
        timer.cancel()
        gc.callbacks.remove(recorder)
        with open(os.environ["E2E_SERVER_TIMINGS"], "w") as output:
            json.dump({"events": lag + recorder.pauses, "loop_holds": loop_holds}, output)


uvicorn.Server.main_loop = monitored_loop
from omnigent.cli import main
main()
"""
)


def _create_runner_session(client: httpx.Client, runner_id: str) -> str:
    """Create a session on the test's runner; return its id."""
    name = f"changes-loop-{uuid.uuid4().hex[:6]}"
    local = {"type": "caller_process", "sandbox": {"type": "none"}}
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
        "os_env": local,
    }
    created = post_session_bundle(
        client.post,
        "/v1/sessions",
        bundle_files({"config.yaml": yaml.safe_dump(config).encode()}),
        headers={"Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
    )
    created.raise_for_status()
    session_id = str(created.json()["session_id"])
    bind_session_runner(client.patch, "", session_id, runner_id)
    return session_id


def _untracked_build_outputs(workspace: Path, count: int) -> set[str]:
    """Start a git repository, then leave *count* untracked build outputs; return their paths."""
    subprocess.run(["git", "-C", str(workspace), "init", "-q"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(workspace),
            "-c",
            "user.email=e2e@example.com",
            "-c",
            "user.name=e2e",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "start",
        ],
        check=True,
    )
    paths = set()
    for i in range(count):
        relative = f"build/generated/module_{i // 100:03d}/artifact_{i:05d}.json"
        target = workspace / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f'{{"artifact": {i}}}\n')
        paths.add(relative)
    return paths


@pytest.mark.min_server_version("0.26.0")
def test_listing_a_large_set_of_workspace_changes_keeps_other_requests_fast(
    tmp_path: Path,
) -> None:
    # The runner's sockets live under TMPDIR; keep it short for the AF_UNIX path limit.
    runner_tmp = tempfile.mkdtemp(prefix="changes-loop-", dir="/tmp")
    server_timings = tmp_path / "server-timings.json"
    try:
        with (
            server_runner(
                tmp_path / "stack",
                server_cwd=_REPO,
                server_bootstrap=_SERVER_BOOTSTRAP,
                server_env={"E2E_SERVER_TIMINGS": str(server_timings)},
            ) as stack,
            httpx.Client(base_url=stack.base_url, trust_env=False, timeout=120.0) as client,
        ):
            expected = _untracked_build_outputs(stack.workspace, _FILE_COUNT)
            stack.start_runner(cwd=_REPO, env={"TMPDIR": runner_tmp})
            session_id = _create_runner_session(client, stack.runner_id)
            changes = f"/v1/sessions/{session_id}/resources/environments/default/changes"
            # Warm the runner's scan so the timed listings measure the relay.
            warm = client.get(changes)
            assert warm.status_code == 200, warm.text[:500]
            start_together = threading.Barrier(_LISTINGS)

            listing_events: list[tuple[float, str]] = []
            record_gc = GCRecorder()

            def list_changes(index: int) -> httpx.Response:
                with httpx.Client(base_url=stack.base_url, trust_env=False, timeout=120.0) as own:
                    start_together.wait()
                    listing_events.append((time.monotonic(), f"listing {index} start"))
                    request = own.build_request("GET", changes)
                    response = own.send(request, stream=True)
                    listing_events.append((time.monotonic(), f"listing {index} headers"))
                    try:
                        response.read()
                        listing_events.append((time.monotonic(), f"listing {index} body"))
                    finally:
                        response.close()
                    return response

            with out_of_process_probe(
                f"{stack.base_url}/health", tmp_path / "health-subprocess.jsonl"
            ) as independent_samples:
                gc.callbacks.append(record_gc)
                try:
                    started, started_wall = time.monotonic(), time.time()
                    with ThreadPoolExecutor(_LISTINGS) as pool:
                        responses = [
                            future.result()
                            for future in [
                                pool.submit(list_changes, index)
                                for index in range(1, _LISTINGS + 1)
                            ]
                        ]
                    ended, ended_wall = time.monotonic(), time.time()
                finally:
                    gc.callbacks.remove(record_gc)
            window = ProbeWindow(
                "subprocess GET /health while listing workspace changes",
                started,
                ended,
                tuple(
                    s for s in independent_samples if s.started <= ended and s.finished >= started
                ),
            )
    finally:
        shutil.rmtree(runner_tmp, ignore_errors=True)

    print(
        json.dumps(
            {
                "listings": _LISTINGS,
                "listing_bytes": [len(response.content) for response in responses],
                "took_s": round(ended_wall - started_wall, 3),
            }
            | window.as_dict()
        )
    )
    problems = []
    # Positive evidence: each listing is the whole change set, so the load was real.
    for i, response in enumerate(responses, start=1):
        if response.status_code != 200:
            problems.append(f"listing {i}: HTTP {response.status_code} {response.text[:300]}")
            continue
        body = response.json()
        listed = {entry["path"] for entry in body["data"]}
        if (body["object"], body["has_more"]) != ("list", False) or not expected <= listed:
            problems.append(
                f"listing {i}: {len(listed)} paths, {len(listed & expected)} of the "
                f"{len(expected)} untracked files; others: {sorted(listed - expected)[:5]}"
            )
    try:
        assert_responsive(window, max_latency_s=_MAX_PROBE_LATENCY_S, min_samples=_MIN_PROBE_CALLS)
    except AssertionError as stalled:
        problems.append(str(stalled))
    timings = json.loads(server_timings.read_text()) if server_timings.exists() else None
    if timings is None:
        problems.append("the server wrote no loop timings")
    else:
        hold_cpu_s = max(
            (cpu for cpu, due, now in timings["loop_holds"] if due <= ended and now >= started),
            default=0.0,
        )
        print(f"busiest loop hold: {hold_cpu_s * 1000:.1f} ms of server CPU")
        if hold_cpu_s > _MAX_LOOP_HOLD_CPU_S:
            problems.append(
                f"the server held its loop with {hold_cpu_s * 1000:.0f} ms of its own work "
                f"(limit {_MAX_LOOP_HOLD_CPU_S * 1000:.0f} ms)"
            )
    if problems:
        origin = datetime.fromtimestamp(started_wall, UTC).isoformat(timespec="microseconds")

        def offset(at: float | None) -> str:
            return "-" if at is None else f"{(at - started) * 1000:.3f}"

        diagnostics = [f"Stall diagnostics (ms from {origin})"]
        if window.samples:
            slow = max(window.samples, key=lambda sample: sample.latency_s)
            index = independent_samples.index(slow)
            diagnostics.append("  probe start sent headers body total CPU GC-count (* slowest)")
            for sample in independent_samples[max(0, index - 10) : index + 11]:
                cpu = "-" if sample.cpu_s is None else f"{sample.cpu_s * 1000:.3f}"
                diagnostics.append(
                    f"  {'*' if sample is slow else ' '} {offset(sample.started)} "
                    f"{offset(sample.sent)} {offset(sample.headers)} {offset(sample.body)} "
                    f"{sample.latency_s * 1000:.3f} {cpu} {len(sample.gc_pauses)}"
                )

            def overlaps(source: str, events: list[tuple[str, float, float]]) -> None:
                matches = [
                    f"  {source} {name} {offset(start)}..{offset(end)} "
                    f"({(end - start) * 1000:.3f} ms)"
                    for name, start, end in sorted(events, key=lambda event: event[1])
                    if start <= slow.finished and end >= slow.started
                ]
                diagnostics.extend(matches[:50] or [f"  {source} none overlapping slowest"])
                if len(matches) > 50:
                    diagnostics.append(f"  {source} {len(matches) - 50} more events")

            overlaps("probe", list(slow.gc_pauses))
            if timings is not None:
                overlaps("server (loop lag >=1 ms or GC)", timings["events"])

        diagnostics.extend(
            f"  pytest {name} {offset(start)}..{offset(end)}"
            for name, start, end in record_gc.pauses
            if end - start >= 0.005
        )
        diagnostics.extend(f"  {event} {offset(at)}" for at, event in sorted(listing_events))
        problems.append("\n".join(diagnostics[:160]))
    assert not problems, "\n\n".join(problems)
