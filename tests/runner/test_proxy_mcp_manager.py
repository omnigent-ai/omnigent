"""Unit tests for :class:`ProxyMcpManager`.

Covers:
- ``schemas_for`` short-circuit on empty ``mcp_servers``
- ``schemas_for`` happy path: JSON-RPC response → ``McpSchemasResult``
- ``inputSchema`` normalization (None, missing-properties)
- ``schemas_for`` soft errors: HTTP 500 and RPC error body → ``failures`` dict
- ``call_tool`` happy path: text content extracted from result
- ``call_tool`` isError=True → JSON error string (not raised)
- ``call_tool`` -32000 RPC error → JSON error string (soft error, not raised)
- ``call_tool`` non-32000 RPC error → raises RuntimeError
- ``call_tool`` network failure → raises RuntimeError
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from omnigent.runner import mcp_execution_registry as mcp_execution_registry_mod
from omnigent.runner import pending_approvals, proxy_mcp_manager
from omnigent.runner.journal_tools import invalidate_server_features
from omnigent.runner.mcp_execution_registry import (
    MCP_OPERATION_ID_PARAM,
    RUNNER_MCP_EXECUTION_DETACHED_CODE,
    McpExecutionRegistry,
    McpExecutionResult,
)
from omnigent.runner.mcp_manager import McpSchemasResult
from omnigent.runner.proxy_mcp_manager import ProxyMcpManager
from omnigent.runtime.tool_call_deadline import ToolCallDeadline, bind_tool_call_deadline
from omnigent.spec.types import AgentSpec, MCPServerConfig
from omnigent.util import http_retry

# ── Helpers ────────────────────────────────────────────────────────────────


@dataclass
class _Call:
    """A single captured HTTP call made through the stub transport.

    :param url: The request URL path, e.g. ``"/v1/sessions/conv_1/mcp"``.
    :param body: The parsed JSON body of the request.
    """

    url: str
    body: dict[str, Any]


class _StubTransport(httpx.AsyncBaseTransport):
    """httpx async transport backed by a list of scripted responses.

    Each call to ``handle_async_request`` pops and returns the next
    response from the queue and records the request in ``calls``.

    :param responses: Pre-scripted :class:`httpx.Response` objects, in
        the order they will be returned.
    """

    def __init__(self, responses: list[httpx.Response]) -> None:
        """Create the stub transport with a list of canned responses.

        :param responses: The responses to return in order.
        """
        self._responses = list(responses)
        self.calls: list[_Call] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        """Return the next scripted response and record the request.

        :param request: The outgoing request.
        :returns: The next response in the queue.
        :raises IndexError: If the queue is exhausted (test setup error).
        """
        body = json.loads(request.content)
        self.calls.append(_Call(url=str(request.url), body=body))
        return self._responses.pop(0)


def _json_resp(data: dict[str, Any], status: int = 200) -> httpx.Response:
    """Build an httpx.Response with a JSON body.

    :param data: The JSON body dict.
    :param status: The HTTP status code; defaults to 200.
    :returns: A :class:`httpx.Response` with the encoded body.
    """
    return httpx.Response(
        status_code=status,
        headers={"Content-Type": "application/json"},
        content=json.dumps(data).encode(),
    )


def _make_spec(*names: str) -> AgentSpec:
    """Build an AgentSpec with one HTTP MCPServerConfig per name.

    :param names: Server names, e.g. ``"github"``, ``"jira"``.
    :returns: :class:`AgentSpec` with ``mcp_servers`` populated.
    """
    return AgentSpec(
        spec_version=1,
        name="test-agent",
        mcp_servers=[
            MCPServerConfig(name=n, transport="http", url=f"http://mcp/{n}") for n in names
        ],
    )


def _empty_spec() -> AgentSpec:
    """Build an AgentSpec with no MCP servers.

    :returns: :class:`AgentSpec` with an empty ``mcp_servers`` list.
    """
    return AgentSpec(spec_version=1, name="test-agent")


def _make_manager(transport: _StubTransport) -> ProxyMcpManager:
    """Build a ProxyMcpManager backed by the stub transport.

    :param transport: The stub transport to use for the httpx client.
    :returns: A :class:`ProxyMcpManager` bound to session ``"conv_test"``.
    """
    client = httpx.AsyncClient(transport=transport, base_url="http://ap-server")
    return ProxyMcpManager(session_id="conv_test", ap_client=client)


def _virtual_clock(monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, float], list[float]]:
    """Make rate-limit waits instant; return the clock and the pauses taken."""
    clock = {"now": 0.0}
    pauses: list[float] = []

    async def pause(seconds: float) -> None:
        pauses.append(seconds)
        clock["now"] += seconds

    monkeypatch.setattr(http_retry, "_clock", lambda: clock["now"])
    monkeypatch.setattr(http_retry, "_sleep", pause)
    monkeypatch.setattr(proxy_mcp_manager, "monotonic", lambda: clock["now"])
    return clock, pauses


def _rate_limited() -> httpx.Response:
    return httpx.Response(429, headers={"Retry-After": "2"})


@pytest.mark.asyncio
async def test_call_tool_waits_out_a_rate_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 429 means the server didn't take the call: send it again once the limit allows."""
    _, pauses = _virtual_clock(monkeypatch)
    ok = _json_resp(
        {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": "done"}]}}
    )
    transport = _StubTransport([_rate_limited(), ok])

    output = await _make_manager(transport).call_tool(None, "sys_timer_cancel", {"timer_id": "t"})

    assert output == "done"
    assert len(transport.calls) == 2
    assert transport.calls[0].body == transport.calls[1].body
    assert pauses and pauses[0] >= 2


@pytest.mark.asyncio
async def test_call_tool_rate_limited_past_the_budget_says_so(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A limit that outlasts the wait fails with a clear rate-limited error."""
    clock, pauses = _virtual_clock(monkeypatch)
    transport = _StubTransport([_rate_limited() for _ in range(100)])

    with caplog.at_level(logging.WARNING), pytest.raises(RuntimeError, match="rate limiting"):
        await _make_manager(transport).call_tool(None, "sys_timer_cancel", {"timer_id": "t"})

    assert len(transport.calls) == len(pauses) + 1
    assert clock["now"] <= 60
    [record] = [
        r for r in caplog.records if getattr(r, "event_name", None) == "mcp_proxy_call_failed"
    ]
    assert record.attributes["http_status"] == 429
    assert record.attributes["failure_phase"] == "http_status"


@pytest.mark.asyncio
@pytest.mark.parametrize("lost_by", ["detached_response", "transport_error"])
async def test_call_tool_rate_limited_reattach_does_not_say_not_run(
    monkeypatch: pytest.MonkeyPatch, lost_by: str
) -> None:
    """A limit that outlasts a reattach can't vouch for the first send, which may have run."""
    _virtual_clock(monkeypatch)
    sends = 0

    class _LoseThenRateLimit(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal sends
            sends += 1
            if sends > 1:
                return _rate_limited()
            # The first send reaches the server, then its server goes away.
            pending_approvals.notify_server_reconnect()
            if lost_by == "transport_error":
                raise httpx.ReadError("server went away", request=request)
            body = json.loads(request.content)
            return _json_resp(
                {
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "error": {"code": RUNNER_MCP_EXECUTION_DETACHED_CODE, "message": "detached"},
                }
            )

    pending_approvals.reset_for_tests()
    try:
        async with httpx.AsyncClient(
            transport=_LoseThenRateLimit(), base_url="http://ap-server"
        ) as client:
            manager = ProxyMcpManager(
                session_id="conv_test", ap_client=client, execution_registry=McpExecutionRegistry()
            )
            with pytest.raises(RuntimeError) as raised:
                await manager.call_tool(None, "sys_os_write", {"content": "x"})
    finally:
        pending_approvals.reset_for_tests()

    assert sends > 2
    assert "wasn't run" not in str(raised.value)
    assert "Try again" not in str(raised.value)


@pytest.mark.asyncio
async def test_schemas_for_waits_out_a_rate_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 429 on tools/list is waited out, so the session keeps its tools."""
    _, pauses = _virtual_clock(monkeypatch)
    listed = _json_resp(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {"tools": [{"name": "github__search", "inputSchema": {"type": "object"}}]},
        }
    )
    transport = _StubTransport([_rate_limited(), listed])

    result = await _make_manager(transport).schemas_for(_make_spec("github"))

    assert result.failures == {}
    assert "github__search" in result.tool_names
    assert pauses and pauses[0] >= 2


@pytest.mark.asyncio
async def test_schemas_for_waits_out_a_sustained_limit_once_per_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under a sustained limit, discovery waits one budget in total, then fails open."""
    clock, _ = _virtual_clock(monkeypatch)
    sends: list[str] = []

    class _AlwaysLimited(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            sends.append(request.url.path)
            return _rate_limited()

    spec = AgentSpec(
        spec_version=1,
        name="test-agent",
        mcp_servers=[
            MCPServerConfig(name="github", transport="http", url="http://mcp/github"),
            MCPServerConfig(name="jira", transport="registry"),
            MCPServerConfig(name="tracker", transport="registry"),
        ],
    )
    async with httpx.AsyncClient(
        transport=_AlwaysLimited(), base_url="http://ap-server"
    ) as client:
        result = await ProxyMcpManager(session_id="conv_test", ap_client=client).schemas_for(spec)

    # The session route and both registry services each fail open with their 429.
    assert set(result.failures) == {"proxy", "jira", "tracker"}
    assert result.tool_names == set()
    # One 60 s budget for the pass, not one per service.
    assert clock["now"] <= 60
    # Once it's spent, each remaining service is sent once.
    assert sends[-2:] == ["/v1/mcp/jira", "/v1/mcp/tracker"]


# ── schemas_for ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_schemas_for_empty_spec_returns_empty_without_network() -> None:
    """``schemas_for`` must return empty result without HTTP call when spec has no MCP servers.

    Failure means the proxy hits the network (or crashes) on specs that
    declare no MCP servers — agents without MCP tools should never trigger
    MCP proxy requests.
    """
    transport = _StubTransport([])  # no responses queued — would raise if called
    manager = _make_manager(transport)

    result = await manager.schemas_for(_empty_spec())

    assert result == McpSchemasResult(schemas=[], tool_names=set(), failures={}), (
        "Empty spec must return empty McpSchemasResult without calling the proxy"
    )
    assert transport.calls == [], "No HTTP request should be sent when mcp_servers is empty"


@pytest.mark.asyncio
async def test_schemas_for_happy_path_parses_tools() -> None:
    """``schemas_for`` must parse a JSON-RPC tools/list response into McpSchemasResult.

    Failure means ProxyMcpManager's response parsing is broken — the harness
    would see no tools and never dispatch any MCP tool calls.
    """
    rpc_resp = _json_resp(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {
                "tools": [
                    {
                        "name": "github__search",
                        "description": "Search GitHub",
                        "inputSchema": {
                            "type": "object",
                            "properties": {"query": {"type": "string"}},
                            "required": ["query"],
                        },
                    },
                    {
                        "name": "github__create_issue",
                        "description": "Create an issue",
                        "inputSchema": {
                            "type": "object",
                            "properties": {"title": {"type": "string"}},
                        },
                    },
                ]
            },
        }
    )
    transport = _StubTransport([rpc_resp])
    manager = _make_manager(transport)

    result = await manager.schemas_for(_make_spec("github"))

    assert result.tool_names == {"github__search", "github__create_issue"}, (
        "Both tool names must appear in tool_names set"
    )
    assert result.failures == {}, "No failures expected on a clean response"
    assert len(result.schemas) == 2, "One schema per tool must be returned"

    search_schema = next(s for s in result.schemas if s["name"] == "github__search")
    assert search_schema["type"] == "function"
    assert search_schema["description"] == "Search GitHub"
    assert search_schema["parameters"]["properties"]["query"] == {"type": "string"}, (
        "inputSchema.properties must be forwarded as parameters.properties"
    )

    # Verify the request body was well-formed JSON-RPC 2.0
    assert len(transport.calls) == 1, "Exactly one HTTP call should be made"
    call = transport.calls[0]
    assert call.body["method"] == "tools/list"
    assert call.body["jsonrpc"] == "2.0"
    assert "/v1/sessions/conv_test/mcp" in call.url


@pytest.mark.asyncio
async def test_schemas_for_normalizes_null_input_schema() -> None:
    """A tool with ``inputSchema: null`` must normalize to ``{type: object, properties: {}}``.

    Failure means tools without an inputSchema crash the LLM provider
    call with a missing-properties validation error.
    """
    rpc_resp = _json_resp(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {
                "tools": [{"name": "gh__ping", "description": "Ping", "inputSchema": None}]
            },
        }
    )
    transport = _StubTransport([rpc_resp])
    manager = _make_manager(transport)

    result = await manager.schemas_for(_make_spec("gh"))

    assert result.schemas[0]["parameters"] == {"type": "object", "properties": {}}, (
        "null inputSchema must normalize to object with empty properties"
    )


@pytest.mark.asyncio
async def test_schemas_for_injects_empty_properties_when_missing() -> None:
    """An object inputSchema without ``properties`` must get ``properties: {}`` injected.

    Failure means some LLM providers reject the schema (required key missing)
    for tools that accept no parameters.
    """
    rpc_resp = _json_resp(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {
                "tools": [
                    {
                        "name": "gh__noop",
                        "description": "No-op",
                        "inputSchema": {"type": "object"},
                    }
                ]
            },
        }
    )
    transport = _StubTransport([rpc_resp])
    manager = _make_manager(transport)

    result = await manager.schemas_for(_make_spec("gh"))

    params = result.schemas[0]["parameters"]
    assert params["type"] == "object"
    assert params["properties"] == {}, "Missing properties key must be injected as empty dict"


@pytest.mark.asyncio
async def test_schemas_for_http_error_returns_failure() -> None:
    """An HTTP 500 from the proxy must surface as a failure, not raise.

    Failure means an Omnigent server error crashes the harness instead of surfacing
    as a graceful tool-unavailable message to the LLM.
    """
    transport = _StubTransport([httpx.Response(status_code=500)])
    manager = _make_manager(transport)

    result = await manager.schemas_for(_make_spec("github"))

    assert result.schemas == [], "No schemas on proxy error"
    assert result.tool_names == set(), "No tool names on proxy error"
    assert "proxy" in result.failures, "Error must surface in failures['proxy']"


@pytest.mark.asyncio
async def test_schemas_for_rpc_error_body_returns_failure() -> None:
    """A JSON-RPC error body from the proxy must surface as failures, not raise.

    Failure means RPC protocol errors (e.g. from an MCP pool miss) crash
    the harness instead of returning a graceful empty-tools result.
    """
    rpc_error = _json_resp(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "error": {"code": -32601, "message": "Method not found"},
        }
    )
    transport = _StubTransport([rpc_error])
    manager = _make_manager(transport)

    result = await manager.schemas_for(_make_spec("github"))

    assert result.schemas == []
    assert "proxy" in result.failures
    assert "-32601" in result.failures["proxy"], (
        "Error code must appear in the failure message for diagnostics"
    )
    assert "Method not found" in result.failures["proxy"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rpc_body", "expected_message"),
    [
        ({"jsonrpc": "2.0", "id": 1, "error": []}, "non-object RPC error"),
        ({"jsonrpc": "2.0", "id": 1, "result": []}, "non-object tools/list result"),
    ],
)
async def test_schemas_for_malformed_rpc_objects_return_failure(
    rpc_body: dict[str, Any],
    expected_message: str,
) -> None:
    """Malformed JSON-RPC objects surface as schema failures rather than empty success."""
    transport = _StubTransport([_json_resp(rpc_body)])
    manager = _make_manager(transport)

    result = await manager.schemas_for(_make_spec("github"))

    assert result.schemas == []
    assert result.tool_names == set()
    assert expected_message in result.failures["proxy"]


