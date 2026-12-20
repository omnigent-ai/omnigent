"""Conversation content search filters by the authenticated turn actor."""

from __future__ import annotations

import asyncio
import json
import uuid
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from sqlalchemy import event, text

from omnigent.db.db_models import SqlSessionPermission, workspace_scope
from omnigent.entities import NewConversationItem
from omnigent.entities.conversation import MessageData
from omnigent.runner.tool_dispatch import dispatch_tool_locally
from omnigent.server.routes._sessions.orchestration import _forward_event_to_runner
from omnigent.server.schemas import SessionEventInput
from omnigent.spec.types import AgentSpec, LocalToolInfo
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.tools.base import ToolContext
from omnigent.tools.builtins.search_conversations import SearchConversationsTool


def _message(text: str) -> NewConversationItem:
    return NewConversationItem(
        type="message",
        response_id="response_test",
        data=MessageData(role="user", content=[{"type": "input_text", "text": text}]),
    )


def test_search_filters_permissions_before_limit(tmp_path: Path) -> None:
    store = SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'search.db'}")
    other = store.create_conversation(workspace=str(tmp_path))
    own = store.create_conversation(workspace=str(tmp_path))
    store.append(other.id, [_message("sapphire sapphire sapphire confidential")])
    store.append(own.id, [_message("sapphire authorized")])
    with store._conv_session("test_search_acl") as session:
        session.add_all(
            [
                SqlSessionPermission(
                    user_id="other@example.com", conversation_id=other.id, level=4
                ),
                SqlSessionPermission(
                    user_id="caller@example.com", conversation_id=own.id, level=4
                ),
            ]
        )
        session.commit()

    matches = store.search("sapphire", limit=1, accessible_by="caller@example.com")
    assert len(matches) == 1
    assert matches[0].data == _message("sapphire authorized").data
    assert (
        store.search("sapphire", conversation_id=other.id, accessible_by="caller@example.com")
        == []
    )

    with patch("omnigent.runtime.get_conversation_store", return_value=store):
        allowed = SearchConversationsTool().invoke(
            json.dumps({"query": "sapphire", "limit": 1}),
            ToolContext(task_id="task", agent_id="agent", caller_user_id="caller@example.com"),
        )
        denied = SearchConversationsTool().invoke(
            json.dumps({"query": "sapphire"}),
            ToolContext(task_id="task", agent_id="agent"),
        )

    assert "authorized" in allowed
    assert "confidential" not in allowed
    assert "authenticated caller" in denied


def test_search_keeps_identical_conversation_ids_in_their_workspace(tmp_path: Path) -> None:
    store = SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'workspaces.db'}")
    with workspace_scope(1):
        own = store.create_conversation(workspace=str(tmp_path))
        store.append(own.id, [_message("sapphire authorized")])
        with store._conv_session("test_search_acl") as session:
            session.add(
                SqlSessionPermission(user_id="caller@example.com", conversation_id=own.id, level=4)
            )
            session.commit()
    with workspace_scope(2):
        other = store.create_conversation(workspace=str(tmp_path), conversation_id=own.id)
        store.append(other.id, [_message("sapphire confidential")])
        with store._conv_session("test_search_acl") as session:
            session.add(
                SqlSessionPermission(
                    user_id="other@example.com", conversation_id=other.id, level=4
                )
            )
            session.commit()

    with workspace_scope(1):
        matches = store.search("sapphire", limit=1, accessible_by="caller@example.com")

    assert len(matches) == 1
    assert matches[0].data == _message("sapphire authorized").data


