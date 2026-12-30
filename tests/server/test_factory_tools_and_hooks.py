"""Factory tools and session hooks stay dark until Factory is on for the owner and project."""

from __future__ import annotations

import asyncio
import json
import logging
import queue
import threading
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from omnigent.db.account_authority import account_authority_scope, current_account_user
from omnigent.db.db_models import current_workspace_id, workspace_scope
from omnigent.entities import Conversation
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.beta import tools as beta_tools
from omnigent.factory.notifications import FactoryNotifications, TurnActor
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.mcp_selection import FACTORY_MCP_SELECTION, FACTORY_MCP_SERVICE, MCP_SELECTION_HEADER
from omnigent.native.permission_modes import PERMISSION_LAUNCH_ARGS
from omnigent.planes.api import TurnDeliveryRequest
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server import session_hooks
from omnigent.server.app import create_app
from omnigent.server.auth import LEVEL_EDIT, UnifiedAuthProvider
from omnigent.server.feature_flags import (
    Feature,
    FeatureFlags,
    factory_enabled,
    resolve_feature_flags,
)
from omnigent.server.mcp_registry import McpRegistryConfig, McpService
from omnigent.server.routes._sessions.common import _TURN_ACTOR_LABEL, _pending_policy_ask_writes
from omnigent.server.routes._sessions.helpers import _record_daily_cost
from omnigent.server.session_mcp_selection import RegistryMcpSelection
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.statements import recorded_statements
from tests.budgets import budget
from tests.server.helpers import create_test_agent, create_test_session
from tests.server.test_factory_lifecycle import FACTORY_TABLES, _app

TOKEN = "runner-token"
ALICE = "alice@example.com"
GATES = pytest.mark.parametrize(
    ("features", "opted_in", "open_gate"),
    [("", True, False), ("factory", False, False), ("factory", True, True)],
    ids=["flag-off", "flag-on-project-not-opted-in", "factory-session"],
)


class _Tools:
    """A fake Factory tool provider."""

    def __init__(self, *names: str) -> None:
        self.names = names or ("sys_ticket_list",)
        self.calls: list[tuple[str, str, dict[str, Any], dict[str, str] | None]] = []

    def tools(self) -> list[dict[str, Any]]:
        return [
            {"name": name, "description": "", "inputSchema": {"type": "object"}}
            for name in self.names
        ]

    async def call(
        self,
        conversation: Conversation,
        name: str,
        arguments: dict[str, Any],
        actor: dict[str, str] | None,
        *,
        request: Any = None,
    ) -> dict[str, Any]:
        self.calls.append((conversation.id, name, arguments, actor))
        return {"result": {"output": "2 tickets"}, "isError": False}


@pytest_asyncio.fixture
async def make(
    runtime_init: None, db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Any]:
    monkeypatch.setattr(beta_tools, "TOOLS", {})
    opened: list[tuple[FastAPI, httpx.AsyncClient]] = []

    async def build(features: str, *, opted_in: bool) -> tuple[FastAPI, httpx.AsyncClient, str]:
        app = _app(db_uri, tmp_path, features)
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        opened.append((app, client))
        project = (await client.post("/v1/projects", json={"name": "Board"})).json()["id"]
        if opted_in:
            settings = SqlAlchemyFactorySettingsStore(db_uri)
            settings.update(project, actor_user_id=None, changes={"enabled": True})
        session_id = (await create_test_session(client))["id"]
        conversations = SqlAlchemyConversationStore(db_uri)
        conversations.set_conversation_project(session_id, project)
        conversations.set_runner_id(session_id, token_bound_runner_id(TOKEN))
        return app, client, session_id

    yield build
    for app, client in opened:
        await client.aclose()
        app.state.factory.close()
    assert session_hooks._worker is None


async def _selection(client: httpx.AsyncClient, session_id: str) -> dict[str, str]:
    response = await client.get(
        f"/v1/sessions/{session_id}/agent/contents", headers={MCP_SELECTION_HEADER: "1"}
    )
    assert response.status_code == 200, response.text
    return json.loads(response.headers[MCP_SELECTION_HEADER])


async def _rpc(
    client: httpx.AsyncClient,
    session_id: str,
    method: str,
    params: Any = None,
    *,
    path: str = f"/v1/mcp/{FACTORY_MCP_SERVICE}",
    **headers: str,
) -> httpx.Response:
    return await client.post(
        path,
        headers={
            "X-Omnigent-Session-Id": session_id,
            RUNNER_TUNNEL_TOKEN_HEADER: TOKEN,
            **headers,
        },
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
    )


