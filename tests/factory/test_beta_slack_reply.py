"""Shared reply reservations, their hourly limits and terminal posting outcomes."""

from __future__ import annotations

import hashlib
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import Any

import pytest
import sqlalchemy as sa

from omnigent.db import envelope
from omnigent.db.beta_factory_models import SqlBetaFactoryDoc
from omnigent.db.db_models import workspace_scope
from omnigent.factory.beta import kinds
from omnigent.factory.beta.slack_reply import (
    KIND,
    POST_TIMEOUT_SECONDS,
    ReplyReservation,
    record_reply_outcome,
    reserve_reply,
)
from omnigent.factory.beta.store import (
    BetaCapError,
    BetaStoreError,
    SqlAlchemyBetaFactoryStore,
    day_of,
)
from omnigent.factory.beta.workers import run_purge
from omnigent.factory.runtime import FactoryRuntime
from omnigent.stores.project_store.access import DefaultProjectAccessProvider
from tests._helpers.statements import recorded_statements
from tests.db.test_envelope import _BatchCipher
from tests.factory._beta_helpers import FakeClock, _docs
from tests.factory.test_beta_gate import _project as create_project

TEXT = "The task is complete."
DIGEST = hashlib.sha256(TEXT.encode()).hexdigest()
CHANNEL, THREAD, POSTED = "C0123ABC", "1700000000.000100", "1700000001.000100"


def _reserve(
    store: SqlAlchemyBetaFactoryStore, project: str, reply: str = "reply-1", **kwargs: Any
) -> ReplyReservation | None:
    return reserve_reply(
        store,
        project,
        reply,
        kwargs.get("digest", DIGEST),
        kwargs.get("channel", CHANNEL),
        kwargs.get("thread", THREAD),
    )


def test_maximum_length_reply_destination_fits_the_document_key(
    store: SqlAlchemyBetaFactoryStore, project: str
) -> None:
    channel, thread, reply = "C" * 32, "9" * 12 + "." + "9" * 8, "a" * 64
    assert _reserve(store, project, reply, channel=channel, thread=thread) == ReplyReservation(
        "reserved"
    )
    marker = f"h{int(store.now()) // 3600:07d}:{channel}:{thread}:{reply}"
    assert len(marker.encode()) == 128
    assert store.get_doc(project, KIND, marker) is not None


@pytest.mark.parametrize("outcome", ["posted", "failed", "unconfirmed"])
def test_repeats_return_the_outcome_and_never_reserve_again(
    store: SqlAlchemyBetaFactoryStore, project: str, db_uri: str, outcome: Any
) -> None:
    assert _reserve(store, project) == ReplyReservation("reserved")
    assert _reserve(store, project) == ReplyReservation("in_progress")
    assert len(_docs(db_uri, project, kinds.DOC_KINDS[KIND].code)) == 2
    ts = POSTED if outcome == "posted" else None
    assert record_reply_outcome(store, project, "reply-1", outcome, slack_ts=ts)
    assert _reserve(store, project) == ReplyReservation(outcome, slack_ts=ts)
    before = _docs(db_uri, project, kinds.DOC_KINDS[KIND].code)
    assert not record_reply_outcome(store, project, "reply-1", "failed")
    assert _docs(db_uri, project, kinds.DOC_KINDS[KIND].code) == before
    assert not record_reply_outcome(store, project, "missing", "unconfirmed")


@pytest.mark.parametrize(
    "change", [{"digest": "0" * 64}, {"channel": "C0OTHER"}, {"thread": "1700000000.000200"}]
)
def test_an_id_cannot_be_reused_for_different_content_or_destination(
    store: SqlAlchemyBetaFactoryStore, project: str, db_uri: str, change: dict[str, str]
) -> None:
    assert _reserve(store, project) == ReplyReservation("reserved")
    before = _docs(db_uri, project, kinds.DOC_KINDS[KIND].code)
    assert _reserve(store, project, **change) == ReplyReservation("conflict")
    assert _docs(db_uri, project, kinds.DOC_KINDS[KIND].code) == before


