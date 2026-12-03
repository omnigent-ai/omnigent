"""A Factory project's files and its tickets' attachments, kept in the core ``files`` table.

A project's files are stored under its files scope: a reserved id, made from the project
id, kept as the rows' ``session_id``. It never equals a real session's id, since those
are random. Core file routes and the content resolver look a file up through its
session, and no session has this id, so they never serve these files. Only Factory's
routes and tools do, after the project's own checks. Listings read the scope newest
first through ``ix_files_session_id_created_at``.

A file attached to a ticket is also recorded as an ``output`` event on that ticket, and
a ticket's attachments are read from those events rather than by filtering files.

Reading needs Viewer, and saving or deleting a file needs Editor. An agent may delete
only files that agents saved. Routes and tools call these only after the Factory gate,
so while the ``factory`` flag is off or the project hasn't turned Factory on, they read
no file.
"""

from __future__ import annotations

import json
import logging
import unicodedata
import uuid
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any

from omnigent.db.db_models import MAX_STORED_VALUE_BYTES
from omnigent.entities import StoredFile
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.access import FactoryCaller
from omnigent.factory.file_folders import FOLDER_KEY, folder_path, register_folder
from omnigent.factory.instructions import fenced_data
from omnigent.factory.ticket_store import (
    EVENT_PAGE_MAX,
    TicketEvent,
    TicketEventCapError,
    TicketStoreError,
    parse_id,
)
from omnigent.factory.tickets import require_level
from omnigent.runtime.content_resolver import (
    MAX_ATTACHMENT_UPLOAD_BYTES,
    _is_text_like_attachment,
    _resolve_content_type,
    attachment_text_type_for_extension,
    attachment_upload_limit,
)
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ

if TYPE_CHECKING:
    from omnigent.factory.runtime import FactoryRuntime
    from omnigent.stores.artifact_store import ArtifactStore
    from omnigent.stores.file_store import FileStore

_logger = logging.getLogger(__name__)

#: The namespace of every project's files scope. Changing it would lose every stored file.
FACTORY_FILES_NAMESPACE = uuid.UUID("5d0c7f3e-2b8a-4e61-9a47-0c2f6b1d8e93")
#: How a file came to the project: a person uploaded it, or an agent saved it.
KINDS = ("upload", "artifact")
OUTPUT_EVENT = "output"
FILE_PAGE_MAX = 100
FILE_PAGE_DEFAULT = 50
ATTACHMENT_PAGE_DEFAULT = 20
FILENAME_MAX_CHARS = 255
CONTENT_TYPE_MAX_CHARS = 256
TITLE_MAX_CHARS = 200
DESCRIPTION_MAX_CHARS = 2_000
#: File rows each transaction of a project delete removes.
FILE_DELETE_BATCH = 100
#: The tag that fences file names and contents returned to an agent.
DATA_TAG = "project_file_data"
#: Where a file row's ``source_metadata`` keeps Factory's fields.
_METADATA_KEY = "factory"


@dataclass(frozen=True)
class Upload:
    """A file to save: its name, the type its sender declared, and its bytes."""

    filename: str
    content_type: str | None
    content: bytes


def files_scope(project_id: str) -> str:
    """The reserved ``session_id`` that a project's files are stored under."""
    project = parse_id(project_id)
    if project is None:
        raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
    return uuid.uuid5(FACTORY_FILES_NAMESPACE, project).hex


def content_path(project_id: str, file_id: str) -> str:
    """The relative URL of a project file's bytes."""
    return f"/v1/projects/{project_id}/files/{file_id}/content"


