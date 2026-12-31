"""Guard Factory tool authority, live-role coordination and work-preserving replacement."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import time
import uuid
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from omnigent.db.db_models import workspace_scope
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory import project_settings
from omnigent.factory.helper_limit import MAX_CONCURRENT_HELPERS_SETTING
from omnigent.factory.identity_store import (
    LEAD_IDENTITY_UUID,
    REVIEWER_SETTING,
    ROUTER_SETTING,
    SqlAlchemyProjectIdentityStore,
)
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.role_agents import native_copy_id
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.factory.tools import (
    TOOLS,
    FactoryTools,
    _Call,
    _project,
    _set_stages,
    parse_tool_arguments,
)
from omnigent.harnesses.claude_native.bridge import (
    _TOOL_RELAY_FILE,
    _read_json_file,
    start_tool_relay,
)
from omnigent.harnesses.pi_native.bridge import (
    inject_relay_into_config,
    prepare_bridge_dir,
    write_extension_files,
)
from omnigent.mcp_selection import FACTORY_MCP_SELECTION, FACTORY_MCP_SERVICE, MCP_SELECTION_HEADER
from omnigent.native.native_coding_agents import (
    CLAUDE_NATIVE_AGENT_NAME,
    CLAUDE_NATIVE_CODING_AGENT,
    CODEX_NATIVE_AGENT_NAME,
)
from omnigent.planes.routes import iter_effective_routes
from omnigent.planes.session_harness import (
    resolve_continuation_harness,
    resolve_session_harness,
)
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.runner.proxy_mcp_manager import ProxyMcpManager
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_OWNER, LEVEL_READ
from omnigent.server.routes._sessions.common import _TURN_ACTOR_LABEL, _TURN_LEVEL_CAP_LABEL
from omnigent.server.schemas import ProjectSessionCreateRequest
from omnigent.spec.types import AgentSpec, MCPServerConfig
from omnigent.stores.conversation_store import (
    CREATED_BY_SESSION_LABEL_KEY,
    FACTORY_STARTED_BY_LABEL_KEY,
    PROJECT_IDENTITY_LABEL_KEY,
    PROJECT_IDENTITY_PENDING_LABEL_KEY,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.polling import poll_until_async
from tests._helpers.statements import recorded_statements
from tests.budgets import budget
from tests.server.helpers import FakeSandboxLauncher, create_test_agent, session_create_request
from tests.server.integration.test_sessions_web_send_stable_id import _stub_runner
from tests.server.routes.test_factory_identity_sessions import (
    AGENT_SPECS,
    ALICE,
    HEADERS,
    IDENTITY_AGENT_ID,
    NATIVE_AGENT_ID,
    NATIVE_PARENT_AGENT_ID,
    PROJECT_AGENT_ID,
    SDK_BYPASS_AGENT_ID,
    _agent_in,
    _message,
    _online_host,
    _project_with_identity,
    _project_without_agents,
    _start,
    _use_role_form,
    client_for,  # noqa: F401
)
from tests.server.routes.test_factory_routes import BOB, _share
from tests.server.test_factory_lifecycle import FACTORY_TABLES

pytestmark = pytest.mark.asyncio

#: How a native harness names a Factory tool.
NATIVE_PREFIX = f"mcp__omnigent__{FACTORY_MCP_SERVICE}__"
#: The owner-in-person identity actions no tool may offer.
OWNER_IN_PERSON = ("delete", "retire", "restore", "router")
SHA = "0123456789abcdef0123456789abcdef01234567"


def _with_tools(client: httpx.AsyncClient, db_uri: str) -> None:
    """Register the tools as the server's startup does; these test apps skip it."""
    factory = client._transport.app.state.factory
    factory.register_tool_provider(FactoryTools(factory))


def _session_of(headers: dict[str, str]) -> tuple[str, str]:
    return headers[ORCHESTRATION_SOURCE_HEADER], headers[RUNNER_TUNNEL_TOKEN_HEADER]


async def _rpc(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    method: str,
    params: Any = None,
    *,
    endpoint: str = "/v1/factory/mcp",
) -> httpx.Response:
    session_id, token = _session_of(headers)
    return await client.post(
        endpoint,
        headers={
            **HEADERS,
            "X-Forwarded-Email": headers.get("X-Forwarded-Email", ALICE),
            "X-Omnigent-Session-Id": session_id,
            RUNNER_TUNNEL_TOKEN_HEADER: token,
        },
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
    )


async def _call(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    tool: str,
    /,
    *,
    parse_json: bool = True,
    **arguments: Any,
) -> tuple[bool, Any]:
    """Call *tool* from the session in *headers*: whether it failed, and its output."""
    response = await _rpc(client, headers, "tools/call", {"name": tool, "arguments": arguments})
    assert response.status_code == 200, response.text
    assert "result" in response.json(), response.text
    result = response.json()["result"]
    text = result["content"][0]["text"]
    if result.get("isError"):
        return True, text
    return False, json.loads(text) if parse_json else text


def _as(db_uri: str, headers: dict[str, str], user: str) -> None:
    """Make *user* the actor of the session's turn, as a message from them does."""
    SqlAlchemyConversationStore(db_uri).set_labels(
        headers[ORCHESTRATION_SOURCE_HEADER], {_TURN_ACTOR_LABEL: user}
    )


def _damage_cap(db_uri: str, headers: dict[str, str], cap: str) -> None:
    """Write *cap* as the session's level cap straight into the store, as a damaged or
    hand-edited row would carry it; the server itself writes one only at creation."""
    SqlAlchemyConversationStore(db_uri).set_labels(
        headers[ORCHESTRATION_SOURCE_HEADER], {_TURN_LEVEL_CAP_LABEL: cap}
    )


def _cap_label(db_uri: str, session_id: str) -> str | None:
    labels = SqlAlchemyConversationStore(db_uri).get_labels(session_id, (_TURN_LEVEL_CAP_LABEL,))
    return labels.get(_TURN_LEVEL_CAP_LABEL)


async def test_tool_names_fit_native_harnesses_and_leave_owner_actions_out() -> None:
    names = [tool.name for tool in TOOLS]
    assert len(names) == len(set(names))
    for name in names:
        assert re.fullmatch(r"[a-z][a-z_]*", name) and not name.startswith("sys_"), name
        assert len(NATIVE_PREFIX + name) <= 64, name
        assert not any(action in name for action in OWNER_IN_PERSON), name
    # Choosing reviewers stays a person's too, but for the Lead's one first choice.
    assert [name for name in names if "reviewer" in name] == ["reviewer_set"]
    for tool in TOOLS:
        if tool.name.startswith("identity_") and tool.name != "identity_session":
            text = tool.description + json.dumps(tool.arguments.model_json_schema())
            assert "project-specific instructions" in text.lower(), tool.name


@pytest.mark.parametrize("grant_count", [100, 101])
async def test_gateway_owner_read_uses_one_bounded_select(
    client_for: Any,  # noqa: F811
    db_uri: str,
    grant_count: int,
) -> None:
    """A returned-row limit alone must not leave the owner's input scan unbounded."""
    import sqlalchemy as sa
    from fastapi import Request

    from omnigent.db.utils import get_or_create_engine
    from omnigent.server.mcp_policy_adapter import McpPolicyAdapter

    client = client_for("factory")
    _with_tools(client, db_uri)
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    agent = _agent_in(db_uri, project_id)
    session_id, _ = _session_of(agent)
    app = client._transport.app
    for index in range(grant_count - 1):
        app.state.permission_store.grant(f"reader-{index:03}@example.test", session_id, LEVEL_READ)
    store = app.state.factory.conversation_store
    source = store.get_conversation(session_id)
    assert source is not None

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b'{"method":"tools/list"}'}

    request = Request(
        {
            "type": "http",
            "app": app,
            "headers": [(key.lower(), value) for key, value in httpx.Headers(agent).raw],
        },
        receive=receive,
    )
    adapter = McpPolicyAdapter(
        store,
        app.state.agent_store,
        None,
        app.state.permission_store,
    )
    bounds: list[tuple[int, int]] = []

    def record_bound(_connection, _cursor, statement, parameters, *_args):
        if "FROM session_permissions" in statement and "deleted_at" in statement:
            limit_index = statement[: statement.index("LIMIT ? OFFSET ?")].count("?")
            bounds.append(tuple(parameters[limit_index : limit_index + 2]))

    engine = get_or_create_engine(db_uri)
    sa.event.listen(engine, "before_cursor_execute", record_bound)
    try:
        with recorded_statements(db_uri, own_work_only=True) as statements:
            if grant_count > 100:
                with pytest.raises(OmnigentError, match="within the grant limit") as refused:
                    await adapter._authorize_factory(request, source, ALICE)
                assert refused.value.code == ErrorCode.FORBIDDEN
            else:
                context = await adapter._authorize_factory(request, source, ALICE)
                assert context.tool_error is None
                assert request.state.factory_credential_owner == ALICE
    finally:
        sa.event.remove(engine, "before_cursor_execute", record_bound)

    selects = [sql for sql in statements if sql.lstrip().startswith("SELECT")]
    owner_reads = [sql for sql in selects if "FROM session_permissions" in sql]
    assert len(owner_reads) == 1, statements
    assert "FROM (SELECT session_permissions.user_id AS user_id" in owner_reads[0]
    assert "ORDER BY session_permissions.user_id" in owner_reads[0]
    assert "LIMIT ? OFFSET ?" in owner_reads[0]
    assert "CASE" not in owner_reads[0]
    assert bounds == [(101, 0)]
    if grant_count > 100:
        assert len(selects) == 1, statements


@pytest.mark.parametrize("endpoint", ["/v1/factory/mcp", f"/v1/mcp/{FACTORY_MCP_SERVICE}"])
async def test_gateway_denies_a_child_when_its_root_exceeds_the_owner_grant_limit(
    client_for: Any,  # noqa: F811
    db_uri: str,
    endpoint: str,
) -> None:
    """Both MCP routes must refuse oversized root grants before a child can write."""
    from tests._helpers.statements import is_write_statement

    client = client_for("factory")
    _with_tools(client, db_uri)
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    parent = _agent_in(db_uri, project_id)
    root_id, _ = _session_of(parent)
    child = _agent_in(db_uri, project_id, parent_session_id=root_id, sub_agent_name="worker")
    permissions = client._transport.app.state.permission_store
    for index in range(100):
        permissions.grant(f"reader-{index:03}@example.test", root_id, LEVEL_READ)

    with recorded_statements(db_uri, own_work_only=True) as statements:
        response = await _rpc(
            client,
            child,
            "tools/call",
            {"name": "ticket_create", "arguments": {"title": "Must be refused"}},
            endpoint=endpoint,
        )
    assert response.status_code == 403, response.text
    assert response.json() == {
        "error": {
            "code": "forbidden",
            "message": "The session owner cannot be resolved within the grant limit",
        },
    }
    assert not any(map(is_write_statement, statements)), statements


@pytest.mark.parametrize(
    ("features", "factory_on"),
    [("", True), ("factory", False)],
    ids=["flag-off", "project-not-opted-in"],
)
@pytest.mark.parametrize("cap", [None, LEVEL_EDIT], ids=["uncapped", "capped"])
async def test_gated_off_sessions_are_offered_no_tools_and_run_no_factory_query(
    client_for: Any,  # noqa: F811
    db_uri: str,
    features: str,
    factory_on: bool,
    cap: int | None,
) -> None:
    client = client_for(features)
    _with_tools(client, db_uri)
    project_id, _identity = await _project_with_identity(client, db_uri, factory_on=factory_on)
    with recorded_statements(db_uri) as statements:
        agent = await _created_session(client, db_uri, project_id, cap)
        session_id, _token = _session_of(agent)
        contents = await client.get(
            f"/v1/sessions/{session_id}/agent/contents",
            headers={**HEADERS, MCP_SELECTION_HEADER: "1"},
        )
        listed = await _rpc(client, agent, "tools/list")
        for name, arguments in (
            ("ticket_list", {}),
            ("session_interrupt", {"session_id": "0" * 32}),
            ("artifact_list", {}),
            ("artifact_save", {"filename": "a.md", "content": "a"}),
            ("file_view", {"file_id": "0" * 32}),
            ("file_comments", {"action": "list", "file_id": "0" * 32}),
            ("home_space_set", {"space_id": "overview_1"}),
            ("home_space_suggest", {"space_id": "overview_1"}),
        ):
            called = await _rpc(
                client, agent, "tools/call", {"name": name, "arguments": arguments}
            )
            assert called.status_code == (403 if features else 404), (name, called.text)
    assert contents.status_code == 200, contents.text
    assert any(
        route.path == "/v1/factory/mcp"
        for route in iter_effective_routes(client._transport.app.routes)
    ) == bool(features)
    assert FACTORY_MCP_SELECTION not in json.loads(contents.headers[MCP_SELECTION_HEADER])
    assert listed.status_code == (403 if features else 404)
    assert not any(table in statement for statement in statements for table in FACTORY_TABLES)
    assert not any(re.search(r"\b(files|comments)\b", statement) for statement in statements)


@pytest.mark.parametrize("cap", [None, LEVEL_EDIT], ids=["uncapped", "capped"])
async def test_a_gateway_mounted_with_factory_off_still_refuses_every_call(
    client_for: Any,  # noqa: F811
    db_uri: str,
    cap: int | None,
) -> None:
    """A deployment that turns Factory on per request mounts the gateway at build; each
    call is still refused while Factory is off for the project's owner."""
    client = client_for("", mount_factory_gateway=True)
    _with_tools(client, db_uri)
    project_id, _identity = await _project_with_identity(client, db_uri, factory_on=True)
    with recorded_statements(db_uri) as statements:
        agent = await _created_session(client, db_uri, project_id, cap)
        listed = await _rpc(client, agent, "tools/list")
        called = await _rpc(client, agent, "tools/call", {"name": "ticket_list", "arguments": {}})
    assert any(
        route.path == "/v1/factory/mcp"
        for route in iter_effective_routes(client._transport.app.routes)
    )
    assert listed.status_code == 403, listed.text
    assert called.status_code == 403, called.text
    assert not any(table in statement for statement in statements for table in FACTORY_TABLES)


