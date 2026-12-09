"""Pending startup messages reuse item status, ordering, encryption and deletion."""

import asyncio
import base64
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import event, select, text, update
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlConversationItem, current_workspace_id, workspace_scope
from omnigent.db.enum_codecs import encode_item_status
from omnigent.entities.conversation import MessageData, NewConversationItem, StartupInputOptions
from omnigent.errors import OmnigentError
from omnigent.server.feature_flags import Feature, resolve_feature_flags
from omnigent.stores.conversation_store import (
    MAX_PENDING_INPUTS,
    PENDING_INPUT_RESPONSE_ID,
    STARTUP_LABEL,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests._helpers.saved_inputs import seed_saved_inputs
from tests._helpers.statements import recorded_statements

_READER_STATES = {
    "empty": (),
    "waiting": ("in_progress",),
    "failed": ("failed",),
    "mixed": ("failed", "in_progress"),
    "incomplete": ("incomplete",),
}


async def _measure_disabled_reader(store, operation, statuses, *, delivery_enabled=False):
    from omnigent.runtime import pending_inputs
    from omnigent.server.host_registry import HostRegistry
    from omnigent.server.startup_inputs import ManagedStartupInputs, restore_pending_inputs

    class DrainWake(asyncio.Event):
        async def wait(self):
            paused.set()
            return await super().wait()

    store.saved_message_delivery_enabled = lambda: delivery_enabled
    runner_id, host_id = uuid4().hex, uuid4().hex
    conversation = store.create_conversation(
        labels={STARTUP_LABEL: "ready"}, runner_id=runner_id, agent_id=uuid4().hex
    )
    store.set_host_id(conversation.id, host_id, "/tmp/reader-workspace")
    identifiers = [uuid4().hex for _ in statuses]
    if statuses:
        store.append(
            conversation.id,
            [
                _input().model_copy(update={"status": status, "stable_id": identifiers[index]})
                for index, status in enumerate(statuses)
            ],
        )
    inputs = ManagedStartupInputs(store, HostRegistry())
    app = SimpleNamespace(
        state=SimpleNamespace(
            tunnel_registry={runner_id: object()}, feature_flags=resolve_feature_flags({})
        )
    )
    assert app.state.feature_flags.enabled(Feature.HOST_SAVED_INPUT_SCAN)
    key = (current_workspace_id(), conversation.id)
    held_delivery = asyncio.create_task(asyncio.Event().wait())
    inputs._deliveries[key] = held_delivery
    paused = asyncio.Event()
    result = None
    try:
        with recorded_statements(engines=[store._conv_engine]) as statements:
            if operation in ("append", "append_saved"):
                added = _input().model_copy(
                    update={
                        "response_id": "ordinary"
                        if operation == "append"
                        else PENDING_INPUT_RESPONSE_ID
                    }
                )
                result = [item.status for item in store.append(conversation.id, [added])]
                identifiers.append(added.stable_id)
            elif operation in ("settle", "cancel_store"):
                result = [
                    identifiers.index(item_id)
                    for item_id in store.settle_pending_inputs(
                        conversation.id, cancel=operation == "cancel_store"
                    )
                ]
            elif operation == "cancel":
                await inputs.cancel(conversation.id)
            elif operation == "retry":
                result = await inputs.retry(conversation.id)
            elif operation == "snapshot":
                queued, failed = await inputs.snapshot(conversation.id)
                result = [len(queued), len(failed)]
            elif operation == "withdraw":
                result = await inputs.drop_unclaimed(
                    conversation.id, lambda item: False, note_id="inspect", note=str
                )
            elif operation in ("pending_page", "pending_list"):
                rows = (
                    store.list_pending_inputs_page(conversation.id)[0]
                    if operation == "pending_page"
                    else store.list_pending_inputs(conversation.id)
                )
                result = [(identifiers.index(item.id), item.status) for item in rows]
            elif operation == "restore":
                await restore_pending_inputs(store, conversation.id)
            elif operation == "undelivered":
                result = await inputs.has_undelivered(conversation.id)
            elif operation == "recovery":
                result = [
                    await inputs._recover_session(
                        app, conversation.id, SimpleNamespace(host_id=host_id)
                    )
                    for _ in range(2)
                ]
            elif operation == "drain":
                drain = asyncio.create_task(inputs._drain(app, key, DrainWake()))
                waiter = asyncio.create_task(paused.wait())
                try:
                    await asyncio.wait_for(
                        asyncio.wait([drain, waiter], return_when=asyncio.FIRST_COMPLETED), 10
                    )
                    if drain.done():
                        await drain
                finally:
                    drain.cancel()
                    waiter.cancel()
                    await asyncio.gather(drain, waiter, return_exceptions=True)
            else:
                raise AssertionError(operation)
        data = [
            statement
            for statement in statements
            if statement.lstrip().upper().startswith(("SELECT", "INSERT", "UPDATE", "DELETE"))
        ]
        writes = [statement for statement in data if not statement.startswith("SELECT")]
        locks = sum(
            statement.startswith("UPDATE conversations SET updated_at = updated_at")
            or "FOR UPDATE" in statement
            for statement in data
        )
        remaining = [
            (identifiers.index(item.id), item.status)
            for item in store.list_pending_inputs(conversation.id)
        ]
        current = store.get_conversation(conversation.id)
        assert current is not None
        restored = [
            index
            for index, _ in remaining
            if pending_inputs.pending_id_for_stable_id(conversation.id, identifiers[index])
            is not None
        ]
        return {
            "statements": len(data),
            "locks": locks,
            "writes": writes,
            "label": current.labels.get(STARTUP_LABEL),
            "remaining": remaining,
            "result": result,
            "restored": restored,
            "watches": sorted(
                identifiers.index(item_id) for _, _, item_id in inputs._receipt_watches
            ),
        }
    finally:
        await inputs.shutdown()
        pending_inputs.reset_for_tests()


@pytest.mark.parametrize("state", _READER_STATES)
@pytest.mark.parametrize(
    "operation",
    [
        "append",
        "append_saved",
        "settle",
        "cancel_store",
        "cancel",
        "retry",
        "snapshot",
        "withdraw",
        "pending_page",
        "pending_list",
        "restore",
        "undelivered",
        "drain",
        "recovery",
    ],
)
def test_disabled_readers_preserve_queue_states(db_uri, monkeypatch, operation, state):
    """Guard failed-only host sweeps and reader decisions that empty-queue budgets miss."""
    monkeypatch.setattr("time.time", lambda: 1_800_000_000.0)
    store = SqlAlchemyConversationStore(db_uri)
    if store._conv_engine.dialect.name != "sqlite":
        pytest.skip("Statement reference counts were measured on SQLite")
    measured = asyncio.run(_measure_disabled_reader(store, operation, _READER_STATES[state]))
    expected_counts = {
        "append": (7, 7, 7, 7, 7),
        "append_saved": (7, 7, 7, 7, 7),
        "settle": (4, 4, 4, 4, 4),
        "cancel_store": (4, 5, 5, 5, 4),
        "cancel": (2, 7, 7, 7, 6),
        "retry": (1, 1, 5, 5, 1),
        "snapshot": (4, 4, 8, 8, 4),
        "withdraw": (1, 1, 1, 1, 1),
        "pending_page": (1, 1, 1, 1, 1),
        "pending_list": (1, 1, 1, 1, 1),
        "restore": (1, 1, 1, 1, 5),
        "undelivered": (1, 1, 1, 1, 1),
        "drain": (9, 4, 9, 4, 4),
        "recovery": (12, 8, 8, 8, 8),
    }
    assert (
        measured["statements"] == expected_counts[operation][list(_READER_STATES).index(state)]
    ), measured
    settles = (
        operation in ("settle", "cancel_store")
        or (operation == "cancel" and state != "empty")
        or (operation == "drain" and state in ("empty", "failed"))
        or (operation == "recovery" and state == "empty")
    )
    retries = operation == "retry" and state in ("failed", "mixed")
    locks = int(settles or retries or operation in ("append", "append_saved"))
    writes = 2 * locks
    if operation in ("append", "append_saved"):
        writes = 4 if operation == "append" else 3
    elif operation in ("cancel_store", "cancel") and state in ("waiting", "failed", "mixed"):
        writes = 3
    assert measured["locks"] == locks
    assert len(measured["writes"]) == writes
    remaining = list(enumerate(_READER_STATES[state]))
    label = None if settles and state == "empty" else "ready"
    if operation in ("cancel_store", "cancel") and state != "empty":
        remaining = [(index, status) for index, status in remaining if status == "incomplete"]
        label = "cancelled" if remaining else None
    elif operation == "retry":
        remaining = [
            (index, "in_progress" if status == "failed" else status) for index, status in remaining
        ]
    elif operation == "append_saved":
        remaining.append((len(remaining), "in_progress"))
    assert measured["label"] == label
    assert measured["remaining"] == remaining
    expected_result = None
    if operation == "undelivered":
        expected_result = state in ("waiting", "mixed", "incomplete")
    elif operation == "recovery":
        expected_result = [state in ("waiting", "mixed")] * 2
    elif operation in ("append", "append_saved"):
        expected_result = ["in_progress"]
    elif operation in ("settle", "cancel_store"):
        expected_result = [0] if state == "incomplete" else []
    elif operation == "retry":
        expected_result = retries
    elif operation == "snapshot":
        expected_result = [
            sum(status != "failed" for status in _READER_STATES[state]),
            int(state in ("failed", "mixed")),
        ]
    elif operation == "withdraw":
        expected_result = 0
    elif operation in ("pending_page", "pending_list"):
        expected_result = remaining
    assert measured["result"] == expected_result
    assert measured["restored"] == (
        [0] if operation == "restore" and state == "incomplete" else []
    )
    assert measured["watches"] == (
        [0] if operation in ("cancel", "drain", "recovery") and state == "incomplete" else []
    )


@pytest.mark.parametrize("state", ["failed", "empty"])
def test_enabled_recovery_preserves_retained_failures(db_uri, state):
    """Only genuinely empty queues need label cleanup on repeated enabled host sweeps."""
    store = SqlAlchemyConversationStore(db_uri)
    measured = asyncio.run(
        _measure_disabled_reader(store, "recovery", _READER_STATES[state], delivery_enabled=True)
    )
    assert measured["locks"] == int(state == "empty"), measured
    mutations = [
        statement
        for statement in measured["writes"]
        if not statement.startswith("UPDATE conversations SET updated_at = updated_at")
    ]
    assert len(mutations) == int(state == "empty"), measured
    assert measured["result"] == [False, False]
    assert measured["remaining"] == ([(0, "failed")] if state == "failed" else [])
    assert measured["label"] == ("ready" if state == "failed" else None)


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
    features = resolve_feature_flags({"OMNIGENT_FEATURES": "saved_message_delivery"})
    store.saved_message_delivery_enabled = lambda: features.enabled(Feature.SAVED_MESSAGE_DELIVERY)
    session = store.create_conversation()
    saved = store.append(session.id, [_input() for _ in range(MAX_PENDING_INPUTS)])
    with pytest.raises(OmnigentError, match="Undelivered messages are piling up"):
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
    plan_text = str(plan)
    assert any(
        index in plan_text
        for index in (
            "ix_conversation_items_response_id",
            "ix_conversation_items_pending_status_position",
        )
    ), plan_text
    assert "ix_conversation_items_conversation_id_position" not in plan_text, plan_text
    assert "SCAN conversation_items" not in plan_text, plan_text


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


def test_retry_plan_avoids_transcript_history(db_uri):
    # A position-index scan can hide behind a small retry result as transcript history grows.
    store = SqlAlchemyConversationStore(db_uri)
    dialect = store._conv_engine.dialect.name
    if dialect not in {"sqlite", "postgresql"}:
        pytest.skip("Retry plan coverage uses SQLite and PostgreSQL EXPLAIN")
    store.saved_message_delivery_enabled = lambda: True
    conversation = store.create_conversation()
    store.append(
        conversation.id,
        [_input().model_copy(update={"response_id": "history"}) for _ in range(1000)],
    )
    failed = seed_saved_inputs(
        store,
        conversation.id,
        [_input().model_copy(update={"status": "failed"}) for _ in range(101)],
    )[0]
    seed_saved_inputs(store, conversation.id, [_input() for _ in range(MAX_PENDING_INPUTS - 1)])
    statements = []

    def capture(connection, cursor, statement, parameters, context, executemany):
        if (
            statement.lstrip().upper().startswith("SELECT")
            and "FROM conversation_items" in statement
        ):
            statements.append((statement, parameters))

    event.listen(store._conv_engine, "before_cursor_execute", capture)
    try:
        assert store.retry_pending_inputs(conversation.id) == 1
    finally:
        event.remove(store._conv_engine, "before_cursor_execute", capture)
    with store._conv_engine.connect() as connection:
        if dialect == "postgresql":
            connection.exec_driver_sql("ANALYZE conversation_items")
        prefix = "EXPLAIN QUERY PLAN " if dialect == "sqlite" else "EXPLAIN "
        plans = [
            str(connection.exec_driver_sql(prefix + statement, parameters).all())
            for statement, parameters in statements
        ]
    assert plans
    print(f"{dialect} Retry plans: {plans}")
    assert all("ix_conversation_items_conversation_id_position" not in plan for plan in plans), (
        plans
    )
    assert all("ix_conversation_items_pending_status_position" in plan for plan in plans), plans
    assert store.get_item(conversation.id, failed.id).status == "in_progress"
    assert store.retry_pending_inputs(conversation.id) == 0
    assert store.settle_pending_inputs(conversation.id, cancel=True) == []


@pytest.mark.parametrize("initial,target", [("in_progress", "failed"), ("failed", "in_progress")])
def test_snapshot_classifies_concurrent_status_changes_once(db_uri, initial, target):
    """A real status commit between selections must neither duplicate nor hide an input."""
    store = SqlAlchemyConversationStore(db_uri)
    writer = SqlAlchemyConversationStore(db_uri)
    store.saved_message_delivery_enabled = lambda: True
    conversation = store.create_conversation(labels={STARTUP_LABEL: "ready"})
    item = store.append(conversation.id, [_input().model_copy(update={"status": initial})])[0]
    changed = False

    def transition(connection, cursor, statement, parameters, context, executemany):
        nonlocal changed
        if changed or not statement.lstrip().upper().startswith("SELECT"):
            return
        if not any(
            key.startswith("status") and value == encode_item_status("failed")
            for bindings in context.compiled_parameters or []
            for key, value in bindings.items()
        ):
            return
        changed = True
        assert writer.transition_pending_input(
            conversation.id, item.id, expected=initial, status=target
        )

    with ExitStack() as listeners:
        event.listen(store._conv_engine, "before_cursor_execute", transition)
        listeners.callback(event.remove, store._conv_engine, "before_cursor_execute", transition)
        items, neighbors = store.pending_input_snapshot(conversation.id, "ready")
    assert changed
    assert [(row.id, row.status) for row in items] == [(item.id, target)]
    assert set(neighbors) == ({item.id} if target == "failed" else set())
    assert writer.list_pending_inputs(conversation.id)[0].status == target


@pytest.mark.parametrize("path", ["count", "snapshot", "hot", "settle"])
def test_pending_status_seeks_are_index_bounded(db_uri, path):
    # Small results can hide scans of retained failures or transcript history.
    store = SqlAlchemyConversationStore(db_uri)
    dialect = store._conv_engine.dialect.name
    if dialect not in {"sqlite", "postgresql"}:
        pytest.skip("Status seek plans use SQLite and PostgreSQL EXPLAIN")
    store.saved_message_delivery_enabled = lambda: True
    conversation = store.create_conversation(labels={STARTUP_LABEL: "pending"})
    store.append(
        conversation.id,
        [_input().model_copy(update={"response_id": "history"}) for _ in range(10000)],
    )
    failures = seed_saved_inputs(
        store,
        conversation.id,
        [
            _input().model_copy(update={"status": "failed"})
            for _ in range(196 if path == "count" else 197)
        ],
    )
    waiting = seed_saved_inputs(
        store,
        conversation.id,
        [
            _input().model_copy(update={"status": status})
            for status in ("completed", "in_progress", "incomplete")
        ],
    )
    if path == "settle":
        overflow = store.append(
            conversation.id, [_input().model_copy(update={"response_id": "history"})]
        )[0]
        with store._conv_session_immediate("seed_legacy_saved_input_overflow") as session:
            session.execute(
                update(SqlConversationItem)
                .where(
                    SqlConversationItem.conversation_id == conversation.id,
                    SqlConversationItem.id == overflow.id,
                )
                .values(response_id=PENDING_INPUT_RESPONSE_ID, status=encode_item_status("failed"))
            )
    statements = []

    def capture(connection, cursor, statement, parameters, context, executemany):
        if (
            statement.lstrip().upper().startswith("SELECT")
            and (
                "conversation_items.status" in statement
                or (path == "settle" and "FROM conversation_items" in statement)
            )
            and "LIMIT" in statement.upper()
        ):
            statements.append((statement, parameters))

    event.listen(store._conv_engine, "before_cursor_execute", capture)
    try:
        if path == "count":
            with store._conv_session_immediate("measure_waiting_count") as session:
                from omnigent.stores.conversation_store.sqlalchemy_store import (
                    _count_waiting_inputs,
                )

                assert _count_waiting_inputs(session, conversation.id, "pending") == 3
        elif path == "snapshot":
            items, _ = store.pending_input_snapshot(conversation.id, "pending")
            assert {item.id for item in items} == {item.id for item in waiting + failures[-5:]}
        elif path == "settle":
            with pytest.raises(OmnigentError, match="Too many startup inputs to settle"):
                store.settle_pending_inputs(conversation.id)
        else:
            assert store.list_pending_inputs_by_status(conversation.id) == waiting
            assert (
                store.list_pending_inputs_by_status(conversation.id, statuses=("incomplete",))
                == waiting[-1:]
            )
            assert (
                store.list_pending_inputs_by_status(
                    conversation.id, statuses=("in_progress", "incomplete"), limit=1
                )
                == waiting[1:2]
            )
    finally:
        event.remove(store._conv_engine, "before_cursor_execute", capture)
    assert statements
    if path == "snapshot":
        assert len(statements) == 1, statements
        assert statements[0][0].upper().count("LIMIT") == 4, statements
    if path != "settle":
        assert any("conversation_items.status =" in sql for sql, _ in statements), statements
    assert all("conversation_items.status IN" not in sql for sql, _ in statements), statements
    with store._conv_engine.connect() as connection:
        if dialect == "postgresql":
            connection.exec_driver_sql("ANALYZE conversation_items")
        prefix = "EXPLAIN QUERY PLAN " if dialect == "sqlite" else "EXPLAIN "
        for statement, parameters in statements:
            plan = str(connection.exec_driver_sql(prefix + statement, parameters).all())
            print(f"{dialect} {path}: {plan}")
            expected_indexes = (
                ("ix_conversation_items_pending_status_position",)
                if "conversation_items.status =" in statement
                else (
                    "ix_conversation_items_response_id",
                    "ix_conversation_items_pending_status_position",
                )
            )
            assert any(index in plan for index in expected_indexes), plan
            assert "ix_conversation_items_conversation_id_position" not in plan, plan
            assert "Seq Scan" not in plan and "SCAN conversation_items" not in plan, plan
            if dialect == "postgresql" and path == "settle":
                nodes = [
                    connection.exec_driver_sql(
                        "EXPLAIN (ANALYZE, FORMAT JSON) " + statement, parameters
                    ).scalar_one()[0]["Plan"]
                ]
                while nodes:
                    node = nodes.pop()
                    examined = (
                        node["Actual Rows"]
                        + node.get("Rows Removed by Filter", 0)
                        + node.get("Rows Removed by Index Recheck", 0)
                    )
                    assert examined <= 201, node
                    nodes.extend(node.get("Plans", []))
            elif "conversation_items.id >=" not in statement:
                assert "Sort" not in plan and "TEMP B-TREE" not in plan, plan


def test_flag_off_settlement_keeps_the_original_statement_budget(db_uri):
    # Startup completion must not add per-session queries while delivery changes are off.
    store = SqlAlchemyConversationStore(db_uri)
    store.saved_message_delivery_enabled = lambda: False
    conversation = store.create_conversation(labels={STARTUP_LABEL: "ready"})
    submitted, queued = store.append(
        conversation.id, [_input().model_copy(update={"status": "incomplete"}), _input()]
    )
    with recorded_statements(engines=[store._conv_engine]) as statements:
        assert store.settle_pending_inputs(conversation.id, cancel=True) == [submitted.id]
    data_statements = [
        statement
        for statement in statements
        if statement.lstrip().upper().startswith(("SELECT", "INSERT", "UPDATE", "DELETE"))
    ]
    assert len(data_statements) == 5, data_statements
    assert store.get_item(conversation.id, queued.id) is None
    assert store.list_pending_inputs(conversation.id) == [submitted]
    assert store.get_labels(conversation.id, (STARTUP_LABEL,)) == {STARTUP_LABEL: "cancelled"}


@pytest.mark.parametrize("row_count", [101, 200])
@pytest.mark.parametrize("cancel", [False, True])
def test_disabling_delivery_does_not_strand_accepted_inputs(db_uri, row_count, cancel):
    """A live rollback must still settle or cancel every previously accepted input atomically."""
    store = SqlAlchemyConversationStore(db_uri)
    enabled = True
    store.saved_message_delivery_enabled = lambda: enabled
    conversation = store.create_conversation(labels={STARTUP_LABEL: "pending"})
    submitted = store.append(
        conversation.id, [_input().model_copy(update={"status": "incomplete"})]
    )[0]
    seed_saved_inputs(
        store,
        conversation.id,
        [_input().model_copy(update={"status": "failed"}) for _ in range(row_count - 1)],
    )
    enabled = False
    assert store.settle_pending_inputs(conversation.id, cancel=cancel) == [submitted.id]
    remaining = store.list_pending_inputs(conversation.id)
    assert len(remaining) == (1 if cancel else row_count)
    assert submitted in remaining
    assert store.get_labels(conversation.id, (STARTUP_LABEL,)) == {
        STARTUP_LABEL: "cancelled" if cancel else "ready"
    }


@pytest.mark.parametrize(
    ("operation", "failures", "expected_statements", "expected_locks"),
    [
        ("retry", 0, 1, 0),
        ("retry", 1, 5, 1),
        ("snapshot", 0, 4, 0),
        ("snapshot", 1, 8, 0),
        ("withdraw", 200, 1, 0),
    ],
)
def test_flag_off_lifecycle_keeps_the_original_statement_budget(
    db_uri, operation, failures, expected_statements, expected_locks
):
    """Guard real-store statement and lock parity for rollback leftovers and retries."""
    from omnigent.server.host_registry import HostRegistry
    from omnigent.server.startup_inputs import ManagedStartupInputs

    store = SqlAlchemyConversationStore(db_uri)
    store.saved_message_delivery_enabled = lambda: True
    conversation = store.create_conversation(labels={STARTUP_LABEL: "ready"})
    if failures:
        seed_saved_inputs(
            store,
            conversation.id,
            [_input().model_copy(update={"status": "failed"}) for _ in range(failures)],
        )
    store.saved_message_delivery_enabled = lambda: False
    inputs = ManagedStartupInputs(store, HostRegistry())
    with recorded_statements(engines=[store._conv_engine]) as statements:
        if operation == "retry":
            assert asyncio.run(inputs.retry(conversation.id)) == bool(failures)
        elif operation == "snapshot":
            queued, failed = asyncio.run(inputs.snapshot(conversation.id))
            assert not queued
            assert len(failed) == failures
        else:
            assert (
                asyncio.run(
                    inputs.drop_unclaimed(
                        conversation.id, lambda item: False, note_id="withdraw", note=str
                    )
                )
                == 0
            )
    data_statements = [
        statement
        for statement in statements
        if statement.lstrip().upper().startswith(("SELECT", "INSERT", "UPDATE", "DELETE"))
    ]
    assert len(data_statements) == expected_statements, data_statements
    locks = [
        statement
        for statement in data_statements
        if statement.startswith("UPDATE conversations SET updated_at = updated_at")
        or "FOR UPDATE" in statement
    ]
    assert len(locks) == expected_locks, locks
    if operation == "retry" and failures:
        assert all(
            item.status == "in_progress" for item in store.list_pending_inputs(conversation.id)
        )


@pytest.mark.parametrize("operation", ["retry", "settle", "cancel"])
def test_retained_failures_do_not_expand_locked_transaction_work(db_uri, operation):
    # Paging alone hides a transaction that still loads every retained failure.
    store = SqlAlchemyConversationStore(db_uri)
    store.saved_message_delivery_enabled = lambda: True
    conversation = store.create_conversation(labels={STARTUP_LABEL: "pending"})
    failures = seed_saved_inputs(
        store,
        conversation.id,
        [_input().model_copy(update={"status": "failed"}) for _ in range(101)],
    )
    seed_saved_inputs(store, conversation.id, [_input() for _ in range(98)])
    submitted = seed_saved_inputs(
        store, conversation.id, [_input().model_copy(update={"status": "incomplete"})]
    )[0]
    examined = {}

    def record_rows(execution):
        result = execution.invoke_statement()
        if execution.is_select and "conversation_items" in str(execution.statement):
            frozen = result.freeze()
            transaction = execution.session.get_transaction()
            examined[transaction] = examined.get(transaction, 0) + len(frozen.data)
            return frozen()
        return result

    event.listen(Session, "do_orm_execute", record_rows, retval=True)
    try:
        if operation == "retry":
            assert store.retry_pending_inputs(conversation.id) == 1
        else:
            assert store.settle_pending_inputs(conversation.id, cancel=operation == "cancel") == [
                submitted.id
            ]
    finally:
        event.remove(Session, "do_orm_execute", record_rows)
    print(f"{operation} item rows read per transaction: {list(examined.values())}")
    assert len(examined) == 1, examined
    assert max(examined.values()) <= (101 if operation == "retry" else 201), examined
    if operation == "retry":
        assert sum(examined.values()) == 100
        assert store.get_item(conversation.id, failures[0].id).status == "in_progress"
    elif operation == "cancel":
        assert store.list_pending_inputs(conversation.id) == [submitted]
        assert store.get_labels(conversation.id, (STARTUP_LABEL,)) == {STARTUP_LABEL: "cancelled"}
    else:
        assert len(store.list_pending_inputs(conversation.id)) == 200
        assert store.get_labels(conversation.id, (STARTUP_LABEL,)) == {STARTUP_LABEL: "ready"}
