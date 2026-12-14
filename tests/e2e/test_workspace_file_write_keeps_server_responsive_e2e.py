"""E2E: saving a large workspace file doesn't freeze the server.

The Files view saves a workspace file with
``PUT /v1/sessions/{id}/resources/environments/{env}/filesystem/{path}`` and a
JSON body that carries the whole file. The server forwards it to the session's
runner over the runner tunnel. Parsing the body, encoding it again for the runner,
wrapping it in the tunnel's JSON frame and compressing that one WebSocket message
each hold the GIL for the whole file, so they stall every other request and socket
message on the server for as long as they take.

The server and runner are real, and the file is about 15 MiB of this repo's own
source. Once the test writes the delay file, a bootstrap stretches those steps
the way they really behave: each JSON parse or encode of a body over 1 MiB holds
the GIL a second longer, and each WebSocket message the server sends holds it
40 ms per MiB, as compressing it does. A probe GETs ``/health`` back to back
during the save. Every probe call overlapping the save must answer within the
limit, and the file must arrive intact.

With ``OMNIGENT_CPU_BUDGETS=1`` it first saves the file without the fault and
no probe running, and bounds the longest the event loop went without running
anything else.

Run:
    uv run --no-sync pytest \\
        tests/e2e/test_workspace_file_write_keeps_server_responsive_e2e.py -v -s
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
import uuid
from pathlib import Path

import httpx
import pytest
import yaml

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.cpu_budget import cpu_budgets_enabled
from tests._helpers.loop_responsiveness import (
    ResponsivenessProbe,
    assert_responsive,
    rest_probe,
)
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bind_session_runner, bundle_files, post_session_bundle

_REPO = Path(__file__).resolve().parents[2]
# Installed before the CLI starts. The delays apply only while the test has
# written the delay file.
_SLOW_LARGE_BODIES_BOOTSTRAP = """
import asyncio
import ctypes
import json
import os
import threading
import time

import httpx._content
import uvicorn.server
from starlette.websockets import WebSocket

_DELAY_FILE = os.environ["E2E_LARGE_BODY_DELAY_FILE"]
_HITS_FILE = os.environ["E2E_LARGE_BODY_HITS_FILE"]
_LOOP_CPU_FILE = os.environ["E2E_LOOP_CPU_FILE"]
_BLOCKS_FILE = os.environ["E2E_LOOP_BLOCKS_FILE"]
_LARGE = 1024 * 1024
_SEND_S_PER_MIB = 0.04
_loop_threads = []
# Called through PyDLL, usleep keeps the GIL, as C json and zlib's caller do here.
_sleep_holding_gil = ctypes.PyDLL(None).usleep


def _delay(step):
    try:
        with open(_DELAY_FILE) as delay:
            seconds = float(delay.read())
    except FileNotFoundError:
        return None
    where = "loop" if threading.get_ident() in _loop_threads else "worker"
    with open(_HITS_FILE, "a") as hits:
        hits.write(f"{time.time()} {step} {where}\\n")
    return seconds


def _hold(seconds):
    if seconds:
        _sleep_holding_gil(int(seconds * 1_000_000))


_loads = json.loads


def _slow_loads(text, *args, **kwargs):
    value = _loads(text, *args, **kwargs)
    if len(text) >= _LARGE:
        _hold(_delay("json_parse"))
    return value


_dumps = json.dumps


def _slow_dumps(value, *args, **kwargs):
    text = _dumps(value, *args, **kwargs)
    if len(text) >= _LARGE:
        _hold(_delay("json_encode"))
    return text


json.loads = _slow_loads
json.dumps = _slow_dumps
# httpx binds its own name for json.dumps when it loads.
httpx._content.json_dumps = _slow_dumps

_send_text = WebSocket.send_text
_send_bytes = WebSocket.send_bytes


def _slow_send(data):
    if len(data) >= 64 * 1024 and _delay("ws_send"):
        _hold(len(data) / _LARGE * _SEND_S_PER_MIB)


async def _slow_send_text(self, data):
    _slow_send(data)
    await _send_text(self, data)


async def _slow_send_bytes(self, data):
    _slow_send(data)
    await _send_bytes(self, data)


WebSocket.send_text = _slow_send_text
WebSocket.send_bytes = _slow_send_bytes

_serve = uvicorn.server.Server.serve


