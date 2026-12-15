"""Tests for the MCP proxy's runner-execution detach signal."""

from __future__ import annotations

import asyncio
import json
from contextlib import suppress
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import APIRouter, FastAPI

from omnigent.entities.conversation import Conversation
from omnigent.policies.types import EvaluationContext, PolicyResult
from omnigent.runner import pending_approvals
from omnigent.runner.mcp_execution_registry import (
    MCP_OPERATION_ID_PARAM,
    RUNNER_MCP_EXECUTION_DETACHED_CODE,
    RUNNER_MCP_EXECUTION_DETACHED_MESSAGE,
)
from omnigent.runner.proxy_mcp_manager import ProxyMcpManager
from omnigent.server.routes import sessions as sessions_mod
from omnigent.server.routes._sessions import orchestration
from omnigent.server.routes.sessions import _handle_mcp_tools_call, routes_agent
from omnigent.server.routes.sessions.routes_agent import register_agent_routes
from omnigent.spec.types import AgentSpec, PolicyAction
from tests.runner.test_mcp_routes import Harness, _FakeMcpManager

_SESSION_ID = "conv_mcp_detach"


class _ConversationStore:
    def get_conversation(self, session_id: str) -> Conversation | None:
        if session_id != _SESSION_ID:
            return None
        return Conversation(
            id=_SESSION_ID,
            created_at=0,
            updated_at=0,
            root_conversation_id=_SESSION_ID,
            agent_id="agent_mcp_detach",
        )


class _AllowPolicyEngine:
    async def evaluate(self, ctx: EvaluationContext, **_kwargs: object) -> PolicyResult:
        del ctx
        return PolicyResult(action=PolicyAction.ALLOW)

    def apply_label_writes(self, set_labels: dict[str, str]) -> None:
        del set_labels


class _DisconnectedRunnerClient:
    async def post(self, *_args: object, **_kwargs: object) -> None:
        raise ConnectionError("tunnel closed before request completed")


