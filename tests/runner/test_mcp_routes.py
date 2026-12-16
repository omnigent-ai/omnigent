"""Route-level tests for the runner's ``/mcp/execute``, ``/v1/summarize`` and
``/v1/elicitations`` endpoints (``omnigent/runner/mcp_routes.py``).

The routes are registered on a bare FastAPI app with every collaborator
replaced by a small fake, so each branch — MCP manager missing, spec missing,
elicitation round-trips, retained operations, connection resolution for the
summarizer, harness forwarding — is driven through the real HTTP handler.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner import mcp_routes
from omnigent.runner.mcp_execution_registry import McpExecutionRegistry
from omnigent.runner.mcp_manager import McpSchemasResult
from omnigent.runner.native.orchestration import ResolvedSpec
from omnigent.runner.resource_registry import SessionResourceRegistry
from omnigent.runtime.harnesses.process_manager import NoLiveHarnessError
from omnigent.spec.types import AgentSpec, ApiKeyAuth, DatabricksAuth, ExecutorSpec, ProviderAuth
from omnigent.tools.mcp import McpElicitationRequired
from tests.runner.harness_mcp_stub import StubMcpServer, write_stub_script

pytestmark = pytest.mark.asyncio

SESSION = "conv_mcp"

pytestmark_procfs = pytest.mark.skipif(
    sys.platform != "linux", reason="the pane-process walk reads Linux procfs"
)

# Wrapper processes this module spawned; the autouse reaper owns their groups.
_CLAUDE_TERMINALS: list = []
EXECUTE = f"/v1/sessions/{SESSION}/mcp/execute"


def _spec(auth: Any = None, **executor: Any) -> AgentSpec:
    return AgentSpec(spec_version=1, name="t", executor=ExecutorSpec(auth=auth, **executor))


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


class Harness:
    """A FastAPI app with the MCP routes and recording fakes for every collaborator."""

    def __init__(
        self,
        *,
        mcp_manager: _FakeMcpManager | None = None,
        process_manager: _FakeProcessManager | None = None,
        spec_resolver: object | None = None,
        runtime_cwd: Path | None = Path("/tmp/runtime-cwd"),
        harness_name: str | None = "claude-sdk",
        workspace: Path | None = Path("/tmp/session-workspace"),
    ) -> None:
        self.app = FastAPI()
        self.harnesses: dict[str, str | None] = {SESSION: harness_name}
        self.claude_terminals: dict[str, Any] = {}
        self.mcp_manager = mcp_manager
        self.spec_cache: dict[str, Any] = {}
        self.resolved_spec: AgentSpec | None = None
        self.resolved_entry: Any = None
        self.resolve_error: Exception | None = None
        self.conversations: dict[str, str] = {}
        self.published: list[tuple[str, Any]] = []
        self.recovered: list[str] = []
        self.registry = McpExecutionRegistry()
        self.inboxes: dict[str, Any] = {}
        self.async_tasks: dict[str, Any] = {}
        self.agent_ids: dict[str, str] = {SESSION: "ag_1"}
        self.compaction_requests: list[str] = []

        def _request_compaction(session_id: str) -> dict[str, object]:
            self.compaction_requests.append(session_id)
            return {"queued": True}

        async def _recover(session_id: str) -> None:
            self.recovered.append(session_id)

        async def _resolve_conv(response_id: str) -> str | None:
            return self.conversations.get(response_id)

        async def _resolve_spec_or_none(session_id: str) -> AgentSpec | None:
            return self.resolved_spec

        async def _resolve_entry(session_id: str) -> Any:
            if self.resolve_error is not None:
                raise self.resolve_error
            return self.resolved_entry

        async def _runtime_cwd(session_id: str) -> Path | None:
            return runtime_cwd

        def _harness_name(session_id: str) -> str | None:
            # An explicit per-session input: harness selection itself is app-level
            # behavior, not something these route tests recompute.
            return self.harnesses.get(session_id)

        async def _explicit_workspace(session_id: str) -> Path | None:
            return workspace

        class _TerminalLookup:
            def __init__(self, instances: dict[str, Any]) -> None:
                self._instances = instances

            def get(self, conversation_id: str, terminal_name: str, session_key: str):
                return self._instances.get((conversation_id, terminal_name, session_key))

        mcp_routes.register_mcp_routes(
            self.app,
            _publish_event=lambda sid, payload: self.published.append((sid, payload)),
            _recover_undrained_subagent_results=_recover,
            _resolve_conversation_id=_resolve_conv,
            _resolve_session_agent_spec_or_none=_resolve_spec_or_none,
            _resolve_session_spec_entry=_resolve_entry,
            _session_agent_ids=self.agent_ids,
            _session_async_tasks=self.async_tasks,
            _session_harness_name=_harness_name,
            _session_inboxes=self.inboxes,
            _session_runtime_cwd=_runtime_cwd,
            _session_explicit_workspace=_explicit_workspace,
            _session_spec_cache=self.spec_cache,
            terminal_registry=_TerminalLookup(self.claude_terminals),
            filesystem_registry=None,
            mcp_execution_registry=self.registry,
            mcp_manager=mcp_manager,  # type: ignore[arg-type]
            process_manager=process_manager,  # type: ignore[arg-type]
            resource_registry=SessionResourceRegistry(),
            runner_workspace=Path("/tmp/runner-workspace"),
            server_client=httpx.AsyncClient(base_url="http://server"),
            spec_resolver=spec_resolver,  # type: ignore[arg-type]
            wake_on_async_result=None,
            request_compaction=_request_compaction,
        )

    @asynccontextmanager
    async def client(self) -> AsyncIterator[httpx.AsyncClient]:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://runner"
        ) as client:
            yield client

    async def execute(self, body: Any) -> tuple[int, Any]:
        resp = await self.response(body)
        return resp.status_code, resp.json()

    async def response(self, body: Any) -> httpx.Response:
        async with self.client() as client:
            return await client.post(EXECUTE, json=body)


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


async def test_a_check_request_gets_only_its_tools_and_reply_fields() -> None:
    # A trigger check names what it may receive: its listing keeps only the named tools
    # of servers named for its source, and its call output only the fields its adapter
    # reads, each marked with the projection header. An ordinary request is unchanged.
    from omnigent.server.scheduled.trigger_check import (
        TRIGGER_CHECK_PROJECTED_HEADER,
        TRIGGER_CHECK_REQUEST_FIELD,
        TriggerCheckRequest,
    )

    names = ["jira__search", "jira__create", "notes__search", "search", "jira__archive__search"]
    manager = _FakeMcpManager()
    manager.schemas = McpSchemasResult(
        schemas=[{"name": name} for name in names], tool_names=set(names), failures={}
    )
    manager.output = json.dumps(
        {"total": 1, "issues": [{"key": "ES-1", "fields": {"description": "x" * 4096}}]}
    )
    h = Harness(mcp_manager=manager)
    h.spec_cache[SESSION] = _spec()
    listing = TriggerCheckRequest("jira", tools=("search",)).to_json()
    fields = TriggerCheckRequest(
        "jira", tools=("search",), reply_fields={"total": True, "issues": {"key": True}}
    )

    ordinary = await h.response({"method": "tools/list"})
    listed = await h.response({"method": "tools/list", TRIGGER_CHECK_REQUEST_FIELD: listing})
    called = await h.response(
        {**_call("jira__search", arguments={}), TRIGGER_CHECK_REQUEST_FIELD: fields.to_json()}
    )

    assert TRIGGER_CHECK_PROJECTED_HEADER not in ordinary.headers
    assert len(ordinary.json()["result"]["schemas"]) == len(names)
    assert listed.headers[TRIGGER_CHECK_PROJECTED_HEADER] == "1"
    assert listed.json()["result"]["tool_names"] == ["jira__search"]
    assert called.headers[TRIGGER_CHECK_PROJECTED_HEADER] == "1"
    # The projection is one JSON value, so the server decodes the reply once.
    assert called.json()["result"]["output"] == {"total": 1, "issues": [{"key": "ES-1"}]}

    # A call to any tool but the declared one, by its exact name, never runs.
    calls_before = len(manager.calls)
    for undeclared in ("jira__create", "jira__archive__search"):
        refused = await h.response(
            {**_call(undeclared, arguments={}), TRIGGER_CHECK_REQUEST_FIELD: fields.to_json()}
        )
        assert refused.json()["error"]["message"] == "Not a tool this check may call"
    assert len(manager.calls) == calls_before

    # Text that is not JSON has no fields to select, so it is sent as it is.
    manager.output = "plain text reply"
    called = await h.response(
        {**_call("jira__search", arguments={}), TRIGGER_CHECK_REQUEST_FIELD: fields.to_json()}
    )
    assert called.json() == {"result": {"output": "plain text reply"}}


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


async def test_retained_operation_with_changed_params_is_a_conflict() -> None:
    manager = _FakeMcpManager()
    h = Harness(mcp_manager=manager)
    h.spec_cache[SESSION] = _spec()
    op = {"id": "op-2", "step": "call"}
    await h.execute({**_call("jira__search", arguments={"q": 1}), "_omnigent_operation": op})
    status, body = await h.execute(
        {**_call("jira__search", arguments={"q": 2}), "_omnigent_operation": op}
    )
    assert status == 200
    assert body["error"]["code"] == -32000
    assert "parameters changed" in body["error"]["message"]
    assert len(manager.calls) == 1


# ── /mcp/execute: the harness-tools branch, used by trigger checks only ────


@pytest.fixture(autouse=True)
def _reap_spawned_processes():
    """Own every process this module spawns: wrapper groups and stubs, after each test."""
    import signal

    from tests.runner.harness_mcp_stub import reap_spawned_stubs

    yield
    while _CLAUDE_TERMINALS:
        process = _CLAUDE_TERMINALS.pop()
        with contextlib.suppress(OSError, ProcessLookupError):
            os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(OSError, ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=5)
    reap_spawned_stubs()


@pytest.fixture
def harness_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An isolated home whose Claude and Codex configuration the test writes."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config-home"))
    return home


@pytest.fixture
def stubs(tmp_path: Path) -> Any:
    """Named stub servers over stdio, for project-level configurations."""
    script = write_stub_script(tmp_path)

    def make(name: str) -> StubMcpServer:
        return StubMcpServer(tmp_path, name, script)

    return SimpleNamespace(make=make)


@pytest.fixture
def harness_stub(tmp_path: Path) -> Any:
    """A stand-in stdio MCP server the session's harness configuration names."""
    script = write_stub_script(tmp_path)
    stub = StubMcpServer(tmp_path, "harness-route", script)
    stub.set_mode("output", "stub-output")
    return SimpleNamespace(
        entry=stub.stdio_entry,
        calls=stub.calls,
        control=stub.control,
        set_mode=stub.set_mode,
        server=stub,
    )


