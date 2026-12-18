from __future__ import annotations

from typing import Any, cast
from unittest.mock import Mock

import pytest

from omnigent.entities import Conversation
from omnigent.runtime import pending_elicitations
from omnigent.server.routes._sessions.helpers import (
    _pending_descendant_session_ids,
    _pending_elicitation_snapshot_for_session,
)
from omnigent.stores import ConversationStore


def _store_for(conversations: dict[str, Conversation]) -> ConversationStore:
    """Keep storage out of the in-memory ancestry resolver's operation budget."""
    store = Mock(spec=ConversationStore)
    store.get_conversations.side_effect = lambda session_ids: {
        session_id: conversations[session_id]
        for session_id in session_ids
        if session_id in conversations
    }
    return cast(ConversationStore, store)


def test_snapshot_skips_other_trees_without_looking_up_their_pending_sessions() -> None:
    unrelated_lookups = 0

    class UnrelatedSessionId(str):
        def __hash__(self) -> int:
            nonlocal unrelated_lookups
            unrelated_lookups += 1
            return super().__hash__()

    root = Conversation(id="root", created_at=0, updated_at=0, root_conversation_id="root")
    for index in range(100):
        session_id = UnrelatedSessionId(f"other-{index}")
        pending_elicitations.record_publish(
            session_id, {"type": "response.elicitation_request", "elicitation_id": f"e-{index}"}
        )
        pending_elicitations.record_root(session_id, session_id)

    unrelated_lookups = 0
    assert _pending_elicitation_snapshot_for_session(_store_for({}), root) == []
    assert unrelated_lookups == 0


@pytest.mark.parametrize(
    ("viewed_id", "expected"),
    [("root", ["child", "parent", "sibling"]), ("parent", ["child"]), ("child", [])],
)
def test_pending_descendants_preserve_visibility_and_candidate_order(
    viewed_id: str, expected: list[str]
) -> None:
    nodes = {
        session_id: Conversation(
            id=session_id,
            created_at=0,
            updated_at=0,
            root_conversation_id="other-root" if session_id == "foreign" else "root",
            parent_conversation_id=parent_id,
            kind="default" if session_id in {"root", "non-agent"} else "sub_agent",
            archived=session_id == "archived",
        )
        for session_id, parent_id in (
            ("root", None),
            ("parent", "root"),
            ("child", "parent"),
            ("sibling", "root"),
            ("archived", "root"),
            ("hidden", "archived"),
            ("non-agent", "root"),
            ("hidden-by-kind", "non-agent"),
            ("foreign", "root"),
            ("hidden-by-root", "foreign"),
            ("orphan", "missing"),
            ("cycle-a", "cycle-b"),
            ("cycle-b", "cycle-a"),
            ("cycle-child", "cycle-a"),
        )
    }
    candidates = ["child", "parent", "sibling", "child", *nodes, "missing"]

    assert (
        _pending_descendant_session_ids(_store_for(nodes), nodes[viewed_id], candidates)
        == expected
    )


@pytest.mark.parametrize("deepest_first", [False, True])
def test_pending_descendants_check_each_ancestor_only_once(deepest_first: bool) -> None:
    visibility_checks = 0

    class CountedConversation(Conversation):
        def __getattribute__(self, name: str) -> Any:
            nonlocal visibility_checks
            if name == "kind":
                visibility_checks += 1
            return super().__getattribute__(name)

    root = Conversation(id="root", created_at=0, updated_at=0, root_conversation_id="root")
    nodes: dict[str, Conversation] = {}
    parent_id = root.id
    for index in range(1500):
        node = CountedConversation(
            id=f"child-{index}",
            created_at=0,
            updated_at=0,
            root_conversation_id=root.id,
            parent_conversation_id=parent_id,
            kind="sub_agent",
        )
        nodes[node.id] = node
        parent_id = node.id
    candidates = list(nodes)
    if deepest_first:
        candidates.reverse()

    assert _pending_descendant_session_ids(_store_for(nodes), root, candidates) == candidates
    assert visibility_checks <= 3 * len(nodes)
