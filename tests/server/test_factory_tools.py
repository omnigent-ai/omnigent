"""Factory's tools for agent sessions: names, gates, levels, the actor, a turn's level cap
and identity starts."""

from __future__ import annotations

import json
import re
import uuid
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from starlette.datastructures import Headers

from omnigent.factory.identity_store import REVIEWER_SETTING, SqlAlchemyProjectIdentityStore
from omnigent.factory.notifications import TurnActor
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.factory.tools import TOOLS, FactoryTools
from omnigent.mcp_selection import FACTORY_MCP_SELECTION, FACTORY_MCP_SERVICE, MCP_SELECTION_HEADER
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_OWNER, LEVEL_READ
from omnigent.server.routes._sessions.common import _TURN_ACTOR_LABEL, _TURN_LEVEL_CAP_LABEL
from omnigent.server.schemas import SessionEventInput
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.polling import poll_until_async
from tests._helpers.statements import recorded_statements
from tests.server.integration.test_sessions_web_send_stable_id import _stub_runner
from tests.server.routes.test_factory_identity_sessions import (
    ALICE,
    HEADERS,
    IDENTITY_AGENT_ID,
    NATIVE_AGENT_ID,
    _agent_in,
    _message,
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
SHA = "0123456789abcdef0123456789abcdef01234567"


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


def _cap(db_uri: str, headers: dict[str, str], cap: str | None) -> None:
    """Cap the session's turn at *cap*, as delivering a capped turn does; ``None`` lifts it."""
    conversations = SqlAlchemyConversationStore(db_uri)
    session_id = headers[ORCHESTRATION_SOURCE_HEADER]
    if cap is None:
        conversations.delete_label(session_id, _TURN_LEVEL_CAP_LABEL)
    else:
        conversations.set_labels(session_id, {_TURN_LEVEL_CAP_LABEL: cap})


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
    # A turn's level cap changes nothing while the gate is closed.
    _cap(db_uri, agent, str(LEVEL_EDIT))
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
    assert sent == [f"/v1/mcp/{FACTORY_MCP_SERVICE}"] * 7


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


async def test_a_capped_turn_works_as_an_editor_and_never_as_the_owner(
    client_for: Any,  # noqa: F811
    db_uri: str,
) -> None:
    client = client_for("factory")
    _with_tools(client, db_uri)
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    agent = _agent_in(db_uri, project_id)
    session_id, _token = _session_of(agent)
    # The owner's session works as the project's reviewer, so uncapped it may approve.
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project_id, actor_user_id=ALICE, changes={REVIEWER_SETTING: identity_id}
    )
    SqlAlchemyConversationStore(db_uri).set_labels(
        session_id, {PROJECT_IDENTITY_LABEL_KEY: identity_id}
    )
    identities = SqlAlchemyProjectIdentityStore(db_uri)
    identities.set_active_session(project_id, identity_id, session_id)
    failed, ticket = await _call(client, agent, "ticket_create", title="Plan")
    assert not failed, ticket
    failed, project = await _call(client, agent, "project_get")
    assert not failed, project
    later_stage = project["stages"]["stages"][1]["id"]

    _cap(db_uri, agent, str(LEVEL_EDIT))
    # An Editor's work: filing, commenting on and moving tickets.
    failed, filed = await _call(client, agent, "ticket_create", title="Asked from outside")
    assert not failed, filed
    failed, output = await _call(
        client, agent, "ticket_comment", ticket_id=ticket["id"], text="On it."
    )
    assert not failed, output
    failed, moved = await _call(
        client, agent, "ticket_update", ticket_id=ticket["id"], stage_id=later_stage
    )
    assert not failed and moved["stage_id"] == later_stage, moved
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

    # A user whose own level is lower than the cap keeps their own level.
    _as(db_uri, agent, BOB)
    _share(db_uri, project_id, LEVEL_READ)
    failed, output = await _call(
        client, agent, "ticket_comment", ticket_id=ticket["id"], text="Me too."
    )
    assert failed and "Editor" in output, output
    failed, output = await _call(client, agent, "ticket_get", ticket_id=ticket["id"])
    assert not failed, output
    # Without the cap, the owner's session has its powers back.
    _as(db_uri, agent, ALICE)
    _cap(db_uri, agent, None)
    failed, output = await _call(client, agent, "ticket_update", **approve)
    assert not failed, output
    failed, output = await _call(client, agent, "identity_create", name="Writer")
    assert not failed, output


