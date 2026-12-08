"""Long-term memory routes (``/v1/memory``).

Memory belongs to the authenticated user, not to a session, so the routes are
top level like ``/v1/scheduled-tasks``. The owner is always derived here from
the authenticated user; no request field names it. A ``memory_*`` tool call
arrives from a runner carrying the owner's credential, plus the calling session
in the orchestration-source header. For those calls the route also requires that
the session is the owner's, that the runner is the one bound to it, and that no
one else can add input to it (a collaborator's turn would otherwise run with the
owner's memory).

``/v1/projects/{project_id}/memory`` is a project's own memory (see
:mod:`omnigent.server.project_memory`). The project comes from the URL and must be
one the caller can see; for a tool call it must also be the calling session's
project, and the role comes from that session.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER, RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.server.assistant_source import assistant_reaches_project
from omnigent.server.auth import LEVEL_EDIT, RESERVED_USER_LOCAL, AuthProvider
from omnigent.server.feature_flags import Feature
from omnigent.server.project_memory import (
    ProjectMemoryCaller,
    project_memory_available,
    require_project_memory,
    require_project_memory_write,
    session_path,
)
from omnigent.server.role_side_chat import project_role_of_session, side_chat_source_id
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.routes.project_board_access import project_board_gate
from omnigent.server.session_orchestration import (
    require_bound_source,
    require_private_bound_source,
)
from omnigent.server.slack_responder import (
    calling_responder_lineage,
    open_channel_scope,
    responder_memory_prefixes,
)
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
    path_in_prefix,
    validate_path,
    validate_path_prefix,
)
from omnigent.stores.permission_store import PermissionStore
from omnigent.stores.project_store import ProjectStore
from omnigent.stores.project_store.access import can_write
from omnigent.util.uuid import InvalidUuidError, uuid_to_bytes


class MemoryWriteRequest(BaseModel):
    """Body of ``PUT /v1/memory/entry``."""

    model_config = ConfigDict(extra="forbid")

    path: str = Field(max_length=MAX_PATH_LENGTH)
    content: str = Field(max_length=MAX_CONTENT_BYTES)
    description: str | None = Field(default=None, max_length=MAX_DESCRIPTION_LENGTH)


class MemorySearchRequest(BaseModel):
    """Body of ``POST /v1/memory/search``."""

    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=1000)
    path_prefix: str | None = Field(default=None, max_length=MAX_PATH_LENGTH)
    limit: int = Field(default=DEFAULT_SEARCH_LIMIT, ge=1, le=MAX_SEARCH_LIMIT)


class MemoryEntryResponse(BaseModel):
    """One memory entry. ``content`` is empty in listings."""

    path: str
    content: str
    description: str | None
    created_at: int
    updated_at: int


class MemoryEntryList(BaseModel):
    """Response of ``GET /v1/memory/entries``."""

    entries: list[MemoryEntryResponse]
    next_page_token: str | None = None


class MemoryHitResponse(BaseModel):
    """One ranked search result."""

    entry: MemoryEntryResponse
    score: float


class MemorySearchResponse(BaseModel):
    """Response of ``POST /v1/memory/search``."""

    hits: list[MemoryHitResponse]


class MemoryDeleteResponse(BaseModel):
    """Response of ``DELETE /v1/memory/entry``."""

    deleted: bool


class MemoryScopeResponse(BaseModel):
    """Response of ``GET /v1/memory/scope``: whose memory the ``/v1/memory`` routes serve.

    ``owner`` is ``"user"`` for the caller's own memory, or ``"project"`` when a tool call
    comes from a session filed in a project, which uses that project's memory instead.
    """

    owner: str
    project_id: str | None = None
    identity_id: str | None = None
    writable_areas: list[str] = Field(default_factory=list)
    # The working-state document this session keeps, and for a branch its main session.
    working_state_path: str | None = None
    branch_of: str | None = None


class ProjectMemoryAccessResponse(BaseModel):
    """Response of ``GET /v1/projects/{project_id}/memory``: what the caller may do."""

    project_id: str
    identity_id: str | None
    writable_areas: list[str]


def _entry_response(entry: MemoryEntry) -> MemoryEntryResponse:
    """Drop the actor: it is always the caller."""
    return MemoryEntryResponse(
        path=entry.path,
        content=entry.content,
        description=entry.description,
        created_at=entry.created_at,
        updated_at=entry.updated_at,
    )


# How far up a sub-agent's parents the project lookup walks before refusing.
_MAX_LINEAGE_DEPTH = 32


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
            # Personal memory needs the deployment flag. A project's needs its own switch,
            # which the handler checks once it knows the project; only a project route or
            # a session's tool call can reach one.
            maybe_project = request.url.path.startswith("/v1/projects/") or (
                ORCHESTRATION_SOURCE_HEADER in request.headers
            )
            if not (
                request.app.state.feature_flags.enabled(Feature.MEMORY)
                or (maybe_project and project_memory_available(request.app))
            ):
                raise OmnigentError("Memory is disabled", code=ErrorCode.NOT_FOUND)
            return await handler(request)

        return memory_handler


def create_memory_router(
    memory_store: MemoryStore,
    *,
    auth_provider: AuthProvider | None,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
    project_store: ProjectStore | None = None,
) -> APIRouter:
    """
    Build the ``/memory`` router; mount it with ``prefix="/v1"``.

    :param memory_store: The configured backend.
    :param auth_provider: Resolves the caller; ``None`` is single-user mode.
    :param conversation_store: Resolves the calling session of a tool call.
    :param permission_store: Session sharing state. ``None`` refuses tool calls
        from authenticated users, whose calling session cannot be checked.
    :param project_store: Projects; mounts the project memory routes when set.
    :returns: The router.
    """
    # Project routes gate by Factory's level where Factory runs, and refuse viewers otherwise.
    router = APIRouter(
        route_class=_MemoryRoute,
        dependencies=[
            Depends(
                project_board_gate(
                    project_store,
                    auth_provider=auth_provider,
                    write_level=LEVEL_EDIT,
                    reading_posts=("/memory/search",),
                )
            )
        ],
    )

    def project_root(source: Any) -> Any:
        """The session in *source*'s lineage that is filed in a project, or ``None``.

        Sub-agents are created without a project, so they take their parent's: a role's
        Task agent uses the role's project memory, never the owner's personal memory.
        A cycle or a lineage past the depth limit is refused rather than treated as
        outside a project.
        """
        current, seen = source, set()
        while current is not None:
            if getattr(current, "project_id", None):
                return current
            parent = getattr(current, "parent_conversation_id", None)
            if not parent:
                return None
            if current.id in seen or len(seen) >= _MAX_LINEAGE_DEPTH:
                raise OmnigentError(
                    "This session's lineage can't be resolved", code=ErrorCode.FORBIDDEN
                )
            seen.add(current.id)
            current = conversation_store.get_conversation(parent)
        return None

    def caller_for(project: Any, source: Any, root: Any) -> ProjectMemoryCaller:
        """The memory caller for *source*, whose lineage reaches project session *root*.

        A side chat of a role's session is a branch of that role: it acts for the role,
        but keeps its own copy of the working state and isn't the main session.
        """
        assert project_store is not None
        branch_of = side_chat_source_id(root)
        role_session = branch_of or root.id
        role = project_role_of_session(project, role_session, conversation_store, project_store)
        branch = root.id if branch_of and role else None
        return ProjectMemoryCaller(
            project.id,
            is_agent=True,
            identity_id=role["id"] if role else None,
            may_edit=False,
            main_session=role is not None and branch is None and root.id == source.id,
            branch_session_id=branch,
            own_session=root.id == source.id,
        )

    def session_caller(
        request: Request, source: Any, user_id: str | None
    ) -> ProjectMemoryCaller | None:
        """A project session's caller for its project's memory, or ``None`` outside one.

        :raises OmnigentError: ``FORBIDDEN`` while the project's memory is off; the
            session never falls back to personal memory.
        """
        root = project_root(source)
        if root is None or project_store is None:
            return None
        project = project_store.get(root.project_id, user_id=user_id)
        if project is None:
            raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
        require_project_memory(request.app, project)
        return caller_for(project, source, root)

    def personal(request: Request, user_id: str | None) -> MemoryActor:
        """The caller's own memory, which only the deployment's ``memory`` flag turns on."""
        if not request.app.state.feature_flags.enabled(Feature.MEMORY):
            raise OmnigentError("Memory is disabled", code=ErrorCode.NOT_FOUND)
        return actor_for_user(user_id)

    def resolve_scope(request: Request) -> MemoryActor | ProjectMemoryCaller:
        """Whose memory a ``/v1/memory`` call reaches.

        A tool call from a session filed in a project uses that project's memory, never
        the user's, even when the session is shared: the project owns it. Any other
        tool call must come from the owner's private session on its bound runner.
        """
        user_id = require_user(request, auth_provider)
        source_id = (request.headers.get(ORCHESTRATION_SOURCE_HEADER) or "").strip()
        if not source_id:
            # A runner's own call (say, an agent's shell curl) must name its session, or
            # an agent in a project could reach the owner's personal memory.
            if RUNNER_TUNNEL_TOKEN_HEADER in request.headers:
                raise OmnigentError(
                    "An agent's memory call must come from its session's memory tools",
                    code=ErrorCode.FORBIDDEN,
                )
            return personal(request, user_id)
        if user_id is None:
            try:
                source = conversation_store.get_conversation(uuid_to_bytes(source_id).hex())
            except InvalidUuidError:
                source = None
            return session_caller(request, source, user_id) or personal(request, user_id)
        # A tool call: the session must be the owner's on the caller's bound runner.
        # Without sharing state that cannot be checked, so the call is refused.
        if permission_store is None:
            raise OmnigentError(
                "Memory tool calls need session permissions on this server",
                code=ErrorCode.FORBIDDEN,
            )
        source = require_bound_source(
            request, user_id, conversation_store, permission_store, private=False
        )
        caller = session_caller(request, source, user_id)
        if caller is not None:
            return caller
        # The user's own memory: a session shared with editors would run their turns on it.
        require_private_bound_source(request, user_id, conversation_store, permission_store)
        return personal(request, user_id)

    def resolve_project_caller(request: Request, project_id: str) -> ProjectMemoryCaller:
        """The project memory caller: a person on the project, or one of its sessions."""
        assert project_store is not None
        user_id = require_user(request, auth_provider)
        missing = OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
        try:
            project_id = uuid_to_bytes(project_id).hex()
        except InvalidUuidError:
            raise missing from None
        project = project_store.get(project_id, user_id=user_id)
        if project is None:
            raise missing
        require_project_memory(request.app, project)
        source_id = (request.headers.get(ORCHESTRATION_SOURCE_HEADER) or "").strip()
        if not source_id:
            # A runner's own call (say, an agent's shell curl) must name its session;
            # without one it would pass as a person and write any role's area.
            if RUNNER_TUNNEL_TOKEN_HEADER in request.headers:
                raise OmnigentError(
                    "An agent's project memory call must come from its session's memory tools",
                    code=ErrorCode.FORBIDDEN,
                )
            # A viewer (a READ share) reads project memory and writes none of it.
            role = project_store.role_of(project.id, user_id=user_id)
            return ProjectMemoryCaller(
                project.id, is_agent=False, identity_id=None, may_edit=can_write(role)
            )
        if user_id is not None:
            if permission_store is None:
                raise OmnigentError(
                    "Memory tool calls need session permissions on this server",
                    code=ErrorCode.FORBIDDEN,
                )
            # Project memory is the project's, so a shared session may use it too.
            source = require_bound_source(
                request, user_id, conversation_store, permission_store, private=False
            )
        else:
            try:
                source = conversation_store.get_conversation(uuid_to_bytes(source_id).hex())
            except InvalidUuidError:
                source = None
        # A session, or a sub-agent of one, reads and writes only its own project's memory.
        root = project_root(source)
        if root is None or root.project_id != project.id:
            # The person's own Otto uses it as the person does, at their level.
            if assistant_reaches_project(request, project.id):
                role = project_store.role_of(project.id, user_id=user_id)
                return ProjectMemoryCaller(
                    project.id, is_agent=False, identity_id=None, may_edit=can_write(role)
                )
            raise missing
        return caller_for(project, source, root)

    def read_scope(request: Request) -> ReadScope:
        """The read scope of a Slack responder lineage calling, or ``None`` for anyone else."""
        if ORCHESTRATION_SOURCE_HEADER not in request.headers:
            return None
        responder = calling_responder_lineage(request, conversation_store)
        if responder is None:
            return None
        # A channel open to people outside the project reads no memory at all.
        if open_channel_scope(request, conversation_store, project_store) is not None:
            return ()
        return responder_memory_prefixes(responder)

    def scoped(request: Request) -> tuple[MemoryActor, ProjectMemoryCaller | None]:
        scope = resolve_scope(request)
        if isinstance(scope, ProjectMemoryCaller):
            return scope.actor, scope
        return scope, None

    def at(caller: ProjectMemoryCaller | None, path: str) -> str:
        return session_path(caller, path) if caller is not None else path

    def under(caller: ProjectMemoryCaller | None, prefix: str | None) -> str | None:
        # A bare "/" or no prefix lists everything the caller can read.
        return prefix if caller is None or prefix in (None, "/") else at(caller, prefix)

    @router.get("/memory/scope", response_model=MemoryScopeResponse)
    async def memory_scope(request: Request) -> MemoryScopeResponse:
        _, caller = await asyncio.to_thread(scoped, request)
        if caller is None:
            return MemoryScopeResponse(owner="user")
        branch_of = None
        if caller.branch_session_id is not None:
            branch = conversation_store.get_conversation(caller.branch_session_id)
            branch_of = side_chat_source_id(branch) if branch is not None else None
        return MemoryScopeResponse(
            owner="project",
            project_id=caller.project_id,
            identity_id=caller.identity_id,
            writable_areas=caller.writable_areas(),
            working_state_path=caller.working_state(),
            branch_of=branch_of,
        )

    @router.put("/memory/entry", response_model=MemoryEntryResponse)
    async def write_entry(request: Request, body: MemoryWriteRequest) -> MemoryEntryResponse:
        actor, caller = await asyncio.to_thread(scoped, request)
        path = at(caller, body.path)
        if caller is not None:
            require_project_memory_write(caller, path)
        entry = await asyncio.to_thread(
            memory_store.write, actor, path, body.content, body.description
        )
        return _entry_response(entry)

    @router.get("/memory/entry", response_model=MemoryEntryResponse)
    async def get_entry(
        request: Request, path: Annotated[str, Query(max_length=MAX_PATH_LENGTH)]
    ) -> MemoryEntryResponse:
        actor, caller = await asyncio.to_thread(scoped, request)
        path = require_readable(await asyncio.to_thread(read_scope, request), at(caller, path))
        entry = await asyncio.to_thread(memory_store.get, actor, path)
        if entry is None:
            raise OmnigentError(f"No memory at {path!r}", code=ErrorCode.NOT_FOUND)
        return _entry_response(entry)

    @router.delete("/memory/entry", response_model=MemoryDeleteResponse)
    async def delete_entry(
        request: Request, path: Annotated[str, Query(max_length=MAX_PATH_LENGTH)]
    ) -> MemoryDeleteResponse:
        actor, caller = await asyncio.to_thread(scoped, request)
        path = at(caller, path)
        if caller is not None:
            require_project_memory_write(caller, path)
        return MemoryDeleteResponse(
            deleted=await asyncio.to_thread(memory_store.delete, actor, path)
        )

    @router.get("/memory/entries", response_model=MemoryEntryList)
    async def list_entries(
        request: Request,
        prefix: Annotated[str | None, Query(max_length=MAX_PATH_LENGTH)] = None,
        page_token: Annotated[str | None, Query(max_length=MAX_PATH_LENGTH)] = None,
        page_size: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
    ) -> MemoryEntryList:
        actor, caller = await asyncio.to_thread(scoped, request)
        prefix = readable_prefix(
            await asyncio.to_thread(read_scope, request), under(caller, prefix)
        )
        page = await asyncio.to_thread(memory_store.list, actor, prefix, page_token, page_size)
        return MemoryEntryList(
            entries=[_entry_response(entry) for entry in page.entries],
            next_page_token=page.next_page_token,
        )

    @router.post("/memory/search", response_model=MemorySearchResponse)
    async def search_entries(request: Request, body: MemorySearchRequest) -> MemorySearchResponse:
        actor, caller = await asyncio.to_thread(scoped, request)
        prefix = readable_prefix(
            await asyncio.to_thread(read_scope, request), under(caller, body.path_prefix)
        )
        if not memory_store.supports_search:
            raise OmnigentError(MEMORY_SEARCH_UNSUPPORTED, code=ErrorCode.NOT_FOUND)
        hits = await asyncio.to_thread(memory_store.search, actor, body.query, prefix, body.limit)
        return MemorySearchResponse(
            hits=[
                MemoryHitResponse(entry=_entry_response(hit.entry), score=hit.score)
                for hit in hits
            ]
        )

    if project_store is not None:
        _add_project_memory_routes(router, memory_store, resolve_project_caller, read_scope)
    return router


# A Slack thread's responder reads only the shared area and its role's, whatever path
# or prefix it asks for; ``None`` means the caller isn't one and reads as before.
ReadScope = tuple[str, ...] | None
_RESPONDER_READ_REFUSAL = (
    "A Slack thread's responder reads only the project's shared memory (/project) and "
    "its role's area (/identities/<role>)"
)


def require_readable(scope: ReadScope, path: str) -> str:
    """*path*, checked against a responder's read scope; unchanged for other callers."""
    if scope is None:
        return path
    normalized = validate_path(path)
    if not any(path_in_prefix(normalized, allowed) for allowed in scope):
        raise OmnigentError(_RESPONDER_READ_REFUSAL, code=ErrorCode.FORBIDDEN)
    return normalized


