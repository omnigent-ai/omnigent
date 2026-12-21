"""E2E: an MCP tool call under a stateful policy, on a slow database, doesn't freeze the server.

Native CLIs call a session's MCP tools through ``POST /v1/sessions/{id}/mcp``. When
a stateful policy applies to the session, such as a risk score, the proxy evaluates
it around each tool call and persists the policy's session state. If that write runs
on the server's event loop, a slow database turns every tool call into a stall of
every request and socket message the server handles.

The server and runner are real, on SQLite. The session's agent has a stdio MCP
server with an ``echo`` tool, and the ``risk_score`` policy is attached to the
session. A bootstrap fault slows the session-state write: while the test's delay
file exists, every ``UPDATE omnigent_conversation_metadata ... session_state``
waits that long, in whichever thread runs it, and records whether that thread was
the server's event loop. Nothing else is slowed. The test calls the tool with the
fault on while a probe GETs ``/health`` back to back. The call must succeed, the
slowed state write must have happened during it, none may run on the loop, and
every probe call that overlaps the call must answer within the limit.

Run:
    uv run --no-sync pytest \
        tests/e2e/test_mcp_tool_call_policy_keeps_server_responsive_e2e.py -v -s
"""

from __future__ import annotations

import json
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.loop_responsiveness import ResponsivenessProbe, assert_responsive, rest_probe
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bind_session_runner, bundle_files, post_session_bundle

_REPO = Path(__file__).resolve().parents[2]
_ECHO_MCP_SERVER = _REPO / "tests" / "tools" / "fixtures" / "echo_stdio_mcp_server.py"
# Installed before the CLI starts. Reading the delay file per statement keeps
# setup fast: the delay applies only while the test's file exists.
_SLOW_STATE_WRITES_BOOTSTRAP = """
import os
import re
import threading
import time

import uvicorn.server
from sqlalchemy import event
from sqlalchemy.engine import Engine

_DELAY_FILE = os.environ["E2E_STATE_WRITE_DELAY_FILE"]
_HITS_FILE = os.environ["E2E_STATE_WRITE_HITS_FILE"]
_STATE_WRITE = re.compile(
    r"^\\s*UPDATE omnigent_conversation_metadata SET\\b.*\\bsession_state\\b",
    re.IGNORECASE | re.DOTALL,
)
_loop_threads = set()


@event.listens_for(Engine, "before_cursor_execute")
def _slow_state_writes(conn, cursor, statement, parameters, context, executemany):
    if not _STATE_WRITE.search(statement):
        return
    try:
        with open(_DELAY_FILE) as delay:
            seconds = float(delay.read())
    except FileNotFoundError:
        return
    where = "loop" if threading.get_ident() in _loop_threads else "worker"
    with open(_HITS_FILE, "a") as hits:
        hits.write(f"{time.time()} {where}\\n")
    time.sleep(seconds)


_serve = uvicorn.server.Server.serve


async def _serve_noting_loop_thread(self, *args, **kwargs):
    _loop_threads.add(threading.get_ident())
    return await _serve(self, *args, **kwargs)


uvicorn.server.Server.serve = _serve_noting_loop_thread

from omnigent.cli import main

main()
"""
_RISK_SCORE = "omnigent.policies.builtins.risk_score.risk_score_policy"
_STATE_WRITE_DELAY_S = 1.5
# A healthy call answers in milliseconds while the tool call runs; a write on the
# loop holds every call for the whole delay.
_MAX_PROBE_LATENCY_S = 0.5
_MIN_PROBE_CALLS = 5
_INTERNAL = {"Origin": OMNIGENT_INTERNAL_WS_ORIGIN}


def _hits(path: Path) -> list[tuple[float, str]]:
    """The fault's record of each slowed state write: ``(wall time, loop|worker)``."""
    if not path.exists():
        return []
    rows = (line.split() for line in path.read_text().splitlines() if line.strip())
    return [(float(at), where) for at, where in rows]