@pytest.mark.parametrize("warm", [False, True])
def test_concurrent_repeats_wait_for_the_first_commit(
    store: SqlAlchemyBetaFactoryStore,
    db_uri: str,
    project: str,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    warm: bool,
) -> None:
    if warm:
        assert _reserve(store, project, "seed") == ReplyReservation("reserved")
    other = SqlAlchemyBetaFactoryStore(db_uri, clock=clock, gate=lambda _: True)
    locked, release, attempted = threading.Event(), threading.Event(), threading.Event()
    first_write, second_write = store._write, other._write

    def hold(operation: str, callback: Any) -> Any:
        def inside(session: Any) -> Any:
            result = callback(session)
            locked.set()
            assert release.wait(20), "the first reservation was never released"
            return result

        return first_write(operation, inside)

    def second(operation: str, callback: Any) -> Any:
        attempted.set()
        return second_write(operation, callback)

    def run(source: SqlAlchemyBetaFactoryStore) -> Any:
        with workspace_scope(0):
            return _reserve(source, project)

    monkeypatch.setattr(store, "_write", hold)
    monkeypatch.setattr(other, "_write", second)
    try:
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(run, store)
            try:
                assert locked.wait(20), "first reservation did not reach its commit"
                repeat = pool.submit(run, other)
                assert attempted.wait(20)
                assert not repeat.done()
            finally:
                release.set()
            assert first.result(timeout=30) == ReplyReservation("reserved")
            assert repeat.result(timeout=30) == ReplyReservation("in_progress")
    finally:
        release.set()
        other.close()
    assert len(_docs(db_uri, project, kinds.DOC_KINDS[KIND].code)) == (4 if warm else 2)


