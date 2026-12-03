"""Durable file transitions under storage faults and overlapping SQL sessions."""

from __future__ import annotations

import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from sqlalchemy import event
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlProject, current_workspace_id
from omnigent.entities import StoredFile
from omnigent.errors import OmnigentError
from omnigent.factory import file_lifecycle
from omnigent.factory.file_lifecycle import FactoryFileLifecycle, scope
from omnigent.factory.identity_store import SqlAlchemyProjectIdentityStore
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.project_store import FACTORY_CONFIG_KEY
from omnigent.stores.project_store.sqlalchemy_store import (
    _CONFIG_MAX_SERIALIZED_LEN,
    SqlAlchemyProjectStore,
    encode_config,
)

OWNER = "owner@example.com"


@pytest.fixture
def lifecycle(
    db_uri: str, tmp_path: Path
) -> tuple[FactoryFileLifecycle, SqlAlchemyFileStore, LocalArtifactStore, str]:
    project_id = uuid.uuid4().hex
    SqlAlchemyProjectStore(db_uri).create(project_id, "Files", OWNER)
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project_id, actor_user_id=OWNER, changes={"enabled": True}
    )
    files = SqlAlchemyFileStore(db_uri)
    return (
        FactoryFileLifecycle(files, db_uri),
        files,
        LocalArtifactStore(str(tmp_path / "blobs")),
        project_id,
    )


def _register(lifecycle: FactoryFileLifecycle, project_id: str) -> StoredFile:
    return lifecycle.register(
        project_id,
        filename="notes.txt",
        content_type="text/plain",
        size=5,
        metadata={"factory": {"kind": "upload"}},
    )


