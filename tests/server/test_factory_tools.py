"""Guard Factory tools, actor authority, level caps and live-router role starts."""

from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from omnigent.factory.helper_limit import MAX_CONCURRENT_HELPERS_SETTING
from omnigent.factory.identity_store import (
    LEAD_IDENTITY_UUID,
    REVIEWER_SETTING,
    ROUTER_SETTING,
    SqlAlchemyProjectIdentityStore,
)
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.factory.tools import TOOLS, FactoryTools
from omnigent.mcp_selection import FACTORY_MCP_SELECTION, FACTORY_MCP_SERVICE, MCP_SELECTION_HEADER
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
    FACTORY_STARTED_BY_LABEL_KEY,
    PROJECT_IDENTITY_LABEL_KEY,
    PROJECT_IDENTITY_PENDING_LABEL_KEY,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.polling import poll_until_async
from tests._helpers.statements import recorded_statements
from tests.server.helpers import session_create_request
from tests.server.integration.test_sessions_web_send_stable_id import _stub_runner
from tests.server.routes.test_factory_identity_sessions import (
    ALICE,
    HEADERS,
    IDENTITY_AGENT_ID,
    NATIVE_AGENT_ID,
    _agent_in,
    _message,
    _project_with_identity,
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
OWNER_IN_PERSON = ("delete", "retire", "restore", "router", "reviewer")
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
    for tool in TOOLS:
        if tool.name.startswith("identity_") and tool.name != "identity_session":
            text = tool.description + json.dumps(tool.arguments.model_json_schema())
            assert "project-specific instructions" in text.lower(), tool.name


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
            ("artifact_list", {}),
            ("artifact_save", {"filename": "a.md", "content": "a"}),
            ("file_view", {"file_id": "0" * 32}),
            ("file_comments", {"action": "list", "file_id": "0" * 32}),
        ):
            called = await _rpc(
                client, agent, "tools/call", {"name": name, "arguments": arguments}
            )
            assert called.status_code == (403 if features else 404), (name, called.text)
    assert contents.status_code == 200, contents.text
    assert any(route.path == "/v1/factory/mcp" for route in client._transport.app.routes) == bool(
        features
    )
    assert FACTORY_MCP_SELECTION not in json.loads(contents.headers[MCP_SELECTION_HEADER])
    assert listed.status_code == (403 if features else 404)
    assert not any(table in statement for statement in statements for table in FACTORY_TABLES)
    assert not any(re.search(r"\b(files|comments)\b", statement) for statement in statements)


