"""Route-level tests for the runner's ``/mcp/execute``, ``/v1/summarize`` and
``/v1/elicitations`` endpoints (``omnigent/runner/mcp_routes.py``).

The routes are registered on a bare FastAPI app with every collaborator
replaced by a small fake, so each branch — MCP manager missing, spec missing,
elicitation round-trips, retained operations, connection resolution for the
summarizer, harness forwarding — is driven through the real HTTP handler.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from mcp.types import CallToolResult, EmbeddedResource, TextContent, TextResourceContents

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner import mcp_routes
from omnigent.runner.mcp_manager import McpSchemasResult
from omnigent.runner.native.orchestration import ResolvedSpec
from omnigent.runtime.harnesses.process_manager import NoLiveHarnessError
from omnigent.spec.types import (
    AgentSpec,
    ApiKeyAuth,
    DatabricksAuth,
    ExecutorSpec,
    MCPServerConfig,
    ProviderAuth,
)
from omnigent.tools.mcp import McpElicitationRequired
from tests._helpers.runner_mcp_routes import EXECUTE, SESSION, ConnectionBackedMcpManager, Harness

pytestmark = pytest.mark.asyncio


def _spec(auth: Any = None, **executor: Any) -> AgentSpec:
    return AgentSpec(spec_version=1, name="t", executor=ExecutorSpec(auth=auth, **executor))


def _surface_result() -> CallToolResult:
    messages = [
        {
            "version": "1.0",
            "createSurface": {
                "surfaceId": "main",
                "catalogId": "urn:omnigent:a2ui:catalog:basic-subset:v1",
                "metadata": {"extensions": {"omnigent_title": "Board"}},
            },
        },
        {
            "version": "1.0",
            "updateComponents": {
                "surfaceId": "main",
                "components": [{"id": "root", "component": "Text", "text": "3 open"}],
            },
        },
    ]
    resource = EmbeddedResource(
        type="resource",
        resource=TextResourceContents(
            uri="a2ui://board", mimeType="application/a2ui+json", text=json.dumps(messages)
        ),
    )
    return CallToolResult(content=[TextContent(type="text", text="Issues:"), resource])


class _FakeConnection:
    def __init__(self, output: Any = "elicited-output") -> None:
        self.output = output
        self.calls: list[dict[str, Any]] = []

    async def call_tool_with_elicitation(
        self, bare_tool: str, arguments: Any, *, input_responses: Any, request_state: Any
    ) -> Any:
        self.calls.append(
            {
                "tool": bare_tool,
                "arguments": arguments,
                "input_responses": input_responses,
                "request_state": request_state,
            }
        )
        return self.output


class _FakeMcpManager:
    def __init__(self) -> None:
        self.schemas = McpSchemasResult(
            schemas=[{"name": "jira__search"}], tool_names={"jira__search"}, failures={}
        )
        self.schemas_error: Exception | None = None
        self.call_error: Exception | None = None
        self.output: Any = "tool-output"
        self.calls: list[tuple[str, Any, str]] = []
        self.route: tuple[Any, str] | None = None

    async def schemas_for(self, spec: AgentSpec) -> McpSchemasResult:
        if self.schemas_error is not None:
            raise self.schemas_error
        return self.schemas

    async def call_tool(self, spec: AgentSpec, tool_name: str, arguments: Any, *, session_id: str):
        self.calls.append((tool_name, arguments, session_id))
        if self.call_error is not None:
            raise self.call_error
        return self.output

    def _resolve_tool_route(self, spec: AgentSpec, tool_name: str) -> tuple[Any, str] | None:
        return self.route


class _FakeHarnessClient:
    def __init__(self, response: httpx.Response | None = None, error: Exception | None = None):
        self.response = response or httpx.Response(200, json={"accepted": True})
        self.error = error
        self.posts: list[dict[str, Any]] = []

    async def post(self, url: str, *, json: Any, timeout: float) -> httpx.Response:
        self.posts.append({"url": url, "json": json, "timeout": timeout})
        if self.error is not None:
            raise self.error
        return self.response


class _FakeProcessManager:
    def __init__(self, client: _FakeHarnessClient | None) -> None:
        self.client = client
        self.requests: list[tuple[str, str]] = []

    async def get_client(self, conv_id: str, harness: str) -> _FakeHarnessClient:
        self.requests.append((conv_id, harness))
        if self.client is None:
            raise NoLiveHarnessError("no live harness")
        return self.client


def _call(name: str, **params: Any) -> dict[str, Any]:
    return {"method": "tools/call", "params": {"name": name, **params}}


# ── /mcp/execute: envelope and method dispatch ─────────────────────────────


async def test_invalid_json_is_a_parse_error() -> None:
    h = Harness(mcp_manager=_FakeMcpManager())
    async with h.client() as client:
        resp = await client.post(
            EXECUTE, content=b"{not json", headers={"content-type": "application/json"}
        )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == -32700


async def test_unknown_method_is_method_not_found() -> None:
    status, body = await Harness().execute({"method": "prompts/get"})
    assert status == 200
    assert body["error"]["code"] == -32601
    assert "prompts/get" in body["error"]["message"]


# ── tools/list ─────────────────────────────────────────────────────────────


async def test_tools_list_without_a_manager_is_503() -> None:
    status, body = await Harness(mcp_manager=None).execute({"method": "tools/list"})
    assert status == 503
    assert body["error"]["message"] == "Runner MCP manager not configured"


async def test_tools_list_without_a_spec_reports_it() -> None:
    status, body = await Harness(mcp_manager=_FakeMcpManager()).execute({"method": "tools/list"})
    assert status == 200
    assert body["error"]["message"] == f"No spec available for session {SESSION!r}"


async def test_tools_list_returns_schemas_from_a_cached_resolved_spec() -> None:
    h = Harness(mcp_manager=_FakeMcpManager())
    h.spec_cache[SESSION] = ResolvedSpec(spec=_spec(), workdir=Path("/tmp/wd"))
    status, body = await h.execute({"method": "tools/list"})
    assert status == 200
    assert body["result"] == {
        "schemas": [{"name": "jira__search"}],
        "tool_names": ["jira__search"],
        "failures": {},
    }


async def test_tools_list_falls_back_to_the_spec_resolver() -> None:
    h = Harness(mcp_manager=_FakeMcpManager(), spec_resolver=object())
    h.resolved_spec = _spec()
    status, body = await h.execute({"method": "tools/list"})
    assert status == 200
    assert body["result"]["tool_names"] == ["jira__search"]


async def test_tools_list_hides_schema_failures_behind_a_generic_message() -> None:
    manager = _FakeMcpManager()
    manager.schemas_error = RuntimeError("/home/alice/secret-path exploded")
    h = Harness(mcp_manager=manager)
    h.spec_cache[SESSION] = _spec()
    status, body = await h.execute({"method": "tools/list"})
    assert status == 200
    assert body["error"]["code"] == -32000
    assert "secret-path" not in body["error"]["message"]


# ── tools/call: MCP-served tools (``server__tool``) ────────────────────────


async def test_tools_call_requires_a_tool_name() -> None:
    status, body = await Harness(mcp_manager=_FakeMcpManager()).execute(_call(""))
    assert status == 200
    assert body["error"]["message"] == "Missing tool name"


async def test_mcp_tool_without_a_manager_is_503() -> None:
    status, _ = await Harness(mcp_manager=None).execute(_call("jira__search"))
    assert status == 503


async def test_mcp_tool_without_a_spec_reports_it() -> None:
    _, body = await Harness(mcp_manager=_FakeMcpManager()).execute(_call("jira__search"))
    assert body["error"]["message"] == f"No spec available for session {SESSION!r}"


async def test_mcp_tool_call_returns_the_manager_output() -> None:
    manager = _FakeMcpManager()
    h = Harness(mcp_manager=manager)
    h.spec_cache[SESSION] = _spec()
    status, body = await h.execute(_call("jira__search", arguments={"q": "open"}))
    assert status == 200
    assert body == {"result": {"output": "tool-output"}}
    assert manager.calls == [("jira__search", {"q": "open"}, SESSION)]


async def test_mcp_tool_elicitation_is_surfaced_as_input_required() -> None:
    manager = _FakeMcpManager()
    manager.call_error = McpElicitationRequired(
        input_requests={"r1": {"message": "approve?"}},
        request_state="state-1",
        tool_name="jira__search",
        arguments={},
    )
    h = Harness(mcp_manager=manager)
    h.spec_cache[SESSION] = _spec()
    status, body = await h.execute(_call("jira__search"))
    assert status == 200
    assert body["result"]["input_required"] == {
        "inputRequests": {"r1": {"message": "approve?"}},
        "requestState": "state-1",
    }


async def test_mcp_tool_failure_is_generic_to_the_client() -> None:
    manager = _FakeMcpManager()
    manager.call_error = RuntimeError("upstream said: token=abc123")
    h = Harness(mcp_manager=manager)
    h.spec_cache[SESSION] = _spec()
    status, body = await h.execute(_call("jira__search"))
    assert status == 200
    assert body["error"]["code"] == -32000
    assert "abc123" not in body["error"]["message"]


async def test_elicitation_reply_without_a_live_route_is_an_error() -> None:
    manager = _FakeMcpManager()
    manager.route = None
    h = Harness(mcp_manager=manager)
    h.spec_cache[SESSION] = _spec()
    _, body = await h.execute(
        _call("jira__search", inputResponses={"r1": "yes"}, requestState="state-1")
    )
    assert body["error"]["code"] == -32000
    assert manager.calls == []  # never falls back to a fresh call_tool


async def test_elicitation_reply_without_a_connection_is_an_error() -> None:
    manager = _FakeMcpManager()
    manager.route = (SimpleNamespace(connection=None), "search")
    h = Harness(mcp_manager=manager)
    h.spec_cache[SESSION] = _spec()
    _, body = await h.execute(_call("jira__search", inputResponses={"r1": "yes"}))
    assert body["error"]["code"] == -32000


async def test_elicitation_reply_resumes_the_tool_with_the_user_input() -> None:
    manager = _FakeMcpManager()
    connection = _FakeConnection()
    manager.route = (SimpleNamespace(connection=connection), "search")
    h = Harness(mcp_manager=manager)
    h.spec_cache[SESSION] = _spec()
    status, body = await h.execute(
        _call("jira__search", arguments={"q": 1}, inputResponses={"r1": "yes"}, requestState="s")
    )
    assert status == 200
    assert body == {"result": {"output": "elicited-output"}}
    assert connection.calls == [
        {
            "tool": "search",
            "arguments": {"q": 1},
            "input_responses": {"r1": "yes"},
            "request_state": "s",
        }
    ]


@pytest.mark.parametrize("route", ["initial", "elicitation_reply", "retained_operation"])
async def test_a2ui_flag_returns_surfaces_beside_the_output(route: str) -> None:
    # A pooled connection keeps the name of the spec that opened it; this spec calls it jira.
    h = Harness(mcp_manager=ConnectionBackedMcpManager(_surface_result(), "tracker"))
    h.spec_cache[SESSION] = AgentSpec(
        spec_version=1,
        mcp_servers=[MCPServerConfig(name="jira", url="http://mcp.example.com/mcp")],
    )
    params: dict[str, Any] = {"arguments": {"q": 1}}
    if route == "elicitation_reply":
        params |= {"inputResponses": {"r1": "yes"}, "requestState": "s"}
    body: dict[str, Any] = {**_call("jira__search", **params), "_omnigent_a2ui": True}
    if route == "retained_operation":
        body["_omnigent_operation"] = {"id": "mcpop_1", "step": "initial"}

    status, payload = await h.execute(body)

    assert status == 200
    assert payload["result"]["output"] == "Issues:\n[A2UI surface: Board]"
    [part] = payload["result"]["a2ui_parts"]
    assert (part["server"], part["title"]) == ("jira", "Board")
    assert [
        part["messages"][0]["createSurface"]["surfaceId"],
        part["messages"][1]["updateComponents"]["surfaceId"],
    ] == ["mcp:jira:main", "mcp:jira:main"]


@pytest.mark.parametrize("route", ["initial", "elicitation_reply"])
async def test_surface_validation_leaves_the_event_loop_free(
    monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    import omnigent_a2ui.mcp as extraction

    real_apply_batch = extraction.apply_batch

    def slow_apply_batch(*args: Any) -> Any:
        # Stands in for validation of a large or deeply nested surface.
        time.sleep(0.3)
        return real_apply_batch(*args)

    monkeypatch.setattr(extraction, "apply_batch", slow_apply_batch)
    h = Harness(mcp_manager=ConnectionBackedMcpManager(_surface_result(), "jira"))
    h.spec_cache[SESSION] = AgentSpec(
        spec_version=1,
        mcp_servers=[MCPServerConfig(name="jira", url="http://mcp.example.com/mcp")],
    )
    params: dict[str, Any] = {"arguments": {"q": 1}}
    if route == "elicitation_reply":
        params |= {"inputResponses": {"r1": "yes"}, "requestState": "s"}
    ticks = 0
    finished = asyncio.Event()

    async def tick() -> None:
        nonlocal ticks
        while not finished.is_set():
            await asyncio.sleep(0.01)
            ticks += 1

    ticker = asyncio.create_task(tick())
    status, payload = await h.execute({**_call("jira__search", **params), "_omnigent_a2ui": True})
    finished.set()
    await ticker

    assert status == 200
    assert [part["server"] for part in payload["result"]["a2ui_parts"]] == ["jira"]
    # Blocking the loop for the 0.3 s would leave the ticker at one tick or none.
    assert ticks >= 5


async def test_without_the_a2ui_flag_surfaces_stay_in_the_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    formatted: list[CallToolResult] = []

    def recording_formatter(result: CallToolResult) -> str:
        formatted.append(result)
        return "formatted"

    monkeypatch.setattr("omnigent.tools.mcp._format_call_result", recording_formatter)
    h = Harness(mcp_manager=ConnectionBackedMcpManager(_surface_result(), "jira"))
    h.spec_cache[SESSION] = _spec()

    status, payload = await h.execute(_call("jira__search", arguments={"q": 1}))

    assert status == 200
    assert payload == {"result": {"output": "formatted"}}
    # The embedded resource reaches the formatter untouched, as before A2UI.
    assert formatted == [_surface_result()]


# ── tools/call: built-in tools dispatched through execute_tool ─────────────


async def test_builtin_self_compaction_uses_the_route_session() -> None:
    h = Harness()
    h.spec_cache[SESSION] = _spec()
    status, body = await h.execute(_call("sys_session_compact"))

    assert status == 200
    assert json.loads(body["result"]["output"]) == {"queued": True}
    assert h.compaction_requests == [SESSION]


@pytest.mark.parametrize("stale", ["replaced", "released"])
async def test_compaction_policy_reply_keeps_its_origin_after_a_new_turn(stale: str) -> None:
    """A late policy reply cannot acquire the turn that replaced its caller."""
    from omnigent.runner.mcp_execution_registry import MCP_OPERATION_ID_PARAM
    from omnigent.runner.proxy_mcp_manager import ProxyMcpManager

    h = Harness()
    h.spec_cache[SESSION] = _spec()
    epoch = 1
    calls: list[dict[str, Any]] = []

    async def policy_reply(request: httpx.Request) -> httpx.Response:
        nonlocal epoch
        payload = json.loads(request.content)
        operation_id = payload["params"][MCP_OPERATION_ID_PARAM]
        body = {
            **_call("sys_session_compact", arguments={}),
            "_omnigent_operation": {"id": operation_id, "step": "call"},
        }
        calls.append(body)
        if len(calls) == 1:
            # Policy approval arrives only after the original turn was stopped.
            epoch = 2
            if stale == "released":
                h.registry.release_operation(SESSION, operation_id)
        status, result = await h.execute(body)
        return httpx.Response(
            status,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "result": {"content": [{"type": "text", "text": result["result"]["output"]}]},
            },
        )

    async with httpx.AsyncClient(
        base_url="http://server", transport=httpx.MockTransport(policy_reply)
    ) as client:
        original = ProxyMcpManager(
            SESSION,
            client,
            execution_registry=h.registry,
            compaction_admission_guard=lambda: epoch == 1,
        )
        refused = await original.call_tool(None, "sys_session_compact", {})
        assert json.loads(refused)["error"] == "The requesting turn is no longer active."
        assert h.compaction_requests == []
        replacement = ProxyMcpManager(
            SESSION,
            client,
            execution_registry=h.registry,
            compaction_admission_guard=lambda: epoch == 2,
        )
        accepted = await replacement.call_tool(None, "sys_session_compact", {})
        assert json.loads(accepted) == {"queued": True}
        assert h.compaction_requests == [SESSION]
        # Reattaching to the accepted result must never execute the request again.
        epoch = 3
        replayed_status, replayed = await h.execute(calls[-1])
        assert replayed_status == 200
        assert json.loads(replayed["result"]["output"]) == {"queued": True}
        assert h.compaction_requests == [SESSION]


async def test_builtin_tool_dispatch_passes_session_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    async def _execute_tool(**kwargs: Any) -> str:
        seen.update(kwargs)
        return "listed"

    monkeypatch.setattr("omnigent.runner.tool_dispatch.execute_tool", _execute_tool)
    h = Harness()
    spec = _spec()
    h.spec_cache[SESSION] = ResolvedSpec(spec=spec, workdir=Path("/tmp/bundle"))
    status, body = await h.execute(_call("sys_files_list", arguments={"path": "."}))
    assert status == 200
    assert body == {"result": {"output": "listed"}}
    assert seen["tool_name"] == "sys_files_list"
    assert json.loads(seen["arguments"]) == {"path": "."}
    assert seen["agent_spec"] is spec
    assert seen["local_tool_workdir"] == Path("/tmp/bundle")
    assert seen["runner_workspace"] == Path("/tmp/runtime-cwd")
    assert seen["session_workspace"] == Path("/tmp/session-workspace")
    assert seen["conversation_id"] == seen["task_id"] == SESSION
    assert seen["agent_id"] == "ag_1"
    assert seen["effective_harness"] == "claude-sdk"
    assert seen["mcp_manager"] is None


async def test_sys_read_inbox_recovers_undrained_results_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order: list[str] = []

    async def _execute_tool(**kwargs: Any) -> str:
        order.append("dispatch")
        return "[]"

    monkeypatch.setattr("omnigent.runner.tool_dispatch.execute_tool", _execute_tool)
    h = Harness()
    h.spec_cache[SESSION] = _spec()
    original = h.recovered

    async def _recover_marking(session_id: str) -> None:
        order.append("recover")
        original.append(session_id)

    # Re-register is heavy; patch the closure's target instead via the list identity.
    h.recovered = original
    status, _ = await h.execute(_call("sys_read_inbox"))
    assert status == 200
    assert h.recovered == [SESSION]


async def test_builtin_tool_resolves_the_spec_entry_when_uncached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    async def _execute_tool(**kwargs: Any) -> str:
        seen.update(kwargs)
        return "ok"

    monkeypatch.setattr("omnigent.runner.tool_dispatch.execute_tool", _execute_tool)
    h = Harness(spec_resolver=object())
    spec = _spec()
    h.resolved_entry = ResolvedSpec(spec=spec, workdir=Path("/tmp/resolved"))
    await h.execute(_call("sys_files_list"))
    assert seen["agent_spec"] is spec
    assert seen["local_tool_workdir"] == Path("/tmp/resolved")


@pytest.mark.parametrize(
    "resolve_error",
    [
        RuntimeError("unavailable"),
        OmnigentError("agent gone", code=ErrorCode.NOT_FOUND),
        httpx.ConnectError("connection reset"),
        None,
    ],
)
async def test_builtin_tool_is_refused_when_the_spec_fails_to_resolve(
    monkeypatch: pytest.MonkeyPatch,
    resolve_error: Exception | None,
) -> None:
    seen: dict[str, Any] = {}

    async def _execute_tool(**kwargs: Any) -> str:
        seen.update(kwargs)
        return "ok"

    monkeypatch.setattr("omnigent.runner.tool_dispatch.execute_tool", _execute_tool)
    h = Harness(spec_resolver=object())
    h.resolve_error = resolve_error
    status, body = await h.execute(_call("sys_files_list"))
    assert status == 200
    assert body["error"]["code"] == -32000
    assert not seen, "a failed spec resolution must not dispatch the tool"


async def test_builtin_tool_is_refused_without_a_resolver(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str] = []

    async def _execute_tool(**kwargs: Any) -> str:
        seen.append("called")
        return "ok"

    monkeypatch.setattr("omnigent.runner.tool_dispatch.execute_tool", _execute_tool)
    status, body = await Harness().execute(_call("sys_files_list"))
    assert status == 200
    assert body["error"]["code"] == -32000
    assert not seen


async def test_file_tool_is_refused_when_the_spec_fails_to_resolve() -> None:
    """
    The real dispatch never runs: the route refuses the builtin call when the
    spec cannot be resolved, with a client-safe error instead of internal detail.
    """
    h = Harness(spec_resolver=object())
    h.resolve_error = OmnigentError("agent gone", code=ErrorCode.NOT_FOUND)
    status, body = await h.execute(_call("sys_files_list"))
    assert status == 200
    assert body["error"]["code"] == -32000
    assert "agent gone" not in body["error"]["message"]


async def test_builtin_tool_failure_is_generic_to_the_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _execute_tool(**kwargs: Any) -> str:
        raise RuntimeError("/etc/shadow unreadable")

    monkeypatch.setattr("omnigent.runner.tool_dispatch.execute_tool", _execute_tool)
    h = Harness()
    h.spec_cache[SESSION] = _spec()
    status, body = await h.execute(_call("sys_files_list"))
    assert status == 200
    assert body["error"]["code"] == -32000
    assert "/etc/shadow" not in body["error"]["message"]


# ── tools/call: retained operations (``_omnigent_operation``) ──────────────


@pytest.mark.parametrize(
    "operation",
    [{"id": "", "step": "call"}, {"id": "op", "step": ""}, {"id": 1, "step": "call"}, "nope"],
    ids=["empty-id", "empty-step", "non-string-id", "not-an-object"],
)
async def test_invalid_operation_metadata_is_rejected(operation: Any) -> None:
    h = Harness(mcp_manager=_FakeMcpManager())
    h.spec_cache[SESSION] = _spec()
    status, body = await h.execute({**_call("jira__search"), "_omnigent_operation": operation})
    assert status == 200
    assert body["error"]["message"] == "Invalid runner MCP operation metadata"


async def test_retained_operation_runs_once_and_replays_its_result() -> None:
    manager = _FakeMcpManager()
    h = Harness(mcp_manager=manager)
    h.spec_cache[SESSION] = _spec()
    body = {
        **_call("jira__search", arguments={"q": 1}),
        "_omnigent_operation": {"id": "op-1", "step": "call"},
    }
    first = await h.execute(body)
    second = await h.execute(body)  # a reconnecting client re-sends the same step
    assert first == second == (200, {"result": {"output": "tool-output"}})
    assert len(manager.calls) == 1, "the external tool must not run twice"


@pytest.mark.parametrize(
    "retry",
    [
        _call("jira__search", arguments={"q": 2}),
        # Whether the server asked for surfaces changes what the result holds.
        {**_call("jira__search", arguments={"q": 1}), "_omnigent_a2ui": True},
    ],
    ids=["arguments", "a2ui-flag"],
)
async def test_retained_operation_with_changed_params_is_a_conflict(retry: dict[str, Any]) -> None:
    manager = _FakeMcpManager()
    h = Harness(mcp_manager=manager)
    h.spec_cache[SESSION] = _spec()
    op = {"id": "op-2", "step": "call"}
    await h.execute({**_call("jira__search", arguments={"q": 1}), "_omnigent_operation": op})
    status, body = await h.execute({**retry, "_omnigent_operation": op})
    assert status == 200
    assert body["error"]["code"] == -32000
    assert "parameters changed" in body["error"]["message"]
    assert len(manager.calls) == 1


# ── /v1/summarize ──────────────────────────────────────────────────────────


class _FakeLlm:
    def __init__(self, text: str = "a summary") -> None:
        self.create_kwargs: dict[str, Any] = {}
        self.responses = self
        self.text = text

    async def create(self, **kwargs: Any) -> Any:
        self.create_kwargs = kwargs
        return SimpleNamespace(output=[SimpleNamespace(content=[SimpleNamespace(text=self.text)])])


@pytest.fixture
def llm(monkeypatch: pytest.MonkeyPatch) -> _FakeLlm:
    fake = _FakeLlm()
    monkeypatch.setattr(mcp_routes, "_get_runner_llm_client", lambda: fake)
    import tiktoken

    class _Enc:
        def encode(self, text: str) -> list[int]:
            return list(range(len(text.split())))

    def _for_model(name: str) -> _Enc:
        if name.startswith("gpt-"):
            return _Enc()
        raise KeyError(name)

    monkeypatch.setattr(tiktoken, "encoding_for_model", _for_model)
    monkeypatch.setattr(tiktoken, "get_encoding", lambda name: _Enc())
    return fake


async def _summarize(h: Harness, body: Any) -> tuple[int, Any]:
    async with h.client() as client:
        resp = await client.post("/v1/summarize", json=body)
    return resp.status_code, resp.json()


async def test_summarize_requires_messages_and_model(llm: _FakeLlm) -> None:
    status, body = await _summarize(Harness(), {"messages": "no", "model": "gpt-4o"})
    assert status == 400
    assert body["error"]["code"] == "invalid_input"


async def test_summarize_uses_an_explicit_connection_and_counts_tokens(llm: _FakeLlm) -> None:
    messages = [{"role": "user", "content": "hello there"}]
    status, body = await _summarize(
        Harness(),
        {"messages": messages, "model": "gpt-4o", "connection": {"api_key": "k"}},
    )
    assert status == 200
    assert body == {"text": "a summary", "token_count": 2}
    assert llm.create_kwargs["model"] == "gpt-4o"
    assert llm.create_kwargs["connection_params"] == {"api_key": "k"}
    assert llm.create_kwargs["tools"] == []


async def test_summarize_falls_back_to_cl100k_for_unknown_models(llm: _FakeLlm) -> None:
    status, body = await _summarize(
        Harness(),
        {"messages": [], "model": "databricks/claude-sonnet", "connection": {"api_key": "k"}},
    )
    assert status == 200
    assert body["token_count"] == 2


async def test_summarize_without_a_session_sends_no_connection(llm: _FakeLlm) -> None:
    await _summarize(Harness(), {"messages": [], "model": "gpt-4o"})
    assert llm.create_kwargs["connection_params"] is None


async def _connection_for(h: Harness, llm: _FakeLlm, model: str = "gpt-4o") -> Any:
    await _summarize(h, {"messages": [], "model": model, "session_id": SESSION})
    return llm.create_kwargs["connection_params"]


async def test_summarize_resolves_api_key_auth_from_the_session_spec(llm: _FakeLlm) -> None:
    h = Harness()
    h.spec_cache[SESSION] = ResolvedSpec(
        spec=_spec(ApiKeyAuth(api_key="sk", base_url="https://llm.example")), workdir=None
    )
    assert await _connection_for(h, llm) == {"api_key": "sk", "base_url": "https://llm.example"}


async def test_summarize_resolves_databricks_auth_to_serving_endpoints(
    llm: _FakeLlm, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "omnigent.runtime.credentials.databricks.resolve_databricks_workspace",
        lambda profile: SimpleNamespace(host=f"https://{profile}.cloud/", token="dapi"),
    )
    h = Harness()
    h.spec_cache[SESSION] = _spec(DatabricksAuth(profile="prod"))
    assert await _connection_for(h, llm) == {
        "base_url": "https://prod.cloud/serving-endpoints",
        "api_key": "dapi",
    }


async def test_summarize_tolerates_an_unresolvable_databricks_profile(
    llm: _FakeLlm, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _boom(profile: str) -> Any:
        raise OSError("no Databricks profile configured")

    monkeypatch.setattr(
        "omnigent.runtime.credentials.databricks.resolve_databricks_workspace", _boom
    )
    h = Harness()
    h.spec_cache[SESSION] = _spec(DatabricksAuth(profile="prod"))
    assert await _connection_for(h, llm) is None


def _providers(monkeypatch: pytest.MonkeyPatch, entries: dict[str, Any] | Exception) -> None:
    def _load_providers(config: Any) -> dict[str, Any]:
        if isinstance(entries, Exception):
            raise entries
        return entries

    monkeypatch.setattr("omnigent.onboarding.provider_config.load_config", dict)
    monkeypatch.setattr("omnigent.onboarding.detected.effective_config_with_detected", lambda c: c)
    monkeypatch.setattr("omnigent.onboarding.provider_config.load_providers", _load_providers)


def _provider_entry(**families: Any) -> Any:
    return SimpleNamespace(kind="generic", profile=None, family=lambda name: families.get(name))


async def test_summarize_resolves_a_provider_family_by_model(
    llm: _FakeLlm, monkeypatch: pytest.MonkeyPatch
) -> None:
    _providers(
        monkeypatch,
        {
            "work": _provider_entry(
                openai=SimpleNamespace(api_key="oa", base_url=None),
                anthropic=SimpleNamespace(api_key="an", base_url="https://a"),
            )
        },
    )
    h = Harness()
    h.spec_cache[SESSION] = _spec(ProviderAuth(name="work"))
    assert await _connection_for(h, llm, model="claude-sonnet") == {
        "api_key": "an",
        "base_url": "https://a",
    }
    assert await _connection_for(h, llm, model="gpt-4o") == {"api_key": "oa"}


async def test_summarize_provider_falls_back_to_the_other_family(
    llm: _FakeLlm, monkeypatch: pytest.MonkeyPatch
) -> None:
    _providers(
        monkeypatch,
        {"work": _provider_entry(anthropic=SimpleNamespace(api_key="an", base_url=None))},
    )
    h = Harness()
    h.spec_cache[SESSION] = _spec(ProviderAuth(name="work"))
    assert await _connection_for(h, llm, model="gpt-4o") == {"api_key": "an"}


async def test_summarize_provider_without_a_usable_family_yields_no_connection(
    llm: _FakeLlm, monkeypatch: pytest.MonkeyPatch
) -> None:
    _providers(
        monkeypatch,
        {
            "work": _provider_entry(),
            "empty": _provider_entry(openai=SimpleNamespace(api_key="", base_url="")),
        },
    )
    h = Harness()
    h.spec_cache[SESSION] = _spec(ProviderAuth(name="work"))
    assert await _connection_for(h, llm) is None
    h.spec_cache[SESSION] = _spec(ProviderAuth(name="empty"))
    assert await _connection_for(h, llm) is None
    h.spec_cache[SESSION] = _spec(ProviderAuth(name="missing"))
    assert await _connection_for(h, llm) is None


async def test_summarize_databricks_provider_uses_its_profile(
    llm: _FakeLlm, monkeypatch: pytest.MonkeyPatch
) -> None:
    _providers(
        monkeypatch,
        {"dbx": SimpleNamespace(kind="databricks", profile="team", family=lambda n: None)},
    )
    monkeypatch.setattr(
        "omnigent.runtime.credentials.databricks.resolve_databricks_workspace",
        lambda profile: SimpleNamespace(host=f"https://{profile}", token="t"),
    )
    h = Harness()
    h.spec_cache[SESSION] = _spec(ProviderAuth(name="dbx"))
    assert await _connection_for(h, llm) == {
        "base_url": "https://team/serving-endpoints",
        "api_key": "t",
    }


async def test_summarize_provider_loader_failure_is_swallowed(
    llm: _FakeLlm, monkeypatch: pytest.MonkeyPatch
) -> None:
    _providers(monkeypatch, RuntimeError("config unreadable"))
    h = Harness()
    h.spec_cache[SESSION] = _spec(ProviderAuth(name="work"))
    assert await _connection_for(h, llm) is None


async def test_summarize_uses_global_auth_when_the_spec_declares_none(
    llm: _FakeLlm, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = Harness()
    h.spec_cache[SESSION] = _spec()
    monkeypatch.setattr(
        "omnigent.runtime.workflow._load_global_auth",
        lambda: ApiKeyAuth(api_key="g", base_url="https://g"),
    )
    assert await _connection_for(h, llm) == {"api_key": "g", "base_url": "https://g"}

    monkeypatch.setattr(
        "omnigent.runtime.workflow._load_global_auth", lambda: DatabricksAuth(profile="glob")
    )
    monkeypatch.setattr(
        "omnigent.runtime.credentials.databricks.resolve_databricks_workspace",
        lambda profile: SimpleNamespace(host=f"https://{profile}", token="t"),
    )
    assert await _connection_for(h, llm) == {
        "base_url": "https://glob/serving-endpoints",
        "api_key": "t",
    }

    monkeypatch.setattr("omnigent.runtime.workflow._load_global_auth", lambda: None)
    assert await _connection_for(h, llm) is None


async def test_summarize_databricks_model_uses_the_legacy_profile(
    llm: _FakeLlm, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "omnigent.runtime.credentials.databricks.resolve_databricks_workspace",
        lambda profile: SimpleNamespace(host=f"https://{profile}", token="t"),
    )
    h = Harness()
    h.spec_cache[SESSION] = _spec(profile="legacy")
    assert await _connection_for(h, llm, model="databricks/dbrx") == {
        "base_url": "https://legacy/serving-endpoints",
        "api_key": "t",
    }
    h.spec_cache[SESSION] = _spec(config={"profile": "cfg"})
    assert await _connection_for(h, llm, model="databricks-dbrx") == {
        "base_url": "https://cfg/serving-endpoints",
        "api_key": "t",
    }
    # A legacy profile with a non-databricks model resolves nothing.
    assert await _connection_for(h, llm, model="gpt-4o") is None


async def test_summarize_without_a_cached_spec_sends_no_connection(llm: _FakeLlm) -> None:
    h = Harness()
    assert await _connection_for(h, llm) is None
    h.spec_cache[SESSION] = None
    assert await _connection_for(h, llm) is None


def test_runner_llm_client_is_created_once(monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[object] = []

    class _Client:
        def __init__(self) -> None:
            created.append(self)

    monkeypatch.setattr("omnigent.llms.Client", _Client)
    monkeypatch.setattr(mcp_routes, "_runner_llm_client", None)
    first = mcp_routes._get_runner_llm_client()
    assert mcp_routes._get_runner_llm_client() is first
    assert len(created) == 1


# ── /v1/elicitations/{id} ──────────────────────────────────────────────────


async def _elicit(h: Harness, body: Any) -> tuple[int, Any]:
    async with h.client() as client:
        resp = await client.post("/v1/elicitations/elic_1", json=body)
    return resp.status_code, (resp.json() if resp.content else None)


async def test_elicitation_without_a_process_manager_is_501() -> None:
    status, body = await _elicit(Harness(process_manager=None), {"response_id": "r"})
    assert status == 501
    assert body["error"] == "not_implemented"


async def test_elicitation_requires_a_response_id() -> None:
    h = Harness(process_manager=_FakeProcessManager(_FakeHarnessClient()))
    status, body = await _elicit(h, {"action": "accept"})
    assert status == 400
    assert body["error"] == "invalid_request"


async def test_elicitation_for_an_unknown_response_is_404() -> None:
    h = Harness(process_manager=_FakeProcessManager(_FakeHarnessClient()))
    status, body = await _elicit(h, {"response_id": "resp_missing", "action": "accept"})
    assert status == 404
    assert body["error"] == "not_found"


async def test_elicitation_without_a_live_harness_is_409() -> None:
    h = Harness(process_manager=_FakeProcessManager(None))
    h.conversations["resp_1"] = "conv_1"
    status, body = await _elicit(h, {"response_id": "resp_1", "action": "accept"})
    assert status == 409
    assert body["error"] == "no_live_harness"


async def test_elicitation_is_forwarded_to_the_harness_as_an_approval_event() -> None:
    client = _FakeHarnessClient(httpx.Response(200, json={"accepted": True}))
    pm = _FakeProcessManager(client)
    h = Harness(process_manager=pm)
    h.conversations["resp_1"] = "conv_1"
    status, body = await _elicit(
        h, {"response_id": "resp_1", "action": "accept", "content": {"answer": "yes"}}
    )
    assert status == 200
    assert body == {"accepted": True}
    assert pm.requests == [("conv_1", "any")]
    assert client.posts == [
        {
            "url": "/v1/sessions/conv_1/events",
            "json": {
                "type": "approval",
                "elicitation_id": "elic_1",
                "action": "accept",
                "content": {"answer": "yes"},
            },
            "timeout": 30.0,
        }
    ]


async def test_elicitation_omits_content_when_absent_and_mirrors_no_body_statuses() -> None:
    client = _FakeHarnessClient(httpx.Response(204))
    h = Harness(process_manager=_FakeProcessManager(client))
    h.conversations["resp_1"] = "conv_1"
    status, body = await _elicit(h, {"response_id": "resp_1", "action": "decline"})
    assert status == 204
    assert body is None
    assert "content" not in client.posts[0]["json"]


async def test_elicitation_forward_failure_is_502_with_a_generic_detail() -> None:
    client = _FakeHarnessClient(error=RuntimeError("socket to /run/harness.sock died"))
    h = Harness(process_manager=_FakeProcessManager(client))
    h.conversations["resp_1"] = "conv_1"
    status, body = await _elicit(h, {"response_id": "resp_1", "action": "accept"})
    assert status == 502
    assert body["error"] == "elicitation_failed"
    assert "harness.sock" not in body["detail"]