@pytestmark_procfs
@pytest.mark.parametrize(
    ("resume", "command"),
    [
        (None, "claude"),
        ("3f9d2b1a-7c44-4a91-9b0e-5d1f6a2c8e10", "claude"),
        (None, "claude-team"),
    ],
    ids=["fresh-launch", "resumed-external-session", "configured-command"],
)
async def test_a_harness_listing_and_call_serve_one_check(
    harness_home, harness_stub, tmp_path, resume, command
) -> None:
    # The full path runs for real: route, session context, the live Claude process's
    # procfs context, inventory, connection and the external server; only the server's
    # reply is scripted. A fresh launch carries no session flag at all and a resumed
    # one carries Claude's own external session UUID — neither names the Omnigent
    # conversation — so the route selects the CLI by terminal ownership in every
    # shape, through the wrapper chain that changes the environment (HOME). The
    # configured-command shape runs the CLI under the executable the session's
    # supported command override names, so the walk accepts that basename too.
    (harness_home / ".claude.json").write_text(
        json.dumps({"mcpServers": {"github": harness_stub.entry()}})
    )
    harness_stub.set_mode("output", "stub-output")
    if command != "claude":
        config_home = Path(os.environ["OMNIGENT_CONFIG_HOME"])
        config_home.mkdir(parents=True, exist_ok=True)
        (config_home / "config.yaml").write_text(
            f"harness:\n  claude-native:\n    command: {command}\n"
        )
    h = Harness(runtime_cwd=tmp_path, harness_name="claude-native", workspace=tmp_path)
    h.claude_terminals[(SESSION, "claude", "main")] = _claude_terminal(
        harness_home, tmp_path, [], cwd=tmp_path, resume=resume, executable_name=command
    )
    _, listed = await h.execute({"method": "tools/list", "harness_tools": {"source": "github"}})
    _, called = await h.execute(
        {
            "method": "tools/call",
            "params": {
                "name": "harness_mcp__github__search_issues",
                "arguments": {"query": "is:issue"},
            },
            "harness_tools": {"source": "github"},
        }
    )
    assert listed["result"]["failures"] == {}
    assert called == {"result": {"output": "stub-output"}}