# ── call_tool ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_call_tool_happy_path_returns_text() -> None:
    """``call_tool`` must extract and return text content from a successful result.

    Failure means MCP tool results are dropped and the LLM sees empty responses,
    breaking the agent's ability to act on tool output.
    """
    rpc_resp = _json_resp(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {
                "content": [
                    {"type": "text", "text": "Found 3 results"},
                    {"type": "text", "text": "Page 1 of 1"},
                ],
                "isError": False,
            },
        }
    )
    transport = _StubTransport([rpc_resp])
    manager = _make_manager(transport)
    spec = _make_spec("github")

    output = await manager.call_tool(spec, "github__search", {"query": "asyncio"})

    assert output == "Found 3 results\nPage 1 of 1", (
        "Multiple text blocks must be joined with newline"
    )
    # Verify the request was well-formed
    call = transport.calls[0]
    assert call.body["method"] == "tools/call"
    assert call.body["params"]["name"] == "github__search"
    assert call.body["params"]["arguments"] == {"query": "asyncio"}


@pytest.mark.asyncio
async def test_call_tool_raises_relay_budget_to_the_servers_own_timeout() -> None:
    """A relayed call to an MCP server with ``timeout: 900`` may run 900 s plus margin."""
    result = {"jsonrpc": "2.0", "id": 1, "result": {"content": [], "isError": False}}
    transport = _StubTransport([_json_resp(result), _json_resp(result)])
    manager = _make_manager(transport)
    spec = AgentSpec(
        spec_version=1,
        name="test-agent",
        mcp_servers=[
            MCPServerConfig(name="slow", transport="stdio", command="slow-mcp", timeout=900),
            MCPServerConfig(name="fast", transport="stdio", command="fast-mcp"),
        ],
    )
    slow = ToolCallDeadline(300, margin=15, limit=7215)
    fast = ToolCallDeadline(300, margin=15, limit=7215)

    with bind_tool_call_deadline(slow):
        await manager.call_tool(spec, "slow__wait", {})
    with bind_tool_call_deadline(fast):
        await manager.call_tool(spec, "fast__wait", {})

    assert slow.seconds == 915
    assert fast.seconds == 300


