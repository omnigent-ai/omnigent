"""KPI calculations from bounded sources and reconciliation of daily cost attribution."""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import Iterator
from dataclasses import replace
from typing import Any

import pytest
import sqlalchemy as sa
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from omnigent.db import envelope
from omnigent.db.beta_factory_models import SqlBetaFactoryDoc
from omnigent.db.envelope import EnvelopeCipherUnavailableError
from omnigent.factory import tickets as ticket_api
from omnigent.factory.access import FactoryCaller
from omnigent.factory.beta import cleanup, kinds, kpi_values, kpis, pr_metrics
from omnigent.factory.beta.cost import total_key
from omnigent.factory.beta.kpi_models import SetProjectKpis
from omnigent.factory.beta.kpi_values import DAY, attribution, values
from omnigent.factory.beta.routes import BetaGate, BetaRoute
from omnigent.factory.beta.store import (
    BetaCapError,
    BetaStoreError,
    Page,
    SqlAlchemyBetaFactoryStore,
    day_of,
)
from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.ticket_store import EventActor
from omnigent.server.auth import LEVEL_MANAGE
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
from tests.db.test_envelope import _BatchCipher
from tests.factory._beta_helpers import FakeClock, opt_in_runtime

NOW = 1_800_000_000
TODAY = day_of(NOW)
OPEN = {"id": "open", "name": "Open", "is_complete": False}
REVIEW = {"id": "review", "name": "Review", "is_complete": False}
DONE = {"id": "done", "name": "Done", "is_complete": True, "outcome": "done"}
CANCELLED = {"id": "cancelled", "name": "Cancelled", "is_complete": True, "outcome": "cancelled"}

REFRESH = {
    "v": 1,
    "complete": True,
    "generation": "f" * 32,
    "refreshed_at": NOW,
    "count": 4,
}


@pytest.fixture
def runtime(
    db_uri: str, project: str, store: SqlAlchemyBetaFactoryStore
) -> Iterator[FactoryRuntime]:
    with opt_in_runtime(db_uri, project, store) as factory:
        yield factory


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