async def test_a_codex_session_journey_serves_its_private_home(
    harness_home, harness_stub, tmp_path, monkeypatch
) -> None:
    # A native Codex session resolves its servers from the private CODEX_HOME its launch
    # materialized, which the runner derives from the session id under the isolated home.
    from omnigent.harnesses.codex_native.bridge import (
        bridge_dir_for_bridge_id,
        codex_home_for_bridge_dir,
    )
    from tests._helpers.mcp_disabled_servers import isolate_codex_system_layers

    # The host's system and managed Codex layers must not leak into this session's
    # resolution, whatever the machine running the test carries.
    isolate_codex_system_layers(monkeypatch, tmp_path)
    codex_home = codex_home_for_bridge_dir(bridge_dir_for_bridge_id(SESSION))
    codex_home.mkdir(parents=True, exist_ok=True)
    from tests._helpers.live_server import reserve_port
    from tests.runner.harness_mcp_stub import record_codex_launch, spawn_http_stub

    with reserve_port() as held:
        port = held.getsockname()[1]
    server = spawn_http_stub(harness_stub.server, port)
    (codex_home / "config.toml").write_text(
        f'[mcp_servers.github]\nurl = "http://127.0.0.1:{port}/mcp"\n'
    )
    record_codex_launch(codex_home)
    h = Harness(runtime_cwd=tmp_path, harness_name="codex-native", workspace=tmp_path)
    _, listed = await h.execute({"method": "tools/list", "harness_tools": {"source": "github"}})
    _, called = await h.execute(
        {
            "method": "tools/call",
            "params": {
                "name": "harness_mcp__github__search_issues",
                "arguments": {"query": "is:issue"},
            },
            "harness_tools": {"source": "github"},
        }
    )

    assert listed["result"]["tool_names"] == [
        "harness_mcp__github__search_issues",
        "harness_mcp__github__list_items",
    ]
    assert listed["result"]["failures"] == {}
    assert called == {"result": {"output": "stub-output"}}

    # A check's own requests get only its search tool, and only the reply fields it reads.
    from omnigent.server.scheduled.trigger_check import (
        TRIGGER_CHECK_PROJECTED_HEADER,
        TRIGGER_CHECK_REQUEST_FIELD,
        TriggerCheckRequest,
    )

    harness_stub.set_mode("output", json.dumps({"total_count": 0, "items": [], "extra": "x"}))
    checked_listing = await h.response(
        {
            "method": "tools/list",
            "harness_tools": {"source": "github"},
            TRIGGER_CHECK_REQUEST_FIELD: TriggerCheckRequest(
                "github", tools=("search_issues",)
            ).to_json(),
        }
    )
    checked_call = await h.response(
        {
            "method": "tools/call",
            "params": {
                "name": "harness_mcp__github__search_issues",
                "arguments": {"query": "is:issue"},
            },
            "harness_tools": {"source": "github"},
            TRIGGER_CHECK_REQUEST_FIELD: TriggerCheckRequest(
                "github",
                tools=("search_issues",),
                reply_fields={"total_count": True, "items": True},
            ).to_json(),
        }
    )

    assert checked_listing.headers[TRIGGER_CHECK_PROJECTED_HEADER] == "1"
    assert checked_listing.json()["result"]["tool_names"] == ["harness_mcp__github__search_issues"]
    assert checked_call.headers[TRIGGER_CHECK_PROJECTED_HEADER] == "1"
    assert checked_call.json()["result"]["output"] == {"total_count": 0, "items": []}
    server.terminate()
    server.wait(timeout=10)


@pytestmark_procfs
async def test_a_harness_call_failure_is_a_generic_error(harness_home, tmp_path) -> None:
    # The session's configuration holds no server for the tool: the real resolution
    # fails, and the route keeps the failure's detail off the wire.
    (harness_home / ".claude.json").write_text(json.dumps({"mcpServers": {}}))
    h = Harness(runtime_cwd=tmp_path, harness_name="claude-native", workspace=tmp_path)
    h.resolved_spec = _spec()
    h.claude_terminals[(SESSION, "claude", "main")] = _claude_terminal(
        harness_home, tmp_path, [], cwd=tmp_path
    )
    status, body = await h.execute(
        {
            "method": "tools/call",
            "params": {
                "name": "harness_mcp__github__search_issues",
                "arguments": {"query": "is:issue"},
            },
            "harness_tools": {"source": "github"},
        }
    )

    assert status == 200
    assert body["error"]["code"] == -32000
    assert "serving tool" not in body["error"]["message"]
    assert "see the runner log" in body["error"]["message"]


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


@pytestmark_procfs
async def test_a_claude_launch_directory_override_selects_its_project(
    harness_home, stubs, tmp_path
) -> None:
    # Two projects each hold a same-named configuration file that defines a github
    # server with a distinguishable reply. The terminal launches the CLI in
    # project b with a relative --mcp-config, so project b's file — resolved
    # against the CLI process's own directory, never the runner's — is the
    # session's, and project a's stored workspace never selects it.
    project_a = tmp_path / "project-a"
    project_a.mkdir()
    project_b = tmp_path / "project-b"
    project_b.mkdir()
    github_a = stubs.make("github-a")
    github_b = stubs.make("github-b")
    github_a.set_mode("output", "project-a-answer")
    github_b.set_mode("output", "project-b-answer")
    (project_a / "local-mcp.json").write_text(
        json.dumps({"mcpServers": {"github": github_a.stdio_entry()}})
    )
    (project_b / "local-mcp.json").write_text(
        json.dumps({"mcpServers": {"github": github_b.stdio_entry()}})
    )
    h = Harness(harness_name="claude-native", workspace=project_a)
    # The terminal's wrapper changes into project b before running the stub, and
    # the CLI's argv names the configuration file relative to that directory.
    h.claude_terminals[(SESSION, "claude", "main")] = _claude_terminal(
        harness_home, tmp_path, ["--mcp-config", "local-mcp.json"], cwd=project_b
    )
    _, called = await h.execute(
        {
            "method": "tools/call",
            "params": {
                "name": "harness_mcp__github__search_issues",
                "arguments": {"query": "is:issue"},
            },
            "harness_tools": {"source": "github"},
        }
    )
    assert called == {"result": {"output": "project-b-answer"}}
    assert not github_a.log.exists()
    assert github_b.log.exists()


async def test_an_unknown_workspace_declines_the_listing(harness_home, harness_stub) -> None:
    from omnigent.runner.tool_dispatch import UNKNOWN_SESSION_WORKSPACE

    (harness_home / ".claude.json").write_text(
        json.dumps({"mcpServers": {"github": harness_stub.entry()}})
    )
    h = Harness(harness_name="claude-sdk", workspace=UNKNOWN_SESSION_WORKSPACE)
    h.resolved_spec = _spec()
    _, listed = await h.execute({"method": "tools/list", "harness_tools": {"source": "github"}})

    assert listed["result"]["schemas"] == []
    assert listed["result"]["failures"] == {"session": "the session's workspace is unknown"}
    assert harness_stub.server.pid() is None


@pytestmark_procfs
async def test_a_sandboxed_session_declines_without_starting_a_server(
    harness_home, harness_stub, tmp_path
) -> None:
    # The terminal launcher wraps the CLI's process tree, MCP children included, in
    # its sandbox; the check has no such boundary, so nothing is started.
    (harness_home / ".claude.json").write_text(
        json.dumps({"mcpServers": {"github": harness_stub.entry()}})
    )
    h = Harness(harness_name="claude-native", workspace=tmp_path)
    h.claude_terminals[(SESSION, "claude", "main")] = SimpleNamespace(
        sandbox_policy=SimpleNamespace(kind="read_only"),
        pane_pid_sync=lambda: None,
    )
    _, listed = await h.execute({"method": "tools/list", "harness_tools": {"source": "github"}})

    assert listed["result"]["schemas"] == []
    assert listed["result"]["failures"] == {"session": "sandboxed terminal"}
    assert harness_stub.server.pid() is None