@pytest.mark.parametrize(
    ("servers", "tool_name", "expected"),
    [
        ([("team", 900), ("team__fast", None)], "team__fast__wait", 300),
        ([("team", None), ("team__slow", 900)], "team__slow__wait", 915),
        ([("team_", 900)], "team___wait", 915),
    ],
)
@pytest.mark.asyncio
async def test_call_tool_takes_the_timeout_of_the_server_routing_picks(
    servers: list[tuple[str, int | None]], tool_name: str, expected: int
) -> None:
    """As in runner routing, the longest ``<server>__`` prefix owns the tool, timeout or not."""
    result = {"jsonrpc": "2.0", "id": 1, "result": {"content": [], "isError": False}}
    manager = _make_manager(_StubTransport([_json_resp(result)]))
    spec = AgentSpec(
        spec_version=1,
        name="test-agent",
        mcp_servers=[
            MCPServerConfig(name=name, transport="stdio", command=f"{name}-mcp", timeout=timeout)
            for name, timeout in servers
        ],
    )
    deadline = ToolCallDeadline(300, margin=15, limit=7215)

    with bind_tool_call_deadline(deadline):
        await manager.call_tool(spec, tool_name, {})

    assert deadline.seconds == expected


@pytest.mark.asyncio
async def test_call_tool_recreates_approval_after_server_reconnect() -> None:
    """A reconnect discards stale requestState and repeats the original call."""
    old_elicitation = "elicit_old_server"
    new_elicitation = "elicit_new_server"

    def _input_required(elicitation_id: str, request_state: str, rpc_id: int) -> httpx.Response:
        return _json_resp(
            {
                "jsonrpc": "2.0",
                "id": rpc_id,
                "result": {
                    "resultType": "input_required",
                    "inputRequests": {
                        elicitation_id: {
                            "method": "elicitation/create",
                            "params": {
                                "message": "Approve shell command?",
                                "requestedSchema": {
                                    "type": "object",
                                    "properties": {"approved": {"type": "boolean"}},
                                    "required": ["approved"],
                                },
                            },
                        }
                    },
                    "requestState": request_state,
                },
            }
        )

    transport = _StubTransport(
        [
            _input_required(old_elicitation, "old-state", 1),
            _input_required(new_elicitation, "new-state", 2),
            _json_resp(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "result": {
                        "content": [{"type": "text", "text": "approval-resumed"}],
                        "isError": False,
                    },
                }
            ),
        ]
    )
    manager = _make_manager(transport)
    pending_approvals.reset_for_tests()
    task = asyncio.create_task(
        manager.call_tool(_make_spec("github"), "sys_os_shell", {"command": "printf ok"})
    )

    async def _wait_until_registered(elicitation_id: str) -> None:
        for _ in range(1000):
            if elicitation_id in pending_approvals._pending:
                return
            await asyncio.sleep(0.001)
        raise AssertionError(f"approval {elicitation_id} was never registered")

    try:
        await _wait_until_registered(old_elicitation)
        assert pending_approvals.notify_server_reconnect() == 1
        await _wait_until_registered(new_elicitation)
        assert pending_approvals.resolve(new_elicitation, approved=True)

        assert await task == "approval-resumed"
    finally:
        if not task.done():
            task.cancel()
        pending_approvals.reset_for_tests()

    assert [call.body["id"] for call in transport.calls] == [1, 2, 3]
    first_params, replay_params, retry_params = [call.body["params"] for call in transport.calls]
    assert replay_params == first_params
    assert "requestState" not in replay_params
    assert retry_params["requestState"] == "new-state"
    assert new_elicitation in retry_params["inputResponses"]
    assert old_elicitation not in retry_params["inputResponses"]


