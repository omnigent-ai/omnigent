"""What each person has read on a Factory board, and their Inbox, in one row per project.

A person's row is the ``preferences`` row keyed ``factory_seen:<project_hex>``. Its
value, version 1, holds:

- ``seen``: up to :data:`SEEN_MARKERS_MAX` markers, ``{ticket: [position, seen_at]}``,
  the newest by ``seen_at``. Dropping old markers raises ``floor`` to the newest
  dropped ``seen_at``, and a ticket without a marker counts as read while its
  ``updated_at`` is at most ``floor``.
- ``cc``: comments that cc'd the person, one per ticket, at most :data:`CC_MAX` and
  :data:`CC_MAX_AGE_SECONDS` old.
- ``asks``: open asks routed to the person, one per ticket, the newest
  :data:`ASKS_MAX`; ``asks_more`` says some were dropped.
- ``withdrawn_asks``: the latest :data:`ASKS_MAX` withdrawn generations, separate
  from live asks, so delayed fan-out cannot restore a recently settled ask.

The serialized value stays within :data:`SEEN_VALUE_MAX_BYTES`, dropping the oldest
markers first, then the oldest cc entries. Every write locks the row and rewrites
it, since marking read and the fan-outs can reach the same row at once.
Withdrawal retention is bounded: once evicted, a marker no longer blocks replay
of a settled ask that is still the ticket's latest ask generation.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlPreference, current_workspace_id
from omnigent.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    now_epoch,
    run_write_transaction,
)
from omnigent.factory.ticket_store import DELETE_BATCH, parse_id

SEEN_KEY_PREFIX = "factory_seen:"
SEEN_VERSION = 1
SEEN_MARKERS_MAX = 200
CC_MAX = 50
CC_MAX_AGE_SECONDS = 30 * 24 * 3600
ASKS_MAX = 50
SEEN_VALUE_MAX_BYTES = 32 * 1024
#: Most rows one listing of a person's boards returns.
SEEN_ROWS_PAGE_MAX = 100


def seen_key(project_id: str) -> str:
    return f"{SEEN_KEY_PREFIX}{project_id}"


def board_cursor_key(cursor: str) -> str:
    """Read a project cursor or a raw preference-key continuation."""
    if project_id := parse_id(cursor):
        return seen_key(project_id)
    if cursor.startswith("seen:") and 5 < len(cursor) <= 133:
        return cursor[5:]
    raise ValueError("invalid board cursor")


def _entries(value: object, fields: Sequence[str]) -> list[dict[str, Any]]:
    """The well-formed entries of a stored list, one per ticket."""
    entries: dict[str, dict[str, Any]] = {}
    for entry in value if isinstance(value, list) else []:
        if not isinstance(entry, dict) or not isinstance(entry.get("ticket_id"), str):
            continue
        if not all(type(entry.get(name)) is int for name in ("position", "raised_at")):
            continue
        entries[entry["ticket_id"]] = {name: entry.get(name) for name in fields}
    return list(entries.values())


def _markers(value: object) -> dict[str, tuple[int, int]]:
    return {
        ticket: (int(marker[0]), int(marker[1]))
        for ticket, marker in (value.items() if isinstance(value, dict) else [])
        if isinstance(marker, list)
        and len(marker) == 2
        and all(type(part) is int for part in marker)
    }


@dataclass
class SeenState:
    """One person's read markers, cc entries and asks on one board."""

    seen: dict[str, tuple[int, int]] = field(default_factory=dict)
    floor: int = 0
    cc: list[dict[str, Any]] = field(default_factory=list)
    asks: list[dict[str, Any]] = field(default_factory=list)
    asks_more: bool = False
    withdrawn_asks: dict[str, tuple[int, int]] = field(default_factory=dict)

    @classmethod
    def parse(cls, raw: str | None) -> SeenState:
        """The state in a stored value; anything unreadable reads as nothing seen."""
        try:
            value = json.loads(raw) if raw else {}
        except ValueError:
            value = {}
        if not isinstance(value, dict) or value.get("v") != SEEN_VERSION:
            return cls()
        floor = value.get("floor")
        return cls(
            seen=_markers(value.get("seen")),
            floor=floor if type(floor) is int else 0,
            cc=_entries(value.get("cc"), ("ticket_id", "position", "raised_at", "raised_by")),
            asks=_entries(value.get("asks"), ("ticket_id", "position", "raised_at")),
            asks_more=value.get("asks_more") is True,
            withdrawn_asks=_markers(value.get("withdrawn_asks")),
        )

    def document(self) -> dict[str, Any]:
        document: dict[str, Any] = {
            "v": SEEN_VERSION,
            "seen": {ticket: list(marker) for ticket, marker in self.seen.items()},
            "floor": self.floor,
            "cc": self.cc,
            "asks": self.asks,
            "asks_more": self.asks_more,
        }
        if self.withdrawn_asks:
            document["withdrawn_asks"] = {
                ticket: list(marker) for ticket, marker in self.withdrawn_asks.items()
            }
        return document

    def serialized(self) -> str:
        return json.dumps(self.document(), separators=(",", ":"))

    def is_read(self, ticket_id: str, position: int, updated_at: int) -> bool:
        """Whether the person has read the ticket up to *position*, its latest activity."""
        marker = self.seen.get(ticket_id)
        if marker is None:
            return updated_at <= self.floor
        return marker[0] >= position

    def read_past(self, ticket_id: str, position: int) -> bool:
        """Whether the person's marker on *ticket_id* is at or past *position*."""
        marker = self.seen.get(ticket_id)
        return marker is not None and marker[0] >= position

    def mark(self, ticket_id: str, position: int, now: int) -> None:
        """Record that the person read *ticket_id* up to *position*, and drop the cc
        entries they've now read past."""
        previous = self.seen.get(ticket_id, (-1, 0))[0]
        self.seen[ticket_id] = (max(previous, position), now)
        self.cc = [
            entry
            for entry in self.cc
            if entry["ticket_id"] != ticket_id or entry["position"] > position
        ]

    def add(self, kind: str, entry: dict[str, Any]) -> None:
        """Add a ``cc`` or ``asks`` entry, replacing the ticket's older one."""
        entries = getattr(self, kind)
        if kind == "cc" and self.read_past(entry["ticket_id"], entry["position"]):
            return
        if kind == "asks":
            withdrawn = self.withdrawn_asks.get(entry["ticket_id"])
            if withdrawn is not None and withdrawn[0] >= entry["position"]:
                return
        if any(
            item["ticket_id"] == entry["ticket_id"] and item["position"] > entry["position"]
            for item in entries
        ):
            return
        kept = [item for item in entries if item["ticket_id"] != entry["ticket_id"]]
        setattr(self, kind, [*kept, entry])

    def remove_ask(self, ticket_id: str, through_position: int, now: int) -> None:
        previous = self.withdrawn_asks.get(ticket_id, (-1, 0))[0]
        if through_position >= previous:
            self.withdrawn_asks[ticket_id] = (through_position, now)
        self.asks = [
            entry
            for entry in self.asks
            if entry["ticket_id"] != ticket_id or entry["position"] > through_position
        ]

    def fit(self, now: int) -> None:
        """Hold every list to its bound and the whole value to its size."""
        self.cc = sorted(
            (entry for entry in self.cc if entry["raised_at"] >= now - CC_MAX_AGE_SECONDS),
            key=lambda entry: entry["raised_at"],
        )[-CC_MAX:]
        asks = sorted(self.asks, key=lambda entry: entry["raised_at"])
        if len(asks) > ASKS_MAX:
            self.asks_more = True
        self.asks = asks[-ASKS_MAX:]
        self.withdrawn_asks = dict(
            sorted(self.withdrawn_asks.items(), key=lambda item: item[1][1])[-ASKS_MAX:]
        )
        newest_first = sorted(self.seen.items(), key=lambda item: item[1][1], reverse=True)
        self._drop_markers(newest_first[SEEN_MARKERS_MAX:])
        while len(self.serialized().encode()) > SEEN_VALUE_MAX_BYTES:
            if self.seen:
                oldest = min(self.seen.items(), key=lambda item: item[1][1])
                self._drop_markers([oldest])
            elif self.cc:
                self.cc = self.cc[1:]
            elif self.withdrawn_asks:
                self.withdrawn_asks.pop(next(iter(self.withdrawn_asks)))
            else:
                break

    def _drop_markers(self, markers: Iterable[tuple[str, tuple[int, int]]]) -> None:
        for ticket, (_position, seen_at) in markers:
            del self.seen[ticket]
            self.floor = max(self.floor, seen_at)