def test_search_prefetches_permissions_from_separate_database(tmp_path: Path) -> None:
    store = SqlAlchemyConversationStore(
        f"sqlite:///{tmp_path / 'metadata.db'}",
        conversation_storage_location=f"sqlite:///{tmp_path / 'conversations.db'}",
    )
    # Denied matches rank first, so each window of two candidates is all denied
    # at first. The search must continue past those windows to find the grants.
    denied = [store.create_conversation(workspace=str(tmp_path)) for _ in range(3)]
    allowed = [store.create_conversation(workspace=str(tmp_path)) for _ in range(3)]
    for conversation in denied:
        store.append(conversation.id, [_message("sapphire sapphire sapphire confidential")])
    for conversation in allowed:
        store.append(conversation.id, [_message("sapphire authorized")])
    with store._session("test_search_acl") as session:
        session.add_all(
            [
                SqlSessionPermission(
                    user_id="caller@example.com", conversation_id=conversation.id, level=4
                )
                for conversation in allowed
            ]
        )
        session.commit()

    expected = [_message("sapphire authorized").data]
    with patch("omnigent.stores.conversation_store.sqlalchemy_store._SEARCH_CANDIDATE_WINDOW", 2):
        one = store.search("sapphire", limit=1, accessible_by="caller@example.com")
        two = store.search("sapphire", limit=2, accessible_by="caller@example.com")
        every = store.search("sapphire", limit=10, accessible_by="caller@example.com")
        scoped = store.search(
            "sapphire", conversation_id=denied[0].id, accessible_by="caller@example.com"
        )
        # The two top-ranked candidates are denied, so a search capped there finds nothing.
        with patch(
            "omnigent.stores.conversation_store.sqlalchemy_store._SEARCH_MAX_CANDIDATES", 2
        ):
            capped = store.search("sapphire", limit=1, accessible_by="caller@example.com")
            # A scoped search ranks only its own conversation, so the cap is not reached.
            scoped_allowed = store.search(
                "sapphire", conversation_id=allowed[0].id, accessible_by="caller@example.com"
            )

    assert capped == []
    assert [item.data for item in scoped_allowed] == expected
    assert [item.data for item in one] == expected
    assert [item.data for item in two] == expected * 2
    assert [item.data for item in every] == expected * 3
    assert scoped == []


def test_search_item_lookups_probe_primary_key_without_sql_functions(tmp_path: Path) -> None:
    store = SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'plan.db'}")
    conversation = store.create_conversation(workspace=str(tmp_path))
    store.append(conversation.id, [_message("sapphire authorized")])
    with store._conv_session("test_search_acl") as session:
        session.add(
            SqlSessionPermission(
                user_id="caller@example.com", conversation_id=conversation.id, level=4
            )
        )
        session.commit()

    captured: list[tuple[str, object]] = []

    def capture(conn, cursor, statement, parameters, context, executemany) -> None:
        captured.append((statement, parameters))

    event.listen(store._conv_engine, "before_cursor_execute", capture)
    try:
        store.search("sapphire", limit=1, accessible_by="caller@example.com")
    finally:
        event.remove(store._conv_engine, "before_cursor_execute", capture)

    # SQLite-only function calls are avoided so older SQLite builds work.
    assert all("unhex" not in statement.lower() for statement, _ in captured)
    # The ranked match is evaluated once, with a limit and no offset paging.
    candidate_queries = [s for s, _ in captured if "conversation_items_fts" in s]
    assert len(candidate_queries) == 1
    assert "LIMIT" in candidate_queries[0] and "OFFSET" not in candidate_queries[0]
    item_plans = []
    with store._conv_session("test_search_acl") as session:
        for statement, parameters in captured:
            if (
                statement.lstrip().upper().startswith("SELECT")
                and "conversation_items" in statement
            ):
                rows = (
                    session.connection()
                    .exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters)
                    .all()
                )
                item_plans.append(" | ".join(str(row) for row in rows))
    # The item lookups must bind the full primary key rather than only workspace_id.
    assert item_plans
    assert all("SCAN conversation_items" not in plan for plan in item_plans)
    assert any("(workspace_id=? AND conversation_id=? AND id=?)" in plan for plan in item_plans)


def test_search_matches_dashed_and_legacy_fts_ids(tmp_path: Path) -> None:
    store = SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'search-ids.db'}")
    conversation = store.create_conversation(workspace=str(tmp_path))
    dashed = store.append(conversation.id, [_message("sapphire dashed")])[0]
    legacy = store.append(conversation.id, [_message("emerald legacy")])[0]
    with store._conv_session("test_search_fts_ids") as session:
        session.add(
            SqlSessionPermission(
                user_id="caller@example.com", conversation_id=conversation.id, level=4
            )
        )
        session.execute(
            text(
                "UPDATE conversation_items_fts SET item_id = :new_item_id, "
                "conversation_id = :new_conversation_id "
                "WHERE item_id = :item_id AND conversation_id = :conversation_id"
            ),
            [
                {
                    "new_item_id": str(uuid.UUID(dashed.id)),
                    "new_conversation_id": str(uuid.UUID(conversation.id)),
                    "item_id": dashed.id,
                    "conversation_id": conversation.id,
                },
                {
                    "new_item_id": f"msg_{legacy.id}",
                    "new_conversation_id": f"conv_{conversation.id}",
                    "item_id": legacy.id,
                    "conversation_id": conversation.id,
                },
            ],
        )
        session.commit()

    assert [item.id for item in store.search("sapphire", accessible_by="caller@example.com")] == [
        dashed.id
    ]
    assert [item.id for item in store.search("emerald", accessible_by="caller@example.com")] == [
        legacy.id
    ]
    # A scoped search finds its conversation under either stored spelling.
    for query, item in (("sapphire", dashed), ("emerald", legacy)):
        scoped = store.search(
            query, conversation_id=conversation.id, accessible_by="caller@example.com"
        )
        assert [found.id for found in scoped] == [item.id]


