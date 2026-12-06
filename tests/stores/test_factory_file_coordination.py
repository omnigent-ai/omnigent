"""Project deletion fencing and file lock ordering on each SQL backend."""

from __future__ import annotations

import threading
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Connection, Engine, event, select, text
from sqlalchemy.orm import Session

from omnigent.entities import StoredFile
from omnigent.errors import OmnigentError
from omnigent.factory import file_lifecycle
from omnigent.factory.file_lifecycle import FactoryFileLifecycle, scope
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore, merge_file_metadata
from tests._helpers.factory_files import file_lifecycle_project, register_file
from tests._helpers.polling import poll_until


def _backend_id(connection: Connection) -> int:
    query = (
        "SELECT pg_backend_pid()"
        if connection.dialect.name == "postgresql"
        else "SELECT CONNECTION_ID()"
    )
    return int(connection.exec_driver_sql(query).scalar_one())


def _wait_for_database_lock(
    engine: Engine, backend: dict[str, int], contender: Future[Any]
) -> None:
    query = (
        "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE pid = :pid AND NOT granted)"
        if engine.dialect.name == "postgresql"
        else "SELECT EXISTS (SELECT 1 FROM information_schema.innodb_trx "
        "WHERE trx_mysql_thread_id = :pid AND trx_state = 'LOCK WAIT')"
    )
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as observer:

        def waiting() -> bool:
            if "pid" in backend and observer.execute(text(query), backend).scalar_one():
                return True
            assert not contender.done(), (
                "no contention: contender finished without waiting on a lock"
            )
            return False

        try:
            poll_until(waiting, timeout_s=5, interval_s=0.01)
        except AssertionError as exc:
            raise AssertionError("no contention: no database lock wait was observed") from exc


@pytest.fixture
def lifecycle(
    db_uri: str, tmp_path: Path
) -> tuple[FactoryFileLifecycle, SqlAlchemyFileStore, LocalArtifactStore, str]:
    return file_lifecycle_project(db_uri, tmp_path / "blobs")


def test_project_marker_waits_for_guarded_metadata_commit(lifecycle: Any) -> None:
    """Critical data safety: the deletion marker waits for guarded metadata to commit."""
    service, files, blobs, project = lifecycle
    active = register_file(service, project)
    service.publish(project, active.id, b"notes", blobs)
    entered, release, marking = threading.Event(), threading.Event(), threading.Event()

    def write(session: Session) -> StoredFile | None:
        moved = merge_file_metadata(
            session, active.id, scope(project), "factory", {"folder": "before"}, max_bytes=1024
        )
        entered.set()
        assert release.wait(10)
        return moved

    def mark() -> None:
        marking.set()
        service.mark_project_deleting(project)

    with ThreadPoolExecutor(max_workers=2) as pool:
        writer = pool.submit(service.run_locked, project, "move_project_file", write)
        assert entered.wait(10)
        marker = pool.submit(mark)
        try:
            assert marking.wait(10)
            with pytest.raises(TimeoutError):
                marker.result(timeout=0.2)
        finally:
            release.set()
        assert writer.result(timeout=10) is not None
        marker.result(timeout=10)
    with pytest.raises(OmnigentError):
        service.run_locked(
            project,
            "move_project_file",
            lambda session: merge_file_metadata(
                session,
                active.id,
                scope(project),
                "factory",
                {"folder": "late"},
                max_bytes=1024,
            ),
        )
    assert service.drain(project, blobs, max_batches=2, batch_size=1)
    assert files.get(active.id) is None


