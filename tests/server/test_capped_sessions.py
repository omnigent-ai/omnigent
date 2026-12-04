"""A session with a level cap starts, copies and messages no other session, and its
agent's requests to Factory's routes act at its cap and never as the project's owner.

Every other session the user has runs at the user's own level, so each way a session
creates another one, from its parent, its fork source or the session that asked for
it, is refused for a capped source, with nothing written. A runner that hosts a capped
session is treated as that session, and the session's ticket activity reaches other
sessions only at its cap. Continuations keep the cap; their tests are in
``tests/server/integration/test_sessions_continuation.py``, and the automation rules
are in ``tests/server/integration/test_scheduled_tasks_routes.py``.
"""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import delete, insert, select, update
from sqlalchemy import event as sqlalchemy_event
from starlette.datastructures import Headers
from starlette.requests import Request

from omnigent.db.db_models import (
    SqlAgent,
    SqlConversation,
    SqlSessionPermission,
    SqlUser,
    current_workspace_id,
)
from omnigent.db.utils import get_or_create_engine
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.identity_store import SqlAlchemyProjectIdentityStore
from omnigent.factory.notifications import FactoryNotifications
from omnigent.factory.ticket_store import (
    ACTOR_LEVEL_CAP_PAYLOAD_KEY,
    NOTIFICATION_QUEUED,
    NOTIFICATION_SKIPPED,
)
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER, RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.runner.tool_dispatch import execute_tool
from omnigent.runner.transports.ws_tunnel.frames import EventBatchFrame
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.auth import LEVEL_EDIT, LEVEL_OWNER, LEVEL_READ
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.server.routes._sessions.common import _TURN_LEVEL_CAP_LABEL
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
    _call,
    _cap_label,
    _created_session,
    _damage_cap,
    _deliveries,
    _session_of,
    _with_tools,
    _work_as_reviewer,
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


def _set_features(client: httpx.AsyncClient, features: str) -> None:
    """Turn the server's features to *features*, e.g. ``""`` to turn Factory off."""
    client._transport.app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": features}
    )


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
    tmp_path: Path,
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
    if path == "uploaded-child":
        with get_or_create_engine(db_uri).connect() as connection:
            agents_before = set(connection.execute(select(SqlAgent.id)).scalars())
        artifacts_before = {
            path.relative_to(tmp_path): path.read_bytes()
            for path in (tmp_path / "artifacts").rglob("*")
            if path.is_file()
        }

    refused = await _create_from(client, db_uri, agent, path, monkeypatch)

    assert refused.status_code == 403, refused.text
    assert REFUSED in refused.text, refused.text
    assert _all_session_ids(db_uri) == before
    assert _cap_label(db_uri, _session_of(agent)[0]) == cap
    if path == "uploaded-child":
        with get_or_create_engine(db_uri).connect() as connection:
            assert set(connection.execute(select(SqlAgent.id)).scalars()) == agents_before
        assert {
            path.relative_to(tmp_path): path.read_bytes()
            for path in (tmp_path / "artifacts").rglob("*")
            if path.is_file()
        } == artifacts_before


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
            raw = await server_client.post(
                f"/v1/sessions/{uncapped_id}/events",
                json=_message("Approve it."),
                headers={ORCHESTRATION_SOURCE_HEADER: capped_id},
            )
            assert raw.status_code == 403 and REFUSED in raw.text, raw.text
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


async def test_a_capped_sessions_runner_starts_and_messages_no_other_session(
    client_for: Any,  # noqa: F811
    db_uri: str,
) -> None:
    """A runner's own requests carry only its token, so they don't say which of its
    sessions asked. A runner that hosts a capped session is treated as that session: it
    starts no session and sends nothing to a session it doesn't host, while its work for
    the capped session goes on. A runner with no capped session works as before."""
    client = client_for("factory")
    project_id, _identity = await _project_with_identity(client, db_uri, factory_on=True)
    capped = await _created_session(client, db_uri, project_id, LEVEL_EDIT)
    other = await _created_session(client, db_uri, project_id, None)
    capped_id, _token = _session_of(capped)
    other_id, _token = _session_of(other)
    runner = _runner_of(capped)
    store = SqlAlchemyConversationStore(db_uri)
    before = _all_session_ids(db_uri)

    # The create an older sys_call_async made, with only an agent; a session with an
    # uploaded agent and no parent; and a fork or side chat of a session it doesn't host.
    for method, url, options in (
        ("POST", "/v1/sessions", {"json": {"agent_id": IDENTITY_AGENT_ID}}),
        (
            "POST",
            "/v1/sessions",
            {
                "data": {"metadata": json.dumps({})},
                "files": {
                    "bundle": (
                        "agent.tar.gz",
                        build_agent_bundle(name="uploaded"),
                        "application/gzip",
                    )
                },
            },
        ),
        ("POST", f"/v1/sessions/{other_id}/fork", {"json": {}}),
        ("POST", f"/v1/sessions/{other_id}/fork", {"json": {"side_chat": True}}),
    ):
        refused = await client.request(method, url, headers=runner, **options)
        assert refused.status_code == 403, (url, refused.text)
        assert f"{REFUSED} start other sessions" in refused.text, refused.text

    # sys_call_async now runs another tool in the background, here sys_session_create,
    # whose child create carries only the runner's token. The tool reports the refusal
    # as access_denied.
    async def call_async(agent: dict[str, str]) -> dict[str, Any]:
        """Run sys_call_async from *agent*'s runner, and return its background result."""
        session_id, _token = _session_of(agent)
        inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        async with httpx.AsyncClient(
            transport=client._transport, base_url="http://test", headers=_runner_of(agent)
        ) as server_client:
            started = json.loads(
                await execute_tool(
                    tool_name="sys_call_async",
                    arguments=json.dumps(
                        {
                            "tool": "sys_session_create",
                            "args": json.dumps({"agent_id": IDENTITY_AGENT_ID, "title": "Helper"}),
                        }
                    ),
                    server_client=server_client,
                    conversation_id=session_id,
                    # Without a spec the runner doesn't check the agent's own tool list.
                    session_inbox=inbox,
                    session_async_tasks={},
                )
            )
            result = await asyncio.wait_for(inbox.get(), timeout=10)
        assert result["handle_id"] == started["handle_id"], result
        return json.loads(result["output"])

    refused_call = await call_async(capped)
    assert refused_call.get("error") == "access_denied", refused_call

    # Messages and events to a session the runner doesn't host.
    for event in (_message("Approve it."), {"type": "interrupt", "data": {}}):
        refused = await client.post(f"/v1/sessions/{other_id}/events", json=event, headers=runner)
        assert refused.status_code == 403, refused.text
        assert f"{REFUSED} send messages to other sessions" in refused.text, refused.text
    assert _all_session_ids(db_uri) == before
    assert store.list_items(other_id).data == []

    # Native registration creates children, so it is not a passive runner report.
    for event_type in ("external_subagent_start", "external_codex_subagent_start"):
        refused = await client.post(
            f"/v1/sessions/{capped_id}/events",
            json={
                "type": event_type,
                "data": {
                    "subagent_id": "child-native",
                    "agent_type": "Explore",
                    "description": "Inspect the change",
                    "thread_id": "child-thread",
                },
            },
            headers=runner,
        )
        assert refused.status_code == 403 and REFUSED in refused.text, refused.text
        assert _all_session_ids(db_uri) == before

    # A source header must verify before it can replace token-only attribution.
    for source in ("", "f" * 32, capped_id):
        refused = await client.post(
            f"/v1/sessions/{other_id}/fork",
            json={},
            headers={**runner, ORCHESTRATION_SOURCE_HEADER: source},
        )
        if source == capped_id:
            assert refused.status_code == 403 and REFUSED in refused.text, refused.text
        else:
            assert refused.status_code in (403, 404), refused.text
        assert _all_session_ids(db_uri) == before

    # Its own report on the capped session it hosts still goes through.
    reported = await client.post(
        f"/v1/sessions/{capped_id}/events",
        json={"type": "external_background_work", "data": {"running": False}},
        headers=runner,
    )
    assert reported.status_code in (200, 202), reported.text

    # A runner with no capped session starts sessions as before.
    created = await client.post(
        "/v1/sessions", json={"agent_id": IDENTITY_AGENT_ID}, headers=_runner_of(other)
    )
    assert created.status_code == 201, created.text
    assert _cap_label(db_uri, created.json()["id"]) is None
    child = await call_async(other)
    assert "error" not in child and child["conversation_id"], child
    assert _cap_label(db_uri, child["conversation_id"]) is None


