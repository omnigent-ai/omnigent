"""Real HTTP MCP registry journeys without external accounts."""

from __future__ import annotations

import json
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.live_server import isolated_local_server
from tests._helpers.session import bundle_files, post_session_bundle

_CATALOG_TOOL_COUNT = 2048
_CATALOG_UPSTREAM_BOOTSTRAP = """
import sys

import uvicorn
from fastapi import FastAPI, Request, Response

app = FastAPI()
requests = []
names = [f"tool_{index}" for index in range(2048)]


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/requests")
def recorded_requests():
    return requests


@app.post("/mcp")
async def mcp(request: Request):
    message = await request.json()
    requests.append(message)
    if "id" not in message:
        return Response(status_code=202)
    method = message["method"]
    params = message.get("params", {})
    if method == "initialize":
        result = {
            "protocolVersion": "2025-11-25",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "catalog-test", "version": "1"},
        }
    elif method == "tools/list":
        cursor = params.get("cursor")
        page, next_cursor = {
            None: (names[:1024], "empty"),
            "empty": ([], "last"),
            "last": (names[1024:] + [names[0]], None),
        }[cursor]
        result = {
            "tools": [{"name": name, "inputSchema": {"type": "object"}} for name in page],
        }
        if next_cursor:
            result["nextCursor"] = next_cursor
    elif method == "tools/call":
        result = {"content": [{"type": "text", "text": params["name"]}]}
    else:
        return {"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32601}}
    return {"jsonrpc": "2.0", "id": message["id"], "result": result}


uvicorn.run(app, host="127.0.0.1", port=int(sys.argv[sys.argv.index("--port") + 1]))
"""
_COUNT_CATALOG_COMPARISONS_BOOTSTRAP = """
import json
import os
from pathlib import Path

from omnigent.server.mcp_policy_adapter import McpPolicyAdapter
from omnigent.server.mcp_registry import McpRegistry

_init = McpRegistry.__init__
_list_tools = McpPolicyAdapter.list_tools
_comparisons = 0


class CountedName(str):
    __hash__ = str.__hash__

    def __eq__(self, other):
        global _comparisons
        _comparisons += 1
        return super().__eq__(other)


def counted_init(self, *args, **kwargs):
    _init(self, *args, **kwargs)
    for service in self.services.values():
        service.tools = [CountedName(name) for name in service.tools]


async def counted_list_tools(self, *args, **kwargs):
    global _comparisons
    _comparisons = 0
    tools = await _list_tools(self, *args, **kwargs)
    Path(os.environ["E2E_CATALOG_STATS"]).write_text(
        json.dumps({"name_comparisons": _comparisons})
    )
    return tools


McpRegistry.__init__ = counted_init
McpPolicyAdapter.list_tools = counted_list_tools

from omnigent.cli import main

main()
"""


@pytest.fixture
def demo_mcp(tmp_path):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    root = Path(__file__).resolve().parents[2]
    with (tmp_path / "demo.log").open("w+") as log:
        process = subprocess.Popen(
            [
                sys.executable,
                str(root / "examples/mcp-registry/demo_service.py"),
                "--port",
                str(port),
                "--redirect-uri",
                "http://localhost/v1/connections/mcp-tracker/callback",
            ],
            stdout=log,
            stderr=log,
        )
        url = f"http://127.0.0.1:{port}"
        try:
            for _ in range(100):
                try:
                    if httpx.get(url + "/health", timeout=0.2).status_code == 200:
                        break
                except httpx.HTTPError:
                    # Connection/read failures are expected while the server starts.
                    pass
                if process.poll() is not None:
                    log.seek(0)
                    pytest.fail(log.read())
                time.sleep(0.1)
            else:
                pytest.fail("Demo MCP service did not start")
            yield url
        finally:
            process.terminate()
            process.wait(timeout=10)


def test_demo_authorization_requires_registered_callback(demo_mcp):
    response = httpx.post(
        demo_mcp + "/authorize",
        data={
            "redirect_uri": "http://localhost/unregistered-callback",
            "state": "test-state",
            "code_challenge_method": "S256",
            "code_challenge": "test-challenge",
        },
    )
    assert response.status_code == 400
    assert "location" not in response.headers


def test_registry_discovery_filters_a_large_paginated_catalog_in_linear_work(
    tmp_path: Path,
) -> None:
    """Cross both HTTP boundaries; count equalities without replacing registry execution."""
    stats_path = tmp_path / "catalog-stats.json"
    names = [f"tool_{index}" for index in range(_CATALOG_TOOL_COUNT)]
    allowed = names[::2]
    with isolated_local_server(
        tmp_path / "upstream", bootstrap=_CATALOG_UPSTREAM_BOOTSTRAP
    ) as upstream:
        catalog = tmp_path / "registry.json"
        catalog.write_text(
            json.dumps(
                {
                    "services": [
                        {
                            "id": "tracker",
                            "title": "Tracker",
                            "url": f"{upstream}/mcp",
                            "auth": "none",
                            "allow_http": True,
                            "tools": [*reversed(allowed), allowed[0], "missing"],
                        }
                    ]
                }
            )
        )
        with (
            isolated_local_server(
                tmp_path / "server",
                bootstrap=_COUNT_CATALOG_COMPARISONS_BOOTSTRAP,
                env={
                    "OMNIGENT_MCP_REGISTRY": str(catalog),
                    "OMNIGENT_SKIP_WEB_UI": "true",
                    "E2E_CATALOG_STATS": str(stats_path),
                },
            ) as base_url,
            httpx.Client(base_url=base_url, trust_env=False, timeout=60) as client,
        ):
            spec = {
                "spec_version": 1,
                "name": "registry-catalog",
                "prompt": "Answer the user.",
                "executor": {
                    "type": "omnigent",
                    "model": "unused",
                    "config": {"harness": "openai-agents"},
                },
            }
            created = post_session_bundle(
                client.post,
                "/v1/sessions",
                bundle_files({"config.yaml": json.dumps(spec).encode()}),
                metadata={"mcp_registry_services": ["tracker"]},
                headers={"Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
            )
            assert created.status_code == 201, created.text
            headers = {"X-Omnigent-Session-Id": created.json()["session_id"]}
            response = client.post(
                "/v1/mcp/tracker",
                headers=headers,
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )
            assert response.status_code == 200, response.text
            assert [tool["name"] for tool in response.json()["result"]["tools"]] == [
                *allowed,
                allowed[0],
            ]
            stats = json.loads(stats_path.read_text())
            recorded = httpx.get(f"{upstream}/requests", trust_env=False).json()
            assert [
                message.get("params", {}).get("cursor")
                for message in recorded
                if message["method"] == "tools/list"
            ] == [None, "empty", "last"]

            for tool, permitted in [(allowed[-1], True), (names[1], False)]:
                called = client.post(
                    "/v1/mcp/tracker",
                    headers=headers,
                    json={
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {"name": tool, "arguments": {}},
                    },
                )
                assert called.status_code == 200, called.text
                if permitted:
                    assert called.json()["result"]["content"][0]["text"] == tool
                else:
                    assert "error" in called.json(), called.text

            recorded = httpx.get(f"{upstream}/requests", trust_env=False).json()
            assert [
                message["params"]["name"]
                for message in recorded
                if message["method"] == "tools/call"
            ] == [allowed[-1]]

    print(json.dumps({"upstream_tools": len(names), "allowed_tools": len(allowed), **stats}))
    assert 0 < stats["name_comparisons"] <= 3 * _CATALOG_TOOL_COUNT, stats
