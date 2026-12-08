"""Owner-private project files: documents, screenshots and evidence kept with a project.

Project files share the storage scheme of ticket image attachments: a
``FileStore`` row with no session, scoped by ``source_metadata`` under
:data:`PROJECT_METADATA_KEY`, and bytes in the ``ArtifactStore``. Ticket images
therefore appear in the project's file list too, and the two routes read the
same rows.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import asdict
from typing import Any, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Form, Request, Response, UploadFile
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ConfigDict, Field

from omnigent.db.enum_codecs import COMMENT_STATUS
from omnigent.db.utils import generate_file_id, now_epoch
from omnigent.entities import Conversation, StoredFile
from omnigent.entities.project import PROJECT_IDENTITY_LABEL_KEY
from omnigent.entities.project_ticket import external_link_url
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.files import content_path as factory_content_path
from omnigent.factory.files import files_scope
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.server.assistant_source import assistant_reaches_project
from omnigent.server.auth import LEVEL_EDIT, AuthProvider
from omnigent.server.persona_mentions import person_display_name
from omnigent.server.routes._auth_helpers import attribution_user, require_user
from omnigent.server.routes.comments import AddCommentRequest, UpdateCommentRequest
from omnigent.server.routes.project_board_access import factory_project, project_board_gate
from omnigent.server.routes.project_ticket_attachments import PROJECT_METADATA_KEY
from omnigent.server.routes.scheduled_task_permissions import refuse_agent_without_source
from omnigent.server.session_orchestration import (
    require_named_source_private,
    require_private_bound_source,
)
from omnigent.server.slack_responder import responder_write_guard
from omnigent.server.system_turns import system_turn
from omnigent.stores import ConversationStore, ProjectStore
from omnigent.stores.artifact_store import ArtifactStore
from omnigent.stores.comment_store import CommentStore
from omnigent.stores.file_store import FileStore
from omnigent.stores.permission_store import PermissionStore
from omnigent.stores.project_ticket_store import ProjectTicketStore
from omnigent.util.uuid import InvalidUuidError, uuid_to_bytes

MAX_PROJECT_FILE_BYTES = 50 * 1024 * 1024
# Types a browser may render inline. Anything else, notably HTML and SVG, downloads.
_INLINE_TYPES = frozenset(
    {
        "image/png",
        "image/jpeg",
        "image/gif",
        "image/webp",
        "application/pdf",
        "text/plain",
        "video/mp4",
        "video/webm",
    }
)
# Text formats served as plain text so they preview without executing.
_TEXT_TYPES = frozenset({"text/markdown", "text/csv", "application/json", "text/x-log"})


def project_file_content_path(project_id: str, file_id: str) -> str:
    """Relative URL of a project file's bytes, also used as an ``artifact`` ticket output."""
    return f"/v1/projects/{project_id}/files/{file_id}/content"


def _hex(value: str, what: str) -> str:
    try:
        return uuid_to_bytes(value).hex()
    except InvalidUuidError as exc:
        raise OmnigentError(f"{what} not found", code=ErrorCode.NOT_FOUND) from exc


def _content_type(upload: UploadFile) -> str:
    content_type = (upload.content_type or "").split(";", 1)[0].strip().lower()
    filename = (upload.filename or "").lower()
    if not content_type or content_type == "application/octet-stream":
        if filename.endswith(".md"):
            return "text/markdown"
        if filename.endswith((".txt", ".log")):
            return "text/plain"
    return content_type or "application/octet-stream"


# Project files ("Files"): a file is in them when flagged, or by default when it's a saved
# artifact attached to no ticket. Ticket evidence stays on its ticket until added.
LIBRARY_KEY = "library"
FOLDER_KEY = "folder"
FOLDER_KIND = "folder"
MAX_FOLDER_DEPTH = 8
MAX_FOLDER_NAME_CHARS = 80
# Rows read for a project's files and folders, per narrowed query.
LIBRARY_LIMIT = 1000
# Rows read per page when walking every file in one folder (renames and deletes).
FOLDER_PAGE_SIZE = 500
# On a folder being renamed into: the folder it's taking over, so a cut-off rename can resume.
RENAMED_FROM_KEY = "renamed_from"
# A link to something kept elsewhere, such as a shared doc: a row with no bytes and its address.
LINK_KIND = "link"
LINK_URL_KEY = "link_url"
LINK_CONTENT_TYPE = "text/uri-list"


def in_project_files(metadata: dict[str, Any]) -> bool:
    """Whether a file shows in the project's Files rather than only on its ticket."""
    flag = metadata.get(LIBRARY_KEY)
    if isinstance(flag, bool):
        return flag
    return metadata.get("kind", "ticket_attachment") == "artifact" and not metadata.get(
        "ticket_id"
    )


def folder_path(raw: str) -> str:
    """A folder path in canonical form: ``"design/research"``; ``""`` is the top level."""
    parts = [part.strip() for part in raw.replace("\\", "/").split("/")]
    parts = [part for part in parts if part]
    if len(parts) > MAX_FOLDER_DEPTH:
        raise OmnigentError(
            f"Folders nest at most {MAX_FOLDER_DEPTH} deep", code=ErrorCode.INVALID_INPUT
        )
    for part in parts:
        if part in (".", "..") or len(part) > MAX_FOLDER_NAME_CHARS:
            raise OmnigentError(
                f"Not a usable folder name: {part[:40]}", code=ErrorCode.INVALID_INPUT
            )
    return "/".join(parts)


def _within(path: str, folder: str) -> bool:
    """Whether *path* is *folder* or inside it, ignoring case."""
    path, folder = path.casefold(), folder.casefold()
    return path == folder or path.startswith(folder + "/")


