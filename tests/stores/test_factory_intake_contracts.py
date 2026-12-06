"""Intake admission survives restarts and failed transactions, using bounded MySQL access paths."""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import replace
from typing import Any

import pytest
import sqlalchemy as sa

from omnigent.factory.beta import kinds
from omnigent.factory.beta.store import (
    BetaCapError,
    BetaRateLimitError,
    BetaValueTooLargeError,
    SqlAlchemyBetaFactoryStore,
    day_of,
)
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests.factory.conftest import clock as clock
from tests.factory.conftest import closed as closed
from tests.factory.conftest import store as store


@pytest.fixture
def target(db_uri: str) -> str:
    return SqlAlchemyProjectStore(db_uri).create(uuid.uuid4().hex, "Receiving board", None).id


def _audit(store: Any, target: str, clock: Any) -> list[Any]:
    return store.read_events(
        target,
        "ticket_intakes",
        first_day=day_of(clock.now) - 1,
        last_day=day_of(clock.now),
        limit=100,
    ).items


def test_admission_transaction_contract(
    store: Any, target: str, clock: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Restarts, rolling expiry and failed audit/cap writes preserve one atomic admission state."""
    source = uuid.uuid4().hex
    assert store.put_doc(
        target, "ticket_intake_window", source, {"v": 1, "times": [int(clock.now)] * 9}
    )
    assert store.record_ticket_intake(target, source, {"v": 1})
    restarted = SqlAlchemyBetaFactoryStore(db_uri, gate=lambda _project: True, clock=clock)
    try:
        for elapsed in (0, 3599):
            clock.now += elapsed
            with pytest.raises(BetaRateLimitError):
                restarted.record_ticket_intake(target, source, {"v": 1})
        assert restarted.record_ticket_intake(target, uuid.uuid4().hex, {"v": 1})
        clock.now += 1
        assert restarted.record_ticket_intake(target, source, {"v": 1})
        assert len(_audit(restarted, target, clock)) == 3
        oversized = {"v": 1, "text": os.urandom(20_000).hex()}
        for key in (uuid.uuid4().hex, source):
            before = (
                restarted.get_doc(target, "ticket_intake_window", key),
                _audit(restarted, target, clock),
            )
            with pytest.raises(BetaValueTooLargeError):
                restarted.record_ticket_intake(target, key, oversized)
            assert (
                restarted.get_doc(target, "ticket_intake_window", key),
                _audit(restarted, target, clock),
            ) == before
        monkeypatch.setitem(
            kinds.DOC_KINDS,
            "ticket_intake_window",
            replace(kinds.DOC_KINDS["ticket_intake_window"], cap=3),
        )
        # A leaked counter from the failed new window would consume this final slot.
        assert restarted.record_ticket_intake(target, uuid.uuid4().hex, {"v": 1})
        assert restarted.record_ticket_intake(target, source, {"v": 1})
        refused = uuid.uuid4().hex
        before_audit = _audit(restarted, target, clock)
        with pytest.raises(BetaCapError):
            restarted.record_ticket_intake(target, refused, {"v": 1})
        assert restarted.get_doc(target, "ticket_intake_window", refused) is None
        assert _audit(restarted, target, clock) == before_audit
    finally:
        restarted.close()


def _tables(value: Any):
    if isinstance(value, dict):
        if "table_name" in value:
            yield value
        for child in value.values():
            yield from _tables(child)
    elif isinstance(value, list):
        for child in value:
            yield from _tables(child)


def test_mysql_intake_plan_contract(
    store: Any, target: str, clock: Any, record_property: Any
) -> None:
    """Real MySQL plans must seek admission locks and audit pages by their primary-key prefix."""
    if store._engine.dialect.name != "mysql":
        pytest.skip("MySQL optimizer contract")
    reads = []

    def capture(_conn, _cursor, sql, args, _context, _many):
        if sql.lstrip().startswith("SELECT"):
            reads.append((sql, args))

    sa.event.listen(store._engine, "before_cursor_execute", capture)
    try:
        assert store.record_ticket_intake(target, uuid.uuid4().hex, {"v": 1})
        _audit(store, target, clock)
    finally:
        sa.event.remove(store._engine, "before_cursor_execute", capture)
    assert len(reads) >= 3
    with store._engine.connect() as connection:
        plans = [
            json.loads(connection.exec_driver_sql("EXPLAIN FORMAT=JSON " + sql, args).scalar_one())
            for sql, args in reads
        ]
    record_property("intake_mysql_plans", json.dumps(plans))
    for table in (table for plan in plans for table in _tables(plan)):
        assert table["key"] == "PRIMARY", table
        assert table["used_key_parts"][:2] == (
            ["workspace_id", "id"]
            if table["table_name"] == "projects"
            else ["workspace_id", "project_id"]
        ), table