@pytest.mark.parametrize("change", ["stable", "pending", "replaced", "legacy", "invalid", "gate"])
def test_merged_snapshot_excludes_undated_and_unfinished_refresh(
    runtime: FactoryRuntime, project: str, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    define(runtime, project, "merged_prs")
    assert values(runtime, project, now=NOW)["kpis"][0]["status"] == "unavailable"
    runtime.beta.put_doc(project, "merged_prs_refresh", "refresh", {"v": 1, "complete": False})
    assert values(runtime, project, now=NOW)["kpis"][0]["value"] is None
    for index, at in enumerate((None, (TODAY - 1) * DAY, TODAY * DAY, (TODAY - 9) * DAY)):
        url = f"https://github.com/example/repo/pull/{index + 1}"
        runtime.beta.put_doc(
            project,
            "merged_prs",
            pr_metrics.pr_key(url),
            {
                "v": 1,
                "url": url,
                "merged_at": at,
                "session_id": None,
                "ticket_ids": [],
                "ticket_count": 0,
            },
        )
    marker = dict(REFRESH)
    if change == "legacy":
        marker.pop("generation")
    elif change == "invalid":
        marker["generation"] = "invalid"
    runtime.beta.put_doc(project, "merged_prs_refresh", "refresh", marker)
    read = runtime.beta.list_docs

    def interleaved(*args: Any, **kwargs: Any) -> Any:
        if kwargs.get("kind") == "merged_prs" and change == "gate":
            # The cached gate reopens before a second marker read could notice it.
            with monkeypatch.context() as patch:
                patch.setattr(runtime.beta, "_gate", lambda _: False)
                return read(*args, **kwargs)
        if kwargs.get("kind") == "merged_prs" and change in {"pending", "replaced"}:
            # Replacement can complete in the same second; only its generation differs.
            runtime.beta.put_doc(
                project,
                "merged_prs_refresh",
                "refresh",
                {**REFRESH, "generation": "e" * 32, "complete": change == "replaced"},
            )
            runtime.beta.delete_doc(
                project, "merged_prs", pr_metrics.pr_key("https://github.com/example/repo/pull/2")
            )
        return read(*args, **kwargs)

    monkeypatch.setattr(runtime.beta, "list_docs", interleaved)
    if change == "gate":
        with pytest.raises(BetaStoreError, match="Factory is off"):
            values(runtime, project, now=NOW)
        marker_doc = runtime.beta.get_doc(project, "merged_prs_refresh", "refresh")
        assert marker_doc is not None and marker_doc.payload["complete"] is True
        return
    result = values(runtime, project, now=NOW)
    row = result["kpis"][0]
    if change == "stable":
        assert row["value"] == row["trend"]["value"] == 1
    else:
        assert row["value"] is row["trend"]["value"] is None
        assert row["status"] == row["trend"]["status"] == "unavailable"
        assert row["unavailable_reason"]
        assert all(point["value"] is None for point in row["by_day"] + row["trend"]["by_day"])
        assert not (result["merged_prs_refresh"] or {}).get("complete")


def test_unavailable_metrics_and_unmeasured_definitions(
    runtime: FactoryRuntime, project: str
) -> None:
    define(runtime, project, "changes_landed", "daily_active_humans", "none")
    rows = values(runtime, project, now=NOW)["kpis"]
    assert [row["status"] for row in rows] == ["unavailable", "unavailable", "not_measured"]
    assert all(row["unavailable_reason"] for row in rows[:2])
    assert rows[2]["trend"] is None
    revision = kpis.current(runtime, project)["revision"]
    runtime.beta.delete_doc(project, "kpi_rev", str(revision))
    assert kpis.current(runtime, project)["readable"] is False
    result = values(runtime, project, now=NOW)
    assert result["kpis"] == []
    assert result["partial"] is True and result["skipped"] == 1
    assert result["skipped_by_source"] == {"kpi_rev": 1}


def product_assigned_ticket(
    runtime: FactoryRuntime, project: str, monkeypatch: pytest.MonkeyPatch, assignee: str
) -> str:
    entity = runtime.project(project)
    assert entity is not None
    caller = FactoryCaller(None, entity, LEVEL_MANAGE)
    monkeypatch.setattr("omnigent.factory.ticket_store.now_epoch", lambda: (TODAY - 3) * DAY)
    identifier = ticket_api.create_ticket(
        runtime,
        caller,
        title="Ship assigned work",
        labels=[{"key": "assignee", "value": assignee}],
    )["id"]
    for at, stage in (
        ((TODAY - 2) * DAY, "done"),
        ((TODAY - 2) * DAY + 1, "open"),
        ((TODAY - 1) * DAY, "done"),
    ):
        monkeypatch.setattr("omnigent.factory.ticket_store.now_epoch", lambda at=at: at)
        ticket_api.update_ticket(runtime, caller, identifier, stage_id=stage)
    return identifier


@pytest.mark.parametrize("lead", [False, True])
def test_role_values_use_assigned_tickets_and_role_roots(
    runtime: FactoryRuntime, project: str, monkeypatch: pytest.MonkeyPatch, lead: bool
) -> None:
    role = (
        runtime.identities.get_identity(project, LEAD_IDENTITY_UUID)
        if lead
        else runtime.identities.create_identity(project, actor_user_id=None, name="Builder")
    )
    assert role is not None
    identifier = product_assigned_ticket(runtime, project, monkeypatch, role.name)
    stored = runtime.tickets.get_ticket(project, identifier)
    assert (
        stored is not None and {"key": "assignee", "value": f"identity:{role.id}"} in stored.labels
    )
    ticket(runtime, project, monkeypatch, [((TODAY - 2) * DAY, OPEN), ((TODAY - 1) * DAY, DONE)])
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
    define(
        runtime,
        project,
        "tickets_shipped",
        "rework_tickets",
        "time_to_merged_median_hours",
        "time_to_merged_p90_hours",
        "spend_usd",
        "spend_per_finished_ticket_usd",
        identity_id=role.id,
    )
    read_tickets = runtime.tickets.list_tickets
    scans = []

    def counted_tickets(*args: Any, **kwargs: Any) -> Any:
        scans.append(kwargs)
        return read_tickets(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(runtime.tickets, "list_tickets", counted_tickets)
        result = values(runtime, project, identity_id=role.id, now=NOW)
    assert len(scans) == 1
    if lead:
        assert values(runtime, project, identity_id="orchestrator", now=NOW) == result
    assert [row["value"] for row in result["kpis"]] == [1, 1, 48, 48, 2, 2]
    runtime.beta.put_doc(project, "merged_prs_refresh", "refresh", REFRESH)
    runtime.beta.put_doc(
        project,
        "merged_prs",
        pr_metrics.pr_key("https://github.com/example/repo/pull/1"),
        {
            "v": 1,
            "url": "https://github.com/example/repo/pull/1",
            "merged_at": (TODAY - 1) * DAY,
            "session_id": root.id,
            "ticket_ids": [],
            "ticket_count": 0,
        },
    )
    define(runtime, project, "merged_prs", identity_id=role.id)
    result = values(runtime, project, identity_id=role.id, now=NOW)
    if lead:
        assert values(runtime, project, identity_id="orchestrator", now=NOW) == result
    assert result["kpis"][0]["value"] == 1
    assert result["role_scope"]
    assert result["partial"] is False and result["skipped"] == 0
    assert result["skipped_by_source"] == {}


@pytest.mark.parametrize("proven_by", [None, "ticket", "session"])
def test_role_values_do_not_treat_the_ticket_sample_as_exhaustive(
    runtime: FactoryRuntime, project: str, monkeypatch: pytest.MonkeyPatch, proven_by: str | None
) -> None:
    role = runtime.identities.create_identity(project, actor_user_id=None, name="Builder")
    sample = [
        ticket(runtime, project, monkeypatch, [((TODAY - 1) * DAY, DONE)]) for _ in range(20)
    ]
    assigned = product_assigned_ticket(runtime, project, monkeypatch, role.name)
    root = runtime.conversation_store.create_conversation(
        project_id=project, labels={PROJECT_IDENTITY_LABEL_KEY: role.id}
    )
    runtime.beta.put_doc(project, "merged_prs_refresh", "refresh", REFRESH)
    runtime.beta.put_doc(
        project,
        "merged_prs",
        pr_metrics.pr_key("https://github.com/example/repo/pull/1"),
        {
            "v": 1,
            "url": "https://github.com/example/repo/pull/1",
            "merged_at": (TODAY - 1) * DAY,
            "ticket_ids": [assigned, *sample[:19]] if proven_by == "ticket" else sample,
            "ticket_count": 21,
            "session_id": root.id if proven_by == "session" else None,
        },
    )
    define(runtime, project, "merged_prs")
    assert values(runtime, project, now=NOW)["kpis"][0]["value"] == 1
    define(runtime, project, "merged_prs", identity_id=role.id)
    row = values(runtime, project, identity_id=role.id, now=NOW)["kpis"][0]
    if proven_by:
        assert row["value"] == row["trend"]["value"] == 1
        assert row["status"] == "met"
    else:
        assert row["value"] is row["trend"]["value"] is None
        assert row["status"] == row["trend"]["status"] == "unavailable"
        assert "sample" in row["unavailable_reason"].lower()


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
    runtime.tickets.link_session(project, first, linked.id)
    runtime.tickets.link_session(project, second, linked.id)
    runtime.beta.add_to_totals(
        project,
        "cost_day",
        {
            total_key(TODAY, root.id): 10,
            total_key(TODAY, linked.id): 5,
            total_key(TODAY, uuid.uuid4().hex): 7,
        },
        field="micros",
    )
    result = attribution(runtime, project, days=1, now=NOW)
    assert result["total_micros"] == 22
    assert result["by_role"] == [{"identity_id": "a" * 32, "micros": 10}]
    assert result["unattributed_role_micros"] == 12
    amounts = {row["ticket_id"]: row["micros"] for row in result["by_ticket"]}
    # Activity splits 10 as 7/3. Two equally weighted fallback links split 5
    # as 2/3, with the remainder going to the lexicographically larger ID.
    fallback = {first: 2, second: 2}
    fallback[max(first, second)] += 1
    assert amounts == {first: 7 + fallback[first], second: 3 + fallback[second]}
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

    # The budget covers lifetime history, even when none falls in this window.
    monkeypatch.setattr(kpi_values, "SOURCE_MAX", 2)
    monkeypatch.setattr(kpi_values, "EVENT_MAX", 1)
    define(runtime, project, "tickets_shipped")
    with pytest.raises(kpi_values.KpiHistoryLimitError, match="full history is too large"):
        values(runtime, project, days=1, now=NOW)
    runtime.beta.add_to_totals(
        project, "cost_day", {total_key(TODAY, "a" * 32): 1}, field="micros"
    )
    with pytest.raises(kpi_values.KpiHistoryLimitError, match="full history is too large"):
        attribution(runtime, project, days=1, now=NOW)

    # Exercise both actual route boundaries and their normal cap mapping.
    app = FastAPI()
    app.state.factory = runtime
    router = APIRouter(route_class=BetaRoute)
    kpi_values.add_routes(router, BetaGate(None))
    app.include_router(router)
    runtime.beta.add_to_totals(
        project,
        "cost_day",
        {total_key(day_of(kpi_values.time.time()), "a" * 32): 1},
        field="micros",
    )
    paths = [
        f"/v1/projects/{project}/kpis/values",
        f"/v1/projects/{project}/factory/beta/spend/attribution",
    ]
    with TestClient(app) as client:
        for path in paths:
            response = client.get(path, params={"days": 1})
            assert response.status_code == 409
            assert response.json() == {
                "error": {
                    "code": "kpi_history_limit",
                    "message": "This project's full history is too large for KPI values yet.",
                }
            }
        # A different cap retains its existing public error code.
        monkeypatch.setattr(kpi_values, "EVENT_MAX", 10_000)
        monkeypatch.setattr(kpi_values, "SOURCE_MAX", 1)
        response = client.get(paths[0])
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "conflict"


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


@pytest.mark.parametrize(
    "kind,role_scope",
    [("cost_day", False), ("merged_prs", False), ("merged_prs", True), ("stage_moves", False)],
)
def test_document_sources_skip_damage_and_new_versions(
    runtime: FactoryRuntime,
    project: str,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    role_scope: bool,
) -> None:
    role = (
        runtime.identities.create_identity(project, actor_user_id=None, name="Builder")
        if role_scope
        else None
    )
    root = (
        runtime.conversation_store.create_conversation(
            project_id=project, labels={PROJECT_IDENTITY_LABEL_KEY: role.id}
        )
        if role
        else None
    )
    # One-row pages force the reader to advance even when a whole page is unreadable.
    monkeypatch.setattr(kpi_values, "PAGE_MAX", 1)
    if kind == "cost_day":
        keys = [total_key(TODAY - 1, character * 32) for character in ("1", "2", "3")]
        payload = {"v": 1, "micros": 1_000_000}
        metric = "spend_usd"
    elif kind == "merged_prs":
        urls = [f"https://github.com/example/repo/pull/{index}" for index in (1, 2, 3)]
        keys = [pr_metrics.pr_key(url) for url in urls]
        payload = {
            "v": 1,
            "url": urls[2],
            "merged_at": (TODAY - 1) * DAY,
            "session_id": root.id if root else None,
            "ticket_ids": [],
            "ticket_count": 0,
        }
        metric = "merged_prs"
        runtime.beta.put_doc(project, "merged_prs_refresh", "refresh", REFRESH)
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
    malformed = []
    if kind == "merged_prs":
        malformed = [
            {"session_id": "not-a-uuid"},
            {"ticket_ids": ["not-a-uuid"], "ticket_count": 1},
            {"url": "https://github.com/example/repo/pull/03"},
            {"url": "https://github.com/example/repo/pull/3"},
            {"ticket_count": True},
            {"ticket_count": -1},
            {"ticket_ids": ["a" * 32], "ticket_count": 0},
        ]
        for index, changes in enumerate(malformed, 10):
            url = f"https://github.com/example/repo/pull/{index}"
            runtime.beta.put_doc(
                project, kind, pr_metrics.pr_key(url), {**payload, "url": url, **changes}
            )
        # A supported version with missing required fields must be rejected too.
        runtime.beta.put_doc(project, kind, "f" * 32, {"v": 1, "merged_at": (TODAY - 1) * DAY})
        malformed.append({})
    expected_skips = 2 + len(malformed)
    if role_scope:
        assert role is not None and root is not None
        define(runtime, project, metric, identity_id=role.id)
        hydrate = runtime.conversation_store.get_conversations
        hydrated = []

        def checked_hydration(ids: Any, **kwargs: Any) -> Any:
            hydrated.extend(ids)
            assert all(
                len(identifier) == 32 and uuid.UUID(identifier).hex == identifier
                for identifier in ids
            )
            return hydrate(ids, **kwargs)

        monkeypatch.setattr(runtime.conversation_store, "get_conversations", checked_hydration)
        result = values(runtime, project, identity_id=role.id, now=NOW)
        assert result["kpis"][0]["value"] == 1
        assert hydrated == [root.id]
    else:
        result = values(runtime, project, now=NOW)
        assert result["kpis"][0]["value"] == 1
    assert result["partial"] is True and result["skipped"] == expected_skips
    assert result["skipped_by_source"] == {kind: expected_skips}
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
    runtime.beta.put_doc(project, "merged_prs_refresh", "refresh", REFRESH)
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
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(kpi_values, "PAGE_MAX", 1)
    calls = []

    def unreadable_page(**kwargs: Any) -> Page[Any]:
        calls.append(kwargs)
        return Page([], next_cursor=str(len(calls)), unreadable=1)

    skipped: Counter[str] = Counter()
    with pytest.raises(BetaCapError):
        kpi_values._pages(unreadable_page, 2, skipped=skipped, source="records")
    assert len(calls) == 3
    assert all(call["limit"] == 1 for call in calls)
    assert skipped == {"records": 3}


def test_incomplete_ticket_history_does_not_hide_other_tickets(
    runtime: FactoryRuntime, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    moves = [((TODAY - 2) * DAY, OPEN), ((TODAY - 1) * DAY, DONE)]
    damaged = ticket(runtime, project, monkeypatch, moves)
    ticket(runtime, project, monkeypatch, moves)
    define(runtime, project, "tickets_shipped")
    read = runtime.tickets.list_events

    def missing_history(project_id: str, ticket_id: str, **kwargs: Any) -> Any:
        page = read(project_id, ticket_id, **kwargs)
        # An explicitly incomplete core ticket page has no beta unreadable count.
        return replace(page, items=[]) if ticket_id == damaged else page

    monkeypatch.setattr(runtime.tickets, "list_events", missing_history)
    result = values(runtime, project, now=NOW)
    assert result["kpis"][0]["value"] == 1
    assert result["partial"] is True and result["skipped"] == 1
    assert result["skipped_by_source"] == {"ticket_history": 1}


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
        runtime.beta.put_doc(project, "merged_prs_refresh", "refresh", REFRESH)
    else:
        runtime.beta.put_doc(project, "stage_moves", "a" * 32 + ":0", {"v": 1, "stage": OPEN})
    with monkeypatch.context() as patch:
        patch.delitem(envelope._ciphers, "factory")
        with pytest.raises(EnvelopeCipherUnavailableError):
            values(runtime, project, now=NOW)
        if metric == "spend_usd":
            with pytest.raises(EnvelopeCipherUnavailableError):
                attribution(runtime, project, days=2, now=NOW)