@pytest.mark.parametrize("cap", ["", "editor", "0", str(LEVEL_MANAGE), str(LEVEL_OWNER)])
async def test_a_cap_the_tools_cant_read_refuses_every_call(
    client_for: Any,  # noqa: F811
    db_uri: str,
    cap: str,
) -> None:
    client = client_for("factory")
    _with_tools(client, db_uri)
    project_id, _identity = await _project_with_identity(client, db_uri, factory_on=True)
    agent = _agent_in(db_uri, project_id)
    _cap(db_uri, agent, cap)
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


@pytest.mark.parametrize(
    ("agent_id", "next_turn"),
    [
        (IDENTITY_AGENT_ID, "saved"),
        (IDENTITY_AGENT_ID, "person"),
        (NATIVE_AGENT_ID, "person"),
        (NATIVE_AGENT_ID, "agent"),
    ],
    ids=["saved-turn-after", "person-after", "native-person-after", "native-agent-after"],
)
async def test_a_delivered_capped_turn_keeps_its_cap_until_an_uncapped_turn(
    client_for: Any,  # noqa: F811
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    agent_id: str,
    next_turn: str,
) -> None:
    client = client_for("factory")
    _with_tools(client, db_uri)
    project_id, _identity = await _project_with_identity(client, db_uri, factory_on=True)
    agent = _agent_in(db_uri, project_id, agent_id=agent_id)
    session_id, _token = _session_of(agent)
    app, forwarded, runner = _deliveries(client, agent, monkeypatch)
    conversations = SqlAlchemyConversationStore(db_uri)

    async def deliver(text: str, stable_id: str, level_cap: int | None = None) -> None:
        session = conversations.get_conversation(session_id)
        assert session is not None
        assert await app.state.deliver_factory_turn(
            session,
            text,
            actor=TurnActor(ALICE, level_cap=level_cap),
            stable_id=stable_id,
            automatic="ticket_update",
        )
        await poll_until_async(lambda: text in json.dumps(forwarded), timeout_s=5)

    try:
        # The owner's session gets a turn capped at Editor.
        await deliver("Asked from outside", "a" * 32, LEVEL_EDIT)
        assert _cap_label(db_uri, session_id) == str(LEVEL_EDIT)
        failed, output = await _call(client, agent, "identity_create", name="Writer")
        assert failed and "needs Manager access" in output, output
        failed, ticket = await _call(client, agent, "ticket_create", title="Asked from outside")
        assert not failed, ticket
        # Clients can neither set nor clear the cap.
        url = f"/v1/sessions/{session_id}"
        for value in (str(LEVEL_MANAGE), ""):
            patched = await client.patch(
                url, json={"labels": {_TURN_LEVEL_CAP_LABEL: value}}, headers=HEADERS
            )
            assert patched.status_code == 400 and "server-internal" in patched.text
        seeded = await client.post(
            "/v1/sessions",
            json={"project_id": project_id, "labels": {_TURN_LEVEL_CAP_LABEL: str(LEVEL_EDIT)}},
            headers=HEADERS,
        )
        assert seeded.status_code == 400 and "server-internal" in seeded.text
        assert _cap_label(db_uri, session_id) == str(LEVEL_EDIT)

        async def send(text: str, headers: dict[str, str], waits_behind: str) -> None:
            """Send *text* to the session as *headers*' caller, and wait until it's sent on."""
            sent = await client.post(f"{url}/events", json=_message(text), headers=headers)
            assert sent.status_code == 202, sent.text
            if agent_id == NATIVE_AGENT_ID:
                # It waits behind the earlier turn until the terminal shows that turn's prompt.
                assert text not in json.dumps(forwarded)
                echo = {
                    "item_type": "message",
                    "item_data": {
                        "role": "user",
                        "content": [{"type": "input_text", "text": waits_behind}],
                    },
                    "response_id": f"resp_{uuid.uuid4().hex}",
                }
                echoed = await client.post(
                    f"{url}/events",
                    json={"type": "external_conversation_item", "data": echo},
                    headers=HEADERS,
                )
                assert echoed.status_code in (200, 202), echoed.text
            await poll_until_async(lambda: text in json.dumps(forwarded), timeout_s=5)

        before = "Asked from outside"
        if next_turn == "agent":
            # An agent's message keeps the cap, also while it waits behind the capped turn.
            await send("An agent's follow-up", agent, before)
            assert _cap_label(db_uri, session_id) == str(LEVEL_EDIT)
            before = "An agent's follow-up"
        # The next uncapped turn runs at the owner's own level again.
        if next_turn == "saved":
            await deliver("The owner's own turn", "b" * 32)
        else:
            await send("My own turn", HEADERS, before)
        assert _cap_label(db_uri, session_id) is None
        failed, output = await _call(client, agent, "identity_create", name="Writer")
        assert not failed, output
    finally:
        await app.state.session_inputs.shutdown()
        await runner.aclose()


