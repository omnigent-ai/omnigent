"""Each user's session read state, shared by every server replica.

Rows live in the ``session_read_states`` table beside the session metadata.
Callers delete a session's rows with the session and a user's rows with the
account; the table has no foreign keys.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from itertools import batched
from typing import Any

from sqlalchemy import BigInteger, ColumnElement, and_, case, cast, delete, or_, select
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session
from sqlalchemy.sql.base import ColumnCollection
from sqlalchemy.sql.dml import Insert

from omnigent.db.account_authority import require_active_account
from omnigent.db.db_models import SqlSessionReadState, SqlUser, current_workspace_id
from omnigent.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    run_write_transaction,
)
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.util.uuid import parse_uuid

_logger = logging.getLogger(__name__)

# The width of ``session_read_states.user_id``; a longer id keeps its read state in memory.
_MAX_READER_CHARS = 128
_BIGINT_MAX = 2**63 - 1
# Keys per statement, for reads by session and for each delete transaction.
_BATCH_SIZE = 500


@dataclass(frozen=True)
class StoredReadState:
    """
    One user's stored read state for one session.

    :param last_seen: Unix epoch seconds of the newest activity the user has seen.
    :param unread: Whether the user explicitly marked the session unread.
    :param revision: Epoch-microsecond revision of the latest write.
    """

    last_seen: int
    unread: bool
    revision: int


def _reader(user_id: str | None) -> str | None:
    """The stored reader for ``user_id``, or ``None`` when it does not fit the column."""
    reader = RESERVED_USER_LOCAL if user_id is None else user_id
    return reader if len(reader) <= _MAX_READER_CHARS else None


class SessionReadStateStore:
    """
    Read and write users' session read state.

    ``user_id=None`` is single-user mode and maps to the reserved ``local``
    reader. Session ids that are not UUIDs are never stored.
    """

    def __init__(self, storage_location: str) -> None:
        """
        :param storage_location: SQLAlchemy database URI of the Omnigent DB,
            e.g. ``"sqlite:///chat.db"``.
        """
        self._engine = get_or_create_engine(storage_location)
        self._session = make_named_managed_session_maker(
            self._engine, query_name_prefix="omnigent.session_read_state_store"
        )
        self._session_immediate = make_named_managed_session_maker(
            self._engine, query_name_prefix="omnigent.session_read_state_store", immediate=True
        )

    def get_many(
        self, user_id: str | None, session_ids: Sequence[str]
    ) -> dict[str, StoredReadState]:
        """
        Read one user's state for several sessions, by primary key, 500 sessions a query.

        Rows written before the second the reader's account was registered are
        skipped, so a username registered again after a deletion never inherits them.

        :param user_id: The reader, e.g. ``"alice@example.com"``.
        :param session_ids: Sessions to read, as the caller spells them.
        :returns: State keyed by the caller's spelling; sessions without a row are absent.
        """
        reader = _reader(user_id)
        stored_ids = {
            session_id: stored_id
            for session_id in session_ids
            if (stored_id := parse_uuid(session_id)) is not None
        }
        if reader is None or not stored_ids:
            return {}
        registered_at_us = cast(SqlUser.created_at, BigInteger) * 1_000_000
        stmt = (
            select(
                SqlSessionReadState.session_id,
                SqlSessionReadState.last_seen,
                SqlSessionReadState.unread,
                SqlSessionReadState.revision,
            )
            .outerjoin(
                SqlUser,
                and_(
                    SqlUser.workspace_id == SqlSessionReadState.workspace_id,
                    SqlUser.id == SqlSessionReadState.user_id,
                ),
            )
            .where(
                SqlSessionReadState.workspace_id == current_workspace_id(),
                SqlSessionReadState.user_id == reader,
                or_(
                    SqlUser.created_at.is_(None),
                    SqlSessionReadState.revision >= registered_at_us,
                ),
            )
        )
        rows: dict[str, StoredReadState] = {}
        with self._session("get_session_read_states") as session:
            for chunk in batched(sorted(set(stored_ids.values())), _BATCH_SIZE):
                for row in session.execute(stmt.where(SqlSessionReadState.session_id.in_(chunk))):
                    rows[row.session_id] = StoredReadState(
                        last_seen=row.last_seen, unread=bool(row.unread), revision=row.revision
                    )
        return {
            session_id: state
            for session_id, stored_id in stored_ids.items()
            if (state := rows.get(stored_id)) is not None
        }

    def put(
        self,
        user_id: str | None,
        session_id: str,
        *,
        last_seen: int,
        unread: bool,
        revision: int,
    ) -> int | None:
        """
        Store one user's state for one session.

        :param user_id: The reader, e.g. ``"alice@example.com"``.
        :param session_id: The session, as the caller spells it.
        :param last_seen: Unix epoch seconds of the newest activity seen.
        :param unread: Whether the session is explicitly marked unread.
        :param revision: Proposed epoch-microsecond revision; the stored one is
            raised past the row's previous revision when it is not already newer.
        :returns: The stored revision, or ``None`` when the values cannot be stored.
        """
        reader = _reader(user_id)
        stored_id = parse_uuid(session_id)
        if reader is None or stored_id is None or abs(last_seen) > _BIGINT_MAX:
            return None
        values = {
            "workspace_id": current_workspace_id(),
            "user_id": reader,
            "session_id": stored_id,
            "last_seen": last_seen,
            "unread": unread,
            "revision": revision,
        }

        def write(session: Session) -> int | None:
            require_active_account(session, user_id)
            session.execute(_upsert(session, values))
            return session.scalar(
                select(SqlSessionReadState.revision).where(
                    SqlSessionReadState.workspace_id == values["workspace_id"],
                    SqlSessionReadState.user_id == reader,
                    SqlSessionReadState.session_id == stored_id,
                )
            )

        return run_write_transaction(self._session_immediate, "put_session_read_state", write)

    def delete_session(self, session_id: str) -> None:
        """
        Delete every user's state for one session, one bounded batch per transaction.

        :param session_id: The session, as the caller spells it.
        """
        stored_id = parse_uuid(session_id)
        if stored_id is None:
            return

        def delete_batch(session: Session) -> int:
            readers = list(
                session.scalars(
                    select(SqlSessionReadState.user_id)
                    .where(
                        SqlSessionReadState.workspace_id == current_workspace_id(),
                        SqlSessionReadState.session_id == stored_id,
                    )
                    .order_by(SqlSessionReadState.user_id)
                    .limit(_BATCH_SIZE)
                    .with_hint(
                        SqlSessionReadState,
                        "FORCE INDEX (ix_session_read_states_session_id)",
                        "mysql",
                    )
                )
            )
            if readers:
                session.execute(
                    delete(SqlSessionReadState).where(
                        SqlSessionReadState.workspace_id == current_workspace_id(),
                        SqlSessionReadState.session_id == stored_id,
                        SqlSessionReadState.user_id.in_(readers),
                    )
                )
            return len(readers)

        while (
            run_write_transaction(
                self._session_immediate, "delete_session_read_state_batch", delete_batch
            )
            == _BATCH_SIZE
        ):
            pass


def _upsert(session: Session, values: Mapping[str, object]) -> Insert:
    """Insert ``values`` or update the row, keeping its revision increasing."""

    def updates(proposed: ColumnCollection[str, ColumnElement[Any]]) -> dict[str, object]:
        return {
            "last_seen": proposed.last_seen,
            "unread": proposed.unread,
            "revision": case(
                (
                    SqlSessionReadState.revision >= proposed.revision,
                    SqlSessionReadState.revision + 1,
                ),
                else_=proposed.revision,
            ),
        }

    dialect = session.get_bind().dialect.name
    if dialect in ("mysql", "mariadb"):
        mysql_stmt = mysql_insert(SqlSessionReadState).values(**values)
        return mysql_stmt.on_duplicate_key_update(**updates(mysql_stmt.inserted))
    stmt = (
        sqlite_insert(SqlSessionReadState)
        if dialect == "sqlite"
        else pg_insert(SqlSessionReadState)
    ).values(**values)
    return stmt.on_conflict_do_update(
        index_elements=["workspace_id", "user_id", "session_id"], set_=updates(stmt.excluded)
    )


# custom-lint: disable-next=workspace-scoped-cache -- keyed by database URL; queries scope rows
_stores: dict[str, SessionReadStateStore] = {}
_stores_lock = threading.Lock()


def cached_database_urls() -> set[str]:
    """Return a snapshot of cached database URLs for test cleanup."""
    with _stores_lock:
        return set(_stores)


def clear_store_cache(
    database_uri: str, *, predicate: Callable[[object], bool] | None = None
) -> None:
    """Forget the matching store, optionally checking it before removing it."""
    with _stores_lock:
        store = _stores.get(database_uri)
        if predicate is None or (store is not None and predicate(store)):
            _stores.pop(database_uri, None)


def open_session_read_state_store(conversation_store: object) -> SessionReadStateStore | None:
    """Return the read-state store beside the session metadata, or ``None`` without SQL.

    :param conversation_store: The server's conversation store; read state
        lives in the database at its ``storage_location``.
    """
    location = getattr(conversation_store, "storage_location", None)
    if not isinstance(location, str) or not location:
        return None
    with _stores_lock:
        store = _stores.get(location)
        if store is None:
            try:
                store = SessionReadStateStore(location)
            except Exception:
                _logger.warning("Session read state storage is unavailable", exc_info=True)
                return None
            _stores[location] = store
        return store
