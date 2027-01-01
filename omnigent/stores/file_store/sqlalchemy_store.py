"""SQLAlchemy-backed file store."""

from __future__ import annotations

import builtins
import json
from typing import Any

from sqlalchemy import Engine, asc, delete, desc, func, select
from sqlalchemy.orm import Session, load_only
from sqlalchemy.sql.elements import ColumnElement

from omnigent.db.db_models import SqlFile, Uuid16, current_workspace_id, normalize_uuid
from omnigent.db.keyset import keyset_after
from omnigent.db.query_context import query_name_scope
from omnigent.db.utils import (
    SchemaPolicy,
    generate_file_id,
    get_or_create_engine,
    make_named_managed_session_maker,
    now_epoch,
    run_write_transaction,
    schema_options,
)
from omnigent.entities import PagedList, StoredFile
from omnigent.server.feature_flags import bounded_store_reads_p2_enabled
from omnigent.stores.file_store import FileStore


def _to_entity(row: SqlFile) -> StoredFile:
    """
    Convert a :class:`SqlFile` ORM row to a :class:`StoredFile` entity.

    :param row: The SQLAlchemy ORM row to convert.
    :returns: A :class:`StoredFile` dataclass instance.
    """
    return StoredFile(
        id=row.id,
        created_at=row.created_at,
        filename=row.filename,
        bytes=row.bytes,
        content_type=row.content_type,
        session_id=row.session_id,
        blob_key=row.blob_key,
        source_metadata=(
            json.loads(row.source_metadata) if row.source_metadata is not None else None
        ),
    )


def _effective_blob_key(row: SqlFile) -> str:
    """Artifact-store key for *row*'s bytes: ``blob_key`` or ``id`` if NULL."""
    return row.blob_key if row.blob_key is not None else row.id


def _delete_rows_returning_orphans(
    session: Session,
    rows: builtins.list[SqlFile],
    *,
    session_id: str | None = None,
    batch_limit: int | None = None,
) -> builtins.list[str]:
    """Delete *rows* (or a session's rows in bounded batches) and return orphaned blob keys."""
    workspace_id = current_workspace_id()
    if session_id is not None and batch_limit is not None:
        dialect_name = session.bind.dialect.name if session.bind is not None else ""
        blob_keys: set[str] = set()
        after_cursor: tuple[int, str] | None = None
        while True:
            stmt = (
                select(SqlFile.id, SqlFile.blob_key, SqlFile.created_at)
                .with_hint(
                    SqlFile,
                    "FORCE INDEX (ix_files_session_id_created_at)",
                    dialect_name="mysql",
                )
                .where(
                    SqlFile.workspace_id == workspace_id,
                    SqlFile.session_id == session_id,
                )
                .order_by(asc(SqlFile.created_at), asc(SqlFile.id))
                .limit(batch_limit)
            )
            if after_cursor is not None:
                stmt = stmt.where(
                    keyset_after(dialect_name, (SqlFile.created_at, SqlFile.id), after_cursor)
                )
            with query_name_scope("omnigent.file_store.list_session_files_for_delete"):
                batch = list(session.execute(stmt).all())
            if not batch:
                break
            file_ids = sorted(row_id for row_id, _, _ in batch)
            for row_id, blob_key, _ in batch:
                blob_keys.add(blob_key if blob_key is not None else row_id)
            session.execute(
                delete(SqlFile)
                .prefix_with("/*+ INDEX(files PRIMARY) */", dialect="mysql")
                .where(
                    SqlFile.workspace_id == workspace_id,
                    SqlFile.id.in_(file_ids),
                )
            )
            if len(batch) < batch_limit:
                break
            after_cursor = (batch[-1][2], batch[-1][0])
        session.flush()
    else:
        blob_keys = {_effective_blob_key(row) for row in rows}
        for row in rows:
            session.delete(row)
        session.flush()
    orphaned: builtins.list[str] = []
    for blob_key in blob_keys:
        with query_name_scope("omnigent.file_store.count_blob_key_refs"):
            still_referenced = session.execute(
                select(SqlFile.id)
                .where(
                    SqlFile.workspace_id == workspace_id,
                    func.coalesce(SqlFile.blob_key, SqlFile.id, type_=Uuid16())
                    == normalize_uuid(blob_key),
                )
                .limit(1)
            ).first()
        if still_referenced is None:
            orphaned.append(blob_key)
    return orphaned


