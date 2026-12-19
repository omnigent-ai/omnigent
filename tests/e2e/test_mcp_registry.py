"""Real HTTP MCP registry journeys without external accounts."""

from __future__ import annotations

import json
import shutil
import socket
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator, Mapping
from contextlib import ExitStack, contextmanager
from pathlib import Path

import httpx
import pytest

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.live_server import isolated_local_server
from tests._helpers.native_session import create_native_session
from tests._helpers.server_runner import ServerRunner, server_runner
from tests._helpers.session import (
    bind_session_runner,
    bundle_files,
    post_session_bundle,
    send_user_text,
)
from tests.e2e._native_tool_prompts import process_env
from tests.e2e.conftest import configure_mock_llm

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


_DELAYED_UPSTREAM_BOOTSTRAP = """
import asyncio
import os
import sys
import time

import uvicorn
from fastapi import FastAPI, Request, Response

app = FastAPI()
requests = []
delay = float(os.environ["UPSTREAM_DELAY_S"])
name = os.environ["UPSTREAM_NAME"]


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/requests")
def recorded_requests():
    return requests


@app.post("/mcp")
async def mcp(request: Request):
    message = await request.json()
    entry = {"method": message.get("method"), "start": time.time()}
    requests.append(entry)
    if "id" not in message:
        entry["end"] = time.time()
        return Response(status_code=202)
    if message["method"] in ("initialize", "tools/list"):
        await asyncio.sleep(delay)
    if message["method"] == "initialize":
        result = {
            "protocolVersion": "2025-11-25",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": name, "version": "1"},
        }
    else:
        result = {"tools": [{"name": f"{name}_ping", "inputSchema": {"type": "object"}}]}
    entry["end"] = time.time()
    return {"jsonrpc": "2.0", "id": message["id"], "result": result}


uvicorn.run(app, host="127.0.0.1", port=int(sys.argv[sys.argv.index("--port") + 1]))
"""
_SERVICE_DELAYS_S = {"alpha": 3.0, "bravo": 0.0, "charlie": 0.0}


@contextmanager
def claude_registry_stack(
    root: Path, mock_url: str, server_env: Mapping[str, str | None] | None = None
) -> Iterator[tuple[ServerRunner, dict[str, str]]]:
    """Run a Claude Code runner against a registry of local, optionally slow, MCP services."""
    with ExitStack() as resources:
        upstreams = {
            name: resources.enter_context(
                isolated_local_server(
                    root / f"upstream-{name}",
                    bootstrap=_DELAYED_UPSTREAM_BOOTSTRAP,
                    env={"UPSTREAM_DELAY_S": str(delay), "UPSTREAM_NAME": name},
                )
            )
            for name, delay in _SERVICE_DELAYS_S.items()
        }
        catalog = root / "registry.json"
        catalog.write_text(
            json.dumps(
                {
                    "services": [
                        {
                            "id": name,
                            "title": name.title(),
                            "url": f"{url}/mcp",
                            "auth": "none",
                            "allow_http": True,
                            "tools": [f"{name}_ping"],
                        }
                        for name, url in upstreams.items()
                    ]
                }
            )
        )
        stack = resources.enter_context(
            server_runner(
                root / "stack",
                base_env=process_env(),
                server_env={
                    "OMNIGENT_MCP_REGISTRY": str(catalog),
                    "OMNIGENT_SKIP_WEB_UI": "true",
                    **(server_env or {}),
                },
            )
        )
        claude_config = root / "claude-config"
        claude_config.mkdir()
        (claude_config / ".claude.json").write_text(
            json.dumps(
                {
                    "hasCompletedOnboarding": True,
                    "projects": {str(stack.workspace): {"hasTrustDialogAccepted": True}},
                }
            )
        )
        stack.start_runner(
            env={
                "CLAUDE_CONFIG_DIR": str(claude_config),
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                "CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST": "1",
                "DISABLE_AUTOUPDATER": "1",
                "ANTHROPIC_BASE_URL": mock_url,
                "ANTHROPIC_AUTH_TOKEN": "mock-key",
                "ANTHROPIC_MODEL": "claude-sonnet-4-20250514",
                "TERM": "xterm-256color",
            }
        )
        yield stack, upstreams


