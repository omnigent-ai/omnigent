"""E2E: a large result from a stdio MCP server reaches the caller quickly.

An agent declares a stdio MCP server, and its runner talks to that server
over a pipe. Each JSON-RPC reply is one line of stdout. The runner's stdio
reader used to rejoin and rescan the partial line on every pipe read, so a
reply of N bytes took O(N²) work on the runner's event loop: a 20 MB tool
result took 4-5 s to arrive instead of 1-2 s, and the runner served
nothing else for that session meanwhile.

The server, host, host-launched runner, openai-agents harness and stdio MCP
server are real; only the model is mocked, for the warm-up turn that starts
the runner. The tool returns a 20 MB single-line text that never repeats, so
a dropped or misplaced read shows. The test calls it through the session's
``POST /v1/sessions/{id}/mcp`` (how a native harness or a client reaches the
agent's tools) and requires the calls to return within the bound and carry
the text intact.

Run:
    uv run --no-sync pytest tests/e2e/test_mcp_stdio_large_result_reads_fast_e2e.py -v -s
"""

from __future__ import annotations

import inspect
import json
import statistics
import sys
import time
import uuid
from pathlib import Path

import httpx
import pytest
import yaml

from tests._helpers.server_runner import server_runner
from tests._helpers.session import bundle_files, post_session_bundle
from tests.e2e.conftest import (
    poll_session_until_terminal,
    send_user_message_to_session,
    set_fallback_mock_llm,
)

pytestmark = [pytest.mark.posix_only, pytest.mark.min_server_version("0.26.0")]

_REPO = Path(__file__).resolve().parents[2]
_RESULT_BYTES = 20 * 1024 * 1024
_CALLS = 3
# With linear reads a 20 MB result arrives in 1-2 s; the old quadratic reader
# took 4-5 s on the same box.
_MAX_MEDIAN_CALL_S = 3.0
_TIMEOUT_S = 180.0
_MCP_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
}


def _text_of(n: int) -> str:
    """*n* characters of space-separated counting numbers: one line, never repeating."""
    out, size, i = [], 0, 0
    while size < n:
        word = str(i)
        out.append(word)
        size += len(word) + 1
        i += 1
    return " ".join(out)[:n]


# A stdio MCP server with one tool: emit(n) returns _text_of(n) as one JSON-RPC line.
_BIG_MCP_SERVER = (
    "import json\nimport sys\n\n\n"
    + inspect.getsource(_text_of)
    + """

def reply(rpc_id, result):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rpc_id, "result": result}) + "\\n")
    sys.stdout.flush()


texts = {}
for raw in sys.stdin:
    message = json.loads(raw)
    method, rpc_id = message.get("method"), message.get("id")
    if method == "initialize":
        reply(rpc_id, {
            "protocolVersion": message["params"]["protocolVersion"],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "big", "version": "0"},
        })
    elif method == "tools/list":
        schema = {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}
        reply(rpc_id, {"tools": [{"name": "emit", "description": "n characters of text.",
                                  "inputSchema": schema}]})
    elif method == "tools/call":
        n = int(message["params"]["arguments"]["n"])
        if n not in texts:
            texts[n] = _text_of(n)
        reply(rpc_id, {"content": [{"type": "text", "text": texts[n]}], "isError": False})
    elif rpc_id is not None:
        reply(rpc_id, {})
"""
)


def _mcp(client: httpx.Client, session_id: str, rpc_id: int, method: str, params: dict) -> dict:
    response = client.post(
        f"/v1/sessions/{session_id}/mcp",
        headers=_MCP_HEADERS,
        json={"jsonrpc": "2.0", "id": rpc_id, "method": method, "params": params},
    )
    assert response.status_code == 200, (response.status_code, response.text[:300])
    body = response.json()
    assert "error" not in body, body["error"]
    return body["result"]


def _emit(client: httpx.Client, session_id: str, rpc_id: int, n: int) -> str:
    result = _mcp(
        client, session_id, rpc_id, "tools/call", {"name": "big__emit", "arguments": {"n": n}}
    )
    return "".join(block.get("text", "") for block in result["content"])


def test_a_20_mb_stdio_mcp_result_arrives_quickly_and_intact(
    tmp_path: Path, isolated_mock_llm_server_url: str
) -> None:
    mock_url = isolated_mock_llm_server_url
    set_fallback_mock_llm(mock_url, key="default", text="Done.")
    set_fallback_mock_llm(mock_url, key="_policy_llm_", text='{"action":"allow","reason":""}')
    mcp_server = tmp_path / "big_mcp_server.py"
    mcp_server.write_text(_BIG_MCP_SERVER)
    expected = _text_of(_RESULT_BYTES)
    spec = {
        "name": f"mcp-stdio-big-{uuid.uuid4().hex[:8]}",
        "prompt": "Answer the user.",
        "executor": {
            "harness": "openai-agents",
            "model": "gpt-4o",
            "auth": {"type": "api_key", "api_key": "mock-key", "base_url": f"{mock_url}/v1"},
        },
        "skills_filter": "none",
        "os_env": {"type": "caller_process", "sandbox": {"type": "none"}},
        "tools": {"big": {"type": "mcp", "command": sys.executable, "args": [str(mcp_server)]}},
    }
    with server_runner(tmp_path / "stack", server_cwd=_REPO) as stack:
        stack.start_host(cwd=_REPO)
        with httpx.Client(base_url=stack.base_url, timeout=_TIMEOUT_S, trust_env=False) as client:
            created = post_session_bundle(
                client.post,
                "/v1/sessions",
                bundle_files({"agent.yaml": yaml.safe_dump(spec).encode()}),
                metadata={"host_id": stack.host_id, "workspace": str(stack.workspace)},
            )
            created.raise_for_status()
            session_id = created.json()["session_id"]
            # A real turn makes the host launch the session's runner.
            response_id = send_user_message_to_session(
                client, session_id=session_id, content="warm up"
            )
            warm = poll_session_until_terminal(
                client, session_id=session_id, response_id=response_id, timeout=_TIMEOUT_S
            )
            assert warm.get("status") == "completed", warm
            _mcp(
                client,
                session_id,
                1,
                "initialize",
                {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "e2e", "version": "0"},
                },
            )
            # Start the MCP server on the runner with a small call before timing anything.
            assert _emit(client, session_id, 2, 1000) == _text_of(1000)

            walls: list[float] = []
            intact: list[bool] = []
            for i in range(_CALLS):
                started = time.perf_counter()
                text = _emit(client, session_id, 10 + i, _RESULT_BYTES)
                walls.append(time.perf_counter() - started)
                intact.append(text == expected)

    median = statistics.median(walls)
    print(
        json.dumps(
            {
                "result_bytes": len(expected),
                "call_wall_s": [round(w, 3) for w in walls],
                "median_s": round(median, 3),
                "intact": intact,
            }
        )
    )
    # Positive evidence: every call returned the tool's whole text, unchanged.
    assert all(intact), f"a result didn't carry the tool's text intact: {intact}"
    assert median <= _MAX_MEDIAN_CALL_S, (
        f"a {_RESULT_BYTES // (1024 * 1024)} MB stdio MCP result took {median:.2f} s "
        f"(median of {walls}); the bound is {_MAX_MEDIAN_CALL_S} s"
    )
