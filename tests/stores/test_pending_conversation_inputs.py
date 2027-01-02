"""Pending startup messages reuse item status, ordering, encryption and deletion."""

import asyncio
import base64
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import event, select, text, update
from sqlalchemy.orm import Session

from omnigent.db.db_models import (
    SqlConversationItem,
    SqlConversationLabel,
    current_workspace_id,
    workspace_scope,
)
from omnigent.db.enum_codecs import encode_item_status, encode_item_type
from omnigent.entities.conversation import MessageData, NewConversationItem, StartupInputOptions
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.feature_flags import Feature, resolve_feature_flags
from omnigent.stores.automatic_updates import EXPIRED_AUTOMATIC_LABEL, parse_automatic_expiry
from omnigent.stores.conversation_store import (
    MAX_PENDING_INPUTS,
    MAX_STORED_PENDING_INPUTS,
    PENDING_INPUT_RESPONSE_ID,
    STARTUP_LABEL,
    DeliveryClaim,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.factory_delivery import receipt_bucket
from tests._helpers.import_host_harness import serving_features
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
                result = (await inputs.retry(conversation.id)).changed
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
        "settle": (3, 4, 4, 4, 4),
        "cancel_store": (4, 5, 5, 5, 4),
        "cancel": (2, 6, 7, 6, 5),
        "retry": (1, 1, 3, 3, 1),
        "snapshot": (4, 4, 8, 8, 4),
        "withdraw": (1, 1, 1, 1, 1),
        "pending_page": (1, 1, 1, 1, 1),
        "pending_list": (1, 1, 1, 1, 1),
        "restore": (1, 1, 1, 1, 5),
        "undelivered": (1, 1, 1, 1, 1),
        "drain": (8, 4, 9, 4, 4),
        "recovery": (11, 8, 8, 8, 8),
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


def _input(message="saved prompt", *, factory_source=False, **kwargs):
    return NewConversationItem(
        type="message",
        response_id=PENDING_INPUT_RESPONSE_ID,
        status="in_progress",
        stable_id=uuid4().hex,
        data=MessageData(
            role="user",
            content=[{"type": "input_text", "text": message}],
            startup_options=StartupInputOptions(factory_delivery=True) if factory_source else None,
        ),
        **kwargs,
    )


@pytest.mark.parametrize("conversation_db_uri", ["shared", "separate"], indirect=True)
@pytest.mark.parametrize("complete", [False, True])
@pytest.mark.parametrize("superseded", [False, True])
def test_append_delivery_claim(db_uri, conversation_db_uri, complete, superseded):
    store = SqlAlchemyConversationStore(db_uri, conversation_db_uri)
    worker = store.create_conversation()
    router = store.create_conversation()
    item = _input()
    pin = f"{item.stable_id}:{router.id}"
    current = f"{item.stable_id}:replacement" if superseded else pin
    label_key = "example.delivery"
    store.set_labels(worker.id, {label_key: current})
    claim = DeliveryClaim(worker.id, label_key, pin, item.stable_id, complete=complete)

    if superseded:
        with pytest.raises(OmnigentError, match="Delivery claim changed") as error:
            store.append(router.id, [item], delivery_claim=claim)
        assert error.value.code == ErrorCode.CONFLICT
        assert store.get_item(router.id, item.stable_id) is None
        assert store.get_labels(worker.id, (label_key,)) == {label_key: current}
        return

    assert store.append(router.id, [item], delivery_claim=claim)[0].id == item.stable_id
    assert store.get_labels(worker.id, (label_key,)) == {
        label_key: item.stable_id if complete else pin
    }
    if not complete:
        completed = DeliveryClaim(worker.id, label_key, pin, item.stable_id)
        assert store.append(router.id, [item], delivery_claim=completed)[0].deduplicated
        assert store.get_labels(worker.id, (label_key,)) == {label_key: item.stable_id}
    assert len(store.list_pending_inputs(router.id)) == 1


@pytest.mark.parametrize("factory_source", [False, True], ids=["ordinary", "factory"])
def test_restart_and_concurrent_submission_claims(db_uri, monkeypatch, factory_source):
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
    queued_input = _input("queued during submission", factory_source=factory_source)
    queued = first.append(session.id, [queued_input])[0]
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
    if factory_source:
        assert second.append(session.id, [queued_input])[0].deduplicated
        assert second.factory_delivery_saved(session.id, queued.id)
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


@pytest.mark.parametrize("conversation_db_uri", ["shared", "separate"], indirect=True)
def test_native_receipt_replaces_pending_row_once_and_keeps_order(db_uri, conversation_db_uri):
    store = SqlAlchemyConversationStore(db_uri, conversation_db_uri)
    session = store.create_conversation()
    first, second = store.append(session.id, [_input("first"), _input("second")])
    native = NewConversationItem(
        type="message",
        response_id="native-turn",
        stable_id=uuid4().hex,
        replaces_pending_id=first.id,
        data=first.data,
    )
    with recorded_statements(engines=[store._conv_engine]) as statements:
        committed = store.append(session.id, [native])[0]
    item_reads = [
        sql.replace('"', "").replace("`", "")
        for sql in statements
        if sql.lstrip().upper().startswith("SELECT") and "FROM conversation_items" in sql
    ]
    assert len(item_reads) == 2
    replacement_read = next(sql for sql in item_reads if "conversation_items.id IN" not in sql)
    selected_columns = set(
        re.findall(r"conversation_items\.([a-z_]+)", replacement_read.split("FROM")[0])
    )
    assert selected_columns == {
        "id",
        "position",
        "created_at",
    }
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


@pytest.mark.parametrize("conversation_db_uri", ["shared", "separate"], indirect=True)
def test_receipts_take_each_pending_position_once_in_one_batch(
    db_uri, conversation_db_uri, monkeypatch
):
    store = SqlAlchemyConversationStore(db_uri, conversation_db_uri)
    session = store.create_conversation()
    first, second, waiting = store.append(session.id, [_input(str(i)) for i in range(3)])
    received_at = first.created_at + 60
    monkeypatch.setattr(
        "omnigent.stores.conversation_store.sqlalchemy_store.now_epoch", lambda: received_at
    )

    def receipt(pending_id, data):
        return NewConversationItem(
            type="message",
            response_id="native-turn",
            stable_id=uuid4().hex,
            replaces_pending_id=pending_id,
            data=data,
        )

    batch = [
        receipt(second.id, second.data),
        receipt(f"msg_{first.id}", first.data),
        receipt(first.id, first.data),
        receipt(uuid4().hex, second.data),
    ]
    with recorded_statements(engines=[store._conv_engine]) as statements:
        result = store.append(session.id, batch)
    assert all(item.deduplicated for item in store.append(session.id, batch))
    assert store.list_pending_inputs(session.id) == [waiting]
    assert store.list_items(session.id).data == [result[1], result[0], result[2], result[3]]
    assert [item.created_at for item in result] == [
        second.created_at,
        first.created_at,
        received_at,
        received_at,
    ]

    # One stable-ID probe, one replacement lookup and one full-key delete.
    reads = [sql for sql in statements if "FROM conversation_items" in sql and "SELECT" in sql]
    assert len(reads) == 2, reads
    assert "conversation_items.created_at" in _item_write_predicate(statements)


def test_batched_receipt_only_consumes_one_row_for_an_ambiguous_pending_id(db_uri):
    from omnigent.db.db_models import current_workspace_id

    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation()
    first, second = store.append(session.id, [_input(), _input()])
    with store._conv_session("test_setup") as db:
        row = db.get(
            SqlConversationItem, (current_workspace_id(), session.id, first.id, first.created_at)
        )
        assert row is not None
        values = {column.key: getattr(row, column.key) for column in row.__table__.columns}
        values.update(created_at=first.created_at + 1, position=2)
        db.add(SqlConversationItem(**values))

    receipts = [
        NewConversationItem(
            type="message", response_id="turn", replaces_pending_id=item.id, data=item.data
        )
        for item in (first, second)
    ]
    replaced, other = store.append(session.id, receipts)
    [remaining] = store.list_pending_inputs(session.id)
    assert remaining.id == first.id
    assert {replaced.created_at, remaining.created_at} == {first.created_at, first.created_at + 1}
    assert other.created_at == second.created_at


@pytest.mark.parametrize("status", ["in_progress", "failed"])
def test_factory_receipt_queries_are_absent_from_ordinary_inputs(db_uri, status, monkeypatch):
    # Keep updated_at unchanged so a second boundary cannot add an ORM flush.
    monkeypatch.setattr(
        "omnigent.stores.conversation_store.sqlalchemy_store.now_epoch", lambda: 1_800_000_000
    )
    store = SqlAlchemyConversationStore(db_uri)
    conversation = store.create_conversation()
    query_counts = []
    for factory_source in (False, True):
        item = _input(factory_source=factory_source)
        with recorded_statements(engines=[store._conv_engine]) as append_queries:
            saved = store.append(conversation.id, [item])[0]
        with recorded_statements(engines=[store._conv_engine]) as delete_queries:
            if status == "failed":
                assert store.transition_pending_input(
                    conversation.id, saved.id, expected="in_progress", status=status
                )
            assert store.transition_pending_input(
                conversation.id, saved.id, expected=status, status=None
            )
        query_counts.append((len(append_queries), len(delete_queries)))
        if factory_source:
            assert store.append(conversation.id, [item])[0].deduplicated
            assert store.factory_delivery_saved(conversation.id, saved.id)
            assert store.list_pending_inputs(conversation.id) == []
    ordinary, factory = query_counts
    if db_uri.startswith("sqlite"):
        assert ordinary == (10, 5 if status == "in_progress" else 10)
    assert factory == (ordinary[0] + 2, ordinary[1])
    assert not any("conversation_labels" in statement for statement in delete_queries)


def test_full_factory_receipt_bucket_defers_then_prunes(db_uri):
    import time

    from omnigent.db.db_models import LABEL_VALUE_MAX_LEN
    from omnigent.stores.factory_delivery import (
        RECEIPT_MAX_AGE,
        FactoryDeliveryCollision,
        FactoryDeliveryDeferred,
        delivery_fingerprint,
        reserve_receipt,
    )

    store = SqlAlchemyConversationStore(db_uri)
    conversation = store.create_conversation()
    originals = []
    key = receipt_bucket("0" * 32)
    for candidate in (0, 823, 2333, 3588, 3883, 7971):
        item = _input(factory_source=True)
        item.stable_id = f"{candidate:032x}"
        assert receipt_bucket(item.stable_id) == key
        originals.append(item)
    for original in originals[:5]:
        saved = store.append(conversation.id, [original])[0]
        assert store.transition_pending_input(
            conversation.id, saved.id, expected="in_progress", status=None
        )
    with pytest.raises(OmnigentError, match="receipt bucket is full"):
        store.append(conversation.id, [originals[-1]])
    assert store.list_pending_inputs(conversation.id) == []
    # A pre-receipt server can already have saved this id while the bucket is full.
    legacy = originals[-1].model_copy(
        update={"data": originals[-1].data.model_copy(update={"startup_options": None})}
    )
    [saved] = store.append(conversation.id, [legacy])
    assert store.append(conversation.id, [originals[-1]])[0].deduplicated
    assert store.list_pending_inputs(conversation.id) == [saved]
    assert not store.factory_delivery_saved(conversation.id, saved.id)
    changed = originals[-1].model_copy(update={"created_by": "another@example.com"})
    with pytest.raises(FactoryDeliveryCollision):
        store.append(conversation.id, [changed])
    assert store.transition_pending_input(
        conversation.id, saved.id, expected="in_progress", status=None
    )
    # Age the stored evidence, then exercise the production admission/prune path.
    now = int(time.time())
    old = now - RECEIPT_MAX_AGE - 1
    value = None
    for original in originals[:5]:
        value, _ = reserve_receipt(
            value, original.stable_id, delivery_fingerprint(original), old, LABEL_VALUE_MAX_LEN
        )
    with store._conv_session("age_delivery_receipts") as session:
        session.get(SqlConversationLabel, (0, conversation.id, key)).value = value
    assert not store.append(conversation.id, [originals[-1]])[0].deduplicated
    # A reduced admission budget may remain full after an expired entry is pruned.
    value = None
    for original in originals[:4]:
        value, _ = reserve_receipt(
            value, original.stable_id, delivery_fingerprint(original), now, LABEL_VALUE_MAX_LEN
        )
    value, _ = reserve_receipt(
        value, originals[4].stable_id, delivery_fingerprint(originals[4]), old, LABEL_VALUE_MAX_LEN
    )
    with pytest.raises(FactoryDeliveryDeferred) as deferred:
        reserve_receipt(
            value,
            originals[-1].stable_id,
            delivery_fingerprint(originals[-1]),
            now,
            len(value) - 1,
        )
    assert deferred.value.retry_after > 0


def test_factory_fingerprint_streams_content_and_preserves_identity(monkeypatch):
    import json

    from omnigent.stores.factory_delivery import delivery_fingerprint

    item = _input("🧪" * 1_000_000, factory_source=True, created_by="author@example.com")
    dumps = json.dumps

    def bounded(value, *args, **kwargs):
        assert not isinstance(value, (list, dict)), "fingerprint must not encode a whole container"
        assert not isinstance(value, str) or len(value) <= 4096
        return dumps(value, *args, **kwargs)

    monkeypatch.setattr(json, "dumps", bounded)
    expected = delivery_fingerprint(item)
    assert expected == delivery_fingerprint(
        item.model_copy(update={"response_id": "another-turn"})
    )
    reordered = item.data.model_copy(
        update={"content": [{"text": item.data.content[0]["text"], "type": "input_text"}]}
    )
    assert expected == delivery_fingerprint(item.model_copy(update={"data": reordered}))
    assert expected != delivery_fingerprint(
        item.model_copy(update={"created_by": "other@example.com"})
    )
    changed = item.data.model_copy(update={"content": [{"type": "input_text", "text": "changed"}]})
    assert expected != delivery_fingerprint(item.model_copy(update={"data": changed}))


@pytest.mark.parametrize("cancel", [False, True])
@pytest.mark.parametrize("conversation_db_uri", ["shared", "separate"], indirect=True)
def test_settlement_reads_only_pending_control_columns(db_uri, conversation_db_uri, cancel):
    store = SqlAlchemyConversationStore(db_uri, conversation_db_uri)
    session = store.create_conversation()
    submitted, queued = store.append(session.id, [_input(), _input()])
    history = store.append(
        session.id,
        [NewConversationItem(type="message", response_id="turn", data=queued.data)],
    )[0]
    assert store.transition_pending_input(
        session.id, submitted.id, expected="in_progress", status="incomplete"
    )
    if not cancel:
        with recorded_statements(engines=[store._conv_engine]) as failure:
            assert store.settle_launch_failure(session.id, {STARTUP_LABEL: "failed"})
        [selection] = [sql for sql in failure if "FROM conversation_items" in sql]
        assert "LIMIT" in selection
        [update] = [sql for sql in failure if sql.startswith("UPDATE conversation_items")]
        assert "(conversation_items.id, conversation_items.created_at) IN" in update
        assert "conversation_items.status =" in update
        assert [item.status for item in store.list_pending_inputs(session.id)] == [
            "incomplete",
            "failed",
        ]
    with recorded_statements(engines=[store._conv_engine]) as statements:
        assert store.settle_pending_inputs(session.id, cancel=cancel) == [submitted.id]
    item_reads = [
        sql.replace('"', "").replace("`", "")
        for sql in statements
        if sql.lstrip().upper().startswith("SELECT") and "FROM conversation_items" in sql
    ]
    assert len(item_reads) == 1
    assert set(re.findall(r"conversation_items\.([a-z_]+)", item_reads[0].split("FROM")[0])) == {
        "workspace_id",
        "conversation_id",
        "id",
        "created_at",
        "status",
    }
    assert [item.id for item in store.list_pending_inputs(session.id)] == (
        [submitted.id] if cancel else [submitted.id, queued.id]
    )
    assert store.list_items(session.id).data == [history]
    assert store.get_labels(session.id, (STARTUP_LABEL,)) == {
        STARTUP_LABEL: "cancelled" if cancel else "ready"
    }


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


def test_pending_input_probe_matches_its_unbatched_form(db_uri):
    from omnigent.stores.conversation_store import ConversationStore

    store = SqlAlchemyConversationStore(db_uri)
    ids = sorted(store.create_conversation().id for _ in range(3))
    store.append(ids[0], [_input()])
    store.append(ids[1], [_input().model_copy(update={"status": "failed"})])
    for read in (SqlAlchemyConversationStore, ConversationStore):
        # A failed-only queue has nothing to deliver, so neither form reports it.
        assert read.sessions_with_pending_inputs(store, ids) == [ids[0]]
    with workspace_scope(17):
        assert store.sessions_with_pending_inputs(ids) == []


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


@pytest.fixture()
def conversation_db_uri(request: pytest.FixtureRequest, tmp_path) -> str | None:
    """The conversation database; ``separate`` keeps it apart from the metadata database."""
    if getattr(request, "param", "shared") == "shared":
        return None
    return f"sqlite:///{tmp_path / 'conversations.db'}"


_REAL_RUNNER = object()


def _host_session(store, host_id, index, *, runner=_REAL_RUNNER, labels=None):
    """Bind a session with a fixed id, so its place in the host's id order is known."""
    session_id = f"{index:032x}"
    store.create_conversation(
        conversation_id=session_id,
        agent_id=uuid4().hex,
        runner_id=uuid4().hex if runner is _REAL_RUNNER else runner,
        host_id=host_id,
        workspace="/repo",
    )
    if labels:
        store.set_labels(session_id, labels)
    return session_id


def _with_input(store, session_id, status="in_progress"):
    item = store.append(session_id, [_input()])[0]
    if status != "in_progress":
        assert store.transition_pending_input(
            session_id, item.id, expected="in_progress", status=status
        )
    return session_id


@pytest.mark.parametrize("conversation_db_uri", ["shared", "separate"], indirect=True)
def test_host_startup_work_page_lists_only_sessions_with_startup_work(db_uri, conversation_db_uri):
    """A page examines the next bound ids and returns those startup recovery may act on."""
    from omnigent.server.managed_hosts import MOVE_CLAIM_RUNNER_ID_PREFIX, new_move_claim
    from omnigent.stores.automatic_updates import record_expired_automatic

    store = SqlAlchemyConversationStore(db_uri, conversation_storage_location=conversation_db_uri)
    host_id = uuid4().hex
    index = iter(range(1, 1000))

    def bind(**kwargs):
        return _host_session(store, host_id, next(index), **kwargs)

    # The first window of three holds no work, so an empty page must still advance.
    idle = [bind() for _ in range(3)]
    unreported = bind()
    record_expired_automatic(store, unreported, trigger=uuid4().hex, since=1000)
    reported = bind()
    assert store.replace_automatic_expiry(reported, expected=None, value=uuid4().hex)
    listed = {
        "saved input": _with_input(store, bind()),
        "submitted input": _with_input(store, bind(), "incomplete"),
        "launch to start": bind(runner=None, labels={STARTUP_LABEL: "pending"}),
        "startup to finish": bind(labels={STARTUP_LABEL: "ready"}),
        "cancelled startup": bind(labels={STARTUP_LABEL: "cancelled"}),
        "withdrawn startup": bind(labels={STARTUP_LABEL: "withdrawn"}),
        "move claim": bind(runner=new_move_claim()),
        "failed under a move claim": _with_input(
            store, bind(runner=new_move_claim(), labels={STARTUP_LABEL: "failed"})
        ),
        "expired move claim": bind(runner=f"{MOVE_CLAIM_RUNNER_ID_PREFIX}{0:012x}{'ab' * 16}"),
        "unreported expiry": unreported,
    }
    skipped = {
        "refused input only": _with_input(store, bind(), "failed"),
        "failed startup": _with_input(store, bind(labels={STARTUP_LABEL: "failed"})),
        "reported expiry": reported,
        # A LIKE pattern would read these underscores as wildcards.
        "lookalike runner": bind(runner=f"runnerXtokenXmoveX{0:012x}{'ab' * 16}"),
    }
    # Work bound elsewhere stays out of this host's pages.
    _with_input(store, _host_session(store, uuid4().hex, 900))
    with workspace_scope(17):
        elsewhere = _with_input(store, _host_session(store, host_id, 901))
        assert store.list_host_startup_work_page(host_id) == ([elsewhere], None)

    assert store.list_host_startup_work_page(host_id) == (sorted(listed.values()), None)
    bound = sorted([*idle, *listed.values(), *skipped.values()])
    after = None
    paged: list[str] = []
    while True:
        ids, next_after = store.list_host_startup_work_page(host_id, after=after, limit=3)
        window = [session_id for session_id in bound if after is None or session_id > after][:3]
        assert ids == [session_id for session_id in window if session_id in listed.values()]
        # The cursor is the last id the page examined, matched or not.
        assert next_after == (window[-1] if len(window) == 3 else None)
        paged.extend(ids)
        if next_after is None:
            break
        after = next_after
    assert paged == sorted(listed.values())


def test_host_startup_work_page_reads_are_bounded_by_the_page(db_uri):
    """Each read seeks an index for the page's window; none walks the host's history."""
    if not db_uri.startswith("sqlite"):
        pytest.skip("The plan check uses SQLite's EXPLAIN syntax")
    import sqlalchemy as sa

    store = SqlAlchemyConversationStore(db_uri)
    host_id = uuid4().hex
    for index in range(1, 41):
        _host_session(store, host_id, index)
    _with_input(store, _host_session(store, host_id, 41))
    executed: list[tuple[str, object]] = []

    def record(_conn, _cursor, statement, parameters, *_args):
        # Connection setup isn't a read of the host's sessions.
        if not statement.lstrip().upper().startswith("PRAGMA"):
            executed.append((statement, parameters))

    event.listen(sa.Engine, "before_cursor_execute", record)
    try:
        assert store.list_host_startup_work_page(host_id, limit=10) == ([], f"{10:032x}")
    finally:
        event.remove(sa.Engine, "before_cursor_execute", record)
    # One window read, then one read per startup signal over that window's ids.
    assert len(executed) == 3, executed
    expected_index = {
        "omnigent_conversation_metadata": "ix_conversation_metadata_host_id",
        "conversation_items": "ix_conversation_items_pending_status_position",
        "conversation_labels": "sqlite_autoindex_conversation_labels_1",
    }
    read_tables = set()
    with store._engine.connect() as connection:
        for statement, parameters in executed:
            details = [
                str(row[-1])
                for row in connection.exec_driver_sql(
                    "EXPLAIN QUERY PLAN " + statement, parameters
                ).all()
            ]
            assert not any(detail.startswith("SCAN") for detail in details), (statement, details)
            [table] = [name for name in expected_index if f"FROM {name}" in statement]
            read_tables.add(table)
            assert any(
                detail.startswith(f"SEARCH {table} USING") and expected_index[table] in detail
                for detail in details
            ), (statement, details)
    assert read_tables == set(expected_index)


@pytest.mark.parametrize("replacement", ["subclass", "class", "instance", "mock"])
def test_host_startup_work_page_keeps_a_replaced_host_listing(db_uri, monkeypatch, replacement):
    """A store whose host listing is replaced keeps today's unfiltered 32-id pages through it."""
    from unittest.mock import Mock

    original = SqlAlchemyConversationStore.list_host_conversation_ids
    calls: list[tuple[tuple[str], dict[str, object]]] = []

    def translated(store, host_id, **kwargs):
        calls.append(((host_id,), kwargs))
        return [f"db:{session_id}" for session_id in original(store, host_id, **kwargs)]

    class TranslatingStore(SqlAlchemyConversationStore):
        def list_host_conversation_ids(self, host_id, **kwargs):
            return translated(self, host_id, **kwargs)

    store = (TranslatingStore if replacement == "subclass" else SqlAlchemyConversationStore)(
        db_uri
    )
    host_id = uuid4().hex
    bound = [_host_session(store, host_id, index) for index in range(1, 41)]
    _with_input(store, bound[0])
    if replacement == "class":
        monkeypatch.setattr(
            SqlAlchemyConversationStore,
            "list_host_conversation_ids",
            lambda self, host_id, **kwargs: translated(self, host_id, **kwargs),
        )
    elif replacement == "instance":
        monkeypatch.setattr(
            store,
            "list_host_conversation_ids",
            lambda host_id, **kwargs: translated(store, host_id, **kwargs),
        )
    elif replacement == "mock":
        monkeypatch.setattr(
            store,
            "list_host_conversation_ids",
            Mock(side_effect=lambda host_id, **kwargs: translated(store, host_id, **kwargs)),
        )

    first = [f"db:{session_id}" for session_id in bound[:32]]
    assert store.list_host_startup_work_page(host_id) == (first, first[-1])
    rest = [f"db:{session_id}" for session_id in bound[32:]]
    assert store.list_host_startup_work_page(host_id, after=bound[31]) == (rest, None)
    # Exactly the call the host worker made before its pages were filtered.
    assert calls == [((host_id,), {"after": None}), ((host_id,), {"after": bound[31]})]


def test_host_startup_work_page_override_may_build_on_the_filtered_page(db_uri):
    """A subclass that replaces both reads can translate the filtered page through super()."""

    class TranslatingStore(SqlAlchemyConversationStore):
        def list_host_conversation_ids(self, host_id, **kwargs):
            raise AssertionError("the filtered page must not fall back to the full listing")

        def list_host_startup_work_page(self, host_id, *, after=None, limit=500):
            ids, next_after = super().list_host_startup_work_page(
                host_id, after=after and after.removeprefix("db:"), limit=limit
            )
            return [f"db:{session_id}" for session_id in ids], next_after and f"db:{next_after}"

    store = TranslatingStore(db_uri)
    host_id = uuid4().hex
    bound = [_host_session(store, host_id, index) for index in range(1, 6)]
    _with_input(store, bound[1])
    _with_input(store, bound[4])
    assert store.list_host_startup_work_page(host_id, limit=3) == (
        [f"db:{bound[1]}"],
        f"db:{bound[2]}",
    )
    assert store.list_host_startup_work_page(host_id, after=f"db:{bound[2]}", limit=3) == (
        [f"db:{bound[4]}"],
        None,
    )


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
    anchor_statements = []
    snapshot_binds = []

    def capture(connection, cursor, statement, parameters, context, executemany):
        if path == "snapshot" and statement.lstrip().upper().startswith("SELECT"):
            snapshot_binds.append(len(parameters))
        if path == "snapshot" and statement.startswith(
            "SELECT conversation_items.id, conversation_items.position"
        ):
            anchor_statements.append(statement)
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
            items, neighbors = store.pending_input_snapshot(conversation.id, "pending")
            assert len(neighbors) == len(failures)
            assert [item.id for item in items] == [item.id for item in failures + waiting]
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
        assert len(anchor_statements) == (len(failures) + 4) // 5
        assert len(snapshot_binds) == 2 + 2 * len(anchor_statements)
        assert max(snapshot_binds) <= 100, snapshot_binds
        if dialect == "sqlite":
            assert snapshot_binds[:4] == [26, 9, 14, 81]
        for anchor in anchor_statements:
            assert "(conversation_items.id, conversation_items.created_at) IN" in anchor, anchor
        assert [sql.upper().count("LIMIT") for sql, _ in statements] == [5, 1]
        seed_saved_inputs(
            store,
            conversation.id,
            [_input().model_copy(update={"status": "failed"}) for _ in range(4)],
        )
        with pytest.raises(OmnigentError, match="Too many startup inputs to read"):
            store.pending_input_snapshot(conversation.id, "pending")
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
    # MySQL and MariaDB pre-read labels before the atomic upsert.
    expected_statements = 6 if store._conv_engine.dialect.name in ("mysql", "mariadb") else 5
    assert len(data_statements) == expected_statements, data_statements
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
        ("retry", 1, 3, 1),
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
            assert asyncio.run(inputs.retry(conversation.id)).changed == bool(failures)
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


def _seed_pending_rows(
    store: SqlAlchemyConversationStore,
    conversation_id: str,
    rows: list[tuple[str, int, int]],
    *,
    workspace_id: int = 0,
) -> None:
    """Insert pending rows directly for ties, repeated ids, or queues above the cap."""
    payload = store._encode_item_data(
        '{"role":"user","content":[{"type":"input_text","text":"x"}]}'
    )
    with Session(store._conv_engine) as session, session.begin():
        session.add_all(
            [
                SqlConversationItem(
                    workspace_id=workspace_id,
                    conversation_id=conversation_id,
                    id=item_id,
                    created_at=created_at,
                    response_id=PENDING_INPUT_RESPONSE_ID,
                    status=encode_item_status("in_progress"),
                    position=position,
                    type=encode_item_type("message"),
                    data=payload,
                    search_text="",
                )
                for item_id, position, created_at in rows
            ]
        )


@pytest.mark.parametrize("count", [0, 1, 5, MAX_PENDING_INPUTS])
def test_bounded_pending_inputs_read_matches_legacy_and_uses_index_order(db_uri, count):
    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation()
    bystander = store.create_conversation()
    store.append(bystander.id, [_input("other session")])
    with workspace_scope(7):
        other_ws = store.create_conversation()
        store.append(other_ws.id, [_input("other workspace")])

    saved = []
    for index in range(count):
        saved.extend(store.append(session.id, [_input(f"input {index}")]))
        if index % 10 == 0:
            store.append(
                session.id,
                [
                    NewConversationItem(
                        type="message",
                        response_id="turn",
                        data=MessageData(
                            role="user", content=[{"type": "input_text", "text": "ordinary"}]
                        ),
                    )
                ],
            )

    with serving_features(set()) as active:
        legacy_all = store.list_pending_inputs(session.id)
        with recorded_statements(engines=[store._conv_engine]) as off_stmts:
            legacy_page = store.list_pending_inputs_page(session.id, after=0, limit=10)

        active.add(Feature.BOUNDED_STORE_READS)
        bounded_all = store.list_pending_inputs(session.id)
        assert bounded_all == legacy_all
        assert [item.id for item in bounded_all] == [item.id for item in saved]

        with recorded_statements(engines=[store._conv_engine]) as on_stmts:
            bounded_page = store.list_pending_inputs_page(session.id, after=0, limit=10)
        assert bounded_page == legacy_page

        for after in (None, -1, 0, count // 2, count * 2):
            for limit in (1, 40, MAX_PENDING_INPUTS):
                active.discard(Feature.BOUNDED_STORE_READS)
                expected = store.list_pending_inputs_page(session.id, after=after, limit=limit)
                active.add(Feature.BOUNDED_STORE_READS)
                actual = store.list_pending_inputs_page(session.id, after=after, limit=limit)
                assert actual == expected

    [off_sql] = [s for s in off_stmts if "FROM conversation_items" in s]
    assert "ORDER BY conversation_items.position" in off_sql
    assert "conversation_items.position >" in off_sql
    assert "FORCE INDEX" not in off_sql

    [on_sql] = [s for s in on_stmts if "FROM conversation_items" in s]
    assert "ORDER BY conversation_items.id" in on_sql
    assert "LIMIT" in on_sql
    assert "position" not in on_sql.split("WHERE", 1)[1]
    if store._conv_engine.dialect.name == "mysql":
        assert "FORCE INDEX (ix_conversation_items_response_id)" in on_sql


def test_bounded_pending_inputs_read_handles_tied_positions_and_repeated_ids(db_uri):
    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation()
    repeated_id = uuid4().hex
    rows = [
        (uuid4().hex, pos, 1_700_000_000 + index)
        for index, pos in enumerate([10, 10, 10, 20, 20, 30, 5, 5])
    ]
    rows.extend([(repeated_id, 40 + offset, 1_700_100_000 + offset) for offset in range(4)])
    _seed_pending_rows(store, session.id, rows)

    with serving_features(set()) as active:
        for after in (None, 4, 5, 10, 20, 41, 100):
            for limit in (1, 2, 5, MAX_PENDING_INPUTS):
                active.discard(Feature.BOUNDED_STORE_READS)
                expected = store.list_pending_inputs_page(session.id, after=after, limit=limit)
                active.add(Feature.BOUNDED_STORE_READS)
                actual = store.list_pending_inputs_page(session.id, after=after, limit=limit)
                assert actual == expected


@pytest.mark.parametrize(
    "count", [MAX_PENDING_INPUTS + 1, MAX_STORED_PENDING_INPUTS, MAX_STORED_PENDING_INPUTS + 1]
)
def test_bounded_pending_inputs_read_rejects_queue_over_cap(db_uri, count):
    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation()
    _seed_pending_rows(
        store,
        session.id,
        [(f"{index + 1:032x}", index, 1_700_000_000 + index) for index in range(count)],
    )

    with serving_features(set()) as active:
        legacy = store.list_pending_inputs(session.id)
        assert len(legacy) == count

        active.add(Feature.BOUNDED_STORE_READS)
        if count <= MAX_STORED_PENDING_INPUTS:
            assert store.list_pending_inputs(session.id) == legacy
            assert store.list_pending_inputs_page(session.id, after=50, limit=10) == (
                legacy[51:61],
                60,
            )
            return
        for call in (
            lambda: store.list_pending_inputs(session.id),
            lambda: store.list_pending_inputs_page(session.id, after=50, limit=10),
        ):
            with pytest.raises(OmnigentError) as raised:
                call()
            assert raised.value.code == ErrorCode.CONFLICT
