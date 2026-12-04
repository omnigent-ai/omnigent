"""Store for project usage events: enumerated names and IDs, kept in the server's database."""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import delete, func, select

from omnigent.db.db_models import SqlUsageEvent, current_workspace_id
from omnigent.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    now_epoch,
    run_write_transaction,
)
from omnigent.telemetry.surface import CLIENT_SURFACES
from omnigent.util.uuid import uuid_to_bytes

#: Each event's allowed property keys; anything else is dropped.
EVENT_PROPERTIES: dict[str, frozenset[str]] = {
    "message.sent": frozenset(),
    "session.started": frozenset(),
    "ticket.filed": frozenset(),
    "role.created": frozenset(),
    "role.updated": frozenset({"fields"}),
    "role.deleted": frozenset(),
    "board.read": frozenset({"action"}),
    # One priced turn's cost in micro-dollars, so spend can be split by when it happened.
    "cost.recorded": frozenset({"micros"}),
    # Otto's events carry no project; user_id is the person Otto works for.
    "assistant.opened": frozenset(),
    "assistant.message.sent": frozenset(),
    "assistant.needs_you.cleared": frozenset(
        {"kind", "wait_seconds", "listed_seconds", "read_gap_seconds"}
    ),
    "assistant.needs_you.snoozed": frozenset({"kind", "choice"}),
    "assistant.flag.raised": frozenset(),
    "assistant.flag.resolved": frozenset(),
    "assistant.flag.dismissed": frozenset(),
    "assistant.told.unasked": frozenset(),
    "assistant.notifications.quieter": frozenset(
        {"changed", "toasts", "sound", "desktop", "quiet_hours"}
    ),
    "assistant.notifications.louder": frozenset(
        {"changed", "toasts", "sound", "desktop", "quiet_hours"}
    ),
}
#: Role fields an edit may name; their values are never stored.
ROLE_FIELDS = frozenset({"name", "instructions", "agent_id", "model", "effort", "scope"})
#: What another project's Lead read of a board.
BOARD_READ_ACTIONS = frozenset({"list", "get", "comments", "stages"})
SURFACES = CLIENT_SURFACES | {"agent", "unknown"}
#: The enumerated values Otto's event properties may take; anything else is dropped.
NEEDS_YOU_KINDS = frozenset(
    {"decision", "approval", "blocked", "reminder", "flagged", "unreachable"}
)
SNOOZE_CHOICES = frozenset({"hour", "tomorrow", "next_week"})
NOTIFICATION_FIELDS = frozenset({"toasts", "sound", "desktop", "quiet_hours"})
DESKTOP_MODES = frozenset({"needs_you", "all", "off"})
_SWITCH_VALUES = frozenset({"on", "off"})
_SECONDS_PROPERTIES = frozenset({"wait_seconds", "listed_seconds", "read_gap_seconds"})
_ENUMERATED_PROPERTIES: dict[str, frozenset[str]] = {
    "kind": NEEDS_YOU_KINDS,
    "choice": SNOOZE_CHOICES,
    "desktop": DESKTOP_MODES,
    "toasts": _SWITCH_VALUES,
    "sound": _SWITCH_VALUES,
    "quiet_hours": _SWITCH_VALUES,
}


@dataclass(frozen=True)
class UsageEvent:
    name: str
    project_id: str | None
    user_id: str | None
    session_id: str | None
    surface: str | None
    subject_id: str | None
    props: dict[str, Any]
    created_at: int


def _to_event(row: SqlUsageEvent) -> UsageEvent:
    return UsageEvent(
        row.name,
        row.project_id,
        row.user_id,
        row.session_id,
        row.surface,
        row.subject_id,
        row.props or {},
        row.created_at,
    )


def _hex(value: str | None) -> str | None:
    return None if value is None else uuid_to_bytes(value).hex()


def clean_properties(name: str, props: dict[str, Any] | None) -> dict[str, Any] | None:
    """Keep only an event's allowed, enumerated properties."""
    allowed = EVENT_PROPERTIES[name]
    cleaned: dict[str, Any] = {}
    for key, value in (props or {}).items():
        if key not in allowed:
            continue
        if key == "fields":
            fields = sorted({field for field in value if field in ROLE_FIELDS})
            if fields:
                cleaned[key] = fields
        elif key == "action" and value in BOARD_READ_ACTIONS:
            cleaned[key] = value
        elif (key == "micros" and isinstance(value, int) and not isinstance(value, bool)) or (
            key in _SECONDS_PROPERTIES and isinstance(value, int) and not isinstance(value, bool)
        ):
            if value >= 0:
                cleaned[key] = value
        elif key in _ENUMERATED_PROPERTIES and isinstance(value, str):
            if value in _ENUMERATED_PROPERTIES[key]:
                cleaned[key] = value
        elif key == "changed" and isinstance(value, (list, tuple, set, frozenset)):
            changed = sorted({field for field in value if field in NOTIFICATION_FIELDS})
            if changed:
                cleaned[key] = changed
    return cleaned or None


# Session IDs per query when reading chosen sessions' events, well under every
# backend's bound-parameter limit.
_SESSION_BATCH = 500