def upload_type(filename: str, declared: str | None) -> tuple[str, int]:
    """The type an upload is stored as, and its byte limit.

    The limits are the ones session attachments use: each type's limit from
    :func:`~omnigent.runtime.content_resolver.attachment_upload_limit`, capped by
    ``MAX_ATTACHMENT_UPLOAD_BYTES``. Images, PDFs and text are accepted.

    :raises OmnigentError: ``INVALID_INPUT`` for any other type.
    """
    content_type = _resolve_content_type(declared, filename)
    limit = attachment_upload_limit(content_type)
    if limit is None and (by_extension := attachment_text_type_for_extension(filename)):
        content_type, limit = by_extension, attachment_upload_limit(by_extension)
    if limit is None:
        raise OmnigentError(
            f"Project files can be images, PDFs or text, not {content_type}",
            code=ErrorCode.INVALID_INPUT,
        )
    if len(content_type) > CONTENT_TYPE_MAX_CHARS:
        raise _invalid(f"Content type can be at most {CONTENT_TYPE_MAX_CHARS} characters")
    return content_type, min(limit, MAX_ATTACHMENT_UPLOAD_BYTES)


def fenced(payload: Any, text: str | None = None) -> str:
    """*payload* as JSON, and *text* after it, inside the fence for file data.

    Instruction tags and block delimiters are defused so data cannot close the fence.
    """
    body = json.dumps(payload, ensure_ascii=False)
    if text is not None:
        body += "\n\n" + text
    return fenced_data(DATA_TAG, "Project file names, titles and contents", body)


def _invalid(message: str) -> OmnigentError:
    return OmnigentError(message, code=ErrorCode.INVALID_INPUT)


def _file_not_found() -> OmnigentError:
    return OmnigentError("File not found", code=ErrorCode.NOT_FOUND)


def _stores(factory: FactoryRuntime) -> tuple[FileStore, ArtifactStore]:
    if factory.file_store is None or factory.artifact_store is None:
        raise _invalid("This server doesn't keep project files")
    return factory.file_store, factory.artifact_store


def _filename(raw: str) -> str:
    """The last part of an uploaded file's path, without control characters."""
    name = PurePosixPath(raw.replace("\\", "/")).name
    name = "".join(char for char in name if unicodedata.category(char)[0] != "C").strip()
    return name[:FILENAME_MAX_CHARS] or "file"


def _optional_text(value: str | None, name: str, max_chars: int) -> str | None:
    if value is None or not value.strip():
        return None
    if len(value) > max_chars:
        raise _invalid(f"{name} can be at most {max_chars} characters")
    return value.strip()


def _fields(stored: StoredFile) -> dict[str, Any]:
    fields = (stored.source_metadata or {}).get(_METADATA_KEY)
    return fields if isinstance(fields, dict) else {}


def file_view(project_id: str, stored: StoredFile) -> dict[str, Any]:
    """A project file as plain data."""
    fields = _fields(stored)
    return {
        "id": stored.id,
        "filename": stored.filename,
        "title": fields.get("title") or stored.filename,
        "description": fields.get("description") or "",
        "kind": fields.get("kind", KINDS[0]),
        "content_type": stored.content_type,
        "bytes": stored.bytes,
        "ticket_id": fields.get("ticket_id"),
        "user_id": fields.get("user_id"),
        "session_id": fields.get("session_id"),
        "folder": fields.get(FOLDER_KEY, ""),
        "created_at": stored.created_at,
        "url": content_path(project_id, stored.id),
    }


def _scoped_file(factory: FactoryRuntime, project_id: str, file_id: str) -> StoredFile:
    file_store, _artifacts = _stores(factory)
    parsed = parse_id(file_id)
    stored = file_store.get(parsed, session_id=files_scope(project_id)) if parsed else None
    if stored is None:
        raise _file_not_found()
    return stored


def _remove(file_store: FileStore, artifact_store: ArtifactStore, stored: StoredFile) -> bool:
    """Delete a scope file's row, then its bytes once no other row shares them."""
    if not file_store.delete(stored.id, session_id=stored.session_id):
        return False
    blob_key = stored.blob_key or stored.id
    if file_store.is_blob_key_orphaned(blob_key):
        artifact_store.delete(blob_key)
    return True