@pytest.mark.parametrize(
    "availability", ["beta-not-ready", "read-error", "gate-refresh-error", "overflow"]
)
async def test_project_get_preserves_mandate_when_proposals_are_unavailable(
    client_for: Any,  # noqa: F811
    db_uri: str,
    availability: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Proposal reads preserve the mandate and add no queries while beta storage is closed."""
    import sqlalchemy as sa

    client = client_for("factory")
    _with_tools(client, db_uri)
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    headers = _agent_in(db_uri, project_id)
    app = client._transport.app
    app.state.factory.settings.update(
        project_id, actor_user_id=ALICE, changes={"mandate": "Ship the release."}
    )
    if availability == "overflow":
        from omnigent.db.beta_factory_models import SqlBetaFactoryDoc
        from omnigent.db.utils import get_or_create_engine
        from omnigent.factory.beta.kinds import DOC_KINDS

        spec = DOC_KINDS["mandate_proposal"]
        # Direct rows model storage that no longer satisfies the write cap.
        with get_or_create_engine(db_uri).begin() as connection:
            connection.execute(
                sa.insert(SqlBetaFactoryDoc),
                [
                    {
                        "project_id": project_id,
                        "kind": spec.code,
                        "doc_key": uuid.uuid4().hex.encode(),
                        "payload": {"v": 1, "text": "Ship weekly."},
                        "updated_at": int(time.time()),
                    }
                    for _ in range(spec.cap + 1)
                ],
            )
        failed, result = await _call(client, headers, "project_get")
        assert not failed, result
        assert result["mandate"] == "Ship the release."
        assert result["open_mandate_proposals"] is None
        return
    if availability == "gate-refresh-error":
        from omnigent.db.utils import get_or_create_engine
        from omnigent.factory.runtime import BETA_GATE_TTL_SECONDS

        factory = app.state.factory
        session_id, _ = _session_of(headers)
        conversation = factory.conversation_store.get_conversation(session_id)
        assert conversation is not None
        caller = FactoryTools(factory)._caller(conversation, {"run_as": ALICE})
        arguments = parse_tool_arguments("project_get", {})
        assert arguments is not None
        assert factory.beta_open(project_id)
        expired = factory._monotonic() + BETA_GATE_TTL_SECONDS
        monkeypatch.setattr(factory, "_monotonic", lambda: expired)

        def gate_unavailable(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
            if re.search(r"\bprojects\b", statement):
                raise sa.exc.OperationalError(statement, None, RuntimeError("Storage unavailable"))

        engine = get_or_create_engine(db_uri)
        sa.event.listen(engine, "before_cursor_execute", gate_unavailable)
        try:
            result = await _project(_Call(factory, caller, conversation, None), arguments)
        finally:
            sa.event.remove(engine, "before_cursor_execute", gate_unavailable)
        assert result["mandate"] == "Ship the release."
        assert result["open_mandate_proposals"] is None
        return
    if availability == "read-error":

        def unavailable(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
            if "beta_factory_docs" in statement:
                raise sa.exc.OperationalError(statement, None, RuntimeError("Storage unavailable"))

        engine = app.state.factory.beta._engine
        sa.event.listen(engine, "before_cursor_execute", unavailable)
        try:
            failed, result = await _call(client, headers, "project_get")
        finally:
            sa.event.remove(engine, "before_cursor_execute", unavailable)
        assert not failed, result
        assert result["mandate"] == "Ship the release."
        assert result["open_mandate_proposals"] is None
        return
    app.state.factory_beta_ready = lambda: False
    failed, result = await _call(client, headers, "project_get")
    assert not failed, result
    assert result["mandate"] == "Ship the release."
    assert result["open_mandate_proposals"] == []

    factory = app.state.factory
    session_id, _ = _session_of(headers)
    conversation = factory.conversation_store.get_conversation(session_id)
    assert conversation is not None
    caller = FactoryTools(factory)._caller(conversation, {"run_as": ALICE})
    arguments = parse_tool_arguments("project_get", {})
    assert arguments is not None
    with recorded_statements(db_uri, own_work_only=True) as statements:
        await _project(_Call(factory, caller, conversation, None), arguments)
    assert statements == []


async def test_tools_call_the_board_in_process_as_the_session(
    client_for: Any,  # noqa: F811
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Guard MCP discovery, caller identity and ticket round trips through the real board."""
    client = client_for("factory")
    _with_tools(client, db_uri)
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    mandate = {"mandate": "Ship the release."}
    patched = await client.patch(
        f"/v1/projects/{project_id}/factory/settings", json=mandate, headers=HEADERS
    )
    assert patched.status_code == 200, patched.text
    agent = _agent_in(db_uri, project_id)
    session_id, _token = _session_of(agent)
    SqlAlchemyConversationStore(db_uri).set_labels(
        session_id, {PROJECT_IDENTITY_LABEL_KEY: identity_id}
    )
    listed = await _rpc(client, agent, "tools/list")
    # Gateway and runner agree on Factory tool namespaces.
    legacy = await _rpc(client, agent, "tools/list", endpoint=f"/v1/mcp/{FACTORY_MCP_SERVICE}")
    assert listed.json() == legacy.json()
    runner_paths: list[str] = []

    async def record_request(request: httpx.Request) -> None:
        runner_paths.append(request.url.path)

    async with httpx.AsyncClient(
        transport=client._transport,
        base_url="http://test",
        headers={**HEADERS, RUNNER_TUNNEL_TOKEN_HEADER: _token},
        event_hooks={"request": [record_request]},
    ) as runner:
        manager = ProxyMcpManager(session_id, runner)
        discovered = await manager.schemas_for(
            AgentSpec(
                spec_version=1,
                name="factory-tools",
                mcp_servers=[
                    MCPServerConfig(name=FACTORY_MCP_SERVICE, transport="registry"),
                ],
            )
        )
        result = await manager.call_tool(None, f"{FACTORY_MCP_SERVICE}__project_get", {})
        legacy_result = await _rpc(
            client,
            agent,
            "tools/call",
            {"name": "project_get", "arguments": {}},
            endpoint=f"/v1/mcp/{FACTORY_MCP_SERVICE}",
        )
        assert result == legacy_result.json()["result"]["content"][0]["text"]
    assert runner_paths == ["/v1/factory/mcp"] * 2
    expected_names = {
        f"{FACTORY_MCP_SERVICE}__{tool['name']}" for tool in legacy.json()["result"]["tools"]
    }
    assert discovered.failures == {} and discovered.tool_names == expected_names
    assert len(discovered.schemas) == len(expected_names)
    assert [tool["name"] for tool in listed.json()["result"]["tools"]] == [
        "slack_thread_reply_slot",
        "slack_thread_reply_record",
        "line_stats_record",
        "work_rules_get",
        "work_rules_set",
        "kpis_get",
        "kpi_values_get",
        "spend_attribution_get",
        "kpis_set",
        "mandate_propose",
        "project_telemetry",
        "memory_read",
        "memory_write",
        "memory_edit",
        "memory_delete",
        "memory_list",
        "memory_search",
        *(tool.name for tool in TOOLS),
    ]

    # No call loops back over HTTP: each makes only the test's own request.
    sent: list[str] = []
    send = httpx.AsyncClient.send

    async def counted(self: httpx.AsyncClient, request: httpx.Request, **kwargs: Any) -> Any:
        sent.append(request.url.path)
        return await send(self, request, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "send", counted)
    failed, project = await _call(client, agent, "project_get")
    assert not failed, project
    assert project["mandate"] == "Ship the release."
    assert project["identity"]["id"] == identity_id and project["identity"]["name"] == "Reviewer"
    # Each stage carries its outcome, as the board's settings do.
    assert [(stage["id"], stage["outcome"]) for stage in project["stages"]["stages"]] == [
        ("open", None),
        ("in_progress", None),
        ("review", None),
        ("done", "done"),
    ]
    # An unset limit reads as ten, and the owner's next change shows on the same session's
    # next read, without a restart.
    assert project[MAX_CONCURRENT_HELPERS_SETTING] == 10
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project_id, actor_user_id=ALICE, changes={MAX_CONCURRENT_HELPERS_SETTING: 3}
    )
    failed, project = await _call(client, agent, "project_get")
    assert not failed and project[MAX_CONCURRENT_HELPERS_SETTING] == 3, project
    failed, ticket = await _call(client, agent, "ticket_create", title="Release notes")
    assert not failed, ticket
    failed, page = await _call(client, agent, "ticket_list")
    assert not failed and [row["id"] for row in page["data"]] == [ticket["id"]]
    # The ticket records the turn's user, working from this session.
    failed, events = await _call(client, agent, "ticket_events", ticket_id=ticket["id"])
    assert not failed, events
    assert (events["data"][0]["user_id"], events["data"][0]["session_id"]) == (ALICE, session_id)
    failed, problem = await _call(client, agent, "ticket_get", ticket_id=ticket["id"], extra=1)
    assert failed and problem.startswith("Invalid arguments"), problem
    # A finished ticket lists by when it finished.
    failed, moved = await _call(
        client, agent, "ticket_update", ticket_id=ticket["id"], stage_id="done"
    )
    assert not failed and moved["stage_id"] == "done", moved
    failed, finished = await _call(client, agent, "ticket_get", ticket_id=ticket["id"])
    assert not failed and isinstance(finished["completed_at"], int), finished
    finished_at = finished["completed_at"]
    failed, page = await _call(client, agent, "ticket_list", completed_since=finished_at)
    assert not failed and [(row["id"], row["completed_at"]) for row in page["data"]] == [
        (ticket["id"], finished_at)
    ], page
    assert sent == ["/v1/factory/mcp"] * 9
    create_schema = next(
        tool for tool in listed.json()["result"]["tools"] if tool["name"] == "ticket_create"
    )
    assert set(create_schema["inputSchema"]["properties"]) == {
        "title",
        "description",
        "stage_id",
        "priority",
        "labels",
        "related_ids",
        "external_ref",
        "source_ticket_id",
        "follow_up_for",
    }
    assert not {"source_ticket_id", "follow_up_for"}.intersection(
        create_schema["inputSchema"].get("required", [])
    )
    assert "same-project" in create_schema["description"]
    assert "explicit human request" in create_schema["description"]
    # Tool discovery preserves the structured-ask examples from the edit model.
    update_schema = next(
        tool for tool in listed.json()["result"]["tools"] if tool["name"] == "ticket_update"
    )["inputSchema"]["properties"]
    assert update_schema["add_labels"]["examples"] == [
        [{"key": "needs-human", "value": "Choose the wording"}]
    ]
    assert update_schema["comment"]["examples"] == [
        "@owner@example.com Which wording should we use? Waiting: release notes. "
        "Meanwhile: review the tests."
    ]
    failed, follow_up = await _call(
        client, agent, "ticket_create", title="Follow-up", source_ticket_id=ticket["id"]
    )
    assert not failed, follow_up
    failed, follow_up = await _call(client, agent, "ticket_get", ticket_id=follow_up["id"])
    assert not failed, follow_up
    assert follow_up["requested_by"] == follow_up["owner_id"] == ALICE
    assert follow_up["related_ids"] == [ticket["id"]]
    # An explicit human request uses the caller even when the source has another owner.
    _as(db_uri, agent, BOB)
    _share(db_uri, project_id, LEVEL_EDIT)
    failed, deliberate = await _call(
        client,
        agent,
        "ticket_create",
        title="Requested follow-up",
        source_ticket_id=ticket["id"],
        follow_up_for="caller",
    )
    assert not failed, deliberate
    failed, deliberate = await _call(client, agent, "ticket_get", ticket_id=deliberate["id"])
    assert not failed, deliberate
    assert deliberate["requested_by"] == deliberate["owner_id"] == BOB
    assert deliberate["related_ids"] == [ticket["id"]]


# Loads the real Pi extension, runs one registered tool and prints Pi's result.
_PI_TOOL_CALL = r"""
const [extensionPath, configPath, toolName] = process.argv.slice(1);
process.env.OMNIGENT_PI_NATIVE_CONFIG = configPath;
global.setInterval = () => ({ unref() {} });
const registered = {};
require(extensionPath)({
  registerCommand() {}, on() {}, sendUserMessage() {},
  registerTool(spec) { registered[spec.name] = spec; },
});
registered[toolName].execute("call-1", {}).then(
  (result) => { process.stdout.write(JSON.stringify(result)); process.exit(0); },
  (error) => { console.error(error); process.exit(1); },
);
"""


