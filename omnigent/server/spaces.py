"""The ``/v1/spaces`` routes: spaces, their revisions, records, comments and actions.

Every route answers 404 before reading its body unless the server enables the
``spaces`` release feature and has a space store. Each request builds a
:class:`~omnigent.spaces.service.SpaceService` for the caller, who in
single-user mode is the local user. Agents reach these routes through the
runner's ``sys_space_*`` tools as the session's owner; an agent's call, read or
write, from a session shared with edit access is refused, as for memory.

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
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from starlette.responses import JSONResponse, Response

from omnigent.db.db_models import current_workspace_id
from omnigent.debug_logging import add_audit_attrs, mark_request_audit_suppressed
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.inner._subprocess_lifecycle import to_thread_joined
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.server.auth import LEVEL_READ, RESERVED_USER_LOCAL, AuthProvider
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
    require_named_source_private,
    require_owned_session,
)
from omnigent.spaces.access import (
    SpaceAccess,
    workspace_registration,
)
from omnigent.spaces.actions import ACTION_STATES
from omnigent.spaces.constraints import ConstraintViolation
from omnigent.spaces.documents import WriteOutcome
from omnigent.spaces.frame_errors import ReportRateLimiter, frame_error_fields
from omnigent.spaces.ownership import SingleProcessOwnership, SpaceOwnership
from omnigent.spaces.progress import SessionStateReader
from omnigent.spaces.service import (
    DATA_WRITE_METHODS,
    SpaceError,
    SpaceService,
    SpaceViewer,
    canonical_bytes,
)
from omnigent.spaces.telemetry import note
from omnigent.stores import ConversationStore
from omnigent.stores.permission_store import PermissionStore
from omnigent.stores.space_store import (
    Busy,
    CapacityExceeded,
    Conflict,
    CorruptData,
    InvalidInput,
    NotFound,
    SpaceStore,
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
from omnigent.util.uuid import InvalidUuidError, uuid_to_bytes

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
    # The grace period is over: the space's cache is reset and caught up before this request.
    catch_up: Callable[[str], Awaitable[bool]] | None = None
    # A whole-cache reset started with this decision, awaited before the request.
    reset: Awaitable[None] | None = None
    # With catch_up: the tracker a request uses if the catch-up finds ownership has moved.
    fallback_track: Callable[[str], Callable[..., Awaitable[None]]] | None = None
    # With catch_up: re-admits a request under the acquisition now held, as (generation, stamp);
    # the generation is None once the space is lost.
    fallback_generation: Callable[[str], tuple[int | None, int]] | None = None


def _no_owner_gate(request: Request, space_id: str | None) -> _OwnerDecision:  # noqa: ARG001
    return _OwnerDecision()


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


def viewer_can_read_session(
    user_id: str,
    session_id: str,
    permission_store: PermissionStore | None,
    conversation_store: ConversationStore,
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
            user_id, session_id, LEVEL_READ, permission_store, conversation_store
        )
    except (OmnigentError, ValueError):
        return False


def _caller(request: Request) -> str:
    """``agent`` for a call from an agent's runner, else ``viewer``."""
    return "agent" if ORCHESTRATION_SOURCE_HEADER in request.headers else "viewer"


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
    owner_cache_max_age_seconds: float | None = None,
    owner_cache_single_process: bool = False,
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
            return _OwnerDecision(drop=dropping, watched=owner_cache, warming=True)
        if uncached_requests.get(space_id):
            # An uncached request may have a commit this cache has not yet dropped: admit nothing.
            return _OwnerDecision(drop=dropping, watched=owner_cache)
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
        # Count writes even while disabled: an in-flight write bars cached serving after enable.
        if decision.cache is None and decision.routing_key is None and space_id:
            decision = replace(decision, track=_track_uncached)
            _reserve(request, decision.track, space_id)
        return decision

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
        # Spaces belong to the account's registration, which a password change keeps. A
        # database read, so it runs in the request's worker thread.
        # Scoped to the request's workspace, so the same user ID in another workspace is
        # someone else.
        raw = (
            permission_store.account_registrations([user_id]).get(user_id)
            if permission_store is not None
            else None
        )
        if (
            raw is None
            and permission_store is not None
            and (
                user_id in permission_store.outlived_accounts([user_id])
                or user_id in permission_store.deleted_accounts([user_id])
            )
        ):
            # The account this request authenticated as is gone (deleted, or its name
            # registered again since). Its writes would land where no cleanup looks, or
            # under the new account: refused, before the workspace names a fallback. A live
            # account without a registration (activated from a sharing placeholder) is
            # still itself, and goes on with none, like an SSO identity.
            raise OmnigentError(
                "This account was deleted; sign in again", code=ErrorCode.UNAUTHORIZED
            )
        registration = workspace_registration(raw)
        return SpaceViewer(user_id, registration)

    def _sessions(user_id: str) -> SessionStateReader:
        def can_read(session_id: str) -> bool:
            return viewer_can_read_session(
                user_id,
                session_id,
                None if auth_provider is None else permission_store,
                conversation_store,
            )

        def can_take_actions(session_id: str) -> bool:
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
                )
            except (OmnigentError, ValueError):
                return False
            return True

        owned_by = None if auth_provider is None else user_id
        return SessionStateReader(conversation_store, can_read, owned_by, can_take_actions)

    def _display_names(user_ids: Sequence[str]) -> dict[str, str]:
        if permission_store is None:
            return {user_id: user_id for user_id in user_ids}
        return display_names_or_ids(permission_store, user_ids)

    async def run(request: Request, operation: Callable[[SpaceService], Any]) -> Any:
        user_id = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        # The one space the request was admitted for: its cache and fence are that space's.
        app_id = request.path_params.get("app_id")
        cache: SpaceCache | None = (
            getattr(request.state, "space_owner_cache", None) if app_id is not None else None
        )

        def call() -> Any:
            viewer = _viewer(user_id)
            # An agent's call, read or write, must come from the caller's own private
            # session: a collaborator on a shared session must not read the owner's
            # spaces through the owner's agent, as with memory.
            require_named_source_private(
                request,
                None if auth_provider is None else viewer.user_id,
                conversation_store,
                permission_store,
                owner_private=True,
            )
            _bind_agent_source_session(request)
            service = SpaceService(
                space_store,
                space_access,
                viewer,
                _sessions(viewer.user_id),
                _display_names,
                cache=cache,
                on_repair=owner_cache.drop_space,
                on_gone=owner_cache.drop_space,
                cached_space=app_id,
                on_created=owner_cache.drop_space,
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
            {"name": _STRING, "description": _STRING, "as_template": {"type": "boolean"}},
            ["name"],
        ),
    )
    async def create_space(request: Request) -> Response:
        """Create a private space from ``{"name", "description"?, "as_template"?}``; answers the
        space with 201.

        A ``description`` is the build the viewer means to start: the space is an unbuilt
        draft, listed as one until a session builds it (see ``draft`` on the space). With
        ``as_template`` true, the space is a template from the start, and stays one.
        """
        body = await _body(request)
        result = await run(
            request,
            lambda service: service.create(
                body.get("name"), body.get("description"), body.get("as_template", False)
            ),
        )
        draft = result.get("draft")
        note(space_id=result.get("id"), space_draft=draft is not None)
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
        note(space_id=result.get("id"))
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
        return _json(
            await run(request, lambda service: service.link_session(app_id, session_id, body))
        )

    @router.get("/spaces/{app_id}")
    async def get_space(app_id: str, request: Request) -> Response:
        """One space with the caller's ``permissions``, and its ``routing_key`` when the
        owner cache is on."""
        value = await run(request, lambda service: service.get(app_id))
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
        note(space_id=result.get("id"))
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
        return _json(await run(request, lambda service: service.set_share_mode(app_id, body)))

    @router.get("/spaces/{app_id}/session/status")
    async def space_session_status(app_id: str, request: Request) -> Response:
        """Whether the caller's space session and the sessions it started are working."""
        return _json(await run(request, lambda service: service.space_session_status(app_id)))

    @router.post("/spaces/{app_id}/revisions", status_code=201)
    async def create_revision(app_id: str, request: Request) -> Response:
        """Upload an immutable revision; answers ``{"id"}`` with 201."""
        body = await _body(request)
        result = await run(request, lambda service: service.create_revision(app_id, body))
        return _json(result, 201)

    @router.get("/spaces/{app_id}/revisions/{revision_id}")
    async def get_revision(app_id: str, revision_id: str, request: Request) -> Response:
        """A revision's HTML and configuration; ``published`` names the published one."""
        wanted = None if revision_id == PUBLISHED_REVISION else revision_id
        return _json(await run(request, lambda service: service.get_revision(app_id, wanted)))

    @router.get("/spaces/{app_id}/describe")
    async def describe(app_id: str, request: Request) -> Response:
        """What an agent reads before working with the records: the published revision's
        guide, collection schemas, constraints and actions, without its HTML."""
        return _json(await run(request, lambda service: service.describe(app_id)))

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
        outcome = WriteOutcome()
        from_agent = request_from_agent(request)
        result = await run(
            request,
            lambda service: service.publish(app_id, body, outcome=outcome, from_agent=from_agent),
        )
        # A replay of an earlier identical publish publishes nothing new.
        if outcome.created:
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
                request, lambda service: service.list_comments(app_id, status, limit, cursor)
            )
        )

    @router.post("/spaces/{app_id}/comments", status_code=201)
    async def create_comment(app_id: str, request: Request) -> Response:
        """Add ``{"body", "anchor", "operation_id"}``; answers the comment with 201."""
        body = await _body(request)
        result = await run(request, lambda service: service.create_comment(app_id, body))
        return _json(result, 201)

    @router.patch("/spaces/{app_id}/comments/{comment_id}")
    async def update_comment(app_id: str, comment_id: str, request: Request) -> Response:
        """Change a comment's ``body`` (its author) or ``status``."""
        body = await _body(request)
        note(space_comment_status=body.get("status"))
        return _json(
            await run(request, lambda service: service.update_comment(app_id, comment_id, body))
        )

    @router.delete("/spaces/{app_id}/comments/{comment_id}")
    async def delete_comment(app_id: str, comment_id: str, request: Request) -> Response:
        """Delete a comment: its author, or someone who manages the space."""
        require_trusted_origin(request)
        return _json(
            await run(request, lambda service: service.delete_comment(app_id, comment_id))
        )

    @router.get("/spaces/{app_id}/session")
    async def get_space_session(app_id: str, request: Request) -> Response:
        """The caller's space session: ``{"session_id", "version"}``."""
        return _json(await run(request, lambda service: service.get_space_session(app_id)))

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
            await run(request, lambda service: service.list_actions(app_id, limit, cursor))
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
            request, lambda service: service.request_action(app_id, body, outcome=outcome)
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
        result = await run(request, lambda service: service.action_progress(app_id, ids))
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
                request, lambda service: service.update_action(app_id, {**body, "id": action_id})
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
            await run(request, lambda service: service.record_delivery(app_id, action_id, body))
        )

    @router.get("/spaces/{app_id}/content")
    async def content(app_id: str, request: Request) -> Response:
        """The published revision's HTML and the capabilities granted to the caller."""
        return _json(await run(request, lambda service: service.content(app_id)))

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
                lambda service: service.rpc(app_id, body.get("revision_id"), method, params),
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

    register_space_permissions_routes(
        router,
        space_store=space_store,
        space_access=space_access,
        auth_provider=auth_provider,
        permission_store=permission_store,
    )
    return router
