"""Route tests for the runner's live MCP endpoints (``omnigent/runner/live_mcp_routes.py``)."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from omnigent.runner import create_runner_app
from omnigent.runner.live_mcp_routes import register_live_mcp_routes
from omnigent.runner.mcp_manager import RunnerMcpManager
from omnigent.runner.resource_registry import SessionResourceRegistry
from omnigent.runtime.harnesses.process_manager import NoLiveHarnessError
from omnigent.spec.types import AgentSpec, MCPServerConfig
from tests.runner.conftest import _FakeProcessManager, _runner_client, _ScriptedHarnessClient
from tests.runner.helpers import NullServerClient

pytestmark = pytest.mark.asyncio

SESSION = "conv_live"
STATUS = f"/v1/sessions/{SESSION}/live-mcp-servers"
RECONNECT = f"{STATUS}/reconnect"
AGENT_SERVERS = [{"name": "docs", "status": "failed", "error": "ConnectError: refused"}]


class _HarnessClient:
    def __init__(self, response: httpx.Response | None = None, error: Exception | None = None):
        self.response = response or httpx.Response(200, json={"running": True, "servers": []})
        self.error = error
        self.calls: list[tuple[str, str, Any]] = []

    async def _answer(self) -> httpx.Response:
        if self.error is not None:
            raise self.error
        return self.response

    async def get(self, url: str, *, timeout: float) -> httpx.Response:
        self.calls.append(("GET", url, None))
        return await self._answer()

    async def post(self, url: str, *, json: Any, timeout: float) -> httpx.Response:
        self.calls.append(("POST", url, json))
        return await self._answer()


class _ProcessManager:
    def __init__(self, client: _HarnessClient | None = None, error: Exception | None = None):
        self.client = client
        self.error = error
        self.requests: list[tuple[str, str]] = []

    async def get_client(self, session_id: str, harness: str) -> _HarnessClient:
        self.requests.append((session_id, harness))
        if self.error is not None:
            raise self.error
        if self.client is None:
            raise NoLiveHarnessError("no live harness")
        return self.client


async def _call(manager: _ProcessManager | None, method: str, path: str, **kwargs: Any):
    app = FastAPI()
    register_live_mcp_routes(
        app,
        process_manager=manager,  # type: ignore[arg-type]
        agent_mcp_servers=lambda session_id: AGENT_SERVERS if session_id == SESSION else [],
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://runner") as client:
        return await client.request(method, path, **kwargs)


async def test_live_mcp_routes_forward_only_to_a_running_harness() -> None:
    statuses = {"running": True, "servers": [{"name": "search", "status": "failed"}]}
    harness = _HarnessClient(httpx.Response(200, json=statuses))
    manager = _ProcessManager(harness)

    response = await _call(manager, "GET", STATUS)
    assert response.status_code == 200
    assert response.json() == {**statuses, "agent_servers": AGENT_SERVERS}
    response = await _call(manager, "POST", RECONNECT, json={"name": "search"})
    assert (response.status_code, response.json()) == (
        200,
        {**statuses, "agent_servers": AGENT_SERVERS},
    )
    assert harness.calls == [
        ("GET", f"/v1/sessions/{SESSION}/mcp-status", None),
        ("POST", f"/v1/sessions/{SESSION}/mcp-reconnect", {"name": "search"}),
    ]
    # "any" reuses whatever harness is live and never spawns one.
    assert manager.requests == [(SESSION, "any"), (SESSION, "any")]

    # Harness error statuses pass through for the server to map.
    harness.response = httpx.Response(404, json={"error": "mcp_server_unknown"})
    response = await _call(manager, "POST", RECONNECT, json={"name": "gone"})
    assert (response.status_code, response.json()) == (
        404,
        {"error": "mcp_server_unknown", "agent_servers": AGENT_SERVERS},
    )
    # A harness without live MCP control still reports the agent servers the runner holds.
    harness.response = httpx.Response(404, json={"error": "unsupported"})
    response = await _call(manager, "GET", STATUS)
    assert (response.status_code, response.json()) == (
        404,
        {"error": "unsupported", "agent_servers": AGENT_SERVERS},
    )
    harness.response = httpx.Response(204)
    response = await _call(manager, "GET", STATUS)
    assert (response.status_code, response.content) == (204, b"")


@pytest.mark.parametrize(
    "manager",
    [None, _ProcessManager(), _ProcessManager(error=RuntimeError("shutting down"))],
    ids=["no-manager", "no-live-harness", "manager-unavailable"],
)
async def test_live_mcp_routes_without_a_running_harness(manager: _ProcessManager | None) -> None:
    response = await _call(manager, "GET", STATUS)
    assert (response.status_code, response.json()) == (
        200,
        {"running": False, "servers": [], "agent_servers": AGENT_SERVERS},
    )
    response = await _call(manager, "POST", RECONNECT, json={"name": "search"})
    assert (response.status_code, response.json()) == (409, {"error": "harness_not_running"})


@pytest.mark.parametrize("body", [None, {}, {"name": "  "}, {"name": 3}, ["search"]])
async def test_live_mcp_reconnect_requires_a_server_name(body: Any) -> None:
    harness = _HarnessClient()
    kwargs: dict[str, Any] = {"content": b"not json"} if body is None else {"json": body}
    response = await _call(_ProcessManager(harness), "POST", RECONNECT, **kwargs)
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"
    assert harness.calls == []


@pytest.mark.parametrize(
    ("error", "status_code", "code"),
    [
        (httpx.ReadTimeout("slow"), 504, "harness_timeout"),
        (httpx.ConnectError("refused"), 502, "harness_unreachable"),
    ],
)
async def test_live_mcp_routes_report_harness_transport_failures(
    error: Exception, status_code: int, code: str
) -> None:
    manager = _ProcessManager(_HarnessClient(error=error))
    for method, path, kwargs in (
        ("GET", STATUS, {}),
        ("POST", RECONNECT, {"json": {"name": "search"}}),
    ):
        response = await _call(manager, method, path, **kwargs)
        assert response.status_code == status_code
        assert response.json()["error"] == code
        assert response.json()["agent_servers"] == AGENT_SERVERS


class _UnsupportedStatusHarness(_ScriptedHarnessClient):
    """A running SDK harness whose scaffold has no live MCP control."""

    async def get(self, url: str, *, timeout: float) -> httpx.Response:
        return httpx.Response(404, json={"error": "unsupported"})


async def test_runner_reports_the_agent_server_it_could_not_connect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _UnreachableConnection:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        async def connect(self) -> list[Any]:
            raise ExceptionGroup(
                "unhandled errors in a TaskGroup",
                [httpx.ConnectError("All connection attempts failed")],
            )

        async def close(self) -> None:
            pass

    monkeypatch.setattr("omnigent.runner.mcp_manager.McpServerConnection", _UnreachableConnection)
    spec = AgentSpec(
        spec_version=1,
        name="kb-agent",
        mcp_servers=[
            MCPServerConfig(name="kb", transport="http", url="https://kb.example.com/mcp")
        ],
    )

    async def resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        return spec

    mcp_manager = RunnerMcpManager()
    app = create_runner_app(
        process_manager=_FakeProcessManager(_UnsupportedStatusHarness([])),  # type: ignore[arg-type]
        spec_resolver=resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
        resource_registry=SessionResourceRegistry(terminal_registry=None),
        mcp_manager=mcp_manager,
    )
    try:
        async with _runner_client(app) as client:
            initialized = await client.post(
                "/v1/sessions", json={"session_id": SESSION, "agent_id": "agent_kb"}
            )
            assert initialized.status_code == 201, initialized.text
            untried = await client.get(STATUS)
            listed = await client.post(
                f"/v1/sessions/{SESSION}/mcp/execute", json={"method": "tools/list"}
            )
            assert listed.status_code == 200, listed.text
            assert listed.json()["result"]["tool_names"] == []
            reported = await client.get(STATUS)
    finally:
        await mcp_manager.shutdown()

    assert (reported.status_code, reported.json()) == (
        404,
        {
            "error": "unsupported",
            "agent_servers": [
                {
                    "name": "kb",
                    "status": "failed",
                    "error": "ConnectError: All connection attempts failed",
                }
            ],
        },
    )
    assert (untried.status_code, untried.json()) == (
        404,
        {"error": "unsupported", "agent_servers": []},
    )
