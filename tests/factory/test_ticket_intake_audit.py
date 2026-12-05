"""Ticket intake requires a durable admission and a shared rolling quota."""

from __future__ import annotations

import os
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

from omnigent.db.db_models import workspace_scope
from omnigent.factory.beta.store import (
    BetaRateLimitError,
    BetaStoreError,
    BetaValueTooLargeError,
    SqlAlchemyBetaFactoryStore,
    day_of,
)
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.statements import recorded_statements
from tests.factory._beta_helpers import FakeClock


@pytest.fixture
def target(db_uri: str) -> str:
    project = SqlAlchemyProjectStore(db_uri).create(uuid.uuid4().hex, "Receiving board", None)
    return project.id


def _audit(store: SqlAlchemyBetaFactoryStore, target: str, clock: FakeClock) -> list[object]:
    return list(
        store.read_events(
            target,
            "ticket_intakes",
            first_day=day_of(clock.now) - 1,
            last_day=day_of(clock.now),
            limit=100,
        ).items
    )


def test_quota_is_rolling_durable_and_isolated_by_source(
    store: SqlAlchemyBetaFactoryStore, target: str, clock: FakeClock, db_uri: str
) -> None:
    source = uuid.uuid4().hex
    # Reserve the first 9 slots without doing 9 redundant transactions.
    assert store.put_doc(
        target, "ticket_intake_window", source, {"v": 1, "times": [int(clock.now)] * 9}
    )
    assert store.record_ticket_intake(target, source, {"v": 1})
    restarted = SqlAlchemyBetaFactoryStore(db_uri, gate=lambda _project: True, clock=clock)
    try:
        with pytest.raises(BetaRateLimitError):
            restarted.record_ticket_intake(target, source, {"v": 1})
        assert restarted.record_ticket_intake(target, uuid.uuid4().hex, {"v": 1})
        clock.now += 3599
        with pytest.raises(BetaRateLimitError):
            restarted.record_ticket_intake(target, source, {"v": 1})
        clock.now += 1
        assert restarted.record_ticket_intake(target, source, {"v": 1})
        assert len(_audit(restarted, target, clock)) == 3
    finally:
        restarted.close()


@pytest.mark.parametrize("existing_window", [False, True])
def test_concurrent_replicas_share_the_last_slot(
    store: SqlAlchemyBetaFactoryStore,
    target: str,
    clock: FakeClock,
    db_uri: str,
    existing_window: bool,
) -> None:
    source = uuid.uuid4().hex
    if existing_window:
        store.put_doc(
            target, "ticket_intake_window", source, {"v": 1, "times": [int(clock.now)] * 9}
        )
    second = SqlAlchemyBetaFactoryStore(db_uri, gate=lambda _project: True, clock=clock)
    barrier = threading.Barrier(2, timeout=30)

    def reserve(store: SqlAlchemyBetaFactoryStore) -> bool:
        with workspace_scope(0):
            barrier.wait()
            try:
                return store.record_ticket_intake(target, source, {"v": 1})
            except BetaRateLimitError:
                return False

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(reserve, [store, second]))
        assert sorted(results) == ([False, True] if existing_window else [True, True])
        window = store.get_doc(target, "ticket_intake_window", source)
        assert window is not None
        assert len(window.payload["times"]) == (10 if existing_window else 2)
        assert len(_audit(store, target, clock)) == (1 if existing_window else 2)
    finally:
        second.close()


def test_failed_audit_rolls_back_the_quota(
    store: SqlAlchemyBetaFactoryStore, target: str, clock: FakeClock
) -> None:
    source = uuid.uuid4().hex
    with pytest.raises(BetaValueTooLargeError):
        store.record_ticket_intake(target, source, {"v": 1, "text": os.urandom(20_000).hex()})
    assert store.get_doc(target, "ticket_intake_window", source) is None
    assert _audit(store, target, clock) == []
    assert store.record_ticket_intake(target, source, {"v": 1})
    assert len(_audit(store, target, clock)) == 1
    before = store.get_doc(target, "ticket_intake_window", source)
    assert before is not None
    clock.now += 1
    with pytest.raises(BetaValueTooLargeError):
        store.record_ticket_intake(target, source, {"v": 1, "text": os.urandom(20_000).hex()})
    after = store.get_doc(target, "ticket_intake_window", source)
    assert after is not None and after.payload == before.payload
    assert after.updated_at == before.updated_at
    assert len(_audit(store, target, clock)) == 1


