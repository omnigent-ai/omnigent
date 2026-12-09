"""Durable file transitions under storage faults and overlapping SQL sessions."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from sqlalchemy import event
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlFile, SqlProject, current_workspace_id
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
from tests._helpers.factory_files import FILE_OWNER, file_lifecycle_project, register_file
from tests._helpers.statements import recorded_statements


@pytest.fixture
def lifecycle(
    db_uri: str, tmp_path: Path
) -> tuple[FactoryFileLifecycle, SqlAlchemyFileStore, LocalArtifactStore, str]:
    return file_lifecycle_project(db_uri, tmp_path / "blobs")


def test_cleanup_retains_retry_key_after_storage_failure(
    lifecycle: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Critical data safety: cleanup retains retry key after storage failure."""
    service, files, blobs, project = lifecycle
    pending = register_file(service, project)
    assert files.get(pending.id, session_id=scope(project)) is None
    service.publish(project, pending.id, b"notes", blobs)

    def fail(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("Storage unavailable")

    with monkeypatch.context() as failing:
        failing.setattr(blobs, "delete", fail)
        with pytest.raises(OSError, match="Storage unavailable"):
            service.remove(project, pending.id, blobs)
    retained = files.get(pending.id)
    assert retained is not None and retained.session_id == scope(project, "deleting")
    assert files.get(pending.id, session_id=scope(project)) is None
    assert blobs.exists(pending.id)
    assert service.deletable(project, pending.id) is not None
    assert service.remove(project, pending.id, blobs)
    assert files.get(pending.id) is None and not blobs.exists(pending.id)


def test_drain_winning_before_put_cannot_be_followed_by_publication(
    lifecycle: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Critical data safety: drain winning before put cannot be followed by publication."""
    service, files, blobs, project = lifecycle
    pending = register_file(service, project)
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
    """Critical data safety: recovery is bounded and preserves recent pending and active files."""
    service, files, blobs, project = lifecycle
    now = file_lifecycle.now_epoch()
    with monkeypatch.context() as old_clock:
        old_clock.setattr(
            file_lifecycle, "now_epoch", lambda: now - file_lifecycle.PENDING_TTL_SECONDS - 1
        )
        stale = [register_file(service, project) for _ in range(3)]
    stale.sort(key=lambda row: (row.created_at, row.id))
    for row in stale:
        blobs.put(row.id, b"notes")
    recent = register_file(service, project)
    ready = register_file(service, project)
    service.publish(project, ready.id, b"notes", blobs)
    deleting = register_file(service, project)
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
    """Critical data safety: settings cannot clear the deletion fence after lead cleanup."""
    service, _files, _blobs, project = lifecycle
    service.mark_project_deleting(project)
    SqlAlchemyProjectIdentityStore(db_uri).delete_project_identities(project)
    settings = SqlAlchemyFactorySettingsStore(db_uri)
    with pytest.raises(OmnigentError, match="deletion is in progress"):
        settings.update(project, actor_user_id=FILE_OWNER, changes={"enabled": True})
    with service._read("verify_deletion_marker") as session:
        row = session.get(SqlProject, (current_workspace_id(), project))
        assert row is not None and file_lifecycle.FILES_DELETING in row.config


@pytest.mark.parametrize("ownership", ["owned", "legacy", "foreign"])
def test_cleanup_deletes_only_owned_bytes_without_reference_scan(
    lifecycle: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, ownership: str
) -> None:
    """Critical privacy: cleanup deletes owned blobs without scanning unrelated references."""
    service, files, blobs, project = lifecycle
    source = register_file(service, project)
    assert source.blob_key == source.id
    service.publish(project, source.id, b"notes", blobs)
    target = source
    if ownership == "legacy":
        with files._session("make_legacy_file") as session:
            row = session.get(SqlFile, (current_workspace_id(), source.id))
            assert row is not None
            row.blob_key = None
    elif ownership == "foreign":
        # A foreign reference does not transfer ownership of the source bytes.
        target = files.create("reference.txt", 5, session_id=scope(project), blob_key=source.id)
    delete = Mock(wraps=blobs.delete)
    monkeypatch.setattr(blobs, "delete", delete)
    with recorded_statements(db_uri) as statements:
        assert service.remove(project, target.id, blobs)
    assert files.get(target.id) is None
    selects = [sql for sql in statements if "FROM files" in sql]
    assert selects
    assert all("files.id =" in sql.split("WHERE", 1)[1] for sql in selects)
    assert all("coalesce" not in sql.lower() for sql in selects)
    if ownership == "foreign":
        delete.assert_not_called()
        assert files.get(source.id) is not None and blobs.get(source.id) == b"notes"
    else:
        delete.assert_called_once_with(source.id)
        assert not blobs.exists(source.id)


@pytest.mark.parametrize("operation", ["publish", "delete"])
def test_failed_commit_retains_durable_recovery_state(
    lifecycle: Any, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    """Critical data safety: a failed commit preserves durable recovery state."""
    service, files, blobs, project = lifecycle
    pending = register_file(service, project)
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
    """Critical data safety: registration rejects a project deleted after authorization."""
    service, files, blobs, project = lifecycle
    assert service.drain(project, blobs, max_batches=1, batch_size=1)
    assert SqlAlchemyProjectStore(db_uri).delete(project, user_id=FILE_OWNER)
    with pytest.raises(OmnigentError, match="Project not found"):
        register_file(service, project)
    assert files.list(session_id=scope(project, "pending")).data == []


def test_upload_admission_fails_without_waiting_or_writing(lifecycle: Any) -> None:
    """Critical data safety: upload admission fails without waiting or writing."""
    service, files, blobs, project = lifecycle
    pending = register_file(service, project)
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
    """Critical data safety: deletion marker requires room without clobbering other metadata."""
    service, files, blobs, project = lifecycle
    pending = register_file(service, project)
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
    unchanged = project_store.get(project, user_id=FILE_OWNER)
    assert unchanged is not None and unchanged.config == config
    # A rejected marker leaves settings editable so the owner can make room.
    assert (
        SqlAlchemyFactorySettingsStore(db_uri).update(
            project, actor_user_id=FILE_OWNER, changes={"enabled": True}
        )
        is not None
    )
    with service._session("read_unchanged_project_config") as session:
        assert session.get(SqlProject, (current_workspace_id(), project)).config == encode_config(
            config
        )
    assert (
        project_store.update(
            project, user_id=FILE_OWNER, config={"padding": config["padding"][:-32]}
        )
        is not None
    )
    assert service.drain(project, blobs, max_batches=1, batch_size=1)
    assert service.drain(project, blobs, max_batches=1, batch_size=1)
    marked = project_store.get(project, user_id=FILE_OWNER)
    assert marked is not None
    assert len(encode_config(marked.config)) <= _CONFIG_MAX_SERIALIZED_LEN
    assert marked.config[FACTORY_CONFIG_KEY][file_lifecycle.FILES_DELETING] is True
    assert marked.config[FACTORY_CONFIG_KEY].get("ticket_filters_ready") == readiness_generation
    # Older generic config writers preserve both server-owned keys within their budget.
    updated = project_store.update(project, user_id=FILE_OWNER, config={"padding": "short"})
    assert (
        updated is not None
        and updated.config[FACTORY_CONFIG_KEY] == marked.config[FACTORY_CONFIG_KEY]
    )
    assert files.get(pending.id) is None and not blobs.exists(pending.id)


def test_store_support_uses_engine_identity_not_uri_spelling(lifecycle: Any, db_uri: str) -> None:
    """Storage support follows engine identity even when URI spellings differ."""
    _service, files, _blobs, _project = lifecycle
    files.storage_location = "a different display spelling"
    assert file_lifecycle.supported(files, db_uri)
    assert not file_lifecycle.supported(None, db_uri)
    assert not file_lifecycle.supported(SimpleNamespace(_engine=files._engine), db_uri)
    assert not file_lifecycle.supported(SimpleNamespace(transaction_engine=None), db_uri)
    assert not file_lifecycle.supported(SimpleNamespace(transaction_engine=object()), db_uri)


@pytest.mark.parametrize("state", ["pending", "active", "deleting", "foreign"])
def test_finish_delete_only_removes_queued_files(lifecycle: Any, state: str) -> None:
    """Deletion preserves unqueued rows and bytes, including files in another project."""
    import uuid

    service, files, blobs, project = lifecycle
    pending = register_file(service, project)
    blobs.put(pending.id, b"before")
    with files._session("seed_transition_state") as session:
        row = session.get(SqlFile, (current_workspace_id(), pending.id))
        row.session_id = (
            scope(uuid.uuid4().hex, "pending") if state == "foreign" else scope(project, state)
        )
    before = files.get(pending.id)
    assert service.finish_delete(project, pending.id, blobs) is (state == "deleting")
    if state == "deleting":
        assert files.get(pending.id) is None and not blobs.exists(pending.id)
    else:
        assert files.get(pending.id) == before and blobs.get(pending.id) == b"before"


def test_blobless_links_use_deletion_fence_and_bounded_project_cleanup(
    lifecycle: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Critical data safety: links drain without blob I/O and cannot escape project deletion."""
    service, files, blobs, project = lifecycle
    fields = {
        "filename": "link",
        "content_type": "application/x.omnigent-link",
        "size": 0,
        "metadata": {"factory": {"type": "link", "kind": "upload"}},
        "has_content": False,
    }
    saved = [service.register(project, **fields) for _ in range(2)]

    def no_delete(_key: str) -> None:
        raise AssertionError("Link cleanup must not delete blobs")

    monkeypatch.setattr(blobs, "delete", no_delete)
    assert not service.drain(project, blobs, max_batches=1, batch_size=1)
    with pytest.raises(OmnigentError, match="being removed"):
        service.register(project, **fields)
    assert service.drain(project, blobs, max_batches=2, batch_size=1)
    assert all(files.get(item.id) is None for item in saved)


@pytest.mark.parametrize("failure", ["put", "commit", "cleanup"])
def test_replacement_storage_failure_keeps_old_or_new_file_and_recovery_key(
    lifecycle: Any, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """A fault grid guards the non-obvious blob ownership swap and failed commit window."""
    service, files, blobs, project = lifecycle
    original = register_file(service, project)
    service.publish(project, original.id, b"notes", blobs)

    def fail(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("Storage unavailable")

    original_put = blobs.put

    # SQLAlchemy's commit event is a database fault, after the external blob write.
    def reject_replacement_commit(session: Session) -> None:
        raise OSError("Commit unavailable")

    def arm_commit_failure(key: str, data: bytes) -> None:
        original_put(key, data)
        event.listen(Session, "before_commit", reject_replacement_commit)

    try:
        with monkeypatch.context() as fault:
            if failure == "put":
                fault.setattr(blobs, "put", fail)
            elif failure == "commit":
                fault.setattr(blobs, "put", arm_commit_failure)
            else:
                fault.setattr(blobs, "delete", fail)
            if failure == "cleanup":
                result = service.replace(
                    project,
                    original.id,
                    filename="final.md",
                    content_type="text/markdown",
                    content=b"final",
                    changes={},
                    check=lambda _stored: None,
                    artifacts=blobs,
                )
                assert result.id == original.id
            else:
                with pytest.raises(OSError, match="unavailable"):
                    service.replace(
                        project,
                        original.id,
                        filename="final.md",
                        content_type="text/markdown",
                        content=b"final",
                        changes={},
                        check=lambda _stored: None,
                        artifacts=blobs,
                    )
    finally:
        if event.contains(Session, "before_commit", reject_replacement_commit):
            event.remove(Session, "before_commit", reject_replacement_commit)
    stored = files.get(original.id, session_id=scope(project))
    assert stored is not None
    assert blobs.get(stored.blob_key or stored.id) == (
        b"final" if failure == "cleanup" else b"notes"
    )
    # Stale pending publication and deferred cleanup are both durably recoverable.
    now = file_lifecycle.now_epoch()
    monkeypatch.setattr(
        file_lifecycle, "now_epoch", lambda: now + file_lifecycle.PENDING_TTL_SECONDS + 1
    )
    service.recover(project, blobs)
    assert service._page(project, "pending", limit=10) == []
    assert service._page(project, "deleting", limit=10) == []
    if failure == "cleanup":
        assert not blobs.exists(original.id)
    assert blobs.get(stored.blob_key or stored.id) == (
        b"final" if failure == "cleanup" else b"notes"
    )
    service.remove(project, original.id, blobs)
    assert not blobs.exists(stored.blob_key or stored.id)
