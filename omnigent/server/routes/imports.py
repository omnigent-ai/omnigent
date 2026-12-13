"""API route for importing normalized local harness transcripts."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import hashlib
import json
import logging
import secrets
import threading
import time
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, cast, get_args

import cachetools
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, field_validator, model_validator

from omnigent.cli_invocation import cli_invocation
from omnigent.db.utils import builtin_agent_id, generate_item_id, now_epoch
from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.debug_logging import add_audit_attrs, debug_event
from omnigent.entities import CompactionData, Conversation, NewConversationItem, parse_item_data
from omnigent.errors import ErrorCode, OmnigentError, WrongReplicaError
from omnigent.host.frames import (
    CAP_IMPORT_SKIP_KNOWN,
    MAX_IMPORT_SKIP_IDS,
    HostImportLocalByIdFrame,
    HostImportLocalCancelFrame,
    HostImportLocalFrame,
    encode_host_frame,
)
from omnigent.native.native_coding_agents import native_coding_agent_for_harness
from omnigent.server.agent_session_scope import agent_scope_enabled, require_session_scope
from omnigent.server.auth import LEVEL_OWNER, AuthProvider
from omnigent.server.feature_flags import (
    import_concurrent_saves_enabled,
    import_progress_enabled,
    import_skip_known_enabled,
)
from omnigent.server.host_registry import HostConnection, HostRegistry
from omnigent.server.routes._auth_helpers import require_access, require_user
from omnigent.server.routes._content_type import require_json_content_type
from omnigent.server.routes._host_launch import (
    host_absent_error,
    resolve_host_owner,
)
from omnigent.server.routes._session_create_validation import resolve_project_session_create
from omnigent.server.routes.host_tunnel import PING_INTERVAL_S, LazyImportSessionPayload
from omnigent.server.schemas import SessionCreateRequest
from omnigent.session_import import (
    IMPORT_EXTERNAL_SESSION_ID_LABEL_KEY,
    IMPORT_SOURCE_LABEL_KEY,
    MAX_IMPORT_ITEMS,
    ImportSource,
    title_from_items,
)
from omnigent.session_import.errors import (
    MISSING_SQLITE_MESSAGE,
    SESSION_READ_FAILURE_REASONS,
    SKIPPED_IMPORT_CODES,
    ImportErrorCode,
    LocalImportError,
    import_code_is_retryable,
    mentions_missing_sqlite,
    missing_sqlite_error,
    reports_empty_session,
)
from omnigent.stores import AgentStore, ConversationStore
from omnigent.stores.conversation_store import ConversationAlreadyExistsError
from omnigent.stores.host_store import Host, HostStore, host_is_live
from omnigent.stores.permission_store import PermissionStore
from omnigent.stores.project_store import ProjectStore
from omnigent.tools.browser_agent_tools import browser_agent_tools_creation_labels

_logger = logging.getLogger(__name__)


class _ImportAbandonedError(Exception):
    """The client left before an import's dedupe key was written, so nothing is committed."""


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


