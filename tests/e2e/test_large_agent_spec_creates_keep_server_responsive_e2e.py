"""E2E: a burst of session creates with large agent specs doesn't stall the server.

``POST /v1/sessions`` validates the uploaded agent bundle by parsing every
``config.yaml`` in it, the root agent's and each sub-agent's. The parse runs in
a worker thread, but PyYAML's pure-Python parser holds the GIL for the whole
parse, tens of milliseconds for a large prompt. With several creates at once,
the event loop waits behind those workers for the GIL, and every other request
and socket message on the server waits with it.

The server is real and nothing is slowed. The bundle is an agent with three
sub-agents, each with a prompt of about 200 KB. Eight clients create a session
from it at once while a separate process probes ``/health`` every 25 ms. Every
create must succeed, the server may use little CPU while its loop is late, and
every probe call must answer within a looser wall-clock limit. A busy CI machine
delays calls too, but the server uses little CPU then. Failures correlate probe
stages with server loop lag and GC pauses.

Run:
    uv run --no-sync pytest \\
        tests/e2e/test_large_agent_spec_creates_keep_server_responsive_e2e.py -v -s
"""

from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest
import yaml

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.loop_responsiveness import (
    SERVER_LOOP_TIMINGS_BOOTSTRAP,
    ProbeWindow,
    assert_responsive,
    format_stall_diagnostics,
    out_of_process_probe,
)
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bundle_files, post_session_bundle

_REPO = Path(__file__).resolve().parents[2]
_CREATES = 8
_SUB_AGENTS = 3
_PROMPT_BYTES = 200 * 1024
# Server CPU time, on any thread, while the loop is late, over the whole burst. Healthy is
# 0.1 to 0.2 s, also on a busy machine; the pure-Python parser takes 2.8 s.
_MAX_LOOP_LATE_CPU_S = 1.0
# Catches a loop blocked without using CPU. A busy machine has delayed calls by 0.36 s.
_MAX_PROBE_LATENCY_S = 1.0
_MIN_PROBE_CALLS = 5
_INTERNAL = {"Origin": OMNIGENT_INTERNAL_WS_ORIGIN}


def _agent_config(name: str) -> bytes:
    """A ``config.yaml`` whose prompt is about ``_PROMPT_BYTES`` of review guidance."""
    line = (
        "- Review each change for correctness, naming, tests and docs; cite the file and line.\n"
    )
    prompt = (line * (_PROMPT_BYTES // len(line) + 1))[:_PROMPT_BYTES]
    config = {
        "spec_version": 1,
        "name": name,
        "prompt": prompt,
        "executor": {
            "type": "omnigent",
            "model": name,
            "config": {"harness": "openai-agents"},
            "auth": {"type": "api_key", "api_key": "unused", "base_url": "http://127.0.0.1:9/v1"},
        },
    }
    return yaml.safe_dump(config, width=1000).encode()


def _large_bundle() -> bytes:
    """An agent with ``_SUB_AGENTS`` sub-agents, every spec with a large prompt."""
    files = {"config.yaml": _agent_config("large-reviewer")}
    for i in range(_SUB_AGENTS):
        files[f"agents/reviewer-{i}/config.yaml"] = _agent_config(f"reviewer-{i}")
    return bundle_files(files)


@pytest.mark.min_server_version("0.26.0")
def test_a_burst_of_large_spec_session_creates_keeps_other_requests_fast(
    tmp_path: Path,
) -> None:
    bundle = _large_bundle()
    server_timings = tmp_path / "server-timings.json"
    with (
        server_runner(
            tmp_path / "stack",
            server_cwd=_REPO,
            server_bootstrap=SERVER_LOOP_TIMINGS_BOOTSTRAP,
            server_env={"E2E_SERVER_TIMINGS": str(server_timings)},
        ) as stack,
        httpx.Client(base_url=stack.base_url, trust_env=False, timeout=120.0) as client,
    ):
        # One create first, so the burst measures parsing rather than first-use imports.
        warm = post_session_bundle(client.post, "/v1/sessions", bundle, headers=_INTERNAL)
        assert warm.status_code == 201, warm.text[:500]
        start_together = threading.Barrier(_CREATES)

        def create(_: int) -> httpx.Response:
            with httpx.Client(base_url=stack.base_url, trust_env=False, timeout=120.0) as own:
                start_together.wait()
                return post_session_bundle(own.post, "/v1/sessions", bundle, headers=_INTERNAL)

        with out_of_process_probe(
            f"{stack.base_url}/health", tmp_path / "health-subprocess.jsonl"
        ) as independent_samples:
            started, started_wall = time.monotonic(), time.time()
            with ThreadPoolExecutor(_CREATES) as pool:
                responses = list(pool.map(create, range(_CREATES)))
            ended, ended_wall = time.monotonic(), time.time()
        window = ProbeWindow(
            "subprocess GET /health while creating sessions from large specs",
            started,
            ended,
            tuple(s for s in independent_samples if s.started <= ended and s.finished >= started),
        )
        created = [
            str(response.json()["session_id"])
            for response in responses
            if response.status_code == 201
        ]
        # Positive evidence: each new session serves its agent, parsed from the bundle.
        agents = [client.get(f"/v1/sessions/{session_id}/agent") for session_id in created]

    print(
        json.dumps(
            {
                "creates": _CREATES,
                "bundle_bytes": len(bundle),
                "took_s": round(ended_wall - started_wall, 3),
            }
            | window.as_dict()
        )
    )
    problems = [
        f"create {i}: HTTP {response.status_code} {response.text[:300]}"
        for i, response in enumerate(responses, start=1)
        if response.status_code != 201
    ]
    if len(set(created)) != len(created):
        problems.append(f"creates returned duplicate session ids: {created}")
    problems += [
        f"session {session_id}: agent HTTP {agent.status_code} {agent.text[:300]}"
        for session_id, agent in zip(created, agents, strict=True)
        if agent.status_code != 200 or agent.json().get("name") != "large-reviewer"
    ]
    try:
        assert_responsive(window, max_latency_s=_MAX_PROBE_LATENCY_S, min_samples=_MIN_PROBE_CALLS)
    except AssertionError as stalled:
        problems.append(str(stalled))
    timings = json.loads(server_timings.read_text()) if server_timings.exists() else None
    if timings is None:
        problems.append("the server wrote no loop timings")
    else:
        late_cpu_s = sum(
            cpu for cpu, due, now in timings["loop_holds"] if due <= ended and now >= started
        )
        print(f"server CPU while its loop was late: {late_cpu_s * 1000:.0f} ms")
        if late_cpu_s > _MAX_LOOP_LATE_CPU_S:
            problems.append(
                f"the server used {late_cpu_s:.2f} s of CPU while its loop was late "
                f"(limit {_MAX_LOOP_LATE_CPU_S:.2f} s)"
            )
    if problems:
        problems.append(
            format_stall_diagnostics(
                window,
                independent_samples,
                started_wall=started_wall,
                server_events=timings["events"] if timings is not None else None,
            )
        )
    assert not problems, "\n\n".join(problems)
