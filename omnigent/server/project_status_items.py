"""The items behind a status number: what each day and the total counted, and what they left out.

Every value comes from the same :class:`~omnigent.server.project_kpis.MetricSeries`
the Summary and KPI tiles use, aggregated by the same code, so a drill-down always
agrees with the number it opened from. For count metrics, each day lists one row
per distinct ticket or PR, so a day's row count equals its value. A ticket that
counts on two days appears on both, and the total counts it once, on its latest
day (``counted_in_total``).
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Literal

from omnigent.server.project_kpis import (
    DAY,
    MetricSeries,
    SeriesItem,
    _day_start,
    aggregate,
    item_day,
    item_epoch,
    item_in_range,
    trend_since_day,
    weekday_mean_over,
)
from omnigent.server.project_status import MemberKey, StatusPeriod, status_period
from omnigent.server.project_status_spend import micros_to_cents

DrilldownRange = Literal["7d", "30d", "all", "trend"]
#: Most rows returned per list; ``truncated`` says when more exist.
ITEMS_MAX = 500


def range_bounds(range_id: DrilldownRange, period: StatusPeriod) -> tuple[int | None, str | None]:
    """The range's inclusive start as ``(epoch, day)``; ``trend`` is the KPI tiles' 8 days."""
    if range_id == "trend":
        first = trend_since_day(period.today_utc)
        return _day_start(first), first
    window = status_period(range_id, period.until_epoch)
    return window.since_epoch, window.since_day_utc


def _row(item: SeriesItem, metric_kind: str) -> dict[str, Any]:
    value: float | None = None
    if metric_kind == "daily_sum" or (metric_kind == "ratio" and item.kind == "session"):
        value = micros_to_cents(int(item.value or 0)) / 100
    elif item.value is not None:
        value = round(item.value, 1)
    return {
        "day_utc": item_day(item),
        "at": item.at,
        "kind": item.kind,
        "id": item.key,
        "member": item.member,
        "value": value,
        **({"detail": item.detail} if item.detail else {}),
    }


def _latest_per_key(items: list[SeriesItem]) -> dict[str, SeriesItem]:
    latest: dict[str, SeriesItem] = {}
    for item in sorted(items, key=lambda entry: item_epoch(entry) or 0):
        latest[item.key] = item
    return latest


def drilldown(
    series: MetricSeries,
    period: StatusPeriod,
    range_id: DrilldownRange,
    member: MemberKey | None = None,
) -> dict[str, Any]:
    """Per-day values, the total, the counted rows and the excluded rows for one metric.

    :param member: Only what counts for this member, as in the Summary's member table.
    """
    since, since_day = range_bounds(range_id, period)
    until = period.until_epoch + 1
    # A KPI tile counts its 7 full days; today's items are listed but wait until the day ends.
    counted_until = _day_start(period.today_utc) if range_id == "trend" else until
    in_range = [item for item in series.items if item_in_range(item, since, until)]
    if series.kind == "distinct":
        # A key counts once, for whoever made its latest move in the range.
        latest = _latest_per_key(in_range)
        if member is not None:
            in_range = [item for item in in_range if latest[item.key].member == member]
        counted = [item for item in in_range if item_in_range(item, since, counted_until)]
        credited = _latest_per_key(counted)
        total = aggregate(series.kind, counted)
    else:
        if member is not None:
            in_range = [item for item in in_range if item.member == member]
        counted = [item for item in in_range if item_in_range(item, since, counted_until)]
        total = aggregate(series.kind, counted)
        credited = {}
    first_day = since_day or min(
        (day for item in in_range if (day := item_day(item)) is not None),
        default=period.today_utc,
    )
    days = []
    day = date.fromisoformat(first_day)
    today = date.fromisoformat(period.today_utc)
    by_day: dict[str, list[SeriesItem]] = {}
    for item in in_range:
        key = item_day(item)
        if key is not None:
            by_day.setdefault(key, []).append(item)
    while day <= today:
        iso = day.isoformat()
        start = _day_start(iso)
        day_items = [
            item
            for item in by_day.get(iso, [])
            if item_in_range(item, start, min(start + DAY, until))
        ]
        days.append(
            {
                "day_utc": iso,
                "value": aggregate(series.kind, day_items).value,
                "items": len({item.key for item in day_items})
                if series.kind in ("distinct", "weekday_mean")
                else len(day_items),
            }
        )
        day += timedelta(days=1)
    averaged: list[str] = []
    if series.kind == "weekday_mean":
        # The tile's days: from the project's first day, without an unfinished today; days
        # with nobody active count as 0.
        total, averaged = weekday_mean_over(series, in_range, since, until)
    rows: list[dict[str, Any]] = []
    weekend: list[dict[str, Any]] = []
    if series.kind == "distinct":
        # One row per key per day: its latest move that day.
        seen: dict[tuple[str | None, str], SeriesItem] = {}
        for item in sorted(in_range, key=lambda entry: item_epoch(entry) or 0):
            seen[(item_day(item), item.key)] = item
        for (_, key), item in seen.items():
            rows.append({**_row(item, series.kind), "counted_in_total": credited.get(key) is item})
    elif series.kind == "weekday_mean":
        # One row per person per day; weekend days are listed as left out.
        per_day: dict[tuple[str | None, str], SeriesItem] = {}
        for item in sorted(in_range, key=lambda entry: item_epoch(entry) or 0):
            per_day[(item_day(item), item.key)] = item
        counted = set(averaged)
        for (day_utc, _), item in per_day.items():
            if day_utc is not None and date.fromisoformat(day_utc).weekday() >= 5:
                weekend.append({**_row(item, series.kind), "reason": "Weekend: not counted"})
            elif day_utc in counted:
                rows.append({**_row(item, series.kind), "counted_in_total": True})
            else:
                reason = (
                    "Today: counted once the day ends"
                    if day_utc == period.today_utc
                    else "Before the project started: not counted"
                )
                weekend.append({**_row(item, series.kind), "reason": reason})
    else:
        rows = [{**_row(item, series.kind), "counted_in_total": True} for item in in_range]
    if counted_until < until and series.kind != "weekday_mean":
        waiting = [row for row in rows if row["day_utc"] == period.today_utc]
        rows = [row for row in rows if row["day_utc"] != period.today_utc]
        weekend.extend(
            {
                **{key: value for key, value in row.items() if key != "counted_in_total"},
                "reason": "Today: counted once the day ends",
            }
            for row in waiting
        )
    rows.sort(key=lambda row: (row["day_utc"] or "", row["at"] or 0), reverse=True)
    excluded = [
        {**_row(entry.item, series.kind), "reason": entry.reason}
        for entry in series.excluded
        if (not entry.only_when_bounded or since is not None)
        and (entry.only_when_bounded or item_in_range(entry.item, since, until))
        and (member is None or entry.item.member == member)
    ]
    weekend.sort(key=lambda row: (row["day_utc"] or "", row["at"] or 0), reverse=True)
    excluded = [*weekend, *excluded]
    return {
        "since_day_utc": since_day,
        "today_utc": period.today_utc,
        "total": total.value,
        "sample_size": total.sample_size,
        # The days a weekday mean averaged over, so the drill-down can name them.
        "averaged_from_day_utc": averaged[0] if averaged else None,
        "averaged_to_day_utc": averaged[-1] if averaged else None,
        "days": days,
        "items": rows[:ITEMS_MAX],
        "excluded": excluded[:ITEMS_MAX],
        "truncated": len(rows) > ITEMS_MAX or len(excluded) > ITEMS_MAX,
    }
