"""Pending startup messages reuse item status, ordering, encryption and deletion."""

import base64
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from uuid import uuid4

import pytest
from sqlalchemy import event, select, text
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlConversationItem, SqlConversationLabel, workspace_scope
from omnigent.entities.conversation import MessageData, NewConversationItem, StartupInputOptions
from omnigent.errors import OmnigentError
from omnigent.stores.automatic_updates import EXPIRED_AUTOMATIC_LABEL, parse_automatic_expiry
from omnigent.stores.conversation_store import (
    MAX_PENDING_INPUTS,
    PENDING_INPUT_RESPONSE_ID,
    STARTUP_LABEL,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests._helpers.statements import recorded_statements


def _input(message="saved prompt", **kwargs):
    return NewConversationItem(
        type="message",
        response_id=PENDING_INPUT_RESPONSE_ID,
        status="in_progress",
        stable_id=uuid4().hex,
        data=MessageData(role="user", content=[{"type": "input_text", "text": message}]),
        **kwargs,
    )


def test_restart_and_concurrent_submission_claims(db_uri, monkeypatch):
    first = SqlAlchemyConversationStore(db_uri)
    second = SqlAlchemyConversationStore(db_uri)
    session = first.create_conversation()
    item = first.append(session.id, [_input()])[0]
    assert second.list_pending_inputs(session.id) == [item]
    assert second.list_items(session.id).data == []
    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(
            pool.map(
                lambda store: store.transition_pending_input(
                    session.id, item.id, expected="in_progress", status="incomplete"
                ),
                [first, second],
            )
        )
    assert sum(claims) == 1
    assert second.list_pending_inputs(session.id)[0].status == "incomplete"
    queued = first.append(session.id, [_input("queued during submission")])[0]
    first.set_labels(session.id, {STARTUP_LABEL: "cancelled"})
    entered, release = threading.Event(), threading.Event()
    competing = threading.Barrier(3)
    first_lock = first._lock_conversation
    lock_updates = []

    def held_lock(transaction, conversation_id):
        first_lock(transaction, conversation_id)
        entered.set()
        assert release.wait(10)

    def observe_lock_attempt(connection, cursor, statement, parameters, context, executemany):
        statement = statement.upper()
        if statement.startswith("UPDATE CONVERSATIONS"):
            lock_updates.append(statement)
        if not release.is_set() and (
            statement.startswith("BEGIN IMMEDIATE")
            or ("FOR UPDATE" in statement and "CONVERSATIONS" in statement)
        ):
            competing.wait(timeout=5)

    with (
        ExitStack() as listeners,
        monkeypatch.context() as patch,
        ThreadPoolExecutor(max_workers=3) as pool,
    ):
        patch.setattr(first, "_lock_conversation", held_lock)
        cleanup = pool.submit(first.settle_pending_inputs, session.id, cancel=True)
        try:
            assert entered.wait(5)
            event.listen(second._conv_engine, "before_cursor_execute", observe_lock_attempt)
            listeners.callback(
                event.remove, second._conv_engine, "before_cursor_execute", observe_lock_attempt
            )
            finish = pool.submit(second.settle_pending_inputs, session.id)
            other_stop = pool.submit(second.settle_pending_inputs, session.id, cancel=True)
            competing.wait(timeout=5)
            assert not finish.done() and not other_stop.done()
        finally:
            release.set()
        assert cleanup.result(timeout=5) == [item.id]
        assert finish.result(timeout=5) == [item.id]
        assert other_stop.result(timeout=5) == [item.id]
    if db_uri.startswith("sqlite"):
        assert len(lock_updates) == 2
        assert all("WHERE WORKSPACE_ID = " in sql and "AND ID = " in sql for sql in lock_updates)
    assert first.get_item(session.id, queued.id) is None
    assert first.get_labels(session.id, (STARTUP_LABEL,)) == {STARTUP_LABEL: "cancelled"}
    assert not first.transition_pending_input(
        session.id, queued.id, expected="in_progress", status="incomplete"
    )
    fresh = first.append(session.id, [_input("after Stop")])[0]
    assert first.transition_pending_input(session.id, item.id, expected="incomplete", status=None)
    assert first.settle_pending_inputs(session.id) == []
    assert first.get_labels(session.id, (STARTUP_LABEL,)) == {STARTUP_LABEL: "ready"}
    assert first.list_pending_inputs(session.id) == [fresh]
    first.settle_pending_inputs(session.id, cancel=True)
    assert first.get_labels(session.id, (STARTUP_LABEL,)) == {}


def test_pending_input_cleanup_rolls_back_labels_and_deletions_together(db_uri, monkeypatch):
    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation()
    submitted, queued = store.append(session.id, [_input(), _input()])
    assert store.transition_pending_input(
        session.id, submitted.id, expected="in_progress", status="incomplete"
    )
    store.set_labels(session.id, {STARTUP_LABEL: "ready"})

    def fail_label_write(*_args, **_kwargs):
        raise RuntimeError("storage failure")

    with monkeypatch.context() as patch:
        patch.setattr(
            "omnigent.stores.conversation_store.sqlalchemy_store._upsert_labels", fail_label_write
        )
        with pytest.raises(RuntimeError, match="storage failure"):
            store.settle_pending_inputs(session.id, cancel=True)
    assert store.get_item(session.id, queued.id) is not None
    assert store.get_labels(session.id, (STARTUP_LABEL,)) == {STARTUP_LABEL: "ready"}


def test_native_receipt_replaces_pending_row_once_and_keeps_order(db_uri):
    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation()
    first, second = store.append(session.id, [_input("first"), _input("second")])
    native = NewConversationItem(
        type="message",
        response_id="native-turn",
        stable_id=uuid4().hex,
        replaces_pending_id=first.id,
        data=first.data,
    )
    committed = store.append(session.id, [native])[0]
    assert committed.created_at == first.created_at
    assert store.get_item(session.id, first.id) is None
    assert store.list_pending_inputs(session.id) == [second]
    # A mirror retry must neither delete the next input nor append another item.
    assert store.append(session.id, [native])[0].deduplicated
    assert store.list_pending_inputs(session.id) == [second]
    assert store.list_items(session.id).data == [committed]
    with store._conv_session("test_input_positions") as db:
        assert list(
            db.scalars(select(SqlConversationItem.id).order_by(SqlConversationItem.position))
        ) == [committed.id, second.id]


def test_sdk_activation_keeps_stable_id_and_becomes_history(db_uri):
    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation()
    saved = store.append(session.id, [_input()])[0]
    item = NewConversationItem(
        type="message",
        response_id="sdk-turn",
        stable_id=saved.id,
        replaces_pending_id=saved.id,
        data=saved.data,
    )
    committed = store.append(session.id, [item])[0]
    assert committed.id == saved.id and not committed.deduplicated
    assert store.list_pending_inputs(session.id) == []
    assert store.list_items(session.id).data == [committed]
    assert store.append(session.id, [item])[0].deduplicated


def test_bound_pending_read_and_failed_claim_does_not_change_history(db_uri):
    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation()
    saved = store.append(session.id, [_input() for _ in range(MAX_PENDING_INPUTS)])
    with pytest.raises(OmnigentError, match="Too many messages"):
        store.append(session.id, [_input()])
    assert not store.transition_pending_input(
        session.id, saved[0].id, expected="failed", status="completed"
    )
    assert len(store.list_pending_inputs(session.id)) == MAX_PENDING_INPUTS
    assert store.list_items(session.id).data == []
    if not db_uri.startswith("sqlite"):
        return  # The plan check below uses SQLite's EXPLAIN syntax.
    with store._conv_session("test_pending_query_plan") as db:
        plan = db.execute(
            text(
                "EXPLAIN QUERY PLAN SELECT id FROM conversation_items "
                "WHERE workspace_id=0 AND conversation_id=:id AND response_id=:response LIMIT 100"
            ),
            {"id": bytes.fromhex(session.id), "response": PENDING_INPUT_RESPONSE_ID},
        ).all()
    assert "ix_conversation_items_response_id" in str(plan)


def test_runner_recovery_reads_match_their_unbatched_forms(db_uri):
    from omnigent.stores.automatic_updates import record_expired_automatic
    from omnigent.stores.conversation_store import ConversationStore

    store = SqlAlchemyConversationStore(db_uri)
    runner_id, host_id = uuid4().hex, uuid4().hex
    ids = sorted(store.create_conversation(runner_id=runner_id).id for _ in range(3))
    store.set_host_id(ids[1], host_id, "/tmp/workspace")
    record_expired_automatic(store, ids[2], trigger=uuid4().hex, since=1)
    store.append(ids[0], [_input()])
    store.append(ids[1], [_input().model_copy(update={"status": "failed"})])
    expected_page = [(ids[0], None), (ids[1], host_id)]
    for read in (SqlAlchemyConversationStore, ConversationStore):
        # A failed-only queue has nothing to deliver, so neither form reports it.
        assert read.sessions_with_pending_inputs(store, ids) == [ids[0]]
        assert read.list_runner_session_hosts(store, runner_id, limit=2) == expected_page
        assert read.list_runner_session_hosts(store, runner_id, after=ids[1]) == [(ids[2], None)]
        assert read.get_automatic_expiries(store, ids) == {
            ids[2]: store.get_automatic_expiry(ids[2])
        }
    with workspace_scope(17):
        assert store.list_runner_session_hosts(runner_id) == []
        assert store.get_automatic_expiries(ids) == {}


def test_transition_is_one_conditional_write_on_the_pending_row(db_uri, monkeypatch):
    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation()
    pending = store.append(session.id, [_input()])[0]
    history = store.append(
        session.id,
        [NewConversationItem(type="message", response_id="turn", data=pending.data)],
    )[0]

    def no_decode(_stored):
        raise AssertionError("a transition must not decode item payloads")

    monkeypatch.setattr(store, "_decode_item_data_batch", no_decode)
    with recorded_statements(engines=[store._conv_engine]) as statements:
        assert store.transition_pending_input(
            session.id, pending.id, expected="in_progress", status="incomplete"
        )
    item_statements = [sql for sql in statements if "conversation_items" in sql.lower()]
    assert len(item_statements) == 1
    assert item_statements[0].lstrip().upper().startswith("UPDATE")
    # The loser of a race, a missing row and committed history all change nothing.
    assert not store.transition_pending_input(
        session.id, pending.id, expected="in_progress", status="failed"
    )
    assert not store.transition_pending_input(
        session.id, uuid4().hex, expected="in_progress", status="incomplete"
    )
    assert not store.transition_pending_input(
        session.id, history.id, expected=history.status, status=None
    )
    assert store.transition_pending_input(
        session.id, pending.id, expected="incomplete", status=None
    )
    monkeypatch.undo()
    assert store.get_item(session.id, pending.id) is None
    assert store.list_items(session.id).data == [history]


def test_discard_with_expiry_count_commits_drop_and_ledger_together(db_uri):
    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation()
    dropped, kept = store.append(session.id, [_input(), _input()])

    def fail_ledger_write(flushing, _context, _instances):
        if any(
            isinstance(row, SqlConversationLabel) and row.key == EXPIRED_AUTOMATIC_LABEL
            for row in [*flushing.new, *flushing.dirty]
        ):
            raise RuntimeError("ledger storage failure")

    with pytest.raises(ValueError, match="Only a discard"):
        store.transition_pending_input(
            session.id,
            dropped.id,
            expected="in_progress",
            status="failed",
            expired_since=dropped.created_at,
        )
    event.listen(Session, "before_flush", fail_ledger_write)
    try:
        with pytest.raises(RuntimeError, match="ledger storage failure"):
            store.transition_pending_input(
                session.id,
                dropped.id,
                expected="in_progress",
                status=None,
                expired_since=dropped.created_at,
            )
    finally:
        event.remove(Session, "before_flush", fail_ledger_write)
    # A failed count rolls the discard back, so the input is still there to be retried.
    assert store.get_item(session.id, dropped.id).status == "in_progress"
    assert store.get_automatic_expiry(session.id) is None

    assert store.transition_pending_input(
        session.id,
        dropped.id,
        expected="in_progress",
        status=None,
        expired_since=dropped.created_at,
    )
    assert store.get_item(session.id, dropped.id) is None
    assert store.list_pending_inputs(session.id) == [kept]
    ledger = parse_automatic_expiry(store.get_automatic_expiry(session.id))
    assert (ledger.count, ledger.since) == (1, dropped.created_at)


def test_host_pagination_and_workspace_isolation(db_uri):
    store = SqlAlchemyConversationStore(db_uri)
    host_id = uuid4().hex
    ids = sorted(store.create_conversation().id for _ in range(3))
    for session_id in ids:
        store.set_host_id(session_id, host_id, "/tmp/workspace")
        store.append(session_id, [_input()])
    assert store.list_host_conversation_ids(host_id, limit=2) == ids[:2]
    assert store.list_host_conversation_ids(host_id, after=ids[1], limit=2) == ids[2:]
    store.set_labels(ids[0], {STARTUP_LABEL: "cancelled"})
    original_inputs = {session_id: store.list_pending_inputs(session_id) for session_id in ids}
    with workspace_scope(17):
        assert store.list_host_conversation_ids(host_id) == []
        assert store.list_pending_inputs(ids[0]) == []
        assert store.settle_pending_inputs(ids[0], cancel=True) == []
    assert {
        session_id: store.list_pending_inputs(session_id) for session_id in ids
    } == original_inputs
    assert store.get_labels(ids[0], (STARTUP_LABEL,)) == {STARTUP_LABEL: "cancelled"}
    if not db_uri.startswith("sqlite"):
        return  # The plan check below uses SQLite's EXPLAIN syntax.
    with store._session("test_host_query_plan") as db:
        plan = db.execute(
            text(
                "EXPLAIN QUERY PLAN SELECT id FROM omnigent_conversation_metadata "
                "WHERE workspace_id=0 AND host_id=:host AND id>:after ORDER BY id LIMIT 2"
            ),
            {"host": bytes.fromhex(host_id), "after": bytes.fromhex(ids[0])},
        ).all()
    assert "ix_conversation_metadata_host_id" in str(plan)


@pytest.mark.asyncio
async def test_deleting_conversation_deletes_pending_input(db_uri):
    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation()
    store.append(session.id, [_input()])
    assert await store.delete_conversation(session.id)
    assert store.list_pending_inputs(session.id) == []


@pytest.mark.parametrize("cancelled", [False, True])
def test_fork_does_not_copy_undelivered_messages(db_uri, cancelled):
    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation()
    store.set_labels(session.id, {"omnigent.startup": "pending"})
    [saved] = store.append(session.id, [_input()])
    if cancelled:
        assert store.transition_pending_input(
            session.id,
            saved.id,
            expected="in_progress",
            status=None,
        )
        assert store.get_item(session.id, saved.id) is None
    assert store.list_items(session.id).data == []
    fork = store.fork_conversation(session.id)
    assert store.list_pending_inputs(fork.id) == []
    assert store.list_items(fork.id).data == []
    assert "omnigent.startup" not in fork.labels


def test_pending_payload_and_options_use_item_encoding_hooks(db_uri):
    class EncodedStore(SqlAlchemyConversationStore):
        def _encode_item_data(self, data_json: str) -> str:
            return base64.b64encode(data_json.encode()).decode("ascii")

        def _decode_item_data_batch(self, stored: list[str]) -> list[str]:
            return [base64.b64decode(value).decode() for value in stored]

    store = EncodedStore(db_uri)
    session = store.create_conversation()
    item = _input("private startup instruction")
    item.data.startup_options = StartupInputOptions(model_override="chosen-model", tools=[])
    [saved] = store.append(session.id, [item])
    with store._conv_session("test_encoded_pending_payload") as db:
        encoded = db.scalar(select(SqlConversationItem.data))
        assert "private startup instruction" not in encoded
        assert "chosen-model" not in encoded
    restarted = EncodedStore(db_uri)
    assert restarted.list_pending_inputs(session.id) == [saved]
    assert restarted.transition_pending_input(
        session.id, saved.id, expected="in_progress", status="incomplete"
    )
    [claimed] = restarted.list_pending_inputs(session.id)
    assert claimed.data == saved.data and claimed.status == "incomplete"
    [receipt] = restarted.append(
        session.id,
        [
            NewConversationItem(
                type="message",
                response_id="turn",
                stable_id=saved.id,
                replaces_pending_id=saved.id,
                data=saved.data.model_copy(update={"startup_options": None}),
            )
        ],
    )
    assert restarted.list_pending_inputs(session.id) == []
    assert restarted.list_items(session.id).data == [receipt]


def test_pending_input_pages_continue_in_submission_order(db_uri):
    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation()
    saved = store.append(session.id, [_input() for _ in range(5)])
    first, cursor = store.list_pending_inputs_page(session.id, limit=2)
    second, cursor = store.list_pending_inputs_page(session.id, after=cursor, limit=2)
    third, end = store.list_pending_inputs_page(session.id, after=cursor, limit=2)
    assert end is None
    assert [item.id for item in first + second + third] == [item.id for item in saved]
    exact, end = store.list_pending_inputs_page(session.id, limit=5)
    assert len(exact) == 5 and end is None
    assert [item.id for item in store.list_pending_inputs(session.id)] == [
        item.id for item in saved
    ]


def _item_write_predicate(statements: list[str]) -> str:
    """Return the WHERE clause of the one statement that wrote conversation_items."""
    [statement] = [
        statement
        for statement in statements
        if re.match(r"\s*(UPDATE|DELETE FROM) conversation_items\s", statement)
    ]
    return re.split(r"\sWHERE\s", statement, maxsplit=1)[1]


@pytest.mark.parametrize("known_created_at", [False, True], ids=["id_only", "full_key"])
def test_transition_with_known_created_at_matches_and_writes_by_full_key(db_uri, known_created_at):
    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation()
    item = store.append(session.id, [_input()])[0]
    created_at = {"created_at": item.created_at} if known_created_at else {}

    with recorded_statements(engines=[store._conv_engine]) as statements:
        claimed = store.transition_pending_input(
            session.id, item.id, expected="in_progress", status="incomplete", **created_at
        )
    stale = store.transition_pending_input(
        session.id, item.id, expected="in_progress", status="failed", **created_at
    )
    unclaimed = store.transition_pending_input(
        session.id, item.id, expected="incomplete", status="in_progress", **created_at
    )
    assert (claimed, stale, unclaimed) == (True, False, True)
    assert [pending.status for pending in store.list_pending_inputs(session.id)] == ["in_progress"]

    predicate = _item_write_predicate(statements)
    key_columns = ("workspace_id", "conversation_id", "id")
    assert all(f"conversation_items.{column} = " in predicate for column in key_columns)
    # With created_at the write names the whole primary key, so a partition is pruned.
    assert ("conversation_items.created_at = " in predicate) is known_created_at

    # A created_at that is not the row's addresses no row and changes nothing.
    assert not store.transition_pending_input(
        session.id,
        item.id,
        expected="in_progress",
        status=None,
        created_at=item.created_at + 1,
    )
    assert [pending.id for pending in store.list_pending_inputs(session.id)] == [item.id]
