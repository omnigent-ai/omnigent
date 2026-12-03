"""Factory's file routes: a project's files and its tickets' attachments.

The rules live in :mod:`omnigent.factory.files`. Each route passes the Factory gate
first, so an upload's body is read only after it: reading needs Viewer, and saving or
deleting needs Editor. Uploads take the session attachments' types and size limits.
Content is always served as a download that the browser can't sniff or run.
"""

# No ``from __future__ import annotations``: FastAPI must see the routes' dependency
# annotations, which are local to the router factory, as real objects.
import asyncio
import contextlib
from collections.abc import Callable
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Path, Query, Request, Response
from python_multipart.exceptions import FormParserError
from starlette.datastructures import FormData, UploadFile

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory import files
from omnigent.factory.access import FactoryAccess, FactoryCaller, factory_for
from omnigent.factory.module import gate
from omnigent.factory.ticket_routes import Cursor, TicketId
from omnigent.runtime.content_resolver import _COMPRESSIBLE_IMAGE_MIMES
from omnigent.server.auth import LEVEL_EDIT
from omnigent.server.routes._origin import require_trusted_origin
from omnigent.server.routes._sessions.helpers import (
    FILE_CONTENT_CACHE_CONTROL,
    _attachment_disposition,
    _file_content_etag,
    _if_none_match_matches,
    _read_upload_capped,
)
from omnigent.server.routes.sessions.routes_resources import _get_image_compression_gate

FileId = Annotated[str, Path(max_length=64)]
Kind = Literal["upload", "artifact"]


def _form_text(form: FormData, name: str) -> str | None:
    value = form.get(name)
    if value is not None and not isinstance(value, str):
        raise OmnigentError(f"{name} must be text", code=ErrorCode.INVALID_INPUT)
    return value


def create_file_router(access: FactoryAccess) -> APIRouter:
    router = APIRouter(include_in_schema=False)
    reader = Annotated[FactoryCaller, Depends(gate(access))]
    editor = Annotated[FactoryCaller, Depends(gate(access, min_level=LEVEL_EDIT))]
    files_path = "/projects/{project_id}/files"
    file_path = files_path + "/{file_id}"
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
        request: Request, caller: FactoryCaller, ticket_id: str | None
    ) -> dict[str, Any]:
        """Read one multipart ``file``, with an optional ``title`` and ``description``."""
        # Multipart bodies are CORS-safelisted, so a cross-site page could post one.
        require_trusted_origin(request)
        try:
            async with request.form(max_files=1, max_fields=2) as form:
                sent = form.get("file")
                if not isinstance(sent, UploadFile) or not sent.filename:
                    raise OmnigentError(
                        "Send the file, with its name, as the multipart field file",
                        code=ErrorCode.INVALID_INPUT,
                    )
                content_type, limit = files.upload_type(sent.filename, sent.content_type)
                # Large images hold memory, so they share the session uploads' admission gate.
                admission = (
                    _get_image_compression_gate()
                    if content_type in _COMPRESSIBLE_IMAGE_MIMES
                    else contextlib.nullcontext()
                )
                async with admission:
                    content = await _read_upload_capped(sent, limit)
                new = files.Upload(sent.filename, sent.content_type, content)
                title, description = _form_text(form, "title"), _form_text(form, "description")
        except FormParserError as exc:
            raise OmnigentError(
                "Malformed multipart upload", code=ErrorCode.INVALID_INPUT
            ) from exc
        return await run(
            request,
            caller,
            files.save_file,
            new,
            title=title,
            description=description,
            ticket_id=ticket_id,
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
        after: Cursor = None,
        limit: int = Query(default=files.FILE_PAGE_DEFAULT, ge=1, le=files.FILE_PAGE_MAX),
    ) -> dict[str, Any]:
        """The project's files, newest first, optionally of one kind or since a time."""
        page = await run(
            request, caller, files.list_files, kind=kind, since=since, after=after, limit=limit
        )
        return {"object": "list", **page}

    @router.get(file_path)
    async def get_file(request: Request, file_id: FileId, caller: reader) -> dict[str, Any]:
        """A project file's name, type, size and where it came from."""
        return await run(request, caller, files.get_file, file_id)

    @router.get(file_path + "/content")
    async def file_content(request: Request, file_id: FileId, caller: reader) -> Response:
        """A project file's bytes, as a download."""
        stored = await run(request, caller, files.stored_file, file_id)
        etag = _file_content_etag(stored.blob_key or stored.id)
        cached = {"ETag": etag, "Cache-Control": FILE_CONTENT_CACHE_CONTROL}
        if _if_none_match_matches(request.headers.get("if-none-match"), etag):
            return Response(status_code=304, headers=cached)
        factory = factory_for(request, caller.project.user_id)
        content = await asyncio.to_thread(files.file_bytes, factory, stored)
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

    @router.delete(file_path)
    async def delete_file(request: Request, file_id: FileId, caller: editor) -> dict[str, Any]:
        """Delete a project file (Editor); an agent deletes only files agents saved."""
        await run(request, caller, files.delete_file, file_id)
        return {"id": file_id, "object": "factory.file.deleted", "deleted": True}

    @router.post(attachments_path, status_code=201)
    async def attach_file(request: Request, ticket_id: TicketId, caller: editor) -> dict[str, Any]:
        """Attach a file to a ticket (Editor): it's saved to the project and recorded as the
        ticket's output."""
        return await upload(request, caller, ticket_id)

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
