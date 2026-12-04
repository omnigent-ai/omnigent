"""Otto's metrics: the events Otto records, the Needs-you clear tracker, and the aggregate report.

Events go to the server's usage-event log (:mod:`omnigent.server.usage_events`) under
``assistant.*`` names, with no project, the person Otto works for as ``user_id`` and only
enumerated properties, never text. Nothing leaves the server, and recording never fails the
request that caused it.

A Needs-you item counts as cleared when a complete read no longer lists it. Reads are compared
before snoozes are applied, so a snoozed item stays open. The report returns aggregates only.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.server.assistant_mailbox import DOORBELL_TEXT
from omnigent.server.assistant_settings import notifications_settings
from omnigent.server.needs_you import NeedsYouPage
from omnigent.server.project_status import status_period
from omnigent.server.usage_events import record_usage_event_sync, usage_event_store
from omnigent.stores.assistant_metrics_store import AssistantMetricsStore, OpenItem
from omnigent.stores.conversation_store import ASSISTANT_LABEL_KEY, ConversationStore
from omnigent.stores.usage_event_store import NEEDS_YOU_KINDS, UsageEvent

logger = logging.getLogger(__name__)

OPENED = "assistant.opened"
MESSAGE_SENT = "assistant.message.sent"
NEEDS_YOU_CLEARED = "assistant.needs_you.cleared"
NEEDS_YOU_SNOOZED = "assistant.needs_you.snoozed"
FLAG_RAISED = "assistant.flag.raised"
FLAG_RESOLVED = "assistant.flag.resolved"
FLAG_DISMISSED = "assistant.flag.dismissed"
NOTIFICATIONS_QUIETER = "assistant.notifications.quieter"
NOTIFICATIONS_LOUDER = "assistant.notifications.louder"
TOLD_UNASKED = "assistant.told.unasked"
FLAG_OUTCOME_EVENTS = {"resolved": FLAG_RESOLVED, "dismissed": FLAG_DISMISSED}

#: Hex characters an item id is hashed to, so events can join on it. Not for secrecy.
ITEM_KEY_CHARS = 32
#: A list unchanged since the last read is compared with the database again after this long.
RECHECK_SECONDS = 600
#: Below this many people, an aggregate describes individuals; the report says so.
SMALL_COHORT_PEOPLE = 5
#: The design's proposed daily background budget for each person's Otto, in USD.
DAILY_BUDGET_USD = 2.0
WEEK_SECONDS = 7 * 86_400
#: Unasked messages a day the "Normal" setting allows.
NORMAL_DAILY_UNASKED_CAP = 3
#: Recent chat messages a ``tell_person`` call looks back through for what started its turn.
_TURN_SCAN = 50
_WINDOW_DAYS = {"7d": 7, "30d": 30}
_LABEL_BATCH = 500
#: How loud each desktop-alert mode is; a lower rank is quieter.
_DESKTOP_RANK = {"off": 0, "needs_you": 1, "all": 2}

MetricsWindow = Literal["7d", "30d"]


def item_key(item_id: str) -> str:
    """A Needs-you item id hashed to a fixed width, the ``subject_id`` its events carry."""
    return hashlib.sha256(item_id.encode("utf-8")).hexdigest()[:ITEM_KEY_CHARS]


def item_kind(item_id: str) -> str | None:
    """The kind an item id names: ids start with it, e.g. ``"decision:…"``."""
    kind = item_id.split(":", 1)[0]
    return kind if kind in NEEDS_YOU_KINDS else None


def record_assistant_event(
    app: Any,
    name: str,
    owner: str,
    *,
    session_id: str | None = None,
    surface: str | None = None,
    subject_id: str | None = None,
    props: Mapping[str, Any] | None = None,
) -> None:
    """Record one of Otto's events for *owner*; any failure is logged and swallowed."""
    record_usage_event_sync(
        app,
        name,
        user_id=owner,
        session_id=session_id,
        surface=surface,
        subject_id=subject_id,
        props=dict(props) if props is not None else None,
    )


async def record_assistant_event_async(app: Any, name: str, owner: str, **fields: Any) -> None:
    """:func:`record_assistant_event` off the event loop; never raises."""
    if usage_event_store(app) is None:
        return
    await asyncio.to_thread(record_assistant_event, app, name, owner, **fields)


