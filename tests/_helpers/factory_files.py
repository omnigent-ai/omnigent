"""Coordinated Factory file storage for lifecycle and cross-backend coordination tests."""

from __future__ import annotations

import uuid
from pathlib import Path

from omnigent.entities import StoredFile
from omnigent.factory.file_lifecycle import FactoryFileLifecycle
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

FILE_OWNER = "owner@example.com"


def file_lifecycle_project(
    db_uri: str, blob_root: Path
) -> tuple[FactoryFileLifecycle, SqlAlchemyFileStore, LocalArtifactStore, str]:
    """A new Factory-enabled project with a lifecycle and file store on *db_uri*.

    Blobs live under *blob_root*. Returns the lifecycle, file store, artifact store and
    project id.
    """
    project_id = uuid.uuid4().hex
    SqlAlchemyProjectStore(db_uri).create(project_id, "Files", FILE_OWNER)
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project_id, actor_user_id=FILE_OWNER, changes={"enabled": True}
    )
    files = SqlAlchemyFileStore(db_uri)
    return (
        FactoryFileLifecycle(files, db_uri),
        files,
        LocalArtifactStore(str(blob_root)),
        project_id,
    )


def register_file(lifecycle: FactoryFileLifecycle, project_id: str) -> StoredFile:
    """Register one pending five-byte text upload for *project_id*."""
    return lifecycle.register(
        project_id,
        filename="notes.txt",
        content_type="text/plain",
        size=5,
        metadata={"factory": {"kind": "upload"}},
    )
