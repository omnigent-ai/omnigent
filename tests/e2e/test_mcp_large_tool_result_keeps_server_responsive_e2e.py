"""E2E: relaying a large MCP tool result doesn't freeze the server.

A native harness calls a session's spec-declared MCP tools through
``POST /v1/sessions/{id}/mcp``. The server forwards ``tools/call`` to the
session's runner, which runs the stdio MCP server and answers with the tool's
text. Parsing that reply and rendering the JSON-RPC envelope again each hold
the GIL for the whole call, so on a large result they stall every other request
and socket message on the server for as long as they take.

The server, runner and stdio MCP server are real. The tool returns about 6 MB of
JSON rows. Once the test writes the delay file, a bootstrap slows exactly the two
JSON passes the relay used to make, for any body over 1 MB: the parse of the
runner's reply (``httpx.Response.json``) and the render of the envelope
(``json.dumps``) each hold the GIL a second longer. The test then calls the tool
three times while a probe GETs ``/health`` back to back. Every probe call
overlapping those calls must answer within the limit, and each call must return
the tool's text intact.

What this proves is that the relay no longer makes those two passes. It doesn't
claim the loop does no JSON work: a result with quotes, escapes or non-ASCII text
is still validated with one ``json.loads`` of the string, and the tunnel still
decodes its frames. The bootstrap doesn't slow either.

Run:
    uv run --no-sync pytest \\
        tests/e2e/test_mcp_large_tool_result_keeps_server_responsive_e2e.py -v -s
"""

from __future__ import annotations

import inspect
import json
import os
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
_SLOW_LARGE_JSON_BOOTSTRAP = """
import ctypes
import json
import os
import threading
import time

import httpx
import uvicorn.server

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


_dumps = json.dumps


def _slow_dumps(obj, *args, **kwargs):
    text = _dumps(obj, *args, **kwargs)
    seconds = _delay("render") if len(text) >= _LARGE else None
    if seconds:
        _sleep_holding_gil(int(seconds * 1_000_000))
    return text


httpx.Response.json = _slow_parse
json.dumps = _slow_dumps

_serve = uvicorn.server.Server.serve


async def _serve_noting_loop_thread(self, *args, **kwargs):
    _loop_threads.add(threading.get_ident())
    return await _serve(self, *args, **kwargs)


uvicorn.server.Server.serve = _serve_noting_loop_thread

from omnigent.cli import main

main()
"""


def _rows(n: int) -> str:
    """About *n* bytes of JSON rows, each with quotes and a backslash to escape."""
    out, size, i = [], 2, 0
    while size < n:
        row = {"id": i, "name": f"row-{i}", "note": 'a "quoted" word, a \\ backslash'}
        size += len(json.dumps(row)) + 2
        out.append(row)
        i += 1
    return json.dumps(out)


# A stdio MCP server with one tool: emit(n) returns _rows(n).
_ROWS_MCP_SERVER = (
    "import json\nimport sys\n\n\n"
    + inspect.getsource(_rows)
    + """

def reply(rpc_id, result):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rpc_id, "result": result}) + "\\n")
    sys.stdout.flush()


for raw in sys.stdin:
    message = json.loads(raw)
    method, rpc_id = message.get("method"), message.get("id")
    if method == "initialize":
        reply(rpc_id, {
            "protocolVersion": message["params"]["protocolVersion"],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "rows", "version": "0"},
        })
    elif method == "tools/list":
        schema = {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}
        reply(rpc_id, {"tools": [{"name": "emit", "description": "n bytes of JSON rows.",
                                  "inputSchema": schema}]})
    elif method == "tools/call":
        n = int(message["params"]["arguments"]["n"])
        reply(rpc_id, {"content": [{"type": "text", "text": _rows(n)}], "isError": False})
    elif rpc_id is not None:
        reply(rpc_id, {})
"""
)
_STEP_DELAY_S = 1.0
# A healthy call answers in tens of milliseconds during these calls; one slowed
# JSON pass anywhere in the server holds every call for the whole delay.
_MAX_PROBE_LATENCY_S = 0.5
_MIN_PROBE_CALLS = 5
_RESULT_BYTES = 6 * 1024 * 1024
_CALLS = 3
_MCP_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
}