@pytest.mark.asyncio
@pytest.mark.parametrize("lost_by", ["detached_response", "transport_error", 502])
@pytest.mark.parametrize("phase", ["before_dispatch", "during_execution", "after_completion"])
async def test_call_tool_reattaches_expired_execution_after_server_disconnect(
    monkeypatch: pytest.MonkeyPatch,
    lost_by: str | int,
    phase: str,
) -> None:
    """A reserved operation starts once or reuses work across a lost proxy response."""
    clock, _ = _virtual_clock(monkeypatch)
    monkeypatch.setattr(mcp_execution_registry_mod, "_COMPLETED_TTL_S", 1.0)
    monkeypatch.setattr(mcp_execution_registry_mod, "monotonic", lambda: clock["now"])
    registry = McpExecutionRegistry()
    work_started = asyncio.Event()
    release_work = asyncio.Event()
    reattached = asyncio.Event()
    executions: list[asyncio.Task[McpExecutionResult]] = []

    class _DetachThenSucceedTransport(httpx.AsyncBaseTransport):
        def __init__(self) -> None:
            self.calls: list[_Call] = []
            self.external_invocations = 0

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if request.method == "GET":
                assert request.url.path == "/v1/info"
                return _json_resp({"features": {"mcp_operation_reattach": True}})
            body = json.loads(request.content)
            self.calls.append(_Call(url=str(request.url), body=body))
            operation_id = body["params"][MCP_OPERATION_ID_PARAM]
            assert registry._operation_leases[("conv_test", operation_id)] == 1
            first_send = len(self.calls) == 1

            async def _retained_work() -> McpExecutionResult:
                self.external_invocations += 1
                work_started.set()
                if phase == "during_execution":
                    await release_work.wait()
                return McpExecutionResult(
                    status_code=200,
                    content={"result": {"content": [{"type": "text", "text": "retained"}]}},
                )

            if not first_send:
                reattached.set()
            executed = None
            if not first_send or phase != "before_dispatch":
                execution = asyncio.create_task(
                    registry.execute(
                        session_id="conv_test",
                        operation_id=operation_id,
                        step="initial",
                        params={"name": "github__deploy", "arguments": {}},
                        run=_retained_work,
                    )
                )
                executions.append(execution)
                if first_send and phase == "during_execution":
                    await work_started.wait()
                    execution.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await execution
                else:
                    executed = await execution
            if first_send:
                if lost_by == "transport_error":
                    raise httpx.ReadError("response lost", request=request)
                if lost_by == 502:
                    return httpx.Response(502)
                return _json_resp(
                    {
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "error": {
                            "code": RUNNER_MCP_EXECUTION_DETACHED_CODE,
                            "message": "Runner MCP execution detached.",
                        },
                    }
                )
            assert executed is not None
            return _json_resp({"jsonrpc": "2.0", "id": body["id"], **executed.content})

    transport = _DetachThenSucceedTransport()
    pending_approvals.reset_for_tests()
    async with httpx.AsyncClient(transport=transport, base_url="http://ap-server") as client:
        manager = ProxyMcpManager(
            session_id="conv_test",
            ap_client=client,
            execution_registry=registry,
        )
        task = asyncio.create_task(manager.call_tool(None, "github__deploy", {}))
        try:
            for _ in range(1000):
                if task.done():
                    await task
                if pending_approvals._server_reconnect_waiters:
                    break
                await asyncio.sleep(0.001)
            assert pending_approvals._server_reconnect_waiters
            assert transport.external_invocations == (0 if phase == "before_dispatch" else 1)
            operation_id = transport.calls[0].body["params"][MCP_OPERATION_ID_PARAM]
            assert registry._operation_leases[("conv_test", operation_id)] == 1
            clock["now"] = 2.0
            pending_approvals.notify_server_reconnect()
            await asyncio.wait_for(reattached.wait(), 1)
            if phase == "during_execution":
                assert not task.done()
                assert transport.external_invocations == 1
            release_work.set()
            assert await asyncio.wait_for(task, 1) == "retained"
            assert ("conv_test", operation_id) not in registry._operation_leases
        finally:
            release_work.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, *executions, return_exceptions=True)
            await registry.cancel_session("conv_test")
            pending_approvals.reset_for_tests()

    assert transport.external_invocations == 1
    assert [call.body["id"] for call in transport.calls] == [1, 2]
    first_params, retry_params = [call.body["params"] for call in transport.calls]
    assert retry_params == first_params
    assert first_params[MCP_OPERATION_ID_PARAM].startswith("mcpop_")


