"""KPI calculations from bounded sources and reconciliation of daily cost attribution."""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import Iterator
from dataclasses import replace
from typing import Any

import pytest
import sqlalchemy as sa

from omnigent.db import envelope
from omnigent.db.beta_factory_models import SqlBetaFactoryDoc
from omnigent.db.envelope import EnvelopeCipherUnavailableError
from omnigent.factory.beta import cleanup, kinds, kpi_values, kpis
from omnigent.factory.beta.cost import total_key
from omnigent.factory.beta.kpi_models import SetProjectKpis
from omnigent.factory.beta.kpi_values import DAY, attribution, values
from omnigent.factory.beta.store import (
    BetaCapError,
    BetaStoreError,
    Page,
    SqlAlchemyBetaFactoryStore,
    day_of,
)
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.ticket_store import EventActor
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.project_store.access import DefaultProjectAccessProvider
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests.db.test_envelope import _BatchCipher
from tests.factory._beta_helpers import FakeClock

NOW = 1_800_000_000
TODAY = day_of(NOW)
OPEN = {"id": "open", "name": "Open", "is_complete": False}
REVIEW = {"id": "review", "name": "Review", "is_complete": False}
DONE = {"id": "done", "name": "Done", "is_complete": True, "outcome": "done"}
CANCELLED = {"id": "cancelled", "name": "Cancelled", "is_complete": True, "outcome": "cancelled"}


@pytest.fixture
def runtime(
    db_uri: str, project: str, store: SqlAlchemyBetaFactoryStore
) -> Iterator[FactoryRuntime]:
    SqlAlchemyProjectStore(db_uri).create(project, "KPI values", None)
    factory = FactoryRuntime(
        db_uri,
        enabled_for=lambda _: True,
        access_provider=DefaultProjectAccessProvider(),
        conversation_store=SqlAlchemyConversationStore(db_uri),
    )
    factory.settings.update(project, actor_user_id=None, changes={"enabled": True})
    factory._stores["beta"] = store
    yield factory
    factory.close()


def define(
    runtime: FactoryRuntime,
    project: str,
    *metrics: str,
    identity_id: str | None = None,
    target: float = 1,
    direction: str = "at_least",
) -> None:
    definitions = [
        {
            "name": metric,
            "metric": metric,
            "why": "Measure useful progress.",
            "target": target,
            "direction": direction,
            **({"not_measured_reason": "No source yet."} if metric == "none" else {}),
        }
        for metric in metrics
    ]
    kpis.save(
        runtime,
        project,
        SetProjectKpis.model_validate({"kpis": definitions}),
        identity_id=identity_id,
    )


def ticket(
    runtime: FactoryRuntime,
    project: str,
    monkeypatch: pytest.MonkeyPatch,
    moves: list[tuple[int, dict[str, Any]]],
    *,
    session: str | None = None,
    labels: list[dict[str, str]] | None = None,
) -> str:
    # The ticket and its durable event snapshots share a deterministic clock.
    monkeypatch.setattr("omnigent.factory.ticket_store.now_epoch", lambda: moves[0][0])
    entity = runtime.tickets.create_ticket(
        project,
        title="Deliver a change",
        description="",
        stage_id=moves[0][1]["id"],
        labels=labels or [],
        actor=EventActor(session_id=session),
        payload={"stage": moves[0][1]},
    )
    previous = moves[0][1]
    for at, stage in moves[1:]:
        monkeypatch.setattr("omnigent.factory.ticket_store.now_epoch", lambda at=at: at)
        runtime.tickets.update_ticket(
            project,
            entity.id,
            actor=EventActor(session_id=session),
            stage_id=stage["id"],
            payload={"stage": stage, "previous_stage": previous},
        )
        previous = stage
    return entity.id