class UsageEventStore:
    """Appends, reads and prunes usage events."""

    def __init__(self, storage_location: str) -> None:
        engine = get_or_create_engine(storage_location)
        self._session = make_named_managed_session_maker(
            engine, query_name_prefix="omnigent.usage_event_store"
        )

    def record(
        self,
        name: str,
        *,
        project_id: str | None = None,
        user_id: str | None = None,
        session_id: str | None = None,
        surface: str | None = None,
        subject_id: str | None = None,
        props: dict[str, Any] | None = None,
        created_at: int | None = None,
    ) -> None:
        """Append one event.

        :raises ValueError: for an unknown event name or surface.
        """
        if name not in EVENT_PROPERTIES:
            raise ValueError(f"unknown usage event {name!r}")
        if surface is not None and surface not in SURFACES:
            raise ValueError(f"unknown usage surface {surface!r}")
        row = SqlUsageEvent(
            workspace_id=current_workspace_id(),
            id=uuid.uuid4().hex,
            name=name,
            project_id=_hex(project_id),
            user_id=user_id,
            session_id=_hex(session_id),
            surface=surface,
            subject_id=None if subject_id is None else subject_id[:64],
            props=clean_properties(name, props),
            created_at=now_epoch() if created_at is None else created_at,
        )

        def write(session: Any) -> None:
            session.add(row)

        run_write_transaction(self._session, "record_usage_event", write)

    def events(
        self,
        project_id: str,
        *,
        since_epoch: int | None,
        names: Iterable[str],
    ) -> list[UsageEvent]:
        """A project's events of the given names since *since_epoch*, oldest first."""
        with self._session("list_project_usage_events") as session:
            stmt = select(SqlUsageEvent).where(
                SqlUsageEvent.workspace_id == current_workspace_id(),
                SqlUsageEvent.project_id == _hex(project_id),
                SqlUsageEvent.name.in_(tuple(names)),
            )
            if since_epoch is not None:
                stmt = stmt.where(SqlUsageEvent.created_at >= since_epoch)
            return [
                _to_event(row) for row in session.scalars(stmt.order_by(SqlUsageEvent.created_at))
            ]

    def projectless_events(
        self, *, since_epoch: int | None, names: Iterable[str]
    ) -> list[UsageEvent]:
        """The workspace's events of the given names that belong to no project, oldest first."""
        with self._session("list_projectless_usage_events") as session:
            stmt = select(SqlUsageEvent).where(
                SqlUsageEvent.workspace_id == current_workspace_id(),
                SqlUsageEvent.project_id.is_(None),
                SqlUsageEvent.name.in_(tuple(names)),
            )
            if since_epoch is not None:
                stmt = stmt.where(SqlUsageEvent.created_at >= since_epoch)
            return [
                _to_event(row) for row in session.scalars(stmt.order_by(SqlUsageEvent.created_at))
            ]

    def sessions_with_events(
        self, project_id: str, name: str, *, since_epoch: int | None
    ) -> set[str]:
        """The sessions with a *name* event in the project since *since_epoch*."""
        with self._session("list_project_usage_event_sessions") as session:
            stmt = select(SqlUsageEvent.session_id).where(
                SqlUsageEvent.workspace_id == current_workspace_id(),
                SqlUsageEvent.project_id == _hex(project_id),
                SqlUsageEvent.name == name,
                SqlUsageEvent.session_id.is_not(None),
            )
            if since_epoch is not None:
                stmt = stmt.where(SqlUsageEvent.created_at >= since_epoch)
            return {str(session_id) for session_id in session.scalars(stmt.distinct())}

    def session_micros(
        self,
        project_id: str,
        name: str,
        *,
        since_epoch: int | None,
        session_ids: Iterable[str] | None = None,
    ) -> list[tuple[str, int, int]]:
        """``(session_id, created_at, micros)`` for each of the project's *name* events since
        *since_epoch* that has a session, from its ``micros`` property (0 without one).

        Reads only the columns that needs; with *session_ids*, only those sessions' events.
        """
        wanted = None if session_ids is None else sorted(set(session_ids))
        if wanted is not None and not wanted:
            return []
        stmt = select(
            SqlUsageEvent.session_id, SqlUsageEvent.created_at, SqlUsageEvent.props
        ).where(
            SqlUsageEvent.workspace_id == current_workspace_id(),
            SqlUsageEvent.project_id == _hex(project_id),
            SqlUsageEvent.name == name,
            SqlUsageEvent.session_id.is_not(None),
        )
        if since_epoch is not None:
            stmt = stmt.where(SqlUsageEvent.created_at >= since_epoch)
        batches: list[Any] = (
            [stmt]
            if wanted is None
            else [
                stmt.where(
                    SqlUsageEvent.session_id.in_(
                        [_hex(session_id) for session_id in wanted[start : start + _SESSION_BATCH]]
                    )
                )
                for start in range(0, len(wanted), _SESSION_BATCH)
            ]
        )
        with self._session("list_project_usage_micros") as session:
            return [
                (str(session_id), int(created_at), int((props or {}).get("micros") or 0))
                for batch in batches
                for session_id, created_at, props in session.execute(batch)
            ]

    def first_event_at(self) -> int | None:
        """When this server's oldest kept event was recorded, or ``None`` with none yet."""
        with self._session("first_usage_event_time") as session:
            return session.scalar(
                select(func.min(SqlUsageEvent.created_at)).where(
                    SqlUsageEvent.workspace_id == current_workspace_id()
                )
            )

    def prune(self, before_epoch: int) -> int:
        """Delete events recorded before *before_epoch*; returns how many."""

        def write(session: Any) -> int:
            result = session.execute(
                delete(SqlUsageEvent).where(
                    SqlUsageEvent.workspace_id == current_workspace_id(),
                    SqlUsageEvent.created_at < before_epoch,
                )
            )
            return int(result.rowcount or 0)

        return run_write_transaction(self._session, "prune_usage_events", write)
