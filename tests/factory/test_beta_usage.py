"""Usage allowlists, lossy recording, durable turn deduplication and bounded telemetry."""

from __future__ import annotations

import logging
import threading
import time
import uuid
from collections import Counter
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import Any

import pytest
import sqlalchemy as sa

from omnigent.db import utils as db_utils
from omnigent.db.account_authority import (
    account_authority_scope,
    account_generation,
    current_account_user,
)
from omnigent.db.beta_factory_models import SqlBetaFactoryEvent
from omnigent.db.db_models import current_workspace_id, workspace_scope
from omnigent.db.utils import get_or_create_engine
from omnigent.entities import Conversation, MessageData, NewConversationItem
from omnigent.factory.beta import usage
from omnigent.factory.beta.store import BetaStoreError, SqlAlchemyBetaFactoryStore, day_of
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.runtime import FactoryRuntime, SessionTurnEnd
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.project_store.access import DefaultProjectAccessProvider
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.statements import recorded_statements
from tests.factory._beta_helpers import FakeClock


@pytest.fixture
def runtime(
    db_uri: str, project: str, store: SqlAlchemyBetaFactoryStore
) -> Iterator[FactoryRuntime]:
    SqlAlchemyProjectStore(db_uri).create(project, "Usage board", None)
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project, actor_user_id=None, changes={"enabled": True}
    )
    factory = FactoryRuntime(
        db_uri,
        enabled_for=lambda _: True,
        may_be_enabled=lambda: True,
        access_provider=DefaultProjectAccessProvider(),
        conversation_store=SqlAlchemyConversationStore(db_uri),
    )
    factory._stores["beta"] = store
    yield factory
    factory.close()


def test_allowlist_discards_names_text_and_unrecognized_properties(
    runtime: FactoryRuntime, project: str, store: SqlAlchemyBetaFactoryStore, clock: FakeClock
) -> None:
    for name in usage.EVENT_PROPERTIES:
        runtime.record_usage(
            name,
            project_id=project,
            props={"text": "secret words", "fields": ["name", "name", "secret words", {}]},
        )
    runtime.record_usage("secret words", project_id=project)
    rows = store.read_events(
        project, "usage", first_day=day_of(clock.now), last_day=day_of(clock.now)
    )
    assert {row.payload["name"] for row in rows.items} == set(usage.EVENT_PROPERTIES)
    assert "secret words" not in repr(rows.items)
    assert [
        row.payload["props"] for row in rows.items if row.payload["name"] == "role.updated"
    ] == [{"fields": ["name"]}]
    assert usage.clean_properties("board.read", {"action": "get", "text": "secret"}) == {
        "action": "get"
    }
    assert usage.clean_properties("board.read", {"action": []}) == {}
    assert usage.clean_properties("turn.ended", {"status": "completed"}) == {"status": "completed"}