def test_ticket_metrics_deduplicate_reopens_cancelled_and_latency(
    runtime: FactoryRuntime, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    start = (TODAY - 3) * DAY
    ticket(
        runtime,
        project,
        monkeypatch,
        [
            (start, OPEN),
            (start + 3600, REVIEW),
            (start + 7200, OPEN),
            (start + DAY, DONE),
            (start + DAY + 60, OPEN),
            (start + 2 * DAY, DONE),
        ],
    )
    ticket(
        runtime,
        project,
        monkeypatch,
        [(start, OPEN), (start + 3600, DONE), (start + 7200, CANCELLED)],
    )
    ticket(runtime, project, monkeypatch, [(start, DONE)])
    define(
        runtime,
        project,
        "tickets_shipped",
        "rework_tickets",
        "time_to_merged_median_hours",
        "time_to_merged_p90_hours",
    )
    rows = {row["metric"]: row for row in values(runtime, project, now=NOW)["kpis"]}
    assert rows["tickets_shipped"]["value"] == 1
    assert rows["rework_tickets"]["value"] == 1
    assert rows["time_to_merged_median_hours"]["value"] == 48
    assert rows["time_to_merged_p90_hours"]["value"] == 48
    assert rows["time_to_merged_p90_hours"]["sample_size"] == 1
    # One ticket shipped on two days still counts once over the whole window.
    assert sum(row["value"] for row in rows["tickets_shipped"]["by_day"]) == 2


def test_spend_ratio_windows_and_target_trends(
    runtime: FactoryRuntime, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = uuid.uuid4().hex
    runtime.beta.add_to_totals(
        project,
        "cost_day",
        {
            total_key(TODAY - 1, root): 9_000_000,
            total_key(TODAY, root): 100_000_000,
            total_key(TODAY - 8, root): 7_000_000,
        },
        field="micros",
    )
    ticket(runtime, project, monkeypatch, [((TODAY - 2) * DAY, OPEN), ((TODAY - 1) * DAY, DONE)])
    define(
        runtime,
        project,
        "spend_usd",
        "spend_per_finished_ticket_usd",
        target=10,
        direction="at_most",
    )
    result = values(runtime, project, days=1, now=NOW)
    assert (result["first_day"], result["last_day"]) == (TODAY - 1, TODAY - 1)
    for row in result["kpis"]:
        assert row["value"] == 9
        assert row["status"] == row["trend"]["status"] == "met"
        assert row["trend"]["value"] == 9
        assert len(row["trend"]["by_day"]) == 7
    define(runtime, project, "spend_usd", target=8, direction="at_most")
    assert values(runtime, project, now=NOW)["kpis"][0]["status"] == "missed"
    define(runtime, project, "tickets_shipped", target=2)
    assert values(runtime, project, now=NOW)["kpis"][0]["status"] == "missed"


def test_nearest_rank_and_empty_samples(
    runtime: FactoryRuntime, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    start = (TODAY - 3) * DAY
    for hours in (1, 3, 9, 10):
        ticket(runtime, project, monkeypatch, [(start, OPEN), (start + hours * 3600, DONE)])
    define(runtime, project, "time_to_merged_median_hours", "time_to_merged_p90_hours")
    rows = values(runtime, project, now=NOW)["kpis"]
    assert [row["value"] for row in rows] == [6, 10]
    rows = values(runtime, project, days=1, now=NOW)["kpis"]
    assert all(row["value"] is None and row["status"] == "no_data" for row in rows)
    define(runtime, project, "spend_per_finished_ticket_usd")
    assert values(runtime, project, days=1, now=NOW)["kpis"][0]["status"] == "no_data"


def test_merged_snapshot_excludes_undated_and_unfinished_refresh(
    runtime: FactoryRuntime, project: str
) -> None:
    define(runtime, project, "merged_prs")
    assert values(runtime, project, now=NOW)["kpis"][0]["status"] == "unavailable"
    runtime.beta.put_doc(project, "merged_prs_refresh", "refresh", {"v": 1, "complete": False})
    assert values(runtime, project, now=NOW)["kpis"][0]["value"] is None
    for index, at in enumerate((None, (TODAY - 1) * DAY, TODAY * DAY, (TODAY - 9) * DAY)):
        runtime.beta.put_doc(project, "merged_prs", f"{index:032x}", {"v": 1, "merged_at": at})
    runtime.beta.put_doc(project, "merged_prs_refresh", "refresh", {"v": 1, "complete": True})
    assert values(runtime, project, now=NOW)["kpis"][0]["value"] == 1


def test_unavailable_metrics_and_unmeasured_definitions(
    runtime: FactoryRuntime, project: str
) -> None:
    define(runtime, project, "changes_landed", "daily_active_humans", "none")
    rows = values(runtime, project, now=NOW)["kpis"]
    assert [row["status"] for row in rows] == ["unavailable", "unavailable", "not_measured"]
    assert all(row["unavailable_reason"] for row in rows[:2])
    assert rows[2]["trend"] is None


def test_role_values_use_assigned_tickets_and_role_roots(
    runtime: FactoryRuntime, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    role = runtime.identities.create_identity(project, actor_user_id=None, name="Builder")
    for labels in ([], [{"key": "assignee", "value": role.name}]):
        ticket(
            runtime,
            project,
            monkeypatch,
            [((TODAY - 2) * DAY, OPEN), ((TODAY - 1) * DAY, DONE)],
            labels=labels or [],
        )
    root = runtime.conversation_store.create_conversation(
        project_id=project, labels={PROJECT_IDENTITY_LABEL_KEY: role.id}
    )
    runtime.beta.add_to_totals(
        project,
        "cost_day",
        {
            total_key(TODAY - 1, root.id): 2_000_000,
            total_key(TODAY - 1, uuid.uuid4().hex): 7_000_000,
        },
        field="micros",
    )
    pr_session = runtime.conversation_store.create_conversation(
        project_id=project, labels={PROJECT_IDENTITY_LABEL_KEY: role.id}
    )
    runtime.beta.put_doc(project, "merged_prs_refresh", "refresh", {"v": 1, "complete": True})
    runtime.beta.put_doc(
        project,
        "merged_prs",
        "a" * 32,
        {"v": 1, "merged_at": (TODAY - 1) * DAY, "session_id": pr_session.id},
    )
    define(runtime, project, "tickets_shipped", "spend_usd", "merged_prs", identity_id=role.id)
    result = values(runtime, project, identity_id=role.id, now=NOW)
    assert [row["value"] for row in result["kpis"]] == [1, 2, 1]
    assert result["role_scope"]
    assert result["partial"] is False and result["skipped"] == 0
    assert result["skipped_by_source"] == {}


def test_attribution_weights_activity_links_and_unknowns_exactly(
    runtime: FactoryRuntime, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    conversations = runtime.conversation_store
    root = conversations.create_conversation(
        project_id=project, labels={PROJECT_IDENTITY_LABEL_KEY: "a" * 32}
    )
    child = conversations.create_conversation(
        kind="sub_agent", parent_conversation_id=root.id, project_id=project
    )
    day = TODAY * DAY
    first = ticket(
        runtime, project, monkeypatch, [(day + 1, OPEN), (day + 2, REVIEW)], session=child.id
    )
    second = ticket(runtime, project, monkeypatch, [(day + 3, OPEN)], session=root.id)
    linked = conversations.create_conversation(project_id=project)
    runtime.tickets.link_session(project, second, linked.id)
    runtime.beta.add_to_totals(
        project,
        "cost_day",
        {
            total_key(TODAY, root.id): 10,
            total_key(TODAY, linked.id): 3,
            total_key(TODAY, uuid.uuid4().hex): 7,
        },
        field="micros",
    )
    result = attribution(runtime, project, days=1, now=NOW)
    assert result["total_micros"] == 20
    assert result["by_role"] == [{"identity_id": "a" * 32, "micros": 10}]
    assert result["unattributed_role_micros"] == 10
    amounts = {row["ticket_id"]: row["micros"] for row in result["by_ticket"]}
    assert amounts == {first: 7, second: 6}
    assert result["unattributed_ticket_micros"] == 7
    assert sum(amounts.values()) + result["unattributed_ticket_micros"] == result["total_micros"]
    assert (
        sum(row["micros"] for row in result["by_role"]) + result["unattributed_role_micros"]
        == result["total_micros"]
    )


@pytest.mark.parametrize("days", [0, 401, -1, True, 1.5])
def test_invalid_windows(runtime: FactoryRuntime, project: str, days: Any) -> None:
    for read in (values, attribution):
        with pytest.raises(BetaStoreError, match="days"):
            read(runtime, project, days=days, now=NOW)


def test_source_paging_caps_and_corrupt_rows(
    runtime: FactoryRuntime, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    define(runtime, project, "spend_usd")
    monkeypatch.setattr(kpi_values, "PAGE_MAX", 2)
    for index in range(5):
        runtime.beta.put_doc(
            project,
            "cost_day",
            total_key(TODAY - 1, f"root{index}"),
            {"v": 1, "micros": 1_000_000},
        )
    assert values(runtime, project, now=NOW)["kpis"][0]["value"] == 5
    monkeypatch.setattr(kpi_values, "SOURCE_MAX", 1)
    ticket(runtime, project, monkeypatch, [((TODAY - 1) * DAY, OPEN)])
    ticket(runtime, project, monkeypatch, [((TODAY - 1) * DAY, OPEN)])
    define(runtime, project, "tickets_shipped")
    with pytest.raises(BetaCapError):
        values(runtime, project, now=NOW)
    define(runtime, project, "spend_usd")
    runtime.beta.put_doc(
        project, "cost_day", total_key(TODAY - 1, "broken"), {"v": 1, "micros": "bad"}
    )
    result = values(runtime, project, now=NOW)
    assert result["kpis"][0]["value"] == 5
    assert result["partial"] is True
    assert result["skipped"] == 1
    assert result["skipped_by_source"] == {"cost_day": 1}


def test_cache_fallback_and_project_cleanup(
    runtime: FactoryRuntime, project: str, monkeypatch: pytest.MonkeyPatch, clock: FakeClock
) -> None:
    identifier = ticket(
        runtime, project, monkeypatch, [((TODAY - 2) * DAY, OPEN), ((TODAY - 1) * DAY, DONE)]
    )
    kpis.rebuild_stage_moves(runtime, project, identifier)
    define(runtime, project, "tickets_shipped", "spend_usd")
    runtime.beta.add_to_totals(
        project, "cost_day", {total_key(TODAY - 1, "root"): 1_000_000}, field="micros"
    )
    assert values(runtime, project, now=NOW)["kpis"][0]["value"] == 1
    read = runtime.tickets.list_events

    def missing_snapshot(*args: Any, **kwargs: Any) -> Any:
        page = read(*args, **kwargs)
        return replace(page, items=[replace(event, payload={}) for event in page.items])

    monkeypatch.setattr(runtime.tickets, "list_events", missing_snapshot)
    assert values(runtime, project, now=NOW)["kpis"][0]["value"] == 1
    assert cleanup.delete_project(runtime.beta, project, max_batches=20)
    assert values(runtime, project, now=clock.now)["kpis"] == []
    assert attribution(runtime, project, now=clock.now)["total_micros"] == 0
    for kind in ("kpi_rev", "kpi_head", "stage_moves", "cost_day"):
        assert runtime.beta.list_docs(project, kind).items == []


def test_completed_links_and_future_links_do_not_take_daily_spend(
    runtime: FactoryRuntime, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    conversations = runtime.conversation_store
    root = conversations.create_conversation(project_id=project)
    finished = ticket(
        runtime, project, monkeypatch, [((TODAY - 3) * DAY, OPEN), ((TODAY - 2) * DAY, DONE)]
    )
    runtime.tickets.link_session(project, finished, root.id)
    future = ticket(runtime, project, monkeypatch, [((TODAY + 1) * DAY, OPEN)])
    runtime.tickets.link_session(project, future, root.id)
    runtime.beta.add_to_totals(
        project, "cost_day", {total_key(TODAY, root.id): 11}, field="micros"
    )
    result = attribution(runtime, project, days=1, now=NOW)
    assert result["by_ticket"] == []
    assert result["unattributed_ticket_micros"] == 11


def test_missing_or_foreign_sessions_stay_unattributed(
    runtime: FactoryRuntime, project: str
) -> None:
    root = runtime.conversation_store.create_conversation(
        project_id=uuid.uuid4().hex, labels={PROJECT_IDENTITY_LABEL_KEY: "a" * 32}
    )
    runtime.beta.add_to_totals(
        project, "cost_day", {total_key(TODAY, root.id): 11}, field="micros"
    )
    result = attribution(runtime, project, days=1, now=NOW)
    assert result["by_role"] == result["by_ticket"] == []
    assert result["unattributed_role_micros"] == result["unattributed_ticket_micros"] == 11


@pytest.mark.parametrize("kind", ["cost_day", "merged_prs", "stage_moves"])
def test_document_sources_skip_damage_and_new_versions(
    runtime: FactoryRuntime, project: str, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    # One-row pages force the reader to advance even when a whole page is unreadable.
    monkeypatch.setattr(kpi_values, "PAGE_MAX", 1)
    if kind == "cost_day":
        keys = [total_key(TODAY - 1, character * 32) for character in ("1", "2", "3")]
        payload = {"v": 1, "micros": 1_000_000}
        metric = "spend_usd"
    elif kind == "merged_prs":
        keys = [character * 32 for character in ("1", "2", "3")]
        payload = {"v": 1, "merged_at": (TODAY - 1) * DAY}
        metric = "merged_prs"
        runtime.beta.put_doc(project, "merged_prs_refresh", "refresh", {"v": 1, "complete": True})
    else:
        identifier = ticket(
            runtime, project, monkeypatch, [((TODAY - 2) * DAY, OPEN), ((TODAY - 1) * DAY, DONE)]
        )
        keys = ["a" * 32 + ":0", "b" * 32 + ":0", identifier + ":1"]
        payload = {"v": 1, "stage": DONE, "kind": "updated", "created_at": (TODAY - 1) * DAY}
        metric = "tickets_shipped"
    define(runtime, project, metric)
    for key, version in zip(keys, (1, 2, 1), strict=True):
        runtime.beta.put_doc(project, kind, key, {**payload, "v": version})
    docs = SqlBetaFactoryDoc
    with runtime.beta._engine.begin() as connection:
        connection.execute(
            sa.update(docs)
            .where(
                docs.workspace_id == 0,
                docs.project_id == project,
                docs.kind == kinds.DOC_KINDS[kind].code,
                docs.doc_key == keys[0].encode(),
            )
            .values(payload=sa.type_coerce(b"damaged envelope", sa.LargeBinary))
        )
    result = values(runtime, project, now=NOW)
    assert result["kpis"][0]["value"] == 1
    assert result["partial"] is True and result["skipped"] == 2
    assert result["skipped_by_source"] == {kind: 2}
    if kind == "cost_day":
        spend = attribution(runtime, project, days=2, now=NOW)
        assert spend["total_micros"] == spend["unattributed_ticket_micros"] == 1_000_000
        assert spend["partial"] is True and spend["skipped"] == 2
        assert spend["skipped_by_source"] == {kind: 2}


@pytest.mark.parametrize("version", [None, 2])
def test_bad_refresh_marker_reports_a_skip_and_unavailable_value(
    runtime: FactoryRuntime, project: str, version: int | None
) -> None:
    define(runtime, project, "merged_prs")
    runtime.beta.put_doc(project, "merged_prs_refresh", "refresh", {"v": 1, "complete": True})
    payload = (
        {"v": version, "complete": True}
        if version is not None
        else sa.type_coerce(b"bad envelope", sa.LargeBinary)
    )
    docs = SqlBetaFactoryDoc
    with runtime.beta._engine.begin() as connection:
        connection.execute(
            sa.update(docs)
            .where(
                docs.workspace_id == 0,
                docs.project_id == project,
                docs.kind == kinds.DOC_KINDS["merged_prs_refresh"].code,
            )
            .values(payload=payload)
        )
    result = values(runtime, project, now=NOW)
    assert result["partial"] is True and result["skipped"] == 1
    assert result["skipped_by_source"] == {"merged_prs_refresh": 1}
    assert result["kpis"][0]["status"] == "unavailable"


def test_unreadable_rows_still_consume_the_source_budget(
    runtime: FactoryRuntime, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(kpi_values, "PAGE_MAX", 1)
    calls = []

    def unreadable_page(**kwargs: Any) -> Page[Any]:
        calls.append(kwargs)
        return Page([], next_cursor=str(len(calls)), unreadable=1)

    skipped: Counter[str] = Counter()
    with pytest.raises(BetaCapError):
        kpi_values._pages(unreadable_page, 2, skipped=skipped, source="ticket_events")
    assert len(calls) == 3
    assert all(call["limit"] == 1 for call in calls)
    assert skipped == {"ticket_events": 3}


def test_incomplete_ticket_history_does_not_hide_other_tickets(
    runtime: FactoryRuntime, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    moves = [((TODAY - 2) * DAY, OPEN), ((TODAY - 1) * DAY, DONE)]
    damaged = ticket(runtime, project, monkeypatch, moves)
    ticket(runtime, project, monkeypatch, moves)
    define(runtime, project, "tickets_shipped")
    read = runtime.tickets.list_events

    def missing_history(project_id: str, ticket_id: str, **kwargs: Any) -> Any:
        if ticket_id == damaged:
            return Page([], unreadable=2)
        return read(project_id, ticket_id, **kwargs)

    monkeypatch.setattr(runtime.tickets, "list_events", missing_history)
    result = values(runtime, project, now=NOW)
    assert result["kpis"][0]["value"] == 1
    assert result["partial"] is True and result["skipped"] == 3
    assert result["skipped_by_source"] == {"ticket_events": 2, "ticket_history": 1}


@pytest.mark.parametrize("metric", ["spend_usd", "merged_prs", "tickets_shipped"])
def test_source_cipher_outages_remain_failures(
    runtime: FactoryRuntime, project: str, monkeypatch: pytest.MonkeyPatch, metric: str
) -> None:
    monkeypatch.setitem(envelope._ciphers, "factory", _BatchCipher())
    define(runtime, project, metric)
    definitions = kpis.current(runtime, project)
    monkeypatch.setattr(kpis, "current", lambda *_args, **_kwargs: definitions)
    if metric == "spend_usd":
        runtime.beta.put_doc(
            project, "cost_day", total_key(TODAY - 1, "root"), {"v": 1, "micros": 1}
        )
    elif metric == "merged_prs":
        runtime.beta.put_doc(project, "merged_prs_refresh", "refresh", {"v": 1, "complete": True})
    else:
        runtime.beta.put_doc(project, "stage_moves", "a" * 32 + ":0", {"v": 1, "stage": OPEN})
    with monkeypatch.context() as patch:
        patch.delitem(envelope._ciphers, "factory")
        with pytest.raises(EnvelopeCipherUnavailableError):
            values(runtime, project, now=NOW)
        if metric == "spend_usd":
            with pytest.raises(EnvelopeCipherUnavailableError):
                attribution(runtime, project, days=2, now=NOW)
