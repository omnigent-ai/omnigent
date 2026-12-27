"""Durable publication and cleanup of project files in the core files table."""

from __future__ import annotations

import json
import logging
import threading
import uuid
from collections.abc import Callable
from typing import Any, TypeVar

from sqlalchemy import select
from sqlalchemy.orm import Session

from omnigent.db.db_models import MAX_STORED_VALUE_BYTES, SqlFile, SqlProject, current_workspace_id
from omnigent.db.utils import (
    generate_file_id,
    get_or_create_engine,
    make_named_managed_session_maker,
    now_epoch,
    run_write_transaction,
)
from omnigent.entities import StoredFile
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.stores.artifact_store import ArtifactStore
from omnigent.stores.file_store import FileStore
from omnigent.stores.file_store.sqlalchemy_store import _effective_blob_key, _to_entity
from omnigent.stores.project_store import FACTORY_CONFIG_KEY, PROJECT_FILES_DELETING
from omnigent.stores.project_store.sqlalchemy_store import (
    decode_config,
    encode_config,
    lock_project,
    require_project_empty,
)

_T = TypeVar("_T")

FILES_NAMESPACE = uuid.UUID("5d0c7f3e-2b8a-4e61-9a47-0c2f6b1d8e93")
FILES_DELETING = PROJECT_FILES_DELETING
RECOVERY_BATCH = 10
PENDING_TTL_SECONDS = 3600
_logger = logging.getLogger(__name__)


def scope(project_id: str, state: str = "active") -> str:
    project_id = uuid.UUID(project_id).hex
    name = project_id if state == "active" else f"{project_id}:{state}"
    return uuid.uuid5(FILES_NAMESPACE, name).hex


def is_link(stored: StoredFile) -> bool:
    """Whether this record represents a saved link with no owned blob."""
    fields = (stored.source_metadata or {}).get("factory")
    return isinstance(fields, dict) and fields.get("type") == "link"


def supported(file_store: FileStore | None, project_storage_location: str) -> bool:
    """Require the same managed engine for project and file transitions."""
    engine = getattr(file_store, "transaction_engine", None)
    return engine is not None and engine is get_or_create_engine(project_storage_location)


def _conflict() -> OmnigentError:
    return OmnigentError(
        "Project files are being removed; retry deletion", code=ErrorCode.CONFLICT
    )


def _project(session: Session, project_id: str) -> SqlProject:
    row = session.get(SqlProject, (current_workspace_id(), project_id), with_for_update=True)
    if row is None:
        raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
    settings = decode_config(row.config).get(FACTORY_CONFIG_KEY, {})
    if isinstance(settings, dict) and settings.get(FILES_DELETING):
        raise _conflict()
    return row


