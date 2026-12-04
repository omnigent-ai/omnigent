"""Store for Otto's metrics: the open Needs-you items, and the cross-person reads the report needs.

The open items are each person's last complete Needs-you list, hashed ids only. The reads return
plain rows; the report in :mod:`omnigent.server.assistant_metrics` aggregates them.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, cast

from sqlalchemy import CursorResult, delete, select
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from omnigent.db.db_models import (
    SqlAssistantNeedsYouOpen,
    SqlAssistantProfile,
    SqlSessionDailyCost,
    current_workspace_id,
)
from omnigent.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    run_write_transaction,
)


@dataclass(frozen=True)
class OpenItem:
    """One item a person's Needs-you list held.

    :param item_key: The item's id, hashed to a fixed width.
    :param waiting_since: When the item's source started waiting, epoch seconds.
    :param listed_at: When a read first listed it, epoch seconds.
    """

    item_key: str
    kind: str
    waiting_since: int
    listed_at: int


@dataclass(frozen=True)
class ProfileRow:
    """One person's Otto profile, as the report reads it.

    :param settings: The stored settings document's JSON text, or ``None``.
    """

    owner_user_id: str
    enabled: bool
    created_at: int
    settings: str | None


class AssistantMetricsStore:
    """Keeps the open Needs-you items and reads the rows Otto's report aggregates."""

    def __init__(self, storage_location: str) -> None:
        engine = get_or_create_engine(storage_location)
        self._session = make_named_managed_session_maker(
            engine, query_name_prefix="omnigent.assistant_metrics"
        )

    def open_items(self, owner_user_id: str) -> dict[str, OpenItem]:
        """The items *owner_user_id*'s list held at its last complete read, by key."""
        stmt = select(SqlAssistantNeedsYouOpen).where(
            SqlAssistantNeedsYouOpen.workspace_id == current_workspace_id(),
            SqlAssistantNeedsYouOpen.owner_user_id == owner_user_id,
        )
        with self._session("read_open_needs_you_items") as session:
            return {
                row.item_key: OpenItem(row.item_key, row.kind, row.waiting_since, row.listed_at)
                for row in session.scalars(stmt)
            }

    def add_open(self, owner_user_id: str, items: Iterable[OpenItem]) -> None:
        """Record newly listed items. An item another read already recorded is left as it is."""
        rows = [
            {
                "workspace_id": current_workspace_id(),
                "owner_user_id": owner_user_id,
                "item_key": item.item_key,
                "kind": item.kind,
                "waiting_since": item.waiting_since,
                "listed_at": item.listed_at,
            }
            for item in items
        ]
        if not rows:
            return

        def write(session: Session) -> None:
            for values in rows:
                session.execute(_insert_if_missing(session, values))

        run_write_transaction(self._session, "record_listed_needs_you_items", write)

    def remove_open(self, owner_user_id: str, item_key: str) -> bool:
        """Forget a cleared item. ``True`` only for the call that removed it, so it counts once."""

        def write(session: Session) -> bool:
            result = cast(
                CursorResult[Any],
                session.execute(
                    delete(SqlAssistantNeedsYouOpen).where(
                        SqlAssistantNeedsYouOpen.workspace_id == current_workspace_id(),
                        SqlAssistantNeedsYouOpen.owner_user_id == owner_user_id,
                        SqlAssistantNeedsYouOpen.item_key == item_key,
                    )
                ),
            )
            return result.rowcount == 1

        return run_write_transaction(self._session, "forget_cleared_needs_you_item", write)

    def open_counts(self) -> list[tuple[str, str, int]]:
        """``(owner_user_id, kind, waiting_since)`` of every open item in the workspace."""
        stmt = select(
            SqlAssistantNeedsYouOpen.owner_user_id,
            SqlAssistantNeedsYouOpen.kind,
            SqlAssistantNeedsYouOpen.waiting_since,
        ).where(SqlAssistantNeedsYouOpen.workspace_id == current_workspace_id())
        with self._session("read_needs_you_backlog") as session:
            return [
                (str(owner), str(kind), int(waiting_since))
                for owner, kind, waiting_since in session.execute(stmt)
            ]

    def profiles(self) -> list[ProfileRow]:
        """Every person's Otto profile in the workspace."""
        stmt = select(
            SqlAssistantProfile.owner_user_id,
            SqlAssistantProfile.enabled,
            SqlAssistantProfile.created_at,
            SqlAssistantProfile.settings,
        ).where(SqlAssistantProfile.workspace_id == current_workspace_id())
        with self._session("read_assistant_profiles_for_metrics") as session:
            return [
                ProfileRow(str(owner), bool(enabled), int(created_at), settings)
                for owner, enabled, created_at, settings in session.execute(stmt)
            ]

    def session_day_costs(
        self, since_day_utc: str, until_day_utc: str
    ) -> list[tuple[str, str, float]]:
        """``(session_id, day_utc, cost_usd)`` of every session's spend between the two days."""
        stmt = select(
            SqlSessionDailyCost.conversation_id,
            SqlSessionDailyCost.day_utc,
            SqlSessionDailyCost.cost_usd,
        ).where(
            SqlSessionDailyCost.workspace_id == current_workspace_id(),
            SqlSessionDailyCost.day_utc >= since_day_utc,
            SqlSessionDailyCost.day_utc <= until_day_utc,
        )
        with self._session("read_session_spend_for_metrics") as session:
            return [
                (str(session_id), str(day), float(cost))
                for session_id, day, cost in session.execute(stmt)
            ]


def _insert_if_missing(session: Session, values: dict[str, Any]) -> Any:
    dialect = session.get_bind().dialect.name
    if dialect == "mysql":
        return mysql_insert(SqlAssistantNeedsYouOpen).values(**values).prefix_with("IGNORE")
    insert = sqlite_insert if dialect == "sqlite" else pg_insert
    return (
        insert(SqlAssistantNeedsYouOpen)
        .values(**values)
        .on_conflict_do_nothing(index_elements=["workspace_id", "owner_user_id", "item_key"])
    )