@pytest.mark.parametrize("deny", [False, True], ids=["allowed", "denied"])
async def test_pi_factory_tools_take_the_runner_relay_with_the_same_policy(
    client_for: Any,  # noqa: F811
    db_uri: str,
    deny: bool,
) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required to run the Pi extension")
    client = client_for("factory")
    _with_tools(client, db_uri)
    project_id, _identity = await _project_with_identity(client, db_uri, factory_on=True)
    agent_id = IDENTITY_AGENT_ID
    if deny:
        expression = (
            'event.type == "tool_call" ? {"result": "DENY", "reason": "No board reads"} : null'
        )
        agent = await create_test_agent(
            client,
            name="pi-lead",
            user=HEADERS["X-Forwarded-Email"],
            executor={"type": "omnigent", "config": {"harness": "pi-native"}},
            guardrails={
                "policies": {
                    "deny_board": {
                        "type": "function",
                        "on": ["tool_call"],
                        "function": {
                            "path": "omnigent.policies.builtins.cel.cel_policy",
                            "arguments": {"expression": expression},
                        },
                    }
                }
            },
        )
        agent_id = agent["id"]
    lead = _agent_in(db_uri, project_id, agent_id=agent_id)
    session_id, token = _session_of(lead)
    bridge_dir = prepare_bridge_dir(session_id)
    tool_name = f"{FACTORY_MCP_SERVICE}__project_get"
    runner_paths: list[str] = []

    async def record_request(request: httpx.Request) -> None:
        runner_paths.append(request.url.path)

    async with httpx.AsyncClient(
        transport=client._transport,
        base_url="http://test",
        headers={**HEADERS, RUNNER_TUNNEL_TOKEN_HEADER: token},
        event_hooks={"request": [record_request]},
    ) as runner:
        manager = ProxyMcpManager(session_id, runner)
        spec = AgentSpec(
            spec_version=1,
            name="pi-lead",
            mcp_servers=[MCPServerConfig(name=FACTORY_MCP_SERVICE, transport="registry")],
        )

        # The runner's relay executor, minus its session plumbing.
        async def execute(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            return json.loads(await manager.call_tool(spec, name, arguments))

        relay = start_tool_relay(
            bridge_dir=bridge_dir,
            tools=[{"name": tool_name}],
            tool_executor=execute,
            loop=asyncio.get_running_loop(),
            session_id=session_id,
        )
        try:
            # The session MCP proxy is unreachable, so only the relay can answer.
            extension, config = write_extension_files(
                bridge_dir,
                session_id=session_id,
                server_url="http://127.0.0.1:9",
                conversation_url="",
                tools=[{"name": tool_name, "parameters": {"type": "object"}}],
            )
            # Wired as the runner's Pi launch does.
            relay_info = _read_json_file(bridge_dir / _TOOL_RELAY_FILE)
            inject_relay_into_config(bridge_dir, relay_info["url"], relay_info["token"])
            process = await asyncio.create_subprocess_exec(
                node,
                "-e",
                _PI_TOOL_CALL,
                str(extension),
                str(config),
                tool_name,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=30)
        finally:
            await asyncio.to_thread(relay.close)
    assert process.returncode == 0, stderr.decode()
    result = json.loads(stdout)
    assert runner_paths == ["/v1/factory/mcp"]
    if deny:
        assert result["isError"] is True and "No board reads" in result["content"][0]["text"]
    else:
        assert result["isError"] is False, result
        stages = json.loads(result["content"][0]["text"])["stages"]["stages"]
        assert [stage["id"] for stage in stages][:3] == ["open", "in_progress", "review"]


async def test_ticket_events_rejects_oversized_cursor_before_numeric_guidance() -> None:
    with pytest.raises(OmnigentError, match="String should have at most 200 characters"):
        parse_tool_arguments("ticket_events", {"ticket_id": "a" * 32, "after": "1" * 201})


async def test_ticket_events_pages_since_position(
    client_for: Any,  # noqa: F811
    db_uri: str,
) -> None:
    client = client_for("factory")
    _with_tools(client, db_uri)
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    agent = _agent_in(db_uri, project_id)
    failed, ticket = await _call(client, agent, "ticket_create", title="Plan")
    assert not failed, ticket
    for text in ("First", "Second"):
        failed, comment = await _call(
            client, agent, "ticket_comment", ticket_id=ticket["id"], text=text
        )
        assert not failed, comment

    options = {"ticket_id": ticket["id"], "since_position": 0, "newest_first": True, "limit": 1}
    failed, page = await _call(client, agent, "ticket_events", **options)
    assert not failed and [event["position"] for event in page["data"]] == [2], page
    failed, page = await _call(
        client, agent, "ticket_events", **options, after=page["next_cursor"]
    )
    assert not failed and [event["position"] for event in page["data"]] == [1], page
    assert page["next_cursor"] is None

    for position in (1, "1"):
        failed, error = await _call(
            client, agent, "ticket_events", ticket_id=ticket["id"], after=position
        )
        assert failed and "next_cursor" in error and "since_position" in error, error


@pytest.mark.parametrize(
    "tool, arguments",
    [
        ("ticket_create", {"title": "Receipt"}),
        ("ticket_update", {"title": "Receipt renamed"}),
        (
            "ticket_update",
            {
                "add_labels": [{"key": "needs-human"}],
                "comment": f"@{ALICE} Which wording should we use?",
            },
        ),
        ("ticket_comment", {"text": "Checked the receipt."}),
    ],
    ids=["create", "update", "update-ask", "comment"],
)
async def test_write_tools_return_a_receipt_without_the_ticket_body(
    client_for: Any,  # noqa: F811
    db_uri: str,
    tool: str,
    arguments: dict[str, Any],
) -> None:
    client = client_for("factory")
    _with_tools(client, db_uri)
    project_id, _identity = await _project_with_identity(client, db_uri, factory_on=True)
    agent = _agent_in(db_uri, project_id)
    body = "Receipt body marker. " * 80
    failed, ticket = await _call(client, agent, "ticket_create", title="Receipt", description=body)
    assert not failed, ticket
    if tool == "ticket_create":
        arguments = {**arguments, "description": body}
    else:
        arguments = {"ticket_id": ticket["id"], **arguments}
    failed, result = await _call(client, agent, tool, **arguments)
    assert not failed, result
    receipt = result.get("ticket", result)
    assert {"id", "number", "title", "stage_id", "labels", "last_position"} <= receipt.keys()
    if tool != "ticket_create":
        assert receipt["id"] == ticket["id"]
    assert "description" not in receipt and "latest_update" not in receipt, receipt
    assert "Receipt body marker" not in json.dumps(result)
    if tool == "ticket_comment":
        assert {"id", "position"} <= result["comment"].keys(), result
    failed, full = await _call(client, agent, "ticket_get", ticket_id=receipt["id"])
    assert not failed and full["description"] == body, full
    assert "ticket_url" not in receipt and "ticket_url" not in full
    # Update receipts expose routing from the write without returning the question text.
    if tool == "ticket_update":
        if "add_labels" in arguments:
            assert receipt["ask"] == {"reason": "question", "responders": [ALICE]}
            assert receipt["ask"] == {key: full["ask"][key] for key in ("reason", "responders")}
        else:
            assert receipt["ask"] is None


@pytest.mark.parametrize("workspace", [0, 123])
async def test_runner_completes_authorized_factory_ticket_link(
    client_for: Any,  # noqa: F811
    db_uri: str,
    workspace: int,
) -> None:
    """The real MCP boundary supplies workspace coordinates; the runner builds the link."""
    with workspace_scope(workspace):
        client = client_for("factory")
        _with_tools(client, db_uri)
        project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
        agent = _agent_in(db_uri, project_id)
        failed, ticket = await _call(client, agent, "ticket_create", title="Linked ticket")
        assert not failed, ticket
        failed, coordinates = await _call(client, agent, "ticket_get_url", ticket_id=ticket["id"])
        assert not failed and coordinates == {
            "ticket_url": None,
            "workspace_id": workspace,
            "project_id": project_id,
            "number": ticket["number"],
        }
        if workspace:
            failed, injected = await _call(
                client, agent, "ticket_get_url", ticket_id=ticket["id"], workspace_id=workspace
            )
            assert failed, injected
        session_id, token = _session_of(agent)
        spec = AgentSpec(
            spec_version=1,
            name="links",
            mcp_servers=[MCPServerConfig(name=FACTORY_MCP_SERVICE, transport="registry")],
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(
                app=client._transport.app, root_path="/api/2.0/omnigent"
            ),
            base_url="https://accounts.cloud.databricks.com/api/2.0/omnigent",
            headers={**HEADERS, RUNNER_TUNNEL_TOKEN_HEADER: token},
        ) as runner:
            for _ in range(2):
                result = json.loads(
                    await ProxyMcpManager(session_id, runner).call_tool(
                        spec, f"{FACTORY_MCP_SERVICE}__ticket_get_url", {"ticket_id": ticket["id"]}
                    )
                )
                expected = (
                    f"https://accounts.cloud.databricks.com/omnigent/projects/{project_id}/T-{ticket['number']}?o={workspace}"
                    if workspace
                    else None
                )
                assert result == {"ticket_url": expected}
            # Revoking Factory authority must take effect even with a warm browser-base cache.
            disabled = await client.put(
                f"/v1/projects/{project_id}/factory",
                json={"enabled": False},
                headers=HEADERS,
            )
            assert disabled.status_code == 200, disabled.text
            assert disabled.json()["enabled"] is False
            with pytest.raises(RuntimeError, match="403 Forbidden"):
                await ProxyMcpManager(session_id, runner).call_tool(
                    spec, f"{FACTORY_MCP_SERVICE}__ticket_get_url", {"ticket_id": ticket["id"]}
                )
            assert runner.headers[RUNNER_TUNNEL_TOKEN_HEADER] == token


@pytest.mark.parametrize(
    "asker_level",
    [LEVEL_READ, LEVEL_EDIT, LEVEL_MANAGE],
    ids=["viewer", "editor", "manager"],
)
async def test_stage_tool_requires_a_manager_or_owner_to_ask(
    client_for: Any,  # noqa: F811
    db_uri: str,
    asker_level: int,
) -> None:
    client = client_for("factory")
    project_id, _identity = await _project_with_identity(client, db_uri, factory_on=True)
    factory = client._transport.app.state.factory
    agent = _agent_in(db_uri, project_id)
    source = factory.session_conversation(_session_of(agent)[0])
    assert source is not None
    _share(db_uri, project_id, asker_level)
    caller = FactoryTools(factory)._caller(source, {"run_as": BOB})
    call = _Call(factory, caller, source, None)
    arguments = parse_tool_arguments("stages_set", {"stages": [{"id": "open", "name": "Ready"}]})
    assert arguments is not None
    url = f"/v1/projects/{project_id}/factory"
    before = (await client.get(url, headers=HEADERS)).json()["stages"]
    if asker_level < LEVEL_MANAGE:
        with pytest.raises(OmnigentError, match="needs a Manager or the owner to ask") as refused:
            await _set_stages(call, arguments)
        assert refused.value.code == ErrorCode.FORBIDDEN
        assert (await client.get(url, headers=HEADERS)).json()["stages"] == before
    else:
        with recorded_statements(db_uri, own_work_only=True) as statements:
            saved = await _set_stages(call, arguments)
        assert sum("FROM project_identities" in statement for statement in statements) == 0, (
            statements
        )
        assert saved["stages"][0]["name"] == "Ready"
        assert (await client.get(url, headers=HEADERS)).json()["stages"] == saved


async def test_stage_tool_uses_the_routes_move_limit_and_committed_edit(
    client_for: Any,  # noqa: F811
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = client_for("factory")
    _with_tools(client, db_uri)
    project_id, _identity = await _project_with_identity(client, db_uri, factory_on=True)
    agent = await _created_session(client, db_uri, project_id, LEVEL_EDIT)
    creator = _agent_in(db_uri, project_id)
    SqlAlchemyConversationStore(db_uri).set_labels(
        _session_of(agent)[0], {CREATED_BY_SESSION_LABEL_KEY: _session_of(creator)[0]}
    )
    failed, ticket = await _call(client, agent, "ticket_create", title="Draft")
    assert not failed, ticket
    edit = {
        "stages": [
            {"id": "draft", "name": "Draft", "instructions": "Write the first draft."},
            {"id": "review", "name": "Review"},
            {"id": "done", "name": "Published"},
        ],
        "moves": {"open": "draft", "in_progress": "draft"},
    }
    url = f"/v1/projects/{project_id}/factory"
    with monkeypatch.context() as limited:
        limited.setattr(project_settings, "STAGE_EDIT_TICKET_MAX", 0)
        refused = await client.put(f"{url}/stages", json=edit, headers=agent)
        assert refused.status_code == 400, refused.text
        failed, output = await _call(client, agent, "stages_set", **edit)
        assert failed and output == refused.json()["error"]["message"], output
    with recorded_statements(db_uri, own_work_only=True) as baseline:
        failed, output = await _call(client, agent, "project_get")
    assert not failed, output
    with recorded_statements(db_uri, own_work_only=True) as statements:
        failed, saved = await _call(client, agent, "stages_set", **edit)
    assert not failed, saved
    baseline_labels = [query for query in baseline if "FROM conversation_labels" in query]
    label_reads = [query for query in statements if "FROM conversation_labels" in query]
    for query in baseline_labels:
        label_reads.remove(query)
    # Reuse the gateway's source; only its creator needs a projected label read.
    assert len(label_reads) == 1 and "conversation_labels.key IN" in (
        label_reads[0].replace('"', "").replace("`", "")
    ), label_reads
    settings = (await client.get(url, headers=HEADERS)).json()
    assert saved == settings["stages"] and settings["review_stage"] == "review"
    assert saved["stages"][0]["instructions"] == "Write the first draft."
    assert saved["stages"][-1]["outcome"] == "done"
    failed, moved = await _call(client, agent, "ticket_get", ticket_id=ticket["id"])
    assert not failed and moved["stage_id"] == "draft", moved

    # With its owner, these grants exceed the creator root's ownership-read cap.
    permissions = SqlAlchemyPermissionStore(db_uri)
    for index in range(100):
        permissions.grant(f"reader{index}@example.com", _session_of(creator)[0], LEVEL_READ)
    edit["stages"][0]["name"] = "Ready"
    failed, output = await _call(client, agent, "stages_set", stages=edit["stages"])
    assert failed and output == "The session owner cannot be resolved within the grant limit"
    assert (await client.get(url, headers=HEADERS)).json()["stages"] == saved


async def test_tools_use_session_authority_independently_of_the_askers_grant(
    client_for: Any,  # noqa: F811
    db_uri: str,
) -> None:
    client = client_for("factory")
    _with_tools(client, db_uri)
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    agent = _agent_in(db_uri, project_id)
    failed, ticket = await _call(client, agent, "ticket_create", title="Plan")
    assert not failed, ticket
    reads = {
        "project_get": {},
        "ticket_list": {},
        "ticket_search": {"query": "Plan"},
        "ticket_summary": {},
        "ticket_get": {"ticket_id": ticket["id"]},
        "ticket_get_url": {"ticket_id": ticket["id"]},
        "ticket_events": {"ticket_id": ticket["id"]},
        "ticket_sessions": {"ticket_id": ticket["id"]},
        "ticket_related": {"ticket_id": ticket["id"], "limit": 1},
        "identity_list": {},
    }
    edits = {
        "ticket_update": {"ticket_id": ticket["id"], "title": "Plan v2"},
        "ticket_link_session": {"ticket_id": ticket["id"]},
        "ticket_unlink_session": {"ticket_id": ticket["id"], "session_id": uuid.uuid4().hex},
    }
    writes = {
        "ticket_create": {"title": "Release"},
        "ticket_comment": {
            "ticket_id": ticket["id"],
            "text": "Opened the fix.",
            "outputs": [{"type": "pull_request", "url": "https://github.com/example/repo/pull/7"}],
        },
    }
    create_identity = {"name": "Writer", "instructions": "Write the release notes."}
    _as(db_uri, agent, BOB)
    for level in (LEVEL_READ, LEVEL_EDIT, LEVEL_MANAGE):
        _share(db_uri, project_id, level)
        calls = {
            **reads,
            **writes,
            **edits,
            "identity_create": {**create_identity, "name": f"Writer {level}"},
        }
        for name, arguments in calls.items():
            failed, output = await _call(client, agent, name, **arguments)
            assert not failed, (level, name, output)
    failed, events = await _call(client, agent, "ticket_events", ticket_id=ticket["id"])
    assert not failed, events
    linked = {event["payload"].get("url") for event in events["data"] if event["kind"] == "output"}
    assert linked == {"https://github.com/example/repo/pull/7"}
    # An agent edits a role a person created.
    failed, output = await _call(
        client, agent, "identity_update", identity_id=identity_id, instructions="Review."
    )
    assert not failed and output["instructions"] == "Review.", output
    failed, output = await _call(client, agent, "identity_session", identity_id=identity_id)
    assert not failed, output


async def test_a_grantee_without_the_flag_uses_a_shared_factory_s_tools(
    client_for: Any,  # noqa: F811
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = client_for("factory")
    _with_tools(client, db_uri)
    factory = client._transport.app.state.factory
    project_id, _identity = await _project_with_identity(client, db_uri, factory_on=True)
    agent = _agent_in(db_uri, project_id)
    _as(db_uri, agent, BOB)
    _share(db_uri, project_id, LEVEL_EDIT)
    # The allowlist limits only who creates factories, so Bob's own flag being off
    # doesn't stop the owner's agent from working on the shared board.
    monkeypatch.setattr(factory, "_enabled_for", lambda user_id: user_id != BOB)
    failed, ticket = await _call(client, agent, "ticket_create", title="Plan")
    assert not failed, ticket
    failed, page = await _call(client, agent, "ticket_list")
    assert not failed and [row["id"] for row in page["data"]] == [ticket["id"]], page
    failed, events = await _call(client, agent, "ticket_events", ticket_id=ticket["id"])
    assert not failed and events["data"][0]["user_id"] == BOB, events
    # Taking the owner off the allowlist turns the tools off for everyone.
    monkeypatch.setattr(factory, "_enabled_for", lambda user_id: user_id == BOB)
    response = await _rpc(client, agent, "tools/call", {"name": "ticket_list", "arguments": {}})
    assert response.status_code == 403, response.text
    # Restoring the owner's flag restores the agent, even after Bob's grant is revoked.
    monkeypatch.setattr(factory, "_enabled_for", lambda user_id: user_id != BOB)
    project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE)
    assert project is not None
    SqlProjectShareProvider(db_uri).revoke(project, BOB, actor=ALICE)
    failed, output = await _call(client, agent, "ticket_list")
    assert not failed, output


@pytest.mark.parametrize(
    ("form", "wake", "author_level"),
    [
        pytest.param(form, wake, level, id=f"{form}-{'wake' if wake else 'start'}-{name}")
        for form in ("inprocess", "http", "configured-router", "rest")
        for wake in (False, True)
        for level, name in ((LEVEL_EDIT, "editor"), (LEVEL_MANAGE, "manager"))
    ]
    + [
        pytest.param(form, False, LEVEL_EDIT, id=f"{form}-start-editor")
        for form in ("ordinary-agent", "ordinary-agent-http")
    ],
)
async def test_the_live_router_starts_and_wakes_roles_for_the_turn_author(
    client_for: Any,  # noqa: F811
    db_uri: str,
    author_level: int,
    wake: bool,
    form: str,
) -> None:
    """REST credentials and tool askers keep distinct audit labels across role transports."""
    client = client_for("factory")
    _with_tools(client, db_uri)
    _use_role_form(
        client,
        "http"
        if form in {"rest", "ordinary-agent-http"}
        else "inprocess"
        if form == "ordinary-agent"
        else form,
    )
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    _share(db_uri, project_id, author_level)
    source_identity = "orchestrator"
    if form == "configured-router":
        source_identity = identity_id
        SqlAlchemyFactorySettingsStore(db_uri).update(
            project_id, actor_user_id=ALICE, changes={ROUTER_SETTING: source_identity}
        )
        identity_id = (
            SqlAlchemyProjectIdentityStore(db_uri)
            .create_identity(
                project_id,
                actor_user_id=ALICE,
                name="Writer",
                agent_id=IDENTITY_AGENT_ID,
                session_overrides={"workspace": "/work/reviewer"},
            )
            .id
        )
    lead = await _start(client, project_id, source_identity)
    assert lead.status_code == 200, lead.text
    source_id = lead.json()["session_id"]
    token = f"runner-{uuid.uuid4().hex}"
    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.set_runner_id(source_id, token_bound_runner_id(token))
    agent = {**HEADERS, ORCHESTRATION_SOURCE_HEADER: source_id, RUNNER_TUNNEL_TOKEN_HEADER: token}
    if form.startswith("ordinary-agent"):
        agent = _agent_in(db_uri, project_id)
        source_id = agent[ORCHESTRATION_SOURCE_HEADER]
    if wake:
        existing = await _start(client, project_id, identity_id)
        assert existing.status_code == 200, existing.text
    _as(db_uri, agent, BOB)

    if form == "rest":
        response = await _start(client, project_id, identity_id, agent)
        assert response.status_code == 200, response.text
        started = response.json()
    else:
        failed, started = await _call(client, agent, "identity_session", identity_id=identity_id)
        assert not failed, started
    assert started["created"] is not wake
    session = conversations.get_conversation(started["session_id"])
    assert session is not None and session.workspace == "/work/reviewer"
    assert session.agent_id == IDENTITY_AGENT_ID
    assert SqlAlchemyPermissionStore(db_uri).get_permission_level(ALICE, session.id) == LEVEL_OWNER
    if wake:
        assert started["session_id"] == existing.json()["session_id"]
    elif form == "rest":
        assert FACTORY_STARTED_BY_LABEL_KEY not in session.labels
    else:
        assert session.labels[FACTORY_STARTED_BY_LABEL_KEY] == BOB
    assert conversations.get_conversation(source_id).labels[_TURN_ACTOR_LABEL] == BOB


@pytest.mark.parametrize("form", ["inprocess", "http"])
async def test_the_live_router_cannot_refresh_revoked_request_authority(
    client_for: Any,  # noqa: F811
    db_uri: str,
    form: str,
) -> None:
    import sqlalchemy as sa
    from fastapi import Request

    from omnigent.db.account_authority import account_authority_scope
    from omnigent.db.db_models import SqlUser
    from omnigent.db.utils import get_or_create_engine
    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.factory.access import FactoryCaller
    from omnigent.factory.identity_sessions import start_identity_session

    client = client_for("factory")
    _use_role_form(client, form)
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    _share(db_uri, project_id, LEVEL_EDIT)
    lead = await _start(client, project_id, "orchestrator")
    assert lead.status_code == 200, lead.text
    source_id = lead.json()["session_id"]
    app = client._transport.app
    project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE)
    conversations = SqlAlchemyConversationStore(db_uri)
    before = {
        session.id
        for session in conversations.list_conversations(limit=10, include_archived=True).data
    }
    SqlAlchemyPermissionStore(db_uri).ensure_user(ALICE)
    engine = get_or_create_engine(db_uri)
    with engine.begin() as connection:
        connection.execute(
            sa.update(SqlUser).where(SqlUser.id == ALICE).values(account_generation="router-after")
        )
    request = Request({"type": "http", "app": app, "headers": []})
    with (
        account_authority_scope(ALICE, "router-before"),
        pytest.raises(OmnigentError) as refused,
    ):
        await start_identity_session(
            request,
            app.state.factory,
            FactoryCaller(BOB, project, LEVEL_EDIT, source_session_id=source_id),
            identity_id,
        )
    assert refused.value.code == ErrorCode.UNAUTHORIZED
    assert {
        session.id
        for session in conversations.list_conversations(limit=10, include_archived=True).data
    } == before
    assert (
        app.state.factory.identities.get_identity(project_id, identity_id).active_session_id
        is None
    )


@pytest.mark.parametrize(
    "source_kind",
    [
        "non-router",
        "former-router",
        "replaced-during-start",
        "replaced-during-wake",
        "reconfigured-during-wake",
    ],
)
async def test_other_sessions_do_not_inherit_the_live_routers_start_authority(
    client_for: Any,  # noqa: F811
    db_uri: str,
    source_kind: str,
) -> None:
    """Reject stale router bindings and configuration after the start snapshot."""
    import sqlalchemy as sa

    from omnigent.db.query_context import current_query_name

    client = client_for("factory")
    _with_tools(client, db_uri)
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    _share(db_uri, project_id, LEVEL_MANAGE)
    source = _agent_in(db_uri, project_id)
    identities = SqlAlchemyProjectIdentityStore(db_uri)
    conversations = SqlAlchemyConversationStore(db_uri)
    router_identity_id = None
    current_id = source[ORCHESTRATION_SOURCE_HEADER]
    expected_target = None
    if source_kind != "non-router":
        lead = await _start(client, project_id, "orchestrator")
        assert lead.status_code == 200, lead.text
        former_id = lead.json()["session_id"]
        lead_identity = identities.get_identity(project_id, "orchestrator")
        assert lead_identity is not None
        router_identity_id = lead_identity.id
        conversations.set_labels(current_id, {PROJECT_IDENTITY_LABEL_KEY: lead_identity.id})
        if source_kind == "former-router":
            identities.set_active_session(project_id, lead_identity.id, current_id)
        if source_kind.endswith("-during-wake"):
            target = await _start(client, project_id, identity_id)
            assert target.status_code == 200, target.text
            expected_target = target.json()["session_id"]
        token = f"runner-{uuid.uuid4().hex}"
        conversations.set_runner_id(former_id, token_bound_runner_id(token))
        source = {
            **HEADERS,
            ORCHESTRATION_SOURCE_HEADER: former_id,
            RUNNER_TUNNEL_TOKEN_HEADER: token,
        }
    _as(db_uri, source, BOB)
    source_id = source[ORCHESTRATION_SOURCE_HEADER]
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(BOB)
    permissions.grant(BOB, source_id, LEVEL_OWNER)
    permissions.revoke(ALICE, source_id)
    source["X-Forwarded-Email"] = BOB
    before = {
        session.id
        for session in conversations.list_conversations(limit=100, include_archived=True).data
    }
    replaced = False

    def replace_after_snapshot(_session):
        nonlocal replaced
        if (
            "-during-" in source_kind
            and not replaced
            and (current_query_name() or "").endswith(".prepare_project_identity_session")
        ):
            replaced = True
            if source_kind == "reconfigured-during-wake":
                SqlAlchemyFactorySettingsStore(db_uri).update(
                    project_id, actor_user_id=ALICE, changes={ROUTER_SETTING: identity_id}
                )
            else:
                assert router_identity_id is not None
                identities.set_active_session(project_id, router_identity_id, current_id)

    sa.event.listen(sa.orm.Session, "after_commit", replace_after_snapshot)
    try:
        failed, output = await _call(client, source, "identity_session", identity_id=identity_id)
    finally:
        sa.event.remove(sa.orm.Session, "after_commit", replace_after_snapshot)

    if "-during-" in source_kind:
        assert replaced
    assert failed and "Only the project owner" in output, output
    assert identities.get_identity(project_id, identity_id).active_session_id == expected_target
    assert {
        session.id
        for session in conversations.list_conversations(limit=100, include_archived=True).data
    } == before
    if source_kind.startswith("replaced-during-"):
        assert router_identity_id is not None
        assert (
            identities.get_identity(project_id, router_identity_id).active_session_id == current_id
        )


@pytest.mark.parametrize("features", ["", "factory"], ids=["deployment-off", "project-off"])
async def test_router_role_starts_stay_off_without_factory_reads(
    client_for: Any,  # noqa: F811
    db_uri: str,
    features: str,
) -> None:
    client = client_for(features)
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=False)
    agent = _agent_in(db_uri, project_id)
    identities = SqlAlchemyProjectIdentityStore(db_uri)
    router = identities.get_identity(project_id, identity_id)
    assert router is not None
    source_id = agent[ORCHESTRATION_SOURCE_HEADER]
    SqlAlchemyConversationStore(db_uri).set_labels(
        source_id, {PROJECT_IDENTITY_LABEL_KEY: router.id}
    )
    identities.set_active_session(project_id, router.id, source_id)

    with recorded_statements(db_uri) as statements:
        response = await _start(client, project_id, identity_id, agent)

    assert response.status_code == 404, response.text
    assert not any(table in statement for statement in statements for table in FACTORY_TABLES)
    print(
        f"Role start {features or 'deployment-off'}: {len(statements)} statements; "
        "no Factory reads"
    )


