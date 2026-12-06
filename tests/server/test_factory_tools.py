"""Factory's tools for agent sessions: names, gates, levels, the actor and identity starts."""

from __future__ import annotations

import json
import re
import uuid
from typing import Any

import httpx
import pytest

from omnigent.factory.identity_store import SqlAlchemyProjectIdentityStore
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
from omnigent.server.routes._sessions.common import _TURN_ACTOR_LABEL
from omnigent.spec.types import AgentSpec, MCPServerConfig
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.statements import recorded_statements
from tests.server.routes.test_factory_identity_sessions import (
    ALICE,
    HEADERS,
    IDENTITY_AGENT_ID,
    _agent_in,
    _project_with_identity,
    client_for,  # noqa: F401
)
from tests.server.routes.test_factory_routes import BOB, _share
from tests.server.test_factory_lifecycle import FACTORY_TABLES

pytestmark = pytest.mark.asyncio

#: How a native harness names a Factory tool.
NATIVE_PREFIX = f"mcp__omnigent__{FACTORY_MCP_SERVICE}__"
#: The owner-in-person identity actions no tool may offer.
OWNER_IN_PERSON = ("delete", "retire", "restore", "router", "reviewer")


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
async def test_gated_off_sessions_are_offered_no_tools_and_run_no_factory_query(
    client_for: Any,  # noqa: F811
    db_uri: str,
    features: str,
    factory_on: bool,
) -> None:
    client = client_for(features)
    _with_tools(client, db_uri)
    project_id, _identity = await _project_with_identity(client, db_uri, factory_on=factory_on)
    agent = _agent_in(db_uri, project_id)
    session_id, _token = _session_of(agent)
    with recorded_statements(db_uri) as statements:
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
    # The real gateway and runner must agree on namespaces; separate reviews can miss duplicates.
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
    assert sent == ["/v1/factory/mcp"] * 7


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
    # Target refusals must not bypass runner auth; ordinary discovery misses this early return.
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
