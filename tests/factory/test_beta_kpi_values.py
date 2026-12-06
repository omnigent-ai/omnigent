"""KPI calculations from bounded sources and reconciliation of daily cost attribution."""

from __future__ import annotations

import base64
import json
import sys
import time
import uuid
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import replace
from functools import partial
from types import SimpleNamespace
from typing import Any

import pytest
import sqlalchemy as sa

from omnigent.db import envelope
from omnigent.db.beta_factory_models import SqlBetaFactoryDoc
from omnigent.db.db_models import DEFAULT_WORKSPACE_ID, current_workspace_id, workspace_scope
from omnigent.db.envelope import EnvelopeCipherUnavailableError
from omnigent.factory import tickets as ticket_api
from omnigent.factory.access import FactoryCaller
from omnigent.factory.beta import cleanup, kinds, kpi_values, kpis, pr_metrics
from omnigent.factory.beta.cost import total_key
from omnigent.factory.beta.kpi_models import ProjectKpi, SetProjectKpis
from omnigent.factory.beta.kpi_values import DAY, values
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
from tests._helpers.statements import recorded_statements
from tests.db.test_envelope import _BatchCipher
from tests.factory._beta_helpers import (
    URL,
    FakeClock,
    _session,
    opt_in_runtime,
    recorded_build_budget,
    snapshot_key,
)
from tests.factory._beta_helpers import finish_pr_refresh as refresh_pr_snapshot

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


def build_attribution(
    runtime: FactoryRuntime,
    project: str,
    *,
    days: int,
    now: float | None,
    before_step: Callable[[], None] | None = None,
    max_steps: int = 200,
) -> dict[str, Any]:
    """Drive the explicit refresh steps before a scenario reads its snapshot."""
    from omnigent.factory.beta.attribution_snapshot import refresh_snapshot

    for _ in range(max_steps):
        if before_step is not None:
            before_step()
        result = refresh_snapshot(runtime, project, days=days, now=now)
        if result["complete"]:
            return result
    pytest.fail("Attribution refresh did not finish")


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
    result = values(runtime, project, now=NOW)
    rows = {row["metric"]: row for row in result["kpis"]}
    assert rows["tickets_shipped"]["value"] == 1
    assert rows["rework_tickets"]["value"] == 1
    assert rows["time_to_merged_median_hours"]["value"] == 48
    assert rows["time_to_merged_p90_hours"]["value"] == 48
    assert rows["time_to_merged_p90_hours"]["sample_size"] == 1
    # One ticket shipped on two days still counts once over the whole window.
    assert sum(row["value"] for row in rows["tickets_shipped"]["by_day"]) == 2