@pytest.mark.asyncio
@GATES
@pytest.mark.parametrize("registered", [False, True])
async def test_sessions_get_factory_tools_only_when_both_gates_are_open(
    make: Any, db_uri: str, features: str, opted_in: bool, open_gate: bool, registered: bool
) -> None:
    app, client, session_id = await make(features, opted_in=opted_in)
    if registered:
        app.state.factory.register_tool_provider(_Tools())
    external_selection = {"omnigent.mcp_service.omnigent_factory": "1"}
    SqlAlchemyConversationStore(db_uri).set_labels(session_id, external_selection)
    expected = dict(external_selection)
    if open_gate and registered:
        expected[FACTORY_MCP_SELECTION] = "1"
    assert await _selection(client, session_id) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("features", "added"), [("", 0), ("factory", 1)], ids=["flag-off", "not-opted-in"]
)
async def test_a_gated_off_bundle_download_adds_at_most_the_project_read(
    make: Any, db_uri: str, features: str, added: int
) -> None:
    app, client, session_id = await make(features, opted_in=False)
    with recorded_statements(db_uri) as baseline:
        await _selection(client, session_id)
    app.state.factory.register_tool_provider(_Tools())
    with recorded_statements(db_uri) as gated:
        await _selection(client, session_id)
    extra = list(gated)
    for statement in baseline:
        extra.remove(statement)
    # SQLite runs its per-session PRAGMAs with each read; the reads are what count.
    reads = [statement for statement in extra if not statement.startswith("PRAGMA")]
    assert len(reads) == added and all("FROM projects" in statement for statement in reads)
    # With the flag off, not one statement is added.
    assert added or (extra == [] and len(gated) == len(baseline))
    assert not any(table in statement for statement in gated for table in FACTORY_TABLES)


@pytest.mark.asyncio
async def test_a_stored_factory_selection_is_never_honored(make: Any, db_uri: str) -> None:
    app, client, session_id = await make("", opted_in=True)
    app.state.factory.register_tool_provider(tools := _Tools())
    SqlAlchemyConversationStore(db_uri).set_labels(session_id, {FACTORY_MCP_SELECTION: "1"})
    assert await _selection(client, session_id) == {}
    assert (await _rpc(client, session_id, "tools/list")).status_code == 403
    assert tools.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("needs_approval", [False, True])
