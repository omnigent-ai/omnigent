"""Folders in a Factory project's files: a path kept in each file's metadata.

A file's folder is a canonical path, such as ``design/research``, in its Factory
metadata; a file without one is at the top level. Names are compared exactly, so
``Design`` and ``design`` are two folders. Saving or moving a file into a folder
also registers that folder and its parents as placeholders, so empty folders exist
too. A placeholder is a zero-byte row with one id per path, kept under the project's
folders scope: a reserved id like the files scope, which no session has, so core file
routes never reach it. The folders list reads that scope through
``ix_files_session_id_created_at`` in bounded pages.

The project's folders are the registered paths, their parents, and the folders its files
name; a client builds the tree from all three. Removing a folder removes its placeholder
only, so no request scans the project's files to check that it's empty: a folder still
holding files goes on being named by them. Placeholders have no bytes, so cleanup never
checks blobs.
"""

from __future__ import annotations

import json
import unicodedata
import uuid
from typing import TYPE_CHECKING, Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlFile, current_workspace_id
from omnigent.db.utils import now_epoch
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.access import FactoryCaller
from omnigent.factory.ticket_store import parse_id
from omnigent.factory.tickets import require_level
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ

if TYPE_CHECKING:
    from omnigent.factory.runtime import FactoryRuntime
    from omnigent.stores.file_store import FileStore

#: The namespace of every project's folders scope and placeholder ids. Changing it would
#: lose every stored folder.
FACTORY_FOLDERS_NAMESPACE = uuid.UUID("8b3e6f21-4c7d-4a09-b5e2-1f9d3c6a7e40")
FOLDER_KEY = "folder"
FOLDER_MAX_DEPTH = 8
FOLDER_NAME_MAX_CHARS = 80
#: The longest canonical path: the deepest folder with the longest names.
FOLDER_PATH_MAX_CHARS = FOLDER_MAX_DEPTH * (FOLDER_NAME_MAX_CHARS + 1)
FOLDER_PAGE_MAX = 100
FOLDER_CONTENT_TYPE = "inode/directory"
#: Placeholder rows each transaction of a project delete removes.
FOLDER_DELETE_BATCH = 100
_METADATA_KEY = "factory"


def _invalid(message: str) -> OmnigentError:
    return OmnigentError(message, code=ErrorCode.INVALID_INPUT)


def folder_path(raw: str) -> str:
    """*raw* as a canonical folder path, such as ``"design/research"``; ``""`` is the top.

    Slashes or backslashes separate names, which are trimmed; empty names are skipped.

    :raises OmnigentError: ``INVALID_INPUT`` for a path too deep or a name that is
        ``.``, ``..``, too long or holds control characters.
    """
    parts = [
        unicodedata.normalize("NFC", part).strip() for part in raw.replace("\\", "/").split("/")
    ]
    parts = [part for part in parts if part]
    if len(parts) > FOLDER_MAX_DEPTH:
        raise _invalid(f"Folders nest at most {FOLDER_MAX_DEPTH} deep")
    for part in parts:
        if (
            part in (".", "..")
            or len(part) > FOLDER_NAME_MAX_CHARS
            or any(unicodedata.category(char)[0] == "C" for char in part)
        ):
            raise _invalid(
                f"Folder names are 1 to {FOLDER_NAME_MAX_CHARS} characters, without control "
                "characters, and can't be . or .."
            )
    return "/".join(parts)


def _project_key(project_id: str) -> str:
    project = parse_id(project_id)
    if project is None:
        raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
    return project


def folders_scope(project_id: str) -> str:
    """The reserved ``session_id`` that a project's folder placeholders are stored under."""
    return uuid.uuid5(FACTORY_FOLDERS_NAMESPACE, _project_key(project_id)).hex


def _placeholder_id(project_id: str, path: str) -> str:
    return uuid.uuid5(FACTORY_FOLDERS_NAMESPACE, f"{_project_key(project_id)}/{path}").hex


def _file_store(factory: FactoryRuntime) -> FileStore:
    if factory.file_store is None or factory.artifact_store is None:
        raise _invalid("This server doesn't keep project files")
    return factory.file_store