def _canonical(path: str, known: set[str]) -> str:
    """*path* spelled like the folders that already exist, so case never splits a folder."""
    by_key = {folder.casefold(): folder for folder in known}
    parts: list[str] = []
    for part in path.split("/") if path else []:
        candidate = "/".join([*parts, part])
        existing = by_key.get(candidate.casefold())
        parts = existing.split("/") if existing else [*parts, part]
    return "/".join(parts)


def _unique_filename(filename: str, taken: set[str]) -> str:
    """*filename*, or ``"name (2).ext"`` and so on when its folder already has one."""
    if filename.casefold() not in taken:
        return filename
    stem, dot, suffix = filename.rpartition(".")
    if not dot or not stem:
        stem, suffix = filename, ""
    extension = f".{suffix}" if suffix else ""
    number = 2
    while f"{stem} ({number}){extension}".casefold() in taken:
        number += 1
    return f"{stem} ({number}){extension}"


def _describe(project_id: str, stored: StoredFile) -> dict[str, Any]:
    metadata = stored.source_metadata or {}
    in_project = in_project_files(metadata)
    return {
        "id": stored.id,
        "filename": stored.filename,
        "title": metadata.get("title") or stored.filename,
        "bytes": stored.bytes,
        "content_type": stored.content_type,
        "created_at": stored.created_at,
        "kind": metadata.get("kind", "ticket_attachment"),
        "ticket_id": metadata.get("ticket_id"),
        "source_session_id": metadata.get("source_session_id"),
        "demo": bool(metadata.get("demo")),
        "url": project_file_content_path(project_id, stored.id),
        "link_url": metadata.get(LINK_URL_KEY) if metadata.get("kind") == LINK_KIND else None,
        "revision": metadata.get("revision", 1),
        "updated_at": metadata.get("updated_at", stored.created_at),
        "in_project": in_project,
        "folder": metadata.get(FOLDER_KEY, "") if in_project else None,
    }


class FileChange(BaseModel):
    """A project file's new folder, project-files membership, title or filename."""

    model_config = ConfigDict(extra="forbid")
    folder: str | None = Field(
        default=None, max_length=700, description='Folder to file it in; "" is the top level.'
    )
    in_project: bool | None = Field(
        default=None,
        description="False makes a ticket's file ticket-only again; true adds it to Files.",
    )
    title: str | None = Field(default=None, max_length=200)
    filename: str | None = Field(default=None, min_length=1, max_length=200)


class LinkSave(BaseModel):
    """A link to keep with the project, or a new address for one saved earlier."""

    model_config = ConfigDict(extra="forbid")
    url: str = Field(min_length=1, max_length=2048, description="An HTTP or HTTPS address.")
    title: str | None = Field(default=None, max_length=200)
    ticket_id: str | None = Field(default=None, description="The ticket it was made for.")
    folder: str | None = Field(
        default=None, max_length=700, description='Folder to keep it in; "" is the top level.'
    )
    replace_id: str | None = Field(
        default=None, description="A link saved earlier, to point at this address instead."
    )


class FolderCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str = Field(min_length=1, max_length=700)