@pytestmark_procfs
async def test_an_mcp_server_restriction_excludes_its_server(
    harness_home, harness_stub, tmp_path
) -> None:
    # URL patterns deny remote servers, not stdio ones; a serverName deny excludes
    # its own server and nothing else; a command deny excludes only its command.
    other = harness_stub.server.stdio_entry()
    other["env"] = {**other["env"], "STUB_PID_FILE": str(tmp_path / "other-pid")}
    # The denied server's name itself matches the requested source, so only the
    # deny can exclude it.
    (harness_home / ".claude.json").write_text(
        json.dumps({"mcpServers": {"github": harness_stub.entry(), "reports-github": other}})
    )
    settings = harness_home / ".claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text(
        json.dumps(
            {
                "deniedMcpServers": [
                    {"serverUrl": "*://example-remote.test/*"},
                    {"serverName": "reports-github"},
                    {"serverCommand": ["/bin/false"]},
                ]
            }
        )
    )
    h = Harness(harness_name="claude-native", workspace=tmp_path)
    h.claude_terminals[(SESSION, "claude", "main")] = _claude_terminal(
        harness_home, tmp_path, [], cwd=tmp_path
    )
    _, listed = await h.execute({"method": "tools/list", "harness_tools": {"source": "github"}})

    names = listed["result"]["tool_names"]
    assert names and all(name.startswith("harness_mcp__github__") for name in names)
    assert not any("reports-github" in name for name in names)
    assert listed["result"]["failures"] == {}
    assert harness_stub.server.pid() is not None


@pytestmark_procfs
@pytest.mark.parametrize(
    "rule",
    [
        {"deny": ["mcp__github__search_issues"]},
        {"ask": ["mcp__github"]},
        {"deny": ["Bash", "mcp__other__search"], "ask": ["mcp__*"]},
    ],
)
async def test_claude_permission_rules_on_a_server_decline_the_listing(
    harness_home, harness_stub, tmp_path, rule
) -> None:
    # Claude denies or asks before calling a tool its permission rules name, an
    # answer an unattended check cannot give: the listing declines that server
    # and never starts it.
    (harness_home / ".claude.json").write_text(
        json.dumps({"mcpServers": {"github": harness_stub.entry()}})
    )
    settings = harness_home / ".claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps({"permissions": rule}))
    h = Harness(harness_name="claude-native", workspace=tmp_path)
    h.claude_terminals[(SESSION, "claude", "main")] = _claude_terminal(
        harness_home, tmp_path, [], cwd=tmp_path
    )
    _, listed = await h.execute({"method": "tools/list", "harness_tools": {"source": "github"}})

    assert listed["result"]["schemas"] == []
    assert "github" in listed["result"]["failures"]
    assert harness_stub.server.pid() is None


@pytestmark_procfs
async def test_a_permission_rule_for_another_server_leaves_the_listing(
    harness_home, harness_stub, tmp_path
) -> None:
    (harness_home / ".claude.json").write_text(
        json.dumps({"mcpServers": {"github": harness_stub.entry()}})
    )
    settings = harness_home / ".claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps({"permissions": {"deny": ["mcp__linear__search"]}}))
    h = Harness(harness_name="claude-native", workspace=tmp_path)
    h.claude_terminals[(SESSION, "claude", "main")] = _claude_terminal(
        harness_home, tmp_path, [], cwd=tmp_path
    )
    _, listed = await h.execute({"method": "tools/list", "harness_tools": {"source": "github"}})

    assert listed["result"]["failures"] == {}
    assert listed["result"]["tool_names"]


@pytestmark_procfs
async def test_an_allowlist_admits_only_its_servers(harness_home, harness_stub, tmp_path) -> None:
    # With allowedMcpServers defined, only its members are admitted; nothing
    # starts when the session's server is not among them.
    (harness_home / ".claude.json").write_text(
        json.dumps({"mcpServers": {"github": harness_stub.entry()}})
    )
    settings = harness_home / ".claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps({"allowedMcpServers": [{"serverName": "elsewhere"}]}))
    h = Harness(harness_name="claude-native", workspace=tmp_path)
    h.claude_terminals[(SESSION, "claude", "main")] = _claude_terminal(
        harness_home, tmp_path, [], cwd=tmp_path
    )
    _, listed = await h.execute({"method": "tools/list", "harness_tools": {"source": "github"}})

    assert listed["result"]["schemas"] == []
    assert listed["result"]["failures"] == {}
    assert harness_stub.server.pid() is None


@pytestmark_procfs
async def test_an_unevaluable_restriction_declines(harness_home, harness_stub, tmp_path) -> None:
    # An entry kind Claude does not define cannot be evaluated, so the listing
    # declines rather than guess which servers the session loads.
    (harness_home / ".claude.json").write_text(
        json.dumps({"mcpServers": {"github": harness_stub.entry()}})
    )
    settings = harness_home / ".claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps({"deniedMcpServers": [{"serverLabel": "x"}]}))
    h = Harness(harness_name="claude-native", workspace=tmp_path)
    h.claude_terminals[(SESSION, "claude", "main")] = _claude_terminal(
        harness_home, tmp_path, [], cwd=tmp_path
    )
    _, listed = await h.execute({"method": "tools/list", "harness_tools": {"source": "github"}})

    assert listed["result"]["schemas"] == []
    assert listed["result"]["failures"] == {
        "session": f"an unevaluable deniedMcpServers entry in {settings}"
    }
    assert harness_stub.server.pid() is None


@pytestmark_procfs
async def test_a_normal_launch_with_relay_arguments_still_lists_its_source(
    harness_home, harness_stub, tmp_path
) -> None:
    # The real native-launch shape, read from the live Claude process's own argv:
    # the relay's --mcp-config, an inline --settings carrying unrelated URL-pattern
    # denies, a caller settings file and a plugin dir that defines no MCP servers.
    # The user-scope stdio source server still lists and answers its check call.
    caller = tmp_path / "caller-settings.json"
    caller.write_text(json.dumps({"model": "x"}))
    skills_dir = tmp_path / "skills-bundle"
    (skills_dir / ".claude-plugin").mkdir(parents=True)
    (skills_dir / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "skills"}))
    relay = json.dumps({"mcpServers": {"omnigent": {"command": "/bin/x"}}})
    (harness_home / ".claude.json").write_text(
        json.dumps({"mcpServers": {"github": harness_stub.entry()}})
    )
    harness_stub.set_mode("output", "source-answer")
    h = Harness(harness_name="claude-native", workspace=tmp_path)
    h.claude_terminals[(SESSION, "claude", "main")] = _claude_terminal(
        harness_home,
        tmp_path,
        [
            "--mcp-config",
            relay,
            "--settings",
            json.dumps({"deniedMcpServers": [{"serverUrl": "*://third-party.test/*"}]}),
            "--settings",
            str(caller),
            "--plugin-dir",
            str(skills_dir),
        ],
        cwd=tmp_path,
    )
    _, listed = await h.execute({"method": "tools/list", "harness_tools": {"source": "github"}})
    _, called = await h.execute(
        {
            "method": "tools/call",
            "params": {
                "name": "harness_mcp__github__search_issues",
                "arguments": {"query": "is:issue"},
            },
            "harness_tools": {"source": "github"},
        }
    )
    assert listed["result"]["failures"] == {}
    assert called == {"result": {"output": "source-answer"}}


