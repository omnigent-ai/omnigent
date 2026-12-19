"""E2E: saving a large workspace file doesn't freeze the server compressing it for the runner.

The web editor saves a file with ``PUT /v1/sessions/{id}/resources/environments/
{env}/filesystem/{path}``, and the server forwards the whole file to the session's
runner as one tunnel message. Runners offer permessage-deflate when they dial the
tunnel, so the server used to compress that message inside ``send_text``, on its
event loop, at zlib's default level: about 30–40 ms per MB, 1.5–2 s for a 40 MB
file, while every other request and socket message on the server waited.

The server and runner are real, connected over the real tunnel with the
runner's default compression offer, and nothing is slowed or patched. The test
saves a 40 MiB source file (this repo's own Python) three times, each a
different revision, while a probe GETs ``/health`` back to back. Every probe call
overlapping the saves must answer within the limit, and each save must land on
the runner's disk byte for byte.

The server's main thread (its event loop) is also metered from ``/proc`` across
the saves, net of its idle rate. That budget is per MiB saved; CPU time depends on
the machine, so it is asserted only with ``OMNIGENT_CPU_BUDGETS=1``:

    OMNIGENT_CPU_BUDGETS=1 uv run --no-sync pytest \\
        tests/e2e/test_large_tunnel_messages_keep_server_responsive_e2e.py -v -s
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import time
import uuid
from pathlib import Path

import httpx
import pytest
import yaml

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.cpu_budget import cpu_budgets_enabled, main_thread_cpu_s
from tests._helpers.loop_responsiveness import (
    ResponsivenessProbe,
    assert_responsive,
    rest_probe,
)
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bind_session_runner, bundle_files, post_session_bundle

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="reads /proc for server CPU accounting"
)

_REPO = Path(__file__).resolve().parents[2]
_FILE_BYTES = 40 * 1024 * 1024
_SAVES = 3
# Each save still parses and re-encodes the file's JSON on the loop (a few hundred ms
# at this size); compressing its tunnel message there added 1.5–2 s more.
_MAX_PROBE_LATENCY_S = 1.0
_MIN_PROBE_CALLS = 5
# Event-loop CPU per MiB saved. Forwarding a save costs the loop about 15 ms per MiB
# of JSON work; compressing the tunnel message at zlib's default level added 35–45.
_LOOP_CPU_BUDGET_MS_PER_MIB = 30.0
_IDLE_SAMPLE_S = 2.0


def _source_text(size: int, revision: int) -> str:
    """*size* bytes of this repo's Python source as ASCII, distinct per *revision*."""
    parts: list[str] = []
    total = 0
    while total < size:
        for path in sorted((_REPO / "omnigent").rglob("*.py")):
            source = path.read_text(errors="replace").encode("ascii", "ignore").decode()
            text = f"# revision {revision}: {path.name}\n{source}"
            parts.append(text)
            total += len(text)
            if total >= size:
                break
    return "".join(parts)[:size]


def _create_runner_session(client: httpx.Client, runner_id: str) -> str:
    """Create a session on the test's runner; return its id."""
    name = f"tunnel-deflate-{uuid.uuid4().hex[:6]}"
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
        "os_env": {"type": "caller_process", "sandbox": {"type": "none"}},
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


@pytest.mark.min_server_version("0.26.0")
def test_saving_large_files_keeps_other_requests_fast(tmp_path: Path) -> None:
    revisions = [_source_text(_FILE_BYTES, revision) for revision in range(_SAVES)]
    # The runner's sockets live under TMPDIR; keep it short for the AF_UNIX path limit.
    runner_tmp = tempfile.mkdtemp(prefix="tunnel-deflate-", dir="/tmp")
    try:
        with (
            server_runner(tmp_path / "stack", server_cwd=_REPO) as stack,
            httpx.Client(base_url=stack.base_url, trust_env=False, timeout=300.0) as client,
        ):
            stack.start_runner(cwd=_REPO, env={"TMPDIR": runner_tmp})
            session_id = _create_runner_session(client, stack.runner_id)
            url = f"/v1/sessions/{session_id}/resources/environments/default/filesystem/big.py"
            # A small save first, so the measured saves run on a warm path.
            warm_up = client.put(url, json={"content": "# warm-up\n", "encoding": "utf-8"})
            warm_up.raise_for_status()
            assert stack.server is not None
            pid = stack.server.pid
            idle_cpu, idle_started = main_thread_cpu_s(pid), time.monotonic()
            time.sleep(_IDLE_SAMPLE_S)
            idle_rate = (main_thread_cpu_s(pid) - idle_cpu) / (time.monotonic() - idle_started)

            responses: list[httpx.Response] = []
            on_disk: list[bool] = []
            with (
                rest_probe(stack.base_url, "/health") as health_call,
                ResponsivenessProbe(health_call, name="health") as health,
            ):
                health.wait_for_samples(5)
                started, cpu, wall_started = (
                    ResponsivenessProbe.mark(),
                    main_thread_cpu_s(pid),
                    time.monotonic(),
                )
                for text in revisions:
                    responses.append(client.put(url, json={"content": text, "encoding": "utf-8"}))
                    on_disk.append((stack.workspace / "big.py").read_text() == text)
                ended = ResponsivenessProbe.mark()
                wall = time.monotonic() - wall_started
                loop_cpu_s = main_thread_cpu_s(pid) - cpu - idle_rate * wall
                window = health.window(started, ended, label="GET /health during the saves")
    finally:
        shutil.rmtree(runner_tmp, ignore_errors=True)

    mib = _SAVES * _FILE_BYTES / (1024 * 1024)
    loop_ms_per_mib = loop_cpu_s * 1000 / mib
    print(
        json.dumps(
            {
                "saves": _SAVES,
                "file_mib": _FILE_BYTES / (1024 * 1024),
                "took_s": round(wall, 3),
                "loop_cpu_s": round(loop_cpu_s, 3),
                "loop_ms_per_mib": round(loop_ms_per_mib, 2),
            }
            | window.as_dict()
        )
    )
    # Positive evidence: every save succeeded and its exact bytes reached the runner.
    for revision, (response, landed) in enumerate(zip(responses, on_disk, strict=True)):
        assert response.status_code == 200, (
            f"save {revision}: HTTP {response.status_code} {response.text[:300]}"
        )
        assert response.json()["bytes_written"] == _FILE_BYTES, f"save {revision}: short write"
        assert landed, f"save {revision}: the runner's file doesn't match what was saved"
    assert_responsive(window, max_latency_s=_MAX_PROBE_LATENCY_S, min_samples=_MIN_PROBE_CALLS)
    if cpu_budgets_enabled():
        assert loop_ms_per_mib <= _LOOP_CPU_BUDGET_MS_PER_MIB, (
            f"the event loop spent {loop_ms_per_mib:.1f} ms per MiB saved "
            f"(budget {_LOOP_CPU_BUDGET_MS_PER_MIB}); {loop_cpu_s:.2f} s over {mib:.0f} MiB"
        )
