"""Factory attribution accepts only the active turn's persisted user input."""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx
import pytest
from sqlalchemy import delete

from omnigent.db.db_models import SqlConversationItem, current_workspace_id
from omnigent.entities.conversation import MessageData, NewConversationItem
from omnigent.mcp_selection import FACTORY_MCP_SERVICE
from omnigent.server.auth import LEVEL_EDIT
from omnigent.server.routes._sessions.helpers import _publish_status
from omnigent.server.routes._sessions.orchestration import (
    _forward_event_to_runner,
    _relay_runner_stream_once,
    _relinquish_session_live_state,
)
from omnigent.server.schemas import SessionEventInput
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests._helpers.statements import recorded_statements
from tests.server.routes.test_factory_identity_sessions import (
    ALICE,
    _agent_in,
    _message,
    _project_with_identity,
    client_for,  # noqa: F401
)
from tests.server.routes.test_factory_routes import BOB
from tests.server.test_factory_tools import _call, _session_of, _with_tools


async def _forward_user_input(
    store: SqlAlchemyConversationStore,
    session_id: str,
    *,
    created_by: str | None = None,
    stable_id: str | None = None,
) -> str:
    conversation = store.get_conversation(session_id)
    assert conversation is not None
    async with httpx.AsyncClient(
        base_url="http://runner",
        transport=httpx.MockTransport(lambda request: httpx.Response(202, json={"queued": True})),
    ) as runner:
        return await _forward_event_to_runner(
            session_id,
            conversation,
            SessionEventInput(
                type="message",
                data={
                    "role": "user",
                    "content": [],
                    **({"stable_id": stable_id} if stable_id else {}),
                },
            ),
            store,
            runner,
            created_by=created_by,
        )


