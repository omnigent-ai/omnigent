"""API route for importing normalized local harness transcripts."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import secrets
import threading
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from typing import Any, Literal, cast, get_args

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, field_validator, model_validator

from omnigent.db.utils import builtin_agent_id, generate_item_id
from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.entities import CompactionData, Conversation, NewConversationItem, parse_item_data
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.host.frames import HostImportLocalByIdFrame, HostImportLocalFrame, encode_host_frame
from omnigent.inner._subprocess_lifecycle import await_joined
from omnigent.native.native_coding_agents import native_coding_agent_for_harness
from omnigent.server.agent_session_scope import agent_scope_enabled, require_session_scope
from omnigent.server.auth import LEVEL_OWNER, AuthProvider
from omnigent.server.host_registry import HostConnection, HostRegistry
from omnigent.server.routes._auth_helpers import require_access, require_user
from omnigent.server.routes._content_type import require_json_content_type
from omnigent.server.routes._host_launch import host_absent_error, resolve_host_owner
from omnigent.server.routes._session_create_validation import resolve_project_session_create
from omnigent.server.schemas import SessionCreateRequest
from omnigent.session_import import (
    IMPORT_EXTERNAL_SESSION_ID_LABEL_KEY,
    IMPORT_SOURCE_LABEL_KEY,
    MAX_IMPORT_ITEMS,
    ImportSource,
    title_from_items,
)
from omnigent.stores import AgentStore, ConversationStore
from omnigent.stores.conversation_store import ConversationAlreadyExistsError
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store import PermissionStore
from omnigent.stores.project_store import ProjectStore
from omnigent.tools.browser_agent_tools import browser_agent_tools_creation_labels

_logger = logging.getLogger(__name__)

_LOCAL_IMPORT_STREAM_ERROR_MESSAGE = (
    "The local session import stopped unexpectedly. Retry the import or contact an administrator."
)


def _record_local_import_failure(error: OmnigentError) -> tuple[str, str]:
    """Log the import exception and return its safe client correlation data."""
    error_id = f"err_{secrets.token_hex(16)}"
    _logger.error(
        "Local session import failed; error_id=%s",
        error_id,
        extra={"error_id": error_id},
        exc_info=error,
    )
    return error_id, f"{_LOCAL_IMPORT_STREAM_ERROR_MESSAGE} Error ID: {error_id}."


class ImportItemInput(BaseModel):
    """One normalized existing Omnigent item received from the CLI."""

    type: str
    response_id: str = Field(min_length=1, max_length=64)
    data: dict[str, object]

    def to_item(self) -> NewConversationItem:
        """Validate the type-specific payload and return a new item entity."""
        try:
            data = parse_item_data(self.type, self.data)
            return NewConversationItem(type=self.type, response_id=self.response_id, data=data)
        except (TypeError, ValueError) as exc:
            raise OmnigentError(
                f"Invalid imported {self.type!r} item: {exc}",
                code=ErrorCode.INVALID_INPUT,
            ) from exc


class ImportSessionRequest(BaseModel):
    """Request body for importing one local harness session.

    ``project_id`` files the imported session into a first-class project the
    caller owns, with the same ownership, default-fill, and mismatch-warning
    semantics as ``POST /v1/sessions``.
    """

    source: ImportSource
    external_session_id: str = Field(min_length=1, max_length=128)
    workspace: str | None = Field(default=None, max_length=2048)
    title: str | None = Field(default=None, max_length=512)
    force: bool = False
    project_id: str | None = None
    # The importing CLI's own host, so the session binds back to the machine
    # the transcript came from and resumes there. Bound only alongside a
    # workspace (the workspace-required-for-host check constraint).
    host_id: str | None = None
    # The harness had archived this session (e.g. ``codex archive``); the
    # imported conversation is archived too instead of landing in the sidebar.
    archived: bool = False
    items: list[ImportItemInput] = Field(min_length=1, max_length=MAX_IMPORT_ITEMS)

    @field_validator("external_session_id")
    @classmethod
    def strip_external_session_id(cls, value: str) -> str:
        """Reject a source session id that is only whitespace."""
        value = value.strip()
        if not value:
            raise ValueError("external_session_id must not be blank")
        return value


class ImportSessionResponse(BaseModel):
    """Result of importing or locating one source session."""

    session_id: str
    status: Literal["imported"]
    item_count: int


class LocalImportRequest(BaseModel):
    """Request to import local harness sessions from a host.

    Unlike ``/imports`` (the CLI posts already-normalized items), the server
    asks the chosen host to read + normalize its own transcripts over the
    tunnel — the transcripts live on the caller's machine, not the server. A
    supplied ``session_id`` loads that exact session without enumerating local
    history.
    """

    host_id: str
    # A specific harness, or "all" to import from every supported harness on
    # the host in one batch (each imported session keeps its own source).
    source: ImportSource | Literal["all"]
    limit: int = Field(default=10, ge=1, le=1000)
    session_id: str | None = Field(default=None, min_length=1, max_length=128)

    @field_validator("session_id")
    @classmethod
    def strip_session_id(cls, value: str | None) -> str | None:
        """Reject an exact session id that is only whitespace."""
        if value is None:
            return None
        value = value.strip()
        if not value:
            raise ValueError("session_id must not be blank")
        return value

    @model_validator(mode="after")
    def exact_import_needs_harness(self) -> LocalImportRequest:
        """An id is only meaningful within one harness namespace."""
        if self.session_id is not None and self.source == "all":
            raise ValueError("an exact session import requires a specific harness")
        return self


class ImportedSessionRef(BaseModel):
    """One freshly imported session: its new id plus display title.

    ``title`` is ``None`` when the session has no native title and no first user
    message to synthesize from; the UI falls back to a placeholder. Also the
    shape of each ``{"event": "session", ...}`` line the
    ``/imports/local/stream`` endpoint emits.
    """

    session_id: str
    title: str | None = None


class ImportFailureRef(BaseModel):
    """One session that could not be imported, with a user-facing reason.

    ``external_session_id`` / ``source`` name the source session when known (a
    host that reports only a count leaves them ``None``); ``reason`` explains the
    failure so the UI can show it instead of an anonymous "N failed". Also the
    shape of each ``{"event": "failed", ...}`` line on the stream endpoint.
    """

    external_session_id: str | None = None
    source: str | None = None
    reason: str


class LocalImportResponse(BaseModel):
    """Buffered batch result for ``POST /v1/imports/local``.

    The streaming ``/imports/local/stream`` endpoint carries the same tally on
    its terminal ``{"event": "done", ...}`` line instead.
    """

    imported: int
    already_imported: int
    failed: int
    sessions: list[ImportedSessionRef]
    # One entry per failed session (with a reason); its length equals ``failed``.
    failures: list[ImportFailureRef] = Field(default_factory=list)


@dataclass
class _ImportLockEntry:
    """One process-local source lock and its active/waiting user count."""

    lock: asyncio.Lock
    users: int = 0


_IMPORT_LOCKS: WorkspaceScopedCache[tuple[ImportSource, str], _ImportLockEntry] = (
    WorkspaceScopedCache()
)
_IMPORT_LOCKS_GUARD = threading.Lock()


def _import_conversation_id(source: ImportSource, external_session_id: str) -> str:
    """Derive one stable database identity for an imported source session."""
    value = f"import:{source}:{external_session_id}"
    return hashlib.sha256(value.encode()).hexdigest()[:32]


def _import_event_line(payload: dict[str, object]) -> bytes:
    """Encode one NDJSON line for the ``/imports/local`` stream."""
    return (json.dumps(payload) + "\n").encode()


@contextlib.asynccontextmanager
async def _hold_import_source(
    source: ImportSource, external_session_id: str
) -> AsyncIterator[None]:
    """Serialize imports of one source identity in this server, cleanup included."""
    key = (source, external_session_id)
    with _IMPORT_LOCKS_GUARD:
        entry = _IMPORT_LOCKS.setdefault(key, _ImportLockEntry(lock=asyncio.Lock()))
        entry.users += 1
    try:
        async with entry.lock:
            yield
    finally:
        with _IMPORT_LOCKS_GUARD:
            entry.users -= 1
            if entry.users == 0:
                _IMPORT_LOCKS.pop(key, None)


async def _serialize_source_import(body: ImportSessionRequest) -> AsyncIterator[None]:
    """Serialize concurrent imports for one source identity in this server."""
    async with _hold_import_source(body.source, body.external_session_id):
        yield


async def _rollback_import(conversation_store: ConversationStore, conversation_id: str) -> None:
    """Delete a half-written import; logged, never raised over the original error."""
    try:
        await conversation_store.delete_conversation(conversation_id)
    except Exception:
        _logger.exception("Could not roll back partial import %s", conversation_id)


# Per-frame (inter-session) timeout: the host streams one session at a time, so
# this bounds the gap between frames — one transcript's read — not the whole
# batch. A batch of any size can take arbitrarily long without tripping it, so
# this can be tight: it's how fast a stalled or silently-dropped host is caught.
_HOST_IMPORT_TIMEOUT_S: float = 60.0


async def _stream_local_sessions_from_host(
    *,
    host_registry: HostRegistry,
    host_conn: HostConnection,
    source: str,
    limit: int,
    session_id: str | None = None,
    stats: dict[str, Any] | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Yield requested local sessions one at a time as they stream in.

    Sends a recent or exact import frame and drains the per-request queue the
    tunnel fills: each ``host.import_local_session`` frame yields one session
    dict (``{total, external_session_id, workspace, items, title, source,
    archived}``); the terminal ``host.import_local_done`` ends the stream. The
    caller persists each session as it arrives, so a large batch never buffers
    in one frame.

    :raises OmnigentError: If the host connection drops, a frame times out, or
        the host reports a read failure.
    """
    request_id = secrets.token_hex(8)
    request_frame = (
        HostImportLocalByIdFrame(
            request_id=request_id,
            source=source,
            session_id=session_id,
            allow_session_chunks=True,
        )
        if session_id is not None
        else HostImportLocalFrame(
            request_id=request_id,
            source=source,
            limit=limit,
            allow_session_chunks=True,
        )
    )
    frame = encode_host_frame(request_frame)
    queue: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue()
    host_conn.pending_import_local[request_id] = queue
    try:
        try:
            host_registry.send_text(host_conn, frame)
        except ConnectionError as exc:
            raise OmnigentError(
                f"host '{host_conn.host_id}' connection lost during import",
                code=ErrorCode.CONFLICT,
            ) from exc
        while True:
            try:
                kind, data = await asyncio.wait_for(queue.get(), timeout=_HOST_IMPORT_TIMEOUT_S)
            except TimeoutError as exc:
                raise OmnigentError(
                    f"host '{host_conn.host_id}' stalled mid-import "
                    f"(no session within {_HOST_IMPORT_TIMEOUT_S:.0f}s)",
                    code=ErrorCode.CONFLICT,
                ) from exc
            if kind == "progress":
                continue
            if kind == "session":
                yield data
            else:  # "done"
                if data.get("status") != "ok":
                    raise OmnigentError(
                        data.get("error") or "host failed to read local sessions",
                        code=ErrorCode.INTERNAL_ERROR,
                    )
                # Sessions the host enumerated but couldn't read send no frame;
                # surface the count (every host) and per-session reasons (newer
                # hosts) so the caller's tally covers every target and can
                # explain each failure.
                if stats is not None:
                    stats["host_failed"] = int(data.get("failed") or 0)
                    raw_failures = data.get("failures")
                    stats["host_failures"] = (
                        [entry for entry in raw_failures if isinstance(entry, dict)]
                        if isinstance(raw_failures, list)
                        else []
                    )
                return
    finally:
        host_conn.pending_import_local.pop(request_id, None)