@pytest.mark.parametrize(
    "transition", ["publish", "stale_publish", "queue_delete", "finish_delete"]
)
def test_active_move_does_not_invert_publication_lock(
    lifecycle: Any,
    monkeypatch: pytest.MonkeyPatch,
    transition: str,
) -> None:
    """Critical concurrency grid: active moves do not invert the publication lock order."""
    service, files, blobs, project = lifecycle
    if files._engine.dialect.name == "sqlite":
        pytest.skip("Requires independent row locks; SQLite uses a database writer reservation")
    active = register_file(service, project)
    service.publish(project, active.id, b"notes", blobs)
    pending = register_file(service, project)
    moving, proceed, changed = threading.Event(), threading.Event(), threading.Event()
    merge_allowed, publication_waiting = threading.Event(), threading.Event()
    original_project = file_lifecycle._project

    def project_guard(session: Session, project_id: str) -> Any:
        if transition == "publish" and changed.is_set() and proceed.is_set():
            publication_waiting.set()
        return original_project(session, project_id)

    monkeypatch.setattr(file_lifecycle, "_project", project_guard)
    original_put = blobs.put
    original_delete = blobs.delete

    def paused_put(key: str, content: bytes) -> None:
        # Pending G holds its file lock while the mover holds project P.
        changed.set()
        assert proceed.wait(10)
        original_put(key, content)

    def paused_delete(key: str) -> None:
        changed.set()
        assert proceed.wait(10)
        original_delete(key)

    def write(session: Session) -> StoredFile | None:
        moving.set()
        assert changed.wait(10)
        assert merge_allowed.wait(10)
        # Active F cannot become pending, so none of its lockers may wait on project P.
        assert files.get(active.id, session_id=scope(project)) is not None or transition in {
            "queue_delete",
            "finish_delete",
        }
        return merge_file_metadata(
            session, active.id, scope(project), "factory", {"folder": "moved"}, max_bytes=1024
        )

    def change() -> None:
        if transition == "publish":
            service.publish(project, pending.id, b"notes", blobs)
        elif transition == "stale_publish":
            with pytest.raises(OmnigentError):
                service.publish(project, active.id, b"notes", blobs)
            changed.set()
        elif transition == "queue_delete":
            assert service.queue_delete(project, active.id)
            changed.set()
        else:
            assert service.finish_delete(project, active.id, blobs)

    if transition == "publish":
        monkeypatch.setattr(blobs, "put", paused_put)
    elif transition == "finish_delete":
        service.queue_delete(project, active.id)
        monkeypatch.setattr(blobs, "delete", paused_delete)
    # The production move always reads active F before acquiring P.
    if transition != "finish_delete":
        assert files.get(active.id, session_id=scope(project)) is not None
    with ThreadPoolExecutor(max_workers=2) as pool:
        mover = pool.submit(service.run_locked, project, "move_project_file", write)
        assert moving.wait(10)
        changing = pool.submit(change)
        try:
            assert changed.wait(10)
            if transition == "publish":
                proceed.set()
                assert publication_waiting.wait(10)
                with pytest.raises(TimeoutError):
                    changing.result(timeout=0.2)
            merge_allowed.set()
            if transition != "finish_delete":
                result = mover.result(timeout=5)
                assert (result is not None) == (transition in {"publish", "stale_publish"})
        finally:
            merge_allowed.set()
            proceed.set()
        changing.result(timeout=10)
        result = mover.result(timeout=10)
        assert (result is not None) == (transition in {"publish", "stale_publish"})
    assert (files.get(active.id, session_id=scope(project)) is not None) == (
        transition in {"publish", "stale_publish"}
    )


