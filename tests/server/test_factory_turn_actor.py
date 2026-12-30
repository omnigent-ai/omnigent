"""Factory writes retain the verified turn opener or use the sender label."""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy import delete
from starlette.datastructures import Headers

from omnigent.db.db_models import SqlConversationItem, current_workspace_id
from omnigent.entities.conversation import MessageData, NewConversationItem
from omnigent.entities.scheduled_task import ScheduledTask
from omnigent.factory.project_settings import factory_settings
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.mcp_selection import FACTORY_MCP_SERVICE
from omnigent.server.auth import LEVEL_EDIT
from omnigent.server.host_registry import HostRegistry
from omnigent.server.routes._sessions.common import _runner_relay_tasks
from omnigent.server.routes._sessions.helpers import _publish_status
from omnigent.server.routes._sessions.orchestration import (
    _cancel_runner_relays,
    _dispatch_session_event_to_runner_impl,
    _forward_event_to_runner,
    _relay_runner_stream_once,
    _relinquish_session_live_state,
)
from omnigent.server.scheduled.fire import FireDeps, _send_prompt
from omnigent.server.schemas import SessionEventInput
from omnigent.server.startup_inputs import (
    ManagedStartupInputs,
    deliver_turn_result,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.polling import poll_until_async
from tests._helpers.space_seed import published_space
from tests._helpers.statements import recorded_statements
from tests.server.helpers import register_test_runner
from tests.server.routes.test_factory_identity_sessions import (
    ALICE,
    _agent_in,
    _message,
    _project_with_identity,
    client_for,  # noqa: F401
)
from tests.server.routes.test_factory_routes import BOB
from tests.server.test_factory_lead_home_space_set import _lead_with_spaces
from tests.server.test_factory_tools import _call, _session_of, _with_tools


def _tables(statements: list[str]) -> Counter[str]:
    """How many times each table is read across *statements*, joined tables included."""
    return Counter(
        table for sql in statements for table in re.findall(r"(?:FROM|JOIN) (\w+)", sql)
    )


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
            user_authored=True,
            factory=None,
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
        "stage-edit",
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
    project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE)
    assert project is not None
    if case in {
        "revoked-author",
        "different-author-access-check-cost",
        "different-author-child-access-check-cost",
    }:
        permissions.ensure_user(opener_author)
        SqlProjectShareProvider(db_uri).grant(project, opener_author, LEVEL_EDIT, actor=ALICE)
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
                user_authored=True,
                factory=None,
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
                user_authored=True,
                factory=None,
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
            SqlProjectShareProvider(db_uri).revoke(project, opener_author, actor=ALICE)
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
        elif case == "stage-edit":
            failed, ticket = await _call(client, agent, "ticket_create", title="Draft")
            assert not failed, ticket
            tool, arguments = (
                "stages_set",
                {
                    "stages": [{"id": "draft", "name": "Draft"}, {"id": "done", "name": "Done"}],
                    "moves": {"open": "draft"},
                },
            )
        baseline: list[str] = []
        baseline_reads: int | None = None
        if case in {
            "access-check-cost",
            "different-author-access-check-cost",
            "different-author-child-access-check-cost",
        }:
            client._transport.app.state.factory_push._clock = lambda: 0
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
        elif tool == "stages_set":
            assert not result.get("isError"), result
            failed, events = await _call(client, agent, "ticket_events", ticket_id=ticket["id"])
            assert not failed, events
            assert events["data"][-1]["user_id"] == opener_author
            assert events["data"][-1]["session_id"] == session_id
        if baseline_reads is not None:
            reads = [sql for sql in statements if sql.startswith("SELECT")]
            # Every case reads the opener's item; a project grant also reads the opener's
            # grants (own and public), admin flag and project share, and the project and its
            # Lead once per access check.
            added = Counter({"conversation_items": 1})
            if case != "access-check-cost":
                added.update(
                    session_permissions=2,
                    users=1,
                    project_shares=1,
                    projects=1,
                    project_identities=1,
                )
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
            assert len(reads) == baseline_reads + added.total(), (baseline_reads, reads)
            assert _tables(reads) == _tables(baseline) + added, (baseline, reads)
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