def _record_output(
    factory: FactoryRuntime, caller: FactoryCaller, ticket_id: str, output: dict[str, Any]
) -> TicketEvent:
    """Record *output* on a ticket as an ``output`` event; only :func:`save_file` calls it.

    :raises OmnigentError: ``NOT_FOUND`` without the ticket; ``CONFLICT`` when it has no
        room left for activity.
    """
    try:
        event = factory.tickets.append_event(
            caller.project.id, ticket_id, kind=OUTPUT_EVENT, payload=output, actor=caller.actor
        )
    except TicketEventCapError as exc:
        raise OmnigentError(str(exc), code=ErrorCode.CONFLICT) from exc
    except TicketStoreError as exc:
        raise _invalid(str(exc)) from exc
    if event is None:
        raise OmnigentError("Ticket not found", code=ErrorCode.NOT_FOUND)
    factory.ticket_events_written(event)
    return event


def save_file(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    upload: Upload,
    *,
    title: str | None = None,
    description: str | None = None,
    ticket_id: str | None = None,
    folder: str | None = None,
) -> dict[str, Any]:
    """Save a file to the project and, with *ticket_id*, attach it to that ticket.

    Every ticket output is written here. An agent's file is an ``artifact`` and a
    person's an ``upload``. With *folder* it goes in that folder, which is registered.
    The caller checks the upload's size against :func:`upload_type`'s limit before
    reading it.
    """
    # TODO: Pass the filename, title and description through the secret scan that
    # comments get, redact_log_text_with_hits() in omnigent/process_logging.py, once
    # Factory has it. Both the file and the ticket's output keep this text.
    require_level(caller, LEVEL_EDIT)
    file_store, artifact_store = _stores(factory)
    content_type, limit = upload_type(upload.filename, upload.content_type)
    if not upload.content:
        raise _invalid("The file is empty")
    if len(upload.content) > limit:
        raise _invalid(f"This file is larger than the {limit // (1024 * 1024)} MB limit")
    fields: dict[str, Any] = {
        "kind": "artifact" if caller.source_session_id is not None else "upload",
        "title": _optional_text(title, "title", TITLE_MAX_CHARS),
        "description": _optional_text(description, "description", DESCRIPTION_MAX_CHARS),
        "user_id": caller.user_id,
        "session_id": caller.source_session_id,
        FOLDER_KEY: (folder_path(folder) or None) if folder is not None else None,
    }
    if ticket_id is not None:
        ticket = factory.tickets.get_ticket(caller.project.id, ticket_id)
        if ticket is None:
            raise OmnigentError("Ticket not found", code=ErrorCode.NOT_FOUND)
        fields["ticket_id"] = ticket.id
    fields = {key: value for key, value in fields.items() if value is not None}
    metadata = {_METADATA_KEY: fields}
    if len(json.dumps(metadata).encode("utf-8")) > MAX_STORED_VALUE_BYTES:
        raise _invalid("The file title and description are too large to store")
    stored = file_store.create(
        filename=_filename(upload.filename),
        bytes=len(upload.content),
        content_type=content_type,
        session_id=files_scope(caller.project.id),
        source_metadata=metadata,
    )
    view = file_view(caller.project.id, stored)
    try:
        artifact_store.put(stored.id, upload.content)
        if ticket_id is not None:
            output = {"type": "file", "file_id": stored.id, "filename": stored.filename}
            output.update(
                (key, view[key]) for key in ("title", "description", "kind", "content_type")
            )
            _record_output(factory, caller, fields["ticket_id"], output)
    except BaseException:
        try:
            _remove(file_store, artifact_store, stored)
        except Exception:
            _logger.warning("Couldn't remove a Factory file that failed to save", exc_info=True)
        raise
    if FOLDER_KEY in fields:
        _register_saved_folder(factory, caller, fields[FOLDER_KEY])
    return view


def _register_saved_folder(factory: FactoryRuntime, caller: FactoryCaller, path: str) -> None:
    """Register the folder a file was just saved or moved into.

    The file already names its folder, so a failure is logged rather than undoing it.
    """
    try:
        register_folder(factory, caller, path)
    except Exception:
        _logger.warning("Couldn't register a Factory project folder", exc_info=True)