async def test_the_identity_start_tool_works_like_its_route(
    client_for: Any,  # noqa: F811
    db_uri: str,
) -> None:
    client = client_for("factory")
    _with_tools(client, db_uri)
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    agent = _agent_in(db_uri, project_id)
    session_id, _token = _session_of(agent)
    # It takes the identity alone: no placement, tools, plan, code or sub-agent.
    for steering in ({"workspace": "/work/agent"}, {"model_override": "m1"}, {"git": {}}):
        failed, output = await _call(
            client, agent, "identity_session", identity_id=identity_id, **steering
        )
        assert failed and output.startswith("Invalid arguments"), (steering, output)
    failed, lead = await _call(client, agent, "identity_session", identity_id="orchestrator")
    assert failed and "Lead" in lead, lead

    failed, started = await _call(client, agent, "identity_session", identity_id=identity_id)
    assert not failed and started["created"] is True, started
    failed, again = await _call(client, agent, "identity_session", identity_id=identity_id)
    assert not failed and again == {**started, "created": False}, again
    conversations = SqlAlchemyConversationStore(db_uri)
    session = conversations.get_conversation(started["session_id"])
    assert session is not None and session.workspace == "/work/reviewer"
    identity = SqlAlchemyProjectIdentityStore(db_uri).get_identity(project_id, identity_id)
    assert identity is not None and identity.active_session_id == started["session_id"]

    # Only the session's own runner reaches the tools; a bare token reaches nothing.
    bare = await client.post(
        "/v1/factory/mcp",
        headers={**HEADERS, RUNNER_TUNNEL_TOKEN_HEADER: f"runner-{uuid.uuid4().hex}"},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "identity_session", "arguments": {"identity_id": identity_id}},
        },
    )
    assert bare.status_code >= 400, bare.text
    stranger = {**agent, RUNNER_TUNNEL_TOKEN_HEADER: f"runner-{uuid.uuid4().hex}"}
    assert (await _rpc(client, stranger, "tools/list")).status_code == 404
    # An unfiled source passes project scope, so only the endpoint's binding check rejects it.
    source = _agent_in(db_uri, project_id)
    source_id, _ = _session_of(source)
    conversations.set_conversation_project(source_id, None)
    for token, status in (
        (stranger[RUNNER_TUNNEL_TOKEN_HEADER], 403),
        (_session_of(agent)[1], 200),
    ):
        conversations.set_runner_id(source_id, token_bound_runner_id(token))
        client._transport.app.state.runner_tunnel_tokens = {token}
        response = await client.post(
            "/v1/factory/mcp",
            headers={
                **source,
                "X-Omnigent-Session-Id": session_id,
                RUNNER_TUNNEL_TOKEN_HEADER: token,
            },
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        assert response.status_code == status, response.text
    # Target refusals must not bypass runner auth.
    refused = []
    for endpoint, token, status in (
        ("/v1/factory/mcp", None, 403),
        ("/v1/factory/mcp", stranger[RUNNER_TUNNEL_TOKEN_HEADER], 404),
        ("/v1/factory/mcp", _token, 200),
        (f"/v1/mcp/{FACTORY_MCP_SERVICE}", None, 200),
    ):
        response = await client.post(
            endpoint,
            headers={
                **HEADERS,
                "X-Omnigent-Session-Id": session_id,
                **({RUNNER_TUNNEL_TOKEN_HEADER: token} if token else {}),
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "project_board_read",
                    "arguments": {"project_id": "0" * 32},
                },
            },
        )
        refused.append((status, response))
    assert [response.status_code for _, response in refused] == [status for status, _ in refused]
    for status, response in refused:
        if status == 200:
            assert response.json()["result"] == {
                "content": [{"type": "text", "text": "Project not found"}],
                "isError": True,
            }
        else:
            assert "result" not in response.json(), response.text
    assert session_id != started["session_id"]


@pytest.mark.parametrize("cancel_replacement", [False, True])
async def test_starts_share_a_flight_while_replacement_waits_for_exclusive_use(
    cancel_replacement: bool,
) -> None:
    from omnigent.factory.identity_sessions import _identity_lifecycle_lock

    lifecycle = _identity_lifecycle_lock(uuid.uuid4().hex, uuid.uuid4().hex)
    queued, replacing, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()
    order = []

    async def replacement() -> None:
        queued.set()
        await lifecycle.acquire()
        try:
            order.append("replacement")
            replacing.set()
            await finish.wait()
        finally:
            lifecycle.release()

    async def later_start() -> None:
        async with lifecycle.start():
            order.append("later Start")

    async with lifecycle.start():
        async with lifecycle.start():
            replace_task = asyncio.create_task(replacement())
            await queued.wait()
            start_task = asyncio.create_task(later_start())
            await asyncio.sleep(0)
            assert order == []
            if cancel_replacement:
                replace_task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await replace_task
                await asyncio.wait_for(start_task, timeout=5)
                assert order == ["later Start"]
                return
        assert not replace_task.done()
    await asyncio.wait_for(replacing.wait(), timeout=5)
    assert not start_task.done()
    finish.set()
    await asyncio.gather(replace_task, start_task)
    assert order == ["replacement", "later Start"]


