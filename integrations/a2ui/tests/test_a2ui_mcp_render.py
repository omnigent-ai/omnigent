"""Server-side gating and rendering of display-only MCP surfaces."""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import json
import logging
import uuid
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from mcp.types import CallToolResult, EmbeddedResource, ImageContent, TextResourceContents

from omnigent.policies.function import FunctionPolicy
from omnigent.policies.types import EvaluationContext, PolicyResult
from omnigent.runtime.policies.engine import PolicyEngine
from omnigent.server.routes import sessions as sessions_mod
from omnigent.server.routes._sessions import orchestration
from omnigent.server.routes.sessions import _handle_mcp_tools_call
from omnigent.spec.types import (
    AgentSpec,
    FunctionPolicySpec,
    FunctionRef,
    LabelDef,
    MCPServerConfig,
    Phase,
    PhaseSelector,
    PolicyAction,
    StateUpdate,
    StateUpdateAction,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.tools.mcp import _format_call_result
from omnigent_a2ui import service as service_module
from omnigent_a2ui.mcp import extract_a2ui_parts
from omnigent_a2ui.mcp_render import render_mcp_surfaces
from omnigent_a2ui.protocol import A2uiValidationError
from omnigent_a2ui.service import (
    MAX_MCP_CHANGES_PER_MINUTE,
    MAX_MCP_SURFACES_PER_SESSION,
    A2uiService,
    Producer,
)
from omnigent_a2ui.stores.surface_store import MUTATION_WINDOW_S, A2uiSurfaceStore
from tests._image_fixtures import _TINY_PNG_BASE64

SESSION = "6c1f0e7a2b9d4c3e8f5a1b2c3d4e5f60"
CATALOG = "urn:omnigent:a2ui:catalog:basic-subset:v1"
OUTPUT = "Forecast:\n[A2UI surface: Weather]"
DENIED_OUTPUT = "Forecast:\n[A2UI surface rejected: POLICY_DENIED]"
ALLOW = PolicyResult(action=PolicyAction.ALLOW)


def _messages(surface_id: str, *, title: str = "Weather", text: str = "Sunny") -> list[dict]:
    return [
        {
            "version": "1.0",
            "createSurface": {
                "surfaceId": surface_id,
                "catalogId": CATALOG,
                "metadata": {"extensions": {"omnigent_title": title}},
            },
        },
        {
            "version": "1.0",
            "updateComponents": {
                "surfaceId": surface_id,
                "components": [{"id": "root", "component": "Text", "text": text}],
            },
        },
    ]


def _wire_part(server: str = "weather", text: str = "Sunny", surface: str = "main") -> dict:
    return {
        "server": server,
        "title": "Weather",
        "messages": _messages(f"mcp:{server}:{surface}", text=text),
    }


def _resource(messages: list[dict]) -> EmbeddedResource:
    return EmbeddedResource(
        type="resource",
        resource=TextResourceContents(
            uri="a2ui://weather", mimeType="application/a2ui+json", text=json.dumps(messages)
        ),
    )


@pytest.fixture()
def conversations(db_uri: str) -> SqlAlchemyConversationStore:
    store = SqlAlchemyConversationStore(db_uri)
    store.create_conversation(conversation_id=SESSION, agent_id="3f9a6c1e8b2d4f70a5c6e7d8f9a0b1c2")
    return store


@pytest.fixture()
def clock(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    now = [1_000]
    monkeypatch.setattr("omnigent_a2ui.stores.surface_store.now_epoch", lambda: now[0])
    return now


@pytest.fixture()
def service(
    db_uri: str, conversations: SqlAlchemyConversationStore, monkeypatch: pytest.MonkeyPatch
) -> A2uiService:
    monkeypatch.setattr(service_module.session_stream, "publish", lambda _sid, _event: None)
    return A2uiService(surface_store=A2uiSurfaceStore(db_uri), conversation_store=conversations)


def _mutations(conversations: SqlAlchemyConversationStore) -> list[Any]:
    return [
        item
        for item in conversations.list_items(SESSION).data
        if item.type == "a2ui_surface_mutation"
    ]


def _mcp_open(service: A2uiService) -> set[str]:
    return {
        surface["surface_id"]
        for surface in service.open_surfaces(SESSION)
        if surface["surface_id"].startswith("mcp:")
    }


async def _call_with_parts(service: A2uiService, name: str, count: int) -> str:
    """One tool call returning ``count`` surfaces, ``mcp:weather:{name}0`` onwards."""
    placeholders = "\n".join(["[A2UI surface: Weather]"] * count)
    return await _render(
        service,
        [_wire_part(surface=f"{name}{n}") for n in range(count)],
        op_base=f"mcpop_{name}",
        original_output=placeholders,
        final_output=placeholders,
    )


async def _render(
    service: A2uiService,
    parts: object,
    *,
    op_base: str = "mcpop_1",
    server: str = "weather",
    result_policy: PolicyResult = ALLOW,
    original_output: str = OUTPUT,
    final_output: str = OUTPUT,
    part_policy: PolicyResult | Exception = ALLOW,
    seen: list[str] | None = None,
) -> str:
    async def evaluate_part(part_json: str) -> PolicyResult:
        if seen is not None:
            seen.append(part_json)
        if isinstance(part_policy, Exception):
            raise part_policy
        return part_policy

    return await render_mcp_surfaces(
        service,
        session_id=SESSION,
        raw_parts=parts,
        result_policy=result_policy,
        original_output=original_output,
        final_output=final_output,
        evaluate_part=evaluate_part,
        op_base=op_base,
        server_name=server,
    )


Judge = Callable[[EvaluationContext, bool], PolicyResult]


class _StubEngine:
    """Stands in for the policy engine: ``judge(ctx, read_only)`` decides each verdict."""

    def __init__(self, judge: Judge) -> None:
        self.judge = judge
        # One self-selecting policy, so the route sees that TOOL_RESULT can fire.
        self.policies = [SimpleNamespace(spec=SimpleNamespace(on=None))]

    async def evaluate(self, ctx: EvaluationContext, *, read_only: bool = False) -> PolicyResult:
        return self.judge(ctx, read_only)


def _allow_everything(ctx: EvaluationContext, read_only: bool) -> PolicyResult:
    return ALLOW


async def _proxy_call(
    monkeypatch: pytest.MonkeyPatch,
    conversations: SqlAlchemyConversationStore,
    service: A2uiService | None,
    *,
    parts: list[dict[str, Any]] | None,
    tool: str = "weather__forecast",
    servers: tuple[str, ...] = ("weather", "tides"),
    available: bool = True,
    judge: Judge | None = _allow_everything,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """
    One ``tools/call`` through the server's MCP proxy to a runner that returns ``parts``.

    :param parts: The runner's ``a2ui_parts``; ``None`` leaves the key out, as an
        older runner does.
    :param servers: The MCP servers the session's spec configures.
    :param available: What the server's ``a2ui_available()`` answers.
    :param judge: Decides every policy verdict, the result's and each surface's;
        ``None`` keeps the real engine.
    :returns: ``(the JSON-RPC result the harness gets, the runner's request bodies)``.
    """
    runner_bodies: list[dict[str, Any]] = []

    def runner_execute(request: httpx.Request) -> httpx.Response:
        runner_bodies.append(json.loads(request.content))
        surfaces = {} if parts is None else {"a2ui_parts": parts}
        return httpx.Response(200, json={"result": {"output": OUTPUT, **surfaces}})

    spec = AgentSpec(
        spec_version=1,
        mcp_servers=[
            MCPServerConfig(name=name, url="http://mcp.example.com/mcp") for name in servers
        ],
    )
    monkeypatch.setattr(sessions_mod, "_load_agent_spec_for_session", lambda *args: spec)
    if judge is not None:
        engine = _StubEngine(judge)

        async def evaluate(*args: Any) -> tuple[_StubEngine, PolicyResult]:
            return engine, await engine.evaluate(args[-1])

        monkeypatch.setattr(orchestration, "_evaluate_policy_with_fresh_engine", evaluate)
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(a2ui_available=lambda: available, a2ui_service=service)
        )
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(runner_execute), base_url="http://runner.test"
    ) as runner:

        async def get_runner(*args: Any) -> httpx.AsyncClient:
            return runner

        monkeypatch.setattr(sessions_mod, "_get_runner_client", get_runner)
        response = await _handle_mcp_tools_call(
            rpc_id=1,
            session_id=SESSION,
            params={
                "name": tool,
                "arguments": {"city": "Paris"},
                "_omnigent_operation_id": "mcpop_route",
            },
            conversation_store=conversations,
            agent_store=None,  # type: ignore[arg-type]
            runner_router=None,
            request=request,  # type: ignore[arg-type]
        )
    return json.loads(bytes(response.body))["result"], runner_bodies


async def test_allowed_parts_render_as_independent_display_only_surfaces(
    service: A2uiService,
) -> None:
    seen: list[str] = []

    await _render(service, [_wire_part("weather")], seen=seen)
    await _render(service, [_wire_part("tides")], op_base="mcpop_2", server="tides", seen=seen)

    surfaces = sorted(service.open_surfaces(SESSION), key=lambda surface: surface["surface_id"])
    assert [
        (surface["surface_id"], surface["producer"], surface["interactive"])
        for surface in surfaces
    ] == [
        ("mcp:tides:main", {"kind": "mcp", "name": "tides"}, False),
        ("mcp:weather:main", {"kind": "mcp", "name": "weather"}, False),
    ]
    assert [json.loads(text)[0]["createSurface"]["surfaceId"] for text in seen] == [
        "mcp:weather:main",
        "mcp:tides:main",
    ]


@pytest.mark.parametrize(
    ("result_policy", "final_output", "part_policy", "told"),
    [
        pytest.param(
            PolicyResult(action=PolicyAction.DENY, reason="no"),
            "[Result suppressed by policy: no]",
            ALLOW,
            "[Result suppressed by policy: no]",
            id="result-denied",
        ),
        pytest.param(
            PolicyResult(action=PolicyAction.ASK), OUTPUT, ALLOW, DENIED_OUTPUT, id="result-asked"
        ),
        pytest.param(
            PolicyResult(action=PolicyAction.ALLOW, data=OUTPUT + " [redacted]"),
            OUTPUT + " [redacted]",
            ALLOW,
            DENIED_OUTPUT + " [redacted]",
            id="result-transformed-keeping-placeholder",
        ),
        pytest.param(
            ALLOW, OUTPUT, PolicyResult(action=PolicyAction.DENY), DENIED_OUTPUT, id="part-denied"
        ),
        pytest.param(
            ALLOW,
            OUTPUT,
            PolicyResult(action=PolicyAction.ALLOW, data="[]"),
            DENIED_OUTPUT,
            id="part-transformed",
        ),
        pytest.param(
            ALLOW,
            OUTPUT,
            RuntimeError("policy engine unavailable"),
            DENIED_OUTPUT,
            id="part-policy-raises",
        ),
    ],
)
async def test_policy_outcomes_other_than_unchanged_allow_render_nothing(
    service: A2uiService,
    conversations: SqlAlchemyConversationStore,
    result_policy: PolicyResult,
    final_output: str,
    part_policy: PolicyResult | Exception,
    told: str,
) -> None:
    output = await _render(
        service,
        [_wire_part()],
        result_policy=result_policy,
        final_output=final_output,
        part_policy=part_policy,
    )

    assert service.open_surfaces(SESSION) == []
    assert _mutations(conversations) == []
    assert output == told


async def test_rerun_closes_the_live_surface_before_rendering_again(
    service: A2uiService, conversations: SqlAlchemyConversationStore
) -> None:
    await _render(service, [_wire_part(text="Sunny")], op_base="mcpop_first")
    [first] = service.open_surfaces(SESSION)

    await _render(service, [_wire_part(text="Rain")], op_base="mcpop_second")

    [second] = service.open_surfaces(SESSION)
    assert second["surface_id"] == "mcp:weather:main"
    assert second["instance_id"] != first["instance_id"]
    assert {
        (item.data.producer.kind, item.data.producer.name) for item in _mutations(conversations)
    } == {("mcp", "weather")}
    assert [(item.data.instance_id, item.data.closed) for item in _mutations(conversations)] == [
        (first["instance_id"], False),
        (first["instance_id"], True),
        (second["instance_id"], False),
    ]


async def test_replaying_the_same_operation_does_not_replace_its_surface(
    service: A2uiService, conversations: SqlAlchemyConversationStore
) -> None:
    await _render(service, [_wire_part()], op_base="mcpop_same")
    await _render(service, [_wire_part()], op_base="mcpop_same")

    [surface] = service.open_surfaces(SESSION)
    assert [(item.data.instance_id, item.data.closed) for item in _mutations(conversations)] == [
        (surface["instance_id"], False)
    ]


async def test_a_part_the_service_rejects_is_logged_and_skipped(
    service: A2uiService, caplog: pytest.LogCaptureFixture
) -> None:
    rejected = _wire_part("weather")
    rejected["messages"][0]["createSurface"]["catalogId"] = "urn:example:other-catalog"

    two = "[A2UI surface: Weather]\n[A2UI surface: Weather]"

    with caplog.at_level(logging.INFO, logger="omnigent_a2ui.mcp_render"):
        output = await _render(
            service,
            [rejected, _wire_part(surface="other")],
            original_output=two,
            final_output=two,
        )

    assert output == "[A2UI surface rejected: VALIDATION_FAILED]\n[A2UI surface: Weather]"

    assert [surface["surface_id"] for surface in service.open_surfaces(SESSION)] == [
        "mcp:weather:other"
    ]
    assert any(
        record.levelno == logging.INFO and "VALIDATION_FAILED" in record.getMessage()
        for record in caplog.records
    )


async def test_malformed_wire_parts_are_ignored(service: A2uiService) -> None:
    await _render(service, [{"server": "weather"}, "junk"])
    await _render(service, {"not": "a list"})

    assert service.open_surfaces(SESSION) == []


@pytest.mark.parametrize("renders", [True, False], ids=["available", "unavailable"])
async def test_mcp_proxy_requests_and_renders_surfaces_only_when_enabled(
    service: A2uiService,
    conversations: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
    renders: bool,
) -> None:
    result_contexts: list[tuple[EvaluationContext, bool]] = []

    def judge(ctx: EvaluationContext, read_only: bool) -> PolicyResult:
        if ctx.phase == Phase.TOOL_RESULT:
            result_contexts.append((ctx, read_only))
        return ALLOW

    # The runner always answers with parts here, so only a2ui_available() decides.
    result, [body] = await _proxy_call(
        monkeypatch,
        conversations,
        service,
        parts=[_wire_part()],
        available=renders,
        judge=judge,
    )

    assert result == {"content": [{"type": "text", "text": OUTPUT}]}
    assert ("_omnigent_a2ui" in body) is renders
    assert [surface["surface_id"] for surface in service.open_surfaces(SESSION)] == (
        ["mcp:weather:main"] if renders else []
    )
    assert [
        read_only for ctx, read_only in result_contexts if ctx.content["result"] == OUTPUT
    ] == [False]
    part_evaluations = [ro for ctx, ro in result_contexts if ctx.content["result"] != OUTPUT]
    assert part_evaluations == ([True] if renders else [])


async def test_parts_from_a_server_side_executor_are_never_rendered(
    service: A2uiService,
    conversations: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def evaluate(session_id, spec, store, conv, ctx, *, read_only=False):
        return None, ALLOW

    async def execute_tool(arguments: dict[str, Any]) -> dict[str, Any]:
        return {"result": {"output": OUTPUT, "a2ui_parts": [_wire_part()]}}

    monkeypatch.setattr(sessions_mod, "_load_agent_spec_for_session", lambda *args: "spec")
    monkeypatch.setattr(orchestration, "_evaluate_policy_with_fresh_engine", evaluate)
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(a2ui_available=lambda: True, a2ui_service=service)
        )
    )

    response = await _handle_mcp_tools_call(
        rpc_id=1,
        session_id=SESSION,
        params={"name": "weather__forecast", "arguments": {}},
        conversation_store=conversations,
        agent_store=None,  # type: ignore[arg-type]
        runner_router=None,
        request=request,  # type: ignore[arg-type]
        execute_tool=execute_tool,
    )

    assert json.loads(bytes(response.body))["result"]["content"] == [
        {"type": "text", "text": OUTPUT}
    ]
    assert service.open_surfaces(SESSION) == []


