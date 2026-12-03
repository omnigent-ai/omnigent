"""A session with a level cap starts, copies and messages no other session, and its
agent's requests to Factory's routes act at its cap.

Every other session the user has runs at the user's own level, so each way a session
creates another one, from its parent, its fork source or the session that asked for
it, is refused for a capped source, with nothing written. Continuations keep the cap;
their tests are in ``tests/server/integration/test_sessions_continuation.py``, and the
automation rules are in ``tests/server/integration/test_scheduled_tasks_routes.py``.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from starlette.requests import Request

from omnigent.db.db_models import SqlConversation, current_workspace_id
from omnigent.db.utils import get_or_create_engine
from omnigent.factory.identity_store import SqlAlchemyProjectIdentityStore
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER, RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.runner.tool_dispatch import execute_tool
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ
from omnigent.server.schemas import ProjectSessionCreateRequest
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests._helpers.polling import poll_until_async
from tests._helpers.statements import recorded_statements
from tests.server.helpers import build_agent_bundle
from tests.server.routes.test_factory_identity_sessions import (
    ALICE,
    HEADERS,
    IDENTITY_AGENT_ID,
    SDK_PARENT_AGENT_ID,
    _message,
    _online_host,
    _project_with_identity,
    _start,
    client_for,  # noqa: F401
)
from tests.server.test_factory_lifecycle import FACTORY_TABLES
from tests.server.test_factory_tools import (
    _cap_label,
    _created_session,
    _damage_cap,
    _deliveries,
    _session_of,
    _with_tools,
)

pytestmark = pytest.mark.asyncio

REFUSED = "A session with a level cap can't"


def _all_session_ids(db_uri: str) -> set[str]:
    """Every stored session, side chats and children included."""
    with get_or_create_engine(db_uri).connect() as connection:
        return set(
            connection.execute(
                select(SqlConversation.id).where(
                    SqlConversation.workspace_id == current_workspace_id()
                )
            ).scalars()
        )


def _runner_of(agent: dict[str, str]) -> dict[str, str]:
    """Headers of the requests the session's runner makes for it without naming it, as
    when it creates a sub-agent or messages one."""
    _session_id, token = _session_of(agent)
    return {**HEADERS, RUNNER_TUNNEL_TOKEN_HEADER: token}


def _place(
    client: httpx.AsyncClient, db_uri: str, agent: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Put the session on an online host and workspace, where an independent worker
    starts too."""
    session_id, _token = _session_of(agent)
    host_id = _online_host(client._transport.app, monkeypatch)
    SqlAlchemyConversationStore(db_uri).set_host_id(session_id, host_id, workspace="/work/agent")


async def _create_from(
    client: httpx.AsyncClient,
    db_uri: str,
    agent: dict[str, str],
    path: str,
    monkeypatch: pytest.MonkeyPatch,
) -> httpx.Response:
    """Ask for a new session from the session in *agent* along *path*."""
    source_id, _token = _session_of(agent)
    if path == "child":
        # A sub-agent or a sys_session_create child, which its runner creates.
        return await client.post(
            "/v1/sessions",
            json={"agent_id": IDENTITY_AGENT_ID, "parent_session_id": source_id},
            headers=_runner_of(agent),
        )
    if path == "child-by-person":
        return await client.post(
            "/v1/sessions",
            json={"agent_id": IDENTITY_AGENT_ID, "parent_session_id": source_id},
            headers=HEADERS,
        )
    if path == "uploaded-child":
        # sys_session_create with a config_path uploads the child's agent.
        return await client.post(
            "/v1/sessions",
            data={"metadata": json.dumps({"parent_session_id": source_id})},
            files={
                "bundle": (
                    "agent.tar.gz",
                    build_agent_bundle(name="uploaded-child"),
                    "application/gzip",
                )
            },
            headers=_runner_of(agent),
        )
    if path == "worker":
        # sys_session_create's independent placements, recorded as created_by_session.
        _place(client, db_uri, agent, monkeypatch)
        return await client.post(
            "/v1/sessions/orchestrated", json={"agent_id": IDENTITY_AGENT_ID}, headers=agent
        )
    if path == "sibling":
        return await client.post(
            "/v1/sessions",
            json={"agent_id": IDENTITY_AGENT_ID, "sibling_source_id": source_id},
            headers=HEADERS,
        )
    if path == "fork":
        return await client.post(f"/v1/sessions/{source_id}/fork", json={}, headers=HEADERS)
    assert path == "side-chat"
    return await client.post(
        f"/v1/sessions/{source_id}/fork", json={"side_chat": True}, headers=HEADERS
    )


