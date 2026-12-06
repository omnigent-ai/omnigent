"""Approximate daily Factory spend: buffered costs, in-place totals and the spend view."""

from __future__ import annotations

import threading
import time
from collections import Counter
from collections.abc import Iterator
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest
import sqlalchemy as sa

from omnigent.db import envelope
from omnigent.db.beta_factory_models import SqlBetaFactoryDoc
from omnigent.db.db_models import workspace_scope
from omnigent.db.envelope import ENVELOPE_FORMAT, EnvelopeCipherUnavailableError
from omnigent.db.utils import get_or_create_engine
from omnigent.entities import Conversation
from omnigent.factory.beta import cost, hooks, kinds
from omnigent.factory.beta import store as beta_store
from omnigent.factory.beta.cost import CostBuffer, spend, total_key
from omnigent.factory.beta.store import (
    ADD_MAX,
    WORKSPACE_SCOPE,
    Additions,
    BetaStoreError,
    SqlAlchemyBetaFactoryStore,
    day_of,
)
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.runtime import FactoryRuntime, SessionCostDelta
from omnigent.stores.project_store.access import DefaultProjectAccessProvider
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.statements import recorded_statements
from tests.db.test_envelope import _BatchCipher
from tests.factory.conftest import FakeClock

COST_DAY = kinds.DOC_KINDS["cost_day"]
#: The owner of the runtime fixture's project.
OWNER = "project-owner"


@pytest.fixture(autouse=True)
def _refusals(monkeypatch: pytest.MonkeyPatch) -> Counter[str]:
    counted: Counter[str] = Counter()
    monkeypatch.setattr(hooks, "REFUSED", counted)
    return counted


@pytest.fixture
def runtime(
    db_uri: str, project: str, store: SqlAlchemyBetaFactoryStore
) -> Iterator[FactoryRuntime]:
    """A runtime whose project is a Factory project, using the test's beta store."""
    SqlAlchemyProjectStore(db_uri).create(project, "Cost board", OWNER)
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project, actor_user_id=OWNER, changes={"enabled": True}
    )
    factory = FactoryRuntime(
        db_uri, enabled_for=lambda _: True, access_provider=DefaultProjectAccessProvider()
    )
    factory._stores["beta"] = store
    yield factory
    factory.close()


def _delta(
    project: str, amount: float = 0.123456, *, root: str = "root", owner: str | None = None
) -> SessionCostDelta:
    conversation = Conversation(
        id="child", root_conversation_id=root, project_id=project, created_at=0, updated_at=0
    )
    return SessionCostDelta(conversation, owner, amount)


def _micros(store: SqlAlchemyBetaFactoryStore, project: str, key: str) -> int | None:
    doc = store.get_doc(project, "cost_day", key)
    return None if doc is None else doc.payload["micros"]


def _raw(db_uri: str, project: str, key: str) -> bytes | None:
    """A cost_day document's stored bytes, read past the store."""
    docs = SqlBetaFactoryDoc
    with get_or_create_engine(db_uri).connect() as connection:
        return connection.execute(
            sa.select(sa.type_coerce(docs.payload, sa.LargeBinary)).where(
                docs.workspace_id == 0,
                docs.project_id == project,
                docs.kind == COST_DAY.code,
                docs.doc_key == key.encode(),
            )
        ).scalar_one_or_none()


def _counter(db_uri: str, project: str, key: bytes = COST_DAY.code.to_bytes(2, "big")) -> int:
    """A count the project's cap counters hold: by default, its cost_day documents.

    The key ``b"total"`` gives the count of all the project's documents.
    """
    docs = SqlBetaFactoryDoc
    with get_or_create_engine(db_uri).connect() as connection:
        payload = connection.execute(
            sa.select(docs.payload).where(
                docs.workspace_id == 0,
                docs.project_id == project,
                docs.kind == kinds.COUNTER_KIND_CODE,
                docs.doc_key == key,
            )
        ).scalar_one()
    return payload["n"]


# ── Buffer and flush ───────────────────────────────────────────────────────