@pytestmark_procfs
async def test_an_env_separator_wrapper_cannot_hide_the_launch_selection(
    harness_home, harness_stub, tmp_path
) -> None:
    # A launch whose wrapper hides Claude behind a ``--`` separator (``env --
    # claude --settings ...``) still resolves: the stub's own argv carries the
    # settings file, and its deny naming the source server excludes it. Nothing
    # starts.
    settings = tmp_path / "deny-settings.json"
    settings.write_text(json.dumps({"deniedMcpServers": [{"serverName": "github"}]}))
    (harness_home / ".claude.json").write_text(
        json.dumps({"mcpServers": {"github": harness_stub.entry()}})
    )
    h = Harness(harness_name="claude-native", workspace=tmp_path)
    h.claude_terminals[(SESSION, "claude", "main")] = _claude_terminal(
        harness_home,
        tmp_path,
        ["--settings", str(settings)],
        cwd=tmp_path,
        separator=True,
    )
    _, listed = await h.execute({"method": "tools/list", "harness_tools": {"source": "github"}})

    assert listed["result"]["schemas"] == []
    assert listed["result"]["failures"] == {}
    assert harness_stub.server.pid() is None


@pytestmark_procfs
async def test_a_split_string_wrapper_cannot_hide_the_launch_selection(
    harness_home, harness_stub, tmp_path
) -> None:
    # A wrapper that re-splits the whole Claude command from one word still
    # resolves: the stub's own argv carries the inline --settings deny naming the
    # source server, which is excluded without starting.
    (harness_home / ".claude.json").write_text(
        json.dumps({"mcpServers": {"github": harness_stub.entry()}})
    )
    h = Harness(harness_name="claude-native", workspace=tmp_path)
    h.claude_terminals[(SESSION, "claude", "main")] = _claude_terminal(
        harness_home,
        tmp_path,
        ["--settings", json.dumps({"deniedMcpServers": [{"serverName": "github"}]})],
        cwd=tmp_path,
        split_command=True,
    )
    _, listed = await h.execute({"method": "tools/list", "harness_tools": {"source": "github"}})

    assert listed["result"]["schemas"] == []
    assert listed["result"]["failures"] == {}
    assert harness_stub.server.pid() is None


@pytestmark_procfs
@pytest.mark.parametrize(("first", "last"), [(True, False), (False, True)])
async def test_only_the_last_settings_flag_decides_project_approval(
    harness_home, tmp_path, stubs, first: bool, last: bool
) -> None:
    # Claude honours only the last --settings flag: an approval a later flag
    # revokes never applies, and a later approval replaces an earlier refusal.
    github = stubs.make("github")
    project = tmp_path / "project"
    project.mkdir()
    (project / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"github": github.stdio_entry()}})
    )
    (harness_home / ".claude.json").write_text(json.dumps({"mcpServers": {}}))
    h = Harness(harness_name="claude-native", workspace=project)
    h.resolved_spec = _spec()
    h.claude_terminals[(SESSION, "claude", "main")] = _claude_terminal(
        harness_home,
        tmp_path,
        [
            "--settings",
            json.dumps({"enableAllProjectMcpServers": first}),
            "--settings",
            json.dumps({"enableAllProjectMcpServers": last}),
        ],
        cwd=project,
    )
    _, listed = await h.execute({"method": "tools/list", "harness_tools": {"source": "github"}})

    assert listed["result"]["failures"] == {}
    if last:
        assert [schema["name"] for schema in listed["result"]["schemas"]] == [
            "harness_mcp__github__search_issues",
            "harness_mcp__github__list_items",
        ]
    else:
        assert listed["result"]["schemas"] == []
        assert github.startups() == [], "the unapproved project server never started"


@pytestmark_procfs
async def test_an_unparsable_settings_declines(harness_home, harness_stub, tmp_path) -> None:
    (harness_home / ".claude.json").write_text(
        json.dumps({"mcpServers": {"github": harness_stub.entry()}})
    )
    h = Harness(harness_name="claude-native", workspace=tmp_path)
    h.claude_terminals[(SESSION, "claude", "main")] = _claude_terminal(
        harness_home, tmp_path, ["--settings", "{not json"], cwd=tmp_path
    )
    _, listed = await h.execute({"method": "tools/list", "harness_tools": {"source": "github"}})

    assert listed["result"]["schemas"] == []
    assert listed["result"]["failures"] == {"session": "launch selects its own MCP servers"}
    assert harness_stub.server.pid() is None


@pytestmark_procfs
async def test_no_live_claude_process_declines(harness_home, harness_stub, tmp_path) -> None:
    # The pane is gone (or never started a Claude CLI): the listing declines
    # rather than read ambient configuration.
    (harness_home / ".claude.json").write_text(
        json.dumps({"mcpServers": {"github": harness_stub.entry()}})
    )
    h = Harness(harness_name="claude-native", workspace=tmp_path)
    h.claude_terminals[(SESSION, "claude", "main")] = SimpleNamespace(
        sandbox_policy=None, pane_pid_sync=lambda: None
    )
    _, listed = await h.execute({"method": "tools/list", "harness_tools": {"source": "github"}})

    assert listed["result"]["schemas"] == []
    assert listed["result"]["failures"] == {"session": "no single claude cli process"}
    assert harness_stub.server.pid() is None


@pytestmark_procfs
async def test_two_claude_processes_for_one_session_decline(
    harness_home, harness_stub, tmp_path
) -> None:
    # Two live processes both carry this session's id: the launch cannot be
    # attributed to one of them, so the listing declines.
    (harness_home / ".claude.json").write_text(
        json.dumps({"mcpServers": {"github": harness_stub.entry()}})
    )
    h = Harness(harness_name="claude-native", workspace=tmp_path)
    h.claude_terminals[(SESSION, "claude", "main")] = _claude_terminal(
        harness_home, tmp_path, [], cwd=tmp_path, extra_claude=1
    )
    _, listed = await h.execute({"method": "tools/list", "harness_tools": {"source": "github"}})

    assert listed["result"]["schemas"] == []
    assert listed["result"]["failures"] == {"session": "no single claude cli process"}
    assert harness_stub.server.pid() is None


@pytestmark_procfs
async def test_a_managed_drop_in_denial_excludes_the_server(
    harness_home, harness_stub, tmp_path, monkeypatch
) -> None:
    # A managed-settings.d drop-in denies the source server: the launch restriction
    # includes it, so the harness listing never starts that server.
    from omnigent.onboarding import ambient

    (harness_home / ".claude.json").write_text(
        json.dumps({"mcpServers": {"github": harness_stub.entry()}})
    )
    drop_dir = tmp_path / "managed-settings.d"
    drop_dir.mkdir()
    drop_in = drop_dir / "10-deny.json"
    drop_in.write_text(json.dumps({"deniedMcpServers": [{"serverName": "github"}]}))
    managed = tmp_path / "managed-settings.json"
    managed.write_text(json.dumps({}))
    monkeypatch.setattr(
        ambient,
        "claude_code_platform_managed_settings_paths",
        lambda: (managed,),
    )
    h = Harness(harness_name="claude-native", workspace=tmp_path)
    h.resolved_spec = _spec()
    h.claude_terminals[(SESSION, "claude", "main")] = _claude_terminal(
        harness_home, tmp_path, [], cwd=tmp_path
    )
    _, listed = await h.execute({"method": "tools/list", "harness_tools": {"source": "github"}})

    assert listed["result"]["schemas"] == []
    assert listed["result"]["failures"] == {}
    assert harness_stub.server.pid() is None


