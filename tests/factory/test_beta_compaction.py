"""Day compaction: closed days fold into documents, one transaction per bounded batch."""

from __future__ import annotations

import itertools
import threading
import uuid
from typing import Any

import pytest
import sqlalchemy as sa

from omnigent.db.beta_factory_models import SqlBetaFactoryDoc
from omnigent.factory.beta import kinds
from omnigent.factory.beta import store as beta_store
from omnigent.factory.beta.kinds import DocKind, EventStream
from omnigent.factory.beta.store import BetaStoreError, SqlAlchemyBetaFactoryStore, day_of
from omnigent.factory.beta.workers import run_compaction
from tests.factory._beta_helpers import FakeClock, _statements
from tests.factory.test_beta_workers import _in_parallel

pytestmark = pytest.mark.usefixtures("_beta_registry")


@pytest.fixture(autouse=True)
def _compaction_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(kinds.DOC_KINDS, "totals", DocKind(code=903, cap=50))
    # Streams on either side of "usage" (901), whose events the walk must leave alone.
    for name, code in (("audit", 900), ("later", 902)):
        monkeypatch.setitem(kinds.EVENT_STREAMS, name, EventStream(code=code, ttl_days=30))
    monkeypatch.setattr(beta_store, "DELETE_BATCH", 2)