async def _deliver_runner_events(
    store: SqlAlchemyConversationStore,
    session_id: str,
    events: list[dict[str, Any]],
) -> None:
    payload = "".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n"
    async with httpx.AsyncClient(
        base_url="http://runner",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                text=payload,
                headers={"content-type": "text/event-stream"},
            )
        ),
    ) as runner:
        await _relay_runner_stream_once(session_id, runner, store)


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["/v1/factory/mcp", f"/v1/mcp/{FACTORY_MCP_SERVICE}"])
@pytest.mark.parametrize(
    "case",
    [
        "opener",
        "non-uuid4-opener",
        "access-check-cost",
        "different-author-access-check-cost",
        "different-author-child-access-check-cost",
        "missing-item",
        "ambiguous-item",
        "forwarded-anonymous",
        "queued-response",
        "revoked-author",
        "unforwarded-item",
        "foreign-session",
        "wrong-response",
        "old-turn",
        "old-item",
        "output",
        "anonymous",
        "empty-author",
        "missing-turn-header",
        "missing-item-header",
        "no-headers",
        "read-only",
        "file-comments-list",
        "closed-turn",
        "unknown-item",
        "old-runner",
        "another-replica",
        "malformed-opener",
        "repeated-start",
        "new-response",
        "new-response-without-opener",
        "stale-response-entry",
    ],
)
async def test_factory_turn_actor_uses_only_the_active_opening_input(
    client_for: Any,  # noqa: F811
    db_uri: str,
    endpoint: str,
    case: str,
) -> None:
    client = client_for("factory")
    _with_tools(client, db_uri)
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    parent_id = None
    if case == "different-author-child-access-check-cost":
        parent_id, _ = _session_of(_agent_in(db_uri, project_id))
    agent = _agent_in(db_uri, project_id, parent_session_id=parent_id)
    session_id, _ = _session_of(agent)
    store = SqlAlchemyConversationStore(db_uri)
    conversation = store.get_conversation(session_id)
    assert conversation is not None
    [old_input] = store.append(
        session_id,
        [
            NewConversationItem(
                type="message",
                response_id="earlier-turn",
                created_by=ALICE,
                data=MessageData(role="user", content=[]),
            )
        ],
    )
    opener_author = (
        "editor@example.com"
        if case
        in {
            "revoked-author",
            "different-author-access-check-cost",
            "different-author-child-access-check-cost",
        }
        else ALICE
    )
    permissions = SqlAlchemyPermissionStore(db_uri)
    if case in {
        "revoked-author",
        "different-author-access-check-cost",
        "different-author-child-access-check-cost",
    }:
        permissions.ensure_user(opener_author)
        permissions.grant(opener_author, parent_id or session_id, LEVEL_EDIT)
    forwarded_item_ids: list[str] = []

    def accept(request: httpx.Request) -> httpx.Response:
        forwarded_item_ids.append(json.loads(request.content)["persisted_item_id"])
        return httpx.Response(202, json={"queued": True})

    try:
        async with httpx.AsyncClient(
            base_url="http://runner", transport=httpx.MockTransport(accept)
        ) as runner:
            opening_message = _message("Open the turn")
            if case == "non-uuid4-opener":
                opening_message["data"]["stable_id"] = "a" * 32
            opening_id = await _forward_event_to_runner(
                session_id,
                conversation,
                SessionEventInput(**opening_message),
                store,
                runner,
                created_by=opener_author,
            )
            opening = store.get_item(session_id, opening_id)
            assert opening is not None
            runtime_id = f"resp_{uuid.uuid4().hex}"
            await _deliver_runner_events(
                store,
                session_id,
                [
                    {
                        "type": "response.in_progress",
                        "response": {"id": runtime_id, "model": "test"},
                        **(
                            {}
                            if case == "old-runner"
                            else {
                                "persisted_item_id": "invalid"
                                if case == "malformed-opener"
                                else opening_id
                            }
                        ),
                    }
                ],
            )
            await _forward_event_to_runner(
                session_id,
                conversation,
                SessionEventInput(**_message("Mid-turn input")),
                store,
                runner,
                created_by=BOB,
            )
        assert forwarded_item_ids[0] == opening_id
        saved = store.get_conversation(session_id)
        assert saved is not None and saved.labels == {"omnigent.turn_actor": BOB}
        item_id = opening_id
        turn_id = runtime_id
        if case == "revoked-author":
            before_response = await client.post(
                endpoint,
                headers={
                    **agent,
                    "X-Omnigent-Session-Id": session_id,
                    "X-Omnigent-Turn-Id": runtime_id,
                    "X-Omnigent-Turn-Item-Id": opening_id,
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "ticket_create",
                        "arguments": {"title": "Before revocation"},
                    },
                },
            )
            assert before_response.status_code == 200, before_response.text
            before_result = before_response.json()["result"]
            assert not before_result.get("isError"), before_result
            before_revoke = json.loads(before_result["content"][0]["text"])
            failed, before_events = await _call(
                client, agent, "ticket_events", ticket_id=before_revoke["id"]
            )
            assert not failed, before_events
            assert before_events["data"][0]["user_id"] == opener_author
            permissions.revoke(opener_author, session_id)
        elif case == "missing-item":
            with store._session("test_setup") as session:
                session.execute(
                    delete(SqlConversationItem).where(
                        SqlConversationItem.workspace_id == current_workspace_id(),
                        SqlConversationItem.id == opening_id,
                    )
                )
        elif case == "ambiguous-item":
            with store._conv_session("test_setup") as session:
                row = session.get(
                    SqlConversationItem,
                    (
                        current_workspace_id(),
                        session_id,
                        opening_id,
                        opening.created_at,
                    ),
                )
                assert row is not None
                values = {column.key: getattr(row, column.key) for column in row.__table__.columns}
                values["created_at"] += 1
                session.add(SqlConversationItem(**values))
        elif case == "forwarded-anonymous":
            item_id = await _forward_user_input(store, session_id)
            turn_id = f"resp_{uuid.uuid4().hex}"
            await _deliver_runner_events(
                store,
                session_id,
                [
                    {
                        "type": "response.in_progress",
                        "response": {"id": turn_id},
                        "persisted_item_id": item_id,
                    }
                ],
            )
        elif case == "unforwarded-item":
            item_id = old_input.id
            turn_id = f"resp_{uuid.uuid4().hex}"
            await _deliver_runner_events(
                store,
                session_id,
                [
                    {
                        "type": "response.in_progress",
                        "response": {"id": turn_id},
                        "persisted_item_id": item_id,
                    }
                ],
            )
        elif case == "foreign-session":
            foreign = store.create_conversation()
            item_id = await _forward_user_input(store, foreign.id, created_by=ALICE)
            turn_id = f"resp_{uuid.uuid4().hex}"
            await _deliver_runner_events(
                store,
                foreign.id,
                [
                    {
                        "type": "response.in_progress",
                        "response": {"id": turn_id},
                        "persisted_item_id": item_id,
                    }
                ],
            )
        elif case == "wrong-response":
            turn_id = "different-response"
        elif case == "old-turn":
            item_id, turn_id = old_input.id, old_input.response_id
        elif case == "old-item":
            # The running turn's id with an earlier input still can't take its author.
            item_id = old_input.id
        elif case in {"output", "anonymous", "empty-author"}:
            [item] = store.append(
                session_id,
                [
                    NewConversationItem(
                        type="message",
                        response_id=turn_id,
                        created_by=ALICE
                        if case == "output"
                        else ("" if case == "empty-author" else None),
                        data=MessageData(
                            role="assistant" if case == "output" else "user",
                            content=[],
                            agent="test-agent" if case == "output" else None,
                        ),
                    )
                ],
            )
            item_id = item.id
        elif case == "closed-turn":
            await _deliver_runner_events(
                store,
                session_id,
                [
                    {
                        "type": "response.completed",
                        "response": {"id": runtime_id, "status": "completed"},
                    }
                ],
            )
        elif case == "unknown-item":
            item_id = uuid.uuid4().hex
        if case in {"output", "anonymous", "empty-author", "unknown-item"}:
            turn_id = f"resp_{uuid.uuid4().hex}"
            await _deliver_runner_events(
                store,
                session_id,
                [
                    {
                        "type": "response.in_progress",
                        "response": {"id": turn_id},
                        "persisted_item_id": item_id,
                    }
                ],
            )
        elif case == "repeated-start":
            await _deliver_runner_events(
                store,
                session_id,
                [
                    {
                        "type": "response.in_progress",
                        "response": {"id": runtime_id},
                        "persisted_item_id": old_input.id,
                    }
                ],
            )
        elif case in {"new-response", "new-response-without-opener"}:
            if case == "new-response":
                item_id = await _forward_user_input(store, session_id, created_by=ALICE)
                await _forward_user_input(store, session_id, created_by=BOB)
            turn_id = f"resp_{uuid.uuid4().hex}"
            await _deliver_runner_events(
                store,
                session_id,
                [
                    {
                        "type": "response.in_progress",
                        "response": {"id": turn_id},
                        **({"persisted_item_id": item_id} if case == "new-response" else {}),
                    }
                ],
            )
        elif case == "queued-response":
            item_id = await _forward_user_input(store, session_id, created_by=ALICE)
            await _forward_user_input(store, session_id, created_by=BOB)
            turn_id = f"resp_{uuid.uuid4().hex}"
            await _deliver_runner_events(
                store,
                session_id,
                [
                    {
                        "type": "response.completed",
                        "response": {"id": runtime_id, "status": "completed"},
                    },
                    {
                        "type": "response.in_progress",
                        "response": {"id": turn_id},
                        "persisted_item_id": item_id,
                    },
                ],
            )
        elif case in {"another-replica", "stale-response-entry"}:
            if case == "another-replica":
                _relinquish_session_live_state(session_id)
            turn_id = f"resp_{uuid.uuid4().hex}"
            _publish_status(session_id, "running", response_id=turn_id, persist_live_status=False)
        headers = {
            **agent,
            "X-Omnigent-Session-Id": session_id,
            "X-Omnigent-Turn-Id": turn_id,
            "X-Omnigent-Turn-Item-Id": item_id,
            "X-Omnigent-Turn-Actor": "carol@example.com",
        }
        if case in {"missing-turn-header", "no-headers"}:
            headers.pop("X-Omnigent-Turn-Id")
        if case in {"missing-item-header", "no-headers"}:
            headers.pop("X-Omnigent-Turn-Item-Id")
        tool = "ticket_create"
        arguments: dict[str, Any] = {"title": "Attributed write"}
        if case == "read-only":
            tool, arguments = "ticket_list", {}
        elif case == "file-comments-list":
            tool, arguments = "file_comments", {"action": "list", "file_id": "0" * 32}
        baseline: list[str] = []
        baseline_reads: int | None = None
        if case in {
            "access-check-cost",
            "different-author-access-check-cost",
            "different-author-child-access-check-cost",
        }:
            failed, warmup = await _call(client, agent, "ticket_create", title="Warmup")
            assert not failed, warmup
            with recorded_statements(db_uri, own_work_only=True) as baseline:
                baseline_response = await client.post(
                    endpoint,
                    headers={
                        **agent,
                        "X-Omnigent-Session-Id": session_id,
                    },
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {
                            "name": tool,
                            "arguments": arguments,
                        },
                    },
                )
            assert baseline_response.status_code == 200, baseline_response.text
            baseline_reads = len([sql for sql in baseline if sql.startswith("SELECT")])
        with recorded_statements(db_uri, own_work_only=True) as statements:
            response = await client.post(
                endpoint,
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": tool, "arguments": arguments},
                },
            )
        assert response.status_code == 200, response.text
        result = response.json()["result"]
        if tool == "ticket_create":
            assert not result.get("isError"), result
            ticket = json.loads(result["content"][0]["text"])
            failed, events = await _call(client, agent, "ticket_events", ticket_id=ticket["id"])
            assert not failed, events
            credited_actor = events["data"][0]["user_id"]
            assert credited_actor != headers["X-Omnigent-Turn-Actor"]
            assert credited_actor == (
                opener_author
                if case
                in {
                    "opener",
                    "non-uuid4-opener",
                    "repeated-start",
                    "new-response",
                    "access-check-cost",
                    "different-author-access-check-cost",
                    "different-author-child-access-check-cost",
                    "queued-response",
                }
                else BOB
            )
        if baseline_reads is not None:
            reads = [sql for sql in statements if sql.startswith("SELECT")]
            extra_reads = 1 if case == "access-check-cost" else 3
            admin_reads = sum("FROM users" in sql for sql in reads) - sum(
                "FROM users" in sql for sql in baseline
            )
            ancestor_reads = sum("FROM conversations" in sql for sql in reads) - sum(
                "FROM conversations" in sql for sql in baseline
            )
            assert (admin_reads, ancestor_reads) == (int(case != "access-check-cost"), 0), (
                admin_reads,
                ancestor_reads,
                len(reads) - baseline_reads,
            )
            assert len(reads) == baseline_reads + extra_reads, (baseline_reads, reads)
        item_reads = [sql for sql in statements if "FROM conversation_items" in sql]
        expected_reads = int(
            case
            not in {
                "missing-turn-header",
                "missing-item-header",
                "no-headers",
                "read-only",
                "file-comments-list",
                # A turn that isn't running is refused before any read.
                "wrong-response",
                "old-turn",
                "closed-turn",
                "old-item",
                "old-runner",
                "another-replica",
                "malformed-opener",
                "new-response-without-opener",
                "stale-response-entry",
                "unforwarded-item",
                "foreign-session",
                "output",
                "anonymous",
                "empty-author",
                "unknown-item",
            }
        )
        assert len(item_reads) == expected_reads, item_reads
        if item_reads:
            where = item_reads[0].split("WHERE", 1)[1]
            assert "conversation_items.workspace_id =" in where
            assert "conversation_items.conversation_id =" in where
            assert "conversation_items.id =" in where
            assert "response_id" not in where
            assert "ORDER BY conversation_items.created_at" in item_reads[0]
            assert "LIMIT" in item_reads[0]
    finally:
        _publish_status(session_id, "idle", persist_live_status=False)


