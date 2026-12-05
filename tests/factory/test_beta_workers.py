"""Worker leases, the expiry purge and the deleted-project sweep."""

from __future__ import annotations

import itertools
import re
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from functools import partial
from typing import Any

import pytest
import sqlalchemy as sa

from omnigent.db.beta_factory_models import (
    SqlBetaFactoryDoc,
    SqlBetaFactoryEvent,
    SqlBetaFactoryQueue,
)
from omnigent.db.db_models import (
    SqlProject,
    SqlProjectTicketEvent,
    current_workspace_id,
    workspace_scope,
)
from omnigent.db.envelope import EnvelopeCipherUnavailableError, EnvelopedJSON, EnvelopedText
from omnigent.db.utils import get_or_create_engine
from omnigent.factory.beta import kinds
from omnigent.factory.beta import store as beta_store
from omnigent.factory.beta.kinds import (
    COUNTER_KIND_CODE,
    EventStream,
)
from omnigent.factory.beta.store import (
    WORKSPACE_SCOPE,
    SqlAlchemyBetaFactoryStore,
    day_of,
)
from omnigent.factory.beta.workers import Pacing, run_purge, run_sweep
from omnigent.factory.ticket_store import (
    NOTIFICATION_PENDING,
    NOTIFICATION_QUEUED,
    EventActor,
    SqlAlchemyProjectTicketStore,
)
from tests._helpers.statements import recorded_statements
from tests.factory._beta_helpers import FakeClock, _docs

pytestmark = pytest.mark.usefixtures("_beta_registry")


def _no_sleep(_seconds: float) -> None:
    pass


def _raw_rows(store: SqlAlchemyBetaFactoryStore, model: Any, project: str) -> list[Any]:
    table = model.__table__
    columns = [
        sa.type_coerce(column, sa.LargeBinary) if column.name == "payload" else column
        for column in table.columns
    ]
    with store._engine.connect() as connection:
        return list(
            connection.execute(
                sa.select(*columns)
                .where(table.c.project_id == project)
                .order_by(*table.primary_key.columns)
            )
        )


def _in_parallel(work: Any, count: int = 2) -> list[Any]:
    barrier = threading.Barrier(count, timeout=10)

    def run() -> Any:
        with workspace_scope(0):
            barrier.wait()
            return work()

    pool = ThreadPoolExecutor(count)
    try:
        futures = [pool.submit(run) for _ in range(count)]
        return [future.result(timeout=30) for future in futures]
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def test_parallel_work_propagates_thread_errors() -> None:
    def fail() -> None:
        raise ValueError("worker failed")

    with pytest.raises(ValueError, match="worker failed"):
        _in_parallel(fail)