async def test_the_gateway_serves_factory_tools_and_asks_the_gate_on_every_call(
    make: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, needs_approval: bool
) -> None:
    from omnigent.policies.types import PolicyResult
    from omnigent.server.routes._sessions import orchestration
    from omnigent.server.routes._sessions.common import _pending_policy_ask_writes
    from omnigent.spec.types import Phase, PolicyAction

    app, client, session_id = await make("factory", opted_in=True)
    assert (await _rpc(client, session_id, "tools/list")).status_code == 404
    app.state.factory.register_tool_provider(tools := _Tools())
    # The runner's calls act for the turn's actor, which providers see.
    SqlAlchemyConversationStore(db_uri).set_labels(session_id, {_TURN_ACTOR_LABEL: ALICE})
    listed = await _rpc(client, session_id, "tools/list")
    assert [tool["name"] for tool in listed.json()["result"]["tools"]] == ["sys_ticket_list"]
    if needs_approval:
        evaluate = orchestration._evaluate_policy_with_fresh_engine

        async def ask(session_id, spec, store, conv, context):
            engine, result = await evaluate(session_id, spec, store, conv, context)
            if context.phase == Phase.TOOL_CALL:
                result = PolicyResult(action=PolicyAction.ASK, reason="Review the call")
            return engine, result

        monkeypatch.setattr(orchestration, "_evaluate_policy_with_fresh_engine", ask)
    called = await _rpc(
        client, session_id, "tools/call", {"name": "sys_ticket_list", "arguments": {"open": True}}
    )
    if needs_approval:
        result = called.json()["result"]
        assert result["resultType"] == "input_required", result
        assert not tools.calls
        elicitation_id = next(iter(result["inputRequests"]))
        SqlAlchemyConversationStore(db_uri).set_labels(
            session_id, {_TURN_ACTOR_LABEL: "role@example.test"}
        )
        try:
            called = await _rpc(
                client,
                session_id,
                "tools/call",
                {
                    "name": "sys_ticket_list",
                    "arguments": {"open": True},
                    "requestState": result["requestState"],
                    "inputResponses": {elicitation_id: {"action": "accept"}},
                },
            )
        finally:
            _pending_policy_ask_writes.pop(elicitation_id, None)
    assert called.json()["result"]["content"] == [{"type": "text", "text": "2 tickets"}]
    assert tools.calls == [(session_id, "sys_ticket_list", {"open": True}, {"run_as": ALICE})]
    other_runner = {RUNNER_TUNNEL_TOKEN_HEADER: "another-runner"}
    assert (await _rpc(client, session_id, "tools/list", **other_runner)).status_code == 404
    # Turning the project off takes effect on the next call, without a reconnect.
    project = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
    assert project is not None and project.project_id is not None
    settings = SqlAlchemyFactorySettingsStore(db_uri)
    settings.update(project.project_id, actor_user_id=None, changes={"enabled": False})
    for method in ("tools/list", "tools/call"):
        params = {"name": "sys_ticket_list", "arguments": {}}
        assert (await _rpc(client, session_id, method, params)).status_code == 403
    assert len(tools.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("ask_mode", [True, False], ids=["pi-ask", "ordinary-pi"])
async def test_pis_ask_only_path_files_on_another_board_only_after_one_card(
    make: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, ask_mode: bool
) -> None:
    """Pi's ask-only Factory path asks once before filing, and refuses what it can't ask."""
    app, client, session_id = await make("factory", opted_in=True)
    # The target board's own checks are covered with the filing tool.
    monkeypatch.setattr(app.state.factory, "preflight_tool_request", AsyncMock(return_value=None))
    app.state.factory.register_tool_provider(
        tools := _Tools("project_ticket_file", "ticket_comment")
    )
    SqlAlchemyConversationStore(db_uri).update_conversation(
        session_id,
        harness_override="pi-native",
        terminal_launch_args=PERMISSION_LAUNCH_ARGS["pi-native"]["ask"] if ask_mode else None,
    )
    path = "/v1/factory/mcp/pi-ask"
    comment = {"name": "ticket_comment", "arguments": {"ticket_id": "a" * 32, "text": "Hi"}}
    for method, params in (("tools/list", None), ("tools/call", comment)):
        refused = (await _rpc(client, session_id, method, params, path=path)).json()
        assert refused["error"]["code"] in (-32601, -32602), refused
    filing = {"name": "project_ticket_file", "arguments": {"project_id": "p2", "title": "Fix"}}
    # Like the plain path, it refuses another runner, and a peer calling as this session.
    conversations = SqlAlchemyConversationStore(db_uri)
    pi_session = conversations.get_conversation(session_id)
    assert pi_session is not None and pi_session.project_id is not None
    peer = (await create_test_session(client))["id"]
    conversations.set_conversation_project(peer, pi_session.project_id)
    conversations.set_runner_id(peer, token_bound_runner_id(TOKEN))
    for headers, status in (
        ({RUNNER_TUNNEL_TOKEN_HEADER: "another-runner"}, 404),
        ({ORCHESTRATION_SOURCE_HEADER: peer}, 403),
    ):
        for endpoint in ("/v1/factory/mcp", path):
            response = await _rpc(
                client, session_id, "tools/call", filing, path=endpoint, **headers
            )
            assert response.status_code == status, (endpoint, response.text)
    assert tools.calls == []
    first = (await _rpc(client, session_id, "tools/call", filing, path=path)).json()
    if not ask_mode:
        assert "isn't in Pi's ask mode" in first["error"]["message"], first
        assert tools.calls == []
        return
    result = first["result"]
    assert result["resultType"] == "input_required", result
    [(elicitation_id, card)] = result["inputRequests"].items()
    assert "file a ticket on another board, project 'p2'" in card["params"]["message"]
    assert tools.calls == []
    retry = {
        **filing,
        "requestState": result["requestState"],
        "inputResponses": {elicitation_id: {"action": "accept"}},
    }
    try:
        retried = await _rpc(client, session_id, "tools/call", retry, path=path)
    finally:
        _pending_policy_ask_writes.pop(elicitation_id, None)
    assert retried.json()["result"]["content"] == [{"type": "text", "text": "2 tickets"}]
    assert [call[1] for call in tools.calls] == ["project_ticket_file"]


def test_no_catalog_entry_or_session_selection_can_claim_the_factory_service() -> None:
    with pytest.raises(ValueError, match="pattern"):
        McpRegistryConfig(
            services=[
                McpService(
                    id=FACTORY_MCP_SERVICE,
                    title="Mine",
                    url="https://example.com/mcp",
                    auth="none",
                    tools=["sys_ticket_list"],
                )
            ]
        )
    external = McpService(
        id="omnigent_factory",
        title="External tools",
        url="https://example.com/mcp",
        auth="none",
        tools=["search"],
    )
    assert McpRegistryConfig(services=[external]).services == [external]
    selection = RegistryMcpSelection()
    with pytest.raises(Exception, match="Invalid MCP service id"):
        selection.validate(cast(Any, None), [FACTORY_MCP_SERVICE], spec=None, user_id=None)
    labels = {FACTORY_MCP_SELECTION: "1", "omnigent.mcp_service.omnigent_factory": "1"}
    assert selection.selected_services(labels) == ("omnigent_factory",)


def _token_usage_events(caplog: pytest.LogCaptureFixture) -> list[tuple[str, dict[str, Any]]]:
    return [
        (record.session_id, record.attributes)
        for record in caplog.records
        if getattr(record, "event_name", None) == "factory_token_usage"
    ]


def _hook_events(app: FastAPI) -> list[Any]:
    events: list[Any] = []
    app.state.factory.on_cost_delta(events.append, enabled=lambda: True)
    app.state.factory.on_turn_end(events.append, enabled=lambda: True)
    return events


@pytest.mark.asyncio
async def test_session_hooks_stay_idle_until_a_callback_registers(make: Any, db_uri: str) -> None:
    _, _, session_id = await make("factory", opted_in=True)
    conversation = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
    _record_daily_cost(conversation, 0.25, SqlAlchemyConversationStore(db_uri))
    await session_hooks.notify_stored_turn_end(
        session_id, "completed", SqlAlchemyConversationStore(db_uri)
    )
    assert session_hooks._hooks == [] and session_hooks._worker is None
    assert session_hooks._queue.qsize() == 0


@pytest.mark.asyncio
@GATES
async def test_hook_callbacks_run_off_the_path_only_in_factory_sessions(
    make: Any,
    db_uri: str,
    caplog: pytest.LogCaptureFixture,
    features: str,
    opted_in: bool,
    open_gate: bool,
) -> None:
    from omnigent.server.routes._sessions.orchestration import _accumulate_session_usage

    app, _, session_id = await make(features, opted_in=opted_in)
    events = _hook_events(app)
    conversations = SqlAlchemyConversationStore(db_uri)
    conversation = conversations.get_conversation(session_id)
    caplog.set_level(logging.INFO, logger="omnigent.factory.runtime")
    counts = {"input_tokens": 1200, "output_tokens": 300, "total_tokens": 1500}
    counts.update(cache_read_input_tokens=800, cache_creation_input_tokens=40)
    usage = {**counts, "model": "example-model", "cost_usd": 0.25}
    with recorded_statements(db_uri) as statements:
        _accumulate_session_usage({"usage": usage}, session_id, conversations)
        # A response without token counts reaches no hook.
        _accumulate_session_usage({"usage": {"cost_usd": 0.5}}, session_id, conversations)
        await session_hooks.notify_stored_turn_end(
            session_id, "completed", conversations, before_position=conversation.next_position
        )
        assert session_hooks.flush_session_hooks(timeout=budget(5.0))
    if not open_gate:
        assert not any(table in statement for statement in statements for table in FACTORY_TABLES)
        assert events == []
        assert _token_usage_events(caplog) == []
        return
    cost, turn = events
    assert (cost.conversation.id, cost.owner_id, cost.delta_usd) == (session_id, None, 0.25)
    assert (turn.conversation.id, turn.status) == (session_id, "completed")
    del counts["total_tokens"]
    ids = {"project_id": conversation.project_id, "identity_id": None}
    ids["root_session_id"] = conversation.root_conversation_id
    assert _token_usage_events(caplog) == [
        (session_id, {**ids, "model": "example-model", **counts})
    ]
    # Deleted before its usage was stored: the retained snapshot logs no tokens.
    caplog.clear()
    assert await conversations.delete_conversation(session_id, run_delete_hooks=False)
    _accumulate_session_usage(
        {"usage": usage}, session_id, conversations, conversation=conversation
    )
    assert session_hooks.flush_session_hooks(timeout=budget(5.0))
    assert _token_usage_events(caplog) == []


@pytest.mark.asyncio
async def test_native_cost_report_notifies_only_once_its_write_commits(
    make: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server.routes._sessions.orchestration import _persist_native_cumulative_usage

    app, _, session_id = await make("factory", opted_in=True)
    conversations = SqlAlchemyConversationStore(db_uri)
    _persist_native_cumulative_usage(session_id, {"cumulative_cost_usd": 0.25}, conversations)
    assert session_hooks.flush_session_hooks()
    events = _hook_events(app)
    write = conversations.set_session_usage

    def rolled_back(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("usage write rolled back")

    monkeypatch.setattr(conversations, "set_session_usage", rolled_back)
    with pytest.raises(RuntimeError, match="rolled back"):
        _persist_native_cumulative_usage(session_id, {"cumulative_cost_usd": 0.75}, conversations)
    assert session_hooks.flush_session_hooks()
    assert events == []

    # The forwarder sends the same cumulative report again; its growth reaches the hooks once.
    monkeypatch.setattr(conversations, "set_session_usage", write)
    _persist_native_cumulative_usage(session_id, {"cumulative_cost_usd": 0.75}, conversations)
    assert session_hooks.flush_session_hooks()
    assert [(event.conversation.id, event.delta_usd) for event in events] == [
        (session_id, pytest.approx(0.5))
    ]
    saved = conversations.get_conversation(session_id)
    assert saved is not None and saved.session_usage["total_cost_usd"] == pytest.approx(0.75)


@pytest.mark.asyncio
async def test_native_usage_reports_log_token_growth_only_when_they_carry_tokens(
    make: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from omnigent.llms import context_window
    from omnigent.onboarding import provider_config
    from omnigent.server.routes._sessions.orchestration import _persist_native_cumulative_usage
    from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY

    # An unpriced model: its token growth is still logged.
    monkeypatch.setattr(context_window, "fetch_model_pricing_with_provider", lambda *a, **k: None)
    monkeypatch.setattr(provider_config, "load_config", dict)
    app, _, session_id = await make("factory", opted_in=True)
    identity_id = uuid.uuid4().hex
    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.set_labels(session_id, {PROJECT_IDENTITY_LABEL_KEY: identity_id})
    first = {"cumulative_input_tokens": 1000, "cumulative_cache_read_input_tokens": 400}
    _persist_native_cumulative_usage(
        session_id, {**first, "cumulative_output_tokens": 50}, conversations
    )
    assert session_hooks.flush_session_hooks()
    _hook_events(app)
    caplog.set_level(logging.INFO, logger="omnigent.factory.runtime")
    caplog.clear()
    later = {"model": "example-model", "cumulative_output_tokens": 150}
    later.update(cumulative_input_tokens=3000, cumulative_cache_read_input_tokens=1000)
    baseline = conversations.get_conversation(session_id)
    _persist_native_cumulative_usage(session_id, later, conversations)
    # A repeated report adds no tokens, even one that overlapped and read the same baseline.
    _persist_native_cumulative_usage(session_id, later, conversations)
    with monkeypatch.context() as overlap:
        overlap.setattr(conversations, "get_conversation", lambda _session_id: baseline)
        _persist_native_cumulative_usage(session_id, later, conversations)
    # A cost-only report (as claude-native sends) has none.
    _persist_native_cumulative_usage(session_id, {"cumulative_cost_usd": 1.0}, conversations)
    assert session_hooks.flush_session_hooks()
    assert conversations.get_conversation(session_id).session_usage["input_tokens"] == 2000
    root_session_id = conversations.get_conversation(session_id).root_conversation_id
    ids = {"project_id": conversations.get_conversation(session_id).project_id}
    ids.update(root_session_id=root_session_id, identity_id=identity_id)
    tokens = {"model": "example-model", "input_tokens": 1400, "output_tokens": 100}
    tokens.update(cache_read_input_tokens=600, cache_creation_input_tokens=0)
    assert _token_usage_events(caplog) == [(session_id, {**ids, **tokens})]


@pytest.mark.asyncio
async def test_failing_slow_or_overflowing_hooks_never_reach_the_caller(
    make: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    app, _, session_id = await make("factory", opted_in=True)
    release = threading.Event()

    def stuck(_event: Any) -> None:
        release.wait(5)
        raise RuntimeError("hook broke")

    app.state.factory.on_turn_end(stuck, enabled=lambda: True)
    monkeypatch.setattr(session_hooks, "_queue", queue.Queue(1))
    monkeypatch.setattr(session_hooks, "SLOW_HOOK_SECONDS", 0.0)
    caplog.set_level(logging.WARNING)
    conversations = SqlAlchemyConversationStore(db_uri)
    conversation = conversations.get_conversation(session_id)
    assert conversation is not None
    for _ in range(5):
        await session_hooks.notify_stored_turn_end(
            session_id, "failed", conversations, before_position=conversation.next_position
        )
    release.set()
    assert session_hooks.flush_session_hooks(timeout=budget(5.0))
    drops = [record for record in caplog.records if "Dropped" in record.getMessage()]
    assert len(drops) == 1
    assert any("hook failed" in record.getMessage() for record in caplog.records)
    assert any("took" in record.getMessage() for record in caplog.records)


@pytest.mark.asyncio
async def test_with_permissions_and_the_flag_off_nothing_adds_a_statement(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    conversations = SqlAlchemyConversationStore(db_uri)
    app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=conversations,
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
        permission_store=SqlAlchemyPermissionStore(db_uri),
        project_store=SqlAlchemyProjectStore(db_uri),
        auth_provider=UnifiedAuthProvider(source="header"),
        feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": ""}),
    )
    alice = {"X-Forwarded-Email": ALICE}
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        try:
            response = await client.post("/v1/projects", json={"name": "Board"}, headers=alice)
            project = response.json()["id"]
            settings = SqlAlchemyFactorySettingsStore(db_uri)
            settings.update(project, actor_user_id=ALICE, changes={"enabled": True})
            session_id = (await create_test_agent(client, user=ALICE))["_session_id"]
            conversations.set_conversation_project(session_id, project)
            conversation = conversations.get_conversation(session_id)

            async def download_cost_and_turn_end() -> list[str]:
                with recorded_statements(db_uri) as statements:
                    response = await client.get(
                        f"/v1/sessions/{session_id}/agent/contents",
                        headers={**alice, MCP_SELECTION_HEADER: "1"},
                    )
                    assert json.loads(response.headers[MCP_SELECTION_HEADER]) == {}
                    _record_daily_cost(conversation, 0.25, conversations)
                    session_hooks.notify_turn_end(conversation, ALICE, "completed")
                    assert session_hooks.flush_session_hooks(timeout=budget(5.0))
                return statements

            await download_cost_and_turn_end()  # warms the server's caches
            baseline = await download_cost_and_turn_end()
            app.state.factory.register_tool_provider(_Tools())
            events: list[Any] = []
            # Factory is off deployment-wide, so the turn-end callback isn't registered.
            deployment = lambda: factory_enabled(app.state.feature_flags)  # noqa: E731
            app.state.factory.on_turn_end(events.append, enabled=deployment)
            # A cost callback registered anyway runs no query while the owner's flag is off.
            app.state.factory.on_cost_delta(events.append, enabled=lambda: True)
            assert await download_cost_and_turn_end() == baseline
            assert events == []

            app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory"})
            app.state.factory.on_turn_end(events.append, enabled=deployment)
            await session_hooks.notify_stored_turn_end(
                session_id, "completed", conversations, owner_id=ALICE
            )
            assert session_hooks.flush_session_hooks(timeout=budget(5.0))
            assert len(events) == 1
            events.clear()
            app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": ""})
            with recorded_statements(db_uri) as statements:
                await session_hooks.notify_stored_turn_end(
                    session_id, "completed", conversations, owner_id=ALICE
                )
                assert session_hooks.flush_session_hooks(timeout=budget(5.0))
            assert statements == []
            assert events == []

            class OwnerFlags(FeatureFlags):
                def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
                    return (
                        user_id == ALICE
                        if feature is Feature.FACTORY
                        else super().enabled_for(feature, user_id)
                    )

            app.state.feature_flags = OwnerFlags()
            peer = "peer@example.com"
            shared = SqlAlchemyProjectStore(db_uri).get(project, user_id=ALICE)
            assert shared is not None
            SqlProjectShareProvider(db_uri).grant(shared, peer, LEVEL_EDIT, actor=ALICE)
            peer_session = (await create_test_agent(client, user=peer))["_session_id"]
            conversations.set_conversation_project(peer_session, project)
            peer_conversation = conversations.get_conversation(peer_session)
            assert peer_conversation is not None
            assert not app.state.factory.enabled_for(peer)
            _record_daily_cost(peer_conversation, 0.25, conversations)
            await session_hooks.notify_stored_turn_end(
                peer_session,
                "completed",
                conversations,
                owner_id=peer,
                before_position=peer_conversation.next_position,
            )
            assert session_hooks.flush_session_hooks(timeout=budget(5.0))
            cost, turn = events
            assert (cost.conversation.id, cost.owner_id) == (peer_session, peer)
            assert (turn.conversation.id, turn.owner_id) == (peer_session, peer)
            events.clear()
            settings.update(project, actor_user_id=ALICE, changes={"enabled": False})
            _record_daily_cost(peer_conversation, 0.25, conversations)
            await session_hooks.notify_stored_turn_end(
                peer_session,
                "completed",
                conversations,
                owner_id=peer,
                before_position=peer_conversation.next_position,
            )
            assert session_hooks.flush_session_hooks(timeout=budget(5.0))
            assert events == []
        finally:
            app.state.factory.close()


@pytest.mark.asyncio
async def test_hooks_register_only_where_factory_is_on_deployment_wide(make: Any) -> None:
    app, _, _ = await make("factory", opted_in=True)
    app.state.factory.on_cost_delta(print, enabled=lambda: False)
    app.state.factory.on_turn_end(print, enabled=lambda: False)
    assert session_hooks._hooks == [] and session_hooks._worker is None
    # The flag is read without the registering caller's user scope.
    with account_authority_scope(ALICE, "generation"):
        app.state.factory.on_turn_end(print, enabled=lambda: current_account_user() is None)
    assert session_hooks._hooks == [app.state.factory]


@pytest.mark.asyncio
async def test_hooks_run_in_the_submitting_workspace_and_identity(make: Any, db_uri: str) -> None:
    app, _, _ = await make("factory", opted_in=False)
    seen: list[tuple[str, int, str | None]] = []

    def record(event: Any) -> None:
        seen.append((type(event).__name__, current_workspace_id(), current_account_user()))

    app.state.factory.on_cost_delta(record, enabled=lambda: True)
    app.state.factory.on_turn_end(record, enabled=lambda: True)
    conversations = SqlAlchemyConversationStore(db_uri)
    with workspace_scope(7):
        project = SqlAlchemyProjectStore(db_uri).create(uuid.uuid4().hex, "Board", None)
        settings = SqlAlchemyFactorySettingsStore(db_uri)
        settings.update(project.id, actor_user_id=None, changes={"enabled": True})
        conversation = conversations.create_conversation(project_id=project.id)
        with account_authority_scope(ALICE, "generation"):
            session_hooks.notify_cost_delta(conversation, None, 0.25)
            session_hooks.notify_turn_end(conversation, ALICE, "completed")
    assert session_hooks.flush_session_hooks(timeout=budget(5.0))
    assert seen == [("SessionCostDelta", 7, ALICE), ("SessionTurnEnd", 7, ALICE)]


@pytest.mark.asyncio
async def test_a_hook_event_from_a_shared_read_scope_opens_its_own_session(
    make: Any, db_uri: str
) -> None:
    """The worker never reuses the submitting request's shared read sessions."""
    from omnigent.db import utils as db_utils

    app, _, session_id = await make("factory", opted_in=True)
    seen: list[Any] = []

    def record(_event: Any) -> None:
        seen.append(db_utils._shared_read_sessions.get())

    app.state.factory.on_cost_delta(record, enabled=lambda: True)
    app.state.factory.on_turn_end(record, enabled=lambda: True)
    conversations = SqlAlchemyConversationStore(db_uri)
    with db_utils.shared_read_scope():
        conversation = conversations.get_conversation(session_id)
        assert db_utils._shared_read_sessions.get()
        _record_daily_cost(conversation, 0.25, conversations)
        await session_hooks.notify_stored_turn_end(
            session_id, "completed", conversations, before_position=conversation.next_position
        )
    assert session_hooks.flush_session_hooks(timeout=budget(5.0))
    # Both events still passed the gate, which read through a session of its own.
    assert seen == [None, None]


@pytest.mark.asyncio
@GATES
async def test_a_turn_end_wakes_the_ticket_delivery_worker_only_in_factory_sessions(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    features: str,
    opted_in: bool,
    open_gate: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wakes: list[FactoryNotifications] = []
    original_wake = FactoryNotifications.wake
    startup_complete = asyncio.Event()
    original_run_pass = FactoryNotifications.run_pass

    async def record_pass(worker: FactoryNotifications) -> bool:
        result = await original_run_pass(worker)
        startup_complete.set()
        return result

    def record_wake(worker: FactoryNotifications) -> None:
        wakes.append(worker)
        original_wake(worker)

    monkeypatch.setattr(FactoryNotifications, "wake", record_wake)
    monkeypatch.setattr(FactoryNotifications, "run_pass", record_pass)
    app = _app(db_uri, tmp_path, features)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            project = (await client.post("/v1/projects", json={"name": "Board"})).json()["id"]
            if opted_in:
                settings = SqlAlchemyFactorySettingsStore(db_uri)
                settings.update(project, actor_user_id=None, changes={"enabled": True})
            session_id = (await create_test_session(client))["id"]
            conversations = SqlAlchemyConversationStore(db_uri)
            conversations.set_conversation_project(session_id, project)
            conversation = conversations.get_conversation(session_id)
            assert conversation is not None
            # The worker's own startup scan must finish before counting the hook's SQL.
            if app.state.factory is not None:
                await asyncio.wait_for(startup_complete.wait(), timeout=budget(1))
            wakes.clear()
            with recorded_statements(db_uri) as statements:
                await session_hooks.notify_stored_turn_end(
                    session_id,
                    "completed",
                    conversations,
                    before_position=conversation.next_position,
                )
                assert session_hooks.flush_session_hooks(timeout=budget(5.0))
                # The worker runs on this loop; give it time to read the outbox.
                for _ in range(50):
                    await asyncio.sleep(0.02)
                    if any("project_ticket_events" in statement for statement in statements):
                        break
    assert len(wakes) == int(open_gate)
    outbox = [statement for statement in statements if "project_ticket_events" in statement]
    assert bool(outbox) is open_gate
    if not open_gate:
        assert not any(table in statement for statement in statements for table in FACTORY_TABLES)
    assert session_hooks._worker is None


@pytest.mark.asyncio
async def test_notification_worker_delivers_for_a_scoped_owner_and_obeys_background_gate(
    runtime_init: None, db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
    from omnigent.factory.ticket_store import (
        NOTIFICATION_BATCH_PENDING,
        NOTIFICATION_PENDING,
        NOTIFICATION_QUEUED,
        NOTIFICATION_ROUTER_PENDING,
        EventActor,
        notification_batch,
    )
    from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY

    class OwnerFlags(FeatureFlags):
        def enabled(self, feature: Feature) -> bool:
            return False if feature is Feature.FACTORY else super().enabled(feature)

        def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
            if feature is Feature.FACTORY:
                return user_id is None  # The owner on a single-user server.
            return super().enabled_for(feature, user_id)

    workers: list[FactoryNotifications] = []
    delivered: list[tuple[str, str | None, str, str]] = []

    async def idle(worker: FactoryNotifications) -> None:
        workers.append(worker)

    outcome: list[bool | None] = [True]

    async def deliver(session_id: str, request: TurnDeliveryRequest) -> bool | None:
        assert request.user_id is None and request.project_id == project_id
        assert request.workspace_id == current_workspace_id()
        delivered.append((session_id, request.automatic, request.text, request.stable_id))
        return outcome[0]

    monkeypatch.setattr(FactoryNotifications, "_run", idle)
    app = _app(db_uri, tmp_path, "")
    app.state.feature_flags = OwnerFlags()
    app.state.factory_background_gate = True
    async with app.router.lifespan_context(app):
        await asyncio.sleep(0)
        [worker] = workers
        actual_deliver = worker._deliver
        default_delivery = getattr(app.state, "turn_delivery", None)
        app.state.turn_delivery = SimpleNamespace(deliver=deliver)
        factory = app.state.factory
        project_id = "1234567890abcdef1234567890abcdef"
        SqlAlchemyProjectStore(db_uri).create(project_id, "Board", None)
        factory.settings.update(project_id, actor_user_id=None, changes={"enabled": True})
        store = SqlAlchemyConversationStore(db_uri)
        session = store.create_conversation(
            project_id=project_id,
            labels={PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID},
            agent_id=uuid.uuid4().hex,
            runner_id="factory-runner",
        )
        request = TurnDeliveryRequest(
            workspace_id=current_workspace_id(),
            project_id="e" * 32,
            stable_id="c" * 32,
            text="Wrong project",
            user_id=None,
        )
        assert await default_delivery.deliver(session.id, request) is False
        with recorded_statements(db_uri) as wrong_workspace:
            assert (
                await default_delivery.deliver(
                    session.id,
                    request.model_copy(
                        update={
                            "workspace_id": current_workspace_id() + 1,
                            "project_id": project_id,
                        }
                    ),
                )
                is False
            )
        assert wrong_workspace == [] and store.get_item(session.id, request.stable_id) is None
        assert factory.identities.set_active_session(project_id, LEAD_IDENTITY_UUID, session.id)
        ticket = factory.tickets.create_ticket(
            project_id,
            title="Check the fix",
            description="",
            stage_id="open",
            actor=EventActor(None),
            payload={"title": "Check the fix"},
            events=[("comment", {"text": "@Lead please check"})],
        )
        assert factory_enabled(app.state.feature_flags) is False
        assert factory.project_active(factory.project(project_id))
        app.state.factory_background_gate = False
        with recorded_statements(db_uri) as statements:
            await worker.run_pass()
        assert statements == [] and delivered == []
        app.state.factory_background_gate = True
        await worker.run_pass()
        assert len(delivered) == 1 and delivered[0][1] is None
        assert "@Lead please check" in delivered[0][2]
        assert all(
            "notification_batch" not in event.payload
            for event in factory.tickets.list_events(project_id, ticket.id).items
        )
        app.state.feature_flags = OwnerFlags(frozenset({Feature.FACTORY_DIGEST_WRITES}))
        await worker.run_pass()
        mention_handoff, creation_digest = delivered
        assert mention_handoff[:2] == (session.id, None)
        assert "@Lead please check" in mention_handoff[2]
        assert creation_digest[:2] == (session.id, "ticket_update")
        assert "Ticket activity for you as the project's router" in creation_digest[2]
        assert "Check the fix" in creation_digest[2]
        assert mention_handoff[3] and creation_digest[3]
        assert mention_handoff[3] != creation_digest[3]
        await worker.run_pass()
        replica = FactoryNotifications(factory, actual_deliver)
        await replica.run_pass()
        assert delivered == [mention_handoff, creation_digest]

        outcome[0] = False
        assert (
            await actual_deliver(
                session,
                "Drop this turn",
                actor=TurnActor(None),
                stable_id="f" * 32,
                automatic=None,
            )
            is False
        )
        outcome[0] = None
        through_interface = factory.tickets.append_event(
            project_id,
            ticket.id,
            kind="comment",
            actor=EventActor(None),
            payload={"text": "@Lead injected delivery"},
            notification_state=NOTIFICATION_PENDING,
        )
        assert through_interface is not None
        await worker.run_pass()
        unanswered = delivered[-1]
        # An unanswered router delivery retains its retryable claim, excluding a new pair.
        assert (
            factory.tickets.notification_event(through_interface).notification_state
            == NOTIFICATION_ROUTER_PENDING
        )
        outcome[0] = True
        retry_interface = FactoryNotifications(
            factory, actual_deliver, batch_writes_enabled=lambda: True
        )
        await retry_interface.run_pass()
        assert (
            factory.tickets.notification_event(through_interface).notification_state
            == NOTIFICATION_QUEUED
        )
        assert delivered[-1] == unanswered
        accepted = list(delivered)
        await retry_interface.run_pass()
        assert delivered == accepted

        # Keep the adapter's retry contract here; real capacity is tested at the service layer.
        app.state.turn_delivery = default_delivery
        monkeypatch.setattr(app.state, "tunnel_registry", {"factory-runner": object()})
        inputs = app.state.session_inputs
        assert inputs is not None
        enqueue = inputs.enqueue

        async def refuse(*_args, **_kwargs):
            raise OmnigentError("Input was not saved", code=ErrorCode.CONFLICT)

        monkeypatch.setattr(inputs, "enqueue", refuse)
        waiting = factory.tickets.create_ticket(
            project_id,
            title="Wait for acceptance",
            description="",
            stage_id="open",
            actor=EventActor(None),
            payload={"title": "Wait for acceptance"},
        )
        await worker.run_pass()
        [event] = factory.tickets.list_events(project_id, waiting.id).items
        assert event.notification_state == NOTIFICATION_BATCH_PENDING
        batch = notification_batch(event)
        assert store.get_item(session.id, batch.input_id) is None

        async def hold(*_args):
            await asyncio.Future()

        monkeypatch.setattr(inputs, "enqueue", enqueue)
        monkeypatch.setattr(inputs, "dispatch", hold)
        retry = FactoryNotifications(factory, actual_deliver, batch_writes_enabled=lambda: True)
        await retry.run_pass()
        [settled] = factory.tickets.list_events(project_id, waiting.id).items
        assert settled.notification_state == NOTIFICATION_QUEUED
        saved = store.get_item(session.id, batch.input_id)
        assert saved is not None and saved.data.startup_options.automatic == "ticket_update"

        # A lost HTTP acknowledgement must not settle the real outbox event.
        from omnigent.planes.http_client import HttpTurnDelivery

        def timeout(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("Reply lost", request=request)

        async with HttpTurnDelivery(
            token="test-plane-token", transport=httpx.MockTransport(timeout)
        ) as remote:
            app.state.turn_delivery = remote
            unconfirmed = factory.tickets.create_ticket(
                project_id,
                title="Unconfirmed remote input",
                description="",
                stage_id="open",
                actor=EventActor(None),
                payload={"title": "Unconfirmed remote input"},
            )
            await retry.run_pass()
            [pending] = factory.tickets.list_events(project_id, unconfirmed.id).items
            assert pending.notification_state == NOTIFICATION_BATCH_PENDING

        # Owner eligibility must survive the real HTTP boundary, not just a timeout fake.
        from omnigent.planes.handlers import SharedTokenAuth, create_session_plane_app

        internal = create_session_plane_app(app, auth=SharedTokenAuth("test-plane-token"))
        async with HttpTurnDelivery(
            token="test-plane-token", transport=httpx.ASGITransport(app=internal)
        ) as remote:
            scoped = TurnDeliveryRequest(
                workspace_id=current_workspace_id(),
                project_id=project_id,
                stable_id="2" * 32,
                text="Owner-scoped delivery",
                user_id=None,
            )
            assert await remote.deliver(session.id, scoped) is True
            assert store.get_item(session.id, scoped.stable_id) is not None
            factory.settings.update(project_id, actor_user_id=None, changes={"enabled": False})
            refused = scoped.model_copy(update={"stable_id": "3" * 32})
            assert await remote.deliver(session.id, refused) is False
            assert store.get_item(session.id, refused.stable_id) is None
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=internal), base_url="http://plane"
            ) as raw:
                response = await raw.post(
                    f"/internal/v1/sessions/{session.id}/turns",
                    headers={"X-Omnigent-Plane-Token": "test-plane-token"},
                    json=refused.model_dump(),
                )
                assert response.status_code == 404 and response.json()["code"] == "gone"
