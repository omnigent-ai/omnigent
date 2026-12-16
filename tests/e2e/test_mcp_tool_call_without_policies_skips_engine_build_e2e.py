"""E2E: an MCP tool call that no policy can see doesn't build a policy engine.

Native CLIs call a session's MCP tools through ``POST /v1/sessions/{id}/mcp``. The
proxy evaluates TOOL_CALL and TOOL_RESULT policies around every call. Building the
engine for that walks the session's spawn tree and re-reads its labels, state and
usage, so on a tool-heavy server it is a large share of each call's CPU and SQL.
When no policy can fire, the engine has nothing to do: ``POST /policies/evaluate``
already skips the build in that case, and the proxy must too.

The server and runner are real, on SQLite. The session's agent has a stdio MCP
server with an ``echo`` tool and no policies. A bootstrap counts the server's
``build_policy_engine`` calls in a file. The test makes several tool calls and
requires that none of them built an engine. It then attaches a session policy that
denies every tool call, and requires that the next call is refused: the skip must
not hide a policy added while the session runs.

Run:
    uv run --no-sync pytest \
        tests/e2e/test_mcp_tool_call_without_policies_skips_engine_build_e2e.py -v -s
"""

from __future__ import annotations

import json
import sys
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bind_session_runner, bundle_files, post_session_bundle

_REPO = Path(__file__).resolve().parents[2]
_ECHO_MCP_SERVER = _REPO / "tests" / "tools" / "fixtures" / "echo_stdio_mcp_server.py"
# Installed before the CLI imports the server, so every module that imports
# ``build_policy_engine`` gets the counting wrapper.
_COUNT_ENGINE_BUILDS_BOOTSTRAP = """
import functools
import os

from omnigent.runtime.policies import builder

_BUILDS_FILE = os.environ["E2E_ENGINE_BUILDS_FILE"]
_build = builder.build_policy_engine


@functools.wraps(_build)
def _counting_build_policy_engine(*args, **kwargs):
    with open(_BUILDS_FILE, "a") as builds:
        builds.write("build\\n")
    return _build(*args, **kwargs)


builder.build_policy_engine = _counting_build_policy_engine

from omnigent.cli import main

main()
"""
_DENY_EVERY_TOOL_CALL = "omnigent.policies.builtins.safety.max_tool_calls_per_session"
_TOOL_CALLS = 10
_INTERNAL = {"Origin": OMNIGENT_INTERNAL_WS_ORIGIN}


def _builds(path: Path) -> int:
    """How many policy engines the server has built so far."""
    return len(path.read_text().splitlines()) if path.exists() else 0


def _session_with_echo_mcp(client: httpx.Client, runner_id: str) -> str:
    """Create a runner-bound session whose agent has a stdio ``echo`` MCP server."""
    name = f"mcp-no-policy-{uuid.uuid4().hex[:6]}"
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
def test_mcp_tool_calls_without_policies_build_no_engine_and_a_new_policy_still_fires(
    tmp_path: Path,
) -> None:
    builds_file = tmp_path / "engine-builds"
    with (
        server_runner(
            tmp_path / "stack",
            server_bootstrap=_COUNT_ENGINE_BUILDS_BOOTSTRAP,
            server_env={"E2E_ENGINE_BUILDS_FILE": str(builds_file)},
            server_cwd=_REPO,
            health_timeout=300,
        ) as stack,
        httpx.Client(base_url=stack.base_url, trust_env=False, timeout=120.0) as client,
    ):
        stack.start_runner(cwd=_REPO)
        session_id = _session_with_echo_mcp(client, stack.runner_id)
        tools = _rpc(client, session_id, "tools/list", {})["result"]["tools"]
        echo = next(tool["name"] for tool in tools if tool["name"].endswith("echo"))

        before = _builds(builds_file)
        for i in range(_TOOL_CALLS):
            called = _rpc(
                client, session_id, "tools/call", {"name": echo, "arguments": {"text": f"hi{i}"}}
            )
            text = "".join(block.get("text", "") for block in called["result"]["content"])
            assert text == f"echo: hi{i}", called
        unpoliced_builds = _builds(builds_file) - before

        attached = client.post(
            f"/v1/sessions/{session_id}/policies",
            headers=_INTERNAL,
            json={
                "name": "no-tools",
                "type": "python",
                "handler": _DENY_EVERY_TOOL_CALL,
                "factory_params": {"limit": 0},
            },
        )
        attached.raise_for_status()
        before = _builds(builds_file)
        denied = _rpc(client, session_id, "tools/call", {"name": echo, "arguments": {"text": "x"}})
        policed_builds = _builds(builds_file) - before

    print(
        json.dumps(
            {
                "tool_calls_without_policies": _TOOL_CALLS,
                "engine_builds_without_policies": unpoliced_builds,
                "engine_builds_for_policed_call": policed_builds,
                "policed_call": denied,
            }
        )
    )
    assert unpoliced_builds == 0, (
        f"{_TOOL_CALLS} MCP tool calls with no policy built {unpoliced_builds} policy "
        "engines (expected 0)"
    )
    # The policy attached mid-run still decides the next call.
    assert "error" in denied, f"the tool call ran despite a deny-all policy: {denied}"
    assert "Exceeded 0 tool calls" in denied["error"]["message"], denied
    assert policed_builds > 0, "the policed tool call built no policy engine"
