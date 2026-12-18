"""Runner-side A2UI tools: the server gate, the relay surface, and calls to the routes."""

from __future__ import annotations

import asyncio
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
from omnigent.spec.types import AgentSpec, ExecutorSpec
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.tools import ToolManager
from omnigent_a2ui.protocol import CATALOG_ID, WAIT_HARD_CAP_S
from omnigent_a2ui.runner import (
    STILL_OPEN_DETAIL,
    WAIT_HTTP_SLACK_S,
    execute_a2ui_tool,
)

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
        harness=kwargs.get("harness"),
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
    buttonless = {
        "version": "1.0",
        "createSurface": {**CREATE["createSurface"], "surfaceId": "card"},
    }
    waited = await call("sys_a2ui_render", {"messages": [buttonless], "wait": True}, "call_2")
    closed = await call("sys_a2ui_delete", {"surface_id": "booking"}, "call_3")

    [surface] = rendered["surfaces"]
    assert rendered["status"] == "rendered" and surface["revision"] == 1
    # wait=true needs a Button the user can press.
    assert waited["error"]["code"] == "WAIT_UNREACHABLE"
    assert closed["status"] == "closed" and closed["instance_id"] == surface["instance_id"]


# ── wait=true ────────────────────────────────────────────────────

WAITER = "c" * 32
SURFACES = [{"surface_id": "booking", "instance_id": "a" * 32, "revision": 1, "item_id": "b" * 32}]
ACTION = {
    "action_id": "d" * 32,
    "surface_id": "booking",
    "instance_id": "a" * 32,
    "name": "go",
    "component_id": "go",
    "context": {"date": "2026-12-04"},
    "submitted_by": "alice@example.com",
    "summary": "alice@example.com submitted Booking",
}
WAITER_URL = f"/v1/sessions/{SESSION}/a2ui/waiters/{WAITER}"


def _rendered(waiter_id: str | None = WAITER) -> httpx.Response:
    return httpx.Response(200, json={"surfaces": SURFACES, "waiter_id": waiter_id})


def _collected() -> httpx.Response:
    return httpx.Response(200, json={"status": "action", "action": ACTION, "lease": 2})


@pytest.mark.parametrize(
    ("harness", "acknowledged"),
    [
        ("codex-native", True),
        ("native-codex", True),
        ("cursor-native", True),
        ("qwen-native", True),
        ("kiro-native", True),
        ("claude-native", False),
        ("opencode-native", False),
        (None, False),
    ],
    ids=["codex", "codex-alias", "cursor", "qwen", "kiro", "claude", "opencode", "sdk"],
)
async def test_wait_returns_the_users_action_as_the_tool_result(
    harness: str | None, acknowledged: bool
) -> None:
    seen: list[httpx.Request] = []
    responses = [_rendered(), _collected(), httpx.Response(200, json={"delivered": True})]
    async with _mock(responses, seen) as client:
        result = await _run(
            client,
            "sys_a2ui_render",
            {"messages": [CREATE], "wait": True, "wait_seconds": 30},
            harness=harness,
        )

    assert result == {"status": "action", "waiter_id": WAITER, "action": ACTION}
    assert json.loads(seen[0].content)["wait"] is True
    assert seen[1].url.path == f"{WAITER_URL}/wait"
    assert json.loads(seen[1].content) == {"timeout_s": 30}
    assert seen[1].extensions["timeout"]["read"] == 30 + WAIT_HTTP_SLACK_S
    # Only harnesses whose mirror never records the tool output acknowledge the
    # collector's claim; recovery finds the others' output in the transcript, even
    # from a call its turn abandoned.
    assert [request.url.path for request in seen[2:]] == (
        [f"{WAITER_URL}/ack"] if acknowledged else []
    )
    if acknowledged:
        assert json.loads(seen[2].content) == {"lease": 2}


async def test_a_failed_acknowledgement_still_returns_the_action() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/render"):
            return _rendered()
        if request.url.path.endswith("/wait"):
            return _collected()
        raise httpx.ConnectError("server restarting", request=request)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://s"
    ) as client:
        result = await _run(
            client,
            "sys_a2ui_render",
            {"messages": [CREATE], "wait": True},
            harness="codex-native",
        )

    # Recovery then looks for the result in the transcript; the waiter isn't released.
    assert result == {"status": "action", "waiter_id": WAITER, "action": ACTION}
    assert [request.url.path.rsplit("/", 1)[-1] for request in seen] == ["render", "wait", "ack"]