def _working_hours(quiet_hours: Mapping[str, Any]) -> int:
    """Hours a day outside quiet hours, when Otto may notify. All 24 when quiet hours are off."""
    if not quiet_hours.get("enabled"):
        return 24
    return (int(quiet_hours.get("end_hour", 0)) - int(quiet_hours.get("start_hour", 0))) % 24


def notification_change(
    before: Mapping[str, Any], after: Mapping[str, Any]
) -> tuple[str, dict[str, Any]] | None:
    """The event a notification-settings change records, with its enumerated properties.

    Quieter when any channel is turned down or off, or quiet hours grow; louder when channels
    only turn up. A change to neither, such as the time zone alone, records nothing.
    """
    changed: list[str] = []
    quieter = louder = False
    for name in ("toasts", "sound"):
        if bool(before[name]) != bool(after[name]):
            changed.append(name)
            quieter = quieter or not after[name]
            louder = louder or bool(after[name])
    before_desktop = _DESKTOP_RANK.get(str(before["desktop"]), 1)
    after_desktop = _DESKTOP_RANK.get(str(after["desktop"]), 1)
    if before_desktop != after_desktop:
        changed.append("desktop")
        quieter = quieter or after_desktop < before_desktop
        louder = louder or after_desktop > before_desktop
    before_hours = _working_hours(before["quiet_hours"])
    after_hours = _working_hours(after["quiet_hours"])
    if before_hours != after_hours:
        changed.append("quiet_hours")
        quieter = quieter or after_hours < before_hours
        louder = louder or after_hours > before_hours
    if not changed:
        return None
    props = {
        "changed": changed,
        "toasts": "on" if after["toasts"] else "off",
        "sound": "on" if after["sound"] else "off",
        "desktop": str(after["desktop"]),
        "quiet_hours": "on" if after["quiet_hours"].get("enabled") else "off",
    }
    return (NOTIFICATIONS_QUIETER if quieter else NOTIFICATIONS_LOUDER), props


@dataclass(frozen=True)
class _LastRead:
    """What this process last saw of a person's list.

    :param checked_at: When the list was last compared with the database.
    :param read_at: When the list was last read at all.
    """

    keys: frozenset[str]
    checked_at: int
    read_at: int


class AssistantMetrics:
    """Otto's metrics on one server: the open-item store, and per-process read state.

    :param store: Holds each person's open Needs-you items.
    :param app: The app whose usage-event log events go to.
    """

    def __init__(self, store: AssistantMetricsStore, app: Any) -> None:
        self.store = store
        self.app = app
        self._last_read: WorkspaceScopedCache[str, _LastRead] = WorkspaceScopedCache()
        self._opened: WorkspaceScopedCache[str, str] = WorkspaceScopedCache()

    def observe_needs_you(self, owner: str, page: NeedsYouPage, now: int) -> None:
        """Note a read of *owner*'s list before snoozes, and record what left. Never raises."""
        try:
            self._observe(owner, page, now)
        except Exception:
            logger.warning("Couldn't update Otto's Needs-you metrics", exc_info=True)

    def _observe(self, owner: str, page: NeedsYouPage, now: int) -> None:
        if usage_event_store(self.app) is None or not page.is_complete or page.has_more:
            # A capped or partial read can't tell what left the list.
            return
        listed = {item_key(item.id): item for item in page.items}
        keys = frozenset(listed)
        previous = self._last_read.get(owner)
        read_gap = None if previous is None else max(0, now - previous.read_at)
        if (
            previous is not None
            and previous.keys == keys
            and now - previous.checked_at < RECHECK_SECONDS
        ):
            self._last_read[owner] = _LastRead(keys, previous.checked_at, now)
            return
        stored = self.store.open_items(owner)
        self.store.add_open(
            owner,
            [
                OpenItem(key, item.kind, item.waiting_since, now)
                for key, item in listed.items()
                if key not in stored
            ],
        )
        for key, item in stored.items():
            if key in listed or not self.store.remove_open(owner, key):
                continue
            props: dict[str, Any] = {
                "kind": item.kind,
                "wait_seconds": max(0, now - item.waiting_since),
                "listed_seconds": max(0, now - item.listed_at),
            }
            if read_gap is not None:
                props["read_gap_seconds"] = read_gap
            record_assistant_event(self.app, NEEDS_YOU_CLEARED, owner, subject_id=key, props=props)
        self._last_read[owner] = _LastRead(keys, now, now)

    def opened(self, owner: str, surface: str | None, day_utc: str) -> None:
        """Record that *owner* opened Otto's page, once per UTC day on this server process."""
        if self._opened.get(owner) == day_utc:
            return
        self._opened[owner] = day_utc
        record_assistant_event(self.app, OPENED, owner, surface=surface)


