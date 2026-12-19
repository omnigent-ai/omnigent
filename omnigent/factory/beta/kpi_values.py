"""Bounded KPI series and approximate attribution of daily root-session spend.

KPI windows end yesterday, matching their target checks. Spend attribution includes
today and preserves integer micro-dollars. Without per-turn costs, a session-day
is split by its ticket activity that day, then by links overlapping that day.
Current session role labels attribute whole root trees; historical role changes,
helper creators and side-chat ancestry are not reconstructed.
Unreadable or unsupported beta records are skipped and counted. Source caps and
cipher outages still fail the read. KPI values read lifetime histories, capped
at 10,000 events across the project
even for a one-day window. Exceeding that cap refuses the whole values request.
Attribution reads completed snapshots built by separate bounded refresh steps.
"""

import asyncio
import dataclasses
import itertools
import json
import math
import statistics
import threading
import time
from collections import Counter, defaultdict
from collections.abc import Callable
from functools import cache
from typing import TYPE_CHECKING, Annotated, Any, Literal, TypeVar

from cachetools import TTLCache
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from omnigent.db.db_models import current_workspace_id
from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.factory.assignees import assigned_identity
from omnigent.factory.beta import attribution_snapshot, kpis, pr_metrics
from omnigent.factory.beta.cost import SPEND_DAYS_MAX, total_key
from omnigent.factory.beta.kinds import DOC_KINDS
from omnigent.factory.beta.kpi_models import ProjectKpi
from omnigent.factory.beta.routes import BetaCaller, BetaGate, _refusal
from omnigent.factory.beta.store import PAGE_MAX, BetaCapError, BetaStoreError, day_of
from omnigent.factory.project_settings import factory_settings
from omnigent.factory.stages import project_stages
from omnigent.server.auth import LEVEL_EDIT
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY

if TYPE_CHECKING:
    from omnigent.factory.beta.tools import BetaToolCall
    from omnigent.factory.runtime import FactoryRuntime

_T = TypeVar("_T")

DAY = 86_400
SOURCE_MAX = 2_000
EVENT_MAX = 10_000
TREND_DAYS = 7
UNAVAILABLE = {
    "changes_landed": "The landed-stage and commit-status sources are not available.",
    "daily_active_humans": (
        "The usage stream does not record all human ticket and message activity."
    ),
}
TICKET_METRICS = {
    "tickets_shipped",
    "rework_tickets",
    "time_to_merged_median_hours",
    "time_to_merged_p90_hours",
    "spend_per_finished_ticket_usd",
}
#: Stage events the history cache keeps across projects; one project holds at most EVENT_MAX.
HISTORY_CACHE_EVENTS = 2 * EVENT_MAX
HISTORY_CACHE_SECONDS = 300
#: The only event kinds, and payload key, that ticket series read.
STAGE_EVENT_KINDS = frozenset({"created", "updated"})

_History = dict[str, list[Any]]
_HistoryKey = tuple[object, str, tuple[tuple[str, int], ...]]


def _new_history_cache() -> WorkspaceScopedCache[_HistoryKey, tuple[int, _History]]:
    return WorkspaceScopedCache(
        lambda: TTLCache(
            maxsize=HISTORY_CACHE_EVENTS,
            ttl=HISTORY_CACHE_SECONDS,
            timer=lambda: time.monotonic(),
            getsizeof=lambda entry: entry[0],
        ),
        reset_on_error=True,
    )


_ticket_history_cache = _new_history_cache()


class _Flight:
    def __init__(self) -> None:
        self.done = threading.Event()
        self.result: Any = None
        self.error: BaseException | None = None


_flights: dict[tuple[Any, ...], _Flight] = {}
_flights_guard = threading.Lock()


def _shared(key: tuple[Any, ...], compute: Callable[[], _T]) -> _T:
    """Run *compute* once for callers that ask for the same *key* while it runs.

    Many people opening one board's Summary at once then cost one computation, not
    one each. Keys carry the workspace, so tenants never share a result.
    """
    key = (current_workspace_id(), *key)
    with _flights_guard:
        flight = _flights.get(key)
        leader = flight is None
        if flight is None:
            flight = _flights[key] = _Flight()
    if not leader:
        flight.done.wait()
        if flight.error is not None:
            raise flight.error
        return flight.result
    try:
        flight.result = compute()
    except BaseException as exc:
        flight.error = exc
        raise
    finally:
        with _flights_guard:
            del _flights[key]
        flight.done.set()
    return flight.result