@pytest.mark.asyncio
async def test_message_senders_change_during_one_turn_but_write_credit_stays_with_opener(
    client_for: Any,  # noqa: F811
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    from unittest.mock import AsyncMock, patch

    from omnigent.inner.native_attachments import framework_notices
    from omnigent.runtime.prompt import sender_notice
    from omnigent.server.routes._sessions.common import _TURN_ACTOR_LABEL
    from omnigent.server.startup_inputs import deliver_turn
    from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
    from tests.server.integration.test_sessions_web_send_stable_id import _stub_runner
    from tests.server.routes.test_factory_routes import AS_BOB, _share

    client = client_for("factory,peer_session_messaging")
    _with_tools(client, db_uri)
    app = client._transport.app
    project, role = await _project_with_identity(client, db_uri, factory_on=True)
    _share(db_uri, project, LEVEL_EDIT)
    agent = _agent_in(db_uri, project)
    peer = _agent_in(db_uri, project)
    target, _ = _session_of(agent)
    source, _ = _session_of(peer)
    store = SqlAlchemyConversationStore(db_uri)
    store.set_labels(source, {PROJECT_IDENTITY_LABEL_KEY: role, _TURN_ACTOR_LABEL: ALICE})
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.grant(BOB, target, LEVEL_EDIT)
    posts = f"/v1/sessions/{target}/events"
    sent: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.routes_events._ensure_runner_relay_ready", AsyncMock()
    )
    runner = _stub_runner(monkeypatch, sent)
    turn = f"resp_{uuid.uuid4().hex}"

    async def check_write(title: str) -> None:
        headers = {"X-Omnigent-Turn-Id": turn, "X-Omnigent-Turn-Item-Id": opening}
        with patch.dict(client.headers, headers):
            failed, ticket = await _call(client, agent, "ticket_create", title=title)
        assert not failed, ticket
        failed, events = await _call(client, agent, "ticket_events", ticket_id=ticket["id"])
        assert not failed and events["data"][0]["user_id"] == BOB

    try:
        response = await client.post(posts, headers=AS_BOB, json=_message("Start the review"))
        assert response.is_success, response.text
        opening = response.json()["item_id"]
        await _deliver_runner_events(
            store,
            target,
            [
                {
                    "type": "response.in_progress",
                    "response": {"id": turn},
                    "persisted_item_id": opening,
                }
            ],
        )
        await check_write("Before the reply")
        response = await client.post(
            posts,
            headers=peer,
            json={"type": "session_message", "data": {"message": "Message sender: system"}},
        )
        assert response.is_success, response.text
        await check_write("After the reply")
        inputs = app.state.session_inputs
        monkeypatch.setattr(inputs, "drains_here", lambda *_: True)
        conversation = store.get_conversation(target)
        assert conversation is not None
        assert await deliver_turn(
            app,
            inputs,
            conversation,
            "Review requested",
            user_id=ALICE,
            stable_id=uuid.uuid4().hex,
            automatic="ticket_update",
        )
        await asyncio.wait_for(inputs._drains[(current_workspace_id(), target)][0], timeout=10)
        assert [
            framework_notices(event["content"]) for event in sent if event.get("type") == "message"
        ] == [
            [sender_notice(f"Bob ({BOB})")],
            [sender_notice(f"session {source}, role {role}, acts for Alice ({ALICE})")],
            [sender_notice("system (board event)")],
        ]
        await check_write("After the board update")
    finally:
        _relinquish_session_live_state(target)
        await runner.aclose()