@pytest.fixture
async def turn_session(request: pytest.FixtureRequest, client_for: Any, db_uri: str):  # noqa: F811
    client = client_for("factory")
    _with_tools(client, db_uri)
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    agent = _agent_in(db_uri, project_id)
    session_id, _ = _session_of(agent)
    store = SqlAlchemyConversationStore(db_uri)
    store.update_conversation(session_id, harness_override=request.param)
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(BOB)
    permissions.grant(BOB, session_id, LEVEL_EDIT)
    inputs = ManagedStartupInputs(store, HostRegistry())
    app = client._transport.app
    conversation = store.get_conversation(session_id)
    assert conversation is not None
    app.state.tunnel_registry = {conversation.runner_id: object()}

    class Heartbeats(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"type": "session.heartbeat"}\n\n'
            await asyncio.Future()

    async with httpx.AsyncClient(
        base_url="http://runner.example.com",
        transport=httpx.MockTransport(
            lambda request: (
                httpx.Response(200, stream=Heartbeats())
                if request.method == "GET"
                else httpx.Response(202, json={"queued": True})
            )
        ),
    ) as runner:
        case = SimpleNamespace(
            client=client,
            agent=agent,
            store=store,
            conversation=conversation,
            inputs=inputs,
            app=app,
            runner=runner,
            delivered=asyncio.Event(),
            db_uri=db_uri,
        )

        async def forward(event, author, *, person=True, context=None):
            if context is not None:
                case.conversation = store.get_conversation(session_id)
            result = await _dispatch_session_event_to_runner_impl(
                session_id,
                case.conversation,
                event,
                store,
                case.runner,
                agent_name=None,
                file_store=None,
                artifact_store=None,
                created_by=author,
                user_authored=context.user_authored if context else person,
                startup_input=context,
                native_terminal_ready=True,
                factory=app.state.factory,
            )
            return {"item_id": result.item_id, "pending_id": result.pending_id}

        case.forward = case.send = forward

        async def dispatch(context, target_id, event):
            assert target_id == session_id and context.user_id is not None
            response = await case.send(event, context.user_id, context=context)
            case.delivered.set()
            return response

        inputs.dispatch = dispatch
        try:
            yield case
        finally:
            await inputs.shutdown()
            relay = _runner_relay_tasks.get(session_id)
            _cancel_runner_relays([session_id])
            if relay is not None:
                await asyncio.gather(relay.task, return_exceptions=True)
            _relinquish_session_live_state(session_id)
            _publish_status(session_id, "idle", persist_live_status=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("turn_session", ["claude-sdk"], indirect=True)
@pytest.mark.parametrize(
    "kind",
    [
        "notification",
        "legacy-factory-delivery",
        "legacy-unattributed",
        "non-factory-peer",
        "scheduled",
    ],
)
async def test_sdk_notification_keeps_the_opening_sender(turn_session, kind: str) -> None:
    case = turn_session
    store, inputs = case.store, case.inputs
    session_id = case.conversation.id
    if kind == "non-factory-peer":
        store.set_conversation_project(session_id, None)
        case.conversation = store.get_conversation(session_id)
    await inputs.enqueue(
        session_id,
        SessionEventInput(**_message("Open the turn")),
        user_id=BOB,
        headers=Headers(),
        first=False,
        user_authored=True,
    )
    assert await inputs.deliver_pending(case.app, session_id)
    await asyncio.wait_for(case.delivered.wait(), 10)
    await poll_until_async(lambda: not inputs._drains, timeout_s=10)
    await _deliver_runner_events(
        store, session_id, [{"type": "session.status", "status": "running"}]
    )
    case.delivered.clear()
    if kind == "non-factory-peer":
        await case.forward(
            SessionEventInput(**_message("Peer agent message")), ALICE, person=False
        )
        assert store.get_conversation(session_id).labels["omnigent.turn_actor"] == ALICE
        return
    if kind == "scheduled":
        deps = FireDeps(
            scheduled_task_store=None,
            agent_store=case.app.state.agent_store,
            conversation_store=store,
            permission_store=None,
            host_store=None,
            host_registry=None,
            app_state=case.app.state,
        )
        task = ScheduledTask(
            id=uuid.uuid4().hex,
            name="Scheduled update",
            prompt="Review the current work",
            rrule="FREQ=DAILY",
            user_id=ALICE,
            agent_id=case.conversation.agent_id,
            timezone="UTC",
            created_at=0,
        )
        await _send_prompt(deps, case.conversation, case.runner, task)
    elif kind.startswith("legacy"):
        saved = await inputs.enqueue(
            session_id,
            SessionEventInput(**_message("Another person's notification")),
            user_id=ALICE,
            headers=Headers(),
            first=False,
        )
        with store._conv_session("test_setup") as session:
            item_key = (current_workspace_id(), session_id, saved.id, saved.created_at)
            row = session.get(SqlConversationItem, item_key)
            data = json.loads(row.data)
            data["startup_options"] = (
                {"factory_delivery": True} if kind == "legacy-factory-delivery" else {}
            )
            row.data = json.dumps(data)
        assert not store.get_item(session_id, saved.id).data.startup_options.user_authored
        assert await inputs.deliver_pending(case.app, session_id)
    else:
        runner_id = case.conversation.runner_id
        case.app.state.tunnel_registry = case.app.state.runner_router._registry
        register_test_runner(case.app, runner_id, harnesses=["claude-sdk"], owner=ALICE)
        case.app.state.runner_router._clients[runner_id] = case.runner

        async def routed_send(event, author, *, context):
            return await case.app.state.session_inputs.dispatch(context, session_id, event)

        case.send = routed_send
        with recorded_statements(case.db_uri, own_work_only=True) as statements:
            assert (
                await deliver_turn_result(
                    case.app,
                    inputs,
                    case.conversation,
                    "Another person's notification",
                    user_id=ALICE,
                    stable_id=uuid.uuid4().hex,
                    factory_delivery=True,
                )
                == "delivering"
            )
            await asyncio.wait_for(case.delivered.wait(), 10)
            await poll_until_async(lambda: not inputs._drains, timeout_s=10)
        project_reads = [sql for sql in statements if "FROM projects" in sql]
        assert len(project_reads) == 1, project_reads
        lead_reads = [sql for sql in statements if "FROM project_identities" in sql]
        assert len(lead_reads) == 1, lead_reads
    if kind != "scheduled":
        await asyncio.wait_for(case.delivered.wait(), 10)
    failed, ticket = await _call(
        case.client, case.agent, "ticket_create", title="Attributed SDK write"
    )
    assert not failed, ticket
    failed, events = await _call(case.client, case.agent, "ticket_events", ticket_id=ticket["id"])
    assert not failed and events["data"][0]["user_id"] == BOB, events
    failed, comment = await _call(
        case.client, case.agent, "ticket_comment", ticket_id=ticket["id"], text="SDK comment"
    )
    assert not failed, comment
    failed, events = await _call(case.client, case.agent, "ticket_events", ticket_id=ticket["id"])
    assert not failed and [event["user_id"] for event in events["data"]] == [BOB, BOB], events
    if kind == "notification":
        for author, person in ((ALICE, False), (BOB, True)):
            await _deliver_runner_events(
                store, session_id, [{"type": "session.status", "status": "idle"}]
            )
            await case.forward(
                SessionEventInput(**_message("Start the next turn")), author, person=person
            )
            await _deliver_runner_events(
                store, session_id, [{"type": "session.status", "status": "running"}]
            )
            await case.forward(
                SessionEventInput(**_message("Same user's notification")), author, person=False
            )
            failed, next_ticket = await _call(
                case.client, case.agent, "ticket_create", title="Next SDK turn"
            )
            assert not failed, next_ticket
            failed, events = await _call(
                case.client, case.agent, "ticket_events", ticket_id=next_ticket["id"]
            )
            assert not failed and events["data"][0]["user_id"] == author, events


@pytest.mark.asyncio
@pytest.mark.parametrize("turn_session", ["claude-native", "codex-native"], indirect=True)
async def test_native_non_person_input_preserves_live_turn_label(turn_session) -> None:
    case = turn_session
    session_id = case.conversation.id
    await case.forward(SessionEventInput(**_message("Open the turn")), BOB)
    await _deliver_runner_events(
        case.store, session_id, [{"type": "session.status", "status": "running"}]
    )
    await case.forward(
        SessionEventInput(**_message("Another person's notification")), ALICE, person=False
    )
    assert case.store.get_conversation(session_id).labels["omnigent.turn_actor"] == BOB
    await case.forward(SessionEventInput(**_message("Person steering")), ALICE)
    assert case.store.get_conversation(session_id).labels["omnigent.turn_actor"] == ALICE
    failed, ticket = await _call(
        case.client, case.agent, "ticket_create", title="Native label write"
    )
    assert not failed, ticket
    failed, events = await _call(case.client, case.agent, "ticket_events", ticket_id=ticket["id"])
    assert not failed and events["data"][0]["user_id"] == ALICE, events
    await _deliver_runner_events(
        case.store, session_id, [{"type": "session.status", "status": "idle"}]
    )
    await case.forward(
        SessionEventInput(**_message("Notification starts the next turn")), BOB, person=False
    )
    assert case.store.get_conversation(session_id).labels["omnigent.turn_actor"] == BOB


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("endpoint", "case"),
    [
        ("/v1/factory/mcp", "owner-opened"),
        (f"/v1/mcp/{FACTORY_MCP_SERVICE}", "owner-opened"),
        ("/v1/factory/mcp", "no-proof"),
        ("/v1/factory/mcp", "editor-opened-grant-revoked"),
        ("/v1/factory/mcp", "editor-opened-grant-revoked-no-proof"),
        ("/v1/factory/mcp", "owner-opened-shared-session"),
    ],
)
async def test_the_home_space_tool_acts_only_on_proof_the_owner_opened_the_turn(
    client_for: Any,  # noqa: F811
    db_uri: str,
    tmp_path: Path,
    endpoint: str,
    case: str,
) -> None:
    """The tool needs the verified opening input of the turn to be the owner's. With no proof
    (another replica, missing headers) it refuses rather than use the latest actor, the owner
    who posted mid-turn; a turn an editor opened is refused whether or not the proof holds."""
    client, project_id, lead, spaces = await _lead_with_spaces(client_for, db_uri, tmp_path)
    session_id, _ = _session_of(lead)
    space = published_space(spaces, owner=ALICE)
    no_proof = case.endswith("no-proof")
    editor_opened = case.startswith("editor-opened")
    author = "editor@example.com" if editor_opened else ALICE
    permissions = SqlAlchemyPermissionStore(db_uri)
    project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE)
    assert project is not None
    if editor_opened or case == "owner-opened-shared-session":
        permissions.ensure_user("editor@example.com")
        SqlProjectShareProvider(db_uri).grant(
            project, "editor@example.com", LEVEL_EDIT, actor=ALICE
        )
    store = SqlAlchemyConversationStore(db_uri)
    conversation = store.get_conversation(session_id)
    assert conversation is not None
    async with httpx.AsyncClient(
        base_url="http://runner",
        transport=httpx.MockTransport(lambda request: httpx.Response(202, json={"queued": True})),
    ) as runner:
        opening_id = await _forward_event_to_runner(
            session_id,
            conversation,
            SessionEventInput(**_message("Open the turn")),
            store,
            runner,
            created_by=author,
            user_authored=True,
            factory=None,
        )
        runtime_id = f"resp_{uuid.uuid4().hex}"
        await _deliver_runner_events(
            store,
            session_id,
            [
                {
                    "type": "response.in_progress",
                    "response": {"id": runtime_id, "model": "test"},
                    "persisted_item_id": opening_id,
                }
            ],
        )
        # The owner's message arrives mid-turn and becomes the session's latest actor.
        await _forward_event_to_runner(
            session_id,
            conversation,
            SessionEventInput(**_message("Owner input")),
            store,
            runner,
            created_by=ALICE,
            user_authored=True,
            factory=None,
        )
    if "grant-revoked" in case:
        SqlProjectShareProvider(db_uri).revoke(project, "editor@example.com", actor=ALICE)
    called = await client.post(
        endpoint,
        headers={
            **lead,
            "X-Omnigent-Session-Id": session_id,
            **({} if no_proof else {"X-Omnigent-Turn-Id": runtime_id}),
            **({} if no_proof else {"X-Omnigent-Turn-Item-Id": opening_id}),
        },
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "home_space_set", "arguments": {"space_id": space}},
        },
    )
    assert called.status_code == 200, called.text
    result = called.json()["result"]
    stored = client._transport.app.state.factory.project(project_id)
    linked = factory_settings(stored.config).get("home_space_id")
    if case == "owner-opened":
        assert not result.get("isError"), result
        assert linked == space
    else:
        assert result.get("isError"), result
        assert linked is None