@pytest.mark.asyncio
async def test_call_tool_is_error_returns_json_error_string() -> None:
    """``isError=True`` in result must be returned as a JSON error string, not raised.

    Failure means tool-reported errors raise RuntimeError and crash the harness
    instead of surfacing cleanly to the LLM as a tool result.
    """
    rpc_resp = _json_resp(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {
                "content": [{"type": "text", "text": "Repository not found"}],
                "isError": True,
            },
        }
    )
    transport = _StubTransport([rpc_resp])
    manager = _make_manager(transport)

    output = await manager.call_tool(_make_spec("github"), "github__get_repo", {})

    parsed = json.loads(output)
    assert parsed == {"error": "Repository not found"}, (
        "isError=True must yield a JSON error object for the LLM to interpret"
    )


@pytest.mark.asyncio
async def test_call_tool_minus_32000_returns_json_error_not_raises() -> None:
    """RPC code -32000 (tool denial / server error) must return JSON string, not raise.

    Failure means policy denials (which use -32000) crash the harness instead
    of letting the LLM see the denial message.
    """
    rpc_error = _json_resp(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "error": {"code": -32000, "message": "Policy DENIED: push to main blocked"},
        }
    )
    transport = _StubTransport([rpc_error])

    def unexpected_reattach() -> httpx.AsyncClient:
        raise AssertionError("Application errors must not open a reattachment connection")

    async with httpx.AsyncClient(transport=transport, base_url="http://ap-server") as client:
        manager = ProxyMcpManager(
            "conv_test",
            client,
            execution_registry=McpExecutionRegistry(),
            reattach_client_factory=unexpected_reattach,
        )
        output = await manager.call_tool(_make_spec("github"), "github__push", {})
    assert len(transport.calls) == 1

    parsed = json.loads(output)
    assert parsed == {"error": "Policy DENIED: push to main blocked"}, (
        "-32000 must be returned as a soft JSON error, not raised"
    )


@pytest.mark.asyncio
async def test_call_tool_non_32000_rpc_error_raises() -> None:
    """An unexpected RPC error code (not -32000) must raise RuntimeError.

    Failure means protocol errors (invalid request, parse error) are silently
    swallowed and the LLM never learns the tool call failed.
    """
    rpc_error = _json_resp(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "error": {"code": -32600, "message": "Invalid Request"},
        }
    )
    transport = _StubTransport([rpc_error])
    manager = _make_manager(transport)

    with pytest.raises(RuntimeError, match="-32600"):
        await manager.call_tool(_make_spec("github"), "github__search", {})


@pytest.mark.asyncio
async def test_call_tool_non_object_rpc_error_raises_precise_error() -> None:
    """A malformed JSON-RPC error remains fail-closed with a precise diagnostic."""
    transport = _StubTransport([_json_resp({"jsonrpc": "2.0", "id": 1, "error": []})])
    manager = _make_manager(transport)

    with pytest.raises(RuntimeError, match="non-object RPC error"):
        await manager.call_tool(_make_spec("github"), "github__search", {})