async def _watch_loop():
    # Record each time the loop ran something else for over 20 ms in one go.
    loop = asyncio.get_running_loop()
    while True:
        before = loop.time()
        await asyncio.sleep(0.002)
        late = loop.time() - before - 0.002
        if late > 0.02:
            with open(_BLOCKS_FILE, "a") as blocks:
                blocks.write(f"{time.time()} {late}\\n")


async def _serve_noting_loop_thread(self, *args, **kwargs):
    _loop_threads.append(threading.get_ident())
    watcher = asyncio.get_running_loop().create_task(_watch_loop())
    try:
        return await _serve(self, *args, **kwargs)
    finally:
        watcher.cancel()


uvicorn.server.Server.serve = _serve_noting_loop_thread


# A per-thread CPU clock isn't available on every platform (e.g. macOS); without
# one the test skips its unslowed CPU measurement.
_getcpuclockid = getattr(time, "pthread_getcpuclockid", None)


def _report_loop_cpu():
    while True:
        if _loop_threads:
            clock = _getcpuclockid(_loop_threads[0])
            stats = {"loop_cpu_s": time.clock_gettime(clock), "at": time.time()}
            with open(_LOOP_CPU_FILE + ".tmp", "w") as out:
                out.write(_dumps(stats))
            os.replace(_LOOP_CPU_FILE + ".tmp", _LOOP_CPU_FILE)
        time.sleep(0.02)


if _getcpuclockid is not None:
    threading.Thread(target=_report_loop_cpu, daemon=True).start()

from omnigent.cli import main

main()
"""
_STEP_DELAY_S = 1.0
# A healthy call answers in tens of milliseconds during the save; one slowed
# JSON step, or one large message sent at once, holds every call far longer.
_MAX_PROBE_LATENCY_S = 0.5
_MIN_PROBE_CALLS = 5
_FILE_BYTES = 15 * 1024 * 1024
# The longest the event loop runs one thing during a save, with the fault off and
# no probe. Compressing one small tunnel message stays well under it; handling
# the whole file in one go doesn't.
_MAX_LOOP_BLOCK_S = 0.15
_TIMED_SAVES = 3


def _source_text(size: int) -> str:
    """About *size* bytes of this repo's own Python source, repeated as needed."""
    parts: list[str] = []
    total = 0
    while total < size:
        for path in sorted((_REPO / "omnigent").rglob("*.py")):
            text = path.read_text(errors="replace")
            parts.append(text)
            total += len(text.encode())
            if total >= size:
                break
    return "".join(parts)[:size]


def _steps(hits: Path) -> list[tuple[str, str]]:
    """Every slowed step so far: ``(json_parse|json_encode|ws_send, loop|worker)``."""
    if not hits.exists():
        return []
    rows = (line.split() for line in hits.read_text().splitlines() if line.strip())
    return [(step, where) for _, step, where in rows]


def _create_runner_session(client: httpx.Client, runner_id: str) -> str:
    """Create a session on the test's runner; return its id."""
    name = f"file-write-loop-{uuid.uuid4().hex[:6]}"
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


def _loop_cpu_s(path: Path) -> tuple[float, float]:
    time.sleep(0.05)
    stats = json.loads(path.read_text())
    return stats["loop_cpu_s"], stats["at"]


def _longest_block_s(path: Path, start: float, end: float) -> float:
    """The longest loop block the server recorded between *start* and *end* (epoch)."""
    if not path.exists():
        return 0.0
    rows = (line.split() for line in path.read_text().splitlines() if line.strip())
    return max((float(late) for at, late in rows if start <= float(at) <= end), default=0.0)