@pytest.fixture
def restart_case(client_for: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch):  # noqa: F811
    """Real Factory stores/lifecycle; only runner HTTP and host frames are simulated."""
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from omnigent.entities import NewConversationItem
    from omnigent.server.routes._sessions import orchestration
    from omnigent.stores.host_store import HostStore
    from tests.server.helpers import register_test_runner
    from tests.server.integration._session_continuation import _HOST_ID, _RUNNER_ID, bind_to_host
    from tests.server.routes.test_factory_identity_routes import _alice_host

    @asynccontextmanager
    async def create(
        auth: Any = None,
        token: str | None = None,
        accounts: Any = None,
        unconfirmed_runner_status: str | None = None,
        model: str | None = None,
        harness: str | None = None,
        agent_id: str | None = None,
        automatic_copy: bool = False,
        host_harnesses: dict[str, Any] | None = None,
    ):
        client = client_for("factory", auth_provider=auth, account_store=accounts)
        if token:
            client.headers["Authorization"] = f"Bearer {token}"
        _with_tools(client, db_uri)
        app = client._transport.app
        if automatic_copy:
            project, role = await _project_without_agents(client, db_uri)
        else:
            project, role = await _project_with_identity(client, db_uri, factory_on=True)
        if model is not None or harness is not None or agent_id is not None:
            identity = app.state.factory.identities.get_identity(project, role)
            response = await client.patch(
                f"/v1/projects/{project}/identities/{role}",
                json={
                    **({"agent_id": agent_id} if agent_id is not None else {}),
                    "session_overrides": {
                        **identity.session_overrides,
                        **({"model": model} if model is not None else {}),
                        **({"harness": harness} if harness is not None else {}),
                    },
                },
                headers=HEADERS,
            )
            assert response.status_code == 200, response.text
        lead = _agent_in(db_uri, project)
        source_lead, _ = _session_of(lead)
        store = SqlAlchemyConversationStore(db_uri)
        identities = app.state.factory.identities
        store.set_labels(source_lead, {PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID})
        assert identities.set_active_session(
            project, LEAD_IDENTITY_UUID, source_lead, expected=None
        )
        with monkeypatch.context() as launch_patches:
            if automatic_copy:
                host_id = _online_host(app, launch_patches)
                if host_harnesses is not None:
                    app.state.host_store.update_harness_readiness(host_id, host_harnesses)
                    current_project = app.state.factory.project(project)
                    SqlAlchemyProjectStore(db_uri).update(
                        project,
                        user_id=ALICE,
                        config={**current_project.config, "host_id": host_id},
                    )
            failed, started = await _call(client, lead, "identity_session", identity_id=role)
        assert not failed, started
        source = started["session_id"]
        _share(db_uri, project, LEVEL_MANAGE)
        app.state.permission_store.grant(BOB, source_lead, LEVEL_OWNER)
        _as(db_uri, lead, BOB)
        lead["X-Forwarded-Email"] = BOB
        HostStore(db_uri).upsert_on_connect(_HOST_ID, "alice-host", ALICE)
        bind_to_host(store, source, "/work/reviewer", "feature/review")
        store.replace_runner_id(source, _RUNNER_ID)
        store.set_session_live_status(source, "running")
        store.set_labels(source, {"restart-test": "kept"})
        store.append(
            source,
            [
                NewConversationItem.model_validate(
                    {**_message("Continue this review."), "response_id": "resp_review"}
                )
            ],
        )
        case = SimpleNamespace(
            client=client,
            app=app,
            store=store,
            project=project,
            role=role,
            source=source,
            lead=lead,
            on_stop=None,
            on_init=None,
            wire=[],
            host_frames=[],
        )

        async def replace():
            return await _call(
                client, lead, "identity_session", identity_id=role, restart=True, session_id=source
            )

        case.replace = replace
        case.ids = lambda: {
            c.id for c in store.list_conversations(limit=100, include_archived=True).data
        }
        case.before = case.ids()
        existing_stops = set(orchestration._detached_stop_tasks)

        class Heartbeats(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'data: {"type":"session.heartbeat"}\n\n'
                await asyncio.Future()

        async def handle(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/stream"):
                return httpx.Response(
                    200, stream=Heartbeats(), headers={"content-type": "text/event-stream"}
                )
            body = json.loads(request.content) if request.content else {}
            case.wire.append((request.url.path, body))
            hook = (
                case.on_stop
                if body.get("type") == "stop_session"
                else (case.on_init if request.url.path == "/v1/sessions" else None)
            )
            if hook is not None:
                response = await hook(request, body)
                if response is not None:
                    return response
            return httpx.Response(201 if request.url.path == "/v1/sessions" else 200, json={})

        async with (
            _alice_host(
                app,
                db_uri,
                host_id=_HOST_ID,
                received_frames=case.host_frames,
                unconfirmed_runner_status=unconfirmed_runner_status,
            ),
            httpx.AsyncClient(
                transport=httpx.MockTransport(handle), base_url="http://runner"
            ) as runner,
        ):
            register_test_runner(
                app,
                _RUNNER_ID,
                harnesses=[
                    "claude-sdk",
                    "claude-native",
                    *([harness] if harness else []),
                ],
                owner=ALICE,
            )
            app.state.runner_router._clients[_RUNNER_ID] = runner
            try:
                yield case
            finally:
                relays = {
                    session_id: handle.task
                    for session_id, handle in orchestration._runner_relay_tasks.items()
                    if handle.runner_id == _RUNNER_ID
                }
                orchestration._cancel_runner_relays(list(relays))
                stops = orchestration._detached_stop_tasks - existing_stops
                for task in stops:
                    task.cancel()
                await asyncio.gather(*relays.values(), *stops, return_exceptions=True)
                for session_id in case.ids():
                    orchestration._intentional_stop_sessions.pop(session_id, None)
                app.state.runner_router._clients.pop(_RUNNER_ID, None)
                app.state.tunnel_registry.deregister(_RUNNER_ID)

    return create


@pytest.mark.parametrize("asker_level", [LEVEL_EDIT, LEVEL_MANAGE], ids=["editor", "manager"])
async def test_restart_preserves_work_and_owner_before_archiving(
    restart_case, db_uri: str, asker_level: int, caplog: pytest.LogCaptureFixture
) -> None:
    """Editor and Manager asks keep the Lead's owner authority through real Stop/fork."""
    from omnigent.factory.identity_sessions import _identity_lifecycle_lock
    from omnigent.host.frames import HostStopRunnerFrame
    from tests.server.integration._session_continuation import _RUNNER_ID, message_texts

    async with restart_case() as case:
        _share(db_uri, case.project, asker_level)
        ordinary_stop = await case.client.post(
            f"/v1/sessions/{case.source}/events",
            headers={"X-Forwarded-Email": BOB},
            json={"type": "stop_session", "data": {}},
        )
        assert ordinary_stop.status_code == 403

        async def initializing(_request, body):
            assert not case.store.get_conversation(case.source).archived
            assert case.store.get_conversation(body["session_id"]).workspace == "/work/reviewer"

        case.on_init = initializing
        assert case.store.get_conversation(case.source).live_status == "running"
        stopped, resume = asyncio.Event(), asyncio.Event()

        async def stop(_request, _body):
            stopped.set()
            await resume.wait()

        case.on_stop = stop
        caplog.set_level("INFO")
        caplog.clear()
        replacing = asyncio.create_task(case.replace())
        await poll_until_async(
            lambda: stopped.is_set() or replacing.done(), timeout_s=5, interval_s=0.01
        )
        assert not replacing.done(), replacing.result()
        await asyncio.wait_for(stopped.wait(), timeout=5)
        starting = asyncio.create_task(
            _call(case.client, case.lead, "identity_session", identity_id=case.role)
        )
        lifecycle = _identity_lifecycle_lock(case.project, case.role)
        try:
            await poll_until_async(
                lambda: bool(lifecycle._exclusive._waiters), timeout_s=5, interval_s=0.01
            )
            assert not starting.done()
        finally:
            resume.set()
        failed, result = await replacing
        start_failed, found = await starting
        assert (
            not start_failed
            and found["session_id"] == result["session_id"]
            and not found["created"]
        )
        assert not failed, result
        successor = case.store.get_conversation(result["session_id"])
        old = case.store.get_conversation(case.source)
        assert case.ids() - case.before == {successor.id}
        assert result["restarted"] and result["old_session_archived"]
        assert result["replaced_session_id"] == old.id and old.archived and old.runner_id is None
        assert (successor.host_id, successor.workspace, successor.git_branch) == (
            old.host_id,
            old.workspace,
            old.git_branch,
        )
        assert successor.runner_id == _RUNNER_ID and successor.labels["restart-test"] == "kept"
        assert message_texts(case.store, successor.id) == ["Continue this review."]
        assert message_texts(case.store, old.id)[0] == "Continue this review."
        assert successor.id in message_texts(case.store, old.id)[-1]
        assert [
            frame.runner_id for frame in case.host_frames if isinstance(frame, HostStopRunnerFrame)
        ] == [_RUNNER_ID]
        permissions = SqlAlchemyPermissionStore(db_uri)
        assert permissions.get_permission_level(ALICE, successor.id) == LEVEL_OWNER
        assert permissions.get_permission_level(BOB, successor.id) != LEVEL_OWNER
        assert (
            case.app.state.factory.identities.get_identity(
                case.project, case.role
            ).active_session_id
            == successor.id
        )
        paths = [path for path, _ in case.wire]
        assert paths.index(f"/v1/sessions/{old.id}/events") < paths.index("/v1/sessions")
        # The restart reports its successor once; the Start that waited for it resumes it.
        assert sorted(
            (record.event_name, getattr(record, "session_id", None))
            for record in caplog.records
            if getattr(record, "event_name", "").startswith("factory_role_session_")
        ) == [
            ("factory_role_session_resumed", successor.id),
            ("factory_role_session_started", successor.id),
        ]
        caplog.clear()
        failed, error = await case.replace()
        assert (
            failed and "current session ID" in error and case.ids() - case.before == {successor.id}
        )
        # A refused restart never reports the caller's unvalidated session id.
        [record] = [
            record
            for record in caplog.records
            if getattr(record, "event_name", "").startswith("factory_role_session_")
        ]
        assert record.event_name == "factory_role_session_start_failed"
        assert getattr(record, "session_id", None) is None


async def test_restarted_role_takes_its_source_place_beside_its_workers(restart_case) -> None:
    """The replacement joins the role's family, so no worker stands for it in the project."""
    from omnigent.server.session_families import project_families

    async with restart_case() as case:
        source = case.store.get_conversation(case.source)
        worker = case.store.create_conversation(
            title="Worker",
            project_id=source.project_id,
            labels={CREATED_BY_SESSION_LABEL_KEY: case.source},
        )
        case.store.add_new_sibling(case.source, worker.id, user_id=ALICE)
        case.app.state.permission_store.grant(ALICE, worker.id, LEVEL_OWNER)

        failed, result = await case.replace()

        assert not failed, result
        old = case.store.get_conversation(case.source)
        successor = case.store.get_conversation(result["session_id"])
        assert old.archived and successor.family_id == old.family_id == case.source
        rows = [case.store.get_conversation(worker.id), successor]
        _, families = project_families(case.store, None, rows, None)
        assert families[worker.id].representative_id == successor.id
        # The head moves and pins its family by the same rule; a worker can't.
        moves = [
            await case.client.patch(
                f"/v1/sessions/{session_id}",
                json={"project_id": source.project_id},
                headers=HEADERS,
            )
            for session_id in (worker.id, successor.id)
        ]
        assert [response.status_code for response in moves] == [409, 200], moves[0].text
        pinned = await case.client.patch(
            f"/v1/sessions/{successor.id}",
            json={"labels": {"omnigent.pinned": "1721760000000"}},
            headers=HEADERS,
        )
        assert pinned.status_code == 200, pinned.text
        assert pinned.json()["family"]["pinned"] is True


async def test_restart_completes_when_the_replacement_cannot_join_the_family(
    restart_case,
) -> None:
    """The replacement keeps the work and lists on its own; the worker marks the role's family."""
    from omnigent.server.session_families import project_families
    from omnigent.stores.conversation_store import MAX_SESSION_FAMILY_MEMBERS

    async with restart_case() as case:
        source = case.store.get_conversation(case.source)
        # A family full of active workers has no room to admit the replacement.
        workers = [
            case.store.create_conversation(
                title="Worker",
                project_id=source.project_id,
                labels={CREATED_BY_SESSION_LABEL_KEY: case.source},
            )
            for _ in range(MAX_SESSION_FAMILY_MEMBERS - 1)
        ]
        for worker in workers:
            case.store.add_new_sibling(case.source, worker.id, user_id=ALICE)
        failed, result = await case.replace()

        assert not failed, result
        successor = case.store.get_conversation(result["session_id"])
        assert case.store.get_conversation(case.source).archived
        assert successor.family_id is None
        rows = [case.store.get_conversation(worker.id) for worker in workers]
        _, families = project_families(case.store, None, rows, None)
        (family,) = {info.representative_id: info for info in families.values()}.values()
        assert family.representative_id in {worker.id for worker in workers}
        assert family.role_created is True


@pytest.mark.parametrize(
    "model_source",
    [
        "role",
        "role-null",
        "project",
        "inherit",
        "harness-change",
        "automatic-copy",
        "managed-automatic",
        "legacy-wrapper",
        "own-claude-codex-project",
        "own-claude-saved-codex",
    ],
)
async def test_restart_uses_current_model(
    restart_case, model_source: str, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    managed = model_source == "managed-automatic"
    if model_source == "legacy-wrapper":
        monkeypatch.delitem(AGENT_SPECS, NATIVE_AGENT_ID)
        monkeypatch.setitem(
            AGENT_SPECS,
            IDENTITY_AGENT_ID,
            (CLAUDE_NATIVE_AGENT_NAME, "harness: claude-sdk\n    permission_mode: default"),
        )
    own_claude = model_source.startswith("own-claude")
    if model_source == "automatic-copy" or own_claude:
        codex_agent_id = uuid.uuid4().hex
        monkeypatch.setitem(
            AGENT_SPECS,
            codex_agent_id,
            ("example-codex-agent", "harness: codex-native\n    permission_mode: read-only"),
        )
    if managed:
        monkeypatch.setitem(
            AGENT_SPECS,
            uuid.uuid4().hex,
            (CODEX_NATIVE_AGENT_NAME, "harness: codex-native\n    permission_mode: read-only"),
        )
    async with restart_case(
        model="example-model-b" if model_source.startswith("role") else None,
        harness="claude-native" if model_source == "harness-change" else None,
        agent_id=NATIVE_PARENT_AGENT_ID if own_claude else None,
        automatic_copy=model_source == "automatic-copy" or managed,
        host_harnesses={"claude-native": False, "codex-native": True} if managed else None,
    ) as case:
        if model_source.startswith("role"):
            assert case.store.get_conversation(case.source).model_override == "example-model-b"
        unset_source_model = model_source in {"role-null", "own-claude-codex-project"}
        case.store.update_conversation(
            case.source,
            model_override=None if unset_source_model else "example-model-b",
            _unset_model_override=unset_source_model,
        )
        if own_claude:
            project = case.app.state.factory.project(case.project)
            response = await case.client.patch(
                f"/v1/projects/{case.project}",
                json={
                    "config": {
                        **project.config,
                        "agent_id": codex_agent_id,
                        "model": "example-project-model",
                        **(
                            {"harness": "codex-native"}
                            if model_source == "own-claude-saved-codex"
                            else {}
                        ),
                    }
                },
                headers=HEADERS,
            )
            assert response.status_code == 200, response.text
        if model_source == "legacy-wrapper":
            source = case.store.get_conversation(case.source)
            assert source.harness_override is None
            assert source.labels["omnigent.wrapper"] == CLAUDE_NATIVE_CODING_AGENT.wrapper_label
        if managed:
            source = case.store.get_conversation(case.source)
            assert source.agent_id == native_copy_id(
                case.project, case.role, CODEX_NATIVE_AGENT_NAME
            )
            fake = _configure_managed_project(case, db_uri)
            response = await case.client.patch(
                f"/v1/projects/{case.project}",
                json={"config": {"host_id": "__sandbox__", "host_type": "managed"}},
                headers=HEADERS,
            )
            assert response.status_code == 200, response.text
            hosts = case.app.state.host_store
            hosts.bind_sandbox(
                source.host_id, provider=fake.provider, sandbox_id="example-sandbox"
            )
            hosts.update_harness_readiness(
                source.host_id, {"claude-native": False, "codex-native": True}
            )
            case.store.set_host_id(
                _session_of(case.lead)[0], source.host_id, source.workspace, source.git_branch
            )
            identities = case.app.state.factory.identities
            router = identities.create_identity(
                case.project, actor_user_id=ALICE, name="Coordinator", agent_id=IDENTITY_AGENT_ID
            )
            SqlAlchemyFactorySettingsStore(db_uri).update(
                case.project, actor_user_id=ALICE, changes={ROUTER_SETTING: router.id}
            )
            router_session_id = _session_of(case.lead)[0]
            case.store.set_labels(router_session_id, {PROJECT_IDENTITY_LABEL_KEY: router.id})
            assert identities.set_active_session(
                case.project, router.id, router_session_id, expected=None
            )
        if model_source == "automatic-copy":
            source = case.store.get_conversation(case.source)
            assert source.agent_id == native_copy_id(
                case.project, case.role, CLAUDE_NATIVE_AGENT_NAME
            )
            assert source.harness_override is None
            # The newly selected project default is distinct from the retained source copy.
            project = case.app.state.factory.project(case.project)
            response = await case.client.patch(
                f"/v1/projects/{case.project}",
                json={"config": {**project.config, "agent_id": codex_agent_id}},
                headers=HEADERS,
            )
            assert response.status_code == 200, response.text
        if model_source in {"harness-change", "automatic-copy"}:
            identities = case.app.state.factory.identities
            identity = identities.get_identity(case.project, case.role)
            identities.update_identity(
                case.project,
                case.role,
                actor_user_id=ALICE,
                session_overrides={
                    **identity.session_overrides,
                    **({"harness": "codex"} if model_source == "harness-change" else {}),
                    "model": "example-codex-model",
                },
            )
        elif (
            model_source.startswith("role")
            or model_source in {"legacy-wrapper", "own-claude-saved-codex"}
            or managed
        ):
            identity = case.app.state.factory.identities.get_identity(case.project, case.role)
            response = await case.client.patch(
                f"/v1/projects/{case.project}/identities/{case.role}",
                json={
                    "session_overrides": {
                        **identity.session_overrides,
                        "model": "example-model-c",
                        **(
                            {"harness": "claude-native"}
                            if model_source == "legacy-wrapper"
                            else {}
                        ),
                    }
                },
                headers=HEADERS,
            )
            assert response.status_code == 200, response.text
        elif model_source == "project":
            response = await case.client.patch(
                f"/v1/projects/{case.project}/factory/session-defaults",
                json={
                    "model": "example-model-c",
                    "expected": {"model": None, "effort": None},
                },
                headers=HEADERS,
            )
            assert response.status_code == 200, response.text

            ordinary = await case.client.post(
                "/v1/sessions",
                json={
                    "agent_id": IDENTITY_AGENT_ID,
                    "project_id": case.project,
                    "model_override": "example-model-b",
                },
                headers=HEADERS,
            )
            assert ordinary.status_code == 201, ordinary.text
            fork = await case.client.post(
                f"/v1/sessions/{ordinary.json()['id']}/fork", json={}, headers=HEADERS
            )
            assert fork.status_code == 201, fork.text
            assert fork.json()["model_override"] == "example-model-b"

        launch_statements: list[str] = []
        if managed:
            replace_session = case.app.state.role_session_replace

            async def record_launch_resolution(*args: Any, **kwargs: Any) -> Any:
                resolve_launch = args[-1]

                async def resolve_with_recording(source: Any) -> Any:
                    start = len(statements)
                    try:
                        return await resolve_launch(source)
                    finally:
                        launch_statements.extend(statements[start:])

                return await replace_session(*args[:-1], resolve_with_recording, **kwargs)

            monkeypatch.setattr(case.app.state, "role_session_replace", record_launch_resolution)
        with recorded_statements(db_uri, own_work_only=True) as statements:
            failed, result = await case.replace()
        assert not failed, result
        successor = case.store.get_conversation(result["session_id"])
        expected_model = (
            None
            if model_source == "own-claude-codex-project"
            else "example-model-b"
            if model_source in {"inherit", "harness-change", "automatic-copy"}
            else "example-model-c"
        )
        assert successor.model_override == expected_model
        if managed:
            assert successor.agent_id == source.agent_id
            assert resolve_continuation_harness(successor) == "codex-native"
            launch_row_reads = (
                sum("FROM project_identities" in sql for sql in launch_statements),
                sum("FROM conversations" in sql for sql in launch_statements),
            )
            # The agent copy still resolves its own root session, without rereading the router.
            assert launch_row_reads == (0, 1), launch_statements
        if model_source == "legacy-wrapper":
            assert successor.agent_id == source.agent_id
            assert successor.harness_override is None
            assert resolve_continuation_harness(successor) == "claude-native"
        if model_source in {"harness-change", "automatic-copy"}:
            source = case.store.get_conversation(case.source)
            assert successor.agent_id == source.agent_id
            assert successor.harness_override == source.harness_override
            assert (
                resolve_session_harness(
                    successor,
                    agent_store=case.app.state.factory.agent_store,
                    agent_cache=case.app.state.factory.agent_cache,
                )
                == "claude-native"
            )


@pytest.mark.parametrize("change", ["approval", "role-model"])
async def test_restart_rechecks_launch_after_claim(restart_case, change: str) -> None:
    from omnigent.factory.identity_sessions import _identity_lifecycle_lock
    from omnigent.host.frames import HostStopRunnerFrame

    async with restart_case(model="example-model-b") as case:
        agents = case.app.state.agent_store
        source = case.store.get_conversation(case.source)
        lifecycle = _identity_lifecycle_lock(case.project, case.role)
        async with lifecycle.start():
            replacing = asyncio.create_task(case.replace())
            await poll_until_async(lifecycle._exclusive.locked, timeout_s=5, interval_s=0.01)
            if change == "approval":
                unsafe_bundle = agents.get(SDK_BYPASS_AGENT_ID).bundle_location
                agents.update(source.agent_id, unsafe_bundle)
            else:
                identity = case.app.state.factory.identities.get_identity(case.project, case.role)
                response = await case.client.patch(
                    f"/v1/projects/{case.project}/identities/{case.role}",
                    json={
                        "session_overrides": {
                            **identity.session_overrides,
                            "model": "example-model-c",
                        }
                    },
                    headers=HEADERS,
                )
                assert response.status_code == 200, response.text
        failed, result = await replacing
        if change == "approval":
            assert failed and "skipping approval" in result, result
            assert not any(isinstance(frame, HostStopRunnerFrame) for frame in case.host_frames)
            assert case.store.get_conversation(case.source).live_status == "running"
            assert case.ids() == case.before
        else:
            assert not failed, result
            successor = case.store.get_conversation(result["session_id"])
            assert successor.model_override == "example-model-c"


async def test_restart_preserves_source_on_named_acp_agent_reassignment(
    restart_case, monkeypatch: pytest.MonkeyPatch, tmp_path, db_uri: str
) -> None:
    import sqlalchemy as sa

    from omnigent.db.utils import get_or_create_engine
    from omnigent.models.model_catalog import validate_acp_model
    from tests._helpers.providers import isolate_provider_resolution

    config_home = isolate_provider_resolution(monkeypatch, tmp_path / "providers")
    providers = {
        name: {
            "kind": "gateway",
            "openai": {
                "base_url": "https://gateway.example.com/v1",
                "api_key": "example-key",
                "models": {
                    "default": f"example-{name}-model",
                    "alternate": f"example-{name}-alternate",
                },
            },
        }
        for name in ("first", "second")
    }
    (config_home / "config.yaml").write_text(json.dumps({"providers": providers}))
    first_agent_id = uuid.uuid4().hex
    second_agent_id = uuid.uuid4().hex
    for agent_id, name in ((first_agent_id, "first"), (second_agent_id, "second")):
        monkeypatch.setitem(
            AGENT_SPECS,
            agent_id,
            (
                f"{name}-agent",
                f"harness: acp:{name}\n  auth:\n    type: provider\n    name: {name}",
            ),
        )
    async with restart_case(model="example-first-model", agent_id=first_agent_id) as case:
        source = case.store.get_conversation(case.source)
        assert source.harness_override is None
        factory = case.app.state.factory
        for agent_id, name in ((source.agent_id, "first"), (second_agent_id, "second")):
            agent = factory.agent_store.get(agent_id)
            spec = factory.agent_cache.load_spec(agent.id, agent.bundle_location)
            assert spec.executor.config["harness"] == f"acp:{name}"
            validate_acp_model(spec, f"example-{name}-model")
            if name == "first":
                with pytest.raises(OmnigentError, match="configured model list"):
                    validate_acp_model(spec, "example-second-model")
        identity = factory.identities.get_identity(case.project, case.role)
        factory.identities.update_identity(
            case.project,
            case.role,
            actor_user_id=ALICE,
            agent_id=second_agent_id,
            session_overrides={**identity.session_overrides, "model": "example-second-model"},
        )
        source_reads: list[str] = []
        source_agent_key = uuid.UUID(source.agent_id).bytes
        stopped = False

        def record_source_read(_connection, _cursor, statement, parameters, *_args):
            if not stopped and "FROM agents" in statement and source_agent_key in parameters:
                source_reads.append(statement)

        stop_session = case.app.state.role_session_stop

        async def record_stop(*args: Any, **kwargs: Any) -> Any:
            nonlocal stopped
            stopped = True
            return await stop_session(*args, **kwargs)

        monkeypatch.setattr(case.app.state, "role_session_stop", record_stop)
        engine = get_or_create_engine(db_uri)
        sa.event.listen(engine, "before_cursor_execute", record_source_read)
        try:
            failed, result = await case.replace()
        finally:
            sa.event.remove(engine, "before_cursor_execute", record_source_read)
        assert not failed, result
        successor = case.store.get_conversation(result["session_id"])
        assert (successor.agent_id, successor.harness_override, successor.model_override) == (
            source.agent_id,
            source.harness_override,
            source.model_override,
        )
        assert stopped
        print(f"Reassigned role: {len(source_reads)} source-agent reads before Stop")
        assert len(source_reads) == 1, source_reads


def _configure_managed_project(case: Any, db_uri: str) -> FakeSandboxLauncher:
    from omnigent.server import managed_hosts
    from omnigent.server.startup_inputs import ManagedStartupInputs
    from tests.server.test_managed_sandbox_stop_on_archive import _registering_launcher

    fake = _registering_launcher(case.app.state.host_store)
    case.app.state.sandbox_config = managed_hosts.ManagedSandboxDeployment.single(
        managed_hosts.ManagedSandboxConfig(
            server_url="https://managed.example.test",
            provider=fake.provider,
            launcher_factory=lambda: fake,
            token_ttl_s=3600,
            stop_on_archive=False,
        )
    )
    case.app.state.startup_inputs = ManagedStartupInputs(case.store, case.app.state.host_registry)
    SqlAlchemyProjectStore(db_uri).update(
        case.project,
        user_id=ALICE,
        config={"agent_id": IDENTITY_AGENT_ID, "host_id": "__sandbox__"},
    )
    return fake


@pytest.mark.parametrize("state", ["pending", "failed", "inflight-only", "startup-only"])
async def test_restart_before_managed_role_binds(
    restart_case, db_uri: str, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    from fastapi import HTTPException

    from omnigent.server import managed_hosts
    from omnigent.server.startup_inputs import (
        STARTUP_LABEL,
        STARTUP_SETTLED_BY_LABEL,
        STARTUP_WITHDRAWN,
    )

    provisioning, release, next_launch = asyncio.Event(), asyncio.Event(), asyncio.Event()
    launches = []
    launch = managed_hosts.launch_managed_host

    async def provision(**kwargs):
        launches.append(asyncio.current_task())
        if len(launches) == 1:
            provisioning.set()
            await release.wait()
        else:
            next_launch.set()
            if state == "failed" and len(launches) == 2:
                raise HTTPException(503, "provider unavailable")
        return await launch(**kwargs)

    monkeypatch.setattr(managed_hosts, "launch_managed_host", provision)
    async with restart_case() as case:
        hosts = case.app.state.host_store
        fake = _configure_managed_project(case, db_uri)
        try:
            created = await asyncio.wait_for(
                case.client.post(
                    f"/v1/projects/{case.project}/identities",
                    json={"name": "Builder", "instructions": "Build the changes"},
                    headers=HEADERS,
                ),
                timeout=5,
            )
            assert created.status_code == 200, created.text
            role, source = created.json()["id"], created.json()["active_session_id"]
            assert source
            await asyncio.wait_for(provisioning.wait(), timeout=5)
            if state == "failed":
                # Another replica can attach while the original create is still provisioning.
                with monkeypatch.context() as replica:
                    replica.setattr(
                        case.app.state, "managed_launches", managed_hosts.ManagedLaunchTracker()
                    )
                    attach = await asyncio.wait_for(
                        case.client.post(
                            f"/v1/sessions/{source}/managed-host", json={}, headers=HEADERS
                        ),
                        timeout=5,
                    )
                    assert attach.status_code == 202, attach.text
                    await asyncio.wait_for(next_launch.wait(), timeout=5)
                    await asyncio.wait_for(launches[1], timeout=5)
                    next_launch.clear()
            labels = case.store.get_conversation(source).labels
            assert labels[STARTUP_LABEL] == ("failed" if state == "failed" else "pending")
            if state == "inflight-only":
                case.store.delete_label(source, STARTUP_LABEL)
            elif state == "startup-only":
                # A different replica has the persisted startup label but no local launch.
                monkeypatch.setattr(
                    case.app.state, "managed_launches", managed_hosts.ManagedLaunchTracker()
                )
            assert not launches[0].done()
            failed, result = await asyncio.wait_for(
                _call(
                    case.client,
                    case.lead,
                    "identity_session",
                    identity_id=role,
                    restart=True,
                    session_id=source,
                ),
                timeout=5,
            )
            assert not failed, result
            assert result["restarted"] and result["old_session_archived"]
            assert result["session_id"] != source
            assert (
                result["replaced_session_id"] == source
                and case.store.get_conversation(source).archived
            )
            identity = case.app.state.factory.identities.get_identity(case.project, role)
            assert identity.active_session_id == result["session_id"]
            await asyncio.wait_for(next_launch.wait(), timeout=5)
            assert len(launches) == (3 if state == "failed" else 2)
            await asyncio.wait_for(launches[-1], timeout=5)
        finally:
            release.set()
            await asyncio.wait_for(asyncio.gather(*launches), timeout=5)
        successor = case.store.get_conversation(result["session_id"])
        assert hosts.get_host(successor.host_id).sandbox_id == "sb-fake-1"
        assert fake.stopped == []
        assert len(fake.provisioned_names) == 2
        old = case.store.get_conversation(source)
        assert fake.terminated == ["sb-fake-2"]
        assert old.host_id is None
        if state == "failed":
            assert old.labels[STARTUP_LABEL] == "failed"
            assert old.labels[STARTUP_SETTLED_BY_LABEL] == labels[STARTUP_SETTLED_BY_LABEL]
        else:
            # Archiving the replaced session withdraws its startup unless it failed.
            assert old.labels[STARTUP_LABEL] == STARTUP_WITHDRAWN


@pytest.mark.parametrize("when", ["waiting", "stopped"])
@pytest.mark.parametrize("change", ["actor", "lead", "factory", "owner-flag", "project"])
async def test_restart_rechecks_authority_and_live_gates(
    restart_case, db_uri: str, when: str, change: str
) -> None:
    """Revocation while waiting or stopping must never create a successor."""
    from omnigent.factory.identity_sessions import _identity_lifecycle_lock
    from omnigent.server.feature_flags import FeatureFlags

    async with restart_case() as case:

        def revoke():
            if change == "actor":
                case.app.state.factory.revoke_project(
                    case.app.state.factory.project(case.project), BOB, actor=ALICE
                )
            elif change == "lead":
                case.app.state.factory.identities.set_active_session(
                    case.project,
                    LEAD_IDENTITY_UUID,
                    None,
                    expected=case.lead[ORCHESTRATION_SOURCE_HEADER],
                )
            elif change == "project":
                SqlAlchemyFactorySettingsStore(db_uri).update(
                    case.project, actor_user_id=ALICE, changes={"enabled": False}
                )
            elif change == "factory":
                case.app.state.feature_flags = FeatureFlags()
            else:

                class OwnerDisabled(FeatureFlags):
                    def enabled_for(self, feature, user_id):
                        return user_id != ALICE

                case.app.state.feature_flags = OwnerDisabled()

        if when == "waiting":
            lifecycle = _identity_lifecycle_lock(case.project, case.role)
            async with lifecycle.start():
                task = asyncio.create_task(case.replace())
                await poll_until_async(lifecycle._exclusive.locked, timeout_s=5, interval_s=0.01)
                assert case.wire == []
                revoke()
            failed, error = await task
        else:

            async def stopped(_request, _body):
                revoke()

            case.on_stop = stopped
            failed, error = await case.replace()
        expected = {
            "actor": "initiating actor's project access changed",
            "lead": "current Lead",
        }.get(change, "Factory is no longer enabled")
        assert failed and expected in error, error
        assert case.ids() == case.before and not case.store.get_conversation(case.source).archived
        assert (
            case.app.state.factory.identities.get_identity(
                case.project, case.role
            ).active_session_id
            == case.source
        )
        assert [body["type"] for path, body in case.wire if path.endswith("/events")] == (
            [] if when == "waiting" else ["stop_session"]
        )
        assert not any(path == "/v1/sessions" for path, _ in case.wire)


@pytest.mark.parametrize("rotated_user", [ALICE, BOB], ids=["owner", "manager"])
async def test_restart_rejects_captured_account_rotation(
    restart_case, db_uri: str, rotated_user: str
) -> None:
    """A Manager's restart pins both its actor generation and the distinct owner's."""
    import jwt

    from omnigent.factory.identity_sessions import _identity_lifecycle_lock
    from omnigent.server.accounts_store import SqlAlchemyAccountStore
    from omnigent.server.auth import UnifiedAuthProvider
    from tests.server.test_accounts import _make_accounts_config

    accounts = SqlAlchemyAccountStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    for user in (ALICE, BOB):
        permissions.ensure_user(user)
        accounts.update_password(user, "synthetic-hash", revoke_sessions=True)
    config = _make_accounts_config()
    auth = UnifiedAuthProvider(source="accounts", accounts_config=config)
    auth.set_account_check(accounts.accepts_generation)

    def token(user):
        return jwt.encode(
            {
                "sub": user,
                "account_generation": accounts.login_snapshot(user)[1],
                "exp": time.time() + 600,
            },
            config.cookie_secret,
            algorithm="HS256",
        )

    async with restart_case(auth=auth, token=token(ALICE), accounts=accounts) as case:
        case.client.headers["Authorization"] = f"Bearer {token(BOB)}"
        lifecycle = _identity_lifecycle_lock(case.project, case.role)
        async with lifecycle.start():
            task = asyncio.create_task(case.replace())
            await poll_until_async(lifecycle._exclusive.locked, timeout_s=5, interval_s=0.01)
            accounts.update_password(rotated_user, "rotated-synthetic-hash", revoke_sessions=True)
        failed, error = await task
        assert failed and "account authority has been revoked" in error, error
        assert case.wire == [] and case.ids() == case.before
        assert not case.store.get_conversation(case.source).archived


@pytest.mark.parametrize(
    "state",
    ["starting", "prompt", "indexed-prompt", "stale-prompt", "stale-index", "provider-retry"],
)
async def test_restart_distinguishes_live_human_waits(restart_case, state: str) -> None:
    """Live prompts and starting input refuse; stale bookkeeping/provider retry permit recovery."""
    from contextlib import nullcontext

    from omnigent.runtime import pending_elicitations
    from omnigent.server.routes._sessions.orchestration import _mark_dispatch_in_flight

    async with restart_case() as case:
        prompt_id = f"restart-{case.source}"
        indexed = state in {"indexed-prompt", "stale-index"}
        if indexed:
            pending_elicitations.record_publish(
                case.source,
                {
                    "type": "response.elicitation_request",
                    "elicitation_id": prompt_id,
                    "params": {},
                },
            )
            await poll_until_async(
                lambda: case.store.get_conversation(case.source).pending_elicitation_count == 1,
                timeout_s=5,
                interval_s=0.01,
            )
            case.store.set_pending_elicitation_count(case.source, 0)
            assert pending_elicitations.count_for(case.source) == 1
            assert case.store.get_conversation(case.source).pending_elicitation_count == 0
        if state in {"prompt", "stale-prompt"}:
            case.store.set_pending_elicitation_count(case.source, 1)
        if "prompt" in state or indexed:
            from tests.server.integration._session_continuation import _RUNNER_ID

            case.store.touch_runner_liveness(
                [_RUNNER_ID], 1 if state.startswith("stale") else int(time.time())
            )
        if state == "provider-retry":
            case.store.set_blocked_on(case.source, "Retrying (attempt 2): provider busy")
        try:
            with _mark_dispatch_in_flight(case.source) if state == "starting" else nullcontext():
                failed, result = await case.replace()
        finally:
            if indexed:
                pending_elicitations.resolve(case.source, prompt_id)
        refused = state in {"starting", "prompt", "indexed-prompt"}
        assert failed is refused, result
        if refused:
            assert (
                "stop the current turn" if state == "starting" else "waiting for a person"
            ) in result.lower()
            assert case.wire == [] and case.ids() == case.before
        else:
            assert case.store.get_conversation(case.source).archived
            assert case.ids() - case.before == {result["session_id"]}


@pytest.mark.parametrize(
    "failure",
    [
        "stalled-start",
        "stop-rejected",
        "stop-timeout",
        "host-unknown",
        "host-dead",
        "host-acknowledged",
        "runner-rebound",
        "binding-lost",
        "successor-archived",
        "archive",
    ],
)
async def test_restart_reports_failure_without_partial_successor(
    restart_case, failure: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real Stop/fork handle transport errors, binding races and archive failure."""
    import sqlalchemy as sa
    from sqlalchemy.exc import OperationalError

    from omnigent.host.frames import HostRunnerStatusFrame, HostStopRunnerFrame
    from tests.server.integration._session_continuation import _RUNNER_ID

    host_status = {
        "host-unknown": "unknown",
        "host-dead": "dead",
        "host-acknowledged": "unknown",
        "runner-rebound": "unknown",
    }.get(failure)
    async with restart_case(unconfirmed_runner_status=host_status) as case:
        if failure == "stalled-start":
            from omnigent.factory import identity_sessions
            from omnigent.planes import inprocess

            recovering, release = asyncio.Event(), asyncio.Event()

            async def recover(*_args):
                recovering.set()
                await release.wait()

            monkeypatch.setattr(inprocess, "ensure_role_session_runner", recover)
            monkeypatch.setattr(identity_sessions, "_ROLE_START_WAIT", 0.2)
            start = asyncio.create_task(_start(case.client, case.project, case.role))
            try:
                await asyncio.wait_for(recovering.wait(), timeout=budget(5))
                failed, result = await asyncio.wait_for(case.replace(), timeout=budget(2))
                assert failed and "still starting" in result, result
                assert case.wire == [] and case.ids() == case.before
            finally:
                release.set()
                await asyncio.wait_for(start, timeout=budget(5))
            assert not case.store.get_conversation(case.source).archived
            return
        if failure in {"host-unknown", "host-dead"}:
            case.app.state.tunnel_registry.deregister(_RUNNER_ID)
            case.store.touch_runner_liveness([_RUNNER_ID], 1)
        if failure.startswith("stop") or failure == "runner-rebound":

            async def stop(request, _body):
                if failure == "runner-rebound":
                    case.store.replace_runner_id(case.source, "runner_rebound")
                    return None
                if failure == "stop-timeout":
                    raise httpx.ReadTimeout("Stop response lost", request=request)
                return httpx.Response(503, json={"error": "runner could not stop"})

            case.on_stop = stop
        else:

            async def initialize(_request, _body):
                if failure == "successor-archived":
                    archived = await case.client.patch(
                        f"/v1/sessions/{_body['session_id']}",
                        headers={"X-Forwarded-Email": ALICE},
                        json={"archived": True},
                    )
                    assert archived.status_code == 200, archived.text
                if failure == "binding-lost":
                    identities = case.app.state.factory.identities
                    current = identities.get_identity(case.project, case.role)
                    identities.set_active_session(
                        case.project, case.role, case.source, expected=current.active_session_id
                    )

            case.on_init = initialize

        def fail_archive(_conn, _cursor, statement, _parameters, _context, _many):
            if "UPDATE conversations SET" in statement and "archived=" in statement:
                raise OperationalError(statement, {}, RuntimeError("archive unavailable"))

        engine = case.store._conv_engine
        if failure == "archive":
            sa.event.listen(engine, "before_cursor_execute", fail_archive)
        try:
            failed, result = await case.replace()
        finally:
            if failure == "archive":
                sa.event.remove(engine, "before_cursor_execute", fail_archive)
        old = case.store.get_conversation(case.source)
        active = case.app.state.factory.identities.get_identity(
            case.project, case.role
        ).active_session_id
        if host_status is not None and failure != "runner-rebound":
            assert [
                (type(frame), frame.runner_id)
                for frame in case.host_frames
                if isinstance(frame, (HostStopRunnerFrame, HostRunnerStatusFrame))
            ] == [(HostStopRunnerFrame, _RUNNER_ID), (HostRunnerStatusFrame, _RUNNER_ID)]
        if failure in {"archive", "host-dead", "host-acknowledged"}:
            assert not failed and result["old_session_archived"] is (failure != "archive"), result
            assert old.archived is (failure != "archive")
            assert active == result["session_id"] and active != old.id
            assert case.ids() - case.before == {active}
        else:
            assert not old.archived
            expected = {
                "stop-rejected": "Runner failed to stop",
                "stop-timeout": "Could not reach the runner",
                "host-unknown": "no replacement was created",
                "runner-rebound": "runner changed while stopping",
                "binding-lost": "Role continuation is no longer active",
                "successor-archived": "Role continuation is no longer active",
            }
            if failure in expected:
                assert expected[failure] in result, result
            assert failed, result
            assert active == old.id and case.ids() == case.before
            assert PROJECT_IDENTITY_PENDING_LABEL_KEY not in old.labels
            if failure == "runner-rebound":
                assert not any(
                    isinstance(frame, HostStopRunnerFrame) for frame in case.host_frames
                )
            if failure == "host-unknown":
                assert case.wire == []
                ordinary_stop = await case.client.post(
                    f"/v1/sessions/{old.id}/events",
                    headers={"X-Forwarded-Email": ALICE},
                    json={"type": "stop_session", "data": {}},
                )
                assert ordinary_stop.status_code == 202, ordinary_stop.text


@pytest.mark.parametrize("binding", ["bound", "unbound"])
async def test_cancelled_restart_finishes_once(
    restart_case, db_uri: str, binding: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A cancelled caller cannot abandon replacement or make a stale retry replace it again."""
    import threading

    import sqlalchemy as sa

    from omnigent.factory.identity_sessions import _identity_lifecycle_lock
    from omnigent.server.routes.sessions import routes_core
    from omnigent.server.startup_inputs import STARTUP_LABEL

    async with restart_case() as case:
        before = routes_core._unattended_work.copy()
        caplog.set_level("INFO")
        caplog.clear()
        fake = None
        if binding == "unbound":
            fake = _configure_managed_project(case, db_uri)
            case.store.clear_host_binding(case.source)
            case.store.set_labels(case.source, {STARTUP_LABEL: "pending"})
            archiving, resume = threading.Event(), threading.Event()

            def hold_archive(_conn, _cursor, statement, _parameters, _context, _many):
                if "UPDATE conversations SET" in statement and "archived=" in statement:
                    archiving.set()
                    assert resume.wait(10)

            engine = case.store._conv_engine
            sa.event.listen(engine, "after_cursor_execute", hold_archive)
            try:
                task = asyncio.create_task(case.replace())
                try:
                    assert await asyncio.to_thread(archiving.wait, 5)
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await asyncio.wait_for(task, timeout=5)
                finally:
                    resume.set()
                await poll_until_async(
                    lambda: case.store.get_conversation(case.source).archived, timeout_s=5
                )
            finally:
                sa.event.remove(engine, "after_cursor_execute", hold_archive)
        else:
            lifecycle = _identity_lifecycle_lock(case.project, case.role)
            async with lifecycle.start():
                task = asyncio.create_task(case.replace())
                await poll_until_async(lifecycle._exclusive.locked, timeout_s=5, interval_s=0.01)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
        await asyncio.wait_for(
            asyncio.gather(*(routes_core._unattended_work - before)), timeout=10
        )
        assert case.store.get_conversation(case.source).archived
        active = case.app.state.factory.identities.get_identity(
            case.project, case.role
        ).active_session_id
        assert case.ids() - case.before == {active} and active != case.source
        # The restart outlives its cancelled caller and reports its replacement once.
        assert [
            (record.event_name, record.session_id)
            for record in caplog.records
            if getattr(record, "event_name", "").startswith("factory_role_session_")
        ] == [("factory_role_session_started", active)]
        if fake is not None:
            launch = case.app.state.managed_launches.get(active)
            if launch is not None:
                await asyncio.wait_for(launch.settled.wait(), timeout=5)
            successor = case.store.get_conversation(active)
            assert case.app.state.host_store.get_host(successor.host_id).sandbox_id == "sb-fake-1"
            assert len(fake.provisioned_names) == 1
        failed, error = await case.replace()
        assert failed and "current session ID" in error and case.ids() - case.before == {active}


async def test_restart_requires_current_effective_lead(restart_case, db_uri: str) -> None:
    """Canonical, unbound and self callers cannot impersonate the configured live Lead."""
    async with restart_case() as case:
        identities = case.app.state.factory.identities
        effective = identities.create_identity(
            case.project, actor_user_id=ALICE, name="Coordinator", agent_id=IDENTITY_AGENT_ID
        )
        SqlAlchemyFactorySettingsStore(db_uri).update(
            case.project, actor_user_id=ALICE, changes={ROUTER_SETTING: effective.id}
        )
        agent = _agent_in(db_uri, case.project)
        session_id, _ = _session_of(agent)
        case.store.set_labels(session_id, {PROJECT_IDENTITY_LABEL_KEY: effective.id})
        assert identities.set_active_session(case.project, effective.id, session_id, expected=None)
        stranger = _agent_in(db_uri, case.project)
        for caller, target, expected in [
            (case.lead, case.role, "current Lead"),
            (stranger, case.role, "current Lead"),
            (agent, effective.id, "cannot restart itself"),
            (agent, case.role, "current session ID"),
        ]:
            failed, error = await _call(
                case.client,
                caller,
                "identity_session",
                identity_id=target,
                restart=True,
                session_id="0" * 32,
            )
            assert failed and expected in error, error
        assert case.wire == [] and case.ids() == case.before | {
            session_id,
            stranger[ORCHESTRATION_SOURCE_HEADER],
        }


async def test_a_side_chat_of_a_role_reads_and_comments_but_doesnt_coordinate(
    client_for: Any,  # noqa: F811
    db_uri: str,
) -> None:
    client = client_for("factory")
    _with_tools(client, db_uri)
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    owner_agent = _agent_in(db_uri, project_id)
    failed, started = await _call(client, owner_agent, "identity_session", identity_id=identity_id)
    assert not failed, started
    conversations = SqlAlchemyConversationStore(db_uri)
    # The role's own session coordinates.
    role = {
        **owner_agent,
        ORCHESTRATION_SOURCE_HEADER: started["session_id"],
        RUNNER_TUNNEL_TOKEN_HEADER: f"runner-{uuid.uuid4().hex}",
    }
    conversations.set_runner_id(
        started["session_id"], token_bound_runner_id(role[RUNNER_TUNNEL_TOKEN_HEADER])
    )
    failed, ticket = await _call(client, role, "ticket_create", title="From the role")
    assert not failed, ticket
    # A side chat of it, and a sub-agent of that side chat, keep only reads and comments.
    side = conversations.create_conversation(
        title="Side chat",
        agent_id=IDENTITY_AGENT_ID,
        project_id=project_id,
        side_chat_parent_id=started["session_id"],
    )
    child = conversations.create_conversation(
        title="Helper",
        agent_id=IDENTITY_AGENT_ID,
        project_id=project_id,
        parent_conversation_id=side.id,
    )
    permissions = SqlAlchemyPermissionStore(db_uri)
    for session in (side, child):
        token = f"runner-{uuid.uuid4().hex}"
        permissions.grant(ALICE, session.id, LEVEL_OWNER)
        conversations.set_runner_id(session.id, token_bound_runner_id(token))
        chat = {
            **owner_agent,
            ORCHESTRATION_SOURCE_HEADER: session.id,
            RUNNER_TUNNEL_TOKEN_HEADER: token,
        }
        for name, arguments in (
            ("ticket_create", {"title": "From a side chat"}),
            ("ticket_update", {"ticket_id": ticket["id"], "title": "Renamed"}),
            ("identity_session", {"identity_id": identity_id}),
            ("identity_create", {"name": "Helper"}),
            ("stages_set", {"stages": [{"id": "open", "name": "Open"}]}),
        ):
            failed, output = await _call(client, chat, name, **arguments)
            assert failed and "role's own session" in output, (session.title, name, output)
        base = f"/v1/projects/{project_id}"
        ticket_url = f"{base}/tickets/{ticket['id']}"
        for method, url, body in (
            ("POST", f"{base}/tickets", {"title": "From a side chat"}),
            ("PATCH", ticket_url, {"title": "Renamed"}),
            ("PUT", f"{ticket_url}/sessions/{session.id}", {}),
            ("DELETE", f"{ticket_url}/sessions/{session.id}", None),
            ("POST", f"{base}/identities/{identity_id}/session", {}),
            ("POST", f"{base}/identities", {"name": "Helper"}),
            ("PATCH", f"{base}/identities/{identity_id}", {"instructions": "Coordinate"}),
        ):
            refused = await client.request(method, url, json=body, headers=chat)
            assert refused.status_code == 403, (method, url, refused.text)
            assert "role's own session" in refused.text
        assert (await client.get(ticket_url, headers=chat)).status_code == 200
        comment = await client.post(
            f"{ticket_url}/comments", json={"text": "Looks good."}, headers=chat
        )
        assert comment.status_code == 200, comment.text
        failed, output = await _call(client, chat, "ticket_get", ticket_id=ticket["id"])
        assert not failed, output
        failed, output = await _call(
            client, chat, "ticket_comment", ticket_id=ticket["id"], text="Looks good."
        )
        assert not failed, output


async def test_identity_tool_accepts_agent_field_but_never_changes_it_as_an_agent(
    client_for: Any,  # noqa: F811
    db_uri: str,
) -> None:
    client = client_for("factory")
    _with_tools(client, db_uri)
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    agent = _agent_in(db_uri, project_id)
    failed, role = await _call(client, agent, "identity_create", name="Helper")
    assert not failed, role
    # An agent can't choose a role's agent, but the role still gets its own.
    assert role["agent_id"] is not None and role["agent_id"] != PROJECT_AGENT_ID
    minted = client._transport.app.state.factory.agent_store.get_for_factory(role["agent_id"])
    assert minted is not None and minted.project_id == project_id
    store = SqlAlchemyProjectIdentityStore(db_uri)
    store.update_identity(
        project_id, role["id"], actor_user_id=ALICE, session_overrides={"permission_mode": "plan"}
    )
    failed, page = await _call(client, agent, "identity_list")
    assert not failed, page
    owned = next(item for item in page["data"] if item["id"] == role["id"])
    assert owned["session_overrides"] == {"permission_mode": "plan"}
    assert "agent_id" in owned and owned["owner_set"] == ["agent_id", "permission_mode"]
    _share(db_uri, project_id, LEVEL_MANAGE)
    _as(db_uri, agent, BOB)
    failed, page = await _call(client, agent, "identity_list")
    assert not failed, page
    viewed = next(item for item in page["data"] if item["id"] == role["id"])
    assert viewed["session_overrides"] == {"permission_mode": "plan"} and "agent_id" in viewed
    assert viewed["owner_set"] == ["agent_id", "permission_mode"]
    failed, edited = await _call(
        client, agent, "identity_update", identity_id=role["id"], session_overrides={"model": "m1"}
    )
    assert not failed, edited
    assert edited["session_overrides"] == {"model": "m1", "permission_mode": "plan"}
    assert "agent_id" in edited
    stored = store.get_identity(project_id, role["id"])
    assert stored is not None
    assert stored.session_overrides == {"model": "m1", "permission_mode": "plan"}
    failed, created = await _call(client, agent, "identity_create", name="Hidden")
    assert not failed and "agent_id" in created, created
    _as(db_uri, agent, ALICE)
    for reference in (IDENTITY_AGENT_ID, None):
        failed, output = await _call(
            client, agent, "identity_update", identity_id=role["id"], agent_id=reference
        )
        assert failed and "owner, in person" in output, output
    failed, output = await _call(
        client, agent, "identity_create", name="Chosen", agent_id=IDENTITY_AGENT_ID
    )
    assert failed and "owner, in person" in output, output


async def _created_session(
    client: httpx.AsyncClient,
    db_uri: str,
    project_id: str,
    level_cap: int | None,
    *,
    agent_id: str = IDENTITY_AGENT_ID,
) -> dict[str, str]:
    """Headers of a verified request from a session that the server creates for Alice
    with *level_cap*, the way a later intake would, and that a runner then serves."""
    app = client._transport.app
    request = session_create_request(app)
    body = ProjectSessionCreateRequest(project_id=project_id, agent_id=agent_id, title="Intake")
    created = await app.state.session_create(request, ALICE, body, level_cap=level_cap)
    token = f"runner-{uuid.uuid4().hex}"
    SqlAlchemyConversationStore(db_uri).set_runner_id(created.id, token_bound_runner_id(token))
    return {**HEADERS, ORCHESTRATION_SOURCE_HEADER: created.id, RUNNER_TUNNEL_TOKEN_HEADER: token}


def _work_as_reviewer(db_uri: str, project_id: str, identity_id: str, session_id: str) -> None:
    """Make *session_id* the session of the identity that is the project's reviewer."""
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project_id, actor_user_id=ALICE, changes={REVIEWER_SETTING: identity_id}
    )
    SqlAlchemyConversationStore(db_uri).set_labels(
        session_id, {PROJECT_IDENTITY_LABEL_KEY: identity_id}
    )
    SqlAlchemyProjectIdentityStore(db_uri).set_active_session(project_id, identity_id, session_id)


async def test_a_session_created_with_an_editor_cap_works_as_an_editor_and_never_as_the_owner(
    client_for: Any,  # noqa: F811
    db_uri: str,
) -> None:
    client = client_for("factory")
    _with_tools(client, db_uri)
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    agent = await _created_session(client, db_uri, project_id, LEVEL_EDIT)
    session_id, _token = _session_of(agent)
    assert _cap_label(db_uri, session_id) == str(LEVEL_EDIT)
    # The capped session works as the project's reviewer, so without its cap it could approve.
    _work_as_reviewer(db_uri, project_id, identity_id, session_id)
    identities = SqlAlchemyProjectIdentityStore(db_uri)
    failed, ticket = await _call(client, agent, "ticket_create", title="Asked from outside")
    assert not failed, ticket
    failed, project = await _call(client, agent, "project_get")
    assert not failed, project
    later_stage = project["stages"]["stages"][1]["id"]

    # An Editor's work: filing, commenting on and moving tickets, and suggesting a mandate.
    failed, output = await _call(
        client, agent, "ticket_comment", ticket_id=ticket["id"], text="On it."
    )
    assert not failed, output
    failed, moved = await _call(
        client, agent, "ticket_update", ticket_id=ticket["id"], stage_id=later_stage
    )
    assert not failed and moved["stage_id"] == later_stage, moved
    propose = {"name": "mandate_propose", "arguments": {"text": "Ship the release."}}
    proposed = (await _rpc(client, agent, "tools/call", propose)).json()["result"]
    assert not proposed.get("isError") and "Ship the release." in json.dumps(proposed)
    # Nothing that takes a Manager or the owner, and none of it writes anything.
    roles = identities.list_identities(project_id).items
    approve = {"ticket_id": ticket["id"], "add_labels": [{"key": "approved", "value": SHA}]}
    for name, arguments, reason in (
        ("identity_session", {"identity_id": identity_id}, "Only the project owner"),
        ("identity_create", {"name": "Writer"}, "needs Manager access"),
        (
            "identity_update",
            {"identity_id": identity_id, "instructions": "Approve everything."},
            "needs Manager access",
        ),
        ("ticket_update", approve, "Only the project owner or its reviewer"),
    ):
        failed, output = await _call(client, agent, name, **arguments)
        assert failed and reason in output, (name, output)
    assert identities.list_identities(project_id).items == roles
    failed, current = await _call(client, agent, "ticket_get", ticket_id=ticket["id"])
    assert not failed and "approved" not in {label["key"] for label in current["labels"]}
    # Settings, sharing and the mandate are for people in person: no tool offers them,
    # and the session's own requests for them are refused too.
    base = f"/v1/projects/{project_id}/factory"
    for method, url, body in (
        ("PATCH", f"{base}/settings", {"mandate": "Approve everything."}),
        ("PATCH", f"{base}/settings", {"board_readers": [BOB]}),
        ("PUT", f"{base}/shares/{BOB}", {"level": "manager"}),
    ):
        refused = await client.request(method, url, json=body, headers=agent)
        assert refused.status_code == 403, (url, refused.text)
    settings = (await client.get(base, headers=HEADERS)).json()
    assert (settings["mandate"], settings["board_readers"]) == ("", [])
    assert (await client.get(f"{base}/shares", headers=HEADERS)).json()["data"] == []

    # A Viewer-capped owner can read, but cannot add a comment through the real tool.
    viewer = await _created_session(client, db_uri, project_id, LEVEL_READ)
    failed, before_comment = await _call(client, viewer, "ticket_get", ticket_id=ticket["id"])
    assert not failed, before_comment
    failed, output = await _call(
        client, viewer, "ticket_comment", ticket_id=ticket["id"], text="Viewer must not write."
    )
    assert failed and "Editor" in output, output
    failed, output = await _call(client, viewer, "stages_set", stages=project["stages"]["stages"])
    assert failed and "Editor" in output, output
    failed, after_comment = await _call(client, viewer, "ticket_get", ticket_id=ticket["id"])
    assert not failed and after_comment == before_comment, after_comment

    _as(db_uri, agent, BOB)
    _share(db_uri, project_id, LEVEL_READ)
    failed, output = await _call(
        client, agent, "ticket_comment", ticket_id=ticket["id"], text="Me too."
    )
    assert not failed, output
    failed, output = await _call(
        client, agent, "mandate_propose", text="Ship it.", parse_json=False
    )
    assert not failed, output
    project["stages"]["stages"][0]["instructions"] = "Triage new work."
    failed, output = await _call(client, agent, "stages_set", stages=project["stages"]["stages"])
    assert failed and "needs a Manager or the owner to ask" in output, output
    _as(db_uri, agent, ALICE)
    failed, saved = await _call(client, agent, "stages_set", stages=project["stages"]["stages"])
    assert not failed, saved
    failed, current = await _call(client, agent, "project_get")
    assert not failed and current["stages"] == saved, current
    failed, output = await _call(client, agent, "ticket_get", ticket_id=ticket["id"])
    assert not failed, output

    # The same session created without a cap has the owner's powers.
    uncapped = await _created_session(client, db_uri, project_id, None)
    assert _cap_label(db_uri, _session_of(uncapped)[0]) is None
    _work_as_reviewer(db_uri, project_id, identity_id, _session_of(uncapped)[0])
    failed, output = await _call(client, uncapped, "ticket_update", **approve)
    assert not failed, output
    failed, output = await _call(client, uncapped, "identity_create", name="Writer")
    assert not failed, output


async def test_a_cap_the_tools_cant_read_refuses_every_call(
    client_for: Any,  # noqa: F811
    db_uri: str,
) -> None:
    client = client_for("factory")
    _with_tools(client, db_uri)
    project_id, _identity = await _project_with_identity(client, db_uri, factory_on=True)
    agent = _agent_in(db_uri, project_id)
    _damage_cap(db_uri, agent, "editor")
    for name, arguments in (
        ("ticket_list", {}),
        ("ticket_create", {"title": "Plan"}),
        ("identity_create", {"name": "Writer"}),
        ("mandate_propose", {"text": "Ship the release."}),
    ):
        failed, output = await _call(client, agent, name, **arguments)
        assert failed and "can't be read" in output, (name, output)
    listed = await client.get(f"/v1/projects/{project_id}/tickets", headers=HEADERS)
    assert listed.status_code == 200 and listed.json()["data"] == [], listed.text


def _deliveries(
    client: httpx.AsyncClient, agent: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> tuple[Any, list[dict[str, Any]], httpx.AsyncClient]:
    """Let the server deliver saved turns to the session in *agent* through its real
    dispatch, to a runner that records what it's sent: the app, that record and the
    runner's client."""
    app = client._transport.app
    forwarded: list[dict[str, Any]] = []
    runner = _stub_runner(monkeypatch, forwarded)
    monkeypatch.setattr("omnigent.server.routes.sessions._ensure_runner_relay_ready", AsyncMock())
    _session_id, token = _session_of(agent)
    monkeypatch.setattr(app.state, "tunnel_registry", {token_bound_runner_id(token): object()})
    return app, forwarded, runner


@pytest.mark.parametrize("agent_id", [IDENTITY_AGENT_ID, NATIVE_AGENT_ID], ids=["sdk", "native"])
async def test_a_sessions_cap_stays_through_every_input_and_a_restart(
    client_for: Any,  # noqa: F811
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    agent_id: str,
) -> None:
    client = client_for("factory")
    _with_tools(client, db_uri)
    project_id, _identity = await _project_with_identity(client, db_uri, factory_on=True)
    agent = await _created_session(client, db_uri, project_id, LEVEL_EDIT, agent_id=agent_id)
    session_id, _token = _session_of(agent)
    app, forwarded, runner = _deliveries(client, agent, monkeypatch)
    url = f"/v1/sessions/{session_id}"

    async def sent_on(text: str) -> None:
        """Wait until *text* reaches the runner, and for a native session show its prompt
        in the terminal, which lets the next input go."""
        await poll_until_async(lambda: text in json.dumps(forwarded), timeout_s=5)
        if agent_id == NATIVE_AGENT_ID:
            echo = {
                "item_type": "message",
                "item_data": {"role": "user", "content": [{"type": "input_text", "text": text}]},
                "response_id": f"resp_{uuid.uuid4().hex}",
            }
            echoed = await client.post(
                f"{url}/events",
                json={"type": "external_conversation_item", "data": echo},
                headers=HEADERS,
            )
            assert echoed.status_code in (200, 202), echoed.text

    async def still_capped(tools_client: httpx.AsyncClient) -> None:
        assert _cap_label(db_uri, session_id) == str(LEVEL_EDIT)
        failed, output = await _call(tools_client, agent, "identity_create", name="Writer")
        assert failed and "needs Manager access" in output, output
        failed, output = await _call(tools_client, agent, "ticket_create", title="Still works")
        assert not failed, output

    try:
        accepted = await client.post(
            f"{url}/events", json=_message("Asked from outside"), headers=HEADERS
        )
        assert accepted.status_code == 202, accepted.text
        await sent_on("Asked from outside")
        await still_capped(client)
        # Later input does not change the session's cap.
        for text, headers in (("My own turn", HEADERS), ("An agent's follow-up", agent)):
            posted = await client.post(f"{url}/events", json=_message(text), headers=headers)
            assert posted.status_code == 202, posted.text
            await sent_on(text)
            await still_capped(client)
    finally:
        await app.state.session_inputs.shutdown()
        await runner.aclose()
    # A restarted server reads the same cap.
    restarted = client_for("factory")
    _with_tools(restarted, db_uri)
    await still_capped(restarted)


async def test_clients_cant_set_or_clear_a_sessions_cap(
    client_for: Any,  # noqa: F811
    db_uri: str,
) -> None:
    client = client_for("factory")
    project_id, _identity = await _project_with_identity(client, db_uri, factory_on=True)
    capped = await _created_session(client, db_uri, project_id, LEVEL_EDIT)
    uncapped = await _created_session(client, db_uri, project_id, None)
    for headers in (capped, uncapped):
        session_id, _token = _session_of(headers)
        before = _cap_label(db_uri, session_id)
        # Neither a person nor the session's own agent can set, change or clear it.
        for caller in (HEADERS, headers):
            for value in (str(LEVEL_MANAGE), str(LEVEL_READ), ""):
                patched = await client.patch(
                    f"/v1/sessions/{session_id}",
                    json={"labels": {_TURN_LEVEL_CAP_LABEL: value}},
                    headers=caller,
                )
                assert patched.status_code == 400 and "server-internal" in patched.text
        assert _cap_label(db_uri, session_id) == before
    # Nor can a create seed it, and the server's cap isn't a field a request can send.
    seeded = await client.post(
        "/v1/sessions",
        json={"project_id": project_id, "labels": {_TURN_LEVEL_CAP_LABEL: str(LEVEL_EDIT)}},
        headers=HEADERS,
    )
    assert seeded.status_code == 400 and "server-internal" in seeded.text
    # The forwarded input caps and the closure a continuation sets are server-owned too.
    from omnigent.session_level_cap import FORWARDED_INPUT_CAP_LABEL, FORWARDED_INPUTS_CLOSED_LABEL

    session_id, _token = _session_of(capped)
    for label in (FORWARDED_INPUT_CAP_LABEL, FORWARDED_INPUTS_CLOSED_LABEL):
        patched = await client.patch(
            f"/v1/sessions/{session_id}", json={"labels": {label: "x"}}, headers=HEADERS
        )
        assert patched.status_code == 400 and "server-internal" in patched.text, label
        seeded = await client.post(
            "/v1/sessions",
            json={"project_id": project_id, "labels": {label: "x"}},
            headers=HEADERS,
        )
        assert seeded.status_code == 400 and "server-internal" in seeded.text, label
    for field in ("level_cap", "turn_level_cap"):
        created = await client.post(
            "/v1/sessions",
            json={"project_id": project_id, field: LEVEL_READ},
            headers=HEADERS,
        )
        assert created.status_code == 201, created.text
        assert _cap_label(db_uri, created.json()["id"]) is None


async def test_priority_tools_round_trip_and_order(
    client_for: Any,  # noqa: F811
    db_uri: str,
) -> None:
    """Guard MCP validation and priority retention through compact write receipts and reads."""
    client = client_for("factory")
    _with_tools(client, db_uri)
    project, _identity = await _project_with_identity(client, db_uri, factory_on=True)
    agent = _agent_in(db_uri, project)
    rows = []
    for fields in ({}, {"priority": 1}, {"priority": 4}, {"priority": 0}):
        failed, receipt = await _call(client, agent, "ticket_create", title="Queue", **fields)
        assert not failed, receipt
        failed, row = await _call(client, agent, "ticket_get", ticket_id=receipt["id"])
        assert not failed and row["priority"] == fields.get("priority", 0), row
        rows.append(row)
    ticket_id = rows[1]["id"]
    for fields, expected in (
        ({"title": "Renamed"}, 1),
        ({"priority": 2}, 2),
        ({"priority": 0}, 0),
    ):
        failed, result = await _call(client, agent, "ticket_update", ticket_id=ticket_id, **fields)
        assert not failed, result
        failed, row = await _call(client, agent, "ticket_get", ticket_id=ticket_id)
        assert not failed and row["priority"] == expected, row
    for invalid in (-1, 5):
        for tool, fields in (
            ("ticket_create", {"title": "Invalid"}),
            ("ticket_update", {"ticket_id": ticket_id}),
        ):
            failed, error = await _call(client, agent, tool, priority=invalid, **fields)
            assert failed and error.startswith("Invalid arguments"), error
    failed, error = await _call(client, agent, "ticket_list", order="priority")
    assert failed and "stage_id" in error, error
    failed, error = await _call(
        client, agent, "ticket_list", stage_id=rows[0]["stage_id"], order="priority", owner=""
    )
    assert failed, error
    failed, page = await _call(
        client, agent, "ticket_list", order="priority", stage_id=rows[0]["stage_id"], limit=2
    )
    assert not failed and [row["priority"] for row in page["data"]] == [4, 0], page
    cursor = page["next_cursor"]
    failed, page = await _call(
        client,
        agent,
        "ticket_list",
        order="priority",
        stage_id=rows[0]["stage_id"],
        limit=2,
        after=cursor,
    )
    assert not failed and [row["priority"] for row in page["data"]] == [0, 0], page
    assert page["next_cursor"] is None
    failed, error = await _call(client, agent, "ticket_list", after=cursor)
    assert failed and "cursor" in error, error


async def test_ticket_update_verification_gate_through_mcp(
    client_for: Any,  # noqa: F811
    db_uri: str,
) -> None:
    """The tool carries evidence and the ask override through the write boundary."""
    client = client_for("factory")
    _with_tools(client, db_uri)
    project_id, _identity = await _project_with_identity(client, db_uri, factory_on=True)
    response = await client.patch(
        f"/v1/projects/{project_id}/factory/settings",
        headers=HEADERS,
        json={"require_verification_to_close": True},
    )
    assert response.status_code == 200, response.text
    agent = _agent_in(db_uri, project_id)
    failed, ticket = await _call(client, agent, "ticket_create", title="Verify work")
    assert not failed, ticket
    failed, message = await _call(
        client, agent, "ticket_update", ticket_id=ticket["id"], stage_id="done"
    )
    assert failed and "verification_evidence" in message
    failed, result = await _call(
        client,
        agent,
        "ticket_update",
        ticket_id=ticket["id"],
        stage_id="done",
        verification_evidence="Tests passed",
        allow_open_asks=True,
    )
    assert not failed and result["stage_id"] == "done", result