@pytest.mark.asyncio
async def test_call_tool_network_error_raises() -> None:
    """A network failure must raise RuntimeError containing the tool name and session.

    Failure means network errors are swallowed, leaving the harness
    in an undefined state with no feedback about the failed call.
    """

    class _FailingTransport(httpx.AsyncBaseTransport):
        """Transport that always raises a connection error."""

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            """Simulate a network failure.

            :param request: Ignored.
            :raises httpx.ConnectError: Always.
            """
            raise httpx.ConnectError("connection refused")

    client = httpx.AsyncClient(transport=_FailingTransport(), base_url="http://ap")
    manager = ProxyMcpManager(session_id="conv_test", ap_client=client)

    with pytest.raises(RuntimeError) as exc_info:
        await manager.call_tool(_make_spec("github"), "github__search", {})

    error_msg = str(exc_info.value)
    assert "github__search" in error_msg, "Tool name must appear in the error message"
    assert "conv_test" in error_msg, "Session id must appear in the error message"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("capability", "downgrade"), [(False, False), (True, False), (True, True)]
)
async def test_gateway_reattach_requires_server_operation_capability(
    monkeypatch: pytest.MonkeyPatch,
    capability: bool,
    downgrade: bool,
) -> None:
    registry = McpExecutionRegistry()
    calls: list[dict[str, Any]] = []
    reconnects: list[int] = []
    executions = 0

    async def reconnect(after_generation: int, *, timeout_seconds: float) -> int:
        reconnects.append(after_generation)
        if downgrade:
            invalidate_server_features(client)
        pending_approvals.notify_server_reconnect()
        return pending_approvals.current_server_generation()

    async def work() -> McpExecutionResult:
        nonlocal executions
        executions += 1
        return McpExecutionResult(
            status_code=200,
            content={"result": {"content": [{"type": "text", "text": "original result"}]}},
        )

    async def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            assert request.url.path == "/v1/info"
            supported = capability and not (downgrade and reconnects)
            return _json_resp({"features": {"mcp_operation_reattach": True} if supported else {}})
        body = json.loads(request.content)
        calls.append(body)
        if capability:
            result = await registry.execute(
                session_id="conv_test",
                operation_id=body["params"][MCP_OPERATION_ID_PARAM],
                step="initial",
                params={"name": "github__deploy", "arguments": {}},
                run=work,
            )
        else:
            # An older server omits operation metadata and cannot deduplicate.
            result = await work()
        if len(calls) == 1:
            return httpx.Response(502)
        return httpx.Response(result.status_code, json=result.content)

    monkeypatch.setattr(pending_approvals, "wait_for_server_reconnect", reconnect)
    pending_approvals.reset_for_tests()
    try:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(respond),
            base_url="http://ap-server",
        ) as client:
            manager = ProxyMcpManager("conv_test", client, execution_registry=registry)
            if capability and not downgrade:
                assert await manager.call_tool(None, "github__deploy", {}) == "original result"
            else:
                with pytest.raises(RuntimeError, match="502") as failure:
                    await manager.call_tool(None, "github__deploy", {})
                assert isinstance(failure.value.__cause__, httpx.HTTPStatusError)
        assert len(calls) == (2 if capability and not downgrade else 1)
        assert len(reconnects) == (1 if capability else 0)
        assert executions == 1
        assert all(call["params"] == calls[0]["params"] for call in calls)
    finally:
        await registry.cancel_session("conv_test")
        pending_approvals.reset_for_tests()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "rpc_body", "retained"),
    [
        (status, rpc_body, retained)
        for status in [400, 500, 501, 502, 503, 504]
        for rpc_body, retained in [(False, False), (True, True)]
    ]
    + [(status, False, True) for status in [400, 500, 501]],
)
@pytest.mark.parametrize("request_id", ["00000000-0000-4000-8000-000000000001", "private-header"])
async def test_call_tool_http_failure_keeps_operation_evidence_without_replaying(
    caplog: pytest.LogCaptureFixture,
    request_id: str,
    status: int,
    rpc_body: bool,
    retained: bool,
) -> None:
    response = httpx.Response(
        status,
        content=(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "error": {
                        "code": -32000,
                        "message": "private-application-error",
                    },
                }
            )
            if rpc_body
            else "private-response-body"
        ),
        headers={"x-request-id": request_id, "authorization": "private-credential"},
    )
    transport = _StubTransport([response])
    client = httpx.AsyncClient(transport=transport, base_url="http://ap-server")
    manager = ProxyMcpManager(
        "conv_test", client, execution_registry=McpExecutionRegistry() if retained else None
    )

    async with client:
        with caplog.at_level(logging.WARNING), pytest.raises(RuntimeError, match=str(status)):
            await manager.call_tool(None, "sys_os_shell", {"command": "private-shell-command"})

    assert len(transport.calls) == 1
    [record] = [
        r for r in caplog.records if getattr(r, "event_name", None) == "mcp_proxy_call_failed"
    ]
    attrs = record.attributes
    assert attrs["operation_id"] == transport.calls[0].body["params"][MCP_OPERATION_ID_PARAM]
    assert attrs["jsonrpc_request_id"] == 1
    assert attrs["failure_phase"] == "http_status"
    assert attrs["http_status"] == status
    assert attrs["exception_type"] == "HTTPStatusError"
    assert attrs["proxy_route"] == "session"
    assert attrs["phase_elapsed_ms"] >= 0
    assert attrs.get("upstream_request_id") == (
        request_id if request_id != "private-header" else None
    )
    assert "private-" not in record.getMessage() + json.dumps(attrs)


