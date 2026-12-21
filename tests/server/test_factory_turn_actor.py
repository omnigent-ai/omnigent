"""Factory attribution accepts only the active turn's persisted user input."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Callable
from dataclasses import asdict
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
from omnigent.harnesses.claude_native import bridge as claude_bridge
from omnigent.harnesses.claude_native import forwarder as claude_forwarder
from omnigent.harnesses.claude_native.input_completion import ClaudeInputBoundaries
from omnigent.harnesses.codex_native import bridge as codex_bridge
from omnigent.harnesses.codex_native import forwarder as codex_forwarder
from omnigent.inner.executor import NativeTurnAcceptance
from omnigent.mcp_selection import FACTORY_MCP_SERVICE
from omnigent.native._native_post_delivery import post_external_session_status
from omnigent.runtime import pending_inputs
from omnigent.server.auth import LEVEL_EDIT
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.host_registry import HostRegistry
from omnigent.server.routes._sessions.common import (
    _runner_relay_tasks,
    _session_active_response_cache,
    _session_forwarded_input_ids,
    _session_native_response_opener_cache,
    _session_response_opener_cache,
)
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
    StartupInputContext,
    deliver_turn_result,
)
from omnigent.spec.types import AgentSpec, ExecutorSpec, MCPServerConfig
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests._helpers.polling import poll_until_async
from tests._helpers.space_seed import published_space
from tests._helpers.statements import recorded_statements
from tests.harnesses.claude_native.forwarder.test_input_completion import (
    append as append_transcript,
)
from tests.runner.conftest import (
    _drain_session_event_queue,
    _FakeProcessManager,
    _ScriptedHarnessClient,
    _sse,
)
from tests.runner.test_comment_relay import _launch_bridged, _switch_app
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
    *,
    runner: httpx.AsyncClient | None = None,
    post_interceptor: Callable[[httpx.Request], httpx.Response | None] | None = None,
) -> None:
    payload = "".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n"

    async def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and runner is not None:
            if post_interceptor is not None:
                intercepted = post_interceptor(request)
                if intercepted is not None:
                    return intercepted
            return await runner.post(request.url.path, json=json.loads(request.content))
        return httpx.Response(200, text=payload, headers={"content-type": "text/event-stream"})

    async with httpx.AsyncClient(
        base_url="http://runner",
        transport=httpx.MockTransport(respond),
    ) as relay_runner:
        await _relay_runner_stream_once(session_id, relay_runner, store)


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


@pytest.mark.asyncio
@pytest.mark.parametrize("turn_session", ["claude-native"], indirect=True)
async def test_legacy_native_status_keeps_the_snapshot_response(turn_session) -> None:
    case = turn_session
    session_id = case.conversation.id
    await _deliver_runner_events(
        case.store,
        session_id,
        [
            {"type": "response.in_progress", "response": {"id": "previous_delivery"}},
            {"type": "session.status", "status": "running"},
        ],
    )
    await case.forward(SessionEventInput(**_message("Continue the native turn")), BOB)
    await _deliver_runner_events(
        case.store,
        session_id,
        [
            {"type": "response.created", "response": {"id": "legacy_delivery"}},
            {"type": "response.in_progress", "response": {"id": "legacy_delivery"}},
            {"type": "session.status", "status": "running"},
        ],
    )
    snapshot = await case.client.get(f"/v1/sessions/{session_id}")
    assert snapshot.status_code == 200, snapshot.text
    assert snapshot.json()["active_response_id"] == "legacy_delivery"


@pytest.mark.asyncio
@pytest.mark.parametrize("turn_session", ["claude-native", "codex-native"], indirect=True)
async def test_native_factory_writes_keep_the_opening_sender(
    turn_session, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    case = turn_session
    client, agent, store, conversation = case.client, case.agent, case.store, case.conversation
    session_id, harness = conversation.id, conversation.harness_override
    inputs, delivery_app = case.inputs, case.app
    enabled_owners = {ALICE, BOB}

    class OwnerFlags(FeatureFlags):
        def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
            return (
                user_id in enabled_owners
                if feature is Feature.FACTORY
                else super().enabled_for(feature, user_id)
            )

    delivery_app.state.feature_flags = OwnerFlags(
        delivery_app.state.feature_flags.enabled_features
    )
    spec = AgentSpec(
        spec_version=1,
        executor=ExecutorSpec(type="omnigent", config={"harness": harness}),
        mcp_servers=[MCPServerConfig(name=FACTORY_MCP_SERVICE, transport="registry")],
    )

    class EarlyRunningHarness(_ScriptedHarnessClient):
        reject = False

        def stream(self, *args, **kwargs):
            if self.reject:
                self._sse_frames[:] = [
                    self._sse_frames[0],
                    _sse(
                        {
                            "type": "response.failed",
                            "response": {
                                "id": "delivery_rejected",
                                "status": "failed",
                                "error": {
                                    "message": "Terminal dialog blocks input",
                                    "undelivered": True,
                                },
                            },
                        }
                    ),
                ]
            elif len(self.posted_bodies) == 1:
                runner_app.state.session_resource_registry._session_status_publisher(
                    session_id, "running"
                )
            return super().stream(*args, **kwargs)

    fake_harness = EarlyRunningHarness([])
    transcript = tmp_path / "transcript.jsonl"
    boundaries = ClaudeInputBoundaries()
    tool_headers: list[dict[str, str]] = []
    acknowledgements: list[dict[str, Any]] = []
    fail_next_acknowledgement = False
    reject_acknowledgements = False

    def intercept_acknowledgement(request: httpx.Request) -> httpx.Response | None:
        nonlocal fail_next_acknowledgement
        payload = json.loads(request.content)
        assert payload["type"] == "native_turn_opener_receipt", payload
        assert request.extensions["timeout"] == dict.fromkeys(
            ("connect", "read", "write", "pool"), 5.0
        )
        acknowledgements.append(payload)
        if reject_acknowledgements:
            return httpx.Response(422)
        if fail_next_acknowledgement:
            fail_next_acknowledgement = False
            if harness == "claude-native":
                raise httpx.ReadTimeout("Acknowledgement timed out", request=request)
            return httpx.Response(503)
        return None

    async def capture_tool_headers(request: httpx.Request) -> None:
        if request.method != "POST":
            return
        payload = json.loads(request.content)
        if payload.get("type") == "external_conversation_item":
            case.receipt_payload = payload
            case.receipt_headers = {
                "X-Omnigent-Turn-Id": request.headers.get("X-Omnigent-Turn-Id", "")
            }
        if payload.get("method") == "tools/call":
            tool_headers.append(
                {
                    key: value
                    for key, value in request.headers.items()
                    if key.startswith("x-omnigent-turn-")
                }
            )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=client._transport.app),
        base_url="http://server.example.com",
        headers=agent,
        event_hooks={"request": [capture_tool_headers]},
    ) as server:
        runner_app = _switch_app(
            tmp_path,
            server,
            {conversation.agent_id: spec},
            process_manager=_FakeProcessManager(fake_harness),
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=runner_app), base_url="http://runner.example.com"
        ) as runner:
            case.runner = runner
            await _launch_bridged(runner, session_id)
            bridge_dir = (
                claude_bridge.bridge_dir_for_bridge_id(session_id)
                if harness == "claude-native"
                else codex_bridge.bridge_dir_for_bridge_id(session_id)
            )

            async def relay_events() -> None:
                await _deliver_runner_events(
                    store,
                    session_id,
                    _drain_session_event_queue(
                        runner_app.state.session_event_queues.get(session_id)
                    ),
                    runner=runner,
                    post_interceptor=intercept_acknowledgement,
                )

            async def status(value: str, turn: str, *, pane: bool = False) -> None:
                if pane or (harness == "claude-native" and value == "running"):
                    runner_app.state.session_resource_registry._session_status_publisher(
                        session_id, value
                    )
                    await relay_events()
                elif harness == "claude-native":
                    await post_external_session_status(
                        server,
                        session_id=session_id,
                        status=value,
                        response_id=f"native_{turn}",
                        turn_completed=True if value == "idle" else None,
                    )
                else:
                    assert await codex_forwarder._post_turn_status_edge(
                        server,
                        session_id,
                        codex_forwarder._CodexTurnStatusEdge(
                            status=value,
                            turn_id=turn,
                            source={
                                "running": "turn/started",
                                "idle": "turn/completed",
                                "failed": "turn/failed",
                            }[value],
                        ),
                    )

            async def send(
                text: str,
                author: str,
                turn: str,
                *,
                person: bool = True,
                context: StartupInputContext | None = None,
            ) -> dict[str, Any]:
                native_response = f"codex_{turn}"
                fake_harness._sse_frames[:] = [
                    _sse({"type": "response.created", "response": {"id": f"delivery_{turn}"}}),
                    _sse({"type": "response.in_progress", "response": {"id": f"delivery_{turn}"}}),
                    _sse(
                        {
                            "type": "response.completed",
                            "response": {"id": f"delivery_{turn}", "status": "completed"},
                            **(
                                {
                                    "native_acceptance": asdict(
                                        NativeTurnAcceptance(session_id, "thread", native_response)
                                    )
                                }
                                if harness == "codex-native"
                                else {}
                            ),
                        }
                    ),
                ]
                event = SessionEventInput(**_message(text))
                if context:
                    event.data["stable_id"] = context.input_id
                result = await case.forward(event, author, person=person, context=context)
                await poll_until_async(
                    lambda: session_id not in runner_app.state.active_turns,
                    timeout_s=10,
                )
                await relay_events()
                return result

            async def mirror(text: str, turn: str) -> None:
                if harness == "claude-native":
                    offset = append_transcript(transcript, "user", text)
                    [item] = claude_bridge.read_transcript_items_from_offset(
                        transcript, offset, start_line=0, agent_name="Claude"
                    ).items
                    await claude_forwarder._post_external_conversation_item(
                        server,
                        session_id=session_id,
                        item=item,
                        input_boundaries=boundaries,
                    )
                else:
                    assert await codex_forwarder._post_user_message(
                        server,
                        session_id,
                        {"turnId": turn},
                        {
                            "id": f"input-{text}",
                            "type": "userMessage",
                            "content": [{"type": "text", "text": text}],
                        },
                    )
                await relay_events()

            async def tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
                result = await asyncio.to_thread(
                    claude_bridge._handle_mcp_request,
                    "tools/call",
                    {"name": f"{FACTORY_MCP_SERVICE}__{name}", "arguments": arguments},
                    bridge_dir,
                )
                assert not result.get("isError"), result
                return json.loads(result["content"][0]["text"])

            case.send = lambda event, author, **options: send(
                event.data["content"][0]["text"], author, case.queued_turn, **options
            )
            try:
                fake_harness.reject = True
                await send("Rejected person input", ALICE, "rejected")
                fake_harness.reject = False
                case.queued_turn = "first"
                await inputs.enqueue(
                    session_id,
                    SessionEventInput(**_message("Open the native turn")),
                    user_id=BOB,
                    headers=Headers(),
                    user_authored=True,
                )
                assert await inputs.deliver_pending(delivery_app, session_id)
                await asyncio.wait_for(case.delivered.wait(), 10)
                case.delivered.clear()
                await status("running", "first")
                await mirror("Open the native turn", "first")
                await send("Mid-turn editor input", ALICE, "first")
                saved_ids = list(_session_forwarded_input_ids.get(session_id, ()))
                await mirror("Mid-turn editor input", "first")
                # A mirror without an opener header must not evict saved-input proof.
                assert list(_session_forwarded_input_ids.get(session_id, ())) == saved_ids
                ticket = await tool("ticket_create", {"title": "Attributed native write"})
                await tool("ticket_comment", {"ticket_id": ticket["id"], "text": "Native comment"})
                failed, events = await _call(
                    client, agent, "ticket_events", ticket_id=ticket["id"]
                )
                assert not failed, events
                assert [event["user_id"] for event in events["data"]] == [BOB, BOB], tool_headers
                assert tool_headers[-1].get("x-omnigent-turn-item-id"), tool_headers
                previous_response = _session_active_response_cache[session_id]
                await status("idle", "first", pane=harness == "claude-native")
                assert session_id not in _session_active_response_cache
                assert session_id not in _session_response_opener_cache
                await status("running", "unsubmitted", pane=True)
                await tool(
                    "ticket_comment", {"ticket_id": ticket["id"], "text": "Unsubmitted wake"}
                )
                failed, events = await _call(
                    client, agent, "ticket_events", ticket_id=ticket["id"]
                )
                assert not failed and events["data"][-1]["user_id"] == ALICE, events
                assert _session_active_response_cache[session_id] != previous_response
                await status("idle", "unsubmitted", pane=True)
                await send("Peer agent message", ALICE, "second", person=False)
                await mirror("Peer agent message", "second")
                notification = await tool("ticket_create", {"title": "Early notification write"})
                failed, events = await _call(
                    client, agent, "ticket_events", ticket_id=notification["id"]
                )
                assert not failed and events["data"][0]["user_id"] == ALICE, events
                await status("running", "second")
                assert _session_response_opener_cache.get(session_id) is None
                active_response = _session_active_response_cache[session_id]
                assert _session_native_response_opener_cache[session_id] == (active_response, None)
                await send("Delayed earlier receipt", BOB, "second")
                await status("idle", "second")
                await send("Start a follow-up", BOB, "third")
                async with asyncio.TaskGroup() as writes:
                    before_status = writes.create_task(
                        tool("ticket_create", {"title": "Before running"})
                    )
                    with pytest.raises(TimeoutError):
                        await asyncio.wait_for(asyncio.shield(before_status), 0.1)
                    await mirror("Start a follow-up", "third")
                    retry = await server.post(
                        f"/v1/sessions/{session_id}/events",
                        json=case.receipt_payload,
                        headers=case.receipt_headers,
                    )
                    assert retry.status_code == 202, retry.text
                    assert retry.headers.get("X-Omnigent-Turn-Pending-Item-Id")
                    # Two eligible people can be mirrored before the running edge arrives.
                    third_headers = dict(case.receipt_headers)
                    await send("Another person's steering", ALICE, "third")
                    steering = await server.post(
                        f"/v1/sessions/{session_id}/events",
                        headers=third_headers,
                        json={
                            "type": "external_conversation_item",
                            "data": {
                                "item_type": "message",
                                "item_data": _message("Another person's steering")["data"],
                                "response_id": third_headers["X-Omnigent-Turn-Id"],
                                "source_id": "followup-steering-input",
                            },
                        },
                    )
                    assert steering.status_code == 202, steering.text
                    assert steering.headers.get("X-Omnigent-Turn-Pending-Item-Id")
                    assert steering.json()["item_id"] != retry.json()["item_id"]
                    after_status = writes.create_task(
                        tool("ticket_create", {"title": "Before status acknowledgement"})
                    )
                    with pytest.raises(TimeoutError):
                        await asyncio.wait_for(asyncio.shield(after_status), 0.1)
                    acknowledged_before = len(acknowledgements)
                    fail_next_acknowledgement = True
                    await status("running", "third", pane=True)
                    assert len(acknowledgements) == acknowledged_before + 1
                    assert not before_status.done() and not after_status.done()
                    enabled_owners.remove(ALICE)
                    assert delivery_app.state.factory.enabled_for(BOB)
                    assert not delivery_app.state.factory.enabled_for(ALICE)
                    assert delivery_app.state.factory.may_be_enabled()
                    await status("running", "third", pane=True)
                    assert len(acknowledgements) == acknowledged_before + 1
                    enabled_owners.add(ALICE)
                    await status("running", "third", pane=True)
                    assert len(acknowledgements) == acknowledged_before + 2
                    assert acknowledgements[-1] == acknowledgements[-2]
                    assert acknowledgements[-1]["persisted_item_id"] == retry.json()["item_id"]
                    await status("running", "third", pane=True)
                    assert len(acknowledgements) == acknowledged_before + 2
                    third_response = _session_active_response_cache[session_id]
                    replayed = await server.post(
                        f"/v1/sessions/{session_id}/events",
                        headers={"X-Omnigent-Turn-Id": active_response},
                        json={
                            "type": "external_conversation_item",
                            "data": {
                                "item_type": "message",
                                "item_data": _message("Delayed earlier receipt")["data"],
                                "response_id": active_response,
                                "source_id": "delayed-earlier-input",
                            },
                        },
                    )
                    assert replayed.status_code == 202, replayed.text
                    assert _session_active_response_cache[session_id] == third_response
                after_receipt = await tool("ticket_create", {"title": "After late receipt"})
                for followup in (before_status.result(), after_status.result(), after_receipt):
                    failed, events = await _call(
                        client, agent, "ticket_events", ticket_id=followup["id"]
                    )
                    assert not failed and events["data"][0]["user_id"] == BOB, events
                await status("failed", "third")
                terminal_events = _drain_session_event_queue(
                    runner_app.state.session_event_queues.get(session_id)
                )
                assert not any(
                    event.get("type") == "response.completed" for event in terminal_events
                ), terminal_events
                await send("Input for an older runner", BOB, "unsupported")
                await mirror("Input for an older runner", "unsupported")
                acknowledged_before = len(acknowledgements)
                reject_acknowledgements = True
                caplog.clear()
                with caplog.at_level(logging.DEBUG, logger="omnigent.server.routes.sessions"):
                    await status("running", "unsupported", pane=True)
                    assert len(acknowledgements) == acknowledged_before + 1
                    await status("running", "unsupported", pane=True)
                    assert len(acknowledgements) == acknowledged_before + 1
                acknowledgement_logs = [
                    record for record in caplog.records if "native opener" in record.getMessage()
                ]
                assert [record.levelno for record in acknowledgement_logs] == [logging.DEBUG]
                assert "422" in acknowledgement_logs[0].getMessage()
                reject_acknowledgements = False
                await status("failed", "unsupported")
                await send("Unverified person input", BOB, "fourth")
                await status("running", "fourth")
                pending_inputs.mark_uncertain(session_id)
                await mirror("Unverified person input", "fourth")
                case.queued_turn = "fourth"
                assert (
                    await deliver_turn_result(
                        delivery_app,
                        inputs,
                        conversation,
                        "Another person's notification",
                        user_id=ALICE,
                        stable_id=uuid.uuid4().hex,
                        factory_delivery=True,
                    )
                    == "delivering"
                )
                await asyncio.wait_for(case.delivered.wait(), 10)
                await tool(
                    "ticket_comment", {"ticket_id": ticket["id"], "text": "Unverified receipt"}
                )
                failed, events = await _call(
                    client, agent, "ticket_events", ticket_id=ticket["id"]
                )
                assert not failed and events["data"][-1]["user_id"] == BOB, events
                assert tool_headers[-1] == {}, tool_headers
            finally:
                await runner.delete(f"/v1/sessions/{session_id}")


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
    if editor_opened or case == "owner-opened-shared-session":
        permissions.ensure_user("editor@example.com")
        permissions.grant("editor@example.com", session_id, LEVEL_EDIT)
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
        permissions.revoke("editor@example.com", session_id)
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
