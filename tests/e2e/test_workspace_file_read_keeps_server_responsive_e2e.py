"""E2E: opening and diffing large workspace files doesn't freeze the server.

The Files view reads a workspace file through
``GET /v1/sessions/{id}/resources/environments/{env}/filesystem/{path}`` and
shows its uncommitted change through ``.../diff/{path}``. Both return the whole
file inline in their JSON body: the read its content, the diff its before and
after. Parsing the runner's JSON and rendering it again for the response hold
the GIL for the whole call, so they stall every other request and socket
message on the server for as long as they take, whether they run on the event
loop or in a worker thread. Gzip doesn't: zlib releases the GIL while it works.

The server and runner are real. The workspace is a git repository holding about
9 MiB of this repo's own source, with every tenth line edited since the commit.
Once the test writes the delay file, a bootstrap stretches each step for any
body over 1 MB, the way it really behaves: the runner reply's JSON parse and the
JSON render each hold the GIL a second longer, and the gzip sleeps a second
with the GIL released. The test then reads the file three times (twice with
gzip, once without) and diffs it once, all at the same time, while a probe GETs
``/health`` back to back. Every probe call overlapping those requests must
answer within the limit, and each response must carry the file intact.

Run:
    uv run --no-sync pytest \\
        tests/e2e/test_workspace_file_read_keeps_server_responsive_e2e.py -v -s
"""

from __future__ import annotations

import json
import os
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
    ResponsivenessProbe,
    assert_responsive,
    rest_probe,
)
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bind_session_runner, bundle_files, post_session_bundle

_REPO = Path(__file__).resolve().parents[2]
# Installed before the CLI starts. The delay applies only while the test has
# written the delay file, and only to bodies over a megabyte.
_SLOW_LARGE_BODIES_BOOTSTRAP = """
import ctypes
import os
import threading
import time

import httpx
import uvicorn.server
from starlette.middleware.gzip import GZipResponder
from starlette.responses import JSONResponse

_DELAY_FILE = os.environ["E2E_LARGE_BODY_DELAY_FILE"]
_HITS_FILE = os.environ["E2E_LARGE_BODY_HITS_FILE"]
_LARGE = 1024 * 1024
_loop_threads = set()
# Called through PyDLL, usleep keeps the GIL, as C json does for a whole call.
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


_parse = httpx.Response.json


def _slow_parse(self, **kwargs):
    payload = _parse(self, **kwargs)
    seconds = _delay("parse") if len(self.content) >= _LARGE else None
    if seconds:
        _sleep_holding_gil(int(seconds * 1_000_000))
    return payload


_render = JSONResponse.render


def _slow_render(self, content):
    body = _render(self, content)
    seconds = _delay("render") if len(body) >= _LARGE else None
    if seconds:
        _sleep_holding_gil(int(seconds * 1_000_000))
    return body


_compress = GZipResponder.apply_compression


def _slow_compress(self, body, *, more_body):
    seconds = _delay("gzip") if len(body) >= _LARGE else None
    if seconds:
        time.sleep(seconds)
    return _compress(self, body, more_body=more_body)


httpx.Response.json = _slow_parse
JSONResponse.render = _slow_render
GZipResponder.apply_compression = _slow_compress

_serve = uvicorn.server.Server.serve


async def _serve_noting_loop_thread(self, *args, **kwargs):
    _loop_threads.add(threading.get_ident())
    return await _serve(self, *args, **kwargs)


uvicorn.server.Server.serve = _serve_noting_loop_thread

from omnigent.cli import main

main()
"""
_STEP_DELAY_S = 1.0
# A healthy call answers in tens of milliseconds during these requests; one
# slowed JSON step anywhere in the server holds every call for the whole delay.
_MAX_PROBE_LATENCY_S = 0.5
_MIN_PROBE_CALLS = 5
# Under the runner's 10 MiB read cap once every tenth line gains a comment.
_FILE_BYTES = 9 * 1024 * 1024
# (label, route under the environment, Accept-Encoding)
_REQUESTS = [
    ("read 1, gzip", "filesystem", "gzip"),
    ("read 2, gzip", "filesystem", "gzip"),
    ("read 3, identity", "filesystem", "identity"),
    ("diff, gzip", "diff", "gzip"),
]


def _source_text(size: int) -> str:
    """About *size* bytes of this repo's own Python source."""
    parts: list[str] = []
    total = 0
    for path in sorted((_REPO / "omnigent").rglob("*.py")):
        text = path.read_text(errors="replace")
        parts.append(text)
        total += len(text.encode())
        if total >= size:
            break
    return "".join(parts)[:size]


def _steps(hits: Path) -> list[tuple[str, str]]:
    """Every slowed step so far: ``(parse|render|gzip, loop|worker)``."""
    if not hits.exists():
        return []
    rows = (line.split() for line in hits.read_text().splitlines() if line.strip())
    return [(step, where) for _, step, where in rows]


def _create_runner_session(client: httpx.Client, runner_id: str) -> str:
    """Create a session on the test's runner; return its id."""
    name = f"file-read-loop-{uuid.uuid4().hex[:6]}"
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


