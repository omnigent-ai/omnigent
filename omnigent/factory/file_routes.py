"""Factory's file routes: a project's files, folders and file comments, and its tickets'
attachments.

The rules live in :mod:`omnigent.factory.files`, :mod:`~omnigent.factory.file_folders`
and :mod:`~omnigent.factory.file_comments`. Each route passes the Factory gate first, so
an upload's body is read only after it: reading needs Viewer, and saving, moving,
commenting or deleting needs Editor. Uploads take the Factory file types and
size limits, including bounded video. Content is always served as a download that the
browser can't sniff or run.
"""

# No ``from __future__ import annotations``: FastAPI must see the routes' dependency
# annotations, which are local to the router factory, as real objects.
import asyncio
import contextlib
import tempfile
from collections.abc import Callable
from typing import Annotated, Any, Literal

import anyio
from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    HTTPException,
    Path,
    Query,
    Request,
    Response,
)
from pydantic import BaseModel, ConfigDict, Field
from python_multipart.exceptions import FormParserError
from starlette.datastructures import FormData, UploadFile
from starlette.formparsers import MultiPartParser
from starlette.responses import JSONResponse

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory import file_comments, file_folders, files
from omnigent.factory.access import FactoryAccess, FactoryCaller, factory_for
from omnigent.factory.module import gate
from omnigent.factory.ticket_routes import Cursor, TicketId, run_write
from omnigent.runtime.content_resolver import _COMPRESSIBLE_IMAGE_MIMES, MAX_IMAGE_UPLOAD_BYTES
from omnigent.server.auth import LEVEL_EDIT
from omnigent.server.routes._origin import require_trusted_origin
from omnigent.server.routes._sessions.helpers import (
    FACTORY_FILE_CONTENT_CACHE_CONTROL,
    _attachment_disposition,
    _file_content_etag,
    _if_none_match_matches,
    _read_upload_capped,
)
from omnigent.server.routes.sessions.routes_resources import _get_image_compression_gate

FileId = Annotated[str, Path(max_length=64)]
CommentId = Annotated[str, Path(max_length=64)]
Kind = Literal["upload", "artifact"]
FolderPath = Annotated[str, Query(max_length=file_folders.FOLDER_PATH_MAX_CHARS)]


class FileMove(BaseModel):
    """Where to move a file: a folder path, ``""`` for the top level."""

    model_config = ConfigDict(extra="forbid")
    folder: str = Field(max_length=file_folders.FOLDER_PATH_MAX_CHARS)


class LinkEdit(BaseModel):
    """Replace the title, destination and description; an omitted description is cleared."""

    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=files.TITLE_MAX_CHARS)
    link_url: str = Field(min_length=1, max_length=files.LINK_URL_MAX_CHARS)
    description: str | None = Field(default=None, max_length=files.DESCRIPTION_MAX_CHARS)


class LinkCreate(LinkEdit):
    replace_id: str | None = Field(default=None, max_length=64)
    ticket_id: str | None = Field(default=None, max_length=64)
    folder: str | None = Field(default=None, max_length=file_folders.FOLDER_PATH_MAX_CHARS)


class FolderCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str = Field(min_length=1, max_length=file_folders.FOLDER_PATH_MAX_CHARS)


class FileCommentCreate(BaseModel):
    """A comment on a range of a file's text, by 0-based character offsets."""

    model_config = ConfigDict(extra="forbid")
    body: str = Field(min_length=1, max_length=file_comments.COMMENT_MAX_CHARS)
    start_index: int = Field(ge=0, le=file_comments.OFFSET_MAX)
    end_index: int = Field(ge=0, le=file_comments.OFFSET_MAX)
    anchor_content: str | None = Field(default=None, max_length=file_comments.ANCHOR_MAX_CHARS)


class FileCommentEdit(BaseModel):
    """A comment's new status, ``addressed`` to resolve or ``draft`` to reopen, or body."""

    model_config = ConfigDict(extra="forbid")
    status: Literal["draft", "addressed"] | None = None
    body: str | None = Field(
        default=None, min_length=1, max_length=file_comments.COMMENT_MAX_CHARS
    )


def _form_text(form: FormData, name: str) -> str | None:
    value = form.get(name)
    if value is not None and not isinstance(value, str):
        raise OmnigentError(f"{name} must be text", code=ErrorCode.INVALID_INPUT)
    return value


