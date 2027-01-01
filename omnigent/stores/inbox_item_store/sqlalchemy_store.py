"""SQLAlchemy-backed Inbox item store."""

from __future__ import annotations

import heapq
import uuid
from collections.abc import Callable
from functools import partial
from typing import Any, TypeVar

from sqlalchemy import (
    ColumnElement,
    Select,
    and_,
    bindparam,
    case,
    func,
    or_,
    select,
    text,
    tuple_,
)
from sqlalchemy import update as sql_update
from sqlalchemy.exc import IntegrityError, StatementError
from sqlalchemy.orm import Session

from omnigent.db.account_authority import require_active_account
from omnigent.db.db_models import SqlInboxItem, current_workspace_id
from omnigent.db.enum_codecs import decode_inbox_item_status, encode_inbox_item_status
from omnigent.db.keyset import keyset_after
from omnigent.db.utils import (
    SchemaPolicy,
    get_or_create_engine,
    make_named_managed_session_maker,
    now_epoch,
    release_shared_read_session,
    run_write_transaction,
    schema_options,
)
from omnigent.entities import InboxItem
from omnigent.server.feature_flags import bounded_store_reads_p2_enabled
from omnigent.stores.inbox_item_store import (
    INBOX_ITEMS_PER_SESSION,
    DuplicateInboxItemError,
    InboxItemCreateResult,
    InboxItemStore,
    InboxItemTooLargeError,
    InboxSessionCapError,
    MarkReadBatch,
    NewInboxItem,
    is_server_card_key,
)

_OPEN_STATUS_CODES = frozenset(encode_inbox_item_status(status) for status in ("unread", "read"))
_T = TypeVar("_T")


def _answer(stored: dict[str, Any] | None) -> tuple[str, int | None, str | None]:
    """Unpack a stored resolution envelope into its reason, action index, and comment."""
    if stored is None:
        return "none", None, None
    return stored.get("reason", "none"), stored.get("action"), stored.get("text")


def _resolution_envelope(
    reason: str, action: int | None, text: str | None
) -> dict[str, Any] | None:
    """The stored resolution, or ``None`` while the owner has not answered."""
    if reason == "none" and text is None:
        return None
    stored: dict[str, Any] = {"reason": reason}
    if action is not None:
        stored["action"] = action
    if text is not None:
        stored["text"] = text
    return stored


def _to_entity(row: SqlInboxItem) -> InboxItem:
    """Convert an ORM row to an :class:`InboxItem`."""
    content = row.content
    reason, action, text = _answer(row.resolution)
    return InboxItem(
        id=row.id,
        user_id=row.user_id,
        source_session_id=row.source_session_id,
        agent_id=row.agent_id,
        kind=content["kind"],
        title=content["title"],
        body_md=content["body_md"],
        links=content["links"],
        actions=content["actions"],
        media=content["media"],
        primary_link=content["primary_link"],
        topic=content["topic"],
        dedupe_key=row.dedupe_key,
        status=decode_inbox_item_status(row.status),
        resolution=reason,
        feedback_text=text,
        created_at=row.created_at,
        resolved_at=row.resolved_at,
        expires_at=row.expires_at,
        resolution_action=action,
    )


def _sized(write: Callable[[], _T]) -> _T:
    """Run *write*, turning a stored-size overflow into :class:`InboxItemTooLargeError`."""
    try:
        return write()
    except StatementError as exc:
        if isinstance(exc.orig, ValueError):
            raise InboxItemTooLargeError(str(exc.orig)) from exc
        raise


def _expired(item: InboxItem) -> bool:
    return item.expires_at is not None and item.expires_at <= now_epoch()