def _message_text(data: Any) -> str:
    return "".join(
        str(block.get("text") or "")
        for block in getattr(data, "content", None) or []
        if isinstance(block, dict)
    )


def turn_started_unasked(conversations: ConversationStore, session_id: str) -> bool:
    """Whether Otto's current turn in *session_id* was started by the doorbell, not the person.

    The latest user message decides. The doorbell's line, hidden or echoed as plain text, means
    Otto is speaking unasked; other hidden context, such as loaded skill text, is passed over.
    """
    page = conversations.list_items(session_id, limit=_TURN_SCAN, order="desc", type="message")
    for item in page.data:
        data = item.data
        if getattr(data, "role", None) != "user":
            continue
        if _message_text(data).strip() == DOORBELL_TEXT:
            return True
        if not getattr(data, "is_meta", False):
            return False
    return False


def record_told(app: Any, conversations: ConversationStore, owner: str, session_id: str) -> None:
    """Record a ``tell_person`` message Otto sent unasked. Never raises."""
    if usage_event_store(app) is None:
        return
    try:
        unasked = turn_started_unasked(conversations, session_id)
    except Exception:
        logger.warning("Couldn't tell whether Otto's message was asked for", exc_info=True)
        return
    if unasked:
        record_assistant_event(app, TOLD_UNASKED, owner, session_id=session_id, surface="agent")


def assistant_metrics(app: Any) -> AssistantMetrics | None:
    """The app's Otto metrics, or ``None`` when usage events aren't recorded."""
    if usage_event_store(app) is None:
        return None
    return getattr(getattr(app, "state", None), "assistant_metrics", None)


# The report.


