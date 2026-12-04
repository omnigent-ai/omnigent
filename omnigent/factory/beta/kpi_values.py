"""Bounded KPI series and approximate attribution of daily root-session spend.

KPI windows end yesterday, matching their target checks. Spend attribution includes
today and preserves integer micro-dollars. Without per-turn costs, a session-day
is split by its ticket activity that day, then by links overlapping that day.
Current session role labels attribute whole root trees; historical role changes,
helper creators and side-chat ancestry are not reconstructed.
Unreadable or unsupported beta records are skipped and counted. Source caps and
cipher outages still fail the read. Ticket calculations and nonempty attribution
read lifetime histories, capped at 10,000 events across the project even for a
one-day window. Exceeding that cap refuses the whole request without partial totals.
"""

import asyncio
import base64
import binascii
import itertools
import json
import math
import statistics
import time
from collections import Counter, defaultdict
from collections.abc import Callable
from functools import cache
from typing import TYPE_CHECKING, Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from omnigent.factory.assignees import assigned_identity
from omnigent.factory.beta import kpis, pr_metrics
from omnigent.factory.beta.cost import SPEND_DAYS_MAX, total_key
from omnigent.factory.beta.kinds import DOC_KINDS
from omnigent.factory.beta.kpi_models import ProjectKpi
from omnigent.factory.beta.routes import BetaCaller, BetaGate, _refusal
from omnigent.factory.beta.store import PAGE_MAX, BetaCapError, BetaStoreError, day_of
from omnigent.factory.identity_store import api_identity_id
from omnigent.factory.project_settings import factory_settings
from omnigent.factory.stages import project_stages
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY

if TYPE_CHECKING:
    from omnigent.factory.beta.tools import BetaToolCall
    from omnigent.factory.runtime import FactoryRuntime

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
    load_links: bool = True,
) -> tuple[list[Any], dict[str, list[Any]], list[Any]]:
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
    histories, links = {}, []
    remaining, remaining_links = EVENT_MAX, SOURCE_MAX
    for ticket in tickets:
        before = skipped["ticket_events"]
        try:
            events = _pages(
                runtime.tickets.list_events,
                remaining,
                skipped=skipped,
                source="ticket_events",
                project_id=project,
                ticket_id=ticket.id,
            )
        except BetaCapError as exc:
            raise KpiHistoryLimitError() from exc
        remaining -= len(events) + skipped["ticket_events"] - before
        histories[ticket.id] = events
        if not load_links:
            continue
        before = skipped["ticket_links"]
        previous_links = len(links)
        links.extend(
            _pages(
                runtime.tickets.ticket_sessions,
                remaining_links,
                skipped=skipped,
                source="ticket_links",
                project_id=project,
                ticket_id=ticket.id,
            )
        )
        remaining_links -= len(links) - previous_links + skipped["ticket_links"] - before
    return tickets, histories, links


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
    """Each current definition's value, target status and seven completed days of trend."""
    skipped: Counter[str] = Counter()
    _, today = _days(days, now)
    first, last = today - days, today - 1
    earliest = min(first, today - TREND_DAYS)
    definitions = kpis.current(runtime, project, identity_id=identity_id)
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
        tickets = _pages(
            runtime.tickets.list_tickets,
            SOURCE_MAX,
            skipped=skipped,
            source="tickets",
            project_id=project,
        )
        identity_id = role.id
        role_tickets = {
            ticket.id
            for ticket in tickets
            if any(
                label.get("key") == "assignee" and assigned_identity(label.get("value")) == role.id
                for label in ticket.labels
            )
        }
    if measurable & TICKET_METRICS:
        tickets, events, _ = _tickets(runtime, project, skipped, tickets=tickets, load_links=False)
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
            spend, _ = measure("spend_usd", start, end)
            return (round((spend or 0) / count, 2) if count else None), int(count or 0)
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


class AttributionPageError(BetaStoreError):
    """An attribution page or cursor is invalid."""