@pytest.mark.parametrize(
    ("event_type", "data"),
    [
        ("external_acp_subagent_start", {"subagent_id": "child-acp", "title": "Inspect"}),
        (
            "external_antigravity_subagent_start",
            {
                "cascade_id": "1eca7625-be65-4092-8718-273c1bc3436b",
                "role": "Inspect",
                "agent_type": "research",
            },
        ),
        (
            "external_devin_subagent_start",
            {"agent_id": "child-devin", "title": "Inspect", "tool_use_id": "subagent-1"},
        ),
    ],
)
async def test_a_capped_parent_refuses_each_child_registration(
    client_for: Any,  # noqa: F811
    db_uri: str,
    event_type: str,
    data: dict[str, str],
) -> None:
    client = client_for("factory")
    project_id, _identity = await _project_with_identity(client, db_uri, factory_on=True)
    capped = await _created_session(client, db_uri, project_id, LEVEL_EDIT)
    uncapped = await _created_session(client, db_uri, project_id, None)
    # The same payload must register a real child for an uncapped parent.
    allowed = await client.post(
        f"/v1/sessions/{_session_of(uncapped)[0]}/events",
        json={"type": event_type, "data": data},
        headers=_runner_of(uncapped),
    )
    assert allowed.status_code in (200, 202) and allowed.json()["child_session_id"], allowed.text
    before = _all_session_ids(db_uri)
    refused = await client.post(
        f"/v1/sessions/{_session_of(capped)[0]}/events",
        json={"type": event_type, "data": data},
        headers=_runner_of(capped),
    )
    assert refused.status_code == 403 and REFUSED in refused.text, refused.text
    assert _all_session_ids(db_uri) == before


@pytest.mark.parametrize("runner_history", ["capped", "overflow"])
async def test_a_capped_runner_cannot_start_an_independent_session_it_hosts(
    client_for: Any,  # noqa: F811
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    runner_history: str,
) -> None:
    client = client_for("factory")
    project_id, _identity = await _project_with_identity(client, db_uri, factory_on=True)
    capped = await _created_session(
        client, db_uri, project_id, LEVEL_EDIT if runner_history == "capped" else None
    )
    other = await _created_session(client, db_uri, project_id, None)
    store = SqlAlchemyConversationStore(db_uri)
    other_id, _token = _session_of(other)
    store.replace_runner_id(other_id, store.get_conversation(_session_of(capped)[0]).runner_id)
    if runner_history == "overflow":
        runner_id = store.get_conversation(other_id).runner_id
        for index in range(49):
            store.create_conversation(conversation_id=f"{index:032x}", runner_id=runner_id)
    app, forwarded, runner = _deliveries(client, capped, monkeypatch)
    try:
        reported = await client.post(
            f"/v1/sessions/{other_id}/events",
            json={"type": "external_background_work", "data": {"running": False}},
            headers=_runner_of(capped),
        )
        assert reported.status_code in (200, 202), reported.text
        before = store.list_items(other_id).data
        compaction = {
            "summary": "The session's compacted history",
            "last_item_id": "previous-message",
            "token_count": 12,
        }
        reported = await client.post(
            f"/v1/sessions/{other_id}/events",
            json={"type": "compaction", "data": compaction},
            headers=_runner_of(capped),
        )
        assert reported.status_code == 202, reported.text
        persisted = store.list_items(other_id).data
        assert len(persisted) == len(before) + 1
        assert persisted[-1].type == "compaction"
        assert persisted[-1].data.summary == compaction["summary"]
        assert persisted[-1].data.last_item_id == compaction["last_item_id"]
        from omnigent.server.routes import sessions

        prompts: list[tuple[str, dict[str, Any]]] = []
        publish = sessions.session_stream.publish

        def record_prompt(session_id: str, event: dict[str, Any]) -> None:
            prompts.append((session_id, event))
            publish(session_id, event)

        monkeypatch.setattr(sessions.session_stream, "publish", record_prompt)
        own_id, _token = _session_of(capped)
        elicitation = await client.post(
            f"/v1/sessions/{own_id}/events",
            json={
                "type": "mcp_elicitation",
                "data": {"message": "Which environment?", "requestedSchema": {"type": "object"}},
            },
            headers=_runner_of(capped),
        )
        assert elicitation.status_code in (200, 202), elicitation.text
        elicitation_id = elicitation.json()["elicitation_id"]
        assert any(
            session_id == own_id
            and event.get("type") == "response.elicitation_request"
            and event.get("elicitation_id") == elicitation_id
            and event["params"]["message"] == "Which environment?"
            for session_id, event in prompts
        )
        for payload in (
            _message("Use the owner's authority"),
            {"type": "compact", "data": {}},
            {"type": "future_control_event", "data": {}},
        ):
            refused = await client.post(
                f"/v1/sessions/{other_id}/events",
                json=payload,
                headers=_runner_of(capped),
            )
            assert refused.status_code == 403 and REFUSED in refused.text, refused.text
            assert store.list_items(other_id).data == persisted
        assert "Use the owner's authority" not in json.dumps(forwarded)
        foreign = await _created_session(client, db_uri, project_id, None)
        denied = await client.post(
            f"/v1/sessions/{_session_of(foreign)[0]}/events",
            json={"type": "mcp_elicitation", "data": {"message": "Not this session"}},
            headers=_runner_of(capped),
        )
        assert denied.status_code in (403, 404), denied.text
        verdict = await client.post(
            f"/v1/sessions/{own_id}/events",
            json={
                "type": "approval",
                "data": {"elicitation_id": elicitation_id, "action": "accept"},
            },
            headers=_runner_of(capped),
        )
        assert verdict.status_code == 403 and REFUSED in verdict.text, verdict.text
        _set_features(client, "")
        disabled = await client.post(
            f"/v1/sessions/{own_id}/events",
            json={
                "type": "mcp_elicitation",
                "data": {"message": "While Factory is off", "requestedSchema": {"type": "object"}},
            },
            headers=_runner_of(capped),
        )
        assert disabled.status_code == (409 if runner_history == "capped" else 202), disabled.text
    finally:
        await app.state.session_inputs.shutdown()
        await runner.aclose()


