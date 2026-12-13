"""API route for importing normalized local harness transcripts."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import secrets
import threading
import time
from collections.abc import AsyncIterator, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, cast, get_args

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, field_validator, model_validator

from omnigent.cli_invocation import cli_invocation
from omnigent.db.utils import builtin_agent_id, generate_item_id, now_epoch
from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.debug_logging import add_audit_attrs, debug_event
from omnigent.entities import CompactionData, Conversation, NewConversationItem, parse_item_data
from omnigent.errors import ErrorCode, ErrorImpact, OmnigentError, WrongReplicaError
from omnigent.host.frames import HostImportLocalByIdFrame, HostImportLocalFrame, encode_host_frame
from omnigent.inner._subprocess_lifecycle import await_joined
from omnigent.native.native_coding_agents import native_coding_agent_for_harness
from omnigent.server.agent_session_scope import agent_scope_enabled, require_session_scope
from omnigent.server.auth import LEVEL_OWNER, AuthProvider
from omnigent.server.host_registry import HostConnection, HostRegistry
from omnigent.server.known_errors import known_exception_error
from omnigent.server.routes._auth_helpers import require_access, require_user
from omnigent.server.routes._content_type import require_json_content_type
from omnigent.server.routes._host_launch import host_absent_error, resolve_host_owner
from omnigent.server.routes._session_create_validation import resolve_project_session_create
from omnigent.server.routes.host_tunnel import PING_INTERVAL_S
from omnigent.server.schemas import SessionCreateRequest
from omnigent.session_import import (
    IMPORT_EXTERNAL_SESSION_ID_LABEL_KEY,
    IMPORT_SOURCE_LABEL_KEY,
    MAX_IMPORT_ITEMS,
    ImportSource,
    title_from_items,
)
from omnigent.session_import.errors import (
    ImportErrorCode,
    LocalImportError,
    import_code_is_retryable,
)
from omnigent.stores import AgentStore, ConversationStore
from omnigent.stores.conversation_store import ConversationAlreadyExistsError
from omnigent.stores.host_store import Host, HostStore, host_is_live
from omnigent.stores.permission_store import PermissionStore
from omnigent.stores.project_store import ProjectStore
from omnigent.tools.browser_agent_tools import browser_agent_tools_creation_labels

_logger = logging.getLogger(__name__)

_LOCAL_IMPORT_STREAM_ERROR_MESSAGE = (
    "The local session import stopped unexpectedly. Retry the import or contact an administrator."
)


@dataclass(frozen=True)
class _ImportFailureReport:
    """What a client is told about an import that stopped part-way."""

    error_id: str
    message: str
    import_code: str
    retryable: bool
    # Extra machine-readable context (host_name, processed, total, ...).
    details: dict[str, object] = field(default_factory=dict)

    def body(self) -> dict[str, object]:
        """The ``error`` payload of the buffered route's HTTP body."""
        return {
            **self.details,
            "error_id": self.error_id,
            "message": self.message,
            "import_code": self.import_code,
            "retryable": self.retryable,
        }

    def stream_event(self) -> dict[str, object]:
        """The stream's ``{"event": "error", ...}`` line (import code as ``code``)."""
        return {
            **self.details,
            "event": "error",
            "error_id": self.error_id,
            "message": self.message,
            "code": self.import_code,
            "retryable": self.retryable,
        }


def _known_error_retryable(error: OmnigentError) -> bool:
    """Whether a retry can help an error the server maps from its exception type."""
    return error.impact is ErrorImpact.TRANSIENT


def _known_failure_report(error: OmnigentError, error_id: str = "") -> _ImportFailureReport:
    """Report an error the server maps from its exception type, with its own code."""
    return _ImportFailureReport(error_id, error.message, error.code, _known_error_retryable(error))