def _stage_event(event: Any) -> Any:
    """The event with only the payload field ticket series read, so cached histories stay small."""
    stage = event.payload.get("stage")
    return dataclasses.replace(event, payload={} if stage is None else {"stage": stage})


class KpiHistoryLimitError(BetaCapError):
    """The project's lifetime ticket-event history exceeds the KPI read budget."""

    def __init__(self) -> None:
        super().__init__("KPI ticket history", EVENT_MAX)

    def __str__(self) -> str:
        return "This project's full history is too large for KPI values yet."


class AttributionOptions(BaseModel):
    """One page of a spend dimension over UTC days including today."""

    model_config = ConfigDict(extra="forbid", strict=True)
    dimension: Literal["role", "ticket"]
    after: str | None = Field(default=None, max_length=2048)
    limit: int = Field(default=50, ge=1, le=PAGE_MAX)
    days: int = Field(default=30, ge=1, le=SPEND_DAYS_MAX)


class ValueOptions(BaseModel):
    """Completed UTC days to measure and an optional role's KPI definitions."""

    model_config = ConfigDict(extra="forbid", strict=True)
    days: int = Field(default=7, ge=1, le=SPEND_DAYS_MAX)
    identity_id: str | None = None


def _days(days: int, now: float | None) -> tuple[int, int]:
    if type(days) is not int or not 1 <= days <= SPEND_DAYS_MAX:
        raise BetaStoreError(f"days must be between 1 and {SPEND_DAYS_MAX}")
    today = day_of(time.time() if now is None else now)
    return today - days + 1, today


