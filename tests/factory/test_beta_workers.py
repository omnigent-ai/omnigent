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

from omnigent.db.beta_factory_models import (
    SqlBetaFactoryDoc,
    SqlBetaFactoryEvent,
    SqlBetaFactoryQueue,
)
from omnigent.db.db_models import SqlProject, workspace_scope
from omnigent.db.utils import get_or_create_engine
from omnigent.factory.beta import kinds
from omnigent.factory.beta import store as beta_store
from omnigent.factory.beta.kinds import COUNTER_KIND_CODE, DEAD_LETTER_KIND_CODE, EventStream
from omnigent.factory.beta.store import (
    USER_SCOPE,
    WORKSPACE_SCOPE,
    SqlAlchemyBetaFactoryStore,
    day_of,
)
from omnigent.factory.beta.workers import Pacing, run_purge, run_sweep
from tests.factory.conftest import FakeClock
from tests.factory.test_beta_store import _statements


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
    stale = claimed[1]
    store.retry(stale)
    assert store.ack(stale) is False
    with monkeypatch.context() as patch:
        patch.setitem(kinds.QUEUES, "jobs", replace(kinds.QUEUES["jobs"], max_attempts=1))
        store.retry(stale)
    assert store.claim("jobs") == []
    clock.now += 11
    assert store.claim("jobs") == []
    clock.now += 50
    [latest] = store.claim("jobs")
    assert (latest.id, latest.attempts) == (second, 3)
    store.retry(stale)
    assert store.ack(stale) is False
    assert store.ack(latest) is True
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


def test_failed_items_back_off_then_become_dead_letters(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    db_uri: str,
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

    monkeypatch.setattr(beta_store, "_DEAD_LETTERS", replace(beta_store._DEAD_LETTERS, cap=2))
    capped = store.enqueue("jobs", project, {"v": 1})
    for _ in range(3):
        [item] = store.claim("jobs")
        clock.now += 61
    store.retry(item)
    assert store.claim("jobs") == []
    assert f"901:{capped}".encode() not in _docs(db_uri, project, DEAD_LETTER_KIND_CODE)
    assert capped in caplog.text and "BetaCapError" in caplog.text


def test_claims_delete_unreadable_items_and_return_healthy_neighbors(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    db_uri: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    damaged = store.enqueue("jobs", project, {"v": 1})
    healthy = store.enqueue("jobs", project, {"v": 1, "ok": True})
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            sa.update(SqlBetaFactoryQueue)
            .where(SqlBetaFactoryQueue.id == damaged)
            .values(payload=sa.type_coerce(b"private damaged payload", sa.LargeBinary))
        )
    [item] = store.claim("jobs")
    assert item.id == healthy and item.payload == {"v": 1, "ok": True}
    with get_or_create_engine(db_uri).connect() as connection:
        assert (
            connection.execute(
                sa.select(SqlBetaFactoryQueue.id).where(SqlBetaFactoryQueue.id == damaged)
            ).first()
            is None
        )
    assert damaged in caplog.text and "ValueError" in caplog.text
    assert "private damaged payload" not in caplog.text


def test_claims_drop_items_of_gated_off_projects(
    store: SqlAlchemyBetaFactoryStore, project: str, closed: set[str], clock: FakeClock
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
    assert [item.project_id for item in store.claim("jobs")] == [project]


def test_worker_leases_are_exclusive_and_keep_their_state(
    store: SqlAlchemyBetaFactoryStore, clock: FakeClock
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


def test_the_purge_deletes_in_bounded_batches_and_keeps_counters_exact(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    closed: set[str],
    clock: FakeClock,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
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
    assert [documents(), documents(), documents()] == [2, 1, 0]
    pauses: list[float] = []
    assert run_purge(store, holder="worker", sleep=pauses.append) == 3
    assert pauses == [Pacing().pause_seconds]
    closed.clear()
    assert [doc.key for doc in store.list_docs(project, "seen").items] == ["fresh"]
    assert store.get_doc(project, "note", "kept") is not None
    assert store.read_events(project, "usage", first_day=day, last_day=day).items == []
    counters = _docs(db_uri, project, COUNTER_KIND_CODE)
    assert {key: payload["n"] for key, (payload, _) in counters.items()} == {
        (901).to_bytes(2, "big"): 1,
        (902).to_bytes(2, "big"): 1,
        b"total": 2,
    }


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


def _event_counts(db_uri: str, project: str) -> dict[int, int]:
    """A project's stored events per stream code."""
    events = SqlBetaFactoryEvent
    with get_or_create_engine(db_uri).connect() as connection:
        rows = connection.execute(
            sa.select(events.stream, sa.func.count())
            .where(events.workspace_id == 0, events.project_id == project)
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
    """Each registered stream's events go at its own TTL, one stream per step; events of
    a stream that is no longer registered are left for their project's deletion."""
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
    steps = dict(zip(kinds.EVENT_STREAMS, store.purge_steps()[1:], strict=True))

    # Past usage's 30 days but within audit's 90: only usage goes, two at a time.
    assert [steps["audit"](), *(steps["usage"]() for _ in range(3))] == [0, 2, 1, 0]
    assert _event_counts(db_uri, project) == {901: 1, 902: 3, 903: 1}
    clock.now += 60 * 86_400
    assert run_purge(store, holder="worker", sleep=_no_sleep) == 4
    assert _event_counts(db_uri, project) == {903: 1}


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
    store.put_doc(WORKSPACE_SCOPE, "note", "k", {"v": 1})
    store.put_doc(USER_SCOPE, "note", "user-hash:k", {"v": 1})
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
    assert store.get_doc(WORKSPACE_SCOPE, "note", "k") is not None
    assert store.get_doc(USER_SCOPE, "note", "user-hash:k") is not None
    assert store.acquire_lease("sweep", "worker", 1) == {"cursor": None}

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
