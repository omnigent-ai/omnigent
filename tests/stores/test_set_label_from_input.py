"""A label takes an input's sender in one statement, on every dialect the store runs on."""

import pytest
from sqlalchemy.dialects import mysql, postgresql, sqlite

from omnigent.db.db_models import SqlConversationLabel
from omnigent.entities.conversation import MessageData, NewConversationItem
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
    _label_from_input_statement,
)

TURN_ACTOR = "omnigent.turn_actor"


def _message(text: str, created_by: str | None) -> NewConversationItem:
    return NewConversationItem(
        type="message",
        response_id="resp_turn",
        data=MessageData(role="user", content=[{"type": "input_text", "text": text}]),
        created_by=created_by,
    )


def _labels(store: SqlAlchemyConversationStore, conversation_id: str) -> dict[str, str]:
    return dict(store.get_conversation(conversation_id).labels)


def test_the_label_takes_the_inputs_sender(db_uri):
    store = SqlAlchemyConversationStore(db_uri)
    conversation = store.create_conversation()
    [item] = store.append(conversation.id, [_message("hi", "bob@example.com")])

    assert store.set_label_from_input(conversation.id, TURN_ACTOR, item.id) is True
    assert _labels(store, conversation.id)[TURN_ACTOR] == "bob@example.com"


def test_an_input_without_a_sender_deletes_the_label(db_uri):
    store = SqlAlchemyConversationStore(db_uri)
    conversation = store.create_conversation()
    store.set_labels(conversation.id, {TURN_ACTOR: "alice@example.com"})
    [item] = store.append(conversation.id, [_message("automation", None)])

    assert store.set_label_from_input(conversation.id, TURN_ACTOR, item.id) is False
    assert TURN_ACTOR not in _labels(store, conversation.id)


@pytest.mark.parametrize("which", ["other-conversation", "unknown", "malformed"])
def test_an_input_outside_the_conversation_deletes_the_label(db_uri, which):
    store = SqlAlchemyConversationStore(db_uri)
    conversation = store.create_conversation()
    other = store.create_conversation()
    [foreign] = store.append(other.id, [_message("elsewhere", "bob@example.com")])
    store.set_labels(conversation.id, {TURN_ACTOR: "alice@example.com"})
    input_id = {
        "other-conversation": foreign.id,
        "unknown": "0" * 32,
        "malformed": "mallory@example.com",
    }[which]

    assert store.set_label_from_input(conversation.id, TURN_ACTOR, input_id) is False
    assert TURN_ACTOR not in _labels(store, conversation.id)


@pytest.mark.parametrize(
    "dialect, expected",
    [
        (sqlite.dialect(), 'ON CONFLICT (workspace_id, conversation_id, "key") DO UPDATE'),
        (postgresql.dialect(), "ON CONFLICT (workspace_id, conversation_id, key) DO UPDATE"),
        (mysql.dialect(), "ON DUPLICATE KEY UPDATE"),
    ],
)
def test_the_statement_compiles_for_each_dialect(dialect, expected):
    """A compile check only: it proves the SQL for each dialect, not that the database runs it."""
    statement = _label_from_input_statement(
        dialect.name, "conv_abc", TURN_ACTOR, "a" * 32, 1_700_000_000
    )
    sql = str(statement.compile(dialect=dialect))
    assert "INSERT INTO conversation_labels" in sql
    assert "SELECT" in sql and "FROM conversation_items" in sql
    assert expected in sql
    # Only the upserts that report a row through RETURNING; MySQL counts affected rows instead.
    assert ("RETURNING" in sql) is (dialect.name != "mysql")
    assert SqlConversationLabel.__tablename__ == "conversation_labels"