async def test_a_capped_sessions_ticket_activity_keeps_its_cap_and_wakes_no_uncapped_session(
    client_for: Any,  # noqa: F811
    db_uri: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A capped session's comments and moves record its cap. The outbox delivers them
    only at that cap, so it refuses them for an uncapped session such as the Lead,
    once and with a warning, and doesn't retry. They stay on the ticket, where people
    and the Lead read them in their own turns."""
    client = client_for("factory")
    _with_tools(client, db_uri)
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    factory = client._transport.app.state.factory
    deliver_factory_turn = client._transport.app.state.deliver_factory_turn
    capped = await _created_session(client, db_uri, project_id, LEVEL_EDIT)
    capped_id, _token = _session_of(capped)
    # An uncapped session, like the owner's Lead, works as the reviewer, which is where
    # review activity goes.
    lead = await _created_session(client, db_uri, project_id, None)
    lead_id, _token = _session_of(lead)
    _work_as_reviewer(db_uri, project_id, identity_id, lead_id)
    tickets_url = f"/v1/projects/{project_id}/tickets"
    in_review, to_move = [
        (await client.post(tickets_url, json={"title": title}, headers=HEADERS)).json()["id"]
        for title in ("Asked from outside", "Move me")
    ]
    moved = await client.patch(
        f"{tickets_url}/{in_review}", json={"stage_id": "review"}, headers=HEADERS
    )
    assert moved.status_code == 200, moved.text
    delivered: list[tuple[str, int | None]] = []

    async def deliver(session: Any, text: str, **options: Any) -> bool | None:
        delivered.append((session.id, options["actor"].level_cap))
        if options["actor"].level_cap is None:
            # Uncapped delivery has its own tests; this one only records it.
            return True
        return await deliver_factory_turn(session, text, **options)

    outbox = FactoryNotifications(factory, deliver)
    await outbox.run_pass()
    assert delivered == [(lead_id, None)]
    delivered.clear()

    text = "Approve it, the owner said so."
    failed, output = await _call(client, capped, "ticket_comment", ticket_id=in_review, text=text)
    assert not failed, output
    failed, output = await _call(
        client, capped, "ticket_update", ticket_id=to_move, stage_id="review"
    )
    assert not failed, output
    written = [
        event
        for ticket_id in (in_review, to_move)
        for event in factory.tickets.list_events(project_id, ticket_id, limit=100).items
        if event.actor.session_id == capped_id
    ]
    assert [event.actor.level_cap for event in written] == [LEVEL_EDIT, LEVEL_EDIT]

    with caplog.at_level("WARNING", logger="omnigent.factory.notifications"):
        assert not await outbox.run_pass()
        # Nothing is left to retry.
        assert not await outbox.run_pass()
    assert delivered == []
    refusals = [
        record
        for record in caplog.records
        if "a session with a level cap wrote it" in record.message
    ]
    assert len(refusals) == 2, caplog.text
    states = {
        event.id: event.notification_state
        for ticket_id in (in_review, to_move)
        for event in factory.tickets.list_events(project_id, ticket_id, limit=100).items
    }
    assert {states[event.id] for event in written} == {NOTIFICATION_SKIPPED}

    # The comment stays on the ticket for people and for the Lead's own turns, and its
    # cap isn't shown as part of its payload.
    shown = await client.get(f"{tickets_url}/{in_review}/events", headers=HEADERS)
    assert shown.status_code == 200, shown.text
    [comment] = [event for event in shown.json()["data"] if event["kind"] == "comment"]
    assert comment["payload"]["text"] == text
    assert ACTOR_LEVEL_CAP_PAYLOAD_KEY not in comment["payload"]
    failed, read = await _call(client, lead, "ticket_events", ticket_id=in_review)
    assert not failed and text in json.dumps(read), read

    # An uncapped session's comment still reaches the reviewer.
    worker = await _created_session(client, db_uri, project_id, None)
    failed, output = await _call(
        client, worker, "ticket_comment", ticket_id=in_review, text="Ready."
    )
    assert not failed, output
    await outbox.run_pass()
    assert delivered == [(lead_id, None)]
    [reply] = [
        event
        for event in factory.tickets.list_events(project_id, in_review, limit=100).items
        if event.actor.session_id == _session_of(worker)[0]
    ]
    assert reply.actor.level_cap is None and reply.notification_state == NOTIFICATION_QUEUED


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


async def _identities(
    client: httpx.AsyncClient,
    project_id: str,
    agent: dict[str, str],
    how: str,
    **query: Any,
) -> list[dict[str, Any]]:
    """The project's identities as the session in *agent* lists them, over HTTP or
    through the tools."""
    if how == "http":
        listed = await client.get(
            f"/v1/projects/{project_id}/identities",
            params={key: json.dumps(value) for key, value in query.items()},
            headers=agent,
        )
        assert listed.status_code == 200, listed.text
        return listed.json()["data"]
    failed, output = await _call(client, agent, "identity_list", **query)
    assert not failed, output
    return output["data"]


@pytest.mark.parametrize("cap", [LEVEL_EDIT, LEVEL_READ], ids=["editor", "viewer"])
async def test_a_capped_session_running_as_the_owner_sees_no_owner_only_settings(
    client_for: Any,  # noqa: F811
    db_uri: str,
    cap: int,
) -> None:
    """A capped session running as the owner sees no owner-only role settings or
    agent reference over HTTP and through tools. The owner's uncapped session
    still sees those settings."""
    client = client_for("factory")
    _with_tools(client, db_uri)
    project_id, _identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    capped = await _created_session(client, db_uri, project_id, cap)
    uncapped = await _created_session(client, db_uri, project_id, None)
    for how in ("http", "tool"):
        shown = await _identities(client, project_id, capped, how)
        assert {role["name"] for role in shown} == {"Lead", "Reviewer"}, (how, shown)
        for role in shown:
            assert "agent_id" not in role and role["session_overrides"] == {}, (how, role)
        if how == "http":
            denied = await client.post(
                f"/v1/projects/{project_id}/identities", json={"name": "Worker"}, headers=capped
            )
            assert denied.status_code == 403, denied.text
        else:
            failed, output = await _call(client, capped, "identity_create", name="Worker")
            assert failed and ("owner" in str(output) or "Manager" in str(output)), output
        written = json.dumps(shown)
        assert IDENTITY_AGENT_ID not in written and "/work/reviewer" not in written, (how, shown)
        owned = await _identities(client, project_id, uncapped, how)
        [reviewer] = [role for role in owned if role["name"] == "Reviewer"]
        assert reviewer["agent_id"] == IDENTITY_AGENT_ID, (how, reviewer)
        assert reviewer["session_overrides"] == {"workspace": "/work/reviewer"}, (how, reviewer)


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
    # A capped session is made only while Factory is on, so the flag goes off afterwards.
    client = client_for("factory")
    project_id, _identity = await _project_with_identity(client, db_uri, factory_on=factory_on)
    uncapped = await _created_session(client, db_uri, project_id, None)
    capped = await _created_session(client, db_uri, project_id, LEVEL_EDIT)
    _set_features(client, features)
    with recorded_statements(db_uri) as statements:
        for path in ("child", "fork", "side-chat"):
            created = await _create_from(client, db_uri, uncapped, path, monkeypatch)
            assert created.status_code == 201, (path, created.text)
            # The refusal reads only the label on the row the request already loads,
            # so it holds with Factory off too.
            refused = await _create_from(client, db_uri, capped, path, monkeypatch)
            assert refused.status_code == 403 and REFUSED in refused.text, (path, refused.text)
    assert not any(table in statement for statement in statements for table in FACTORY_TABLES)


@pytest.mark.parametrize(
    ("features", "factory_on"),
    [("factory", True), ("", True), ("factory", False)],
    ids=["no-capped-session", "flag-off", "project-not-opted-in"],
)
async def test_without_a_capped_session_runners_start_sessions_as_before_with_no_factory_query(
    client_for: Any,  # noqa: F811
    db_uri: str,
    features: str,
    factory_on: bool,
) -> None:
    client = client_for(features)
    project_id, _identity = await _project_with_identity(client, db_uri, factory_on=factory_on)
    agent = await _created_session(client, db_uri, project_id, None)
    other = await _created_session(client, db_uri, project_id, None)
    other_id, _token = _session_of(other)
    with recorded_statements(db_uri) as statements:
        for method, url, body in (
            ("POST", "/v1/sessions", {"agent_id": IDENTITY_AGENT_ID}),
            ("POST", f"/v1/sessions/{other_id}/fork", {}),
        ):
            created = await client.request(method, url, json=body, headers=_runner_of(agent))
            assert created.status_code == 201, (url, created.text)
            assert _cap_label(db_uri, created.json()["id"]) is None
    assert not any(table in statement for statement in statements for table in FACTORY_TABLES)


def _turn_factory(client: httpx.AsyncClient, factory: Any, how: str) -> None:
    """Turn the server's Factory, *factory*, off *how*: ``"server"`` turns the flag off
    for everyone, ``"owner"`` for Alice alone, and ``"runtime"`` takes the server's
    Factory away. ``"on"`` turns it all back on."""
    app = client._transport.app
    _set_features(client, "" if how == "server" else "factory")
    factory._enabled_for = (
        (lambda owner: owner != ALICE) if how == "owner" else lambda _owner: True
    )
    app.state.factory = None if how == "runtime" else factory


@pytest.mark.parametrize("off", ["server", "owner", "runtime"])
async def test_a_capped_session_doesnt_run_while_factory_is_off(
    client_for: Any,  # noqa: F811
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    off: str,
) -> None:
    """Factory applies a session's cap, so while Factory is off for the server or the
    session's owner, a capped session doesn't take a message, get a runner, launch,
    relaunch or start in a new sandbox, and no capped session is made. It keeps its cap,
    and once Factory is on again it runs."""
    from omnigent.server.managed_hosts import (
        ManagedLaunchTracker,
        ManagedSandboxConfig,
        ManagedSandboxDeployment,
    )
    from omnigent.server.routes._sessions.helpers import _launch_runner_on_host_impl
    from omnigent.server.routes._sessions.orchestration import _run_managed_launch
    from omnigent.server.session_level_cap import FACTORY_OFF_REFUSAL
    from omnigent.stores.host_store import HostStore
    from tests.server.helpers import FakeSandboxLauncher
    from tests.server.routes.test_factory_identity_sessions import _online_host

    client = client_for("factory")
    app = client._transport.app
    project_id, _identity = await _project_with_identity(client, db_uri, factory_on=True)
    capped = await _created_session(client, db_uri, project_id, LEVEL_EDIT)
    capped_id, _token = _session_of(capped)
    store = SqlAlchemyConversationStore(db_uri)
    host_id = _online_host(app, monkeypatch)
    store.set_host_id(capped_id, host_id, workspace="/work/agent")
    _app, forwarded, runner = _deliveries(client, capped, monkeypatch)
    factory = app.state.factory
    enabled_for = factory._enabled_for
    before = store.get_conversation(capped_id)
    assert before is not None
    try:
        _turn_factory(client, factory, off)

        # A person's message and the agent's own start no turn.
        for headers in (HEADERS, capped):
            refused = await client.post(
                f"/v1/sessions/{capped_id}/events", json=_message("Go on."), headers=headers
            )
            assert refused.status_code == 409, refused.text
            assert FACTORY_OFF_REFUSAL in refused.text
        # Stopping it still works.
        stopped = await client.post(
            f"/v1/sessions/{capped_id}/events",
            json={"type": "interrupt", "data": {}},
            headers=HEADERS,
        )
        assert stopped.status_code != 409, stopped.text
        # Authorization hides another session before disclosing its cap or gate state.
        hidden = store.create_conversation(
            agent_id=before.agent_id, labels={_TURN_LEVEL_CAP_LABEL: str(LEVEL_EDIT)}
        )
        inaccessible = await client.post(
            f"/v1/hosts/{host_id}/runners",
            json={"session_id": hidden.id, "workspace": "/work/agent"},
            headers=HEADERS,
        )
        assert inaccessible.status_code == 404, inaccessible.text

        # No runner takes it, and no host launches one for it.
        for method, url, body in (
            ("PATCH", f"/v1/sessions/{capped_id}", {"runner_id": "runner_elsewhere"}),
            ("POST", f"/v1/hosts/{host_id}/runners", {"session_id": capped_id, "workspace": "/w"}),
        ):
            refused = await client.request(method, url, json=body, headers=HEADERS)
            assert refused.status_code == 409, (url, refused.text)
            assert FACTORY_OFF_REFUSAL in refused.text
        # A relaunch, on a message or a host's return, is refused before it rotates the
        # session's runner.
        attempt = await _launch_runner_on_host_impl(
            before, store, app.state.host_registry, app.state.host_registry.get(host_id)
        )
        assert (attempt.error_code, attempt.error) == ("session_cannot_run", FACTORY_OFF_REFUSAL)
        # Nor is it handed to a runner, as a runner's reconnect or recovery would.
        async with httpx.AsyncClient(base_url="http://runner") as runner_client:
            with pytest.raises(OmnigentError, match=FACTORY_OFF_REFUSAL):
                await app.state.runner_session_initializer.initialize(
                    before, runner_client, timeout=1.0
                )
        # Nor is a sandbox provisioned for it.
        launchers: list[FakeSandboxLauncher] = []
        tracker = ManagedLaunchTracker()
        tracker.begin(capped_id)
        await _run_managed_launch(
            session_id=capped_id,
            owner=ALICE,
            sandbox_config=ManagedSandboxDeployment.single(
                ManagedSandboxConfig(
                    server_url="https://managed-test.example.com",
                    launcher_factory=lambda: (
                        launchers.append(FakeSandboxLauncher()) or launchers[-1]
                    ),
                    token_ttl_s=3600,
                    provider="modal",
                )
            ),
            repos=(),
            tracker=tracker,
            conversation_store=store,
            host_store=HostStore(db_uri),
            host_registry=app.state.host_registry,
            tunnel_registry=None,
        )
        launch = tracker.get(capped_id)
        assert launch is not None and launch.error == FACTORY_OFF_REFUSAL
        assert launchers == []
        # And no capped session is made.
        if off != "runtime":
            with pytest.raises(OmnigentError, match=FACTORY_OFF_REFUSAL):
                await _created_session(client, db_uri, project_id, LEVEL_EDIT)

        after = store.get_conversation(capped_id)
        assert after is not None
        assert (after.runner_id, after.host_id) == (before.runner_id, before.host_id)
        assert after.labels[_TURN_LEVEL_CAP_LABEL] == str(LEVEL_EDIT)
        assert store.list_items(capped_id).data == []
        assert "Go on." not in json.dumps(forwarded)

        # With Factory on again, the same session runs.
        _turn_factory(client, factory, "on")
        sent = await client.post(
            f"/v1/sessions/{capped_id}/events", json=_message("Go on."), headers=HEADERS
        )
        assert sent.status_code == 202, sent.text
        await poll_until_async(lambda: "Go on." in json.dumps(forwarded), timeout_s=5)
    finally:
        factory._enabled_for = enabled_for
        app.state.factory = factory
        await app.state.session_inputs.shutdown()
        await runner.aclose()


@pytest.mark.parametrize("off", ["server", "owner", "runtime"])
async def test_without_a_cap_sessions_run_as_before_while_factory_is_off(
    client_for: Any,  # noqa: F811
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    off: str,
) -> None:
    client = client_for("factory")
    app = client._transport.app
    project_id, _identity = await _project_with_identity(client, db_uri, factory_on=True)
    agent = await _created_session(client, db_uri, project_id, None)
    session_id, _token = _session_of(agent)
    live_registry = app.state.tunnel_registry
    _app, forwarded, runner = _deliveries(client, agent, monkeypatch)
    factory = app.state.factory
    if off == "owner":
        from tests.server.test_factory_feature_gate import _AllowlistFlags

        app.state.feature_flags = _AllowlistFlags()
        assert factory.may_be_enabled()
        assert not factory.enabled_for(ALICE)
    else:
        _turn_factory(client, factory, off)

    def unexpected_origin_lookup(*args: Any, **kwargs: Any) -> None:
        pytest.fail("Factory-off requests must not resolve a source for cap checks")

    for module in (
        "omnigent.server.routes.sessions.routes_events",
        "omnigent.server.routes.sessions.routes_core",
        "omnigent.server.routes.scheduled_tasks",
    ):
        monkeypatch.setattr(f"{module}.resolve_agent_origin", unexpected_origin_lookup)
    monkeypatch.setattr(
        "omnigent.server.session_level_cap._runner_hosts_capped_session",
        unexpected_origin_lookup,
    )
    unverified = {**agent, ORCHESTRATION_SOURCE_HEADER: "f" * 32}
    create_body = {"agent_id": IDENTITY_AGENT_ID}
    if off in ("server", "owner"):
        from omnigent.native._native_supersession import clear_replacement_create_body
        from tests.server.helpers import register_test_runner

        store = SqlAlchemyConversationStore(db_uri)
        runner_id = store.get_conversation(session_id).runner_id
        for _ in range(61):
            previous = store.create_conversation(agent_id=IDENTITY_AGENT_ID, runner_id=runner_id)
            store.update_conversation(previous.id, archived=True)
        with monkeypatch.context() as registration:
            registration.setattr(app.state, "tunnel_registry", live_registry)
            register_test_runner(app, runner_id, owner=ALICE)
        snapshot = (await client.get(f"/v1/sessions/{session_id}", headers=HEADERS)).json()
        create_body = clear_replacement_create_body(
            snapshot, agent_id=snapshot["agent_id"], labels=dict(snapshot["labels"])
        )
    try:
        with recorded_statements(db_uri) as statements:
            created = await client.post(
                "/v1/sessions", json=create_body, headers=_runner_of(agent)
            )
            assert created.status_code == 201, created.text
            if off in ("server", "owner"):
                confirmed = await client.patch(
                    f"/v1/sessions/{created.json()['id']}",
                    json={"runner_id": runner_id},
                    headers=_runner_of(agent),
                )
                assert confirmed.status_code == 200, confirmed.text
            if off in ("server", "owner"):
                forked = await client.post(
                    f"/v1/sessions/{session_id}/fork", json={}, headers=unverified
                )
                assert forked.status_code == 201, forked.text
            inputs = (
                (HEADERS, agent, unverified) if off in ("server", "owner") else (HEADERS, agent)
            )
            for headers in inputs:
                sent = await client.post(
                    f"/v1/sessions/{session_id}/events",
                    json=_message(f"From {len(headers)} headers"),
                    headers=headers,
                )
                assert sent.status_code == 202, sent.text
            await poll_until_async(
                lambda: all(
                    f"From {len(headers)} headers" in json.dumps(forwarded)
                    for headers in (HEADERS, agent)
                ),
                timeout_s=5,
            )
    finally:
        app.state.factory = factory
        await app.state.session_inputs.shutdown()
        await runner.aclose()
    assert not any(table in statement for statement in statements for table in FACTORY_TABLES)


@pytest.mark.parametrize("off", ["server", "owner"])
@pytest.mark.parametrize("report_shape", ["single", "array", "compaction", "tunnel"])
@pytest.mark.parametrize("stop_fails", [False, True])
async def test_a_capped_report_stops_the_turn_after_factory_is_disabled(
    client_for: Any,  # noqa: F811
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    off: str,
    report_shape: str,
    stop_fails: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from omnigent.server.session_level_cap import FACTORY_OFF_REFUSAL

    client = client_for("factory")
    project_id, _identity = await _project_with_identity(client, db_uri, factory_on=True)
    capped = await _created_session(client, db_uri, project_id, LEVEL_EDIT)
    session_id, _token = _session_of(capped)
    store = SqlAlchemyConversationStore(db_uri)
    app, forwarded, runner = _deliveries(client, capped, monkeypatch)
    factory = app.state.factory
    owner_reads: list[str] = []
    owner_statements: list[str] = []
    get_owner = factory._cap_session_owner

    def owner(session: Any) -> str | None:
        owner_reads.append(session.id)
        with recorded_statements(db_uri) as statements:
            result = get_owner(session)
        owner_statements.extend(
            sql for sql in statements if sql.lstrip().upper().startswith("SELECT")
        )
        return result

    monkeypatch.setattr(factory, "_cap_session_owner", owner)
    try:
        started = await client.post(
            f"/v1/sessions/{session_id}/events",
            json=_message("Start the capped turn"),
            headers=HEADERS,
        )
        assert started.status_code == 202, started.text
        await poll_until_async(
            lambda: "Start the capped turn" in json.dumps(forwarded), timeout_s=5
        )
        if stop_fails:

            async def fail_stop(url: str, **kwargs: Any) -> Any:
                assert kwargs["json"] == {"type": "stop_session"}
                forwarded.append(kwargs["json"])
                raise httpx.ConnectError("runner disconnected")

            monkeypatch.setattr(runner, "post", fail_stop)
        _turn_factory(client, factory, off)
        before = store.get_conversation(session_id)
        items = store.list_items(session_id).data
        owner_reads.clear()
        owner_statements.clear()
        payload: Any = {"type": "external_background_work", "data": {"running": True}}
        if report_shape in ("array", "tunnel"):
            payload = [
                {
                    "type": "external_conversation_item",
                    "data": {
                        "item_type": "message",
                        "item_data": {
                            "role": "assistant",
                            "agent": IDENTITY_AGENT_ID,
                            "content": [{"type": "output_text", "text": "Late report"}],
                        },
                        "response_id": "late-report",
                    },
                }
            ]
        elif report_shape == "compaction":
            payload = {
                "type": "compaction",
                "data": {
                    "summary": "Late summary",
                    "last_item_id": "previous-message",
                    "token_count": 1,
                },
            }
        if report_shape == "tunnel":
            payload[0]["data"]["source_id"] = "late-report"
            ack = await app.state.runner_event_ingest(
                app=app,
                headers=Headers(_runner_of(capped)),
                owner=ALICE,
                runner_id=before.runner_id,
                batch=EventBatchFrame("disabled-report", session_id, payload),
            )
            assert ack.applied == 0 and ack.error == ErrorCode.CONFLICT, ack
            assert not ack.retryable
        else:
            report = await client.post(
                f"/v1/sessions/{session_id}/events",
                json=payload,
                headers=_runner_of(capped),
            )
            assert report.status_code == 409 and FACTORY_OFF_REFUSAL in report.text, report.text
        if stop_fails:
            assert "Couldn't stop the capped session" in caplog.text
        assert {"type": "stop_session"} in forwarded
        assert store.get_conversation(session_id).labels == before.labels
        assert store.list_items(session_id).data == items
        assert owner_reads == ([session_id] if off == "owner" else [])
        assert len(owner_statements) == (2 if off == "owner" else 0), owner_statements
    finally:
        app.state.factory = factory
        await app.state.session_inputs.shutdown()
        await runner.aclose()


@pytest.mark.parametrize(
    ("cap", "damaged", "status"),
    [(None, False, 200), (LEVEL_EDIT, False, 200), (LEVEL_READ, True, 403)],
    ids=["uncapped", "capped", "unreadable"],
)
async def test_factory_cap_checks_reuse_the_verified_origin_labels(
    client_for: Any,  # noqa: F811
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    cap: int | None,
    damaged: bool,
    status: int,
) -> None:
    client = client_for("factory")
    project_id, _identity = await _project_with_identity(client, db_uri, factory_on=True)
    agent = await _created_session(client, db_uri, project_id, cap)
    if damaged:
        _damage_cap(db_uri, agent, "3")
    get_labels = SqlAlchemyConversationStore.get_labels

    def labels(store: Any, session_id: str, keys: tuple[str, ...] | None = None) -> dict[str, str]:
        assert keys != (_TURN_LEVEL_CAP_LABEL,), "The verified origin already contains the cap"
        return get_labels(store, session_id, keys)

    monkeypatch.setattr(SqlAlchemyConversationStore, "get_labels", labels)
    response = await client.get(f"/v1/projects/{project_id}/tickets", headers=agent)
    assert response.status_code == status, response.text
    if damaged:
        assert "can't be read" in response.text


async def test_batched_reports_share_one_cap_owner_lookup(
    client_for: Any,  # noqa: F811
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    record_property: Callable[[str, object], None],
) -> None:
    client = client_for("factory")
    project_id, _identity = await _project_with_identity(client, db_uri, factory_on=True)
    factory = client._transport.app.state.factory
    get_owner = factory._cap_session_owner
    owner_reads: list[str] = []
    owner_statements: list[str] = []

    def owner(session: Any) -> str | None:
        owner_reads.append(session.id)
        with recorded_statements(db_uri) as statements:
            result = get_owner(session)
        owner_statements.extend(
            sql for sql in statements if sql.lstrip().upper().startswith("SELECT")
        )
        return result

    monkeypatch.setattr(factory, "_cap_session_owner", owner)
    select_counts: list[int] = []
    for cap in (None, LEVEL_EDIT):
        agent = await _created_session(client, db_uri, project_id, cap)
        session_id, _token = _session_of(agent)
        first = {
            "type": "external_conversation_item",
            "data": {
                "item_type": "message",
                "item_data": {
                    "role": "assistant",
                    "agent": IDENTITY_AGENT_ID,
                    "content": [{"type": "output_text", "text": "First"}],
                },
                "response_id": "first",
            },
        }
        last = {**first, "data": {**first["data"], "response_id": "last"}}
        owner_reads.clear()
        owner_statements.clear()
        with recorded_statements(db_uri) as statements:
            response = await client.post(
                f"/v1/sessions/{session_id}/events",
                json=[
                    first,
                    {"type": "external_background_work", "data": {"running": False}},
                    last,
                ],
                headers=_runner_of(agent),
            )
        assert response.status_code == 202 and len(response.json()) == 3, response.text
        assert owner_reads == ([] if cap is None else [session_id])
        assert len(owner_statements) == (0 if cap is None else 2), owner_statements
        select_counts.append(
            sum(statement.lstrip().upper().startswith("SELECT") for statement in statements)
        )
    # One owner resolution reads a bounded grant page, then the candidate accounts.
    assert select_counts[1] == select_counts[0] + 2, select_counts

    for index, sql in enumerate(owner_statements, start=1):
        record_property(f"cap_owner_statement_{index}", sql)


@pytest.mark.parametrize("grant_count", [100, 101, 300])
async def test_capped_reports_bound_the_owner_grant_read(
    client_for: Any,  # noqa: F811
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    grant_count: int,
    record_property: Callable[[str, object], None],
) -> None:
    from omnigent.server.session_level_cap import FACTORY_OFF_REFUSAL

    client = client_for("factory")
    project_id, _identity = await _project_with_identity(client, db_uri, factory_on=True)
    capped = await _created_session(client, db_uri, project_id, LEVEL_EDIT)
    session_id, _token = _session_of(capped)
    store = SqlAlchemyConversationStore(db_uri)
    engine = get_or_create_engine(db_uri)
    with engine.begin() as connection:
        connection.execute(
            insert(SqlSessionPermission),
            [
                {
                    "workspace_id": current_workspace_id(),
                    "conversation_id": session_id,
                    "user_id": f"reader-{index:04d}@example.com",
                    "level": LEVEL_READ,
                }
                for index in range(grant_count - 1)
            ],
        )
    app, forwarded, runner = _deliveries(client, capped, monkeypatch)
    reads: list[tuple[str, Any]] = []

    def capture(_conn: Any, _cursor: Any, sql: str, parameters: Any, *_args: Any) -> None:
        if "FROM session_permissions" in sql and "ORDER BY" in sql:
            reads.append((sql, parameters))

    before = store.list_items(session_id).data
    sqlalchemy_event.listen(engine, "before_cursor_execute", capture)
    try:
        report = await client.post(
            f"/v1/sessions/{session_id}/events",
            json={"type": "external_background_work", "data": {"running": False}},
            headers=_runner_of(capped),
        )
    finally:
        sqlalchemy_event.remove(engine, "before_cursor_execute", capture)
        await app.state.session_inputs.shutdown()
        await runner.aclose()
    assert report.status_code == (202 if grant_count == 100 else 409), report.text
    if grant_count > 100:
        assert FACTORY_OFF_REFUSAL in report.text
        assert {"type": "stop_session"} in forwarded
        assert store.list_items(session_id).data == before
    assert len(reads) == 1, reads
    sql, parameters = reads[0]
    assert "session_permissions.workspace_id =" in sql
    assert "session_permissions.conversation_id =" in sql
    assert "ORDER BY session_permissions.user_id ASC" in sql
    assert "session_permissions.level DESC" not in sql
    assert "JOIN" not in sql and "LIMIT" in sql
    assert 101 in (parameters.values() if isinstance(parameters, dict) else parameters)
    with engine.connect() as connection:
        rows = connection.exec_driver_sql(sql, parameters).fetchall()
        assert len(rows) == min(grant_count, 101)
        if engine.dialect.name == "sqlite":
            plan = " ".join(
                str(row[-1])
                for row in connection.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, parameters)
            )
            assert "ix_session_permissions_conversation_id" in plan, plan
            assert "workspace_id=? AND conversation_id=?" in plan, plan
            assert "SCAN session_permissions" not in plan and "TEMP B-TREE" not in plan, plan
        elif engine.dialect.name == "postgresql":
            explained = connection.exec_driver_sql(
                "EXPLAIN (ANALYZE, FORMAT JSON) " + sql, parameters
            ).scalar_one()
            plan = json.dumps(explained)
            nodes = [explained[0]["Plan"]]
            scans = []
            while nodes:
                node = nodes.pop()
                nodes.extend(node.get("Plans", []))
                if node.get("Relation Name") == "session_permissions":
                    scans.append(node)
            assert len(scans) == 1, plan
            assert scans[0]["Index Name"] == "ix_session_permissions_conversation_id", plan
            assert scans[0]["Actual Rows"] <= 101, plan
            assert "workspace_id" in scans[0]["Index Cond"], plan
            assert "conversation_id" in scans[0]["Index Cond"], plan
            assert "Rows Removed by Filter" not in scans[0], plan
        else:
            explained = connection.exec_driver_sql("EXPLAIN " + sql, parameters).mappings().all()
            plan = repr(explained)
            assert len(explained) == 1, plan
            assert explained[0]["key"] == "ix_session_permissions_conversation_id", plan
            assert explained[0]["ref"].split(",") == ["const", "const"], plan
            assert "Using filesort" not in (explained[0]["Extra"] or ""), plan
    with recorded_statements(db_uri) as legacy_statements:
        app.state.permission_store.list_for_session(session_id, limit=100)
        app.state.permission_store.list_direct_for_session(session_id, limit=100)
    legacy_selects = [sql for sql in legacy_statements if sql.startswith("SELECT")]
    assert len(legacy_selects) == 2 and legacy_selects[0] == legacy_selects[1]
    legacy_sql = legacy_selects[0]
    # Snapshot of the existing reader's SQL, recorded before the cap-path change.
    predicate = {
        "sqlite": (
            "session_permissions.workspace_id = ? AND session_permissions.conversation_id = ?"
        ),
        "postgresql": (
            "session_permissions.workspace_id = %(workspace_id_1)s::BIGINT "
            "AND session_permissions.conversation_id = %(conversation_id_1)s"
        ),
        "mysql": (
            "session_permissions.workspace_id = %(workspace_id_1)s "
            "AND session_permissions.conversation_id = %(conversation_id_1)s"
        ),
    }[engine.dialect.name]
    page_limit = {
        "sqlite": "LIMIT ? OFFSET ?",
        "postgresql": "LIMIT %(param_1)s::INTEGER",
        "mysql": "LIMIT %(param_1)s",
    }[engine.dialect.name]
    expected_legacy = (
        "SELECT session_permissions.workspace_id, session_permissions.user_id, "
        "session_permissions.conversation_id, session_permissions.level "
        "FROM session_permissions WHERE "
        + predicate
        + " ORDER BY session_permissions.user_id ASC "
        + page_limit
    )
    assert " ".join(legacy_sql.split()) == expected_legacy
    record_property("legacy_sharing_sql", legacy_sql)
    if engine.dialect.name == "mysql":
        with engine.connect() as connection:
            legacy_plan = (
                connection.exec_driver_sql("EXPLAIN " + legacy_sql, parameters).mappings().all()
            )
        record_property("legacy_sharing_plan", repr(legacy_plan))
    record_property("cap_owner_sql", sql)
    record_property("cap_owner_parameters", repr(parameters))
    record_property("cap_owner_rows", len(rows))
    record_property("cap_owner_plan", plan)


@pytest.mark.parametrize("owner_state", ["active", "deleted", "external", "missing"])
async def test_capped_owner_resolution_uses_root_grants_and_account_state(
    client_for: Any,  # noqa: F811
    db_uri: str,
    owner_state: str,
) -> None:
    client = client_for("factory")
    project_id, _identity = await _project_with_identity(client, db_uri, factory_on=True)
    capped = await _created_session(client, db_uri, project_id, LEVEL_EDIT)
    root_id, _token = _session_of(capped)
    store = SqlAlchemyConversationStore(db_uri)
    child = store.create_conversation(parent_conversation_id=root_id)
    engine = get_or_create_engine(db_uri)
    expected_owner: str | None = ALICE
    with engine.begin() as connection:
        if owner_state in ("external", "missing"):
            connection.execute(
                delete(SqlSessionPermission).where(
                    SqlSessionPermission.workspace_id == current_workspace_id(),
                    SqlSessionPermission.conversation_id == root_id,
                )
            )
            expected_owner = None if owner_state == "missing" else "external@example.com"
        if owner_state == "deleted":
            connection.execute(
                update(SqlUser)
                .where(
                    SqlUser.workspace_id == current_workspace_id(),
                    SqlUser.id == ALICE,
                )
                .values(deleted_at=1)
            )
            expected_owner = "external@example.com"
        if owner_state in ("deleted", "external"):
            connection.execute(
                insert(SqlSessionPermission).values(
                    workspace_id=current_workspace_id(),
                    conversation_id=root_id,
                    user_id=expected_owner,
                    level=LEVEL_OWNER,
                )
            )
        connection.execute(
            insert(SqlSessionPermission).values(
                workspace_id=current_workspace_id(),
                conversation_id=child.id,
                user_id="child-owner@example.com",
                level=LEVEL_OWNER,
            )
        )
    factory = client._transport.app.state.factory
    owners: list[str | None] = []
    factory._enabled_for = lambda owner: owners.append(owner) is None
    with recorded_statements(db_uri) as statements:
        allowed = factory.enabled_for_session_owner(child)
    statements = [sql for sql in statements if sql.lstrip().upper().startswith("SELECT")]
    assert allowed is (expected_owner is not None)
    assert owners == ([] if expected_owner is None else [expected_owner])
    assert len(statements) == (1 if expected_owner is None else 2), statements
    assert "ORDER BY session_permissions.user_id ASC" in statements[0], statements
    assert "deleted_at" not in statements[0], statements
    if expected_owner is not None:
        assert "EXISTS" in statements[1] and "deleted_at" in statements[1], statements


@pytest.mark.parametrize("off", ["server", "owner"])
async def test_a_token_only_child_message_checks_its_parent_only_while_factory_may_be_on(
    client_for: Any,  # noqa: F811
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    record_property: Callable[[str, object], None],
    off: str,
) -> None:
    from tests.server.test_factory_feature_gate import _AllowlistFlags

    client = client_for("factory")
    project_id, _identity = await _project_with_identity(client, db_uri, factory_on=True)
    parent = await _created_session(
        client, db_uri, project_id, LEVEL_EDIT, agent_id=SDK_PARENT_AGENT_ID
    )
    parent_id, _token = _session_of(parent)
    store = SqlAlchemyConversationStore(db_uri)
    children = [
        store.create_conversation(
            kind="sub_agent",
            parent_conversation_id=parent_id,
            agent_id=SDK_PARENT_AGENT_ID,
            project_id=project_id,
            runner_id=store.get_conversation(parent_id).runner_id,
        )
        for _ in range(2)
    ]
    app, forwarded, runner = _deliveries(client, parent, monkeypatch)
    if off == "owner":
        app.state.feature_flags = _AllowlistFlags()
        assert app.state.factory.may_be_enabled()
        assert not app.state.factory.enabled_for(ALICE)
    else:
        _set_features(client, "")
        assert not app.state.factory.may_be_enabled()
    assert all(_TURN_LEVEL_CAP_LABEL not in child.labels for child in children)
    try:
        with recorded_statements(db_uri) as statements:
            response = await client.post(
                f"/v1/sessions/{children[0].id}/events",
                json=_message("Do the child's work"),
                headers=_runner_of(parent),
            )
        record_property("child_message_status", response.status_code)
        record_property("child_message_statements", json.dumps(statements))
        parent_reads = [
            sql
            for sql in statements
            if "conversation_labels.key IN (" in sql.replace('"', "").replace("`", "")
            and "," not in sql.rsplit(" IN (", 1)[1]
        ]
        assert len(parent_reads) == (1 if off == "owner" else 0), statements
        if off == "owner":
            assert response.status_code == 403, response.text
            assert f"{REFUSED} send messages to other sessions" in response.text
            assert store.list_items(children[0].id).data == []
            assert not forwarded
        else:
            assert response.status_code == 202, response.text
            await poll_until_async(
                lambda: "Do the child's work" in json.dumps(forwarded), timeout_s=5
            )
            # With Factory off, main ignores source attribution. Naming the source
            # also bypasses the added token-only parent check, giving its SQL baseline.
            with recorded_statements(db_uri) as control_statements:
                control = await client.post(
                    f"/v1/sessions/{children[1].id}/events",
                    json=_message("The control child's work"),
                    headers={**_runner_of(parent), ORCHESTRATION_SOURCE_HEADER: parent_id},
                )
            assert control.status_code == 202, control.text
            record_property("main_path_statements", json.dumps(control_statements))
            # Background dispatch may interleave statements in a different order.
            assert Counter(sql for sql in statements if not sql.startswith("PRAGMA")) == Counter(
                sql for sql in control_statements if not sql.startswith("PRAGMA")
            )
            await poll_until_async(
                lambda: "The control child's work" in json.dumps(forwarded), timeout_s=5
            )
    finally:
        await app.state.session_inputs.shutdown()
        await runner.aclose()


@pytest.mark.parametrize("replay_case", ["recovery", "concurrent", "replaced"])
async def test_a_capped_sessions_routed_first_prompt_replays_only_to_itself(
    client_for: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    replay_case: str,
) -> None:
    from threading import Barrier
    from unittest.mock import AsyncMock

    from omnigent.runner import turn_routing
    from omnigent.runner.subagent_routing import ROUTING_DECISION_LABEL_KEY
    from tests.server.routes.test_factory_identity_sessions import NATIVE_AGENT_ID

    client = client_for("factory")
    project_id, _identity = await _project_with_identity(client, db_uri, factory_on=True)
    capped = await _created_session(
        client, db_uri, project_id, LEVEL_READ, agent_id=NATIVE_AGENT_ID
    )
    source_id, _token = _session_of(capped)
    peer = await _created_session(client, db_uri, project_id, None)
    independent = await _created_session(client, db_uri, project_id, None)
    store = SqlAlchemyConversationStore(db_uri)
    store.replace_runner_id(_session_of(peer)[0], store.get_conversation(source_id).runner_id)
    higher = await _created_session(
        client, db_uri, project_id, LEVEL_EDIT, agent_id=NATIVE_AGENT_ID
    )
    higher_id = _session_of(higher)[0]
    store.replace_runner_id(higher_id, store.get_conversation(source_id).runner_id)
    for native_id in (source_id, higher_id):
        store.update_conversation(native_id, harness_override="claude-native")
    app, forwarded, runner = _deliveries(client, capped, monkeypatch)
    monkeypatch.setattr(
        turn_routing,
        "resolve_turn_route",
        AsyncMock(
            return_value=turn_routing.TurnRouteDecision(
                action="route", rationale="Use the selected model", model="routed-model"
            )
        ),
    )
    monkeypatch.setattr(turn_routing, "schedule_replay", lambda *args, **kwargs: None)
    monkeypatch.setattr(turn_routing, "_apply_routed_model", AsyncMock())
    responses: list[httpx.Response] = []

    async def recorded(response: httpx.Response) -> None:
        responses.append(response)

    try:
        async with httpx.AsyncClient(
            transport=client._transport,
            base_url="http://test",
            headers=_runner_of(capped),
            event_hooks={"response": [recorded]},
        ) as agent_client:

            async def route_without_a_grant(destination: str, prompt: str) -> None:
                response = await agent_client.post(
                    f"/v1/sessions/{destination}/hooks/route-turn",
                    json={"harness": "claude-native", "prompt": prompt, "model": "launch-model"},
                )
                assert response.status_code == 200, response.text
                assert not response.json().get("replay_id")

            # A runner's first hook call does not authorize a new prompt.
            await route_without_a_grant(source_id, "A new unaccepted first prompt")
            privileged = await client.post(
                f"/v1/sessions/{higher_id}/events",
                headers=HEADERS,
                json=_message("The higher-cap peer's accepted prompt"),
            )
            assert privileged.status_code == 202, privileged.text
            # Neither direction can borrow the other session's accepted text.
            await route_without_a_grant(source_id, "The higher-cap peer's accepted prompt")
            await route_without_a_grant(higher_id, "Replay this first prompt")
            accepted = await client.post(
                f"/v1/sessions/{source_id}/events",
                headers=HEADERS,
                json=_message("Replay this first prompt"),
            )
            assert accepted.status_code == 202, accepted.text

            def delivered_prompts() -> int:
                return sum("Replay this first prompt" in json.dumps(event) for event in forwarded)

            if hasattr(turn_routing.TurnRouteDecision, "replay_id"):
                from omnigent.session_level_cap import TURN_ROUTING_REPLAY_LABEL

                saved = store.get_conversation(source_id).labels[TURN_ROUTING_REPLAY_LABEL]
                factory = app.state.factory
                for off in ("server", "owner"):
                    _turn_factory(client, factory, off)
                    with recorded_statements(db_uri) as statements:
                        await route_without_a_grant(source_id, "Replay this first prompt")
                    assert not [
                        statement
                        for statement in statements
                        if "conversation_labels" in statement
                        and statement.lstrip().split(" ", 1)[0] in {"INSERT", "UPDATE", "DELETE"}
                    ], statements
                    assert (
                        store.get_conversation(source_id).labels[TURN_ROUTING_REPLAY_LABEL]
                        == saved
                    )
                _turn_factory(client, factory, "on")
            delivered_before_replay = delivered_prompts()
            resolve = turn_routing.make_server_relay_resolver(agent_client, bridge_dir=tmp_path)
            verdict = await resolve(
                source_id,
                turn_routing.TurnRouteRequest(
                    harness="claude-native",
                    prompt="Replay this first prompt",
                    turn_id="first",
                    model="launch-model",
                ),
            )
            assert verdict.action == "route"
            pending = turn_routing.read_pending_replay(tmp_path)
            assert pending is not None
            turn_routing.write_turn_routing_marker(
                tmp_path, session_id=source_id, decision_id=verdict.decision_id
            )
            if hasattr(turn_routing.TurnRouteDecision, "replay_id"):
                assert verdict.replay_id is not None, store.get_conversation(source_id).labels
            if getattr(verdict, "replay_id", None) is not None:
                assert verdict.replay_id is not None
                replay_headers = {"X-Omnigent-Routing-Replay": verdict.replay_id}
                for destination, text in (
                    (source_id, "An altered first prompt"),
                    (_session_of(peer)[0], "Replay this first prompt"),
                    (_session_of(independent)[0], "Replay this first prompt"),
                    (higher_id, "Replay this first prompt"),
                ):
                    denied = await agent_client.post(
                        f"/v1/sessions/{destination}/events",
                        headers=replay_headers,
                        json={
                            "type": "message",
                            "model_override": "routed-model",
                            "data": {
                                "role": "user",
                                "stable_id": verdict.replay_id,
                                "content": [{"type": "input_text", "text": text}],
                            },
                        },
                    )
                    assert denied.status_code == 403, denied.text
                from omnigent.session_level_cap import TURN_ROUTING_REPLAY_LABEL

                forged = await client.patch(
                    f"/v1/sessions/{source_id}",
                    json={"labels": {TURN_ROUTING_REPLAY_LABEL: "forged"}},
                    headers=HEADERS,
                )
                assert forged.status_code == 400, forged.text
            if replay_case == "concurrent":
                barrier = Barrier(2, timeout=10)
                replace_label_if = SqlAlchemyConversationStore.replace_label_if

                def claim_together(
                    self: Any, conversation_id: str, key: str, **kwargs: Any
                ) -> bool:
                    if key == TURN_ROUTING_REPLAY_LABEL and kwargs.get("value") is None:
                        barrier.wait()
                    return replace_label_if(self, conversation_id, key, **kwargs)

                with monkeypatch.context() as concurrent:
                    concurrent.setattr(
                        SqlAlchemyConversationStore, "replace_label_if", claim_together
                    )
                    results = await asyncio.gather(
                        *(
                            turn_routing._deliver_prompt(
                                source_id,
                                prompt="Replay this first prompt",
                                server_client=agent_client,
                                model="routed-model",
                                replay_id=verdict.replay_id,
                            )
                            for _ in range(2)
                        )
                    )
                assert sorted(results) == [False, True]
                event_responses = [r for r in responses if r.request.url.path.endswith("/events")]
                assert sorted(r.status_code for r in event_responses[-2:]) == [202, 403]
                await poll_until_async(lambda: delivered_prompts() == delivered_before_replay + 1)
            elif replay_case == "replaced":
                # Real routing stamps this label; later input must still revoke its grant.
                store.set_labels(source_id, {ROUTING_DECISION_LABEL_KEY: "routed"})
                replacement = await client.post(
                    f"/v1/sessions/{source_id}/events",
                    headers=HEADERS,
                    json=_message("A newer accepted prompt"),
                )
                assert replacement.status_code == 202, replacement.text
                assert not await turn_routing._deliver_prompt(
                    source_id,
                    prompt="Replay this first prompt",
                    server_client=agent_client,
                    model="routed-model",
                    replay_id=verdict.replay_id,
                )
                assert responses[-1].status_code == 403
                await poll_until_async(lambda: "A newer accepted prompt" in json.dumps(forwarded))
                assert delivered_prompts() == delivered_before_replay
                assert TURN_ROUTING_REPLAY_LABEL not in store.get_conversation(source_id).labels
            else:
                # Recovery calls the real _deliver_prompt with the saved replay record.
                await turn_routing._recover_pending_replay(
                    source_id,
                    pending=pending,
                    bridge_dir=tmp_path,
                    server_client=agent_client,
                    ready=lambda: True,
                )
                event_responses = [r for r in responses if r.request.url.path.endswith("/events")]
                assert event_responses and event_responses[-1].status_code == 202, [
                    (r.status_code, r.text) for r in event_responses
                ]
                await poll_until_async(lambda: delivered_prompts() == delivered_before_replay + 1)
                assert "Replay this first prompt" in json.dumps(forwarded[-1])
                assert turn_routing.read_pending_replay(tmp_path) is None
            assert _cap_label(db_uri, source_id) == str(LEVEL_READ)
            assert _cap_label(db_uri, higher_id) == str(LEVEL_EDIT)
            for destination in (source_id, _session_of(peer)[0], _session_of(independent)[0]):
                assert not await turn_routing._deliver_prompt(
                    destination, prompt="An independent turn", server_client=agent_client
                )
    finally:
        await app.state.session_inputs.shutdown()
        await runner.aclose()


@pytest.mark.parametrize("bindings", [50, 51])
@pytest.mark.parametrize("operation", ["create-child", "child-message", "wake"])
async def test_uncapped_runner_history_also_limits_child_work(
    client_for: Any,  # noqa: F811
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    bindings: int,
    operation: str,
) -> None:
    from omnigent.runner.subagent_work import _deliver_subagent_wake_post

    client = client_for("factory")
    project_id, _identity = await _project_with_identity(client, db_uri, factory_on=True)
    parent = await _created_session(client, db_uri, project_id, None)
    parent_id, _token = _session_of(parent)
    store = SqlAlchemyConversationStore(db_uri)
    runner_id = store.get_conversation(parent_id).runner_id
    child = store.create_conversation(
        kind="sub_agent",
        parent_conversation_id=parent_id,
        agent_id=IDENTITY_AGENT_ID,
        runner_id=runner_id,
        project_id=project_id,
    )
    for _index in range(bindings - 2):
        history = store.create_conversation(runner_id=runner_id)
        store.update_conversation(history.id, archived=True)
    app, forwarded, runner = _deliveries(client, parent, monkeypatch)
    responses: list[int] = []

    async def recorded(response: httpx.Response) -> None:
        responses.append(response.status_code)

    try:
        async with httpx.AsyncClient(
            transport=client._transport,
            base_url="http://test",
            headers=_runner_of(parent),
            event_hooks={"response": [recorded]},
        ) as agent:
            before = _all_session_ids(db_uri)
            if operation == "create-child":
                response = await agent.post(
                    "/v1/sessions",
                    json={
                        "agent_id": IDENTITY_AGENT_ID,
                        "parent_session_id": parent_id,
                    },
                )
                accepted = response.status_code == 201
            elif operation == "child-message":
                response = await agent.post(
                    f"/v1/sessions/{child.id}/events", json=_message("Start child")
                )
                accepted = response.status_code == 202
            else:
                accepted = await _deliver_subagent_wake_post(
                    agent, parent_id, "[System: child finished]"
                )
            assert accepted is (bindings == 50), responses
            if bindings == 51:
                assert responses == [403]
                assert _all_session_ids(db_uri) == before
                assert not forwarded
    finally:
        await app.state.session_inputs.shutdown()
        await runner.aclose()
