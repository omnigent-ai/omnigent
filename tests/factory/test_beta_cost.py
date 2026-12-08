"""Spend queries and cost timers preserve bounded reads and buffered totals."""

from __future__ import annotations

from collections import Counter
from typing import Any

import pytest

from omnigent.factory.beta import cost, hooks
from omnigent.factory.beta.cost import spend, total_key
from omnigent.factory.beta.store import (
    BetaStoreError,
    SqlAlchemyBetaFactoryStore,
    day_of,
)
from tests._helpers.statements import recorded_statements
from tests.factory.conftest import FakeClock


@pytest.fixture(autouse=True)
def _refusals(monkeypatch: pytest.MonkeyPatch) -> Counter[str]:
    counted: Counter[str] = Counter()
    monkeypatch.setattr(hooks, "REFUSED", counted)
    return counted


def _selects(statements: list[str]) -> list[str]:
    return [statement for statement in statements if statement.lstrip().startswith("SELECT")]


def test_spend_reads_the_window_as_one_range(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Spend reads one bounded SQL range and excludes documents outside its day window."""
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


def test_days_of_different_lengths_keep_their_order(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Day 10000 has one more digit than day 9999. Without the zero padding, "10000:"
    # would sort before "9999:", and a range from one to the other would hold nothing.
    """Zero-padded day keys preserve spend window order across a digit boundary."""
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


@pytest.fixture
def timer_runtime(db_uri: str, monkeypatch: pytest.MonkeyPatch):
    """Real stores with a controllable workspace flag and an accelerated timer interval."""
    import threading
    import uuid

    from omnigent.db.db_models import current_workspace_id, workspace_scope
    from omnigent.entities import Conversation
    from omnigent.factory.runtime import FactoryRuntime, SessionCostDelta
    from omnigent.stores.project_store.access import DefaultProjectAccessProvider
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

    monkeypatch.setattr(cost, "FLUSH_SECONDS", 0.02)
    enabled = {1, 2}
    reads: list[int] = []
    pause, release = threading.Event(), threading.Event()

    def gate() -> bool:
        workspace = current_workspace_id()
        if threading.current_thread().name == "factory-cost":
            reads.append(workspace)
            if pause.is_set() and workspace == 1:
                release.wait(5)
        return workspace in enabled

    runtime = FactoryRuntime(
        db_uri,
        enabled_for=lambda _: current_workspace_id() in enabled,
        may_be_enabled=gate,
        background_enabled=lambda: True,
        access_provider=DefaultProjectAccessProvider(),
    )
    events = {}
    for workspace in (1, 2):
        with workspace_scope(workspace):
            project, root = uuid.uuid4().hex, uuid.uuid4().hex
            SqlAlchemyProjectStore(db_uri).create(project, "Cost timer", None)
            runtime.settings.update(project, actor_user_id=None, changes={"enabled": True})
            conversation = Conversation(root, 1, 1, root, project_id=project)
            events[workspace] = SessionCostDelta(conversation, None, 0.000001)
    yield runtime, events, enabled, reads, pause, release
    release.set()
    runtime.close()


@pytest.mark.parametrize("flush_race", [False, True], ids=["waiting", "flush-lock"])
def test_cost_timer_parks_without_losing_totals_and_restarts(
    timer_runtime: Any, db_uri: str, flush_race: bool
) -> None:
    # Real timer/flush contention can lose deferred totals or leave an off workspace polling.
    import sqlalchemy as sa

    from omnigent.db.db_models import workspace_scope
    from tests._helpers.polling import poll_until

    runtime, events, enabled, reads, _, _ = timer_runtime
    buffer = runtime._store("cost_buffer", lambda: cost.CostBuffer(runtime))
    buffer._flush_lock.acquire()
    holding_flush_lock = True
    try:
        with workspace_scope(1):
            cost.record(runtime, events[1])
        thread = buffer._thread
        assert thread is not None
        poll_until(lambda: len(reads) >= (2 if flush_race else 1), timeout_s=2, interval_s=0.001)
        enabled.clear()
        with recorded_statements(engines=[sa.Engine]) as statements:
            buffer._flush_lock.release()
            holding_flush_lock = False
            thread.join(2)
            assert not thread.is_alive() and buffer._thread is None
            parked_reads = len(reads)
            with workspace_scope(1):
                cost.record(runtime, events[1])
            assert buffer._thread is None and len(reads) == parked_reads
        assert statements == [] and buffer.dropped == 0
        assert sum(buffer._totals.values()) == 1
        enabled.add(1)
        with workspace_scope(1):
            cost.record(runtime, events[1])
        restarted = buffer._thread
        assert restarted is not None and restarted is not thread
        restarted.join(2)
        assert not restarted.is_alive()
        with workspace_scope(1):
            assert cost.spend(runtime.beta, events[1].conversation.project_id)["total_micros"] == 2
        buffer.close()
        with workspace_scope(1):
            buffer.add(events[1])
        assert buffer.dropped == 1 and buffer._thread is None
    finally:
        if holding_flush_lock:
            buffer._flush_lock.release()


@pytest.mark.parametrize("slow_gate", [False, True], ids=["record-race", "slow-gate"])
def test_cost_timer_park_racing_a_different_workspace_record(
    timer_runtime: Any, slow_gate: bool
) -> None:
    # A slow gate must neither block another workspace's record nor lose its timer restart.
    import threading

    from omnigent.db.db_models import workspace_scope
    from tests._helpers.polling import poll_until

    runtime, events, enabled, reads, pause, release = timer_runtime
    enabled.discard(2)
    pause.set()
    with workspace_scope(1):
        cost.record(runtime, events[1])
    buffer = runtime._stores["cost_buffer"]
    original = buffer._thread
    poll_until(lambda: reads == [1], timeout_s=2, interval_s=0.001)
    enabled.discard(1)
    enabled.add(2)

    def record() -> None:
        with workspace_scope(2):
            cost.record(runtime, events[2])

    recorder = threading.Thread(target=record)
    recorder.start()
    if slow_gate:
        recorder.join(1)
        assert not recorder.is_alive()
    pause.clear()
    release.set()
    recorder.join(2)
    assert not recorder.is_alive()
    assert original is not None
    original.join(2)
    poll_until(lambda: buffer._thread is None, timeout_s=2, interval_s=0.001)
    assert sum(buffer._totals.values()) == 1 and buffer.dropped == 0
    with workspace_scope(2):
        assert cost.spend(runtime.beta, events[2].conversation.project_id)["total_micros"] == 1
    enabled.add(1)
    with workspace_scope(1):
        cost.record(runtime, events[1])
    poll_until(lambda: buffer._thread is None, timeout_s=2, interval_s=0.001)
    with workspace_scope(1):
        assert cost.spend(runtime.beta, events[1].conversation.project_id)["total_micros"] == 2