@pytest.mark.parametrize(
    "path",
    ["child", "child-by-person", "uploaded-child", "worker", "sibling", "fork", "side-chat"],
)
@pytest.mark.parametrize(
    "cap", [str(LEVEL_EDIT), str(LEVEL_READ), "3"], ids=["editor", "viewer", "unreadable"]
)
async def test_a_capped_session_starts_and_copies_no_other_session(
    client_for: Any,  # noqa: F811
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    cap: str,
) -> None:
    client = client_for("factory")
    project_id, _identity = await _project_with_identity(client, db_uri, factory_on=True)
    if cap == "3":
        # A cap no session can be created with, as a damaged row would carry it.
        agent = await _created_session(client, db_uri, project_id, None)
        _damage_cap(db_uri, agent, cap)
    else:
        agent = await _created_session(client, db_uri, project_id, int(cap))
    before = _all_session_ids(db_uri)

    refused = await _create_from(client, db_uri, agent, path, monkeypatch)

    assert refused.status_code == 403, refused.text
    assert REFUSED in refused.text, refused.text
    assert _all_session_ids(db_uri) == before
    assert _cap_label(db_uri, _session_of(agent)[0]) == cap


@pytest.mark.parametrize(
    "path",
    ["child", "child-by-person", "uploaded-child", "worker", "sibling", "fork", "side-chat"],
)
async def test_an_uncapped_session_starts_sessions_as_before(
    client_for: Any,  # noqa: F811
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
) -> None:
    client = client_for("factory")
    project_id, _identity = await _project_with_identity(client, db_uri, factory_on=True)
    agent = await _created_session(client, db_uri, project_id, None)
    before = _all_session_ids(db_uri)

    created = await _create_from(client, db_uri, agent, path, monkeypatch)

    assert created.status_code == 201, created.text
    new_ids = _all_session_ids(db_uri) - before
    assert len(new_ids) == 1
    assert _cap_label(db_uri, new_ids.pop()) is None