def merge_file_metadata(
    session: Session,
    file_id: str,
    session_id: str,
    key: str,
    changes: dict[str, Any],
    *,
    max_bytes: int,
) -> StoredFile | None:
    """Merge metadata in the caller's transaction after a locked scope check."""
    with query_name_scope("omnigent.file_store.lock_file_by_id"):
        row = session.scalar(
            select(SqlFile)
            .where(
                SqlFile.workspace_id == current_workspace_id(),
                SqlFile.id == file_id,
                SqlFile.session_id == normalize_uuid(session_id),
            )
            .with_for_update()
        )
    if row is None or row.session_id != normalize_uuid(session_id):
        return None
    metadata = json.loads(row.source_metadata) if row.source_metadata else {}
    nested = metadata.get(key)
    merged = dict(nested) if isinstance(nested, dict) else {}
    merged.update(changes)
    metadata[key] = {name: value for name, value in merged.items() if value is not None}
    encoded = json.dumps(metadata)
    if len(encoded.encode("utf-8")) > max_bytes:
        raise ValueError("The file's metadata is too large to store")
    row.source_metadata = encoded
    return _to_entity(row)


class SqlAlchemyFileStore(FileStore):
    """
    SQLAlchemy-backed implementation of :class:`FileStore`.

    Persists file metadata in a relational database via
    SQLAlchemy ORM.
    """

    def __init__(self, storage_location: str, *, schema_policy: SchemaPolicy = "create") -> None:
        """
        Initialize the SQLAlchemy file store.

        :param storage_location: SQLAlchemy database URI,
            e.g. ``"sqlite:///files.db"``.
        """
        super().__init__(storage_location)
        self._engine = get_or_create_engine(storage_location, **schema_options(schema_policy))
        self._session = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.file_store",
        )
        self._session_immediate = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.file_store",
            immediate=True,
        )

    @property
    def transaction_engine(self) -> Engine:
        """Expose the engine for coordinated writes to core file rows."""
        return self._engine

    def create(
        self,
        filename: str,
        bytes: int,
        content_type: str | None = None,
        session_id: str | None = None,
        file_id: str | None = None,
        blob_key: str | None = None,
        source_metadata: dict[str, Any] | None = None,
    ) -> StoredFile:
        """
        Record a new file in the database.

        :param filename: Original filename.
        :param bytes: File size in bytes.
        :param content_type: MIME type.
        :param session_id: Owning session id, or ``None`` for
            global files.
        :param file_id: Caller-chosen id (a fork pre-allocates ids for
            the file copies it creates), or ``None`` to generate one.
        :param blob_key: Artifact-store key for the row's bytes. A fork
            passes the source row's blob so the copy shares the bytes;
            ``None`` (default) points the row at its own ``file_id`` — an
            independent blob the uploader is expected to ``put`` there.
        :param source_metadata: Opaque JSON-able dict of metadata about
            the original upload before any server-side transform, or
            ``None`` when there is nothing to record.
        :returns: The newly created :class:`StoredFile`.
        """
        file_id = file_id if file_id is not None else generate_file_id()
        # New rows always store an explicit blob_key so the shared-blob
        # reference count is a plain equality (no COALESCE needed for them);
        # only pre-migration rows carry NULL and fall back to id on read.
        blob_key = blob_key if blob_key is not None else file_id
        created_at = now_epoch()
        encoded_metadata = json.dumps(source_metadata) if source_metadata is not None else None

        def write(session: Session) -> StoredFile:
            row = SqlFile(
                id=file_id,
                created_at=created_at,
                filename=filename,
                bytes=bytes,
                content_type=content_type,
                session_id=session_id,
                blob_key=blob_key,
                source_metadata=encoded_metadata,
            )
            session.add(row)
            return _to_entity(row)

        return run_write_transaction(self._session_immediate, "insert_file", write)

    def is_blob_key_orphaned(self, blob_key: str) -> bool:
        """
        Whether no file row references *blob_key* any more.

        A blob is shared when a fork copies a row without copying the bytes,
        so the artifact-store blob may only be deleted once the last file row
        pointing at it is gone. Callers delete the row first, then check this
        before removing the blob.

        :param blob_key: The artifact-store key to test, e.g. an
            :func:`_effective_blob_key` value.
        :returns: ``True`` when the blob is safe to delete (no referrers).
        """
        with self._session("count_blob_key_refs") as session:
            row = session.execute(
                select(SqlFile.id)
                .where(
                    SqlFile.workspace_id == current_workspace_id(),
                    # id/blob_key are Uuid16 (binary); type the COALESCE so the
                    # bound value is encoded the same way, not compared as text.
                    func.coalesce(SqlFile.blob_key, SqlFile.id, type_=Uuid16())
                    == normalize_uuid(blob_key),
                )
                .limit(1)
            ).first()
            return row is None

    def get(
        self,
        file_id: str,
        session_id: str | None = None,
    ) -> StoredFile | None:
        """
        Fetch file metadata by ID.

        When ``session_id`` is set, only returns the file if it
        belongs to that session.

        :param file_id: Unique file identifier.
        :param session_id: If set, verify ownership.
        :returns: The :class:`StoredFile` if found, otherwise
            ``None``.
        """
        with self._session("select_file_by_id") as session:
            row = session.get(SqlFile, (current_workspace_id(), file_id))
            if row is None:
                return None
            if session_id is not None and row.session_id != normalize_uuid(session_id):
                return None
            return _to_entity(row)

    def list(
        self,
        session_id: str,
        limit: int = 20,
        after: str | None = None,
        before: str | None = None,
        order: str = "desc",
        include_unscoped: bool = False,
    ) -> PagedList[StoredFile]:
        """
        List a session's files with cursor-based pagination.

        Always scoped to ``session_id`` — the query filters on it, so
        it is served by ``ix_files_session_id_created_at``. With
        ``include_unscoped`` the session's files and the global ones are read
        as two index-ordered pages and merged, since an ``OR`` of the two
        index ranges would have to sort every match before the limit.

        :param session_id: Owning session whose files to list.
        :param limit: Maximum number of files to return.
        :param after: Cursor file ID for forward pagination.
        :param before: Cursor file ID for backward pagination.
        :param order: Sort direction, ``"desc"`` or ``"asc"``.
        :param include_unscoped: When ``True``, also return global
            files (``session_id IS NULL``).
        :returns: A :class:`PagedList` of :class:`StoredFile`.
        """
        with self._session("list_files") as session:
            is_desc = order == "desc"
            sort_fn = desc if is_desc else asc
            cursor_predicates: builtins.list[ColumnElement[bool]] = []
            for cursor_id, descending in ((after, is_desc), (before, not is_desc)):
                if not cursor_id:
                    continue
                cursor = session.get(
                    SqlFile,
                    (current_workspace_id(), cursor_id),
                    options=[load_only(SqlFile.id, SqlFile.created_at)],
                )
                if cursor is None:
                    return PagedList(data=[], first_id=None, last_id=None, has_more=False)
                cursor_predicates.append(
                    keyset_after(
                        self._engine.dialect.name,
                        (SqlFile.created_at, SqlFile.id),
                        (cursor.created_at, cursor.id),
                        descending=descending,
                    )
                )
            owner_predicates = [SqlFile.session_id == session_id]
            if include_unscoped:
                owner_predicates.append(SqlFile.session_id.is_(None))
            rows: builtins.list[SqlFile] = []
            for owner_predicate in owner_predicates:
                stmt = (
                    select(SqlFile)
                    .where(
                        SqlFile.workspace_id == current_workspace_id(),
                        owner_predicate,
                        *cursor_predicates,
                    )
                    .order_by(sort_fn(SqlFile.created_at), sort_fn(SqlFile.id))
                    .limit(limit + 1)
                )
                rows.extend(session.execute(stmt).scalars().all())
            # ids are unique lowercase hex, so this matches the SQL byte order.
            rows.sort(key=lambda row: (row.created_at, row.id), reverse=is_desc)
            has_more = len(rows) > limit
            entities = [_to_entity(r) for r in rows[:limit]]
            return PagedList(
                data=entities,
                first_id=entities[0].id if entities else None,
                last_id=entities[-1].id if entities else None,
                has_more=has_more,
            )

    def delete(
        self,
        file_id: str,
        session_id: str | None = None,
    ) -> bool:
        """
        Delete file metadata by ID.

        When ``session_id`` is set, only deletes if the file
        belongs to that session.

        :param file_id: Unique file identifier.
        :param session_id: If set, verify ownership.
        :returns: ``True`` if deleted, ``False`` otherwise.
        """

        def write(session: Session) -> bool:
            with query_name_scope("omnigent.file_store.select_file_by_id"):
                row = session.get(SqlFile, (current_workspace_id(), file_id))
            if not row:
                return False
            if session_id is not None and row.session_id != normalize_uuid(session_id):
                return False
            session.delete(row)
            return True

        return run_write_transaction(self._session_immediate, "delete_file", write)

    def delete_all_for_session(self, session_id: str) -> builtins.list[str]:
        """
        Delete all file metadata for a session.

        Because a fork copy can share a blob (its ``blob_key`` points at
        another session's row), the deleted rows' blobs may still be
        referenced elsewhere. This returns only the blob keys that became
        **orphaned** — the caller deletes exactly those artifact bytes, so a
        fork's shared blob survives its source session's deletion.

        :param session_id: Owning session/conversation id.
        :returns: The now-orphaned artifact-store keys to clean up.
        """

        def write(session: Session) -> builtins.list[str]:
            if bounded_store_reads_p2_enabled():
                # D1 caps binds at 100 (workspace_id + <=99 file IDs).
                batch_limit = 99 if self._engine.dialect.name == "cloudflare_d1" else 200
                return _delete_rows_returning_orphans(
                    session, [], session_id=session_id, batch_limit=batch_limit
                )

            stmt = select(SqlFile).where(
                SqlFile.workspace_id == current_workspace_id(),
                SqlFile.session_id == session_id,
            )
            with query_name_scope("omnigent.file_store.list_session_files_for_delete"):
                rows = list(session.execute(stmt).scalars().all())
            return _delete_rows_returning_orphans(session, rows)

        return run_write_transaction(self._session_immediate, "delete_session_files", write)

    def delete_session_files_batch(
        self, session_id: str, *, limit: int
    ) -> tuple[int, builtins.list[str]]:
        """
        Delete up to *limit* of a session's file rows, oldest first, in one transaction.

        Reads them through the session/creation-time index, so each call
        examines at most *limit* of the session's rows.

        :param session_id: Owning session/conversation id.
        :param limit: Most rows to delete, e.g. ``100``.
        :returns: The number of rows deleted and their blob keys.
        """
        if limit <= 0:
            raise ValueError("limit must be positive")

        def write(session: Session) -> tuple[int, builtins.list[str]]:
            stmt = (
                select(SqlFile)
                .where(
                    SqlFile.workspace_id == current_workspace_id(),
                    SqlFile.session_id == session_id,
                )
                .order_by(asc(SqlFile.created_at), asc(SqlFile.id))
                .limit(limit)
            )
            with query_name_scope("omnigent.file_store.list_session_files_batch_for_delete"):
                rows = list(session.execute(stmt).scalars().all())
            blob_keys = sorted({_effective_blob_key(row) for row in rows})
            for row in rows:
                session.delete(row)
            return len(rows), blob_keys

        return run_write_transaction(self._session_immediate, "delete_session_files_batch", write)
