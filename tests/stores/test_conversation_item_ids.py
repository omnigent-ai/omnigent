"""The append probe finds stable ids through conversation_item_ids."""

from uuid import uuid4

from sqlalchemy import select

from omnigent.db.db_models import SqlConversationItemId
from omnigent.entities.conversation import MessageData, NewConversationItem
from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests._helpers.statements import recorded_statements


def _message(stable_id: str | None) -> NewConversationItem:
    return NewConversationItem(
        type="message",
        response_id="resp_1",
        stable_id=stable_id,
        data=MessageData(
            role="assistant", content=[{"type": "output_text", "text": "hello"}], agent="worker"
        ),
    )


def _hints(store: SqlAlchemyConversationStore, conversation_id: str) -> dict[str, int]:
    with store._conv_session("test_read_item_id_hints") as session:
        return dict(
            session.execute(
                select(SqlConversationItemId.id, SqlConversationItemId.created_at).where(
                    SqlConversationItemId.conversation_id == conversation_id
                )
            )
            .tuples()
            .all()
        )


def _item_reads(statements: list[str]) -> list[str]:
    return [
        sql.replace('"', "").replace("`", "")
        for sql in statements
        if sql.lstrip().upper().startswith("SELECT")
        and ("FROM conversation_items" in sql or "FROM conversation_item_ids" in sql)
    ]


async def test_off_by_default_the_append_never_touches_the_table(db_uri):
    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation()
    stable_id = uuid4().hex
    with recorded_statements(engines=[store._conv_engine]) as statements:
        store.append(session.id, [_message(stable_id)])
        [again] = store.append(session.id, [_message(stable_id)])
        assert await store.delete_conversation(session.id)
    assert again.deduplicated
    assert not any("conversation_item_ids" in sql for sql in statements), statements


async def test_append_records_each_stable_id_with_its_created_at(db_uri, monkeypatch):
    store = SqlAlchemyConversationStore(db_uri)
    monkeypatch.setattr(store, "_stable_id_hints", "write")
    session = store.create_conversation()
    stable_id = uuid4().hex
    [stored] = store.append(session.id, [_message(stable_id)])
    [unstable] = store.append(session.id, [_message(None)])
    hints = _hints(store, session.id)
    assert hints == {stored.id: stored.created_at}
    assert unstable.id not in hints
    assert await store.delete_conversation(session.id)
    assert _hints(store, session.id) == {}


def test_indexed_probe_reads_only_the_hinted_created_at(db_uri, monkeypatch):
    store = SqlAlchemyConversationStore(db_uri)
    monkeypatch.setattr(store, "_stable_id_hints", "read")
    session = store.create_conversation()
    stable_id = uuid4().hex
    [first] = store.append(session.id, [_message(stable_id)])
    with recorded_statements(engines=[store._conv_engine]) as statements:
        [again] = store.append(session.id, [_message(stable_id)])
    assert again.deduplicated and again.id == first.id
    reads = _item_reads(statements)
    assert any("FROM conversation_item_ids" in sql for sql in reads), reads
    probe = next(sql for sql in reads if "FROM conversation_items" in sql)
    assert "conversation_items.created_at IN" in probe, probe
    assert len(store.list_items(session.id).data) == 1


def test_indexed_probe_skips_the_item_read_for_a_new_id(db_uri, monkeypatch):
    store = SqlAlchemyConversationStore(db_uri)
    monkeypatch.setattr(store, "_stable_id_hints", "read")
    session = store.create_conversation()
    with recorded_statements(engines=[store._conv_engine]) as statements:
        [stored] = store.append(session.id, [_message(uuid4().hex)])
    assert not stored.deduplicated
    reads = _item_reads(statements)
    assert not any("FROM conversation_items" in sql and ".id IN" in sql for sql in reads), reads


def test_a_hint_whose_item_was_deleted_is_not_a_duplicate(db_uri, monkeypatch):
    store = SqlAlchemyConversationStore(db_uri)
    monkeypatch.setattr(store, "_stable_id_hints", "read")
    session = store.create_conversation()
    stable_id = uuid4().hex
    [pending] = store.append(
        session.id,
        [
            NewConversationItem(
                type="message",
                response_id=PENDING_INPUT_RESPONSE_ID,
                status="in_progress",
                stable_id=stable_id,
                data=MessageData(role="user", content=[{"type": "input_text", "text": "hi"}]),
            )
        ],
    )
    assert store.transition_pending_input(
        session.id, pending.id, expected="in_progress", status=None
    )
    [stored] = store.append(session.id, [_message(stable_id)])
    assert not stored.deduplicated
    assert _hints(store, session.id) == {stored.id: stored.created_at}


def test_while_only_writing_the_probe_filters_by_id_alone(db_uri, monkeypatch):
    store = SqlAlchemyConversationStore(db_uri)
    monkeypatch.setattr(store, "_stable_id_hints", "write")
    session = store.create_conversation()
    stable_id = uuid4().hex
    store.append(session.id, [_message(stable_id)])
    with recorded_statements(engines=[store._conv_engine]) as statements:
        [again] = store.append(session.id, [_message(stable_id)])
    assert again.deduplicated
    reads = _item_reads(statements)
    probe = next(sql for sql in reads if "FROM conversation_items" in sql and ".id IN" in sql)
    assert "created_at IN" not in probe, probe
