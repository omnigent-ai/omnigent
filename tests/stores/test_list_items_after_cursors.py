"""Guards the batched catch-up item read: cursors, page limits and a fixed statement count."""

from __future__ import annotations

import pytest

from omnigent.entities import ConversationItem, MessageData, NewConversationItem
from omnigent.errors import StaleCursorError
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests._helpers.statements import recorded_statements


def _message(text: str) -> NewConversationItem:
    return NewConversationItem(
        type="message",
        response_id="resp_catch_up",
        data=MessageData(
            role="assistant", content=[{"type": "output_text", "text": text}], agent="worker"
        ),
    )


def _seed(
    store: SqlAlchemyConversationStore, conversation_count: int, items_each: int
) -> list[tuple[str, list[str]]]:
    seeded = []
    for index in range(conversation_count):
        conversation = store.create_conversation(title=f"catch-up {index}")
        items = store.append(
            conversation.id,
            [_message(f"{index}-{position}") for position in range(items_each)],
        )
        seeded.append((conversation.id, [item.id for item in items]))
    return seeded


def _read_statement_count(statements: list[str]) -> int:
    return sum(statement.lstrip().upper().startswith("SELECT ") for statement in statements)


def test_batched_read_runs_the_same_statements_for_any_session_count(
    conversation_store: SqlAlchemyConversationStore, db_uri: str
) -> None:
    # A per-session loop would add a read per conversation; the counts must not move.
    small = _seed(conversation_store, 3, 4)
    large = _seed(conversation_store, 33, 4)
    with recorded_statements(db_uri) as small_statements:
        conversation_store.list_items_after_cursors([(cid, ids[0]) for cid, ids in small], 100)
    with recorded_statements(db_uri) as large_statements:
        conversation_store.list_items_after_cursors([(cid, ids[0]) for cid, ids in large], 100)
    small_reads = _read_statement_count(small_statements)
    large_reads = _read_statement_count(large_statements)
    print(f"CATCH-UP READS: small={small_reads} large={large_reads}")
    assert small_reads == large_reads
    assert large_reads <= 2


def test_batched_read_returns_only_new_items_in_order_with_page_limits(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    # Sessions without new items are absent; a full page reports has_more for paging.
    [ahead, behind, caught_up] = _seed(conversation_store, 3, 5)
    ahead_id, ahead_items = ahead
    behind_id, behind_items = behind
    caught_up_id, caught_up_items = caught_up
    result = conversation_store.list_items_after_cursors(
        [
            (ahead_id, ahead_items[1]),
            (behind_id, None),
            (caught_up_id, caught_up_items[-1]),
        ],
        limit=2,
    )
    assert list(result) == [ahead_id, behind_id]
    assert [item.id for item in result[ahead_id].data] == ahead_items[2:4]
    assert result[ahead_id].has_more is True
    assert [item.id for item in result[behind_id].data] == behind_items[:2]
    assert result[behind_id].has_more is True

    next_page = conversation_store.list_items_after_cursors([(behind_id, behind_items[1])], 2)
    assert [item.id for item in next_page[behind_id].data] == behind_items[2:4]


def test_batched_read_rejects_a_cursor_from_another_session(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    # A cursor that does not belong to its session must fail, never silently skip items.
    [first, second] = _seed(conversation_store, 2, 2)
    foreign_cursor = second[1][0]
    try:
        conversation_store.list_items_after_cursors([(first[0], foreign_cursor)], 10)
    except StaleCursorError:
        return
    raise AssertionError("expected StaleCursorError for a cursor from another session")


def test_batched_read_of_no_sessions_is_empty(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    # Empty input must not reach the database.
    assert conversation_store.list_items_after_cursors([], 100) == {}


def test_batched_read_results_are_conversation_items(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    # Returned rows must be the same item type the per-session read returns.
    [(conversation_id, item_ids)] = _seed(conversation_store, 1, 2)
    result = conversation_store.list_items_after_cursors([(conversation_id, None)], 10)
    assert all(isinstance(item, ConversationItem) for item in result[conversation_id].data)
    assert [item.id for item in result[conversation_id].data] == item_ids
    assert result[conversation_id].has_more is False


def test_cursor_read_binds_fit_d1_at_the_session_cap(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    # Cloudflare D1 allows 100 binds per query, so a full batch of 33 sessions must fit.
    from sqlalchemy import event

    sessions = _seed(conversation_store, 33, 3)
    cursors = [(conversation_id, item_ids[0]) for conversation_id, item_ids in sessions]
    binds: list[int] = []

    def count_binds(connection, cursor, statement, parameters, context, executemany) -> None:
        if statement.lstrip().upper().startswith("SELECT"):
            binds.append(len(parameters))

    engine = conversation_store._engine
    event.listen(engine, "before_cursor_execute", count_binds)
    try:
        result = conversation_store.list_items_after_cursors(cursors, 100)
    finally:
        event.remove(engine, "before_cursor_execute", count_binds)
    print(f"CURSOR READ BINDS PER STATEMENT: {binds}")
    assert len(result) == 33
    assert len(binds) == 2
    assert max(binds) <= 100


def test_cursor_read_refuses_more_than_the_session_cap(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    # One more session than the cap would exceed D1's bind budget, so the store refuses it.
    sessions = _seed(conversation_store, 34, 1)
    with pytest.raises(ValueError):
        conversation_store.list_items_after_cursors([(cid, None) for cid, _ in sessions], 100)


@pytest.mark.parametrize("arrival", ["reversed", "shuffled"])
def test_catch_up_pages_keep_position_order_and_skip_nothing(arrival: str) -> None:
    # Rows may arrive in any order; each page must be in position order and resume without a gap.
    from types import SimpleNamespace

    from omnigent.stores.conversation_store.sqlalchemy_store import _page_catch_up_rows

    positions = list(range(1, 8))
    order = list(reversed(positions)) if arrival == "reversed" else [4, 1, 7, 3, 6, 2, 5]
    database_rows = [
        SimpleNamespace(conversation_id="conv_a", id=f"item_{position}", position=position)
        for position in order
    ]
    seen: list[int] = []
    cursor = 0
    while True:
        after_cursor = [row for row in database_rows if row.position > cursor]
        pages, more = _page_catch_up_rows(after_cursor, ["conv_a"], 3)
        if "conv_a" not in pages:
            break
        page = [row.position for row in pages["conv_a"]]
        assert page == sorted(page)
        seen.extend(page)
        cursor = page[-1]
        if "conv_a" not in more:
            break
    assert seen == positions


def test_equivalent_uuid_spellings_read_the_persisted_items(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    # Dashed, uppercase spellings of the session and its cursor read the same persisted rows.
    import uuid

    conversation = conversation_store.create_conversation(title="spellings")
    items = conversation_store.append(conversation.id, [_message("a"), _message("b")])
    canonical = uuid.UUID(hex=conversation.id).hex
    spelled = str(uuid.UUID(hex=conversation.id)).upper()
    first_cursor = str(uuid.UUID(hex=items[0].id)).upper()
    everything = conversation_store.list_items_after_cursors([(spelled, None)], 100)
    assert [item.id for item in everything[canonical].data] == [item.id for item in items]
    after_first = conversation_store.list_items_after_cursors([(spelled, first_cursor)], 100)
    assert [item.id for item in after_first[canonical].data] == [items[1].id]