def _record_local_import_failure(
    exc: BaseException | None = None, *, request_path: str = ""
) -> _ImportFailureReport:
    """Log the active import exception and return what the client may see.

    A classified :class:`LocalImportError` already carries a safe, actionable
    message, as does an error the server maps from its exception type (a
    malformed id, an upstream cancel or denial). Anything else may hold host
    paths or tracebacks, so the client gets only a generic message plus the
    error id that correlates to this log line.
    """
    error_id = f"err_{secrets.token_hex(16)}"
    if isinstance(exc, LocalImportError):
        _logger.warning(
            "Local session import stopped (%s): %s; error_id=%s",
            exc.import_code,
            exc.message,
            error_id,
            extra={"error_id": error_id, "import_code": exc.import_code},
        )
        details = {
            key: value
            for key, value in exc.details.items()
            if key not in ("import_code", "retryable", "code", "message", "event")
        }
        return _ImportFailureReport(error_id, exc.message, exc.import_code, exc.retryable, details)
    known = known_exception_error(exc, request_path) if exc is not None else None
    if known is not None:
        _logger.warning(
            "Local session import stopped (%s): %s; error_id=%s",
            known.code,
            known.message,
            error_id,
            exc_info=exc,
            extra={"error_id": error_id, "import_code": known.code},
        )
        return _known_failure_report(known, error_id)
    _logger.error(
        "Local session import failed; error_id=%s",
        error_id,
        exc_info=exc if exc is not None else True,
        extra={"error_id": error_id, "import_code": ImportErrorCode.INTERNAL},
    )
    return _ImportFailureReport(
        error_id,
        f"{_LOCAL_IMPORT_STREAM_ERROR_MESSAGE} Error ID: {error_id}.",
        ImportErrorCode.INTERNAL,
        True,
    )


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
    # Stable import code (``omnigent.session_import.errors.ImportErrorCode``)
    # and whether re-running the import can succeed without user action.
    code: str = ImportErrorCode.SESSION_UNREADABLE
    retryable: bool = False
    # Correlates an ``internal`` failure with the server log line; clients show
    # it as a detail. ``None`` for every classified failure.
    error_id: str | None = None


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


# Per-frame (inter-session) timeout: the host streams one session at a time, so
# this bounds the gap between frames — one transcript's read — not the whole
# batch. A batch of any size can take arbitrarily long without tripping it, so
# this can be tight: it's how fast a stalled or silently-dropped host is caught.
_HOST_IMPORT_TIMEOUT_S: float = 60.0
# A healthy host answers every ping, so a registered tunnel silent for longer
# than this many ping intervals is dead but not yet reaped (the ping loop only
# declares it dead at 3x); importing through it would just wait out a timeout.
_HOST_STALE_PING_MULTIPLE = 1.5


def _host_command() -> str:
    """How the recovery hints spell the host command: the configured wrapper, else ``omnigent``.

    Read from this server's environment, as the connect hint is.
    """
    return f"{cli_invocation()} host"


def _host_label(host: object) -> str:
    """A human name for the machine in import messages."""
    name = getattr(host, "name", None)
    return f"“{name}”" if isinstance(name, str) and name.strip() else "Your machine"


def _ago(seconds: float) -> str:
    """Render an elapsed time compactly, e.g. ``"45 s"``, ``"3 min"``, ``"2 h"``."""
    seconds = max(0, int(seconds))
    if seconds < 90:
        return f"{seconds} s"
    if seconds < 90 * 60:
        return f"{round(seconds / 60)} min"
    if seconds < 36 * 3600:
        return f"{round(seconds / 3600)} h"
    return f"{round(seconds / 86400)} d"


def _host_not_connected_error() -> LocalImportError:
    """the 404 for a host this server never registered."""
    return LocalImportError(
        "This machine isn't connected to this Omnigent server. "
        f"Run `{cli_invocation()} host --server <your Omnigent server URL>` on it, "
        "then import again.",
        import_code=ImportErrorCode.HOST_NOT_CONNECTED,
        code=ErrorCode.NOT_FOUND,
        http_status=404,
    )


def _host_offline_error(host: Host) -> LocalImportError:
    """The 409 for a host with no tunnel here, naming the machine and its last sighting.

    A row that still reads as live is a host the picker shows online whose
    tunnel is gone (a server restart or a tunnel drop that has not reconnected
    yet), so the advice differs from a host that has been gone for a while.
    """
    label = _host_label(host)
    updated_at = getattr(host, "updated_at", None)
    details: dict[str, object] = {}
    name = getattr(host, "name", None)
    if isinstance(name, str):
        details["host_name"] = name
    if isinstance(updated_at, int):
        last_seen = max(0, now_epoch() - updated_at)
        details["last_seen_seconds"] = last_seen
        # A host that dropped a moment ago reads better than "0 s ago".
        seen = " (last seen just now)" if last_seen < 5 else f" (last seen {_ago(last_seen)} ago)"
    else:
        seen = ""
    status = getattr(host, "status", None)
    command = _host_command()
    if isinstance(status, str) and isinstance(updated_at, int) and host_is_live(host):
        message = (
            f"{label} isn't connected right now{seen}. It usually reconnects within a "
            f"minute — try again shortly, or restart `{command}` on that machine."
        )
    else:
        message = f"{label} is offline{seen}. Start `{command}` on that machine, then try again."
    return LocalImportError(
        message,
        import_code=ImportErrorCode.HOST_OFFLINE,
        code=ErrorCode.CONFLICT,
        details=details,
    )