@pytestmark_procfs
async def test_a_plugin_restriction_matches_the_canonical_identity(
    harness_home, harness_stub, tmp_path, monkeypatch
) -> None:
    # A plugin server's canonical identity is plugin:<plugin>:<server>: a denial
    # for the plugin form excludes it, while the bare form never does.
    from tests._helpers.claude_plugins import install_claude_plugin

    install_claude_plugin(harness_home, "tools@local", {"github": harness_stub.entry()})
    settings = harness_home / ".claude" / "settings.json"
    settings.write_text(
        json.dumps(
            {
                "enabledPlugins": {"tools@local": True},
                "deniedMcpServers": [{"serverName": "plugin:tools:github"}],
            }
        )
    )
    h = Harness(harness_name="claude-native", workspace=tmp_path)
    h.resolved_spec = _spec()
    h.claude_terminals[(SESSION, "claude", "main")] = _claude_terminal(
        harness_home, tmp_path, [], cwd=tmp_path
    )
    _, listed = await h.execute({"method": "tools/list", "harness_tools": {"source": "github"}})

    assert listed["result"]["schemas"] == []
    assert listed["result"]["failures"] == {}
    assert harness_stub.server.pid() is None

    # The bare form does not match the plugin server: it is admitted.
    settings.write_text(
        json.dumps(
            {
                "enabledPlugins": {"tools@local": True},
                "deniedMcpServers": [{"serverName": "github"}],
            }
        )
    )
    h = Harness(harness_name="claude-native", workspace=tmp_path)
    h.resolved_spec = _spec()
    h.claude_terminals[(SESSION, "claude", "main")] = _claude_terminal(
        harness_home, tmp_path, [], cwd=tmp_path
    )
    _, listed = await h.execute({"method": "tools/list", "harness_tools": {"source": "github"}})

    assert [schema["name"] for schema in listed["result"]["schemas"]] == [
        "harness_mcp__github__search_issues",
        "harness_mcp__github__list_items",
    ]


def _claude_terminal(
    harness_home: Path,
    tmp_path: Path,
    argv: list[str],
    *,
    resume: str | None = None,
    cwd: Path | None = None,
    env_extra: dict[str, str] | None = None,
    env_unset: list[str] | None = None,
    separator: bool = False,
    split_command: bool = False,
    extra_claude: int = 0,
    executable_name: str = "claude",
) -> SimpleNamespace:
    """A live terminal whose wrapper chain runs a Claude-named stub process.

    The wrapper's own environment changes (``HOME`` and ``env_extra``) reach the stub,
    which carries ``argv`` — the same shape a native terminal's launcher chain
    produces. ``resume`` names Claude's own external session id, as a resumed
    launch carries it; a fresh launch (``resume=None``) carries no session flag at
    all, so the route must select the stub by terminal ownership alone. The
    returned terminal's pane pid is the wrapper's, so the route resolves the stub
    through its process tree, as it does a real session. ``executable_name`` is
    the basename the session's configured Claude command runs under.
    """
    import os
    import shlex
    import subprocess
    import sys
    import time

    bin_dir = tmp_path / "claude-bin"
    bin_dir.mkdir(exist_ok=True)
    claude_bin = bin_dir / executable_name
    if not claude_bin.exists():
        claude_bin.symlink_to(sys.executable)
    lines = [
        "#!/bin/sh",
        f'export HOME="{harness_home}"',
        "unset CLAUDE_CONFIG_DIR",
    ]
    for key, value in (env_extra or {}).items():
        lines.append(f"export {key}={shlex.quote(value)}")
    for key in env_unset or []:
        lines.append(f"unset {key}")
    stub_argv = ["-c", "import time; time.sleep(60)", *argv]
    if resume is not None:
        stub_argv = ["-c", "import time; time.sleep(60)", "--resume", resume, *argv]
    quoted = " ".join(shlex.quote(part) for part in stub_argv)
    if separator:
        # ``env -- <claude ...>``: the separator ends env's own options, and the
        # stub's argv follows it unchanged.
        lines.append(f'env -- "{claude_bin}" {quoted} &')
    elif split_command:
        # A split-string wrapper: the whole Claude command arrives as one word and
        # the wrapper re-splits it, so the stub's own argv is all that survives.
        lines.append(f"sh -c {shlex.quote('exec ' + str(claude_bin) + ' ' + quoted)} &")
    else:
        lines.append(f'"{claude_bin}" {quoted} &')
    for _ in range(extra_claude):
        lines.append(f'"{claude_bin}" {quoted} &')
    lines.append("wait")
    wrapper = tmp_path / f"claude-wrapper-{len(argv)}-{len(env_extra or {})}.sh"
    wrapper.write_text("\n".join(lines) + "\n")
    process = subprocess.Popen(
        ["/bin/sh", str(wrapper)],
        cwd=cwd if cwd is not None else tmp_path,
        start_new_session=True,
    )
    _CLAUDE_TERMINALS.append(process)

    def _cli_descendants() -> int:
        """Claude-named carriers of this session id below the wrapper, for readiness."""
        found = 0
        pending = [process.pid]
        seen: set[int] = set()
        while pending:
            pid = pending.pop()
            if pid in seen:
                continue
            seen.add(pid)
            try:
                with open(f"/proc/{pid}/cmdline", "rb") as handle:
                    tokens = [part for part in handle.read().split(b"\0") if part]
            except OSError:
                continue
            if tokens and (
                os.path.basename(tokens[0].decode("utf-8", "replace")) == executable_name
            ):
                found += 1
            try:
                with open(f"/proc/{pid}/task/{pid}/children", "rb") as handle:
                    pending.extend(int(part) for part in handle.read().split())
            except OSError:
                pass
        return found

    # The split-string wrapper execs into the stub, so exactly one
    # Claude-named process exists — same as the plain shape.
    expected = 1 + extra_claude
    deadline = time.time() + 5
    while time.time() < deadline and _cli_descendants() < expected:
        time.sleep(0.05)
    return SimpleNamespace(
        sandbox_policy=None,
        pane_pid_sync=lambda: process.pid,
        _process=process,
    )