def _fold(_project: str, day: int, payloads: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {str(day): {"v": 1, "n": sum(payload["n"] for payload in payloads)}}


def _merge(current: dict[str, Any] | None, increment: dict[str, Any]) -> dict[str, Any]:
    return {"v": 1, "n": (current or {}).get("n", 0) + increment["n"]}


def _compact(store: SqlAlchemyBetaFactoryStore, merge: Any = _merge) -> int:
    return run_compaction(
        store, "usage", "totals", _fold, merge, holder="worker", sleep=lambda _: None
    )


def _total(store: SqlAlchemyBetaFactoryStore, project: str, day: int) -> int | None:
    doc = store.get_doc(project, "totals", str(day))
    return doc.payload["n"] if doc is not None else None


def test_closed_days_fold_into_documents_in_bounded_batches(
    store: SqlAlchemyBetaFactoryStore, project: str, clock: FakeClock, closed: set[str]
) -> None:
    gated = uuid.uuid4().hex
    day = day_of(clock.now)
    for owner in (project, gated):
        store.append_events(owner, "usage", [{"v": 1, "n": n} for n in range(1, 6)])
        store.append_events(owner, "audit", [{"v": 1}])
        store.append_events(owner, "later", [{"v": 1}])
    clock.now += 86_400
    store.append_events(project, "usage", [{"v": 1, "n": 100}])
    closed.add(gated)
    pauses: list[float] = []

    assert (
        run_compaction(
            store, "usage", "totals", _fold, _merge, holder="worker", sleep=pauses.append
        )
        == 5
    )
    assert len(pauses) == 2
    assert _total(store, project, day) == 15
    assert store.read_events(project, "usage", first_day=day, last_day=day).items == []
    # Today's events, other streams and the gated-off project are left alone.
    assert len(store.read_events(project, "usage", first_day=day + 1, last_day=day + 1).items) == 1
    for stream in ("audit", "later"):
        assert len(store.read_events(project, stream, first_day=day, last_day=day).items) == 1
    closed.clear()
    assert len(store.read_events(gated, "usage", first_day=day, last_day=day).items) == 5
    assert _total(store, gated, day) is None

    closed.add(gated)
    with _statements([store._engine]) as statements:
        assert store.compact_batch("usage", "totals", (day, 0, gated), _fold, _merge) == 0
    assert statements == []
    with pytest.raises(BetaStoreError):
        store.compact_batch("usage", "totals", (day + 1, 0, project), _fold, _merge)


def test_the_walk_reads_one_streams_groups_one_limited_query_each(
    store: SqlAlchemyBetaFactoryStore, project: str, clock: FakeClock
) -> None:
    """Only the stream's own closed groups, oldest first, each from a stream-filtered query."""
    other = uuid.uuid4().hex
    day = day_of(clock.now)
    for owner in (project, other):
        for stream in ("audit", "usage", "later"):
            store.append_events(owner, stream, [{"v": 1, "n": 1}])
    clock.now += 86_400
    store.append_events(project, "usage", [{"v": 1, "n": 1}])

    with _statements([store._engine]) as statements:
        groups = list(store.compaction_groups("usage"))
    assert groups == sorted((day, 0, owner) for owner in (project, other))
    selects = [statement for statement in statements if statement.lstrip().startswith("SELECT")]
    # One query per group, then one that finds the walk's end.
    assert len(selects) == len(groups) + 1
    assert all("stream =" in query and "LIMIT" in query.upper() for query in selects)


def test_an_interrupted_run_neither_loses_nor_double_counts(
    store: SqlAlchemyBetaFactoryStore, project: str, clock: FakeClock
) -> None:
    day = day_of(clock.now)
    store.append_events(project, "usage", [{"v": 1, "n": n} for n in range(1, 6)])
    clock.now += 86_400
    merges: list[int] = []

    def failing_second_batch(current: dict[str, Any] | None, increment: dict[str, Any]) -> Any:
        merges.append(increment["n"])
        if len(merges) == 2:
            raise RuntimeError("worker died")
        return _merge(current, increment)

    with pytest.raises(RuntimeError):
        _compact(store, failing_second_batch)
    folded = merges[0]
    assert _total(store, project, day) == folded
    remaining = store.read_events(project, "usage", first_day=day, last_day=day).items
    assert sum(event.payload["n"] for event in remaining) == 15 - folded
    assert _compact(store) == len(remaining)
    assert _total(store, project, day) == 15


def test_a_day_that_cannot_be_folded_is_skipped(
    store: SqlAlchemyBetaFactoryStore, project: str, clock: FakeClock
) -> None:
    broken = uuid.uuid4().hex
    day = day_of(clock.now)
    for owner in (project, broken):
        store.append_events(owner, "usage", [{"v": 1, "n": 1}])
    clock.now += 86_400

    def fold(owner: str, folded_day: int, payloads: list[Any]) -> dict[str, dict[str, Any]]:
        # A key past the column's limit makes the batch fail for this project only.
        key = "k" * 200 if owner == broken else str(folded_day)
        return {key: {"v": 1, "n": len(payloads)}}

    assert (
        run_compaction(
            store, "usage", "totals", fold, _merge, holder="worker", sleep=lambda _: None
        )
        == 1
    )
    assert _total(store, project, day) == 1
    assert len(store.read_events(broken, "usage", first_day=day, last_day=day).items) == 1


def test_missing_total_starts_with_the_first_days_events(
    store: SqlAlchemyBetaFactoryStore, project: str, clock: FakeClock
) -> None:
    day = day_of(clock.now)
    store.append_events(project, "usage", [{"v": 1, "n": 3}, {"v": 1, "n": 4}])
    clock.now += 86_400
    assert _total(store, project, day) is None
    assert _compact(store) == 2
    assert _total(store, project, day) == 7


def test_damaged_total_and_its_events_are_left_untouched(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    day = day_of(clock.now)
    healthy_day = day + 1
    store.put_doc(project, "totals", str(day), {"v": 1, "n": 100})
    store.append_events(project, "usage", [{"v": 1, "n": 3}, {"v": 1, "n": 4}])
    clock.now += 86_400
    store.append_events(project, "usage", [{"v": 1, "n": 5}])
    clock.now += 86_400
    docs = SqlBetaFactoryDoc
    row = (
        docs.workspace_id == 0,
        docs.project_id == project,
        docs.kind == 903,
        docs.doc_key == str(day).encode(),
    )
    damaged = b"private damaged total"
    with store._engine.begin() as connection:
        connection.execute(
            sa.update(docs).where(*row).values(payload=sa.type_coerce(damaged, sa.LargeBinary))
        )
        before = connection.execute(
            sa.select(sa.type_coerce(docs.payload, sa.LargeBinary), docs.updated_at).where(*row)
        ).one()
    events = store.read_events(project, "usage", first_day=day, last_day=day).items

    assert _compact(store) == 1
    with store._engine.connect() as connection:
        after = connection.execute(
            sa.select(sa.type_coerce(docs.payload, sa.LargeBinary), docs.updated_at).where(*row)
        ).one()
    assert after == before
    assert after[0] == damaged
    assert store.read_events(project, "usage", first_day=day, last_day=day).items == events
    assert _total(store, project, healthy_day) == 5
    assert (
        store.read_events(project, "usage", first_day=healthy_day, last_day=healthy_day).items
        == []
    )
    messages = [record.getMessage() for record in caplog.records if "unreadable" in record.message]
    assert messages == [
        f"Skipped an unreadable beta row in workspace 0, project {project}: "
        f"totals document with hex key {str(day).encode().hex()} (ValueError)"
    ]
    assert damaged.decode() not in caplog.text


def test_postgres_compactors_lock_a_shared_total(
    store: SqlAlchemyBetaFactoryStore, project: str, clock: FakeClock
) -> None:
    if store._engine.dialect.name != "postgresql":
        pytest.skip("PostgreSQL row locking")
    day = day_of(clock.now)
    store.put_doc(project, "totals", "shared", {"v": 1, "n": 100})
    store.append_events(project, "usage", [{"v": 1, "n": 1}])
    clock.now += 86_400
    store.append_events(project, "usage", [{"v": 1, "n": 2}])
    clock.now += 86_400
    first_merge, second_read, finished = threading.Event(), threading.Event(), threading.Event()
    reads, merges, days = itertools.count(), itertools.count(), itertools.count(day)

    def before_read(_connection: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        if statement.startswith("SELECT beta_factory_docs.payload") and next(reads) == 1:
            assert first_merge.wait(timeout=10), "first compactor did not read its total"
            second_read.set()

    def fold(_project: str, _day: int, payloads: list[dict[str, Any]]) -> Any:
        return {"shared": {"v": 1, "n": sum(payload["n"] for payload in payloads)}}

    def merge(current: dict[str, Any] | None, increment: dict[str, Any]) -> Any:
        if next(merges) == 0:
            first_merge.set()
            assert second_read.wait(timeout=10), "second compactor never tried to read"
            # With the lock, the second transaction cannot finish until this one commits.
            # Without it, both read 100 and the first overwrites the second's increment.
            finished.wait(timeout=1)
        return _merge(current, increment)

    def compact() -> int:
        result = store.compact_batch("usage", "totals", (next(days), 0, project), fold, merge)
        finished.set()
        return result

    sa.event.listen(store._engine, "before_cursor_execute", before_read)
    try:
        assert _in_parallel(compact) == [1, 1]
    finally:
        sa.event.remove(store._engine, "before_cursor_execute", before_read)
    total = store.get_doc(project, "totals", "shared")
    assert total is not None and total.payload == {"v": 1, "n": 103}
    assert store.read_events(project, "usage", first_day=day, last_day=day + 1).items == []