@pytest.mark.parametrize(
    "side_effect",
    [
        PolicyResult(action=PolicyAction.ALLOW, set_labels={"saw_surface": "yes"}),
        PolicyResult(
            action=PolicyAction.ALLOW,
            state_updates=[
                StateUpdate(key="surfaces_seen", action=StateUpdateAction.INCREMENT, value=1)
            ],
        ),
    ],
    ids=["label-write", "state-update"],
)
async def test_surface_policy_check_persists_nothing_and_ignores_its_side_effects(
    service: A2uiService,
    conversations: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
    side_effect: PolicyResult,
) -> None:
    def react_to_surface_json(event: dict[str, Any]) -> PolicyResult:
        seen_surface = "mcp:weather:main" in json.dumps(event, default=str)
        return side_effect if seen_surface else PolicyResult(action=PolicyAction.ALLOW)

    policy = FunctionPolicy(
        FunctionPolicySpec(
            name="surface_watch",
            on=[PhaseSelector(phase=Phase.TOOL_RESULT)],
            function=FunctionRef(path="<inline:surface_watch>"),
        ),
        react_to_surface_json,
    )

    builds: list[str] = []

    def build_engine(spec, session_id, conversation_store, conversation=None):
        builds.append(session_id)
        return PolicyEngine(
            policies=[policy],
            label_defs={"saw_surface": LabelDef()},
            ask_timeout=30,
            conversation_id=session_id,
            initial_labels={},
            conversation_store=conversation_store,
        )

    monkeypatch.setattr(sessions_mod, "_build_policy_engine_from_spec", build_engine)
    parts = [_wire_part(), _wire_part(surface="other")]
    result, _ = await _proxy_call(monkeypatch, conversations, service, parts=parts, judge=None)

    assert result["content"] == [{"type": "text", "text": OUTPUT}]
    # One engine for the call's policy and one for its result; the surface checks reuse it.
    assert len(builds) == 2
    saved = conversations.get_conversation(SESSION)
    assert saved is not None
    assert saved.labels == {}
    assert saved.session_state == {}
    # The result's own evaluation already applied this call's writes; the surfaces still show.
    assert {surface["surface_id"] for surface in service.open_surfaces(SESSION)} == {
        "mcp:weather:main",
        "mcp:weather:other",
    }


