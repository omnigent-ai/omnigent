"""The beta queue, worker leases, the expiry purge and the deleted-project sweep."""

from __future__ import annotations

import itertools
import threading
import uuid
from dataclasses import replace
from functools import partial
from typing import Any

import pytest
import sqlalchemy as sa

from omnigent.db import envelope
from omnigent.db.beta_factory_models import (
    SqlBetaFactoryDoc,
    SqlBetaFactoryEvent,
    SqlBetaFactoryQueue,
)
from omnigent.db.db_models import SqlProject, workspace_scope
from omnigent.db.envelope import EnvelopeCipherUnavailableError
from omnigent.db.utils import get_or_create_engine
from omnigent.factory.beta import store as beta_store
from omnigent.factory.beta.kinds import COUNTER_KIND_CODE, DEAD_LETTER_KIND_CODE
from omnigent.factory.beta.store import (
    WORKSPACE_SCOPE,
    SqlAlchemyBetaFactoryStore,
    day_of,
)
from omnigent.factory.beta.workers import Pacing, run_purge, run_sweep
from tests._helpers.statements import recorded_statements
from tests.db.test_envelope import _XorCipher
from tests.factory.conftest import FakeClock


def _docs(db_uri: str, project: str, kind: int, workspace: int = 0) -> dict[bytes, Any]:
    """A project's stored documents of one kind code, by key: ``(payload, expires_day)``."""
    docs = SqlBetaFactoryDoc
    with get_or_create_engine(db_uri).connect() as connection:
        rows = connection.execute(
            sa.select(docs.doc_key, docs.payload, docs.expires_day).where(
                docs.workspace_id == workspace, docs.project_id == project, docs.kind == kind
            )
        )
        return {row.doc_key: (row.payload, row.expires_day) for row in rows}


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
    barrier, results = threading.Barrier(count), []

    def run() -> None:
        with workspace_scope(0):
            barrier.wait()
            results.append(work())

    threads = [threading.Thread(target=run) for _ in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return results


def test_claims_hide_in_flight_items_until_their_lease_expires(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = store.enqueue("jobs", project, {"v": 1, "n": 1})
    clock.now += 1
    second = store.enqueue("jobs", project, {"v": 1, "n": 2})
    later = store.enqueue("jobs", project, {"v": 1, "n": 3}, delay_seconds=300)
    clock.now += 1
    claimed = store.claim("jobs")
    assert [(item.id, item.attempts) for item in claimed] == [(first, 1), (second, 1)]
    assert claimed[0].payload == {"v": 1, "n": 1}
    assert store.claim("jobs") == []
    assert store.ack(claimed[0]) is True and store.ack(claimed[0]) is False
    clock.now += 61
    [again] = store.claim("jobs")
    assert (again.id, again.attempts) == (second, 2)
    store.retry(claimed[1])
    clock.now += 10
    assert store.claim("jobs") == []
    assert store.ack(claimed[1]) is False
    # Even a late failure at the attempt limit cannot delete the newer claim.
    with monkeypatch.context() as patch:
        patch.setitem(
            beta_store.QUEUES, "jobs", replace(beta_store.QUEUES["jobs"], max_attempts=1)
        )
        store.retry(claimed[1])
    assert _docs(db_uri, project, DEAD_LETTER_KIND_CODE) == {}
    assert store.ack(again) is True
    clock.now += 300
    assert [item.id for item in store.claim("jobs")] == [later]

    monkeypatch.setattr(beta_store, "CLAIM_MAX", 2)
    for _ in range(3):
        store.enqueue("jobs", project, {"v": 1})
    assert len(store.claim("jobs", limit=10)) == 2


def test_concurrent_claims_never_share_an_item(
    store: SqlAlchemyBetaFactoryStore, project: str
) -> None:
    queued = {store.enqueue("jobs", project, {"v": 1}) for _ in range(10)}
    first, second = _in_parallel(lambda: [item.id for item in store.claim("jobs")])
    assert set(first).isdisjoint(second) and set(first) | set(second) == queued


@pytest.mark.parametrize("counter_key", [DEAD_LETTER_KIND_CODE.to_bytes(2, "big"), b"total"])
def test_failed_items_back_off_then_become_dead_letters(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    db_uri: str,
    counter_key: bytes,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    failing = store.enqueue("jobs", project, {"v": 1, "n": 1})
    for attempt, backoff in ((1, 10), (2, 20), (3, None)):
        [item] = store.claim("jobs")
        assert item.attempts == attempt
        store.retry(item)
        if backoff is not None:
            clock.now += backoff - 1
            assert store.claim("jobs") == []
            clock.now += 1
    clock.now += 3_600
    assert store.claim("jobs") == []
    # A worker that never comes back: the claim after the last lease makes a dead letter.
    abandoned = store.enqueue("jobs", project, {"v": 1, "n": 2})
    for _ in range(3):
        assert len(store.claim("jobs")) == 1
        clock.now += 61
    assert store.claim("jobs") == []
    letters = _docs(db_uri, project, DEAD_LETTER_KIND_CODE)
    expires = day_of(clock.now) + beta_store.DEAD_LETTER_TTL_DAYS
    assert letters[f"901:{failing}".encode()][0]["item"] == {"v": 1, "n": 1}
    assert letters[f"901:{abandoned}".encode()] == (
        {"v": 1, "queue": "jobs", "attempts": 3, "item": {"v": 1, "n": 2}},
        expires,
    )
    # A post-claim storage failure must still return neighbors on their final attempt.
    recoverable_project = uuid.uuid4().hex
    deferred = store.enqueue("jobs", recoverable_project, {"v": 1, "secret": "private payload"})
    [first] = store.claim("jobs")
    assert first.id == deferred
    clock.now += 61
    final_attempt = store.enqueue("jobs", recoverable_project, {"v": 1, "n": 6})
    for _ in range(2):
        assert {item.id for item in store.claim("jobs")} == {deferred, final_attempt}
        clock.now += 61
    fresh = store.enqueue("jobs", recoverable_project, {"v": 1, "n": 7})
    before = {row.id: row for row in _raw_rows(store, SqlBetaFactoryQueue, recoverable_project)}
    write = store._write

    def fail_letter_storage(operation: str, callback: Any) -> Any:
        if operation != "dead_letter_work":
            return write(operation, callback)

        def failed_transaction(session: Any) -> Any:
            callback(session)
            raise sa.exc.OperationalError("private statement", {}, RuntimeError("private payload"))

        return write(operation, failed_transaction)

    caplog.clear()
    with monkeypatch.context() as patch:
        patch.setattr(store, "_write", fail_letter_storage)
        neighbors = store.claim("jobs")
    assert {item.id: item.attempts for item in neighbors} == {final_attempt: 3, fresh: 1}
    after = {row.id: row for row in _raw_rows(store, SqlBetaFactoryQueue, recoverable_project)}
    assert after[deferred].payload == before[deferred].payload
    assert after[deferred].attempts == before[deferred].attempts + 1
    assert after[deferred].lease_until > clock.now
    assert after[deferred].due_at == after[deferred].lease_until
    assert _docs(db_uri, recoverable_project, DEAD_LETTER_KIND_CODE) == {}
    assert [record.getMessage() for record in caplog.records] == [
        f"Deferred dead letter for beta work item {deferred} of queue jobs (OperationalError)"
    ]
    assert all(record.exc_info is None for record in caplog.records)
    assert all(store.ack(item) for item in neighbors)
    clock.now += 61
    assert store.claim("jobs") == []
    assert _raw_rows(store, SqlBetaFactoryQueue, recoverable_project) == []
    recovered = _docs(db_uri, recoverable_project, DEAD_LETTER_KIND_CODE)
    assert recovered[f"901:{deferred}".encode()][0]["item"] == {
        "v": 1,
        "secret": "private payload",
    }
    # An unreadable dead-letter counter must not discard a healthy leased neighbor.
    exhausted = store.enqueue("jobs", project, {"v": 1, "n": 3})
    for _ in range(3):
        [last_attempt] = store.claim("jobs")
        clock.now += 61
    docs = SqlBetaFactoryDoc
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            sa.update(docs)
            .where(
                docs.workspace_id == 0,
                docs.project_id == project,
                docs.kind == COUNTER_KIND_CODE,
                docs.doc_key == counter_key,
            )
            .values(payload=sa.literal(b"unreadable counter", type_=sa.LargeBinary))
        )
    original = _raw_rows(store, docs, project)
    healthy_project = uuid.uuid4().hex
    healthy = store.enqueue("jobs", healthy_project, {"v": 1, "n": 4})
    [claimed] = store.claim("jobs")
    assert claimed.id == healthy and claimed.attempts == 1
    assert store.ack(claimed)
    assert store.ack(last_attempt) is False
    assert exhausted is not None
    assert _raw_rows(store, docs, project) == original
    assert store.claim("jobs") == []
    # Explicit retries use the same fallback and cannot remove a newer generation.
    store.enqueue("jobs", project, {"v": 1, "n": 5})
    for _ in range(3):
        [claimed] = store.claim("jobs")
        clock.now += 61
    store.retry(replace(claimed, attempts=claimed.attempts + 1))
    assert _raw_rows(store, SqlBetaFactoryQueue, project)
    store.retry(claimed)
    assert _raw_rows(store, SqlBetaFactoryQueue, project) == []
    assert _raw_rows(store, docs, project) == original


def test_claims_drop_items_of_gated_off_projects(
    store: SqlAlchemyBetaFactoryStore, project: str, closed: set[str], clock: FakeClock
) -> None:
    other = uuid.uuid4().hex
    kept = store.enqueue("jobs", project, {"v": 1})
    store.enqueue("jobs", other, {"v": 1})
    closed.add(other)
    with recorded_statements(engines=[store._engine]) as statements:
        assert store.enqueue("jobs", other, {"v": 1}) is None
    assert statements == []
    assert [item.id for item in store.claim("jobs")] == [kept]
    closed.clear()
    clock.now += 61
    [claimed] = store.claim("jobs")
    assert claimed.project_id == project
    for attempt in (2, 3):
        assert claimed.attempts == attempt
        queued = _raw_rows(store, SqlBetaFactoryQueue, project)
        closed.add(project)
        with recorded_statements(engines=[store._engine]) as statements:
            store.retry(claimed)
        assert statements == []
        assert _raw_rows(store, SqlBetaFactoryQueue, project) == queued
        assert _raw_rows(store, SqlBetaFactoryDoc, project) == []
        closed.clear()
        if attempt == 2:
            clock.now += 61
            [claimed] = store.claim("jobs")


def test_claim_skips_a_corrupt_frame_without_losing_healthy_work(
    store: SqlAlchemyBetaFactoryStore, project: str, db_uri: str
) -> None:
    corrupt = store.enqueue("jobs", project, {"v": 1})
    healthy = store.enqueue("jobs", project, {"v": 1, "message": "Ready"})
    queue = SqlBetaFactoryQueue
    key = (
        queue.workspace_id == 0,
        queue.queue == beta_store.QUEUES["jobs"].code,
        queue.id == corrupt,
    )
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            sa.update(queue)
            .where(*key)
            .values(
                payload=sa.literal(
                    bytes([1, 0, 0, 1]) + b"invalid compressed frame", type_=sa.LargeBinary
                )
            )
        )
    [claimed] = store.claim("jobs")
    assert claimed.id == healthy and claimed.payload["message"] == "Ready"
    with get_or_create_engine(db_uri).connect() as connection:
        assert connection.execute(sa.select(queue.id).where(*key)).first() is None
    assert store.ack(claimed)
    later = store.enqueue("jobs", project, {"v": 1})
    assert [item.id for item in store.claim("jobs")] == [later]


@pytest.mark.parametrize("readable_count", [0, 1])
def test_claims_keep_items_while_the_cipher_is_unavailable(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    readable_count: int,
) -> None:
    cipher = _XorCipher()
    monkeypatch.setattr(envelope, "_cipher", cipher)
    queued = []
    for n in range(3):
        queued.append(store.enqueue("jobs", project, {"v": 1, "n": n, "secret": "private"}))
        clock.now += 1
    before = {row.id: row for row in _raw_rows(store, SqlBetaFactoryQueue, project)}
    decrypt = cipher.decrypt
    calls = 0

    def unavailable(metadata: dict[str, str], ciphertext: bytes) -> bytes:
        nonlocal calls
        calls += 1
        if calls > readable_count:
            raise EnvelopeCipherUnavailableError("private payload and key-service details")
        return decrypt(metadata, ciphertext)

    with monkeypatch.context() as patch:
        patch.setattr(cipher, "decrypt", unavailable)
        claimed = store.claim("jobs")
    assert [item.id for item in claimed] == queued[:readable_count]
    assert calls == readable_count + 1
    after = {row.id: row for row in _raw_rows(store, SqlBetaFactoryQueue, project)}
    assert after.keys() == before.keys()
    for item_id in queued[readable_count:]:
        assert after[item_id] == before[item_id]
    assert [record.getMessage() for record in caplog.records] == [
        "Left a beta row in place while the cipher is unavailable "
        f"in workspace 0, project {project}: "
        f"jobs queue item {queued[readable_count]} (EnvelopeCipherUnavailableError)"
    ]
    assert all(record.exc_info is None for record in caplog.records)

    recovered = store.claim("jobs")
    assert [item.id for item in recovered] == queued[readable_count:]
    assert [item.attempts for item in recovered] == [1] * len(recovered)
    assert [item.payload["n"] for item in recovered] == list(range(readable_count, 3))
    assert all(store.ack(item) for item in claimed + recovered)
    assert _raw_rows(store, SqlBetaFactoryQueue, project) == []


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
    assert store.acquire_lease("sweep", "worker", 60, state={}) is None
    assert run_sweep(store, holder="worker", sleep=_no_sleep) == 0
    store.release_lease("sweep", "worker")
    with get_or_create_engine(db_uri).connect() as connection:
        row = connection.execute(
            sa.select(table.payload, table.lease_until).where(*beta_store._lease_pk("sweep"))
        ).one()
    assert row.payload == invalid_lease
    assert row.lease_until == clock.now - 1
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
    for registry in ("DOC_KINDS", "EVENT_STREAMS", "QUEUES"):
        monkeypatch.setattr(beta_store, registry, {})
    monkeypatch.setattr(beta_store, "DELETE_BATCH", 2)
    retention = beta_store.WORKER_LEASE_RETENTION_SECONDS
    assert store.acquire_lease("live", "current", retention + 120) == {}
    clock.now += retention + 61
    pauses: list[float] = []
    assert run_purge(store, holder="cleanup", sleep=pauses.append) == 3
    assert pauses == [Pacing().pause_seconds]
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


@pytest.mark.parametrize("counter_key", [(902).to_bytes(2, "big"), b"total"])
def test_the_purge_deletes_in_bounded_batches_and_keeps_counters_exact(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    closed: set[str],
    clock: FakeClock,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    counter_key: bytes,
) -> None:
    monkeypatch.setattr(beta_store, "DELETE_BATCH", 2)
    for key in ("a", "b", "c"):
        store.put_doc(project, "seen", key, {"v": 1})
    store.put_doc(project, "note", "kept", {"v": 1})
    store.append_events(project, "usage", [{"v": 1}] * 3)
    day = day_of(clock.now)
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            sa.insert(SqlBetaFactoryEvent),
            {
                "project_id": project,
                "stream": 32000,
                "id": uuid.uuid4().hex,
                "day": day - beta_store.UNKNOWN_STREAM_TTL_DAYS - 1,
                "payload": {"v": 1},
                "created_at": 1,
            },
        )
    clock.now += 31 * 86_400
    store.put_doc(project, "seen", "fresh", {"v": 1})
    closed.add(project)
    documents = store.purge_steps()[0]
    assert [documents(), documents(), documents()] == [2, 1, 0]
    pauses: list[float] = []
    assert run_purge(store, holder="worker", sleep=pauses.append) == 4
    assert pauses == [Pacing().pause_seconds]
    closed.clear()
    assert [doc.key for doc in store.list_docs(project, "seen").items] == ["fresh"]
    assert store.get_doc(project, "note", "kept") is not None
    assert store.read_events(project, "usage", first_day=day, last_day=day).items == []
    with get_or_create_engine(db_uri).connect() as connection:
        assert (
            connection.execute(
                sa.select(SqlBetaFactoryEvent.id).where(SqlBetaFactoryEvent.stream == 32000)
            ).first()
            is None
        )
    counters = _docs(db_uri, project, COUNTER_KIND_CODE)
    assert {key: payload["n"] for key, (payload, _) in counters.items()} == {
        (901).to_bytes(2, "big"): 1,
        (902).to_bytes(2, "big"): 1,
        b"total": 2,
    }
    damaged, healthy = "1" * 32, "2" * 32
    for owner in (damaged, healthy):
        for key in ("a", "b", "c"):
            store.put_doc(owner, "seen", key, {"v": 1})
        store.append_events(owner, "usage", [{"v": 1}] * 3)
    docs = SqlBetaFactoryDoc
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            sa.update(docs)
            .where(
                docs.workspace_id == 0,
                docs.project_id == damaged,
                docs.kind == COUNTER_KIND_CODE,
                docs.doc_key == counter_key,
            )
            .values(payload=sa.literal(b"unreadable counter", type_=sa.LargeBinary))
        )
    original = _raw_rows(store, docs, damaged)
    with pytest.raises(beta_store.BetaCounterUnreadableError):
        store.put_doc(damaged, "seen", "blocked", {"v": 1})
    assert _raw_rows(store, docs, damaged) == original
    clock.now += 31 * 86_400
    # Each run has time for one document page. Saved cursors must pass the damaged owner.
    deleted = 0
    for _ in range(12 + len(beta_store.EVENT_STREAMS)):
        ticks = itertools.count(0, 1)
        deleted += run_purge(
            store,
            holder="worker",
            pacing=Pacing(budget_seconds=4),
            monotonic=partial(next, ticks),
            sleep=_no_sleep,
        )
    assert deleted == 10
    assert _raw_rows(store, docs, damaged) == original
    assert _docs(db_uri, healthy, 902) == {}
    assert all(
        payload["n"] == 0 for payload, _ in _docs(db_uri, healthy, COUNTER_KIND_CODE).values()
    )
    assert _raw_rows(store, SqlBetaFactoryEvent, damaged) == []
    assert _raw_rows(store, SqlBetaFactoryEvent, healthy) == []

    # Retained user documents precede their counters in the expiry index.
    scopes = []
    for index in range(4):
        scope = store.ensure_user_scope(f"retained-{index}@example.com")
        assert scope is not None
        scopes.append(scope)
        store.put_doc(scope, "user_note", "retained", {"v": 1})
    clock.now += 86_400
    for scope in scopes:
        store.put_doc(scope, "user_note", "removed", {"v": 1})
        assert store.delete_doc(scope, "user_note", "removed")
    counter_expiry = day_of(clock.now) + 30
    with store._engine.begin() as connection:
        connection.execute(
            sa.update(docs)
            .where(
                docs.workspace_id == 0,
                docs.project_id.in_(scopes),
                docs.kind == COUNTER_KIND_CODE,
                docs.doc_key
                == (b"total" if counter_key == b"total" else (903).to_bytes(2, "big")),
            )
            .values(payload=sa.literal(b"unreadable counter", type_=sa.LargeBinary))
        )
    before = [_raw_rows(store, docs, scope) for scope in scopes]
    clock.now += 31 * 86_400
    state: dict[str, Any] = {}
    documents = store.purge_steps(state)[0]
    counter_pages = 0
    for _ in range(20):
        previous = state.get("documents_after")
        with recorded_statements(engines=[store._engine]) as statements:
            count = documents()
        if previous is not None and previous[0] == counter_expiry:
            assert count == 0
            selects = [sql for sql in statements if sql.startswith("SELECT")]
            assert 1 <= len(selects) <= 1 + beta_store.DELETE_BATCH
            assert all("LIMIT" in sql for sql in selects)
            assert "EXISTS" not in selects[0]
            if not state["documents_complete"]:
                assert state["documents_after"] > previous
                counter_pages += 1
        if state["documents_complete"]:
            break
    assert state["documents_complete"] and counter_pages >= 3
    assert [_raw_rows(store, docs, scope) for scope in scopes] == before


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
            store, holder="worker", pacing=pacing, monotonic=partial(next, ticks), sleep=_no_sleep
        )
        assert ran == 2
    assert run_purge(store, holder="worker", sleep=_no_sleep) == 2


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
    store.put_doc(WORKSPACE_SCOPE, "ws_note", "k", {"v": 1})
    store.put_doc(store.ensure_user_scope("alice@example.com"), "user_note", "k", {"v": 1})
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
    assert store.get_doc(store.get_user_scope("alice@example.com"), "user_note", "k") is not None
    # The saved cursor survived the interrupted run; completion removes its lease.
    with get_or_create_engine(db_uri).connect() as connection:
        assert (
            connection.execute(
                sa.select(SqlBetaFactoryQueue.id).where(*beta_store._lease_pk("sweep"))
            ).first()
            is None
        )
    assert store.acquire_lease("sweep", "worker", 1) == {}

    store.release_lease("sweep", "worker", completed=True)
    monkeypatch.setattr(store, "deleted_projects", page)
    monkeypatch.setattr(beta_store, "DELETE_BATCH", 2)
    queue = SqlBetaFactoryQueue
    queue_only = "6" * 32
    kept_ids, removed_ids = [], []
    # The first pages contain only reserved/live rows. A deleted project's rows
    # may be delayed, leased or unreadable; cleanup needs only their ownership.
    for index, owner in enumerate((WORKSPACE_SCOPE, alive, alive, queue_only, queue_only), 1):
        item_id = store.enqueue("jobs", owner, {"v": 1}, delay_seconds=86_400)
        stable_id = f"{index:032x}"
        with store._engine.begin() as connection:
            values: dict[str, Any] = {"id": stable_id, "lease_until": int(clock.now) + 100}
            if owner == queue_only:
                values["payload"] = sa.type_coerce(b"unreadable queue payload", sa.LargeBinary)
            connection.execute(sa.update(queue).where(queue.id == item_id).values(**values))
        (removed_ids if owner == queue_only else kept_ids).append(stable_id)
    with workspace_scope(3):
        # A project existing in another workspace does not keep this row alive.
        removed_ids.append(store.enqueue("jobs", alive, {"v": 1}))
    store.acquire_lease("reserved", "holder", 100)
    reserved_before = _raw_rows(store, queue, WORKSPACE_SCOPE)
    sweep_queue = store.sweep_queue
    queue_pages, project_reads = [], []

    def timed_queue(state: dict[str, Any]) -> int:
        with recorded_statements(engines=[store._engine]) as statements:
            deleted = sweep_queue(state)
        queue_selects = [
            sql for sql in statements if sql.startswith("SELECT") and "beta_factory_queue" in sql
        ]
        project_selects = [
            sql for sql in statements if sql.startswith("SELECT") and "projects" in sql
        ]
        assert len(queue_selects) == 1 and "LIMIT" in queue_selects[0]
        assert "payload" not in queue_selects[0]
        assert len(project_selects) <= 2
        project_reads.append(len(project_selects))
        queue_pages.append((deleted, dict(state)))
        elapsed[0] += 0.6
        return deleted

    monkeypatch.setattr(store, "sweep_queue", timed_queue)
    for _ in range(5):
        run_sweep(
            store,
            holder="worker",
            pacing=Pacing(budget_seconds=1),
            monotonic=lambda: elapsed[0],
            sleep=_no_sleep,
        )
        if queue_pages[-1][1]["queue_complete"]:
            break
        with workspace_scope(0):
            saved = store.acquire_lease("sweep", "inspect", 1)
            assert saved is not None and saved["queue_after"] == queue_pages[-1][1]["queue_after"]
            store.release_lease("sweep", "inspect")
    assert queue_pages[-1][1]["queue_complete"]
    assert queue_pages[0][0] == queue_pages[1][0] == 0
    assert project_reads[:3] == [0, 1, 1]
    assert sum(deleted for deleted, _ in queue_pages) == len(removed_ids)
    assert _raw_rows(store, queue, queue_only) == []
    assert _raw_rows(store, queue, WORKSPACE_SCOPE) == reserved_before
    with store._engine.connect() as connection:
        assert set(
            connection.execute(sa.select(queue.id).where(queue.queue == 901)).scalars()
        ) == set(kept_ids)
    # A completed walk wraps and reaches a new orphan before the former cursor.
    store.enqueue("jobs", queue_only, {"v": 1})
    assert run_sweep(store, holder="worker", sleep=_no_sleep) == 1