def register_folder(factory: FactoryRuntime, caller: FactoryCaller, path: str) -> None:
    """Register canonical *path* and its parents as placeholders; already there is fine.

    Reads at most one placeholder per level, by primary key.
    """
    _file_store(factory)
    project_id = caller.project.id
    scope = folders_scope(project_id)
    parts = path.split("/") if path else []
    created_at = now_epoch()

    def write(session: Session) -> None:
        for depth in range(1, len(parts) + 1):
            prefix = "/".join(parts[:depth])
            placeholder = _placeholder_id(project_id, prefix)
            if session.get(SqlFile, (current_workspace_id(), placeholder)) is not None:
                continue
            fields = {
                "kind": "folder",
                FOLDER_KEY: prefix,
                "user_id": caller.user_id,
                "session_id": caller.source_session_id,
            }
            try:
                with session.begin_nested():
                    session.add(
                        SqlFile(
                            id=placeholder,
                            created_at=created_at,
                            filename=parts[depth - 1],
                            bytes=0,
                            content_type=FOLDER_CONTENT_TYPE,
                            session_id=scope,
                            blob_key=placeholder,
                            source_metadata=json.dumps(
                                {
                                    _METADATA_KEY: {
                                        key: value for key, value in fields.items() if value
                                    }
                                }
                            ),
                        )
                    )
            except IntegrityError:
                # A concurrent registration may have committed after our snapshot.
                continue

    factory.file_lifecycle.run_locked(project_id, "register_project_folders", write)


def list_folders(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    *,
    after: str | None = None,
    limit: int = FOLDER_PAGE_MAX,
) -> dict[str, Any]:
    """One page of the project's registered folders, by when each was registered.

    Folders registered in the same second come in id order, so a child can come before
    its parent, and a parent may be only implied by its child's path.
    """
    require_level(caller, LEVEL_READ)
    file_store = _file_store(factory)
    cursor = parse_id(after) if after else None
    if after and cursor is None:
        raise _invalid("malformed cursor")
    page = file_store.list(
        folders_scope(caller.project.id),
        limit=max(1, min(limit, FOLDER_PAGE_MAX)),
        after=cursor,
        order="asc",
    )
    data = []
    for row in page.data:
        fields = (row.source_metadata or {}).get(_METADATA_KEY) or {}
        data.append({"path": fields.get(FOLDER_KEY, row.filename), "created_at": row.created_at})
    return {"data": data, "next_cursor": page.last_id if page.has_more else None}


def _named_path(raw: str) -> str:
    path = folder_path(raw)
    if not path:
        raise _invalid("Give the folder a name")
    return path


def create_folder(factory: FactoryRuntime, caller: FactoryCaller, raw_path: str) -> dict[str, Any]:
    """Register a folder and its parents (Editor); creating one that exists is fine."""
    require_level(caller, LEVEL_EDIT)
    path = _named_path(raw_path)
    register_folder(factory, caller, path)
    return {"object": "factory.folder", "path": path}


def delete_folder(factory: FactoryRuntime, caller: FactoryCaller, raw_path: str) -> str:
    """Remove a folder's placeholder (Editor); files that still name the folder keep it.

    Its files and subfolders keep their paths.

    :returns: The folder's canonical path.
    :raises OmnigentError: ``NOT_FOUND`` when the folder has no placeholder.
    """
    require_level(caller, LEVEL_EDIT)
    path = _named_path(raw_path)
    project_id = caller.project.id
    removed = _file_store(factory).delete(
        _placeholder_id(project_id, path), session_id=folders_scope(project_id)
    )
    if not removed:
        raise OmnigentError("Folder not found", code=ErrorCode.NOT_FOUND)
    return path


def delete_project_folders(file_store: FileStore, project_id: str, *, max_batches: int) -> bool:
    """Delete a project's placeholders in batches through the scope's index.

    :returns: ``False`` when placeholders remain after *max_batches*, so the caller must
        keep the project and try again; otherwise ``True``.
    """
    scope = folders_scope(project_id)
    for _ in range(max_batches):
        # Placeholders own no bytes and no other row shares their ids, so the returned
        # blob keys need no orphan check.
        deleted, _blob_keys = file_store.delete_session_files_batch(
            scope, limit=FOLDER_DELETE_BATCH
        )
        if deleted < FOLDER_DELETE_BATCH:
            return True
    return False