@pytest.mark.parametrize("fault", ["unknown-cap", "unwritable-cap"])
async def test_a_capped_turn_whose_cap_cant_be_kept_is_not_sent(
    client_for: Any,  # noqa: F811
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
) -> None:
    client = client_for("factory")
    _with_tools(client, db_uri)
    project_id, _identity = await _project_with_identity(client, db_uri, factory_on=True)
    agent = _agent_in(db_uri, project_id)
    session_id, _token = _session_of(agent)
    app, forwarded, runner = _deliveries(client, agent, monkeypatch)
    inputs = app.state.session_inputs
    session = inputs.conversations.get_conversation(session_id)
    text = "Asked from outside"
    # A cap no turn can have is refused before anything is saved.
    refused = TurnActor(ALICE, level_cap=LEVEL_MANAGE)
    assert not await app.state.deliver_factory_turn(
        session, text, actor=refused, stable_id="c" * 32, automatic="ticket_update"
    )
    assert inputs.conversations.list_pending_inputs(session_id) == []
    try:
        if fault == "unknown-cap":
            # A saved turn whose cap isn't one a turn can have, as a damaged row would be.
            event = SessionEventInput(
                type="message",
                data={"role": "user", "content": [{"type": "input_text", "text": text}]},
            )
            await inputs.enqueue(
                session_id,
                event,
                user_id=ALICE,
                headers=Headers(),
                first=False,
                automatic="ticket_update",
                level_cap=LEVEL_MANAGE,
            )
            assert await inputs.deliver_pending(app, session_id)
        else:
            # The cap can't be written where the tools read it.
            store = inputs.conversations
            set_labels = store.set_labels

            def without_the_cap(conversation_id: str, updates: dict[str, str], **kwargs: Any):
                if _TURN_LEVEL_CAP_LABEL in updates:
                    raise RuntimeError("the database went away")
                return set_labels(conversation_id, updates, **kwargs)

            monkeypatch.setattr(store, "set_labels", without_the_cap)
            capped = TurnActor(ALICE, level_cap=LEVEL_EDIT)
            assert await app.state.deliver_factory_turn(
                session, text, actor=capped, stable_id="d" * 32, automatic="ticket_update"
            )
        await poll_until_async(lambda: not inputs._drains, timeout_s=5)
    finally:
        await inputs.shutdown()
        await runner.aclose()
    # The turn never reached the runner, and nothing is left to send it later.
    assert text not in json.dumps(forwarded)
    assert _cap_label(db_uri, session_id) is None
    assert inputs.conversations.list_pending_inputs(session_id) == []