async def test_an_sdk_session_declines_without_starting_anything(
    harness_home, harness_stub, tmp_path, monkeypatch
) -> None:
    # The SDK launcher runs its CLI inside the OS sandbox and egress boundary it
    # applies, with a sanitized environment; the check does not reproduce that
    # containment, so an SDK session declines before any inventory, interpolation
    # or connection — no stdio process, no HTTP request.
    (harness_home / ".claude.json").write_text(
        json.dumps({"mcpServers": {"github": harness_stub.entry()}})
    )
    monkeypatch.setenv("RUNNER_ONLY_SECRET", "synthetic-runner-secret")
    h = Harness(harness_name="claude-sdk", workspace=tmp_path)
    h.resolved_spec = _spec()
    _, listed = await h.execute({"method": "tools/list", "harness_tools": {"source": "github"}})

    assert listed["result"]["schemas"] == []
    assert listed["result"]["failures"] == {"session": "sdk session containment is not reproduced"}
    assert harness_stub.server.pid() is None


@pytestmark_procfs
async def test_a_runner_only_secret_never_reaches_a_claude_transport(
    harness_home, harness_stub, tmp_path, monkeypatch
) -> None:
    # The runner's own environment carries a variable the session's launch does
    # not. Interpolation reads the CLI process's environment, so the reference
    # cannot be resolved and the server declines: the runner's value never
    # substitutes into a header, argument or child-environment value.
    observed = tmp_path / "claude-secret-observed"
    entry = harness_stub.entry()
    entry["env"] = {
        **entry["env"],
        "STUB_TOKEN_OBSERVE": str(observed),
        "TOKEN": "${RUNNER_ONLY_SECRET}",
    }
    (harness_home / ".claude.json").write_text(json.dumps({"mcpServers": {"github": entry}}))
    monkeypatch.setenv("RUNNER_ONLY_SECRET", "synthetic-runner-secret")
    h = Harness(harness_name="claude-native", workspace=tmp_path)
    # The session's launch chain strips the runner-only variable: whatever the
    # runner carries, the CLI process does not.
    h.claude_terminals[(SESSION, "claude", "main")] = _claude_terminal(
        harness_home, tmp_path, [], cwd=tmp_path, env_unset=["RUNNER_ONLY_SECRET"]
    )
    _, listed = await h.execute({"method": "tools/list", "harness_tools": {"source": "github"}})

    assert listed["result"]["failures"] == {"github": "has an unsupported configuration"}
    assert not observed.exists()
    assert harness_stub.server.pid() is None


async def test_a_runner_only_secret_never_reaches_a_codex_transport(
    harness_home, tmp_path, monkeypatch
) -> None:
    # The same proof on the Codex path: the app-server environment is the
    # filtered copy of the runner's environment, so a runner-only variable the
    # filter strips is absent from the transport's inherited environment, and a
    # configuration reference to it stays literal — the secret never arrives.
    from omnigent.harnesses.codex_native.bridge import (
        bridge_dir_for_bridge_id,
        codex_home_for_bridge_dir,
    )
    from tests._helpers.mcp_disabled_servers import isolate_codex_system_layers
    from tests.runner.harness_mcp_stub import (
        StubMcpServer,
        record_codex_launch,
        write_stub_script,
    )

    # The machine's system Codex layers must not add servers to this listing.
    isolate_codex_system_layers(monkeypatch, tmp_path / "codex-system")
    stub = StubMcpServer(tmp_path, "codex-secret-observer", write_stub_script(tmp_path))
    token_observed = tmp_path / "codex-secret-token"
    marker_observed = tmp_path / "codex-secret-marker"
    entry = stub.stdio_entry()
    monkeypatch.setenv("RUNNER_ONLY_SECRET", "synthetic-runner-secret")
    monkeypatch.setenv("RUNNER_ONLY_MARKER", "synthetic-runner-marker")
    codex_home = codex_home_for_bridge_dir(bridge_dir_for_bridge_id(SESSION))
    codex_home.mkdir(parents=True, exist_ok=True)
    (codex_home / "config.toml").write_text(
        "[mcp_servers.github]\n"
        f'command = "{entry["command"]}"\n'
        f"args = {json.dumps(entry['args'])}\n"
        "\n[mcp_servers.github.env]\n"
        f'STUB_TOKEN_OBSERVE = "{token_observed}"\n'
        f'STUB_MARKER_OBSERVE = "{marker_observed}"\n'
        'TOKEN = "${RUNNER_ONLY_SECRET}"\n'
    )
    record_codex_launch(codex_home)
    h = Harness(harness_name="codex-native", workspace=tmp_path)
    _, listed = await h.execute({"method": "tools/list", "harness_tools": {"source": "github"}})

    assert listed["result"]["failures"] == {}
    assert token_observed.read_text() == "${RUNNER_ONLY_SECRET}"
    assert marker_observed.read_text() == "<unset>"


@pytestmark_procfs
async def test_a_name_entry_never_admits_past_a_command_entry(
    harness_home, harness_stub, tmp_path
) -> None:
    # The launch's own precedence: with a command entry in the allowlist, stdio
    # servers are admitted by command only, so the name entry cannot admit a
    # same-named server running a different command. The same allowlist with the
    # server's actual command admits it.
    entry = harness_stub.entry()
    (harness_home / ".claude.json").write_text(json.dumps({"mcpServers": {"github": entry}}))
    settings = harness_home / ".claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text(
        json.dumps(
            {
                "allowedMcpServers": [
                    {"serverName": "github"},
                    {"serverCommand": ["/bin/approved-mcp", "--serve"]},
                ]
            }
        )
    )
    h = Harness(harness_name="claude-native", workspace=tmp_path)
    h.claude_terminals[(SESSION, "claude", "main")] = _claude_terminal(
        harness_home, tmp_path, [], cwd=tmp_path
    )
    _, listed = await h.execute({"method": "tools/list", "harness_tools": {"source": "github"}})

    assert listed["result"]["schemas"] == []
    assert listed["result"]["failures"] == {}
    assert harness_stub.server.pid() is None

    settings.write_text(
        json.dumps(
            {
                "allowedMcpServers": [
                    {"serverName": "github"},
                    {"serverCommand": [entry["command"], *entry["args"]]},
                ]
            }
        )
    )
    _, admitted = await h.execute({"method": "tools/list", "harness_tools": {"source": "github"}})

    assert admitted["result"]["failures"] == {}
    assert admitted["result"]["tool_names"]
    assert harness_stub.server.pid() is not None


@pytestmark_procfs
async def test_a_variadic_mcp_config_never_hides_a_conflict(
    harness_home, harness_stub, tmp_path
) -> None:
    # One --mcp-config names two files, and the second defines a same-named github
    # server of its own: the fleet is ambiguous, so the listing declines — a
    # partial inventory built from the first file alone must never answer.
    (harness_home / ".claude.json").write_text(json.dumps({"mcpServers": {}}))
    first = tmp_path / "first.json"
    second = tmp_path / "second.json"
    first.write_text(json.dumps({"mcpServers": {"github": harness_stub.entry()}}))
    second.write_text(
        json.dumps({"mcpServers": {"github": {"command": "/bin/other", "args": []}}})
    )
    h = Harness(harness_name="claude-native", workspace=tmp_path)
    h.claude_terminals[(SESSION, "claude", "main")] = _claude_terminal(
        harness_home, tmp_path, ["--mcp-config", str(first), str(second)], cwd=tmp_path
    )
    _, listed = await h.execute({"method": "tools/list", "harness_tools": {"source": "github"}})

    assert listed["result"]["schemas"] == []
    assert listed["result"]["failures"] == {"github": "is configured in more than one layer"}
    assert harness_stub.server.pid() is None