def _pages(
    read: Callable[..., Any],
    maximum: int,
    *,
    skipped: Counter[str],
    source: str = "records",
    **kwargs: Any,
) -> list[Any]:
    """Read capped pages, counting unreadable and unsupported rows against the cap."""
    items, cursor, scanned = [], None, 0
    kind = kwargs.get("kind")
    source = kind or source
    for _ in range(maximum // PAGE_MAX + 1):
        page = read(after=cursor, limit=min(PAGE_MAX, maximum - scanned + 1), **kwargs)
        unreadable = getattr(page, "unreadable", 0)
        skipped[source] += unreadable
        scanned += len(page.items) + unreadable
        if scanned > maximum:
            raise BetaCapError("KPI source records", maximum)
        for item in page.items:
            if kind and (
                type(item.payload.get("v")) is not int
                or item.payload["v"] != 1
                or not DOC_KINDS[kind].key.matches(item.key)
            ):
                skipped[source] += 1
                continue
            items.append(item)
        cursor = page.next_cursor
        if cursor is None:
            return items
    raise BetaCapError("KPI source pages", maximum)


def _partial(skipped: Counter[str]) -> dict[str, Any]:
    """Describe the source rows left out of a successful read."""
    count = skipped.total()
    return {
        "partial": count > 0,
        "skipped": count,
        "skipped_by_source": {source: count for source, count in sorted(skipped.items()) if count},
    }


def _tickets(
    runtime: "FactoryRuntime",
    project: str,
    skipped: Counter[str],
    *,
    tickets: list[Any] | None = None,
) -> tuple[list[Any], dict[str, list[Any]]]:
    tickets = (
        tickets
        if tickets is not None
        else _pages(
            runtime.tickets.list_tickets,
            SOURCE_MAX,
            skipped=skipped,
            source="tickets",
            project_id=project,
        )
    )
    # Every ticket's committed event count is the board's high-water mark: events
    # below it never change, so one read serves every view until a ticket moves on.
    key = (
        runtime.tickets,
        project,
        tuple((ticket.id, ticket.next_event_position) for ticket in tickets),
    )
    cached = _ticket_history_cache.get(key)
    if cached is None:

        def read() -> tuple[int, _History]:
            found = _ticket_history_cache.get(key)
            if found is not None:
                return found
            found = _read_histories(runtime, project, tickets)
            if found[0] <= HISTORY_CACHE_EVENTS:
                _ticket_history_cache[key] = found
            return found

        cached = _shared(("histories", *key), read)
    return tickets, cached[1]


def _read_histories(
    runtime: "FactoryRuntime", project: str, tickets: list[Any]
) -> tuple[int, _History]:
    """Read the project's events in a few pages and keep each ticket's committed stage events.

    Damaged rows fail the read instead of being skipped, so a committed position is
    either present or the ticket's history is left empty and reported by the series.
    """
    listed = {ticket.id: ticket for ticket in tickets}
    events: dict[str, list[Any]] = {ticket_id: [] for ticket_id in listed}
    scanned, cursor = 0, None
    while True:
        page = runtime.tickets.list_project_events(project, after=cursor)
        scanned += len(page.items)
        if scanned > EVENT_MAX:
            raise KpiHistoryLimitError()
        for event in page.items:
            if event.ticket_id in events:
                events[event.ticket_id].append(event)
        cursor = page.next_cursor
        if cursor is None:
            break
    histories: _History = {}
    for ticket_id, ticket in listed.items():
        committed = [
            event for event in events[ticket_id] if event.position < ticket.next_event_position
        ]
        # Later appends need not match the inventory count, but every known
        # committed position must be present.
        histories[ticket_id] = (
            []
            if ticket.next_event_position > len({event.position for event in committed})
            else [_stage_event(event) for event in committed if event.kind in STAGE_EVENT_KINDS]
        )
    return sum(len(history) for history in histories.values()) + 1, histories


def _refresh_marker(
    runtime: "FactoryRuntime", project: str, skipped: Counter[str]
) -> dict[str, Any] | None:
    """Validate snapshot metadata using the same contract as the PR reader."""
    markers = _pages(
        runtime.beta.list_docs,
        1,
        skipped=skipped,
        project_id=project,
        kind="merged_prs_refresh",
        require_enabled=True,
    )
    status = pr_metrics._refresh_status(markers[0]) if markers else None
    if markers and status is None:
        skipped["merged_prs_refresh"] += 1
    if status is not None and not status.get("generation"):
        # Legacy markers cannot prove that a document read belongs to one refresh.
        status["complete"] = False
    return status


def _spend_rows(
    runtime: "FactoryRuntime", project: str, first: int, last: int, skipped: Counter[str]
) -> list[tuple[str, int, int]]:
    docs = _pages(
        runtime.beta.list_docs,
        20_000,
        skipped=skipped,
        project_id=project,
        kind="cost_day",
        require_enabled=True,
        first_prefix=total_key(first, ""),
        last_prefix=total_key(last, ""),
    )
    rows = []
    for doc in docs:
        day, _, root = doc.key.partition(":")
        amount = doc.payload.get("micros")
        if type(amount) is not int:
            skipped["cost_day"] += 1
            continue
        rows.append((root, int(day), amount))
    return rows


def _sessions(runtime: "FactoryRuntime", project: str, ids: set[str]) -> dict[str, Any]:
    if len(ids) > EVENT_MAX:
        raise BetaCapError("KPI source sessions", EVENT_MAX)
    store = runtime.conversation_store
    if store is None:
        return {}
    result = {}
    codec = runtime._session_ids()
    ordered = sorted(key for key in ids if codec.to_stored(key) is not None)
    for offset in range(0, len(ordered), PAGE_MAX):
        found = store.get_conversations(
            ordered[offset : offset + PAGE_MAX], label_keys=(PROJECT_IDENTITY_LABEL_KEY,)
        )
        result.update((key, value) for key, value in found.items() if value.project_id == project)
    return result


def _stage(entry: dict[str, Any]) -> dict[str, Any] | None:
    stage = entry.get("stage")
    return stage if isinstance(stage, dict) and isinstance(stage.get("id"), str) else None


def _ticket_series(
    runtime: "FactoryRuntime",
    project: str,
    tickets: list[Any],
    events: dict[str, list[Any]],
    skipped: Counter[str],
) -> dict[str, list[tuple[int, str, float | None]]]:
    """Use durable stage snapshots, with the rebuildable cache as a fallback.

    Cache rows alone have no completeness marker. Durable events establish every
    position before cached snapshots can be used for it.
    """
    cached = {
        doc.key: doc.payload
        for doc in _pages(
            runtime.beta.list_docs,
            20_000,
            skipped=skipped,
            project_id=project,
            kind="stage_moves",
            require_enabled=True,
        )
    }
    entity = runtime.project(project)
    if entity is None:
        raise BetaStoreError("Project not found")
    stages = project_stages(factory_settings(entity.config)).stages
    rank = {stage.id: i for i, stage in enumerate(stages)}
    review = {
        stage.id
        for stage in stages
        if "review" in stage.id.lower() or "review" in stage.name.lower()
    }
    result: dict[str, list[tuple[int, str, float | None]]] = {name: [] for name in TICKET_METRICS}
    for ticket in tickets:
        history = []
        for event in events[ticket.id]:
            if event.kind not in {"created", "updated"}:
                continue
            stage = _stage(event.payload)
            if stage is None:
                saved = cached.get(f"{ticket.id}:{event.position}", {})
                if (
                    saved.get("v") == 1
                    and saved.get("created_at") == event.created_at
                    and saved.get("kind") == event.kind
                ):
                    stage = _stage(saved)
            if stage is not None:
                history.append((event, stage))
        if not history or history[-1][1]["id"] != ticket.stage_id:
            skipped["ticket_history"] += 1
            continue

        def done(stage: dict[str, Any]) -> bool:
            return bool(stage.get("is_complete")) and stage.get("outcome") != "cancelled"

        cancelled = bool(history) and history[-1][1].get("outcome") == "cancelled"
        for event, stage in history:
            if event.kind != "created" and done(stage) and not cancelled:
                result["tickets_shipped"].append((day_of(event.created_at), ticket.id, None))
        for (_, before), (event, after) in itertools.pairwise(history):
            reopened = done(before) and not after.get("is_complete")
            sent_back = (
                before["id"] in review
                and after["id"] not in review
                and not after.get("is_complete")
                and rank.get(after["id"], len(rank)) < rank.get(before["id"], -1)
            )
            if reopened or sent_back:
                result["rework_tickets"].append((day_of(event.created_at), ticket.id, None))
        reached = [
            (event, stage) for event, stage in history if event.kind != "created" and done(stage)
        ]
        if (
            history
            and reached
            and done(history[-1][1])
            and ticket.stage_id == history[-1][1]["id"]
        ):
            event = reached[-1][0]
            hours = max(0, event.created_at - ticket.created_at) / 3600
            for metric in ("time_to_merged_median_hours", "time_to_merged_p90_hours"):
                result[metric].append((day_of(event.created_at), ticket.id, hours))
    return result


def _aggregate(
    metric: str, items: list[tuple[int, str, float | None]], first: int, last: int
) -> tuple[float | None, int | None]:
    selected = [item for item in items if first <= item[0] <= last]
    if metric == "spend_usd":
        return round(sum(item[2] or 0 for item in selected) / 1_000_000, 2), None
    if metric.startswith("time_to_merged"):
        values = sorted(item[2] for item in selected if item[2] is not None)
        if not values:
            return None, 0
        value = (
            statistics.median(values)
            if "median" in metric
            else values[math.ceil(len(values) * 0.9) - 1]
        )
        return round(value, 1), len(values)
    return len({item[1] for item in selected}), None


def _status(kpi: ProjectKpi, value: float | None, available: bool) -> str:
    if kpi.metric == "none":
        return "not_measured"
    if not available:
        return "unavailable"
    if value is None or kpi.target is None:
        return "no_data"
    met = value <= kpi.target if kpi.direction == "at_most" else value >= kpi.target
    return "met" if met else "missed"


def values(
    runtime: "FactoryRuntime",
    project: str,
    *,
    days: int = 7,
    identity_id: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Each current definition's value, target status and seven completed days of trend.

    Ticket metrics validate bounded lifetime histories before filtering the window;
    a short window can still refuse with the history limit instead of a partial value.
    Identical reads that overlap share one computation; the result depends only on
    these arguments, the definitions revision this read loaded and the day, never on
    who asks. A read that starts after a save loads the new revision, so it never
    joins a computation still holding the previous one.
    """
    _, today = _days(days, now)
    definitions = kpis.current(runtime, project, identity_id=identity_id)
    return _shared(
        ("values", runtime, project, days, identity_id, today, definitions["revision"]),
        lambda: _values(
            runtime, project, definitions, days=days, identity_id=identity_id, now=now
        ),
    )


def _values(
    runtime: "FactoryRuntime",
    project: str,
    definitions: dict[str, Any],
    *,
    days: int,
    identity_id: str | None,
    now: float | None,
) -> dict[str, Any]:
    skipped: Counter[str] = Counter()
    _, today = _days(days, now)
    first, last = today - days, today - 1
    earliest = min(first, today - TREND_DAYS)
    unsupported_head = definitions.get("unreadable_reason") == "unsupported_head"
    if definitions.get("readable") is False and not unsupported_head:
        skipped["role_kpi_rev" if identity_id is not None else "kpi_rev"] += 1
    parsed = [ProjectKpi.model_validate(item) for item in definitions["kpis"]]
    wanted = {kpi.metric for kpi in parsed}
    series: dict[str, list[tuple[int, str, float | None]]] = {}
    reasons = dict(UNAVAILABLE)
    measurable = wanted - reasons.keys() - {"none"}
    role_tickets: set[str] | None = None
    role_sessions: set[str] | None = None
    tickets = None
    if identity_id is not None:
        role = runtime.identities.get_identity(project, identity_id)
        if role is None:
            raise BetaStoreError("Identity not found")
        identity_id = role.id
    if identity_id is not None and measurable & (TICKET_METRICS | {"merged_prs"}):
        tickets = _pages(
            runtime.tickets.list_tickets,
            SOURCE_MAX,
            skipped=skipped,
            source="tickets",
            project_id=project,
        )
        role_tickets = {
            ticket.id
            for ticket in tickets
            if any(
                label.get("key") == "assignee"
                and assigned_identity(label.get("value")) == identity_id
                for label in ticket.labels
            )
        }
    if measurable & TICKET_METRICS:
        tickets, events = _tickets(runtime, project, skipped, tickets=tickets)
        if role_tickets is not None:
            tickets = [ticket for ticket in tickets if ticket.id in role_tickets]
        series.update(_ticket_series(runtime, project, tickets, events, skipped))
    if measurable & {"spend_usd", "spend_per_finished_ticket_usd"}:
        spend_rows = _spend_rows(runtime, project, earliest, last, skipped)
        if identity_id is not None:
            sessions = _sessions(runtime, project, {root for root, _, _ in spend_rows})
            role_sessions = {
                key
                for key, session in sessions.items()
                if session.labels.get(PROJECT_IDENTITY_LABEL_KEY) == identity_id
            }
            spend_rows = [row for row in spend_rows if row[0] in role_sessions]
        series["spend_usd"] = [(day, root, amount) for root, day, amount in spend_rows]
    refresh = None
    if "merged_prs" in measurable:
        refresh = _refresh_marker(runtime, project, skipped)
        if not refresh or refresh.get("v") != 1 or refresh.get("complete") is not True:
            reasons["merged_prs"] = "The merged PR snapshot has not finished refreshing."
        else:
            series["merged_prs"] = []
            merged = _pages(
                runtime.beta.list_docs,
                SOURCE_MAX,
                skipped=skipped,
                project_id=project,
                kind="merged_prs",
                prefix=refresh["generation"] + ":",
                require_enabled=True,
            )
            latest = _refresh_marker(runtime, project, skipped)
            if (
                latest is None
                or latest.get("complete") is not True
                or latest.get("generation") != refresh.get("generation")
            ):
                refresh = {**refresh, "complete": False}
                reasons["merged_prs"] = "The merged PR snapshot changed while it was being read."
            # Validate before collecting IDs: malformed persisted identifiers must
            # never reach the conversation store's UUID binding.
            validated = []
            for doc in merged:
                payload = pr_metrics._merged_pr(doc)
                if payload is None:
                    skipped["merged_prs"] += 1
                else:
                    validated.append((doc.key, payload))
            if identity_id is not None:
                sessions = _sessions(
                    runtime,
                    project,
                    {
                        payload["session_id"]
                        for _, payload in validated
                        if payload["session_id"] is not None
                    },
                )
                root_of = {key: session.root_conversation_id for key, session in sessions.items()}
                missing = {root for root in root_of.values() if root not in sessions}
                sessions.update(_sessions(runtime, project, missing))
                role_sessions = (role_sessions or set()) | {
                    key
                    for key, root in root_of.items()
                    if root in sessions
                    and sessions[root].labels.get(PROJECT_IDENTITY_LABEL_KEY) == identity_id
                }
            for key, payload in validated:
                at = payload["merged_at"]
                ticket_ids = payload["ticket_ids"]
                ticket_count = payload["ticket_count"]
                if identity_id is not None and not (
                    set(ticket_ids) & (role_tickets or set())
                    or payload["session_id"] in (role_sessions or set())
                ):
                    if (
                        ticket_count > len(ticket_ids)
                        and at is not None
                        and earliest <= day_of(at) <= last
                    ):
                        reasons["merged_prs"] = (
                            "The ticket sample cannot establish complete role membership."
                        )
                    continue
                if at is not None:
                    series["merged_prs"].append((day_of(at), key, None))

    # Daily points reuse one partition; window aggregates still deduplicate tickets
    # across days and compute percentiles from the full selected sample.
    daily: dict[str, dict[int, list[tuple[int, str, float | None]]]] = {}
    for metric, items in series.items():
        buckets: dict[int, list[tuple[int, str, float | None]]] = defaultdict(list)
        for item in items:
            buckets[item[0]].append(item)
        daily[metric] = buckets

    @cache
    def measure(metric: str, start: int, end: int) -> tuple[float | None, int | None]:
        if metric in reasons or metric == "none":
            return None, None
        if metric == "spend_per_finished_ticket_usd":
            count, _ = measure("tickets_shipped", start, end)
            spend = daily["spend_usd"].get(start, []) if start == end else series["spend_usd"]
            micros = sum(amount or 0 for day, _, amount in spend if start <= day <= end)
            return (round(micros / (count * 1_000_000), 2) if count else None), int(count or 0)
        items = daily[metric].get(start, []) if start == end else series[metric]
        return _aggregate(metric, items, start, end)

    rows = []
    for kpi in parsed:
        value, sample = measure(kpi.metric, first, last)
        trend, trend_sample = measure(kpi.metric, today - TREND_DAYS, last)
        available = kpi.metric not in reasons and kpi.metric != "none"
        rows.append(
            {
                **kpi.model_dump(),
                "value": value,
                "sample_size": sample,
                "status": _status(kpi, value, available),
                "unavailable_reason": reasons.get(kpi.metric),
                "trend": None
                if kpi.metric == "none"
                else {
                    "first_day": today - TREND_DAYS,
                    "last_day": last,
                    "value": trend,
                    "sample_size": trend_sample,
                    "status": _status(kpi, trend, available),
                    "by_day": [
                        {"day": day, "value": measure(kpi.metric, day, day)[0]}
                        for day in range(today - TREND_DAYS, today)
                    ],
                },
                "by_day": [
                    {"day": day, "value": measure(kpi.metric, day, day)[0]}
                    for day in range(first, today)
                ],
            }
        )
    return {
        **_partial(skipped),
        "revision": definitions["revision"],
        **(
            {"readable": False, "unreadable_reason": "unsupported_head"}
            if unsupported_head
            else {}
        ),
        "first_day": first,
        "last_day": last,
        "kpis": rows,
        "approximate": True,
        "approximation_reasons": [
            "lossy_spend_collection",
            "cached_pr_snapshot",
            "undated_prs_excluded",
        ],
        "merged_prs_refresh": refresh,
        "role_scope": None
        if identity_id is None
        else (
            "Current assignee identity IDs and root-session role labels; "
            "historical ownership is not reconstructed."
        ),
    }


AttributionPageError = attribution_snapshot.SnapshotCursorError


def attribution(
    runtime: "FactoryRuntime",
    project: str,
    *,
    dimension: str,
    days: int = 30,
    after: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Page one completed generation without scanning its sources.

    Refresh fixes the generation's window. A new generation invalidates old
    cursors; the client discards them and restarts at page 1. Midnight alone
    does not change a finished generation.
    """
    return attribution_snapshot.read_snapshot(
        runtime, project, dimension=dimension, days=days, after=after, limit=limit
    )


def read_tool(call: "BetaToolCall") -> str:
    """Read values through the provider's Viewer gate."""
    try:
        options = ValueOptions.model_validate(call.arguments)
    except ValidationError as exc:
        raise BetaStoreError("Invalid KPI value arguments") from exc
    return json.dumps(values(call.runtime, call.project.id, **options.model_dump()))


def attribution_tool(call: "BetaToolCall") -> str:
    """Read daily spend attribution through the provider's Viewer gate."""
    try:
        options = AttributionOptions.model_validate(call.arguments)
    except ValidationError as exc:
        raise BetaStoreError("Invalid spend attribution arguments") from exc
    return json.dumps(attribution(call.runtime, call.project.id, **options.model_dump()))


def add_routes(router: APIRouter, gate: BetaGate) -> None:
    """Mount JSON reads for project viewers."""

    @router.get("/v1/projects/{project_id}/kpis/values", response_model=None)
    async def read_values(
        request: Request,
        caller: Annotated[BetaCaller, Depends(gate.project())],
        days: int = Query(7, ge=1, le=SPEND_DAYS_MAX),
        identity_id: str | None = None,
    ) -> dict[str, Any] | JSONResponse:
        try:
            return await asyncio.to_thread(
                values,
                request.app.state.factory,
                caller.project.id,
                days=days,
                identity_id=identity_id,
            )
        except KpiHistoryLimitError as exc:
            return _refusal(409, "kpi_history_limit", str(exc))

    @router.get("/v1/projects/{project_id}/factory/beta/kpis/attribution", response_model=None)
    @router.get("/v1/projects/{project_id}/factory/beta/spend/attribution", response_model=None)
    async def read_attribution(
        request: Request,
        caller: Annotated[BetaCaller, Depends(gate.project())],
        dimension: str = Query(...),
        after: str | None = None,
        limit: int = Query(50, ge=1, le=PAGE_MAX),
        days: int = Query(30, ge=1, le=SPEND_DAYS_MAX),
    ) -> dict[str, Any] | JSONResponse:
        try:
            return await asyncio.to_thread(
                attribution,
                request.app.state.factory,
                caller.project.id,
                days=days,
                dimension=dimension,
                after=after,
                limit=limit,
            )
        except AttributionPageError as exc:
            return _refusal(400, "invalid_input", str(exc))
        except attribution_snapshot.SnapshotUnavailable as exc:
            return _refusal(409, "conflict", str(exc))

    @router.get(
        "/v1/projects/{project_id}/factory/beta/spend/attribution/tickets/{ticket_id}",
        response_model=None,
    )
    async def read_ticket_attribution(
        ticket_id: str,
        request: Request,
        caller: Annotated[BetaCaller, Depends(gate.project())],
        days: int = Query(30, ge=1, le=SPEND_DAYS_MAX),
    ) -> dict[str, Any] | JSONResponse:
        runtime = request.app.state.factory
        ticket = await asyncio.to_thread(runtime.tickets.get_ticket, caller.project.id, ticket_id)
        if ticket is None:
            return _refusal(404, "not_found", "Ticket not found")
        try:
            return await asyncio.to_thread(
                attribution_snapshot.read_ticket_snapshot,
                runtime,
                caller.project.id,
                ticket.id,
                days=days,
            )
        except attribution_snapshot.SnapshotUnavailable as exc:
            return _refusal(409, "conflict", str(exc))

    @router.post(
        "/v1/projects/{project_id}/factory/beta/kpis/attribution/refresh", response_model=None
    )
    async def refresh_attribution(
        request: Request,
        caller: Annotated[BetaCaller, Depends(gate.project(min_level=LEVEL_EDIT))],
        days: int = Query(30, ge=1, le=SPEND_DAYS_MAX),
    ) -> dict[str, Any] | JSONResponse:
        try:
            return await asyncio.to_thread(
                attribution_snapshot.refresh_snapshot,
                request.app.state.factory,
                caller.project.id,
                days=days,
            )
        except attribution_snapshot.SnapshotCursorError as exc:
            return _refusal(400, "invalid_input", str(exc))
        except (
            attribution_snapshot.SnapshotRefreshConflict,
            attribution_snapshot.SnapshotUnavailable,
        ) as exc:
            return _refusal(409, "conflict", str(exc))
