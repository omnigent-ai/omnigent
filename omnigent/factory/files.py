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

import hashlib
import json
import logging
import unicodedata
from dataclasses import dataclass
from io import BytesIO
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlsplit, urlunsplit

from omnigent.db.db_models import MAX_STORED_VALUE_BYTES
from omnigent.entities import StoredFile
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory import redaction
from omnigent.factory.access import FactoryCaller
from omnigent.factory.file_folders import FOLDER_KEY, folder_path, register_folder
from omnigent.factory.file_lifecycle import FILES_NAMESPACE, is_link, scope, supported
from omnigent.factory.instructions import fenced_data
from omnigent.factory.ticket_store import (
    EVENT_PAGE_MAX,
    TicketEvent,
    TicketEventCapError,
    TicketStoreError,
    parse_id,
    public_event_payload,
)
from omnigent.factory.tickets import require_level
from omnigent.runtime.content_resolver import (
    _ALLOWED_PIL_FORMATS,
    MAX_ATTACHMENT_UPLOAD_BYTES,
    _resolve_content_type,
    attachment_text_type_for_extension,
    attachment_upload_limit,
    is_text_like_attachment,
)
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ
from omnigent.stores.file_store.sqlalchemy_store import merge_file_metadata

if TYPE_CHECKING:
    from omnigent.factory.runtime import FactoryRuntime
    from omnigent.stores.artifact_store import ArtifactStore
    from omnigent.stores.file_store import FileStore

_logger = logging.getLogger(__name__)

#: The namespace of every project's files scope. Changing it would lose every stored file.
FACTORY_FILES_NAMESPACE = FILES_NAMESPACE
#: How a file came to the project: a person uploaded it, or an agent saved it.
KINDS = ("upload", "artifact")
OUTPUT_EVENT = "output"
FILE_PAGE_MAX = 100
FILE_PAGE_DEFAULT = 50
FILE_READ_ATTEMPTS = 4
ATTACHMENT_PAGE_DEFAULT = 20
FILENAME_MAX_CHARS = 255
CONTENT_TYPE_MAX_CHARS = 256
LINK_URL_MAX_CHARS = 2_048
VIDEO_TYPES = frozenset({"video/mp4", "video/webm", "video/quicktime", "video/ogg", "video/x-m4v"})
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
    return scope(project)


def content_path(project_id: str, file_id: str) -> str:
    """The relative URL of a project file's bytes."""
    return f"/v1/projects/{project_id}/files/{file_id}/content"


def upload_type(filename: str, declared: str | None) -> tuple[str, int]:
    """The type an upload is stored as, and its byte limit.

    The limits are the ones session attachments use: each type's limit from
    :func:`~omnigent.runtime.content_resolver.attachment_upload_limit`, capped by
    ``MAX_ATTACHMENT_UPLOAD_BYTES``. Factory also accepts allowlisted video at
    that same overall cap; session attachment policy is unchanged.

    :raises OmnigentError: ``INVALID_INPUT`` for any other type.
    """
    content_type = _resolve_content_type(declared, filename)
    limit = attachment_upload_limit(content_type)
    if content_type in VIDEO_TYPES:
        limit = MAX_ATTACHMENT_UPLOAD_BYTES
    if limit is None and (by_extension := attachment_text_type_for_extension(filename)):
        content_type, limit = by_extension, attachment_upload_limit(by_extension)
    if limit is None:
        raise OmnigentError(
            f"Project files can be images, PDFs or text, or supported videos, not {content_type}",
            code=ErrorCode.INVALID_INPUT,
        )
    if len(content_type) > CONTENT_TYPE_MAX_CHARS:
        raise _invalid(f"Content type can be at most {CONTENT_TYPE_MAX_CHARS} characters")
    return content_type, min(limit, MAX_ATTACHMENT_UPLOAD_BYTES)