def _commit_then_edit(workspace: Path, text: str) -> str:
    """Commit *text* as ``big_module.py``, then edit every tenth line; return the edit."""

    def git(*args: str) -> None:
        subprocess.run(
            [
                "git",
                "-C",
                str(workspace),
                "-c",
                "user.email=e2e@example.com",
                "-c",
                "user.name=e2e",
                *args,
            ],
            check=True,
            capture_output=True,
        )

    target = workspace / "big_module.py"
    target.write_text(text)
    git("init", "-q")
    git("add", "big_module.py")
    git("commit", "-q", "-m", "add big_module.py")
    lines = text.splitlines(keepends=True)
    edited = "".join(
        ("# reviewed\n" + line) if i % 10 == 0 else line for i, line in enumerate(lines)
    )
    target.write_text(edited)
    return edited


@pytest.mark.min_server_version("0.26.0")
def test_concurrent_large_file_reads_and_a_diff_keep_other_requests_fast(
    tmp_path: Path,
) -> None:
    delay = tmp_path / "large-body-delay-seconds"
    hits = tmp_path / "large-body-hits"
    # The runner's sockets live under TMPDIR; keep it short for the AF_UNIX path limit.
    runner_tmp = tempfile.mkdtemp(prefix="file-read-loop-", dir="/tmp")
    try:
        with (
            server_runner(
                tmp_path / "stack",
                server_bootstrap=_SLOW_LARGE_BODIES_BOOTSTRAP,
                server_env={
                    "E2E_LARGE_BODY_DELAY_FILE": str(delay),
                    "E2E_LARGE_BODY_HITS_FILE": str(hits),
                },
                server_cwd=_REPO,
            ) as stack,
            httpx.Client(base_url=stack.base_url, trust_env=False, timeout=120.0) as client,
        ):
            text = _source_text(_FILE_BYTES)
            edited = _commit_then_edit(stack.workspace, text)
            stack.start_runner(cwd=_REPO, env={"TMPDIR": runner_tmp})
            session_id = _create_runner_session(client, stack.runner_id)
            environment = f"/v1/sessions/{session_id}/resources/environments/default"
            start_together = threading.Barrier(len(_REQUESTS))

            def fetch(route: str, encoding: str) -> httpx.Response:
                with httpx.Client(base_url=stack.base_url, trust_env=False, timeout=120.0) as own:
                    start_together.wait()
                    return own.get(
                        f"{environment}/{route}/big_module.py",
                        headers={"Accept-Encoding": encoding},
                    )

            with (
                rest_probe(stack.base_url, "/health") as health_call,
                ResponsivenessProbe(health_call, name="health") as health,
            ):
                health.wait_for_samples(5)
                staged = delay.with_name(delay.name + ".tmp")
                staged.write_text(str(_STEP_DELAY_S))
                os.replace(staged, delay)
                try:
                    started, started_wall = ResponsivenessProbe.mark(), time.time()
                    with ThreadPoolExecutor(len(_REQUESTS)) as pool:
                        futures = [
                            pool.submit(fetch, route, encoding) for _, route, encoding in _REQUESTS
                        ]
                        responses = [future.result() for future in futures]
                    ended, ended_wall = ResponsivenessProbe.mark(), time.time()
                finally:
                    delay.unlink(missing_ok=True)
                window = health.window(
                    started, ended, label="GET /health during the concurrent reads and diff"
                )
    finally:
        shutil.rmtree(runner_tmp, ignore_errors=True)

    steps = _steps(hits)
    print(
        json.dumps(
            {
                "requests": [label for label, _, _ in _REQUESTS],
                "took_s": round(ended_wall - started_wall, 3),
                "steps": steps,
            }
            | window.as_dict()
        )
    )
    problems = []
    try:
        assert_responsive(window, max_latency_s=_MAX_PROBE_LATENCY_S, min_samples=_MIN_PROBE_CALLS)
    except AssertionError as stalled:
        problems.append(f"{stalled}\nslowed steps (step, thread): {steps}")
    # Positive evidence: every read returned the whole edited file, gzip-encoded
    # when asked, and the same JSON either way; the diff carried the committed
    # text and the edit.
    for (label, _, encoding), response in zip(_REQUESTS, responses, strict=True):
        if response.status_code != 200:
            problems.append(f"{label}: HTTP {response.status_code} {response.text[:300]}")
            continue
        if (response.headers.get("content-encoding") == "gzip") != (encoding == "gzip"):
            problems.append(
                f"{label}: content-encoding {response.headers.get('content-encoding')}"
            )
        body = response.json()
        if label.startswith("diff"):
            if (body.get("object"), body.get("before"), body.get("after")) != (
                "session.environment.filesystem.file_diff",
                text,
                edited,
            ):
                problems.append(f"{label}: the diff doesn't carry the commit and the edit")
        elif (body.get("encoding"), body.get("content")) != ("utf-8", edited):
            problems.append(f"{label}: the read doesn't carry the edited file")
    read_bodies = {
        r.content for r, (label, _, _) in zip(responses, _REQUESTS, strict=True) if "read" in label
    }
    if len(read_bodies) != 1:
        problems.append("the gzip and identity reads decoded to different bodies")
    # The fault was live: every gzip-encoded response passed through the slowed
    # gzip, so a pass can't be vacuous.
    gzip_responses = sum(encoding == "gzip" for _, _, encoding in _REQUESTS)
    if sum(step == "gzip" for step, _ in steps) < gzip_responses:
        problems.append(f"expected {gzip_responses} slowed gzip steps; saw {steps}")
    assert not problems, "\n\n".join(problems)
