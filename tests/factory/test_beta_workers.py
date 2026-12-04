"""The beta queue, worker leases, the expiry purge and the deleted-project sweep."""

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

from omnigent.db import envelope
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
    DEAD_LETTER_KIND_CODE,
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
from tests.db.test_envelope import _XorCipher
from tests.factory._beta_helpers import FakeClock, _docs, _statements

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
            beta_store.QUEUES,
            "jobs",
            replace(beta_store.QUEUES["jobs"], max_attempts=1),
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


def test_postgres_claim_skips_rows_before_the_first_claimer_commits(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if store._engine.dialect.name != "postgresql":
        pytest.skip("PostgreSQL row locking")
    queued = {store.enqueue("jobs", project, {"v": 1}) for _ in range(2)}
    locked, release = threading.Event(), threading.Event()
    first_store = SqlAlchemyBetaFactoryStore(db_uri, clock=clock, gate=lambda _: True)
    write = first_store._write

    def hold_claim(operation: str, callback: Any) -> Any:
        def hold(session: Any) -> Any:
            result = callback(session)
            locked.set()
            assert release.wait(timeout=10), "first claim was never released"
            return result

        return write(operation, hold)

    def claim(source: SqlAlchemyBetaFactoryStore) -> Any:
        with workspace_scope(0):
            return source.claim("jobs", limit=1)

    monkeypatch.setattr(first_store, "_write", hold_claim)
    try:
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(claim, first_store)
            try:
                assert locked.wait(timeout=10), "first claim did not acquire its row"
                # This must finish while the first transaction still owns its lock.
                second = pool.submit(claim, store).result(timeout=5)
                assert len(second) == 1
            finally:
                release.set()
            first_items = first.result(timeout=10)
        assert len(first_items) == 1
        assert first_items[0].id != second[0].id
        assert {first_items[0].id, second[0].id} == queued
    finally:
        first_store.close()


@pytest.mark.parametrize("counter_key", [DEAD_LETTER_KIND_CODE.to_bytes(2, "big"), b"total"])
def test_failed_items_back_off_then_become_dead_letters(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    counter_key: bytes,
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

    monkeypatch.setattr(beta_store, "_DEAD_LETTERS", replace(beta_store._DEAD_LETTERS, cap=2))
    capped = store.enqueue("jobs", project, {"v": 1})
    for _ in range(3):
        [item] = store.claim("jobs")
        clock.now += 61
    store.retry(item)
    assert store.claim("jobs") == []
    assert f"901:{capped}".encode() not in _docs(db_uri, project, DEAD_LETTER_KIND_CODE)
    assert capped in caplog.text and "BetaCapError" in caplog.text

    monkeypatch.setattr(beta_store, "_DEAD_LETTERS", replace(beta_store._DEAD_LETTERS, cap=1000))
    stuck = store.enqueue("jobs", project, {"v": 1, "private": "queue payload"})
    for _ in range(3):
        [last_claim] = store.claim("jobs")
        clock.now += 61
    docs, queue = SqlBetaFactoryDoc, SqlBetaFactoryQueue
    counter_scope = (docs.project_id == project, docs.kind == COUNTER_KIND_CODE)
    raw = sa.type_coerce(docs.payload, sa.LargeBinary)
    with store._engine.begin() as connection:
        connection.execute(
            sa.update(docs)
            .where(*counter_scope, docs.doc_key == counter_key)
            .values(payload=sa.type_coerce(b"private damaged counter", sa.LargeBinary))
        )
        counters = dict(
            connection.execute(sa.select(docs.doc_key, raw).where(*counter_scope)).all()
        )
    for _ in range(3):
        healthy = store.enqueue("jobs", uuid.uuid4().hex, {"v": 1})
        [claimed] = store.claim("jobs")
        assert claimed.id == healthy and claimed.attempts == 1
        assert store.ack(claimed)
        with store._engine.connect() as connection:
            assert connection.execute(sa.select(queue.id).where(queue.id == stuck)).first() is None
            assert (
                dict(connection.execute(sa.select(docs.doc_key, raw).where(*counter_scope)).all())
                == counters
            )
        assert f"901:{stuck}".encode() not in _docs(db_uri, project, DEAD_LETTER_KIND_CODE)
        assert store.claim("jobs") == []
        clock.now += 61
    store.retry(last_claim)
    assert "EnvelopeDecodeError" in caplog.text and project in caplog.text
    assert stuck in caplog.text and "BetaUnreadableCounterError" in caplog.text
    assert "private damaged counter" not in caplog.text and "queue payload" not in caplog.text


@pytest.mark.parametrize("failure", ["kind-counter", "total-counter", "write"])
@pytest.mark.parametrize("via_claim", [False, True], ids=["retry", "expired-claim"])
def test_dead_letters_remain_retryable_while_the_cipher_is_unavailable(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: str,
    via_claim: bool,
) -> None:
    monkeypatch.setitem(
        beta_store.QUEUES, "jobs", replace(beta_store.QUEUES["jobs"], max_attempts=1)
    )
    store.enqueue("jobs", project, {"v": 1})
    [seed] = store.claim("jobs")
    store.retry(seed)
    cipher = _XorCipher()
    if failure != "write":
        docs = SqlBetaFactoryDoc
        key = DEAD_LETTER_KIND_CODE.to_bytes(2, "big") if failure == "kind-counter" else b"total"
        with monkeypatch.context() as patch:
            patch.setitem(envelope._ciphers, "factory", cipher)
            with store._engine.begin() as connection:
                connection.execute(
                    sa.update(docs)
                    .where(
                        docs.workspace_id == 0,
                        docs.project_id == project,
                        docs.kind == COUNTER_KIND_CODE,
                        docs.doc_key == key,
                    )
                    .values(payload={"v": 1, "n": 1})
                )
    queued = store.enqueue("jobs", project, {"v": 1, "secret": "private queue payload"})
    [item] = store.claim("jobs")
    assert item.id == queued and item.attempts == 1
    before = _raw_rows(store, SqlBetaFactoryQueue, project)
    counters = _raw_rows(store, SqlBetaFactoryDoc, project)
    healthy = store.enqueue("jobs", uuid.uuid4().hex, {"v": 1}) if via_claim else None

    def unavailable(_plaintext: bytes) -> Any:
        raise EnvelopeCipherUnavailableError("private cipher details")

    with monkeypatch.context() as patch:
        patch.setitem(envelope._ciphers, "factory", cipher if failure == "write" else None)
        if failure == "write":
            patch.setattr(cipher, "encrypt", unavailable)
        if via_claim:
            clock.now += 61
            [claimed] = store.claim("jobs")
            assert claimed.id == healthy and claimed.attempts == 1
            assert store.ack(claimed)
            [retained] = _raw_rows(store, SqlBetaFactoryQueue, project)
            assert retained.attempts == item.attempts
            assert retained.lease_until == retained.due_at == clock.now + 60
        else:
            store.retry(item)
            assert _raw_rows(store, SqlBetaFactoryQueue, project) == before
        retained_rows = _raw_rows(store, SqlBetaFactoryQueue, project)
        store.retry(item)
        assert _raw_rows(store, SqlBetaFactoryQueue, project) == retained_rows
        assert _raw_rows(store, SqlBetaFactoryDoc, project) == counters
    assert "Left a beta row in place" in caplog.text
    assert "Dropped beta work item" not in caplog.text
    assert (
        "private queue payload" not in caplog.text and "private cipher details" not in caplog.text
    )

    monkeypatch.setitem(envelope._ciphers, "factory", cipher if failure != "write" else None)
    store.retry(item)
    assert _raw_rows(store, SqlBetaFactoryQueue, project) == []
    letters = _docs(db_uri, project, DEAD_LETTER_KIND_CODE)
    assert letters[f"901:{queued}".encode()][0]["attempts"] == item.attempts
    assert len(letters) == 2
    counts = _docs(db_uri, project, COUNTER_KIND_CODE)
    assert counts[DEAD_LETTER_KIND_CODE.to_bytes(2, "big")][0]["n"] == 2
    assert counts[b"total"][0]["n"] == 2


@pytest.mark.parametrize(
    ("failure", "error_type"),
    [
        ("unreadable", None),
        ("drop_work", sa.exc.OperationalError),
        ("dead_letter_work", sa.exc.OperationalError),
        ("drop_work", sa.exc.TimeoutError),
        ("dead_letter_work", sa.exc.TimeoutError),
    ],
)
def test_claims_delete_unreadable_items_and_return_healthy_neighbors(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    db_uri: str,
    caplog: pytest.LogCaptureFixture,
    closed: set[str],
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    error_type: type[sa.exc.SQLAlchemyError] | None,
) -> None:
    damaged_project = uuid.uuid4().hex
    damaged = store.enqueue("jobs", damaged_project, {"v": 1, "secret": "private payload"})
    healthy = store.enqueue("jobs", project, {"v": 1, "ok": True})
    if failure == "unreadable":
        with get_or_create_engine(db_uri).begin() as connection:
            connection.execute(
                sa.update(SqlBetaFactoryQueue)
                .where(SqlBetaFactoryQueue.id == damaged)
                .values(payload=sa.type_coerce(b"private damaged payload", sa.LargeBinary))
            )
    elif failure == "drop_work":
        closed.add(damaged_project)
    else:
        with get_or_create_engine(db_uri).begin() as connection:
            connection.execute(
                sa.update(SqlBetaFactoryQueue)
                .where(SqlBetaFactoryQueue.id == damaged)
                .values(attempts=3)
            )
    write = store._write

    def fail_cleanup(operation: str, callback: Any) -> Any:
        if operation != failure:
            return write(operation, callback)
        if error_type is sa.exc.TimeoutError:
            raise sa.exc.TimeoutError("private checkout details")

        def failed_transaction(session: Any) -> Any:
            callback(session)
            raise sa.exc.OperationalError("private statement", {}, RuntimeError("private payload"))

        return write(operation, failed_transaction)

    with monkeypatch.context() as patch:
        patch.setattr(store, "_write", fail_cleanup)
        [item] = store.claim("jobs")
    assert item.id == healthy and item.payload == {"v": 1, "ok": True}
    assert item.attempts == 1
    with get_or_create_engine(db_uri).connect() as connection:
        pending = connection.execute(
            sa.select(
                SqlBetaFactoryQueue.attempts,
                SqlBetaFactoryQueue.lease_until,
                SqlBetaFactoryQueue.due_at,
            ).where(SqlBetaFactoryQueue.id == damaged)
        ).first()
    assert damaged in caplog.text
    assert "private" not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)
    if failure == "unreadable":
        assert pending is None and "EnvelopeDecodeError" in caplog.text
        return
    assert pending is not None
    assert pending.attempts == (3 if failure == "dead_letter_work" else 1)
    assert pending.lease_until == pending.due_at == clock.now + 60
    assert error_type is not None and error_type.__name__ in caplog.text
    assert _docs(db_uri, damaged_project, DEAD_LETTER_KIND_CODE) == {}
    assert store.ack(item)
    clock.now += 61
    assert store.claim("jobs") == []
    with get_or_create_engine(db_uri).connect() as connection:
        assert (
            connection.execute(
                sa.select(SqlBetaFactoryQueue.id).where(SqlBetaFactoryQueue.id == damaged)
            ).first()
            is None
        )
    letters = _docs(db_uri, damaged_project, DEAD_LETTER_KIND_CODE)
    if failure == "dead_letter_work":
        assert letters[f"901:{damaged}".encode()][0]["item"]["secret"] == "private payload"
    else:
        assert letters == {}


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
    monkeypatch.setitem(envelope._ciphers, "factory", cipher)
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


@pytest.mark.parametrize("readable_count", [1, 2])
def test_dead_letters_retry_after_a_counter_cipher_outage(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    readable_count: int,
) -> None:
    cipher = _XorCipher()
    monkeypatch.setitem(envelope._ciphers, "factory", cipher)
    # Seed both counters so dead-letter creation must decrypt them.
    seeded = store.enqueue("jobs", project, {"v": 1})
    for _ in range(3):
        [item] = store.claim("jobs")
        clock.now += 61
    store.retry(item)
    before = _raw_rows(store, SqlBetaFactoryDoc, project)
    queued = store.enqueue("jobs", project, {"v": 1, "secret": "private"})
    for _ in range(3):
        [item] = store.claim("jobs")
        clock.now += 61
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
        assert store.claim("jobs") == []
    [remaining] = _raw_rows(store, SqlBetaFactoryQueue, project)
    assert remaining.id == queued and remaining.attempts == 3
    assert remaining.lease_until == remaining.due_at == clock.now + 60
    assert _raw_rows(store, SqlBetaFactoryDoc, project) == before
    assert store.claim("jobs") == []
    assert _raw_rows(store, SqlBetaFactoryQueue, project) == [remaining]
    assert "private" not in caplog.text
    clock.now += 61
    assert store.claim("jobs") == []
    assert _raw_rows(store, SqlBetaFactoryQueue, project) == []
    letters = _docs(db_uri, project, DEAD_LETTER_KIND_CODE)
    assert set(letters) == {f"901:{seeded}".encode(), f"901:{queued}".encode()}
    assert letters[f"901:{queued}".encode()][0] == {
        "v": 1,
        "queue": "jobs",
        "attempts": 3,
        "item": {"v": 1, "secret": "private"},
    }


@pytest.mark.parametrize("attempt", [1, 3], ids=["retry", "dead-letter"])
def test_claims_drop_items_of_gated_off_projects(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    closed: set[str],
    clock: FakeClock,
    db_uri: str,
    attempt: int,
) -> None:
    other = uuid.uuid4().hex
    kept = store.enqueue("jobs", project, {"v": 1})
    store.enqueue("jobs", other, {"v": 1})
    closed.add(other)
    with _statements([store._engine]) as statements:
        assert store.enqueue("jobs", other, {"v": 1}) is None
    assert statements == []
    assert [item.id for item in store.claim("jobs")] == [kept]
    closed.clear()
    clock.now += 61
    [previous] = store.claim("jobs")
    assert previous.project_id == project
    assert store.ack(previous)
    queued = store.enqueue("jobs", project, {"v": 1})
    for _ in range(attempt):
        [item] = store.claim("jobs")
        clock.now += 61
    assert item.id == queued and item.attempts == attempt
    closed.add(project)
    store.retry(item)
    with store._engine.connect() as connection:
        assert (
            connection.execute(
                sa.select(SqlBetaFactoryQueue.id).where(SqlBetaFactoryQueue.id == queued)
            ).first()
            is None
        )
    assert _docs(db_uri, project, DEAD_LETTER_KIND_CODE) == {}
    closed.clear()
    assert store.claim("jobs") == []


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
                    bytes([1, 0, 0, 1]) + b"invalid compressed frame",
                    type_=sa.LargeBinary,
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
    for registry in ("DOC_KINDS", "EVENT_STREAMS", "QUEUES"):
        monkeypatch.setattr(beta_store, registry, {})
    monkeypatch.setattr(beta_store, "DELETE_BATCH", 2)
    retention = beta_store.WORKER_LEASE_RETENTION_SECONDS
    assert store.acquire_lease("live", "current", retention + 120) == {}
    clock.now += retention + 61
    pauses: list[float] = []
    assert run_purge(store, holder="cleanup", sleep=pauses.append) == 2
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


@pytest.mark.parametrize("queue_stop", ["budget", "slow"])
def test_the_sweep_clears_only_deleted_projects_and_resumes_its_walk(
    store: SqlAlchemyBetaFactoryStore,
    clock: FakeClock,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    queue_stop: str,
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
    reserved_rows = (
        sa.select(
            queue.id,
            queue.due_at,
            queue.lease_until,
            sa.type_coerce(queue.payload, sa.LargeBinary),
        )
        .where(queue.project_id == WORKSPACE_SCOPE, queue.id != beta_store._lease_id("sweep"))
        .order_by(queue.id)
    )
    with store._engine.connect() as connection:
        reserved_before = connection.execute(reserved_rows).all()
    sweep_queue = store.sweep_queue
    queue_pages, project_reads = [], []

    def timed_queue(state: dict[str, Any]) -> beta_store.PurgeBatch:
        with _statements([store._engine]) as statements:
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
        queue_pages.append((deleted.deleted, dict(state)))
        elapsed[0] += 0.6
        return deleted

    monkeypatch.setattr(store, "sweep_queue", timed_queue)
    for _ in range(5):
        run_sweep(
            store,
            holder="worker",
            pacing=Pacing(budget_seconds=1, slow_batch_seconds=0.5 if queue_stop == "slow" else 5),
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
    with store._engine.connect() as connection:
        assert connection.execute(reserved_rows).all() == reserved_before
        assert set(
            connection.execute(sa.select(queue.id).where(queue.queue == 901)).scalars()
        ) == set(kept_ids)
    # A completed walk wraps and reaches a new orphan before the former cursor.
    store.enqueue("jobs", queue_only, {"v": 1})
    assert run_sweep(store, holder="worker", sleep=_no_sleep) == 1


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
    store.enqueue("jobs", project, {"v": 1})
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


@pytest.mark.parametrize("age,delay", [(86_399, 0), (86_400, 0), (86_402, 86_401)])
def test_claims_drop_aged_unavailable_items_only(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    age: int,
    delay: int,
) -> None:
    with monkeypatch.context() as patch:
        patch.setitem(envelope._ciphers, "factory", _XorCipher())
        old = store.enqueue("jobs", project, {"v": 1}, delay_seconds=delay)
    clock.now += age - 1
    good = store.enqueue("jobs", project, {"v": 1, "ok": True})
    clock.now += 1
    with monkeypatch.context() as patch:
        patch.setitem(envelope._ciphers, "factory", _XorCipher())
        young = store.enqueue("jobs", project, {"v": 1})
    before = {row.id: row for row in _raw_rows(store, SqlBetaFactoryQueue, project)}
    claimed = store.claim("jobs")
    remaining = {row.id for row in _raw_rows(store, SqlBetaFactoryQueue, project)}
    if age < 86_400:
        assert claimed == [] and old in remaining
    else:
        assert [item.id for item in claimed] == [good] and old not in remaining
    assert young in remaining
    after = {row.id: row for row in _raw_rows(store, SqlBetaFactoryQueue, project)}
    assert after[young] == before[young]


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