def image_content_type(content: bytes) -> str:
    """Verify an allowed raster image and identify its type from its bytes."""
    from PIL import Image

    try:
        with Image.open(BytesIO(content), formats=["PNG", "JPEG", "GIF", "WEBP"]) as image:
            content_type = next(
                mime for mime, formats in _ALLOWED_PIL_FORMATS.items() if image.format in formats
            )
            image.verify()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise _invalid("Attach a valid PNG, JPEG, GIF or WebP image") from exc
    return content_type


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
    if (
        factory.file_store is None
        or factory.artifact_store is None
        or not supported(factory.file_store, factory._storage_location)
    ):
        raise _invalid("This server doesn't keep project files")
    return factory.file_store, factory.artifact_store


def _filename(raw: str, found: list[dict[str, Any]] | None = None) -> str:
    """The last part of an uploaded file's path, without control characters."""
    name = PurePosixPath(raw.replace("\\", "/")).name
    name = "".join(char for char in name if unicodedata.category(char)[0] != "C").strip()
    if found is not None:
        name = redaction.scan_text(name, "file.filename", found)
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


def file_revision(stored: StoredFile) -> str:
    """An opaque revision for content, name and type, without exposing the blob key."""
    value = json.dumps([stored.blob_key, stored.filename, stored.content_type])
    return hashlib.sha256(value.encode()).hexdigest()[:32]


class FileRevisionConflict(OmnigentError):
    """A conditional save whose base revision is no longer current."""

    def __init__(self, revision: str) -> None:
        super().__init__("The file changed; reload it before saving", code=ErrorCode.CONFLICT)
        self.revision = revision


def file_view(project_id: str, stored: StoredFile) -> dict[str, Any]:
    """A project file as plain data."""
    fields = _fields(stored)
    return {
        "id": stored.id,
        "filename": stored.filename,
        "revision": file_revision(stored),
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
        "type": "link" if is_link(stored) else "file",
        "link_url": fields.get("link_url") if is_link(stored) else None,
    }


def _scoped_file(factory: FactoryRuntime, project_id: str, file_id: str) -> StoredFile:
    file_store, _artifacts = _stores(factory)
    parsed = parse_id(file_id)
    stored = file_store.get(parsed, session_id=files_scope(project_id)) if parsed else None
    if stored is None:
        raise _file_not_found()
    return stored


def _remove(factory: FactoryRuntime, project_id: str, file_id: str) -> bool:
    _files, artifacts = _stores(factory)
    return factory.file_lifecycle.remove(project_id, file_id, artifacts)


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
    # Pass the event, so the write's push can deliver it.
    factory.ticket_events_written(event, (event,))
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
    replace_id: str | None = None,
) -> dict[str, Any]:
    """Save a file to the project and, with *ticket_id*, attach it to that ticket.

    Every ticket output is written here. An agent's file is an ``artifact`` and a
    person's an ``upload``. With *folder* it goes in that folder, which is registered.
    With *replace_id*, update that file while keeping its identity, provenance and
    ticket association. Omitted title, description and folder fields are preserved.
    The caller checks the upload's size against :func:`upload_type`'s limit before
    reading it.
    """
    require_level(caller, LEVEL_EDIT)
    _stores(factory)
    content_type, limit = upload_type(upload.filename, upload.content_type)
    if not upload.content:
        raise _invalid("The file is empty")
    if len(upload.content) > limit:
        raise _invalid(f"This file is larger than the {limit // (1024 * 1024)} MB limit")
    return _save(
        factory,
        caller,
        filename=upload.filename,
        content_type=content_type,
        content=upload.content,
        title=title,
        description=description,
        ticket_id=ticket_id,
        folder=folder,
        replace_id=replace_id,
    )


def content_file(factory: FactoryRuntime, caller: FactoryCaller, file_id: str) -> StoredFile:
    """The existing file an Editor may replace, without reading its bytes."""
    require_level(caller, LEVEL_EDIT)
    stored = _scoped_file(factory, caller.project.id, file_id)
    if is_link(stored):
        raise _invalid("A saved link has no editable content")
    _require_agent_artifact(caller, stored, "replace")
    return stored