def _steps(hits: Path) -> list[tuple[str, str]]:
    """Every slowed step so far: ``(parse|render, loop|worker)``."""
    if not hits.exists():
        return []
    rows = (line.split() for line in hits.read_text().splitlines() if line.strip())
    return [(step, where) for _, step, where in rows]


def _create_session(client: httpx.Client, runner_id: str, mcp_server: Path) -> str:
    """Create a session on the test's runner whose agent declares the rows MCP server."""
    name = f"mcp-relay-loop-{uuid.uuid4().hex[:6]}"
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
        "tools": {"rows": {"type": "mcp", "command": sys.executable, "args": [str(mcp_server)]}},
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


def _call_emit(client: httpx.Client, session_id: str, rpc_id: int, n: int) -> httpx.Response:
    return client.post(
        f"/v1/sessions/{session_id}/mcp",
        headers=_MCP_HEADERS,
        json={
            "jsonrpc": "2.0",
            "id": rpc_id,
            "method": "tools/call",
            "params": {"name": "rows__emit", "arguments": {"n": n}},
        },
    )


def _text(response: httpx.Response) -> str:
    body = response.json()
    assert "error" not in body, body["error"]
    return "".join(block.get("text", "") for block in body["result"]["content"])


@pytest.mark.min_server_version("0.26.0")
def test_large_mcp_tool_results_keep_other_requests_fast(tmp_path: Path) -> None:
    delay = tmp_path / "large-body-delay-seconds"
    hits = tmp_path / "large-body-hits"
    mcp_server = tmp_path / "rows_mcp_server.py"
    mcp_server.write_text(_ROWS_MCP_SERVER)
    expected = _rows(_RESULT_BYTES)
    # The runner's sockets live under TMPDIR; keep it short for the AF_UNIX path limit.
    runner_tmp = tempfile.mkdtemp(prefix="mcp-relay-loop-", dir="/tmp")
    try:
        with (
            server_runner(
                tmp_path / "stack",
                server_bootstrap=_SLOW_LARGE_JSON_BOOTSTRAP,
                server_env={
                    "E2E_LARGE_BODY_DELAY_FILE": str(delay),
                    "E2E_LARGE_BODY_HITS_FILE": str(hits),
                },
                server_cwd=_REPO,
            ) as stack,
            httpx.Client(base_url=stack.base_url, trust_env=False, timeout=120.0) as client,
        ):
            stack.start_runner(cwd=_REPO, env={"TMPDIR": runner_tmp})
            session_id = _create_session(client, stack.runner_id, mcp_server)
            # Start the MCP server on the runner with a small call before timing anything.
            client.post(
                f"/v1/sessions/{session_id}/mcp",
                headers=_MCP_HEADERS,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "e2e", "version": "0"},
                    },
                },
            ).raise_for_status()
            assert _text(_call_emit(client, session_id, 2, 1000)) == _rows(1000)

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
                    responses = [
                        _call_emit(client, session_id, 10 + i, _RESULT_BYTES)
                        for i in range(_CALLS)
                    ]
                    ended, ended_wall = ResponsivenessProbe.mark(), time.time()
                finally:
                    delay.unlink(missing_ok=True)
                window = health.window(
                    started, ended, label="GET /health during large MCP tool results"
                )
    finally:
        shutil.rmtree(runner_tmp, ignore_errors=True)

    steps = _steps(hits)
    print(
        json.dumps(
            {
                "calls": _CALLS,
                "result_bytes": len(expected),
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
    # Positive evidence: every call returned the tool's whole text.
    for i, response in enumerate(responses):
        if response.status_code != 200:
            problems.append(f"call {i}: HTTP {response.status_code} {response.text[:300]}")
        elif _text(response) != expected:
            problems.append(f"call {i}: the result doesn't carry the tool's text intact")
    assert not problems, "\n\n".join(problems)
