"""Long-term memory routes (``/v1/memory``).

Memory belongs to the authenticated user, not to a session, so the routes are
top level like ``/v1/scheduled-tasks``. The owner is always derived here from
the authenticated user; no request field names it. A ``memory_*`` tool call
arrives from a runner carrying the owner's credential, plus the calling session
in the orchestration-source header. For those calls the route also requires that
the session is the owner's, that the runner is the one bound to it, and that no
one else can add input to it (a collaborator's turn would otherwise run with the
owner's memory).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query, Request, Response
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.server.auth import RESERVED_USER_LOCAL, AuthProvider
from omnigent.server.feature_flags import Feature
from omnigent.server.memory_scope import (
    factory_memory_actor,
    parse_memory_scope,
    verified_memory_source,
)
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.session_orchestration import require_private_bound_source
from omnigent.stores.conversation_store import ConversationStore
from omnigent.stores.memory_store import (
    ACTOR_TYPE_USER,
    DEFAULT_PAGE_SIZE,
    DEFAULT_SEARCH_LIMIT,
    MAX_CONTENT_BYTES,
    MAX_DESCRIPTION_LENGTH,
    MAX_PAGE_SIZE,
    MAX_PATH_LENGTH,
    MAX_SEARCH_LIMIT,
    MEMORY_SEARCH_UNSUPPORTED,
    MemoryActor,
    MemoryEntry,
    MemoryStore,
)
from omnigent.stores.permission_store import PermissionStore
from omnigent.stores.user_settings_store import UserSettingsStore

# Backend cursors can encode filters and exceed the length of an individual path.
_MAX_PAGE_TOKEN_LENGTH = 8192


class MemoryWriteRequest(BaseModel):
    """Body of ``PUT /v1/memory/entry``."""

    model_config = ConfigDict(extra="forbid")

    path: str = Field(max_length=MAX_PATH_LENGTH)
    content: str = Field(max_length=MAX_CONTENT_BYTES)
    description: str | None = Field(default=None, max_length=MAX_DESCRIPTION_LENGTH)
    scope: str | None = Field(default=None, max_length=16)


class MemorySearchRequest(BaseModel):
    """Body of ``POST /v1/memory/search``."""

    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=1000)
    path_prefix: str | None = Field(default=None, max_length=MAX_PATH_LENGTH)
    limit: int = Field(default=DEFAULT_SEARCH_LIMIT, ge=1, le=MAX_SEARCH_LIMIT)
    scope: str | None = Field(default=None, max_length=16)


class MemoryEntryResponse(BaseModel):
    """One memory entry. ``content`` is empty in listings."""

    path: str
    content: str
    description: str | None
    created_at: int
    updated_at: int


class SelectableMemoryEntry(MemoryEntryResponse):
    entry_id: str | None = None


class MemoryEntryList(BaseModel):
    """Response of ``GET /v1/memory/entries``."""

    entries: list[SelectableMemoryEntry]
    next_page_token: str | None = None


class MemoryHitResponse(BaseModel):
    """One ranked search result."""

    entry: SelectableMemoryEntry
    score: float


class MemorySearchResponse(BaseModel):
    """Response of ``POST /v1/memory/search``."""

    hits: list[MemoryHitResponse]


class MemoryDeleteResponse(BaseModel):
    """Response of ``DELETE /v1/memory/entry``."""

    deleted: bool


class MemoryBatchDeleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    paths: list[Annotated[str, Field(max_length=MAX_PATH_LENGTH)]] = Field(
        min_length=1, max_length=MAX_PAGE_SIZE
    )


class MemoryBatchDeleteByIdRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entry_ids: list[Annotated[str, Field(min_length=1, max_length=255)]] = Field(
        min_length=1, max_length=MAX_PAGE_SIZE
    )


class MemoryBatchDeleteResult(BaseModel):
    path: str
    status: Literal["deleted", "missing", "failed"]


class MemoryBatchDeleteByIdResult(BaseModel):
    entry_id: str
    status: Literal["deleted", "missing", "failed"]


class MemoryBatchDeleteResponse(BaseModel):
    results: list[MemoryBatchDeleteResult | MemoryBatchDeleteByIdResult]


def _entry_response(entry: MemoryEntry) -> SelectableMemoryEntry:
    """Drop the actor: it is always the caller."""
    return SelectableMemoryEntry(
        entry_id=entry.entry_id,
        path=entry.path,
        content=entry.content,
        description=entry.description,
        created_at=entry.created_at,
        updated_at=entry.updated_at,
    )


def actor_for_user(user_id: str | None) -> MemoryActor:
    """
    Memory actor for an authenticated user.

    :param user_id: Authenticated user id, or ``None`` when auth is disabled.
    :returns: The user actor; ``local`` in single-user mode.
    """
    return MemoryActor(ACTOR_TYPE_USER, RESERVED_USER_LOCAL if user_id is None else user_id)


class _MemoryRoute(APIRoute):
    """Answer 404 while memory is off, before FastAPI parses or validates the request.

    A router dependency would run too late: FastAPI decodes a JSON body before
    resolving dependencies, so malformed JSON would still get a 422.
    """

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def memory_handler(request: Request) -> Response:
            if not request.app.state.feature_flags.enabled(Feature.MEMORY):
                raise OmnigentError("Memory is disabled", code=ErrorCode.NOT_FOUND)
            return await handler(request)

        return memory_handler


class _MemoryPreferenceRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def preference_handler(request: Request) -> Response:
            if not request.app.state.feature_flags.enabled(Feature.MEMORY):
                raise OmnigentError("Memory is disabled", code=ErrorCode.NOT_FOUND)
            if getattr(request.app.state, "user_settings_store", None) is None:
                raise OmnigentError("Memory setting is unavailable", code=ErrorCode.NOT_FOUND)
            return await handler(request)

        return preference_handler


def create_memory_router(
    memory_store: MemoryStore,
    *,
    auth_provider: AuthProvider | None,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
    user_settings_store: UserSettingsStore | None = None,
) -> APIRouter:
    """
    Build the ``/memory`` router; mount it with ``prefix="/v1"``.

    :param memory_store: The configured backend.
    :param auth_provider: Resolves the caller; ``None`` is single-user mode.
    :param conversation_store: Resolves the calling session of a tool call.
    :param permission_store: Session sharing state. ``None`` refuses tool calls
        from authenticated users, whose calling session cannot be checked.
    :param user_settings_store: Current user choices, checked on every agent operation.
    :returns: The router.
    """
    router = APIRouter(route_class=_MemoryRoute)

    async def resolve_actor(
        request: Request, scope: str | None = None, *, writing: bool = False
    ) -> MemoryActor:
        agent_call = bool((request.headers.get(ORCHESTRATION_SOURCE_HEADER) or "").strip())
        check_preference = agent_call and user_settings_store is not None
        return await asyncio.to_thread(
            checked_actor, request, agent_call, check_preference, scope, writing=writing
        )

    def checked_actor(
        request: Request,
        agent_call: bool,
        check_preference: bool,
        scope: str | None,
        *,
        writing: bool,
    ) -> MemoryActor:
        if scope is not None and not request.app.state.feature_flags.enabled(
            Feature.FACTORY_MEMORY
        ):
            raise OmnigentError("Factory memory is disabled", code=ErrorCode.NOT_FOUND)
        user_id = require_user(request, auth_provider)
        source_id = (request.headers.get(ORCHESTRATION_SOURCE_HEADER) or "").strip()
        if scope is None:
            if agent_call and user_id is not None:
                # A tool call: the session must be the owner's and private, and the
                # caller must be its bound runner. Without sharing state that cannot
                # be checked, so the call is refused.
                if permission_store is None:
                    raise OmnigentError(
                        "Memory tool calls need session permissions on this server",
                        code=ErrorCode.FORBIDDEN,
                    )
                require_private_bound_source(
                    request, user_id, conversation_store, permission_store, owner_private=True
                )
            if check_preference and user_settings_store is not None:
                if not user_settings_store.get_managed_memory_enabled(user_id=user_id):
                    raise OmnigentError(
                        "Managed memory use is disabled in your settings",
                        code=ErrorCode.FORBIDDEN,
                    )
            return actor_for_user(user_id)
        checked_scope = parse_memory_scope(scope)
        factory = getattr(request.app.state, "factory", None)
        source = verified_memory_source(
            request,
            user_id,
            source_id,
            conversations=conversation_store,
            permissions=permission_store,
            factory=factory,
        )
        if check_preference and user_settings_store is not None:
            if not user_settings_store.get_managed_memory_enabled(user_id=user_id):
                raise OmnigentError(
                    "Managed memory use is disabled in your settings",
                    code=ErrorCode.FORBIDDEN,
                )
        assert factory is not None
        return factory_memory_actor(factory, source, checked_scope, writing=writing)

    @router.put("/memory/entry", response_model=MemoryEntryResponse)
    async def write_entry(request: Request, body: MemoryWriteRequest) -> MemoryEntryResponse:
        actor = await resolve_actor(request, body.scope, writing=True)
        entry = await asyncio.to_thread(
            memory_store.write, actor, body.path, body.content, body.description
        )
        return _entry_response(entry)

    @router.get("/memory/entry", response_model=MemoryEntryResponse)
    async def get_entry(
        request: Request,
        path: Annotated[str, Query(max_length=MAX_PATH_LENGTH)],
        scope: Annotated[str | None, Query(max_length=16)] = None,
    ) -> MemoryEntryResponse:
        actor = await resolve_actor(request, scope, writing=False)
        entry = await asyncio.to_thread(memory_store.get, actor, path)
        if entry is None:
            raise OmnigentError(f"No memory at {path!r}", code=ErrorCode.NOT_FOUND)
        return _entry_response(entry)

    @router.delete("/memory/entry", response_model=MemoryDeleteResponse)
    async def delete_entry(
        request: Request,
        path: Annotated[str, Query(max_length=MAX_PATH_LENGTH)],
        scope: Annotated[str | None, Query(max_length=16)] = None,
    ) -> MemoryDeleteResponse:
        actor = await resolve_actor(request, scope, writing=True)
        return MemoryDeleteResponse(
            deleted=await asyncio.to_thread(memory_store.delete, actor, path)
        )

    @router.post("/memory/entries:batchDelete", response_model=MemoryBatchDeleteResponse)
    async def batch_delete_entries(
        request: Request, body: MemoryBatchDeleteRequest | MemoryBatchDeleteByIdRequest
    ) -> MemoryBatchDeleteResponse:
        if (request.headers.get(ORCHESTRATION_SOURCE_HEADER) or "").strip():
            raise OmnigentError(
                "Batch deletion is available only for memory management",
                code=ErrorCode.FORBIDDEN,
            )
        actor = await resolve_actor(request)
        if isinstance(body, MemoryBatchDeleteByIdRequest):
            results = await asyncio.to_thread(
                memory_store.delete_many_by_id, actor, body.entry_ids
            )
            return MemoryBatchDeleteResponse(
                results=[
                    MemoryBatchDeleteByIdResult(entry_id=entry_id, status=status)
                    for entry_id, status in results
                ]
            )
        results = await asyncio.to_thread(memory_store.delete_many, actor, body.paths)
        return MemoryBatchDeleteResponse(
            results=[MemoryBatchDeleteResult(path=path, status=status) for path, status in results]
        )

    @router.get("/memory/entries", response_model=MemoryEntryList)
    async def list_entries(
        request: Request,
        prefix: Annotated[str | None, Query(max_length=MAX_PATH_LENGTH)] = None,
        page_token: Annotated[str | None, Query(max_length=_MAX_PAGE_TOKEN_LENGTH)] = None,
        page_size: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
        scope: Annotated[str | None, Query(max_length=16)] = None,
    ) -> MemoryEntryList:
        actor = await resolve_actor(request, scope, writing=False)
        page = await asyncio.to_thread(memory_store.list, actor, prefix, page_token, page_size)
        return MemoryEntryList(
            entries=[_entry_response(entry) for entry in page.entries],
            next_page_token=page.next_page_token,
        )

    @router.post("/memory/search", response_model=MemorySearchResponse)
    async def search_entries(request: Request, body: MemorySearchRequest) -> MemorySearchResponse:
        actor = await resolve_actor(request, body.scope, writing=False)
        if not memory_store.supports_search:
            raise OmnigentError(MEMORY_SEARCH_UNSUPPORTED, code=ErrorCode.NOT_FOUND)
        hits = await asyncio.to_thread(
            memory_store.search, actor, body.query, body.path_prefix, body.limit
        )
        return MemorySearchResponse(
            hits=[
                MemoryHitResponse(entry=_entry_response(hit.entry), score=hit.score)
                for hit in hits
            ]
        )

    return router
