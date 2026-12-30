"""Lossy project usage records and bounded, aggregate telemetry.

Only enumerated events and properties are retained. Counts describe the records
that survived collection and retention; they are not an audit log.
"""

from __future__ import annotations

import contextvars
import hashlib
import logging
import queue
import re
import threading
import time
from collections import Counter
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field

from omnigent.db import utils as db_utils
from omnigent.debug_logging import debug_event
from omnigent.factory.beta.kinds import EVENT_STREAMS
from omnigent.factory.beta.store import DAY_RANGE_MAX, PAGE_MAX, BetaStoreError, day_of
from omnigent.factory.runtime import factory_background_context

if TYPE_CHECKING:
    from omnigent.factory.beta.store import SqlAlchemyBetaFactoryStore
    from omnigent.factory.runtime import FactoryRuntime, SessionTurnEnd

_logger = logging.getLogger(__name__)

EVENT_PROPERTIES: dict[str, frozenset[str]] = {
    "session.started": frozenset(),
    "ticket.filed": frozenset(),
    "ticket.updated": frozenset({"changes", "outcome"}),
    "ticket.commented": frozenset({"audience"}),
    "ticket.asked": frozenset({"reason"}),
    "ticket.approved": frozenset({"action", "kind"}),
    "role.created": frozenset(),
    "role.updated": frozenset({"fields"}),
    "role.deleted": frozenset(),
    "turn.ended": frozenset({"status"}),
    "pr.merged": frozenset({"pr_key", "merged_at"}),
}
ROLE_FIELDS = frozenset({"name", "instructions", "agent_id", "model", "effort", "scope"})
TICKET_CHANGES = frozenset({"stage", "labels", "title", "description", "related", "priority"})
PROPERTY_VALUES = {
    "audience": frozenset({"human", "agents"}),
    "reason": frozenset({"question", "product-ok", "risk-ok", "owner-ok", "approved"}),
    "action": frozenset({"approve", "withdraw"}),
    "kind": frozenset({"builtin", "custom"}),
    "outcome": frozenset({"done", "cancelled", "reopened"}),
}
#: Who caused an event, in the debug mirror only.
AUTHOR_KINDS = frozenset({"person", "lead", "role", "agent"})
TURN_STATUSES = frozenset({"completed", "failed", "cancelled", "interrupted"})
USAGE_DAYS_MAX = min(DAY_RANGE_MAX, EVENT_STREAMS["usage"].ttl_days)
#: Bound both database work and memory, even on projects with many surviving records.
TELEMETRY_MAX_PAGES = 20
#: Pending usage events per runtime; further submissions are dropped.
USAGE_QUEUE_MAX = 1_000

#: Events this server process couldn't queue since startup: busy lock or full queue.
#: Other collection and storage losses are excluded.
DROPPED: Counter[str] = Counter()
_drop_lock = threading.Lock()


def count_dropped(reason: str) -> None:
    """Count a usage event lost to a busy runtime lock or a full delivery queue."""
    with _drop_lock:
        DROPPED[reason] += 1


class UsageDelivery:
    """Deliver optional usage on one worker with a bounded, lossy queue."""

    def __init__(self) -> None:
        self._queue: queue.Queue[tuple[contextvars.Context, Callable[[], None]]] = queue.Queue(
            maxsize=USAGE_QUEUE_MAX
        )
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._drain, name="factory-usage", daemon=True)
        self._thread.start()

    def submit(self, call: Callable[[], None]) -> None:
        """Capture the caller's workspace and authority without sharing SQL sessions."""
        context = factory_background_context()
        context.run(db_utils._shared_read_sessions.set, None)
        try:
            self._queue.put_nowait((context, call))
        except queue.Full:
            count_dropped("full_queue")

    def flush(self, timeout: float = 5.0) -> bool:
        """Wait up to *timeout* seconds for queued events to finish."""
        with self._queue.all_tasks_done:
            return self._queue.all_tasks_done.wait_for(
                lambda: not self._queue.unfinished_tasks, timeout
            )

    def close(self) -> None:
        """Stop delivery and discard events that have not started."""
        self._stop.set()
        self._thread.join(timeout=5)
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break
            self._queue.task_done()

    def _drain(self) -> None:
        while not self._stop.is_set():
            try:
                context, call = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                context.run(call)
            except Exception:
                _logger.warning("Couldn't deliver Factory usage", exc_info=True)
            finally:
                self._queue.task_done()


class TelemetryOptions(BaseModel):
    """The UTC day window, including today, for approximate project usage counts."""

    model_config = ConfigDict(extra="forbid", strict=True)
    days: int = Field(default=7, ge=1, le=USAGE_DAYS_MAX)


def clean_properties(name: str, props: dict[str, Any] | None) -> dict[str, Any]:
    """Keep enumerated property values and discard arbitrary text."""
    result: dict[str, Any] = {}
    for key, value in (props or {}).items():
        if key not in EVENT_PROPERTIES[name]:
            continue
        if key in {"fields", "changes"} and isinstance(value, (list, tuple)):
            allowed = ROLE_FIELDS if key == "fields" else TICKET_CHANGES
            fields = sorted({item for item in value if isinstance(item, str) and item in allowed})
            result[key] = fields
        elif (
            (isinstance(value, str) and value in PROPERTY_VALUES.get(key, ()))
            or (key == "status" and isinstance(value, str) and value in TURN_STATUSES)
            or (
                key == "pr_key" and isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value)
            )
            or (key == "merged_at" and type(value) is int and value >= 0)
        ):
            result[key] = value
    return result


