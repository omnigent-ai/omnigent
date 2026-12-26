"""Explicit shared references; Google content and authorization remain at Google."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ, AuthProvider
from omnigent.server.feature_flags import Feature
from omnigent.server.routes._auth_helpers import require_access_and_level, require_user
from omnigent.server.routes.scheduled_task_permissions import request_from_agent
from omnigent.session_documents import (
    SessionDocumentEntry,
    is_document_id,
    session_document_page,
    validate_google_docs_url,
)
from omnigent.stores.conversation_store import ConversationStore
from omnigent.stores.permission_store import PermissionStore
from omnigent.stores.session_document_store import (
    MAX_DOCUMENTS_PER_SESSION,
    SessionDocumentLimitError,
    SessionDocumentStore,
    UnreadableSessionDocumentsError,
)


class SessionDocumentAdd(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str = Field(min_length=1, max_length=4096)


class SessionDocumentResponse(BaseModel):
    session_id: str
    entries: list[SessionDocumentEntry]
    # Set on a list page that is not the last; pass it back as `after`.
    next_cursor: str | None = None


def create_session_documents_router(
    conversations: ConversationStore,
    documents: SessionDocumentStore | None,
    auth_provider: AuthProvider | None,
    permissions: PermissionStore | None,
) -> APIRouter:
    router = APIRouter()

    async def authorize(request: Request, session_id: str, level: int) -> str:
        if not request.app.state.feature_flags.enabled(Feature.GOOGLE_DOCS):
            raise OmnigentError("Google Docs is disabled", code=ErrorCode.FORBIDDEN)
        user_id = require_user(request, auth_provider)
        if request_from_agent(request):
            raise OmnigentError("User access is required", code=ErrorCode.FORBIDDEN)
        access = await require_access_and_level(
            user_id, session_id, level, permissions, conversations
        )
        conv = access.conversation or await asyncio.to_thread(
            conversations.get_conversation, session_id
        )
        if conv is None:
            raise OmnigentError("Session not found", code=ErrorCode.NOT_FOUND)
        if documents is None:
            raise OmnigentError(
                "Session document storage is unavailable", code=ErrorCode.INTERNAL_ERROR
            )
        return conv.id

    async def apply(
        response: Response,
        operation: Callable[..., list[SessionDocumentEntry] | None],
        canonical_id: str,
        *args: str,
    ) -> list[SessionDocumentEntry]:
        try:
            entries = await asyncio.to_thread(operation, canonical_id, *args)
        except SessionDocumentLimitError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.CONFLICT) from exc
        except UnreadableSessionDocumentsError as exc:
            raise OmnigentError(
                "Session document storage is unreadable", code=ErrorCode.INTERNAL_ERROR
            ) from exc
        if entries is None:
            raise OmnigentError("Session not found", code=ErrorCode.NOT_FOUND)
        # The shared list changes under other participants; never serve it from a cache.
        response.headers["Cache-Control"] = "no-store"
        return entries

    @router.get("/sessions/{session_id}/session-documents")
    async def read_documents(
        request: Request,
        response: Response,
        session_id: str,
        limit: int = Query(MAX_DOCUMENTS_PER_SESSION, ge=1, le=MAX_DOCUMENTS_PER_SESSION),
        after: str | None = Query(None, pattern=r"^[0-9]{1,16}:[A-Za-z0-9_-]{1,2048}$"),
    ) -> SessionDocumentResponse:
        """List newest first. Follow `next_cursor` with `after` until it is null."""
        canonical_id = await authorize(request, session_id, LEVEL_READ)
        assert documents is not None
        entries, next_cursor = session_document_page(
            await apply(response, documents.read, canonical_id), limit, after
        )
        return SessionDocumentResponse(
            session_id=canonical_id, entries=entries, next_cursor=next_cursor
        )

    @router.post("/sessions/{session_id}/session-documents")
    async def add_document(
        request: Request, response: Response, session_id: str, body: SessionDocumentAdd
    ) -> SessionDocumentResponse:
        canonical_id = await authorize(request, session_id, LEVEL_EDIT)
        assert documents is not None
        try:
            validate_google_docs_url(body.url)
            if len(body.url.strip()) > 2048:
                raise ValueError("Google Docs URL exceeds 2048 characters")
        except ValueError as exc:
            raise OmnigentError(
                "Expected a supported Google Docs URL of at most 2048 characters",
                code=ErrorCode.INVALID_INPUT,
            ) from exc
        entries = await apply(response, documents.add, canonical_id, body.url)
        return SessionDocumentResponse(session_id=canonical_id, entries=entries)

    @router.delete("/sessions/{session_id}/session-documents/{document_id}")
    async def remove_document(
        request: Request, response: Response, session_id: str, document_id: str
    ) -> SessionDocumentResponse:
        canonical_id = await authorize(request, session_id, LEVEL_EDIT)
        assert documents is not None
        if not is_document_id(document_id):
            raise OmnigentError("Invalid document identity", code=ErrorCode.INVALID_INPUT)
        entries = await apply(response, documents.remove, canonical_id, document_id)
        return SessionDocumentResponse(session_id=canonical_id, entries=entries)

    return router