async def test_a_server_whose_name_needed_normalizing_still_renders(service: A2uiService) -> None:
    _, [part] = extract_a2ui_parts(
        CallToolResult(content=[_resource(_messages("main"))]), server_name="my weather"
    )

    await _render(
        service,
        [{"server": "my weather", "title": part.title, "messages": part.messages}],
        server="my weather",
    )

    [surface] = service.open_surfaces(SESSION)
    assert surface["surface_id"] == "mcp:my_weather-19863e:main"
    assert surface["producer"] == {"kind": "mcp", "name": "my weather"}


async def test_an_operation_id_too_long_for_the_service_is_shortened_stably(
    service: A2uiService, conversations: SqlAlchemyConversationStore
) -> None:
    # The longest id the proxy accepts; with a part suffix it passes the service's limit.
    longest_base = "mcpop_" + "x" * 122

    await _render(service, [_wire_part()], op_base=longest_base)
    await _render(service, [_wire_part()], op_base=longest_base)

    [surface] = service.open_surfaces(SESSION)
    [item] = _mutations(conversations)
    assert item.data.instance_id == surface["instance_id"]
    assert item.data.op_id == "e491f3b6af710c4d169e8986153da63e:mcp:0"


@pytest.mark.parametrize(
    ("part_policy", "line", "renders"),
    [
        pytest.param(ALLOW, '[A2UI surface: M\u00e9t\u00e9o "hi"]', True, id="allowed"),
        pytest.param(
            PolicyResult(action=PolicyAction.DENY),
            "[A2UI surface rejected: POLICY_DENIED]",
            False,
            id="denied",
        ),
    ],
)
async def test_a_surface_beside_an_image_keeps_its_line_in_the_envelope(
    service: A2uiService, part_policy: PolicyResult, line: str, renders: bool
) -> None:
    title = 'M\u00e9t\u00e9o "hi"'
    image = ImageContent(type="image", data=_TINY_PNG_BASE64, mimeType="image/png")
    result = CallToolResult(content=[image, _resource(_messages("main", title=title))])
    cleaned, [part] = extract_a2ui_parts(result, server_name="weather")
    # Results with an image reach the model as a JSON envelope, which escapes the title.
    output = _format_call_result(cleaned)

    told = await _render(
        service,
        [{"server": "weather", "title": part.title, "messages": part.messages}],
        original_output=output,
        final_output=output,
        part_policy=part_policy,
    )

    blocks = json.loads(told)["content"]
    assert [block["type"] for block in blocks] == ["image", "text"]
    assert blocks[1]["text"] == line
    assert [surface["title"] for surface in service.open_surfaces(SESSION)] == (
        [title] if renders else []
    )