def save_text(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    filename: str,
    text: str,
    **fields: str | None,
) -> dict[str, Any]:
    """Save *text* as a file named *filename*, which must name a text type such as ``.md``.

    :param fields: ``title``, ``description``, ``ticket_id`` and ``folder``, as
        :func:`save_file` takes.
    """
    content_type, _limit = upload_type(filename, None)
    if not _is_text_like_attachment(content_type, filename):
        raise _invalid("Name the file with a text extension, such as .md, .txt or .json")
    return save_file(factory, caller, Upload(filename, content_type, text.encode()), **fields)


def list_files(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    *,
    kind: str | None = None,
    since: int | None = None,
    folder: str | None = None,
    after: str | None = None,
    limit: int = FILE_PAGE_DEFAULT,
) -> dict[str, Any]:
    """One page of the project's files, newest first.

    *kind*, *since* (epoch seconds) and *folder* (``""`` is the top level, not its
    subfolders) are applied to the page the scope's index returns, so a page may hold
    fewer files than *limit* while ``next_cursor`` goes on.
    """
    require_level(caller, LEVEL_READ)
    file_store, _artifacts = _stores(factory)
    in_folder = folder_path(folder) if folder is not None else None
    cursor = parse_id(after) if after else None
    if after and cursor is None:
        raise _invalid("malformed cursor")
    page = file_store.list(
        files_scope(caller.project.id),
        limit=max(1, min(limit, FILE_PAGE_MAX)),
        after=cursor,
        order="desc",
    )
    data: list[dict[str, Any]] = []
    more = page.has_more
    for stored in page.data:
        # Newest first, so every later file is older too.
        if since is not None and stored.created_at < since:
            more = False
            break
        view = file_view(caller.project.id, stored)
        if (kind is None or view["kind"] == kind) and in_folder in (None, view["folder"]):
            data.append(view)
    return {"data": data, "next_cursor": page.last_id if more else None}


def list_attachments(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    ticket_id: str,
    *,
    kind: str | None = None,
    since: int | None = None,
    after: str | None = None,
    limit: int = ATTACHMENT_PAGE_DEFAULT,
) -> dict[str, Any]:
    """One page of a ticket's attachments, newest first, read from its ``output`` events.

    A file deleted since it was attached is listed with ``file`` set to ``None``.
    """
    require_level(caller, LEVEL_READ)
    file_store, _artifacts = _stores(factory)
    project_id = caller.project.id
    ticket = factory.tickets.get_ticket(project_id, ticket_id)
    if ticket is None:
        raise OmnigentError("Ticket not found", code=ErrorCode.NOT_FOUND)
    try:
        page = factory.tickets.list_events_of_kind(
            project_id, ticket.id, OUTPUT_EVENT, after=after, limit=min(limit, EVENT_PAGE_MAX)
        )
    except TicketStoreError as exc:
        raise _invalid(str(exc)) from exc
    scope = files_scope(project_id)
    data: list[dict[str, Any]] = []
    cursor = page.next_cursor
    for event in page.items:
        if since is not None and event.created_at < since:
            cursor = None
            break
        output = dict(event.payload)
        if kind is not None and output.get("kind") != kind:
            continue
        file_id = parse_id(output.get("file_id"))
        stored = file_store.get(file_id, session_id=scope) if file_id else None
        data.append(
            {
                "event_id": event.id,
                "position": event.position,
                "user_id": event.actor.user_id,
                "session_id": event.actor.session_id,
                "created_at": event.created_at,
                "output": output,
                "file": file_view(project_id, stored) if stored is not None else None,
            }
        )
    return {"data": data, "next_cursor": cursor}


def stored_file(factory: FactoryRuntime, caller: FactoryCaller, file_id: str) -> StoredFile:
    """A project file's row."""
    require_level(caller, LEVEL_READ)
    return _scoped_file(factory, caller.project.id, file_id)


def get_file(factory: FactoryRuntime, caller: FactoryCaller, file_id: str) -> dict[str, Any]:
    return file_view(caller.project.id, stored_file(factory, caller, file_id))


def file_bytes(factory: FactoryRuntime, stored: StoredFile) -> bytes:
    """The bytes of a file :func:`stored_file` returned."""
    _file_store, artifact_store = _stores(factory)
    try:
        return artifact_store.get(stored.blob_key or stored.id)
    except KeyError as exc:
        raise _file_not_found() from exc