@pytest.mark.asyncio
async def test_tunnel_disconnect_marks_retained_execution_as_detached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The runner can distinguish a reattachable disconnect from a tool error."""
    engine = _AllowPolicyEngine()
    monkeypatch.setattr(
        sessions_mod,
        "_load_agent_spec_for_session",
        lambda conv, agent_store: object(),
    )
    monkeypatch.setattr(
        sessions_mod,
        "_build_policy_engine_from_spec",
        lambda spec, session_id, conversation_store, conversation=None: engine,
    )

    async def _runner_client(session_id: str, runner_router: Any) -> Any:
        del session_id, runner_router
        return _DisconnectedRunnerClient()

    monkeypatch.setattr(sessions_mod, "_get_runner_client", _runner_client)

    response = await _handle_mcp_tools_call(
        rpc_id=7,
        session_id=_SESSION_ID,
        params={
            "name": "deployment__deploy",
            "arguments": {},
            MCP_OPERATION_ID_PARAM: "mcpop_detach",
        },
        conversation_store=_ConversationStore(),  # type: ignore[arg-type]
        agent_store=object(),  # type: ignore[arg-type]
        runner_router=object(),  # type: ignore[arg-type]
    )

    payload = json.loads(bytes(response.body))
    assert payload["id"] == 7
    assert payload["error"] == {
        "code": RUNNER_MCP_EXECUTION_DETACHED_CODE,
        "message": RUNNER_MCP_EXECUTION_DETACHED_MESSAGE,
    }


@pytest.fixture
async def reattach_stack(monkeypatch: pytest.MonkeyPatch):
    started, release = asyncio.Event(), asyncio.Event()

    class Manager(_FakeMcpManager):
        async def call_tool(self, spec, tool_name, arguments, *, session_id):
            self.calls.append((tool_name, arguments, session_id))
            started.set()
            await release.wait()
            return "original result"

    manager = Manager()
    runner = Harness(mcp_manager=manager)
    runner.spec_cache[_SESSION_ID] = AgentSpec(spec_version=1, name="reattach-test")
    app = FastAPI()
    router = APIRouter(prefix="/v1")
    register_agent_routes(
        router,
        conversation_store=_ConversationStore(),
        agent_store=object(),
        runner_router=object(),
    )
    app.include_router(router)
    engine = _AllowPolicyEngine()
    monkeypatch.setattr(
        sessions_mod, "_load_agent_spec_for_session", lambda *_: runner.spec_cache[_SESSION_ID]
    )
    monkeypatch.setattr(
        sessions_mod, "_build_policy_engine_from_spec", lambda *args, **kwargs: engine
    )
    monkeypatch.setattr(orchestration, "_tool_result_policy_may_fire", lambda *args: False)
    async with runner.client() as runner_client:

        async def get_runner(*args):
            return runner_client

        monkeypatch.setattr(sessions_mod, "_get_runner_client", get_runner)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://server"
        ) as server:
            try:
                yield runner, manager, server, runner_client, started, release
            finally:
                release.set()
                await runner.registry.cancel_session(_SESSION_ID)


@pytest.mark.asyncio
@pytest.mark.parametrize("loss", [502, "transport"])
@pytest.mark.parametrize(
    "phase", ["old-to-new", "new-to-old", "before-dispatch", "during", "completed"]
)
async def test_proxy_reattach_is_claimed_and_never_dispatches_again(reattach_stack, loss, phase):
    runner, manager, server, runner_client, started, release = reattach_stack
    call_path = f"/v1/sessions/{_SESSION_ID}/mcp"
    paths = []
    reached_reattach = asyncio.Event()

    async def old_server(body):
        # This server version drops operation metadata before forwarding.
        response = await runner_client.post(
            f"{call_path}/execute",
            json={
                "method": "tools/call",
                "params": {
                    "name": body["params"]["name"],
                    "arguments": body["params"]["arguments"],
                },
            },
        )
        return httpx.Response(
            200,
            json={
                "result": {
                    "content": [{"type": "text", "text": response.json()["result"]["output"]}]
                }
            },
        )

    async def respond(request):
        assert request.method == "POST"
        paths.append(request.url.path)
        body = json.loads(request.content)
        if len(paths) == 1:
            if phase != "during":
                release.set()
            if phase == "old-to-new":
                await old_server(body)
            elif phase == "during":
                dispatch = asyncio.create_task(server.post(call_path, json=body))
                await asyncio.wait_for(started.wait(), 2)
                dispatch.cancel()
                with suppress(asyncio.CancelledError):
                    await dispatch
            elif phase != "before-dispatch":
                response = await server.post(call_path, json=body)
                assert response.status_code == 200, response.text
            pending_approvals.notify_server_reconnect()
            if loss == "transport":
                raise httpx.ReadError("lost response", request=request)
            return httpx.Response(loss)
        reached_reattach.set()
        if phase == "new-to-old":
            if request.url.path == f"{call_path}/reattach":
                return httpx.Response(404)
            return await old_server(body)
        return await server.post(request.url.path, json=body)

    pending_approvals.reset_for_tests()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://gateway"
    ) as client:
        proxy = ProxyMcpManager(_SESSION_ID, client, execution_registry=runner.registry)
        task = asyncio.create_task(proxy.call_tool(None, "github__deploy", {}))
        try:
            if phase in {"old-to-new", "new-to-old", "before-dispatch"}:
                with pytest.raises(RuntimeError, match=r"[Cc]ompletion is unknown"):
                    await asyncio.wait_for(task, 3)
            else:
                await asyncio.wait_for(reached_reattach.wait(), 2)
                release.set()
                assert await asyncio.wait_for(task, 2) == "original result"
            expected = (
                [call_path]
                if phase in {"old-to-new", "before-dispatch"}
                else [call_path, f"{call_path}/reattach"]
            )
            assert paths == expected
            assert len(manager.calls) == (0 if phase == "before-dispatch" else 1)
        finally:
            release.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            pending_approvals.reset_for_tests()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "operation_id"),
    [
        ("tools/call", "mcpop_reserved"),
        ("tools/list", "mcpop_reserved"),
        pytest.param("tools/call", None, id="missing-operation-id"),
    ],
)
async def test_reattach_route_refuses_an_unstarted_operation(
    reattach_stack,
    monkeypatch: pytest.MonkeyPatch,
    method,
    operation_id,
):
    runner, manager, server, runner_client, _, _ = reattach_stack
    if operation_id is not None:
        runner.registry.retain_operation(_SESSION_ID, operation_id)
    params = {"name": "github__deploy", "arguments": {}}
    if operation_id is not None:
        params[MCP_OPERATION_ID_PARAM] = operation_id
    handle_call = AsyncMock(wraps=routes_agent._handle_mcp_tools_call)
    runner_post = AsyncMock(wraps=runner_client.post)
    monkeypatch.setattr(routes_agent, "_handle_mcp_tools_call", handle_call)
    monkeypatch.setattr(runner_client, "post", runner_post)
    response = await server.post(
        f"/v1/sessions/{_SESSION_ID}/mcp/reattach",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": method,
            "params": params,
        },
    )
    assert response.status_code == 200
    assert response.json()["error"]["code"] == -32097
    assert "not attached" in response.json()["error"]["message"].lower()
    assert manager.calls == []
    if operation_id is None:
        handle_call.assert_not_awaited()
        runner_post.assert_not_awaited()
