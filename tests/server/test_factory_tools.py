"""Factory's tools for agent sessions: names, gates, levels, the actor and identity starts."""

from __future__ import annotations

import json
import re
import uuid
from typing import Any

import httpx
import pytest

from omnigent.factory.identity_store import SqlAlchemyProjectIdentityStore
from omnigent.factory.tools import TOOLS, FactoryTools
from omnigent.mcp_selection import FACTORY_MCP_SELECTION, FACTORY_MCP_SERVICE, MCP_SELECTION_HEADER
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_OWNER, LEVEL_READ
from omnigent.server.routes._sessions.common import _TURN_ACTOR_LABEL
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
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
    client: httpx.AsyncClient, headers: dict[str, str], method: str, params: Any = None
) -> httpx.Response:
    session_id, token = _session_of(headers)
    return await client.post(
        f"/v1/mcp/{FACTORY_MCP_SERVICE}",
        headers={
            **HEADERS,
            "X-Omnigent-Session-Id": session_id,
            RUNNER_TUNNEL_TOKEN_HEADER: token,
        },
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
    )


async def _call(
    client: httpx.AsyncClient, headers: dict[str, str], tool: str, /, **arguments: Any
) -> tuple[bool, Any]:
    """Call *tool* from the session in *headers*: whether it failed, and its output."""
    response = await _rpc(client, headers, "tools/call", {"name": tool, "arguments": arguments})
    assert response.status_code == 200, response.text
    assert "result" in response.json(), response.text
    result = response.json()["result"]
    text = result["content"][0]["text"]
    if result.get("isError"):
        return True, text
    return False, json.loads(text)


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
        called = await _rpc(client, agent, "tools/call", {"name": "ticket_list", "arguments": {}})
    assert contents.status_code == 200, contents.text
    assert FACTORY_MCP_SELECTION not in json.loads(contents.headers[MCP_SELECTION_HEADER])
    assert listed.status_code == called.status_code == 403
    assert not any(table in statement for statement in statements for table in FACTORY_TABLES)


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
    assert [tool["name"] for tool in listed.json()["result"]["tools"]] == [
        "mandate_propose",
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
    assert sent == [f"/v1/mcp/{FACTORY_MCP_SERVICE}"] * 5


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
        "ticket_comment": {"ticket_id": ticket["id"], "text": "Noted."},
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
    # A Manager's agent edits only identities agents made, and only the project's owner
    # starts identities' sessions.
    failed, output = await _call(
        client, agent, "identity_update", identity_id=identity_id, instructions="Review."
    )
    assert failed and "person created" in output, output
    failed, output = await _call(client, agent, "identity_session", identity_id=identity_id)
    assert failed and "owner" in output, output


@pytest.mark.parametrize(
    "placement", ["local", "other-replica", "unkeyed-replica", "late-host-move", "actor-changed"]
)
async def test_the_identity_start_tool_works_like_its_route(
    client_for: Any,  # noqa: F811
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    placement: str,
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

    target_host = None
    if placement == "local":
        failed, started = await _call(client, agent, "identity_session", identity_id=identity_id)
    else:
        from omnigent.cli_auth import OMNIGENT_SLICE_KEY_HEADER
        from omnigent.runner.proxy_mcp_manager import ProxyMcpManager
        from omnigent.spec.types import AgentSpec, MCPServerConfig
        from tests.server.routes.test_factory_identity_sessions import _online_host

        target = client_for("factory")
        _with_tools(target, db_uri)
        if placement == "actor-changed":
            _share(db_uri, project_id, LEVEL_MANAGE)
        source_host = _online_host(client._transport.app, monkeypatch)
        target_host = _online_host(target._transport.app, monkeypatch)
        SqlAlchemyConversationStore(db_uri).set_host_id(
            session_id, source_host, workspace="/work/source"
        )
        SqlAlchemyProjectIdentityStore(db_uri).update_identity(
            project_id,
            identity_id,
            actor_user_id=ALICE,
            session_overrides={"host_id": target_host, "workspace": "/work/reviewer"},
        )
        from omnigent.host.frames import HostLaunchRunnerFrame, decode_host_frame
        from omnigent.server.routes import _host_launch

        launches = []
        answer_host = target._transport.app.state.host_registry.send_text

        def answer(connection, payload):
            frame = decode_host_frame(payload)
            if isinstance(frame, HostLaunchRunnerFrame):
                launches.append(frame)
            return answer_host(connection, payload)

        monkeypatch.setattr(target._transport.app.state.host_registry, "send_text", answer)
        if placement == "late-host-move":
            from omnigent.errors import WrongReplicaError

            def moved(**kwargs):
                raise WrongReplicaError("host moved after validation", host_id=target_host)

            monkeypatch.setattr(_host_launch, "resolve_host_launch", moved)
        attempts = []

        async def route(request: httpx.Request) -> httpx.Response:
            key = request.headers.get(OMNIGENT_SLICE_KEY_HEADER)
            target_key = None if placement == "unkeyed-replica" else target_host
            destination = target if key == target_key else client
            assert request.headers["X-Omnigent-Session-Id"] == session_id
            assert request.headers[RUNNER_TUNNEL_TOKEN_HEADER] == _token
            assert request.headers["X-Forwarded-Email"] == ALICE
            if placement == "actor-changed" and destination is target:
                _as(db_uri, agent, BOB)
            response = await destination._transport.handle_async_request(request)
            await response.aread()
            attempts.append((key, response.status_code, json.loads(request.content)))
            if response.status_code == 400:
                assert response.json()["error"]["code"] == "wrong_replica"
                assert (
                    SqlAlchemyProjectIdentityStore(db_uri)
                    .get_identity(project_id, identity_id)
                    .active_session_id
                    is None
                )
            return response

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(route),
            base_url="http://test",
            headers={
                **HEADERS,
                RUNNER_TUNNEL_TOKEN_HEADER: _token,
                OMNIGENT_SLICE_KEY_HEADER: source_host,
            },
        ) as proxy_client:
            manager = ProxyMcpManager(session_id, proxy_client)
            spec = AgentSpec(
                spec_version=1,
                name="source-agent",
                mcp_servers=[MCPServerConfig(name=FACTORY_MCP_SERVICE, transport="registry")],
            )
            started = json.loads(
                await manager.call_tool(
                    spec, f"{FACTORY_MCP_SERVICE}__identity_session", {"identity_id": identity_id}
                )
            )
        failed = "error" in started
        assert [(key, status) for key, status, _body in attempts] == (
            [(source_host, 400), (target_host, 400), (None, 200)]
            if placement == "unkeyed-replica"
            else [(source_host, 400), (target_host, 200)]
        )
        assert all(body == attempts[0][2] for _key, _status, body in attempts)
        if placement == "actor-changed":
            assert failed and "owner" in started["error"], started
            assert (
                SqlAlchemyProjectIdentityStore(db_uri)
                .get_identity(project_id, identity_id)
                .active_session_id
                is None
            )
            assert not launches
            return
        if placement == "late-host-move":
            assert failed and "was created" in started["error"], started
            identity = SqlAlchemyProjectIdentityStore(db_uri).get_identity(project_id, identity_id)
            assert identity is not None and identity.active_session_id is not None
            session = SqlAlchemyConversationStore(db_uri).get_conversation(
                identity.active_session_id
            )
            assert session is not None and session.runner_id is None
            assert not launches
            return
        assert len(launches) == 1
    assert not failed and started["created"] is True, started
    failed, again = await _call(client, agent, "identity_session", identity_id=identity_id)
    assert not failed and again == {**started, "created": False}, again
    conversations = SqlAlchemyConversationStore(db_uri)
    session = conversations.get_conversation(started["session_id"])
    assert session is not None and session.workspace == "/work/reviewer"
    assert session.host_id == target_host
    identity = SqlAlchemyProjectIdentityStore(db_uri).get_identity(project_id, identity_id)
    assert identity is not None and identity.active_session_id == started["session_id"]

    # Only the session's own runner reaches the tools; a bare token reaches nothing.
    bare = await client.post(
        f"/v1/mcp/{FACTORY_MCP_SERVICE}",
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
    for reference in (IDENTITY_AGENT_ID, None):
        failed, output = await _call(
            client, agent, "identity_update", identity_id=role["id"], agent_id=reference
        )
        assert failed and "owner, in person" in output, output
    failed, output = await _call(
        client, agent, "identity_create", name="Chosen", agent_id=IDENTITY_AGENT_ID
    )
    assert failed and "owner, in person" in output, output