def test_ticket_history_cache_reuses_invalidates_expires_and_refuses_oversized_fills(
    runtime: FactoryRuntime, project: str, monkeypatch: pytest.MonkeyPatch, clock: FakeClock
) -> None:
    monkeypatch.setattr(kpi_values, "time", SimpleNamespace(time=time.time, monotonic=clock))
    start = (TODAY - 3) * DAY
    identifier = ticket(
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
    define(runtime, project, "tickets_shipped")
    read = runtime.tickets.list_events
    reads: list[str] = []

    def read_history(project_id: str, ticket_id: str, **options: Any) -> Any:
        reads.append(ticket_id)
        return read(project_id, ticket_id, **options)

    monkeypatch.setattr(runtime.tickets, "list_events", read_history)
    result = values(runtime, project, now=NOW)
    assert len(reads) == 3
    cache = kpi_values._ticket_history_cache
    entries = cache.all_values()
    assert all(weight == kpi_values._history_size(events) for weight, events in entries)
    assert values(runtime, project, now=NOW) == result
    assert len(reads) == 3
    runtime.tickets.append_event(
        project, identifier, kind="comment", actor=EventActor(), payload={"text": "Activity"}
    )
    assert values(runtime, project, now=NOW) == result
    assert reads[3:] == [identifier]
    clock.now += kpi_values.HISTORY_CACHE_SECONDS + 1
    assert values(runtime, project, now=NOW) == result
    assert len(reads) == 7
    with monkeypatch.context() as patch:
        patch.setattr(kpi_values, "EVENT_MAX", 1)
        with pytest.raises(kpi_values.KpiHistoryLimitError):
            values(runtime, project, now=NOW)
    weights = sorted(weight for weight, _ in cache.all_values())
    clock.now += kpi_values.HISTORY_CACHE_SECONDS + 1
    with monkeypatch.context() as patch:
        sentinel = (kpi_values._history_size([]), [])
        limit = weights[-1] - 1
        assert sum(weights[:-1]) + sentinel[0] <= limit
        patch.setattr(kpi_values, "HISTORY_CACHE_BYTES", limit)
        bounded_cache = kpi_values._new_history_cache()
        patch.setattr(kpi_values, "_ticket_history_cache", bounded_cache)
        sentinel_key = (runtime.tickets, project, "retained", 0)
        with workspace_scope(7):
            bounded_cache[sentinel_key] = sentinel
        assert values(runtime, project, now=NOW) == result
        with workspace_scope(7):
            assert bounded_cache[sentinel_key] == sentinel
        assert bounded_cache._backing.currsize > sentinel[0]
        assert values(runtime, project, now=NOW) == result
        with workspace_scope(7):
            assert bounded_cache[sentinel_key] == sentinel
    assert len(reads) == 11 and reads[-1] == identifier


def test_ticket_history_cache_scopes_entries_and_bounds_weight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = [SimpleNamespace(payload={"text": "first"})]
    second = [SimpleNamespace(payload={"text": "other"})]
    weight = kpi_values._history_size(first)
    assert kpi_values._history_size(second) == weight
    monkeypatch.setattr(kpi_values, "HISTORY_CACHE_BYTES", 2 * weight)
    cache = kpi_values._new_history_cache()
    key = (object(), "project", "ticket", 1)
    with workspace_scope(1):
        cache[key] = (weight, first)
    with workspace_scope(2):
        assert cache.get(key) is None
        cache[key] = (weight, second)
        assert cache[key][1] is second
    with workspace_scope(1):
        assert cache[key][1] is first
    assert cache._backing.currsize == 2 * weight
    with workspace_scope(3):
        cache[key] = (weight, second)
    assert len(cache.all_values()) == 2
    assert sum(kpi_values._history_size(events) for _, events in cache.all_values()) == 2 * weight
    assert cache._backing.currsize == 2 * weight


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
    empty = values(runtime, project, days=1, now=(TODAY - 1) * DAY)["kpis"][1]
    assert empty["value"] is None and empty["status"] == "no_data"
    read = runtime.beta.list_docs
    for closed_source in ("cost_day", "stage_moves"):
        closed_reads = []

        def disabled_during_scan(
            *args: Any, source: str = closed_source, reads: list[str] = closed_reads, **kwargs: Any
        ) -> Any:
            if kwargs.get("kind", args[1] if len(args) > 1 else None) == source:
                reads.append(source)
                with monkeypatch.context() as patch:
                    patch.setattr(runtime.beta, "_gate", lambda _: False)
                    with recorded_statements(engines=[runtime.beta._engine]) as sql:
                        try:
                            return read(*args, **kwargs)
                        finally:
                            assert sql == []
            return read(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(runtime.beta, "list_docs", disabled_during_scan)
            with pytest.raises(BetaStoreError, match="Factory is off"):
                values(runtime, project, days=1, now=NOW)
            if closed_source == "cost_day":
                with pytest.raises(BetaStoreError, match="Factory is off"):
                    build_attribution(runtime, project, days=2, now=NOW)
        assert closed_reads
        assert values(runtime, project, days=1, now=NOW) == result
    define(runtime, project, "spend_usd", target=8, direction="at_most")
    assert values(runtime, project, now=NOW)["kpis"][0]["status"] == "missed"
    define(runtime, project, "tickets_shipped", target=2)
    assert values(runtime, project, now=NOW)["kpis"][0]["status"] == "missed"

    other_root = uuid.uuid4().hex
    define(runtime, project, "spend_usd", "spend_per_finished_ticket_usd")
    previous = (9_000_000, 0)
    for amounts in ((4, 4_996), (15_000, 0)):
        runtime.beta.add_to_totals(
            project,
            "cost_day",
            {
                total_key(TODAY - 1, key): amount - prior
                for key, amount, prior in zip((root, other_root), amounts, previous, strict=True)
            },
            field="micros",
        )
        # Sum integer micros before conversion; retain spend_usd's binary rounding at 0.015.
        for row in values(runtime, project, days=1, now=NOW)["kpis"]:
            assert row["value"] == row["trend"]["value"] == 0.01
            assert row["by_day"] == [{"day": TODAY - 1, "value": 0.01}]
        previous = amounts

    ticket(runtime, project, monkeypatch, [((TODAY - 2) * DAY, OPEN), ((TODAY - 1) * DAY, DONE)])
    runtime.beta.add_to_totals(
        project, "cost_day", {total_key(TODAY - 1, root): 9_999 - 15_000}, field="micros"
    )
    define(runtime, project, "spend_per_finished_ticket_usd", target=0, direction="at_most")
    ratio = values(runtime, project, days=1, now=NOW)["kpis"][0]
    assert ratio["value"] == ratio["trend"]["value"] == 0.00
    assert ratio["sample_size"] == ratio["trend"]["sample_size"] == 2
    assert ratio["status"] == ratio["trend"]["status"] == "met"
    assert ratio["trend"]["by_day"][-1] == {"day": TODAY - 1, "value": 0.00}
    assert ratio["by_day"] == [{"day": TODAY - 1, "value": 0.00}]
    assert values(runtime, project, days=7, now=NOW)["kpis"][0]["value"] == 0.00


def test_nearest_rank_and_empty_samples() -> None:
    day = TODAY - 1
    samples = [(day, str(index), hours) for index, hours in enumerate((1, 3, 9, 10))]
    for metric, expected in (("time_to_merged_median_hours", 6), ("time_to_merged_p90_hours", 10)):
        assert kpi_values._aggregate(metric, samples, day, day) == (expected, 4)
        assert kpi_values._aggregate(metric, samples, day + 1, day + 1) == (None, 0)
        definition = ProjectKpi.model_validate(
            {
                "name": metric,
                "metric": metric,
                "why": "Measure delivery time.",
                "target": 1,
                "direction": "at_least",
            }
        )
        assert kpi_values._status(definition, None, True) == "no_data"
    samples = [(day, str(hours), hours) for hours in range(11, 0, -1)]
    assert kpi_values._aggregate("time_to_merged_p90_hours", samples, day, day) == (10, 11)


@pytest.mark.parametrize(
    "change", ["stable", "building", "pending", "replaced", "legacy", "invalid", "gate"]
)
def test_merged_snapshot_excludes_undated_and_unfinished_refresh(
    runtime: FactoryRuntime, project: str, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    define(runtime, project, "merged_prs")
    assert values(runtime, project, now=NOW)["kpis"][0]["status"] == "unavailable"
    runtime.beta.put_doc(
        project,
        "merged_prs_refresh",
        "refresh",
        {"v": 1, "complete": False, "generation": REFRESH["generation"]},
    )
    assert values(runtime, project, now=NOW)["kpis"][0]["value"] is None
    for index, at in enumerate((None, (TODAY - 1) * DAY, TODAY * DAY, (TODAY - 9) * DAY)):
        url = f"https://github.com/example/repo/pull/{index + 1}"
        runtime.beta.put_doc(
            project,
            "merged_prs",
            snapshot_key(runtime.beta, project, pr_metrics.pr_key(url)),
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
    elif change == "building":
        marker.update(building=True, building_generation="e" * 32)
    runtime.beta.put_doc(project, "merged_prs_refresh", "refresh", marker)
    # Replaced and unfinished generations coexist with the served generation.
    url = "https://github.com/example/repo/pull/2"
    runtime.beta.put_doc(
        project,
        "merged_prs",
        f"{'e' * 32}:{pr_metrics.pr_key(url)}",
        {
            "v": 1,
            "url": url,
            "merged_at": (TODAY - 1) * DAY,
            "session_id": None,
            "ticket_ids": [],
            "ticket_count": 0,
        },
    )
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
                project,
                "merged_prs",
                f"{REFRESH['generation']}:{pr_metrics.pr_key(url)}",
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
    if change in {"stable", "building"}:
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
    assert kpis.current(runtime, project) == {"revision": 0, "kpis": []}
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
    runtime.beta.put_doc(project, "kpi_head", "project", {"v": 2, "revision": 1})
    assert kpis.current(runtime, project) == {
        "revision": None,
        "kpis": [],
        "readable": False,
        "unreadable_reason": "unsupported_head",
    }
    result = values(runtime, project, now=NOW)
    assert result["revision"] is None and result["kpis"] == []
    assert result["readable"] is False and result["unreadable_reason"] == "unsupported_head"
    assert result["partial"] is False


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
    define(runtime, project, "spend_usd", identity_id=role.id)
    ticket(runtime, project, monkeypatch, [((TODAY - 1) * DAY, OPEN)])
    scans.clear()
    with monkeypatch.context() as patch:
        patch.setattr(kpi_values, "SOURCE_MAX", 2)
        patch.setattr(runtime.tickets, "list_tickets", counted_tickets)
        spend_only = values(runtime, project, identity_id=role.id, now=NOW)
    assert scans == []
    assert spend_only["kpis"][0]["value"] == 2
    assert spend_only["partial"] is False
    runtime.beta.put_doc(project, "merged_prs_refresh", "refresh", REFRESH)
    runtime.beta.put_doc(
        project,
        "merged_prs",
        snapshot_key(
            runtime.beta, project, pr_metrics.pr_key("https://github.com/example/repo/pull/1")
        ),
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

    # The session supplies membership, and an unassigned ticket supplies the date.
    child_id = _session(runtime, project, parent_conversation_id=root.id)
    child = runtime.conversation_store.get_conversation(child_id)
    assert child is not None and child.root_conversation_id == root.id
    assert not child.labels.get(PROJECT_IDENTITY_LABEL_KEY)
    entity = runtime.project(project)
    assert entity is not None
    caller = FactoryCaller(None, entity, LEVEL_MANAGE)
    monkeypatch.setattr("omnigent.factory.ticket_store.now_epoch", lambda: (TODAY - 2) * DAY)
    unassigned = ticket_api.create_ticket(runtime, caller, title="Ship unassigned work")["id"]
    runtime.tickets.append_event(
        project,
        unassigned,
        kind="output",
        actor=EventActor(),
        payload={"type": "pull_request", "url": URL},
    )
    monkeypatch.setattr("omnigent.factory.ticket_store.now_epoch", lambda: (TODAY - 1) * DAY)
    ticket_api.update_ticket(runtime, caller, unassigned, stage_id="done")
    monkeypatch.setattr(
        pr_metrics, "time", SimpleNamespace(time=lambda: NOW, monotonic=time.monotonic)
    )
    refresh_pr_snapshot(runtime, entity)
    merged = runtime.beta.get_doc(
        project, "merged_prs", snapshot_key(runtime.beta, project, pr_metrics.pr_key(URL))
    )
    assert merged is not None
    merged_payload = pr_metrics._merged_pr(merged)
    assert merged_payload is not None and merged_payload["session_id"] == child_id
    assert merged_payload["ticket_ids"] == [unassigned]
    assert merged_payload["merged_at"] == (TODAY - 1) * DAY
    define(runtime, project, "merged_prs")
    assert values(runtime, project, now=NOW)["kpis"][0]["value"] == 1
    hydrate = runtime.conversation_store.get_conversations
    batches = []

    def hydrated(ids: Any, **kwargs: Any) -> Any:
        batches.append(list(ids))
        return hydrate(ids, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(runtime.conversation_store, "get_conversations", hydrated)
        scoped = values(runtime, project, identity_id=role.id, now=NOW)
    assert scoped["kpis"][0]["value"] == scoped["kpis"][0]["trend"]["value"] == 1
    assert batches == [[child_id], [root.id]]
    if lead:
        assert values(runtime, project, identity_id="orchestrator", now=NOW) == scoped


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
        snapshot_key(
            runtime.beta, project, pr_metrics.pr_key("https://github.com/example/repo/pull/1")
        ),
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
        project_id=project, labels={PROJECT_IDENTITY_LABEL_KEY: str(uuid.UUID("a" * 32))}
    )
    child = conversations.create_conversation(
        kind="sub_agent", parent_conversation_id=root.id, project_id=project
    )
    day = TODAY * DAY
    first = ticket(
        runtime, project, monkeypatch, [(day + 1, OPEN), (day + 2, REVIEW)], session=child.id
    )
    second = ticket(runtime, project, monkeypatch, [(day + 3, OPEN)], session=root.id)
    lead = conversations.create_conversation(
        project_id=project, labels={PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID}
    )
    linked = conversations.create_conversation(
        project_id=project, labels={PROJECT_IDENTITY_LABEL_KEY: "b" * 32}
    )
    runtime.tickets.link_session(project, first, linked.id)
    runtime.tickets.link_session(project, second, linked.id)
    runtime.beta.add_to_totals(
        project,
        "cost_day",
        {
            total_key(TODAY, root.id): 10,
            total_key(TODAY, lead.id): 4,
            total_key(TODAY, linked.id): 5,
            total_key(TODAY, uuid.uuid4().hex): 7,
        },
        field="micros",
    )
    build_attribution(runtime, project, days=1, now=NOW)
    result = kpi_values.attribution(runtime, project, dimension="ticket", days=1)
    assert result["total_micros"] == 26
    role_result = kpi_values.attribution(runtime, project, dimension="role", days=1)
    assert role_result["items"] == [
        {"identity_id": "a" * 32, "micros": 10},
        {"identity_id": "b" * 32, "micros": 5},
        {"identity_id": "orchestrator", "micros": 4},
    ]
    assert result["unattributed_role_micros"] == 7
    amounts = {row["ticket_id"]: row["micros"] for row in result["items"]}
    # Activity splits 10 as 7/3. Two equally weighted fallback links split 5
    # as 2/3, with the remainder going to the lexicographically larger ID.
    fallback = {first: 2, second: 2}
    fallback[max(first, second)] += 1
    assert amounts == {first: 7 + fallback[first], second: 3 + fallback[second]}
    assert result["unattributed_ticket_micros"] == 11
    assert sum(amounts.values()) + result["unattributed_ticket_micros"] == result["total_micros"]

    assert (
        sum(row["micros"] for row in role_result["items"]) + result["unattributed_role_micros"]
        == result["total_micros"]
    )


@pytest.mark.parametrize("days", [0, 401, -1, True, 1.5])
def test_invalid_windows(days: Any) -> None:
    with pytest.raises(BetaStoreError, match="days"):
        kpi_values._days(days, NOW)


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

    monkeypatch.setattr(kpi_values, "SOURCE_MAX", 2)
    read_links = runtime.tickets.ticket_sessions

    def excessive_links(*args: Any, **kwargs: Any) -> Any:
        raise BetaCapError("ticket links", 2)

    monkeypatch.setattr(runtime.tickets, "ticket_sessions", excessive_links)
    define(runtime, project, "tickets_shipped")
    assert values(runtime, project, now=NOW)["kpis"][0]["value"] == 0
    with pytest.raises(BetaCapError, match="ticket links"):
        build_attribution(runtime, project, days=2, now=NOW)
    monkeypatch.setattr(runtime.tickets, "ticket_sessions", read_links)

    # The budget covers lifetime history, even when none falls in this window.
    monkeypatch.setattr(kpi_values, "SOURCE_MAX", 2)
    monkeypatch.setattr(kpi_values, "EVENT_MAX", 1)
    define(runtime, project, "tickets_shipped")
    with pytest.raises(kpi_values.KpiHistoryLimitError, match="full history is too large"):
        values(runtime, project, days=1, now=NOW)
    runtime.beta.add_to_totals(
        project, "cost_day", {total_key(TODAY, "a" * 32): 1}, field="micros"
    )
    # Attribution traverses history in steps instead of using the values cap.
    build_attribution(runtime, project, days=1, now=NOW)
    assert (
        kpi_values.attribution(runtime, project, dimension="ticket", limit=1, days=1)[
            "total_micros"
        ]
        >= 1
    )


def test_stage_move_cache_fallback(
    runtime: FactoryRuntime, project: str, monkeypatch: pytest.MonkeyPatch, clock: FakeClock
) -> None:
    monkeypatch.setattr(kpi_values, "time", SimpleNamespace(time=time.time, monotonic=clock))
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

    clock.now += kpi_values.HISTORY_CACHE_SECONDS + 1
    monkeypatch.setattr(runtime.tickets, "list_events", missing_snapshot)
    assert values(runtime, project, now=NOW)["kpis"][0]["value"] == 1


@pytest.mark.parametrize("interruption", ["none", "replay", "legacy", "legacy-checkpoint"])
def test_completed_links_and_future_links_do_not_take_daily_spend(
    runtime: FactoryRuntime, project: str, monkeypatch: pytest.MonkeyPatch, interruption: str
) -> None:
    """Closed days stay excluded across reopening, checkpoint replay and staging upgrades."""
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
    included = []
    for offset in (-1, 0, 1):
        boundary_root = conversations.create_conversation(project_id=project)
        boundary_ticket = ticket(
            runtime,
            project,
            monkeypatch,
            [((TODAY - 1) * DAY, OPEN), (TODAY * DAY + offset, DONE)],
        )
        monkeypatch.setattr("omnigent.factory.ticket_store.now_epoch", lambda: TODAY * DAY - 60)
        runtime.tickets.link_session(project, boundary_ticket, boundary_root.id)
        runtime.beta.add_to_totals(
            project, "cost_day", {total_key(TODAY, boundary_root.id): 11}, field="micros"
        )
        if offset >= 0:
            included.append(boundary_ticket)
    from omnigent.factory.beta import attribution_snapshot as snapshots

    reopened_root = conversations.create_conversation(project_id=project)
    reopened = ticket(
        runtime,
        project,
        monkeypatch,
        [
            ((TODAY - 5) * DAY, OPEN),
            ((TODAY - 4) * DAY, DONE),
            ((TODAY - 1) * DAY, OPEN),
            (TODAY * DAY, DONE),
        ],
    )
    monkeypatch.setattr("omnigent.factory.ticket_store.now_epoch", lambda: (TODAY - 5) * DAY)
    runtime.tickets.link_session(project, reopened, reopened_root.id)
    runtime.beta.add_to_totals(
        project,
        "cost_day",
        {
            total_key(TODAY - offset, reopened_root.id): amount
            for offset, amount in enumerate((11, 7, 5, 3, 2))
        },
        field="micros",
    )
    if interruption != "none":
        name = f"spend:{current_workspace_id()}:{project}"
        first = snapshots.refresh_snapshot(runtime, project, days=5, now=NOW)
        assert first["progress"]["phase"] == "events"
        with workspace_scope(DEFAULT_WORKSPACE_ID):
            before = runtime.beta.acquire_lease(name, "inspect", 60)
            runtime.beta.release_lease(name, "inspect")
        progressed = snapshots.refresh_snapshot(runtime, project, days=5, now=NOW)
        if interruption == "legacy-checkpoint":
            for _ in range(20):
                if progressed["progress"]["phase"] == "switch":
                    break
                progressed = snapshots.refresh_snapshot(runtime, project, days=5, now=NOW)
            else:
                pytest.fail("The build did not reach publication")
            # A v1 build may have frozen every allocation before an upgrade.
            with workspace_scope(DEFAULT_WORKSPACE_ID):
                before = runtime.beta.acquire_lease(name, "inspect", 60)
                runtime.beta.release_lease(name, "inspect")
            assert before is not None
            before["v"] = 1
        key = f"{first['building_generation']}:c:{reopened}"
        row = runtime.beta.get_doc(project, snapshots.ROWS_KIND, key)
        assert row is not None and row.payload["complete"]
        if interruption == "legacy":
            runtime.beta.put_doc(
                project,
                snapshots.ROWS_KIND,
                key,
                {
                    "v": 1,
                    "applied": row.payload["applied"],
                    "at": row.payload["at"],
                    "complete": True,
                },
            )
        # Simulate rows committed just before the events checkpoint was lost.
        if interruption == "replay":
            assert before is not None
            before["ticket"] = reopened
            before["ticket_after"] = f"{(TODAY - 5) * DAY}:{reopened}"
        with workspace_scope(DEFAULT_WORKSPACE_ID):
            assert runtime.beta.acquire_lease(name, "rewind", 60, state=before) is not None
            runtime.beta.release_lease(name, "rewind")
        if interruption == "replay":
            # Stop after replaying the older open, before the newer completion.
            with monkeypatch.context() as patch:
                patch.setattr(snapshots, "STEP_READ_MAX", 24)
                snapshots.refresh_snapshot(runtime, project, days=5, now=NOW)
            unchanged = runtime.beta.get_doc(project, snapshots.ROWS_KIND, key)
            assert unchanged is not None and unchanged.payload == row.payload
        elif interruption == "legacy":
            with pytest.raises(snapshots.SnapshotUnavailable, match="building snapshot"):
                snapshots.refresh_snapshot(runtime, project, days=5, now=NOW)
            head = runtime.beta.get_doc(project, snapshots.HEAD_KIND, "5")
            assert head is not None and head.payload.get("building_generation") is None
        elif interruption == "legacy-checkpoint":
            recovered = snapshots.refresh_snapshot(runtime, project, days=5, now=NOW)
            assert recovered["generation"] is None
            assert recovered["building_generation"] != first["building_generation"]
    build_attribution(runtime, project, days=5, now=NOW)
    result = kpi_values.attribution(runtime, project, dimension="ticket", days=5)
    expected = dict.fromkeys(included, 11)
    expected[reopened] = 20
    assert result["items"] == [
        {"ticket_id": key, "micros": amount} for key, amount in sorted(expected.items())
    ]
    assert result["total_micros"] == 72
    assert result["unattributed_ticket_micros"] == 30


def test_missing_or_foreign_sessions_stay_unattributed(
    runtime: FactoryRuntime, project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = runtime.conversation_store.create_conversation(
        project_id=project, labels={PROJECT_IDENTITY_LABEL_KEY: "a" * 32}
    )
    child = runtime.conversation_store.create_conversation(
        kind="sub_agent", parent_conversation_id=root.id, project_id=project
    )
    ticket(runtime, project, monkeypatch, [(TODAY * DAY, OPEN)], session=child.id)
    assert runtime.conversation_store.set_conversation_project(root.id, uuid.uuid4().hex)
    assert runtime.conversation_store.get_conversation(child.id).project_id == project
    runtime.beta.add_to_totals(
        project,
        "cost_day",
        {
            total_key(TODAY, root.id): 11,
            total_key(TODAY, uuid.uuid4().hex): 7,
            total_key(TODAY, "opaque-root"): 13,
        },
        field="micros",
    )
    hydrated = []
    hydrate = runtime.conversation_store.get_conversations

    def track_hydration(ids: Any, **kwargs: Any) -> Any:
        hydrated.extend(ids)
        return hydrate(ids, **kwargs)

    monkeypatch.setattr(runtime.conversation_store, "get_conversations", track_hydration)
    build_attribution(runtime, project, days=1, now=NOW)
    result = kpi_values.attribution(runtime, project, dimension="ticket", days=1)
    assert result["items"] == []
    assert kpi_values.attribution(runtime, project, dimension="role", days=1)["items"] == []
    assert (
        result["total_micros"]
        == result["unattributed_role_micros"]
        == result["unattributed_ticket_micros"]
        == 31
    )
    assert "opaque-root" not in hydrated
    assert result["partial"] is False


@pytest.mark.parametrize(
    "kind,role_scope",
    [
        ("cost_day", False),
        ("cost_day", True),
        ("merged_prs", False),
        ("merged_prs", True),
        ("stage_moves", False),
    ],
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
        if root is not None:
            keys[2] = total_key(TODAY - 1, root.id)
        # This is a supported cost token, but it cannot identify a session.
        runtime.beta.add_to_totals(
            project,
            "cost_day",
            {total_key(TODAY - 1, "opaque-cost-root"): 1_000_000},
            field="micros",
        )
        payload = {"v": 1, "micros": 1_000_000}
        metric = "spend_usd"
    elif kind == "merged_prs":
        urls = [f"https://github.com/example/repo/pull/{index}" for index in (1, 2, 3)]
        keys = [f"{REFRESH['generation']}:{pr_metrics.pr_key(url)}" for url in urls]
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
        # Field combinations belong in the canonical reader's pure matrix.
        malformed = [{"session_id": "not-a-uuid"}]
        for index, changes in enumerate(malformed, 10):
            url = f"https://github.com/example/repo/pull/{index}"
            runtime.beta.put_doc(
                project,
                kind,
                snapshot_key(runtime.beta, project, pr_metrics.pr_key(url)),
                {**payload, "url": url, **changes},
            )
        # A supported version with missing required fields must be rejected too.
        runtime.beta.put_doc(
            project,
            kind,
            snapshot_key(runtime.beta, project, "f" * 32),
            {"v": 1, "merged_at": (TODAY - 1) * DAY},
        )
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
        assert result["kpis"][0]["value"] == (2 if kind == "cost_day" else 1)
    assert result["partial"] is True and result["skipped"] == expected_skips
    assert result["skipped_by_source"] == {kind: expected_skips}
    if kind == "cost_day" and not role_scope:
        build_attribution(runtime, project, days=2, now=NOW)
        spend = kpi_values.attribution(runtime, project, dimension="ticket", limit=1, days=2)
        assert spend["total_micros"] == spend["unattributed_ticket_micros"] == 2_000_000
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


@pytest.mark.parametrize(
    "fault",
    [
        "missing",
        "interior",
        "unreadable",
        "concurrent",
        "concurrent-stage",
        "concurrent-stage-outside",
    ],
)
def test_incomplete_ticket_history_does_not_hide_other_tickets(
    runtime: FactoryRuntime, project: str, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    moves = [
        ((TODAY - 4) * DAY, OPEN),
        ((TODAY - 3) * DAY, DONE),
        ((TODAY - 3) * DAY + 3600, OPEN),
        ((TODAY - 1) * DAY, DONE),
    ]
    damaged = ticket(runtime, project, monkeypatch, moves)
    ticket(runtime, project, monkeypatch, moves)
    if fault == "unreadable":
        runtime.tickets.append_event(
            project, damaged, kind="comment", actor=EventActor(), payload={"text": "Activity"}
        )
    define(
        runtime,
        project,
        "tickets_shipped",
        "rework_tickets",
        "time_to_merged_median_hours",
        "time_to_merged_p90_hours",
        "spend_per_finished_ticket_usd",
    )
    runtime.beta.put_doc(
        project, "cost_day", total_key(TODAY - 1, "root"), {"v": 1, "micros": 6_000_000}
    )
    read = runtime.tickets.list_events
    damaged_reads = []
    concurrent = fault.startswith("concurrent")
    stage_update = fault.startswith("concurrent-stage")

    def missing_history(project_id: str, ticket_id: str, **kwargs: Any) -> Any:
        if ticket_id == damaged:
            if fault == "concurrent":
                runtime.tickets.append_event(
                    project,
                    damaged,
                    kind="comment",
                    actor=EventActor(),
                    payload={"text": "Activity"},
                )
            elif stage_update and not damaged_reads:
                at = NOW if fault.endswith("outside") else (TODAY - 1) * DAY + 3600
                monkeypatch.setattr("omnigent.factory.ticket_store.now_epoch", lambda: at)
                runtime.tickets.update_ticket(
                    project,
                    damaged,
                    actor=EventActor(),
                    stage_id=OPEN["id"],
                    payload={"stage": OPEN, "previous_stage": DONE},
                )
        page = read(project_id, ticket_id, **kwargs)
        if ticket_id != damaged:
            return page
        damaged_reads.append(ticket_id)
        if fault == "missing":
            # An explicitly incomplete core ticket page has no beta unreadable count.
            return replace(page, items=[])
        if fault == "interior":
            return replace(page, items=[event for event in page.items if event.position != 1])
        if concurrent:
            return page
        # Drop a damaged comment while preserving the complete stage history.
        return SimpleNamespace(items=page.items[:-1], next_cursor=page.next_cursor, unreadable=1)

    monkeypatch.setattr(runtime.tickets, "list_events", missing_history)
    for attempt in range(2):
        result = values(runtime, project, now=NOW)
        assert [row["value"] for row in result["kpis"]] == (
            [1, 1, 72, 72, 6] if fault in {"missing", "interior"} else [2, 2, 72, 72, 3]
        )
        # A later read legitimately observes the reopening, without losing shipments.
        samples = 1 if fault in {"missing", "interior"} or (stage_update and attempt) else 2
        assert [row["sample_size"] for row in result["kpis"][2:4]] == [samples, samples]
        assert result["partial"] is (not concurrent)
        source = "ticket_history" if fault in {"missing", "interior"} else "ticket_events"
        assert result["skipped"] == (0 if concurrent else 1)
        assert result["skipped_by_source"] == ({} if concurrent else {source: 1})
    assert damaged_reads == [damaged, damaged]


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
    if metric == "spend_usd":
        build_attribution(runtime, project, days=2, now=NOW)
    with monkeypatch.context() as patch:
        patch.delitem(envelope._ciphers, "factory")
        with pytest.raises(EnvelopeCipherUnavailableError):
            values(runtime, project, now=NOW)
        if metric == "spend_usd":
            with pytest.raises(EnvelopeCipherUnavailableError):
                kpi_values.attribution(runtime, project, dimension="ticket", days=2)


@pytest.mark.parametrize(
    ("kind", "payload", "expected"),
    [
        pytest.param(kind, payload, name == "valid", id=f"{kind}-{name}")
        for kind, field, valid in (
            ("a", "n", {"v": 1, "applied": {"events": "source"}, "n": 2}),
            ("l", "at", {"v": 1, "applied": {}, "at": NOW - 60}),
            (
                "c",
                "at",
                {
                    "v": 2,
                    "applied": {"events": "source"},
                    "at": NOW - 30,
                    "complete": True,
                    "eligible": "1",
                },
            ),
        )
        for required in ("complete" if kind == "c" else field,)
        for name, payload in (
            ("valid", valid),
            ("version", {**valid, "v": 3}),
            ("boolean-version", {**valid, "v": True}),
            ("missing-version", {key: value for key, value in valid.items() if key != "v"}),
            (
                "missing-required",
                {key: value for key, value in valid.items() if key != required},
            ),
            ("required-type", {**valid, required: "bad"}),
            ("boolean-value", {**valid, field: True}),
            ("negative-value", {**valid, field: -1}),
            ("applied-type", {**valid, "applied": []}),
            ("applied-value", {**valid, "applied": {"events": False}}),
        )
    ]
    + [pytest.param("a", {"v": 1, "applied": {"events": "source"}, "n": 0}, False, id="a-zero")],
)
def test_snapshot_staging_payload_shapes(
    kind: str, payload: dict[str, Any], expected: bool
) -> None:
    from omnigent.factory.beta import attribution_snapshot as snapshots

    assert snapshots._valid_staging(payload, kind) is expected


@pytest.mark.parametrize("kind", ["a", "l", "c"])
def test_snapshot_staging_payloads_skip_conservatively(
    runtime: FactoryRuntime,
    project: str,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    from omnigent.factory.beta import attribution_snapshot as snapshots
    from omnigent.factory.beta.store import WorkerLease

    root = runtime.conversation_store.create_conversation(project_id=project)
    identifier = ticket(runtime, project, monkeypatch, [(NOW - 60, OPEN)])
    peer = uuid.uuid4().hex
    runtime.tickets.link_session(project, identifier, root.id)
    generation = uuid.uuid4().hex
    activity = {"v": 1, "applied": {"events": "source"}, "n": 2}
    linked = {"v": 1, "applied": {}, "at": NOW - 60}
    completion = {
        "v": 2,
        "applied": {"events": "source"},
        "at": NOW - 30,
        "complete": True,
        "eligible": "1",
    }
    rows = {
        f"{generation}:l:{root.id}:{identifier}": linked,
        f"{generation}:l:{root.id}:{peer}": linked,
        f"{generation}:c:{identifier}": completion,
    }
    if kind == "a":
        rows.update(
            {f"{generation}:a:{root.id}:{TODAY:06d}:{key}": activity for key in (identifier, peer)}
        )
    for key, payload in rows.items():
        runtime.beta.put_doc(project, snapshots.ROWS_KIND, key, payload)
    suffix = (
        f"a:{root.id}:{TODAY:06d}:{identifier}"
        if kind == "a"
        else (f"l:{root.id}:{identifier}" if kind == "l" else f"c:{identifier}")
    )
    key = f"{generation}:{suffix}"
    valid = rows[key]
    faults = [
        {**valid, "v": 3},
        sa.type_coerce(b"damaged staging envelope", sa.LargeBinary),
    ]
    state = snapshots.BuildState(
        generation=generation,
        days=1,
        first_day=TODAY,
        last_day=TODAY,
        phase="links" if kind == "l" else "events",
    )
    for fault in faults:
        with runtime.beta._engine.begin() as connection:
            connection.execute(
                sa.update(SqlBetaFactoryDoc)
                .where(
                    SqlBetaFactoryDoc.workspace_id == 0,
                    SqlBetaFactoryDoc.project_id == project,
                    SqlBetaFactoryDoc.kind == kinds.DOC_KINDS[snapshots.ROWS_KIND].code,
                    SqlBetaFactoryDoc.doc_key == key.encode(),
                )
                .values(payload=fault)
            )
        step = snapshots.BuildStep(runtime, project, state, WorkerLease("unused", "unused"))
        assert step.weights(root.id, TODAY) == {}, (kind, fault)
        assert step.state.skips == {"spend_attribution": 1}
        # Source replay must leave damaged staging intact for the reader to report.
        if kind == "l":
            step.links()
        else:
            step.apply(
                suffix,
                "zzzz",
                additions={"n": 1} if kind == "a" else None,
                values={"complete": False, "at": NOW} if kind == "c" else None,
            )
        assert key not in step.dirty
    runtime.beta.put_doc(project, snapshots.ROWS_KIND, key, valid)
    step = snapshots.BuildStep(runtime, project, state, WorkerLease("unused", "unused"))
    expected = {identifier: 2, peer: 2} if kind == "a" else {identifier: 1, peer: 1}
    with recorded_statements(engines=[runtime.beta._engine]) as statements:
        assert step.weights(root.id, TODAY) == expected
    reads = [sql for sql in statements if sql.lstrip().upper().startswith("SELECT")]
    assert len(reads) == (1 if kind == "a" else 3), statements
    if kind != "a":
        assert " IN " in reads[-1] and "LIMIT" in reads[-1]
    if kind == "c":
        runtime.beta.put_doc(
            project, snapshots.ROWS_KIND, key, {**valid, "at": TODAY * DAY - 1, "eligible": "0"}
        )
        assert step.weights(root.id, TODAY) == {peer: 1}
        runtime.beta.delete_doc_by_raw_key(project, snapshots.ROWS_KIND, key.encode())
        assert step.weights(root.id, TODAY) == expected
        with monkeypatch.context() as patch:
            patch.setitem(envelope._ciphers, "factory", _BatchCipher())
            runtime.beta.put_doc(project, snapshots.ROWS_KIND, key, valid)
            patch.delitem(envelope._ciphers, "factory")
            with pytest.raises(EnvelopeCipherUnavailableError):
                step.weights(root.id, TODAY)


@pytest.mark.parametrize("kind", ["a", "l", "c"])
def test_snapshot_staging_skips_freeze_until_the_next_build(
    runtime: FactoryRuntime,
    project: str,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    from omnigent.factory.beta import attribution_snapshot as snapshots

    root = runtime.conversation_store.create_conversation(
        project_id=project, labels={PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID}
    )
    identifier = ticket(
        runtime, project, monkeypatch, [(NOW - 60, OPEN)], session=root.id if kind == "a" else None
    )
    runtime.tickets.link_session(project, identifier, root.id)
    runtime.beta.add_to_totals(
        project, "cost_day", {total_key(TODAY, root.id): 17}, field="micros"
    )
    build_attribution(runtime, project, days=1, now=NOW)
    served = snapshots.read_snapshot(runtime, project, dimension="ticket", days=1)
    original = snapshots.BuildStep.weights
    damaged = []
    repaired = []
    put = runtime.beta.put_doc

    def corrupt_before_weights(step: Any, root_id: str, day: int) -> dict[str, int]:
        assert snapshots.read_snapshot(runtime, project, dimension="ticket", days=1) == {
            **served,
            "building": True,
        }
        prefix = f"{step.state.generation}:{kind}:"
        [row] = runtime.beta.list_docs(project, snapshots.ROWS_KIND, prefix=prefix).items
        put(project, snapshots.ROWS_KIND, row.key, {**row.payload, "v": 3}, lease=step.lease)
        damaged.append((row.key, row.payload))
        return original(step, root_id, day)

    def stop_after_plan(*args: Any, **kwargs: Any) -> bool:
        result = put(*args, **kwargs)
        if args[1] == snapshots.ROWS_KIND and ":s:" in args[2] and not repaired:
            key, payload = damaged[0]
            put(project, snapshots.ROWS_KIND, key, payload, lease=kwargs["lease"])
            repaired.append(key)
            raise RuntimeError("Stop after frozen partial plan")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(snapshots.BuildStep, "weights", corrupt_before_weights)
        patch.setattr(runtime.beta, "put_doc", stop_after_plan)
        with pytest.raises(RuntimeError, match="frozen partial plan"):
            build_attribution(runtime, project, days=1, now=NOW)
    assert len(damaged) == len(repaired) == 1
    result = build_attribution(runtime, project, days=1, now=NOW)
    page = snapshots.read_snapshot(runtime, project, dimension="ticket", days=1)
    assert page["partial"] is True and page["skipped"] == 1
    assert page["skipped_by_source"] == {"spend_attribution": 1}
    assert page["items"] == []
    assert page["total_micros"] == page["unattributed_ticket_micros"] == 17
    assert page["unattributed_role_micros"] == 0
    assert result["generation"] != served["generation"]
    roles = snapshots.read_snapshot(runtime, project, dimension="role", days=1)
    assert roles["items"] == [{"identity_id": "orchestrator", "micros": 17}]
    build_attribution(runtime, project, days=1, now=NOW)
    restored = snapshots.read_snapshot(runtime, project, dimension="ticket", days=1)
    assert restored["items"] == served["items"]
    assert restored["partial"] is False and restored["skipped"] == 0
    assert restored["unattributed_ticket_micros"] == 0


@pytest.mark.parametrize("slow_sources", [False, True])
def test_snapshot_step_replays_every_written_row(
    runtime: FactoryRuntime,
    project: str,
    monkeypatch: pytest.MonkeyPatch,
    clock: FakeClock,
    slow_sources: bool,
) -> None:
    from omnigent.factory.beta.attribution_snapshot import BuildState, BuildStep
    from omnigent.factory.beta.store import BetaRateLimitError, WorkerLease

    root = runtime.conversation_store.create_conversation(
        project_id=project, labels={PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID}
    )
    identifier = ticket(
        runtime, project, monkeypatch, [(NOW - 60, OPEN), (NOW - 30, DONE)], session=root.id
    )
    runtime.tickets.link_session(project, identifier, root.id)
    runtime.beta.add_to_totals(
        project,
        "cost_day",
        {total_key(TODAY, root.id): 17, total_key(TODAY, "opaque_root"): 9},
        field="micros",
    )
    if slow_sources:
        from omnigent.factory.beta import attribution_snapshot as snapshots

        for _ in range(33):
            runtime.tickets.append_event(
                project,
                identifier,
                kind="comment",
                payload={},
                actor=EventActor(session_id=root.id),
            )
        elapsed = [0.0]
        read = runtime.tickets.list_events
        put = runtime.beta.put_doc
        writes: list[str] = []

        def slow_read(*args: Any, **kwargs: Any) -> Any:
            result = read(*args, **kwargs)
            elapsed[0] += 2
            return result

        def measured_write(*args: Any, **kwargs: Any) -> bool:
            result = put(*args, **kwargs)
            if args[1] == snapshots.ROWS_KIND:
                writes.append(args[2])
                elapsed[0] += 0.1
            return result

        monkeypatch.setattr(snapshots, "time", SimpleNamespace(monotonic=lambda: elapsed[0]))
        monkeypatch.setattr(runtime.tickets, "list_events", slow_read)
        monkeypatch.setattr(runtime.beta, "put_doc", measured_write)
        positions: list[int] = []
        for _ in range(100):
            before = elapsed[0]
            result = snapshots.refresh_snapshot(runtime, project, days=1, now=NOW)
            assert elapsed[0] - before < snapshots.STEP_SECONDS
            if result["complete"]:
                break
            name = f"spend:{current_workspace_id()}:{project}"
            with workspace_scope(DEFAULT_WORKSPACE_ID):
                saved = runtime.beta.acquire_lease(name, "inspect", 60)
                assert saved is not None
                runtime.beta.release_lease(name, "inspect")
            if saved["phase"] == "events" and saved["sources_read"]:
                positions.append(saved["sources_read"])
                assert writes
        else:
            pytest.fail("Slow source reads prevented durable attribution progress")
        assert len(positions) >= 8 and positions == sorted(set(positions))
        assert result["total_micros"] == 26
        for dimension, field, key in (
            ("role", "identity_id", "orchestrator"),
            ("ticket", "ticket_id", identifier),
        ):
            page = snapshots.read_snapshot(runtime, project, dimension=dimension, days=1)
            assert page["items"] == [{field: key, "micros": 17}]
            assert page["unattributed_role_micros"] == page["unattributed_ticket_micros"] == 9
        return
    put = runtime.beta.put_doc
    normal_rows = None
    write_count = 0
    # First learn every flush position, then stop after each committed write.
    # Replay uses the unchanged checkpoint, including its old scalar totals.
    for failure_mode in ("clean", "crash", "rate", "expired"):
        for stop_after in range(1, 2 if failure_mode == "clean" else write_count + 1):
            generation = uuid.uuid4().hex
            state = BuildState(generation=generation, days=1, first_day=TODAY, last_day=TODAY)
            holder = uuid.uuid4().hex
            name = f"snapshot-replay:{project}:{generation}"
            lease = WorkerLease(name, holder)
            assert (
                runtime.beta.acquire_lease(name, holder, 60, state=state.model_dump()) is not None
            )
            written = 0
            stopped = False

            def interrupted(
                *args: Any,
                lease: WorkerLease = lease,
                generation: str = generation,
                failure_mode: str = failure_mode,
                stop_after: int = stop_after,
                **kwargs: Any,
            ) -> bool:
                nonlocal written, stopped
                result = put(*args, lease=lease, **kwargs)
                written += 1
                if failure_mode != "clean" and not stopped and written == stop_after:
                    stopped = True
                    if args[2] == f"{generation}:s:{total_key(TODAY, root.id)}":
                        # The source can change after its plan commits. Replaying
                        # must use that plan for both the groups and the totals.
                        put(
                            project, "cost_day", total_key(TODAY, root.id), {"v": 1, "micros": 999}
                        )
                    if failure_mode == "expired":
                        clock.now += 61
                        with pytest.raises(BetaRateLimitError, match="lease is no longer held"):
                            put(*args, lease=lease, **kwargs)
                    if failure_mode == "rate":
                        raise BetaRateLimitError("Stopped write", retry_after_seconds=1)
                    raise RuntimeError("Stopped after committed write")
                return result

            while state.phase != "switch":
                before = state.model_dump()
                with monkeypatch.context() as patch:
                    patch.setattr(runtime.beta, "put_doc", interrupted)
                    try:
                        state = BuildStep(runtime, project, state, lease).run()
                    except (RuntimeError, BetaRateLimitError):
                        assert state.model_dump() == before
                        assert runtime.beta.acquire_lease(name, holder, 60) == before
                        continue
                assert (
                    runtime.beta.acquire_lease(name, holder, 60, state=state.model_dump())
                    is not None
                )
                clock.now += 5
            rows = {
                row.key.removeprefix(generation + ":"): row.payload
                for row in runtime.beta.list_docs(
                    project, "spend_attribution", prefix=generation + ":", limit=100
                ).items
            }
            assert state.total_micros == 26
            assert state.unattributed_role_micros == 9
            assert state.unattributed_ticket_micros == 9
            assert rows["r:orchestrator"]["micros"] == 17
            assert rows[f"t:{identifier}"]["micros"] == 17
            if failure_mode == "clean":
                normal_rows = rows
                write_count = written
                assert write_count >= 4
            else:
                assert stopped, (failure_mode, stop_after, written)
                assert rows == normal_rows
            runtime.beta.release_lease(name, holder, completed=True)
            put(project, "cost_day", total_key(TODAY, root.id), {"v": 1, "micros": 17})
            clock.now += 5


def _snapshot_sources(
    runtime: FactoryRuntime, project: str, monkeypatch: pytest.MonkeyPatch
) -> str:
    for role, amount in ((LEAD_IDENTITY_UUID, 17), ("a" * 32, 7)):
        root = runtime.conversation_store.create_conversation(
            project_id=project, labels={PROJECT_IDENTITY_LABEL_KEY: role}
        )
        identifier = ticket(
            runtime, project, monkeypatch, [(NOW - 60, OPEN), (NOW + 60, DONE)], session=root.id
        )
        runtime.tickets.link_session(project, identifier, root.id)
        runtime.beta.add_to_totals(
            project, "cost_day", {total_key(TODAY, root.id): amount}, field="micros"
        )
    future_ticket = ticket(runtime, project, monkeypatch, [(NOW + 120, OPEN)], session=root.id)
    runtime.tickets.link_session(project, future_ticket, root.id)
    runtime.beta.add_to_totals(
        project, "cost_day", {total_key(TODAY, "opaque_root"): 9}, field="micros"
    )
    return future_ticket


@pytest.mark.parametrize("dimension", ["role", "ticket"])
@pytest.mark.parametrize("wrong", ["malformed", "dimension", "days"])
def test_snapshot_cursor_rejects_other_shapes_and_scopes(dimension: str, wrong: str) -> None:
    from omnigent.factory.beta import attribution_snapshot as snapshots

    project, generation = "a" * 32, "b" * 32
    key = f"{generation}:{'r' if dimension == 'role' else 't'}:{'c' * 32}".encode().hex()
    payload = [2, project, dimension, 1, generation, key]
    token = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode()
    assert snapshots._after(project, dimension, 1, token) == (generation, key)
    if wrong == "dimension":
        payload[2] = "ticket" if dimension == "role" else "role"
    elif wrong == "days":
        payload[3] = 2
    token = (
        "broken"
        if wrong == "malformed"
        else base64.urlsafe_b64encode(json.dumps(payload).encode()).decode()
    )
    with pytest.raises(snapshots.SnapshotCursorError):
        snapshots._after(project, dimension, 1, token)


@pytest.mark.parametrize("workspace", [0, 7])
@pytest.mark.parametrize(
    "closing",
    [
        "before-refresh",
        "first-checkpoint",
        "reset-checkpoint",
        "step-checkpoint",
        "release",
        "original-and-final-error",
        "final-error",
    ],
)
def test_snapshot_refresh_stops_lease_queries_when_factory_closes(
    runtime: FactoryRuntime,
    project: str,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    clock: FakeClock,
    workspace: int,
    closing: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from omnigent.factory.beta import attribution_snapshot as snapshots
    from omnigent.stores.project_store.access import DefaultProjectAccessProvider
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

    # Keep the real settings cache and beta gate; pause only at its check boundary.
    factory = FactoryRuntime(
        db_uri, enabled_for=lambda _: True, access_provider=DefaultProjectAccessProvider()
    )
    try:
        with workspace_scope(workspace):
            if workspace:
                SqlAlchemyProjectStore(db_uri).create(project, "Snapshot board", None)
                factory.settings.update(project, actor_user_id=None, changes={"enabled": True})
            monkeypatch.setattr(factory.beta, "_clock", clock)
            real_gate = factory.beta_open
            assert real_gate(project)
            closed_at: list[int] = []
            error_started = False

            def close_factory() -> None:
                factory.settings.update(project, actor_user_id=None, changes={"enabled": False})
                assert factory.project(project) is not None
                assert not real_gate(project)
                closed_at.append(len(statements))

            def pause_at_gate(scope: str) -> bool:
                nonlocal error_started
                caller = sys._getframe(1)
                checkpoint = caller.f_code.co_name == "save_checkpoint"
                phase = caller.f_locals["state"].phase if checkpoint else None
                release = caller.f_code.co_name == "refresh_snapshot" and (
                    caller.f_locals.get("completed") is True or error_started
                )
                if closing == "original-and-final-error":
                    if checkpoint and not error_started:
                        error_started = True
                        raise RuntimeError("Original refresh failure")
                    if release:
                        raise ValueError("Final gate failure")
                elif closing == "final-error" and release:
                    raise ValueError("Final gate failure")
                elif not closed_at and (
                    (closing == "first-checkpoint" and phase == "reset")
                    or (closing == "reset-checkpoint" and phase == "events")
                    or (closing == "step-checkpoint" and phase == "links")
                    or (closing == "release" and release)
                ):
                    close_factory()
                return real_gate(scope)

            monkeypatch.setattr(factory, "beta_open", pause_at_gate)
            with recorded_statements(engines=[factory.beta._engine]) as statements:
                if closing == "before-refresh":
                    close_factory()
                if closing == "release":
                    assert build_attribution(factory, project, days=1, now=NOW)["complete"]
                else:
                    error, message = (
                        (RuntimeError, "Original refresh failure")
                        if closing == "original-and-final-error"
                        else (ValueError, "Final gate failure")
                        if closing == "final-error"
                        else (BetaStoreError, "Factory is off")
                    )
                    with pytest.raises(error, match=message):
                        # A caller's handled error must not hide a gate-only failure.
                        try:
                            raise LookupError("Already handled by the caller")
                        except LookupError:
                            build_attribution(factory, project, days=1, now=NOW)
            if closing == "original-and-final-error":
                assert "Final gate failure" in caplog.text
            if "error" not in closing:
                assert len(closed_at) == 1
                assert not any("beta_factory_" in sql for sql in statements[closed_at[0] :])
                factory.settings.update(project, actor_user_id=None, changes={"enabled": True})
                assert factory.project(project) is not None and real_gate(project)
            monkeypatch.setattr(factory, "beta_open", real_gate)
            clock.now += snapshots.LEASE_SECONDS + 1
            assert build_attribution(factory, project, days=1, now=NOW)["total_micros"] == 0
    finally:
        factory.close()


def test_snapshot_refresh_pages_and_cleanup(
    runtime: FactoryRuntime,
    project: str,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    clock: FakeClock,
) -> None:
    """Damaged pages must progress without losing the served head."""
    from omnigent.factory.beta import attribution_snapshot as snapshots
    from omnigent.factory.beta.store import (
        BetaRateLimitError,
        BetaUnreadableDocumentError,
        WorkerLease,
    )

    future_ticket = _snapshot_sources(runtime, project, monkeypatch)
    with pytest.raises(snapshots.SnapshotUnavailable, match="hasn't been calculated"):
        snapshots.read_snapshot(runtime, project, dimension="role", days=1)
    first = snapshots.refresh_snapshot(runtime, project, days=1, now=NOW)
    assert first["generation"] is None
    assert first["building_generation"] is not None
    assert first["total_micros"] is None
    assert runtime.beta.list_docs(project, "spend_attribution").items == []
    head = runtime.beta.get_doc(project, "spend_attribution_head", "1")
    assert head is not None and head.payload["building_generation"] == first["building_generation"]

    def advance_clock() -> None:
        clock.now += 5

    finish = partial(
        build_attribution,
        runtime,
        project,
        days=1,
        now=NOW,
        before_step=advance_clock,
        max_steps=100,
    )

    built = finish()
    assert built["total_micros"] == 33
    assert built["generation"] == first["building_generation"]
    assert built["building_generation"] is None
    assert built["progress"] is None
    old_generation = built["generation"]
    completion_rows = runtime.beta.list_docs(
        project, "spend_attribution", prefix=old_generation + ":c:"
    ).items
    assert len(completion_rows) == 2
    assert all(row.payload["complete"] is False for row in completion_rows)
    assert all(future_ticket not in row.key for row in completion_rows)
    role_pages = []
    for dimension in ("role", "ticket"):
        complete = snapshots.read_snapshot(runtime, project, dimension=dimension, days=1)
        cursor = None
        items = []
        pages = []
        while True:
            with recorded_statements(engines=[runtime.beta._engine]) as statements:
                page = snapshots.read_snapshot(
                    runtime, project, dimension=dimension, days=1, limit=1, after=cursor
                )
            # Two exact head reads surround one range read; no tickets,
            # events, costs, sessions, counters or lease reads on any page.
            reads = [sql for sql in statements if sql.lstrip().upper().startswith("SELECT")]
            assert len(reads) == 3, statements
            assert all("beta_factory_docs" in sql for sql in reads)
            assert page["total_micros"] == 33
            assert page["unattributed_role_micros"] == page["unattributed_ticket_micros"] == 9
            assert page["generation"] == old_generation
            assert page["started_at"] == NOW
            assert {
                key: value for key, value in page.items() if key not in {"items", "next_cursor"}
            } == {
                key: value
                for key, value in complete.items()
                if key not in {"items", "next_cursor"}
            }
            items.extend(page["items"])
            pages.append(page)
            cursor = page["next_cursor"]
            if cursor is None:
                break
        field = "identity_id" if dimension == "role" else "ticket_id"
        assert len(items) == 2
        assert len({row[field] for row in items}) == 2
        assert sum(row["micros"] for row in items) == 24
        legacy = base64.urlsafe_b64encode(
            json.dumps([1, project, dimension, 1, old_generation, items[0][field]]).encode()
        ).decode()
        assert snapshots.read_snapshot(
            runtime, project, dimension=dimension, days=1, limit=1, after=legacy
        )["items"] == [items[1]]
        if dimension == "role":
            role_pages = pages

    served_head = runtime.beta.get_doc(project, snapshots.HEAD_KIND, "1")
    assert served_head is not None
    for dimension, code in (("role", "r"), ("ticket", "t")):
        rows = runtime.beta.list_docs(
            project, snapshots.ROWS_KIND, prefix=f"{old_generation}:{code}:"
        ).items
        damaged, readable = rows
        for fault in (
            {"v": 2, "micros": 7},
            {"v": 1, "micros": True},
            sa.type_coerce(b"damaged served envelope", sa.LargeBinary),
        ):
            with runtime.beta._engine.begin() as connection:
                connection.execute(
                    sa.update(SqlBetaFactoryDoc)
                    .where(
                        SqlBetaFactoryDoc.workspace_id == current_workspace_id(),
                        SqlBetaFactoryDoc.project_id == project,
                        SqlBetaFactoryDoc.kind == kinds.DOC_KINDS[snapshots.ROWS_KIND].code,
                        SqlBetaFactoryDoc.doc_key == damaged.key.encode(),
                    )
                    .values(payload=fault)
                )
            mixed = snapshots.read_snapshot(runtime, project, dimension=dimension, days=1)
            field = "identity_id" if dimension == "role" else "ticket_id"
            assert mixed["items"] == [
                {field: readable.key.rsplit(":", 1)[1], "micros": readable.payload["micros"]}
            ]
            assert mixed["partial"] is True and mixed["page_skipped"] == 1
            assert mixed["totals_scope"] == "generation" and mixed["total_micros"] == 33
            assert mixed["skipped"] == served_head.payload["skipped"]
            empty = snapshots.read_snapshot(runtime, project, dimension=dimension, days=1, limit=1)
            assert empty["items"] == [] and empty["page_skipped"] == 1
            assert empty["next_cursor"] is not None
            tail = snapshots.read_snapshot(
                runtime,
                project,
                dimension=dimension,
                days=1,
                limit=1,
                after=empty["next_cursor"],
            )
            assert tail["items"] == mixed["items"] and tail["page_skipped"] == 0
            assert tail["total_micros"] == 33 and tail["next_cursor"] is None
        runtime.beta.put_doc(project, snapshots.ROWS_KIND, damaged.key, damaged.payload)
        malformed_key = f"{old_generation}:{code}:".encode() + b"\x00\xff"
        with runtime.beta._engine.begin() as connection:
            connection.execute(
                sa.update(SqlBetaFactoryDoc)
                .where(
                    SqlBetaFactoryDoc.workspace_id == current_workspace_id(),
                    SqlBetaFactoryDoc.project_id == project,
                    SqlBetaFactoryDoc.kind == kinds.DOC_KINDS[snapshots.ROWS_KIND].code,
                    SqlBetaFactoryDoc.doc_key == damaged.key.encode(),
                )
                .values(doc_key=malformed_key)
            )
        empty = snapshots.read_snapshot(runtime, project, dimension=dimension, days=1, limit=1)
        assert empty["items"] == [] and empty["partial"] and empty["page_skipped"] == 1
        assert empty["next_cursor"] is not None
        assert json.loads(base64.urlsafe_b64decode(empty["next_cursor"]))[0] == 2
        tail = snapshots.read_snapshot(
            runtime, project, dimension=dimension, days=1, limit=1, after=empty["next_cursor"]
        )
        assert tail["items"] == mixed["items"] and tail["page_skipped"] == 0
        assert tail["next_cursor"] is None
        assert empty["total_micros"] == tail["total_micros"] == 33
        with runtime.beta._engine.begin() as connection:
            connection.execute(
                sa.update(SqlBetaFactoryDoc)
                .where(
                    SqlBetaFactoryDoc.workspace_id == current_workspace_id(),
                    SqlBetaFactoryDoc.project_id == project,
                    SqlBetaFactoryDoc.kind == kinds.DOC_KINDS[snapshots.ROWS_KIND].code,
                    SqlBetaFactoryDoc.doc_key == malformed_key,
                )
                .values(doc_key=damaged.key.encode())
            )
    assert runtime.beta.get_doc(project, snapshots.HEAD_KIND, "1") == served_head

    # The next refresh drains staging before starting a new generation.
    refreshed = snapshots.refresh_snapshot(runtime, project, days=1, now=NOW)
    assert refreshed["progress"]["phase"] == "cleanup"
    assert (
        snapshots.read_snapshot(runtime, project, dimension="role", days=1)["generation"]
        == old_generation
    )
    put = runtime.beta.put_doc
    named_before_write = []
    switch_interrupted = False

    def named(*args: Any, **kwargs: Any) -> bool:
        nonlocal switch_interrupted
        assert kwargs.get("lease") is not None
        if args[1] == "spend_attribution":
            manifest = runtime.beta.get_doc(project, "spend_attribution_head", "1")
            assert manifest is not None
            assert args[2].startswith(manifest.payload["building_generation"] + ":")
            named_before_write.append(args[2])
        result = put(*args, **kwargs)
        if (
            args[1] == "spend_attribution_head"
            and args[3].get("generation") not in {None, old_generation}
            and not args[3].get("building")
            and not switch_interrupted
        ):
            switch_interrupted = True
            raise RuntimeError("Stopped after head switch")
        return result

    read_groups = runtime.beta.list_docs
    replacement: dict[str, Any] = {}

    def replace_before_group_read(*args: Any, **kwargs: Any) -> Any:
        nonlocal head, replacement
        assert args[:2] == (project, snapshots.ROWS_KIND)
        assert kwargs["prefix"] == old_generation + ":r:"
        with monkeypatch.context() as patch:
            patch.setattr(runtime.beta, "list_docs", read_groups)
            with monkeypatch.context() as patch:
                patch.setattr(runtime.beta, "put_doc", named)
                with pytest.raises(RuntimeError, match="Stopped after head switch"):
                    finish()
                replacement = finish()
            assert named_before_write
            assert replacement["generation"] != old_generation
            assert replacement["total_micros"] == 33
            with pytest.raises(snapshots.SnapshotCursorError):
                snapshots.read_snapshot(
                    runtime, project, dimension="role", days=1, after=role_pages[0]["next_cursor"]
                )

            # An interruption after each cleanup delete replays the physical page.
            delete = runtime.beta.delete_doc_by_raw_key
            deleted = []

            # One physical page takes longer than the step deadline. Its
            # durable queue must survive the partially committed deletes.
            for _ in range(60):
                put(
                    project,
                    snapshots.ROWS_KIND,
                    f"{old_generation}:t:{uuid.uuid4().hex}",
                    {"v": 1, "micros": 0},
                )
            elapsed = [0.0]
            slow_deletes = []

            def slow_delete(*args: Any, **kwargs: Any) -> bool:
                result = delete(*args, **kwargs)
                slow_deletes.append(args[2])
                elapsed[0] += 0.2
                return result

            queued = runtime.beta.get_doc(project, snapshots.HEAD_KIND, "1")
            assert queued is not None
            with monkeypatch.context() as patch:
                patch.setattr(snapshots, "time", SimpleNamespace(monotonic=lambda: elapsed[0]))
                patch.setattr(runtime.beta, "delete_doc_by_raw_key", slow_delete)
                with pytest.raises(BetaRateLimitError, match="cleanup step ran out of time"):
                    snapshots.refresh_snapshot(runtime, project, days=1, now=NOW)
            assert 0 < len(slow_deletes) < 60
            assert snapshots.STEP_SECONDS <= elapsed[0] <= snapshots.STEP_SECONDS + 0.2
            assert runtime.beta.get_doc(project, snapshots.HEAD_KIND, "1") == queued
            assert (
                snapshots.read_snapshot(runtime, project, dimension="role", days=1)["total_micros"]
                == 33
            )

            def interrupted_delete(*args: Any, **kwargs: Any) -> bool:
                assert kwargs.get("lease") is not None
                delete(*args, **kwargs)
                deleted.append(args[2])
                raise RuntimeError("Stopped after cleanup delete")

            for _ in range(100):
                head = runtime.beta.get_doc(project, "spend_attribution_head", "1")
                assert head is not None
                if old_generation not in head.payload["pending_cleanup"]:
                    break
                with monkeypatch.context() as patch:
                    patch.setattr(runtime.beta, "delete_doc_by_raw_key", interrupted_delete)
                    try:
                        snapshots.refresh_snapshot(runtime, project, days=1, now=NOW)
                    except RuntimeError as exc:
                        assert str(exc) == "Stopped after cleanup delete"
                clock.now += 5
            assert deleted
            assert (
                runtime.beta.list_docs(
                    project, "spend_attribution", prefix=old_generation + ":"
                ).items
                == []
            )
            assert (
                snapshots.read_snapshot(runtime, project, dimension="role", days=1)["total_micros"]
                == 33
            )
        return read_groups(*args, **kwargs)

    # The reader already selected G1 when the writer replaces and cleans it up.
    with monkeypatch.context() as patch:
        patch.setattr(runtime.beta, "list_docs", replace_before_group_read)
        with pytest.raises(snapshots.SnapshotUnavailable, match="changed"):
            snapshots.read_snapshot(runtime, project, dimension="role", days=1, limit=1)
    preserved = snapshots.read_snapshot(runtime, project, dimension="role", days=1)
    assert preserved["generation"] == replacement["generation"]
    assert sum(row["micros"] for row in preserved["items"]) == 24

    readable_head = runtime.beta.get_doc(project, snapshots.HEAD_KIND, "1")
    assert readable_head is not None

    def damage_head_during_read(*args: Any, **kwargs: Any) -> Any:
        with runtime.beta._engine.begin() as connection:
            connection.execute(
                sa.update(SqlBetaFactoryDoc)
                .where(
                    SqlBetaFactoryDoc.project_id == project,
                    SqlBetaFactoryDoc.kind == kinds.DOC_KINDS[snapshots.HEAD_KIND].code,
                    SqlBetaFactoryDoc.doc_key == b"1",
                )
                .values(payload=sa.type_coerce(b"damaged head", sa.LargeBinary))
            )
        with pytest.raises(BetaUnreadableDocumentError):
            runtime.beta.get_doc(project, snapshots.HEAD_KIND, "1", require_readable=True)
        return read_groups(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(runtime.beta, "list_docs", damage_head_during_read)
        with pytest.raises(snapshots.SnapshotUnavailable, match="changed"):
            snapshots.read_snapshot(runtime, project, dimension="role", days=1)
    put(project, snapshots.HEAD_KIND, "1", readable_head.payload)
    assert snapshots.read_snapshot(runtime, project, dimension="role", days=1) == preserved

    # A successor may finish twice and remove its lease before an expired
    # writer saves progress. That writer must not recreate obsolete state.
    acquire, checkpoint = runtime.beta.acquire_lease, runtime.beta.checkpoint_lease
    stale_state: dict[str, Any] = {}
    successors: list[dict[str, Any]] = []

    def delayed_save(save: Any, *args: Any, **kwargs: Any) -> Any:
        state = kwargs.get("state")
        manifest = runtime.beta.get_doc(project, "spend_attribution_head", "1")
        if (
            state
            and not stale_state
            and manifest is not None
            and manifest.payload.get("building_generation") == state["generation"]
        ):
            stale_state.update(state)
            clock.now += snapshots.LEASE_SECONDS + 1
            successors.extend((finish(), finish()))
        return save(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(runtime.beta, "acquire_lease", partial(delayed_save, acquire))
        patch.setattr(runtime.beta, "checkpoint_lease", partial(delayed_save, checkpoint))
        with pytest.raises(BetaRateLimitError, match="lease is no longer held"):
            finish()
    assert stale_state and len(successors) == 2
    assert successors[0]["generation"] == stale_state["generation"]
    assert successors[1]["generation"] != stale_state["generation"]
    preserved = snapshots.read_snapshot(runtime, project, dimension="role", days=1)
    assert preserved["generation"] == successors[1]["generation"]
    assert preserved["total_micros"] == 33
    assert acquire(f"spend:{current_workspace_id()}:{project}", "inspect", 60) == {}
    runtime.beta.release_lease(
        f"spend:{current_workspace_id()}:{project}", "inspect", completed=True
    )

    # Legacy checkpoints can outlive either a newer served generation or a
    # lost head. Both recover without trying to publish the obsolete build.
    for lost_head in (False, True):
        if lost_head:

            def lose_head_during_read(*args: Any, **kwargs: Any) -> Any:
                runtime.beta.delete_doc_by_raw_key(project, "spend_attribution_head", b"1")
                return read_groups(*args, **kwargs)

            with monkeypatch.context() as patch:
                patch.setattr(runtime.beta, "list_docs", lose_head_during_read)
                with pytest.raises(snapshots.SnapshotUnavailable, match="changed"):
                    snapshots.read_snapshot(runtime, project, dimension="role", days=1)
        assert (
            acquire(f"spend:{current_workspace_id()}:{project}", "fixture", 60, state=stale_state)
            is not None
        )
        runtime.beta.release_lease(f"spend:{current_workspace_id()}:{project}", "fixture")
        replacement = finish()
        assert replacement["generation"] != stale_state["generation"]
        assert replacement["total_micros"] == 33

    lease = WorkerLease(f"spend:{current_workspace_id()}:{project}", "another-holder")
    assert runtime.beta.acquire_lease(lease.name, lease.holder, 60) is not None
    with pytest.raises(snapshots.SnapshotRefreshConflict, match="already running"):
        snapshots.refresh_snapshot(runtime, project, days=1, now=NOW)


@pytest.mark.parametrize(
    ("fault", "kind"),
    [("cap", "s"), ("cipher", "s"), ("abandon-release", "r")]
    + [(fault, kind) for kind in ("s", "r", "t") for fault in ("version", "envelope")]
    + [(fault, kind) for kind in ("r", "t") for fault in ("missing-matching", "missing-earlier")],
)
def test_snapshot_cap_abandons_only_the_building_generation(
    runtime: FactoryRuntime,
    project: str,
    monkeypatch: pytest.MonkeyPatch,
    clock: FakeClock,
    fault: str,
    kind: str,
) -> None:
    """Replayed damaged builds must preserve both served dimensions."""
    from omnigent.factory.beta import attribution_snapshot as snapshots

    _snapshot_sources(runtime, project, monkeypatch)
    # A cap can follow earlier writes. The whole generation is abandoned,
    # while the complete served totals and rows remain readable.
    built = build_attribution(runtime, project, days=1, now=NOW)
    served_generation = built["generation"]
    served = {
        dimension: snapshots.read_snapshot(runtime, project, dimension=dimension, days=1)
        for dimension in ("role", "ticket")
    }
    lease_name = f"spend:{current_workspace_id()}:{project}"
    building_key = ""
    frozen_payload: dict[str, Any] = {}
    if fault == "cap":
        rows_before = len(runtime.beta.list_docs(project, snapshots.ROWS_KIND).raw_keys)
        with monkeypatch.context() as patch:
            patch.setitem(
                kinds.DOC_KINDS,
                "spend_attribution",
                replace(kinds.DOC_KINDS["spend_attribution"], cap=rows_before + 1),
            )
            with pytest.raises(BetaCapError):
                build_attribution(runtime, project, days=1, now=NOW)
    else:
        put = runtime.beta.put_doc
        release = runtime.beta.release_lease

        def interrupt(*args: Any, **kwargs: Any) -> bool:
            nonlocal building_key, frozen_payload
            if args[1] != snapshots.ROWS_KIND or f":{kind}:" not in args[2]:
                return put(*args, **kwargs)
            building_key, frozen_payload = args[2], dict(args[3])
            if fault == "abandon-release":
                raise BetaCapError(snapshots.ROWS_KIND, 1)
            with monkeypatch.context() as patch:
                if fault == "cipher":
                    patch.setitem(envelope._ciphers, "factory", _BatchCipher())
                put(*args, **kwargs)
            raise RuntimeError("Stopped after intermediate write")

        def interrupted_release(*args: Any, **kwargs: Any) -> None:
            if kwargs.get("completed"):
                raise RuntimeError("Stopped after abandonment")
            return release(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(runtime.beta, "put_doc", interrupt)
            if fault == "abandon-release":
                patch.setattr(runtime.beta, "release_lease", interrupted_release)
            with pytest.raises(
                RuntimeError,
                match="Stopped after abandonment"
                if fault == "abandon-release"
                else "Stopped after intermediate write",
            ):
                build_attribution(runtime, project, days=1, now=NOW)
        assert building_key
        if fault == "abandon-release":
            clock.now += snapshots.LEASE_SECONDS + 1
        checkpoint = runtime.beta.acquire_lease(lease_name, "inspect", 60)
        runtime.beta.release_lease(lease_name, "inspect")
        assert checkpoint and checkpoint["generation"] == building_key.split(":", 1)[0]
        if fault == "abandon-release":
            assert checkpoint["phase"] == "apply"
        if fault == "version":
            put(project, snapshots.ROWS_KIND, building_key, {**frozen_payload, "v": 2})
        elif fault.startswith("missing-"):
            damaged = {key: value for key, value in frozen_payload.items() if key != "micros"}
            if fault == "missing-earlier":
                damaged["applied"] = {"apply": ""}
            put(project, snapshots.ROWS_KIND, building_key, damaged)
        elif fault == "envelope":
            with runtime.beta._engine.begin() as connection:
                connection.execute(
                    sa.update(SqlBetaFactoryDoc)
                    .where(
                        SqlBetaFactoryDoc.workspace_id == current_workspace_id(),
                        SqlBetaFactoryDoc.project_id == project,
                        SqlBetaFactoryDoc.kind == kinds.DOC_KINDS[snapshots.ROWS_KIND].code,
                        SqlBetaFactoryDoc.doc_key == building_key.encode(),
                    )
                    .values(
                        payload=sa.type_coerce(b"damaged intermediate envelope", sa.LargeBinary)
                    )
                )
        if fault != "abandon-release":
            with monkeypatch.context() as patch:
                if fault == "cipher":
                    patch.delitem(envelope._ciphers, "factory", raising=False)
                with pytest.raises(
                    EnvelopeCipherUnavailableError
                    if fault == "cipher"
                    else snapshots.SnapshotUnavailable
                ):
                    snapshots.refresh_snapshot(runtime, project, days=1, now=NOW)
        remaining = runtime.beta.acquire_lease(lease_name, "inspect", 60)
        runtime.beta.release_lease(lease_name, "inspect")
        assert remaining == (checkpoint if fault in {"cipher", "abandon-release"} else {})

    for dimension, previous in served.items():
        preserved = snapshots.read_snapshot(runtime, project, dimension=dimension, days=1)
        assert preserved["generation"] == served_generation
        assert preserved["total_micros"] == 33
        assert preserved["items"] == previous["items"]
        assert preserved["building"] is (fault == "cipher")
    refused = runtime.beta.get_doc(project, "spend_attribution_head", "1")
    assert refused is not None
    abandoned = refused.payload.get("pending_cleanup", [])
    if fault == "cipher":
        assert not abandoned
        assert refused.payload["building_generation"] == checkpoint["generation"]
    else:
        assert abandoned and served_generation not in abandoned
        assert refused.payload["building_generation"] is None
        assert any(
            runtime.beta.list_docs(project, snapshots.ROWS_KIND, prefix=generation + ":").raw_keys
            for generation in abandoned
        )
        if building_key:
            assert building_key.split(":", 1)[0] in abandoned
    with monkeypatch.context() as patch:
        if fault == "cipher":
            patch.setitem(envelope._ciphers, "factory", _BatchCipher())
        if fault == "abandon-release":
            for _ in range(200):
                rebuilt = snapshots.refresh_snapshot(runtime, project, days=1, now=NOW)
                if rebuilt["complete"]:
                    break
                for dimension, previous in served.items():
                    current = snapshots.read_snapshot(
                        runtime, project, dimension=dimension, days=1
                    )
                    assert current["generation"] == served_generation
                    assert current["items"] == previous["items"]
                    assert current["total_micros"] == 33
            else:
                pytest.fail("Recovery after interrupted abandonment did not finish")
        else:
            rebuilt = build_attribution(runtime, project, days=1, now=NOW)
        assert rebuilt["total_micros"] == 33
        assert rebuilt["generation"] != served_generation
        if fault == "cipher":
            assert rebuilt["generation"] == checkpoint["generation"]
            plan = runtime.beta.get_doc(project, snapshots.ROWS_KIND, building_key)
            assert plan is not None and plan.payload == frozen_payload
        elif fault == "abandon-release":
            for dimension, previous in served.items():
                recovered = snapshots.read_snapshot(runtime, project, dimension=dimension, days=1)
                assert recovered["items"] == previous["items"]
                assert recovered["total_micros"] == 33
    assert rebuilt["generation"] not in abandoned
    for generation in abandoned:
        assert not runtime.beta.list_docs(
            project, snapshots.ROWS_KIND, prefix=generation + ":"
        ).raw_keys


@pytest.mark.parametrize("malformed_timestamp", [False, True])
def test_snapshot_fourth_window_evicts_the_oldest(
    runtime: FactoryRuntime,
    project: str,
    monkeypatch: pytest.MonkeyPatch,
    malformed_timestamp: bool,
) -> None:
    from omnigent.factory.beta import attribution_snapshot as snapshots

    _snapshot_sources(runtime, project, monkeypatch)
    # Three window heads are retained. A fourth durably queues the oldest
    # before evicting it, and cleans that generation before building new rows.
    for days in (1, 2, 3):
        assert build_attribution(runtime, project, days=days, now=NOW)["total_micros"] == 33
    if malformed_timestamp:
        saved = runtime.beta.get_doc(project, snapshots.HEAD_KIND, "1")
        assert saved is not None
        runtime.beta.put_doc(
            project,
            snapshots.HEAD_KIND,
            "1",
            {key: value for key, value in saved.payload.items() if key != "generation"}
            | {"building": False, "as_of": "invalid"},
        )
    assert build_attribution(runtime, project, days=4, now=NOW)["total_micros"] == 33
    heads = runtime.beta.list_docs(project, "spend_attribution_head", limit=3)
    assert {row.key for row in heads.items} == {"2", "3", "4"}
    with pytest.raises(snapshots.SnapshotUnavailable):
        snapshots.read_snapshot(runtime, project, dimension="role", days=1)


def test_snapshot_workspace_leases_and_project_deletion(
    runtime: FactoryRuntime,
    project: str,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    clock: FakeClock,
) -> None:
    from omnigent.factory.beta import attribution_snapshot as snapshots
    from omnigent.factory.beta.store import WORKER_LEASE_RETENTION_SECONDS
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

    _snapshot_sources(runtime, project, monkeypatch)
    # Nondefault workspaces share global lease retention, but neither their
    # checkpoint nor their snapshot rows may collide with the default workspace.
    build_attribution(runtime, project, days=4, now=NOW)
    preserved = snapshots.read_snapshot(runtime, project, dimension="role", days=4)
    with workspace_scope(7):
        SqlAlchemyProjectStore(db_uri).create(project, "Snapshot board", None)
        runtime.settings.update(project, actor_user_id=None, changes={"enabled": True})
        snapshots.refresh_snapshot(runtime, project, days=1, now=NOW)
        clock.now += snapshots.LEASE_SECONDS + 1
        with pytest.raises(
            snapshots.SnapshotRefreshConflict,
            match="days=1 is unfinished; resume with days=1 until complete, then refresh days=2",
        ):
            snapshots.refresh_snapshot(runtime, project, days=2, now=NOW)
        assert build_attribution(runtime, project, days=1, now=NOW)["complete"]
        assert snapshots.refresh_snapshot(runtime, project, days=2, now=NOW)["building"]
        clock.now += WORKER_LEASE_RETENTION_SECONDS + snapshots.LEASE_SECONDS + 1
        assert runtime.beta._purge_worker_leases() == 1
        for _ in range(10):
            if snapshots.refresh_snapshot(runtime, project, days=3, now=NOW)[
                "building_generation"
            ]:
                break
        else:
            pytest.fail("The expired checkpoint's cleanup did not allow the next window")
        name = f"spend:{current_workspace_id()}:{project}"
        with workspace_scope(DEFAULT_WORKSPACE_ID):
            saved_state = runtime.beta.acquire_lease(name, "inspect", 60)
            assert saved_state and saved_state["days"] == 3
            runtime.beta.release_lease(name, "inspect")
        assert cleanup.delete_project(runtime.beta, project, max_batches=20)
        assert runtime.beta.list_docs(project, snapshots.HEAD_KIND).raw_keys == ()
        assert runtime.beta.list_docs(project, snapshots.ROWS_KIND).raw_keys == ()
        clock.now += WORKER_LEASE_RETENTION_SECONDS + snapshots.LEASE_SECONDS + 1
        assert runtime.beta._purge_worker_leases() == 1
        with workspace_scope(DEFAULT_WORKSPACE_ID):
            assert runtime.beta.acquire_lease(name, "after-delete", 60) == {}
            runtime.beta.release_lease(name, "after-delete", completed=True)
    assert snapshots.read_snapshot(runtime, project, dimension="role", days=4) == preserved
    assert cleanup.delete_project(runtime.beta, project, max_batches=20)
    assert runtime.beta.list_docs(project, snapshots.HEAD_KIND).raw_keys == ()
    assert runtime.beta.list_docs(project, snapshots.ROWS_KIND).raw_keys == ()
    with pytest.raises(snapshots.SnapshotUnavailable, match="hasn't been calculated"):
        snapshots.read_snapshot(runtime, project, dimension="role", days=4)


def test_snapshot_steps_bound_auxiliary_reads_and_writes(
    runtime: FactoryRuntime,
    project: str,
    monkeypatch: pytest.MonkeyPatch,
    clock: FakeClock,
) -> None:
    from omnigent.factory.beta import attribution_snapshot as snapshots

    root = runtime.conversation_store.create_conversation(
        project_id=project, labels={PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID}
    )
    for _ in range(40):
        identifier = ticket(
            runtime,
            project,
            monkeypatch,
            [(NOW - 60, OPEN), (NOW - 30, REVIEW), (NOW - 10, DONE)],
            session=root.id,
        )
        runtime.tickets.link_session(project, identifier, root.id)
    # Reuse a cached event query compiled with a larger page, as full dialect runs do.
    runtime.tickets.list_events(project, identifier, limit=100)
    runtime.beta.add_to_totals(
        project,
        "cost_day",
        {total_key(TODAY - day, root.id): 100 for day in range(8)},
        field="micros",
    )
    writes, deletes = [], []
    put = runtime.beta.put_doc
    delete = runtime.beta.delete_doc_by_raw_key

    def measured_put(*args: Any, **kwargs: Any) -> bool:
        assert kwargs.get("lease") is not None
        writes.append(args[2])
        return put(*args, **kwargs)

    def measured_delete(*args: Any, **kwargs: Any) -> bool:
        assert kwargs.get("lease") is not None
        deletes.append(args[2])
        return delete(*args, **kwargs)

    monkeypatch.setattr(runtime.beta, "put_doc", measured_put)
    monkeypatch.setattr(runtime.beta, "delete_doc_by_raw_key", measured_delete)
    phases = Counter()
    measurements = []
    for _ in range(100):
        writes.clear()
        deletes.clear()
        with recorded_build_budget(
            engines=[
                runtime.beta._engine,
                runtime.tickets._engine,
                runtime.conversation_store._engine,
            ]
        ) as budget:
            result = snapshots.refresh_snapshot(runtime, project, days=8, now=NOW)
        reads = budget["reads"]
        assert reads <= snapshots.STEP_READ_MAX, (budget, result)
        # SQL writes include counters and queue rows; these are logical documents.
        assert len(writes) <= snapshots.STEP_WRITE_MAX
        assert len(deletes) <= snapshots.CLEANUP_MAX
        measurements.append((reads, len(writes), len(deletes)))
        if result["complete"]:
            break
        phases[result["progress"]["phase"]] += 1
        clock.now += 5
    else:
        pytest.fail("The source phases did not finish")
    assert all(phases[phase] >= 2 for phase in ("events", "links", "cost", "apply")), phases
    assert result["total_micros"] == 800
    assert max(reads for reads, _, _ in measurements) > 100
    served = snapshots.read_snapshot(runtime, project, dimension="ticket", days=8)
    assert "weights_capped" in served["approximation_reasons"]
    assert (
        sum(row["micros"] for row in served["items"]) + served["unattributed_ticket_micros"] == 800
    )


@pytest.mark.parametrize(
    "head_loss",
    [
        "missing",
        "damaged",
        "empty-manifest",
        "cleanup-manifest",
        "other-cleanup-manifest",
        "self-cleanup-manifest",
    ],
)
def test_snapshot_reset_preserves_other_windows_and_replays(
    runtime: FactoryRuntime,
    project: str,
    monkeypatch: pytest.MonkeyPatch,
    clock: FakeClock,
    head_loss: str,
) -> None:
    """Interrupted orphan cleanup preserves every readable window."""
    from omnigent.factory.beta import attribution_snapshot as snapshots

    root = runtime.conversation_store.create_conversation(
        project_id=project, labels={PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID}
    )
    runtime.beta.add_to_totals(project, "cost_day", {total_key(TODAY, root.id): 9}, field="micros")
    build_attribution(runtime, project, days=7, now=NOW)
    if head_loss not in {"other-cleanup-manifest", "self-cleanup-manifest"}:
        build_attribution(runtime, project, days=1, now=NOW)
    other = runtime.beta.get_doc(project, snapshots.HEAD_KIND, "7")
    assert other is not None
    building = uuid.uuid4().hex
    runtime.beta.put_doc(
        project, snapshots.ROWS_KIND, building + ":r:orchestrator", {"v": 1, "micros": 4}
    )
    runtime.beta.put_doc(
        project,
        snapshots.HEAD_KIND,
        "7",
        {
            **other.payload,
            "building": True,
            "building_generation": building,
            **({"pending_cleanup": ["damaged"]} if head_loss == "other-cleanup-manifest" else {}),
            **(
                {"pending_cleanup": [other.payload["generation"]]}
                if head_loss == "self-cleanup-manifest"
                else {}
            ),
        },
    )
    preserved = {
        dimension: snapshots.read_snapshot(runtime, project, dimension=dimension, days=7)
        for dimension in ("role", "ticket")
    }
    lost = runtime.beta.get_doc(project, snapshots.HEAD_KIND, "1")
    served_target = {
        dimension: snapshots.read_snapshot(runtime, project, dimension=dimension, days=1)
        for dimension in (("role", "ticket") if lost is not None else ())
    }
    if head_loss in {"cleanup-manifest", "other-cleanup-manifest", "self-cleanup-manifest"}:
        source = lost if lost is not None else other
        orphan = uuid.uuid4().hex
        for row in runtime.beta.list_docs(
            project, snapshots.ROWS_KIND, prefix=source.payload["generation"] + ":"
        ).items:
            runtime.beta.put_doc(
                project,
                snapshots.ROWS_KIND,
                orphan + row.key[len(source.payload["generation"]) :],
                row.payload,
            )
    else:
        assert lost is not None
        orphan = lost.payload["generation"]
    for _ in range(127):
        runtime.beta.put_doc(
            project,
            snapshots.ROWS_KIND,
            f"{orphan}:t:{uuid.uuid4().hex}",
            {"v": 1, "micros": 1, "applied": {"apply": "source"}},
        )
    # Recovery must also delete a row whose physical key cannot be decoded.
    with runtime.beta._engine.begin() as connection:
        connection.execute(
            sa.update(SqlBetaFactoryDoc)
            .where(
                SqlBetaFactoryDoc.project_id == project,
                SqlBetaFactoryDoc.kind == 117,
                SqlBetaFactoryDoc.doc_key == f"{orphan}:r:orchestrator".encode(),
            )
            .values(doc_key=f"{orphan}:".encode() + b"\xff")
        )
    if head_loss == "missing":
        runtime.beta.delete_doc(project, snapshots.HEAD_KIND, "1")
    elif head_loss == "cleanup-manifest":
        assert lost is not None
        runtime.beta.put_doc(
            project, snapshots.HEAD_KIND, "1", {**lost.payload, "pending_cleanup": ["damaged"]}
        )
    elif head_loss == "empty-manifest":
        # A lease checkpoint can survive damage to its building manifest.
        state = snapshots.BuildState(
            generation=orphan,
            days=1,
            first_day=TODAY,
            last_day=TODAY,
            phase="cost",
            started_at=NOW,
        )
        lease_name = f"spend:{current_workspace_id()}:{project}"
        assert (
            runtime.beta.acquire_lease(lease_name, "stopped-holder", 60, state=state.model_dump())
            is not None
        )
        runtime.beta.release_lease(lease_name, "stopped-holder")
        runtime.beta.put_doc(project, snapshots.HEAD_KIND, "1", {"v": 1, "building": False})
    elif head_loss == "damaged":
        with runtime.beta._engine.begin() as connection:
            connection.execute(
                sa.update(SqlBetaFactoryDoc)
                .where(
                    SqlBetaFactoryDoc.project_id == project,
                    SqlBetaFactoryDoc.kind == 118,
                    SqlBetaFactoryDoc.doc_key == b"1",
                )
                .values(payload=sa.type_coerce(b"damaged head", sa.LargeBinary))
            )
    list_docs = runtime.beta.list_docs
    delete = runtime.beta.delete_doc_by_raw_key
    run = snapshots.BuildStep.run
    deleted = []
    stopped = False
    source_steps = []

    def interrupted_delete(*args: Any, **kwargs: Any) -> bool:
        nonlocal stopped
        assert kwargs.get("lease") is not None
        result = delete(*args, **kwargs)
        if args[1] == snapshots.ROWS_KIND and args[2].startswith(orphan.encode() + b":"):
            deleted.append(args[2])
            if len(deleted) == 3 and not stopped:
                stopped = True
                raise RuntimeError("Stopped during orphan reset")
        return result

    def source_step(step: Any) -> Any:
        assert list_docs(project, snapshots.ROWS_KIND, prefix=orphan + ":", limit=1).raw_keys == ()
        source_steps.append(step.state.phase)
        return run(step)

    monkeypatch.setattr(runtime.beta, "delete_doc_by_raw_key", interrupted_delete)
    monkeypatch.setattr(snapshots.BuildStep, "run", source_step)
    for _ in range(100):
        delete_start = len(deleted)
        with recorded_build_budget(
            engines=[
                runtime.beta._engine,
                runtime.tickets._engine,
                runtime.conversation_store._engine,
            ]
        ) as budget:
            try:
                result = snapshots.refresh_snapshot(runtime, project, days=1, now=NOW)
            except RuntimeError as exc:
                assert str(exc) == "Stopped during orphan reset"
                result = {"complete": False}
        assert budget["reads"] <= snapshots.STEP_READ_MAX, budget
        assert len(deleted) - delete_start <= snapshots.CLEANUP_MAX
        for dimension, previous in preserved.items():
            current = snapshots.read_snapshot(runtime, project, dimension=dimension, days=7)
            assert current == previous
        if head_loss == "cleanup-manifest" and not result["complete"]:
            for dimension, previous in served_target.items():
                current = snapshots.read_snapshot(runtime, project, dimension=dimension, days=1)
                assert current["generation"] == previous["generation"]
                assert current["items"] == previous["items"]
                assert current["total_micros"] == previous["total_micros"]
        clock.now += 5
        if result["complete"]:
            break
    else:
        pytest.fail("Recovery did not finish")
    assert stopped and len(deleted) == 129
    assert source_steps
    assert snapshots.read_snapshot(runtime, project, dimension="role", days=1)["total_micros"] == 9
    assert list_docs(project, snapshots.ROWS_KIND, prefix=orphan + ":").raw_keys == ()
    assert len(list_docs(project, snapshots.ROWS_KIND, prefix=building + ":").raw_keys) == (
        0 if head_loss == "other-cleanup-manifest" else 1
    )
    if head_loss == "self-cleanup-manifest":
        repaired = runtime.beta.get_doc(project, snapshots.HEAD_KIND, "7")
        assert repaired is not None and repaired.payload["pending_cleanup"] == []
    if head_loss != "other-cleanup-manifest":
        with monkeypatch.context() as patch:
            patch.setattr(
                snapshots,
                "reset_step",
                lambda *_args, **_kwargs: pytest.fail(
                    "A valid finished head must keep normal cleanup"
                ),
            )
            snapshots.refresh_snapshot(runtime, project, days=7, now=NOW)
