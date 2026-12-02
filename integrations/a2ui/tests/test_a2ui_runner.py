"""Runner-side A2UI tools: the server gate, the relay surface, and calls to the routes."""

from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from a2ui_helpers import agent_bundle

from omnigent.automations_availability import (
    A2UI_HEADER,
    NEGOTIATED_TOOL_GROUPS,
    without_a2ui_tools,
)
from omnigent.runner._entry import _AgentSpecCache, _resolve_agent_spec_from_server
from omnigent.runner.tool_dispatch import (
    build_native_relay_tool_schemas,
    execute_tool,
    should_dispatch_locally,
)
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.spec.parser import parse_tool_groups
from omnigent.spec.types import AgentSpec
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.tools import ToolManager
from omnigent_a2ui.protocol import CATALOG_ID
from omnigent_a2ui.runner import execute_a2ui_tool

pytestmark = pytest.mark.asyncio

SESSION = "4e92b5a0c0ee6db3f874f9c4a3f855a5"
NAMES = {"sys_a2ui_render", "sys_a2ui_delete"}
CREATE = {"version": "1.0", "createSurface": {"surfaceId": "booking", "catalogId": CATALOG_ID}}


def _registered(spec: AgentSpec) -> set[str]:
    return {schema["function"]["name"] for schema in ToolManager(spec).get_tool_schemas()}


def _a2ui_spec(**extra: Any) -> AgentSpec:
    return AgentSpec(
        spec_version=1, tool_groups=parse_tool_groups({"a2ui": True}, spawn=False), **extra
    )


async def test_the_relay_carries_the_tools_only_for_opted_in_agents() -> None:
    assert all(should_dispatch_locally(name) for name in NAMES)
    assert "a2ui" in NEGOTIATED_TOOL_GROUPS
    relayed = {schema["name"] for schema in build_native_relay_tool_schemas(_a2ui_spec())}
    assert relayed >= NAMES
    default = {
        schema["name"] for schema in build_native_relay_tool_schemas(AgentSpec(spec_version=1))
    }
    assert not NAMES & default
    stripped = without_a2ui_tools(_a2ui_spec(sub_agents=[_a2ui_spec(name="child")]))
    assert not NAMES & {schema["name"] for schema in build_native_relay_tool_schemas(stripped)}
    assert not NAMES & _registered(stripped.sub_agents[0])


async def test_the_runner_keeps_the_tools_only_when_the_server_turns_a2ui_on(
    tmp_path: Path,
) -> None:
    bundle = agent_bundle("a2ui-agent", tool_groups={"a2ui": True})
    gate_headers = [{A2UI_HEADER: "0"}, {A2UI_HEADER: "1"}, {}]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=bundle,
            headers={
                "X-Agent-Version": "1",
                "X-Agent-Session-Scoped": "true",
                **gate_headers.pop(0),
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server.test"
    ) as client:
        results = [
            await _resolve_agent_spec_from_server(
                client, _AgentSpecCache(tmp_path), "ag_a2ui", session_id="session"
            )
            for _ in range(3)
        ]
    assert [_registered(result.spec) >= NAMES for result in results] == [False, True, False]


def _mock(
    responses: list[httpx.Response] | Exception, seen: list[httpx.Request]
) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if isinstance(responses, Exception):
            raise responses
        return responses.pop(0)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://s")


async def _run(client: httpx.AsyncClient, tool: str, args: dict[str, Any], **kwargs: Any) -> Any:
    output = await execute_a2ui_tool(
        tool,
        json.dumps(args),
        server_client=client,
        conversation_id=SESSION,
        call_id=kwargs.get("call_id", "call_1"),
        invocation_id=kwargs.get("invocation_id", "inv_1"),
        agent_name=kwargs.get("agent_name", "my-agent"),
    )
    return json.loads(output)


def _op_id(invocation_id: str, call_id: str) -> str:
    return hashlib.sha256(f"{invocation_id}:{call_id}".encode()).hexdigest()


async def test_render_posts_the_batch_under_an_op_id_from_the_invocation_and_call() -> None:
    seen: list[httpx.Request] = []
    surfaces = [
        {"surface_id": "booking", "instance_id": "a" * 32, "revision": 1, "item_id": "b" * 32}
    ]
    async with _mock(
        [httpx.Response(200, json={"surfaces": surfaces, "waiter_id": None})], seen
    ) as client:
        result = await _run(client, "sys_a2ui_render", {"messages": [CREATE]})

    assert result == {"status": "rendered", "surfaces": surfaces}
    assert seen[0].url.path == f"/v1/sessions/{SESSION}/a2ui/render"
    assert json.loads(seen[0].content) == {
        "op_id": _op_id("inv_1", "call_1"),
        "messages": [CREATE],
        "owner_invocation_id": "inv_1",
        "wait": False,
        "producer": {"kind": "tool", "name": "my-agent"},
    }


async def test_a_call_without_an_id_gets_a_fresh_op_id_and_a_default_producer() -> None:
    seen: list[httpx.Request] = []
    async with _mock(
        [httpx.Response(200, json={"surfaces": [], "waiter_id": None})], seen
    ) as client:
        await _run(
            client, "sys_a2ui_render", {"messages": [CREATE]}, call_id=None, agent_name=None
        )

    body = json.loads(seen[0].content)
    assert len(body["op_id"]) == 32 and body["producer"] == {"kind": "tool", "name": "agent"}


