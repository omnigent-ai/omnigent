"""Native sub-agent starts resolve a redelivered id without reading every sibling."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any
from unittest.mock import Mock

import pytest

from omnigent.entities import Conversation
from omnigent.server.routes._sessions.common import (
    _ACP_SUBAGENT_ID_LABEL_KEY,
    _CLAUDE_NATIVE_SUBAGENT_ID_LABEL_KEY,
    _CODEX_NATIVE_SUBAGENT_THREAD_ID_LABEL_KEY,
    _DEVIN_NATIVE_SUBAGENT_AGENT_ID_LABEL_KEY,
)
from omnigent.server.routes._sessions.helpers import (
    _find_acp_subagent_child,
    _find_claude_native_subagent_child,
    _find_codex_native_subagent_child,
    _find_devin_native_subagent_child,
    _persist_external_subagent_start,
)
from omnigent.server.schemas import SessionEventInput
from omnigent.stores.conversation_store import ConversationStore, NameAlreadyExistsError
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore


def _start(subagent_id: str) -> SessionEventInput:
    return SessionEventInput(
        type="external_subagent_start",
        data={
            "subagent_id": subagent_id,
            "agent_type": "Explore",
            "description": f"Task {subagent_id}",
            "tool_use_id": f"tool-{subagent_id}",
        },
    )


def _forbid_sibling_reads(
    store: SqlAlchemyConversationStore, monkeypatch: pytest.MonkeyPatch
) -> list[str]:
    """Fail any child listing and record single-row reads."""
    monkeypatch.setattr(store, "list_conversations", Mock(side_effect=AssertionError("listed")))
    reads: list[str] = []
    get_conversation = store.get_conversation

    def record(conversation_id: str, **kwargs: Any) -> Any:
        reads.append(conversation_id)
        return get_conversation(conversation_id, **kwargs)

    monkeypatch.setattr(store, "get_conversation", record)
    return reads


@pytest.mark.asyncio
async def test_claude_start_redelivery_resolves_an_older_child_directly(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    parent = store.create_conversation(agent_id=uuid.uuid4().hex)
    first = await _persist_external_subagent_start(parent.id, parent, _start("older"), store)
    for index in range(120):
        sibling = store.create_conversation(
            parent_conversation_id=parent.id, title=f"Explore:newer-{index}"
        )
        store.set_labels(sibling.id, {_CLAUDE_NATIVE_SUBAGENT_ID_LABEL_KEY: f"newer-{index}"})
    reads = _forbid_sibling_reads(store, monkeypatch)
    assert (
        await _persist_external_subagent_start(parent.id, parent, _start("older"), store) == first
    )
    # The delegated notice reuses the row the lookup loaded.
    assert reads == []


@pytest.mark.parametrize(
    ("finder", "label_key"),
    [
        (_find_claude_native_subagent_child, _CLAUDE_NATIVE_SUBAGENT_ID_LABEL_KEY),
        (_find_codex_native_subagent_child, _CODEX_NATIVE_SUBAGENT_THREAD_ID_LABEL_KEY),
        (_find_devin_native_subagent_child, _DEVIN_NATIVE_SUBAGENT_AGENT_ID_LABEL_KEY),
        (_find_acp_subagent_child, _ACP_SUBAGENT_ID_LABEL_KEY),
    ],
)
def test_native_finders_return_the_child_a_listing_reaches_first(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    finder: Callable[[ConversationStore, str, str], Conversation | None],
    label_key: str,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    parent = store.create_conversation()
    children = []
    for index in range(150):
        monkeypatch.setattr(
            "omnigent.stores.conversation_store.sqlalchemy_store.now_epoch",
            lambda second=1_000 + index: second,
        )
        child = store.create_conversation(
            parent_conversation_id=parent.id, title=f"worker:{index}"
        )
        # Each id lands on three children, as a retried registration race can leave it.
        store.set_labels(child.id, {label_key: f"id-{index % 50}"})
        children.append(child)
    store.update_conversation(children[105].id, archived=True)
    expected = {
        native_id: ConversationStore.find_child_conversations_by_labels(
            store, parent.id, {label_key: [native_id]}, limit=1
        )
        for native_id in ("id-5", "id-6", "missing")
    }
    reads = _forbid_sibling_reads(store, monkeypatch)
    for native_id, listed in expected.items():
        assert finder(store, parent.id, native_id) == (listed[0] if listed else None)
    # The newest carrier of id-5 is archived, so the next newest answers.
    assert [listed[0].id for listed in (expected["id-5"], expected["id-6"])] == [
        children[55].id,
        children[106].id,
    ]
    assert reads == []


@pytest.mark.asyncio
async def test_claude_start_never_resolves_an_archived_child(db_uri: str) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    parent = store.create_conversation(agent_id=uuid.uuid4().hex)
    child_id = await _persist_external_subagent_start(parent.id, parent, _start("agent-1"), store)
    store.update_conversation(child_id, archived=True)
    # Listings hide the archived child, so the redelivery reaches the title
    # collision, and no second row is minted.
    with pytest.raises(NameAlreadyExistsError):
        await _persist_external_subagent_start(parent.id, parent, _start("agent-1"), store)
    listed = store.list_conversations(
        kind="sub_agent", parent_conversation_id=parent.id, include_archived=True
    )
    assert [child.id for child in listed.data] == [child_id]