def test_damaged_quota_is_not_reset(
    store: SqlAlchemyBetaFactoryStore, target: str, clock: FakeClock
) -> None:
    source = uuid.uuid4().hex
    store.put_doc(target, "ticket_intake_window", source, {"v": 1, "times": ["damaged"]})
    with pytest.raises(BetaStoreError, match="quota cannot be read"):
        store.record_ticket_intake(target, source, {"v": 1})
    assert _audit(store, target, clock) == []


def test_closed_gate_does_not_query(
    store: SqlAlchemyBetaFactoryStore, target: str, closed: set[str]
) -> None:
    closed.add(target)
    with recorded_statements(engines=[store._engine]) as statements:
        assert not store.record_ticket_intake(target, uuid.uuid4().hex, {"v": 1})
    assert statements == []


def test_workspace_scopes_do_not_share_a_quota(
    store: SqlAlchemyBetaFactoryStore, target: str, clock: FakeClock, db_uri: str
) -> None:
    source = uuid.uuid4().hex
    store.put_doc(target, "ticket_intake_window", source, {"v": 1, "times": [int(clock.now)] * 10})
    with pytest.raises(BetaRateLimitError):
        store.record_ticket_intake(target, source, {"v": 1})
    with workspace_scope(17):
        SqlAlchemyProjectStore(db_uri).create(target, "Receiving board", None)
        assert store.record_ticket_intake(target, source, {"v": 1})
        assert len(_audit(store, target, clock)) == 1
    assert _audit(store, target, clock) == []


def test_intake_registry_limits_are_independent_of_board_reads() -> None:
    from omnigent.factory.beta.kinds import DOC_KINDS, EVENT_STREAMS

    intake = DOC_KINDS["ticket_intake_window"]
    assert intake.cap == 500 and intake.ttl_days == 2
    assert intake.code != DOC_KINDS["board_read_window"].code
    assert EVENT_STREAMS["ticket_intakes"].ttl_days == 30
    assert EVENT_STREAMS["ticket_intakes"].code != EVENT_STREAMS["board_reads"].code


def test_intake_window_cap_rolls_back_admission(
    store: SqlAlchemyBetaFactoryStore,
    target: str,
    monkeypatch: pytest.MonkeyPatch,
    clock: FakeClock,
) -> None:
    from dataclasses import replace

    from omnigent.factory.beta.kinds import DOC_KINDS
    from omnigent.factory.beta.store import BetaCapError

    monkeypatch.setitem(
        DOC_KINDS, "ticket_intake_window", replace(DOC_KINDS["ticket_intake_window"], cap=1)
    )
    assert store.record_ticket_intake(target, uuid.uuid4().hex, {"v": 1})
    before = _audit(store, target, clock)
    refused_source = uuid.uuid4().hex
    with pytest.raises(BetaCapError):
        store.record_ticket_intake(target, refused_source, {"v": 1})
    assert store.get_doc(target, "ticket_intake_window", refused_source) is None
    assert _audit(store, target, clock) == before


def test_mysql_intake_seeks_use_primary_keys(
    store: SqlAlchemyBetaFactoryStore,
    target: str,
    clock: FakeClock,
    record_property,
) -> None:
    import json

    import sqlalchemy as sa

    if store._engine.dialect.name != "mysql":
        pytest.skip("MySQL query plan assertion")
    reads = []

    def capture(_connection, _cursor, sql, args, _context, _many):
        if sql.lstrip().startswith("SELECT"):
            reads.append((sql, args))

    sa.event.listen(store._engine, "before_cursor_execute", capture)
    try:
        assert store.record_ticket_intake(target, uuid.uuid4().hex, {"v": 1})
        locks = reads[:2]
        reads.clear()
        _audit(store, target, clock)
        audit_reads = list(reads)
    finally:
        sa.event.remove(store._engine, "before_cursor_execute", capture)
    assert len(locks) == 2 and audit_reads
    plans = []
    with store._engine.connect() as connection:
        for sql, args in [*locks, *audit_reads]:
            plan = connection.exec_driver_sql("EXPLAIN FORMAT=JSON " + sql, args).scalar_one()
            plans.append(json.loads(plan))

    def tables(node):
        if isinstance(node, dict):
            if "table_name" in node:
                yield node
            for value in node.values():
                yield from tables(value)
        elif isinstance(node, list):
            for value in node:
                yield from tables(value)

    record_property("intake_mysql_plans", json.dumps(plans))
    for plan in plans:
        for table in tables(plan):
            assert table["key"] == "PRIMARY", plan
            assert table["used_key_parts"][:2] == ["workspace_id", "project_id"] or (
                table["table_name"] == "projects"
                and table["used_key_parts"] == ["workspace_id", "id"]
            ), plan
