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
``/health`` back to back. Every probe call that overlaps the listings must answer
within the limit, and each listing must carry every file. On failure, a subprocess
health probe, pytest GC pauses and listing milestones help locate the stall.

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
from pathlib import Path

import httpx
import pytest
import yaml

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.loop_responsiveness import (
    ProbeWindow,
    ResponsivenessProbe,
    assert_responsive,
    out_of_process_probe,
    rest_probe,
)
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bind_session_runner, bundle_files, post_session_bundle

_REPO = Path(__file__).resolve().parents[2]
# Just under the runner's 10,000-entry listing cap, which leaves room for the
# few files the runner itself adds to the workspace.
_FILE_COUNT = 9_900
_LISTINGS = 3
# A healthy call answers in a few milliseconds during the listings. Parsing and
# rendering one 10,000-entry listing on the loop holds every call for well over
# 100 ms.
_MAX_PROBE_LATENCY_S = 0.05
_MIN_PROBE_CALLS = 5
# Probe calls 10 ms apart, so a stall shows at about its full length.
_PROBE_INTERVAL_S = 0.01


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
    try:
        with (
            server_runner(tmp_path / "stack", server_cwd=_REPO) as stack,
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
            gc_starts: dict[int, float] = {}
            gc_pauses: list[tuple[int, float, float]] = []

            def record_gc(phase: str, info: dict[str, int]) -> None:
                generation = info["generation"]
                now = time.monotonic()
                if phase == "start":
                    gc_starts[generation] = now
                elif generation in gc_starts:
                    start = gc_starts.pop(generation)
                    gc_pauses.append((generation, start, now - start))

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

            with (
                out_of_process_probe(
                    f"{stack.base_url}/health",
                    tmp_path / "health-subprocess.jsonl",
                    interval_s=_PROBE_INTERVAL_S,
                ) as independent_samples,
                rest_probe(stack.base_url, "/health") as health_call,
                ResponsivenessProbe(
                    health_call, interval_s=_PROBE_INTERVAL_S, name="health"
                ) as health,
            ):
                health.wait_for_samples(5)
                gc.callbacks.append(record_gc)
                try:
                    started, started_wall = ResponsivenessProbe.mark(), time.time()
                    with ThreadPoolExecutor(_LISTINGS) as pool:
                        responses = [
                            future.result()
                            for future in [
                                pool.submit(list_changes, index)
                                for index in range(1, _LISTINGS + 1)
                            ]
                        ]
                    ended, ended_wall = ResponsivenessProbe.mark(), time.time()
                finally:
                    gc.callbacks.remove(record_gc)
                window = health.window(
                    started, ended, label="GET /health while listing workspace changes"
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
    if problems:
        independent = ProbeWindow(
            "subprocess /health",
            started,
            ended,
            tuple(s for s in independent_samples if s.started <= ended and s.finished >= started),
        )
        diagnostics = ["Stall diagnostics (monotonic offsets from listing window start):"]
        for sample in window.samples:
            if sample.latency_s <= _MAX_PROBE_LATENCY_S:
                continue
            nearby = [
                s
                for s in independent.samples
                if s.started <= sample.finished + 0.05 and s.finished >= sample.started - 0.05
            ]
            worst = max(nearby, key=lambda s: s.latency_s, default=None)
            independent_latency = (
                f"{worst.latency_s * 1000:.1f} ms" + (f" ({worst.error})" if worst.error else "")
                if worst
                else "no samples"
            )
            collections = [
                f"gen{generation} +{start - started:.3f}s {duration * 1000:.1f} ms"
                for generation, start, duration in gc_pauses
                if duration >= 0.005
                and start <= sample.finished
                and start + duration >= sample.started
            ]
            milestones = [
                f"{event} +{at - started:.3f}s"
                for at, event in sorted(listing_events)
                if sample.started - 0.05 <= at <= sample.finished + 0.05
            ]
            diagnostics.append(
                f"  pytest +{sample.started - started:.3f}s {sample.latency_s * 1000:.1f} ms: "
                f"subprocess worst {independent_latency}; "
                f"GC: {', '.join(collections) or 'none >=5 ms'}; "
                f"listings: {', '.join(milestones) or 'none nearby'}"
            )
        diagnostics.append(
            f"  subprocess window: max {independent.max_s * 1000:.1f} ms, "
            f"p95 {independent.quantile(0.95) * 1000:.1f} ms "
            f"({len(independent.samples)} samples, {len(independent.errors)} errors)"
        )
        problems.append("\n".join(diagnostics))
    assert not problems, "\n\n".join(problems)