def is_text(stored: StoredFile) -> bool:
    """Whether a file is text an agent can read."""
    return _is_text_like_attachment(stored.content_type or "", stored.filename)


def _require_agent_artifact(caller: FactoryCaller, stored: StoredFile, action: str) -> None:
    if caller.source_session_id is not None and _fields(stored).get("kind") != "artifact":
        raise OmnigentError(
            f"An agent can {action} only files that agents saved", code=ErrorCode.FORBIDDEN
        )


def move_file(
    factory: FactoryRuntime, caller: FactoryCaller, file_id: str, folder: str
) -> dict[str, Any]:
    """Move a project file into *folder*, ``""`` for the top level (Editor).

    Only the file's folder changes, under its row's lock, and only while it's one of the
    project's current files. The folder is registered once the file has moved.

    :raises OmnigentError: ``FORBIDDEN`` for an agent moving a file a person uploaded.
    """
    require_level(caller, LEVEL_EDIT)
    file_store, _artifacts = _stores(factory)
    stored = _scoped_file(factory, caller.project.id, file_id)
    _require_agent_artifact(caller, stored, "move")
    path = folder_path(folder)
    try:
        moved = file_store.merge_source_metadata(
            stored.id,
            files_scope(caller.project.id),
            _METADATA_KEY,
            {FOLDER_KEY: path or None},
            max_bytes=MAX_STORED_VALUE_BYTES,
        )
    except ValueError as exc:
        raise _invalid(str(exc)) from exc
    if moved is None:
        raise _file_not_found()
    if path:
        _register_saved_folder(factory, caller, path)
    return file_view(caller.project.id, moved)


def delete_file(factory: FactoryRuntime, caller: FactoryCaller, file_id: str) -> None:
    """Delete a project file. Its ticket's ``output`` event stays, as activity does.

    :raises OmnigentError: ``FORBIDDEN`` for an agent deleting a file a person uploaded.
    """
    require_level(caller, LEVEL_EDIT)
    stored = _scoped_file(factory, caller.project.id, file_id)
    _require_agent_artifact(caller, stored, "delete")
    if not _remove(*_stores(factory), stored):
        raise _file_not_found()


def delete_ticket_files(factory: FactoryRuntime, project_id: str, ticket_id: str) -> None:
    """Delete the files in a ticket's outputs, ahead of the ticket itself."""
    if factory.file_store is None or factory.artifact_store is None:
        return
    scope = files_scope(project_id)
    after: str | None = None
    while True:
        page = factory.tickets.list_events_of_kind(
            project_id, ticket_id, OUTPUT_EVENT, after=after, limit=EVENT_PAGE_MAX
        )
        for event in page.items:
            file_id = parse_id(event.payload.get("file_id"))
            stored = factory.file_store.get(file_id, session_id=scope) if file_id else None
            if stored is not None:
                _remove(factory.file_store, factory.artifact_store, stored)
        if (after := page.next_cursor) is None:
            return


def delete_project_files(
    file_store: FileStore, artifact_store: ArtifactStore, project_id: str, *, max_batches: int
) -> bool:
    """Delete a project's files in batches through the scope's index, then their bytes.

    Bytes go only once no other row shares them. A blob that can't be checked or
    deleted is logged and left.

    :returns: ``False`` when files remain after *max_batches*, so the caller must keep
        the project and try again; otherwise ``True``.
    """
    scope = files_scope(project_id)
    blob_keys: set[str] = set()
    finished = False
    try:
        for _ in range(max_batches):
            deleted, batch_keys = file_store.delete_session_files_batch(
                scope, limit=FILE_DELETE_BATCH
            )
            blob_keys.update(batch_keys)
            if deleted < FILE_DELETE_BATCH:
                finished = True
                break
    finally:
        for blob_key in sorted(blob_keys):
            try:
                if file_store.is_blob_key_orphaned(blob_key):
                    artifact_store.delete(blob_key)
            except Exception as exc:  # noqa: BLE001
                _logger.warning(
                    "Couldn't delete a Factory project file's bytes: %s", type(exc).__name__
                )
    return finished