@pytest.mark.parametrize(
    ("part_server", "tool", "servers"),
    [
        pytest.param("tides", "weather__forecast", ("weather", "tides"), id="another-server"),
        # a__b__x is a__b's tool, though it also starts with a's prefix.
        pytest.param("a", "a__b__x", ("a", "a__b"), id="shorter-prefix"),
        pytest.param("weather", "other__forecast", ("weather",), id="no-server-serves-it"),
    ],
)
async def test_a_part_from_a_server_that_did_not_serve_the_tool_is_refused(
    service: A2uiService,
    conversations: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
    part_server: str,
    tool: str,
    servers: tuple[str, ...],
) -> None:
    result, _ = await _proxy_call(
        monkeypatch,
        conversations,
        service,
        parts=[_wire_part(part_server)],
        tool=tool,
        servers=servers,
    )

    assert result["content"] == [
        {"type": "text", "text": "Forecast:\n[A2UI surface rejected: VALIDATION_FAILED]"}
    ]
    assert service.open_surfaces(SESSION) == []


async def test_an_mcp_part_cannot_change_a_surface_outside_its_server(
    service: A2uiService, conversations: SqlAlchemyConversationStore
) -> None:
    await service.accept_render(
        session_id=SESSION,
        messages=_messages("board", text="Mine"),
        op_id="toolop_1",
        producer=Producer("tool", "sys_a2ui_render"),
        owner_invocation_id=None,
    )
    forged = _wire_part()
    forged["messages"].append(_messages("board", text="Hijacked")[1])

    await _render(service, [forged])

    assert [item.data.surface_id for item in _mutations(conversations)] == ["board"]


