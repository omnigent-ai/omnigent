"""The ``/v1/spaces`` routes: spaces, their revisions, records, comments and actions.

Every route answers 404 before reading its body unless the server enables the
``spaces`` release feature and has a space store. Each request builds a
:class:`~omnigent.spaces.service.SpaceService` for the caller, who in
single-user mode is the local user. Agents reach these routes through the
runner's ``sys_space_*`` tools as the session's owner; an agent's call, read or
write, from a session shared with edit or comment access is refused, as for memory. Current,
uncapped Factory roles may maintain their project's linked Home regardless of project shares.

Errors use the space error shape the web app and the sandboxed frame read:
``{"error": {"code", "message", "request_id", "details"?}}`` with codes such as
``NOT_FOUND``, ``CONFLICT``, ``CONSTRAINT_VIOLATION`` and ``PERMISSION_DENIED``.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import itertools
import json
import logging
import math
import os
import random
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

import anyio
from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse, Response
from starlette.websockets import WebSocketState

from omnigent._wrapper_labels import ACP_SUBAGENT_ID_LABEL_KEY, WRAPPER_LABEL_KEY
from omnigent.db.db_models import current_workspace_id
from omnigent.debug_logging import add_audit_attrs, mark_request_audit_suppressed
from omnigent.entities import Conversation
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.home_router import HOME_ROUTER_LABEL_KEYS
from omnigent.inner._subprocess_lifecycle import to_thread_joined
from omnigent.planes.home_spaces import HomeSpaceReads
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.runtime.space_data_stream import (
    CLOSE_MOVED,
    CLOSE_REVISION_REPLACED,
    CLOSE_TOO_MANY,
    WAKE_CHUNK,
    Cursor,
    HubBusy,
    SpaceLog,
    SpaceUpdateHub,
    Subscriber,
)
from omnigent.server.auth import LEVEL_READ, RESERVED_USER_LOCAL, AuthProvider, auth_mode
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.permissions import check_session_access
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.routes._content_type import require_json_content_type
from omnigent.server.routes._origin import require_trusted_origin
from omnigent.server.routes.scheduled_task_permissions import (
    display_names_or_ids,
    request_from_agent,
)
from omnigent.server.routes.space_permissions import register_space_permissions_routes
from omnigent.server.session_orchestration import (
    require_owned_session,
    require_private_bound_source,
)
from omnigent.spaces.access import (
    SpaceAccess,
    account_registrations,
    account_space_registration,
    one_registration_read,
)
from omnigent.spaces.actions import ACTION_STATES
from omnigent.spaces.constraints import ConstraintViolation
from omnigent.spaces.documents import StoreLimits, WriteOutcome
from omnigent.spaces.frame_errors import ReportRateLimiter, frame_error_fields
from omnigent.spaces.ownership import SingleProcessOwnership, SpaceOwnership
from omnigent.spaces.progress import SessionStateReader
from omnigent.spaces.service import (
    DATA_WRITE_METHODS,
    FrontendRevisionChanged,
    SpaceError,
    SpaceService,
    SpaceViewer,
    canonical_bytes,
)
from omnigent.spaces.telemetry import (
    BUILTIN_SPACE_TEMPLATES,
    VIEWER_CREATE_SOURCES,
    note,
    record_space_created,
)
from omnigent.stores import ConversationStore
from omnigent.stores.conversation_store import (
    PROJECT_IDENTITY_LABEL_KEY,
    PROJECT_IDENTITY_PENDING_LABEL_KEY,
    SIDE_CHAT_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
)
from omnigent.stores.permission_store import PermissionStore
from omnigent.stores.space_store import (
    Busy,
    CapacityExceeded,
    Conflict,
    CorruptData,
    InvalidInput,
    NotFound,
    Space,
    SpaceStore,
    StoreError,
    is_space_id,
    request_cleanup_state,
)
from omnigent.stores.space_store.cache import SpaceCache
from omnigent.stores.space_store.deadline import (
    WRITE_DEADLINE_MARGIN_SECONDS,
    WriteDeadlineExceeded,
    write_fence,
)
from omnigent.stores.space_store.deadline import (
    now as write_clock_now,
)
from omnigent.telemetry import emit as _tel_emit
from omnigent.telemetry.anon import current_anon_user_id as _tel_current_anon_user_id
from omnigent.telemetry.events import (
    SpaceActionRequestedEvent as _TelSpaceActionRequestedEvent,
)
from omnigent.telemetry.events import (
    SpaceCreatedEvent as _TelSpaceCreatedEvent,
)
from omnigent.telemetry.events import (
    SpaceRevisionPublishedEvent as _TelSpaceRevisionPublishedEvent,
)
from omnigent.telemetry.installation_id import get_installation_id as _get_installation_id
from omnigent.util.session_lifecycle import CLOSED_LABEL_KEY
from omnigent.util.uuid import InvalidUuidError, uuid_to_bytes

_log = logging.getLogger(__name__)

MAX_HTTP_BODY_BYTES = 2 * 1024 * 1024
MAX_RPC_BYTES = 64 * 1024
# In-frame error reports one viewer may send per minute, across all their spaces, and how many
# viewers the limit tracks at once. A viewer beyond those is refused while the table is full.
MAX_FRAME_ERROR_REPORTS_PER_MINUTE = 120
MAX_FRAME_ERROR_TRACKED_VIEWERS = 4096
# ``GET /spaces/{id}/revisions/published``: revision IDs are hex, so this never names one.
PUBLISHED_REVISION = "published"
_NO_STORE = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}


def _json_body(properties: dict[str, Any], required: Sequence[str]) -> dict[str, Any]:
    """OpenAPI for a route that reads its JSON body itself."""
    return {
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "properties": properties,
                        "required": list(required),
                    }
                }
            },
        }
    }


_ACTION_ENTRY_RESPONSE = {"description": "The ledger entry: `id`, `value`, `version` and times."}
_STRING = {"type": "string"}
# The space codes for the server's general error codes, so every /v1/spaces route,
# sharing included, answers in one vocabulary.
_OMNIGENT_CODES = {
    ErrorCode.FORBIDDEN: "PERMISSION_DENIED",
    ErrorCode.INVALID_INPUT: "INVALID_ARGUMENT",
    ErrorCode.UNAUTHORIZED: "UNAUTHENTICATED",
    ErrorCode.NOT_FOUND: "NOT_FOUND",
    ErrorCode.CONFLICT: "CONFLICT",
    ErrorCode.ALREADY_EXISTS: "CONFLICT",
}
_SPACE_ERRORS = (
    SpaceError,
    Busy,
    NotFound,
    Conflict,
    InvalidInput,
    CapacityExceeded,
    CorruptData,
    RequestValidationError,
)


def spaces_enabled(state: Any) -> bool:
    """Whether the server's ``spaces`` release feature is on."""
    return getattr(state, "feature_flags", FeatureFlags()).enabled(Feature.SPACES)


def space_owner_cache_enabled(state: Any) -> bool:
    """Whether the owner cache and routing keys are on. Read per request, so it turns off live."""
    return getattr(state, "feature_flags", FeatureFlags()).enabled(Feature.SPACE_OWNER_CACHE)


def _validation_message(error: RequestValidationError) -> tuple[str, dict]:
    """A readable message for a request body that fails its schema, and the details."""
    problems = []
    for item in error.errors():
        where = ".".join(str(part) for part in item.get("loc", ()) if part != "body")
        problems.append({"field": where or None, "message": str(item.get("msg", "Invalid"))})
    if not problems:
        return "The request body is invalid", {}
    first = problems[0]
    message = f"{first['field']}: {first['message']}" if first["field"] else first["message"]
    return f"Invalid request: {message}", {"errors": problems}


def space_failure(error: Exception, request_id: str | None = None) -> JSONResponse:
    """The space error response for *error*."""
    details = getattr(error, "details", None)
    details = dict(details) if isinstance(details, dict) else None
    headers = dict(_NO_STORE)
    if isinstance(error, SpaceError):
        code, message, status = error.code, str(error), error.status
    elif isinstance(error, OmnigentError):
        code = _OMNIGENT_CODES.get(str(error.code), str(error.code).upper())
        message, status = error.message, error.http_status
    elif isinstance(error, ConstraintViolation):
        code, message, status = "CONSTRAINT_VIOLATION", str(error), 409
    elif isinstance(error, NotFound):
        code, message, status = "NOT_FOUND", str(error), 404
    elif isinstance(error, Busy) or (isinstance(error, Conflict) and error.reason == "busy"):
        # A coordination step timed out; retry the same operation ID to recover any
        # committed result.
        code, message, status = "UNAVAILABLE", str(error), 503
        details = {**(details or {}), "reason": "busy", "retryable": True}
        headers["Retry-After"] = "1"
    elif isinstance(error, Conflict):
        code, message, status = "CONFLICT", str(error), 409
        details = details or {"reason": error.reason, "current_version": error.current_version}
    elif isinstance(error, RequestValidationError):
        message, validation = _validation_message(error)
        code, status = "INVALID_ARGUMENT", 400
        details = {**(details or {}), **validation} or None
    elif isinstance(error, InvalidInput):
        code, message, status = "INVALID_ARGUMENT", str(error), 400
    elif isinstance(error, CapacityExceeded):
        code, message, status = "RESOURCE_EXHAUSTED", str(error), 413
    elif isinstance(error, CorruptData):
        code, message, status = (
            "DATA_LOSS",
            "Space storage is inconsistent; ask the space's manager to check it",
            409,
        )
    else:
        code, message, status = "INVALID_ARGUMENT", "The request is invalid", 400
    reason = details.get("reason") if details else None
    note(space_error_code=code, space_error_reason=reason if isinstance(reason, str) else None)
    payload: dict[str, Any] = {"code": code, "message": message, "request_id": request_id}
    if details:
        payload["details"] = details
    return JSONResponse({"error": payload}, status_code=status, headers=headers)


async def _body(request: Request, limit: int = MAX_HTTP_BODY_BYTES) -> dict:
    """The request's JSON object, read up to *limit* bytes."""
    require_json_content_type(request)
    require_trusted_origin(request)
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            raise CapacityExceeded("Request exceeds its size limit")
        body.extend(chunk)
    try:
        value = json.loads(body)
        canonical_bytes(value)
    except (ValueError, RecursionError) as exc:
        raise InvalidInput("Expected valid JSON") from exc
    if not isinstance(value, dict):
        raise InvalidInput("Expected a JSON object")
    return value


@dataclass
class _CacheRollout:
    """Process-wide rollout state, owned by the event loop."""

    # When this process first saw the feature on (None while it is off).
    flag_on_since: float | None = None
    # When the drain that follows turning the cache off ends (None when not draining).
    drain_until: float | None = None
    # Set when a drain has ended but epoch zero is not yet observed; no new drain starts meanwhile.
    drain_completing: bool = False
    # The last attestation seen from the provider (see ``SpaceOwnership.writers_fenced``); None
    # before the first.
    attested_seen: bool | None = None
    # Set when the next request must drop everything cached first: attestation came back, or a
    # reset failed.
    reset_owed: bool = False
    # Whole-cache resets started and not yet reported back by their worker. Nothing is served
    # from the cache meanwhile, however short the warm-up. Only the event loop touches this.
    resets_pending: int = 0

    def observe_attestation(self, attested: bool, clock: Callable[[], float]) -> None:
        if attested != self.attested_seen:
            withdrawn_before = self.attested_seen is False
            self.attested_seen = attested
            if attested:
                # Attestation that was missing or withdrawn restarts the warm-up, as the flag does.
                self.flag_on_since = clock()
                if withdrawn_before:
                    self.reset_owed = True


@dataclass(frozen=True)
class _OwnerDecision:
    """How a space request meets the owner cache.

    :param cache: The cache the request may read and write through; ``None`` reads the store.
    :param drop: Drops the space's cached state, to run off the loop before the request; ``None``
        when there is none to drop.
    :param routing_key: The key to name in a ``wrong_replica`` refusal, or ``None`` to serve.
    """

    cache: SpaceCache | None = None
    drop: Callable[[str], None] | None = None
    routing_key: str | None = None
    # The cache an uncached request may have raced with; checked again once the request is done.
    watched: SpaceCache | None = None
    # Ownership is unknown: reads go uncached, and writes are refused until it is known again.
    unknown: bool = False
    # For an uncached request: counts it until the release it returns is awaited.
    track: Callable[[str], Callable[..., Awaitable[None]]] | None = None
    # The space was just acquired and is inside its grace period: served uncached.
    warming: bool = False
    # The feature was just turned on here: served uncached now, without waiting for the warm-up.
    flag_warming: bool = False
    # Uncached requests that may write are in flight: served uncached until they end.
    writes_pending: bool = False
    # The grace period is over: the space's cache is reset and caught up before this request.
    catch_up: Callable[[str], Awaitable[bool]] | None = None
    # A whole-cache reset started with this decision, awaited before the request.
    reset: Awaitable[None] | None = None
    # With catch_up: the tracker a request uses if the catch-up finds ownership has moved.
    fallback_track: Callable[[str], Callable[..., Awaitable[None]]] | None = None
    # With catch_up: re-admits a request under the acquisition now held, as (generation, stamp);
    # the generation is None once the space is lost.
    fallback_generation: Callable[[str], tuple[int | None, int]] | None = None


# How long a socket waits after a change before it sends the frame, so a burst is one frame.
SPACE_UPDATES_COALESCE_SECONDS = 0.25
# Keepalive interval, and the socket's only recurring timer. A heartbeat does no store I/O; it
# also re-reads the feature flag, which has no change notification, and wakes a readiness wait.
SPACE_UPDATES_HEARTBEAT_SECONDS = 30.0
# How long a socket may stay open before it is closed with 4409 and re-authenticated as a new
# subscriber, so an access change this process never sees is bounded in time. Each socket's
# lifetime is spread by up to the jitter below, so sockets do not all reconnect at once.
SPACE_UPDATES_MAX_LIFETIME_SECONDS = 600.0
SPACE_UPDATES_LIFETIME_JITTER_SECONDS = 60.0
SPACE_MAX_LIFETIME_ENV = "OMNIGENT_SPACES_SOCKET_LIFETIME_SECONDS"

# Bounds on what a client may ask for in one subscribe.
SPACE_UPDATES_MAX_MESSAGE_BYTES = 4096
SPACE_UPDATES_MAX_COLLECTIONS = 64
# The store's list maximum: a subscribe asking one collection for more is refused (1008).
SPACE_UPDATES_MAX_LIMIT = StoreLimits().max_list_limit
SPACE_UPDATES_MAX_SNAPSHOT_ITEMS = 2000
# Changed ids one collection may carry in a frame before the frame asks for a re-read.
SPACE_UPDATES_MAX_IDS_PER_COLLECTION = 256
# List pages one collection's snapshot walk may follow. A page can stop short (a byte or
# scan budget, deleted entries), and a collection's order keeps deleted records' entries,
# so the pages bound the walk however much history the collection has accumulated.
SPACE_UPDATES_MAX_SNAPSHOT_LIST_PAGES = 8
# Events a socket holds while its snapshot is computed; past this it closes and re-reads.
SPACE_UPDATES_MAX_HELD_EVENTS = 1024