def _percentile(values: Sequence[int | float], fraction: float) -> float | None:
    """The nearest-rank percentile of *values*, or ``None`` when there are none."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(fraction * len(ordered)) - 1)]


def _spread(values: Sequence[int | float]) -> dict[str, Any]:
    return {"count": len(values), "p50": _percentile(values, 0.5), "p90": _percentile(values, 0.9)}


def _settings_document(stored: str | None) -> dict[str, Any]:
    try:
        document = json.loads(stored) if stored else {}
    except ValueError:
        return {}
    return document if isinstance(document, dict) else {}


def _first_task(
    profiles: Iterable[Any], events: Sequence[UsageEvent], since: int, until: int
) -> tuple[dict[str, Any], int]:
    first_message: dict[str, int] = {}
    for event in events:
        if event.name == MESSAGE_SENT and event.user_id is not None:
            first_message.setdefault(event.user_id, event.created_at)
    cohort = [profile for profile in profiles if since <= profile.created_at <= until]
    waits = [
        first_message[profile.owner_user_id] - profile.created_at
        for profile in cohort
        if profile.owner_user_id in first_message
    ]
    section = {
        "people_started": len(cohort),
        "people_with_task": len(waits),
        "seconds_to_first_task": _spread(waits),
    }
    return section, len(cohort)


#: What a person does that counts them as using Otto.
ACTIVE_EVENTS = frozenset({OPENED, MESSAGE_SENT, NEEDS_YOU_SNOOZED})


def _active(events: Sequence[UsageEvent], since: int) -> dict[str, Any]:
    recent = [
        event
        for event in events
        if event.name in ACTIVE_EVENTS and event.created_at >= since and event.user_id
    ]
    return {
        "people": len({event.user_id for event in recent}),
        "chatting_people": len({event.user_id for event in recent if event.name == MESSAGE_SENT}),
    }


def _needs_you(
    events: Sequence[UsageEvent], backlog: Sequence[tuple[str, str, int]], now: int
) -> tuple[dict[str, Any], int]:
    waits: dict[str, list[int]] = defaultdict(list)
    listed: dict[str, list[int]] = defaultdict(list)
    people = {owner for owner, _, _ in backlog}
    for event in events:
        if event.name != NEEDS_YOU_CLEARED:
            continue
        if event.user_id:
            people.add(event.user_id)
        kind = str(event.props.get("kind", "unknown"))
        if isinstance(event.props.get("wait_seconds"), int):
            waits[kind].append(event.props["wait_seconds"])
        if isinstance(event.props.get("listed_seconds"), int):
            listed[kind].append(event.props["listed_seconds"])
    cleared = {
        kind: {"wait_seconds": _spread(waits[kind]), "listed_seconds": _spread(listed[kind])}
        for kind in sorted(set(waits) | set(listed))
    }
    open_items: dict[str, dict[str, int]] = {}
    for _, kind, waiting_since in backlog:
        entry = open_items.setdefault(kind, {"items": 0, "waiting_over_a_day": 0})
        entry["items"] += 1
        entry["waiting_over_a_day"] += int(now - waiting_since >= 86_400)
    return {"cleared": cleared, "open": dict(sorted(open_items.items()))}, len(people)


def _flags(events: Sequence[UsageEvent], since: int) -> tuple[dict[str, int], int]:
    raised = {
        (event.user_id, event.subject_id)
        for event in events
        if event.name == FLAG_RAISED and event.created_at >= since and event.subject_id
    }
    outcomes: dict[str, set[tuple[str | None, str | None]]] = defaultdict(set)
    for event in events:
        if event.name in (FLAG_RESOLVED, FLAG_DISMISSED, NEEDS_YOU_SNOOZED):
            outcomes[event.name].add((event.user_id, event.subject_id))
    section = {
        "raised": len(raised),
        "dismissed": len(raised & outcomes[FLAG_DISMISSED]),
        "resolved": len(raised & outcomes[FLAG_RESOLVED]),
        "snoozed_at_least_once": len(raised & outcomes[NEEDS_YOU_SNOOZED]),
    }
    return section, len({owner for owner, _ in raised})


def _notifications(
    events: Sequence[UsageEvent], since: int, profiles: Sequence[Any]
) -> dict[str, Any]:
    window = [event for event in events if event.created_at >= since]
    quieter = [event for event in window if event.name == NOTIFICATIONS_QUIETER]
    turned_down: Counter[str] = Counter()
    for event in quieter:
        turned_down.update(event.props.get("changed") or ())
    current = [
        notifications_settings(_settings_document(profile.settings))
        for profile in profiles
        if profile.enabled
    ]
    return {
        "people_turned_down": len({event.user_id for event in quieter if event.user_id}),
        "quieter_changes": len(quieter),
        "louder_changes": sum(event.name == NOTIFICATIONS_LOUDER for event in window),
        "quieter_by_asking_otto": sum(event.surface == "agent" for event in quieter),
        "quieter_by_setting": dict(sorted(turned_down.items())),
        "now": {
            "toasts_off": sum(not settings["toasts"] for settings in current),
            "sound_on": sum(bool(settings["sound"]) for settings in current),
            "desktop_off": sum(settings["desktop"] == "off" for settings in current),
            "quiet_hours_off": sum(
                not settings["quiet_hours"].get("enabled") for settings in current
            ),
        },
    }


def _cost(
    store: AssistantMetricsStore,
    conversations: ConversationStore,
    since_day: str,
    until_day: str,
) -> tuple[dict[str, Any], int]:
    rows = store.session_day_costs(since_day, until_day)
    session_ids = sorted({session_id for session_id, _, _ in rows})
    owners: dict[str, str] = {}
    for start in range(0, len(session_ids), _LABEL_BATCH):
        labels = conversations.get_labels_bulk(
            session_ids[start : start + _LABEL_BATCH], (ASSISTANT_LABEL_KEY,)
        )
        owners.update(
            {
                session_id: values[ASSISTANT_LABEL_KEY]
                for session_id, values in labels.items()
                if values.get(ASSISTANT_LABEL_KEY)
            }
        )
    person_days: dict[tuple[str, str], float] = defaultdict(float)
    for session_id, day, cost in rows:
        if session_id in owners:
            person_days[(owners[session_id], day)] += cost
    spend = list(person_days.values())
    people = len({owner for owner, _ in person_days})
    total = sum(spend)
    p90 = _percentile(spend, 0.9)
    section = {
        "people_with_spend": people,
        "person_days": len(spend),
        "total_usd": round(total, 4),
        "usd_per_person": round(total / people, 4) if people else None,
        "usd_per_person_day": {
            "mean": round(total / len(spend), 4) if spend else None,
            "p90": round(p90, 4) if p90 is not None else None,
        },
        "daily_budget_usd": DAILY_BUDGET_USD,
        "person_days_over_budget": sum(amount > DAILY_BUDGET_USD for amount in spend),
    }
    return section, people


def _unasked(
    events: Sequence[UsageEvent], since: int, window_days: int, people: int
) -> dict[str, Any]:
    per_person_day: Counter[tuple[str | None, str]] = Counter(
        (event.user_id, datetime.fromtimestamp(event.created_at, tz=UTC).date().isoformat())
        for event in events
        if event.name == TOLD_UNASKED and event.created_at >= since
    )
    counts = list(per_person_day.values())
    person_days = people * window_days
    return {
        "messages": sum(counts),
        "per_person_day": round(sum(counts) / person_days, 2) if person_days else None,
        "person_days_with_any": len(counts),
        "per_person_day_when_any": _spread(counts),
        "normal_daily_cap": NORMAL_DAILY_UNASKED_CAP,
        "person_days_over_normal_cap": sum(count > NORMAL_DAILY_UNASKED_CAP for count in counts),
    }


def _cohort(section: dict[str, Any], people: int, show_small_cohort: bool) -> dict[str, Any]:
    """*section* with how many people it describes, its figures withheld below the threshold.

    With few people, an aggregate describes individuals, so it's returned only when asked for.
    """
    if people < SMALL_COHORT_PEOPLE and not show_small_cohort:
        return {"people_described": people, "withheld": True}
    return {"people_described": people, "withheld": False, **section}


def metrics_report(
    metrics: AssistantMetrics,
    conversations: ConversationStore,
    window: MetricsWindow,
    now: int,
    *,
    show_small_cohort: bool = False,
) -> dict[str, Any]:
    """Otto's metrics over *window*: aggregates across people, never a row per person.

    Each section says how many people it describes. Below :data:`SMALL_COHORT_PEOPLE` its
    figures are withheld unless *show_small_cohort* asks for them. "Weekly active" always
    covers the trailing 7 days. Days are UTC days, while the unasked cap is per local day.
    """
    usage = usage_event_store(metrics.app)
    period = status_period(window, now)
    since = period.since_epoch if period.since_epoch is not None else 0
    profiles = metrics.store.profiles()
    events: list[UsageEvent] = (
        []
        if usage is None
        else usage.projectless_events(
            since_epoch=min(since, now - WEEK_SECONDS),
            names=(
                OPENED,
                MESSAGE_SENT,
                NEEDS_YOU_CLEARED,
                NEEDS_YOU_SNOOZED,
                FLAG_RAISED,
                FLAG_RESOLVED,
                FLAG_DISMISSED,
                NOTIFICATIONS_QUIETER,
                NOTIFICATIONS_LOUDER,
                TOLD_UNASKED,
            ),
        )
    )
    in_window = [event for event in events if event.created_at >= since]
    people_with_otto = sum(profile.enabled for profile in profiles)
    sections: dict[str, tuple[dict[str, Any], int]] = {
        "first_task": _first_task(profiles, events, since, now),
        "weekly_active": (_active(events, now - WEEK_SECONDS), people_with_otto),
        "needs_you": _needs_you(in_window, metrics.store.open_counts(), now),
        "flags": _flags(events, since),
        "notifications": (_notifications(events, since, profiles), people_with_otto),
        "unasked_messages": (
            _unasked(events, since, _WINDOW_DAYS[window], people_with_otto),
            people_with_otto,
        ),
        "cost": _cost(metrics.store, conversations, period.since_day_utc or "", period.today_utc),
    }
    return {
        "object": "assistant.metrics",
        "window": window,
        "since_day_utc": period.since_day_utc,
        "today_utc": period.today_utc,
        "measured": usage is not None,
        "people_with_otto": people_with_otto,
        "small_cohort": people_with_otto < SMALL_COHORT_PEOPLE,
        "small_cohort_people": SMALL_COHORT_PEOPLE,
        "showing_small_cohorts": show_small_cohort,
        **{
            name: _cohort(section, people, show_small_cohort)
            for name, (section, people) in sections.items()
        },
    }