class SqlAlchemyInboxItemStore(InboxItemStore):
    """SQLAlchemy-backed implementation of :class:`InboxItemStore`."""

    def __init__(self, storage_location: str, *, schema_policy: SchemaPolicy = "create") -> None:
        """Initialize the store.

        :param storage_location: SQLAlchemy database URI,
            e.g. ``"sqlite:///omnigent.db"``.
        """
        super().__init__(storage_location)
        self._engine = get_or_create_engine(storage_location, **schema_options(schema_policy))
        self._session = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.inbox_item_store",
        )
        self._unshared_session = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.inbox_item_store",
            reuse_shared_reads=False,
        )
        self._session_immediate = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.inbox_item_store",
            immediate=True,
        )

    def _owned_row(
        self, session: Session, item_id: str, user_id: str, *, for_update: bool = False
    ) -> SqlInboxItem | None:
        """Load an item by primary key, treating another owner's item as missing.

        ``for_update`` locks the row, so concurrent updates apply one after the
        other and each sees the row the previous one committed.
        """
        row = session.get(
            SqlInboxItem, (current_workspace_id(), item_id), with_for_update=for_update
        )
        if row is None or row.user_id != user_id:
            return None
        return row

    def get(self, item_id: str, user_id: str) -> InboxItem | None:
        """See base class."""
        with self._session("select_inbox_item") as session:
            row = self._owned_row(session, item_id, user_id)
            return _to_entity(row) if row is not None else None

    def get_by_dedupe_key(self, user_id: str, dedupe_key: str) -> InboxItem | None:
        """See base class."""
        stmt = select(SqlInboxItem).where(
            SqlInboxItem.workspace_id == current_workspace_id(),
            SqlInboxItem.user_id == user_id,
            SqlInboxItem.dedupe_key == dedupe_key,
        )
        with self._session("select_inbox_item_by_dedupe_key") as session:
            row = session.execute(stmt).scalars().first()
            return _to_entity(row) if row is not None else None

    def create_with_result(
        self, item: NewInboxItem, *, retire_item_id: str | None = None
    ) -> InboxItemCreateResult:
        """See base class."""
        for attempt in range(2):
            try:
                return _sized(partial(self._insert, item, retire_item_id))
            except InboxSessionCapError:
                # A full session reports a repeat of one of its items as a duplicate.
                if self._live_duplicate(item, retire_item_id) is not None:
                    raise DuplicateInboxItemError(item.dedupe_key) from None
                raise
            except IntegrityError as exc:
                # Another item holds the key.
                holder = self.get_by_dedupe_key(item.user_id, item.dedupe_key)
                if holder is None or holder.id == retire_item_id:
                    raise
                if not _expired(holder):
                    raise DuplicateInboxItemError(item.dedupe_key) from exc
                if attempt == 1:
                    raise
                # The holder expired, so this post replaces it, even when it was
                # inserted after the caller's duplicate check.
                retire_item_id = holder.id
        raise AssertionError("unreachable")

    def _live_duplicate(self, item: NewInboxItem, retire_item_id: str | None) -> InboxItem | None:
        """The item holding *item*'s key, unless it is the expired item being replaced."""
        existing = self.get_by_dedupe_key(item.user_id, item.dedupe_key)
        if existing is None or existing.id == retire_item_id or _expired(existing):
            return None
        return existing

    def _insert(self, item: NewInboxItem, retire_item_id: str | None) -> InboxItemCreateResult:
        item_id = uuid.uuid4().hex
        created_at = now_epoch()
        cap = INBOX_ITEMS_PER_SESSION
        cutoff = created_at - 86_400
        # Seek this session's history (agent posts grow by at most the daily cap). Each row
        # counts for at least one limit, so 2 * cap - 1 matches prove one is full.
        posted = (
            select(SqlInboxItem.status, SqlInboxItem.created_at)
            .where(
                SqlInboxItem.workspace_id == current_workspace_id(),
                SqlInboxItem.user_id == item.user_id,
                SqlInboxItem.source_session_id == item.source_session_id,
                or_(SqlInboxItem.status.in_(_OPEN_STATUS_CODES), SqlInboxItem.created_at > cutoff),
            )
            .limit(2 * cap - 1)
        )

        def write(session: Session) -> InboxItemCreateResult:
            require_active_account(session, item.user_id)
            if not is_server_card_key(item.dedupe_key):
                rows = session.execute(posted).all()
                if sum(status in _OPEN_STATUS_CODES for status, _ in rows) >= cap:
                    raise InboxSessionCapError(item.source_session_id)
                recent = [stamp for _, stamp in rows if stamp > cutoff]
                if len(recent) >= cap:
                    raise InboxSessionCapError(
                        item.source_session_id, retry_after_s=min(recent) - cutoff
                    )
            replaced_expired = False
            if retire_item_id is not None:
                retired = self._owned_row(session, retire_item_id, item.user_id, for_update=True)
                if retired is not None and retired.dedupe_key == item.dedupe_key:
                    # An answer after the preflight can make a withdrawn item live again.
                    expired = retired.expires_at is not None and retired.expires_at <= created_at
                    if not expired and _answer(retired.resolution)[0] != "withdrawn":
                        raise DuplicateInboxItemError(item.dedupe_key)
                    retired.dedupe_key = f"{item.dedupe_key}#{retired.id}"
                    session.flush()
                    replaced_expired = True
            row = SqlInboxItem(
                id=item_id,
                user_id=item.user_id,
                source_session_id=item.source_session_id,
                agent_id=item.agent_id,
                dedupe_key=item.dedupe_key,
                status=encode_inbox_item_status("unread"),
                content={
                    "kind": item.kind,
                    "title": item.title,
                    "body_md": item.body_md,
                    "links": item.links,
                    "actions": item.actions,
                    "topic": item.topic,
                    "primary_link": item.primary_link,
                    "media": item.media,
                },
                created_at=created_at,
                expires_at=item.expires_at,
            )
            session.add(row)
            session.flush()
            return InboxItemCreateResult(_to_entity(row), replaced_expired=replaced_expired)

        return run_write_transaction(self._session_immediate, "insert_inbox_item", write)

    def _page(
        self,
        session: Session,
        user_id: str,
        *,
        status: str | None,
        created_after: int | None,
        after: tuple[int, str] | None,
        limit: int,
    ) -> list[SqlInboxItem]:
        """One newest-first page over the owner's items, optionally in one status.

        With a status, the filter and order match ``ix_inbox_items_user_status_created``;
        without, ``ix_inbox_items_user_created``. Either way the scan is O(limit).
        """
        stmt: Select[tuple[SqlInboxItem]] = select(SqlInboxItem).where(
            SqlInboxItem.workspace_id == current_workspace_id(),
            SqlInboxItem.user_id == user_id,
        )
        if status is not None:
            stmt = stmt.where(SqlInboxItem.status == encode_inbox_item_status(status))
        if created_after is not None:
            stmt = stmt.where(SqlInboxItem.created_at >= created_after)
        if after is not None:
            stmt = stmt.where(self._before_cursor(after))
        stmt = stmt.order_by(SqlInboxItem.created_at.desc(), SqlInboxItem.id.desc()).limit(limit)
        return list(session.execute(stmt).scalars().all())

    def _before_cursor(self, after: tuple[int, str]) -> ColumnElement[bool]:
        """Rows older than the ``(created_at, id)`` cursor, as a predicate that seeks.

        A row-value comparison seeks the index on most engines; MySQL needs it
        spelled as scalar ranges, as in the scheduled-task store.
        """
        created_at, item_id = after
        if self._engine.dialect.name != "mysql":
            return tuple_(SqlInboxItem.created_at, SqlInboxItem.id) < after
        return or_(
            SqlInboxItem.created_at < created_at,
            and_(SqlInboxItem.created_at == created_at, SqlInboxItem.id < item_id),
        )

    def list_for_user(
        self,
        user_id: str,
        *,
        statuses: frozenset[str] | None = None,
        created_after: int | None = None,
        after: tuple[int, str] | None = None,
        limit: int = 50,
    ) -> tuple[list[InboxItem], tuple[int, str] | None]:
        """See base class."""
        items, cursor, _ = self.list_for_user_with_unread_count(
            user_id, statuses=statuses, created_after=created_after, after=after, limit=limit
        )
        return items, cursor

    def list_for_user_with_unread_count(
        self,
        user_id: str,
        *,
        statuses: frozenset[str] | None = None,
        created_after: int | None = None,
        after: tuple[int, str] | None = None,
        limit: int = 50,
    ) -> tuple[list[InboxItem], tuple[int, str] | None, int | None]:
        """See base class.

        Several statuses are read as one bounded page per status, then merged.
        The reads are separate statements, so an item whose status changes
        between them can come back in two pages; it is kept once.
        """
        page_statuses: list[str | None] = [*sorted(statuses)] if statuses else [None]
        with self._session("list_inbox_items") as session:
            pages = {
                status: self._page(
                    session,
                    user_id,
                    status=status,
                    created_after=created_after,
                    after=after,
                    limit=limit + 1,
                )
                for status in page_statuses
            }
            merged = heapq.merge(
                *pages.values(), key=lambda row: (row.created_at, row.id), reverse=True
            )
            rows: list[SqlInboxItem] = []
            seen: set[str] = set()
            for row in merged:
                if row.id in seen:
                    continue
                seen.add(row.id)
                rows.append(row)
                if len(rows) > limit:
                    break
            items = [_to_entity(row) for row in rows[:limit]]
        next_cursor = None
        if len(rows) > limit and items:
            next_cursor = (items[-1].created_at, items[-1].id)
        unread_count = None
        if after is None and created_after is None:
            # Count the unread query's own rows: merging can drop older items or
            # keep the earlier copy of one that changed status between reads.
            unread_page = pages.get("unread")
            if unread_page is not None and len(unread_page) <= limit:
                unread_count = len(unread_page)
            elif not statuses and len(rows) <= limit:
                unread_count = sum(item.status == "unread" for item in items)
        return items, next_cursor, unread_count

    def count_unread(self, user_id: str, *, limit: int) -> int:
        """See base class."""
        if bounded_store_reads_p2_enabled():
            if limit <= 0:
                return 0
            workspace_id = current_workspace_id()
            unread_code = encode_inbox_item_status("unread")
            dialect_name = self._engine.dialect.name
            page_cap = 500
            multi_page = limit > page_cap
            # Cloudflare D1 executes each HTTP /raw call in autocommit mode without a
            # cross-request read snapshot, so limits above one page use the single-statement
            # index-covered bounded aggregate to preserve snapshot consistency.
            if multi_page and dialect_name == "cloudflare_d1":
                d1_bounded = (
                    select(SqlInboxItem.id)
                    .where(
                        SqlInboxItem.workspace_id == workspace_id,
                        SqlInboxItem.user_id == user_id,
                        SqlInboxItem.status == unread_code,
                    )
                    .order_by(SqlInboxItem.created_at.desc(), SqlInboxItem.id.desc())
                    .limit(limit)
                    .subquery()
                )
                with self._session("count_unread_inbox_items") as session:
                    return int(
                        session.execute(select(func.count()).select_from(d1_bounded)).scalar_one()
                    )
            # Keep multi-page counts inside one physical read snapshot:
            # - SQLite: begin sqlite3's DBAPI transaction explicitly (PRAGMA setup leaves
            #   SQLAlchemy's wrapper in_transaction while sqlite3 itself is not yet in one).
            # - PostgreSQL: REPEATABLE READ; CockroachDB: SERIALIZABLE; MySQL: REPEATABLE READ.
            if multi_page:
                release_shared_read_session(self._engine)
            session_maker = self._unshared_session if multi_page else self._session
            counted = 0
            cursor: tuple[int, str] | None = None
            with session_maker("count_unread_inbox_items") as session:
                if multi_page:
                    if dialect_name == "postgresql":
                        session.execute(
                            text("SET LOCAL TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                        )
                    elif dialect_name == "cockroachdb":
                        session.execute(text("SET LOCAL TRANSACTION ISOLATION LEVEL SERIALIZABLE"))
                    elif dialect_name == "sqlite":
                        raw_conn = session.connection().connection.dbapi_connection
                        if raw_conn is not None and not getattr(raw_conn, "in_transaction", False):
                            raw_conn.execute("BEGIN")
                while counted < limit:
                    page_limit = min(page_cap, limit - counted)
                    stmt = (
                        select(SqlInboxItem.created_at, SqlInboxItem.id)
                        .with_hint(
                            SqlInboxItem,
                            "FORCE INDEX (ix_inbox_items_user_status_created)",
                            dialect_name="mysql",
                        )
                        .where(
                            SqlInboxItem.workspace_id == workspace_id,
                            SqlInboxItem.user_id == user_id,
                            SqlInboxItem.status == unread_code,
                        )
                        .order_by(SqlInboxItem.created_at.desc(), SqlInboxItem.id.desc())
                        .limit(page_limit)
                    )
                    if cursor is not None:
                        stmt = stmt.where(
                            keyset_after(
                                dialect_name,
                                (SqlInboxItem.created_at, SqlInboxItem.id),
                                cursor,
                                descending=True,
                            )
                        )
                    page = list(session.execute(stmt).all())
                    counted += len(page)
                    if len(page) < page_limit:
                        break
                    cursor = (page[-1][0], page[-1][1])
            return counted

        bounded = (
            select(SqlInboxItem.id)
            .where(
                SqlInboxItem.workspace_id == current_workspace_id(),
                SqlInboxItem.user_id == user_id,
                SqlInboxItem.status == encode_inbox_item_status("unread"),
            )
            .limit(limit)
            .subquery()
        )
        with self._session("count_unread_inbox_items") as session:
            return int(session.execute(select(func.count()).select_from(bounded)).scalar_one())

    def mark_read_batch(
        self,
        user_id: str,
        *,
        agent_id: str | None = None,
        after: tuple[int, str] | None = None,
        limit: int,
        dismiss: bool = False,
        newer_than: tuple[int, str] | None = None,
        now: int | None = None,
    ) -> MarkReadBatch:
        """See base class.

        Mark-read mode: one bounded seek over the owner's unread range of
        ``ix_inbox_items_user_status_created``. Dismiss mode: one bounded,
        cursor-bounded page over ``ix_inbox_items_user_created`` (immutable
        ordering keys, so no status flip can be missed), filtering open
        statuses and the agent within the page and advancing the cursor over
        every scanned row, closed ones included. Two safeguards: the write's
        open-status condition preserves an item resolved meanwhile, and the
        row lock protects the feedback read into the dismissal envelope.
        """

        def write(session: Session) -> MarkReadBatch:
            require_active_account(session, user_id)
            if not dismiss:
                ids, next_cursor = self._mark_unread_read_batch(
                    session, user_id, agent_id=agent_id, after=after, limit=limit
                )
                return MarkReadBatch(ids=ids, next_cursor=next_cursor, first_cursor=None)
            # Dismiss mode: one bounded walk over the owner/creation index.
            # A narrow projection keeps unused content envelopes undecoded.
            stmt = select(
                SqlInboxItem.id,
                SqlInboxItem.created_at,
                SqlInboxItem.agent_id,
                SqlInboxItem.status,
                SqlInboxItem.resolution,
            ).where(
                SqlInboxItem.workspace_id == current_workspace_id(),
                SqlInboxItem.user_id == user_id,
            )
            if after is not None:
                stmt = stmt.where(
                    keyset_after(
                        self._engine.dialect.name,
                        (SqlInboxItem.created_at, SqlInboxItem.id),
                        after,
                        descending=True,
                    )
                )
            if newer_than is not None:
                stmt = stmt.where(
                    keyset_after(
                        self._engine.dialect.name,
                        (SqlInboxItem.created_at, SqlInboxItem.id),
                        newer_than,
                    )
                )
            stmt = (
                stmt.order_by(SqlInboxItem.created_at.desc(), SqlInboxItem.id.desc())
                .limit(limit + 1)
                .with_for_update()
            )
            scanned = session.execute(stmt).all()
            batch = scanned[:limit]
            open_codes = _OPEN_STATUS_CODES
            ids = [
                row.id
                for row in batch
                if row.status in open_codes and (agent_id is None or row.agent_id == agent_id)
            ]
            if ids:
                # One UPDATE per batch; CASE preserves feedback using the
                # column's envelope type.
                resolved_at = now if now is not None else now_epoch()
                resolution_type = SqlInboxItem.__table__.c.resolution.type
                whens = [
                    (
                        SqlInboxItem.id == row.id,
                        bindparam(
                            f"dismissal_envelope_{position}",
                            _resolution_envelope("not_now", None, _answer(row.resolution)[2]),
                            type_=resolution_type,
                        ),
                    )
                    for position, row in enumerate(batch)
                    if row.id in ids
                ]
                session.execute(
                    sql_update(SqlInboxItem)
                    .where(
                        SqlInboxItem.workspace_id == current_workspace_id(),
                        SqlInboxItem.id.in_(ids),
                        SqlInboxItem.user_id == user_id,
                        # Re-checked in the write: an item resolved between
                        # the read and this update keeps its resolution.
                        SqlInboxItem.status.in_(open_codes),
                    )
                    .values(
                        status=encode_inbox_item_status("dismissed"),
                        resolved_at=resolved_at,
                        resolution=case(*whens),
                    )
                    .execution_options(synchronize_session=False)
                )
            # Advance over closed rows too; first_cursor records the top of
            # a fresh walk.
            next_cursor = (batch[-1].created_at, batch[-1].id) if len(scanned) > limit else None
            first_cursor = (
                (scanned[0].created_at, scanned[0].id) if after is None and scanned else None
            )
            return MarkReadBatch(ids=ids, next_cursor=next_cursor, first_cursor=first_cursor)

        return run_write_transaction(self._session_immediate, "mark_inbox_items_read", write)

    def _mark_unread_read_batch(
        self,
        session: Session,
        user_id: str,
        *,
        agent_id: str | None,
        after: tuple[int, str] | None,
        limit: int,
    ) -> tuple[list[str], tuple[int, str] | None]:
        """Mark one bounded batch of the owner's unread items, newest first,
        marking read the rows the given agent posted (all of them when
        ``agent_id`` is ``None``)."""
        unread = encode_inbox_item_status("unread")
        stmt = select(SqlInboxItem.id, SqlInboxItem.created_at, SqlInboxItem.agent_id).where(
            SqlInboxItem.workspace_id == current_workspace_id(),
            SqlInboxItem.user_id == user_id,
            SqlInboxItem.status == unread,
        )
        if after is not None:
            stmt = stmt.where(self._before_cursor(after))
        stmt = (
            stmt.order_by(SqlInboxItem.created_at.desc(), SqlInboxItem.id.desc())
            .limit(limit + 1)
            .with_for_update()
        )
        rows = session.execute(stmt).all()
        read = rows[:limit]
        ids = [row.id for row in read if agent_id is None or row.agent_id == agent_id]
        if ids:
            session.execute(
                sql_update(SqlInboxItem)
                .where(
                    SqlInboxItem.workspace_id == current_workspace_id(),
                    SqlInboxItem.id.in_(ids),
                    SqlInboxItem.user_id == user_id,
                    SqlInboxItem.status == unread,
                )
                .values(status=encode_inbox_item_status("read"))
                .execution_options(synchronize_session=False)
            )
        next_cursor = (read[-1].created_at, read[-1].id) if len(rows) > limit else None
        return ids, next_cursor

    def withdraw(
        self, item_id: str, user_id: str, *, source_session_id: str, now: int
    ) -> tuple[InboxItem, bool] | None:
        """See base class."""

        def write(session: Session) -> tuple[InboxItem, bool] | None:
            require_active_account(session, user_id)
            row = self._owned_row(session, item_id, user_id, for_update=True)
            if (
                row is None
                or row.source_session_id != source_session_id
                or is_server_card_key(row.dedupe_key)
            ):
                return None
            if row.status not in _OPEN_STATUS_CODES:
                return _to_entity(row), False
            row.status = encode_inbox_item_status("dismissed")
            row.resolution = _resolution_envelope("withdrawn", None, _answer(row.resolution)[2])
            row.resolved_at = now
            return _to_entity(row), True

        return run_write_transaction(self._session_immediate, "withdraw_inbox_item", write)

    def update(
        self,
        item_id: str,
        user_id: str,
        *,
        status: str | None = None,
        resolution: str | None = None,
        resolution_action: int | None = None,
        feedback_text: str | None = None,
        now: int,
    ) -> InboxItem | None:
        """See base class."""

        def write(session: Session) -> InboxItem | None:
            require_active_account(session, user_id)
            row = self._owned_row(session, item_id, user_id, for_update=True)
            if row is None:
                return None
            reason, action, text = _answer(row.resolution)
            # A read or unread mark never reopens a resolved item; only a
            # resolution of "none" does, and it sets the status itself.
            if status is not None and (resolution is not None or row.status in _OPEN_STATUS_CODES):
                row.status = encode_inbox_item_status(status)
            if resolution is not None:
                reason, action = resolution, resolution_action
                if resolution != "none":
                    row.resolved_at = now
            if feedback_text is not None:
                text = feedback_text
            row.resolution = _resolution_envelope(reason, action, text)
            session.flush()
            return _to_entity(row)

        return _sized(
            lambda: run_write_transaction(self._session_immediate, "update_inbox_item", write)
        )