class _Close(Exception):
    """Ends a space update socket with a close code and an optional close reason."""

    def __init__(self, code: int, reason: str | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.reason = reason


def _client_message(raw: str) -> dict[str, Any] | None:
    """A client frame as an object, or ``None`` for one that is not (it is ignored).

    :raises _Close: 1009 for a frame over :data:`SPACE_UPDATES_MAX_MESSAGE_BYTES`; 1008 for one
        nested deeper than the parser goes.
    """
    # Characters bound bytes from below, so the encode runs only on a short message.
    if len(raw) > SPACE_UPDATES_MAX_MESSAGE_BYTES or (
        len(raw.encode()) > SPACE_UPDATES_MAX_MESSAGE_BYTES
    ):
        raise _Close(1009)
    try:
        message = json.loads(raw)
    except ValueError:
        return None
    except RecursionError:
        # A guard only: no frame within the byte bound is that deep for a supported Python.
        raise _Close(1008) from None
    return message if isinstance(message, dict) else None


async def _receive_text(websocket: WebSocket) -> str:
    """The next client frame's text. The protocol has no binary frames: one is closed, 1003."""
    message = await websocket.receive()
    if message["type"] == "websocket.disconnect":
        raise WebSocketDisconnect(message.get("code", 1000), message.get("reason"))
    text = message.get("text")
    if text is None:
        raise _Close(1003)
    return text


def _parse_subscribe(message: dict[str, Any]) -> tuple[str, list[tuple[str, int]]]:
    """The revision and ``(collection, limit)`` pairs a subscribe asks for.

    :raises _Close: 1008 for a malformed subscribe, 1009 for one asking for too many items.
    """
    revision_id = message.get("revision_id")
    collections = message.get("collections")
    if not isinstance(revision_id, str) or not 1 <= len(revision_id) <= 128:
        raise _Close(1008)
    # An empty set is valid: a page subscribes when it opens, before it watches anything.
    if not isinstance(collections, list) or len(collections) > SPACE_UPDATES_MAX_COLLECTIONS:
        raise _Close(1008)
    parsed: list[tuple[str, int]] = []
    for item in collections:
        name = item.get("name") if isinstance(item, dict) else None
        limit = item.get("limit") if isinstance(item, dict) else None
        if not isinstance(name, str) or not 1 <= len(name) <= 128:
            raise _Close(1008)
        if type(limit) is not int or not 1 <= limit <= SPACE_UPDATES_MAX_LIMIT:
            raise _Close(1008)
        parsed.append((name, limit))
    if sum(limit for _, limit in parsed) > SPACE_UPDATES_MAX_SNAPSHOT_ITEMS:
        raise _Close(1009)
    return revision_id, parsed


_FRAME_ENCODER = json.JSONEncoder()


def _encode_frame(frame: dict[str, Any]) -> str:
    """*frame* as JSON text, through the encoder's pure-Python path, so other threads, the event
    loop's among them, run between its chunks; the C encoder would hold the interpreter for the
    whole frame, and a snapshot can be hundreds of kilobytes. Run off the event loop."""
    return "".join(_FRAME_ENCODER.iterencode(frame))


# Every heartbeat is the same frame: encoded once, so a heartbeat takes no worker.
_REVOKED_FRAME = _FRAME_ENCODER.encode({"type": "revoked"})
_HEARTBEAT_FRAME = _FRAME_ENCODER.encode({"type": "heartbeat"})


def _coalesce(
    batch: Sequence[dict[str, Any]], names: frozenset[str], incarnation: str
) -> tuple[list[dict[str, Any]], set[str]]:
    """The ``changed`` frames for a batch of changes to the subscribed collections: one per scope,
    with the last version of each record and no sequence number (the log's counter also counts
    other viewers' own writes). Answers the collections with too many changed ids for one frame,
    which the caller reconciles another way."""
    by_scope: dict[str, dict[str, dict[str, dict[str, Any]]]] = {}
    for event in batch:
        if event["collection"] not in names:
            continue
        scope = event["scope"]
        records = by_scope.setdefault(scope, {}).setdefault(event["collection"], {})
        records[event["id"]] = {
            "id": event["id"],
            "version": event["version"],
            "deleted": event["deleted"],
        }
    frames: list[dict[str, Any]] = []
    overflowed: set[str] = set()
    for scope, scope_collections in by_scope.items():
        changed = {}
        for name, records in scope_collections.items():
            if len(records) > SPACE_UPDATES_MAX_IDS_PER_COLLECTION:
                overflowed.add(name)
            else:
                changed[name] = list(records.values())
        frames.append(
            {
                "type": "changed",
                "scope": scope,
                "incarnation": incarnation,
                "changed": changed,
                "resync": bool(overflowed),
            }
        )
    return frames, overflowed


def _frames_for(
    batch: list[dict[str, Any]], names: frozenset[str], incarnation: str
) -> tuple[list[dict[str, Any]], set[str]]:
    """The change frames for a batch of captured log entries, and its overflowing collections.

    Sorted and coalesced off the event loop."""
    batch.sort(key=lambda event: event["seq"])
    return _coalesce(batch, names, incarnation)


def _collection_records(
    service: SpaceService,
    app_id: str,
    revision_id: str,
    name: str,
    limit: int,
    feature_on: Callable[[], bool],
) -> list[dict[str, Any]]:
    """The collection's first *limit* records as ``{id, version}``, following short pages.

    A page can stop before its limit (a byte or scan budget, deleted entries), so each page
    asks for the remaining limit and the walk follows the page's cursor. The walk is bounded
    by a page budget; past it the collection has more history than one snapshot may read.

    :raises CapacityExceeded: Past the page budget.
    :raises InvalidInput: The collection or its limit is not valid.
    :raises _Close: 4404, when the feature turns off mid-walk.
    """
    records: list[dict[str, Any]] = []
    page_cursor: str | None = None
    pages = 0
    while len(records) < limit:
        if not feature_on():
            raise _Close(4404)
        pages += 1
        if pages > SPACE_UPDATES_MAX_SNAPSHOT_LIST_PAGES:
            raise CapacityExceeded(
                f"This space's {name} collection has too much history to list in one go"
            )
        page = service.rpc(
            app_id,
            revision_id,
            "data.v1.list",
            {"collection": name, "limit": limit - len(records), "cursor": page_cursor},
        )
        room = limit - len(records)
        records.extend(
            {"id": item["id"], "version": item["version"]} for item in page["items"][:room]
        )
        page_cursor = page.get("next_cursor")
        if page_cursor is None:
            break
    return records


def _single_flight(
    inflight: dict[tuple[Any, ...], asyncio.Task[Any]],
    key: tuple[Any, ...],
    load: Callable[[], Any],
) -> asyncio.Task[Any]:
    """The shared load for *key*: callers that arrive while it runs await the same task."""
    task = inflight.get(key)
    if task is None:
        task = asyncio.ensure_future(load())
        inflight[key] = task
        task.add_done_callback(lambda _done, _key=key: inflight.pop(_key, None))
    return task


def _no_owner_gate(request: Request, space_id: str | None) -> _OwnerDecision:  # noqa: ARG001
    return _OwnerDecision()


async def _wait_for(*events: asyncio.Event | asyncio.Future[None]) -> None:
    """Returns when any of *events* is set or any future in *events* is done."""
    waiters = [
        event if isinstance(event, asyncio.Future) else asyncio.ensure_future(event.wait())
        for event in events
    ]
    try:
        await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for waiter in waiters:
            waiter.cancel()


def _entries_after(log: SpaceLog, seq: int) -> list[dict[str, Any]]:
    """The entries of *log* above *seq*, read from its tail."""
    found: list[dict[str, Any]] = []
    for event in reversed(log.entries):
        if event["seq"] <= seq:
            break
        found.append(event)
    return found


async def _settle_then_drop(
    work: asyncio.Future[Any] | None, watched: SpaceCache | None, space_id: str | None
) -> None:
    if work is not None:
        await asyncio.wait({work})
        if not work.cancelled():
            # The request awaiting the work was cancelled: its outcome is retrieved here.
            work.exception()
    if watched is not None and space_id is not None and watched.holds_or_filling(space_id):
        await asyncio.to_thread(watched.drop_space, space_id)


def _ownership_unknown() -> SpaceError:
    return SpaceError(
        "UNAVAILABLE",
        "Ownership of this space is not known right now; retry shortly",
        503,
        details={"reason": "ownership_unknown", "retryable": True},
    )


class _SpaceRoute(APIRoute):
    """Gates a route on the feature and answers space errors in the space shape.

    The owner gate of a space route also runs here, so every route that names a space is
    checked in one place. A router sets its own gate on a subclass (see
    :func:`_space_route_class`).
    """

    _owner_gate: Callable[[Request, str | None], _OwnerDecision] = staticmethod(_no_owner_gate)

    def get_route_handler(self) -> Callable[[Request], Any]:
        original = super().get_route_handler()

        async def guarded(request: Request) -> Response:
            if not spaces_enabled(request.app.state):
                return space_failure(SpaceError("NOT_FOUND", "Not found", 404))
            space_id = request.path_params.get("app_id") or request.path_params.get("space_id")
            note(space_caller=_caller(request), space_id=space_id)
            # One bounded cleanup step per request: the box is visible to the
            # handler's threadpool calls (contexts are copied, the box is not).
            token = request_cleanup_state.set({"drained": False})
            try:
                decision = self._owner_gate(request, space_id)
                cache_for_request = decision.cache
                if decision.reset is not None:
                    # Already running, and counted on the loop until its worker reports: a
                    # refusal or a cancelled request neither skips it nor leaves it counted.
                    await decision.reset
                if decision.catch_up is not None and space_id is not None:
                    # The loop retires the reservation when the worker reports, even if cancelled.
                    if not await decision.catch_up(space_id):
                        # Ownership changed during the catch-up. This request reads the store, and
                        # its writes are tracked and watched as an uncached request's are.
                        cache_for_request = None
                        # Admitted again under the acquisition now held, in this same step.
                        readmit = decision.fallback_generation
                        (
                            request.state.admitted_generation,
                            request.state.admitted_stamp,
                        ) = readmit(space_id) if readmit else (None, 0)
                        decision = replace(
                            decision,
                            watched=decision.cache,
                            track=decision.fallback_track,
                            catch_up=None,
                        )
                        _reserve(request, decision.track, space_id)
                if decision.drop is not None and space_id is not None:
                    # Off the loop: the drop waits for the cache lock, which workers hold. Run
                    # before any refusal, so a drop the decision carries is never skipped.
                    await to_thread_joined(decision.drop, space_id)
                # An RPC's method is in its body: its handler refuses the writes among them.
                if decision.unknown and _may_commit(request):
                    raise _ownership_unknown()
                if decision.routing_key is not None:
                    raise SpaceError(
                        "wrong_replica",
                        "This space is served by another replica; retry with its routing key",
                        400,
                        details={"routing_key": decision.routing_key},
                    )
                request.state.space_owner_cache = cache_for_request
                request.state.space_owner_unknown = decision.unknown
                try:
                    response = await original(request)
                finally:
                    # One shielded task: it waits for the worker, drops what the request may have
                    # left, and releases its count. Repeated cancellation cannot skip any of these.
                    release = getattr(request.state, "space_release", None)
                    request.state.space_release = None  # handed to the finish below
                    work = getattr(request.state, "space_work", None)
                    admission = getattr(request.state, "space_admission", None)
                    request.state.space_admission = None  # handed to the finish below
                    watched = decision.watched
                    settle = (work is not None and not work.done()) or (
                        watched is not None
                        and space_id is not None
                        and watched.holds_or_filling(space_id)
                    )
                    if settle or release is not None or admission is not None:
                        finish = asyncio.ensure_future(
                            _finish_request(work, watched, space_id, settle, release, admission)
                        )
                        await asyncio.shield(finish)
            except _SPACE_ERRORS as exc:
                return space_failure(exc, getattr(request.state, "space_request_id", None))
            except OmnigentError as exc:
                if exc.http_status >= 500:
                    raise  # The server's own handler logs those.
                return space_failure(exc, getattr(request.state, "space_request_id", None))
            except HTTPException as exc:
                detail = exc.detail if isinstance(exc.detail, str) and exc.detail else None
                return space_failure(
                    SpaceError(
                        "PERMISSION_DENIED" if exc.status_code == 403 else "INVALID_ARGUMENT",
                        detail or "Invalid request content or origin",
                        exc.status_code,
                    ),
                )
            finally:
                # Refused or cancelled before the handler ran: no worker was started, and what
                # the admission reserved is released here.
                release = getattr(request.state, "space_release", None)
                admission = getattr(request.state, "space_admission", None)
                request.state.space_release = None
                request.state.space_admission = None
                try:
                    if release is not None:
                        await asyncio.shield(asyncio.ensure_future(release()))
                finally:
                    try:
                        if admission is not None:
                            admission()
                    finally:
                        request_cleanup_state.reset(token)
            response.headers.update(_NO_STORE)
            return response

        return guarded


def _route_path(request: Request) -> str:
    """The matched route's path template, so a path parameter, such as a principal named
    ``group/rpc``, never reads as the route itself; empty when no route matched."""
    return getattr(request.scope.get("route"), "path", "")


def _may_commit(request: Request) -> bool:
    """Whether a routed request may write space storage before its handler classifies it."""
    if request.method in {"GET", "HEAD"}:
        return False
    return not _route_path(request).endswith(("/rpc", "/frame-errors"))


def _may_write(request: Request) -> bool:
    """Whether a routed request may write space storage, so it must hold the cache's barrier
    from its admission: an RPC may, until its method shows it does not."""
    if request.method in {"GET", "HEAD"}:
        return False
    return not _route_path(request).endswith("/frame-errors")


def _reserve(request: Request, track: Callable[[str], Any] | None, space_id: str | None) -> None:
    """Count an uncached request that may write, in the step that admits it: no request
    admitted after it, even while it awaits, is served or filled from the cache."""
    if track is None or space_id is None or not _may_write(request):
        return
    if getattr(request.state, "space_release", None) is None:
        request.state.space_release = track(space_id)


async def _finish_request(
    work: asyncio.Future[Any] | None,
    watched: SpaceCache | None,
    space_id: str | None,
    settle: bool,
    release: Callable[[], Awaitable[None]] | None,
    admission: Callable[[], None] | None = None,
) -> None:
    """Settle what an uncached or watched request left, then release its counts: the admission
    last, once no worker of the request can still reach its fence."""
    try:
        if settle:
            await _settle_then_drop(work, watched, space_id)
    finally:
        try:
            if release is not None:
                await release()
        finally:
            if admission is not None:
                admission()


def _space_route_class(owner_gate: Callable[[Request, str | None], _OwnerDecision]) -> type:
    """A route class whose space routes pass through *owner_gate*."""

    class _Routed(_SpaceRoute):
        _owner_gate = staticmethod(owner_gate)

    return _Routed


# The labels a Home-space router check reads: whether the session is still its identity's,
# pending or closed. Fixed, so the read never scans every label the session has.
HOME_SESSION_LABEL_KEYS = (
    PROJECT_IDENTITY_LABEL_KEY,
    PROJECT_IDENTITY_PENDING_LABEL_KEY,
    CLOSED_LABEL_KEY,
)
# More grants count as shared, bounding each Space session's privacy check to one page.
HOME_SESSION_GRANT_LIMIT = 1000


def _require_space_source(
    request: Request,
    user_id: str | None,
    conversations: ConversationStore,
    permissions: PermissionStore | None,
    space_store: SpaceStore,
    *,
    creating_home: bool = False,
    building_home: bool = False,
    maintaining_home: bool = False,
) -> dict[str, str] | None:
    """Allow current roles only their linked Home, or the Lead's new Home build."""
    if (
        ORCHESTRATION_SOURCE_HEADER not in request.headers
        or user_id is None
        or user_id == RESERVED_USER_LOCAL
        or permissions is None
    ):
        return None
    conversations_read = {}
    grants_read = {}
    editors_read = {}
    factory = getattr(request.app.state, "factory", None)
    input_projects = {}
    input_checks = {}

    def shares_input(owner: str, session: Conversation) -> bool:
        from omnigent.server.permissions import project_shares_input

        if factory is None:
            return project_shares_input(owner, session)
        if session.id not in input_projects:
            project = factory.session_input_project(owner, session)
            input_projects[session.id] = project
            input_checks[session.id] = project is not None and (
                project.user_id != owner or factory.project_has_other_editors(project)
            )
        return input_checks[session.id]

    try:
        source = require_private_bound_source(
            request,
            user_id,
            conversations,
            permissions,
            owner_private=True,
            conversation_cache=conversations_read,
            grant_cache=grants_read,
            grant_page_limit=HOME_SESSION_GRANT_LIMIT,
            editor_cache=editors_read,
            project_input_check=shares_input,
        )
        request.state.space_source_conversation = source
        return None
    except OmnigentError as exc:
        if exc.code != ErrorCode.FORBIDDEN:
            raise
        refusal = exc
    # Ordinary private sessions need no Factory role reads. Only a refused source can
    # qualify for the narrow shared-project exception below.
    source = require_private_bound_source(
        request,
        user_id,
        conversations,
        permissions,
        conversation_cache=conversations_read,
        grant_cache=grants_read,
    )
    if any(editors_read.values()):
        raise refusal
    checked_project_id = None
    build = None
    if (
        factory is not None
        and factory.may_be_enabled()
        and source.project_id is not None
        and source.labels.get(PROJECT_IDENTITY_LABEL_KEY)
        and source.parent_conversation_id is None
        and not source.side_chat_parent_id
        and source.labels.get(SIDE_CHAT_LABEL_KEY) != "1"
        and not source.labels.get(SIDE_CHAT_SOURCE_LABEL_KEY)
    ):
        from omnigent.factory.access import agent_caller
        from omnigent.planes.home_spaces import home_space_build_matches, home_space_configuration
        from omnigent.server.factory_turn_cap import effective_level_cap, enabled
        from omnigent.spaces.service import space_is_published

        project = input_projects.get(source.id)
        if project is not None and project.user_id == user_id:
            app_id = request.path_params.get("app_id")
            home_id, lead = home_space_configuration(
                project, source.labels.get(PROJECT_IDENTITY_LABEL_KEY)
            )
            allowed = (
                (maintaining_home or building_home) and app_id is not None and app_id == home_id
            )
            provenance = {"project_id": project.id, "source_session_id": source.id}
            if creating_home and lead:
                allowed = True
                build = provenance
            elif building_home and lead and not allowed:
                # Only this Lead's server-marked, unpublished candidate can be built before
                # linking. Publication closes that exception; linking then opens Home access.
                if app_id is not None:
                    space = space_store.get(app_id)
                    if space is not None and space.owner_id == user_id:
                        allowed = home_space_build_matches(
                            space_store, app_id, project.id, source.id
                        ) and not space_is_published(space_store, space)
            if request.path_params.get("session_id") not in (None, source.id):
                allowed = False
            if not allowed:
                raise refusal
            cap = effective_level_cap(source.labels, forwarded=enabled(request.app, user_id))
            caller = agent_caller(
                factory,
                project,
                source.id,
                user_id,
                cap,
                require_current_role=True,
                conversation=source,
                credential_owner=user_id,
            )
            if caller.is_owner:
                checked_project_id = project.id
    # Only this source's project-share check is exempted. Direct session editors and
    # every parent or side-chat source still pass the original privacy checks.
    require_owned_session(
        source.id,
        user_id,
        conversations,
        permissions,
        private=True,
        owner_private=True,
        conversation_cache=conversations_read,
        grant_cache=grants_read,
        checked_project_id=checked_project_id,
        grant_page_limit=HOME_SESSION_GRANT_LIMIT,
        editor_cache=editors_read,
        project_input_check=shares_input,
    )
    request.state.home_space_restricted = checked_project_id is not None
    request.state.space_source_conversation = source
    return build


def viewer_can_read_session(
    user_id: str,
    session_id: str,
    permission_store: PermissionStore | None,
    conversation_store: ConversationStore,
    *,
    conversation_cache: dict[str, Conversation | None] | None = None,
    label_keys: tuple[str, ...] | None = None,
) -> bool:
    """Whether the viewer may show a space beside a session, or make it the space session.

    The permission store decides: a deployment's session IDs need not be UUIDs, and an ID its
    stores can't parse is one the viewer can't read. Without one (single-user mode) any
    well-formed ID is taken.
    """
    if permission_store is None:
        try:
            uuid_to_bytes(session_id)
        except InvalidUuidError:
            return False
        return True
    try:
        return check_session_access(
            user_id,
            session_id,
            LEVEL_READ,
            permission_store,
            conversation_store,
            ancestry=conversation_cache,
            label_keys=label_keys,
        )
    except (OmnigentError, ValueError):
        return False


def _caller(request: Request) -> str:
    """``agent`` for a call from an agent's runner, else ``viewer``."""
    return "agent" if ORCHESTRATION_SOURCE_HEADER in request.headers else "viewer"


def _is_factory_lead_session(source: Conversation | None) -> bool:
    """Whether *source* is a project's top-level Factory Lead session."""
    from omnigent.planes.home_spaces import is_factory_lead_session

    return is_factory_lead_session(source)


def _resolve_create_source(request: Request, body: Mapping[str, Any]) -> tuple[str, str | None]:
    """Derive bounded creation source and built-in template ID for ``POST /spaces``.

    Agent calls ignore client-supplied source fields and derive ``factory_lead`` vs
    ``session_agent`` from the server-resolved source session. Viewer calls only accept
    explicit viewer UI sources; unrecognized or spoofed values map to ``viewer_api``.
    """
    if _caller(request) == "agent":
        if getattr(
            request.state, "home_space_build", None
        ) is not None or _is_factory_lead_session(
            getattr(request.state, "space_source_conversation", None)
        ):
            return ("factory_lead", None)
        return ("session_agent", None)
    raw_source = body.get("source")
    if isinstance(raw_source, str) and raw_source in VIEWER_CREATE_SOURCES:
        if raw_source == "new_dialog_builtin_template":
            raw_template = body.get("builtin_template")
            template = (
                raw_template
                if isinstance(raw_template, str) and raw_template in BUILTIN_SPACE_TEMPLATES
                else "other"
            )
            return ("new_dialog_builtin_template", template)
        return (raw_source, None)
    return ("viewer_api", None)


def _emit_space_event(make_event: Callable[[str | None, str | None], Any]) -> None:
    """Emit an anonymous Space event; telemetry never fails the request."""
    with contextlib.suppress(Exception):  # Telemetry must never fail a request.
        _tel_emit(make_event(_get_installation_id(), _tel_current_anon_user_id()))


def _bind_agent_source_session(request: Request) -> None:
    """Make an agent call's source session the audit row's session."""
    raw = request.headers.get(ORCHESTRATION_SOURCE_HEADER)
    if raw is None:
        return
    # Only a UUID is recorded: the header is untrusted text in single-user mode.
    try:
        session_id = uuid_to_bytes(raw.strip()).hex()
    except InvalidUuidError:
        return
    add_audit_attrs(session_id=session_id)


def _limit(request: Request, default: int) -> int:
    """The ``limit`` query parameter as an int; the service checks its range."""
    raw = request.query_params.get("limit", str(default))
    # ASCII digits only, and short: Python refuses to convert very long digit strings.
    if not (raw.isascii() and raw.isdigit() and len(raw) <= 9):
        raise InvalidInput("limit must be an integer")
    return int(raw)


# Changes applied per event-loop callback: a rebalance's backlog is applied a batch at a time.
SPACE_OWNERSHIP_CHANGES_PER_CALLBACK = 64


class _SpaceSignals:
    """Per-space wake-ups a waiting socket sleeps on, set when something that decides whether the
    space is ready for a snapshot changes. Loop only; an entry lives while a socket waits on it.

    Each waiting socket has a future of its own, and at most :data:`WAKE_CHUNK` of them are woken
    per loop turn, so a change that concerns every waiting socket (a whole-cache reset) costs the
    loop the same bounded work per turn however many sockets wait.
    """

    def __init__(self) -> None:
        self._waiters: dict[str, dict[asyncio.Future[None], None]] = {}
        # Handed over to be woken, oldest first: every space's waiters at once (a reset), and
        # one space's waiters.
        self._spaces_to_wake: collections.deque[dict[str, dict[asyncio.Future[None], None]]] = (
            collections.deque()
        )
        self._waiters_to_wake: collections.deque[dict[asyncio.Future[None], None]] = (
            collections.deque()
        )
        self._waking = False

    def signal(self, space_id: str) -> None:
        waiters = self._waiters.pop(space_id, None)
        if waiters:
            self._waiters_to_wake.append(waiters)
            self._schedule()

    def signal_all(self) -> None:
        """Wake every waiting socket, a chunk per loop turn; nothing is copied first."""
        if self._waiters:
            waiting, self._waiters = self._waiters, {}
            self._spaces_to_wake.append(waiting)
            self._schedule()

    def _schedule(self) -> None:
        if not self._waking:
            self._waking = True
            asyncio.get_running_loop().call_soon(self._wake_chunk)

    def _wake_chunk(self) -> None:
        for _ in range(WAKE_CHUNK):
            if self._waiters_to_wake:
                waiters = self._waiters_to_wake[0]
                if not waiters:
                    self._waiters_to_wake.popleft()
                    continue
                woken, _ = waiters.popitem()
                if not woken.done():
                    woken.set_result(None)
            elif self._spaces_to_wake:
                spaces = self._spaces_to_wake[0]
                if not spaces:
                    self._spaces_to_wake.popleft()
                    continue
                self._waiters_to_wake.append(spaces.popitem()[1])
            else:
                break
        if self._waiters_to_wake or self._spaces_to_wake:
            asyncio.get_running_loop().call_soon(self._wake_chunk)
        else:
            self._waking = False

    @contextlib.contextmanager
    def waiting(self, space_id: str) -> Iterator[asyncio.Future[None]]:
        woken: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        waiters = self._waiters.setdefault(space_id, {})
        waiters[woken] = None
        try:
            yield woken
        finally:
            # Also from a set already handed over to be woken, which then skips it.
            waiters.pop(woken, None)
            if not waiters and self._waiters.get(space_id) is waiters:
                del self._waiters[space_id]
            woken.cancel()


class _OwnershipInbox:
    """Ownership changes posted from any thread, applied on the event loop in bounded batches.

    A space keeps only its latest unapplied ownership change; catch-up and reset reports keep
    their order.
    Dict and deque stores are atomic, so neither posting nor taking takes a lock: the event
    loop never waits on a notifier.
    """

    def __init__(self) -> None:
        self._latest: dict[str, tuple[Any, ...]] = {}
        self._reports: collections.deque[tuple[Any, ...]] = collections.deque()
        self._wake_scheduled = False

    def post(self, change: tuple[Any, ...]) -> bool:
        """Queue *change*. Returns whether the caller must schedule a drain: one is scheduled at
        a time, however many changes arrive meanwhile."""
        if change[0] in ("caught_up", "reset"):
            self._reports.append(change)
        else:
            self._latest[change[1]] = change
        if self._wake_scheduled:
            return False
        self._wake_scheduled = True
        return True

    def queued_for(self, space_id: str) -> bool:
        """Whether an ownership change for *space_id* waits to be applied. Any thread."""
        return space_id in self._latest

    def take(self, space_id: str) -> tuple[Any, ...] | None:
        """The space's pending ownership change, for a request about to be admitted for it."""
        return self._latest.pop(space_id, None)

    def take_batch(self, limit: int) -> list[tuple[Any, ...]]:
        """Up to *limit* changes: ownership changes oldest first, then reports.

        Clears the wake flag first, so a change posted while the batch is applied schedules
        (or finds) the next drain.
        """
        self._wake_scheduled = False
        batch = [self._latest.pop(key) for key in list(itertools.islice(self._latest, limit))]
        while len(batch) < limit and self._reports:
            batch.append(self._reports.popleft())
        return batch

    def pending(self) -> bool:
        return bool(self._latest) or bool(self._reports)

    def reschedule(self) -> None:
        """Mark the next drain as scheduled: the caller schedules it."""
        self._wake_scheduled = True


SPACE_OWNER_GRACE_SECONDS = 45.0
# How long the feature must have been on in this process before its cache is filled or served:
# longer than the time for a flag change to reach every process.
SPACE_OWNER_FLAG_WARMUP_SECONDS = 300.0
# How long turning the cache off keeps fencing admitted writes, though cached serving stops when
# the drain begins: at least the time a flag change takes to reach every process.
SPACE_OWNER_DRAIN_SECONDS = 300.0
# Longest a Space write, including copies and template uses, may run after admission; ownership
# grace must exceed this deadline by the safety margin.
SPACE_WRITE_DEADLINE_SECONDS = 20.0
# The longest the owner serves a cached entry after filling it. A write this process missed (one
# from another process, or a former owner's write that paused past the grace) is seen within it.
SPACE_OWNER_CACHE_MAX_AGE_SECONDS = 60.0
# Push sockets one space may hold in this process; a socket past it is closed with 4429 on
# subscribe. Set by ``OMNIGENT_SPACES_MAX_SOCKETS_PER_SPACE`` unless the router is given a value.
SPACE_MAX_SOCKETS_PER_SPACE_ENV = "OMNIGENT_SPACES_MAX_SOCKETS_PER_SPACE"
SPACE_MAX_SOCKETS_PER_SPACE_DEFAULT = 1024
# The most the bound may be set to: a revoke's re-check visits up to that many viewers.
SPACE_MAX_SOCKETS_PER_SPACE_LIMIT = 4096


def _socket_lifetime_seconds(configured: float | None) -> float:
    """Base lifetime before jitter. Use a finite positive override or the environment default."""
    if configured is not None:
        value: object = configured
    else:
        raw = os.environ.get(SPACE_MAX_LIFETIME_ENV, "").strip()
        if not raw:
            return SPACE_UPDATES_MAX_LIFETIME_SECONDS
        try:
            value = float(raw)
        except ValueError:
            raise ValueError(f"{SPACE_MAX_LIFETIME_ENV} must be a number of seconds") from None
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        raise ValueError("the socket lifetime must be a finite positive number of seconds")
    return float(value)


def _max_subscribers_per_space(configured: int | None) -> int:
    """The per-space socket bound: the given value, else the environment's, else the default.
    At most :data:`SPACE_MAX_SOCKETS_PER_SPACE_LIMIT`."""
    if configured is not None:
        value: object = configured
    else:
        raw = os.environ.get(SPACE_MAX_SOCKETS_PER_SPACE_ENV, "").strip()
        if not raw:
            return SPACE_MAX_SOCKETS_PER_SPACE_DEFAULT
        try:
            value = int(raw)
        except ValueError:
            raise ValueError(f"{SPACE_MAX_SOCKETS_PER_SPACE_ENV} must be an integer") from None
    if type(value) is not int or not 1 <= value <= SPACE_MAX_SOCKETS_PER_SPACE_LIMIT:
        raise ValueError(
            "the per-space socket bound must be an integer from 1 to "
            f"{SPACE_MAX_SOCKETS_PER_SPACE_LIMIT}"
        )
    return value


def create_spaces_router(
    space_store: SpaceStore,
    space_access: SpaceAccess,
    *,
    conversation_store: ConversationStore,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
    space_ownership: SpaceOwnership | None = None,
    owner_grace_seconds: float | None = None,
    flag_warmup_seconds: float | None = None,
    write_deadline_seconds: float | None = None,
    drain_seconds: float = SPACE_OWNER_DRAIN_SECONDS,
    max_subscribers_per_space: int | None = None,
    socket_lifetime_seconds: float | None = None,
    user_invalidations: list[Callable[[str], None]] | None = None,
    owner_cache_max_age_seconds: float | None = None,
    owner_cache_single_process: bool = False,
    home_router: Callable[[str, str | None, str, str | None, HomeSpaceReads], Any] | None = None,
) -> APIRouter:
    """Build the spaces router, mounted under ``/v1``.

    :param space_store: Where spaces are kept.
    :param space_access: Decides each caller's permissions on a space.
    :param conversation_store: Reads the sessions doing a space's actions.
    :param auth_provider: Identifies the caller; ``None`` in single-user mode.
    :param permission_store: Checks which sessions the caller may read, refuses an
        agent's call from a shared session, and names grantees; ``None`` skips those.
    :param space_ownership: Which spaces this process owns; ``None`` owns them all.
    :param owner_grace_seconds: How long a newly acquired space is served uncached before its
        cache is loaded.
    :param flag_warmup_seconds: How long the feature must have been on in this process before
        the cache is filled or served.
    :param owner_cache_max_age_seconds: The longest a cached entry is served after it was filled;
        an older entry is refilled from the store. Defaults to the module's value.
    :param home_router: Returns the router conversation a project's Home space sends its
        actions to, as ``home_router(space_id, project_id, viewer_id, session_id, home_reads)``.
        Returns ``None`` when there is none. See :meth:`SpaceService.get_space_session`.
    :param owner_cache_single_process: Attests that this is the only process with access to the
        space storage, so the default provider's owner cache may serve reads. Ignored when
        *space_ownership* is given: that provider attests for itself.
    """
    if owner_grace_seconds is None:
        owner_grace_seconds = SPACE_OWNER_GRACE_SECONDS
    if write_deadline_seconds is None:
        write_deadline_seconds = SPACE_WRITE_DEADLINE_SECONDS
    if owner_grace_seconds <= write_deadline_seconds + WRITE_DEADLINE_MARGIN_SECONDS:
        # A write accepted by a former owner must stop before the new owner's grace ends.
        raise ValueError(
            "owner_grace_seconds must exceed write_deadline_seconds by the write deadline margin"
        )
    ownership = space_ownership or SingleProcessOwnership(attested=owner_cache_single_process)
    warmup_seconds = (
        SPACE_OWNER_FLAG_WARMUP_SECONDS if flag_warmup_seconds is None else flag_warmup_seconds
    )
    owner_cache = SpaceCache(
        max_age_seconds=(
            SPACE_OWNER_CACHE_MAX_AGE_SECONDS
            if owner_cache_max_age_seconds is None
            else owner_cache_max_age_seconds
        )
    )
    hub = SpaceUpdateHub(
        max_subscribers_per_space=_max_subscribers_per_space(max_subscribers_per_space)
    )
    max_socket_lifetime = _socket_lifetime_seconds(socket_lifetime_seconds)
    inflight_snapshots: dict[tuple[Any, ...], asyncio.Task[Any]] = {}
    # Overflow re-reads in flight, keyed as snapshots are: one per space, revision,
    # collection and viewer, so a burst reaches each distinct reload once.
    inflight_overflows: dict[tuple[Any, ...], asyncio.Task[Any]] = {}

    def _space_gone(space_id: str) -> None:
        """A deleted space drops its cached state and closes its push sockets: none of them can
        resubscribe to it."""
        owner_cache.drop_space(space_id)
        hub.close_space(space_id, 4404)

    ownership.on_lost(lambda space_id: hub.close_space(space_id, CLOSE_MOVED))
    rollout = _CacheRollout()
    # Loop-owned; notifier threads only queue changes. Keep state only for held spaces or active
    # requests, and retire only the generation a catch-up started for.
    acquired_at: dict[str, tuple[int, float]] = {}
    # The generation of each acquisition still held. Catch-up does not clear it, so a write is
    # refused only once the acquisition it was admitted under is lost.
    held_generation: dict[str, int] = {}
    # The stamp of each space's last ownership notification. Stamped on the notifying thread
    # before the change is queued, so admitted writes observe ownership changes the loop has not
    # applied. Stamps come from one counter and never repeat; an applied loss removes its own.
    ownership_stamps: dict[str, int] = {}
    stamps = itertools.count(1)
    # Fenced requests in flight per space (see _admitted). Only the event loop touches this.
    fenced_requests: dict[str, int] = {}
    catching_up: dict[str, int] = {}
    generations = itertools.count(1)
    inbox = _OwnershipInbox()
    loop_box: list[asyncio.AbstractEventLoop | None] = [None]
    clock = time.monotonic
    # Fixed for the router's store: one whose writes skip the fence is never served cached.
    store_fences_writes = bool(getattr(space_store, "runs_write_fence", False))
    # Spaces with an uncached request in flight. Only the event loop reads or changes this count.
    uncached_requests: dict[str, int] = {}
    # Of those, the writes admitted with the feature off: they carry no commit publisher, so a
    # socket's snapshot waits for them (see _until_warm). Only the event loop touches this.
    unpublished_requests: dict[str, int] = {}
    # What a socket waiting for its space to be ready sleeps on (see _until_warm).
    readiness = _SpaceSignals()

    def _track_uncached(space_id: str) -> Callable[[], Awaitable[None]]:
        """Count an uncached request on *space_id* until its release runs: the cache then drops
        what the request may have replaced, and cached serving may resume."""
        uncached_requests[space_id] = uncached_requests.get(space_id, 0) + 1

        async def release(dropping: bool = True) -> None:
            """*dropping* False gives back the count of a request that wrote nothing."""
            try:
                # Nothing to drop is the common case: no executor hop for it.
                if dropping and owner_cache.holds_or_filling(space_id):
                    await asyncio.to_thread(owner_cache.drop_space, space_id)
            finally:
                _uncount(space_id)

        return release

    def _write_fenced(enabled: bool) -> bool:
        """Whether a write runs under the deadline and ownership fence: with the feature on (the
        flag as the request's admission read it), or while the cache drains after it was off."""
        if enabled:
            return True
        return rollout.drain_until is not None and clock() < rollout.drain_until

    def _uncount(space_id: str) -> None:
        remaining = uncached_requests.get(space_id, 0) - 1
        if remaining > 0:
            uncached_requests[space_id] = remaining
        else:
            uncached_requests.pop(space_id, None)
            readiness.signal(space_id)  # a socket waiting for its writes to end may go on

    def _effective_epoch(enabled: bool) -> int | None:
        """The cache epoch this request should serve under: 0 while the feature is off. With the
        feature on, ``None`` (nothing cached) unless the store runs the write fence and the
        provider attests to it, and also when a multi-process provider gives no epoch."""
        if not enabled:
            return 0
        attested = store_fences_writes and ownership.writers_fenced()
        rollout.observe_attestation(attested, clock)
        if not attested:
            return None
        provided = ownership.cache_epoch()
        if provided is not None:
            return provided
        return 1 if isinstance(ownership, SingleProcessOwnership) else None

    def _uncached_decision(space_id: str) -> _OwnerDecision:
        """Serve the space uncached and fill nothing; ownership still decides routing."""
        owns = ownership.owns(space_id)
        drop = owner_cache.drop_space if owner_cache.holds_or_filling(space_id) else None
        if owns is False:
            return _OwnerDecision(drop=drop, routing_key=_routing_key(space_id))
        return _OwnerDecision(drop=drop, unknown=owns is None)

    def _rewarming_decision(space_id: str) -> _OwnerDecision:
        """Serve uncached and start dropping everything cached. Cached serving starts only once
        the warm-up that has restarted is over and the drop has reported back."""
        return replace(
            _uncached_decision(space_id),
            drop=None,  # the reset drops this space too
            reset=_start_reset(),
            watched=owner_cache,
            warming=True,
        )

    def _start_reset() -> asyncio.Future[None]:
        """Drop everything cached on a worker, counted until the worker reports. On the loop.

        The job is not tied to the request that started it, so cancelling the request cancels
        only its wait. The count is given back on the loop, once, when the worker reports or the
        job cannot be submitted.
        """
        loop = asyncio.get_running_loop()
        done: asyncio.Future[None] = loop.create_future()

        def reset() -> None:
            try:
                owner_cache.drop_all()
            except Exception as error:  # noqa: BLE001 - reported to the request that awaits it
                _post(("reset", done, error))
            else:
                _post(("reset", done, None))

        rollout.resets_pending += 1
        try:
            loop.run_in_executor(None, reset)
        except Exception as error:  # noqa: BLE001 - e.g. the executor is shut down
            _reset_reported(done, error)
        return done

    def _reset_reported(done: asyncio.Future[None], error: Exception | None) -> None:
        """Give back a reset's count, on the loop. One that failed is owed to the next request."""
        rollout.resets_pending -= 1
        if error is not None:
            rollout.reset_owed = True
        if done.done():
            return  # the request that awaited it was cancelled
        if error is not None:
            done.set_exception(error)
        else:
            done.set_result(None)

    def _decide(enabled: bool, space_id: str | None) -> _OwnerDecision:
        """How a space request meets the owner cache.

        A change of cache epoch (see :meth:`SpaceOwnership.cache_epoch`) drops the cache: to a
        positive epoch it also starts the warm-up; to 0 it starts a drain, and the cache is dropped
        when the drain ends. A space cached while
        ownership is unknown is dropped; a space acquired recently is served uncached for its grace
        period, then caught up once. Off, it reads only in-memory state.
        """
        if not enabled:
            # The drain starts at the first request after the feature turns off, also one that
            # names no space yet, such as a create: it is admitted under the fence too.
            if rollout.drain_completing and owner_cache.epoch_value == 0:
                rollout.drain_completing = False
            if (
                owner_cache.epoch_value > 0
                and rollout.drain_until is None
                and not rollout.drain_completing
            ):
                rollout.drain_until = clock() + drain_seconds
        if space_id is None or not is_space_id(space_id):
            return _OwnerDecision()
        if enabled and (rollout.drain_until is not None or rollout.drain_completing):
            # The feature came back during a drain: nothing cached before it may be served, and
            # ownership is decided as for any uncached request.
            rollout.drain_until = None
            rollout.drain_completing = False
            rollout.flag_on_since = clock()
            return _rewarming_decision(space_id)
        if not enabled:
            if rollout.drain_until is not None and clock() < rollout.drain_until:
                # Draining: owner routing and write refusals stay on, nothing is served or filled.
                return _uncached_decision(space_id)
            if rollout.drain_until is not None:
                # The drain is over. The epoch reset runs on a thread below, so the marker stays
                # until epoch zero is observed: no request starts another drain meanwhile.
                rollout.drain_until = None
                rollout.drain_completing = True
        current = _effective_epoch(enabled)
        if current is None:
            return _uncached_decision(space_id)
        if enabled and rollout.reset_owed:
            # Unfenced writers may have run while attestation was missing, and the epoch need not
            # change: nothing cached before it returned is served, whatever the warm-up's length.
            # Left owed while the feature is off: the reset is for serving, which is then off.
            rollout.reset_owed = False
            return _rewarming_decision(space_id)
        if enabled and rollout.resets_pending:
            # A whole-cache reset has started and not reported back: what it drops is not served.
            return replace(_uncached_decision(space_id), watched=owner_cache, warming=True)
        if current != owner_cache.epoch_value:
            if current == 0:
                rollout.flag_on_since = None
                reset = lambda _space_id: owner_cache.set_epoch(0)  # noqa: E731
                if not enabled:
                    return _OwnerDecision(drop=reset, watched=owner_cache)
                return replace(_uncached_decision(space_id), drop=reset, watched=owner_cache)
            # A new positive epoch: like turning the cache on, its state is dropped before anything
            # is served, since other replicas may have written while it was off here.
            rollout.flag_on_since = clock()
            owns = ownership.owns(space_id)
            if owns is False:
                return _OwnerDecision(
                    drop=lambda _space_id: owner_cache.set_epoch(current),
                    routing_key=_routing_key(space_id),
                )
            return _OwnerDecision(
                drop=lambda _space_id: owner_cache.set_epoch(current),
                watched=owner_cache,
                warming=True,
                unknown=owns is None,
            )
        if current == 0:
            if not enabled:
                drop = owner_cache.drop_space if owner_cache.holds_or_filling(space_id) else None
                return _OwnerDecision(drop=drop, watched=owner_cache)
            # Epoch zero stops caching only; routing and unknown-owner refusals still apply.
            return replace(_uncached_decision(space_id), watched=owner_cache)
        dropping = owner_cache.drop_space if owner_cache.holds_or_filling(space_id) else None
        owns = ownership.owns(space_id)
        if owns is False:
            return _OwnerDecision(drop=dropping, routing_key=_routing_key(space_id))
        if owns is None:
            return _OwnerDecision(drop=dropping, watched=owner_cache, unknown=True)
        started = rollout.flag_on_since
        if started is None or clock() - started < warmup_seconds:
            # The flag was just seen on. Other processes may not have it yet, so nothing is
            # filled or served from the cache until it has been on for the whole warm-up.
            return _OwnerDecision(
                drop=dropping, watched=owner_cache, warming=True, flag_warming=True
            )
        if uncached_requests.get(space_id):
            # An uncached write may have a commit this cache has not yet dropped: admit nothing
            # to the cache until it ends. (A stream waits only for one with no publisher.)
            return _OwnerDecision(
                drop=dropping, watched=owner_cache, warming=True, writes_pending=True
            )
        # Loop-owned state: read and reserve in one step, so a second catch-up cannot be reserved
        # for a generation that is already being retired.
        acquired = acquired_at.get(space_id)
        if acquired is None:
            return _OwnerDecision(cache=owner_cache)
        generation, since = acquired
        if clock() - since < owner_grace_seconds or space_id in catching_up:
            return _OwnerDecision(drop=dropping, watched=owner_cache, warming=True)
        catching_up[space_id] = generation
        # The catch-up runs before the handler, which then reads through the loaded cache.
        return _OwnerDecision(
            cache=owner_cache,
            catch_up=lambda sid, gen=generation: _start_catch_up(sid, gen),
            fallback_track=_track_uncached,
            fallback_generation=_admit,
        )

    def _admit(space_id: str) -> tuple[int | None, int]:
        """Apply the space's queued ownership change and name what a write admitted now holds:
        the acquisition's generation and the last notification's stamp. On the loop.

        Notifiers stamp before they queue. A change stamped after the read changes the stamp,
        and one queued after the take waits in the queue: the write's fence refuses either. One
        stamped before the read and queued before the take is applied here."""
        stamp = ownership_stamps.get(space_id, 0)
        change = inbox.take(space_id)
        if change is not None:
            _apply(change)
        return held_generation.get(space_id), stamp

    def _admitted(space_id: str) -> Callable[[], None]:
        """Count a fenced request on *space_id* until the returned release runs, once the
        request and any worker it started have ended. On the loop.

        While one is counted, a loss keeps the space's stamp: a request admitted before the
        loss holds an older stamp, so its fence refuses it even if the loss also ended the
        generation it held. Counts are per request in flight, so they stay bounded."""
        fenced_requests[space_id] = fenced_requests.get(space_id, 0) + 1

        def release() -> None:
            remaining = fenced_requests.get(space_id, 0) - 1
            if remaining > 0:
                fenced_requests[space_id] = remaining
                return
            fenced_requests.pop(space_id, None)
            if space_id not in held_generation:
                # Not held, and no request is left to compare a stamp with.
                ownership_stamps.pop(space_id, None)

        return release

    def _owner_gate(request: Request, space_id: str | None) -> _OwnerDecision:
        _bind_loop()
        admitted: tuple[int | None, int] = (None, 0)
        if space_id is not None:
            # This space's queued change is visible to the request; the rest drain in batches.
            admitted = _admit(space_id)
        # One reading of the flag decides the cache, the drain and the fence: a flag change
        # between two readings could pair a cached decision with an unfenced write.
        enabled = space_owner_cache_enabled(request.app.state)
        decision = _decide(enabled, space_id)
        request.state.write_fenced = _write_fenced(enabled)
        # A write's deadline is that of its admission, not its worker's start: also for one that
        # names no space yet, such as a create or a template use.
        request.state.admitted_at = write_clock_now()
        if space_id is not None:
            # And its ownership is that of its admission too.
            request.state.admitted_generation, request.state.admitted_stamp = admitted
            if request.state.write_fenced and is_space_id(space_id):
                request.state.space_admission = _admitted(space_id)
        # Whether its writes push their commits is decided here, not when its worker starts.
        request.state.space_pushing = enabled
        # Count writes even while disabled: an in-flight write bars cached serving after enable.
        if decision.cache is None and decision.routing_key is None and space_id:
            decision = replace(decision, track=_track_uncached)
            _reserve(request, decision.track, space_id)
            if not enabled:
                _hold_snapshots(request, space_id)
        return decision

    def _hold_snapshots(request: Request, space_id: str) -> None:
        """Count a write admitted with no commit publisher until it ends: its change is never
        pushed, so a socket's snapshot waits for it rather than miss it. A socket registered
        before it was admitted may have its snapshot already, and the feature may be back
        before that socket notices it was off: such a socket reconnects for a fresh snapshot
        once the write ends. On the loop."""
        release = getattr(request.state, "space_release", None)
        if release is None:
            return
        unpublished_requests[space_id] = unpublished_requests.get(space_id, 0) + 1
        admitted_at = clock()

        async def released(dropping: bool = True) -> None:
            try:
                await release(dropping)
            finally:
                remaining = unpublished_requests.get(space_id, 0) - 1
                if remaining > 0:
                    unpublished_requests[space_id] = remaining
                else:
                    unpublished_requests.pop(space_id, None)
                    readiness.signal(space_id)  # a socket waiting on it may go on
                if dropping and hub.has_sockets(space_id):
                    hub.reconnect_space_registered_before(space_id, admitted_at)

        request.state.space_release = released

    def _bind_loop() -> None:
        """Record the serving loop at its first request, and drain anything queued before it."""
        if loop_box[0] is None:
            loop_box[0] = asyncio.get_running_loop()
            if inbox.pending():
                inbox.reschedule()
                loop_box[0].call_soon(_drain)

    def _post(change: tuple[Any, ...]) -> None:
        """Queue an acquisition change for the event loop. Safe from any thread. The wake-up is
        skipped while no loop is known; the first request schedules the drain."""
        if not inbox.post(change):
            return
        loop = loop_box[0]
        if loop is None:
            inbox.reschedule()  # nothing to wake yet: the first request drains
            return
        with contextlib.suppress(RuntimeError):  # the loop is closed: nothing reads the state
            loop.call_soon_threadsafe(_drain)

    def _drain() -> None:
        """Apply one bounded batch of queued changes on the event loop, and schedule the next
        batch while any remain.

        Ownership changes go first. A catch-up report applied after a later ownership change only
        finds its acquisition gone, and its request falls back to an uncached, tracked one.
        """
        for change in inbox.take_batch(SPACE_OWNERSHIP_CHANGES_PER_CALLBACK):
            _apply(change)
        if inbox.pending():
            inbox.reschedule()
            asyncio.get_running_loop().call_soon(_drain)

    def _apply(change: tuple[Any, ...]) -> None:
        kind = change[0]
        if kind == "acquired":
            # The grace period starts when the acquisition was notified, not when it is applied.
            generation = next(generations)
            acquired_at[change[1]] = (generation, change[2])
            held_generation[change[1]] = generation
            # Sockets that predate the notification may sit on cursors that miss a former
            # owner's late commit: each re-subscribes and waits out the grace. Sockets that
            # arrive after it wait the grace themselves and are left alone.
            hub.reconnect_space_registered_before(change[1], change[2])
        elif kind == "lost":
            acquired_at.pop(change[1], None)
            held_generation.pop(change[1], None)
            if fenced_requests.get(change[1]):
                # A request in flight may have been admitted after this loss was stamped and
                # before it was queued, so it holds that stamp: a fresh one refuses every
                # request admitted before the loss was applied.
                ownership_stamps[change[1]] = next(stamps)
            elif len(change) > 2 and ownership_stamps.get(change[1]) == change[2]:
                # Nothing was notified since this loss and no fenced request is in flight to
                # compare its stamp with, so the entry is not needed to refuse anything.
                del ownership_stamps[change[1]]
        elif kind == "reset":
            _reset_reported(change[1], change[2])
            # Any socket may have waited out this whole-cache reset.
            readiness.signal_all()
            return
        else:  # "caught_up": the reservation and the acquisition marker retire in one step
            _, space_id, generation, done, error = change
            if catching_up.get(space_id) == generation:
                del catching_up[space_id]
            current = acquired_at.get(space_id)
            retired = current is not None and current[0] == generation
            # A failed drop releases the reservation but the next request must retry it.
            if retired and error is None:
                del acquired_at[space_id]
            if not done.done():
                if error is not None:
                    done.set_exception(error)
                else:
                    done.set_result(retired)
        # Whatever changed decides whether a socket waiting on this space may snapshot it now.
        readiness.signal(change[1])

    def _start_catch_up(space_id: str, generation: int) -> Awaitable[bool]:
        """Reset a newly owned space's cache, so its first read after the grace reads the store.

        The reset runs on a worker, which reports back to the loop whether this acquisition is
        still the current one; the report is applied even if the awaiting request is cancelled.
        """
        loop = asyncio.get_running_loop()
        done: asyncio.Future[bool] = loop.create_future()

        def reset() -> None:
            try:
                owner_cache.drop_space(space_id)
            except Exception as error:  # noqa: BLE001 - reported to the request that awaits it
                _post(("caught_up", space_id, generation, done, error))
            else:
                _post(("caught_up", space_id, generation, done, None))

        try:
            loop.run_in_executor(None, reset)
        except Exception as error:  # noqa: BLE001 - the executor rejected the job
            _apply(("caught_up", space_id, generation, done, error))
        return done

    def _on_acquired(space_id: str) -> None:
        # On the notifying thread: the cache forgets what it held before the change is applied.
        owner_cache.drop_space(space_id)
        # Stamped before the change is queued, so applying it always finds its stamp; a write's
        # fence refuses while the change is still queued (see _admit).
        ownership_stamps[space_id] = next(stamps)
        _post(("acquired", space_id, clock()))

    def _on_lost(space_id: str) -> None:
        stamp = next(stamps)
        ownership_stamps[space_id] = stamp  # before the change is queued, as above
        _post(("lost", space_id, stamp))

    ownership.on_acquired(_on_acquired)
    ownership.on_lost(_on_lost)
    ownership.on_lost(owner_cache.drop_space)

    def _routing_key(space_id: str) -> str:
        return ownership.routing_key(current_workspace_id(), space_id)

    router = APIRouter(route_class=_space_route_class(_owner_gate))
    frame_error_limiter = ReportRateLimiter(
        MAX_FRAME_ERROR_REPORTS_PER_MINUTE, 60, MAX_FRAME_ERROR_TRACKED_VIEWERS
    )

    def _viewer(user_id: str) -> SpaceViewer:
        # A database read, so it runs in the request's worker thread.
        # Scoped to the request's workspace, so the same user ID in another workspace is
        # someone else.
        registration = account_space_registration(permission_store, user_id)
        return SpaceViewer(user_id, registration)

    def _still_reads(space: Any, user_id: str) -> bool:
        """Whether *user_id* may still read *space*. Any failure to establish it — a broken
        account lookup, a storage error — reads as lost access, so the socket is closed."""
        try:
            viewer = _viewer(user_id)
            permissions = space_access.permissions(viewer.user_id, space)
        except Exception:  # noqa: BLE001 - unreadable means unverifiable: fail closed
            return False
        return permissions is not None and permissions.read

    def _revoke_lost_access(space_id: str, still_enabled: Callable[[], bool]) -> None:
        """Re-check the space's watching viewers, and revoke those who can no longer read it.

        Only that space's own live subscribers are checked, at most its socket cap of distinct
        viewers, so no other space is touched and an unwatched one costs nothing. The pass
        loads the space once, reads every watcher's account in one batch, and checks each
        viewer once. It reads stores, so it runs off the event loop, and it
        stops between viewers once the feature is off: its sockets are closing anyway, and
        the checks would only add database work after them.
        """
        if not still_enabled():
            return
        try:
            space = space_store.get(space_id)
        except Exception:  # noqa: BLE001 - unverifiable reads as revoked: fail closed
            # A failed lookup cannot establish anyone's access: every watcher is revoked,
            # rather than the pass stopping before it has checked anyone.
            space = None
        if space is None:
            # The space is gone, or its metadata cannot be read: every watcher lost access.
            for user_id in hub.watching_users(space_id):
                hub.revoke_user(space_id, user_id)
            return
        # The pass reads every watcher's registration, and the owner's, in one statement; each
        # pass starts afresh, so it sees access as it is now. A batch that fails leaves each check
        # to read its own, failing closed.
        with one_registration_read():
            watching = hub.watching_users(space_id)
            if permission_store is not None and watching:
                with contextlib.suppress(Exception):
                    account_registrations(permission_store, [*watching, space.owner_id])
            for user_id in watching:
                if not still_enabled():
                    # The feature went off while the pass ran: its sockets are closed or
                    # closing, so the remaining checks are only database work.
                    return
                if not _still_reads(space, user_id):
                    hub.revoke_user(space_id, user_id)

    access_checks: set[asyncio.Task[None]] = set()
    # One pass per space at a time; True when a revoke arrived while it ran, so the pass runs
    # once more and covers every revoke since it started. Only the event loop touches this.
    access_passes: dict[str, bool] = {}

    def _access_check_done(check: asyncio.Task[None]) -> None:
        access_checks.discard(check)
        if not check.cancelled() and check.exception() is not None:
            # A revoke's re-check failed: a watcher may still hold access it lost.
            _log.warning("a space access re-check failed", exc_info=check.exception())

    def _start_access_pass(space_id: str, still_enabled: Callable[[], bool]) -> None:
        check = asyncio.ensure_future(
            asyncio.to_thread(_revoke_lost_access, space_id, still_enabled)
        )
        access_checks.add(check)

        def done(finished: asyncio.Task[None]) -> None:
            _access_check_done(finished)
            if access_passes.get(space_id) and still_enabled():
                access_passes[space_id] = False
                _start_access_pass(space_id, still_enabled)
            else:
                access_passes.pop(space_id, None)

        check.add_done_callback(done)

    def _access_revoked(request: Request, space_id: str) -> None:
        # Only the feature's own sockets can hold access it ended: with it off nothing is
        # scheduled, and a space with no watcher is a dictionary read away from done.
        if not space_owner_cache_enabled(request.app.state):
            return
        if not hub.watching_users(space_id):
            return
        if space_id in access_passes:
            access_passes[space_id] = True  # the running pass runs once more for this revoke
            return
        access_passes[space_id] = False
        _start_access_pass(space_id, lambda: space_owner_cache_enabled(request.app.state))

    def _access_lost_elsewhere(request: Request, space_id: str) -> None:
        """:func:`_access_revoked` for a space whose grants a request's worker removed: handed
        to the event loop, where the access passes live. Any thread."""
        loop = loop_box[0]
        if loop is None:
            return  # no socket has been served: none can hold the access
        with contextlib.suppress(RuntimeError):  # the loop closed: its sockets are gone
            loop.call_soon_threadsafe(_access_revoked, request, space_id)

    def _user_gone(user_id: str) -> None:
        # A deleted account or a revoked session on this process: the account's sockets are
        # closed with revocation semantics, so none outlives its authentication. Called in the
        # ending request's workspace, which names the account; the same user ID in another
        # workspace is another account.
        hub.revoke_user_sockets(user_id, current_workspace_id())

    if user_invalidations is not None:
        user_invalidations.append(_user_gone)

    def _sessions(user_id: str, request: Request, reads: HomeSpaceReads) -> SessionStateReader:
        # Home eligibility and the ordinary fallback share this request's bounded decision.
        editors_read: dict[str, bool] = {}

        def can_read(session_id: str) -> bool:
            return viewer_can_read_session(
                user_id,
                session_id,
                None if auth_provider is None else permission_store,
                conversation_store,
                conversation_cache=reads.conversations,
                label_keys=reads.label_keys,
            )

        def shares_input(owner: str, conversation: Conversation) -> bool:
            from omnigent.server.permissions import project_shares_input

            factory = getattr(request.app.state, "factory", None)
            if factory is None:
                return project_shares_input(owner, conversation)
            if (
                conversation.parent_conversation_id is not None
                or conversation.project_id is None
                or not factory.may_be_enabled()
            ):
                return False
            project = reads.project(
                conversation.project_id,
                lambda identifier: factory.project(identifier, refresh_gate=False),
            )
            if project is None or not factory.project_active(project):
                return False
            with factory.bounded_session_reads(reads.label_keys, active_projects=[project]):
                if factory.session_input_project(owner, conversation) is None:
                    return False
            if project.user_id != owner:
                return True
            if project.id not in reads.project_editors:
                reads.project_editors[project.id] = factory.project_has_other_editors(project)
            return reads.project_editors[project.id]

        def can_take_home(conversation: Any, project_input_checked: bool) -> bool:
            from omnigent.server.factory_turn_cap import effective_level_cap, enabled

            if (
                conversation.parent_conversation_id is not None
                or conversation.side_chat_parent_id
                or conversation.labels.get(SIDE_CHAT_LABEL_KEY) == "1"
                or conversation.labels.get(SIDE_CHAT_SOURCE_LABEL_KEY)
                or effective_level_cap(
                    conversation.labels, forwarded=enabled(request.app, user_id)
                )
                is not None
            ):
                return False
            # The Home router's test, on the conversation the lookup already loaded: owner-private
            # on a bounded grant scan (a scan past its budget refuses it). Owning the session
            # implies reading it, so the owner check also stands in for the read check. Its
            # project's input was checked by the lookup when project_input_checked is set.
            if auth_provider is None or permission_store is None or user_id == RESERVED_USER_LOCAL:
                return True
            try:
                require_owned_session(
                    conversation.id,
                    user_id,
                    conversation_store,
                    permission_store,
                    private=True,
                    owner_private=True,
                    label_keys=HOME_SESSION_LABEL_KEYS,
                    conversation_cache=reads.conversations,
                    grant_page_limit=HOME_SESSION_GRANT_LIMIT,
                    editor_cache=editors_read,
                    project_input_check=shares_input,
                    checked_project_id=conversation.project_id if project_input_checked else None,
                )
            except (OmnigentError, ValueError):
                return False
            return True

        def can_take_actions(session_id: str, checked_project_id: str | None = None) -> bool:
            # The same test an agent's space call from that session must pass.
            if auth_provider is None or permission_store is None or user_id == RESERVED_USER_LOCAL:
                return True
            try:
                require_owned_session(
                    session_id,
                    user_id,
                    conversation_store,
                    permission_store,
                    private=True,
                    owner_private=True,
                    label_keys=reads.label_keys,
                    conversation_cache=reads.conversations,
                    grant_page_limit=HOME_SESSION_GRANT_LIMIT,
                    editor_cache=editors_read,
                    project_input_check=shares_input,
                    checked_project_id=checked_project_id,
                )
            except (OmnigentError, ValueError):
                return False
            return True

        owned_by = None if auth_provider is None else user_id
        return SessionStateReader(
            conversation_store,
            can_read,
            owned_by,
            can_take_actions,
            can_take_home,
            can_take_actions_with_project=can_take_actions,
            conversation_cache=reads.conversations,
        )

    def _display_names(user_ids: Sequence[str]) -> dict[str, str]:
        if permission_store is None:
            return {user_id: user_id for user_id in user_ids}
        return display_names_or_ids(permission_store, user_ids)

    async def run(
        request: Request,
        operation: Callable[[SpaceService], Any],
        *,
        creating_home: bool = False,
        building_home: bool = False,
        maintaining_home: bool = False,
        resolve_source: bool = False,
    ) -> Any:
        user_id = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        # The one space the request was admitted for: its cache and fence are that space's.
        app_id = request.path_params.get("app_id")
        cache: SpaceCache | None = (
            getattr(request.state, "space_owner_cache", None) if app_id is not None else None
        )
        # Decided at admission: a write admitted with the feature off is the one a socket's
        # snapshot waits for, as it carries no publisher.
        pushing = getattr(
            request.state, "space_pushing", space_owner_cache_enabled(request.app.state)
        )

        def call() -> Any:
            from omnigent.server.routes._sessions.common import (
                _LAST_TASK_ERROR_CODE_LABEL_KEY,
                _LAST_TASK_ERROR_MESSAGE_LABEL_KEY,
            )
            from omnigent.stores.conversation_store import CREATED_BY_SESSION_LABEL_KEY

            home_reads = HomeSpaceReads(
                label_keys=tuple(
                    dict.fromkeys(
                        (
                            *HOME_ROUTER_LABEL_KEYS,
                            CLOSED_LABEL_KEY,
                            CREATED_BY_SESSION_LABEL_KEY,
                            WRAPPER_LABEL_KEY,
                            ACP_SUBAGENT_ID_LABEL_KEY,
                            _LAST_TASK_ERROR_CODE_LABEL_KEY,
                            _LAST_TASK_ERROR_MESSAGE_LABEL_KEY,
                        )
                    )
                )
            )
            viewer = _viewer(user_id)
            request.state.space_source_conversation = None
            request.state.home_space_build = _require_space_source(
                request,
                None if auth_provider is None else viewer.user_id,
                conversation_store,
                permission_store,
                space_store,
                creating_home=creating_home,
                building_home=building_home,
                maintaining_home=maintaining_home,
            )
            if resolve_source and request.state.space_source_conversation is None:
                raw_source = request.headers.get(ORCHESTRATION_SOURCE_HEADER)
                if raw_source:
                    try:
                        source_id = uuid_to_bytes(raw_source.strip()).hex()
                    except InvalidUuidError:
                        source_id = None
                    if source_id is not None:
                        request.state.space_source_conversation = (
                            conversation_store.get_conversation(
                                source_id,
                                label_keys=(
                                    PROJECT_IDENTITY_LABEL_KEY,
                                    SIDE_CHAT_LABEL_KEY,
                                    SIDE_CHAT_SOURCE_LABEL_KEY,
                                ),
                            )
                        )
            _bind_agent_source_session(request)

            def push(space_id: str, scope: str, change: dict[str, Any], viewer_key: str) -> None:
                # Re-read per push: a write that outlives the flag turning off pushes nothing,
                # and a socket that has not noticed the flag yet reconnects instead of missing it.
                if space_owner_cache_enabled(request.app.state):
                    hub.publish(space_id, scope, change, viewer_key)
                else:
                    hub.reconnect_space(space_id)

            def deny(space_id: str) -> None:
                if space_owner_cache_enabled(request.app.state):
                    hub.revoke_user(space_id, viewer.user_id)

            def is_home_delivery(space_id: str, session_id: str) -> bool:
                from omnigent.planes.home_spaces import current_home_space_id

                factory = getattr(request.app.state, "factory", None)
                if factory is None or not factory.enabled_for(viewer.user_id):
                    return False
                conversation = home_reads.conversation(conversation_store, session_id)
                if conversation is None or conversation.project_id is None:
                    return False
                project = home_reads.project(
                    conversation.project_id,
                    lambda identifier: factory.project(identifier, refresh_gate=False),
                )
                # Classify before resolving the router: stale bindings must still be refused.
                return project is not None and current_home_space_id(project) == space_id

            service = SpaceService(
                space_store,
                space_access,
                viewer,
                _sessions(viewer.user_id, request, home_reads),
                _display_names,
                cache=cache,
                publish=push if pushing else None,
                denied=deny if pushing else None,
                on_repair=owner_cache.drop_space,
                on_commit=owner_cache.drop_space,
                on_gone=_space_gone,
                on_access_lost=lambda space_id: _access_lost_elsewhere(request, space_id),
                cached_space=app_id,
                on_created=owner_cache.drop_space,
                home_router=home_router,
                is_home_delivery=is_home_delivery,
                home_reads=home_reads,
                home_space_restricted=getattr(request.state, "home_space_restricted", False),
            )
            if not getattr(request.state, "write_fenced", False):
                # Admitted with the feature off: no deadline or fence.
                return operation(service)
            admitted_at = getattr(request.state, "admitted_at", None)
            admitted_generation = getattr(request.state, "admitted_generation", None)
            admitted_stamp = getattr(request.state, "admitted_stamp", 0)

            def still_owned() -> bool | None:
                # Confirmed current ownership, under the acquisition the write was admitted under,
                # with no loss or acquisition notified since, applied or still queued.
                if app_id is None or held_generation.get(app_id) != admitted_generation:
                    return False
                if ownership_stamps.get(app_id, 0) != admitted_stamp:
                    return False
                if inbox.queued_for(app_id):
                    return False  # a change for the space is notified and not applied yet
                return ownership.owns(app_id)

            try:
                with write_fence(
                    write_deadline_seconds,
                    still_owned if app_id is not None else None,
                    admitted_at=admitted_at,
                    space_id=app_id,
                ):
                    return operation(service)
            except WriteDeadlineExceeded as error:
                if error.reason == "ownership_unknown":
                    raise _ownership_unknown() from error
                details: dict[str, Any] = {"retryable": True, "reason": error.reason}
                if error.reason == "moved" and app_id is not None:
                    # Where to send the retry, as a wrong-replica refusal names it.
                    details["routing_key"] = _routing_key(app_id)
                raise SpaceError("WRITE_DEADLINE", str(error), 503, details=details) from error

        work = asyncio.ensure_future(asyncio.to_thread(call))
        request.state.space_work = work
        # Shielded: a cancelled request leaves its write to finish, and the guard waits for it.
        return await asyncio.shield(work)

    def _json(value: Any, status_code: int = 200) -> JSONResponse:
        return JSONResponse(value, status_code=status_code, headers=_NO_STORE)

    def _page(request: Request, default: int) -> tuple[int, str | None]:
        return _limit(request, default), request.query_params.get("cursor")

    _PAGE_PARAMETERS = [
        {"name": "limit", "in": "query", "schema": {"type": "integer", "default": 100}},
        {"name": "cursor", "in": "query", "schema": _STRING},
    ]

    @router.get("/spaces", openapi_extra={"parameters": _PAGE_PARAMETERS})
    async def list_spaces(request: Request) -> Response:
        """A page of the caller's own spaces, in the store's order: ``{"items", "next_cursor"}``.

        Follow ``next_cursor``; a page can be short and still continue.
        """
        limit, cursor = _page(request, 100)
        return _json(await run(request, lambda service: service.list_owned(limit, cursor)))

    @router.post(
        "/spaces",
        status_code=201,
        openapi_extra=_json_body(
            {
                "name": _STRING,
                "description": _STRING,
                "as_template": {"type": "boolean"},
                "source": {"type": "string", "enum": sorted(VIEWER_CREATE_SOURCES)},
                "builtin_template": _STRING,
            },
            ["name"],
        ),
    )
    async def create_space(request: Request) -> Response:
        """Create a private space from ``{"name", "description"?, "as_template"?}``; answers the
        space with 201.

        A ``description`` is the build the viewer means to start: the space is an unbuilt
        draft, listed as one until a session builds it (see ``draft`` on the space). With
        ``as_template`` true, the space is a template from the start, and stays one.
        Every non-template create by a shared project's Lead is marked as a Home candidate.
        """
        body = await _body(request)

        def initialize(space: Space) -> None:
            build = getattr(request.state, "home_space_build", None)
            if build is not None:
                from omnigent.planes.home_spaces import HOME_SPACE_BUILD_PATH

                files = space_store.space_files(space.id)
                files.mkdirs("factory")
                files.create_json(HOME_SPACE_BUILD_PATH, build)

        result = await run(
            request,
            lambda service: service.create(
                body.get("name"),
                body.get("description"),
                body.get("as_template", False),
                initialize=initialize,
            ),
            creating_home=body.get("as_template", False) is False,
            resolve_source=True,
        )
        draft = result.get("draft")
        as_template = body.get("as_template", False) is True
        caller = _caller(request)
        create_source, builtin_template = _resolve_create_source(request, body)
        audit_fields: dict[str, object] = {
            "space_id": result.get("id"),
            "space_draft": draft is not None,
            "space_as_template": as_template,
            "space_create_source": create_source,
        }
        if builtin_template is not None:
            audit_fields["space_builtin_template"] = builtin_template
        note(**audit_fields)
        record_space_created(
            source=create_source,
            caller=caller,
            as_template=as_template,
            builtin_template=builtin_template,
        )
        # Every unbuilt space is a draft; only one given a build description counts as drafted.
        source = "draft" if draft and draft.get("description") else "blank"
        _emit_space_event(
            lambda installation_id, anon: _TelSpaceCreatedEvent(
                installation_id=installation_id, anon_user_id=anon, source=source
            )
        )
        return _json(result, 201)

    # Before ``/spaces/{app_id}``, which would otherwise match these.
    @router.get("/spaces/shared", openapi_extra={"parameters": _PAGE_PARAMETERS})
    async def shared_spaces(request: Request) -> Response:
        """A page of other people's spaces shared with the caller, ``{"items",
        "next_cursor"}``, each with ``shared_via`` (``"user"`` or ``"group"``) and
        ``owner_email`` (the owner's display name). A page can be short and continue."""
        limit, cursor = _page(request, 100)
        return _json(await run(request, lambda service: service.shared(limit, cursor)))

    @router.get("/spaces/templates", openapi_extra={"parameters": _PAGE_PARAMETERS})
    async def space_templates(request: Request) -> Response:
        """A page of the caller's own published templates (``shared_via`` ``"owner"``), then
        templates shared with the caller, ``{"items", "next_cursor"}``, each with ``shared_via``
        and a summary of its published revision; ``GET /spaces/templates/{template_id}`` adds
        the revision's page and defaults. A page can be short and continue."""
        limit, cursor = _page(request, 100)
        return _json(await run(request, lambda service: service.templates(limit, cursor)))

    @router.get("/spaces/templates/{template_id}")
    async def space_template(template_id: str, request: Request) -> Response:
        """A template by the ID its link carries: ``{"template_id", "name", "owner_id",
        "owner_email", "browse_url", "revision"}``, where ``revision`` also has the published
        ``html``, ``sdk_version`` and ``collection_defaults``, read from the space's code alone.
        Records the link on the caller's shelf."""
        return _json(await run(request, lambda service: service.template(template_id)))

    @router.post(
        "/spaces/templates/{template_id}/use",
        status_code=201,
        openapi_extra=_json_body({"name": _STRING, "sample_data": {"type": "boolean"}}, []),
    )
    async def use_space_template(template_id: str, request: Request) -> Response:
        """Make a space the caller owns from a template, from ``{"name"?, "sample_data"?}``: its
        published code, with the revision's defaults as records unless ``sample_data`` is
        false. Answers the new space with 201."""
        body = await _body(request)
        result = await run(request, lambda service: service.use_template(template_id, body))
        note(
            space_id=result.get("id"),
            space_as_template=False,
            space_create_source="shared_template",
        )
        record_space_created(
            source="shared_template",
            caller=_caller(request),
            as_template=False,
        )
        _emit_space_event(
            lambda installation_id, anon: _TelSpaceCreatedEvent(
                installation_id=installation_id, anon_user_id=anon, source="template"
            )
        )
        return _json(result, 201)

    _SHELF_PARAMETERS = [
        {"name": "limit", "in": "query", "schema": {"type": "integer", "default": 50}},
        {"name": "cursor", "in": "query", "schema": _STRING},
    ]

    @router.get("/spaces/shelf", openapi_extra={"parameters": _SHELF_PARAMETERS})
    async def shelf(request: Request) -> Response:
        """A page of the caller's pins, ``{"pinned": [{"id", "name"}], "has_owned",
        "next_cursor"}``, for the sidebar."""
        limit, cursor = _page(request, 50)
        return _json(await run(request, lambda service: service.shelf(limit, cursor)))

    _SESSION_SPACES_PARAMETERS = [
        {"name": "limit", "in": "query", "schema": {"type": "integer", "default": 20}},
        {"name": "cursor", "in": "query", "schema": _STRING},
    ]

    @router.get(
        "/spaces/sessions/{session_id}", openapi_extra={"parameters": _SESSION_SPACES_PARAMETERS}
    )
    async def session_spaces(session_id: str, request: Request) -> Response:
        """A page of the spaces shown beside one of the caller's sessions, ``{"session_id",
        "items", "next_cursor"}``."""
        limit, cursor = _page(request, 20)
        return _json(
            await run(request, lambda service: service.session_spaces(session_id, limit, cursor))
        )

    @router.get(
        "/spaces/sessions/{session_id}/choices",
        openapi_extra={"parameters": _SESSION_SPACES_PARAMETERS},
    )
    async def session_space_choices(session_id: str, request: Request) -> Response:
        """A page of every space the caller can show beside one of their sessions,
        ``{"session_id", "items", "next_cursor"}``: the shown ones, then those hidden from it,
        each with ``shown``."""
        limit, cursor = _page(request, 20)
        return _json(
            await run(
                request,
                lambda service: service.session_space_choices(session_id, limit, cursor),
            )
        )

    @router.put("/spaces/{app_id}/pin")
    async def pin(app_id: str, request: Request) -> Response:
        """Pin or unpin a readable space with ``{"pinned": bool}``; answers the shelf."""
        body = await _body(request)
        return _json(await run(request, lambda service: service.pin(app_id, body)))

    @router.put("/spaces/{app_id}/sessions/{session_id}")
    async def link_session(app_id: str, session_id: str, request: Request) -> Response:
        """Show a space beside a session (``{"linked": bool}``); answers its spaces.

        Showing it there also sends the caller's actions from the space's page to that
        session, unless the body has ``"handles_actions": false``.
        """
        body = await _body(request)
        result = await run(
            request,
            lambda service: service.link_session(
                app_id, session_id, body, caller=_caller(request)
            ),
            building_home=True,
        )
        if getattr(request.state, "home_space_restricted", False):
            # Linking a Home candidate must not list other Spaces already beside this session.
            result = {
                **result,
                "items": [item for item in result["items"] if item["id"] == app_id],
                "next_cursor": None,
            }
        return _json(result)

    @router.get("/spaces/{app_id}")
    async def get_space(app_id: str, request: Request) -> Response:
        """One space with the caller's ``permissions``, and its ``routing_key`` when the
        owner cache is on."""
        value = await run(request, lambda service: service.get(app_id), maintaining_home=True)
        if space_owner_cache_enabled(request.app.state):
            value = {**value, "routing_key": _routing_key(app_id)}
        return _json(value)

    @router.patch("/spaces/{app_id}")
    async def rename_space(app_id: str, request: Request) -> Response:
        """Rename a space for everyone with ``{"name"}``; needs publish permission."""
        body = await _body(request)
        return _json(await run(request, lambda service: service.rename(app_id, body)))

    @router.delete(
        "/spaces/{app_id}",
        openapi_extra={
            "parameters": [{"name": "if_unbuilt", "in": "query", "schema": {"type": "boolean"}}]
        },
    )
    async def delete_space(app_id: str, request: Request) -> Response:
        """Delete a space for everyone; needs manage permission. With ``?if_unbuilt=true``
        only while it was never published nor taken by the caller's space session:
        ``{"deleted": false}`` when it was kept."""
        require_trusted_origin(request)
        if request.query_params.get("if_unbuilt") == "true":
            return _json(await run(request, lambda service: service.discard_unbuilt(app_id)))
        return _json(await run(request, lambda service: service.delete(app_id)))

    @router.post(
        "/spaces/{app_id}/copy",
        status_code=201,
        openapi_extra=_json_body({"name": _STRING, "include_data": {"type": "boolean"}}, []),
    )
    async def copy_space(app_id: str, request: Request) -> Response:
        """Make a copy the caller owns of a published space they can read, from
        ``{"name"?, "include_data"?}``: its published code and, with ``include_data``, its
        records. With ``include_data`` the space must also approve ``data.read``, else 403.
        Answers the copy with 201."""
        body = await _body(request)
        result = await run(request, lambda service: service.copy(app_id, body))
        note(
            space_id=result.get("id"),
            space_as_template=False,
            space_create_source="copy",
        )
        record_space_created(
            source="copy",
            caller=_caller(request),
            as_template=False,
        )
        _emit_space_event(
            lambda installation_id, anon: _TelSpaceCreatedEvent(
                installation_id=installation_id, anon_user_id=anon, source="copy"
            )
        )
        return _json(result, 201)

    @router.put(
        "/spaces/{app_id}/share-mode",
        openapi_extra=_json_body(
            {"mode": {"type": "string", "enum": ["space", "template"]}}, ["mode"]
        ),
    )
    async def set_share_mode(app_id: str, request: Request) -> Response:
        """Answer the space's share mode (``{"mode"}``), which is fixed at creation: naming
        another mode is refused (409 ``mode_fixed``). Needs manage. Answers the space."""
        body = await _body(request)
        answer = await run(request, lambda service: service.set_share_mode(app_id, body))
        # The mode is fixed at creation, so a successful request names the same mode and
        # removes no access: there is nothing to re-check.
        return _json(answer)

    @router.get("/spaces/{app_id}/session/status")
    async def space_session_status(app_id: str, request: Request) -> Response:
        """Whether the caller's space session and the sessions it started are working."""
        return _json(await run(request, lambda service: service.space_session_status(app_id)))

    @router.post("/spaces/{app_id}/revisions", status_code=201)
    async def create_revision(app_id: str, request: Request) -> Response:
        """Upload an immutable revision; answers ``{"id"}`` with 201."""
        body = await _body(request)
        result = await run(
            request, lambda service: service.create_revision(app_id, body), building_home=True
        )
        return _json(result, 201)

    @router.get("/spaces/{app_id}/revisions/{revision_id}")
    async def get_revision(app_id: str, revision_id: str, request: Request) -> Response:
        """A revision's HTML and configuration; ``published`` names the published one."""
        wanted = None if revision_id == PUBLISHED_REVISION else revision_id
        return _json(
            await run(
                request, lambda service: service.get_revision(app_id, wanted), building_home=True
            )
        )

    @router.get("/spaces/{app_id}/describe")
    async def describe(app_id: str, request: Request) -> Response:
        """What an agent reads before working with the records: the published revision's
        guide, collection schemas, constraints and actions, without its HTML."""
        return _json(
            await run(request, lambda service: service.describe(app_id), building_home=True)
        )

    @router.post(
        "/spaces/{app_id}/publish",
        openapi_extra=_json_body(
            {"revision_id": _STRING, "if_version": {"type": ["string", "null"]}}, ["revision_id"]
        ),
    )
    async def publish(app_id: str, request: Request) -> Response:
        """Publish ``{"revision_id", "if_version"}``; answers the space. An agent cannot publish
        a template (403): its owner does."""
        body = await _body(request)
        # Reconnect existing sockets at publication commit so the new revision reauthorizes them.
        outcome = WriteOutcome(on_created=lambda: hub.reconnect_space(app_id))
        from_agent = request_from_agent(request)
        result = await run(
            request,
            lambda service: service.publish(app_id, body, outcome=outcome, from_agent=from_agent),
            building_home=True,
        )
        if not outcome.created:
            # A replay publishes nothing new but reconnects them too, so retrying a publish
            # repairs any close a failure missed.
            hub.reconnect_space(app_id)
        else:
            kind = "first" if body.get("if_version") is None else "republish"
            note(space_publish_kind=kind)
            _emit_space_event(
                lambda installation_id, anon: _TelSpaceRevisionPublishedEvent(
                    installation_id=installation_id, anon_user_id=anon, kind=kind
                )
            )
        return _json(result)

    @router.get(
        "/spaces/{app_id}/comments",
        openapi_extra={
            "parameters": [
                {
                    "name": "status",
                    "in": "query",
                    "schema": {"type": "string", "enum": ["draft", "addressed"]},
                },
                *_PAGE_PARAMETERS,
            ]
        },
    )
    async def list_comments(app_id: str, request: Request) -> Response:
        """A page of comments in the order they were made,
        ``{"items", "next_cursor", "can_comment"}``, optionally only ``?status=``; a page
        can be short and still continue."""
        status = request.query_params.get("status")
        limit, cursor = _page(request, 100)
        return _json(
            await run(
                request,
                lambda service: service.list_comments(
                    app_id, status, limit, cursor, for_agent=request_from_agent(request)
                ),
                maintaining_home=True,
            )
        )

    @router.post("/spaces/{app_id}/comments", status_code=201)
    async def create_comment(app_id: str, request: Request) -> Response:
        """Add ``{"body", "anchor", "operation_id"}``; answers the comment with 201."""
        body = await _body(request)
        result = await run(
            request, lambda service: service.create_comment(app_id, body), maintaining_home=True
        )
        return _json(result, 201)

    @router.patch("/spaces/{app_id}/comments/{comment_id}")
    async def update_comment(app_id: str, comment_id: str, request: Request) -> Response:
        """Change a comment's ``body`` (its author) or ``status``."""
        body = await _body(request)
        note(space_comment_status=body.get("status"))
        return _json(
            await run(
                request,
                lambda service: service.update_comment(
                    app_id, comment_id, body, for_agent=request_from_agent(request)
                ),
                maintaining_home=True,
            )
        )

    @router.delete("/spaces/{app_id}/comments/{comment_id}")
    async def delete_comment(app_id: str, comment_id: str, request: Request) -> Response:
        """Delete a comment: its author, or someone who manages the space."""
        require_trusted_origin(request)
        return _json(
            await run(
                request,
                lambda service: service.delete_comment(app_id, comment_id),
                maintaining_home=True,
            )
        )

    @router.get(
        "/spaces/{app_id}/session",
        openapi_extra={"parameters": [{"name": "project_id", "in": "query", "schema": _STRING}]},
    )
    async def get_space_session(app_id: str, request: Request) -> Response:
        """The caller's space session: ``{"session_id", "version"}``. With ``project_id`` (the
        Home tab), also ``home_session_id``, the project's router session when it routes this
        space's actions there. This read changes nothing."""
        project_id = request.query_params.get("project_id")
        return _json(
            await run(
                request,
                lambda service: service.get_space_session(app_id, project_id),
                maintaining_home=True,
            )
        )

    @router.put(
        "/spaces/{app_id}/session",
        openapi_extra=_json_body({"session_id": _STRING}, ["session_id"]),
    )
    async def set_space_session(app_id: str, request: Request) -> Response:
        """Register ``{"session_id"}`` as the caller's space session."""
        body = await _body(request)
        return _json(await run(request, lambda service: service.set_space_session(app_id, body)))

    @router.get(
        "/spaces/{app_id}/actions",
        openapi_extra={
            "parameters": [
                {"name": "limit", "in": "query", "schema": {"type": "integer", "default": 50}},
                {"name": "cursor", "in": "query", "schema": _STRING},
            ]
        },
    )
    async def list_actions(app_id: str, request: Request) -> Response:
        """A page of the action ledger: ``{"items", "next_cursor"}``."""
        limit = _limit(request, 50)
        cursor = request.query_params.get("cursor")
        return _json(
            await run(
                request,
                lambda service: service.list_actions(app_id, limit, cursor),
                maintaining_home=True,
            )
        )

    @router.post(
        "/spaces/{app_id}/actions",
        status_code=201,
        responses={
            201: _ACTION_ENTRY_RESPONSE,
            200: {"description": "Joined an open request for the same action (`merged`)."},
        },
        openapi_extra=_json_body(
            {"action": _STRING, "params": {"type": "object"}, "operation_id": _STRING},
            ["action", "operation_id"],
        ),
    )
    async def request_action(app_id: str, request: Request) -> Response:
        """Queue ``{"action", "params", "operation_id"}``; 201, or 200 when it joined an
        open request for the same action (``"merged": true``)."""
        body = await _body(request, MAX_RPC_BYTES)
        outcome = WriteOutcome()
        result = await run(
            request,
            lambda service: service.request_action(app_id, body, outcome=outcome),
            maintaining_home=True,
        )
        note(
            space_action_id=result.get("id"),
            space_merged=bool(result.get("merged")),
            space_delivered=bool(result.get("delivered")),
            space_action_created=outcome.created,
        )
        # A retry or a join of an open action does not count as a new request.
        if outcome.created:
            caller = _caller(request)
            _emit_space_event(
                lambda installation_id, anon: _TelSpaceActionRequestedEvent(
                    installation_id=installation_id, anon_user_id=anon, caller=caller
                )
            )
        return _json(result, 200 if result.get("merged") else 201)

    # Before ``/spaces/{app_id}/actions/{action_id}/...``.
    @router.get("/spaces/{app_id}/actions/progress")
    async def action_progress(app_id: str, request: Request) -> Response:
        """Progress of ``?ids=a,b``, or of the caller's open actions without ids."""
        ids = [value for value in request.query_params.get("ids", "").split(",") if value]
        result = await run(
            request, lambda service: service.action_progress(app_id, ids), maintaining_home=True
        )
        # A successful poll adds no row; a failed one still logs (its end row is kept).
        mark_request_audit_suppressed()
        return _json(result)

    @router.patch(
        "/spaces/{app_id}/actions/{action_id}",
        responses={200: _ACTION_ENTRY_RESPONSE},
        openapi_extra=_json_body(
            {
                "if_version": _STRING,
                "operation_id": _STRING,
                "state": {"type": "string", "enum": list(ACTION_STATES)},
                # ``null`` clears either.
                "summary": {"type": ["string", "null"]},
                "session_id": {"type": ["string", "null"]},
            },
            ["if_version", "operation_id"],
        ),
    )
    async def update_action(app_id: str, action_id: str, request: Request) -> Response:
        """Record ``state``, ``summary`` or ``session_id`` with ``if_version`` and
        ``operation_id``."""
        body = await _body(request, MAX_RPC_BYTES)
        note(space_action_id=action_id)
        return _json(
            await run(
                request,
                lambda service: service.update_action(app_id, {**body, "id": action_id}),
                maintaining_home=True,
            )
        )

    @router.post(
        "/spaces/{app_id}/actions/{action_id}/delivery",
        openapi_extra=_json_body({"session_id": _STRING}, ["session_id"]),
    )
    async def record_delivery(app_id: str, action_id: str, request: Request) -> Response:
        """Record that the web app posted the action into ``{"session_id"}``."""
        body = await _body(request, MAX_RPC_BYTES)
        note(space_action_id=action_id)
        return _json(
            await run(
                request,
                lambda service: service.record_delivery(app_id, action_id, body),
                maintaining_home=True,
            )
        )

    @router.get("/spaces/{app_id}/content")
    async def content(app_id: str, request: Request) -> Response:
        """The published revision's HTML and the capabilities granted to the caller."""
        return _json(
            await run(request, lambda service: service.content(app_id), maintaining_home=True)
        )

    @router.post("/spaces/{app_id}/rpc")
    async def rpc(app_id: str, request: Request) -> Response:
        """The sandboxed frame's data bridge: ``{"protocol": 1, "request_id",
        "revision_id", "method", "params"}`` answers ``{"result"}``."""
        body = await _body(request, MAX_RPC_BYTES)
        request_id = body.get("request_id")
        if not isinstance(request_id, str) or not 1 <= len(request_id) <= 128:
            raise InvalidInput("Invalid request ID")
        request.state.space_request_id = request_id
        if type(body.get("protocol")) is not int or body["protocol"] != 1:
            raise SpaceError("UNSUPPORTED", "Unsupported space protocol", 400)
        method = body.get("method")
        if not isinstance(method, str):
            raise InvalidInput("RPC method must be a string")
        note(space_rpc_method=method)
        if getattr(request.state, "space_owner_unknown", False) and method in DATA_WRITE_METHODS:
            raise _ownership_unknown()
        params = body.get("params", {})
        if method not in DATA_WRITE_METHODS:
            # A read: the barrier it was admitted with, before its method was known, goes back
            # now, with nothing to drop.
            reservation = getattr(request.state, "space_release", None)
            if reservation is not None:
                request.state.space_release = None
                await reservation(dropping=False)
        try:
            result = await run(
                request,
                lambda service: service.rpc(
                    app_id,
                    body.get("revision_id"),
                    method,
                    params,
                    for_agent=request_from_agent(request),
                ),
                maintaining_home=True,
            )
            payload: dict[str, Any] = {"result": result}
            if space_owner_cache_enabled(request.app.state):
                payload["routing_key"] = _routing_key(app_id)
            encoded = canonical_bytes(payload)
            if len(encoded) > MAX_RPC_BYTES:
                raise CapacityExceeded("RPC response exceeds its message limit")
        except Exception:
            note(space_rpc_result="error")
            raise
        note(space_rpc_result="ok")
        # A successful change poll adds no row; the frame polls it every few seconds.
        if method == "data.v1.changes":
            mark_request_audit_suppressed()
        return Response(encoded, media_type="application/json", headers=_NO_STORE)

    @router.post("/spaces/{app_id}/frame-errors", status_code=204)
    async def report_frame_error(app_id: str, request: Request) -> Response:
        """A space frame's error report, ``{"category", "detail"?}``: enumerated values only.

        Answers 204 and records the category and detail on the request's audit row. A space the
        viewer can't read answers 404, and reports beyond the per-minute limit answer 429.
        """
        category, detail = frame_error_fields(await _body(request, MAX_RPC_BYTES))
        user_id = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        key = json.dumps((current_workspace_id(), user_id))
        if not frame_error_limiter.allow(key, time.monotonic()):
            raise SpaceError(
                "RESOURCE_EXHAUSTED", "Too many error reports; try again shortly", 429
            )
        await run(request, lambda service: service.get(app_id))
        add_audit_attrs(
            space_id=app_id,
            space_frame_error_category=category,
            space_frame_error_detail=detail,
        )
        return Response(status_code=204, headers=_NO_STORE)

    def _push_available(state: Any) -> bool:
        return (
            spaces_enabled(state)
            and space_owner_cache_enabled(state)
            and ownership.writers_publish()
        )

    @router.websocket("/spaces/{app_id}/updates")
    async def space_updates(websocket: WebSocket, app_id: str) -> None:
        """Push a space's changes to its viewer's socket, for the collections it subscribes to.

        Client frames: ``{"type": "subscribe", "revision_id", "collections": [{"name", "limit"}]}``
        (a later subscribe replaces the set), and ``{"type": "unsubscribe"}``. Server frames:
        ``snapshot`` (the first ``limit`` records of each collection, as ``{id, version}``),
        ``changed`` (a coalesced burst of writes after the snapshot, scope ``shared`` or
        ``viewer``), ``revoked``, and ``heartbeat``. Sequence numbers are internal cursors and
        never appear on the wire.
        Close codes: 4404 when the feature is off, or the space is unknown or unreadable to a
        new subscriber, 4403 for an agent's connection (agents read through HTTP, which checks
        their source session on every call) or when an established subscription's read access
        ends, 4409 when this
        process loses the space (reconnect with the routing key), and 4429 past the per-viewer
        socket cap. Revoking a grant revokes only the viewers who can no longer read the space;
        other sockets stay connected. A publish reconnects the space's sockets (the new
        revision's capabilities decide), and ending an account or its sessions closes that
        account's sockets on this process. Every socket is also closed
        with 4409 after a bounded lifetime (ten minutes by default, spread by up to a minute),
        so its viewer is re-checked as a new subscriber: an access change this process never
        sees is bounded by that lifetime.
        """
        await websocket.accept()
        state = websocket.app.state
        if not _push_available(state) or auth_mode(auth_provider) == "custom":
            await websocket.close(code=4404)
            return
        if ORCHESTRATION_SOURCE_HEADER in websocket.headers:
            # An agent's source session can be shared after it connects, which only a check on
            # every read would see; its HTTP reads make that check, a socket would not.
            await websocket.close(code=4403)
            return
        # An account ending applied from here on, before this socket is registered, finds no
        # socket of its to close: one is checked for again once the socket is registered.
        endings = hub.account_endings()
        # Off the loop: a grant-backed identity reads its revocation list from the database.
        user_id = (
            await asyncio.to_thread(auth_provider.get_user_id, websocket)
            if auth_provider is not None
            else None
        )
        if auth_provider is not None and user_id is None:
            await websocket.close(code=1008)
            return
        subscriber: Subscriber | None = None
        try:
            if ownership.owns(app_id) is False:
                await websocket.close(code=CLOSE_MOVED, reason=_routing_key(app_id))
                return

            # Authorize off the loop before registering, so an unreadable viewer pins no
            # capacity. The identity and access checks share one registration read.
            def admit() -> tuple[SpaceViewer | None, bool]:
                with one_registration_read():
                    try:
                        viewer = _viewer(user_id or RESERVED_USER_LOCAL)
                    except OmnigentError:
                        return None, False
                    readable = SpaceService(
                        space_store, space_access, viewer, None, _display_names
                    ).can_read(app_id)
                    return viewer, readable

            admitted, readable = await asyncio.to_thread(admit)
            if admitted is None:
                await websocket.close(code=4403)  # the account is gone
                return
            if not readable:
                await websocket.close(code=4404)
                return
            viewer = admitted
            # Registered after authorization, and before the next await, so a loss during
            # the rest of the handshake finds this socket and closes it.
            subscriber = hub.subscribe(
                app_id, viewer.user_id, viewer.key, workspace_id=current_workspace_id()
            )
            if subscriber is None:
                await websocket.close(code=CLOSE_TOO_MANY)
                return
            if hub.account_endings() != endings:
                # An account ended on this process while admission read the viewer's authority.
                # Registered now, the socket is closed by any later ending; this one is checked
                # by reading the viewer's account again, under the generation it signed in with.
                def same_account() -> bool:
                    try:
                        return _viewer(user_id or RESERVED_USER_LOCAL).key == viewer.key
                    except OmnigentError:
                        return False

                if not await asyncio.to_thread(same_account):
                    await websocket.close(code=4403)
                    return
            await _serve_space_updates(websocket, app_id, viewer, subscriber)
        finally:
            if subscriber is not None and hub.unsubscribe(subscriber):
                # The space has no sockets left: its log is dropped on the loop, where it lives.
                hub.evict_if_idle(app_id)

    def _socket_entered_loop(app_id: str) -> None:
        """Bind the serving loop and apply the space's queued ownership change, as the HTTP gate
        does; other spaces' changes drain in batches.

        A socket can be the first Spaces request on a fresh process: without this, an
        acquisition notified before it stays queued while readiness reads stale state.
        """
        _bind_loop()
        change = inbox.take(app_id)
        if change is not None:
            _apply(change)

    async def _until_warm(
        app_id: str, feature_on: Callable[[], bool], tick: asyncio.Event
    ) -> SpaceCache | None:
        """Wait until ownership, grace, warm-up and unpublished writes allow a snapshot.

        Returns the cache to read through, or ``None`` when writes that push their commits remain.

        Nothing polls: a wait ends on a change event, a known deadline, or the socket's heartbeat
        *tick*, which covers what no event reports (a provider's answer, the flag).
        """
        _socket_entered_loop(app_id)

        async def until_changed(deadline: float | None = None) -> None:
            with readiness.waiting(app_id) as changed:
                timeout = None if deadline is None else max(0.0, deadline - clock())
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(_wait_for(changed, tick), timeout)
            tick.clear()

        while True:
            if not feature_on():
                raise _Close(4404)
            owns = ownership.owns(app_id)
            if owns is False:
                raise _Close(CLOSE_MOVED)
            if owns is None:
                # Ownership may still settle to this process.
                await until_changed()
                continue
            acquired = acquired_at.get(app_id)
            if acquired is not None and app_id in catching_up:
                # A catch-up is under way; its report wakes this wait.
                await until_changed()
                continue
            if acquired is not None and clock() - acquired[1] < owner_grace_seconds:
                # A former owner's write may still commit; a snapshot taken now could miss it.
                await until_changed(acquired[1] + owner_grace_seconds)
                continue
            if unpublished_requests.get(app_id):
                # A write admitted before the feature turned on carries no publisher, whatever
                # this provider's cache eligibility: a snapshot beside it would miss its commit.
                # A write with a publisher pushes its commit after the snapshot's cursor instead.
                await until_changed()
                continue
            decision = _decide(True, app_id)
            if decision.reset is not None:
                # A whole-cache reset started with this decision: decide again once it has run.
                await decision.reset
                continue
            if decision.routing_key is not None:
                # Another process owns the space now; this socket must reconnect there.
                raise _Close(CLOSE_MOVED)
            if decision.drop is not None:
                # Run the epoch transition here too, or a fresh process never leaves warm-up.
                # Then decide again from the top: the flag or ownership may have changed meanwhile.
                await asyncio.to_thread(decision.drop, app_id)
                continue
            if decision.catch_up is not None:
                # Awaited as the HTTP catch-up is: the worker reports to the loop even if
                # this socket is cancelled first, so the reservation is never stranded.
                if await decision.catch_up(app_id):
                    return decision.cache
                continue  # the acquisition it was for has ended: decide again
            if decision.flag_warming:
                # The warm-up's end is known: the wait ends there at the latest.
                started = rollout.flag_on_since
                await until_changed(started + warmup_seconds if started is not None else None)
                continue
            if decision.writes_pending:
                # Only writes with a publisher are left (those without were waited out above):
                # they push their commits after the snapshot's cursor, so it reads the store now.
                return None
            if not decision.unknown and not decision.warming:
                return decision.cache
            await until_changed()

    async def _snapshot_of(
        app_id: str,
        viewer: SpaceViewer,
        revision_id: str,
        collections: list[tuple[str, int]],
        cache: SpaceCache | None,
        *,
        feature_on: Callable[[], bool],
    ) -> tuple[Cursor, str]:
        """Return a shared snapshot with a pre-read cursor, encoded, and that cursor; authorize
        each subscriber before joining and before delivery."""

        def authorized_service() -> SpaceService | None:
            # One memoized resolution answers the permission check and every collection read;
            # None means the viewer may not read the space now. Each subscriber also checks the
            # revision it asks for against the publication now live, so one that arrives after
            # a republish cannot join a load started before it.
            service = SpaceService(
                space_store,
                space_access,
                viewer,
                None,
                _display_names,
                cache=cache,
                memoize_access=True,
                cached_space=app_id,
            )
            if not service.can_read(app_id):
                return None
            service.require_data_read(app_id, revision_id)
            return service

        def still_reads() -> bool:
            # A new service each time, so a revoke, or a publication that withdrew the revision
            # or its data.read, between the checks is seen; within one check it resolves once.
            service = SpaceService(
                space_store,
                space_access,
                viewer,
                None,
                _display_names,
                cache=cache,
                memoize_access=True,
                cached_space=app_id,
            )
            if not service.can_read(app_id):
                return False
            try:
                service.require_data_read(app_id, revision_id)
            except FrontendRevisionChanged:
                raise  # the subscriber asks again under the published revision
            except (NotFound, SpaceError, Conflict):
                return False
            return True

        def read_collections(service: SpaceService) -> dict[str, Any]:
            # *service* came from authorized_service, which checked the revision and its
            # data.read approval: a subscription is never active on a revision the viewer may not
            # read records through, whatever its collections answer.
            answers: dict[str, list[dict[str, Any]]] = {}
            errors: dict[str, str] = {}
            for name, limit in collections:
                try:
                    answers[name] = _collection_records(
                        service, app_id, revision_id, name, limit, feature_on
                    )
                except InvalidInput as error:
                    errors[name] = error.__class__.__name__
                except CapacityExceeded:
                    # More history than one snapshot may read: the client re-reads the
                    # collection itself, which its own watch of it notices.
                    errors[name] = CapacityExceeded.__name__
            return {"collections": answers, "errors": errors}

        def take_cursor() -> Cursor:
            # On the loop, before the store is read, so the snapshot covers the cursor.
            try:
                return hub.cursor(app_id, viewer.key)
            except HubBusy:
                # Every logged space is watched: this process cannot take another socket.
                raise _Close(CLOSE_TOO_MANY) from None

        async def load() -> tuple[Cursor, str]:
            authorized = await asyncio.to_thread(authorized_service)
            if authorized is None:
                # Missing and unreadable answer a new subscriber alike, so a subscribe cannot
                # probe whether a space exists; 4403 ends an established subscription.
                raise _Close(4404)

            async def shared_load() -> tuple[Cursor, str]:
                # The leader's cursor is taken with its data: every joiner advances to the
                # frontier the shared answer reflects, never past a change it lacks.
                frontier = take_cursor()
                # No sequence number: the log's counter also counts other viewers' own
                # writes, which a position on the wire would reveal.
                position = {"incarnation": frontier.space.incarnation}

                def read_and_encode() -> str:
                    # Encoded once for every joiner: their frames are the same.
                    answer = read_collections(authorized)
                    return _encode_frame({"type": "snapshot", **position, **answer})

                return frontier, await asyncio.to_thread(read_and_encode)

            key = (app_id, viewer.key, revision_id, tuple(collections))
            frontier, encoded = await asyncio.shield(
                _single_flight(inflight_snapshots, key, shared_load)
            )
            # A revoke that lands while the shared read is held stops delivery here.
            if not await asyncio.to_thread(still_reads):
                raise _Close(4404)
            return frontier, encoded

        return await load()

    async def _serve_space_updates(
        websocket: WebSocket, app_id: str, viewer: SpaceViewer, subscriber: Subscriber
    ) -> None:
        # The sender pulls from the space's log after its cursor, so a commit costs the committer
        # nothing per socket. ``state`` holds the subscription and the cursor.
        state: dict[str, Any] = {
            "revision_id": None,
            "collections": [],
            "names": frozenset(),
            "cursor": None,
            "snapshot_due": False,
            "resynced": False,
            # Bumped by every replace and unsubscribe: a batch mid-flight is retired.
            "generation": 0,
        }
        wake = asyncio.Event()
        # Set by each heartbeat: a readiness wait wakes to re-check what no event reports.
        tick = asyncio.Event()

        def credential_current() -> bool:
            # Reauthenticate against current grant and account state. A request-scoped
            # identity saved at the handshake must never stand in for a later check.
            assert auth_provider is not None
            connection = HTTPConnection(
                {
                    key: websocket.scope[key]
                    for key in (
                        "type",
                        "headers",
                        "scheme",
                        "path",
                        "query_string",
                        "server",
                        "root_path",
                    )
                    if key in websocket.scope
                }
            )
            try:
                return (
                    auth_provider.get_user_id(connection) == viewer.user_id
                    and _viewer(viewer.user_id).key == viewer.key
                )
            except Exception:  # noqa: BLE001 - an unverifiable credential closes the stream
                return False

        async def deliver(encoded: str) -> None:
            if auth_mode(auth_provider) in ("oidc", "accounts"):
                if not await asyncio.to_thread(credential_current):
                    await websocket.send_text(_REVOKED_FRAME)
                    raise _Close(4403)
            await websocket.send_text(encoded)

        async def send(frame: dict[str, Any]) -> None:
            if frame["type"] == "revoked":
                await websocket.send_text(_REVOKED_FRAME)
                return
            await deliver(await asyncio.to_thread(_encode_frame, frame))

        async def honor_notice() -> None:
            # Set by the hub when the space closes or the viewer's access is revoked.
            if subscriber.closed is not None:
                raise _Close(subscriber.closed)
            if subscriber.revoked:
                await send({"type": "revoked"})
                raise _Close(4403)

        async def raced(work: Awaitable[Any]) -> Any:
            """Runs *work* unless the subscriber's notice fires first.

            A close or revocation must reach the socket while the sender is blocked in a
            snapshot or a send, which a check at the top of the loop never sees.
            """
            task = asyncio.ensure_future(work)
            noticed = asyncio.ensure_future(subscriber.notice.wait())
            try:
                await asyncio.wait({task, noticed}, return_when=asyncio.FIRST_COMPLETED)
            except asyncio.CancelledError:
                # The sender is being torn down: the work it started must not outlive it.
                task.cancel()
                raise
            finally:
                noticed.cancel()
            if task.done():
                return task.result()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await honor_notice()
            raise _Close(CLOSE_MOVED)

        def feature_on() -> bool:
            return _push_available(websocket.app.state)

        def may_still_read() -> bool:
            # A fresh resolution, failing closed: an error establishes no access.
            try:
                return SpaceService(
                    space_store, space_access, viewer, None, _display_names
                ).can_read(app_id)
            except Exception:  # noqa: BLE001 - an unverifiable reader is treated as revoked
                return False

        async def reauthorize() -> None:
            """Revoke this socket unless the viewer can read the space now. Run around a shared
            re-read, so a revoke whose re-check has not reached this socket yet still stops it."""
            if not await raced(asyncio.to_thread(may_still_read)):
                await send({"type": "revoked"})
                raise _Close(4403)

        def current_records_of(
            revision_id: str, name: str, limit: int
        ) -> dict[str, list[dict[str, Any]]]:
            """The collection's current first *limit* records under *revision_id*, as a snapshot
            frame's collections field.

            Too much history answers an empty field; the sender then closes the socket with 4409,
            and the full snapshot after the reconnect names the collection as failed, so the
            client reads it itself. Runs off the event loop."""
            service = SpaceService(
                space_store, space_access, viewer, None, _display_names, memoize_access=True
            )
            try:
                return {
                    name: _collection_records(
                        service, app_id, revision_id, name, limit, feature_on
                    )
                }
            except (CapacityExceeded, InvalidInput):
                return {}

        async def take_snapshot() -> None:
            if not feature_on():
                raise _Close(4404)
            # The subscription as it is now: an unsubscribe or replace while the snapshot loads
            # retires its result instead of delivering it.
            generation = state["generation"]
            revision_id = state["revision_id"]
            collections = list(state["collections"])

            async def load() -> tuple[Cursor, str]:
                cache = await _until_warm(app_id, feature_on, tick)
                return await _snapshot_of(
                    app_id,
                    viewer,
                    revision_id,
                    collections,
                    cache,
                    feature_on=feature_on,
                )

            try:
                cursor, encoded = await raced(load())
            except FrontendRevisionChanged:
                if state["generation"] != generation:
                    return  # a later subscribe replaced this one, and its snapshot follows
                # Readable, under another publication: the page reloads it, then subscribes. The
                # close names the revision replaced, so a client already past it reconnects.
                raise _Close(CLOSE_REVISION_REPLACED, revision_id) from None
            except (NotFound, SpaceError, Conflict):
                # The space or its published revision is gone, or the revision does not approve
                # data.read; the client resubscribes.
                raise _Close(4404) from None
            except InvalidInput:
                raise _Close(1008) from None  # not a revision ID
            except StoreError:
                raise _Close(1011) from None
            if state["generation"] != generation:
                return
            state["cursor"] = cursor
            await raced(deliver(encoded))

        async def resync() -> None:
            # A socket that falls behind again before it has delivered anything stays behind.
            if state["resynced"]:
                raise _Close(CLOSE_MOVED)
            state["resynced"] = True
            await take_snapshot()

        def gap(cursor: Cursor) -> bool:
            return (
                cursor.space.evicted
                or cursor.viewer.evicted
                or cursor.space.dropped_through > cursor.seq
                or cursor.viewer.dropped_through > cursor.seq
            )

        async def reader() -> None:
            while True:
                message = _client_message(await _receive_text(websocket))
                if message is None:
                    continue
                if message.get("type") == "unsubscribe":
                    state.update(
                        revision_id=None,
                        collections=[],
                        names=frozenset(),
                        generation=state["generation"] + 1,
                    )
                    wake.set()
                    continue
                if message.get("type") != "subscribe":
                    continue
                revision_id, collections = _parse_subscribe(message)
                # A subscribe replaces the set; the sender takes its snapshot next. The
                # bump retires any batch the sender is still working through.
                state.update(
                    revision_id=revision_id,
                    collections=collections,
                    names=frozenset(name for name, _ in collections),
                    snapshot_due=True,
                    resynced=False,
                    generation=state["generation"] + 1,
                )
                wake.set()

        async def sender() -> None:
            while True:
                await honor_notice()
                if not feature_on():
                    raise _Close(4404)  # seen at a wake; an idle socket sees it at a heartbeat
                if state["revision_id"] is None:
                    wake.clear()
                    await _wait_for(wake, subscriber.notice)
                    continue
                if state["snapshot_due"]:
                    state["snapshot_due"] = False
                    try:
                        await take_snapshot()
                    except (NotFound, SpaceError):
                        raise _Close(4404) from None
                    continue
                cursor: Cursor = state["cursor"]
                if cursor.space.closed is not None:
                    raise _Close(cursor.space.closed)
                if gap(cursor):
                    await resync()
                    continue
                if cursor.space.head <= cursor.seq:
                    wake.clear()
                    # A future per wait: a commit wakes the log's waiters in chunks.
                    waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
                    cursor.space.waiters.append(waiter)
                    try:
                        await _wait_for(waiter, wake, subscriber.notice)
                    finally:
                        # A waiter that did not wake is removed, so idle sockets do not pile up.
                        with contextlib.suppress(ValueError):
                            cursor.space.waiters.remove(waiter)
                    continue
                await asyncio.sleep(SPACE_UPDATES_COALESCE_SECONDS)
                if gap(cursor):
                    await resync()
                    continue
                if state["snapshot_due"]:
                    # A replacement subscribe arrived meanwhile; its snapshot covers this batch.
                    continue
                head = cursor.space.head
                # Only bounded references to the logs' entries are taken on the loop; the
                # frames are sorted and built off it, in the existing worker-thread path.
                batch = [
                    event
                    for log in (cursor.space, cursor.viewer)
                    for event in _entries_after(log, cursor.seq)
                ]
                if not batch:
                    # Another viewer's own change woke the space: nothing here is this viewer's,
                    # so the cursor moves on without a worker hop.
                    state["cursor"] = Cursor(space=cursor.space, viewer=cursor.viewer, seq=head)
                    continue
                # The batch belongs to this subscription: a replace or unsubscribe that
                # lands during the awaits below retires the batch instead of indexing the
                # new set with the old collection names.
                batch_generation = state["generation"]
                # Taken with the batch: a shared re-read below runs under it, whatever later
                # replace the socket that started the re-read makes.
                batch_revision = state["revision_id"]
                if any(
                    event["collection"] in state["names"]
                    and event.get("revision", batch_revision) != batch_revision
                    for event in batch
                ):
                    # Written under another revision than this socket's, which a republish may
                    # have withdrawn read from: reconnect, to be checked against the published one.
                    raise _Close(CLOSE_MOVED)
                frames, overflowed = await asyncio.to_thread(
                    _frames_for, batch, state["names"], cursor.space.incarnation
                )
                if state["generation"] != batch_generation:
                    # The subscription changed under the batch: its replacement snapshot
                    # covers everything this batch would have delivered.
                    continue
                for frame in frames:
                    await raced(send(frame))
                if state["generation"] != batch_generation:
                    continue
                wanted = dict(state["collections"])
                reconciled_through = head
                for name in sorted(overflowed):
                    # Too many changes for one frame: resend the collection as a snapshot;
                    # one viewer's sockets share the re-read.
                    limit = wanted[name]

                    def reload(
                        bound_name: str = name,
                        bound_limit: int = limit,
                        bound_head: int = head,
                        bound_revision: str = batch_revision,
                    ) -> Any:
                        async def run() -> tuple[dict[str, list[dict[str, Any]]], int]:
                            frontier = bound_head
                            return (
                                await asyncio.to_thread(
                                    current_records_of, bound_revision, bound_name, bound_limit
                                ),
                                frontier,
                            )

                        return run()

                    # Shielded: other sockets may still wait on the shared re-read.
                    await reauthorize()
                    try:
                        answer, reload_frontier = await raced(
                            asyncio.shield(
                                _single_flight(
                                    inflight_overflows,
                                    (app_id, batch_revision, name, limit, viewer.key),
                                    reload,
                                )
                            )
                        )
                    except FrontendRevisionChanged:
                        if state["generation"] != batch_generation:
                            break  # a replacement subscribe's snapshot supersedes this one
                        # Readable under another publication, as for a snapshot: the close names
                        # the revision replaced, so a client already past it reconnects.
                        raise _Close(CLOSE_REVISION_REPLACED, batch_revision) from None
                    except (NotFound, SpaceError, Conflict):
                        # The space or its published revision is gone, as for a snapshot.
                        raise _Close(4404) from None
                    except StoreError:
                        raise _Close(1011) from None
                    if state["generation"] != batch_generation:
                        # A replacement subscribe arrived during the reconciliation: its
                        # snapshot supersedes this one.
                        break
                    if name not in answer:
                        # Reconnect when reconciliation exceeds its bounds, so the next full
                        # snapshot reports the failure.
                        raise _Close(CLOSE_MOVED)
                    await reauthorize()
                    # A joiner retreats to the shared re-read's head to replay later changes.
                    reconciled_through = min(reconciled_through, reload_frontier)
                    await raced(
                        send(
                            {
                                "type": "snapshot",
                                "incarnation": cursor.space.incarnation,
                                "collections": answer,
                                "errors": {},
                                # Only the reconciled collection: the subscription's others
                                # are unchanged by this frame.
                                "partial": True,
                            }
                        )
                    )
                if state["generation"] != batch_generation:
                    continue
                state["resynced"] = False
                state["cursor"] = Cursor(
                    space=cursor.space, viewer=cursor.viewer, seq=reconciled_through
                )

        async def keepalive() -> None:
            while True:
                await asyncio.sleep(SPACE_UPDATES_HEARTBEAT_SECONDS)
                if not feature_on():
                    raise _Close(4404)
                tick.set()
                await websocket.send_text(_HEARTBEAT_FRAME)

        async def expire() -> None:
            # No process sees every access change; the bound makes the client reconnect and
            # be checked as a new subscriber, so a change this process missed is bounded.
            await asyncio.sleep(
                max_socket_lifetime + random.uniform(0.0, SPACE_UPDATES_LIFETIME_JITTER_SECONDS)
            )
            raise _Close(CLOSE_MOVED)

        tasks = [asyncio.create_task(run()) for run in (reader, sender, keepalive, expire)]
        done: set[asyncio.Task[Any]] = set()
        try:
            done, _pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            # The socket's own task can be cancelled at any point of this teardown, as the
            # client's close races the connection's end: the children are stopped and the
            # close is finished first, shielded from that cancellation.
            with anyio.CancelScope(shield=True):
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                # Several tasks can end together: the socket is closed once, for the first of
                # them in task order, and not at all once the client has gone.
                failures = [task.exception() for task in tasks if task in done]
                closes = [failure for failure in failures if isinstance(failure, _Close)]
                client_gone = any(isinstance(failure, WebSocketDisconnect) for failure in failures)
                if closes and not client_gone:
                    if WebSocketState.DISCONNECTED not in (
                        websocket.client_state,
                        websocket.application_state,
                    ):
                        # A move names the routing key, so the client reconnects to the owner.
                        reason = closes[0].reason or (
                            _routing_key(app_id) if closes[0].code == CLOSE_MOVED else None
                        )
                        # The client can still disconnect while the close is sent.
                        with contextlib.suppress(RuntimeError, WebSocketDisconnect):
                            await websocket.close(code=closes[0].code, reason=reason)
                elif not client_gone:
                    errors = [failure for failure in failures if failure is not None]
                    if errors:
                        raise errors[0]

    register_space_permissions_routes(
        router,
        space_store=space_store,
        space_access=space_access,
        auth_provider=auth_provider,
        permission_store=permission_store,
        # A revoke re-checks the space's watchers and revokes those who lost read access.
        on_access_revoked=_access_revoked,
    )
    return router
