"""What each person has read on a Factory board, in one preference row per project.

Version 1 stores up to SEEN_MARKERS_MAX read markers and a floor timestamp. Tickets
without a marker count as read when their update time is at or below the floor.
Old cc and asks fields are ignored when loading a row. Writes lock the row and
bound the serialized value by dropping its oldest markers first, never the one the
write just made.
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


@dataclass
class SeenState:
    """One person's read markers on one board."""

    seen: dict[str, tuple[int, int]] = field(default_factory=dict)
    floor: int = 0

    @classmethod
    def parse(cls, raw: str | None) -> SeenState:
        """The state in a stored value; anything unreadable reads as nothing seen."""
        try:
            value = json.loads(raw) if raw else {}
        except ValueError:
            value = {}
        if not isinstance(value, dict) or value.get("v") != SEEN_VERSION:
            return cls()
        seen = value.get("seen")
        markers = {
            ticket: (int(marker[0]), int(marker[1]))
            for ticket, marker in (seen.items() if isinstance(seen, dict) else [])
            if isinstance(marker, list)
            and len(marker) == 2
            and all(type(part) is int for part in marker)
        }
        floor = value.get("floor")
        return cls(
            seen=markers,
            floor=floor if type(floor) is int else 0,
        )

    def document(self) -> dict[str, Any]:
        return {
            "v": SEEN_VERSION,
            "seen": {ticket: list(marker) for ticket, marker in self.seen.items()},
            "floor": self.floor,
        }

    def serialized(self) -> str:
        return json.dumps(self.document(), separators=(",", ":"))

    def is_read(self, ticket_id: str, position: int, updated_at: int) -> bool:
        """Whether the person has read the ticket up to *position*, its latest activity."""
        marker = self.seen.get(ticket_id)
        if marker is None:
            return updated_at <= self.floor
        return marker[0] >= position

    def read_past(self, ticket_id: str, position: int) -> bool:
        """Whether the person's marker on the ticket is at or past the position."""
        marker = self.seen.get(ticket_id)
        return marker is not None and marker[0] >= position

    def mark(self, ticket_id: str, position: int, now: int) -> None:
        """Record that the person read the ticket, without moving its marker back."""
        previous = self.seen.get(ticket_id, (-1, 0))[0]
        self.seen[ticket_id] = (max(previous, position), now)

    def fit(self, _now: int, *, keep: str | None = None) -> None:
        """Bound the number of markers and the serialized value size.

        Drops the oldest markers first, but never *keep*'s. A marker just written isn't
        always the newest, since times can tie or the clock can go back, and keeping
        it lets the write's caller always read it back.
        """
        oldest_first = sorted(
            (item for item in self.seen.items() if item[0] != keep),
            key=lambda item: item[1][1],
        )
        excess = max(len(self.seen) - SEEN_MARKERS_MAX, 0)
        self._drop_markers(oldest_first[:excess])
        for item in oldest_first[excess:]:
            if len(self.serialized().encode()) <= SEEN_VALUE_MAX_BYTES:
                break
            self._drop_markers([item])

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
        self,
        user_id: str,
        project_id: str,
        change: Callable[[SeenState, int], None],
        *,
        keep: str | None = None,
    ) -> SeenState:
        """Apply *change* to *user_id*'s row for the board under its lock, then bound it.

        :param keep: A ticket whose marker the bound must not drop, usually the one
            *change* marks.
        """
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
            state.fit(now, keep=keep)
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
