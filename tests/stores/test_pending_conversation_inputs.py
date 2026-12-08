"""Pending startup messages reuse item status, ordering, encryption and deletion."""

import base64
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from uuid import uuid4

import pytest
from sqlalchemy import delete, event, select, text

from omnigent.db.db_models import SqlConversationItem, workspace_scope
from omnigent.entities.conversation import MessageData, NewConversationItem, StartupInputOptions
from omnigent.errors import OmnigentError
from omnigent.stores.conversation_store import (
    MAX_PENDING_INPUTS,
    PENDING_INPUT_RESPONSE_ID,
    STARTUP_LABEL,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore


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
        assert cleanup.result(timeout=5) == [(item.id, item.position)]
        assert finish.result(timeout=5) == [(item.id, item.position)]
        assert other_stop.result(timeout=5) == [(item.id, item.position)]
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


@pytest.mark.parametrize(
    "case",
    [
        "transfer",
        "replace-before-preparation",
        "replace-after-preparation",
        "stale-attempt",
        "deadline-close",
        "deadline-transfer",
        "deadline-archive",
        "settled-during-preparation",
        "closed-target",
        "legacy-closed-target",
        "missing-copy-snapshot",
    ],
)
def test_pending_payload_and_options_use_item_encoding_hooks(db_uri, case):
    # Opaque storage and copied attachment references must survive lifecycle transfer too.
    class EncodedStore(SqlAlchemyConversationStore):
        on_encode = None

        def _encode_item_data(self, data_json: str) -> str:
            encoded = base64.b64encode(data_json.encode()).decode("ascii")
            if self.on_encode is not None:
                callback, self.on_encode = self.on_encode, None
                callback()
            return encoded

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
    from omnigent.stores.conversation_store import (
        PROJECT_IDENTITY_LABEL_KEY,
        PROJECT_IDENTITY_ROLLOVER_PREFIX,
    )

    target = restarted.create_conversation()
    role = uuid4().hex
    restarted.set_labels(
        session.id,
        {
            PROJECT_IDENTITY_LABEL_KEY: role,
            PROJECT_IDENTITY_ROLLOVER_PREFIX + "successor": target.id,
        },
    )
    restarted.set_labels(
        target.id,
        {
            PROJECT_IDENTITY_LABEL_KEY: role,
            PROJECT_IDENTITY_ROLLOVER_PREFIX + "predecessor": session.id,
        },
    )
    source_file, copied_file = uuid4().hex, uuid4().hex
    opaque = _input("encoded attachment")
    opaque.data.content.append({"type": "input_file", "file_id": source_file})
    [pending] = restarted.append(session.id, [opaque])
    from tests._helpers.statements import recorded_statements

    prefix = PROJECT_IDENTITY_ROLLOVER_PREFIX
    attempt = uuid4().hex
    expected_generations = {(pending.id, pending.position)}
    replacement = []

    def replace_pending():
        if case == "replace-before-preparation":
            observed = restarted.get_labels(session.id, (prefix + "transfer_attempt",)).get(
                prefix + "transfer_attempt"
            )
            assert restarted.reopen_pending_inputs(session.id, attempt_id=observed)
        # With Factory off, admission ignores a retained closure. Positions still change.
        restarted.settle_pending_inputs(session.id, cancel=True)
        newer = opaque.model_copy(
            update={
                "data": opaque.data.model_copy(
                    update={
                        "content": [
                            {"type": "input_text", "text": "replacement attachment"},
                            {"type": "input_file", "file_id": replacement_file},
                        ]
                    }
                )
            }
        )
        replacement.extend(restarted.append(session.id, [newer]))
        assert replacement[0].id == pending.id and replacement[0].position != pending.position

    if case != "transfer":
        from omnigent.util.session_lifecycle import SessionArchiveDeferred, session_archive_guard

        replacement_file, replacement_copy = uuid4().hex, uuid4().hex
        if case == "deadline-close":
            allowed = [True]

            def expire_close(_conn, _cursor, sql, *_args):
                if sql.lstrip().upper().startswith(("INSERT", "UPDATE")) and (
                    "conversation_labels" in sql
                ):
                    allowed[0] = False

            event.listen(restarted._conv_engine, "before_cursor_execute", expire_close)
            try:
                with session_archive_guard(session.id, lambda: allowed[0]):
                    with pytest.raises(SessionArchiveDeferred):
                        restarted.transfer_pending_inputs(
                            session.id, target.id, close_only=True, attempt_id=attempt
                        )
            finally:
                event.remove(restarted._conv_engine, "before_cursor_execute", expire_close)
            assert not allowed[0]
            assert (
                restarted.get_labels(
                    session.id, (prefix + "inputs_closed", prefix + "transfer_attempt")
                )
                == {}
            )
            assert restarted.list_pending_inputs(session.id) == [pending]
            return
        assert restarted.transfer_pending_inputs(
            session.id, target.id, close_only=True, attempt_id=attempt
        )
        if case == "missing-copy-snapshot":
            with recorded_statements(engines=[restarted._conv_engine]) as statements:
                assert not restarted.transfer_pending_inputs(
                    session.id,
                    target.id,
                    attempt_id=attempt,
                    file_id_map={source_file: copied_file},
                )
            assert statements == []
            assert restarted.list_pending_inputs(session.id) == [pending]
            assert restarted.list_pending_inputs(target.id) == []
            return
        if case == "deadline-archive":
            assert restarted.transfer_pending_inputs(
                session.id,
                target.id,
                attempt_id=attempt,
                file_id_map={source_file: copied_file},
                expected_input_generations=expected_generations,
            )
            before = restarted.get_conversation(session.id)
            allowed = [True]

            def expire_archive(_conn, _cursor, sql, *_args):
                if sql.lstrip().upper().startswith("UPDATE CONVERSATIONS") and "archived" in sql:
                    allowed[0] = False

            event.listen(restarted._conv_engine, "before_cursor_execute", expire_archive)
            try:
                with session_archive_guard(session.id, lambda: allowed[0], attempt_id=attempt):
                    with pytest.raises(SessionArchiveDeferred):
                        restarted.update_conversation(session.id, archived=True)
            finally:
                event.remove(restarted._conv_engine, "before_cursor_execute", expire_archive)
            assert not allowed[0]
            after = restarted.get_conversation(session.id)
            assert not after.archived and after.labels == before.labels
            assert restarted.list_pending_inputs(session.id) == []
            [moved] = restarted.list_pending_inputs(target.id)
            assert moved.id == pending.id and moved.data.content[-1]["file_id"] == copied_file
            return
        if case == "replace-before-preparation":
            replace_pending()
            attempt = uuid4().hex
            assert restarted.transfer_pending_inputs(
                session.id, target.id, close_only=True, attempt_id=attempt
            )
        elif case == "replace-after-preparation":
            # A Factory-off replacement invalidates the already encoded generation.
            restarted.on_encode = replace_pending
        elif case == "stale-attempt":
            winner = uuid4().hex
            assert restarted.transfer_pending_inputs(
                session.id, target.id, close_only=True, attempt_id=winner
            )
            assert not restarted.reopen_pending_inputs(session.id, attempt_id=attempt)
        elif case == "settled-during-preparation":
            restarted.on_encode = lambda: restarted.settle_pending_inputs(session.id, cancel=True)
        elif case in {"closed-target", "legacy-closed-target"}:
            # A successor stopped during preparation cannot receive the source queue.
            def close_target():
                if case == "closed-target":
                    restarted.set_labels(target.id, {"omnigent.closed": "true"})
                else:
                    restarted.update_conversation(target.id, title=f"Lead:closed:{target.id}")

            restarted.on_encode = close_target
        allowed = [True]

        def expire_transfer(_conn, _cursor, sql, *_args):
            if sql.lstrip().upper().startswith("INSERT") and "conversation_items" in sql:
                allowed[0] = False

        with ExitStack() as guard:
            if case == "deadline-transfer":
                event.listen(restarted._conv_engine, "before_cursor_execute", expire_transfer)
                guard.callback(
                    event.remove, restarted._conv_engine, "before_cursor_execute", expire_transfer
                )
                guard.enter_context(session_archive_guard(session.id, lambda: allowed[0]))
                guard.enter_context(pytest.raises(SessionArchiveDeferred))
            result = restarted.transfer_pending_inputs(
                session.id,
                target.id,
                file_id_map={source_file: copied_file},
                attempt_id=attempt,
                expected_input_generations=expected_generations,
            )
            assert result is (case == "settled-during-preparation")
        assert restarted.list_pending_inputs(target.id) == []
        if case == "deadline-transfer":
            assert not allowed[0]
            assert restarted.list_pending_inputs(session.id) == [pending]
            assert restarted.get_labels(
                session.id, (prefix + "inputs_closed", prefix + "transfer_attempt")
            ) == {prefix + "inputs_closed": target.id, prefix + "transfer_attempt": attempt}
        elif case == "stale-attempt":
            assert restarted.get_labels(session.id, (prefix + "transfer_attempt",)) == {
                prefix + "transfer_attempt": winner
            }
            assert restarted.list_pending_inputs(session.id) == [pending]
            assert restarted.transfer_pending_inputs(
                session.id,
                target.id,
                attempt_id=winner,
                file_id_map={source_file: copied_file},
                expected_input_generations=expected_generations,
            )
            [moved] = restarted.list_pending_inputs(target.id)
            assert moved.data.content[-1]["file_id"] == copied_file
        elif case == "settled-during-preparation":
            assert restarted.list_pending_inputs(session.id) == []
        elif case in {"closed-target", "legacy-closed-target"}:
            assert restarted.list_pending_inputs(session.id) == [pending]
            assert restarted.get_labels(
                session.id, (prefix + "inputs_closed", prefix + "transfer_attempt")
            ) == {prefix + "inputs_closed": target.id, prefix + "transfer_attempt": attempt}
        else:
            assert restarted.list_pending_inputs(session.id) == replacement
            attempt = uuid4().hex
            assert restarted.transfer_pending_inputs(
                session.id, target.id, close_only=True, attempt_id=attempt
            )
            assert restarted.transfer_pending_inputs(
                session.id,
                target.id,
                file_id_map={replacement_file: replacement_copy},
                attempt_id=attempt,
                expected_input_generations={(replacement[0].id, replacement[0].position)},
            )
            [moved] = restarted.list_pending_inputs(target.id)
            assert moved.data.content == [
                {"type": "input_text", "text": "replacement attachment"},
                {"type": "input_file", "file_id": replacement_copy},
            ]
        return
    with recorded_statements(engines=[restarted._conv_engine]) as statements:
        assert restarted.transfer_pending_inputs(
            session.id, target.id, close_only=True, attempt_id=attempt
        )
        assert restarted.transfer_pending_inputs(
            session.id,
            target.id,
            file_id_map={source_file: copied_file},
            attempt_id=attempt,
            expected_input_generations=expected_generations,
        )
    label_reads = [
        sql.replace('"', "").replace("`", "")
        for sql in statements
        if sql.startswith("SELECT") and "conversation_labels" in sql
    ]
    projections = [
        sql
        for sql in label_reads
        if sql.startswith("SELECT conversation_labels.key, conversation_labels.value")
    ]
    assert len(projections) == 4
    assert all(".key IN (" in sql for sql in projections)
    # MySQL's label upsert also makes at most three single-key primary-key reads.
    assert len(label_reads) <= 7
    assert all(sql in projections or ".key =" in sql for sql in label_reads)
    [moved] = EncodedStore(db_uri).list_pending_inputs(target.id)
    assert moved.id == pending.id
    assert moved.data.content == [
        {"type": "input_text", "text": "encoded attachment"},
        {"type": "input_file", "file_id": copied_file},
    ]
    assert restarted.transfer_pending_inputs(
        session.id, target.id, attempt_id=attempt, expected_input_generations=set()
    )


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


@pytest.mark.parametrize("case", ["sparse", "sparse-gaps", "saturated", "exact-cap"])
def test_unconfirmed_notice_scan_bounds_rows_before_filtering(db_uri, case):
    # Sparse receipts and a full page must not hide an unbounded database scan.
    from omnigent.entities.conversation import ErrorData
    from omnigent.stores.conversation_store import UNCONFIRMED_INPUT_RESPONSE_ID

    store = SqlAlchemyConversationStore(db_uri)
    conversation = store.create_conversation()
    cap = MAX_PENDING_INPUTS * 4

    def history_item(unconfirmed=False):
        return NewConversationItem(
            type="error",
            response_id=UNCONFIRMED_INPUT_RESPONSE_ID if unconfirmed else "other-error",
            data=ErrorData(
                code="input_unconfirmed" if unconfirmed else "other",
                message="History",
                source="harness",
            ),
        )

    # Older matching history must not affect this snapshot or its scan budget.
    store.append(conversation.id, [history_item(True) for _ in range(cap * 10)])
    position = store.get_conversation(conversation.id, label_keys=()).next_position
    rows = cap if case == "exact-cap" else cap + 2
    store.append(
        conversation.id,
        [
            history_item(index in {0, 150, 300, cap + 1} if case.startswith("sparse") else True)
            for index in range(rows)
        ],
    )
    if case == "sparse-gaps":
        with store._conv_session_immediate("test_sparse_receipt_history") as db:
            db.execute(
                delete(SqlConversationItem).where(
                    SqlConversationItem.conversation_id == conversation.id,
                    SqlConversationItem.position > position,
                    SqlConversationItem.position < position + cap + 1,
                )
            )
            db.commit()
    queries = []

    def capture(_conn, _cursor, statement, parameters, _context, _many):
        if statement.lstrip().upper().startswith("SELECT"):
            queries.append((statement, parameters))

    event.listen(store._conv_engine, "before_cursor_execute", capture)
    try:
        result = store.count_unconfirmed_inputs_since(conversation.id, position)
    finally:
        event.remove(store._conv_engine, "before_cursor_execute", capture)
    assert len(queries) <= 2
    [(statement, parameters)] = [
        query for query in queries if "FROM conversation_items" in query[0]
    ]
    predicate = statement.upper().partition("WHERE")[2]
    assert "RESPONSE_ID =" not in predicate and "TYPE =" not in predicate
    assert "POSITION <" in predicate and "ORDER BY" in predicate and "LIMIT" in predicate
    expected = 1 if case == "sparse-gaps" else 3 if case == "sparse" else MAX_PENDING_INPUTS + 1
    assert result.count == expected
    assert result.truncated is (case != "exact-cap")
    dialect = store._conv_engine.dialect.name
    if dialect in {"sqlite", "postgresql"}:
        with store._conv_engine.connect() as connection:
            if dialect == "postgresql":
                connection.exec_driver_sql("ANALYZE conversation_items")
            prefix = (
                "EXPLAIN QUERY PLAN " if dialect == "sqlite" else "EXPLAIN (ANALYZE, FORMAT JSON) "
            )
            plan = connection.exec_driver_sql(prefix + statement, parameters).all()
        print(f"{dialect} unconfirmed scan plan: {list(map(tuple, plan))}")
        assert "ix_conversation_items_conversation_id_position" in str(list(map(tuple, plan)))
        if dialect == "sqlite":
            assert "TEMP B-TREE" not in str(plan)
        else:
            root = plan[0][0][0]["Plan"]
            assert root["Node Type"] == "Limit" and root["Actual Rows"] <= cap + 1

            def scan_nodes(node):
                yield node
                for child in node.get("Plans", []):
                    yield from scan_nodes(child)

            nodes = list(scan_nodes(root))
            assert not any(node["Node Type"] == "Seq Scan" for node in nodes)
            assert all(node["Plan Rows"] <= cap + 1 for node in nodes)
            assert all(node["Actual Rows"] <= cap + 1 for node in nodes)


def test_transfers_leave_only_the_bounded_pending_queue_hidden_from_history(db_uri):
    # Repeated rollback cycles must not accumulate invisible rows before a page's LIMIT.
    from omnigent.db.db_models import current_workspace_id
    from omnigent.stores.conversation_store import (
        PROJECT_IDENTITY_LABEL_KEY,
        PROJECT_IDENTITY_ROLLOVER_PREFIX,
    )
    from tests._helpers.statements import recorded_statements

    store = SqlAlchemyConversationStore(db_uri)
    source = store.create_conversation()
    target = store.create_conversation()
    prefix = PROJECT_IDENTITY_ROLLOVER_PREFIX
    identity = uuid4().hex
    store.set_labels(
        source.id, {PROJECT_IDENTITY_LABEL_KEY: identity, prefix + "successor": target.id}
    )
    store.set_labels(
        target.id, {PROJECT_IDENTITY_LABEL_KEY: identity, prefix + "predecessor": source.id}
    )
    for _ in range(3):
        batch = store.append(source.id, [_input() for _ in range(MAX_PENDING_INPUTS)])
        attempt = uuid4().hex
        assert store.transfer_pending_inputs(
            source.id, target.id, close_only=True, attempt_id=attempt
        )
        assert store.transfer_pending_inputs(
            source.id,
            target.id,
            attempt_id=attempt,
            expected_input_generations={(item.id, item.position) for item in batch},
        )
        assert store.reopen_pending_inputs(source.id, attempt_id=attempt)
        for item in batch:
            assert store.transition_pending_input(
                target.id, item.id, expected="in_progress", status="incomplete"
            )
        store.append(
            target.id,
            [
                NewConversationItem(
                    type="message",
                    response_id="echo",
                    stable_id=item.id,
                    replaces_pending_id=item.id,
                    data=item.data,
                )
                for item in batch
            ],
        )
    store.append(source.id, [_input() for _ in range(MAX_PENDING_INPUTS)])
    visible = store.append(
        source.id,
        [
            NewConversationItem(
                type="message",
                response_id="answer",
                data=MessageData(role="assistant", agent="test", content=[]),
            )
            for _ in range(5)
        ],
    )
    with recorded_statements(db_uri) as statements:
        page = store.list_items(source.id, limit=5)
    assert [item.id for item in page.data] == [item.id for item in visible]
    assert not page.has_more
    assert len([sql for sql in statements if "FROM conversation_items" in sql]) == 1
    with store._conv_session("test_hidden_page_budget") as session:
        physical_rows = list(
            session.scalars(
                select(SqlConversationItem.id).where(
                    SqlConversationItem.workspace_id == current_workspace_id(),
                    SqlConversationItem.conversation_id == source.id,
                )
            )
        )
    assert len(physical_rows) <= 5 + MAX_PENDING_INPUTS