def create_file_router(access: FactoryAccess) -> APIRouter:
    router = APIRouter(include_in_schema=False)
    reader = Annotated[FactoryCaller, Depends(gate(access))]
    editor = Annotated[FactoryCaller, Depends(gate(access, min_level=LEVEL_EDIT))]
    editor_in_person = Annotated[
        FactoryCaller, Depends(gate(access, min_level=LEVEL_EDIT, human_only=True))
    ]
    files_path = "/projects/{project_id}/files"
    folders_path = files_path + "/folders"
    file_path = files_path + "/{file_id}"
    comments_path = file_path + "/comments"
    attachments_path = "/projects/{project_id}/tickets/{ticket_id}/attachments"

    async def run(
        request: Request,
        caller: FactoryCaller,
        action: Callable[..., Any],
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        factory = factory_for(request, caller.project.user_id)
        return await asyncio.to_thread(action, factory, caller, *args, **kwargs)

    async def upload(
        request: Request,
        caller: FactoryCaller,
        ticket_id: str | None,
        background: BackgroundTasks | None = None,
        *,
        require_image: bool = False,
    ) -> dict[str, Any]:
        """Read one multipart ``file``, with an optional ``title``, ``description`` and
        ``folder``."""
        # Multipart bodies are CORS-safelisted, so a cross-site page could post one.
        require_trusted_origin(request)
        try:
            async with request.form(max_files=1, max_fields=5) as form:
                sent = form.get("file")
                if not isinstance(sent, UploadFile) or not sent.filename:
                    raise OmnigentError(
                        "Send the file, with its name, as the multipart field file",
                        code=ErrorCode.INVALID_INPUT,
                    )
                image_only = "true" if require_image else _form_text(form, "image_only")
                if image_only not in (None, "true") or (image_only and ticket_id is None):
                    raise OmnigentError(
                        "image_only needs a ticket and the value true",
                        code=ErrorCode.INVALID_INPUT,
                    )
                content_type, limit = (
                    ("image/png", MAX_IMAGE_UPLOAD_BYTES)
                    if image_only
                    else files.upload_type(sent.filename, sent.content_type)
                )
                # Large images hold memory, so they share the session uploads' admission gate.
                admission = (
                    _get_image_compression_gate()
                    if content_type in _COMPRESSIBLE_IMAGE_MIMES
                    else contextlib.nullcontext()
                )
                async with admission:
                    content = await _read_upload_capped(sent, limit)
                    if image_only:
                        content_type = await asyncio.to_thread(files.image_content_type, content)
                new = files.Upload(
                    sent.filename, content_type if image_only else sent.content_type, content
                )
                title, description = _form_text(form, "title"), _form_text(form, "description")
                folder = _form_text(form, "folder")
                replace_id = _form_text(form, "replace_id")
        except FormParserError as exc:
            raise OmnigentError(
                "Malformed multipart upload", code=ErrorCode.INVALID_INPUT
            ) from exc
        if ticket_id is not None and background is not None:
            # An attachment records the ticket's output event, so it runs as a ticket write
            # and that event is pushed after the response, like the other ticket writes'.

            return await run_write(
                background,
                request,
                caller,
                files.save_file,
                new,
                title=title,
                description=description,
                ticket_id=ticket_id,
                folder=folder,
                replace_id=replace_id,
            )
        return await run(
            request,
            caller,
            files.save_file,
            new,
            title=title,
            description=description,
            ticket_id=ticket_id,
            folder=folder,
            replace_id=replace_id,
        )

    @router.post(files_path, status_code=201)
    async def save_file(request: Request, caller: editor) -> dict[str, Any]:
        """Save a file to the project (Editor)."""
        return await upload(request, caller, None)

    @router.get(files_path)
    async def list_files(
        request: Request,
        caller: reader,
        kind: Kind | None = None,
        since: int | None = Query(default=None, ge=0),
        folder: FolderPath | None = None,
        after: Cursor = None,
        limit: int = Query(default=files.FILE_PAGE_DEFAULT, ge=1, le=files.FILE_PAGE_MAX),
    ) -> dict[str, Any]:
        """The project's files, newest first, optionally of one kind or folder, or since a
        time."""
        page = await run(
            request,
            caller,
            files.list_files,
            kind=kind,
            since=since,
            folder=folder,
            after=after,
            limit=limit,
        )
        return {"object": "list", **page}

    @router.post(files_path + "/links", status_code=201)
    async def save_link(request: Request, body: LinkCreate, caller: editor) -> dict[str, Any]:
        """Save a link without fetching its destination or uploading bytes (Editor)."""
        return await run(request, caller, files.save_link, **body.model_dump())

    # Declared before the file routes, which would otherwise read "folders" as a file id.
    @router.get(folders_path)
    async def list_folders(
        request: Request,
        caller: reader,
        after: Cursor = None,
        limit: int = Query(
            default=file_folders.FOLDER_PAGE_MAX, ge=1, le=file_folders.FOLDER_PAGE_MAX
        ),
    ) -> dict[str, Any]:
        """The project's registered folders, oldest first."""
        page = await run(request, caller, file_folders.list_folders, after=after, limit=limit)
        return {"object": "list", **page}

    @router.post(folders_path, status_code=201)
    async def create_folder(
        request: Request, body: FolderCreate, caller: editor
    ) -> dict[str, Any]:
        """Add a folder and its parents (Editor); adding one that exists is fine."""
        return await run(request, caller, file_folders.create_folder, body.path)

    @router.delete(folders_path)
    async def delete_folder(
        request: Request, path: FolderPath, caller: editor_in_person
    ) -> dict[str, Any]:
        """Remove a folder's placeholder (an Editor in person); files that still name the
        folder keep it."""
        removed = await run(request, caller, file_folders.delete_folder, path)
        return {"path": removed, "object": "factory.folder.deleted", "deleted": True}

    @router.get(file_path)
    async def get_file(request: Request, file_id: FileId, caller: reader) -> dict[str, Any]:
        """A project file's name, type, size and where it came from."""
        return await run(request, caller, files.get_file, file_id)

    @router.get(file_path + "/content")
    async def file_content(request: Request, file_id: FileId, caller: reader) -> Response:
        """A project file's bytes, as a download."""
        stored = await run(request, caller, files.stored_file, file_id)
        if files.is_link(stored):
            raise OmnigentError(
                "A saved link has no downloadable content", code=ErrorCode.INVALID_INPUT
            )
        etag = _file_content_etag(stored.blob_key or stored.id)
        cached = {"ETag": etag, "Cache-Control": FACTORY_FILE_CONTENT_CACHE_CONTROL}
        if _if_none_match_matches(request.headers.get("if-none-match"), etag):
            return Response(status_code=304, headers=cached)
        try:
            stored, content = await run(request, caller, files.read_file, stored)
        except OmnigentError as exc:
            if exc.code != ErrorCode.STORAGE_UNAVAILABLE:
                raise
            return JSONResponse(
                status_code=503,
                content={"error": {"code": exc.code, "message": exc.message}},
                headers={"Retry-After": "1"},
            )
        etag = _file_content_etag(stored.blob_key or stored.id)
        cached["ETag"] = etag
        if _if_none_match_matches(request.headers.get("if-none-match"), etag):
            return Response(status_code=304, headers=cached)
        return Response(
            content=content,
            media_type=stored.content_type or "application/octet-stream",
            headers={
                **cached,
                "Content-Disposition": _attachment_disposition(stored.filename),
                "Content-Security-Policy": "sandbox",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @router.put(file_path + "/content")
    async def save_content(request: Request, file_id: FileId, caller: editor) -> Any:
        """Save bytes only when the quoted If-Match revision is still current (Editor).

        If-Match takes the file view's ``revision``, not the ETag from GET ``/content``.
        """
        require_trusted_origin(request)
        if_match = request.headers.get("if-match")
        if if_match is None:
            return JSONResponse(
                status_code=428,
                content={
                    "error": {"code": ErrorCode.INVALID_INPUT, "message": "If-Match is required"}
                },
            )
        stored = await run(request, caller, files.content_file, file_id)
        content_type, limit = files.upload_type(stored.filename, stored.content_type)
        async with anyio.wrap_file(
            tempfile.SpooledTemporaryFile(max_size=MultiPartParser.spool_max_size)
        ) as body:
            received = 0
            async for chunk in request.stream():
                received += len(chunk)
                if received > limit:
                    raise HTTPException(status_code=413, detail="The file exceeds its size limit")
                if chunk:
                    await body.write(chunk)
            await body.seek(0)
            admission = (
                _get_image_compression_gate()
                if content_type in _COMPRESSIBLE_IMAGE_MIMES
                else contextlib.nullcontext()
            )
            async with admission:
                content = await body.read()
        try:
            return await run(request, caller, files.save_content, stored, content, if_match)
        except files.FileRevisionConflict as exc:
            return JSONResponse(
                status_code=409,
                content={
                    "error": {
                        "code": exc.code,
                        "message": exc.message,
                        "revision": exc.revision,
                    }
                },
            )

    @router.patch(file_path)
    async def move_file(
        request: Request, file_id: FileId, body: FileMove, caller: editor
    ) -> dict[str, Any]:
        """Move a project file into a folder (Editor); an agent moves only files agents saved."""
        return await run(request, caller, files.move_file, file_id, body.folder)

    @router.delete(file_path)
    async def delete_file(request: Request, file_id: FileId, caller: editor) -> dict[str, Any]:
        """Delete a project file (Editor); an agent deletes only files agents saved."""
        await run(request, caller, files.delete_file, file_id)
        return {"id": file_id, "object": "factory.file.deleted", "deleted": True}

    @router.patch(file_path + "/link")
    async def update_link(
        request: Request, file_id: FileId, body: LinkEdit, caller: editor
    ) -> dict[str, Any]:
        """Edit a saved link; agents edit only agent-authored artifacts."""
        return await run(request, caller, files.update_link, file_id, **body.model_dump())

    @router.get(comments_path)
    async def list_comments(
        request: Request,
        file_id: FileId,
        caller: reader,
        after: Cursor = None,
        limit: int = Query(
            default=file_comments.COMMENT_PAGE_DEFAULT,
            ge=1,
            le=file_comments.MAX_COMMENT_PAGE_SIZE,
        ),
    ) -> dict[str, Any]:
        """A page of the file's review comments; follow ``next_cursor`` even past an empty
        page."""
        page = await run(
            request, caller, file_comments.list_comments, file_id, after=after, limit=limit
        )
        return {"object": "list", **page}

    @router.post(comments_path, status_code=201)
    async def add_comment(
        request: Request, file_id: FileId, body: FileCommentCreate, caller: editor
    ) -> dict[str, Any]:
        """Comment on a range of the file's text (Editor)."""
        return await run(request, caller, file_comments.add_comment, file_id, **body.model_dump())

    @router.patch(comments_path + "/{comment_id}")
    async def edit_comment(
        request: Request,
        file_id: FileId,
        comment_id: CommentId,
        body: FileCommentEdit,
        caller: editor,
    ) -> dict[str, Any]:
        """Resolve or reopen a comment (Editor), or rewrite it (its author, in person)."""
        return await run(
            request,
            caller,
            file_comments.update_comment,
            file_id,
            comment_id,
            status=body.status,
            body=body.body,
        )

    @router.delete(comments_path + "/{comment_id}")
    async def delete_comment(
        request: Request, file_id: FileId, comment_id: CommentId, caller: editor
    ) -> dict[str, Any]:
        """Delete a comment: its author or a Manager, in person."""
        await run(request, caller, file_comments.delete_comment, file_id, comment_id)
        return {"id": comment_id, "object": "factory.file_comment.deleted", "deleted": True}

    @router.post(attachments_path + "/images/v1", status_code=201)
    async def attach_image(
        request: Request, ticket_id: TicketId, caller: editor, background: BackgroundTasks
    ) -> dict[str, Any]:
        """Attach a verified raster image; older servers do not serve this path."""
        return await upload(request, caller, ticket_id, background, require_image=True)

    @router.post(attachments_path, status_code=201)
    async def attach_file(
        request: Request, ticket_id: TicketId, caller: editor, background: BackgroundTasks
    ) -> dict[str, Any]:
        """Attach a file to a ticket (Editor): it's saved to the project and recorded as the
        ticket's output."""
        return await upload(request, caller, ticket_id, background)

    @router.get(attachments_path)
    async def list_attachments(
        request: Request,
        ticket_id: TicketId,
        caller: reader,
        kind: Kind | None = None,
        since: int | None = Query(default=None, ge=0),
        after: Cursor = None,
        limit: int = Query(default=files.ATTACHMENT_PAGE_DEFAULT, ge=1, le=files.FILE_PAGE_MAX),
    ) -> dict[str, Any]:
        """A ticket's attachments, newest first, from its output activity."""
        page = await run(
            request,
            caller,
            files.list_attachments,
            ticket_id,
            kind=kind,
            since=since,
            after=after,
            limit=limit,
        )
        return {"object": "list", **page}

    return router