def _record_local_import_failure(exc: BaseException | None = None) -> _ImportFailureReport:
    """Log the active import exception and return what the client may see.

    A classified :class:`LocalImportError` already carries a safe, actionable
    message. Anything else may hold host paths or tracebacks, so the client gets
    only a generic message plus the error id that correlates to this log line.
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
    shape of each ``{"event": "failed", ...}`` line on the stream endpoint, and
    of each skipped session (``{"event": "skipped", ...}``, code
    ``session_empty``): one that wasn't imported because it has no history.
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
    # why the host couldn't read a
    # ``session_unreadable`` session (a ``SessionReadFailure``); ``None`` when
    # the host didn't say (older hosts).
    read_failure: str | None = None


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
    # Sessions not imported because there was nothing to import (e.g. no
    # history); not failures, so older clients that read only ``failed`` and
    # ``failures`` never show them as errors. Its length equals ``skipped``.
    skipped: int = 0
    skipped_sessions: list[ImportFailureRef] = Field(default_factory=list)


@dataclass
class _ImportLockEntry:
    """One process-local source lock, its active/waiting user count, and its settling cleanup."""

    lock: asyncio.Lock
    users: int = 0
    # The cleanup of a cancelled attempt still writing this source; the lock waits for it.
    settling: asyncio.Task[None] | None = None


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
    """Hold one source identity's import lock until any cancelled attempt has settled.

    A cancelled attempt can still be writing its row, and its cleanup deletes that
    row by its deterministic id. When the holder leaves while such a cleanup is
    pending, the lock passes to the cleanup, so a retry for the same source waits
    for the write and the cleanup instead of reading or replacing a row they own.
    """
    key = (source, external_session_id)
    with _IMPORT_LOCKS_GUARD:
        entry = _IMPORT_LOCKS.setdefault(key, _ImportLockEntry(lock=asyncio.Lock()))
        entry.users += 1
    try:
        await entry.lock.acquire()
    except BaseException:
        _drop_import_source_user(key, entry)
        raise
    try:
        yield
    finally:
        settling = entry.settling
        if settling is not None and not settling.done():
            settling.add_done_callback(lambda _task: _release_import_source(key, entry))
        else:
            _release_import_source(key, entry)


def _release_import_source(key: tuple[ImportSource, str], entry: _ImportLockEntry) -> None:
    """Release a source lock taken by :func:`_hold_import_source`."""
    entry.lock.release()
    _drop_import_source_user(key, entry)


def _drop_import_source_user(key: tuple[ImportSource, str], entry: _ImportLockEntry) -> None:
    """Forget one user of a source lock, and the lock once nobody uses it."""
    with _IMPORT_LOCKS_GUARD:
        entry.users -= 1
        if entry.users == 0 and _IMPORT_LOCKS.get(key) is entry:
            _IMPORT_LOCKS.pop(key, None)


def _join_import_source_cleanup(
    source: ImportSource, external_session_id: str, cleanup: asyncio.Task[None]
) -> None:
    """Hand the source lock of a cancelled attempt to its cleanup task."""
    with _IMPORT_LOCKS_GUARD:
        entry = _IMPORT_LOCKS.get((source, external_session_id))
        if entry is not None:
            entry.settling = cleanup


async def _serialize_source_import(body: ImportSessionRequest) -> AsyncIterator[None]:
    """Serialize concurrent imports for one source identity in this server."""
    async with _hold_import_source(body.source, body.external_session_id):
        yield


# Per-frame (inter-session) timeout: the host streams one session at a time, so
# this bounds the gap between frames — one transcript's read — not the whole
# batch. A batch of any size can take arbitrarily long without tripping it, so
# this can be tight: it's how fast a stalled or silently-dropped host is caught.
# Heartbeats don't shorten it: one can't overtake a multi-MiB session frame
# still in transit on the same socket.
_HOST_IMPORT_TIMEOUT_S: float = 60.0
# Whole-stream budget for one host import. None imposes no deadline; a deployment
# whose proxies cut long responses sets one at startup, so the import ends with
# an explicit "run it again" rather than a cut-off response.
_LOCAL_IMPORT_STREAM_DEADLINE_S: float | None = None
# A healthy host answers every ping, so a registered tunnel silent for longer
# than this many ping intervals is dead but not yet reaped (the ping loop only
# declares it dead at 3x); importing through it would just wait out a timeout.
_HOST_STALE_PING_MULTIPLE = 1.5
# Saves one host import runs at once; 1 is serial. Each save holds an executor
# thread while it writes, so a deployment raises it through create_app's
# ``import_save_concurrency`` (a value or a per-request callable).
LOCAL_IMPORT_CONCURRENCY = 1
_LOCAL_IMPORT_MAX_CONCURRENCY = 32
# Estimated memory of one save: decoded items, their models and their JSON at
# once, ~2 bytes per serialized byte plus ~1.7 KiB per item. Serialized bytes
# alone miss the per-item part, so a batch of large sessions exhausts a replica.
_IMPORT_SAVE_COST_PER_BYTE = 2
_IMPORT_SAVE_COST_PER_ITEM = 1700
# Saves in flight, except the most expensive one, stay within this estimated
# cost, so a concurrent import peaks little above a serial one. Typical
# sessions are far smaller and still save several at a time.
_LOCAL_IMPORT_IN_FLIGHT_EXTRA_COST = 64 * 1024 * 1024
# How long saves still in flight may run past the stream deadline before they
# are cancelled and rolled back, leaving room for the closing events.
_LOCAL_IMPORT_DRAIN_GRACE_S = 15.0
# Strong refs to save tasks and stream closes that outlive their request
# (cancelled client, deadline overrun) until they finish rolling back.
# custom-lint: disable-next=workspace-scoped-cache -- holds task objects, no tenant keys
_ABANDONED_IMPORT_TASKS: set[asyncio.Task[Any]] = set()
# What a stream pull returns once the host stream has ended.
_STREAM_END: Any = object()


def _keep_until_done(task: asyncio.Task[Any]) -> None:
    """Hold a strong ref to a task nobody awaits until it finishes."""
    _ABANDONED_IMPORT_TASKS.add(task)
    task.add_done_callback(_ABANDONED_IMPORT_TASKS.discard)


def _session_save_cost(raw_items: object) -> int:
    """Estimated in-memory cost of saving one streamed session's items.

    Runs in a thread, like :func:`_session_item_bytes`. Anything the save
    rejects up front (not a list, over the item cap) costs nothing.
    """
    if not isinstance(raw_items, list) or len(raw_items) > MAX_IMPORT_ITEMS:
        return 0
    serialized = _session_item_bytes(raw_items)
    return _IMPORT_SAVE_COST_PER_BYTE * serialized + _IMPORT_SAVE_COST_PER_ITEM * len(raw_items)


def _admits_save(in_flight_costs: Iterable[int], cost: int | None) -> bool:
    """Whether a save of estimated ``cost`` may start beside ``in_flight_costs``.

    ``None`` is a session still undecoded (a chunked one, so large): it counts
    as the most expensive. See :data:`_LOCAL_IMPORT_IN_FLIGHT_EXTRA_COST`.
    """
    costs = list(in_flight_costs)
    if not costs:
        return True
    if cost is None:
        return sum(costs) <= _LOCAL_IMPORT_IN_FLIGHT_EXTRA_COST
    costs.append(cost)
    return sum(costs) - max(costs) <= _LOCAL_IMPORT_IN_FLIGHT_EXTRA_COST


def _session_item_bytes(raw_items: object) -> int:
    """Approximate serialized size of one streamed session's items.

    Runs in a thread: a near-cap session is tens of MiB, and encoding item by
    item lets the event loop take the GIL back between items.
    """
    if not isinstance(raw_items, list) or len(raw_items) > MAX_IMPORT_ITEMS:
        return 0
    size = 0
    for raw in raw_items:
        try:
            size += len(json.dumps(raw, ensure_ascii=False, separators=(",", ":"), default=str))
        except (TypeError, ValueError):
            continue
    return size


@dataclass(frozen=True)
class ImportProgress:
    """Sessions processed so far in a host import, for a progress readout.

    ``total`` is ``None`` until the host knows how many sessions it will send.
    """

    done: int
    total: int | None
    # How many of ``done`` the host skipped unread because the server already
    # has them (see ``skip_external_session_ids``).
    skipped: int = 0


# Process-local cache of the external ids an interrupted batch already stored,
# per (user, host), so its re-run can tell the host to skip them. Best effort:
# a restart or another replica just re-reads everything (the server dedupes).
_CONTINUE_SKIP_TTL_S = 15 * 60
_CONTINUE_SKIP_MAX_ENTRIES = 1024
_CONTINUE_SKIP_IDS: WorkspaceScopedCache[tuple[str | None, str], tuple[str, ...]] = (
    WorkspaceScopedCache(
        lambda: cachetools.TTLCache(maxsize=_CONTINUE_SKIP_MAX_ENTRIES, ttl=_CONTINUE_SKIP_TTL_S)
    )
)


def _continue_skip_ids(user_id: str | None, host_id: str) -> list[str]:
    """Ids the last interrupted batch import from this host already has."""
    return list(_CONTINUE_SKIP_IDS.get((user_id, host_id), ()))


def _remember_continue_skip_ids(user_id: str | None, host_id: str, ids: Iterable[str]) -> None:
    """Remember the newest ids an interrupted batch import has, for its re-run."""
    newest = list(dict.fromkeys(reversed(list(ids))))[:MAX_IMPORT_SKIP_IDS]
    if newest:
        _CONTINUE_SKIP_IDS[(user_id, host_id)] = tuple(newest)


async def _still_imported_ids(conversation_store: ConversationStore, ids: list[str]) -> list[str]:
    """The remembered ids the store still records; a deleted session must be read again."""
    if not ids:
        return []
    try:
        present = await asyncio.to_thread(conversation_store.existing_external_session_ids, ids)
    except NotImplementedError:
        return []
    return [sid for sid in ids if sid in present]


def _host_skips_known(host_conn: object) -> bool:
    """Whether the host can skip sessions the server already has, unread."""
    capabilities = getattr(getattr(host_conn, "hello", None), "capabilities", None) or ()
    return CAP_IMPORT_SKIP_KNOWN in capabilities


def _skips_known_imports(host_conn: object) -> bool:
    """Whether a re-run skips the sessions the server already has.

    Needs the host's capability and the live import_skip_known gate. The import
    route asks this before any store probe, so a host that cannot use the answer,
    or a deployment that has not turned the gate on, costs no database reads.
    """
    return _host_skips_known(host_conn) and import_skip_known_enabled()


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
    if isinstance(status, str) and isinstance(updated_at, int) and host_is_live(host):
        message = (
            f"{label} isn't connected right now{seen}. It usually reconnects within a "
            "minute — try again shortly, or restart `omnigent host` on that machine."
        )
    else:
        message = (
            f"{label} is offline{seen}. Start `omnigent host` on that machine, then try again."
        )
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
    deadline_s: float | None = None,
    skip_external_session_ids: Sequence[str] = (),
) -> AsyncGenerator[Mapping[str, Any] | ImportProgress, None]:
    """Yield requested local sessions one at a time as they stream in.

    Sends a recent or exact import frame and drains the per-request queue the
    tunnel fills: each ``host.import_local_session`` frame yields one session
    dict (``{total, external_session_id, workspace, items, title, source}``),
    each heartbeat an :class:`ImportProgress`; the terminal
    ``host.import_local_done`` ends the stream. The caller persists each session
    as it arrives, so a large batch never buffers in one frame.

    :param ping_interval_s: The tunnel's ping cadence. When given, a tunnel that
        has been silent for :data:`_HOST_STALE_PING_MULTIPLE` intervals fails
        fast with ``host_unreachable`` instead of being waited on.
    :param deadline_s: Whole-stream budget; defaults to
        :data:`_LOCAL_IMPORT_STREAM_DEADLINE_S`.
    :param skip_external_session_ids: Sessions the server already has; sent to
        a host that advertises :data:`CAP_IMPORT_SKIP_KNOWN` with a batch request.
    :raises LocalImportError: If the host is unreachable, disconnects, stops
        responding, or the deadline passes.
    :raises OmnigentError: If the host reports a read failure.
    """
    if ping_interval_s is not None:
        last_frame_at = getattr(host_conn, "last_frame_at", None)
        if isinstance(last_frame_at, (int, float)):
            silent_for = time.time() - last_frame_at
            if silent_for > ping_interval_s * _HOST_STALE_PING_MULTIPLE:
                raise LocalImportError(
                    f"host '{host_conn.host_id}' has sent nothing for {silent_for:.0f}s",
                    import_code=ImportErrorCode.HOST_UNREACHABLE,
                    details={"silent_seconds": int(silent_for)},
                )
    request_id = secrets.token_hex(8)
    # The one place every import request reaches its host: the host's heartbeat
    # task and per-session frames run only while this live flag asks for them.
    progress = import_progress_enabled()
    request_frame = (
        HostImportLocalByIdFrame(
            request_id=request_id,
            source=source,
            session_id=session_id,
            allow_session_chunks=True,
            progress=progress,
        )
        if session_id is not None
        else HostImportLocalFrame(
            request_id=request_id,
            source=source,
            limit=limit,
            allow_session_chunks=True,
            progress=progress,
            skip_external_session_ids=(
                list(skip_external_session_ids) if _host_skips_known(host_conn) else []
            ),
        )
    )
    frame = encode_host_frame(request_frame)
    queue: asyncio.Queue[tuple[str, Mapping[str, Any]]] = asyncio.Queue()
    host_conn.pending_import_local[request_id] = queue
    if progress:
        host_conn.pending_import_progress.add(request_id)
    stream_deadline_s = deadline_s if deadline_s is not None else _LOCAL_IMPORT_STREAM_DEADLINE_S
    deadline = None if stream_deadline_s is None else time.monotonic() + stream_deadline_s
    frame_timeout = _HOST_IMPORT_TIMEOUT_S
    finished = False
    try:
        try:
            host_registry.send_text(host_conn, frame)
        except ConnectionError as exc:
            raise LocalImportError(
                f"host '{host_conn.host_id}' connection lost during import",
                import_code=ImportErrorCode.HOST_DISCONNECTED,
            ) from exc
        while True:
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                raise _time_limit_error()
            # Decide which bound fired here, not by re-reading the clock: a coarse
            # event-loop clock (uvloop) can fire a hair early, reading as a silent host.
            deadline_bound = remaining is not None and remaining <= frame_timeout
            try:
                kind, data = await asyncio.wait_for(
                    queue.get(), timeout=remaining if deadline_bound else frame_timeout
                )
            except TimeoutError as exc:
                if deadline_bound:
                    raise _time_limit_error() from exc
                raise LocalImportError(
                    f"host '{host_conn.host_id}' stalled mid-import "
                    f"(no session within {frame_timeout:.0f}s)",
                    import_code=ImportErrorCode.HOST_UNRESPONSIVE,
                    details={"silent_seconds": int(frame_timeout)},
                ) from exc
            if kind == "disconnected":
                raise LocalImportError(
                    f"host '{host_conn.host_id}' disconnected mid-import",
                    import_code=ImportErrorCode.HOST_DISCONNECTED,
                )
            if kind == "progress":
                # A chunk slice ({}) only proves the host is alive; a heartbeat
                # also carries the host's count.
                done = data.get("done")
                if isinstance(done, int):
                    total = data.get("total")
                    skipped = data.get("skipped")
                    yield ImportProgress(
                        done=done,
                        total=total if isinstance(total, int) else None,
                        skipped=skipped if isinstance(skipped, int) else 0,
                    )
                continue
            if kind == "session":
                yield data
                continue
            # "done"
            finished = True
            if data.get("status") != "ok":
                if mentions_missing_sqlite(data.get("error")):
                    # An older host imports sqlite3 eagerly, so a Python built
                    # without it fails the whole read; say how to fix it.
                    raise missing_sqlite_error()
                # Re-running reads the same files, so it isn't retryable. Only a
                # classified host failure carries its own fixed message; any other
                # text can name local paths, so it is logged and not shown.
                host_error = data.get("error")
                if data.get("import_code") == ImportErrorCode.HOST_READ_FAILED and isinstance(
                    host_error, str
                ):
                    message = host_error
                else:
                    _logger.warning("The host could not read its local sessions: %s", host_error)
                    message = "The machine couldn't read its local sessions."
                raise LocalImportError(
                    message,
                    import_code=ImportErrorCode.HOST_READ_FAILED,
                    code=ErrorCode.INTERNAL_ERROR,
                )
            # Unread sessions send no frame; their count and reasons still reach
            # the caller so the tally covers every target.
            if stats is not None:
                stats["host_failed"] = int(data.get("failed") or 0)
                stats["host_skipped"] = int(data.get("skipped") or 0)
                raw_failures = data.get("failures")
                stats["host_failures"] = (
                    [entry for entry in raw_failures if isinstance(entry, dict)]
                    if isinstance(raw_failures, list)
                    else []
                )
            return
    finally:
        host_conn.pending_import_local.pop(request_id, None)
        if progress:
            host_conn.pending_import_progress.discard(request_id)
        if not finished:
            # Stop the host reading transcripts nobody will persist (deadline,
            # client gone, or an error here). Older hosts ignore the frame.
            with contextlib.suppress(Exception):
                host_registry.send_text(
                    host_conn, encode_host_frame(HostImportLocalCancelFrame(request_id=request_id))
                )


def _time_limit_error() -> LocalImportError:
    """The stream deadline passed; the caller restates it with the batch's progress."""
    return LocalImportError(
        "local import reached its time limit",
        import_code=ImportErrorCode.TIME_LIMIT_REACHED,
        code=ErrorCode.INTERNAL_ERROR,
        http_status=503,
    )