def test_folder_duplicate_savepoint_keeps_later_ancestors(
    lifecycle: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Critical data safety: a duplicate folder savepoint preserves later ancestors."""
    from types import SimpleNamespace

    from omnigent.db.db_models import SqlFile
    from omnigent.factory import file_folders
    from omnigent.factory.access import FactoryCaller
    from omnigent.server.auth import LEVEL_EDIT
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

    service, files, blobs, project_id = lifecycle
    project = SqlAlchemyProjectStore(files.storage_location).get(
        project_id, user_id="owner@example.com"
    )
    assert project is not None
    caller = FactoryCaller("owner@example.com", project, LEVEL_EDIT)
    factory = SimpleNamespace(file_store=files, artifact_store=blobs, file_lifecycle=service)
    file_folders.register_folder(factory, caller, "a")
    existing = file_folders._placeholder_id(project_id, "a")
    original_get = Session.get

    def stale_get(session: Session, entity: Any, key: Any, **kwargs: Any) -> Any:
        if entity is SqlFile and key[-1] == existing:
            return None
        return original_get(session, entity, key, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Session, "get", stale_get)
        file_folders.register_folder(factory, caller, "a/b")
    rows = files.list(file_folders.folders_scope(project_id)).data
    assert sorted(row.filename for row in rows) == ["a", "b"]
    assert sum(row.id == existing for row in rows) == 1


@pytest.mark.parametrize("cleanup", ["drain", "recover"])
def test_drain_and_recovery_wait_for_publication_then_recheck_state(
    lifecycle: Any,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    cleanup: str,
) -> None:
    """Critical property: drain and recovery wait for publication then recheck state."""
    service, files, blobs, project = lifecycle
    now = file_lifecycle.now_epoch()
    with monkeypatch.context() as clock:
        if cleanup == "recover":
            clock.setattr(
                file_lifecycle, "now_epoch", lambda: now - file_lifecycle.PENDING_TTL_SECONDS - 1
            )
        pending = register_file(service, project)
    entered, release, deleting = threading.Event(), threading.Event(), threading.Event()
    original_put = blobs.put

    def paused_put(key: str, content: bytes) -> None:
        entered.set()
        assert release.wait(10)
        original_put(key, content)

    monkeypatch.setattr(blobs, "put", paused_put)
    other = FactoryFileLifecycle(SqlAlchemyFileStore(db_uri), db_uri)

    delete_thread: int | None = None
    publish_thread: int | None = None
    publication_read = threading.Event()
    contender_backend: dict[str, int] = {}

    def publish() -> StoredFile:
        nonlocal publish_thread
        publish_thread = threading.get_ident()
        return service.publish(project, pending.id, b"notes", blobs)

    def after_sql(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        if (
            threading.get_ident() == publish_thread
            and statement.lstrip().startswith("SELECT")
            and "FROM files" in statement
        ):
            publication_read.set()

    def before_sql(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        if threading.get_ident() == delete_thread and (
            statement == "BEGIN IMMEDIATE"
            or (
                statement.lstrip().startswith("SELECT")
                and "FROM files" in statement
                and "files.filename" in statement
            )
        ):
            if files._engine.dialect.name in {"postgresql", "mysql"}:
                contender_backend["pid"] = _backend_id(_conn)
            deleting.set()

    def drain() -> bool:
        nonlocal delete_thread
        delete_thread = threading.get_ident()
        if cleanup == "recover":
            other.recover(project, blobs)
            return True
        return other.drain(project, blobs, max_batches=3, batch_size=1)

    event.listen(files._engine, "before_cursor_execute", before_sql)
    event.listen(files._engine, "after_cursor_execute", after_sql)

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            published = pool.submit(publish)
            try:
                assert entered.wait(10)
                assert publication_read.wait(10)
                removed = pool.submit(drain)
                assert deleting.wait(10)
                if files._engine.dialect.name in {"postgresql", "mysql"}:
                    _wait_for_database_lock(files._engine, contender_backend, removed)
                else:
                    with pytest.raises(TimeoutError):
                        removed.result(timeout=0.2)
            finally:
                release.set()
            try:
                assert published.result(timeout=10).id == pending.id
            except OmnigentError as exc:
                assert cleanup == "drain" and "being removed" in str(exc)
            assert removed.result(timeout=10)
    finally:
        event.remove(files._engine, "before_cursor_execute", before_sql)
        event.remove(files._engine, "after_cursor_execute", after_sql)
    if cleanup == "recover":
        assert files.get(pending.id, session_id=scope(project)) is not None
        assert blobs.get(pending.id) == b"notes"
    else:
        assert files.get(pending.id) is None and not blobs.exists(pending.id)
        with pytest.raises(OmnigentError, match="being removed"):
            register_file(service, project)


def test_publication_rechecks_a_committed_deletion_marker(lifecycle: Any) -> None:
    """Critical data safety: a committed deletion marker fences a waiting publication."""
    service, files, blobs, project = lifecycle
    if files._engine.dialect.name not in {"postgresql", "mysql"}:
        pytest.skip("Requires PostgreSQL or MySQL row-lock semantics")
    pending = register_file(service, project)
    entered, put_allowed = threading.Event(), threading.Event()
    marker_read, commit_allowed = threading.Event(), threading.Event()
    marker_thread: int | None = None
    publisher_thread: int | None = None
    publisher_backend: dict[str, int] = {}

    class PausedStorage(LocalArtifactStore):
        def put(self, key: str, content: bytes) -> None:
            entered.set()
            assert put_allowed.wait(10)
            super().put(key, content)

    def after_sql(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        if (
            threading.get_ident() == marker_thread
            and statement.lstrip().startswith("SELECT")
            and "FROM projects" in statement
        ):
            marker_read.set()
            assert commit_allowed.wait(10)

    def before_sql(connection: Connection, _cursor: Any, statement: str, *_args: Any) -> None:
        if (
            threading.get_ident() == publisher_thread
            and statement.lstrip().startswith("SELECT")
            and "FROM projects" in statement
        ):
            publisher_backend["pid"] = _backend_id(connection)

    def publish() -> StoredFile:
        nonlocal publisher_thread
        publisher_thread = threading.get_ident()
        return service.publish(
            project, pending.id, b"notes", PausedStorage(blobs.storage_location)
        )

    def mark() -> None:
        nonlocal marker_thread
        marker_thread = threading.get_ident()
        service.mark_project_deleting(project)

    event.listen(files._engine, "before_cursor_execute", before_sql)
    event.listen(files._engine, "after_cursor_execute", after_sql)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            publishing = pool.submit(publish)
            try:
                assert entered.wait(10)
                marking = pool.submit(mark)
                assert marker_read.wait(10)
                put_allowed.set()
                _wait_for_database_lock(files._engine, publisher_backend, publishing)
            finally:
                put_allowed.set()
                commit_allowed.set()
            marking.result(timeout=10)
            with pytest.raises(OmnigentError, match="being removed"):
                publishing.result(timeout=10)
    finally:
        event.remove(files._engine, "before_cursor_execute", before_sql)
        event.remove(files._engine, "after_cursor_execute", after_sql)
    assert files.get(pending.id).session_id == scope(project, "pending")
    assert blobs.get(pending.id) == b"notes"
    assert service.drain(project, blobs, max_batches=2, batch_size=1)
    assert files.get(pending.id) is None and not blobs.exists(pending.id)


@pytest.mark.parametrize("operation", ["marker", "delete", "failed_delete"])
def test_cleanup_reserves_its_row_until_commit_or_rollback(lifecycle: Any, operation: str) -> None:
    """Critical dialect grid: cleanup reserves its durable retry row through external I/O."""
    from omnigent.db.db_models import SqlFile, SqlProject, current_workspace_id
    from omnigent.factory.file_lifecycle import FILES_DELETING
    from omnigent.stores.project_store import FACTORY_CONFIG_KEY
    from omnigent.stores.project_store.sqlalchemy_store import decode_config

    service, files, blobs, project = lifecycle
    if files._engine.dialect.name not in {"postgresql", "mysql"}:
        pytest.skip("Requires PostgreSQL or MySQL row-lock semantics")
    pending = register_file(service, project)
    service.publish(project, pending.id, b"notes", blobs)
    service.queue_delete(project, pending.id)
    entered, release = threading.Event(), threading.Event()
    worker_thread: int | None = None
    contender_backend: dict[str, int] = {}

    class PausedStorage(LocalArtifactStore):
        def delete(self, key: str) -> None:
            entered.set()
            assert release.wait(10)
            if operation == "failed_delete":
                raise OSError("storage unavailable")
            super().delete(key)

    def after_sql(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        if (
            threading.get_ident() == worker_thread
            and statement.lstrip().startswith("SELECT")
            and "FROM projects" in statement
        ):
            entered.set()
            assert release.wait(10)

    def cleanup() -> Any:
        nonlocal worker_thread
        worker_thread = threading.get_ident()
        if operation == "marker":
            return service.mark_project_deleting(project)
        return service.finish_delete(project, pending.id, PausedStorage(blobs.storage_location))

    def contend() -> None:
        model, row_id = (SqlProject, project) if operation == "marker" else (SqlFile, pending.id)
        with Session(files._engine) as contender:
            contender_backend["pid"] = _backend_id(contender.connection())
            contender.execute(
                select(model)
                .where(model.workspace_id == current_workspace_id(), model.id == row_id)
                .with_for_update()
            ).scalar_one_or_none()

    if operation == "marker":
        event.listen(files._engine, "after_cursor_execute", after_sql)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            cleaning = pool.submit(cleanup)
            try:
                assert entered.wait(10)
                contending = pool.submit(contend)
                _wait_for_database_lock(files._engine, contender_backend, contending)
            finally:
                release.set()
            contending.result(timeout=10)
            if operation == "failed_delete":
                with pytest.raises(OSError, match="storage unavailable"):
                    cleaning.result(timeout=10)
            else:
                cleaning.result(timeout=10)
    finally:
        if operation == "marker":
            event.remove(files._engine, "after_cursor_execute", after_sql)
    if operation == "marker":
        with Session(files._engine) as session:
            row = session.get(SqlProject, (current_workspace_id(), project))
            assert decode_config(row.config)[FACTORY_CONFIG_KEY][FILES_DELETING]
    if operation != "delete":
        assert files.get(pending.id).session_id == scope(project, "deleting")
        assert blobs.get(pending.id) == b"notes"
        assert service.finish_delete(project, pending.id, blobs)
    assert files.get(pending.id) is None and not blobs.exists(pending.id)