# A runner older than 0.26.0 lacks ``request_body_chunks_v1``, so the server keeps
# the legacy JSON path that this test's fault slows on purpose.
@pytest.mark.min_server_version("0.26.0")
@pytest.mark.min_runner_version("0.26.0")
def test_saving_a_large_file_keeps_other_requests_fast(tmp_path: Path) -> None:
    delay = tmp_path / "large-body-delay-seconds"
    hits = tmp_path / "large-body-hits"
    loop_cpu = tmp_path / "loop-cpu.json"
    blocks = tmp_path / "loop-blocks"
    # The runner's sockets live under TMPDIR; keep it short for the AF_UNIX path limit.
    runner_tmp = tempfile.mkdtemp(prefix="file-write-loop-", dir="/tmp")
    text = _source_text(_FILE_BYTES)
    body = json.dumps({"content": text, "encoding": "utf-8"}).encode()
    headers = {"content-type": "application/json"}
    loop_cpu_per_mib_s = longest_block_s = 0.0
    try:
        with (
            server_runner(
                tmp_path / "stack",
                server_bootstrap=_SLOW_LARGE_BODIES_BOOTSTRAP,
                server_env={
                    "E2E_LARGE_BODY_DELAY_FILE": str(delay),
                    "E2E_LARGE_BODY_HITS_FILE": str(hits),
                    "E2E_LOOP_CPU_FILE": str(loop_cpu),
                    "E2E_LOOP_BLOCKS_FILE": str(blocks),
                },
                server_cwd=_REPO,
            ) as stack,
            httpx.Client(base_url=stack.base_url, trust_env=False, timeout=120.0) as client,
        ):
            stack.start_runner(cwd=_REPO, env={"TMPDIR": runner_tmp})
            session_id = _create_runner_session(client, stack.runner_id)
            url = f"/v1/sessions/{session_id}/resources/environments/default/filesystem/big.txt"
            target = stack.workspace / "big.txt"

            # Unslowed saves first, fault off and no probe running: event-loop CPU
            # per MiB and the longest single loop block. Only with CPU budgets on,
            # and where a per-thread CPU clock exists.
            if cpu_budgets_enabled() and hasattr(time, "pthread_getcpuclockid"):
                client.put(url, content=body, headers=headers).raise_for_status()
                idle_before, idle_start = _loop_cpu_s(loop_cpu)
                time.sleep(2.0)
                idle_after, idle_end = _loop_cpu_s(loop_cpu)
                idle_rate = (idle_after - idle_before) / (idle_end - idle_start)
                cpu_before, started = _loop_cpu_s(loop_cpu)
                for _ in range(_TIMED_SAVES):
                    client.put(url, content=body, headers=headers).raise_for_status()
                cpu_after, ended = _loop_cpu_s(loop_cpu)
                loop_cpu_per_mib_s = ((cpu_after - cpu_before) - idle_rate * (ended - started)) / (
                    _TIMED_SAVES * len(body) / (1024 * 1024)
                )
                longest_block_s = _longest_block_s(blocks, started, ended)
                target.unlink()

            with (
                rest_probe(stack.base_url, "/health") as health_call,
                ResponsivenessProbe(health_call, name="health") as health,
            ):
                health.wait_for_samples(5)
                staged = delay.with_name(delay.name + ".tmp")
                staged.write_text(str(_STEP_DELAY_S))
                os.replace(staged, delay)
                try:
                    mark, started_wall = ResponsivenessProbe.mark(), time.time()
                    response = client.put(url, content=body, headers=headers)
                    end_mark, ended_wall = ResponsivenessProbe.mark(), time.time()
                finally:
                    delay.unlink(missing_ok=True)
                window = health.window(mark, end_mark, label="GET /health during the save")
            saved = target.read_text() if target.exists() else None
    finally:
        shutil.rmtree(runner_tmp, ignore_errors=True)

    steps = _steps(hits)
    print()
    print(
        json.dumps(
            {
                "body_mib": round(len(body) / (1024 * 1024), 2),
                "loop_cpu_ms_per_mib": round(loop_cpu_per_mib_s * 1000, 3),
                "longest_loop_block_ms": round(longest_block_s * 1000, 1),
                "took_s": round(ended_wall - started_wall, 3),
                "steps": sorted(
                    {
                        f"{step}@{where}": steps.count((step, where)) for step, where in steps
                    }.items()
                ),
            }
            | window.as_dict()
        )
    )
    problems = []
    try:
        assert_responsive(window, max_latency_s=_MAX_PROBE_LATENCY_S, min_samples=_MIN_PROBE_CALLS)
    except AssertionError as stalled:
        problems.append(f"{stalled}\nslowed steps (step, thread): {steps}")
    if response.status_code != 200:
        problems.append(f"save: HTTP {response.status_code} {response.text[:300]}")
    if saved != text:
        problems.append("the saved file doesn't match what was sent")
    # The fault was live: the save's own messages to the runner went through the slowed send.
    if not any(step == "ws_send" for step, _ in steps):
        problems.append(f"no WebSocket send was slowed during the save; saw {steps}")
    if cpu_budgets_enabled() and longest_block_s > _MAX_LOOP_BLOCK_S:
        problems.append(
            f"an unslowed save held the event loop for {longest_block_s * 1000:.0f} ms in one "
            f"go; budget {_MAX_LOOP_BLOCK_S * 1000:.0f} ms"
        )
    assert not problems, "\n\n".join(problems)