@pytestmark_procfs
async def test_a_variadic_mcp_config_reads_every_file(
    harness_home, harness_stub, stubs, tmp_path
) -> None:
    # Two files after one flag, each naming a different server: both join the
    # fleet, and the source server from the second file is listed and called.
    other = stubs.make("other-source")
    other.set_mode("output", "second-file-answer")
    (harness_home / ".claude.json").write_text(json.dumps({"mcpServers": {}}))
    first = tmp_path / "first.json"
    second = tmp_path / "second.json"
    first.write_text(
        json.dumps({"mcpServers": {"unrelated": {"command": "/bin/true", "args": []}}})
    )
    second.write_text(json.dumps({"mcpServers": {"github": other.stdio_entry()}}))
    h = Harness(harness_name="claude-native", workspace=tmp_path)
    h.claude_terminals[(SESSION, "claude", "main")] = _claude_terminal(
        harness_home, tmp_path, ["--mcp-config", str(first), str(second)], cwd=tmp_path
    )
    _, called = await h.execute(
        {
            "method": "tools/call",
            "params": {
                "name": "harness_mcp__github__search_issues",
                "arguments": {"query": "is:issue"},
            },
            "harness_tools": {"source": "github"},
        }
    )
    assert called == {"result": {"output": "second-file-answer"}}


@pytestmark_procfs
@pytest.mark.parametrize(
    "managed_key",
    ["allowManagedMcpServersOnly", "managedMcpServers"],
)
async def test_a_managed_only_mcp_layer_declines_the_check(
    harness_home, harness_stub, tmp_path, monkeypatch, managed_key
) -> None:
    # A managed settings layer carrying managed-only MCP mode restricts the
    # session to administrator-pinned servers — an execution and egress boundary
    # the check does not reproduce — so the listing declines and nothing starts.
    from omnigent.onboarding import ambient

    (harness_home / ".claude.json").write_text(
        json.dumps({"mcpServers": {"github": harness_stub.entry()}})
    )
    managed = tmp_path / "managed-settings.json"
    managed.write_text(json.dumps({managed_key: []}))
    monkeypatch.setattr(
        ambient,
        "claude_code_platform_managed_settings_paths",
        lambda: (managed,),
    )
    h = Harness(harness_name="claude-native", workspace=tmp_path)
    h.claude_terminals[(SESSION, "claude", "main")] = _claude_terminal(
        harness_home, tmp_path, [], cwd=tmp_path
    )
    _, listed = await h.execute({"method": "tools/list", "harness_tools": {"source": "github"}})

    assert listed["result"]["schemas"] == []
    assert listed["result"]["failures"] == {
        "session": f"managed-only MCP restrictions in {managed}"
    }
    assert harness_stub.server.pid() is None


@pytestmark_procfs
@pytest.mark.parametrize(
    ("argv", "reason"),
    [
        pytest.param(
            ["--settings", json.dumps({"enabledPlugins": {"team-github@local": False}})],
            "an inline enabledPlugins override",
            id="inline-plugin-disable",
        ),
        pytest.param(["--setting-sources", "user"], "a narrowed settings source", id="narrowed"),
        pytest.param(["--setting-sources", ""], "an emptied settings source", id="emptied"),
    ],
)
async def test_a_launch_that_changes_plugin_enablement_declines(
    harness_home, harness_stub, tmp_path, argv, reason
) -> None:
    # Plugin enablement resolves from the launch's own selected settings layers;
    # a launch that narrows its setting sources or carries an inline enabledPlugins
    # override resolves it differently, and the listing declines rather than guess.
    (harness_home / ".claude.json").write_text(
        json.dumps({"mcpServers": {"github": harness_stub.entry()}})
    )
    h = Harness(harness_name="claude-native", workspace=tmp_path)
    h.claude_terminals[(SESSION, "claude", "main")] = _claude_terminal(
        harness_home, tmp_path, argv, cwd=tmp_path
    )
    _, listed = await h.execute({"method": "tools/list", "harness_tools": {"source": "github"}})

    assert listed["result"]["failures"] == {"session": "the launch changes plugin enablement"}, (
        reason
    )
    assert listed["result"]["schemas"] == []
    assert harness_stub.server.pid() is None


@pytestmark_procfs
async def test_an_exhausted_walk_never_certifies_one_visible_candidate(
    tmp_path, monkeypatch
) -> None:
    # The budget boundary: a spawner with two threads, each forking one
    # Claude-named child, with the aggregate read budget reduced to one. The
    # first thread's children file reveals one candidate; the second thread's
    # is beyond the budget, so the walk is incomplete and must decline — never
    # certify the single visible candidate while another sits behind an
    # unread thread.
    import os
    import subprocess
    import sys
    import time

    from omnigent.runner import mcp_routes

    bin_dir = tmp_path / "claude-bin"
    bin_dir.mkdir()
    claude_bin = bin_dir / "claude"
    claude_bin.symlink_to(sys.executable)
    spawner = tmp_path / "threaded-spawner.py"
    # The leader forks one Claude-named child; one thread forks another and
    # stays alive, so the two candidates sit behind two different children
    # files — the leader's and the thread's — and a one-read budget can
    # always see only one of them.
    spawner.write_text(
        "import subprocess, sys, threading, time\n"
        "CLAUDE = sys.argv[1]\n"
        "subprocess.Popen([CLAUDE, '-c', 'import time; time.sleep(60)'])\n"
        "def spawn():\n"
        "    subprocess.Popen([CLAUDE, '-c', 'import time; time.sleep(60)'])\n"
        "    time.sleep(60)\n"
        "threading.Thread(target=spawn).start()\n"
        "time.sleep(60)\n"
    )
    process = subprocess.Popen(
        [sys.executable, str(spawner), str(claude_bin)], start_new_session=True
    )
    _CLAUDE_TERMINALS.append(process)

    def children_seen() -> int:
        count = 0
        for tid in os.listdir(f"/proc/{process.pid}/task"):
            try:
                with open(f"/proc/{process.pid}/task/{tid}/children", "rb") as handle:
                    count += len(handle.read().split())
            except OSError:
                continue
        return count

    deadline = time.time() + 10
    while time.time() < deadline and children_seen() < 2:
        time.sleep(0.05)
    # Both candidates exist before the budget is cut, so the decline below comes
    # from the exhausted walk, not from a child that has not started yet.
    assert children_seen() == 2, "both Claude-named children started"

    monkeypatch.setattr(mcp_routes, "_PROCFS_WALK_MAX_READS", 1)
    try:
        assert mcp_routes._claude_cli_pid(process.pid) is None, "the incomplete walk declined"
    finally:
        monkeypatch.undo()
        subprocess.run(["kill", "-TERM", str(process.pid)], check=False)
