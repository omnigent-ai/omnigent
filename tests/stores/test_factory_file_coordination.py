"""Project deletion fencing and file lock ordering on each SQL backend."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from typing import Any

import pytest
from sqlalchemy.orm import Session

from omnigent.entities import StoredFile
from omnigent.errors import OmnigentError
from omnigent.factory.file_lifecycle import scope
from omnigent.stores.file_store.sqlalchemy_store import merge_file_metadata
from tests.factory.test_file_lifecycle import _register, lifecycle  # noqa: F401


def test_project_marker_waits_for_guarded_metadata_commit(lifecycle: Any) -> None:  # noqa: F811
    service, files, blobs, project = lifecycle
    active = _register(service, project)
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
    lifecycle: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    transition: str,
) -> None:
    service, files, blobs, project = lifecycle
    if files._engine.dialect.name == "sqlite":
        pytest.skip("Requires independent row locks; SQLite uses a database writer reservation")
    active = _register(service, project)
    service.publish(project, active.id, b"notes", blobs)
    pending = _register(service, project)
    moving, proceed, changed = threading.Event(), threading.Event(), threading.Event()
    merge_allowed, publication_waiting = threading.Event(), threading.Event()
    from omnigent.factory import file_lifecycle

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
    lifecycle: Any,  # noqa: F811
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