def readable_prefix(scope: ReadScope, prefix: str | None) -> str | None:
    """A listing or search prefix inside a responder's read scope, which it must name."""
    if scope is None:
        return prefix
    normalized = validate_path_prefix(prefix)
    if normalized is None:
        raise OmnigentError(
            _RESPONDER_READ_REFUSAL + "; pass one of them as the prefix",
            code=ErrorCode.FORBIDDEN,
        )
    return require_readable(scope, normalized)


def _add_project_memory_routes(
    router: APIRouter,
    memory_store: MemoryStore,
    resolve_caller: Callable[[Request, str], ProjectMemoryCaller],
    read_scope: Callable[[Request], ReadScope],
) -> None:
    """``/projects/{project_id}/memory``: the same operations on a project's memory."""
    base = "/projects/{project_id}/memory"

    @router.get(base, response_model=ProjectMemoryAccessResponse)
    async def get_project_memory_access(
        request: Request, project_id: str
    ) -> ProjectMemoryAccessResponse:
        caller = await asyncio.to_thread(resolve_caller, request, project_id)
        return ProjectMemoryAccessResponse(
            project_id=caller.project_id,
            identity_id=caller.identity_id,
            writable_areas=caller.writable_areas(),
        )

    @router.put(f"{base}/entry", response_model=MemoryEntryResponse)
    async def write_project_entry(
        request: Request, project_id: str, body: MemoryWriteRequest
    ) -> MemoryEntryResponse:
        caller = await asyncio.to_thread(resolve_caller, request, project_id)
        require_project_memory_write(caller, body.path)
        entry = await asyncio.to_thread(
            memory_store.write, caller.actor, body.path, body.content, body.description
        )
        return _entry_response(entry)

    @router.get(f"{base}/entry", response_model=MemoryEntryResponse)
    async def get_project_entry(
        request: Request,
        project_id: str,
        path: Annotated[str, Query(max_length=MAX_PATH_LENGTH)],
    ) -> MemoryEntryResponse:
        caller = await asyncio.to_thread(resolve_caller, request, project_id)
        path = require_readable(await asyncio.to_thread(read_scope, request), path)
        entry = await asyncio.to_thread(memory_store.get, caller.actor, path)
        if entry is None:
            raise OmnigentError(f"No memory at {path!r}", code=ErrorCode.NOT_FOUND)
        return _entry_response(entry)

    @router.delete(f"{base}/entry", response_model=MemoryDeleteResponse)
    async def delete_project_entry(
        request: Request,
        project_id: str,
        path: Annotated[str, Query(max_length=MAX_PATH_LENGTH)],
    ) -> MemoryDeleteResponse:
        caller = await asyncio.to_thread(resolve_caller, request, project_id)
        require_project_memory_write(caller, path)
        return MemoryDeleteResponse(
            deleted=await asyncio.to_thread(memory_store.delete, caller.actor, path)
        )

    @router.get(f"{base}/entries", response_model=MemoryEntryList)
    async def list_project_entries(
        request: Request,
        project_id: str,
        prefix: Annotated[str | None, Query(max_length=MAX_PATH_LENGTH)] = None,
        page_token: Annotated[str | None, Query(max_length=MAX_PATH_LENGTH)] = None,
        page_size: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
    ) -> MemoryEntryList:
        caller = await asyncio.to_thread(resolve_caller, request, project_id)
        prefix = readable_prefix(await asyncio.to_thread(read_scope, request), prefix)
        page = await asyncio.to_thread(
            memory_store.list, caller.actor, prefix, page_token, page_size
        )
        return MemoryEntryList(
            entries=[_entry_response(entry) for entry in page.entries],
            next_page_token=page.next_page_token,
        )

    @router.post(f"{base}/search", response_model=MemorySearchResponse)
    async def search_project_entries(
        request: Request, project_id: str, body: MemorySearchRequest
    ) -> MemorySearchResponse:
        caller = await asyncio.to_thread(resolve_caller, request, project_id)
        prefix = readable_prefix(await asyncio.to_thread(read_scope, request), body.path_prefix)
        if not memory_store.supports_search:
            raise OmnigentError(MEMORY_SEARCH_UNSUPPORTED, code=ErrorCode.NOT_FOUND)
        hits = await asyncio.to_thread(
            memory_store.search, caller.actor, body.query, prefix, body.limit
        )
        return MemorySearchResponse(
            hits=[
                MemoryHitResponse(entry=_entry_response(hit.entry), score=hit.score)
                for hit in hits
            ]
        )
