"""Batched sub-agent previews: the newest message first, the newest 10 only when needed."""

from __future__ import annotations

from pathlib import Path

import pytest

from omnigent.entities.conversation import MessageData, NewConversationItem
from omnigent.server.routes._sessions.helpers import (
    _latest_message_preview,
    _latest_message_previews,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore


def _text(role: str, text: str, *, meta: bool = False) -> NewConversationItem:
    block = "output_text" if role == "assistant" else "input_text"
    return NewConversationItem(
        type="message",
        response_id="seed",
        data=MessageData(
            role=role,
            agent="researcher" if role == "assistant" else None,
            content=[{"type": block, "text": text}],
            is_meta=meta,
        ),
    )


def _no_text(role: str = "assistant") -> NewConversationItem:
    return NewConversationItem(
        type="message",
        response_id="seed",
        data=MessageData(
            role=role, agent="researcher" if role == "assistant" else None, content=[]
        ),
    )


# A well-formed id that names no conversation.
_UNKNOWN = "f" * 32

# Histories, oldest first: each is a way the newest message can or can't be the preview.
HISTORIES: dict[str, list[NewConversationItem]] = {
    "empty": [],
    "newest-has-text": [_text("user", "find the bug"), _text("assistant", "found it in auth.py")],
    "newest-is-meta": [
        _text("assistant", "visible progress"),
        _text("user", "<skill>hidden</skill>", meta=True),
    ],
    "newest-has-no-text": [_text("assistant", "earlier reply"), _no_text()],
    "only-meta": [
        _text("user", "<skill>a</skill>", meta=True),
        _text("user", "<skill>b</skill>", meta=True),
    ],
    "preview-past-ten": [
        _text("assistant", "eleventh newest"),
        *[_text("user", f"m{i}", meta=True) for i in range(10)],
    ],
    "whitespace-newest": [_text("assistant", "real text"), _text("assistant", "   \n  ")],
}


@pytest.fixture
def store(tmp_path: Path) -> SqlAlchemyConversationStore:
    return SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'previews.db'}")


def _seed(store: SqlAlchemyConversationStore) -> dict[str, str]:
    ids = {}
    for name, items in HISTORIES.items():
        conv = store.create_conversation(title=name)
        if items:
            store.append(conv.id, items)
        ids[name] = conv.id
    return ids


def test_previews_equal_the_newest_ten_preview(store: SqlAlchemyConversationStore) -> None:
    ids = _seed(store)
    requested = [*ids.values(), _UNKNOWN, ids["newest-has-text"]]
    newest_ten = store.list_latest_message_items_for_conversations(requested, 10)
    expected = {cid: _latest_message_preview(items) for cid, items in newest_ten.items()}
    assert _latest_message_previews(store, requested) == expected
    assert expected[ids["newest-has-text"]] == "found it in auth.py"
    assert expected[ids["newest-is-meta"]] == "visible progress"
    assert expected[ids["newest-has-no-text"]] == "earlier reply"
    assert expected[ids["whitespace-newest"]] == "real text"
    assert expected[ids["only-meta"]] is None
    # Past the ten newest the preview stays unset, as before.
    assert expected[ids["preview-past-ten"]] is None
    assert expected[ids["empty"]] is None and expected[_UNKNOWN] is None


def test_previews_read_one_message_per_child_when_it_has_text(
    store: SqlAlchemyConversationStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = _seed(store)
    reads: list[tuple[list[str], int]] = []
    read = store.list_latest_message_items_for_conversations

    def recording_read(conversation_ids: list[str], per_conversation_limit: int = 10):
        reads.append((list(conversation_ids), per_conversation_limit))
        return read(conversation_ids, per_conversation_limit)

    monkeypatch.setattr(store, "list_latest_message_items_for_conversations", recording_read)
    _latest_message_previews(store, list(ids.values()))
    without_text = ("newest-is-meta", "newest-has-no-text", "only-meta", "preview-past-ten")
    hidden = {ids[n] for n in (*without_text, "whitespace-newest")}
    assert reads[0] == (list(ids.values()), 1)
    # Only children whose newest message has no preview text are read again, ten deep.
    assert len(reads) == 2 and set(reads[1][0]) == hidden and reads[1][1] == 10


def test_previews_skip_the_second_read_when_every_newest_message_has_text(
    store: SqlAlchemyConversationStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = _seed(store)
    calls: list[int] = []
    read = store.list_latest_message_items_for_conversations
    monkeypatch.setattr(
        store,
        "list_latest_message_items_for_conversations",
        lambda conversation_ids, per_conversation_limit=10: (
            calls.append(per_conversation_limit) or read(conversation_ids, per_conversation_limit)
        ),
    )
    previews = _latest_message_previews(store, [ids["newest-has-text"], ids["empty"]])
    assert previews == {ids["newest-has-text"]: "found it in auth.py", ids["empty"]: None}
    assert calls == [1]