@pytest.mark.parametrize(
    "invalid_lease",
    [
        {"v": 2, "holder": "worker", "state": {}},
        {"v": 1, "holder": "worker", "state": []},
        {"v": 1, "holder": 42, "state": {}},
    ],
)
def test_worker_leases_are_exclusive_and_keep_their_state(
    store: SqlAlchemyBetaFactoryStore,
    clock: FakeClock,
    db_uri: str,
    invalid_lease: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert store.acquire_lease("worker", "a", 60) == {}
    assert store.acquire_lease("worker", "b", 60) is None
    assert store.acquire_lease("worker", "a", 60, state={"cursor": [1]}) == {"cursor": [1]}
    store.release_lease("worker", "b")
    assert store.acquire_lease("worker", "b", 60) is None
    store.release_lease("worker", "a")
    assert store.acquire_lease("worker", "b", 60) == {"cursor": [1]}
    clock.now += 61
    assert store.acquire_lease("worker", "a", 60) == {"cursor": [1]}
    results = _in_parallel(lambda: store.acquire_lease("race", uuid.uuid4().hex, 60))
    assert sorted(results, key=str) == [None, {}]
    # A run takes its lease in the default workspace, whatever the caller's scope.
    store.acquire_lease("purge", "elsewhere", 60)
    with workspace_scope(5):
        assert run_purge(store, holder="here") == 0

    assert store.acquire_lease("sweep", "worker", 60) == {}
    table = SqlBetaFactoryQueue
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            sa.update(table).where(*beta_store._lease_pk("sweep")).values(payload=invalid_lease)
        )
    clock.now += 61
    assert store.acquire_lease("sweep", "worker", 60, state={}) == {}
    assert run_sweep(store, holder="worker", sleep=_no_sleep) == 0
    store.release_lease("sweep", "worker")
    with get_or_create_engine(db_uri).connect() as connection:
        assert (
            connection.execute(sa.select(table.id).where(*beta_store._lease_pk("sweep"))).first()
            is None
        )
    invalid_state: Any = []
    with pytest.raises(beta_store.BetaStoreError, match="state must be a dict"):
        store.acquire_lease("new-worker", "worker", 60, state=invalid_state)

    # The purge can recover its own unreadable abandoned lease too.
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            sa.update(table).where(*beta_store._lease_pk("purge")).values(payload=invalid_lease)
        )
    assert run_purge(store, holder="cleanup", sleep=_no_sleep) == 0
    # Even with no registered consumers, abandoned leases expire in paced batches.
    for registry in ("DOC_KINDS", "EVENT_STREAMS"):
        monkeypatch.setattr(beta_store, registry, {})
    monkeypatch.setattr(beta_store, "DELETE_BATCH", 2)
    retention = beta_store.WORKER_LEASE_RETENTION_SECONDS
    assert store.acquire_lease("live", "current", retention + 120) == {}
    clock.now += retention + 61
    pauses: list[float] = []
    assert run_purge(store, holder="cleanup", sleep=pauses.append) == 2
    # The full abandoned-lease batch and the retirement scan each pause.
    assert pauses == [Pacing().pause_seconds] * 2
    assert run_sweep(store, holder="cleanup", sleep=_no_sleep) == 0
    with get_or_create_engine(db_uri).connect() as connection:
        assert list(connection.execute(sa.select(table.id)).scalars()) == [
            beta_store._lease_id("live")
        ]
    assert store.acquire_lease("live", "other", 60) is None
    assert store.acquire_lease("worker", "replacement", 60) == {}
    store.release_lease("worker", "a", completed=True)
    assert store.acquire_lease("worker", "other", 60) is None
    store.release_lease("worker", "replacement", completed=True)
    store.release_lease("live", "current", completed=True)
    with get_or_create_engine(db_uri).connect() as connection:
        assert connection.execute(sa.select(table.id)).first() is None


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        (
            {"v": 2, "holder": "old", "state": {"secret": "private"}},
            "unsupported version",
        ),
        ({"v": 1, "holder": "old", "state": []}, "state is not an object"),
        ({"v": 1, "state": {}}, "holder is not a string"),
        ({"v": 1, "holder": 7, "state": {}}, "holder is not a string"),
        (["private"], "payload is not a readable object"),
    ],
)
def test_worker_leases_recover_invalid_saved_state(
    store: SqlAlchemyBetaFactoryStore,
    clock: FakeClock,
    payload: Any,
    reason: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    assert store.acquire_lease("worker", "old", 60) == {}
    with store._engine.begin() as connection:
        connection.execute(
            sa.update(SqlBetaFactoryQueue)
            .where(*beta_store._lease_pk("worker"))
            .values(payload=payload)
        )
    assert store.acquire_lease("worker", "new", 60) is None
    assert store.acquire_lease("worker", "old", 60) is None
    clock.now += 61
    assert store.acquire_lease("worker", "new", 60) == {}
    assert store.acquire_lease("worker", "new", 60, state={"progress": 1}) == {"progress": 1}
    store.release_lease("worker", "new")
    assert store.acquire_lease("worker", "next", 60) == {"progress": 1}
    messages = [record.getMessage() for record in caplog.records if "beta lease" in record.message]
    assert messages == [f"Discarding saved state for beta lease worker: {reason}"]
    assert "private" not in caplog.text


@pytest.mark.parametrize(
    "payload",
    [
        {"v": 2, "holder": "old", "state": {"cursor": [1, 0, "f" * 32]}},
        {"v": 1, "holder": "old", "state": []},
        {"v": 1, "state": {}},
        *(
            {"v": 1, "holder": "old", "state": {"cursor": cursor}}
            for cursor in (
                "bad",
                [],
                [2],
                [0, "bad", "project"],
                [1, 0],
                [True],
                [0, 0, "not-a-uuid"],
                [0, 2**64, "a" * 32],
                [1, 0, 7],
            )
        ),
    ],
)
def test_the_sweep_recovers_invalid_saved_state(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    payload: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    store.put_doc(project, "note", "k", {"v": 1})
    assert store.acquire_lease("sweep", "old", 60) == {}
    with store._engine.begin() as connection:
        connection.execute(
            sa.update(SqlBetaFactoryQueue)
            .where(*beta_store._lease_pk("sweep"))
            .values(payload=payload)
        )
    assert run_sweep(store, holder="new", sleep=_no_sleep) == 0
    assert store.get_doc(project, "note", "k") is not None
    clock.now += 61
    assert run_sweep(store, holder="new", sleep=_no_sleep) == 3
    assert store.get_doc(project, "note", "k") is None
    assert store.acquire_lease("sweep", "next", 60) == {}
    store.release_lease("sweep", "next")
    assert run_sweep(store, holder="next", sleep=_no_sleep) == 0
    messages = [record.getMessage() for record in caplog.records if "beta lease" in record.message]
    assert len(messages) == 1
    if (
        isinstance(payload.get("state"), dict)
        and "cursor" in payload["state"]
        and payload["v"] == 1
    ):
        assert messages == ["Restarting beta lease sweep: cursor has an invalid shape"]


@pytest.mark.parametrize("workspace", [0, 3])
@pytest.mark.parametrize("counter_key", [(902).to_bytes(2, "big"), b"total"])
@pytest.mark.parametrize("continuation", ["budget", "malformed"])
def test_the_purge_deletes_in_bounded_batches_and_keeps_counters_exact(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    closed: set[str],
    clock: FakeClock,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    workspace: int,
    counter_key: bytes,
    caplog: pytest.LogCaptureFixture,
    continuation: str,
) -> None:
    with workspace_scope(workspace):
        monkeypatch.setattr(beta_store, "DELETE_BATCH", 2)
        for key in ("a", "b", "c"):
            store.put_doc(project, "seen", key, {"v": 1})
        store.put_doc(project, "note", "kept", {"v": 1})
        store.append_events(project, "usage", [{"v": 1}] * 3)
        day = day_of(clock.now)
        clock.now += 31 * 86_400
        store.put_doc(project, "seen", "fresh", {"v": 1})
        closed.add(project)
        documents = store.purge_steps()[0]
        results = [documents(), documents(), documents()]
        assert [getattr(result, "deleted", result) for result in results] == [2, 1, 0]
        pauses: list[float] = []
        assert run_purge(store, holder="worker", sleep=pauses.append) == 3
        assert pauses == [Pacing().pause_seconds]
        closed.clear()
        assert [doc.key for doc in store.list_docs(project, "seen").items] == ["fresh"]
        assert store.get_doc(project, "note", "kept") is not None
        assert store.read_events(project, "usage", first_day=day, last_day=day).items == []
        counters = _docs(db_uri, project, COUNTER_KIND_CODE, workspace)
        assert {key: payload["n"] for key, (payload, _) in counters.items()} == {
            (901).to_bytes(2, "big"): 1,
            (902).to_bytes(2, "big"): 1,
            b"total": 2,
        }

        damaged = uuid.uuid4().hex
        for key in (f"stuck-{index}" for index in range(9)):
            store.put_doc(damaged, "seen", key, {"v": 1})
        docs = SqlBetaFactoryDoc
        owner_scope = (docs.workspace_id == workspace, docs.project_id == damaged)
        raw = sa.type_coerce(docs.payload, sa.LargeBinary)
        with store._engine.begin() as connection:
            connection.execute(
                sa.update(docs)
                .where(
                    *owner_scope,
                    docs.kind == COUNTER_KIND_CODE,
                    docs.doc_key == counter_key,
                )
                .values(payload=sa.type_coerce(b"private damaged counter", sa.LargeBinary))
            )
            before = connection.execute(
                sa.select(docs.kind, docs.doc_key, raw, docs.updated_at, docs.expires_day)
                .where(*owner_scope)
                .order_by(docs.kind, docs.doc_key)
            ).all()
        clock.now += 31 * 86_400
        for expected_deleted in (8, 7):
            for key in ("expired-a", "expired-b", "expired-c"):
                store.put_doc(project, "seen", key, {"v": 1})
            store.append_events(project, "usage", [{"v": 1}] * 3)
            store.append_events(damaged, "usage", [{"v": 1}])
            assert _event_counts(db_uri, project, workspace) == {901: 3}
            assert _event_counts(db_uri, damaged, workspace) == {901: 1}
            clock.now += 91 * 86_400
            with store._engine.begin() as connection:
                connection.execute(
                    sa.update(SqlBetaFactoryEvent)
                    .where(SqlBetaFactoryEvent.project_id == damaged)
                    .values(stream=32000)
                )
            closed.update((project, damaged))
            pages: list[list[tuple[Any, ...]]] = []

            def measure_page(
                conn: Any,
                cursor: Any,
                statement: str,
                parameters: Any,
                context: Any,
                executemany: bool,
                pages: list[list[tuple[Any, ...]]] = pages,
            ) -> None:
                if (
                    "FROM beta_factory_docs" not in statement
                    or "ORDER BY beta_factory_docs.expires_day" not in statement
                ):
                    return
                assert "NOT IN" not in statement
                assert context.compiled.statement._limit_clause.value == beta_store.DELETE_BATCH
                probe = conn.connection.cursor()
                try:
                    probe.execute(statement, parameters)
                    rows = [tuple(row) for row in probe.fetchall()]
                finally:
                    probe.close()
                assert len(rows) <= beta_store.DELETE_BATCH
                assert all(len(row) == 5 for row in rows)
                pages.append(rows)

            sa.event.listen(store._engine, "before_cursor_execute", measure_page)
            try:
                assert run_purge(store, holder="worker", sleep=_no_sleep) == expected_deleted
            finally:
                sa.event.remove(store._engine, "before_cursor_execute", measure_page)
            assert len(pages) >= 7
            assert all(page == sorted(page) for page in pages)
            assert all(
                not left or not right or left[-1] <= right[0]
                for left, right in itertools.pairwise(pages[1:])
            )
            assert (
                sum(
                    row[2] in (damaged, bytes.fromhex(damaged))
                    for page in pages[2:]
                    for row in page
                )
                >= 5
            )
            closed.clear()
            assert _docs(db_uri, project, 902, workspace) == {}
            assert (
                _event_counts(db_uri, project, workspace)
                == _event_counts(db_uri, damaged, workspace)
                == {}
            )
            healthy_counters = _docs(db_uri, project, COUNTER_KIND_CODE, workspace)
            assert {key: payload["n"] for key, (payload, _) in healthy_counters.items()} == {
                (901).to_bytes(2, "big"): 1,
                (902).to_bytes(2, "big"): 0,
                b"total": 1,
            }
            with store._engine.connect() as connection:
                assert (
                    connection.execute(
                        sa.select(
                            docs.kind,
                            docs.doc_key,
                            raw,
                            docs.updated_at,
                            docs.expires_day,
                        )
                        .where(*owner_scope)
                        .order_by(docs.kind, docs.doc_key)
                    ).all()
                    == before
                )
        assert damaged in caplog.text and "EnvelopeDecodeError" in caplog.text
        assert "private damaged counter" not in caplog.text

        while store.delete_project(damaged):
            pass
        if continuation == "malformed":
            valid_cursor = [day_of(clock.now), workspace, project, 902, "6b"]
            malformed = [
                "private cursor",
                [],
                valid_cursor[:4],
                [True, *valid_cursor[1:]],
                [2**31, *valid_cursor[1:]],
                [valid_cursor[0], True, *valid_cursor[2:]],
                [valid_cursor[0], 2**64, *valid_cursor[2:]],
                [*valid_cursor[:2], "private project", *valid_cursor[3:]],
                [*valid_cursor[:3], 2**16, valid_cursor[4]],
                [*valid_cursor[:4], 12],
                [*valid_cursor[:4], "gg"],
                [*valid_cursor[:4], "00" * 129],
                [*valid_cursor[:4], "  "],
            ]
            for cursor in malformed:
                store.put_doc(project, "seen", "restart", {"v": 1})
                clock.now += 31 * 86_400
                with workspace_scope(0):
                    store.acquire_lease("purge", "seed", 60, state={"cursor": cursor})
                    store.release_lease("purge", "seed")
                caplog.clear()
                assert run_purge(store, holder="worker", sleep=_no_sleep) == 1
                assert store.get_doc(project, "seen", "restart") is None
                with workspace_scope(0):
                    # A finished walk deletes its lease, so no cursor survives it.
                    assert store.acquire_lease("purge", "inspect", 60) == {}
                    store.release_lease("purge", "inspect")
                messages = [
                    record.getMessage()
                    for record in caplog.records
                    if "beta lease purge" in record.getMessage()
                ]
                assert messages == ["Restarting beta lease purge: cursor has an invalid shape"]
                assert "private" not in caplog.text
            return

        corrupt_owners = ["2" * 32, "4" * 32]
        cutoff = day_of(clock.now) - 1000
        for owner, count in zip(corrupt_owners, (3, 2), strict=True):
            for index in range(count):
                store.put_doc(owner, "seen", f"stuck-{index}", {"v": 1})
        for key in ("healthy-a", "healthy-c", "healthy-☃"):
            store.put_doc(project, "seen", key, {"v": 1})
        corrupt_scope = (
            docs.workspace_id == workspace,
            docs.project_id.in_(corrupt_owners),
        )
        with store._engine.begin() as connection:
            connection.execute(
                sa.update(docs).where(*corrupt_scope, docs.kind == 902).values(expires_day=cutoff)
            )
            connection.execute(
                sa.update(docs)
                .where(
                    docs.workspace_id == workspace,
                    docs.project_id == project,
                    docs.kind == 902,
                )
                .values(expires_day=cutoff + 1)
            )
            connection.execute(
                sa.update(docs)
                .where(
                    *corrupt_scope,
                    docs.kind == COUNTER_KIND_CODE,
                    docs.doc_key == counter_key,
                )
                .values(payload=sa.type_coerce(b"private counter", sa.LargeBinary))
            )
            untouched = connection.execute(
                sa.select(
                    docs.project_id,
                    docs.kind,
                    docs.doc_key,
                    raw,
                    docs.updated_at,
                    docs.expires_day,
                )
                .where(*corrupt_scope)
                .order_by(docs.project_id, docs.kind, docs.doc_key)
            ).all()
        elapsed = [0.0]
        write = store._write

        def timed_write(operation: str, callback: Any) -> Any:
            try:
                return write(operation, callback)
            finally:
                if operation == "purge_documents":
                    elapsed[0] += 0.6

        monkeypatch.setattr(store, "_write", timed_write)
        deleted = []
        first_saved = None
        for index in range(3):
            deleted.append(
                run_purge(
                    store,
                    holder=f"worker-{index}",
                    pacing=Pacing(budget_seconds=1),
                    monotonic=lambda: elapsed[0],
                    sleep=_no_sleep,
                )
            )
            with store._engine.connect() as connection:
                assert (
                    connection.execute(
                        sa.select(
                            docs.project_id,
                            docs.kind,
                            docs.doc_key,
                            raw,
                            docs.updated_at,
                            docs.expires_day,
                        )
                        .where(*corrupt_scope)
                        .order_by(docs.project_id, docs.kind, docs.doc_key)
                    ).all()
                    == untouched
                )
            if index == 0:
                with workspace_scope(0):
                    first_saved = store.acquire_lease("purge", "inspect", 60)
                    store.release_lease("purge", "inspect")
        assert sum(deleted) == 3
        assert first_saved is not None and isinstance(first_saved.get("cursor"), list)
        assert len(first_saved["cursor"]) == 5 and first_saved["cursor"][:2] == [
            cutoff,
            workspace,
        ]
        assert bytes.fromhex(first_saved["cursor"][4]).startswith(b"stuck-")
        assert _docs(db_uri, project, 902, workspace) == {}
        counters = _docs(db_uri, project, COUNTER_KIND_CODE, workspace)
        assert counters[b"total"][0]["n"] == 1
        assert counters[(902).to_bytes(2, "big")][0]["n"] == 0
        with workspace_scope(0):
            # The finished walk deleted its lease, so no cursor survives it.
            assert store.acquire_lease("purge", "inspect", 60) == {}
            store.release_lease("purge", "inspect")
        store.put_doc(project, "seen", "wrapped", {"v": 1})
        with store._engine.begin() as connection:
            connection.execute(
                sa.update(docs)
                .where(
                    docs.workspace_id == workspace,
                    docs.project_id == project,
                    docs.kind == 902,
                    docs.doc_key == b"wrapped",
                )
                .values(expires_day=cutoff - 1)
            )
        assert (
            run_purge(
                store,
                holder="worker-wrap",
                pacing=Pacing(budget_seconds=1),
                monotonic=lambda: elapsed[0],
                sleep=_no_sleep,
            )
            == 1
        )
        assert store.get_doc(project, "seen", "wrapped") is None


def test_purge_runs_stop_at_their_budget_and_after_a_slow_batch(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(beta_store, "DELETE_BATCH", 2)
    for index in range(6):
        store.put_doc(project, "seen", f"k{index}", {"v": 1})
    clock.now += 31 * 86_400
    pacing = Pacing(budget_seconds=10, slow_batch_seconds=5)
    for step in (3, 6):
        ticks = itertools.count(0, step)
        ran = run_purge(
            store,
            holder="worker",
            pacing=pacing,
            monotonic=partial(next, ticks),
            sleep=_no_sleep,
        )
        assert ran == 2
    for index in range(2):
        store.put_doc(project, "seen", f"extra{index}", {"v": 1})
    clock.now += 31 * 86_400
    acquire = store.acquire_lease
    renewals = []

    def lose_lease(*args: Any, **kwargs: Any) -> Any:
        renewals.append(args)
        return acquire(*args, **kwargs) if len(renewals) == 1 else None

    monkeypatch.setattr(store, "acquire_lease", lose_lease)
    assert run_purge(store, holder="worker", sleep=_no_sleep) == 2
    assert len(renewals) == 2
    monkeypatch.setattr(store, "acquire_lease", acquire)
    assert run_purge(store, holder="worker", sleep=_no_sleep) == 2

    store.put_doc(project, "seen", "corrupt-owner", {"v": 1})
    store.append_events(project, "usage", [{"v": 1}])
    clock.now += 31 * 86_400
    docs = SqlBetaFactoryDoc
    with store._engine.begin() as connection:
        connection.execute(
            sa.update(docs)
            .where(
                docs.project_id == project,
                docs.kind == COUNTER_KIND_CODE,
                docs.doc_key == b"total",
            )
            .values(payload=sa.type_coerce(b"damaged counter", sa.LargeBinary))
        )
    elapsed = [0.0]
    later_batches = []
    move_counter, purge_events = store._move_counter, store._purge_events

    def slow_counter(*args: Any, **kwargs: Any) -> None:
        elapsed[0] += 6
        move_counter(*args, **kwargs)

    def later_batch(*args: Any, **kwargs: Any) -> int:
        later_batches.append(True)
        return purge_events(*args, **kwargs)

    monkeypatch.setattr(store, "_move_counter", slow_counter)
    monkeypatch.setattr(store, "_purge_events", later_batch)
    assert (
        run_purge(
            store,
            holder="worker",
            pacing=Pacing(budget_seconds=100),
            monotonic=lambda: elapsed[0],
            sleep=_no_sleep,
        )
        == 0
    )
    assert later_batches == []
    assert store.get_doc(project, "seen", "corrupt-owner") is not None


def test_budget_limited_purges_share_time_between_documents_and_events(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(beta_store, "DELETE_BATCH", 2)
    for index in range(12):
        store.put_doc(project, "seen", str(index), {"v": 1})
    store.append_events(project, "usage", [{"v": 1}] * 3)
    clock.now += 31 * 86_400
    elapsed = [0.0]

    def timed(step: Any) -> Any:
        def batch() -> int:
            elapsed[0] += 1
            return step()

        return batch

    steps = [timed(step) for step in store.purge_steps()]
    monkeypatch.setattr(store, "purge_steps", lambda after=None: steps)
    # Allow one second for each initial step and the next document batch.
    pacing = Pacing(budget_seconds=len(steps) + 1)
    assert (
        run_purge(
            store,
            holder="worker",
            pacing=pacing,
            monotonic=lambda: elapsed[0],
            sleep=_no_sleep,
        )
        == 6
    )
    assert len(store.list_docs(project, "seen").items) == 8
    assert _event_counts(db_uri, project) == {901: 1}
    assert (
        run_purge(
            store,
            holder="worker",
            pacing=pacing,
            monotonic=lambda: elapsed[0],
            sleep=_no_sleep,
        )
        == 5
    )
    assert len(store.list_docs(project, "seen").items) == 4
    assert _event_counts(db_uri, project) == {}


def _event_counts(db_uri: str, project: str, workspace: int = 0) -> dict[int, int]:
    """A project's stored events per stream code."""
    events = SqlBetaFactoryEvent
    with get_or_create_engine(db_uri).connect() as connection:
        rows = connection.execute(
            sa.select(events.stream, sa.func.count())
            .where(events.workspace_id == workspace, events.project_id == project)
            .group_by(events.stream)
        )
        return dict(rows.tuples().all())


def test_the_events_purge_keeps_each_streams_ttl_in_bounded_batches(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Registered streams expire at their TTL; unknown streams expire at the longest TTL."""
    audit = EventStream(code=902, ttl_days=90, day_cap=8, rows_per_second=1.0, burst=6)
    monkeypatch.setitem(kinds.EVENT_STREAMS, "audit", audit)
    monkeypatch.setattr(beta_store, "DELETE_BATCH", 2)
    store.append_events(project, "usage", [{"v": 1}] * 3)
    store.append_events(project, "audit", [{"v": 1}] * 3)
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            sa.insert(SqlBetaFactoryEvent).values(
                workspace_id=0,
                project_id=project,
                stream=903,
                day=day_of(clock.now),
                id=uuid.uuid4().hex,
                payload={"v": 1},
                created_at=int(clock.now),
            )
        )
    clock.now += 31 * 86_400
    store.append_events(project, "usage", [{"v": 1}])
    steps = dict(zip(kinds.EVENT_STREAMS, store.purge_steps()[1:-2], strict=True))

    # Past usage's 30 days but within audit's 90: only usage goes, two at a time.
    assert [steps["audit"](), *(steps["usage"]() for _ in range(3))] == [0, 2, 1, 0]
    assert _event_counts(db_uri, project) == {901: 1, 902: 3, 903: 1}
    clock.now += 60 * 86_400
    assert run_purge(store, holder="worker", sleep=_no_sleep) == 5
    assert _event_counts(db_uri, project) == {}


@pytest.mark.parametrize("registered_ttl", [None, 30, 120])
def test_the_purge_expires_unknown_streams_at_the_longest_ttl(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    registered_ttl: int | None,
) -> None:
    if registered_ttl is None:
        for name in list(kinds.EVENT_STREAMS):
            monkeypatch.delitem(kinds.EVENT_STREAMS, name)
    else:
        monkeypatch.setitem(
            kinds.EVENT_STREAMS,
            "usage",
            replace(kinds.EVENT_STREAMS["usage"], ttl_days=registered_ttl),
        )
    monkeypatch.setattr(beta_store, "DELETE_BATCH", 2)
    today = day_of(clock.now)
    longest = max(beta_store.UNKNOWN_STREAM_TTL_DAYS, registered_ttl or 0)
    cutoff = today - longest
    kept_days = [cutoff, cutoff + 1, today - beta_store.UNKNOWN_STREAM_TTL_DAYS]
    events = SqlBetaFactoryEvent
    with store._engine.begin() as connection:
        connection.execute(
            sa.insert(events),
            [
                {
                    "workspace_id": 0,
                    "project_id": project,
                    "stream": 903,
                    "day": day,
                    "id": uuid.uuid4().hex,
                    "payload": {"v": 1},
                    "created_at": int(clock.now),
                }
                for day in [cutoff - 1] * 3 + kept_days
            ],
        )
    assert run_purge(store, holder="worker", sleep=_no_sleep) == 3
    assert _event_counts(db_uri, project) == {903: 3}
    with store._engine.connect() as connection:
        assert sorted(connection.scalars(sa.select(events.day))) == sorted(kept_days)


@pytest.mark.parametrize("stream", [901, None], ids=["per-stream", "all-streams"])
@pytest.mark.parametrize("missing_index", [False, True], ids=["indexed", "missing-index"])
def test_sparse_stream_purge_uses_the_stream_led_index(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    missing_index: bool,
    stream: int | None,
) -> None:
    dialect = store._engine.dialect.name
    if dialect not in {"sqlite", "postgresql"}:
        pytest.skip("SQLite and PostgreSQL execution plans")
    events = SqlBetaFactoryEvent.__table__
    index_name = (
        "ix_beta_factory_events_purge"
        if stream is None
        else "ix_beta_factory_events_purge_by_stream"
    )
    index = next(i for i in events.indexes if i.name == index_name)
    with store._engine.begin() as connection:
        connection.execute(
            events.insert(),
            [
                {
                    "workspace_id": 0,
                    "project_id": project,
                    "stream": 902 if n < 4000 else 901,
                    "day": day_of(clock.now) - 100,
                    "id": f"{n:032x}",
                    "payload": {"v": 1},
                    "created_at": int(clock.now),
                }
                for n in range(4003)
            ],
        )
        connection.exec_driver_sql("ANALYZE beta_factory_events")
        if missing_index:
            index.drop(connection)
    plans: list[str] = []

    def explain(conn: Any, cursor: Any, statement: str, parameters: Any, *args: Any) -> None:
        if statement.startswith("SELECT") and "FROM beta_factory_events" in statement:
            prefix = "EXPLAIN QUERY PLAN " if dialect == "sqlite" else "EXPLAIN "
            probe = conn.connection.cursor()
            try:
                probe.execute(prefix + statement, parameters)
                plans.append("\n".join(str(row[-1]) for row in probe.fetchall()))
            finally:
                probe.close()

    sa.event.listen(store._engine, "before_cursor_execute", explain)
    try:
        assert store._purge_events(stream, 30) == (
            beta_store.DELETE_BATCH if stream is None else 3
        )
    finally:
        sa.event.remove(store._engine, "before_cursor_execute", explain)
        if missing_index:
            with store._engine.begin() as connection:
                index.create(connection)
    assert len(plans) == 1

    def assert_index_seek() -> None:
        plan = plans[0]
        assert re.search(rf"\b{re.escape(index.name)}\b", plan), (
            f"purge needs its retention index: {plan}"
        )
        if dialect == "sqlite":
            condition = "day<?" if stream is None else "stream=? AND day<?"
            assert "SEARCH" in plan and condition in plan, plan
            assert "TEMP B-TREE" not in plan, plan
        else:
            assert "Index Cond:" in plan and "day <" in plan, plan
            assert ("stream =" in plan) == (stream is not None), plan
            assert "Sort" not in plan and "Seq Scan" not in plan, plan

    if missing_index:
        with pytest.raises(AssertionError, match="purge needs its retention index"):
            assert_index_seek()
    else:
        assert_index_seek()


def test_the_sweep_clears_only_deleted_projects_and_resumes_its_walk(
    store: SqlAlchemyBetaFactoryStore,
    clock: FakeClock,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(beta_store, "SWEEP_PAGE_MAX", 3)
    day = day_of(clock.now)
    alive, gone = "2" * 32, ["1" * 32, "3" * 32, "4" * 32]
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(sa.insert(SqlProject).values(id=alive, name="Alive", created_at=0))
    for owner in (alive, *gone):
        store.put_doc(owner, "note", "k", {"v": 1})
        store.append_events(owner, "usage", [{"v": 1}])
    events_only = "6" * 32
    store.append_events(events_only, "usage", [{"v": 1}])
    gone.append(events_only)
    assert _docs(db_uri, events_only, 901) == {}
    assert _event_counts(db_uri, events_only) == {901: 1}
    store.put_doc(WORKSPACE_SCOPE, "ws_note", "k", {"v": 1})
    user_scope = store.ensure_user_scope(None)
    assert user_scope is not None
    store.put_doc(user_scope, "user_note", "k", {"v": 1})
    with workspace_scope(3):
        store.put_doc("5" * 32, "note", "k", {"v": 1})

    elapsed, cursors = [0.0], []
    page = store.deleted_projects

    def timed_page(after: Any) -> Any:
        cursors.append(after)
        elapsed[0] += 5
        return page(after)

    monkeypatch.setattr(store, "deleted_projects", timed_page)
    # The budget covers one page: the first project's rows go, and the cursor is saved.
    pacing = Pacing(budget_seconds=8)
    assert run_sweep(store, holder="worker", pacing=pacing, monotonic=lambda: elapsed[0]) == 4
    assert cursors == [None, [0, 0, "1" * 32]]
    assert _docs(db_uri, gone[0], 901) == {} and _docs(db_uri, gone[1], 901) != {}
    run_sweep(store, holder="worker", monotonic=lambda: elapsed[0])
    assert cursors[2] == [0, 0, "1" * 32]
    for owner in gone:
        assert store.get_doc(owner, "note", "k") is None
        assert store.read_events(owner, "usage", first_day=day, last_day=day).items == []
    with workspace_scope(3):
        assert store.get_doc("5" * 32, "note", "k") is None
    assert store.get_doc(alive, "note", "k") is not None
    assert store.get_doc(WORKSPACE_SCOPE, "ws_note", "k") is not None
    assert store.get_doc(user_scope, "user_note", "k") is not None
    assert store.acquire_lease("sweep", "worker", 1) == {}

    # Pages containing only live projects still pause and stop after a slow query.
    monkeypatch.setattr(beta_store, "SWEEP_PAGE_MAX", 1)
    monkeypatch.setattr(store, "deleted_projects", page)
    pauses: list[float] = []
    assert run_sweep(store, holder="worker", sleep=pauses.append) == 0
    assert len(pauses) >= 2 and set(pauses) == {Pacing().pause_seconds}
    calls = []

    def slow_live_page(after: Any) -> Any:
        calls.append(after)
        elapsed[0] += 6
        return page(after)

    monkeypatch.setattr(store, "deleted_projects", slow_live_page)
    assert (
        run_sweep(store, holder="worker", monotonic=lambda: elapsed[0], sleep=pauses.append) == 0
    )
    assert calls == [None]


@pytest.mark.parametrize("failure", ["refusal", "cipher", "storage"])
def test_cleanup_refusal_skips_one_project_and_still_walks_claims(
    store: SqlAlchemyBetaFactoryStore,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: str,
) -> None:
    from omnigent.errors import ErrorCode, OmnigentError

    # Both projects are deleted. Their bindings and claims outlive them.
    refused, healthy = "1" * 32, "2" * 32
    for project_id, channel in ((refused, "C0REFUSED"), (healthy, "C0HEALTHY")):
        store.put_with_claim(
            project_id,
            "slack_binding",
            uuid.uuid4().hex,
            {"v": 1, "channel_id": channel},
            claim_kind="slack_channel",
        )
    for index in range(3):
        store.put_doc(healthy, "note", f"k{index}", {"v": 1})
    # The healthy project takes several delete batches, but preparation happens once.
    monkeypatch.setattr(beta_store, "DELETE_BATCH", 1)
    prepared = []

    def prepare(project_id: str) -> None:
        assert current_workspace_id() == 0
        prepared.append(project_id)
        if failure == "cipher":
            store.list_docs_after_gate(project_id, "slack_binding")
        elif project_id == refused:
            if failure == "storage":
                from sqlalchemy.exc import SQLAlchemyError

                raise SQLAlchemyError("private cleanup details")
            raise OmnigentError("private cleanup details", code=ErrorCode.CONFLICT)

    read_bindings = store.list_docs_after_gate

    def cipher_outage(project_id: str, *args: Any, **kwargs: Any) -> Any:
        if project_id == refused:
            raise EnvelopeCipherUnavailableError("private cleanup details")
        return read_bindings(project_id, *args, **kwargs)

    with monkeypatch.context() as fault:
        if failure == "cipher":
            fault.setattr(store, "list_docs_after_gate", cipher_outage)
        run_sweep(store, holder="cleanup-test", before_delete=prepare, sleep=lambda _seconds: None)
    assert prepared == [refused, healthy]
    assert store.list_docs(refused, "slack_binding").items
    assert store.list_docs(healthy, "slack_binding").items == []
    assert store.list_docs(healthy, "note").items == []
    # Claim cleanup must run even though a refused binding remains.
    for channel in ("C0REFUSED", "C0HEALTHY"):
        assert store.get_doc(WORKSPACE_SCOPE, "slack_channel", channel) is None
    assert refused in caplog.text and "Skipping beta cleanup" in caplog.text
    assert "private cleanup details" not in caplog.text
    # A completed pass resets its cursor, so the refused project is retried next time.
    assert store.acquire_lease("sweep", "cleanup-test", 1) == {}
    run_sweep(
        store, holder="cleanup-test", before_delete=prepared.append, sleep=lambda _seconds: None
    )
    assert prepared == [refused, healthy, refused]
    assert store.list_docs(refused, "slack_binding").items == []


def test_cross_workspace_queries_never_select_envelope_columns(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    db_uri: str,
) -> None:
    tickets = SqlAlchemyProjectTicketStore(db_uri)
    ticket = tickets.create_ticket(
        project, title="Delivery", description="", stage_id="open", actor=EventActor()
    )
    store.put_doc(project, "note", "retained", {"v": 1})
    with recorded_statements(db_uri, engines=[store._engine]) as statements:
        page = tickets.pending_notifications([NOTIFICATION_PENDING])
        event = next(event for event in page.items if event.ticket_id == ticket.id)
        assert not hasattr(event, "payload")
        assert tickets.set_notification_state(
            event, NOTIFICATION_QUEUED, expected=NOTIFICATION_PENDING
        )
        assert not tickets.set_notification_state(
            event, NOTIFICATION_QUEUED, expected=NOTIFICATION_PENDING
        )
        outbox_statements = list(statements)
        assert store.acquire_lease("query-audit", "worker", 60) == {}
        store.release_lease("query-audit", "worker", completed=True)
        run_purge(store, holder="worker", sleep=_no_sleep)
        run_sweep(store, holder="worker", sleep=_no_sleep)

    # Outbox discovery and compare-and-set must not even select the payload.
    assert any(statement.lstrip().upper().startswith("UPDATE") for statement in outbox_statements)
    assert all("payload" not in statement.lower() for statement in outbox_statements)
    models = (SqlProjectTicketEvent, SqlBetaFactoryDoc, SqlBetaFactoryEvent, SqlBetaFactoryQueue)
    envelope_columns = {
        f"{model.__tablename__}.{column.name}"
        for model in models
        for column in model.__table__.columns
        if isinstance(column.type, (EnvelopedJSON, EnvelopedText))
    }
    scoped_payload_reads = []
    for statement in statements:
        normalized = statement.lower().replace('"', "").replace("`", "")
        if not normalized.lstrip().startswith("select"):
            continue
        projection, _, remainder = normalized.partition("from")
        for column in envelope_columns:
            if column in projection:
                table = column.split(".")[0]
                assert re.search(rf"\b{table}\.workspace_id\s*=", remainder), statement
                scoped_payload_reads.append(statement)
    assert scoped_payload_reads, "exercise workspace-bound lease reads as well as global scans"


@pytest.mark.parametrize("phase", ["create", "enter"])
def test_sweep_background_provider_outage_isolated_and_retried(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    phase: str,
) -> None:
    from contextlib import contextmanager
    from contextvars import ContextVar

    from omnigent.factory import background
    from omnigent.factory.beta import workers

    for workspace in (0, 7, 9):
        with workspace_scope(workspace):
            store.put_doc(project, "note", "x", {"v": 1})
    other_project = uuid.uuid4().hex
    with workspace_scope(7):
        store.put_doc(other_project, "note", "x", {"v": 1})
    principal: ContextVar[int | None] = ContextVar("test_principal", default=None)
    acquire, release, delete_batch = (
        store.acquire_lease,
        store.release_lease,
        workers.delete_project_batch,
    )

    def acquire_without_principal(*args, **kwargs):
        assert principal.get() is None
        return acquire(*args, **kwargs)

    def release_without_principal(*args, **kwargs):
        assert principal.get() is None
        return release(*args, **kwargs)

    def delete_with_principal(*args, **kwargs):
        assert principal.get() == current_workspace_id()
        return delete_batch(*args, **kwargs)

    monkeypatch.setattr(store, "acquire_lease", acquire_without_principal)
    monkeypatch.setattr(store, "release_lease", release_without_principal)
    monkeypatch.setattr(workers, "delete_project_batch", delete_with_principal)
    visited = []

    @contextmanager
    def scope(workspace):
        assert current_workspace_id() == workspace
        if workspace == 7 and phase == "enter":
            raise EnvelopeCipherUnavailableError("private principal details")
        token = principal.set(workspace)
        try:
            yield
        finally:
            principal.reset(token)

    def provider(workspace):
        visited.append(workspace)
        if workspace == 7 and phase == "create":
            raise EnvelopeCipherUnavailableError("private principal details")
        return scope(workspace)

    monkeypatch.setattr(background, "_provider", provider)
    run_sweep(store, holder="scope-test", sleep=lambda _seconds: None)
    assert set(visited) == {0, 7, 9}
    assert visited.count(7) == 1
    with workspace_scope(7):
        assert store.get_doc(other_project, "note", "x") is not None
    for workspace in (0, 7, 9):
        with workspace_scope(workspace):
            assert bool(store.get_doc(project, "note", "x")) == (workspace == 7)
    assert "workspace 7" in caplog.text and "private principal details" not in caplog.text
    monkeypatch.setattr(background, "_provider", scope)
    phase = "recovered"
    run_sweep(store, holder="scope-test", sleep=lambda _seconds: None)
    with workspace_scope(7):
        assert store.get_doc(project, "note", "x") is None
        assert store.get_doc(other_project, "note", "x") is None


@pytest.mark.parametrize("worker", ["purge", "sweep"])
def test_retention_workers_take_renew_and_release_their_lease(
    store: SqlAlchemyBetaFactoryStore,
    monkeypatch: pytest.MonkeyPatch,
    worker: str,
) -> None:
    acquired, released = [], []
    acquire, release = store.acquire_lease, store.release_lease

    def take(name: str, holder: str, seconds: int, **kwargs: Any) -> Any:
        saved = acquire(name, holder, seconds, **kwargs)
        assert saved is not None
        assert acquire(name, "another-worker", seconds) is None
        acquired.append((name, holder))
        return saved

    def finish(name: str, holder: str, *, completed: bool = False) -> None:
        released.append((name, holder, completed))
        release(name, holder, completed=completed)

    monkeypatch.setattr(store, "acquire_lease", take)
    monkeypatch.setattr(store, "release_lease", finish)
    run = run_purge if worker == "purge" else run_sweep
    with workspace_scope(3):
        assert run(store, holder="worker", sleep=_no_sleep) == 0
    assert len(acquired) > 1 and set(acquired) == {(worker, "worker")}
    assert released == [(worker, "worker", True)]
    with store._engine.connect() as connection:
        assert (
            connection.execute(
                sa.select(SqlBetaFactoryQueue.id).where(*beta_store._lease_pk(worker))
            ).first()
            is None
        )


@pytest.mark.parametrize("projects_complete", [False, True])
@pytest.mark.parametrize("claims_complete", [False, True])
@pytest.mark.parametrize("queue_complete", [False, True])
def test_sweep_resumes_saved_state_with_old_queue_keys(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    monkeypatch: pytest.MonkeyPatch,
    projects_complete: bool,
    claims_complete: bool,
    queue_complete: bool,
) -> None:
    project = "2" * 32
    store.put_doc(project, "note", "orphan", {"v": 1})
    project_cursor = [0, 0, "1" * 32]
    claim_cursor = ["slack_channel", 4, b"C0BEFORE".hex()]
    state = {
        "cursor": project_cursor,
        "claims_after": claim_cursor,
        "projects_complete": projects_complete,
        "claims_complete": claims_complete,
        "queue_after": [0, 100, "f" * 32],
        "queue_complete": queue_complete,
    }
    assert store.acquire_lease("sweep", "previous-worker", 60, state=state) == state
    store.release_lease("sweep", "previous-worker")
    discovered, checked = [], []
    discover, check = store.deleted_projects, store.sweep_claims

    def projects(after: Any) -> Any:
        discovered.append(after)
        return discover(after)

    def claims(*args: Any) -> Any:
        checked.append((current_workspace_id(), *args))
        return check(*args)

    monkeypatch.setattr(store, "deleted_projects", projects)
    monkeypatch.setattr(store, "sweep_claims", claims)
    assert run_sweep(store, holder="worker", sleep=_no_sleep) == (0 if projects_complete else 3)
    assert bool(discovered) is not projects_complete
    assert bool(checked) is not claims_complete
    if not projects_complete:
        assert discovered[0] == project_cursor
    if not claims_complete:
        assert checked[0] == (
            claim_cursor[1],
            claim_cursor[0],
            claim_cursor[2],
        )
    # A completed pass removes the old state; the next pass starts from the beginning.
    assert store.acquire_lease("sweep", "next-worker", 60) == {}
    store.release_lease("sweep", "next-worker", completed=True)
    assert run_sweep(store, holder="worker", sleep=_no_sleep) == (3 if projects_complete else 0)
    assert store.get_doc(project, "note", "orphan") is None


def test_purge_still_removes_leftover_dead_letter_documents(
    store: SqlAlchemyBetaFactoryStore, project: str, clock: FakeClock, db_uri: str
) -> None:
    with store._engine.begin() as connection:
        connection.execute(
            sa.insert(SqlBetaFactoryDoc).values(
                workspace_id=0,
                project_id=project,
                kind=kinds.DEAD_LETTER_KIND_CODE,
                doc_key=b"100:old-item",
                payload={"v": 1},
                updated_at=int(clock.now) - 8 * 86_400,
                expires_day=day_of(clock.now) - 1,
            )
        )
    assert run_purge(store, holder="worker", sleep=_no_sleep) == 1
    assert _docs(db_uri, project, kinds.DEAD_LETTER_KIND_CODE) == {}


def test_purge_retires_leftover_queue_rows_and_keeps_live_leases(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(beta_store, "DELETE_BATCH", 2)
    queue = SqlBetaFactoryQueue
    for workspace in (-3, 0, 7):
        with workspace_scope(workspace):
            assert store.acquire_lease("live-worker", "holder", 60) == {}
        with store._engine.begin() as connection:
            for code in (-1, 100):
                connection.execute(
                    sa.insert(queue).values(
                        workspace_id=workspace,
                        queue=code,
                        id=uuid.uuid4().hex,
                        project_id=project,
                        due_at=int(clock.now),
                        lease_until=int(clock.now) + 3600,
                        attempts=3,
                        payload=(
                            {"v": 1}
                            if code == 100
                            else sa.type_coerce(b"unreadable retired payload", sa.LargeBinary)
                        ),
                        created_at=int(clock.now),
                    )
                )
    live = (
        sa.select(
            queue.workspace_id,
            queue.due_at,
            queue.lease_until,
            sa.type_coerce(queue.payload, sa.LargeBinary),
        )
        .where(queue.queue == 0, queue.id == beta_store._lease_id("live-worker"))
        .order_by(queue.workspace_id)
    )
    with store._engine.connect() as connection:
        before = connection.execute(live).all()
    retire = store.retire_queue_rows
    elapsed, pages, reads = [0.0], [], []

    def retire_page(after: Any = None) -> beta_store.PurgeBatch:
        with recorded_statements(engines=[store._engine]) as statements:
            result = retire(after)
        page_reads = [sql for sql in statements if sql.startswith("SELECT")]
        assert len(page_reads) == 1
        sql = page_reads[0]
        assert "LIMIT" in sql and "payload" not in sql and "project_id" not in sql
        assert "!=" not in sql and "NOT IN" not in sql
        assert (
            "ORDER BY beta_factory_queue.workspace_id, "
            "beta_factory_queue.queue, beta_factory_queue.id" in sql
        )
        if after is not None:
            if store._engine.dialect.name == "mysql":
                assert "WHERE beta_factory_queue.workspace_id >" in sql
            else:
                assert (
                    "WHERE (beta_factory_queue.workspace_id, "
                    "beta_factory_queue.queue, beta_factory_queue.id) >" in sql
                )
        else:
            assert "WHERE" not in sql
        if store._engine.dialect.name == "mysql":
            assert "FORCE INDEX (PRIMARY)" in sql
        assert result.deleted <= result.scanned <= beta_store.DELETE_BATCH
        reads.append(sql)
        pages.append((after, result))
        elapsed[0] += 1
        return result

    monkeypatch.setattr(store, "retire_queue_rows", retire_page)
    pauses, deleted = [], 0
    for _ in range(10):
        deleted += run_purge(
            store,
            holder="worker",
            pacing=Pacing(budget_seconds=1),
            monotonic=lambda: elapsed[0],
            sleep=pauses.append,
        )
        saved = store.acquire_lease("purge", "inspect", 60)
        assert saved is not None
        if not saved:
            store.release_lease("purge", "inspect", completed=True)
            break
        assert saved["retired_queue_after"] == pages[-1][1].cursor
        assert "cursor" in saved
        store.release_lease("purge", "inspect")
    else:
        pytest.fail("retired queue walk never completed")
    assert deleted == 6 and pauses
    assert any(result.scanned > result.deleted for _, result in pages)
    assert pages[0][0] is None and pages[1][0] == pages[0][1].cursor
    with store._engine.connect() as connection:
        assert connection.execute(live).all() == before
        assert set(connection.execute(sa.select(queue.queue)).scalars()) == {0}
    for sql in reads[:2]:
        print(f"RETIRED_QUEUE_SQL {store._engine.dialect.name}\n{sql}\nEND_RETIRED_QUEUE_SQL")