def create_registry_session(client: httpx.Client, stack: ServerRunner) -> str:
    """Create a Claude Code session with every registry service selected, bound to the runner."""
    session_id = create_native_session(
        client,
        stack.base_url,
        harness="claude",
        metadata={
            "workspace": str(stack.workspace),
            "mcp_registry_services": sorted(_SERVICE_DELAYS_S),
        },
    )["session_id"]
    bind_session_runner(client.patch, stack.base_url, session_id, stack.runner_id, timeout=180)
    return str(session_id)


def delivered_at(mock_url: str, marker: str, timeout_s: float = 120.0) -> float:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        requests = httpx.get(f"{mock_url}/mock/requests", trust_env=False, timeout=5).json()
        if marker in json.dumps(requests["requests"]):
            return time.time()
        time.sleep(0.1)
    raise AssertionError(f"Claude Code never sent {marker!r} to the model")


def advertised_services(mock_url: str, marker: str, services: list[str]) -> list[str]:
    requests = httpx.get(f"{mock_url}/mock/requests", trust_env=False, timeout=5).json()
    turn = [json.dumps(body) for body in requests["requests"] if marker in json.dumps(body)]
    # Claude Code names MCP tools in its deferred-tool list rather than in ``tools``.
    return [name for name in services if any(f"{name}__{name}_ping" in body for body in turn)]


def listing_counts(upstreams: dict[str, str], since: float, until: float) -> dict[str, dict]:
    counts = {}
    for name, url in upstreams.items():
        entries = [
            entry
            for entry in httpx.get(f"{url}/requests", trust_env=False).json()
            if since <= entry["start"] <= until
        ]
        counts[name] = {
            method: sum(entry["method"] == method for entry in entries)
            for method in ("initialize", "tools/list")
        }
    return counts


@pytest.mark.timeout(600)
def test_claude_native_first_message_waits_for_one_registry_discovery(
    tmp_path: Path, mock_llm_server_url: str
) -> None:
    if shutil.which("claude") is None or shutil.which("tmux") is None:
        pytest.skip("needs the claude CLI and tmux")
    with (
        claude_registry_stack(tmp_path, mock_llm_server_url) as (stack, upstreams),
        httpx.Client(
            base_url=stack.base_url,
            timeout=60,
            trust_env=False,
            headers={"x-omnigent-background-session-titles": "off"},
        ) as client,
    ):
        marker = f"REGISTRY_FIRST_{uuid.uuid4().hex[:8]}"
        configure_mock_llm(mock_llm_server_url, [{"text": "first reply"}] * 5, match=marker)
        created_at = time.time()
        session_id = create_registry_session(client, stack)
        sent_at = time.time()
        send_user_text(client, session_id=session_id, text=f"Say hello. {marker}")
        reached_model_at = delivered_at(mock_llm_server_url, marker)
        single_listing_s = 2 * max(_SERVICE_DELAYS_S.values())
        observed = {
            "session_id": session_id,
            "sent_to_delivered_s": round(reached_model_at - sent_at, 2),
            "single_slow_listing_s": single_listing_s,
            "listings_since_create": listing_counts(upstreams, created_at, time.time()),
            "advertised": advertised_services(mock_llm_server_url, marker, sorted(upstreams)),
        }
        assert reached_model_at - sent_at < 2 * single_listing_s, json.dumps(observed)
        assert observed["advertised"] == sorted(upstreams), json.dumps(observed)
        # Launch lists once; the first turn's agent revision resets session caches once.
        for counts in observed["listings_since_create"].values():
            assert counts["tools/list"] <= 2, json.dumps(observed)