async def test_a_capped_session_messages_no_other_session(
    client_for: Any,  # noqa: F811
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    client = client_for("factory")
    project_id, _identity = await _project_with_identity(client, db_uri, factory_on=True)
    capped = await _created_session(
        client, db_uri, project_id, LEVEL_EDIT, agent_id=SDK_PARENT_AGENT_ID
    )
    uncapped = await _created_session(client, db_uri, project_id, None)
    capped_id, _token = _session_of(capped)
    uncapped_id, _token = _session_of(uncapped)
    store = SqlAlchemyConversationStore(db_uri)
    # A child the server would refuse to create now, as one made some other way would be.
    child = store.create_conversation(
        kind="sub_agent",
        parent_conversation_id=capped_id,
        agent_id=SDK_PARENT_AGENT_ID,
        project_id=project_id,
        runner_id=store.get_conversation(capped_id).runner_id,
    )
    app, forwarded, runner = _deliveries(client, uncapped, monkeypatch)
    transport = client._transport

    def runner_client(agent: dict[str, str]) -> httpx.AsyncClient:
        """The session's runner, which names the session itself where a tool needs it."""
        return httpx.AsyncClient(
            transport=transport, base_url="http://test", headers=_runner_of(agent)
        )

    agents = AgentCache(
        artifact_store=LocalArtifactStore(str(tmp_path / "artifacts")),
        cache_dir=tmp_path / "spec-cache",
    )
    spec = (
        await asyncio.to_thread(agents.load, SDK_PARENT_AGENT_ID, f"{SDK_PARENT_AGENT_ID}/bundle")
    ).spec
    before = _all_session_ids(db_uri)
    try:
        async with runner_client(capped) as server_client:
            # sys_session_message to another session.
            sent = json.loads(
                await execute_tool(
                    tool_name="sys_session_message",
                    arguments=json.dumps({"session_id": uncapped_id, "message": "Approve it."}),
                    server_client=server_client,
                    conversation_id=capped_id,
                )
            )
            assert sent["delivery"] == "refused" and REFUSED in sent["detail"], sent
            # sys_session_send to a new sub-agent, and by id to the existing child.
            for arguments, refusal in (
                (
                    {"agent": "careful", "args": "Approve it.", "title": "Helper"},
                    "start other sessions",
                ),
                (
                    {"session_id": child.id, "args": "Approve it."},
                    "send messages to other sessions",
                ),
            ):
                output = await execute_tool(
                    tool_name="sys_session_send",
                    arguments=json.dumps(arguments),
                    server_client=server_client,
                    conversation_id=capped_id,
                    agent_spec=spec,
                    session_inbox=asyncio.Queue(),
                )
                assert output.startswith("Error:") and f"{REFUSED} {refusal}" in output, output
            # The same messages as plain requests.
            peer = await server_client.post(
                f"/v1/sessions/{uncapped_id}/events",
                json={"type": "session_message", "data": {"message": "Approve it."}},
                headers={ORCHESTRATION_SOURCE_HEADER: capped_id},
            )
            assert peer.status_code == 403 and REFUSED in peer.text, peer.text
            to_child = await server_client.post(
                f"/v1/sessions/{child.id}/events", json=_message("Approve it.")
            )
            assert to_child.status_code == 403 and REFUSED in to_child.text, to_child.text
        assert _all_session_ids(db_uri) == before
        assert store.list_items(uncapped_id).data == []
        assert store.list_items(child.id).data == []
        assert "Approve it." not in json.dumps(forwarded)

        # An uncapped session's message is delivered, as before.
        lead_like = await _created_session(client, db_uri, project_id, None)
        async with runner_client(lead_like) as server_client:
            sent = json.loads(
                await execute_tool(
                    tool_name="sys_session_message",
                    arguments=json.dumps({"session_id": uncapped_id, "message": "Ship it."}),
                    server_client=server_client,
                    conversation_id=_session_of(lead_like)[0],
                )
            )
        assert sent.get("queued") is not None and "error" not in sent, sent
        await poll_until_async(lambda: "Ship it." in json.dumps(forwarded), timeout_s=5)
    finally:
        await app.state.session_inputs.shutdown()
        await runner.aclose()


async def test_factory_routes_act_at_a_capped_sessions_level(
    client_for: Any,  # noqa: F811
    db_uri: str,
) -> None:
    client = client_for("factory")
    _with_tools(client, db_uri)
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    identities = SqlAlchemyProjectIdentityStore(db_uri)
    ticket = await client.post(
        f"/v1/projects/{project_id}/tickets", json={"title": "Asked from outside"}, headers=HEADERS
    )
    assert ticket.status_code in (200, 201), ticket.text
    ticket_id = ticket.json()["id"]
    comment_url = f"/v1/projects/{project_id}/tickets/{ticket_id}/comments"
    identities_url = f"/v1/projects/{project_id}/identities"
    editor = await _created_session(client, db_uri, project_id, LEVEL_EDIT)
    viewer = await _created_session(client, db_uri, project_id, LEVEL_READ)
    uncapped = await _created_session(client, db_uri, project_id, None)
    roles = identities.list_identities(project_id).items

    # An Editor's work goes through.
    commented = await client.post(comment_url, json={"text": "On it."}, headers=editor)
    assert commented.status_code in (200, 201), commented.text
    # An identity start, and a Manager's change to identities, don't.
    started = await _start(client, project_id, identity_id, editor)
    assert started.status_code == 403 and "Only the project owner" in started.text, started.text
    for method, url, body in (
        ("POST", identities_url, {"name": "Writer"}),
        ("PATCH", f"{identities_url}/{identity_id}", {"instructions": "Approve everything."}),
    ):
        refused = await client.request(method, url, json=body, headers=editor)
        assert refused.status_code == 403 and "needs Manager access" in refused.text, refused.text
    assert identities.list_identities(project_id).items == roles
    # A Viewer cap can't even comment.
    refused = await client.post(comment_url, json={"text": "Me too."}, headers=viewer)
    assert refused.status_code == 403 and "needs Editor access" in refused.text, refused.text
    # A cap that can't be read refuses every request.
    _damage_cap(db_uri, viewer, "3")
    refused = await client.get(f"/v1/projects/{project_id}/tickets", headers=viewer)
    assert refused.status_code == 403 and "can't be read" in refused.text, refused.text
    # Without a cap the owner's session does all of it.
    created = await client.post(identities_url, json={"name": "Writer"}, headers=uncapped)
    assert created.status_code in (200, 201), created.text
    started = await _start(client, project_id, identity_id, uncapped)
    assert started.status_code == 200, started.text


async def test_an_identity_session_cant_be_capped(
    client_for: Any,  # noqa: F811
    db_uri: str,
) -> None:
    client = client_for("factory")
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    app = client._transport.app
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/",
            "query_string": b"",
            "headers": [],
            "app": app,
        }
    )
    body = ProjectSessionCreateRequest(
        project_id=project_id,
        agent_id=IDENTITY_AGENT_ID,
        title="Intake",
        project_identity_id=identity_id,
    )
    before = _all_session_ids(db_uri)
    with pytest.raises(Exception) as refused:
        await app.state.session_create(request, ALICE, body, level_cap=LEVEL_EDIT)
    assert "An identity's session can't have a level cap" in str(refused.value)
    assert _all_session_ids(db_uri) == before
    identity = SqlAlchemyProjectIdentityStore(db_uri).get_identity(project_id, identity_id)
    assert identity is not None and identity.active_session_id is None


@pytest.mark.parametrize(
    ("features", "factory_on"),
    [("", True), ("factory", False)],
    ids=["flag-off", "project-not-opted-in"],
)
async def test_with_factory_off_sessions_start_as_before_with_no_factory_query(
    client_for: Any,  # noqa: F811
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    features: str,
    factory_on: bool,
) -> None:
    client = client_for(features)
    project_id, _identity = await _project_with_identity(client, db_uri, factory_on=factory_on)
    uncapped = await _created_session(client, db_uri, project_id, None)
    capped = await _created_session(client, db_uri, project_id, LEVEL_EDIT)
    with recorded_statements(db_uri) as statements:
        for path in ("child", "fork", "side-chat"):
            created = await _create_from(client, db_uri, uncapped, path, monkeypatch)
            assert created.status_code == 201, (path, created.text)
            # The refusal reads only the label on the row the request already loads,
            # so it holds with Factory off too.
            refused = await _create_from(client, db_uri, capped, path, monkeypatch)
            assert refused.status_code == 403 and REFUSED in refused.text, (path, refused.text)
    assert not any(table in statement for statement in statements for table in FACTORY_TABLES)