def _interrupted_import_error(
    exc: LocalImportError,
    *,
    host: object | None,
    processed: int,
    imported: int,
    total: int | None,
    already_imported: int = 0,
    host_skips_known: bool = True,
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
    if code == ImportErrorCode.HOST_DISCONNECTED:
        message = (
            f"{label} disconnected {progress}. Reconnect it (run `omnigent host`) and "
            "import again — sessions already imported are skipped."
        )
    elif code == ImportErrorCode.HOST_UNRESPONSIVE:
        silent = exc.details.get("silent_seconds")
        quiet = f" (nothing for {silent} s)" if isinstance(silent, int) else ""
        message = (
            f"{label} stopped responding {progress}{quiet}. Check that the machine is "
            "awake and `omnigent host` is running, then import again — sessions "
            "already imported are skipped."
        )
    elif code == ImportErrorCode.HOST_UNREACHABLE:
        silent = exc.details.get("silent_seconds")
        quiet = f" (nothing heard for {_ago(silent)})" if isinstance(silent, int) else ""
        message = (
            f"{label} isn't responding{quiet}. Check that the machine is awake and "
            "online and `omnigent host` is running, then try again."
        )
    elif code == ImportErrorCode.TIME_LIMIT_REACHED:
        # Sessions already there count: the re-run continues from all of them.
        have = imported + already_imported
        count = f"{have}{of_total}" if total is not None else f"{have} session(s)"
        if host_skips_known:
            message = (
                f"Imported {count} before the time limit — run it again to continue; "
                "already imported sessions are skipped."
            )
        else:
            # This host re-reads every session on a re-run, so the same slow
            # reads can hit the limit again at the same point.
            message = (
                f"Imported {count} before the time limit. Import fewer sessions at a "
                "time, or update Omnigent on that machine so a re-run skips the ones "
                "already imported."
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
    only a reason, which means the transcript couldn't be read, unless it is
    the loaders' "has no importable history" (an empty session).
    """
    code = entry.get("code")
    if isinstance(code, str) and code:
        return code
    reason = entry.get("reason")
    if mentions_missing_sqlite(reason):
        return ImportErrorCode.HOST_PYTHON_MISSING_SQLITE
    if reports_empty_session(reason):
        return ImportErrorCode.SESSION_EMPTY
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
                read_failure=failure.read_failure,
                error_id=failure.error_id,
            ),
        )
    outcome = "error" if error is not None else ("partial" if failures else "ok")
    log = _logger.warning if error is not None else _logger.info
    log(
        "Local session import finished (%s): imported=%d already_imported=%d failed=%d skipped=%d",
        outcome,
        counts.get("imported", 0),
        counts.get("already_imported", 0),
        counts.get("failed", 0),
        counts.get("skipped", 0),
        extra=debug_event(
            "import_local_finished",
            route=route,
            source=source,
            outcome=outcome,
            imported=counts.get("imported", 0),
            already_imported=counts.get("already_imported", 0),
            failed=counts.get("failed", 0),
            skipped=counts.get("skipped", 0),
            total=counts.get("total"),
            code=error.import_code if error is not None else None,
            error_id=(error.error_id or None) if error is not None else None,
            failure_codes=",".join(f"{code}:{n}" for code, n in sorted(failure_codes.items()))
            or None,
            duration_ms=int((time.monotonic() - started_at) * 1000),
        ),
    )


def _already_imported_error(message: str, session_id: str) -> LocalImportError:
    """The 409 for a duplicate import, naming the session that already exists."""
    return LocalImportError(
        message,
        import_code=ImportErrorCode.ALREADY_IMPORTED,
        code=ErrorCode.CONFLICT,
        details={"session_id": session_id},
    )


# Strong refs to rollbacks that outlive their cancelled request.
# custom-lint: disable-next=workspace-scoped-cache -- holds task objects, no tenant keys
_PENDING_ROLLBACKS: set[asyncio.Task[None]] = set()


async def _to_thread_settled(func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Run ``func`` in a worker thread; a cancelled caller waits for the thread before raising.

    ``asyncio.to_thread`` reports cancellation as soon as its caller is cancelled, while
    the thread keeps writing, so a cleanup that followed would race that write. Here the
    caller waits until the thread has finished, unless the thread never started.
    """
    loop = asyncio.get_running_loop()
    lock = threading.Lock()
    phase = ["pending"]
    finished = threading.Event()
    context = contextvars.copy_context()

    def run() -> Any:
        with lock:
            if phase[0] != "pending":
                return None
            phase[0] = "running"
        try:
            return context.run(func, *args, **kwargs)
        finally:
            finished.set()

    try:
        return await loop.run_in_executor(None, run)
    except asyncio.CancelledError:
        with lock:
            started = phase[0] == "running"
            phase[0] = "cancelled"
        while started and not finished.is_set():
            with contextlib.suppress(asyncio.CancelledError):
                await loop.run_in_executor(None, finished.wait)
        raise


async def _rollback_import(conversation_store: ConversationStore, conversation_id: str) -> None:
    """Delete a half-written import; logged, never raised over the original error."""
    try:
        await conversation_store.delete_conversation(conversation_id)
    except Exception:
        _logger.exception("Could not roll back partial import %s", conversation_id)


def _rollback_import_in_background(
    conversation_store: ConversationStore,
    write: asyncio.Future[None],
    created: list[str],
) -> asyncio.Task[None]:
    """Roll back a cancelled import whose write did not commit, once the write has finished."""

    async def _run() -> None:
        try:
            await write
        except BaseException:  # noqa: BLE001 - a failed or cancelled write is partial either way
            # Stopped before the dedupe key was written, so the row is partial.
            if created:
                await _rollback_import(conversation_store, created[0])
            return
        # Committed: the caller never saw the result, but the import is whole and
        # a re-run reports it as already imported, so it is kept.

    task = asyncio.get_running_loop().create_task(_run())
    _PENDING_ROLLBACKS.add(task)
    task.add_done_callback(_PENDING_ROLLBACKS.discard)
    return task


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


def _session_store_error(
    conversation_store: ConversationStore, exc: BaseException
) -> LocalImportError:
    """The classified failure for a non-Omnigent error persisting one session.

    A store-classified error carries its own actionable message; anything else
    is :func:`_internal_session_error`.
    """
    classified = _classify_store_error(conversation_store, exc)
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
        check constraint). ``archived`` files the session under Archived sessions
        when the harness had archived it. ``request_headers`` are the import request's;
        the desktop app's browser-tool header labels the session as on a create.
        Caller handles the already-imported / force decision first. Returns
        ``(conversation id, title)``.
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
                # Only the host's owner may bind it, as POST /v1/sessions
                # already requires; a None host_store or user_id (auth off)
                # skips the check, as on the session-create path.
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

        def _create() -> Any:
            return conversation_store.create_conversation(
                title=title,
                agent_id=agent_id,
                host_id=resolved_host_id,
                workspace=workspace,
                conversation_id=conversation_id,
                project_id=resolved_create.project_id,
            )

        # Set once the row exists, so a rollback knows what to delete even when
        # a later write raised or the request was cancelled mid-write.
        created: list[str] = []
        # Set when the request is cancelled; a write that has not yet reached its
        # dedupe key then stops there, so its rollback removes the partial row.
        abandoned = asyncio.Event()

        async def _already_imported(existing: Any | None) -> LocalImportError:
            # Name the session that holds the import; a store may assign its own
            # ids, so the requested id is only the last resort.
            if existing is None:
                existing = await asyncio.to_thread(
                    conversation_store.find_conversation_by_external_session_id,
                    external_session_id,
                )
            return _already_imported_error(
                "This source session has already been imported",
                existing.id if existing is not None else conversation_id,
            )

        async def _write() -> None:
            # Replacement runs only after the ownership and project checks pass,
            # so a rejected import leaves the existing session intact.
            # A prior row under this same id is dropped first, keeping its host
            # binding; any other prior row is dropped once this import lands.
            if replace_conversation_id == conversation_id:
                await conversation_store.delete_conversation(
                    conversation_id, preserve_host_binding=resolved_host_id
                )
            try:
                conversation = await _to_thread_settled(_create)
            except ConversationAlreadyExistsError as exc:
                # The deterministic id is taken by a finished import, or by a row
                # a crash left half-written; both are reported, never replaced.
                existing = await _to_thread_settled(
                    conversation_store.get_conversation, conversation_id
                )
                raise await _already_imported(existing) from exc
            # A store may assign its own id, so every
            # later write targets the created row, not the requested id.
            created.append(conversation.id)
            await _to_thread_settled(
                conversation_store.append, conversation.id, _anchor_compactions(items)
            )
            labels = {
                **native_agent.presentation_labels,
                IMPORT_SOURCE_LABEL_KEY: source,
                IMPORT_EXTERNAL_SESSION_ID_LABEL_KEY: external_session_id,
                **browser_agent_tools_creation_labels(request_headers or {}),
            }
            await _to_thread_settled(conversation_store.set_labels, conversation.id, labels)
            if archived:
                await _to_thread_settled(
                    conversation_store.update_conversation_with_changes,
                    conversation.id,
                    archived=True,
                )
            if permission_store is not None and user_id is not None:
                await _to_thread_settled(permission_store.ensure_user, user_id)
                await _to_thread_settled(
                    permission_store.grant,
                    user_id,
                    conversation.id,
                    LEVEL_OWNER,
                )
            # Last: the external id is the dedupe key, so the source session only
            # counts as imported once everything above has landed. Past this point
            # the import is committed and a cancelled request no longer undoes it.
            if abandoned.is_set():
                raise _ImportAbandonedError(external_session_id)
            await _to_thread_settled(
                conversation_store.set_external_session_id,
                conversation.id,
                external_session_id,
            )

        # Shielded: a cancelled request (client gone, deadline, shutdown) must
        # not interrupt the writes half-way; the rollback then waits for them
        # to finish before deleting, so nothing is written after the delete.
        write = asyncio.ensure_future(_write())
        try:
            await asyncio.shield(write)
        except Exception:
            if created:
                await _rollback_import(conversation_store, created[0])
            raise
        except BaseException:
            abandoned.set()
            cleanup = _rollback_import_in_background(conversation_store, write, created)
            _join_import_source_cleanup(source, external_session_id, cleanup)
            raise
        if replace_conversation_id is not None and replace_conversation_id != created[0]:
            await conversation_store.delete_conversation(replace_conversation_id)
        return created[0], title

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

        project_explicit = "project_id" in body.model_fields_set
        if agent_scope_enabled(request):
            body.project_id = await asyncio.to_thread(
                request.app.state.agent_session_scope.project_for_create,
                request,
                existing.id if existing is not None else None,
                body.project_id,
                project_explicit,
            )
        project_id = body.project_id
        try:
            session_id, _title = await _persist_import(
                source=body.source,
                external_session_id=body.external_session_id,
                items=items,
                workspace=body.workspace,
                user_id=user_id,
                native_title=body.title,
                project_id=project_id,
                project_explicit=project_explicit,
                host_id=body.host_id,
                archived=body.archived,
                replace_conversation_id=existing.id if existing is not None else None,
                request_headers=request.headers,
            )
        except (OmnigentError, HTTPException):
            # Already a deliberate response (e.g. an unknown project, or the
            # host-ownership 403/404).
            raise
        except Exception as exc:
            # A storage failure the backend recognizes gets its status and message;
            # anything else is `internal` with the id of its log line.
            failure = _session_store_error(conversation_store, exc)
            error_id = failure.details.get("error_id")
            add_audit_attrs(
                import_code=failure.import_code,
                error_id=error_id if isinstance(error_id, str) else None,
            )
            raise failure from exc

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

    def _local_import_concurrency(request: Request) -> int:
        """Concurrent saves for this host import, as the deployment configured it.

        Read per request, inside its request context, so a deployment can tune
        it per workspace; any failure of that read falls back to the default.
        Off while the import_concurrent_saves gate is off, whatever is configured.
        """
        if not import_concurrent_saves_enabled():
            return LOCAL_IMPORT_CONCURRENCY
        concurrency_fn = getattr(request.app.state, "import_save_concurrency", None)
        if concurrency_fn is None:
            return LOCAL_IMPORT_CONCURRENCY
        try:
            raw = concurrency_fn() if callable(concurrency_fn) else concurrency_fn
            if not isinstance(raw, int | float | str):
                raise TypeError(f"expected a number, got {type(raw).__name__}")
            value = int(raw)
        except Exception:  # a broken override must not fail the import
            _logger.warning("import_save_concurrency failed; using the default", exc_info=True)
            return LOCAL_IMPORT_CONCURRENCY
        return min(max(value, 1), _LOCAL_IMPORT_MAX_CONCURRENCY)

    async def _import_local_core(
        body: LocalImportRequest,
        user_id: str | None,
        host_conn: HostConnection,
        counts: dict[str, int],
        failures: list[ImportFailureRef],
        request_headers: Mapping[str, str],
        project_id: str | None = None,
        *,
        skipped_sessions: list[ImportFailureRef] | None = None,
        host: object | None = None,
        ping_interval_s: float | None = None,
        concurrency: int = 1,
    ) -> AsyncIterator[ImportedSessionRef | ImportProgress]:
        """Import the host's requested sessions, up to ``concurrency`` saves at once.

        Keeps reading the host's stream while earlier sessions save, bounded by
        ``concurrency`` saves and their estimated memory (:func:`_admits_save`);
        refs come out as saves finish, so their order may differ from the host's.
        Yields one ref per newly imported session, plus an :class:`ImportProgress`
        after each processed session and each host heartbeat, and tracks the
        running tally in ``counts`` (``imported`` / ``already_imported`` /
        ``failed`` / ``skipped``); each failed session appends an
        :class:`ImportFailureRef` (with a reason) to ``failures``, so
        ``len(failures) == counts["failed"]``, and each skipped one (no history
        to import) to ``skipped_sessions``.
        Persists each session as its frame arrives, so a large batch never
        buffers. Raises if the host read drops mid-stream, after the saves
        already started have finished (retry is idempotent, and re-import of a
        success comes back as already-imported, never a duplicate); a
        :class:`LocalImportError` raised for the host's liveness carries a message
        naming the machine and how far the batch got.
        """
        assert host_registry is not None  # guaranteed by _resolve_import_target
        # Each session carries its own source (an "all" import mixes harnesses),
        # falling back to the request source for a single-harness import.
        valid_sources = set(get_args(ImportSource))
        counts["imported"] = 0
        counts["already_imported"] = 0
        counts["failed"] = 0
        counts["skipped"] = 0
        skipped_refs = skipped_sessions if skipped_sessions is not None else []
        # The host's own count (including sessions it failed to read, which
        # send no frame) and the batch size, from heartbeats and session frames.
        host_done = 0
        total: int | None = None
        # Sessions the host skipped unread because an interrupted run already
        # has them: already imported, folded into the tally as they're reported.
        host_skipped = 0
        # Keyed by the registry's canonical id, whatever spelling the client used.
        # The one place remembered ids are probed: only for a re-run whose host can
        # skip them, while the import_skip_known gate is on.
        skip_ids = (
            await _still_imported_ids(
                conversation_store, _continue_skip_ids(user_id, host_conn.host_id)
            )
            if body.session_id is None and _skips_known_imports(host_conn)
            else []
        )
        # External ids this run confirmed are in the store (imported or
        # already there), remembered if the run stops early.
        confirmed: list[str] = []

        def _note_skipped(reported: int) -> None:
            nonlocal host_skipped
            if reported > host_skipped:
                counts["already_imported"] += reported - host_skipped
                host_skipped = reported

        def _fail(
            external_session_id: object,
            source: object,
            reason: str,
            code: str = ImportErrorCode.SESSION_UNREADABLE,
            error_id: str | None = None,
            read_failure: str | None = None,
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
                    retryable=import_code_is_retryable(code),
                    error_id=error_id,
                    read_failure=read_failure,
                )
            )

        def _skip(external_session_id: object, source: object, reason: str, code: str) -> None:
            counts["skipped"] += 1
            skipped_refs.append(
                ImportFailureRef(
                    external_session_id=(
                        external_session_id if isinstance(external_session_id, str) else None
                    ),
                    source=source if isinstance(source, str) else None,
                    reason=reason,
                    code=code,
                    retryable=import_code_is_retryable(code),
                )
            )

        def _processed() -> int:
            return (
                counts["imported"]
                + counts["already_imported"]
                + counts["failed"]
                + counts["skipped"]
            )

        async def _import_one(session: dict[str, Any]) -> ImportedSessionRef | None:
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
                return None
            # The guard above rejected None and anything outside valid_sources
            # (get_args(ImportSource), which excludes "all"), so this is a
            # concrete harness — narrow off the request's ImportSource | "all".
            source = cast(ImportSource, source)
            async with _hold_import_source(source, external_session_id):
                try:
                    existing = await asyncio.to_thread(
                        conversation_store.find_conversation_by_external_session_id,
                        external_session_id,
                    )
                    if existing is not None:
                        counts["already_imported"] += 1
                        confirmed.append(external_session_id)
                        return None
                    # Off the event loop: a near-cap session is 100,000 validations,
                    # and other saves of the same import run meanwhile.
                    items = await asyncio.to_thread(
                        lambda: [
                            ImportItemInput.model_validate(raw).to_item() for raw in raw_items
                        ]
                    )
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
                        confirmed.append(external_session_id)
                        return None
                    if isinstance(exc, LocalImportError):
                        code = exc.import_code
                    elif exc.code == ErrorCode.INVALID_INPUT:
                        code = ImportErrorCode.SESSION_UNREADABLE
                    else:
                        code = ImportErrorCode.INTERNAL
                    _fail(external_session_id, source, exc.message, code)
                    return None
                except ValueError:
                    _fail(
                        external_session_id, source, "This session's data could not be imported."
                    )
                    return None
                except HTTPException:
                    # The host can lose ownership between the up-front check and this
                    # save, so a failure here fails only this session.
                    _fail(
                        external_session_id,
                        source,
                        "This session's host is no longer available to you.",
                        ImportErrorCode.INVALID_REQUEST,
                    )
                    return None
                except Exception as exc:  # noqa: BLE001 - one session's failure must not end the batch
                    # Storage errors (gRPC, DB driver, encryption) are not
                    # OmnigentErrors. Left uncaught they ended the whole stream
                    # mid-body, which the browser saw as a bare "network error".
                    failure = _session_store_error(conversation_store, exc)
                    error_id = failure.details.get("error_id")
                    _fail(
                        external_session_id,
                        source,
                        failure.message,
                        failure.import_code,
                        error_id if isinstance(error_id, str) else None,
                    )
                    return None
                counts["imported"] += 1
                confirmed.append(external_session_id)
                return ImportedSessionRef(session_id=session_id, title=title)

        # Set by the stream to the sessions the host couldn't read (no frame
        # arrives for them): a count (every host) plus per-session reasons (newer
        # hosts). Folded into ``failed`` after the loop.
        stats: dict[str, Any] = {}
        stream = _stream_local_sessions_from_host(
            host_registry=host_registry,
            host_conn=host_conn,
            source=body.source,
            limit=body.limit,
            session_id=body.session_id,
            stats=stats,
            ping_interval_s=ping_interval_s,
            skip_external_session_ids=skip_ids,
        )

        async def _pull() -> Any:
            try:
                return await stream.__anext__()
            except StopAsyncIteration:
                return _STREAM_END

        def _close_stream() -> None:
            # Closing a stream parked at a yield runs its cleanup, which tells
            # the host to stop.
            _keep_until_done(asyncio.get_running_loop().create_task(stream.aclose()))

        max_saves = max(1, concurrency)
        loop = asyncio.get_running_loop()
        # Each save task and the estimated memory of the session it holds.
        in_flight: dict[asyncio.Task[ImportedSessionRef | None], int] = {}

        def _may_start_save(cost: int | None) -> bool:
            """Whether the waiting session may start a save now.

            A save starts beside others only while the live import_concurrent_saves
            gate is on, read at each such admission, so turning it off admits nothing
            new beside the saves already running.
            """
            if not in_flight:
                return True
            return (
                max_saves > 1
                and import_concurrent_saves_enabled()
                and _admits_save(in_flight.values(), cost)
            )

        next_frame: asyncio.Task[Any] | None = None
        # A session read but not yet admitted, and its cost (None: undecoded).
        waiting_session: Any = None
        waiting_cost: int | None = None
        # Reading more frames; ``stream_open`` stays set until the stream
        # itself has finished (ended or raised), which a deadline cut doesn't do.
        streaming = True
        stream_open = True
        stream_error: Exception | None = None
        # The stream stops at its own deadline; saves already running get a grace
        # period past it, then are cancelled (and rolled back).
        drain_by = (
            None
            if _LOCAL_IMPORT_STREAM_DEADLINE_S is None
            else time.monotonic() + _LOCAL_IMPORT_STREAM_DEADLINE_S + _LOCAL_IMPORT_DRAIN_GRACE_S
        )
        try:
            while streaming or in_flight or waiting_session is not None:
                if waiting_session is not None and _may_start_save(waiting_cost):
                    session, waiting_session = waiting_session, None
                    if isinstance(session, LazyImportSessionPayload):
                        session = await asyncio.to_thread(session.take)
                        if max_saves > 1:
                            waiting_cost = await asyncio.to_thread(
                                _session_save_cost, session.get("items")
                            )
                    # Copies this context (request, workspace, audit) like to_thread.
                    save = loop.create_task(_import_one(session))
                    in_flight[save] = waiting_cost or 0
                if (
                    streaming
                    and next_frame is None
                    and waiting_session is None
                    and len(in_flight) < max_saves
                ):
                    next_frame = loop.create_task(_pull())
                waiting: set[asyncio.Task[Any]] = set(in_flight)
                if next_frame is not None:
                    waiting.add(next_frame)
                done, _pending = await asyncio.wait(
                    waiting,
                    timeout=None if drain_by is None else max(0.0, drain_by - time.monotonic()),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not done:
                    # Saves still running this late would end past the proxy
                    # timeout. Undo them (none is reported or remembered); the
                    # re-run imports them.
                    for task in in_flight:
                        task.cancel()
                        _keep_until_done(task)
                    in_flight.clear()
                    # A host failure that ended the stream first is still the
                    # reason the import stopped.
                    if stream_error is None:
                        stream_error = _time_limit_error()
                    streaming = False
                    break
                for task in [t for t in done if t is not next_frame]:
                    in_flight.pop(task)
                    ref = task.result()
                    if ref is not None:
                        yield ref
                    yield ImportProgress(done=max(_processed(), host_done), total=total)
                if next_frame is None or next_frame not in done:
                    continue
                pulled = next_frame
                next_frame = None
                try:
                    session = pulled.result()
                except Exception as exc:  # noqa: BLE001 - raised once the saves in flight finish
                    streaming = stream_open = False
                    stream_error = exc
                    continue
                if session is _STREAM_END:
                    streaming = stream_open = False
                    continue
                if isinstance(session, ImportProgress):
                    _note_skipped(session.skipped)
                    host_done = max(host_done, session.done)
                    total = session.total if session.total is not None else total
                    if total is not None:
                        counts["total"] = total
                    yield ImportProgress(done=max(_processed(), host_done), total=total)
                    continue
                # A failed chunked session's placeholder carries ``total: 0``.
                if isinstance(session.get("total"), int) and session["total"] > 0:
                    total = session["total"]
                    counts["total"] = total
                waiting_session = session
                waiting_cost = (
                    None
                    if isinstance(session, LazyImportSessionPayload) or max_saves == 1
                    else await asyncio.to_thread(_session_save_cost, session.get("items"))
                )
        finally:
            # An early exit leaves saves here; each cancelled save rolls back
            # through _persist_import's shielded path. Nothing is awaited, since
            # this also runs under GeneratorExit.
            for task in in_flight:
                task.cancel()
                _keep_until_done(task)
            if next_frame is not None and not next_frame.done():
                # A pull cancelled mid-read runs the stream's cleanup itself; one
                # cancelled before it started is closed once it settles.
                next_frame.cancel()
                next_frame.add_done_callback(lambda _task: _close_stream())
            else:
                if next_frame is not None and not next_frame.cancelled():
                    next_frame.exception()  # consumed: an early exit dropped this frame
                if stream_open:
                    _close_stream()
        if stream_error is not None:
            if not isinstance(stream_error, LocalImportError):
                raise stream_error
            if body.session_id is None:
                _remember_continue_skip_ids(user_id, host_conn.host_id, [*skip_ids, *confirmed])
            raise _interrupted_import_error(
                stream_error,
                host=host,
                processed=_processed(),
                imported=counts["imported"],
                already_imported=counts["already_imported"],
                total=total,
                host_skips_known=_skips_known_imports(host_conn),
            ) from stream_error
        _note_skipped(int(stats.get("host_skipped", 0)))
        if body.session_id is None:
            # Ran to the end: nothing left to continue.
            _CONTINUE_SKIP_IDS.pop((user_id, host_conn.host_id), None)
        # Fold in sessions the host enumerated but couldn't read. Newer hosts send
        # a per-session reason; older hosts send only a count, so synthesize a
        # generic reason for each so ``failed`` still equals ``len(failures)``.
        host_failures = stats.get("host_failures") or []
        if host_failures:
            for entry in host_failures:
                reason = str(entry.get("reason") or "This session could not be read on the host.")
                code = _host_failure_code(entry)
                if code in SKIPPED_IMPORT_CODES:
                    _skip(entry.get("external_session_id"), entry.get("source"), reason, code)
                    continue
                if code == ImportErrorCode.HOST_PYTHON_MISSING_SQLITE:
                    # A legacy host's raw ImportError text isn't actionable.
                    reason = MISSING_SQLITE_MESSAGE
                read_failure = entry.get("read_failure")
                _fail(
                    entry.get("external_session_id"),
                    entry.get("source"),
                    reason,
                    code,
                    read_failure=(
                        read_failure if read_failure in SESSION_READ_FAILURE_REASONS else None
                    ),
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
        user_id, host_conn, host = _resolve_import_target(request, body)
        counts: dict[str, int] = {}
        sessions: list[ImportedSessionRef] = []
        failures: list[ImportFailureRef] = []
        skipped_sessions: list[ImportFailureRef] = []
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
                error_id=error.error_id if error is not None else None,
                imported=counts.get("imported", 0),
                already_imported=counts.get("already_imported", 0),
                failed=counts.get("failed", 0),
                skipped=counts.get("skipped", 0),
            )

        try:
            async for event in _import_local_core(
                body,
                user_id,
                host_conn,
                counts,
                failures,
                request.headers,
                project_id,
                skipped_sessions=skipped_sessions,
                host=host,
                ping_interval_s=_ping_interval_s(request),
                # Serial, as before: this is the fallback for clients without
                # the stream, and its session list keeps the host's order.
                concurrency=1,
            ):
                if isinstance(event, ImportedSessionRef):
                    sessions.append(event)
        except OmnigentError as exc:
            report = _record_local_import_failure(exc)
            _finish(report)
            return JSONResponse(
                status_code=exc.http_status,
                content={"error": {**exc.details, **report.body(), "code": exc.code}},
            )
        except Exception as exc:  # noqa: BLE001 - classified body instead of a bare 500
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
            skipped=counts.get("skipped", 0),
            skipped_sessions=skipped_sessions,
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
        as its save finishes (several save at once, so not in the host's order),
        so the caller lists sessions as they arrive rather than waiting out the
        whole batch, and ``{"event": "progress", "done",
        "total"}`` lines as the host works through the batch. Each session that
        could not be imported emits one ``{"event": "failed",
        "external_session_id", "source", "reason"}`` line (after the successes),
        each one skipped because it has no history one ``{"event": "skipped",
        ...}`` line (same shape, code ``session_empty``), and a terminal
        ``{"event": "done", ...}`` carries the tally plus the full ``failures``
        and ``skipped_sessions`` lists. A mid-stream failure emits ``{"event": "error",
        "error_id", "message", "code", "retryable"}`` before ``done`` (the
        sessions read so far are already committed and a retry is idempotent).
        Request validation still fails ahead of the stream with the usual HTTP
        error.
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
        user_id, host_conn, host = _resolve_import_target(request, body)
        ping_interval_s = _ping_interval_s(request)
        concurrency = _local_import_concurrency(request)

        async def _events() -> AsyncIterator[bytes]:
            counts: dict[str, int] = {}
            failures: list[ImportFailureRef] = []
            skipped_sessions: list[ImportFailureRef] = []
            error: _ImportFailureReport | None = None
            started_at = time.monotonic()
            last_progress: tuple[int, int | None] | None = None
            try:
                async for event in _import_local_core(
                    body,
                    user_id,
                    host_conn,
                    counts,
                    failures,
                    request.headers,
                    project_id,
                    skipped_sessions=skipped_sessions,
                    host=host,
                    ping_interval_s=ping_interval_s,
                    concurrency=concurrency,
                ):
                    if isinstance(event, ImportProgress):
                        # Heartbeats and per-session updates often repeat a count.
                        if (event.done, event.total) != last_progress:
                            last_progress = (event.done, event.total)
                            yield _import_event_line(
                                {"event": "progress", "done": event.done, "total": event.total}
                            )
                        continue
                    yield _import_event_line(
                        {"event": "session", "session_id": event.session_id, "title": event.title}
                    )
            except Exception as exc:  # noqa: BLE001 - the stream must always end with done
                # The 200 + partial body is already sent, so report the failure inline;
                # a body that just stops reads as a network error and loses the tally.
                # Cancellation (client gone) is a BaseException and still propagates.
                error = _record_local_import_failure(exc)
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
            # A separate event so clients that predate it ignore it instead of
            # listing an empty session as a failure.
            for skipped in skipped_sessions:
                yield _import_event_line({"event": "skipped", **skipped.model_dump()})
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
                    "skipped": counts.get("skipped", 0),
                    "skipped_sessions": [skipped.model_dump() for skipped in skipped_sessions],
                    "total": total if isinstance(total, int) else None,
                    "complete": error is None,
                }
            )

        return StreamingResponse(_events(), media_type="application/x-ndjson")

    return router
