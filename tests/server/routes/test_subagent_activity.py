"""Lifecycle notices remain named, ordered, and idempotent across native delivery races."""

from typing import Any
from unittest.mock import Mock

import pytest
from sqlalchemy import event

from omnigent.entities import MessageData, NewConversationItem
from omnigent.server.routes._sessions.orchestration import (
    _persist_external_conversation_item,
    _persist_external_conversation_items,
)
from omnigent.server.schemas import SessionEventInput
from omnigent.server.subagent_activity import (
    claude_subagent_completion_markers,
    record_subagent_activity,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore


@pytest.mark.parametrize("explicit_turn", [False, True])
@pytest.mark.asyncio
async def test_lifecycle_publishes_once_per_child_turn(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, explicit_turn: bool
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    parent = store.create_conversation()
    child = store.create_conversation(parent_conversation_id=parent.id, title="researcher:Audit")
    publish = Mock()
    monkeypatch.setattr("omnigent.server.subagent_activity.session_stream.publish", publish)
    await record_subagent_activity(child.id, "delegated", store, parent_id="wrong-parent")
    await record_subagent_activity(child.id, "returned", store)
    assert store.list_items(parent.id).data == []
    for _ in range(2):
        await record_subagent_activity(child.id, "delegated", store)
    for turn_id in ("first", "second"):
        store.append(
            child.id,
            [
                NewConversationItem(
                    type="message",
                    response_id=turn_id,
                    data=MessageData(
                        role="assistant",
                        agent="Claude",
                        content=[{"type": "output_text", "text": "Done"}],
                    ),
                )
            ],
        )
        for _ in range(2):
            await record_subagent_activity(
                child.id, "returned", store, turn_id=turn_id if explicit_turn else None
            )
    items = store.list_items(parent.id).data
    assert [item.data.event_type for item in items] == [
        "session.subagent.delegated",
        "session.subagent.returned",
        "session.subagent.returned",
    ]
    assert publish.call_count == 3
    for call, item in zip(publish.call_args_list, items, strict=True):
        assert call.args[0] == parent.id
        assert call.args[1]["type"] == "response.output_item.done"
        assert call.args[1]["item"]["id"] == item.id
        assert item.data.resource_id == child.id
        assert item.data.resource == {"title": "Audit"}


@pytest.mark.asyncio
async def test_side_chat_child_records_no_lifecycle_notices(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    parent = store.create_conversation()
    child = store.create_conversation(
        parent_conversation_id=parent.id,
        labels={"omnigent.codex_native.agent_nickname": "Side chat"},
    )
    publish = Mock()
    monkeypatch.setattr("omnigent.server.subagent_activity.session_stream.publish", publish)
    await record_subagent_activity(child.id, "delegated", store)
    await record_subagent_activity(child.id, "returned", store, turn_id="t1")
    assert store.list_items(parent.id).data == []
    publish.assert_not_called()


def _message(text: str) -> dict[str, Any]:
    return {"role": "user", "is_meta": True, "content": [{"type": "input_text", "text": text}]}


@pytest.mark.parametrize(
    "text,expected",
    [
        ("", []),
        ("<task-notification>" * 10, []),
        (
            "prefix</task-notification><task-notification>\n"
            "<task-id> agent-1 </task-id>\n<status>completed</status>\n"
            "</task-notification>suffix",
            [("agent-1", {"kind": "task", "status": "completed"})],
        ),
        (
            "<task-notification><task-id>agent-1</task-id><status>completed</status>"
            "</task-notification><task-notification>"
            "<tool-use-id>tool-1</tool-use-id><status>killed</status>"
            "</task-notification><task-notification>unfinished",
            [
                ("agent-1", {"kind": "task", "status": "completed"}),
                ("tool-1", {"kind": "call", "status": "cancelled"}),
            ],
        ),
        (
            "<task-notification><task-id>agent-1</task-id><status>failed</status>"
            "<task-notification><tool-use-id>tool-1</tool-use-id>"
            "</task-notification><task-id>outside</task-id></task-notification>",
            [
                ("agent-1", {"kind": "task", "status": "failed"}),
                ("tool-1", {"kind": "call", "status": "failed"}),
            ],
        ),
        (
            "<task-notification></task-notification><task-notification>"
            "<task-id>agent-1</task-id><status>running</status></task-notification>",
            [],
        ),
        (
            "<task-notification><task-id>agent-1</task-id><status>completed</status>"
            "</task-notification><task-notification>"
            "<task-id>agent-1</task-id><status>failed</status></task-notification>",
            [("agent-1", {"kind": "task", "status": "failed"})],
        ),
        (
            "<task-notification extra><task-id>agent-1</task-id>"
            "<status>completed</status></task-notification>",
            [],
        ),
    ],
    ids=["empty", "unclosed", "multiline", "adjacent", "nested", "nonterminal", "repeat", "exact"],
)
def test_claude_completion_notification_envelopes(
    text: str, expected: list[tuple[str, dict[str, str]]]
) -> None:
    item = NewConversationItem(
        type="message", response_id="turn", data=MessageData(**_message(text))
    )
    markers = claude_subagent_completion_markers(item)
    assert [(marker.data.resource_id, marker.data.resource) for marker in markers] == expected


@pytest.mark.parametrize("opening_count", [100, 4000])
def test_unclosed_task_notifications_use_one_delimiter_search(
    opening_count: int,
) -> None:
    searches: list[tuple[str, int]] = []

    class CountedText(str):
        def find(self, sub: str, start: int = 0, end: int | None = None) -> int:
            searches.append((sub, start))
            return super().find(sub, start, len(self) if end is None else end)

    text = CountedText("<task-notification>" * opening_count)
    item = NewConversationItem(
        type="message", response_id="turn", data=MessageData(**_message(text))
    )
    assert claude_subagent_completion_markers(item) == []
    assert searches == [
        ("<task-notification>", 0),
        ("</task-notification>", len("<task-notification>")),
    ]


@pytest.mark.parametrize(
    "late,batched", [(False, False), (False, True), (True, False), (True, True)]
)
@pytest.mark.parametrize(
    "data,return_id,expected",
    [
        ({"call_id": "tool-1", "output": "Done"}, "agent-1", "completed"),
        (_message('<agent-message from="reviewer">Done</agent-message>'), "agent-1", "completed"),
        (
            _message(
                "<task-notification><task-id>agent-1</task-id><status>completed</status>"
                "</task-notification>"
            ),
            None,
            "completed",
        ),
        (
            _message(
                "<task-notification><tool-use-id>tool-1</tool-use-id><status>failed</status>"
                "</task-notification>"
            ),
            None,
            "failed",
        ),
        (
            {"call_id": "tool-1", "output": "Async agent launched successfully. agentId: agent-1"},
            None,
            None,
        ),
        ({"call_id": "tool-1", "output": '{"status":"failed","agentId":"agent-1"}'}, None, None),
        (_message('<teammate-message teammate_id="reviewer">Hi</teammate-message>'), None, None),
    ],
    ids=["tool", "handback", "notification", "failure", "launch", "unconfirmed", "chatter"],
)
@pytest.mark.asyncio
async def test_claude_completion_survives_retries_and_late_child_discovery(
    db_uri: str,
    data: dict[str, Any],
    return_id: str | None,
    expected: str | None,
    late: bool,
    batched: bool,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    parent = store.create_conversation()

    async def register_child() -> str:
        child = store.create_conversation(
            parent_conversation_id=parent.id, title="Explore:agent-1"
        )
        store.set_labels(
            child.id,
            {
                "omnigent.claude_native.subagent_id": "agent-1",
                "omnigent.claude_native.tool_use_id": "tool-1",
                "omnigent.claude_native.description": "Inspect authentication",
            },
        )
        await record_subagent_activity(child.id, "delegated", store)
        return child.id

    child_id = None if late else await register_child()
    item_type = "function_call_output" if "call_id" in data else "message"
    body = SessionEventInput(
        type="external_conversation_item",
        data={
            "source_id": "result",
            "response_id": "parent-turn",
            "item_type": item_type,
            "item_data": data,
            "subagent_return_id": return_id,
        },
    )

    async def deliver() -> None:
        if batched:
            await _persist_external_conversation_items(parent.id, [body], store)
        else:
            await _persist_external_conversation_item(parent.id, parent, body, store)

    if late and expected:

        def fail_marker_write(conn, cursor, statement, parameters, context, executemany):
            if statement.startswith("INSERT") and "session.subagent.completion-observed" in str(
                parameters
            ):
                raise RuntimeError("marker write failed")

        event.listen(store._conv_engine, "after_cursor_execute", fail_marker_write)
        try:
            with pytest.raises(RuntimeError, match="marker write failed"):
                await deliver()
        finally:
            event.remove(store._conv_engine, "after_cursor_execute", fail_marker_write)
        assert store.list_items(parent.id).data == []
    for _ in range(2):
        await deliver()
    [persisted] = store.list_items(parent.id, type=item_type).data
    assert persisted.data.subagent_return_id == return_id
    if late:
        # Reconciliation must work even when completion is outside the latest history page.
        store.append(
            parent.id,
            [
                NewConversationItem(
                    type="message",
                    response_id=f"update-{i}",
                    data=MessageData(
                        role="assistant",
                        agent="Claude",
                        content=[{"type": "output_text", "text": "Update"}],
                    ),
                )
                for i in range(101)
            ],
        )
        child_id = await register_child()
    assert child_id is not None
    await record_subagent_activity(child_id, "delegated", store)
    activity = [
        row
        for row in store.list_items(parent.id, type="resource_event").data
        if row.data.event_type != "session.subagent.completion-observed"
    ]
    assert [row.data.event_type for row in activity] == ["session.subagent.delegated"] + (
        ["session.subagent.returned"] if expected else []
    )
    assert all(row.data.resource_id == child_id for row in activity)
    assert activity[-1].data.resource == {
        "title": "Inspect authentication",
        **({"status": expected} if expected else {}),
    }