def attribution(
    runtime: "FactoryRuntime",
    project: str,
    *,
    dimension: str,
    days: int = 30,
    now: float | None = None,
    after: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Page one dimension while preserving complete scalar totals on every page.

    Each page recomputes the bounded sources. Amounts can change between requests;
    for a stable set of keys, ascending keyset paging neither repeats nor skips keys.
    If UTC midnight changes the window, a continuation returns 400. Discard the
    cursor and restart at page 1 without after.
    """
    skipped: Counter[str] = Counter()
    first, last = _days(days, now)
    if dimension not in {"role", "ticket"} or type(limit) is not int or not 1 <= limit <= PAGE_MAX:
        raise AttributionPageError("Invalid attribution dimension or limit")
    last_key = ""
    if after is not None:
        try:
            if not isinstance(after, str) or not 1 <= len(after) <= 2048:
                raise ValueError()
            decoded = json.loads(base64.b64decode(after, altchars=b"-_", validate=True))
            if (
                not isinstance(decoded, list)
                or len(decoded) != 6
                or [type(value) for value in decoded] != [int, str, str, int, int, str]
                or decoded[:5] != [1, project, dimension, first, last]
                or not isinstance(decoded[5], str)
                or not decoded[5]
            ):
                raise ValueError()
            last_key = decoded[5]
        except (ValueError, TypeError, UnicodeError, binascii.Error) as exc:
            raise AttributionPageError(
                "Invalid attribution cursor for this dimension or window"
            ) from exc
    rows = _spend_rows(runtime, project, first, last, skipped)
    tickets, events, links = _tickets(runtime, project, skipped) if rows else ([], {}, [])
    ids = {root for root, _, _ in rows}
    ids.update(link.session_id for link in links)
    ids.update(
        event.actor.session_id
        for history in events.values()
        for event in history
        if event.actor.session_id
    )
    sessions = _sessions(runtime, project, ids)
    root_of = {key: session.root_conversation_id for key, session in sessions.items()}
    missing = {root for root in root_of.values() if root not in sessions}
    sessions.update(_sessions(runtime, project, missing))
    activity: dict[tuple[str, int], Counter[str]] = defaultdict(Counter)
    for ticket, history in events.items():
        for event in history:
            if (
                event.kind in {"created", "updated", "comment"}
                and event.actor.session_id in sessions
            ):
                root = root_of.get(event.actor.session_id, event.actor.session_id)
                activity[(root, day_of(event.created_at))][ticket] += 1
    linked: dict[str, list[Any]] = defaultdict(list)
    for link in links:
        if link.session_id in sessions:
            linked[root_of.get(link.session_id, link.session_id)].append(link)
    completed = {}
    for ticket in tickets:
        history = [event for event in events[ticket.id] if _stage(event.payload) is not None]
        if history and history[-1].payload["stage"].get("is_complete"):
            completed[ticket.id] = history[-1].created_at
    by_role: Counter[str] = Counter()
    by_ticket: Counter[str] = Counter()
    unknown_role = unknown_ticket = 0
    for root, day, amount in rows:
        session = sessions.get(root)
        role = session.labels.get(PROJECT_IDENTITY_LABEL_KEY) if session else None
        if role:
            by_role[api_identity_id(role)] += amount
        else:
            unknown_role += amount
        weights = activity.get((root, day)) or Counter(
            {
                link.ticket_id: 1
                for link in linked.get(root, [])
                if link.created_at < (day + 1) * DAY
                and completed.get(link.ticket_id, (day + 1) * DAY) >= day * DAY
            }
        )
        if not weights:
            unknown_ticket += amount
            continue
        total = sum(weights.values())
        shares = {ticket: amount * weight // total for ticket, weight in weights.items()}
        shares[max(weights, key=lambda key: (weights[key], key))] += amount - sum(shares.values())
        by_ticket.update(shares)
    counts = by_role if dimension == "role" else by_ticket
    key_field = "identity_id" if dimension == "role" else "ticket_id"
    page = [(key, amount) for key, amount in sorted(counts.items()) if key > last_key][: limit + 1]
    next_cursor = (
        base64.urlsafe_b64encode(
            json.dumps([1, project, dimension, first, last, page[limit - 1][0]]).encode()
        ).decode()
        if len(page) > limit
        else None
    )
    return {
        **_partial(skipped),
        "unit": "micro_usd",
        "first_day": first,
        "last_day": last,
        "total_micros": sum(amount for _, _, amount in rows),
        "items": [{key_field: key, "micros": amount} for key, amount in page[:limit]],
        "next_cursor": next_cursor,
        "unattributed_role_micros": unknown_role,
        "unattributed_ticket_micros": unknown_ticket,
        "approximate": True,
        "approximation_reasons": [
            "lossy_collection",
            "daily_activity_or_link_weights",
            "current_root_role_labels",
        ],
        "limitations": (
            "Daily totals have no per-turn ticket costs. Role history, helper creators "
            "and side-chat ancestry are not reconstructed. Unlinked or missing sessions "
            "remain unattributed."
        ),
    }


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
        except KpiHistoryLimitError as exc:
            return _refusal(409, "kpi_history_limit", str(exc))