async def test_delete_posts_the_surface_id() -> None:
    seen: list[httpx.Request] = []
    closed = {"instance_id": "a" * 32, "revision": 2, "item_id": "c" * 32}
    async with _mock([httpx.Response(200, json=closed)], seen) as client:
        result = await _run(client, "sys_a2ui_delete", {"surface_id": "booking"})

    assert result == {"status": "closed", "surface_id": "booking", **closed}
    assert seen[0].url.path == f"/v1/sessions/{SESSION}/a2ui/surfaces/close"
    assert json.loads(seen[0].content) == {
        "surface_id": "booking",
        "op_id": _op_id("inv_1", "call_1"),
    }


async def test_server_errors_become_tool_errors() -> None:
    error = {"code": "VALIDATION_FAILED", "surface_id": "booking", "path": "/0", "message": "bad"}
    seen: list[httpx.Request] = []
    async with _mock(
        [
            httpx.Response(422, json={"error": error}),
            httpx.Response(404, json={"detail": "Not Found"}),
        ],
        seen,
    ) as client:
        rejected = await _run(client, "sys_a2ui_render", {"messages": [CREATE]})
        disabled = await _run(client, "sys_a2ui_delete", {"surface_id": "booking"})

    assert rejected == {"error": error}
    assert disabled["error"]["code"] == "UNAVAILABLE"
    assert "not enabled" in disabled["error"]["message"]


async def test_transport_failures_become_unavailable() -> None:
    async with _mock(httpx.ConnectError("refused"), []) as client:
        result = await _run(client, "sys_a2ui_render", {"messages": [CREATE]})
    assert result["error"]["code"] == "UNAVAILABLE"


async def test_invalid_arguments_never_reach_the_server() -> None:
    seen: list[httpx.Request] = []
    async with _mock([], seen) as client:
        missing = await _run(client, "sys_a2ui_render", {"wait": True})
        wrong = await _run(client, "sys_a2ui_delete", {"surface_id": 3})
    assert missing["error"]["code"] == wrong["error"]["code"] == "VALIDATION_FAILED"
    assert seen == []


@pytest_asyncio.fixture()
async def server(db_uri: str, tmp_path: Path) -> AsyncIterator[httpx.AsyncClient]:
    """The real app in single-user mode, with A2UI on."""
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.create_conversation(conversation_id=SESSION)
    app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=conversations,
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
        feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": "a2ui"}),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


async def test_render_and_delete_against_the_real_routes(server: httpx.AsyncClient) -> None:
    async def call(tool: str, args: dict[str, Any], call_id: str) -> Any:
        output = await execute_tool(
            tool_name=tool,
            arguments=json.dumps(args),
            server_client=server,
            conversation_id=SESSION,
            agent_name="my-agent",
            call_id=call_id,
            invocation_id="inv_1",
        )
        return json.loads(output)

    rendered = await call("sys_a2ui_render", {"messages": [CREATE]}, "call_1")
    waited = await call("sys_a2ui_render", {"messages": [CREATE], "wait": True}, "call_2")
    closed = await call("sys_a2ui_delete", {"surface_id": "booking"}, "call_3")

    [surface] = rendered["surfaces"]
    assert rendered["status"] == "rendered" and surface["revision"] == 1
    assert waited["error"]["code"] == "WAIT_UNSUPPORTED"
    assert closed["status"] == "closed" and closed["instance_id"] == surface["instance_id"]


async def test_non_finite_numbers_are_refused_before_the_request() -> None:
    seen: list[httpx.Request] = []
    nan = {
        **CREATE,
        "createSurface": {**CREATE["createSurface"], "dataModel": {"v": float("nan")}},
    }
    async with _mock([], seen) as client:
        result = await _run(client, "sys_a2ui_render", {"messages": [nan]})

    assert result["error"]["code"] == "VALIDATION_FAILED" and seen == []


async def test_a_call_id_repeated_in_another_invocation_gets_another_op_id() -> None:
    # Some harnesses derive call ids from the call's content, so ids repeat.
    seen: list[httpx.Request] = []
    responses = [httpx.Response(200, json={"surfaces": [], "waiter_id": None})] * 2
    async with _mock(list(responses), seen) as client:
        await _run(client, "sys_a2ui_render", {"messages": [CREATE]}, invocation_id="inv_1")
        await _run(client, "sys_a2ui_render", {"messages": [CREATE]}, invocation_id="inv_2")

    first, second = (json.loads(request.content)["op_id"] for request in seen)
    assert first != second and len(first) == 64


async def test_an_oversized_body_comes_back_as_the_structured_error() -> None:
    error = {"code": "PAYLOAD_TOO_LARGE", "surface_id": None, "path": "", "message": "too big"}
    async with _mock([httpx.Response(413, json={"error": error})], []) as client:
        result = await _run(client, "sys_a2ui_render", {"messages": [CREATE]})

    assert result == {"error": error}
