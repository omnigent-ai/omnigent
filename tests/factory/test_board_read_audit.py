"""A foreign read is accepted only with a durable audit and a shared rolling quota."""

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
            "board_reads",
            first_day=day_of(clock.now) - 1,
            last_day=day_of(clock.now),
            limit=100,
        ).items
    )


def test_quota_is_rolling_durable_and_isolated_by_source(
    store: SqlAlchemyBetaFactoryStore, target: str, clock: FakeClock, db_uri: str
) -> None:
    source = uuid.uuid4().hex
    # Reserve the first 299 slots without doing 299 redundant transactions.
    assert store.put_doc(
        target, "board_read_window", source, {"v": 1, "times": [int(clock.now)] * 299}
    )
    assert store.record_board_read(target, source, {"v": 1})
    restarted = SqlAlchemyBetaFactoryStore(db_uri, gate=lambda _project: True, clock=clock)
    try:
        with pytest.raises(BetaRateLimitError):
            restarted.record_board_read(target, source, {"v": 1})
        assert restarted.record_board_read(target, uuid.uuid4().hex, {"v": 1})
        clock.now += 3599
        with pytest.raises(BetaRateLimitError):
            restarted.record_board_read(target, source, {"v": 1})
        clock.now += 1
        assert restarted.record_board_read(target, source, {"v": 1})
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
            target, "board_read_window", source, {"v": 1, "times": [int(clock.now)] * 299}
        )
    second = SqlAlchemyBetaFactoryStore(db_uri, gate=lambda _project: True, clock=clock)
    barrier = threading.Barrier(2, timeout=30)

    def reserve(store: SqlAlchemyBetaFactoryStore) -> bool:
        with workspace_scope(0):
            barrier.wait()
            try:
                return store.record_board_read(target, source, {"v": 1})
            except BetaRateLimitError:
                return False

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(reserve, [store, second]))
        assert sorted(results) == ([False, True] if existing_window else [True, True])
        window = store.get_doc(target, "board_read_window", source)
        assert window is not None
        assert len(window.payload["times"]) == (300 if existing_window else 2)
        assert len(_audit(store, target, clock)) == (1 if existing_window else 2)
    finally:
        second.close()


def test_failed_audit_rolls_back_the_quota(
    store: SqlAlchemyBetaFactoryStore, target: str, clock: FakeClock
) -> None:
    source = uuid.uuid4().hex
    with pytest.raises(BetaValueTooLargeError):
        store.record_board_read(target, source, {"v": 1, "text": os.urandom(20_000).hex()})
    assert store.get_doc(target, "board_read_window", source) is None
    assert _audit(store, target, clock) == []
    assert store.record_board_read(target, source, {"v": 1})
    assert len(_audit(store, target, clock)) == 1
    before = store.get_doc(target, "board_read_window", source)
    assert before is not None
    clock.now += 1
    with pytest.raises(BetaValueTooLargeError):
        store.record_board_read(target, source, {"v": 1, "text": os.urandom(20_000).hex()})
    after = store.get_doc(target, "board_read_window", source)
    assert after is not None and after.payload == before.payload
    assert after.updated_at == before.updated_at
    assert len(_audit(store, target, clock)) == 1


def test_damaged_quota_is_not_reset(
    store: SqlAlchemyBetaFactoryStore, target: str, clock: FakeClock
) -> None:
    source = uuid.uuid4().hex
    store.put_doc(target, "board_read_window", source, {"v": 1, "times": ["damaged"]})
    with pytest.raises(BetaStoreError, match="quota cannot be read"):
        store.record_board_read(target, source, {"v": 1})
    assert _audit(store, target, clock) == []


def test_closed_gate_does_not_query(
    store: SqlAlchemyBetaFactoryStore, target: str, closed: set[str]
) -> None:
    closed.add(target)
    with recorded_statements(engines=[store._engine]) as statements:
        assert not store.record_board_read(target, uuid.uuid4().hex, {"v": 1})
    assert statements == []


def test_workspace_scopes_do_not_share_a_quota(
    store: SqlAlchemyBetaFactoryStore, target: str, clock: FakeClock, db_uri: str
) -> None:
    source = uuid.uuid4().hex
    store.put_doc(target, "board_read_window", source, {"v": 1, "times": [int(clock.now)] * 300})
    with pytest.raises(BetaRateLimitError):
        store.record_board_read(target, source, {"v": 1})
    with workspace_scope(17):
        SqlAlchemyProjectStore(db_uri).create(target, "Receiving board", None)
        assert store.record_board_read(target, source, {"v": 1})
        assert len(_audit(store, target, clock)) == 1
    assert _audit(store, target, clock) == []