def test_search_non_fts_branch_filters_before_limit(tmp_path: Path) -> None:
    store = SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'search-fallback.db'}")
    allowed = store.create_conversation(workspace=str(tmp_path))
    denied = store.create_conversation(workspace=str(tmp_path))
    store.append(allowed.id, [_message("sapphire authorized")])
    store.append(denied.id, [_message("sapphire confidential")])
    with store._conv_session("test_search_acl") as session:
        session.add(
            SqlSessionPermission(user_id="caller@example.com", conversation_id=allowed.id, level=4)
        )
        session.commit()

    with patch(
        "omnigent.stores.conversation_store.sqlalchemy_store._supports_fts5", return_value=False
    ):
        matches = store.search("sapphire", limit=1, accessible_by="caller@example.com")
    assert [item.data for item in matches] == [_message("sapphire authorized").data]


def test_runner_local_dispatch_preserves_authenticated_caller(tmp_path: Path) -> None:
    captured_contexts = []
    agent_spec = AgentSpec(
        spec_version=1,
        name="agent",
        local_tools=[
            LocalToolInfo(name="local_search", language="python", path="tools/search.py")
        ],
    )

    def capture_tool(_name: str, _args: str, context: ToolContext) -> str:
        captured_contexts.append(context)
        return "ok"

    async def dispatch() -> str:
        async with httpx.AsyncClient(
            base_url="http://runner.test",
            transport=httpx.MockTransport(lambda _request: httpx.Response(200)),
        ) as client:
            return await dispatch_tool_locally(
                tool_name="local_search",
                call_id="call-1",
                arguments="{}",
                response_id="response-1",
                harness_client=client,
                agent_spec=agent_spec,
                conversation_id="conversation-1",
                caller_user_id="caller@example.com",
                local_tool_workdir=tmp_path,
            )

    with patch("omnigent.runner.tool_dispatch.ToolManager") as manager_type:
        manager_type.return_value.call_tool.side_effect = capture_tool
        assert asyncio.run(dispatch()) == "ok"

    assert [ctx.caller_user_id for ctx in captured_contexts] == ["caller@example.com"]


def test_forward_event_sends_only_authenticated_caller_to_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'forward.db'}")
    conversation = store.create_conversation(workspace=str(tmp_path), title="Existing title")
    posted_bodies = []

    def capture_request(request: httpx.Request) -> httpx.Response:
        posted_bodies.append(json.loads(request.content))
        return httpx.Response(202)

    async def forward(created_by: str | None) -> None:
        async with httpx.AsyncClient(
            base_url="http://runner.test", transport=httpx.MockTransport(capture_request)
        ) as client:
            await _forward_event_to_runner(
                conversation.id,
                conversation,
                SessionEventInput(
                    type="message",
                    data={"role": "user", "content": [{"type": "input_text", "text": "Hello"}]},
                ),
                store,
                client,
                created_by=created_by,
                user_authored=True,
                factory=None,
            )

    # A multi-user server forwards no caller for a turn without an actor.
    monkeypatch.delenv("OMNIGENT_LOCAL_SINGLE_USER", raising=False)
    asyncio.run(forward("caller@example.com"))
    asyncio.run(forward(None))
    # A single-user server's attribution has no actor, yet its user is the caller.
    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "1")
    asyncio.run(forward(None))

    assert posted_bodies[0]["caller_user_id"] == "caller@example.com"
    assert "caller_user_id" not in posted_bodies[1]
    assert posted_bodies[2]["caller_user_id"] == "local"