@pytest.mark.parametrize("limit", ["project", "thread"])
def test_hourly_limits_count_attempts_but_not_repeats_and_open_next_hour(
    store: SqlAlchemyBetaFactoryStore, project: str, clock: FakeClock, limit: str
) -> None:
    count = 20 if limit == "project" else 10
    for number in range(count):
        thread = f"1700000000.{number:06d}" if limit == "project" else THREAD
        assert _reserve(store, project, f"reply-{number}", thread=thread) == ReplyReservation(
            "reserved"
        )
        clock.now += 1
    # Failed and unconfirmed attempts still occupy their hourly slots.
    assert record_reply_outcome(store, project, "reply-1", "failed")
    assert record_reply_outcome(store, project, "reply-2", "unconfirmed")
    refused_thread = "1700000000.999999" if limit == "project" else THREAD
    assert _reserve(store, project, "too-many", thread=refused_thread) == ReplyReservation(
        "rate_limited", retry_after=3600 - int(clock.now) % 3600
    )
    if limit == "thread":
        assert _reserve(store, project, "other-channel", channel="COTHER", thread=THREAD) == (
            ReplyReservation("reserved")
        )
        assert _reserve(store, project, "same-channel", thread=THREAD) == ReplyReservation(
            "rate_limited", retry_after=3600 - int(clock.now) % 3600
        )
    # A duplicate still returns its outcome when every hourly slot is full.
    first_thread = "1700000000.000000" if limit == "project" else THREAD
    assert _reserve(store, project, "reply-0", thread=first_thread) == ReplyReservation(
        "in_progress"
    )
    clock.now = (int(clock.now) // 3600 + 1) * 3600
    assert _reserve(store, project, "next-hour", thread=refused_thread) == ReplyReservation(
        "reserved"
    )
    assert _reserve(store, uuid.uuid4().hex, thread=refused_thread) == ReplyReservation("reserved")


@pytest.mark.parametrize("limit", ["project", "thread"])
def test_concurrent_new_replies_cannot_exceed_the_hourly_limit(
    store: SqlAlchemyBetaFactoryStore, project: str, db_uri: str, clock: FakeClock, limit: str
) -> None:
    count = 20 if limit == "project" else 10
    for number in range(count - 1):
        thread = f"1700000000.{number:06d}" if limit == "project" else THREAD
        assert _reserve(store, project, f"seed-{number}", thread=thread) == ReplyReservation(
            "reserved"
        )
        clock.now += 1
    barrier = threading.Barrier(2, timeout=20)
    other = SqlAlchemyBetaFactoryStore(db_uri, clock=clock, gate=lambda _: True)

    def run(source: SqlAlchemyBetaFactoryStore, reply: str) -> Any:
        with workspace_scope(0):
            barrier.wait()
            return _reserve(source, project, reply, thread=THREAD)

    try:
        with ThreadPoolExecutor(2) as pool:
            futures = [
                pool.submit(run, source, reply)
                for source, reply in ((store, "race-a"), (other, "race-b"))
            ]
            results = [future.result(timeout=30) for future in futures]
        assert sorted(result.status for result in results) == ["rate_limited", "reserved"]
    finally:
        other.close()
    assert len(_docs(db_uri, project, kinds.DOC_KINDS[KIND].code)) == 2 * count


def test_a_pending_reply_times_out_without_becoming_a_new_reservation(
    store: SqlAlchemyBetaFactoryStore, project: str, clock: FakeClock
) -> None:
    assert _reserve(store, project) == ReplyReservation("reserved")
    clock.now += POST_TIMEOUT_SECONDS - 1
    assert _reserve(store, project) == ReplyReservation("in_progress")
    clock.now += 1
    assert _reserve(store, project) == ReplyReservation("unconfirmed")
    clock.now += 3600
    assert _reserve(store, project) == ReplyReservation("unconfirmed")


def test_limits_read_only_bounded_key_ranges_and_use_the_factory_cipher(
    store: SqlAlchemyBetaFactoryStore, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    default, factory = _BatchCipher("default"), _BatchCipher("factory")
    monkeypatch.setitem(envelope._ciphers, envelope.DEFAULT_ENVELOPE_DOMAIN, default)
    monkeypatch.setitem(envelope._ciphers, envelope.FACTORY_ENVELOPE_DOMAIN, factory)
    # Bootstrap the kind counter, then encrypt only records and markers. Counts must
    # work even when a marker's payload cannot be opened.
    assert _reserve(store, project, "seed") == ReplyReservation("reserved")
    docs = SqlBetaFactoryDoc
    with store._engine.begin() as connection:
        connection.execute(
            sa.update(docs)
            .where(
                docs.project_id == project,
                docs.kind == 107,
                docs.doc_key
                == f"h{int(store.now()) // 3600:07d}:{CHANNEL}:{THREAD}:seed".encode(),
            )
            .values(payload=sa.literal(b"damaged", sa.LargeBinary))
        )
    reads: list[tuple[str, int, list[Any]]] = []
    count = SqlAlchemyBetaFactoryStore._key_count

    def counted(
        session: Any, workspace: int, project: str, spec: Any, prefix: str, limit: int
    ) -> int:
        factory.calls.clear()
        with recorded_statements(engines=[store._engine]) as statements:
            result = count(session, workspace, project, spec, prefix, limit)
        assert factory.calls == []
        reads.append((prefix, limit, statements))
        return result

    monkeypatch.setattr(SqlAlchemyBetaFactoryStore, "_key_count", staticmethod(counted))
    with recorded_statements(engines=[store._engine]) as statements:
        assert _reserve(store, project) == ReplyReservation("reserved")
    assert [limit for _, limit, _ in reads] == [21, 11]
    for _, _, queries in reads:
        assert len(queries) == 1 and "payload" not in queries[0]
        assert "LIMIT" in queries[0] and "doc_key >=" in queries[0] and "doc_key <" in queries[0]
    assert "updated_at" in next(query for query in statements if query.startswith("SELECT"))
    if store._engine.dialect.name != "sqlite":
        assert "FOR UPDATE" in next(query for query in statements if query.startswith("SELECT"))
    record = store.get_doc(project, KIND, "r:reply-1")
    assert record is not None and record.payload["digest"] == DIGEST
    assert record_reply_outcome(store, project, "reply-1", "posted", slack_ts=POSTED)
    assert _reserve(store, project) == ReplyReservation("posted", slack_ts=POSTED)
    assert default.calls == []
    keys = [doc.key for doc in store.list_docs(project, KIND).items]
    assert all(TEXT not in key and DIGEST not in key for key in keys)


@pytest.mark.parametrize("cap", [1, 2])
def test_both_documents_expire_together_and_cap_failures_leave_neither(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    db_uri: str,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    cap: int,
) -> None:
    monkeypatch.setitem(kinds.DOC_KINDS, KIND, replace(kinds.DOC_KINDS[KIND], cap=cap))
    if cap == 1:
        with pytest.raises(BetaCapError):
            _reserve(store, project)
        assert _docs(db_uri, project, 107) == {}
        return
    assert _reserve(store, project) == ReplyReservation("reserved")
    with pytest.raises(BetaCapError):
        _reserve(store, project, "overflow")
    clock.now += 86400
    assert record_reply_outcome(store, project, "reply-1", "posted", slack_ts=POSTED)
    rows = _docs(db_uri, project, 107)
    assert len(rows) == 2
    assert {expiry for _, expiry in rows.values()} == {day_of(clock.now) + 29}
    clock.now += 30 * 86400
    assert run_purge(store, holder="test") == 2
    assert _docs(db_uri, project, 107) == {}
    assert _reserve(store, project) == ReplyReservation("reserved")


def test_a_closed_gate_runs_no_statements(
    store: SqlAlchemyBetaFactoryStore, project: str, closed: set[str]
) -> None:
    closed.add(project)
    with recorded_statements(engines=[store._engine]) as statements:
        assert _reserve(store, project) is None
        assert not record_reply_outcome(store, project, "reply-1", "failed")
    assert statements == []


@pytest.mark.parametrize("reply", ["", "UPPER", "text with spaces", "a" * 65, "a:b"])
def test_invalid_reply_ids_are_refused_without_statements(
    store: SqlAlchemyBetaFactoryStore, project: str, reply: str
) -> None:
    with recorded_statements(engines=[store._engine]) as statements:
        with pytest.raises(BetaStoreError):
            _reserve(store, project, reply)
    assert statements == []


@pytest.mark.parametrize(
    ("factory_on", "opted_in"), [(False, False), (False, True), (True, False)]
)
def test_runtime_gate_checks_the_factory_flag_and_project_opt_in(
    db_uri: str, factory_on: bool, opted_in: bool
) -> None:
    project = create_project(db_uri, opted_in=opted_in)
    runtime = FactoryRuntime(
        db_uri,
        enabled_for=lambda _: factory_on,
        access_provider=DefaultProjectAccessProvider(),
    )
    try:
        assert runtime.beta_ready()
        runtime.project(project)
        store = runtime.beta
        with recorded_statements(db_uri, engines=[store._engine]) as statements:
            assert _reserve(store, project) is None
            assert not record_reply_outcome(store, project, "reply-1", "failed")
        assert not any("beta_factory_" in query for query in statements)
    finally:
        runtime.close()


@pytest.mark.parametrize(
    "kwargs", [{"digest": "reply text"}, {"channel": "a channel"}, {"thread": "invalid"}]
)
def test_invalid_fingerprints_are_refused_without_statements(
    store: SqlAlchemyBetaFactoryStore, project: str, kwargs: dict[str, str]
) -> None:
    with recorded_statements(engines=[store._engine]) as statements:
        with pytest.raises(BetaStoreError):
            _reserve(store, project, **kwargs)
    assert statements == []


@pytest.mark.parametrize(
    ("outcome", "ts"),
    [("pending", None), ("posted", None), ("posted", "invalid"), ("failed", POSTED)],
)
def test_invalid_outcomes_are_refused_without_statements(
    store: SqlAlchemyBetaFactoryStore, project: str, outcome: Any, ts: str | None
) -> None:
    with recorded_statements(engines=[store._engine]) as statements:
        with pytest.raises(BetaStoreError):
            record_reply_outcome(store, project, "reply-1", outcome, slack_ts=ts)
    assert statements == []
