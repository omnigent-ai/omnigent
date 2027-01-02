"""SQLAlchemy-backed comments store."""

from __future__ import annotations

import json
import uuid

from sqlalchemy import Engine, delete, func, select
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlComment, current_workspace_id
from omnigent.db.enum_codecs import decode_comment_status, encode_comment_status
from omnigent.db.keyset import keyset_after
from omnigent.db.utils import (
    SchemaPolicy,
    get_or_create_engine,
    make_named_managed_session_maker,
    now_epoch_us,
    release_shared_read_session,
    run_write_transaction,
    schema_options,
)
from omnigent.entities import Comment, CommentsFingerprint
from omnigent.entities.comment import PullRequestCommentAnchor
from omnigent.server.feature_flags import bounded_store_reads_p1_enabled
from omnigent.stores.comment_store import (
    MAX_COMMENT_PAGE_SIZE,
    CommentStore,
    serialize_comment_anchor,
)

# Primary-key page size for bounded ``list_for_conversation`` reads.
_LIST_COMMENTS_PAGE_SIZE = 500


def _to_entity(row: SqlComment) -> Comment:
    """Convert a :class:`SqlComment` ORM row to a :class:`Comment`.

    :param row: The SQLAlchemy ORM row to convert.
    :returns: A :class:`Comment` dataclass instance.
    """
    return Comment(
        id=row.id,
        conversation_id=row.conversation_id,
        path=row.path,
        start_index=row.start_index,
        end_index=row.end_index,
        body=row.body,
        status=decode_comment_status(row.status),
        created_at=row.created_at,
        updated_at=row.updated_at,
        anchor_content=row.anchor_content,
        created_by=row.created_by,
        anchor_metadata=PullRequestCommentAnchor(**json.loads(row.anchor_metadata))
        if row.anchor_metadata
        else None,
    )


def add_comment_in_session(
    session: Session,
    *,
    comment_id: str,
    created_us: int,
    conversation_id: str,
    path: str,
    body: str,
    start_index: int,
    end_index: int,
    anchor_content: str | None,
    created_by: str | None,
    serialized_anchor: str | None,
) -> Comment:
    """Insert a comment using the caller's managed transaction."""
    row = SqlComment(
        id=comment_id,
        conversation_id=conversation_id,
        path=path,
        start_index=start_index,
        end_index=end_index,
        body=body,
        status=encode_comment_status("draft"),
        created_at=created_us // 1_000_000,
        updated_at=created_us,
        anchor_content=anchor_content,
        created_by=created_by,
        anchor_metadata=serialized_anchor,
    )
    session.add(row)
    return _to_entity(row)


def update_comment_in_session(
    session: Session,
    comment_id: str,
    conversation_id: str,
    *,
    status: str | None,
    body: str | None,
    updated_at: int | None,
) -> Comment | None:
    """Update a comment using the caller's managed transaction."""
    row = session.get(SqlComment, (current_workspace_id(), conversation_id, comment_id))
    if row is None:
        return None
    if status is not None:
        row.status = encode_comment_status(status)
    if body is not None:
        row.body = body
    if updated_at is not None:
        row.updated_at = updated_at
    return _to_entity(row)