class FactoryFileLifecycle:
    """Own fresh blobs per Factory file, with durable publication and deletion.

    Producers must not alias these blobs; shared session files use the core store.
    """

    def __init__(self, file_store: FileStore | None, project_storage_location: str) -> None:
        if not supported(file_store, project_storage_location):
            raise OmnigentError(
                "This server doesn't keep project files", code=ErrorCode.INVALID_INPUT
            )
        assert file_store is not None
        engine = file_store.transaction_engine
        assert engine is not None
        self._files = file_store
        self._session = make_named_managed_session_maker(
            engine, query_name_prefix="omnigent.factory.files", immediate=True
        )
        self._read = make_named_managed_session_maker(
            engine, query_name_prefix="omnigent.factory.files"
        )
        # Publish and finish_delete keep their write transaction open across blob I/O, so
        # late writes can't escape cleanup and deletions stay retryable. On SQLite that holds
        # the database-wide writer reservation: slow storage can delay or time out other writes.
        publications = 1 if engine.dialect.name == "sqlite" else 4
        self._publications = threading.BoundedSemaphore(publications)

    def run_locked(self, project_id: str, name: str, write: Callable[[Session], _T]) -> _T:
        """Run SQL-only work under the project deletion fence; the callback may retry."""

        def guarded(session: Session) -> _T:
            _project(session, project_id)
            return write(session)

        return run_write_transaction(self._session, name, guarded)

    def register(
        self,
        project_id: str,
        *,
        filename: str,
        content_type: str,
        size: int,
        metadata: dict[str, Any],
        has_content: bool = True,
    ) -> StoredFile:
        file_id = generate_file_id()
        created_at = now_epoch()

        def write(session: Session) -> StoredFile:
            _project(session, project_id)
            row = SqlFile(
                id=file_id,
                created_at=created_at,
                filename=filename,
                bytes=size,
                content_type=content_type,
                session_id=scope(project_id, "pending" if has_content else "active"),
                blob_key=file_id if has_content else None,
                source_metadata=json.dumps(metadata),
            )
            session.add(row)
            return _to_entity(row)

        name = "register_pending_file" if has_content else "register_project_link"
        return run_write_transaction(self._session, name, write)

    def publish(
        self, project_id: str, file_id: str, content: bytes, artifacts: ArtifactStore
    ) -> StoredFile:
        if not self._publications.acquire(blocking=False):
            raise OmnigentError("Too many file uploads; retry later", code=ErrorCode.CONFLICT)
        try:
            with self._session("publish_pending_file") as session:
                row = session.get(SqlFile, (current_workspace_id(), file_id), with_for_update=True)
                if row is None or row.session_id != scope(project_id, "pending"):
                    raise _conflict()
                artifacts.put(_effective_blob_key(row), content)
                # Only pending publication takes file then project; active never becomes pending.
                # The short project lock fences activation against its deletion marker.
                _project(session, project_id)
                row.session_id = scope(project_id)
                row.created_at = now_epoch()
                return _to_entity(row)
        finally:
            self._publications.release()

    def replace(
        self,
        project_id: str,
        file_id: str,
        *,
        filename: str,
        content_type: str,
        content: bytes | None,
        changes: dict[str, Any],
        check: Callable[[StoredFile], None],
        artifacts: ArtifactStore,
    ) -> StoredFile:
        """Swap a file under its lock, retaining durable ownership of both blobs."""

        def target(session: Session) -> SqlFile:
            row = session.get(SqlFile, (current_workspace_id(), file_id), with_for_update=True)
            if row is None or row.session_id != scope(project_id):
                raise OmnigentError("File not found", code=ErrorCode.NOT_FOUND)
            check(_to_entity(row))
            return row

        def metadata(row: SqlFile) -> dict[str, Any]:
            value = json.loads(row.source_metadata or "{}")
            fields = dict(value.get("factory", {}))
            fields.update(changes)
            value["factory"] = {key: item for key, item in fields.items() if item is not None}
            if len(json.dumps(value).encode()) > MAX_STORED_VALUE_BYTES:
                raise OmnigentError("The file metadata is too large", code=ErrorCode.INVALID_INPUT)
            return value

        if content is None:

            def update(session: Session) -> StoredFile:
                row = target(session)
                row.source_metadata = json.dumps(metadata(row))
                return _to_entity(row)

            return self.run_locked(project_id, "replace_project_link", update)

        if not self._publications.acquire(blocking=False):
            raise OmnigentError("Too many file uploads; retry later", code=ErrorCode.CONFLICT)
        pending_id = generate_file_id()
        try:

            def register(session: Session) -> None:
                metadata(target(session))
                session.add(
                    SqlFile(
                        id=pending_id,
                        created_at=now_epoch(),
                        filename=filename,
                        bytes=len(content),
                        content_type=content_type,
                        session_id=scope(project_id, "pending"),
                        blob_key=pending_id,
                    )
                )

            self.run_locked(project_id, "register_replacement_file", register)
            # External I/O is never replayed by automatic SQL transaction retries.
            with self._session("replace_project_file") as session:
                pending = session.get(
                    SqlFile, (current_workspace_id(), pending_id), with_for_update=True
                )
                if pending is None or pending.session_id != scope(project_id, "pending"):
                    raise _conflict()
                # Match pending publication's file-before-project lock order.
                _project(session, project_id)
                row = target(session)
                value = metadata(row)
                old_key = _effective_blob_key(row)
                previous = json.loads(row.source_metadata or "{}")
                owned = old_key == row.id or previous.get("factory_owned_blob") == old_key
                value["factory_owned_blob"] = pending_id
                if len(json.dumps(value).encode()) > MAX_STORED_VALUE_BYTES:
                    raise OmnigentError(
                        "The file metadata is too large", code=ErrorCode.INVALID_INPUT
                    )
                artifacts.put(pending_id, content)
                row.blob_key = pending_id
                row.filename, row.content_type, row.bytes = filename, content_type, len(content)
                row.source_metadata = json.dumps(value)
                # The old bytes stay tracked if cleanup or this transaction's commit fails.
                pending.blob_key = old_key
                pending.source_metadata = json.dumps(
                    {"factory_owned_blob": old_key} if owned else {}
                )
                pending.session_id = scope(project_id, "deleting")
                stored = _to_entity(row)
        finally:
            self._publications.release()
        try:
            self.finish_delete(project_id, pending_id, artifacts)
            self.recover(project_id, artifacts)
        except Exception as exc:  # noqa: BLE001
            _logger.warning("Replacement file cleanup deferred: %s", type(exc).__name__)
        return stored

    def deletable(self, project_id: str, file_id: str) -> StoredFile | None:
        for state in ("active", "deleting"):
            found = self._files.get(file_id, session_id=scope(project_id, state))
            if found is not None:
                return found
        return None

    def queue_delete(
        self, project_id: str, file_id: str, *, stale_before: int | None = None
    ) -> bool:
        allowed = {scope(project_id, state) for state in ("active", "pending", "deleting")}

        def write(session: Session) -> bool:
            row = session.get(SqlFile, (current_workspace_id(), file_id), with_for_update=True)
            if row is None or row.session_id not in allowed:
                return False
            if stale_before is not None and (
                row.session_id != scope(project_id, "pending") or row.created_at > stale_before
            ):
                return False
            row.session_id = scope(project_id, "deleting")
            return True

        return run_write_transaction(self._session, "queue_file_deletion", write)

    def finish_delete(self, project_id: str, file_id: str, artifacts: ArtifactStore) -> bool:
        # External I/O cannot run inside the automatic SQL transaction retry helper.
        with self._session("finish_file_deletion") as session:
            row = session.get(SqlFile, (current_workspace_id(), file_id), with_for_update=True)
            if row is None:
                return True
            if row.session_id != scope(project_id, "deleting"):
                return False
            key = _effective_blob_key(row)
            # Factory writers own fresh blobs; foreign keys never transfer ownership.
            metadata = json.loads(row.source_metadata or "{}")
            owned = key == row.id or metadata.get("factory_owned_blob") == key
            if owned and not is_link(_to_entity(row)):
                artifacts.delete(key)
            session.delete(row)
        return True

    def remove(self, project_id: str, file_id: str, artifacts: ArtifactStore) -> bool:
        if not self.queue_delete(project_id, file_id):
            return False
        if not self.finish_delete(project_id, file_id, artifacts):
            raise _conflict()
        return True

    def mark_project_deleting(self, project_id: str, *, require_empty: bool = False) -> None:
        def write(session: Session) -> None:
            row = lock_project(session, project_id)
            if row is None:
                return
            if require_empty:
                require_project_empty(session, project_id)
            config = decode_config(row.config)
            settings = dict(config.get(FACTORY_CONFIG_KEY, {}))
            settings[FILES_DELETING] = True
            config[FACTORY_CONFIG_KEY] = settings
            try:
                row.config = encode_config(config, seal=False)
            except OmnigentError as exc:
                raise OmnigentError(
                    "Not enough room to start project deletion: shorten project defaults, "
                    "the mandate or stages, then retry",
                    code=ErrorCode.INVALID_INPUT,
                ) from exc

        run_write_transaction(self._session, "mark_project_files_deleting", write)

    def _page(
        self, project_id: str, state: str, *, limit: int, before: int | None = None
    ) -> list[str]:
        with self._read("list_file_recovery_batch") as session:
            query = select(SqlFile.id).where(
                SqlFile.workspace_id == current_workspace_id(),
                SqlFile.session_id == scope(project_id, state),
            )
            if before is not None:
                query = query.where(SqlFile.created_at <= before)
            return list(
                session.scalars(query.order_by(SqlFile.created_at, SqlFile.id).limit(limit))
            )

    def recover(self, project_id: str, artifacts: ArtifactStore) -> None:
        cutoff = now_epoch() - PENDING_TTL_SECONDS
        for state in ("deleting", "pending"):
            for file_id in self._page(
                project_id,
                state,
                limit=RECOVERY_BATCH,
                before=cutoff if state == "pending" else None,
            ):
                try:
                    if state == "pending" and not self.queue_delete(
                        project_id, file_id, stale_before=cutoff
                    ):
                        continue
                    self.finish_delete(project_id, file_id, artifacts)
                except Exception as exc:  # noqa: BLE001
                    _logger.warning("Project file recovery deferred: %s", type(exc).__name__)

    def drain(
        self,
        project_id: str,
        artifacts: ArtifactStore,
        *,
        max_batches: int,
        batch_size: int,
        require_empty: bool = False,
    ) -> bool:
        self.mark_project_deleting(project_id, require_empty=require_empty)
        for _ in range(max_batches):
            remaining = batch_size
            for state in ("deleting", "pending", "active"):
                if remaining == 0:
                    break
                found = self._page(project_id, state, limit=remaining)
                for file_id in found:
                    try:
                        self.remove(project_id, file_id, artifacts)
                    except Exception as exc:  # noqa: BLE001
                        _logger.warning("Project file deletion deferred: %s", type(exc).__name__)
                        return False
                remaining -= len(found)
            if remaining:
                break
        # Sources precede the deletion scope, so concurrent queueing cannot hide a row.
        return not any(
            self._page(project_id, state, limit=1) for state in ("active", "pending", "deleting")
        )
