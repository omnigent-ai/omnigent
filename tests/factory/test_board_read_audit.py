"""A foreign read is accepted only with a durable audit and a shared rolling quota."""

from __future__ import annotations

import os
import threading
import uuid
from collections.abc import Iterator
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
def audit_store(db_uri: str, clock: FakeClock) -> Iterator[SqlAlchemyBetaFactoryStore]:
    store = SqlAlchemyBetaFactoryStore(db_uri, gate=lambda _project: True, clock=clock)
    yield store
    store.close()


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
    audit_store: SqlAlchemyBetaFactoryStore, target: str, clock: FakeClock, db_uri: str
) -> None:
    source = uuid.uuid4().hex
    # Reserve the first 299 slots without doing 299 redundant transactions.
    assert audit_store.put_doc(
        target, "board_read_window", source, {"v": 1, "times": [int(clock.now)] * 299}
    )
    assert audit_store.record_board_read(target, source, {"v": 1})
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


def test_concurrent_replicas_share_the_last_slot(
    audit_store: SqlAlchemyBetaFactoryStore, target: str, clock: FakeClock, db_uri: str
) -> None:
    source = uuid.uuid4().hex
    audit_store.put_doc(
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
            results = list(pool.map(reserve, [audit_store, second]))
        assert sorted(results) == [False, True]
        assert len(_audit(audit_store, target, clock)) == 1
    finally:
        second.close()


def test_failed_audit_rolls_back_the_quota(
    audit_store: SqlAlchemyBetaFactoryStore, target: str, clock: FakeClock
) -> None:
    source = uuid.uuid4().hex
    with pytest.raises(BetaValueTooLargeError):
        audit_store.record_board_read(target, source, {"v": 1, "text": os.urandom(20_000).hex()})
    assert audit_store.get_doc(target, "board_read_window", source) is None
    assert _audit(audit_store, target, clock) == []
    assert audit_store.record_board_read(target, source, {"v": 1})
    assert len(_audit(audit_store, target, clock)) == 1


def test_damaged_quota_is_not_reset(
    audit_store: SqlAlchemyBetaFactoryStore, target: str, clock: FakeClock
) -> None:
    source = uuid.uuid4().hex
    audit_store.put_doc(target, "board_read_window", source, {"v": 1, "times": ["damaged"]})
    with pytest.raises(BetaStoreError, match="quota cannot be read"):
        audit_store.record_board_read(target, source, {"v": 1})
    assert _audit(audit_store, target, clock) == []


def test_closed_gate_does_not_query(
    audit_store: SqlAlchemyBetaFactoryStore, target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(audit_store, "_gate", lambda _project: False)
    with recorded_statements(engines=[audit_store._engine]) as statements:
        assert not audit_store.record_board_read(target, uuid.uuid4().hex, {"v": 1})
    assert statements == []


def test_workspace_scopes_do_not_share_a_quota(
    audit_store: SqlAlchemyBetaFactoryStore, target: str, clock: FakeClock, db_uri: str
) -> None:
    source = uuid.uuid4().hex
    audit_store.put_doc(
        target, "board_read_window", source, {"v": 1, "times": [int(clock.now)] * 300}
    )
    with pytest.raises(BetaRateLimitError):
        audit_store.record_board_read(target, source, {"v": 1})
    with workspace_scope(17):
        SqlAlchemyProjectStore(db_uri).create(target, "Receiving board", None)
        assert audit_store.record_board_read(target, source, {"v": 1})
        assert len(_audit(audit_store, target, clock)) == 1
    assert _audit(audit_store, target, clock) == []