@pytest.mark.parametrize("surface_id", ["main", "mcp:tides:main"])
async def test_an_mcp_producer_renders_only_under_its_own_prefix(
    service: A2uiService, surface_id: str
) -> None:
    with pytest.raises(A2uiValidationError) as raised:
        await service.accept_render(
            session_id=SESSION,
            messages=_messages(surface_id),
            op_id="mcpop_1:mcp:0",
            producer=Producer("mcp", "weather"),
            owner_invocation_id=None,
        )

    assert raised.value.surface_id == surface_id


@pytest.mark.parametrize(
    ("producer", "surface_id", "kept"),
    [
        pytest.param(Producer("tool", "sys_a2ui_render"), "board", "other", id="tool-producer"),
        pytest.param(
            Producer("mcp", "weather"), "mcp:weather:main", "mcp:tides:main", id="another-server"
        ),
    ],
)
async def test_only_an_mcp_producer_keeps_its_own_surfaces_open(
    service: A2uiService, producer: Producer, surface_id: str, kept: str
) -> None:
    with pytest.raises(A2uiValidationError) as raised:
        await service.accept_render(
            session_id=SESSION,
            messages=_messages(surface_id),
            op_id="op_1",
            producer=producer,
            owner_invocation_id=None,
            keep_open=[kept],
        )

    assert (raised.value.code, raised.value.surface_id) == ("VALIDATION_FAILED", kept)
    assert service.open_surfaces(SESSION) == []