def test_two_flushes_add_up_and_each_write_renews_the_ttl(
    runtime: FactoryRuntime, store: SqlAlchemyBetaFactoryStore, project: str, clock: FakeClock
) -> None:
    buffer = CostBuffer(runtime, clock=clock, start=False)
    day = day_of(clock.now)
    key = total_key(day, "root")
    buffer.add(_delta(project, 0.1))
    buffer.add(_delta(project, 0.02))
    assert buffer.flush() == 1
    first = store.get_doc(project, "cost_day", key)
    assert first is not None and first.payload == {"v": 1, "micros": 120_000}
    assert first.expires_day == day + COST_DAY.ttl_days
    # The next flush adds to the same total. This cost was buffered before midnight and
    # flushed after it, so it keeps its day, and the total expires after this write.
    buffer.add(_delta(project, 0.000001))
    clock.now += 86_400
    assert buffer.flush() == 1
    second = store.get_doc(project, "cost_day", key)
    assert second is not None and second.payload == {"v": 1, "micros": 120_001}
    assert second.expires_day == day + 1 + COST_DAY.ttl_days
    assert buffer.flush() == 0 and buffer.dropped == 0


def test_costs_keep_their_workspace_and_day_and_a_full_buffer_drops_the_rest(
    runtime: FactoryRuntime,
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    db_uri: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    buffer = CostBuffer(runtime, capacity=2, clock=clock, start=False)
    day = day_of(clock.now)
    with workspace_scope(7):
        SqlAlchemyProjectStore(db_uri).create(project, "Workspace cost board", None)
        SqlAlchemyFactorySettingsStore(db_uri).update(
            project, actor_user_id=None, changes={"enabled": True}
        )
        buffer.add(_delta(project, 0.5))
    buffer.add(_delta(project, 0.25))
    # The buffer holds two totals; more costs for those two still fit.
    buffer.add(_delta(project, 0.25))
    for root in ("other", "third"):
        buffer.add(_delta(project, 1.0, root=root))
    buffer.add(_delta(project, float("nan")))
    buffer.add(_delta(project, 1e308))
    buffer.add(_delta(project, 1.0, root="not a session id"))
    assert buffer.dropped == 5
    assert sum("Dropped Factory cost" in record.message for record in caplog.records) == 1
    # Flushed the next day, each total still goes to the day it was buffered.
    clock.now += 86_400
    assert buffer.flush() == 2
    with workspace_scope(7):
        assert _micros(store, project, total_key(day, "root")) == 500_000
    assert _micros(store, project, total_key(day, "root")) == 500_000
    assert _micros(store, project, total_key(day, "other")) is None


def test_a_flush_rechecks_the_gate_and_drops_what_it_cannot_write(
    runtime: FactoryRuntime,
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    db_uri: str,
    _refusals: Counter[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    buffer = CostBuffer(runtime, clock=clock, start=False)
    buffer.add(_delta(project))
    # With beta storage not ready, the flush reads nothing, not even the project.
    runtime._beta_ready = lambda: False
    with recorded_statements(db_uri, engines=[store._engine]) as statements:
        assert buffer.flush() == 0
    assert statements == [] and buffer.dropped == 1
    # A refused write is counted with the hooks' refusals. Any other failure only drops.
    runtime._beta_ready = None
    add_to_totals = store.add_to_totals

    def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise BetaStoreError("refused")

    monkeypatch.setattr(store, "add_to_totals", refuse)
    buffer.add(_delta(project))
    assert buffer.flush() == 0 and _refusals == Counter({"BetaStoreError": 1})

    def fail(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("storage unavailable")

    monkeypatch.setattr(store, "add_to_totals", fail)
    buffer.add(_delta(project))
    assert buffer.flush() == 0 and buffer.dropped == 3
    # A failed write may have committed, so its amounts aren't kept for another try.
    monkeypatch.setattr(store, "add_to_totals", add_to_totals)
    assert buffer.flush() == 0
    assert _micros(store, project, total_key(day_of(clock.now), "root")) is None


@pytest.mark.parametrize(
    "case", ["counted", "owner-flag-off", "not-opted-in", "factory-off-on-the-server"]
)
def test_a_shared_members_cost_counts_while_the_project_owner_has_factory_on(
    runtime: FactoryRuntime,
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    db_uri: str,
    case: str,
) -> None:
    # The member the project is shared with has the flag off, and the project's owner has
    # it on unless the case turns it off.
    asked: list[str | None] = []
    owner_on = case != "owner-flag-off"
    runtime._enabled_for = lambda user: asked.append(user) or (user == OWNER and owner_on)
    if case == "not-opted-in":
        SqlAlchemyFactorySettingsStore(db_uri).update(
            project, actor_user_id=OWNER, changes={"enabled": False}
        )
    if case == "factory-off-on-the-server":
        runtime._may_be_enabled = lambda: False
    buffer = CostBuffer(runtime, clock=clock, start=False)
    runtime._stores["cost_buffer"] = buffer
    # The hook checks the project owner's flag; the member's flag stays off.
    event = _delta(project, 0.25, owner="shared-member")
    if case == "counted":
        runtime.start_beta_hooks()
        runtime.cost_delta(event.conversation, event.owner_id, event.delta_usd)
    else:
        cost.record(runtime, event)
    with recorded_statements(db_uri, engines=[store._engine]) as statements:
        written = buffer.flush()
    key = total_key(day_of(clock.now), "root")
    assert "shared-member" not in asked
    if case == "counted":
        assert written == 1 and buffer.dropped == 0 and set(asked) == {OWNER}
        assert _micros(store, project, key) == 250_000
        assert spend(store, project, days=1, now=clock.now)["total_micros"] == 250_000
        return
    assert written == 0 and buffer.dropped == 1
    assert _micros(store, project, key) is None
    if case == "factory-off-on-the-server":
        assert statements == [] and asked == []
    else:
        assert set(asked) == {OWNER}
        assert not any("beta_factory_" in statement for statement in statements)


def test_totals_past_the_write_rate_wait_for_the_next_flush(
    runtime: FactoryRuntime,
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slow = replace(COST_DAY, writes_per_second=1.0, burst=2)
    monkeypatch.setitem(kinds.DOC_KINDS, "cost_day", slow)
    buffer = CostBuffer(runtime, clock=clock, start=False)
    day = day_of(clock.now)
    for root in ("a", "b", "c"):
        buffer.add(_delta(project, 0.000001, root=root))
    assert buffer.flush() == 2
    assert [_micros(store, project, total_key(day, root)) for root in "abc"] == [1, 1, None]
    # The deferred total keeps its amount and gains later ones, and goes first next time.
    buffer.add(_delta(project, 0.000002, root="c"))
    buffer.add(_delta(project, 0.000001, root="a"))
    clock.now += 1
    assert buffer.flush() == 1
    assert [_micros(store, project, total_key(day, root)) for root in "abc"] == [1, 1, 3]
    clock.now += 1
    assert buffer.flush() == 1 and _micros(store, project, total_key(day, "a")) == 2
    assert buffer.dropped == 0
    # At shutdown there is no next flush, so what the rate defers is dropped.
    for root in ("d", "e", "f"):
        buffer.add(_delta(project, 0.000001, root=root))
    clock.now += 10
    buffer.close()
    assert buffer.dropped == 1


def test_costs_that_arrive_during_a_flush_keep_the_buffer_within_its_limit(
    project: str, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime: Any = SimpleNamespace()
    buffer = CostBuffer(runtime, capacity=2, clock=clock, start=False)
    written: list[dict[str, int]] = []

    def save(_workspace: int, _project: str, amounts: dict[str, int]) -> Additions:
        written.append(dict(amounts))
        return Additions(added=tuple(amounts))

    def flush_while_costs_arrive(*roots: str) -> int:
        """Defer the flush while costs for existing and new totals arrive."""
        entered, release = threading.Event(), threading.Event()

        def blocked(_workspace: int, _project: str, amounts: dict[str, int]) -> Additions:
            entered.set()
            assert release.wait(10)
            return Additions(deferred=tuple(amounts))

        monkeypatch.setattr(buffer, "_write", blocked)
        results: list[int] = []
        running = threading.Thread(target=lambda: results.append(buffer.flush()))
        running.start()
        try:
            assert entered.wait(10)
            for root in roots:
                buffer.add(_delta(project, 0.000001, root=root))
        finally:
            release.set()
            running.join(timeout=10)
            monkeypatch.setattr(buffer, "_write", save)
        assert not running.is_alive()
        return results[0]

    def held() -> dict[str, int]:
        return {total.root: micros for total, micros in buffer._totals.items()}

    buffer.add(_delta(project, 0.000001, root="a"))
    buffer.add(_delta(project, 0.000001, root="b"))
    assert flush_while_costs_arrive("c", "d", "a") == 0
    assert held() == {"a": 2, "b": 1} and buffer.dropped == 2
    assert flush_while_costs_arrive("e", "f") == 0
    assert held() == {"a": 2, "b": 1} and buffer.dropped == 4
    assert buffer.flush() == 2 and held() == {}
    day = day_of(clock.now)
    assert written == [{total_key(day, "a"): 2, total_key(day, "b"): 1}]


def test_periodic_flush_continues_after_a_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    runtime: Any = SimpleNamespace()
    buffer = CostBuffer(runtime, start=False)
    stops = iter((False, False, True))
    calls: list[int] = []

    def flush() -> int:
        calls.append(len(calls) + 1)
        if len(calls) == 1:
            raise RuntimeError("temporary flush failure")
        return 0

    monkeypatch.setattr(buffer._stop, "wait", lambda _seconds: next(stops))
    monkeypatch.setattr(buffer, "flush", flush)
    buffer._run()
    assert calls == [1, 2]
    assert "A Factory cost flush failed" in caplog.text


def test_flush_splits_one_more_than_the_batch_limit_without_losing_amounts(
    project: str, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime: Any = SimpleNamespace()
    buffer = CostBuffer(runtime, clock=clock, start=False)
    batches: list[dict[str, int]] = []

    def save(_workspace: int, _project: str, amounts: dict[str, int]) -> Additions:
        batches.append(dict(amounts))
        return Additions(added=tuple(amounts))

    monkeypatch.setattr(buffer, "_write", save)
    expected = {}
    for index in range(ADD_MAX + 1):
        root = f"root-{index}"
        buffer.add(_delta(project, (index + 1) / 1_000_000, root=root))
        expected[total_key(day_of(clock.now), root)] = index + 1
    assert buffer.flush() == ADD_MAX + 1
    assert [len(batch) for batch in batches] == [ADD_MAX, 1]
    assert {key: micros for batch in batches for key, micros in batch.items()} == expected
    assert buffer.flush() == 0 and buffer.dropped == 0


def test_the_registered_callback_buffers_integer_micros_for_the_flush(
    runtime: FactoryRuntime, store: SqlAlchemyBetaFactoryStore, project: str, clock: FakeClock
) -> None:
    assert cost.record in hooks.COST_DELTA
    buffer = CostBuffer(runtime, clock=clock, start=False)
    runtime._stores["cost_buffer"] = buffer
    runtime.start_beta_hooks()
    runtime.cost_delta(_delta(project).conversation, None, 0.1234564)
    assert buffer.flush() == 1
    assert _micros(store, project, total_key(day_of(clock.now), "root")) == 123_456


# ── Shutdown ───────────────────────────────────────────────────────────────


def test_shutdown_writes_what_is_buffered(
    runtime: FactoryRuntime,
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock.now = day_of(clock.now) * 86_400
    monkeypatch.setattr(cost, "CostBuffer", lambda runtime: CostBuffer(runtime, clock=clock))
    runtime.start_beta_hooks()
    runtime.cost_delta(_delta(project).conversation, None, 0.25)
    buffer = runtime._stores["cost_buffer"]
    assert isinstance(buffer, CostBuffer) and buffer._thread.is_alive()
    day = day_of(clock.now)
    runtime.close()
    assert not buffer._thread.is_alive()
    assert _micros(store, project, total_key(day, "root")) == 250_000
    # A cost after shutdown starts nothing, until the server starts its hooks again.
    cost.record(runtime, _delta(project))
    buffer.add(_delta(project))
    assert "cost_buffer" not in runtime._stores and buffer.dropped == 1
    runtime.start_beta_hooks()
    cost.record(runtime, _delta(project))
    assert isinstance(runtime._stores["cost_buffer"], CostBuffer)


def test_a_flush_running_at_shutdown_and_the_last_flush_write_each_amount_once(
    project: str, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime: Any = SimpleNamespace()
    buffer = CostBuffer(runtime, clock=clock, start=False)
    entered, release, closing_entered = threading.Event(), threading.Event(), threading.Event()
    calls: list[dict[str, int]] = []

    def blocked(_workspace: int, _project: str, amounts: dict[str, int]) -> Additions:
        calls.append(dict(amounts))
        if len(calls) == 1:
            entered.set()
            assert release.wait(10)
        return Additions(added=tuple(amounts))

    monkeypatch.setattr(buffer, "_write", blocked)
    buffer.add(_delta(project, 0.000001))
    running = threading.Thread(target=buffer.flush)
    running.start()
    assert entered.wait(10)
    buffer.add(_delta(project, 0.000002))
    flush = buffer.flush

    def final_flush() -> int:
        closing_entered.set()
        return flush()

    monkeypatch.setattr(buffer, "flush", final_flush)
    closing = threading.Thread(target=buffer.close)
    closing.start()
    try:
        assert closing_entered.wait(10)
        closing.join(timeout=0.3)
        assert closing.is_alive(), "the last flush waits for the running one"
    finally:
        release.set()
        running.join(timeout=10)
        closing.join(timeout=10)
    assert not running.is_alive() and not closing.is_alive()
    key = total_key(day_of(clock.now), "root")
    assert calls == [{key: 1}, {key: 2}]


def test_a_callback_waiting_for_the_store_lock_cannot_restart_a_closed_buffer(
    runtime: FactoryRuntime, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    waiting, release = threading.Event(), threading.Event()
    original_store = runtime._store
    created: list[CostBuffer] = []

    def build_buffer(factory: FactoryRuntime) -> CostBuffer:
        buffer = CostBuffer(factory, start=False)
        created.append(buffer)
        return buffer

    def delayed_store(name: str, build: Any) -> Any:
        if name == "cost_buffer":
            waiting.set()
            assert release.wait(5)
        return original_store(name, build)

    monkeypatch.setattr(cost, "CostBuffer", build_buffer)
    monkeypatch.setattr(runtime, "_store", delayed_store)
    callback = threading.Thread(target=cost.record, args=(runtime, _delta(project)))
    callback.start()
    try:
        assert waiting.wait(5)
        runtime.close()
    finally:
        release.set()
        callback.join(timeout=5)
    assert not callback.is_alive()
    assert created == []
    assert runtime._stores.get("cost_buffer") is None


# ── In-place totals ────────────────────────────────────────────────────────


@pytest.mark.parametrize("existing", [True, False], ids=["existing-total", "new-total"])
def test_two_servers_adding_to_one_total_lose_neither_addition(
    db_uri: str,
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    existing: bool,
) -> None:
    other = SqlAlchemyBetaFactoryStore(db_uri, gate=lambda _project: True, clock=clock)
    key = total_key(day_of(clock.now), "root")
    # Another total first, so the cap counter already exists and both servers lock it.
    store.add_to_totals(
        project, "cost_day", {total_key(day_of(clock.now), "seed"): 1}, field="micros"
    )
    if existing:
        store.add_to_totals(project, "cost_day", {key: 1}, field="micros")
    locked, release, attempted = threading.Event(), threading.Event(), threading.Event()

    def before_second_write(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
        if threading.current_thread().name == "second-cost-writer" and (
            "beta_factory_docs" in statement or "BEGIN IMMEDIATE" in statement
        ):
            attempted.set()

    def pause_after_the_locked_read(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
        if not locked.is_set() and "FROM beta_factory_docs" in statement:
            locked.set()
            assert release.wait(30)

    results: dict[str, Any] = {}

    def add(name: str, beta: SqlAlchemyBetaFactoryStore, amount: int) -> None:
        try:
            results[name] = beta.add_to_totals(project, "cost_day", {key: amount}, field="micros")
        except Exception as exc:  # pragma: no cover - reported by the assertion below
            results[name] = exc

    sa.event.listen(store._engine, "after_cursor_execute", pause_after_the_locked_read)
    sa.event.listen(other._engine, "before_cursor_execute", before_second_write)
    try:
        first = threading.Thread(target=add, args=("first", store, 100))
        first.start()
        assert locked.wait(10)
        second = threading.Thread(
            target=add, args=("second", other, 20), name="second-cost-writer"
        )
        second.start()
        assert attempted.wait(10)
        second.join(timeout=0.3)
        if existing:
            assert second.is_alive(), "the second server waits for the first one's lock"
        release.set()
        first.join(timeout=60)
        second.join(timeout=60)
    finally:
        release.set()
        sa.event.remove(store._engine, "after_cursor_execute", pause_after_the_locked_read)
        sa.event.remove(other._engine, "before_cursor_execute", before_second_write)
        other.close()
    assert results == {"first": Additions(added=(key,)), "second": Additions(added=(key,))}
    assert _micros(store, project, key) == 120 + int(existing)
    # The cap counter counted the total once, even when both servers raced to create it.
    assert _counter(db_uri, project) == 2


@pytest.mark.parametrize("damage", ["bad-envelope", "unknown-version", "not-an-integer"])
def test_an_unreadable_total_is_kept_its_amount_dropped_and_spend_says_so(
    runtime: FactoryRuntime,
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    db_uri: str,
    caplog: pytest.LogCaptureFixture,
    damage: str,
) -> None:
    day = day_of(clock.now)
    key, fine = total_key(day, "root"), total_key(day, "other")
    stored: dict[str, Any] = {
        "bad-envelope": {"v": 1, "micros": 1_000},
        "unknown-version": {"v": 9, "micros": 1_000},
        "not-an-integer": {"v": 1, "micros": "1000"},
    }[damage]
    store.put_doc(project, "cost_day", key, stored)
    if damage == "bad-envelope":
        docs = SqlBetaFactoryDoc
        with get_or_create_engine(db_uri).begin() as connection:
            connection.execute(
                sa.update(docs)
                .where(
                    docs.workspace_id == 0,
                    docs.project_id == project,
                    docs.kind == COST_DAY.code,
                    docs.doc_key == key.encode(),
                )
                .values(payload=sa.type_coerce(b"not an envelope", sa.LargeBinary))
            )
    before = _raw(db_uri, project, key)
    buffer = CostBuffer(runtime, clock=clock, start=False)
    buffer.add(_delta(project, 0.000005))
    buffer.add(_delta(project, 0.000007, root="other"))
    assert buffer.flush() == 1
    assert _raw(db_uri, project, key) == before
    assert _micros(store, project, fine) == 7
    assert buffer.unreadable == 1 and buffer.dropped == 1
    assert sum("Kept 1 unreadable beta cost_day" in r.message for r in caplog.records) == 1
    result = spend(store, project, days=1, now=clock.now)
    assert result["total_micros"] == 7
    assert result["approximation_reasons"] == ["lossy_collection", "unreadable_totals"]


def test_cost_totals_use_the_factory_key_domain(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert SqlBetaFactoryDoc.__table__.c.payload.type.domain == "factory"
    default_cipher = _BatchCipher()

    def refuse(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("a cost total used the default domain's cipher")

    for method in ("encrypt", "decrypt", "encrypt_many", "decrypt_many"):
        monkeypatch.setattr(default_cipher, method, refuse)
    monkeypatch.setitem(envelope._ciphers, "default", default_cipher)
    monkeypatch.setitem(envelope._ciphers, "factory", _BatchCipher())
    key = total_key(day_of(clock.now), "root")
    for amount in (5, 7):
        added = store.add_to_totals(project, "cost_day", {key: amount}, field="micros")
        assert added == Additions(added=(key,))
    stored = _raw(db_uri, project, key)
    assert stored is not None
    # The total is stored as ciphertext, which only the factory domain's cipher opens.
    assert stored[:2] == bytes((ENVELOPE_FORMAT, 0x01)) and b"micros" not in stored
    assert envelope.open_envelope(stored, domain="factory") == {"v": 1, "micros": 12}
    assert spend(store, project, days=1, now=clock.now)["total_micros"] == 12
    # While the factory cipher is unavailable, an addition raises and changes nothing.
    with monkeypatch.context() as patch:
        patch.delitem(envelope._ciphers, "factory")
        with pytest.raises(EnvelopeCipherUnavailableError):
            store.add_to_totals(project, "cost_day", {key: 100}, field="micros")
    assert _raw(db_uri, project, key) == stored
    assert spend(store, project, days=1, now=clock.now)["total_micros"] == 12


@pytest.mark.parametrize("cap", ["kind", "project"])
def test_new_totals_past_the_cap_are_refused_and_counted(
    runtime: FactoryRuntime,
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    db_uri: str,
    _refusals: Counter[str],
    monkeypatch: pytest.MonkeyPatch,
    cap: str,
) -> None:
    day = day_of(clock.now)
    if cap == "kind":
        monkeypatch.setitem(kinds.DOC_KINDS, "cost_day", replace(COST_DAY, cap=2))
    else:
        # The cost_day cap has room to spare. The project's cap on all its documents is
        # three, and a document of another kind counts toward it too.
        monkeypatch.setitem(kinds.DOC_KINDS, "other_totals", replace(COST_DAY, code=905))
        monkeypatch.setattr(beta_store, "PROJECT_DOC_CAP", 3)
        assert store.put_doc(project, "other_totals", total_key(day, "x"), {"v": 1}) is True
    store.add_to_totals(project, "cost_day", {total_key(day, "a"): 1}, field="micros")
    buffer = CostBuffer(runtime, clock=clock, start=False)
    for root in ("a", "b", "c", "d"):
        buffer.add(_delta(project, 0.000001, root=root))
    # The existing total and the first new one are written; the cap refuses the rest.
    assert buffer.flush() == 2
    assert [_micros(store, project, total_key(day, root)) for root in "abcd"] == [2, 1, None, None]
    assert _refusals == Counter({"BetaCapError": 2}) and buffer.dropped == 2
    assert _counter(db_uri, project) == 2
    assert _counter(db_uri, project, b"total") == (2 if cap == "kind" else 3)


def test_the_store_checks_amounts_and_runs_nothing_gated_off(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    closed: set[str],
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = total_key(day_of(clock.now), "root")
    refused: list[dict[str, Any]] = [{key: 1.5}, {key: True}, {"free text": 1}]
    for amounts in refused:
        with pytest.raises(BetaStoreError):
            store.add_to_totals(project, "cost_day", amounts, field="micros")
    workspace_kind = replace(COST_DAY, code=904, scope=kinds.Scope.WORKSPACE, ttl_days=30)
    monkeypatch.setitem(kinds.DOC_KINDS, "workspace_totals", workspace_kind)
    with pytest.raises(BetaStoreError, match="only a project"):
        store.add_to_totals(WORKSPACE_SCOPE, "workspace_totals", {key: 1}, field="micros")
    too_many = {total_key(day_of(clock.now), f"r{n}"): 1 for n in range(ADD_MAX + 1)}
    with pytest.raises(BetaStoreError, match="at most"):
        store.add_to_totals(project, "cost_day", too_many, field="micros")
    assert store.add_to_totals(project, "cost_day", {}, field="micros") == Additions()
    closed.add(project)
    with recorded_statements(engines=[store._engine]) as statements:
        assert store.add_to_totals(project, "cost_day", {key: 1}, field="micros") is None
    assert statements == []


# ── Spend ──────────────────────────────────────────────────────────────────


def _selects(statements: list[str]) -> list[str]:
    return [statement for statement in statements if statement.lstrip().startswith("SELECT")]


def test_spend_reads_the_window_as_one_range(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    today = day_of(clock.now)
    for day in (today - 3, today - 2, today - 1, today, today + 1):
        store.add_to_totals(
            project,
            "cost_day",
            {total_key(day, "a"): day - today + 10, total_key(day, "b"): 1},
            field="micros",
        )
    read: list[str] = []
    decode = store._doc

    def note_read(project_hex: str, kind: str, row: Any, *payload: Any) -> Any:
        read.append(row.doc_key.decode())
        return decode(project_hex, kind, row, *payload)

    monkeypatch.setattr(store, "_doc", note_read)
    with recorded_statements(engines=[store._engine]) as statements:
        result = spend(store, project, days=2, now=clock.now)
    assert result["by_day"] == [
        {"day": today - 1, "micros": 10},
        {"day": today, "micros": 11},
    ]
    assert result["total_micros"] == 21 and type(result["total_micros"]) is int
    assert (result["first_day"], result["last_day"]) == (today - 1, today)
    assert result["unit"] == "micro_usd" and result["approximate"] is True
    assert result["approximation_reasons"] == ["lossy_collection"]
    # One query, and the documents of days before and after the window are never read.
    selects = _selects(statements)
    assert len(selects) == 1 and "LIMIT" in selects[0].upper()
    assert read == [total_key(day, root) for day in (today - 1, today) for root in "ab"]
    assert spend(store, project, days=400, now=clock.now)["total_micros"] == 7 + 8 + 9 + 10 + 4
    for days in (0, -1, 401):
        with pytest.raises(BetaStoreError):
            spend(store, project, days=days, now=clock.now)


def test_a_400_day_spend_of_a_sparse_or_empty_project_is_one_query(
    store: SqlAlchemyBetaFactoryStore, project: str, clock: FakeClock
) -> None:
    today = day_of(clock.now)
    for days in (400, 1):
        with recorded_statements(engines=[store._engine]) as statements:
            assert spend(store, project, days=days, now=clock.now)["total_micros"] == 0
        assert len(_selects(statements)) == 1
    store.add_to_totals(
        project,
        "cost_day",
        {total_key(today - 399, "a"): 1, total_key(today - 200, "b"): 2, total_key(today, "c"): 4},
        field="micros",
    )
    with recorded_statements(engines=[store._engine]) as statements:
        result = spend(store, project, days=400, now=clock.now)
    assert len(_selects(statements)) == 1 and len(result["by_day"]) == 400
    assert result["total_micros"] == 7 and result["by_day"][0] == {"day": today - 399, "micros": 1}


def test_spend_pages_through_a_busy_range(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cost, "PAGE_MAX", 2)
    today = day_of(clock.now)
    store.add_to_totals(
        project,
        "cost_day",
        {total_key(day, root): 1 for day in (today - 1, today) for root in "abc"},
        field="micros",
    )
    with recorded_statements(engines=[store._engine]) as statements:
        result = spend(store, project, days=2, now=clock.now)
    assert result["by_day"] == [{"day": today - 1, "micros": 3}, {"day": today, "micros": 3}]
    # Six totals in pages of two: three queries, whatever the number of days.
    assert len(_selects(statements)) == 3


def test_days_of_different_lengths_keep_their_order(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Day 10000 has one more digit than day 9999. Without the zero padding, "10000:"
    # would sort before "9999:", and a range from one to the other would hold nothing.
    monkeypatch.setattr(cost, "PAGE_MAX", 1)
    store.add_to_totals(
        project,
        "cost_day",
        {total_key(day, "root"): day - 9_997 for day in (9_998, 9_999, 10_000, 10_001)},
        field="micros",
    )
    assert total_key(9_999, "root") == "009999:root"
    with recorded_statements(engines=[store._engine]) as statements:
        result = spend(store, project, days=2, now=10_000 * 86_400 + 1)
    assert result["by_day"] == [{"day": 9_999, "micros": 2}, {"day": 10_000, "micros": 3}]
    assert result["total_micros"] == 5 and len(_selects(statements)) == 2


# ── Gate-off ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("closing", ["flag", "opt-in", "readiness", "server-off"])
def test_gated_off_no_cost_is_buffered_written_or_read(
    runtime: FactoryRuntime,
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    db_uri: str,
    closing: str,
) -> None:
    asked: list[str | None] = []
    runtime._enabled_for = lambda owner: asked.append(owner) or closing != "flag"
    if closing == "opt-in":
        SqlAlchemyFactorySettingsStore(db_uri).update(
            project, actor_user_id=OWNER, changes={"enabled": False}
        )
    elif closing == "readiness":
        runtime._beta_ready = lambda: False
    elif closing == "server-off":
        runtime._may_be_enabled = lambda: False
    runtime.start_beta_hooks()
    conversation = _delta(project).conversation
    with recorded_statements(db_uri, engines=[store._engine]) as statements:
        runtime.cost_delta(conversation, "session-owner", 0.5)
    assert not any("beta_factory_" in statement for statement in statements)
    assert "cost_buffer" not in runtime._stores
    # Leave out the settings a database runs on a new connection, such as SQLite's PRAGMAs.
    queries = [
        statement
        for statement in statements
        if statement.lstrip().upper().startswith(("SELECT", "INSERT", "UPDATE", "DELETE"))
    ]
    if closing == "server-off":
        # With Factory off on the whole server, nothing is read and nobody is asked.
        assert statements == [] and asked == []
    else:
        # The gate reads the project by its key and asks the project owner's flag. The
        # session's own owner is never asked.
        assert set(asked) == {OWNER}
        assert "FROM projects" in queries[0]
    if closing in ("flag", "opt-in"):
        # With the owner's flag or the opt-in off, that project read is the only query.
        assert len(queries) == 1
    runtime.close()
    assert _micros(store, project, total_key(day_of(time.time()), "root")) is None