async def test_an_interrupt_during_the_acknowledgement_releases_the_waiter() -> None:
    seen: list[httpx.Request] = []
    acking = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/render"):
            return _rendered()
        if request.url.path.endswith("/wait"):
            return _collected()
        if request.url.path.endswith("/ack"):
            acking.set()
            await asyncio.Event().wait()
        return httpx.Response(200, json={"released": True, "redelivered_action_id": "d" * 32})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://s"
    ) as client:
        call = asyncio.create_task(
            _run(
                client,
                "sys_a2ui_render",
                {"messages": [CREATE], "wait": True},
                harness="codex-native",
            )
        )
        await asyncio.wait_for(acking.wait(), timeout=5)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call

    # The result won't reach the agent: the release takes back an ack the server
    # may have recorded, so the action goes as a message instead.
    assert seen[-1].url.path == f"{WAITER_URL}/release"
    assert json.loads(seen[-1].content) == {"reason": "interrupt", "lease": 2}


async def test_a_wait_that_ends_without_an_action_returns_still_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent_a2ui import runner

    # An instant render leaves the whole cap to the wait.
    monkeypatch.setattr(runner, "_clock", lambda: 1_000.0)
    seen: list[httpx.Request] = []
    responses = [_rendered(), httpx.Response(200, json={"status": "still_open", "action": None})]
    async with _mock(responses, seen) as client:
        result = await _run(client, "sys_a2ui_render", {"messages": [CREATE], "wait": True})

    assert result == {"status": "still_open", "detail": STILL_OPEN_DETAIL}
    assert json.loads(seen[1].content) == {"timeout_s": WAIT_HARD_CAP_S}
    assert len(seen) == 2


async def test_a_slow_render_leaves_the_whole_call_inside_the_native_tool_relay_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The relay can't extend its budget past the server hop, so the whole call must end first."""
    from omnigent.harnesses.claude_native import bridge
    from omnigent_a2ui import runner

    now = [1_000.0]
    monkeypatch.setattr(runner, "_clock", lambda: now[0])
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/render"):
            now[0] += 50.0  # The render took most of its own timeout.
            return _rendered()
        return httpx.Response(200, json={"status": "still_open", "action": None})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://s"
    ) as client:
        await _run(
            client,
            "sys_a2ui_render",
            {"messages": [CREATE], "wait": True, "wait_seconds": WAIT_HARD_CAP_S},
        )

    wait = seen[1]
    assert json.loads(wait.content) == {"timeout_s": WAIT_HARD_CAP_S - 50.0}
    # From the call's start, the render and the wait's HTTP deadline fit the relay.
    assert 50.0 + wait.extensions["timeout"]["read"] < bridge._TOOL_CALL_TIMEOUT_S


async def test_a_cancelled_wait_releases_the_waiter_and_stays_cancelled() -> None:
    seen: list[httpx.Request] = []
    waiting = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/render"):
            return _rendered()
        if request.url.path.endswith("/wait"):
            waiting.set()
            await asyncio.Event().wait()
        return httpx.Response(200, json={"released": True, "redelivered_action_id": None})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://s"
    ) as client:
        call = asyncio.create_task(
            _run(client, "sys_a2ui_render", {"messages": [CREATE], "wait": True})
        )
        await asyncio.wait_for(waiting.wait(), timeout=5)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call

    assert seen[-1].url.path == f"{WAITER_URL}/release"
    assert json.loads(seen[-1].content) == {"reason": "interrupt"}


async def test_a_failed_wait_releases_the_waiter_and_returns_still_open() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/render"):
            return _rendered()
        if request.url.path.endswith("/wait"):
            raise httpx.ReadTimeout("no answer", request=request)
        return httpx.Response(200, json={"released": True, "redelivered_action_id": None})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://s"
    ) as client:
        result = await _run(client, "sys_a2ui_render", {"messages": [CREATE], "wait": True})

    assert result == {"status": "still_open", "detail": STILL_OPEN_DETAIL}
    assert seen[-1].url.path == f"{WAITER_URL}/release"
    assert json.loads(seen[-1].content) == {"reason": "timeout"}