def record(
    runtime: FactoryRuntime,
    name: str,
    *,
    project_id: str,
    user_id: str | None = None,
    session_id: str | None = None,
    subject_id: str | None = None,
    props: dict[str, Any] | None = None,
    author: str | None = None,
    event_id: str | None = None,
    created_at: int | None = None,
) -> None:
    """Record an allowlisted event; no recording failure reaches the caller."""
    try:
        if name not in EVENT_PROPERTIES or not runtime.may_be_enabled():
            return
        if not runtime.beta_ready() or not runtime.beta_open(project_id):
            return
        payload = {
            "v": 1,
            "name": name,
            "user_id": user_id,
            "session_id": session_id,
            "subject_id": subject_id,
            "props": clean_properties(name, props),
        }
        stored = runtime.beta.append_events(
            project_id,
            "usage",
            [payload],
            event_ids=[event_id] if event_id is not None else None,
            created_at=created_at,
        )
        if not stored:
            return
        _logger.info(
            "Factory usage",
            extra=debug_event(
                "factory_usage",
                project_id=project_id,
                event=name,
                subject_id=subject_id,
                **({"author": author} if author in AUTHOR_KINDS else {}),
                **payload["props"],
            ),
        )
    except Exception:
        _logger.warning("Couldn't record Factory usage event %s", name, exc_info=True)


def record_turn_end(runtime: FactoryRuntime, event: SessionTurnEnd) -> None:
    """Record a captured turn boundary once, including across callback retries."""
    if not contextvars.Context().run(runtime.background_enabled):
        return
    conversation = event.conversation
    boundary = conversation.next_position
    store = runtime.conversation_store
    if conversation.project_id is None or boundary is None or store is None:
        return
    if (
        not runtime.may_be_enabled()
        or not runtime.beta_ready()
        or not runtime.beta_open(conversation.project_id)
    ):
        return
    # The last item fixes the bucket even if a retry arrives after midnight or after
    # another turn. Only one item before the captured boundary is read.
    items = store.list_items(conversation.id, limit=1, order="desc", before_position=boundary)
    created_at = items.data[0].created_at if items.data else conversation.created_at
    digest = hashlib.sha256(f"{conversation.id}:{boundary}".encode()).hexdigest()[:20]
    event_id = f"{created_at * 1000:012x}{digest}"
    runtime.record_usage(
        "turn.ended",
        project_id=conversation.project_id,
        user_id=event.owner_id,
        session_id=conversation.id,
        props={"status": event.status},
        event_id=event_id,
        created_at=created_at,
    )


def record_pr_merged(
    runtime: FactoryRuntime, *, project_id: str, ticket_id: str, url: str, merged_at: int
) -> None:
    """Record a ticket's merged PR once per project, keyed by the PR and its merge time."""
    from omnigent.factory.beta.pr_metrics import pr_key

    try:
        key = pr_key(url)
    except (BetaStoreError, UnicodeError):
        return
    digest = hashlib.sha256(f"pr.merged:{key}".encode()).hexdigest()[:20]
    runtime.record_usage(
        "pr.merged",
        project_id=project_id,
        subject_id=ticket_id,
        props={"pr_key": key, "merged_at": merged_at},
        event_id=f"{merged_at * 1000:012x}{digest}",
        created_at=merged_at,
    )


def telemetry(
    store: SqlAlchemyBetaFactoryStore, project_id: str, days: int = 7, *, now: float | None = None
) -> dict[str, Any]:
    """Count surviving records; ``dropped`` counts events this process couldn't queue.

    It counts busy locks and full queues since startup, excluding refused, throttled,
    expired or duplicate writes, storage errors and shutdown losses.
    """
    if type(days) is not int or not 1 <= days <= USAGE_DAYS_MAX:
        raise BetaStoreError(f"days must be between 1 and {USAGE_DAYS_MAX}")
    today = day_of(time.time() if now is None else now)
    first = today - days + 1
    counts: Counter[str] = Counter()
    daily: dict[int, Counter[str]] = {day: Counter() for day in range(first, today + 1)}
    daily_changes: dict[int, Counter[str]] = {day: Counter() for day in daily}
    after, unreadable = None, 0
    for _ in range(TELEMETRY_MAX_PAGES):
        page = store.read_events(
            project_id, "usage", first_day=first, last_day=today, after=after, limit=PAGE_MAX
        )
        unreadable += page.unreadable
        for event in page.items:
            name = event.payload.get("name")
            if (
                event.payload.get("v") != 1
                or not isinstance(name, str)
                or name not in EVENT_PROPERTIES
            ):
                unreadable += 1
                continue
            counts[name] += 1
            daily[event.day][name] += 1
            props = event.payload.get("props")
            if name == "ticket.updated" and isinstance(props, dict):
                daily_changes[event.day].update(clean_properties(name, props).get("changes", []))
        after = page.next_cursor
        if after is None:
            break
    reasons = ["lossy_collection"]
    if unreadable:
        reasons.append("unreadable_events")
    if after is not None:
        reasons.append("scan_limit")
    with _drop_lock:
        dropped = sum(DROPPED.values())
    return {
        "object": "project.telemetry",
        "project_id": project_id,
        "first_day": first,
        "last_day": today,
        "counts": dict(sorted(counts.items())),
        "by_day": [
            {
                "day": day,
                "counts": dict(sorted(values.items())),
                "ticket_changes": dict(sorted(daily_changes[day].items())),
            }
            for day, values in daily.items()
        ],
        "approximate": True,
        "dropped": {"count": dropped, "scope": "server", "since": "startup", "approximate": True},
        "reasons": reasons,
    }