@pytest.mark.asyncio
async def test_call_tool_failed_diagnostics_preserves_original_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.runner import proxy_mcp_manager

    def broken_sink(*args: Any, **kwargs: Any) -> None:
        raise ValueError("logging unavailable")

    monkeypatch.setattr(proxy_mcp_manager._logger, "warning", broken_sink)
    transport = _StubTransport([httpx.Response(504)])
    manager = _make_manager(transport)

    with pytest.raises(RuntimeError, match="504") as failure:
        await manager.call_tool(None, "sys_os_shell", {})

    assert isinstance(failure.value.__cause__, httpx.HTTPStatusError)
    assert len(transport.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("retained", [True, False])
async def test_call_tool_server_reattach_failure_keeps_operation_evidence(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, retained: bool
) -> None:
    from omnigent.runner import proxy_mcp_manager

    monkeypatch.setattr(proxy_mcp_manager, "_SERVER_RECONNECT_WAIT_S", 0.0)
    request_id = "00000000-0000-4000-8000-000000000001"
    response = _json_resp({"error": {"code": RUNNER_MCP_EXECUTION_DETACHED_CODE}})
    response.headers["x-request-id"] = request_id
    transport = _StubTransport([response])
    registry = McpExecutionRegistry() if retained else None
    pending_approvals.reset_for_tests()
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://ap-server") as client:
            manager = ProxyMcpManager(
                session_id="conv_test", ap_client=client, execution_registry=registry
            )
            expected = "no replacement" if retained else "without a reserved"
            with caplog.at_level(logging.WARNING), pytest.raises(RuntimeError, match=expected):
                await manager.call_tool(None, "sys_os_write", {"content": "private-file-content"})
    finally:
        pending_approvals.reset_for_tests()

    assert len(transport.calls) == 1
    [record] = [
        r for r in caplog.records if getattr(r, "event_name", None) == "mcp_proxy_call_failed"
    ]
    attrs = record.attributes
    assert attrs["operation_id"] == transport.calls[0].body["params"][MCP_OPERATION_ID_PARAM]
    assert attrs["failure_phase"] == "server_reattach"
    assert attrs["exception_type"] == ("TimeoutError" if retained else "none")
    assert attrs["reattach_trigger"] == "detached_response"
    assert attrs["http_status"] == 200
    assert attrs["upstream_request_id"] == request_id
    assert attrs["operation_retained"] is retained
    assert attrs["server_generation"] == attrs["observed_server_generation"] == 0
    assert attrs["phase_elapsed_ms"] >= 0
    assert "private-" not in record.getMessage() + json.dumps(attrs)
    if registry is not None:
        assert not registry.has_operation("conv_test", attrs["operation_id"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("lost_by", "repeated", "already_reconnected", "flapping"),
    [
        (lost_by, repeated, False, False)
        for lost_by in ["transport_error", 502, 503, 504]
        for repeated in [False, True]
    ]
    + [
        pytest.param(502, True, True, False, id="exhausted-budget-already-reconnected"),
        pytest.param(502, True, True, True, id="exhausted-budget-flapping-tunnel"),
    ],
)
async def test_call_tool_reattach_shares_120_second_budget(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    lost_by: str | int,
    repeated: bool,
    already_reconnected: bool,
    flapping: bool,
) -> None:
    clock, _ = _virtual_clock(monkeypatch)
    waits: list[float] = []
    registry = McpExecutionRegistry()
    original_reconnect = pending_approvals.wait_for_server_reconnect
    executions = 0

    async def reconnect(after_generation: int, *, timeout_seconds: float) -> int:
        assert registry._operation_leases
        waits.append(timeout_seconds)
        if already_reconnected and len(waits) >= 2:
            return await original_reconnect(after_generation, timeout_seconds=timeout_seconds)
        if repeated and len(waits) == 1:
            clock["now"] += 80
            pending_approvals.notify_server_reconnect()
            return pending_approvals.current_server_generation()
        clock["now"] += timeout_seconds
        raise TimeoutError

    monkeypatch.setattr(pending_approvals, "wait_for_server_reconnect", reconnect)
    calls: list[dict[str, Any]] = []
    post_deadline_calls: list[dict[str, Any]] = []

    async def work() -> McpExecutionResult:
        nonlocal executions
        executions += 1
        return McpExecutionResult(
            status_code=200,
            content={"result": {"content": [{"type": "text", "text": "original result"}]}},
        )

    async def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            assert request.url.path == "/v1/info"
            return _json_resp({"features": {"mcp_operation_reattach": True}})
        body = json.loads(request.content)
        calls.append(body)
        if already_reconnected:
            executed = await registry.execute(
                session_id="conv_test",
                operation_id=body["params"][MCP_OPERATION_ID_PARAM],
                step="initial",
                params={"name": "github__deploy", "arguments": {}},
                run=work,
            )
            if len(calls) == 2 or (flapping and len(calls) > 2):
                clock["now"] = 120.0
                pending_approvals.notify_server_reconnect()
            if clock["now"] >= 120.0:
                post_deadline_calls.append(body)
                assert len(post_deadline_calls) <= 2, "Reattachment exceeded the POST bound"
            if len(calls) == 3 and not flapping:
                return httpx.Response(executed.status_code, json=executed.content)
        if lost_by == "transport_error":
            raise httpx.ReadError("response lost", request=request)
        # Keep gateway body classification at this layer of the status grid.
        return {
            502: httpx.Response(502),
            503: httpx.Response(503, text="<html>unavailable</html>"),
            504: httpx.Response(504, json={"detail": "gateway timeout"}),
        }[lost_by]

    pending_approvals.reset_for_tests()
    try:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(respond),
            base_url="http://ap-server",
        ) as client:
            manager = ProxyMcpManager("conv_test", client, execution_registry=registry)
            if already_reconnected and not flapping:
                assert await manager.call_tool(None, "github__deploy", {}) == "original result"
            else:
                with pytest.raises(RuntimeError, match=r"no replacement.*120s") as failure:
                    await manager.call_tool(None, "github__deploy", {})
                if lost_by == 503:
                    assert "503" in str(failure.value)
        assert waits == (
            [120.0, 0.0] if already_reconnected else [120.0, 40.0] if repeated else [120.0]
        )
        if already_reconnected:
            assert executions == 1
            assert len(post_deadline_calls) == 2
        if flapping:
            [failure] = [
                record
                for record in caplog.records
                if getattr(record, "event_name", None) == "mcp_proxy_call_failed"
            ]
            assert failure.attributes["failure_phase"] == "server_reattach"
            assert failure.attributes["exception_type"] == "TimeoutError"
            assert failure.attributes["http_status"] == 502
        assert clock["now"] == 120.0
        assert len(calls) == (3 if already_reconnected else 2 if repeated else 1)
        assert all(call["params"] == calls[0]["params"] for call in calls)
        assert not registry._operation_leases
    finally:
        pending_approvals.reset_for_tests()


# ── dispatch timeout nesting ────────────────────────────────────────────────


def test_proxy_call_timeout_exceeds_forward_timeout() -> None:
    """The outer MCP proxy timeout must exceed the AP→runner timeout."""
    from omnigent.harnesses.claude_native.bridge import _TOOL_CALL_MAX_TIMEOUT_S
    from omnigent.runner.tool_dispatch import (
        _OS_ENV_SHELL_DEFAULT_TIMEOUT_S,
        _RUNNER_EXECUTION_TIMEOUT_S,
        MCP_PROXY_CALL_TIMEOUT_S,
        MCP_PROXY_FORWARD_TIMEOUT_S,
    )

    assert MCP_PROXY_FORWARD_TIMEOUT_S > _OS_ENV_SHELL_DEFAULT_TIMEOUT_S, (
        "AP→runner read timeout must exceed the default sys_os_shell timeout; "
        "otherwise a valid synchronous shell tool can be cut off by transport."
    )
    assert MCP_PROXY_FORWARD_TIMEOUT_S > _RUNNER_EXECUTION_TIMEOUT_S, (
        "AP→runner read timeout must exceed the runner execution timeout, not "
        "just the default shell timeout, because sys_os_shell accepts longer "
        "caller-provided timeouts."
    )
    assert MCP_PROXY_FORWARD_TIMEOUT_S < MCP_PROXY_CALL_TIMEOUT_S, (
        "Runner→AP outer timeout must exceed AP→runner forwarding timeout so "
        "the inner hop fails first with the useful runner-side error."
    )
    assert _RUNNER_EXECUTION_TIMEOUT_S < _TOOL_CALL_MAX_TIMEOUT_S < MCP_PROXY_FORWARD_TIMEOUT_S, (
        "A native relay call raised to its tool's own timeout must still end "
        "before the runner forwarding hop, after the runner's own execution limit."
    )


@pytest.mark.asyncio
async def test_call_tool_uses_configured_read_timeout() -> None:
    """``call_tool`` must POST with the configured proxy read timeout."""
    from omnigent.runner.tool_dispatch import MCP_PROXY_CALL_TIMEOUT_S

    captured: dict[str, object] = {}

    class _TimeoutCapturingTransport(httpx.AsyncBaseTransport):
        """Transport that records the request's timeout extension."""

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            """Record the timeout extension and return an empty-result response.

            :param request: The outgoing request whose timeout is captured.
            :returns: A minimal successful JSON-RPC result.
            """
            captured["timeout"] = request.extensions.get("timeout")
            return _json_resp({"jsonrpc": "2.0", "id": 1, "result": {"content": []}})

    client = httpx.AsyncClient(transport=_TimeoutCapturingTransport(), base_url="http://ap")
    manager = ProxyMcpManager(session_id="conv_test", ap_client=client)

    await manager.call_tool(_make_spec("github"), "github__search", {})

    timeout = captured["timeout"]
    assert isinstance(timeout, dict), "httpx records the timeout as a per-op dict"
    assert timeout["read"] == MCP_PROXY_CALL_TIMEOUT_S, (
        "ProxyMcpManager must pass MCP_PROXY_CALL_TIMEOUT_S as the read timeout; "
        "otherwise call_tool may regress to httpx's shorter default."
    )
    assert timeout["connect"] == 10.0, "Connect timeout stays short to fail fast on a dead server"


@pytest.mark.asyncio
async def test_reattach_uses_new_connection_without_disrupting_shared_requests() -> None:
    """A retained tool survives a replica change while an old HTTP socket stays live."""
    from contextlib import suppress

    from omnigent.cli_auth import open_server_client

    registry = McpExecutionRegistry()
    pending_approvals.reset_for_tests()
    moved = False
    started = asyncio.Event()
    detached = asyncio.Event()
    reattached = asyncio.Event()
    release_tool = asyncio.Event()
    unrelated_started = asyncio.Event()
    release_unrelated = asyncio.Event()
    calls: list[tuple[str, dict[str, Any]]] = []
    executions = 0
    work: list[asyncio.Task[McpExecutionResult]] = []
    handlers: set[asyncio.Task[None]] = set()

    async def retained_tool() -> McpExecutionResult:
        nonlocal executions
        executions += 1
        started.set()
        await release_tool.wait()
        return McpExecutionResult(status_code=200, content={"result": {"output": "done"}})

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        replica = "B" if moved else "A"
        task = asyncio.current_task()
        assert task is not None
        handlers.add(task)
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                request_line, *lines = head.decode().split("\r\n")
                headers = dict(line.lower().split(": ", 1) for line in lines if line)
                body = await reader.readexactly(int(headers.get("content-length", "0")))
                assert headers["x-routing-fixture"] == "preserved"
                assert headers["authorization"] == "bearer local-fixture"
                if request_line.startswith("GET /unrelated "):
                    unrelated_started.set()
                    await release_unrelated.wait()
                    response: dict[str, Any] = {"unrelated": "done"}
                else:
                    payload = json.loads(body)
                    calls.append((replica, payload))
                    operation_id = payload["params"][MCP_OPERATION_ID_PARAM]
                    if replica == "A" and len(calls) > 1:
                        response = {"error": {"code": -32000, "message": "No runner bound"}}
                    else:
                        execution = asyncio.create_task(
                            registry.execute(
                                session_id="conv_test",
                                operation_id=operation_id,
                                step="initial",
                                params={"name": "fixture__gated", "arguments": {}},
                                run=retained_tool,
                            )
                        )
                        work.append(execution)
                        await started.wait()
                        if replica == "A":
                            response = {
                                "error": {
                                    "code": RUNNER_MCP_EXECUTION_DETACHED_CODE,
                                    "message": "Runner MCP execution detached.",
                                }
                            }
                            detached.set()
                        else:
                            reattached.set()
                            await execution
                            response = {"result": {"content": [{"type": "text", "text": "done"}]}}
                encoded = json.dumps(response).encode()
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                    + str(len(encoded)).encode()
                    + b"\r\n\r\n"
                    + encoded
                )
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()
            await writer.wait_closed()
            handlers.discard(task)

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]

    def client_factory() -> httpx.AsyncClient:
        return open_server_client(
            f"http://127.0.0.1:{port}",
            bearer_token="local-fixture",
            headers={"X-Routing-Fixture": "preserved"},
        )

    tool_task: asyncio.Task[str] | None = None
    unrelated: asyncio.Task[httpx.Response] | None = None
    try:
        async with client_factory() as client:
            manager = ProxyMcpManager(
                "conv_test",
                client,
                execution_registry=registry,
                reattach_client_factory=client_factory,
            )
            unrelated = asyncio.create_task(client.get("/unrelated"))
            await asyncio.wait_for(unrelated_started.wait(), 2)
            tool_task = asyncio.create_task(manager.call_tool(None, "fixture__gated", {}))
            await asyncio.wait_for(detached.wait(), 2)
            moved = True
            pending_approvals.notify_server_reconnect()
            await asyncio.wait_for(reattached.wait(), 2)
            assert not tool_task.done()
            assert not unrelated.done()
            assert executions == 1
            release_unrelated.set()
            assert (await asyncio.wait_for(unrelated, 2)).json() == {"unrelated": "done"}
            release_tool.set()
            assert await asyncio.wait_for(tool_task, 2) == "done"
            assert [replica for replica, _ in calls] == ["A", "B"]
            assert calls[0][1]["params"] == calls[1][1]["params"]
            assert [payload["id"] for _, payload in calls] == [1, 2]
            assert executions == 1
    finally:
        release_tool.set()
        release_unrelated.set()
        for pending in [tool_task, unrelated, *work]:
            if pending is not None:
                pending.cancel()
                with suppress(asyncio.CancelledError):
                    await pending
        server.close()
        await server.wait_closed()
        for handler in list(handlers):
            handler.cancel()
        await asyncio.gather(*handlers, return_exceptions=True)
        pending_approvals.reset_for_tests()