def _insert_if_missing(session: Session, user_id: str, key: str) -> None:
    values = {
        "workspace_id": current_workspace_id(),
        "user_id": user_id,
        "key": key,
        "value": SeenState().serialized(),
    }
    dialect = session.get_bind().dialect.name
    if dialect == "mysql":
        insert = mysql_insert(SqlPreference).values(**values)
        stmt: Any = insert.on_duplicate_key_update(key=SqlPreference.__table__.c.key)
    elif dialect == "sqlite":
        stmt = sqlite_insert(SqlPreference).values(**values).on_conflict_do_nothing()
    else:
        stmt = pg_insert(SqlPreference).values(**values).on_conflict_do_nothing()
    session.execute(stmt)


class SqlAlchemyFactorySeenStore:
    """People's ``factory_seen:<project>`` rows in the shared ``preferences`` table.

    :param storage_location: SQLAlchemy database URI, e.g. ``"sqlite:///omnigent.db"``.
    """

    def __init__(self, storage_location: str) -> None:
        engine = get_or_create_engine(storage_location)
        self._session = make_named_managed_session_maker(
            engine, query_name_prefix="omnigent.factory.seen"
        )
        self._session_immediate = make_named_managed_session_maker(
            engine, query_name_prefix="omnigent.factory.seen", immediate=True
        )

    def get(self, user_id: str, project_id: str) -> SeenState:
        """*user_id*'s state on one board, by primary key."""
        with self._session("select_factory_seen") as session:
            row = session.get(
                SqlPreference, (current_workspace_id(), user_id, seen_key(project_id))
            )
            return SeenState.parse(row.value if row is not None else None)

    def get_many(self, user_id: str, project_ids: Sequence[str]) -> list[tuple[str, SeenState]]:
        """Read a frozen Inbox page by finite primary keys in the current workspace."""
        if len(project_ids) > SEEN_ROWS_PAGE_MAX or any(
            parse_id(value) is None for value in project_ids
        ):
            raise ValueError("invalid board page")
        if not project_ids:
            return []
        with self._session("read_inbox_board_page") as session:
            rows = session.execute(
                select(SqlPreference.key, SqlPreference.value).where(
                    SqlPreference.workspace_id == current_workspace_id(),
                    SqlPreference.user_id == user_id,
                    SqlPreference.key.in_([seen_key(value) for value in project_ids]),
                )
            ).all()
        return [(key.removeprefix(SEEN_KEY_PREFIX), SeenState.parse(value)) for key, value in rows]

    def update(
        self, user_id: str, project_id: str, change: Callable[[SeenState, int], None]
    ) -> SeenState:
        """Apply *change* to *user_id*'s row for the board under its lock, then bound it."""
        key = seen_key(project_id)

        def write(session: Session) -> SeenState:
            _insert_if_missing(session, user_id, key)
            row = session.get(
                SqlPreference, (current_workspace_id(), user_id, key), with_for_update=True
            )
            assert row is not None
            state = SeenState.parse(row.value)
            now = now_epoch()
            change(state, now)
            state.fit(now)
            row.value = state.serialized()
            return state

        return run_write_transaction(self._session_immediate, "update_factory_seen", write)

    def boards(
        self, user_id: str, *, after: str | None = None, limit: int = SEEN_ROWS_PAGE_MAX
    ) -> tuple[list[tuple[str, SeenState]], str | None]:
        """One page of *user_id*'s rows, by project id.

        Seek between the smallest and largest UUID keys, keeping punctuation identical
        at both bounds. Filter namespace collisions only after a bounded source page.

        :returns: ``(project id, state)`` pairs and the cursor for the next page.
        """
        limit = max(1, min(limit, SEEN_ROWS_PAGE_MAX))
        stmt = select(SqlPreference.key, SqlPreference.value).where(
            SqlPreference.workspace_id == current_workspace_id(),
            SqlPreference.user_id == user_id,
            SqlPreference.key >= seen_key("0" * 32),
            SqlPreference.key <= seen_key("f" * 32),
        )
        if after:
            stmt = stmt.where(SqlPreference.key > board_cursor_key(after))
        stmt = stmt.order_by(SqlPreference.key).limit(limit + 1)
        with self._session("list_factory_seen") as session:
            rows = list(session.execute(stmt))
        page = []
        for key, value in rows[:limit]:
            project_id = key.removeprefix(SEEN_KEY_PREFIX)
            if key.startswith(SEEN_KEY_PREFIX) and parse_id(project_id) == project_id:
                page.append((project_id, SeenState.parse(value)))
        cursor = None
        if len(rows) > limit:
            key = rows[limit - 1][0]
            project_id = key.removeprefix(SEEN_KEY_PREFIX)
            cursor = (
                project_id
                if key.startswith(SEEN_KEY_PREFIX) and parse_id(project_id) == project_id
                else "seen:" + key
            )
        return page, cursor

    def delete_project(self, project_id: str, user_ids: Sequence[str]) -> int:
        """Delete the board's rows for *user_ids*, in batches of :data:`DELETE_BATCH`."""
        key = seen_key(project_id)
        deleted = 0
        users = list(dict.fromkeys(user_ids))
        for start in range(0, len(users), DELETE_BATCH):
            batch = users[start : start + DELETE_BATCH]

            def write(session: Session, batch: list[str] = batch) -> int:
                result = session.execute(
                    delete(SqlPreference).where(
                        SqlPreference.workspace_id == current_workspace_id(),
                        SqlPreference.key == key,
                        SqlPreference.user_id.in_(batch),
                    )
                )
                return int(getattr(result, "rowcount", 0) or 0)

            deleted += run_write_transaction(self._session_immediate, "delete_factory_seen", write)
        return deleted