def save_content(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    existing: StoredFile,
    content: bytes,
    if_match: str,
) -> dict[str, Any]:
    """Replace only bytes, checking the revision under the lifecycle's row lock."""
    require_level(caller, LEVEL_EDIT)
    _, artifacts = _stores(factory)

    def check(stored: StoredFile) -> None:
        _require_agent_artifact(caller, stored, "replace")
        revision = file_revision(stored)
        if if_match != f'"{revision}"' or file_revision(existing) != revision:
            raise FileRevisionConflict(revision)

    stored = factory.file_lifecycle.replace(
        caller.project.id,
        existing.id,
        filename=existing.filename,
        content_type=existing.content_type or "application/octet-stream",
        content=content,
        changes={},
        check=check,
        artifacts=artifacts,
    )
    return file_view(caller.project.id, stored)


def validated_link_url(value: str) -> str:
    """Validate a web destination without fetching it or accepting browser escapes."""
    text = value.strip()
    if len(text) > LINK_URL_MAX_CHARS or any(
        char.isspace() or unicodedata.category(char)[0] == "C" or char in '\\<>"`' for char in text
    ):
        raise _invalid("A link must not contain spaces, control characters or unsafe characters")
    try:
        parts = urlsplit(text)
        if (
            parts.scheme not in ("http", "https")
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
        ):
            raise ValueError
        _ = parts.port
    except ValueError as exc:
        raise _invalid("A link needs an HTTP or HTTPS URL without credentials") from exc
    return urlunsplit(parts._replace(netloc=parts.netloc.lower()))


def _saved_link_url(caller: FactoryCaller, value: str) -> str:
    """Refuse recognized agent credentials while allowing opaque document identifiers.

    This uses the shared scanner's heuristics, not a guarantee against every signed URL.
    """
    destination = validated_link_url(value)
    if caller.source_session_id is not None:
        decoded = unquote(destination)
        found: list[dict[str, Any]] = []
        scanned = redaction.scan_text(decoded, "file.link_url", found)
        rules = {rule for hit in found for rule in hit["rules"]}
        if (rules and rules != {"long_mixed_string"}) or (scanned != decoded and not rules):
            raise _invalid("A link must not contain recognizable credentials")
    return destination


def save_link(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    *,
    title: str,
    link_url: str,
    description: str | None = None,
    ticket_id: str | None = None,
    folder: str | None = None,
    replace_id: str | None = None,
) -> dict[str, Any]:
    """Save a web link in the project's files scope, optionally attached to a ticket."""
    require_level(caller, LEVEL_EDIT)
    checked_title = _optional_text(title, "title", TITLE_MAX_CHARS)
    if checked_title is None:
        raise _invalid("A saved link needs a title")
    return _save(
        factory,
        caller,
        filename="link",
        content_type="application/x.omnigent-link",
        content=None,
        title=checked_title,
        description=description,
        ticket_id=ticket_id,
        folder=folder,
        replace_id=replace_id,
        destination=_saved_link_url(caller, link_url),
    )