async def test_tools_call_the_board_in_process_as_the_session(
    client_for: Any,  # noqa: F811
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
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
        "kpis_get",
        "kpi_values_get",
        "spend_attribution_get",
        "kpis_set",
        "mandate_propose",
        "project_telemetry",
        "memory_read",
        "memory_write",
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
    assert not failed and isinstance(moved["completed_at"], int), moved
    finished_at = moved["completed_at"]
    failed, page = await _call(client, agent, "ticket_list", completed_since=finished_at)
    assert not failed and [(row["id"], row["completed_at"]) for row in page["data"]] == [
        (ticket["id"], finished_at)
    ], page
    assert sent == ["/v1/factory/mcp"] * 8


async def test_each_tool_takes_the_level_its_service_requires(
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
    allowed = {
        LEVEL_READ: set(reads),
        LEVEL_EDIT: set(reads) | set(writes) | set(edits),
        LEVEL_MANAGE: set(reads) | set(writes) | set(edits) | {"identity_create"},
    }
    _as(db_uri, agent, BOB)
    for level, may in allowed.items():
        _share(db_uri, project_id, level)
        calls = {**reads, **writes, **edits, "identity_create": create_identity}
        for name, arguments in calls.items():
            failed, output = await _call(client, agent, name, **arguments)
            assert failed == (name not in may), (level, name, output)
    failed, events = await _call(client, agent, "ticket_events", ticket_id=ticket["id"])
    assert not failed, events
    linked = {event["payload"].get("url") for event in events["data"] if event["kind"] == "output"}
    assert linked == {"https://github.com/example/repo/pull/7"}
    # A Manager's agent edits only identities agents made, and only the project's owner
    # starts identities' sessions.
    failed, output = await _call(
        client, agent, "identity_update", identity_id=identity_id, instructions="Review."
    )
    assert failed and "person created" in output, output
    failed, output = await _call(client, agent, "identity_session", identity_id=identity_id)
    assert failed and "owner" in output, output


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
    # doesn't stop his turns from working on the owner's board at his level.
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
    # With the owner back on, revoking Bob's grant refuses his turns.
    monkeypatch.setattr(factory, "_enabled_for", lambda user_id: user_id != BOB)
    project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE)
    assert project is not None
    SqlProjectShareProvider(db_uri).revoke(project, BOB, actor=ALICE)
    failed, output = await _call(client, agent, "ticket_list")
    assert failed and "not found" in output.lower(), output


@pytest.mark.parametrize("author_level", [LEVEL_EDIT, LEVEL_MANAGE], ids=["editor", "manager"])
@pytest.mark.parametrize("wake", [False, True], ids=["start", "wake"])
@pytest.mark.parametrize("form", ["inprocess", "http", "configured-router"])
async def test_the_live_router_starts_and_wakes_roles_for_the_turn_author(
    client_for: Any,  # noqa: F811
    db_uri: str,
    author_level: int,
    wake: bool,
    form: str,
) -> None:
    client = client_for("factory")
    _with_tools(client, db_uri)
    _use_role_form(client, form)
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
    if wake:
        existing = await _start(client, project_id, identity_id)
        assert existing.status_code == 200, existing.text
    _as(db_uri, agent, BOB)

    failed, started = await _call(client, agent, "identity_session", identity_id=identity_id)

    assert not failed, started
    assert started["created"] is not wake
    session = conversations.get_conversation(started["session_id"])
    assert session is not None and session.workspace == "/work/reviewer"
    assert session.agent_id == IDENTITY_AGENT_ID
    assert SqlAlchemyPermissionStore(db_uri).get_permission_level(ALICE, session.id) == LEVEL_OWNER
    if wake:
        assert started["session_id"] == existing.json()["session_id"]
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


@pytest.mark.parametrize(
    "failure",
    [
        None,
        "stop-unconfirmed",
        "stop-unknown",
        "starting",
        "waiting-for-person",
        "live-index-prompt",
        "stale-prompt-state",
        "stale-index-prompt",
        "provider-retry",
        "manager",
        "manager-revoked-waiting",
        "manager-revoked-after-stop",
        "factory-off-waiting",
        "owner-flag-off-waiting",
        "project-off-waiting",
        "factory-off-after-stop",
        "role-lost-in-fork",
        "role-binding-lost",
        "account-rotated-waiting",
        "manager-account-rotated-waiting",
        "archive",
        "cancelled",
    ],
    ids=[
        "success",
        "unconfirmed-stop",
        "unknown-stop",
        "starting-input",
        "waiting-for-person",
        "live-index-prompt",
        "stale-prompt-state",
        "stale-index-prompt",
        "provider-retry",
        "manager-request-principal",
        "manager-revoked-waiting",
        "manager-revoked-after-stop",
        "factory-off-waiting",
        "owner-flag-off-waiting",
        "project-off-waiting",
        "factory-off-after-stop",
        "role-lost-in-fork",
        "role-binding-lost",
        "account-rotated-waiting",
        "manager-account-rotated-waiting",
        "archive-failure",
        "cancelled-waiting-for-claim",
    ],
)
async def test_the_lead_restart_tool_stops_forks_and_archives_last(
    client_for: Any,  # noqa: F811
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    failure: str | None,
) -> None:
    from omnigent.entities import NewConversationItem
    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.factory.identity_sessions import _identity_lifecycle_lock
    from omnigent.runtime import pending_elicitations
    from omnigent.server.routes._sessions.common import _session_status_cache
    from omnigent.server.routes._sessions.orchestration import _mark_dispatch_in_flight
    from omnigent.server.routes.sessions import routes_events
    from tests.server.integration._session_continuation import (
        _RUNNER_ID,
        bind_to_host,
        install_live_runner,
        message_texts,
    )

    client = client_for("factory")
    _with_tools(client, db_uri)
    app = client._transport.app
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    lead = _agent_in(db_uri, project_id)
    lead_session_id, _token = _session_of(lead)
    conversations = SqlAlchemyConversationStore(db_uri)
    identities = app.state.factory.identities
    conversations.set_labels(lead_session_id, {PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID})
    assert identities.set_active_session(
        project_id, LEAD_IDENTITY_UUID, lead_session_id, expected=None
    )
    refused, output = await _call(
        client,
        _agent_in(db_uri, project_id),
        "identity_session",
        identity_id=identity_id,
        restart=True,
        session_id="0" * 32,
    )
    assert refused and "current Lead" in output, output
    refused, output = await _call(
        client,
        lead,
        "identity_session",
        identity_id="orchestrator",
        restart=True,
        session_id="0" * 32,
    )
    assert refused and "cannot restart itself" in output, output

    failed, started = await _call(client, lead, "identity_session", identity_id=identity_id)
    assert not failed and started["created"] is True, started
    source_id = started["session_id"]
    if failure and failure.startswith("manager"):
        _share(db_uri, project_id, LEVEL_MANAGE)
        # The runner owns its Lead session, but not the project or target session.
        SqlAlchemyPermissionStore(db_uri).grant(BOB, lead_session_id, LEVEL_OWNER)
        _as(db_uri, lead, BOB)
        lead["X-Forwarded-Email"] = BOB
        refused_stop = await client.post(
            f"/v1/sessions/{source_id}/events",
            headers={"X-Forwarded-Email": BOB},
            json={"type": "stop_session", "data": {}},
        )
        assert refused_stop.status_code == 403, refused_stop.text
    bind_to_host(conversations, source_id, "/work/reviewer", "feature/review")
    conversations.replace_runner_id(source_id, _RUNNER_ID)
    monkeypatch.setitem(_session_status_cache, source_id, "running")
    conversations.set_labels(source_id, {"restart-test": "kept"})
    conversations.append(
        source_id,
        [
            NewConversationItem.model_validate(
                {**_message("Continue this review."), "response_id": "resp_review"}
            )
        ],
    )
    before = {
        session.id
        for session in conversations.list_conversations(limit=100, include_archived=True).data
    }

    async with install_live_runner(app, monkeypatch) as runner:
        runner.posts.clear()
        owns_host_runner = AsyncMock(return_value=True)
        stop_host_runner = AsyncMock(return_value=True)
        monkeypatch.setattr(routes_events, "_owns_host_runner", owns_host_runner)
        monkeypatch.setattr(routes_events, "_stop_host_runner_intentionally", stop_host_runner)
        monkeypatch.setattr(routes_events, "_raise_if_runner_on_another_replica", AsyncMock())
        if failure == "stop-unconfirmed":
            monkeypatch.setattr(
                app.state,
                "role_session_stop",
                AsyncMock(
                    side_effect=OmnigentError(
                        "The teammate stop was not confirmed; no replacement was created",
                        code=ErrorCode.RUNNER_UNAVAILABLE,
                    )
                ),
            )
        elif failure == "stop-unknown":
            monkeypatch.setattr(
                app.state,
                "role_session_stop",
                AsyncMock(
                    side_effect=OmnigentError(
                        "The teammate stop outcome is unknown; no replacement was created",
                        code=ErrorCode.RUNNER_UNAVAILABLE,
                    )
                ),
            )
        elif failure == "archive":
            update = SqlAlchemyConversationStore.update_conversation

            def fail_source_archive(self: Any, session_id: str, **changes: Any) -> Any:
                if session_id == source_id and changes.get("archived") is True:
                    raise RuntimeError("archive unavailable")
                return update(self, session_id, **changes)

            monkeypatch.setattr(
                SqlAlchemyConversationStore, "update_conversation", fail_source_archive
            )
        elif failure == "role-lost-in-fork":
            fork_conversation = SqlAlchemyConversationStore.fork_conversation

            def lose_role(self: Any, *args: Any, **kwargs: Any) -> Any:
                fork = fork_conversation(self, *args, **kwargs)
                self.delete_label(fork.id, PROJECT_IDENTITY_LABEL_KEY)
                return self.get_conversation(fork.id)

            monkeypatch.setattr(SqlAlchemyConversationStore, "fork_conversation", lose_role)
        elif failure == "role-binding-lost":
            finish_start = app.state.factory.finish_identity_session_start

            def lose_binding(session_id: str) -> None:
                finish_start(session_id)
                assert identities.set_active_session(
                    project_id, identity_id, source_id, expected=session_id
                )

            monkeypatch.setattr(app.state.factory, "finish_identity_session_start", lose_binding)

        if failure and failure.endswith("-waiting"):
            if "account-rotated" in failure:
                import sqlalchemy as sa

                from omnigent.db.account_authority import bind_account_authority
                from omnigent.db.db_models import SqlUser
                from omnigent.db.utils import get_or_create_engine
                from omnigent.server.auth import UnifiedAuthProvider

                actor_id = BOB if failure.startswith("manager") else ALICE
                permissions = app.state.permission_store
                permissions.ensure_user(actor_id)
                engine = get_or_create_engine(db_uri)
                with engine.begin() as connection:
                    connection.execute(
                        sa.update(SqlUser)
                        .where(SqlUser.id == actor_id)
                        .values(account_generation="before-restart")
                    )
                get_user_id = UnifiedAuthProvider.get_user_id

                def captured_account(self: Any, request: Any) -> str | None:
                    user_id = get_user_id(self, request)
                    if user_id == actor_id:
                        bind_account_authority(actor_id, "before-restart")
                    return user_id

                monkeypatch.setattr(UnifiedAuthProvider, "get_user_id", captured_account)
            lifecycle = _identity_lifecycle_lock(project_id, identity_id)
            await lifecycle.acquire()
            acquire = lifecycle.acquire
            waiting = asyncio.Event()

            async def queued_acquire() -> None:
                waiting.set()
                await acquire()

            monkeypatch.setattr(lifecycle, "acquire", queued_acquire)
            restart_task = asyncio.create_task(
                _call(
                    client,
                    lead,
                    "identity_session",
                    identity_id=identity_id,
                    restart=True,
                    session_id=source_id,
                )
            )
            try:
                await asyncio.wait_for(waiting.wait(), timeout=5)
                if failure == "manager-revoked-waiting":
                    app.state.factory.revoke_project(
                        app.state.factory.project(project_id), BOB, actor=ALICE
                    )
                elif failure == "factory-off-waiting":
                    monkeypatch.setattr(app.state.factory, "_may_be_enabled", lambda: False)
                elif failure == "owner-flag-off-waiting":
                    monkeypatch.setattr(app.state.factory, "_enabled_for", lambda _owner: False)
                elif failure == "project-off-waiting":
                    SqlAlchemyFactorySettingsStore(db_uri).update(
                        project_id, actor_user_id=ALICE, changes={"enabled": False}
                    )
                else:
                    with engine.begin() as connection:
                        connection.execute(
                            sa.update(SqlUser)
                            .where(SqlUser.id == actor_id)
                            .values(account_generation="after-restart")
                        )
            finally:
                lifecycle.release()
            failed, result = await restart_task
        elif failure == "cancelled":
            lifecycle = _identity_lifecycle_lock(project_id, identity_id)
            await lifecycle.acquire()
            restart_task = asyncio.create_task(
                _call(
                    client,
                    lead,
                    "identity_session",
                    identity_id=identity_id,
                    restart=True,
                    session_id=source_id,
                )
            )
            await asyncio.sleep(0.1)
            assert not restart_task.done()
            restart_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await restart_task
            lifecycle.release()

            def replacement_settled() -> bool:
                current = identities.get_identity(project_id, identity_id)
                old = conversations.get_conversation(source_id)
                return bool(
                    current is not None
                    and current.active_session_id not in {None, source_id}
                    and old is not None
                    and old.archived
                )

            await poll_until_async(replacement_settled, timeout_s=10, interval_s=0.01)
            failed, result = False, None
        elif failure is None:
            stop = app.state.role_session_stop
            stop_entered = asyncio.Event()
            continue_stop = asyncio.Event()

            async def blocking_stop(request: Any, session_id: str, user_id: str) -> None:
                stop_entered.set()
                await continue_stop.wait()
                await stop(request, session_id, user_id)

            monkeypatch.setattr(app.state, "role_session_stop", blocking_stop)
            restart_task = asyncio.create_task(
                _call(
                    client,
                    lead,
                    "identity_session",
                    identity_id=identity_id,
                    restart=True,
                    session_id=source_id,
                )
            )
            await asyncio.wait_for(stop_entered.wait(), timeout=5)
            start_task = asyncio.create_task(
                _call(client, lead, "identity_session", identity_id=identity_id)
            )
            await asyncio.sleep(0.1)
            assert not start_task.done()
            continue_stop.set()
            failed, result = await restart_task
            stale_start_failed, stale_start = await start_task
            assert not stale_start_failed, stale_start
            assert stale_start == {
                "object": "project.identity.session",
                "identity_id": identity_id,
                "session_id": result["session_id"],
                "created": False,
            }
        else:
            if failure in {"manager-revoked-after-stop", "factory-off-after-stop"}:
                stop = app.state.role_session_stop

                async def revoke_after_stop(request: Any, session_id: str, user_id: str) -> None:
                    await stop(request, session_id, user_id)
                    if failure == "manager-revoked-after-stop":
                        app.state.factory.revoke_project(
                            app.state.factory.project(project_id), BOB, actor=ALICE
                        )
                    else:
                        monkeypatch.setattr(app.state.factory, "_may_be_enabled", lambda: False)

                monkeypatch.setattr(app.state, "role_session_stop", revoke_after_stop)
            if failure in {
                "waiting-for-person",
                "live-index-prompt",
                "stale-prompt-state",
                "stale-index-prompt",
            }:
                runner_is_fresh = failure in {"waiting-for-person", "live-index-prompt"}
                conversations.touch_runner_liveness(
                    [_RUNNER_ID], int(time.time()) if runner_is_fresh else 1
                )
            if failure in {"waiting-for-person", "stale-prompt-state"}:
                conversations.set_pending_elicitation_count(source_id, 1)
            indexed_prompt_id = None
            if failure in {"live-index-prompt", "stale-index-prompt"}:
                monkeypatch.setattr(pending_elicitations, "_notify_count_hook", lambda *_: None)
                indexed_prompt_id = f"restart-{source_id}"
                pending_elicitations.record_publish(
                    source_id,
                    {
                        "type": "response.elicitation_request",
                        "elicitation_id": indexed_prompt_id,
                        "params": {},
                    },
                )
            elif failure == "provider-retry":
                conversations.set_blocked_on(source_id, "Retrying (attempt 2): provider busy")
            try:
                if failure == "starting":
                    with _mark_dispatch_in_flight(source_id):
                        failed, result = await _call(
                            client,
                            lead,
                            "identity_session",
                            identity_id=identity_id,
                            restart=True,
                            session_id=source_id,
                        )
                else:
                    failed, result = await _call(
                        client,
                        lead,
                        "identity_session",
                        identity_id=identity_id,
                        restart=True,
                        session_id=source_id,
                    )
            finally:
                if indexed_prompt_id is not None:
                    pending_elicitations.resolve(source_id, indexed_prompt_id)

    active = identities.get_identity(project_id, identity_id)
    assert active is not None
    source = conversations.get_conversation(source_id)
    assert source is not None
    if failure in {
        "stop-unconfirmed",
        "stop-unknown",
        "starting",
        "waiting-for-person",
        "live-index-prompt",
        "manager-revoked-waiting",
        "manager-revoked-after-stop",
        "factory-off-waiting",
        "owner-flag-off-waiting",
        "project-off-waiting",
        "factory-off-after-stop",
        "role-lost-in-fork",
        "role-binding-lost",
        "account-rotated-waiting",
        "manager-account-rotated-waiting",
    }:
        assert failed, result
        if failure == "starting":
            assert "stop the current turn" in result.lower(), result
        elif failure in {"waiting-for-person", "live-index-prompt"}:
            assert "waiting for a person's response" in result.lower(), result
        elif failure and failure.startswith("manager-revoked"):
            assert "initiating actor's project access changed" in result, result
        elif failure and "account-rotated" in failure:
            assert "account authority has been revoked" in result, result
        elif failure == "role-lost-in-fork":
            assert "lost its identity" in result, result
        elif failure == "role-binding-lost":
            assert "Role continuation is no longer active" in result, result
        elif failure and "-off-" in failure:
            assert "Factory is no longer enabled" in result, result
        else:
            assert "no replacement was created" in result.lower(), result
        assert active.active_session_id == source_id
        assert source.archived is False
        assert {
            session.id
            for session in conversations.list_conversations(limit=100, include_archived=True).data
        } == before
        stopped = [
            body
            for path, body in runner.posts
            if path == f"/v1/sessions/{source_id}/events" and body["type"] == "stop_session"
        ]
        assert len(stopped) == int(
            failure
            in {
                "manager-revoked-after-stop",
                "factory-off-after-stop",
                "role-lost-in-fork",
                "role-binding-lost",
            }
        )
        if failure != "role-binding-lost":
            assert not [body for path, body in runner.posts if path == "/v1/sessions"]
        assert PROJECT_IDENTITY_PENDING_LABEL_KEY not in source.labels
        return

    if failure == "cancelled":
        replacement_id = active.active_session_id
        assert replacement_id is not None and replacement_id != source_id
        assert source.archived
        assert (
            len(
                {
                    session.id
                    for session in conversations.list_conversations(
                        limit=100, include_archived=True
                    ).data
                }
                - before
            )
            == 1
        )
        retried, retry_output = await _call(
            client,
            lead,
            "identity_session",
            identity_id=identity_id,
            restart=True,
            session_id=source_id,
        )
        assert retried and "current session ID" in retry_output, retry_output
        return

    assert not failed, result
    replacement_id = result["session_id"]
    assert result == {
        "object": "project.identity.session",
        "identity_id": identity_id,
        "session_id": replacement_id,
        "restarted": True,
        "replaced_session_id": source_id,
        "old_session_archived": failure != "archive",
    }
    replacement = conversations.get_conversation(replacement_id)
    assert replacement is not None
    permissions = SqlAlchemyPermissionStore(db_uri)
    assert permissions.get_permission_level(ALICE, replacement_id) == LEVEL_OWNER
    assert permissions.get_permission_level(BOB, replacement_id) != LEVEL_OWNER
    assert active.active_session_id == replacement_id
    assert (replacement.host_id, replacement.workspace, replacement.git_branch) == (
        source.host_id,
        source.workspace,
        source.git_branch,
    )
    assert replacement.labels["restart-test"] == "kept"
    assert message_texts(conversations, replacement_id) == ["Continue this review."]
    assert message_texts(conversations, source_id)[0] == "Continue this review."
    assert source.archived is (failure != "archive")
    assert source.runner_id is None
    assert replacement.runner_id == _RUNNER_ID
    assert runner.superseded == [(source_id, replacement_id, "role_restart")]
    assert PROJECT_IDENTITY_PENDING_LABEL_KEY not in source.labels
    stop_index = next(
        index
        for index, (path, body) in enumerate(runner.posts)
        if path == f"/v1/sessions/{source_id}/events" and body["type"] == "stop_session"
    )
    start_index = next(
        index for index, (path, _body) in enumerate(runner.posts) if path == "/v1/sessions"
    )
    assert stop_index < start_index
    stop_host_runner.assert_awaited_once()
    sessions_after = {
        session.id
        for session in conversations.list_conversations(limit=100, include_archived=True).data
    }
    retried, retry_output = await _call(
        client,
        lead,
        "identity_session",
        identity_id=identity_id,
        restart=True,
        session_id=source_id,
    )
    assert retried and "current session ID" in retry_output, retry_output
    assert {
        session.id
        for session in conversations.list_conversations(limit=100, include_archived=True).data
    } == sessions_after


async def test_the_restart_tool_explicitly_refuses_split_planes(
    client_for: Any,  # noqa: F811
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = client_for("factory")
    project_id, identity_id = await _project_with_identity(owner, db_uri, factory_on=True)
    project_plane = client_for("factory", plane="project")
    assert not hasattr(project_plane._transport.app.state, "role_session_replace")
    _with_tools(owner, db_uri)
    monkeypatch.delattr(owner._transport.app.state, "role_session_replace")
    lead = _agent_in(db_uri, project_id)

    failed, output = await _call(
        owner,
        lead,
        "identity_session",
        identity_id=identity_id,
        restart=True,
        session_id="0" * 32,
    )

    assert failed and "project and session planes run separately" in output, output


async def test_the_restart_tool_uses_the_effective_lead(
    client_for: Any,  # noqa: F811
    db_uri: str,
) -> None:
    client = client_for("factory")
    _with_tools(client, db_uri)
    project_id, target_id = await _project_with_identity(client, db_uri, factory_on=True)
    identities = SqlAlchemyProjectIdentityStore(db_uri)
    effective_lead = identities.create_identity(
        project_id,
        actor_user_id=ALICE,
        name="Coordinator",
        agent_id=IDENTITY_AGENT_ID,
    )
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project_id, actor_user_id=ALICE, changes={ROUTER_SETTING: effective_lead.id}
    )
    conversations = SqlAlchemyConversationStore(db_uri)
    lead = _agent_in(db_uri, project_id)
    lead_id, _token = _session_of(lead)
    conversations.set_labels(lead_id, {PROJECT_IDENTITY_LABEL_KEY: effective_lead.id})
    assert identities.set_active_session(project_id, effective_lead.id, lead_id, expected=None)
    canonical = _agent_in(db_uri, project_id)
    canonical_id, _token = _session_of(canonical)
    conversations.set_labels(canonical_id, {PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID})
    assert identities.set_active_session(
        project_id, LEAD_IDENTITY_UUID, canonical_id, expected=None
    )

    failed, output = await _call(
        client,
        lead,
        "identity_session",
        identity_id=target_id,
        restart=True,
        session_id="0" * 32,
    )
    assert failed and "no live session" in output, output
    failed, output = await _call(
        client,
        canonical,
        "identity_session",
        identity_id=target_id,
        restart=True,
        session_id="0" * 32,
    )
    assert failed and "current Lead" in output, output
    failed, output = await _call(
        client,
        lead,
        "identity_session",
        identity_id=effective_lead.id,
        restart=True,
        session_id="0" * 32,
    )
    assert failed and "cannot restart itself" in output, output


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
    assert role["agent_id"] is None
    store = SqlAlchemyProjectIdentityStore(db_uri)
    store.update_identity(
        project_id, role["id"], actor_user_id=ALICE, session_overrides={"permission_mode": "plan"}
    )
    failed, page = await _call(client, agent, "identity_list")
    assert not failed, page
    owned = next(item for item in page["data"] if item["id"] == role["id"])
    assert owned["session_overrides"] == {"permission_mode": "plan"}
    assert "agent_id" in owned and owned["owner_set"] == ["permission_mode"]
    _share(db_uri, project_id, LEVEL_MANAGE)
    _as(db_uri, agent, BOB)
    failed, page = await _call(client, agent, "identity_list")
    assert not failed, page
    viewed = next(item for item in page["data"] if item["id"] == role["id"])
    assert viewed["session_overrides"] == {} and "agent_id" not in viewed
    assert viewed["owner_set"] == ["permission_mode"]
    failed, edited = await _call(
        client, agent, "identity_update", identity_id=role["id"], session_overrides={"model": "m1"}
    )
    assert not failed, edited
    assert edited["session_overrides"] == {"model": "m1"} and "agent_id" not in edited
    stored = store.get_identity(project_id, role["id"])
    assert stored is not None
    assert stored.session_overrides == {"model": "m1", "permission_mode": "plan"}
    failed, created = await _call(client, agent, "identity_create", name="Hidden")
    assert not failed and "agent_id" not in created, created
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
    failed, after_comment = await _call(client, viewer, "ticket_get", ticket_id=ticket["id"])
    assert not failed and after_comment == before_comment, after_comment

    # A user whose own level is lower than the cap keeps their own level.
    _as(db_uri, agent, BOB)
    _share(db_uri, project_id, LEVEL_READ)
    failed, output = await _call(
        client, agent, "ticket_comment", ticket_id=ticket["id"], text="Me too."
    )
    assert failed and "Editor" in output, output
    failed, output = await _call(client, agent, "mandate_propose", text="Ship it.")
    assert failed and "need more access" in output, output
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