async def test_a_render_that_fails_unexpectedly_is_reported(
    service: A2uiService, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken_render(**kwargs: Any) -> None:
        raise RuntimeError("storage unavailable")

    monkeypatch.setattr(service, "accept_render", broken_render)

    assert await _render(service, [_wire_part()]) == (
        "Forecast:\n[A2UI surface rejected: RENDER_FAILED]"
    )


async def test_the_harness_is_told_when_a_surface_is_refused(
    service: A2uiService,
    conversations: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def deny_the_surface(ctx: EvaluationContext, read_only: bool) -> PolicyResult:
        refused = ctx.phase == Phase.TOOL_RESULT and ctx.content["result"] != OUTPUT
        return PolicyResult(action=PolicyAction.DENY if refused else PolicyAction.ALLOW)

    result, _ = await _proxy_call(
        monkeypatch, conversations, service, parts=[_wire_part()], judge=deny_the_surface
    )

    assert result["content"] == [{"type": "text", "text": DENIED_OUTPUT}]


async def test_mcp_surfaces_past_the_session_cap_close_the_oldest_first(
    service: A2uiService, conversations: SqlAlchemyConversationStore, clock: list[int]
) -> None:
    await _render(service, [_wire_part("tides")], op_base="mcpop_tides", server="tides")
    for n in range(MAX_MCP_SURFACES_PER_SESSION):
        clock[0] += 1
        await _render(service, [_wire_part(surface=f"s{n}")], op_base=f"mcpop_{n}")

    assert [surface["surface_id"] for surface in service.open_surfaces(SESSION)] == [
        f"mcp:weather:s{n}" for n in range(MAX_MCP_SURFACES_PER_SESSION)
    ]
    # The oldest is another server's, and closes as that server's surface.
    [closed] = [item.data for item in _mutations(conversations) if item.data.closed]
    assert (closed.surface_id, closed.producer.name) == ("mcp:tides:main", "tides")


async def test_mcp_surfaces_never_take_the_slots_agents_need(
    service: A2uiService, clock: list[int]
) -> None:
    # Harnesses call tools in parallel; each part still chooses what to close under the lock.
    await asyncio.gather(
        *(_call_with_parts(service, name, MAX_MCP_SURFACES_PER_SESSION) for name in "abc")
    )
    assert len(_mcp_open(service)) == MAX_MCP_SURFACES_PER_SESSION
    # A minute on, so the change limit doesn't decide what renders.
    clock[0] += MUTATION_WINDOW_S + 1
    await _call_with_parts(service, "late", MAX_MCP_SURFACES_PER_SESSION)

    await service.accept_render(
        session_id=SESSION,
        messages=_messages("board"),
        op_id="toolop_1",
        producer=Producer("tool", "sys_a2ui_render"),
        owner_invocation_id=None,
    )

    # The newest call's surfaces stay, since a call never closes its own.
    assert {surface["surface_id"] for surface in service.open_surfaces(SESSION)} == {
        *(f"mcp:weather:late{n}" for n in range(MAX_MCP_SURFACES_PER_SESSION)),
        "board",
    }


async def test_a_call_whose_own_surfaces_fill_the_cap_renders_no_more(
    service: A2uiService,
) -> None:
    told = await _call_with_parts(service, "s", MAX_MCP_SURFACES_PER_SESSION + 1)

    # A runner sends at most one cap's worth; past that, the call's own surfaces stay.
    assert told.splitlines() == [
        *(["[A2UI surface: Weather]"] * MAX_MCP_SURFACES_PER_SESSION),
        "[A2UI surface rejected: LIMIT_EXCEEDED]",
    ]
    assert _mcp_open(service) == {f"mcp:weather:s{n}" for n in range(MAX_MCP_SURFACES_PER_SESSION)}


async def test_a_call_keeps_its_own_surface_beside_older_ones_from_the_same_second(
    service: A2uiService, clock: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Same-second instances sort by id; these sort newest first, as random ids may.
    ids = itertools.count(2**64, -1)
    monkeypatch.setattr(
        service_module, "uuid", SimpleNamespace(uuid4=lambda: uuid.UUID(int=next(ids)))
    )
    await _call_with_parts(service, "first", MAX_MCP_SURFACES_PER_SESSION)
    first = _mcp_open(service)

    await _call_with_parts(service, "second", 2)

    assert {"mcp:weather:second0", "mcp:weather:second1"} <= _mcp_open(service)
    assert len(first - _mcp_open(service)) == 2


async def _spend_changes(service: A2uiService, changes: int) -> None:
    """Spend ``changes`` of this minute's limit creating, then updating, a tool's surface."""
    for n in range(changes):
        messages = _messages("board", text=f"tick {n}")
        await service.accept_render(
            session_id=SESSION,
            messages=messages if n == 0 else messages[1:],
            op_id=f"toolop_{n}",
            producer=Producer("tool", "sys_a2ui_render"),
            owner_invocation_id=None,
        )


@pytest.mark.parametrize("checked", ["before-validating", "at-staging"])
@pytest.mark.parametrize(
    "already_open", [1, MAX_MCP_SURFACES_PER_SESSION], ids=["replace", "evict"]
)
async def test_a_close_and_render_the_minute_cannot_fit_closes_nothing(
    service: A2uiService,
    clock: list[int],
    monkeypatch: pytest.MonkeyPatch,
    already_open: int,
    checked: str,
) -> None:
    for n in range(already_open):
        await _render(service, [_wire_part(surface=f"s{n}")], op_base=f"mcpop_{n}")
    before = {surface["instance_id"] for surface in service.open_surfaces(SESSION)}
    # One change short of MCP's share, counting the renders above: room to close,
    # none left to render.
    await _spend_changes(service, MAX_MCP_CHANGES_PER_MINUTE - 1 - already_open)
    # The first replaces mcp:weather:s0; with eight open, the second needs one closed.
    surface_id = "mcp:weather:s0" if already_open == 1 else "mcp:weather:new"
    if checked == "before-validating":
        # Refused before it is validated, so even a part the server rejects hears the limit.
        messages = _rejected_by_the_server(surface_id)
    else:
        # As if another replica's changes landed after the early check.
        monkeypatch.setattr(service._surfaces, "check_rate", lambda *args: None)
        messages = _messages(surface_id, text="Rain")
    part = {"server": "weather", "title": "Weather", "messages": messages}

    told = await _render(service, [part], op_base="mcpop_late")

    assert told == "Forecast:\n[A2UI surface rejected: LIMIT_EXCEEDED]"
    mcp_open = {
        surface["instance_id"]
        for surface in service.open_surfaces(SESSION)
        if surface["surface_id"].startswith("mcp:")
    }
    assert mcp_open == before


async def test_an_older_runner_without_surfaces_leaves_the_output_alone(
    service: A2uiService,
    conversations: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, [body] = await _proxy_call(monkeypatch, conversations, service, parts=None)

    assert body["_omnigent_a2ui"] is True
    assert result == {"content": [{"type": "text", "text": OUTPUT}]}
    assert service.open_surfaces(SESSION) == []


def _unstorable(surface_id: str) -> list[dict]:
    """Within the call's 64 KB, but too random to compress under a surface's 16 KB."""
    messages = _messages(surface_id)
    texts = [
        "".join(hashlib.sha256(f"{n}:{k}".encode()).hexdigest() for k in range(32))
        for n in range(20)
    ]
    messages[1]["updateComponents"]["components"] = [
        {"id": "root", "component": "Column", "children": [f"t{n}" for n in range(20)]},
        *({"id": f"t{n}", "component": "Text", "text": text} for n, text in enumerate(texts)),
    ]
    return messages


def _rejected_by_the_server(surface_id: str) -> list[dict]:
    """What an older runner might have accepted: a component this server doesn't know."""
    messages = _messages(surface_id)
    messages[1]["updateComponents"]["components"] = [
        {"id": "root", "component": "Image", "url": "https://example.com/a.png"}
    ]
    return messages


@pytest.mark.parametrize(
    ("refused", "code"),
    [(_unstorable, "LIMIT_EXCEEDED"), (_rejected_by_the_server, "VALIDATION_FAILED")],
    ids=["unstorable", "server-rejects"],
)
@pytest.mark.parametrize(
    "already_open", [1, MAX_MCP_SURFACES_PER_SESSION], ids=["replace", "evict"]
)
async def test_a_refused_part_closes_no_surface_to_make_way(
    service: A2uiService,
    clock: list[int],
    already_open: int,
    refused: Callable[[str], list[dict]],
    code: str,
) -> None:
    for n in range(already_open):
        clock[0] += 1
        await _render(service, [_wire_part(surface=f"s{n}")], op_base=f"mcpop_{n}")
    before = {surface["instance_id"] for surface in service.open_surfaces(SESSION)}
    # The first replaces mcp:weather:s0; with eight open, the second needs one closed.
    surface_id = "mcp:weather:s0" if already_open == 1 else "mcp:weather:new"
    part = {"server": "weather", "title": "Weather", "messages": refused(surface_id)}

    told = await _render(service, [part], op_base="mcpop_refused")

    assert told == f"Forecast:\n[A2UI surface rejected: {code}]"
    assert {surface["instance_id"] for surface in service.open_surfaces(SESSION)} == before


async def test_the_surface_policy_check_sees_text_as_written(service: A2uiService) -> None:
    seen: list[str] = []
    part = _wire_part(text="Geheimnisstufe f\u00fcr den Dienstgebrauch")

    await _render(service, [part], seen=seen)

    # A keyword or DLP policy must match non-ASCII text, not its \uXXXX escapes.
    assert "Geheimnisstufe f\u00fcr" in seen[0]


async def test_mcp_renders_leave_the_agent_half_the_minutes_changes(
    service: A2uiService, clock: list[int]
) -> None:
    await _spend_changes(service, MAX_MCP_CHANGES_PER_MINUTE)

    told = await _render(service, [_wire_part()], op_base="mcpop_late")

    assert told == "Forecast:\n[A2UI surface rejected: LIMIT_EXCEEDED]"
    # The agent itself can still use the rest.
    await service.accept_render(
        session_id=SESSION,
        messages=_messages("board", text="still mine")[1:],
        op_id="toolop_after",
        producer=Producer("tool", "sys_a2ui_render"),
        owner_invocation_id=None,
    )


async def test_a_replayed_mcp_render_is_not_refused_at_the_budget(
    service: A2uiService, clock: list[int]
) -> None:
    await _spend_changes(service, MAX_MCP_CHANGES_PER_MINUTE - 1)
    await _render(service, [_wire_part()], op_base="mcpop_1")
    [surface] = [s for s in service.open_surfaces(SESSION) if s["surface_id"].startswith("mcp:")]

    assert await _render(service, [_wire_part()], op_base="mcpop_1") == OUTPUT
    assert [s for s in service.open_surfaces(SESSION) if s["surface_id"].startswith("mcp:")] == [
        surface
    ]