class FolderRename(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str = Field(min_length=1, max_length=700)
    new_path: str = Field(min_length=1, max_length=700)


def create_project_files_router(
    store: ProjectTicketStore,
    file_store: FileStore,
    artifact_store: ArtifactStore,
    *,
    comment_store: CommentStore | None = None,
    auth_provider: AuthProvider | None = None,
    conversation_store: ConversationStore | None = None,
    permission_store: PermissionStore | None = None,
    project_store: ProjectStore | None = None,
) -> APIRouter:
    """Project file routes. A file's review comments use the file ID as their conversation key."""
    # A Slack thread's responder reads project files but saves or comments on none.
    router = APIRouter(
        prefix="/projects/{project_id}/files",
        dependencies=[
            Depends(
                responder_write_guard(
                    conversation_store, "Changing project files", projects=project_store
                )
            ),
            Depends(
                project_board_gate(
                    project_store, auth_provider=auth_provider, write_level=LEVEL_EDIT
                )
            ),
        ],
    )

    async def require_project(request: Request, project_id: str) -> str:
        user_id = require_user(request, auth_provider)
        refuse_agent_without_source(request, "Project file tools")
        await asyncio.to_thread(store.require_project, project_id, user_id=user_id)
        project = uuid_to_bytes(project_id).hex()
        await require_calling_session(request, user_id, project)
        return project

    async def require_calling_session(request: Request, user_id: str | None, project: str) -> None:
        """An agent's call must come from its own session, on its runner, in this project."""
        raw_source = request.headers.get(ORCHESTRATION_SOURCE_HEADER)
        if raw_source is None or conversation_store is None:
            return
        await asyncio.to_thread(
            require_named_source_private, request, user_id, conversation_store, permission_store
        )
        try:
            source_id = uuid_to_bytes(raw_source).hex()
        except InvalidUuidError as exc:
            raise OmnigentError("Invalid calling session", code=ErrorCode.FORBIDDEN) from exc
        source = await asyncio.to_thread(conversation_store.get_conversation, source_id)
        if (
            source is None
            or source.archived
            or (
                source.project_id != project
                and not await asyncio.to_thread(assistant_reaches_project, request, project)
            )
        ):
            raise OmnigentError(
                "Project file tools are scoped to their calling session's project",
                code=ErrorCode.FORBIDDEN,
            )

    async def project_file(project: str, file_id: str) -> StoredFile:
        stored = await asyncio.to_thread(file_store.get, _hex(file_id, "File"))
        metadata = (stored.source_metadata or {}) if stored is not None else {}
        if stored is None or stored.session_id is not None:
            raise OmnigentError("File not found", code=ErrorCode.NOT_FOUND)
        if metadata.get(PROJECT_METADATA_KEY) != project or metadata.get("kind") == FOLDER_KIND:
            raise OmnigentError("File not found", code=ErrorCode.NOT_FOUND)
        return stored

    async def library(project: str) -> list[StoredFile]:
        """The project's files and folder markers, newest first, narrowed in the query."""
        flagged, unflagged = await asyncio.gather(
            asyncio.to_thread(
                file_store.list_by_metadata,
                PROJECT_METADATA_KEY,
                project,
                LIBRARY_LIMIT,
                containing=[f'"{LIBRARY_KEY}": true'],
            ),
            asyncio.to_thread(
                file_store.list_by_metadata,
                PROJECT_METADATA_KEY,
                project,
                LIBRARY_LIMIT,
                containing=['"kind": "artifact"'],
                excluding=['"ticket_id"', f'"{LIBRARY_KEY}"'],
            ),
        )
        rows = {row.id: row for row in [*flagged, *unflagged]}
        kept = [row for row in rows.values() if in_project_files(row.source_metadata or {})]
        return sorted(kept, key=lambda row: (row.created_at, row.id), reverse=True)

    def folder_of(row: StoredFile) -> str:
        return (row.source_metadata or {}).get(FOLDER_KEY) or ""

    async def folder_rows(project: str, folder: str) -> list[StoredFile]:
        """Every file and folder marker in *folder* or below it, paging past any query limit."""
        found: dict[str, StoredFile] = {}
        fragments = (
            f'"{FOLDER_KEY}": {json.dumps(folder)}',
            f'"{FOLDER_KEY}": {json.dumps(folder + "/")[:-1]}',
        )
        for fragment in fragments:
            after: str | None = None
            while True:
                page = await asyncio.to_thread(
                    file_store.list_by_metadata,
                    PROJECT_METADATA_KEY,
                    project,
                    FOLDER_PAGE_SIZE,
                    containing=[fragment],
                    after=after,
                )
                if not page:
                    break
                found.update((row.id, row) for row in page)
                after = page[-1].id
        return [
            row
            for row in found.values()
            if in_project_files(row.source_metadata or {})
            and folder_of(row)
            and _within(folder_of(row), folder)
        ]

    def folders_of(rows: list[StoredFile]) -> set[str]:
        """Every folder the rows name, with each one's parents."""
        folders: set[str] = set()
        for row in rows:
            path = (row.source_metadata or {}).get(FOLDER_KEY) or ""
            parts = path.split("/") if path else []
            folders.update("/".join(parts[: index + 1]) for index in range(len(parts)))
        return folders

    def taken_names(rows: list[StoredFile], folder: str, skip: str | None = None) -> set[str]:
        return {
            row.filename.casefold()
            for row in rows
            if row.id != skip
            and (row.source_metadata or {}).get("kind") != FOLDER_KIND
            and ((row.source_metadata or {}).get(FOLDER_KEY) or "").casefold() == folder.casefold()
        }

    def refuse_agent_on_person_file(request: Request, metadata: dict[str, Any]) -> None:
        if request.headers.get(ORCHESTRATION_SOURCE_HEADER) and not metadata.get(
            "source_session_id"
        ):
            raise OmnigentError(
                "Agents can't change a file a person uploaded", code=ErrorCode.FORBIDDEN
            )

    @router.post("", status_code=201)
    async def upload_project_file(
        request: Request,
        response: Response,
        project_id: str,
        file: UploadFile,
        title: str | None = Form(default=None),
        ticket_id: str | None = Form(default=None),
        demo: bool | None = Form(default=None),
        replace_id: str | None = Form(default=None),
        folder: str | None = Form(default=None),
    ) -> dict[str, Any]:
        """Save a file to the project, or replace an earlier one's content in place.

        With ``folder`` (``""`` is the top level) it goes in the project's Files; with a
        ticket and no folder it stays on the ticket.
        """
        project = await require_project(request, project_id)
        content = await file.read(MAX_PROJECT_FILE_BYTES + 1)
        if len(content) > MAX_PROJECT_FILE_BYTES:
            raise OmnigentError(
                f"Project files must be at most {MAX_PROJECT_FILE_BYTES // (1024 * 1024)} MB",
                code=ErrorCode.INVALID_INPUT,
            )
        if not content:
            raise OmnigentError("The file is empty", code=ErrorCode.INVALID_INPUT)
        metadata: dict[str, Any] = {PROJECT_METADATA_KEY: project, "kind": "artifact"}
        if title and title.strip():
            metadata["title"] = title.strip()[:200]
        if ticket_id:
            metadata["ticket_id"] = _hex(ticket_id, "Ticket")
        # A saved video is a demo unless the saver says otherwise.
        if demo if demo is not None else _content_type(file).startswith("video/"):
            metadata["demo"] = True
        source = request.headers.get(ORCHESTRATION_SOURCE_HEADER)
        if source:
            metadata["source_session_id"] = _hex(source, "Session")
        filename = (file.filename or "file").strip()[:200] or "file"
        if folder is not None:
            rows = await library(project)
            path = _canonical(folder_path(folder), folders_of(rows))
            metadata[LIBRARY_KEY] = True
            metadata[FOLDER_KEY] = path
            skip = _hex(replace_id, "File") if replace_id else None
            filename = _unique_filename(filename, taken_names(rows, path, skip))
        if replace_id:
            replaced = await _replace(
                project, _hex(replace_id, "File"), metadata, filename, content, _content_type(file)
            )
            response.status_code = 200
            return _describe(project, replaced)
        stored = await asyncio.to_thread(
            file_store.create,
            filename=filename,
            bytes=len(content),
            content_type=_content_type(file),
            source_metadata=metadata,
        )
        try:
            await asyncio.to_thread(artifact_store.put, stored.id, content)
        except Exception:
            await asyncio.to_thread(file_store.delete, stored.id)
            raise
        return _describe(project, stored)

    async def _replace(
        project: str,
        file_id: str,
        metadata: dict[str, Any],
        filename: str,
        content: bytes,
        content_type: str,
    ) -> StoredFile:
        """Swap a project artifact's bytes, keeping its id and URL."""
        existing = await project_file(project, file_id)
        previous = existing.source_metadata or {}
        if previous.get("kind") != "artifact":
            raise OmnigentError(
                "Only a saved artifact can be replaced", code=ErrorCode.INVALID_INPUT
            )
        if metadata.get("source_session_id") and not previous.get("source_session_id"):
            raise OmnigentError(
                "Agents can't replace a file a person uploaded", code=ErrorCode.FORBIDDEN
            )
        merged = {**previous, **metadata}
        merged["revision"] = int(previous.get("revision", 1)) + 1
        merged["updated_at"] = now_epoch()
        new_key = generate_file_id()
        await asyncio.to_thread(artifact_store.put, new_key, content)
        updated = await asyncio.to_thread(
            file_store.replace_content,
            existing.id,
            blob_key=new_key,
            bytes=len(content),
            content_type=content_type,
            filename=filename,
            source_metadata=merged,
        )
        old_key = existing.blob_key or existing.id
        if updated is None:
            await asyncio.to_thread(artifact_store.delete, new_key)
            raise OmnigentError("File not found", code=ErrorCode.NOT_FOUND)
        if await asyncio.to_thread(file_store.is_blob_key_orphaned, old_key):
            await asyncio.to_thread(artifact_store.delete, old_key)
        return updated

    @router.post("/links", status_code=201)
    async def save_project_link(
        request: Request, response: Response, project_id: str, body: LinkSave
    ) -> dict[str, Any]:
        """Keep a link to something made elsewhere, such as a shared doc, as a project file.

        With a ticket and no folder it stays on the ticket; otherwise it goes in Files.
        """
        project = await require_project(request, project_id)
        try:
            url = external_link_url(body.url)
        except ValueError as exc:
            raise OmnigentError(str(exc).capitalize(), code=ErrorCode.INVALID_INPUT) from exc
        title = (body.title or "").strip()[:200]
        if body.replace_id:
            existing = await project_file(project, _hex(body.replace_id, "File"))
            metadata = dict(existing.source_metadata or {})
            if metadata.get("kind") != LINK_KIND:
                raise OmnigentError(
                    "Only a saved link can get a new address", code=ErrorCode.INVALID_INPUT
                )
            refuse_agent_on_person_file(request, metadata)
            metadata[LINK_URL_KEY] = url
            if title:
                metadata["title"] = title
            metadata["revision"] = int(metadata.get("revision", 1)) + 1
            metadata["updated_at"] = now_epoch()
            updated = await asyncio.to_thread(
                file_store.update_metadata, existing.id, source_metadata=metadata
            )
            if updated is None:
                raise OmnigentError("File not found", code=ErrorCode.NOT_FOUND)
            response.status_code = 200
            return _describe(project, updated)
        metadata: dict[str, Any] = {
            PROJECT_METADATA_KEY: project,
            "kind": LINK_KIND,
            LINK_URL_KEY: url,
        }
        if title:
            metadata["title"] = title
        if body.ticket_id:
            metadata["ticket_id"] = _hex(body.ticket_id, "Ticket")
        source = request.headers.get(ORCHESTRATION_SOURCE_HEADER)
        if source:
            metadata["source_session_id"] = _hex(source, "Session")
        filename = title or urlsplit(url).hostname or "Link"
        if body.folder is not None or not body.ticket_id:
            rows = await library(project)
            path = _canonical(folder_path(body.folder or ""), folders_of(rows))
            metadata[LIBRARY_KEY] = True
            metadata[FOLDER_KEY] = path
            filename = _unique_filename(filename, taken_names(rows, path))
        stored = await asyncio.to_thread(
            file_store.create,
            filename=filename,
            bytes=0,
            content_type=LINK_CONTENT_TYPE,
            source_metadata=metadata,
        )
        return _describe(project, stored)

    @router.get("")
    async def list_project_files(
        request: Request,
        project_id: str,
        since: float | None = None,
        ticket_id: str | None = None,
        kind: Literal["artifact", "link", "demo", "ticket_attachment"] | None = None,
        scope: Literal["project", "ticket"] | None = None,
        folder: str | None = None,
    ) -> dict[str, Any]:
        """The project's files, newest first, optionally filtered by time, ticket or kind.

        ``scope=project`` lists the project's Files and returns its ``folders``; ``folder``
        then keeps one folder's files. ``scope=ticket`` lists files kept only on tickets.
        """
        project = await require_project(request, project_id)
        result: dict[str, Any] = {}
        if scope == "project":
            rows = await library(project)
            known = folders_of(rows)
            result["folders"] = sorted(known, key=str.casefold)
            if folder is not None:
                wanted = folder_path(folder).casefold()
                rows = [
                    row
                    for row in rows
                    if ((row.source_metadata or {}).get(FOLDER_KEY) or "").casefold() == wanted
                ]
        else:
            rows = await asyncio.to_thread(
                file_store.list_by_metadata, PROJECT_METADATA_KEY, project
            )
            if scope == "ticket":
                rows = [row for row in rows if not in_project_files(row.source_metadata or {})]
        rows = [row for row in rows if (row.source_metadata or {}).get("kind") != FOLDER_KIND]
        files = [_describe(project, row) for row in rows]
        wanted_ticket = _hex(ticket_id, "Ticket") if ticket_id else None
        files = [
            item
            for item in files
            if (since is None or item["created_at"] >= since)
            and (wanted_ticket is None or item["ticket_id"] == wanted_ticket)
            and (kind is None or (item["demo"] if kind == "demo" else item["kind"] == kind))
        ]
        return {"data": files, **result}

    @router.post("/folders", status_code=201)
    async def create_project_folder(
        request: Request, project_id: str, body: FolderCreate
    ) -> dict[str, Any]:
        """Add a folder (and any missing parents) to the project's Files; idempotent."""
        project = await require_project(request, project_id)
        rows = await library(project)
        known = folders_of(rows)
        path = _canonical(folder_path(body.path), known)
        if not path:
            raise OmnigentError("Give the folder a name", code=ErrorCode.INVALID_INPUT)
        if path not in known:
            await asyncio.to_thread(
                file_store.create,
                filename=path.rsplit("/", 1)[-1],
                bytes=0,
                content_type="inode/directory",
                source_metadata={
                    PROJECT_METADATA_KEY: project,
                    "kind": FOLDER_KIND,
                    LIBRARY_KEY: True,
                    FOLDER_KEY: path,
                },
            )
        return {"path": path}

    @router.patch("/folders")
    async def rename_project_folder(
        request: Request, project_id: str, body: FolderRename
    ) -> dict[str, Any]:
        """Rename or move a folder with everything in it; rerunning a cut-off rename resumes it."""
        project = await require_project(request, project_id)
        if request.headers.get(ORCHESTRATION_SOURCE_HEADER):
            raise OmnigentError("Only people can rename or move folders", code=ErrorCode.FORBIDDEN)
        known = folders_of(await library(project))
        source = _canonical(folder_path(body.path), known)
        target = folder_path(body.new_path)
        if not source:
            raise OmnigentError("Folder not found", code=ErrorCode.NOT_FOUND)
        if not target:
            raise OmnigentError("Give the folder a name", code=ErrorCode.INVALID_INPUT)
        case_only = target.casefold() == source.casefold()
        if _within(target, source) and not case_only:
            raise OmnigentError("A folder can't move into itself", code=ErrorCode.INVALID_INPUT)
        inside = await folder_rows(project, source)
        if case_only:
            # A cut-off case-only rename leaves both spellings; case-sensitive stores need each.
            seen = {row.id for row in inside}
            for spelling in {folder_path(body.path), target} - {source}:
                inside += [
                    row for row in await folder_rows(project, spelling) if row.id not in seen
                ]
                seen.update(row.id for row in inside)
        taken = [] if case_only else await folder_rows(project, target)
        # The target's marker carries the source while the move runs; finding it resumes.
        intent = next(
            (
                row
                for row in taken
                if (row.source_metadata or {}).get("kind") == FOLDER_KIND
                and folder_of(row).casefold() == target.casefold()
                and str((row.source_metadata or {}).get(RENAMED_FROM_KEY, "")).casefold()
                == source.casefold()
            ),
            None,
        )
        if not inside and intent is None:
            raise OmnigentError("Folder not found", code=ErrorCode.NOT_FOUND)
        if taken and intent is None:
            raise OmnigentError("A folder with that name already exists", code=ErrorCode.CONFLICT)
        if intent is not None:
            target = folder_of(intent)
        else:
            target = _canonical(
                target, {folder for folder in known if not _within(folder, source)}
            )
            if not case_only:
                intent = await asyncio.to_thread(
                    file_store.create,
                    filename=target.rsplit("/", 1)[-1],
                    bytes=0,
                    content_type="inode/directory",
                    source_metadata={
                        PROJECT_METADATA_KEY: project,
                        "kind": FOLDER_KIND,
                        LIBRARY_KEY: True,
                        FOLDER_KEY: target,
                        RENAMED_FROM_KEY: source,
                    },
                )
        moved = 0
        for row in inside:
            metadata = row.source_metadata or {}
            path = folder_of(row)
            if case_only and (path == target or path.startswith(target + "/")):
                continue
            renamed = target + path[len(source) :]
            marker = metadata.get("kind") == FOLDER_KIND
            if marker and not case_only and renamed.casefold() == target.casefold():
                # The source's own marker; the target's marker now stands for the folder.
                await asyncio.to_thread(file_store.delete, row.id)
                continue
            await asyncio.to_thread(
                file_store.update_metadata,
                row.id,
                source_metadata={**metadata, FOLDER_KEY: renamed},
                filename=renamed.rsplit("/", 1)[-1] if marker else None,
            )
            moved += not marker
        # Finish this rename's intent, and drop any stale one an abandoned rename of the
        # same source left elsewhere, so a later rename into that name is refused again.
        intents = await asyncio.to_thread(
            file_store.list_by_metadata,
            PROJECT_METADATA_KEY,
            project,
            FOLDER_PAGE_SIZE,
            containing=[f'"{RENAMED_FROM_KEY}": '],
        )
        pending = {row.id: row for row in [*([intent] if intent is not None else []), *intents]}
        for row in pending.values():
            metadata = row.source_metadata or {}
            if str(metadata.get(RENAMED_FROM_KEY, "")).casefold() != source.casefold():
                continue
            finished = {key: value for key, value in metadata.items() if key != RENAMED_FROM_KEY}
            await asyncio.to_thread(file_store.update_metadata, row.id, source_metadata=finished)
        return {"path": target, "moved": moved}

    @router.delete("/folders", status_code=204)
    async def delete_project_folder(request: Request, project_id: str, path: str) -> Response:
        """Delete an empty folder and any empty folders inside it."""
        project = await require_project(request, project_id)
        if request.headers.get(ORCHESTRATION_SOURCE_HEADER):
            raise OmnigentError("Only people can delete folders", code=ErrorCode.FORBIDDEN)
        folder = _canonical(folder_path(path), folders_of(await library(project)))
        inside = await folder_rows(project, folder) if folder else []
        if not inside:
            raise OmnigentError("Folder not found", code=ErrorCode.NOT_FOUND)
        if any((row.source_metadata or {}).get("kind") != FOLDER_KIND for row in inside):
            raise OmnigentError("Move or delete the folder's files first", code=ErrorCode.CONFLICT)
        for row in inside:
            await asyncio.to_thread(file_store.delete, row.id)
        return Response(status_code=204)

    @router.patch("/{file_id}")
    async def update_project_file(
        request: Request, project_id: str, file_id: str, body: FileChange
    ) -> dict[str, Any]:
        """Move, rename or retitle a file, or add it to or take it out of the project's Files."""
        project = await require_project(request, project_id)
        stored = await project_file(project, file_id)
        metadata = dict(stored.source_metadata or {})
        refuse_agent_on_person_file(request, metadata)
        if body.in_project is False:
            if body.folder is not None:
                raise OmnigentError(
                    "A file taken out of Files has no folder", code=ErrorCode.INVALID_INPUT
                )
            if not metadata.get("ticket_id"):
                raise OmnigentError(
                    "A file not attached to a ticket stays in Files; delete it instead",
                    code=ErrorCode.INVALID_INPUT,
                )
            metadata[LIBRARY_KEY] = False
            metadata.pop(FOLDER_KEY, None)
        filename = (body.filename or "").strip()[:200] or stored.filename
        if (
            body.folder is not None
            or body.in_project
            or (body.filename and in_project_files(metadata))
        ):
            rows = await library(project)
            current = metadata.get(FOLDER_KEY) or ""
            path = (
                _canonical(folder_path(body.folder), folders_of(rows))
                if body.folder is not None
                else current
            )
            metadata[LIBRARY_KEY] = True
            metadata[FOLDER_KEY] = path
            filename = _unique_filename(filename, taken_names(rows, path, stored.id))
        if body.title is not None:
            if body.title.strip():
                metadata["title"] = body.title.strip()[:200]
            else:
                metadata.pop("title", None)
        metadata["updated_at"] = now_epoch()
        updated = await asyncio.to_thread(
            file_store.update_metadata,
            stored.id,
            source_metadata=metadata,
            filename=filename if filename != stored.filename else None,
        )
        if updated is None:
            raise OmnigentError("File not found", code=ErrorCode.NOT_FOUND)
        return _describe(project, updated)

    @router.get("/{file_id}")
    async def get_project_file(request: Request, project_id: str, file_id: str) -> dict[str, Any]:
        project = await require_project(request, project_id)
        return _describe(project, await project_file(project, file_id))

    @router.get("/{file_id}/content")
    async def project_file_content(request: Request, project_id: str, file_id: str) -> Response:
        project = await require_project(request, project_id)
        # Links written before Factory's files moved under /factory/ still point here.
        if await factory_project(request, project_store, project) is not None:
            stored_factory_file = await asyncio.to_thread(file_store.get, _hex(file_id, "File"))
            if stored_factory_file is not None and stored_factory_file.session_id == files_scope(
                project
            ):
                return RedirectResponse(factory_content_path(project_id, file_id), status_code=307)
        stored = await project_file(project, file_id)
        metadata = stored.source_metadata or {}
        link = metadata.get("kind") == LINK_KIND
        # A replaced artifact keeps its URL, so caches revalidate against its blob, or for a
        # link, its revision.
        etag = (
            f'"{stored.id}.{metadata.get("revision", 1)}"'
            if link
            else f'"{stored.blob_key or stored.id}"'
        )
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers={"ETag": etag})
        if link:
            # A link keeps no bytes here, so its content is its address as plain text.
            content = f"{metadata.get(LINK_URL_KEY, '')}\n".encode()
            media_type = "text/plain"
        else:
            content = await asyncio.to_thread(artifact_store.get, stored.blob_key or stored.id)
            media_type = stored.content_type or "application/octet-stream"
        if media_type in _TEXT_TYPES:
            media_type = "text/plain"
        disposition = "inline" if media_type in _INLINE_TYPES else "attachment"
        safe_name = stored.filename.replace('"', "").replace("\\", "")
        return Response(
            content,
            media_type=f"{media_type}; charset=utf-8"
            if media_type == "text/plain"
            else media_type,
            headers={
                "Cache-Control": "private, no-cache",
                "ETag": etag,
                "Content-Disposition": f'{disposition}; filename="{safe_name}"',
                "Content-Security-Policy": "sandbox",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @router.delete("/{file_id}", status_code=204)
    async def delete_project_file(request: Request, project_id: str, file_id: str) -> Response:
        project = await require_project(request, project_id)
        stored = await project_file(project, file_id)
        await asyncio.to_thread(file_store.delete, stored.id)
        if comment_store is not None:
            await asyncio.to_thread(comment_store.remove_conversation, stored.id)
        if (stored.source_metadata or {}).get("kind") == LINK_KIND:
            return Response(status_code=204)
        blob_key = stored.blob_key or stored.id
        if await asyncio.to_thread(file_store.is_blob_key_orphaned, blob_key):
            await asyncio.to_thread(artifact_store.delete, blob_key)
        return Response(status_code=204)

    if comment_store is not None:
        agents = _CommentAgents(auth_provider, conversation_store, permission_store, project_store)
        _add_comment_routes(
            router, comment_store, require_project, project_file, auth_provider, agents, store
        )
    return router


class AddressFileComments(BaseModel):
    """Which open comments to send; omit to send all of the file's open comments."""

    comment_ids: list[str] | None = Field(default=None, max_length=200)


def _address_message(stored: StoredFile, rows: list[Any], user_id: str | None) -> str:
    """The turn that hands a file's open comments to an agent."""
    title = (stored.source_metadata or {}).get("title") or stored.filename
    who = person_display_name(user_id) if user_id else "Someone"
    lines = [
        f'{who} asked you to address {len(rows)} open comment(s) on the project file "{title}" '
        f"(file_id {stored.id}).",
        "",
    ]
    for number, row in enumerate(rows, 1):
        anchor = (row.anchor_content or "").strip().replace("\n", " ")[:200]
        author = person_display_name(row.created_by) if row.created_by else "someone"
        lines.append(f'{number}. On "{anchor}", {author} wrote: {row.body.strip()}')
    lines += [
        "",
        "For each one, decide what to do and act on it where you can. Then use "
        "sys_project_file_comments to reply with what you did or decided, and resolve it "
        "(comment_ids come from its list action). Project files can't be edited in place, "
        "so don't save a second copy of this file; if the text itself needs to change, say "
        "so in your reply.",
    ]
    return "\n".join(lines)


class _CommentAgents:
    """Who an agent's file-comment call acts as: its own session, in the file's project."""

    def __init__(
        self,
        auth_provider: AuthProvider | None,
        conversations: ConversationStore | None,
        permissions: PermissionStore | None,
        projects: ProjectStore | None,
    ) -> None:
        self.auth_provider = auth_provider
        self.conversations = conversations
        self.permissions = permissions
        self.projects = projects

    async def source(self, request: Request, project: str) -> Conversation | None:
        """The calling agent's session, or ``None`` for a person.

        An agent call must come from its own bound runner, in this file's project;
        otherwise it's refused rather than treated as the person it runs for.
        """
        if ORCHESTRATION_SOURCE_HEADER not in request.headers:
            refuse_agent_without_source(request, "Agent file comments")
            return None
        if self.conversations is None or self.permissions is None:
            raise OmnigentError(
                "Agents can't use project file comments here", code=ErrorCode.FORBIDDEN
            )
        user_id = require_user(request, self.auth_provider)
        if user_id is None:
            raise OmnigentError("Agent file comments require an owner", code=ErrorCode.FORBIDDEN)
        source = await asyncio.to_thread(
            require_private_bound_source, request, user_id, self.conversations, self.permissions
        )
        if source.archived or (
            source.project_id != project
            and not await asyncio.to_thread(assistant_reaches_project, request, project)
        ):
            raise OmnigentError(
                "Agents can only use comments on their own project's files",
                code=ErrorCode.FORBIDDEN,
            )
        return source

    async def recipients(
        self, project: str, stored: StoredFile, tickets: ProjectTicketStore, user_id: str | None
    ) -> list[tuple[str, str]]:
        """Who a file's comments go to, in order: (name, session ID) pairs.

        The linked ticket's assignee, then the session that saved the file, then the Lead.
        """
        if self.projects is None:
            return []
        entity = await asyncio.to_thread(self.projects.get, project, user_id=user_id)
        if entity is None:
            return []
        identities = await asyncio.to_thread(
            self.projects.list_identities, project, user_id=user_id
        )
        found: list[tuple[str, str]] = []
        metadata = stored.source_metadata or {}
        ticket_id = metadata.get("ticket_id")
        if ticket_id:
            try:
                ticket = await asyncio.to_thread(tickets.get, project, ticket_id, user_id=user_id)
            except OmnigentError:
                ticket = None
            assignee = next(
                (
                    label.get("value")
                    for label in (ticket or {}).get("labels") or []
                    if label.get("key") == "assignee"
                ),
                None,
            )
            identity = next(
                (
                    item
                    for item in identities
                    if isinstance(assignee, str)
                    and item.name.casefold() == assignee.strip().casefold()
                ),
                None,
            )
            if identity is not None and identity.active_session_id:
                found.append((identity.name, identity.active_session_id))
        source = metadata.get("source_session_id")
        if isinstance(source, str) and source:
            found.append(("the agent that saved it", source))
        if entity.main_session_id:
            found.append(("Lead", entity.main_session_id))
        return list(dict.fromkeys(found))

    async def reachable(self, session_id: str, project: str) -> bool:
        """Whether a recipient session still exists, unarchived, in this project."""
        if self.conversations is None:
            return False
        conversation = await asyncio.to_thread(self.conversations.get_conversation, session_id)
        return (
            conversation is not None
            and not conversation.archived
            and conversation.project_id == project
        )

    async def author(self, source: Conversation, user_id: str | None) -> str:
        """How an agent's comment is signed: its role, marked as an agent."""
        name = "Agent"
        project = (
            await asyncio.to_thread(self.projects.get, source.project_id, user_id=user_id)
            if self.projects is not None and source.project_id
            else None
        )
        identity_id = (source.labels or {}).get(PROJECT_IDENTITY_LABEL_KEY)
        if project is not None and identity_id and self.projects is not None:
            identity = await asyncio.to_thread(
                self.projects.get_identity, project.id, identity_id, user_id=user_id
            )
            name = identity.name if identity is not None else name
        elif project is not None and source.id in {
            project.main_session_id,
            *project.retired_main_session_ids,
        }:
            name = "Lead"
        return f"{name} (agent)"


def _add_comment_routes(
    router: APIRouter,
    comments: CommentStore,
    require_project: Any,
    project_file: Any,
    auth_provider: AuthProvider | None,
    agents: _CommentAgents,
    tickets: ProjectTicketStore,
) -> None:
    """Review comments on a project file, in the session comments wire format.

    Agents may read, add and resolve comments, signed as themselves; only people
    may rewrite or delete one.
    """

    async def file_and_agent(
        request: Request, project_id: str, file_id: str
    ) -> tuple[str, Conversation | None]:
        project = await require_project(request, project_id)
        source = await agents.source(request, project)
        return (await project_file(project, file_id)).id, source

    async def owned_file(request: Request, project_id: str, file_id: str) -> str:
        return (await file_and_agent(request, project_id, file_id))[0]

    @router.get("/{file_id}/comments")
    async def list_project_file_comments(
        request: Request, project_id: str, file_id: str, path: str | None = None
    ) -> dict[str, Any]:
        key = await owned_file(request, project_id, file_id)
        rows = await asyncio.to_thread(comments.list_for_conversation, key, path=path)
        return {"comments": [asdict(row) for row in rows], "next_cursor": None}

    @router.post("/{file_id}/comments")
    async def add_project_file_comment(
        request: Request, project_id: str, file_id: str, body: AddCommentRequest
    ) -> dict[str, Any]:
        key, source = await file_and_agent(request, project_id, file_id)
        if body.anchor_metadata is not None:
            raise OmnigentError(
                "Project files take text comments only", code=ErrorCode.INVALID_INPUT
            )
        user_id = require_user(request, auth_provider)
        author = (
            await agents.author(source, user_id)
            if source is not None
            else attribution_user(user_id)
        )
        comment = await asyncio.to_thread(
            comments.add,
            conversation_id=key,
            path=body.path,
            body=body.body,
            start_index=body.start_index,
            end_index=body.end_index,
            anchor_content=body.anchor_content,
            created_by=author,
        )
        return asdict(comment)

    @router.patch("/{file_id}/comments/{comment_id}")
    async def update_project_file_comment(
        request: Request,
        project_id: str,
        file_id: str,
        comment_id: str,
        body: UpdateCommentRequest,
    ) -> dict[str, Any]:
        key, source = await file_and_agent(request, project_id, file_id)
        if source is not None and body.body is not None:
            raise OmnigentError(
                "Agents can resolve or reopen a comment but not rewrite it; reply instead",
                code=ErrorCode.FORBIDDEN,
            )
        if body.status is not None and body.status not in COMMENT_STATUS:
            raise OmnigentError(
                f"status must be one of {sorted(COMMENT_STATUS)}", code=ErrorCode.INVALID_INPUT
            )
        updated = await asyncio.to_thread(
            comments.update_comment, comment_id, key, status=body.status, body=body.body
        )
        if updated is None:
            raise OmnigentError("Comment not found", code=ErrorCode.NOT_FOUND)
        return asdict(updated)

    @router.post("/{file_id}/comments/address")
    async def address_project_file_comments(
        request: Request, project_id: str, file_id: str, body: AddressFileComments
    ) -> dict[str, Any]:
        """Send a file's open comments to the agent who should handle them.

        That's the linked ticket's assignee, else the session that saved the file,
        else the project's Lead. Only a person can send them.
        """
        project = await require_project(request, project_id)
        if await agents.source(request, project) is not None:
            raise OmnigentError("Only a person can send comments", code=ErrorCode.FORBIDDEN)
        stored = await project_file(project, file_id)
        user_id = require_user(request, auth_provider)
        rows = await asyncio.to_thread(comments.list_for_conversation, stored.id)
        wanted = set(body.comment_ids or [])
        open_rows = [
            row for row in rows if row.status == "draft" and (not wanted or row.id in wanted)
        ]
        if not open_rows:
            raise OmnigentError("There are no open comments to send", code=ErrorCode.INVALID_INPUT)
        recipients = await agents.recipients(project, stored, tickets, user_id)
        text = system_turn(_address_message(stored, open_rows, user_id), "File comments")
        stable_id = hashlib.md5(
            "|".join(
                [stored.id, *sorted(f"{row.id}:{row.updated_at}" for row in open_rows)]
            ).encode()
        ).hexdigest()
        notifications = getattr(request.app.state, "project_ticket_notifications", None)
        if notifications is None or agents.projects is None:
            raise OmnigentError("Agents can't be reached here", code=ErrorCode.RUNNER_UNAVAILABLE)
        project_entity = await asyncio.to_thread(agents.projects.get, project, user_id=user_id)
        for name, session_id in recipients:
            if not await agents.reachable(session_id, project):
                continue
            # The first existing recipient keeps the turn even while it's offline, so a
            # second agent doesn't answer the same comments when the first one returns.
            delivered = await notifications.deliver_to_session(
                request.app, project_entity, session_id, stable_id=stable_id, text=text
            )
            return {
                "sent": len(open_rows),
                "session_id": session_id,
                "recipient": name,
                "queued": not delivered,
            }
        raise OmnigentError(
            "No agent is available to take these comments; open the Lead and try again",
            code=ErrorCode.CONFLICT,
        )

    @router.delete("/{file_id}/comments/{comment_id}", status_code=204)
    async def delete_project_file_comment(
        request: Request, project_id: str, file_id: str, comment_id: str
    ) -> Response:
        key, source = await file_and_agent(request, project_id, file_id)
        if source is not None:
            raise OmnigentError(
                "Only a person can delete a comment; resolve it instead",
                code=ErrorCode.FORBIDDEN,
            )
        if await asyncio.to_thread(comments.delete, comment_id, key) is None:
            raise OmnigentError("Comment not found", code=ErrorCode.NOT_FOUND)
        return Response(status_code=204)