class SqlAlchemyCommentStore(CommentStore):
    """SQLAlchemy-backed implementation of :class:`CommentStore`.

    Persists comments in a relational database via SQLAlchemy ORM.
    All write operations are wrapped in managed sessions that
    auto-commit on success.
    """

    def __init__(self, storage_location: str, *, schema_policy: SchemaPolicy = "create") -> None:
        """Initialize the SQLAlchemy comments store.

        :param storage_location: SQLAlchemy database URI,
            e.g. ``"sqlite:///omnigent.db"``.
        """
        super().__init__(storage_location)
        self._engine = get_or_create_engine(storage_location, **schema_options(schema_policy))
        self._session = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.comment_store",
        )
        self._unshared_session = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.comment_store",
            reuse_shared_reads=False,
        )
        self._session_immediate = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.comment_store",
            immediate=True,
        )

    @property
    def transaction_engine(self) -> Engine:
        """Expose the engine for coordinated writes to core comment rows."""
        return self._engine

    def get(self, comment_id: str, conversation_id: str) -> Comment | None:
        """Fetch a single comment by id, scoped to a conversation. See base class for contract."""
        with self._session("select_comment_by_id") as session:
            # conversation_id is part of the PK, so the lookup itself enforces
            # the conversation scoping — a wrong conversation simply misses.
            row = session.get(SqlComment, (current_workspace_id(), conversation_id, comment_id))
            if row is None:
                return None
            return _to_entity(row)

    def add(
        self,
        conversation_id: str,
        path: str,
        body: str,
        start_index: int,
        end_index: int,
        anchor_content: str | None = None,
        created_by: str | None = None,
        anchor_metadata: PullRequestCommentAnchor | None = None,
    ) -> Comment:
        """Create and persist a new comment. See base class for contract."""
        # One clock read for both timestamps so a never-edited comment's
        # updated_at (µs, fingerprint precision) and created_at (seconds,
        # display) describe the same instant — the invariant the migration
        # backfill (created_at * 1e6) and docs rely on.
        created_us = now_epoch_us()
        comment_id = uuid.uuid4().hex
        serialized_anchor = serialize_comment_anchor(anchor_metadata)

        def write(session: Session) -> Comment:
            return add_comment_in_session(
                session,
                comment_id=comment_id,
                created_us=created_us,
                conversation_id=conversation_id,
                path=path,
                body=body,
                start_index=start_index,
                end_index=end_index,
                anchor_content=anchor_content,
                created_by=created_by,
                serialized_anchor=serialized_anchor,
            )

        return run_write_transaction(self._session_immediate, "insert_comment", write)

    def list_for_conversation(
        self,
        conversation_id: str,
        path: str | None = None,
    ) -> list[Comment]:
        """Return comments for a conversation. See base class for contract."""
        if bounded_store_reads_p1_enabled():
            workspace_id = current_workspace_id()
            dialect_name = self._engine.dialect.name
            release_shared_read_session(self._engine)
            matched: list[Comment] = []
            after_id: str | None = None
            while True:
                if path is not None:
                    path_stmt = (
                        select(SqlComment, (SqlComment.path == path).label("path_matches"))
                        .with_hint(SqlComment, "FORCE INDEX (PRIMARY)", dialect_name="mysql")
                        .where(
                            SqlComment.workspace_id == workspace_id,
                            SqlComment.conversation_id == conversation_id,
                        )
                    )
                    if after_id is not None:
                        path_stmt = path_stmt.where(
                            keyset_after(dialect_name, (SqlComment.id,), (after_id,))
                        )
                    path_stmt = path_stmt.order_by(SqlComment.id.asc()).limit(
                        _LIST_COMMENTS_PAGE_SIZE
                    )
                    with self._unshared_session("list_comments") as session:
                        page_pairs = list(session.execute(path_stmt).all())
                    for row, path_matches in page_pairs:
                        if path_matches:
                            matched.append(_to_entity(row))
                    if len(page_pairs) < _LIST_COMMENTS_PAGE_SIZE:
                        break
                    after_id = page_pairs[-1][0].id
                else:
                    plain_stmt = (
                        select(SqlComment)
                        .with_hint(SqlComment, "FORCE INDEX (PRIMARY)", dialect_name="mysql")
                        .where(
                            SqlComment.workspace_id == workspace_id,
                            SqlComment.conversation_id == conversation_id,
                        )
                    )
                    if after_id is not None:
                        plain_stmt = plain_stmt.where(
                            keyset_after(dialect_name, (SqlComment.id,), (after_id,))
                        )
                    plain_stmt = plain_stmt.order_by(SqlComment.id.asc()).limit(
                        _LIST_COMMENTS_PAGE_SIZE
                    )
                    with self._unshared_session("list_comments") as session:
                        page_rows = list(session.execute(plain_stmt).scalars().all())
                    matched.extend(_to_entity(row) for row in page_rows)
                    if len(page_rows) < _LIST_COMMENTS_PAGE_SIZE:
                        break
                    after_id = page_rows[-1].id
            # Rows already arrive in SQL ``id`` order (including D1 base64 text order),
            # so a stable sort on ``created_at`` alone preserves exact SQL tie-breaking.
            matched.sort(key=lambda comment: comment.created_at)
            return matched

        stmt = select(SqlComment).where(
            SqlComment.workspace_id == current_workspace_id(),
            SqlComment.conversation_id == conversation_id,
        )
        if path is not None:
            stmt = stmt.where(SqlComment.path == path)
        # created_at is seconds-granular; id breaks same-second ties so the
        # listing has a stable, deterministic order.
        stmt = stmt.order_by(SqlComment.created_at, SqlComment.id)
        with self._session("list_comments") as session:
            rows = list(session.execute(stmt).scalars().all())
            return [_to_entity(r) for r in rows]

    def list_page(
        self,
        conversation_id: str,
        *,
        limit: int = MAX_COMMENT_PAGE_SIZE,
        after_id: str | None = None,
    ) -> tuple[list[Comment], str | None]:
        """Read a bounded session page. See base class for contract."""
        if not 1 <= limit <= MAX_COMMENT_PAGE_SIZE:
            raise ValueError(f"limit must be between 1 and {MAX_COMMENT_PAGE_SIZE}")
        stmt = select(SqlComment).where(
            SqlComment.workspace_id == current_workspace_id(),
            SqlComment.conversation_id == conversation_id,
        )
        if after_id is not None:
            stmt = stmt.where(SqlComment.id > after_id)
        # The workspace/conversation/id primary key supports this range and order.
        stmt = stmt.order_by(SqlComment.id).limit(limit + 1)
        with self._session("list_comment_page") as session:
            rows = list(session.execute(stmt).scalars().all())
            page = rows[:limit]
            next_cursor = page[-1].id if len(rows) > limit else None
            return [_to_entity(row) for row in page], next_cursor

    def update_comment(
        self,
        comment_id: str,
        conversation_id: str,
        *,
        status: str | None = None,
        body: str | None = None,
    ) -> Comment | None:
        """Update a comment's fields, scoped to a conversation. See base class for contract."""
        updated_at = now_epoch_us() if status is not None or body is not None else None

        def write(session: Session) -> Comment | None:
            return update_comment_in_session(
                session,
                comment_id,
                conversation_id,
                status=status,
                body=body,
                updated_at=updated_at,
            )

        return run_write_transaction(self._session_immediate, "update_comment", write)

    def delete(self, comment_id: str, conversation_id: str) -> Comment | None:
        """Delete a single comment by id, scoped to a conversation. See base class for contract."""

        def write(session: Session) -> Comment | None:
            row = session.get(SqlComment, (current_workspace_id(), conversation_id, comment_id))
            if row is None:
                return None
            entity = _to_entity(row)
            session.delete(row)
            return entity

        return run_write_transaction(self._session_immediate, "delete_comment", write)

    def get_comments_fingerprints(
        self, conversation_ids: list[str]
    ) -> dict[str, CommentsFingerprint]:
        """Return per-conversation comment fingerprints. See base class for contract."""
        if not conversation_ids:
            return {}
        stmt = (
            select(
                SqlComment.conversation_id,
                func.count(SqlComment.id),
                func.max(SqlComment.updated_at),
            )
            .where(
                SqlComment.workspace_id == current_workspace_id(),
                SqlComment.conversation_id.in_(conversation_ids),
            )
            .group_by(SqlComment.conversation_id)
        )
        with self._session("select_comment_fingerprints") as session:
            return {
                conversation_id: CommentsFingerprint(count=count, last_updated_at=last_updated)
                for conversation_id, count, last_updated in session.execute(stmt)
            }

    def delete_conversation_batch(self, conversation_id: str, *, limit: int) -> int:
        """Delete a bounded batch of a conversation's comments. See base class for contract."""
        if not 1 <= limit <= MAX_COMMENT_PAGE_SIZE:
            raise ValueError(f"limit must be between 1 and {MAX_COMMENT_PAGE_SIZE}")
        workspace_id = current_workspace_id()

        def write(session: Session) -> int:
            # The workspace/conversation/id primary key bounds this read to *limit* rows.
            ids = list(
                session.execute(
                    select(SqlComment.id)
                    .where(
                        SqlComment.workspace_id == workspace_id,
                        SqlComment.conversation_id == conversation_id,
                    )
                    .order_by(SqlComment.id)
                    .limit(limit)
                ).scalars()
            )
            if ids:
                session.execute(
                    delete(SqlComment).where(
                        SqlComment.workspace_id == workspace_id,
                        SqlComment.conversation_id == conversation_id,
                        SqlComment.id.in_(ids),
                    )
                )
            return len(ids)

        return run_write_transaction(
            self._session_immediate, "delete_conversation_comment_batch", write
        )

    def remove_conversation(self, conversation_id: str) -> None:
        """Delete all comments for a conversation. See base class for contract."""
        stmt = delete(SqlComment).where(
            SqlComment.workspace_id == current_workspace_id(),
            SqlComment.conversation_id == conversation_id,
        )

        def write(session: Session) -> None:
            session.execute(stmt)

        run_write_transaction(self._session_immediate, "delete_conversation_comments", write)