def test_recorder_swallows_store_and_gate_failures(
    runtime: FactoryRuntime,
    project: str,
    store: SqlAlchemyBetaFactoryStore,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def fail(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("recording unavailable")

    with caplog.at_level(logging.WARNING):
        monkeypatch.setattr(store, "append_events", fail)
        runtime.record_usage("ticket.filed", project_id=project)
        monkeypatch.setattr(runtime, "beta_open", fail)
        runtime.record_usage("ticket.filed", project_id=project)
        monkeypatch.setattr(runtime, "may_be_enabled", fail)
        runtime.record_usage("ticket.filed", project_id=project)
    assert caplog.text.count("Couldn't record Factory usage") == 3


@pytest.mark.parametrize("state", ["flag-off", "not-opted-in", "storage-not-ready"])
def test_runtime_seam_stays_dark(
    db_uri: str, project: str, runtime: FactoryRuntime, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    if state == "not-opted-in":
        SqlAlchemyFactorySettingsStore(db_uri).update(
            project, actor_user_id=None, changes={"enabled": False}
        )
    elif state == "flag-off":
        monkeypatch.setattr(runtime, "_may_be_enabled", lambda: False)
    else:
        monkeypatch.setattr(runtime, "_beta_ready", lambda: False)
    store = runtime._stores.pop("beta")
    try:
        with recorded_statements(
            engines=[get_or_create_engine(db_uri), store._engine]
        ) as statements:
            runtime.record_usage("ticket.filed", project_id=project)
            runtime.queue_usage("ticket.filed", project_id=project)
            if "usage_delivery" in runtime._stores:
                assert runtime._stores["usage_delivery"].flush()
        assert "beta" not in runtime._stores
        reads = [statement for statement in statements if not statement.startswith("PRAGMA")]
        if state == "not-opted-in":
            assert len(reads) == 1 and "FROM projects" in reads[0]
        else:
            assert reads == []
    finally:
        runtime._stores["beta"] = store


def test_queued_usage_captures_context_and_drops_events_when_full(
    runtime: FactoryRuntime, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(usage, "USAGE_QUEUE_MAX", 1)
    dropped: Counter[str] = Counter()
    monkeypatch.setattr(usage, "DROPPED", dropped, raising=False)
    with runtime._lock:
        runtime.queue_usage("ticket.filed", project_id=project)
    assert dropped == {"busy_lock": 1}
    entered, release = threading.Event(), threading.Event()
    captured: list[Any] = []

    def blocked(name: str, **kwargs: Any) -> None:
        entered.set()
        assert release.wait(timeout=5)
        captured.append(
            (
                name,
                kwargs,
                current_workspace_id(),
                current_account_user(),
                account_generation("owner@example.test"),
                db_utils._shared_read_sessions.get(),
            )
        )

    monkeypatch.setattr(runtime, "record_usage", blocked)
    before = int(time.time())
    try:
        with workspace_scope(7), account_authority_scope("owner@example.test", "generation"):
            token = db_utils._shared_read_sessions.set({})
            try:
                runtime.queue_usage("ticket.filed", project_id=project, subject_id="first")
            finally:
                db_utils._shared_read_sessions.reset(token)
        assert entered.wait(timeout=5)
        runtime.queue_usage("ticket.filed", project_id=project, subject_id="second")
        runtime.queue_usage("ticket.filed", project_id=project, subject_id="dropped")
        assert captured == []
        assert dropped == {"busy_lock": 1, "full_queue": 1}
    finally:
        release.set()
    assert runtime._stores["usage_delivery"].flush()
    assert [event[1]["subject_id"] for event in captured] == ["first", "second"]
    assert captured[0][0] == "ticket.filed"
    assert captured[0][1]["project_id"] == project
    assert before <= captured[0][1]["created_at"] <= int(time.time())
    assert captured[0][2:] == (7, "owner@example.test", "generation", None)
    assert captured[1][2:] == (0, None, None, None)
    runtime.close()
    runtime.queue_usage("ticket.filed", project_id=project)
    assert "usage_delivery" not in runtime._stores


def test_turn_end_is_durable_across_midnight_and_different_runtime_instances(
    runtime: FactoryRuntime,
    project: str,
    store: SqlAlchemyBetaFactoryStore,
    clock: FakeClock,
    db_uri: str,
) -> None:
    sessions = runtime.conversation_store
    assert sessions is not None
    session = uuid.uuid4().hex
    # An empty captured transcript still has a stable session creation time.
    conversation = Conversation(
        id=session,
        root_conversation_id=session,
        project_id=project,
        created_at=int(clock.now),
        updated_at=int(clock.now),
        next_position=0,
    )
    event = SessionTurnEnd(conversation, None, "completed")
    usage.record_turn_end(runtime, event)
    usage.record_turn_end(runtime, event)
    clock.now += 86_400
    other = FactoryRuntime(
        db_uri,
        enabled_for=lambda _: True,
        access_provider=DefaultProjectAccessProvider(),
        conversation_store=sessions,
    )
    other._stores["beta"] = store
    try:
        usage.record_turn_end(other, replace(event, status="failed"))
        counts = usage.telemetry(store, project, now=clock.now)
        assert counts["counts"] == {"turn.ended": 1}
    finally:
        other._stores.pop("beta")
        other.close()


def test_concurrent_stable_events_and_tenant_isolation(
    db_uri: str, store: SqlAlchemyBetaFactoryStore, project: str, clock: FakeClock
) -> None:
    barrier = threading.Barrier(2)
    event_id = uuid.uuid4().hex

    def write() -> int:
        barrier.wait(timeout=10)
        return store.append_events(
            project,
            "usage",
            [{"v": 1, "name": "turn.ended"}],
            event_ids=[event_id],
            created_at=int(clock.now),
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(write) for _ in range(2)]
        assert sorted(future.result(timeout=20) for future in futures) == [0, 1]
    with workspace_scope(1):
        assert (
            store.append_events(
                project,
                "usage",
                [{"v": 1, "name": "turn.ended"}],
                event_ids=[event_id],
                created_at=int(clock.now),
            )
            == 1
        )
    new_id = uuid.uuid4().hex
    assert (
        store.append_events(
            project,
            "usage",
            [{"v": 1, "name": "ticket.filed"}, {"v": 1, "name": "board.read"}],
            event_ids=[event_id, new_id],
            created_at=int(clock.now),
        )
        == 1
    )
    rows = store.read_events(
        project, "usage", first_day=day_of(clock.now), last_day=day_of(clock.now)
    )
    assert {row.id: row.payload for row in rows.items} == {
        event_id: {"v": 1, "name": "turn.ended"},
        new_id: {"v": 1, "name": "board.read"},
    }
    assert usage.telemetry(store, project, now=clock.now)["counts"] == {
        "board.read": 1,
        "turn.ended": 1,
    }
    assert usage.telemetry(store, uuid.uuid4().hex, now=clock.now)["counts"] == {}


def test_captured_boundaries_count_distinct_turns_after_more_items_arrive(
    runtime: FactoryRuntime,
    project: str,
    store: SqlAlchemyBetaFactoryStore,
    clock: FakeClock,
) -> None:
    clock.now = time.time()
    sessions = runtime.conversation_store
    assert sessions is not None
    conversation = sessions.create_conversation(project_id=project)
    captured = []
    for index in range(2):
        sessions.append(
            conversation.id,
            [
                NewConversationItem(
                    type="message",
                    response_id=f"turn-{index}",
                    data=MessageData(
                        role="user", content=[{"type": "input_text", "text": "Continue"}]
                    ),
                )
            ],
        )
        snapshot = sessions.get_conversation(conversation.id)
        assert snapshot is not None
        captured.append(SessionTurnEnd(snapshot, None, "completed"))
    # Both callbacks arrive after the second turn, with their original boundaries.
    for event in [captured[1], captured[0], captured[1], captured[0]]:
        usage.record_turn_end(runtime, event)
    result = usage.telemetry(store, project, now=clock.now)
    assert result["counts"] == {"turn.ended": 2}


@pytest.mark.parametrize(
    "ids,timestamp",
    [([], None), (["invalid"], None), (["0" * 32], -1), (["0" * 32], True)],
)
def test_invalid_stable_event_inputs_are_refused(
    store: SqlAlchemyBetaFactoryStore, project: str, ids: list[str], timestamp: Any
) -> None:
    with pytest.raises(BetaStoreError):
        store.append_events(project, "usage", [{"v": 1}], event_ids=ids, created_at=timestamp)


@pytest.mark.parametrize("days", [0, 31, -1, True, 1.5])
def test_window_bounds_reject_invalid_days_before_query(
    store: SqlAlchemyBetaFactoryStore, project: str, days: Any
) -> None:
    with recorded_statements(engines=[store._engine]) as statements:
        with pytest.raises(BetaStoreError):
            usage.telemetry(store, project, days)
    assert statements == []


def test_window_counts_page_budget_and_unknown_versions(
    store: SqlAlchemyBetaFactoryStore,
    project: str,
    runtime: FactoryRuntime,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime.record_usage("ticket.filed", project_id=project)
    clock.now += 86_400
    runtime.record_usage("turn.ended", project_id=project)
    assert usage.telemetry(store, project, days=1, now=clock.now)["counts"] == {"turn.ended": 1}
    assert usage.telemetry(store, project, days=2, now=clock.now)["counts"] == {
        "ticket.filed": 1,
        "turn.ended": 1,
    }
    with store._engine.begin() as connection:
        connection.execute(
            sa.insert(SqlBetaFactoryEvent).values(
                workspace_id=0,
                project_id=project,
                stream=usage.EVENT_STREAMS["usage"].code,
                day=day_of(clock.now),
                id="f" * 32,
                payload=sa.bindparam("damaged", type_=sa.LargeBinary),
                created_at=int(clock.now),
            ),
            {"damaged": b"not-an-envelope"},
        )
    damaged = usage.telemetry(store, project, now=clock.now)
    assert damaged["counts"] == {"ticket.filed": 1, "turn.ended": 1}
    assert damaged["reasons"] == ["lossy_collection", "unreadable_events"]
    store.append_events(project, "usage", [{"v": 2, "name": "ticket.filed"}])
    store.append_events(project, "usage", [{"v": 1, "name": "unknown"}])
    assert usage.telemetry(store, project, now=clock.now)["reasons"] == [
        "lossy_collection",
        "unreadable_events",
    ]
    for index in range(205):
        clock.now += 1
        runtime.record_usage("ticket.filed", project_id=project)
    pages = []
    read_events = store.read_events

    def record_pages(*args: Any, **kwargs: Any) -> Any:
        page = read_events(*args, **kwargs)
        pages.append(page)
        return page

    with monkeypatch.context() as recorded:
        recorded.setattr(store, "read_events", record_pages)
        complete = usage.telemetry(store, project, now=clock.now)
    assert len(pages) == 3
    assert pages[-1].next_cursor is None and pages[-1].unreadable == 1
    assert complete["counts"] == {"ticket.filed": 206, "turn.ended": 1}
    assert complete["reasons"] == ["lossy_collection", "unreadable_events"]
    monkeypatch.setattr(usage, "TELEMETRY_MAX_PAGES", 2)
    with recorded_statements(engines=[store._engine]) as statements:
        result = usage.telemetry(store, project, now=clock.now)
    assert len([statement for statement in statements if "SELECT" in statement]) == 2
    assert sum(result["counts"].values()) == 198
    assert result["reasons"] == ["lossy_collection", "unreadable_events", "scan_limit"]
    assert all("LIMIT" in statement for statement in statements if "SELECT" in statement)
    today = day_of(clock.now)
    assert result["by_day"] == [
        {"day": day, "counts": {}} for day in range(today - 6, today - 1)
    ] + [
        {"day": today - 1, "counts": {"ticket.filed": 1}},
        {"day": today, "counts": {"ticket.filed": 196, "turn.ended": 1}},
    ]


def test_expired_and_future_stable_events_are_dropped(
    store: SqlAlchemyBetaFactoryStore, project: str, clock: FakeClock
) -> None:
    for timestamp in [int(clock.now) - 30 * 86_400, int(clock.now) + 86_400]:
        assert (
            store.append_events(
                project, "usage", [{"v": 1}], event_ids=[uuid.uuid4().hex], created_at=timestamp
            )
            == 0
        )
    oldest = (day_of(clock.now) - usage.USAGE_DAYS_MAX + 1) * 86_400
    assert (
        store.append_events(
            project, "usage", [{"v": 1}], event_ids=[uuid.uuid4().hex], created_at=oldest
        )
        == 1
    )