def _host_wrong_replica_error(host: Host, absent: WrongReplicaError) -> WrongReplicaError:
    """The 400 for a live host whose tunnel is on another replica.

    A :class:`WrongReplicaError`, so the global handler still names the slice
    key a keyless request re-addresses with. The import code and message say
    what to do when that retry also lands elsewhere (the tunnel is moving).
    """
    name = getattr(host, "name", None)
    has_name = isinstance(name, str) and bool(name.strip())
    whose = f"“{name}”'s" if has_name else "your machine's"
    error = WrongReplicaError(
        f"Couldn't reach {whose} connection. Try again in a few seconds.",
        host_id=host.host_id,
        replay_safe=absent.replay_safe,
    )
    error.details.update(
        import_code=ImportErrorCode.HOST_UNREACHABLE,
        retryable=import_code_is_retryable(ImportErrorCode.HOST_UNREACHABLE),
        **({"host_name": name} if has_name else {}),
    )
    return error


async def _stream_local_sessions_from_host(
    *,
    host_registry: HostRegistry,
    host_conn: HostConnection,
    source: str,
    limit: int,
    session_id: str | None = None,
    stats: dict[str, Any] | None = None,
    ping_interval_s: float | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Yield requested local sessions one at a time as they stream in.

    Sends a recent or exact import frame and drains the per-request queue the
    tunnel fills: each ``host.import_local_session`` frame yields one session
    dict (``{total, external_session_id, workspace, items, title, source,
    archived}``); the terminal ``host.import_local_done`` ends the stream. The
    caller persists each session as it arrives, so a large batch never buffers
    in one frame.

    :param ping_interval_s: The tunnel's ping cadence. When given, a tunnel that
        has been silent for :data:`_HOST_STALE_PING_MULTIPLE` intervals fails
        fast with ``host_unreachable`` instead of being waited on.
    :raises LocalImportError: If the host is unreachable, disconnects, stops
        responding, or reports a read failure.
    """
    if ping_interval_s is not None:
        # Monotonic, as the registry's own liveness checks: a wall-clock jump is not silence.
        last_frame = getattr(host_conn, "last_frame_monotonic", None)
        if isinstance(last_frame, (int, float)):
            silent_for = time.monotonic() - last_frame
            if silent_for > ping_interval_s * _HOST_STALE_PING_MULTIPLE:
                raise LocalImportError(
                    f"host '{host_conn.host_id}' has sent nothing for {silent_for:.0f}s",
                    import_code=ImportErrorCode.HOST_UNREACHABLE,
                    details={"silent_seconds": int(silent_for)},
                )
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
            raise LocalImportError(
                f"host '{host_conn.host_id}' connection lost during import",
                import_code=ImportErrorCode.HOST_DISCONNECTED,
            ) from exc
        while True:
            try:
                kind, data = await asyncio.wait_for(queue.get(), timeout=_HOST_IMPORT_TIMEOUT_S)
            except TimeoutError as exc:
                raise LocalImportError(
                    f"host '{host_conn.host_id}' stalled mid-import "
                    f"(no session within {_HOST_IMPORT_TIMEOUT_S:.0f}s)",
                    import_code=ImportErrorCode.HOST_UNRESPONSIVE,
                    details={"silent_seconds": int(_HOST_IMPORT_TIMEOUT_S)},
                ) from exc
            if kind == "disconnected":
                # The buffered route has always answered a dropped host 500
                # `internal_error`; the import code is what says it disconnected.
                raise LocalImportError(
                    f"host '{host_conn.host_id}' disconnected mid-import",
                    import_code=ImportErrorCode.HOST_DISCONNECTED,
                    code=ErrorCode.INTERNAL_ERROR,
                )
            if kind == "progress":
                continue
            if kind == "session":
                yield data
            else:  # "done"
                if data.get("status") != "ok":
                    # Re-running reads the same files, so it isn't retryable. The
                    # host's text can name local paths, so it is logged, not shown.
                    _logger.warning(
                        "The host could not read its local sessions: %s", data.get("error")
                    )
                    raise LocalImportError(
                        "The machine couldn't read its local sessions.",
                        import_code=ImportErrorCode.HOST_READ_FAILED,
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


def _interrupted_import_error(
    exc: LocalImportError,
    *,
    host: object | None,
    processed: int,
    imported: int,
    total: int | None,
) -> LocalImportError:
    """Restate a host-liveness failure with the machine's name and the batch's progress.

    The stream consumer knows only that the tunnel went quiet or away; the
    import loop knows how far it got, which is what tells the user that a re-run
    continues rather than starts over.
    """
    label = _host_label(host)
    of_total = f" of {total}" if total is not None else ""
    progress = f"after {processed}{of_total} session{'s' if (total or processed) != 1 else ''}"
    code = exc.import_code
    command = _host_command()
    if code == ImportErrorCode.HOST_DISCONNECTED:
        message = (
            f"{label} disconnected {progress}. Reconnect it (run `{command}`) and "
            "import again — sessions already imported are skipped."
        )
    elif code == ImportErrorCode.HOST_UNRESPONSIVE:
        silent = exc.details.get("silent_seconds")
        quiet = f" (nothing for {silent} s)" if isinstance(silent, int) else ""
        message = (
            f"{label} stopped responding {progress}{quiet}. Check that the machine is "
            f"awake and `{command}` is running, then import again — sessions "
            "already imported are skipped."
        )
    elif code == ImportErrorCode.HOST_UNREACHABLE:
        silent = exc.details.get("silent_seconds")
        quiet = f" (nothing heard for {_ago(silent)})" if isinstance(silent, int) else ""
        message = (
            f"{label} isn't responding{quiet}. Check that the machine is awake and "
            f"online and `{command}` is running, then try again."
        )
    else:
        return exc
    details = {
        key: value for key, value in exc.details.items() if key not in ("import_code", "retryable")
    }
    name = getattr(host, "name", None)
    if isinstance(name, str):
        details["host_name"] = name
    details.update(processed=processed, imported=imported, total=total)
    return LocalImportError(
        message,
        import_code=code,
        code=exc.code,
        http_status=exc.http_status,
        details=details,
    )


def _host_failure_code(entry: dict[str, Any]) -> str:
    """The import code for one host-reported per-session failure.

    Newer hosts send a ``code`` for the kinds they classify; older hosts send
    only a reason, which means the transcript couldn't be read.
    """
    code = entry.get("code")
    if isinstance(code, str) and code:
        return code
    return ImportErrorCode.SESSION_UNREADABLE


def _log_import_outcome(
    route: str,
    *,
    source: str,
    counts: dict[str, int],
    failures: list[ImportFailureRef],
    error: _ImportFailureReport | None,
    started_at: float,
) -> None:
    """Record one import's outcome where the debug sink and logs can see it.

    The stream answers 200 before anything is imported, so request metrics and
    the audit envelope (written when the response starts) can't tell a failed
    import from a good one; this event carries the tally and every code.
    """
    failure_codes: dict[str, int] = {}
    for failure in failures:
        failure_codes[failure.code] = failure_codes.get(failure.code, 0) + 1
        _logger.info(
            "Imported session failed (%s)",
            failure.code,
            extra=debug_event(
                "import_session_failed",
                route=route,
                source=failure.source or source,
                code=failure.code,
                retryable=failure.retryable,
                external_session_id=failure.external_session_id,
                error_id=failure.error_id,
            ),
        )
    outcome = "error" if error is not None else ("partial" if failures else "ok")
    log = _logger.warning if error is not None else _logger.info
    log(
        "Local session import finished (%s): imported=%d already_imported=%d failed=%d",
        outcome,
        counts.get("imported", 0),
        counts.get("already_imported", 0),
        counts.get("failed", 0),
        extra=debug_event(
            "import_local_finished",
            route=route,
            source=source,
            outcome=outcome,
            imported=counts.get("imported", 0),
            already_imported=counts.get("already_imported", 0),
            failed=counts.get("failed", 0),
            total=counts.get("total"),
            code=error.import_code if error is not None else None,
            error_id=(error.error_id or None) if error is not None else None,
            failure_codes=",".join(f"{code}:{n}" for code, n in sorted(failure_codes.items()))
            or None,
            duration_ms=int((time.monotonic() - started_at) * 1000),
        ),
    )


# The ``internal`` text for one session; the error id travels as ``error_id``
# (clients show it as a detail), never inline.
_SESSION_INTERNAL_ERROR_MESSAGE = (
    "Import stopped because of an internal error. Try again; if it keeps happening, "
    "contact an administrator."
)


def _classify_store_error(
    conversation_store: ConversationStore, exc: BaseException
) -> LocalImportError | None:
    """Ask the store to classify a persistence failure; never raises.

    Stores that predate the hook (or test doubles that don't subclass the ABC)
    simply have no classification, and a hook that itself fails must not turn
    one bad session into a failed batch.
    """
    classify = getattr(conversation_store, "classify_import_error", None)
    if classify is None:
        return None
    try:
        classified = classify(exc)
    except Exception:  # a broken hook degrades to "internal"
        _logger.warning("classify_import_error raised; treating as unclassified", exc_info=True)
        return None
    return classified if isinstance(classified, LocalImportError) else None


def _internal_session_error(exc: BaseException) -> LocalImportError:
    """The ``internal`` failure for one session, logged under a fresh error id.

    The traceback may hold paths or payload fragments, so the client gets the
    generic message and the id that finds this log line.
    """
    error_id = f"err_{secrets.token_hex(16)}"
    _logger.error(
        "Imported session failed unexpectedly; error_id=%s",
        error_id,
        exc_info=exc,
        extra={"error_id": error_id, "import_code": ImportErrorCode.INTERNAL},
    )
    return LocalImportError(
        _SESSION_INTERNAL_ERROR_MESSAGE,
        import_code=ImportErrorCode.INTERNAL,
        code=ErrorCode.INTERNAL_ERROR,
        details={"error_id": error_id},
    )


def _store_failure(classified: LocalImportError | None, exc: BaseException) -> LocalImportError:
    """The store's classification of *exc*, logged with its cause, else ``internal``.

    A store-classified error carries its own actionable message; anything else
    is :func:`_internal_session_error`.
    """
    if classified is None:
        return _internal_session_error(exc)
    _logger.warning(
        "Imported session failed (%s): %s",
        classified.import_code,
        classified.message,
        exc_info=exc,
        extra={"import_code": classified.import_code},
    )
    return classified


@contextlib.contextmanager
def _store_failures_classified(
    conversation_store: ConversationStore, request_path: str
) -> Iterator[None]:
    """Answer a storage failure with its import code and error id, never a bare 500.

    An ``OmnigentError`` or ``HTTPException`` is already a deliberate response
    (an unknown project, the owner check, the host-ownership 403/404) and passes
    through. So does an exception the server's handlers map to their own answer
    (:func:`known_exception_error`: a malformed id's 404, an upstream cancel or
    denial), unless the store classifies it.
    """
    try:
        yield
    except (OmnigentError, HTTPException):
        raise
    except Exception as exc:
        # A storage failure the backend recognizes gets its status and message.
        classified = _classify_store_error(conversation_store, exc)
        if classified is None and known_exception_error(exc, request_path) is not None:
            # Re-raised as it is, so the server answers it exactly as on any route.
            raise
        # Anything else is `internal` with the id of its log line.
        failure = _store_failure(classified, exc)
        error_id = failure.details.get("error_id")
        add_audit_attrs(
            import_code=failure.import_code,
            error_id=error_id if isinstance(error_id, str) else None,
        )
        raise failure from exc


async def _rollback_import(conversation_store: ConversationStore, conversation_id: str) -> None:
    """Delete a half-written import; logged, never raised over the original error."""
    try:
        await conversation_store.delete_conversation(conversation_id)
    except Exception:
        _logger.exception("Could not roll back partial import %s", conversation_id)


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


def _rejected_as_sent(exc: OmnigentError) -> LocalImportError | None:
    """Classify a request the server rejects as it stands, which fails the same way re-sent.

    A 4xx other than authentication, a timeout or a rate limit; its global code,
    status and message are kept. ``None`` for anything else.
    """
    status = exc.http_status
    if isinstance(exc, LocalImportError) or not 400 <= status < 500 or status in (401, 408, 429):
        return None
    return LocalImportError(
        exc.message,
        import_code=ImportErrorCode.INVALID_REQUEST,
        code=exc.code,
        http_status=status,
        details=exc.details,
    )


def _already_imported_error(message: str, session_id: str) -> LocalImportError:
    """The 409 for a duplicate import, naming the session that already exists."""
    return LocalImportError(
        message,
        import_code=ImportErrorCode.ALREADY_IMPORTED,
        code=ErrorCode.CONFLICT,
        details={"session_id": session_id},
    )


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
                    try:
                        await asyncio.to_thread(
                            resolve_host_owner,
                            user_id=user_id,
                            host_id=host_id,
                            host_store=host_store,
                        )
                    except HTTPException as exc:
                        if exc.status_code != 404:
                            raise
                        # `omnigent import` sends its machine's host id even when
                        # that host never connected here: say to connect it first.
                        add_audit_attrs(host_id=host_id)
                        raise _host_not_connected_error() from exc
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

        def _already_imported(existing: Conversation | None) -> LocalImportError:
            # A collision on the requested id: the row there holds the import.
            return _already_imported_error(
                "This source session has already been imported",
                existing.id if existing is not None else conversation_id,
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
                    raise _already_imported(existing) from exc
                _logger.warning("Repairing an incomplete import %s", conversation_id)
                await conversation_store.delete_conversation(
                    conversation_id, preserve_host_binding=resolved_host_id
                )
                try:
                    conversation = await asyncio.to_thread(_create)
                except ConversationAlreadyExistsError as again:
                    raise _already_imported(None) from again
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
        try:
            # The dedupe lookup and owner check read storage before the save does.
            with _store_failures_classified(conversation_store, request.url.path):
                return await _import_session(body, request, response)
        except OmnigentError as exc:
            # An item type, project or session the caller can't use is rejected the
            # same way every time, so clients must not offer a retry.
            rejected = _rejected_as_sent(exc)
            if rejected is None:
                raise
            raise rejected from exc

    async def _import_session(
        body: ImportSessionRequest,
        request: Request,
        response: Response,
    ) -> ImportSessionResponse:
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
                # The id lets the CLI point at it instead of failing.
                add_audit_attrs(import_code=ImportErrorCode.ALREADY_IMPORTED)
                raise _already_imported_error(
                    f"This {body.source} session already exists as {existing.id}", existing.id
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
    ) -> tuple[str | None, HostConnection, Host]:
        """Validate a host-mediated import and return ``(user_id, host_conn, host)``.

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
        # name the target host on the
        # audit row so a pre-stream rejection says which machine it was.
        add_audit_attrs(host_id=body.host_id)
        # Owns-host check + live connection, mirroring the runner-launch path.
        host = resolve_host_owner(user_id=user_id, host_id=body.host_id, host_store=host_store)
        host_conn = host_registry.get(body.host_id)
        if host_conn is None:
            # A live host absent from THIS replica is a wrong-replica landing, not
            # an offline host: WRONG_REPLICA (400) so the client re-addresses
            # keyless, CONFLICT (409) only when the row is genuinely stale.
            absent = host_absent_error(host)
            if absent.code == ErrorCode.CONFLICT:
                raise _host_offline_error(host)
            if isinstance(absent, WrongReplicaError):
                raise _host_wrong_replica_error(host, absent)
            raise absent
        return user_id, host_conn, host

    def _ping_interval_s(request: Request) -> float:
        """The host tunnel's ping cadence as this deployment configured it."""
        interval_fn = getattr(request.app.state, "host_ping_interval_s", None)
        return float(interval_fn()) if interval_fn is not None else PING_INTERVAL_S

    async def _import_local_core(
        body: LocalImportRequest,
        user_id: str | None,
        host_conn: HostConnection,
        counts: dict[str, int],
        failures: list[ImportFailureRef],
        request_headers: Mapping[str, str],
        project_id: str | None = None,
        *,
        host: object | None = None,
        ping_interval_s: float | None = None,
        request_path: str,
        streamed: bool,
    ) -> AsyncIterator[ImportedSessionRef]:
        """Import the host's requested sessions, one at a time.

        Yields one ref per newly imported session and tracks the running tally in
        ``counts`` (``imported`` / ``already_imported`` / ``failed``); each failed
        session appends an :class:`ImportFailureRef` (with a reason and code) to
        ``failures``, so ``len(failures) == counts["failed"]``. Persists each
        session as its frame arrives, so a large batch never buffers. Raises if
        the host read drops mid-stream, after the sessions read so far are already
        committed (retry is idempotent, and re-import of a success comes back as
        already-imported, never a duplicate); a :class:`LocalImportError` raised
        for the host's liveness carries a message naming the machine and how far
        the batch got. A session's storage failure that the server maps from its
        exception type (:func:`known_exception_error`) and the store doesn't
        classify is that session's failure, with the mapped code, when
        ``streamed``; otherwise it is raised, so the buffered route answers it
        as any route does.
        """
        assert host_registry is not None  # guaranteed by _resolve_import_target
        # Each session carries its own source (an "all" import mixes harnesses),
        # falling back to the request source for a single-harness import.
        valid_sources = set(get_args(ImportSource))
        counts["imported"] = 0
        counts["already_imported"] = 0
        counts["failed"] = 0

        def _fail(
            external_session_id: object,
            source: object,
            reason: str,
            code: str = ImportErrorCode.SESSION_UNREADABLE,
            error_id: str | None = None,
            retryable: bool | None = None,
        ) -> None:
            counts["failed"] += 1
            failures.append(
                ImportFailureRef(
                    external_session_id=(
                        external_session_id if isinstance(external_session_id, str) else None
                    ),
                    source=source if isinstance(source, str) else None,
                    reason=reason,
                    code=code,
                    retryable=import_code_is_retryable(code) if retryable is None else retryable,
                    error_id=error_id,
                )
            )

        def _processed() -> int:
            return counts["imported"] + counts["already_imported"] + counts["failed"]

        # Set by the stream to the sessions the host couldn't read (no frame
        # arrives for them): a count (every host) plus per-session reasons (newer
        # hosts). Folded into ``failed`` after the loop.
        stats: dict[str, Any] = {}
        total: int | None = None

        async def _sessions() -> AsyncIterator[dict[str, Any]]:
            try:
                async for session in _stream_local_sessions_from_host(
                    host_registry=host_registry,
                    host_conn=host_conn,
                    source=body.source,
                    limit=body.limit,
                    session_id=body.session_id,
                    stats=stats,
                    ping_interval_s=ping_interval_s,
                ):
                    yield session
            except LocalImportError as exc:
                raise _interrupted_import_error(
                    exc,
                    host=host,
                    processed=_processed(),
                    imported=counts["imported"],
                    total=total,
                ) from exc

        async for session in _sessions():
            # A failed chunked session's placeholder carries ``total: 0``.
            if isinstance(session.get("total"), int) and session["total"] > 0:
                total = session["total"]
                counts["total"] = total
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
                too_large = isinstance(raw_items, list) and len(raw_items) > MAX_IMPORT_ITEMS
                _fail(
                    external_session_id,
                    session_source,
                    "This session's transcript was malformed or too large to import.",
                    ImportErrorCode.SESSION_TOO_LARGE
                    if too_large
                    else ImportErrorCode.SESSION_UNREADABLE,
                )
                continue
            # The guard above rejected None and anything outside valid_sources
            # (get_args(ImportSource), which excludes "all"), so this is a
            # concrete harness — narrow off the request's ImportSource | "all".
            source = cast(ImportSource, source)
            # Held through the save and any cleanup, so a retry of this session in
            # this server waits for both.
            async with _hold_import_source(source, external_session_id):
                try:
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
                    # Only the transcript's conversion: a storage failure deriving from
                    # ValueError must still reach the store's classifier below.
                    try:
                        items = [
                            ImportItemInput.model_validate(raw).to_item() for raw in raw_items
                        ]
                    except ValueError:
                        _fail(
                            external_session_id,
                            source,
                            "This session's data could not be imported.",
                        )
                        continue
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
                    if exc.code == ErrorCode.CONFLICT and (
                        not isinstance(exc, LocalImportError)
                        or exc.import_code == ImportErrorCode.ALREADY_IMPORTED
                    ):
                        counts["already_imported"] += 1
                        continue
                    if isinstance(exc, LocalImportError):
                        code = exc.import_code
                    elif exc.code == ErrorCode.INVALID_INPUT:
                        code = ImportErrorCode.SESSION_UNREADABLE
                    elif _rejected_as_sent(exc) is not None:
                        code = ImportErrorCode.INVALID_REQUEST
                    else:
                        code = ImportErrorCode.INTERNAL
                    _fail(external_session_id, source, exc.message, code)
                    continue
                except HTTPException:
                    # Host authorization can change during a batch. Retain the
                    # per-session failure handling instead of aborting the batch.
                    _fail(
                        external_session_id,
                        source,
                        "This session's host is no longer available to you.",
                        ImportErrorCode.INVALID_REQUEST,
                    )
                    continue
                except Exception as exc:
                    # Storage errors (gRPC, DB driver, encryption) are not
                    # OmnigentErrors. One that escapes ends the stream mid-body,
                    # which the browser reports as a bare "network error".
                    classified = _classify_store_error(conversation_store, exc)
                    known = (
                        known_exception_error(exc, request_path) if classified is None else None
                    )
                    if known is not None and not streamed:
                        # Before the body is sent: answered with its status, as on any route.
                        raise
                    if known is not None:
                        _logger.warning(
                            "Imported session failed (%s): %s",
                            known.code,
                            known.message,
                            exc_info=exc,
                            extra={"import_code": known.code},
                        )
                        _fail(
                            external_session_id,
                            source,
                            known.message,
                            known.code,
                            retryable=_known_error_retryable(known),
                        )
                        continue
                    failure = _store_failure(classified, exc)
                    error_id = failure.details.get("error_id")
                    _fail(
                        external_session_id,
                        source,
                        failure.message,
                        failure.import_code,
                        error_id if isinstance(error_id, str) else None,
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
                    _host_failure_code(entry),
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
        # The project and host-owner reads come before the import's own boundary.
        with _store_failures_classified(conversation_store, request.url.path):
            project_id = None
            if agent_scope_enabled(request):
                project_id = await asyncio.to_thread(
                    request.app.state.agent_session_scope.project_for_create,
                    request,
                    None,
                    None,
                    False,
                )
            user_id, host_conn, host = _resolve_import_target(request, body)
        counts: dict[str, int] = {}
        sessions: list[ImportedSessionRef] = []
        failures: list[ImportFailureRef] = []
        started_at = time.monotonic()

        def _finish(error: _ImportFailureReport | None) -> None:
            _log_import_outcome(
                "imports_local",
                source=body.source,
                counts=counts,
                failures=failures,
                error=error,
                started_at=started_at,
            )
            add_audit_attrs(
                import_code=error.import_code if error is not None else None,
                error_id=(error.error_id or None) if error is not None else None,
                imported=counts.get("imported", 0),
                already_imported=counts.get("already_imported", 0),
                failed=counts.get("failed", 0),
            )

        try:
            async for ref in _import_local_core(
                body,
                user_id,
                host_conn,
                counts,
                failures,
                request.headers,
                project_id,
                host=host,
                ping_interval_s=_ping_interval_s(request),
                request_path=request.url.path,
                streamed=False,
            ):
                sessions.append(ref)
        except OmnigentError as exc:
            report = _record_local_import_failure(exc)
            _finish(report)
            return JSONResponse(
                status_code=exc.http_status,
                content={"error": {**exc.details, **report.body(), "code": exc.code}},
            )
        except Exception as exc:
            known = known_exception_error(exc, request.url.path)
            if known is not None:
                # The server's handlers answer it, status and all, as on any route.
                _finish(_known_failure_report(known))
                raise
            report = _record_local_import_failure(exc)
            _finish(report)
            return JSONResponse(
                status_code=500,
                content={"error": {**report.body(), "code": ErrorCode.INTERNAL_ERROR}},
            )
        _finish(None)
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
        "reason", "code", "retryable"}`` line (after the successes), and a
        terminal ``{"event": "done", ...}`` carries the tally plus the full
        ``failures`` list. A mid-stream failure emits ``{"event": "error",
        "error_id", "message", "code", "retryable"}`` before ``done`` (the
        sessions read so far are already committed and a retry is idempotent).
        Request validation still fails ahead of the stream with the usual HTTP
        error.
        """
        # The project and host-owner reads come before the import's own boundary.
        with _store_failures_classified(conversation_store, request.url.path):
            project_id = None
            if agent_scope_enabled(request):
                project_id = await asyncio.to_thread(
                    request.app.state.agent_session_scope.project_for_create,
                    request,
                    None,
                    None,
                    False,
                )
            user_id, host_conn, host = _resolve_import_target(request, body)
        ping_interval_s = _ping_interval_s(request)

        async def _events() -> AsyncIterator[bytes]:
            counts: dict[str, int] = {}
            failures: list[ImportFailureRef] = []
            error: _ImportFailureReport | None = None
            started_at = time.monotonic()
            try:
                async for ref in _import_local_core(
                    body,
                    user_id,
                    host_conn,
                    counts,
                    failures,
                    request.headers,
                    project_id,
                    host=host,
                    ping_interval_s=ping_interval_s,
                    request_path=request.url.path,
                    streamed=True,
                ):
                    yield _import_event_line(
                        {"event": "session", "session_id": ref.session_id, "title": ref.title}
                    )
            except Exception as exc:  # noqa: BLE001 - the stream must always end with done
                # The 200 + partial body is already sent, so report the failure inline;
                # a body that just stops reads as a network error and loses the tally.
                # Cancellation (client gone) is a BaseException and still propagates.
                error = _record_local_import_failure(exc, request_path=request.url.path)
            except BaseException:
                # Client gone or server shutting down: nothing more can be sent,
                # but the outcome is still worth a record.
                _log_import_outcome(
                    "imports_local_stream",
                    source=body.source,
                    counts=counts,
                    failures=failures,
                    error=_ImportFailureReport(
                        "", "stream cancelled", ImportErrorCode.STREAM_INTERRUPTED, True
                    ),
                    started_at=started_at,
                )
                raise
            _log_import_outcome(
                "imports_local_stream",
                source=body.source,
                counts=counts,
                failures=failures,
                error=error,
                started_at=started_at,
            )
            # Per-session failures (with reasons) after the successes so the
            # caller can name each one, not just count them.
            for failure in failures:
                yield _import_event_line({"event": "failed", **failure.model_dump()})
            if error is not None:
                yield _import_event_line(error.stream_event())
            total = counts.get("total")
            yield _import_event_line(
                {
                    "event": "done",
                    "imported": counts.get("imported", 0),
                    "already_imported": counts.get("already_imported", 0),
                    "failed": counts.get("failed", 0),
                    "failures": [failure.model_dump() for failure in failures],
                    "total": total if isinstance(total, int) else None,
                    "complete": error is None,
                }
            )

        return StreamingResponse(_events(), media_type="application/x-ndjson")

    return router