def _waiting_server(
    seen: list[httpx.Request], waiting: asyncio.Event | None = None
) -> httpx.AsyncClient:
    """Renders with a waiter; /wait answers still_open, or hangs once ``waiting`` is set."""

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        path = request.url.path
        if path.endswith("/render"):
            body = json.loads(request.content)
            return _rendered(waiter_id=WAITER if body["wait"] else None)
        if path.endswith("/wait"):
            if waiting is not None:
                waiting.set()
                await asyncio.Event().wait()
            return httpx.Response(200, json={"status": "still_open", "action": None})
        return httpx.Response(200, json={"released": True, "redelivered_action_id": None})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://s")


async def _dispatch(client: httpx.AsyncClient, harness: str) -> Any:
    """A tool call as the native MCP relay makes it: no call id, no invocation id."""
    output = await execute_tool(
        tool_name="sys_a2ui_render",
        arguments=json.dumps({"messages": [CREATE], "wait": True, "wait_seconds": 1}),
        server_client=client,
        conversation_id=SESSION,
        agent_name="my-agent",
        call_id=None,
        invocation_id=None,
        effective_harness=harness,
    )
    return json.loads(output)


@pytest.mark.parametrize("harness", ["claude-native", "codex-native"])
async def test_a_native_relay_call_returns_the_action_with_its_waiter(harness: str) -> None:
    """The waiter id in the result is what lets recovery recognize the action as delivered."""
    seen: list[httpx.Request] = []
    responses = [_rendered(), _collected(), httpx.Response(200, json={"delivered": True})]
    async with _mock(responses, seen) as client:
        result = await _dispatch(client, harness)

    assert result == {"status": "action", "waiter_id": WAITER, "action": ACTION}


@pytest.mark.parametrize("harness", ["claude-native", "codex-native"])
async def test_a_native_relay_call_waits_and_returns_within_its_budget(harness: str) -> None:
    seen: list[httpx.Request] = []
    async with _waiting_server(seen) as client:
        result = await asyncio.wait_for(_dispatch(client, harness), timeout=10)

    assert result == {"status": "still_open", "detail": STILL_OPEN_DETAIL}
    assert [request.url.path.rsplit("/", 1)[-1] for request in seen] == ["render", "wait"]
    assert json.loads(seen[1].content) == {"timeout_s": 1}


@pytest.mark.parametrize("harness", ["pi-native", "native-pi"])
async def test_pi_native_renders_and_returns_still_open_without_waiting(harness: str) -> None:
    seen: list[httpx.Request] = []
    async with _waiting_server(seen) as client:
        result = await _dispatch(client, harness)

    assert [request.url.path.rsplit("/", 1)[-1] for request in seen] == ["render"]
    assert json.loads(seen[0].content)["wait"] is False
    assert result["status"] == "still_open"


async def test_cancelling_a_claude_sdk_tool_call_releases_its_waiter() -> None:
    seen: list[httpx.Request] = []
    waiting = asyncio.Event()
    async with _waiting_server(seen, waiting) as client:
        call = asyncio.create_task(_dispatch(client, "claude-sdk"))
        await asyncio.wait_for(waiting.wait(), timeout=5)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call

    assert seen[-1].url.path == f"{WAITER_URL}/release"
    assert json.loads(seen[-1].content) == {"reason": "interrupt"}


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


async def test_a_spec_declared_pi_native_harness_renders_without_waiting() -> None:
    """No harness override reaches the dispatch, so the spec's own harness decides."""
    seen: list[httpx.Request] = []
    spec = _a2ui_spec(executor=ExecutorSpec(type="omnigent", config={"harness": "pi-native"}))
    async with _waiting_server(seen) as client:
        output = await execute_tool(
            tool_name="sys_a2ui_render",
            arguments=json.dumps({"messages": [CREATE], "wait": True, "wait_seconds": 1}),
            server_client=client,
            conversation_id=SESSION,
            agent_name="my-agent",
            call_id="call_1",
            invocation_id=None,
            agent_spec=spec,
        )

    assert [request.url.path.rsplit("/", 1)[-1] for request in seen] == ["render"]
    assert json.loads(seen[0].content)["wait"] is False
    assert json.loads(output)["status"] == "still_open"


async def test_an_oversized_body_comes_back_as_the_structured_error() -> None:
    error = {"code": "PAYLOAD_TOO_LARGE", "surface_id": None, "path": "", "message": "too big"}
    async with _mock([httpx.Response(413, json={"error": error})], []) as client:
        result = await _run(client, "sys_a2ui_render", {"messages": [CREATE]})

    assert result == {"error": error}