def _save(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    *,
    filename: str,
    content_type: str,
    content: bytes | None,
    title: str | None,
    description: str | None,
    ticket_id: str | None,
    folder: str | None,
    destination: str | None = None,
    replace_id: str | None = None,
) -> dict[str, Any]:
    require_level(caller, LEVEL_EDIT)
    _file_store, artifact_store = _stores(factory)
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
    found: list[dict[str, Any]] = []
    by_agent = caller.source_session_id is not None
    filename = _filename(filename, found if by_agent else None)
    if by_agent:
        for field, bound in (("title", TITLE_MAX_CHARS), ("description", DESCRIPTION_MAX_CHARS)):
            if fields[field] is not None:
                fields[field] = redaction.scan_text(fields[field], f"file.{field}", found)[:bound]
    if destination is not None:
        fields.update(type="link", link_url=destination)
    fields = {key: value for key, value in fields.items() if value is not None}
    metadata = {_METADATA_KEY: fields}
    if len(json.dumps(metadata).encode("utf-8")) > MAX_STORED_VALUE_BYTES:
        raise _invalid("The file title and description are too large to store")
    lifecycle = factory.file_lifecycle
    if replace_id is not None:
        existing = _scoped_file(factory, caller.project.id, replace_id)

        def check(stored: StoredFile) -> None:
            _require_agent_artifact(caller, stored, "replace")
            if is_link(stored) != (destination is not None):
                raise _invalid("Replace a saved link with a link, or a file with a file")

        check(existing)
        # Replacements preserve provenance and ticket association.
        changes = {
            key: fields.get(key)
            for key, supplied in (("title", title), ("description", description))
            if supplied is not None
        }
        if folder is not None:
            changes[FOLDER_KEY] = fields.get(FOLDER_KEY)
        if destination is not None:
            changes["link_url"] = destination
        stored = lifecycle.replace(
            caller.project.id,
            existing.id,
            filename=filename,
            content_type=content_type,
            content=content,
            changes=changes,
            check=check,
            artifacts=artifact_store,
        )
        redaction.log_stored_redactions(caller.project.id, found)
        if folder is not None:
            _register_saved_folder(factory, caller, fields.get(FOLDER_KEY) or "")
        return file_view(caller.project.id, stored)
    try:
        lifecycle.recover(caller.project.id, artifact_store)
    except Exception as exc:  # noqa: BLE001
        _logger.warning("Project file recovery deferred: %s", type(exc).__name__)
    stored = lifecycle.register(
        caller.project.id,
        filename=filename,
        size=len(content) if content is not None else 0,
        content_type=content_type,
        metadata=metadata,
        has_content=content is not None,
    )
    redaction.log_stored_redactions(caller.project.id, found)
    try:
        if content is not None:
            stored = lifecycle.publish(caller.project.id, stored.id, content, artifact_store)
        view = file_view(caller.project.id, stored)
        if ticket_id is not None:
            output = {"type": "file", "file_id": stored.id, "filename": stored.filename}
            output.update(
                (key, view[key]) for key in ("title", "description", "kind", "content_type")
            )
            _record_output(factory, caller, fields["ticket_id"], output)
    except BaseException:
        try:
            _remove(factory, caller.project.id, stored.id)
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

    :param fields: ``title``, ``description``, ``ticket_id``, ``folder`` and ``replace_id``, as
        :func:`save_file` takes.
    """
    content_type, _limit = upload_type(filename, None)
    if not is_text_like_attachment(content_type, filename):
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
        output = public_event_payload(event)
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
    if is_link(stored):
        raise _invalid("A saved link has no downloadable content")
    _file_store, artifact_store = _stores(factory)
    try:
        return artifact_store.get(stored.blob_key or stored.id)
    except KeyError as exc:
        raise _file_not_found() from exc


def read_file(
    factory: FactoryRuntime, caller: FactoryCaller, stored: StoredFile
) -> tuple[StoredFile, bytes]:
    """Refresh a missing blob up to three times through the authorized project scope."""
    for attempt in range(FILE_READ_ATTEMPTS):
        if attempt:
            stored = stored_file(factory, caller, stored.id)
        try:
            return stored, file_bytes(factory, stored)
        except OmnigentError as exc:
            if exc.code != ErrorCode.NOT_FOUND:
                raise
    raise OmnigentError(
        "The file changed during the read. Retry the request.", code=ErrorCode.STORAGE_UNAVAILABLE
    )


def is_text(stored: StoredFile) -> bool:
    """Whether a file is text an agent can read."""
    return is_text_like_attachment(stored.content_type or "", stored.filename)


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
    _stores(factory)
    stored = _scoped_file(factory, caller.project.id, file_id)
    _require_agent_artifact(caller, stored, "move")
    path = folder_path(folder)
    # The active pre-read prevents a project→pending-file lock cycle with publication.
    try:
        moved = factory.file_lifecycle.run_locked(
            caller.project.id,
            "move_project_file",
            lambda session: merge_file_metadata(
                session,
                stored.id,
                files_scope(caller.project.id),
                _METADATA_KEY,
                {FOLDER_KEY: path or None},
                max_bytes=MAX_STORED_VALUE_BYTES,
            ),
        )
    except ValueError as exc:
        raise _invalid(str(exc)) from exc
    if moved is None:
        raise _file_not_found()
    if path:
        _register_saved_folder(factory, caller, path)
    return file_view(caller.project.id, moved)


def update_link(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    file_id: str,
    *,
    title: str,
    link_url: str,
    description: str | None = None,
) -> dict[str, Any]:
    """Replace a link's title, URL and description; omitting description clears it.

    Association and provenance are preserved.
    """
    require_level(caller, LEVEL_EDIT)
    stored = _scoped_file(factory, caller.project.id, file_id)
    _require_agent_artifact(caller, stored, "edit")
    if not is_link(stored):
        raise _invalid("This file is not a saved link")
    checked_title = _optional_text(title, "title", TITLE_MAX_CHARS)
    if checked_title is None:
        raise _invalid("A saved link needs a title")
    changes: dict[str, Any] = {
        "title": checked_title,
        "link_url": _saved_link_url(caller, link_url),
        "description": _optional_text(description, "description", DESCRIPTION_MAX_CHARS),
    }
    found: list[dict[str, Any]] = []
    if caller.source_session_id is not None:
        for field, bound in (("title", TITLE_MAX_CHARS), ("description", DESCRIPTION_MAX_CHARS)):
            value = changes[field]
            if value is not None:
                changes[field] = redaction.scan_text(value, f"file.{field}", found)[:bound]
    try:
        updated = factory.file_lifecycle.run_locked(
            caller.project.id,
            "update_project_link",
            lambda session: merge_file_metadata(
                session,
                stored.id,
                files_scope(caller.project.id),
                _METADATA_KEY,
                changes,
                max_bytes=MAX_STORED_VALUE_BYTES,
            ),
        )
    except ValueError as exc:
        raise _invalid(str(exc)) from exc
    if updated is None:
        raise _file_not_found()
    redaction.log_stored_redactions(caller.project.id, found)
    return file_view(caller.project.id, updated)


def delete_file(factory: FactoryRuntime, caller: FactoryCaller, file_id: str) -> None:
    """Delete a project file. Its ticket's ``output`` event stays, as activity does.

    :raises OmnigentError: ``FORBIDDEN`` for an agent deleting a file a person uploaded.
    """
    require_level(caller, LEVEL_EDIT)
    parsed = parse_id(file_id)
    stored = factory.file_lifecycle.deletable(caller.project.id, parsed) if parsed else None
    if stored is None:
        raise _file_not_found()
    _require_agent_artifact(caller, stored, "delete")
    try:
        removed = _remove(factory, caller.project.id, stored.id)
    except OmnigentError:
        raise
    except Exception as exc:
        raise OmnigentError(
            "File cleanup is incomplete; retry deletion", code=ErrorCode.CONFLICT
        ) from exc
    if not removed:
        raise _file_not_found()


def delete_ticket_files(factory: FactoryRuntime, project_id: str, ticket_id: str) -> None:
    """Delete the files in a ticket's outputs, ahead of the ticket itself."""
    if factory.file_store is None or factory.artifact_store is None:
        return
    after: str | None = None
    while True:
        page = factory.tickets.list_events_of_kind(
            project_id, ticket_id, OUTPUT_EVENT, after=after, limit=EVENT_PAGE_MAX
        )
        for event in page.items:
            file_id = parse_id(event.payload.get("file_id"))
            stored = factory.file_lifecycle.deletable(project_id, file_id) if file_id else None
            if stored is not None:
                _remove(factory, project_id, stored.id)
        if (after := page.next_cursor) is None:
            return


def delete_project_files(
    factory: FactoryRuntime, project_id: str, *, max_batches: int, require_empty: bool = False
) -> bool:
    """Drain active and incomplete files while preserving durable retry references."""
    _files, artifacts = _stores(factory)
    return factory.file_lifecycle.drain(
        project_id,
        artifacts,
        max_batches=max_batches,
        batch_size=FILE_DELETE_BATCH,
        require_empty=require_empty,
    )