def _anchor_compactions(items: list[NewConversationItem]) -> list[NewConversationItem]:
    """Point each imported compaction at the stored item it follows, or itself when first.

    Only anchors get a minted ``stable_id``, since the store looks up every stable id.
    """
    anchored = list(items)
    for index, item in enumerate(items):
        if not isinstance(item.data, CompactionData):
            continue
        boundary = index - 1 if index else index
        if anchored[boundary].stable_id is None:
            anchored[boundary] = anchored[boundary].model_copy(
                update={"stable_id": generate_item_id(anchored[boundary].type)}
            )
        boundary_id = anchored[boundary].stable_id
        anchored[index] = anchored[index].model_copy(
            update={"data": item.data.model_copy(update={"last_item_id": boundary_id})}
        )
    return anchored


def create_imports_router(
    conversation_store: ConversationStore,
    agent_store: AgentStore,
    *,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
    project_store: ProjectStore | None = None,
    host_registry: HostRegistry | None = None,
    host_store: HostStore | None = None,
) -> APIRouter:
    """Create the local-session import router."""
    router = APIRouter()

    def _find_existing_session(
        source: ImportSource, external_session_id: str
    ) -> Conversation | None:
        """The session that already wraps *external_session_id*, preferring its import.

        A forced import deletes the session it replaces only after the import lands, so
        a failed delete leaves both carrying the id, and the store returns the older one.
        The import's id is derived from the source session, so look it up first.
        """
        imported = conversation_store.get_conversation(
            _import_conversation_id(source, external_session_id)
        )
        if imported is not None:
            return imported
        return conversation_store.find_conversation_by_external_session_id(external_session_id)

    async def _persist_import(
        *,
        source: ImportSource,
        external_session_id: str,
        items: list[NewConversationItem],
        workspace: str | None,
        user_id: str | None,
        native_title: str | None = None,
        project_id: str | None = None,
        project_explicit: bool = True,
        host_id: str | None = None,
        archived: bool = False,
        replace_conversation_id: str | None = None,
        request_headers: Mapping[str, str] | None = None,
    ) -> tuple[str, str | None]:
        """Create the conversation, append items, stamp import labels, grant owner.

        Shared by ``/imports`` (client-normalized items) and ``/imports/local``
        (server-read transcripts). ``native_title`` is the harness's own title
        when the caller has one; otherwise the title is synthesized from the
        first user message. ``project_id`` files the session into a project the
        caller owns (``/imports/local`` passes none). ``host_id`` binds the
        session to the host that read the transcript (``/imports/local``), so
        resuming defaults to the machine the workspace lives on; bound only
        alongside a workspace (the ``ck_conversations_workspace_required_for_host``
        check constraint). ``archived`` files the session under Archived
        sessions when the harness had archived it. ``request_headers`` are the
        import request's; the desktop app's browser-tool header labels the
        session as on a create. Caller authorizes any
        ``replace_conversation_id``; replacement waits until validation
        succeeds. Returns ``(conversation id, title)``.
        """
        native_agent = native_coding_agent_for_harness(f"{source}-native")
        if native_agent is None:
            raise OmnigentError(
                f"Unsupported import source: {source}",
                code=ErrorCode.INVALID_INPUT,
            )
        agent_id = builtin_agent_id(native_agent.agent_name)
        if await asyncio.to_thread(agent_store.get, agent_id) is None:
            raise OmnigentError(
                f"The {native_agent.display_name} built-in agent is unavailable",
                code=ErrorCode.INTERNAL_ERROR,
            )
        # Route the optional target project through the shared create
        # chokepoint: ownership (unowned/unknown → 404), default-fill of
        # omitted fields from the project config, and mismatch warnings all
        # behave exactly as on POST /v1/sessions. Only genuinely-present
        # fields go into the body so absent ones stay defaultable.
        create_kwargs: dict[str, Any] = {"agent_id": agent_id}
        if workspace is not None:
            create_kwargs["workspace"] = workspace
            # The workspace path lives on the importing host; bind there so
            # resume lands on the right machine. Requires a workspace (check
            # constraint), so only set host_id when one is recorded.
            if host_id is not None:
                # Host ownership must still hold when the import is persisted.
                if host_store is not None:
                    await asyncio.to_thread(
                        resolve_host_owner, user_id=user_id, host_id=host_id, host_store=host_store
                    )
                create_kwargs["host_id"] = host_id
        if project_id is not None:
            create_kwargs["project_id"] = project_id
        create_body = SessionCreateRequest(**create_kwargs)
        if not project_explicit:
            create_body.model_fields_set.discard("project_id")
        resolved_create = await resolve_project_session_create(
            body=create_body,
            user_id=user_id,
            project_store=project_store,
        )
        agent_id = resolved_create.body.agent_id
        workspace = resolved_create.body.workspace
        resolved_host_id = resolved_create.body.host_id
        title = (native_title or "").strip() or title_from_items(items)
        conversation_id = _import_conversation_id(source, external_session_id)

        def _create() -> Conversation:
            return conversation_store.create_conversation(
                title=title,
                agent_id=agent_id,
                host_id=resolved_host_id,
                workspace=workspace,
                conversation_id=conversation_id,
                project_id=resolved_create.project_id,
            )

        # Set once the row exists, so a rollback knows what to delete.
        created: list[str] = []

        def _already_imported() -> OmnigentError:
            return OmnigentError(
                "This source session has already been imported",
                code=ErrorCode.CONFLICT,
            )

        async def _write() -> None:
            # A prior row under this same id (a forced replacement, or an incomplete
            # import being repaired) is dropped first, keeping its host binding; any
            # other prior row is dropped once this import has landed (below).
            if replace_conversation_id == conversation_id:
                await conversation_store.delete_conversation(
                    conversation_id, preserve_host_binding=resolved_host_id
                )
            try:
                conversation = await asyncio.to_thread(_create)
            except ConversationAlreadyExistsError as exc:
                # The id is taken by a finished import, or by one a crash or shutdown
                # left incomplete, which is repaired rather than read as imported.
                existing = await asyncio.to_thread(
                    conversation_store.get_conversation, conversation_id
                )
                if existing is None or not await _is_incomplete_import(
                    existing, source, external_session_id, user_id, len(items)
                ):
                    raise _already_imported() from exc
                _logger.warning("Repairing an incomplete import %s", conversation_id)
                await conversation_store.delete_conversation(
                    conversation_id, preserve_host_binding=resolved_host_id
                )
                try:
                    conversation = await asyncio.to_thread(_create)
                except ConversationAlreadyExistsError as again:
                    raise _already_imported() from again
            created.append(conversation.id)
            await asyncio.to_thread(
                conversation_store.append, conversation.id, _anchor_compactions(items)
            )
            labels = {
                **native_agent.presentation_labels,
                IMPORT_SOURCE_LABEL_KEY: source,
                IMPORT_EXTERNAL_SESSION_ID_LABEL_KEY: external_session_id,
                **browser_agent_tools_creation_labels(request_headers or {}),
            }
            await asyncio.to_thread(conversation_store.set_labels, conversation.id, labels)
            if archived:
                await asyncio.to_thread(
                    conversation_store.update_conversation_with_changes,
                    conversation.id,
                    archived=True,
                )
            if permission_store is not None and user_id is not None:
                await asyncio.to_thread(permission_store.ensure_user, user_id)
                await asyncio.to_thread(
                    permission_store.grant,
                    user_id,
                    conversation.id,
                    LEVEL_OWNER,
                )
            # Last: the external id is the dedupe key, so the source session only
            # counts as imported once everything above has landed.
            await asyncio.to_thread(
                conversation_store.set_external_session_id,
                conversation.id,
                external_session_id,
            )

        # A cancelled caller waits for the write, so cleanup runs under the source
        # lock and no retry can see the row before it is settled.
        write = asyncio.ensure_future(_write())
        try:
            await await_joined(write)
        except Exception:
            if created:
                await await_joined(_rollback_import(conversation_store, created[0]))
            raise
        except BaseException:
            # A write cancelled itself (server shutdown) may still be writing in its
            # thread, so its row is left for the next import to repair. A committed
            # replacement under the same id is kept: its original is already gone.
            if (
                created
                and not write.cancelled()
                and not (write.exception() is None and replace_conversation_id == created[0])
            ):
                await await_joined(_rollback_import(conversation_store, created[0]))
            raise
        if replace_conversation_id is not None and replace_conversation_id != created[0]:
            await conversation_store.delete_conversation(replace_conversation_id)
        return created[0], title

    async def _is_incomplete_import(
        conversation: Conversation,
        source: ImportSource,
        external_session_id: str,
        user_id: str | None,
        item_count: int,
    ) -> bool:
        """Whether this importer may replace an import that never finished writing.

        Only the deterministic import id qualifies (a native run of the same
        session has its own id). It either never got its external id (written
        last) or holds no items (older servers wrote the external id first).
        One with more items than this import brings was continued after the
        crash, so it is kept. The id derives from the source session alone, so
        another user importing the same external id lands on the same row: only
        its owner may replace it.
        """
        if conversation.id != _import_conversation_id(source, external_session_id):
            return False
        if (conversation.next_position or 0) > item_count:
            return False
        if conversation.external_session_id == external_session_id:
            page = await asyncio.to_thread(conversation_store.list_items, conversation.id, limit=1)
            if page.data:
                return False
        return await _importer_owns_partial(conversation.id, user_id)

    async def _importer_owns_partial(conversation_id: str, user_id: str | None) -> bool:
        """Whether ``user_id`` may replace a half-written import row.

        The owner check is the one ``--force`` replacement uses. A row that
        never got its owner grant (the grant is written after the items)
        belongs to nobody, so the importer may replace it. Auth off (no
        permission store or user) is single-user, like the host check.
        """
        if permission_store is None or user_id is None:
            return True
        try:
            await require_access(
                user_id, conversation_id, LEVEL_OWNER, permission_store, conversation_store
            )
            return True
        except OmnigentError:
            pass
        try:
            return not await asyncio.to_thread(permission_store.has_any_grants, conversation_id)
        except NotImplementedError:
            # Stores whose ownership is fixed at create time (no grant rows)
            # can't have an ownerless row; the owner check above is final.
            return False

    @router.post(
        "/imports",
        response_model=ImportSessionResponse,
        dependencies=[
            Depends(require_json_content_type),
            Depends(_serialize_source_import),
        ],
    )
    async def import_session(
        body: ImportSessionRequest,
        request: Request,
        response: Response,
    ) -> ImportSessionResponse:
        """Import one normalized transcript, optionally replacing its prior import."""
        user_id = require_user(request, auth_provider)
        items = [item.to_item() for item in body.items]
        existing = await asyncio.to_thread(
            _find_existing_session, body.source, body.external_session_id
        )
        replace_id: str | None = None
        if existing is not None and await _is_incomplete_import(
            existing, body.source, body.external_session_id, user_id, len(items)
        ):
            # A crash or shutdown left it half-written: import it again in its place.
            replace_id, existing = existing.id, None
        if existing is not None:
            await require_session_scope(request, existing.id)
            await require_access(
                user_id,
                existing.id,
                LEVEL_OWNER,
                permission_store,
                conversation_store,
            )
            if not body.force:
                # Matches a prior import or a native run of the same session
                # (both record the external id), so "exists", not "imported".
                raise OmnigentError(
                    f"This {body.source} session already exists as {existing.id}",
                    code=ErrorCode.CONFLICT,
                )
            replace_id = existing.id

        project_explicit = "project_id" in body.model_fields_set
        if agent_scope_enabled(request):
            body.project_id = await asyncio.to_thread(
                request.app.state.agent_session_scope.project_for_create,
                request,
                existing.id if existing is not None else None,
                body.project_id,
                project_explicit,
            )
        session_id, _title = await _persist_import(
            source=body.source,
            external_session_id=body.external_session_id,
            items=items,
            workspace=body.workspace,
            user_id=user_id,
            native_title=body.title,
            project_id=body.project_id,
            project_explicit=project_explicit,
            host_id=body.host_id,
            archived=body.archived,
            replace_conversation_id=replace_id,
            request_headers=request.headers,
        )

        response.status_code = 201
        return ImportSessionResponse(
            session_id=session_id,
            status="imported",
            item_count=len(items),
        )

    def _resolve_import_target(
        request: Request, body: LocalImportRequest
    ) -> tuple[str | None, HostConnection]:
        """Validate a host-mediated import and return ``(user_id, host_conn)``.

        Shared by the buffered ``/imports/local`` and the streaming
        ``/imports/local/stream``. Raises the usual HTTP error ahead of any
        response body when host infra is missing, the caller doesn't own the
        host, or it isn't connected.
        """
        if host_registry is None or host_store is None:
            raise OmnigentError(
                "host-mediated import is not available on this server",
                code=ErrorCode.INTERNAL_ERROR,
            )
        user_id = require_user(request, auth_provider)
        # Owns-host check + live connection, mirroring the runner-launch path.
        host = resolve_host_owner(user_id=user_id, host_id=body.host_id, host_store=host_store)
        host_conn = host_registry.get(body.host_id)
        if host_conn is None:
            # A live host absent from THIS replica is a wrong-replica landing, not
            # an offline host: WRONG_REPLICA (400) so the client re-addresses
            # keyless, CONFLICT (409) only when the row is genuinely stale.
            raise host_absent_error(host)
        return user_id, host_conn

    async def _import_local_core(
        body: LocalImportRequest,
        user_id: str | None,
        host_conn: HostConnection,
        counts: dict[str, int],
        failures: list[ImportFailureRef],
        request_headers: Mapping[str, str],
        project_id: str | None = None,
    ) -> AsyncIterator[ImportedSessionRef]:
        """Import the host's requested sessions, one at a time.

        Yields one ref per newly imported session and tracks the running tally in
        ``counts`` (``imported`` / ``already_imported`` / ``failed``); each failed
        session appends an :class:`ImportFailureRef` (with a reason) to
        ``failures``, so ``len(failures) == counts["failed"]``. Persists each
        session as its frame arrives, so a large batch never buffers. Raises
        ``OmnigentError`` if the host read drops mid-stream, after the sessions
        read so far are already committed (retry is idempotent, and re-import of a
        success comes back as already-imported, never a duplicate).
        """
        assert host_registry is not None  # guaranteed by _resolve_import_target
        # Each session carries its own source (an "all" import mixes harnesses),
        # falling back to the request source for a single-harness import.
        valid_sources = set(get_args(ImportSource))
        counts["imported"] = 0
        counts["already_imported"] = 0
        counts["failed"] = 0

        def _fail(external_session_id: object, source: object, reason: str) -> None:
            counts["failed"] += 1
            failures.append(
                ImportFailureRef(
                    external_session_id=(
                        external_session_id if isinstance(external_session_id, str) else None
                    ),
                    source=source if isinstance(source, str) else None,
                    reason=reason,
                )
            )

        # Set by the stream to the sessions the host couldn't read (no frame
        # arrives for them): a count (every host) plus per-session reasons (newer
        # hosts). Folded into ``failed`` after the loop.
        stats: dict[str, Any] = {}
        async for session in _stream_local_sessions_from_host(
            host_registry=host_registry,
            host_conn=host_conn,
            source=body.source,
            limit=body.limit,
            session_id=body.session_id,
            stats=stats,
        ):
            external_session_id = session.get("external_session_id")
            raw_items = session.get("items")
            session_source = session.get("source")
            source = (
                session_source
                if session_source in valid_sources
                else (body.source if body.source in valid_sources else None)
            )
            if (
                not isinstance(external_session_id, str)
                or not isinstance(raw_items, list)
                or source is None
                # Mirror the /imports item cap so one oversized transcript can't
                # balloon a batch import's memory.
                or len(raw_items) > MAX_IMPORT_ITEMS
            ):
                _fail(
                    external_session_id,
                    session_source,
                    "This session's transcript was malformed or too large to import.",
                )
                continue
            # The guard above rejected None and anything outside valid_sources
            # (get_args(ImportSource), which excludes "all"), so this is a
            # concrete harness — narrow off the request's ImportSource | "all".
            source = cast(ImportSource, source)
            # Held through the save and any cleanup, so a retry of this session in
            # this server waits for both.
            async with _hold_import_source(source, external_session_id):
                existing = await asyncio.to_thread(
                    conversation_store.find_conversation_by_external_session_id,
                    external_session_id,
                )
                replace_id: str | None = None
                if existing is not None and await _is_incomplete_import(
                    existing, source, external_session_id, user_id, len(raw_items)
                ):
                    # Written by an older server (external id first) and never finished.
                    replace_id = existing.id
                elif existing is not None:
                    counts["already_imported"] += 1
                    continue
                try:
                    items = [ImportItemInput.model_validate(raw).to_item() for raw in raw_items]
                    workspace = session.get("workspace")
                    native_title = session.get("title")
                    session_id, title = await _persist_import(
                        source=source,
                        external_session_id=external_session_id,
                        items=items,
                        workspace=workspace if isinstance(workspace, str) else None,
                        user_id=user_id,
                        native_title=native_title if isinstance(native_title, str) else None,
                        project_id=project_id,
                        project_explicit=False,
                        host_id=body.host_id,
                        archived=session.get("archived") is True,
                        replace_conversation_id=replace_id,
                        request_headers=request_headers,
                    )
                except OmnigentError as exc:
                    # A create that lost the dedup race collides on the deterministic
                    # conversation id (CONFLICT). That's the same source session, so
                    # it's already-imported, never a failure and never a duplicate.
                    if exc.code == ErrorCode.CONFLICT:
                        counts["already_imported"] += 1
                        continue
                    _fail(external_session_id, source, exc.message)
                    continue
                except ValueError:
                    _fail(
                        external_session_id, source, "This session's data could not be imported."
                    )
                    continue
                except HTTPException:
                    # Host authorization can change during a batch. Retain the
                    # per-session failure handling instead of aborting the batch.
                    _fail(
                        external_session_id,
                        source,
                        "This session's host is no longer available to you.",
                    )
                    continue
            counts["imported"] += 1
            yield ImportedSessionRef(session_id=session_id, title=title)
        # Fold in sessions the host enumerated but couldn't read. Newer hosts send
        # a per-session reason; older hosts send only a count, so synthesize a
        # generic reason for each so ``failed`` still equals ``len(failures)``.
        host_failures = stats.get("host_failures") or []
        if host_failures:
            for entry in host_failures:
                _fail(
                    entry.get("external_session_id"),
                    entry.get("source"),
                    str(entry.get("reason") or "This session could not be read on the host."),
                )
        else:
            for _ in range(int(stats.get("host_failed", 0))):
                _fail(None, None, "This session could not be read on the host.")

    @router.post(
        "/imports/local",
        response_model=LocalImportResponse,
        dependencies=[Depends(require_json_content_type)],
    )
    async def import_local_sessions(
        body: LocalImportRequest,
        request: Request,
    ) -> LocalImportResponse | JSONResponse:
        """Import local transcripts from a chosen host.

        The transcripts live on the caller's machine, so the read happens on
        the connected host over its tunnel — the server can't see them. The
        host loads an exact id or enumerates recent sessions, then normalizes
        them; the server imports those not already imported.

        Buffered form: returns the whole batch's tally in one JSON body. For a
        live per-session list use ``POST /v1/imports/local/stream``. Not atomic:
        each session is persisted as its frame arrives, so if the host drops
        mid-stream this raises after the sessions read so far are already
        committed; a retry is idempotent (they come back as already-imported).
        """
        project_id = None
        if agent_scope_enabled(request):
            project_id = await asyncio.to_thread(
                request.app.state.agent_session_scope.project_for_create,
                request,
                None,
                None,
                False,
            )
        user_id, host_conn = _resolve_import_target(request, body)
        counts: dict[str, int] = {}
        sessions: list[ImportedSessionRef] = []
        failures: list[ImportFailureRef] = []
        try:
            async for ref in _import_local_core(
                body, user_id, host_conn, counts, failures, request.headers, project_id
            ):
                sessions.append(ref)
        except OmnigentError as exc:
            error_id, message = _record_local_import_failure(exc)
            return JSONResponse(
                status_code=exc.http_status,
                content={
                    "error": {
                        "code": exc.code,
                        "error_id": error_id,
                        "message": message,
                    }
                },
            )
        return LocalImportResponse(
            imported=counts.get("imported", 0),
            already_imported=counts.get("already_imported", 0),
            failed=counts.get("failed", 0),
            sessions=sessions,
            failures=failures,
        )

    @router.post(
        "/imports/local/stream",
        # Streams NDJSON, not a modeled JSON body — declare the media type so the
        # generated OpenAPI doesn't imply an application/json response.
        responses={200: {"content": {"application/x-ndjson": {}}}},
        dependencies=[Depends(require_json_content_type)],
    )
    async def import_local_sessions_stream(
        body: LocalImportRequest,
        request: Request,
    ) -> StreamingResponse:
        """Stream local transcripts from a chosen host.

        Same import as the buffered ``POST /v1/imports/local``, but responds with
        NDJSON: one ``{"event": "session", ...}`` line per newly imported session
        as its frame lands, so the caller lists sessions as they arrive rather
        than waiting out the whole batch. Each session that could not be imported
        emits one ``{"event": "failed", "external_session_id", "source",
        "reason"}`` line (after the successes), and a terminal
        ``{"event": "done", ...}`` carries the tally plus the full ``failures``
        list. A mid-stream host read failure emits ``{"event": "error", ...}``
        before ``done`` (the sessions read so far are already committed and a
        retry is idempotent). Request validation still fails ahead of the stream
        with the usual HTTP error.
        """
        project_id = None
        if agent_scope_enabled(request):
            project_id = await asyncio.to_thread(
                request.app.state.agent_session_scope.project_for_create,
                request,
                None,
                None,
                False,
            )
        user_id, host_conn = _resolve_import_target(request, body)

        async def _events() -> AsyncIterator[bytes]:
            counts: dict[str, int] = {}
            failures: list[ImportFailureRef] = []
            error: tuple[str, str] | None = None
            try:
                async for ref in _import_local_core(
                    body, user_id, host_conn, counts, failures, request.headers, project_id
                ):
                    yield _import_event_line(
                        {"event": "session", "session_id": ref.session_id, "title": ref.title}
                    )
            except OmnigentError as exc:
                # The read dropped/stalled mid-stream. The 200 + partial body is
                # already sent, so report the failure inline rather than raising.
                error = _record_local_import_failure(exc)
            # Per-session failures (with reasons) after the successes so the
            # caller can name each one, not just count them.
            for failure in failures:
                yield _import_event_line({"event": "failed", **failure.model_dump()})
            if error is not None:
                error_id, message = error
                yield _import_event_line(
                    {
                        "event": "error",
                        "error_id": error_id,
                        "message": message,
                    }
                )
            yield _import_event_line(
                {
                    "event": "done",
                    "imported": counts.get("imported", 0),
                    "already_imported": counts.get("already_imported", 0),
                    "failed": counts.get("failed", 0),
                    "failures": [failure.model_dump() for failure in failures],
                }
            )

        return StreamingResponse(_events(), media_type="application/x-ndjson")

    return router
