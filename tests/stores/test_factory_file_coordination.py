"""Project deletion fencing and file lock ordering on each SQL backend."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import event
from sqlalchemy.orm import Session

from omnigent.entities import StoredFile
from omnigent.errors import OmnigentError
from omnigent.factory import file_lifecycle
from omnigent.factory.file_lifecycle import FactoryFileLifecycle, scope
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore, merge_file_metadata
from tests._helpers.factory_files import file_lifecycle_project, register_file


@pytest.fixture
def lifecycle(
    db_uri: str, tmp_path: Path
) -> tuple[FactoryFileLifecycle, SqlAlchemyFileStore, LocalArtifactStore, str]:
    return file_lifecycle_project(db_uri, tmp_path / "blobs")


def test_project_marker_waits_for_guarded_metadata_commit(lifecycle: Any) -> None:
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

    def before_sql(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        if threading.get_ident() == delete_thread and (
            statement == "BEGIN IMMEDIATE"
            or ("FROM files" in statement and "FOR UPDATE" in statement)
        ):
            deleting.set()

    def drain() -> bool:
        nonlocal delete_thread
        delete_thread = threading.get_ident()
        if cleanup == "recover":
            other.recover(project, blobs)
            return True
        return other.drain(project, blobs, max_batches=3, batch_size=1)

    event.listen(files._engine, "before_cursor_execute", before_sql)

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            published = pool.submit(service.publish, project, pending.id, b"notes", blobs)
            try:
                assert entered.wait(10)
                removed = pool.submit(drain)
                assert deleting.wait(10)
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
    if cleanup == "recover":
        assert files.get(pending.id, session_id=scope(project)) is not None
        assert blobs.get(pending.id) == b"notes"
    else:
        assert files.get(pending.id) is None and not blobs.exists(pending.id)
        with pytest.raises(OmnigentError, match="being removed"):
            register_file(service, project)