def _session_with_echo_mcp(client: httpx.Client, runner_id: str) -> str:
    """Create a runner-bound session whose agent has a stdio ``echo`` MCP server."""
    name = f"mcp-policy-{uuid.uuid4().hex[:6]}"
    spec = {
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
        "tools": {
            "echo": {"type": "mcp", "command": sys.executable, "args": [str(_ECHO_MCP_SERVER)]}
        },
    }
    created = post_session_bundle(
        client.post,
        "/v1/sessions",
        bundle_files({"config.yaml": yaml.safe_dump(spec).encode()}),
        headers=_INTERNAL,
    )
    created.raise_for_status()
    session_id = str(created.json()["session_id"])
    bind_session_runner(client.patch, "", session_id, runner_id)
    return session_id


def _rpc(client: httpx.Client, session_id: str, method: str, params: dict[str, Any]) -> Any:
    """One JSON-RPC call to the session's MCP proxy, as a native CLI makes it."""
    body = {"jsonrpc": "2.0", "id": uuid.uuid4().hex[:8], "method": method, "params": params}
    response = client.post(f"/v1/sessions/{session_id}/mcp", json=body, headers=_INTERNAL)
    response.raise_for_status()
    return response.json()


@pytest.mark.min_server_version("0.26.0")
def test_an_mcp_tool_call_under_a_stateful_policy_on_a_slow_db_keeps_other_requests_fast(
    tmp_path: Path,
) -> None:
    delay_file = tmp_path / "state-write-delay-seconds"
    hits_file = tmp_path / "state-write-hits"
    with (
        server_runner(
            tmp_path / "stack",
            server_bootstrap=_SLOW_STATE_WRITES_BOOTSTRAP,
            server_env={
                "E2E_STATE_WRITE_DELAY_FILE": str(delay_file),
                "E2E_STATE_WRITE_HITS_FILE": str(hits_file),
            },
            server_cwd=_REPO,
            health_timeout=300,
        ) as stack,
        httpx.Client(base_url=stack.base_url, trust_env=False, timeout=120.0) as client,
    ):
        stack.start_runner(cwd=_REPO)
        session_id = _session_with_echo_mcp(client, stack.runner_id)
        tools = _rpc(client, session_id, "tools/list", {})["result"]["tools"]
        echo = next(tool["name"] for tool in tools if tool["name"].endswith("echo"))
        attached = client.post(
            f"/v1/sessions/{session_id}/policies",
            headers=_INTERNAL,
            json={
                "name": "risk",
                "type": "python",
                "handler": _RISK_SCORE,
                "factory_params": {"threshold": 1_000_000, "tool_points": {echo: 1}},
            },
        )
        attached.raise_for_status()
        # A first call creates the policy's state, so the measured one updates it.
        _rpc(client, session_id, "tools/call", {"name": echo, "arguments": {"text": "warm"}})
        with (
            rest_probe(stack.base_url, "/health") as health_call,
            ResponsivenessProbe(health_call, name="health") as health,
        ):
            health.wait_for_samples(5)
            delay_file.write_text(str(_STATE_WRITE_DELAY_S))
            started, started_wall = ResponsivenessProbe.mark(), time.time()
            try:
                called = _rpc(
                    client, session_id, "tools/call", {"name": echo, "arguments": {"text": "hi"}}
                )
                ended, ended_wall = ResponsivenessProbe.mark(), time.time()
            finally:
                delay_file.unlink(missing_ok=True)
            window = health.window(started, ended, label="GET /health while calling an MCP tool")

    # Positive evidence: the tool ran and answered, and the policy's state write
    # went through the slow fault during the call.
    text = "".join(block.get("text", "") for block in called["result"]["content"])
    assert text == "echo: hi", called
    during = [where for at, where in _hits(hits_file) if started_wall <= at <= ended_wall]
    assert during, "no policy state write reached the slow fault during the tool call"
    print(json.dumps(window.as_dict()))
    print(json.dumps({"state_writes": during}))
    on_loop = during.count("loop")
    assert on_loop == 0, (
        f"policy state writes on the event loop during an MCP tool call: {on_loop} "
        f"(expected 0); all: {during}\n{window.describe()}"
    )
    assert_responsive(window, max_latency_s=_MAX_PROBE_LATENCY_S, min_samples=_MIN_PROBE_CALLS)