@pytest.mark.parametrize("fault", ["blob", "references"])
def test_cleanup_retains_retry_key_after_storage_failure(
    lifecycle: Any, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    service, files, blobs, project = lifecycle
    pending = _register(service, project)
    assert files.get(pending.id, session_id=scope(project)) is None
    service.publish(project, pending.id, b"notes", blobs)

    def fail(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("Storage unavailable")

    with monkeypatch.context() as failing:
        if fault == "blob":
            failing.setattr(blobs, "delete", fail)
        else:
            failing.setattr(file_lifecycle, "has_blob_references", fail)
        with pytest.raises(OSError, match="Storage unavailable"):
            service.remove(project, pending.id, blobs)
    retained = files.get(pending.id)
    assert retained is not None and retained.session_id == scope(project, "deleting")
    assert files.get(pending.id, session_id=scope(project)) is None
    assert blobs.exists(pending.id)
    assert service.deletable(project, pending.id) is not None
    assert service.remove(project, pending.id, blobs)
    assert files.get(pending.id) is None and not blobs.exists(pending.id)


@pytest.mark.parametrize("cleanup", ["drain", "recover"])
def test_drain_and_recovery_wait_for_publication_then_recheck_state(
    lifecycle: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, cleanup: str
) -> None:
    service, files, blobs, project = lifecycle
    now = file_lifecycle.now_epoch()
    with monkeypatch.context() as clock:
        if cleanup == "recover":
            clock.setattr(
                file_lifecycle, "now_epoch", lambda: now - file_lifecycle.PENDING_TTL_SECONDS - 1
            )
        pending = _register(service, project)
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
                assert not removed.done()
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
            _register(service, project)


def test_drain_winning_before_put_cannot_be_followed_by_publication(
    lifecycle: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, files, blobs, project = lifecycle
    pending = _register(service, project)
    assert service.drain(project, blobs, max_batches=3, batch_size=1)
    put = Mock(wraps=blobs.put)
    delete = Mock(side_effect=OSError("Compensation unavailable"))
    monkeypatch.setattr(blobs, "put", put)
    monkeypatch.setattr(blobs, "delete", delete)
    with pytest.raises(OmnigentError, match="being removed"):
        service.publish(project, pending.id, b"notes", blobs)
    put.assert_not_called()
    delete.assert_not_called()
    assert files.get(pending.id) is None and not blobs.exists(pending.id)


def test_recovery_is_bounded_and_preserves_recent_pending_and_active_files(
    lifecycle: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, files, blobs, project = lifecycle
    now = file_lifecycle.now_epoch()
    with monkeypatch.context() as old_clock:
        old_clock.setattr(
            file_lifecycle, "now_epoch", lambda: now - file_lifecycle.PENDING_TTL_SECONDS - 1
        )
        stale = [_register(service, project) for _ in range(3)]
    stale.sort(key=lambda row: (row.created_at, row.id))
    for row in stale:
        blobs.put(row.id, b"notes")
    recent = _register(service, project)
    ready = _register(service, project)
    service.publish(project, ready.id, b"notes", blobs)
    deleting = _register(service, project)
    blobs.put(deleting.id, b"notes")
    service.queue_delete(project, deleting.id)
    original_delete = blobs.delete

    def fail_first(key: str) -> None:
        if key == stale[0].id:
            raise OSError("Temporary cleanup failure")
        original_delete(key)

    monkeypatch.setattr(file_lifecycle, "RECOVERY_BATCH", 2)
    with monkeypatch.context() as fault:
        fault.setattr(blobs, "delete", fail_first)
        service.recover(project, blobs)
    assert files.get(stale[0].id).session_id == scope(project, "deleting")
    assert blobs.exists(stale[0].id)
    assert files.get(stale[1].id) is None and not blobs.exists(stale[1].id)
    assert files.get(stale[2].id).session_id == scope(project, "pending")
    assert files.get(deleting.id) is None and not blobs.exists(deleting.id)
    service.recover(project, blobs)
    assert all(files.get(row.id) is None and not blobs.exists(row.id) for row in stale)
    assert files.get(recent.id) is not None
    assert files.get(ready.id) is not None and blobs.get(ready.id) == b"notes"


def test_settings_cannot_reset_deletion_marker_after_lead_cleanup(
    lifecycle: Any, db_uri: str
) -> None:
    service, _files, _blobs, project = lifecycle
    service.mark_project_deleting(project)
    SqlAlchemyProjectIdentityStore(db_uri).delete_project_identities(project)
    settings = SqlAlchemyFactorySettingsStore(db_uri)
    with pytest.raises(OmnigentError, match="deletion is in progress"):
        settings.update(project, actor_user_id=OWNER, changes={"enabled": True})
    with service._read("verify_deletion_marker") as session:
        row = session.get(SqlProject, (current_workspace_id(), project))
        assert row is not None and file_lifecycle.FILES_DELETING in row.config


def test_shared_deletions_from_independent_connections_keep_a_retry_owner(
    lifecycle: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, files, blobs, project = lifecycle
    source = _register(service, project)
    service.publish(project, source.id, b"notes", blobs)
    alias = files.create("copy.txt", 5, session_id=scope(project), blob_key=source.id)
    service.queue_delete(project, source.id)
    service.queue_delete(project, alias.id)
    other = FactoryFileLifecycle(SqlAlchemyFileStore(db_uri), db_uri)
    at_references = threading.Barrier(2)
    second_writer = threading.Event()
    writers: set[int] = set()
    writers_lock = threading.Lock()
    original_references = file_lifecycle.has_blob_references

    def before_sql(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        if statement == "BEGIN IMMEDIATE":
            with writers_lock:
                writers.add(threading.get_ident())
                if len(writers) == 2:
                    second_writer.set()

    def references(*args: Any, **kwargs: Any) -> bool:
        if files._engine.dialect.name == "sqlite":
            assert second_writer.wait(10)
        else:
            at_references.wait(timeout=10)
        return original_references(*args, **kwargs)

    def finish(instance: FactoryFileLifecycle, file_id: str) -> None:
        try:
            instance.finish_delete(project, file_id, blobs)
        except DBAPIError:
            # A deadlock victim retains its already-committed deletion row.
            assert files.get(file_id) is not None

    event.listen(files._engine, "before_cursor_execute", before_sql)
    try:
        with monkeypatch.context() as paused, ThreadPoolExecutor(max_workers=2) as pool:
            paused.setattr(file_lifecycle, "has_blob_references", references)
            first = pool.submit(finish, service, source.id)
            second = pool.submit(finish, other, alias.id)
            first.result(timeout=15)
            second.result(timeout=15)
    finally:
        event.remove(files._engine, "before_cursor_execute", before_sql)
    for row in (source, alias):
        service.finish_delete(project, row.id, blobs)
    assert files.get(source.id) is None and files.get(alias.id) is None
    assert not blobs.exists(source.id)


@pytest.mark.parametrize("operation", ["publish", "delete"])
def test_failed_commit_retains_durable_recovery_state(
    lifecycle: Any, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    service, files, blobs, project = lifecycle
    pending = _register(service, project)
    if operation == "delete":
        service.publish(project, pending.id, b"notes", blobs)
        service.queue_delete(project, pending.id)

    class SerializationFailure(Exception):
        sqlstate = "40001"

    # Advertise a retry-capable dialect without altering the actual test connection.
    monkeypatch.setattr(
        service._session, "engine", SimpleNamespace(dialect=SimpleNamespace(name="cockroachdb"))
    )
    io = Mock(wraps=blobs.put if operation == "publish" else blobs.delete)
    monkeypatch.setattr(blobs, "put" if operation == "publish" else "delete", io)

    def fail_commit(_session: Session) -> None:
        raise DBAPIError("COMMIT", {}, SerializationFailure("Commit unavailable"), False)

    event.listen(Session, "before_commit", fail_commit)
    try:
        with pytest.raises(DBAPIError, match="Commit unavailable"):
            if operation == "publish":
                service.publish(project, pending.id, b"notes", blobs)
            else:
                service.finish_delete(project, pending.id, blobs)
    finally:
        event.remove(Session, "before_commit", fail_commit)
    io.assert_called_once()
    row = files.get(pending.id)
    assert row is not None
    assert row.session_id == scope(project, "pending" if operation == "publish" else "deleting")
    assert blobs.exists(pending.id) == (operation == "publish")
    monkeypatch.setattr(
        file_lifecycle,
        "now_epoch",
        lambda: pending.created_at + file_lifecycle.PENDING_TTL_SECONDS + 1,
    )
    service.recover(project, blobs)
    assert files.get(pending.id) is None and not blobs.exists(pending.id)


def test_registration_rejects_a_project_deleted_after_authorization(
    lifecycle: Any, db_uri: str
) -> None:
    service, files, blobs, project = lifecycle
    assert service.drain(project, blobs, max_batches=1, batch_size=1)
    assert SqlAlchemyProjectStore(db_uri).delete(project, user_id=OWNER)
    with pytest.raises(OmnigentError, match="Project not found"):
        _register(service, project)
    assert files.list(session_id=scope(project, "pending")).data == []


def test_upload_admission_fails_without_waiting_or_writing(lifecycle: Any) -> None:
    service, files, blobs, project = lifecycle
    pending = _register(service, project)
    held = 0
    while service._publications.acquire(blocking=False):
        held += 1
    assert held == (1 if files._engine.dialect.name == "sqlite" else 4)
    try:
        with pytest.raises(OmnigentError, match="Too many file uploads"):
            service.publish(project, pending.id, b"notes", blobs)
    finally:
        for _ in range(held):
            service._publications.release()
    assert files.get(pending.id).session_id == scope(project, "pending")
    assert not blobs.exists(pending.id)
    service.publish(project, pending.id, b"notes", blobs)
    assert blobs.exists(pending.id)


@pytest.mark.parametrize("readiness_generation", [None, 2147483647])
def test_deletion_marker_requires_room_without_clobbering_other_metadata(
    lifecycle: Any, db_uri: str, readiness_generation: int | None
) -> None:
    service, files, blobs, project = lifecycle
    pending = _register(service, project)
    service.publish(project, pending.id, b"notes", blobs)
    settings: dict[str, Any] = {"enabled": True}
    if readiness_generation is not None:
        settings["ticket_filters_ready"] = readiness_generation
    config: dict[str, Any] = {FACTORY_CONFIG_KEY: settings, "padding": ""}
    config["padding"] = "x" * (_CONFIG_MAX_SERIALIZED_LEN - len(encode_config(config)))
    project_store = SqlAlchemyProjectStore(db_uri)
    with service._session("seed_maximum_project_config") as session:
        row = session.get(SqlProject, (current_workspace_id(), project))
        assert row is not None
        row.config = encode_config(config)
    with pytest.raises(OmnigentError, match="shorten project defaults"):
        service.drain(project, blobs, max_batches=1, batch_size=1)
    assert files.get(pending.id).session_id == scope(project)
    assert blobs.get(pending.id) == b"notes"
    unchanged = project_store.get(project, user_id=OWNER)
    assert unchanged is not None and unchanged.config == config
    # A rejected marker leaves settings editable so the owner can make room.
    assert (
        SqlAlchemyFactorySettingsStore(db_uri).update(
            project, actor_user_id=OWNER, changes={"enabled": True}
        )
        is not None
    )
    assert (
        project_store.update(project, user_id=OWNER, config={"padding": config["padding"][:-32]})
        is not None
    )
    assert service.drain(project, blobs, max_batches=1, batch_size=1)
    assert service.drain(project, blobs, max_batches=1, batch_size=1)
    marked = project_store.get(project, user_id=OWNER)
    assert marked is not None
    assert len(encode_config(marked.config)) <= _CONFIG_MAX_SERIALIZED_LEN
    assert marked.config[FACTORY_CONFIG_KEY][file_lifecycle.FILES_DELETING] is True
    assert marked.config[FACTORY_CONFIG_KEY].get("ticket_filters_ready") == readiness_generation
    # Older generic config writers preserve both server-owned keys within their budget.
    updated = project_store.update(project, user_id=OWNER, config={"padding": "short"})
    assert (
        updated is not None
        and updated.config[FACTORY_CONFIG_KEY] == marked.config[FACTORY_CONFIG_KEY]
    )
    assert files.get(pending.id) is None and not blobs.exists(pending.id)


def test_store_support_uses_engine_identity_not_uri_spelling(lifecycle: Any, db_uri: str) -> None:
    _service, files, _blobs, _project = lifecycle
    files.storage_location = "a different display spelling"
    assert file_lifecycle.supported(files, db_uri)
    assert not file_lifecycle.supported(None, db_uri)
