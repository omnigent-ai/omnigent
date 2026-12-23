"""API route for importing normalized local harness transcripts."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import json
import logging
import secrets
import shlex
import threading
import time
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from dataclasses import dataclass, field
from typing import Any, Literal, cast, get_args

from cachetools import TTLCache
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
from omnigent.inner._subprocess_lifecycle import await_joined
from omnigent.native.native_coding_agents import native_coding_agent_for_harness
from omnigent.server.agent_session_scope import agent_scope_enabled, require_session_scope
from omnigent.server.auth import LEVEL_OWNER, AuthProvider
from omnigent.server.feature_flags import (
    import_concurrent_saves_enabled,
    import_progress_enabled,
    import_skip_known_enabled,
)
from omnigent.server.host_registry import HostConnection, HostRegistry
from omnigent.server.known_errors import known_exception_error
from omnigent.server.routes._auth_helpers import require_access, require_user
from omnigent.server.routes._content_type import require_json_content_type
from omnigent.server.routes._host_launch import (
    host_absent_error,
    host_liveness_ttl_s,
    resolve_host_owner,
)
from omnigent.server.routes._session_create_validation import resolve_project_session_create
from omnigent.server.routes.host_tunnel import LazyImportSessionPayload, host_ping_interval_s
from omnigent.server.schemas import SessionCreateRequest
from omnigent.session_import import (
    IMPORT_EXTERNAL_SESSION_ID_LABEL_KEY,
    IMPORT_SOURCE_LABEL_KEY,
    MAX_IMPORT_ITEMS,
    ImportSource,
    title_from_items,
)
from omnigent.session_import.errors import (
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
    fields: dict[str, object] = field(default_factory=dict)

    def body(self) -> dict[str, object]:
        """The ``error`` payload of the buffered route's HTTP body."""
        return {
            **self.fields,
            "error_id": self.error_id,
            "message": self.message,
            "import_code": self.import_code,
            "retryable": self.retryable,
        }

    def stream_event(self) -> dict[str, object]:
        """The stream's ``{"event": "error", ...}`` line (import code as ``code``)."""
        return {
            **self.fields,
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
        fields = {
            key: value
            for key, value in exc.fields.items()
            if key not in ("import_code", "retryable", "code", "message", "event")
        }
        return _ImportFailureReport(error_id, exc.message, exc.import_code, exc.retryable, fields)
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
    history. ``force`` replaces an earlier import of that exact session with
    the host's current transcript, unless the caller doesn't own it or it was
    resumed in Omnigent.
    """

    host_id: str
    # A specific harness, or "all" to import from every supported harness on
    # the host in one batch (each imported session keeps its own source).
    source: ImportSource | Literal["all"]
    limit: int = Field(default=10, ge=1, le=1000)
    session_id: str | None = Field(default=None, min_length=1, max_length=128)
    force: bool = False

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
        if self.force and self.session_id is None:
            raise ValueError("replacing an import requires an exact session_id")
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
    shape of each ``{"event": "failed", ...}`` line on the stream endpoint, and of
    each skipped session (``{"event": "skipped", ...}``, code ``session_empty``): one
    that wasn't imported because it has no history.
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
    # Why the host couldn't read a ``session_unreadable`` session (a
    # ``SessionReadFailure``); ``None`` when the host didn't say (older hosts).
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
    # Sessions with no history, reported as skipped rather than failed; its length
    # equals ``skipped``.
    skipped: int = 0
    skipped_sessions: list[ImportFailureRef] = Field(default_factory=list)


class _IncompleteImportError(LocalImportError):
    """The import's own row exists without its external id, so that import never finished.

    The external id is written last, so a crash or shutdown mid-import leaves
    such a row. It is not counted as imported; ``--force`` replaces it.
    """

    def __init__(self, source: ImportSource, external_session_id: str) -> None:
        command = (
            f"{cli_invocation()} import --harness {source} "
            f"--session {shlex.quote(external_session_id)} --force"
        )
        super().__init__(
            f"This {source} session's earlier import did not finish. "
            f"Run `{command}` to replace it.",
            import_code=ImportErrorCode.IMPORT_INCOMPLETE,
            code=ErrorCode.CONFLICT,
        )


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
# A healthy host answers every ping, so a registered tunnel silent for longer
# than this many ping intervals is dead but not yet reaped (the ping loop only
# declares it dead at 3x); importing through it would just wait out a timeout.
_HOST_STALE_PING_MULTIPLE = 1.5
# Whole-stream budget for one host import. None imposes no deadline; a deployment whose
# proxies cut long responses sets one, so the import ends with an explicit "run it again"
# rather than a response cut mid-body.
_LOCAL_IMPORT_STREAM_DEADLINE_S: float | None = None
# How long saves still in flight may run past the stream deadline before they are cancelled
# (and rolled back), leaving room for the closing events.
_LOCAL_IMPORT_DRAIN_GRACE_S = 15.0
# Saves one host import runs at once; 1 is serial. A deployment raises it through create_app's
# ``import_save_concurrency`` (a value or a per-request callable), which takes effect only
# while the import_concurrent_saves gate is on.
LOCAL_IMPORT_CONCURRENCY = 1
_LOCAL_IMPORT_MAX_CONCURRENCY = 32
# Estimated memory of one save: its decoded items, their validated models and their JSON at
# once. Serialized bytes alone miss the per-item part, so a batch of large sessions could
# exhaust a replica.
_IMPORT_SAVE_COST_PER_BYTE = 2
_IMPORT_SAVE_COST_PER_ITEM = 1700
# Saves in flight, except the most expensive one, stay within this estimated cost, so a
# concurrent import peaks little above a serial one and two large sessions never save at once.
_LOCAL_IMPORT_IN_FLIGHT_EXTRA_COST = 64 * 1024 * 1024
# Strong refs to save tasks and stream closes that outlive their request (a cancelled client,
# a deadline overrun) until they finish rolling back; asyncio keeps only weak refs to tasks.
# custom-lint: disable-next=workspace-scoped-cache -- holds task objects, no tenant keys
_ABANDONED_IMPORT_TASKS: set[asyncio.Task[Any]] = set()
# What a stream pull returns once the host stream has ended.
_STREAM_END: Any = object()


def _keep_until_done(task: asyncio.Task[Any]) -> None:
    """Hold a strong ref to a task nobody awaits until it finishes."""
    _ABANDONED_IMPORT_TASKS.add(task)
    task.add_done_callback(_ABANDONED_IMPORT_TASKS.discard)


def _session_save_cost(session: Mapping[str, Any]) -> int:
    """Estimated in-memory cost of saving one streamed session.

    Sized by the session's serialized length as the host sent it (``serialized_chars``)
    and its item count, never by encoding the items again: the C encoder holds the GIL
    for a whole large item, so re-encoding would stall the replica the estimate guards.
    That length is at least the compact re-encode this estimate replaced, since the host
    encodes with separators and escapes non-ASCII, and a whole-session frame's length
    adds its envelope. A session the save rejects up front (not a list, over the item
    cap) costs nothing.
    """
    items = session.get("items")
    if not isinstance(items, list) or len(items) > MAX_IMPORT_ITEMS:
        return 0
    serialized = session.get("serialized_chars")
    if not isinstance(serialized, int):
        # Only a payload the tunnel built carries its size; the item count still bounds it.
        serialized = 0
    return _IMPORT_SAVE_COST_PER_BYTE * serialized + _IMPORT_SAVE_COST_PER_ITEM * len(items)


def _admits_save(in_flight_costs: Iterable[int], cost: int | None) -> bool:
    """Whether a save of estimated ``cost`` may start beside ``in_flight_costs``.

    ``None`` is a session still undecoded (a chunked one, so large): it counts as the most
    expensive. See :data:`_LOCAL_IMPORT_IN_FLIGHT_EXTRA_COST`.
    """
    costs = list(in_flight_costs)
    if not costs:
        return True
    if cost is None:
        return sum(costs) <= _LOCAL_IMPORT_IN_FLIGHT_EXTRA_COST
    costs.append(cost)
    return sum(costs) - max(costs) <= _LOCAL_IMPORT_IN_FLIGHT_EXTRA_COST


@dataclass(frozen=True)
class ImportProgress:
    """Sessions processed so far in a host import, for a progress readout.

    ``total`` is ``None`` until the host knows how many sessions it will send.
    """

    done: int
    total: int | None
    # How many of ``done`` the host skipped unread because the server already has them.
    skipped: int = 0


# Process-local record of the external ids an interrupted batch already stored, per (user,
# host), so its re-run can have the host skip them. Best effort: a restart or another replica
# re-reads the batch, and the server dedupes it.
_CONTINUE_SKIP_TTL_S = 15 * 60
_CONTINUE_SKIP_MAX_ENTRIES = 1024
_CONTINUE_SKIP_IDS: WorkspaceScopedCache[tuple[str | None, str], tuple[str, ...]] = (
    WorkspaceScopedCache(
        lambda: TTLCache(maxsize=_CONTINUE_SKIP_MAX_ENTRIES, ttl=_CONTINUE_SKIP_TTL_S)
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

    Needs the host's capability and the live import_skip_known gate. The import route asks
    this before any store probe, so a host that cannot use the answer, or a deployment that
    has not turned the gate on, costs no database reads.
    """
    return _host_skips_known(host_conn) and import_skip_known_enabled()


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
    fields: dict[str, object] = {}
    name = getattr(host, "name", None)
    if isinstance(name, str):
        fields["host_name"] = name
    if isinstance(updated_at, int):
        last_seen = max(0, now_epoch() - updated_at)
        fields["last_seen_seconds"] = last_seen
        # A host that dropped a moment ago reads better than "0 s ago".
        seen = " (last seen just now)" if last_seen < 5 else f" (last seen {_ago(last_seen)} ago)"
    else:
        seen = ""
    status = getattr(host, "status", None)
    command = _host_command()
    # The deployment's liveness window, as the host list uses.
    if (
        isinstance(status, str)
        and isinstance(updated_at, int)
        and host_is_live(host, ttl_s=host_liveness_ttl_s())
    ):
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
        fields=fields,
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
    error.fields.update(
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
    skip_external_session_ids: Sequence[str] = (),
) -> AsyncGenerator[Mapping[str, Any] | ImportProgress, None]:
    """Yield requested local sessions one at a time as they stream in.

    Sends a recent or exact import frame and drains the per-request queue the
    tunnel fills: each ``host.import_local_session`` frame yields one session
    dict (``{total, external_session_id, workspace, items, title, source,
    archived}``), each progress frame an :class:`ImportProgress`; the terminal
    ``host.import_local_done`` ends the stream. The caller persists each session
    as it arrives, so a large batch never buffers in one frame.

    :param ping_interval_s: The tunnel's ping cadence. When given, a tunnel that
        has been silent for :data:`_HOST_STALE_PING_MULTIPLE` intervals fails
        fast with ``host_unreachable`` instead of being waited on. The interval is
        the connection's ping gap (:attr:`HostConnection.ping_gap_s`) once it has
        one, and this cadence before then.
    :param skip_external_session_ids: Sessions the server already has, sent to a
        host that advertises :data:`CAP_IMPORT_SKIP_KNOWN` with a batch request.
    :raises LocalImportError: If the host is unreachable, disconnects, stops
        responding, reports a read failure, or the stream deadline passes.
    """
    if ping_interval_s is not None:
        # The pings the tunnel is actually sending: a cadence change applies once
        # they follow it.
        ping_gap_s = getattr(host_conn, "ping_gap_s", None)
        if isinstance(ping_gap_s, (int, float)):
            ping_interval_s = ping_gap_s
        # Monotonic, as the registry's own liveness checks: a wall-clock jump is not silence.
        last_frame = getattr(host_conn, "last_frame_monotonic", None)
        if isinstance(last_frame, (int, float)):
            silent_for = time.monotonic() - last_frame
            if silent_for > ping_interval_s * _HOST_STALE_PING_MULTIPLE:
                raise LocalImportError(
                    f"host '{host_conn.host_id}' has sent nothing for {silent_for:.0f}s",
                    import_code=ImportErrorCode.HOST_UNREACHABLE,
                    fields={"silent_seconds": int(silent_for)},
                )
    request_id = secrets.token_hex(8)
    # The one place every import request reaches its host: the host's heartbeats and
    # progress frames run only while this live gate asks for them.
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
    deadline = (
        None
        if _LOCAL_IMPORT_STREAM_DEADLINE_S is None
        else time.monotonic() + _LOCAL_IMPORT_STREAM_DEADLINE_S
    )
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
            deadline_bound = remaining is not None and remaining <= _HOST_IMPORT_TIMEOUT_S
            try:
                kind, data = await asyncio.wait_for(
                    queue.get(),
                    timeout=remaining if deadline_bound else _HOST_IMPORT_TIMEOUT_S,
                )
            except TimeoutError as exc:
                if deadline_bound:
                    raise _time_limit_error() from exc
                raise LocalImportError(
                    f"host '{host_conn.host_id}' stalled mid-import "
                    f"(no session within {_HOST_IMPORT_TIMEOUT_S:.0f}s)",
                    import_code=ImportErrorCode.HOST_UNRESPONSIVE,
                    fields={"silent_seconds": int(_HOST_IMPORT_TIMEOUT_S)},
                ) from exc
            if kind == "disconnected":
                # Keep the buffered route's 500 `internal_error` for a dropped host;
                # the import code is what says it disconnected.
                raise LocalImportError(
                    f"host '{host_conn.host_id}' disconnected mid-import",
                    import_code=ImportErrorCode.HOST_DISCONNECTED,
                    code=ErrorCode.INTERNAL_ERROR,
                )
            if kind == "progress":
                # A chunk slice ({}) only proves the host is alive; a heartbeat also carries
                # the host's count.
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
            else:  # "done"
                finished = True
                if data.get("status") != "ok":
                    host_error = data.get("error")
                    # Re-running reads the same files, so it isn't retryable. The host's
                    # text can name local paths, so it is logged; it is shown only when the
                    # host classified it with an import code.
                    _logger.warning("The host could not read its local sessions: %s", host_error)
                    if data.get("import_code") == ImportErrorCode.HOST_PYTHON_MISSING_SQLITE or (
                        mentions_missing_sqlite(host_error)
                    ):
                        # Older hosts send the raw missing-module text instead of a code.
                        raise missing_sqlite_error()
                    shown_error = (
                        host_error
                        if data.get("import_code") == ImportErrorCode.HOST_READ_FAILED
                        and isinstance(host_error, str)
                        and host_error.strip()
                        else "The machine couldn't read its local sessions."
                    )
                    raise LocalImportError(
                        shown_error,
                        import_code=ImportErrorCode.HOST_READ_FAILED,
                        code=ErrorCode.INTERNAL_ERROR,
                    )
                # Sessions the host enumerated but couldn't read send no frame;
                # surface the count (every host) and per-session reasons (newer
                # hosts) so the caller's tally covers every target and can
                # explain each failure.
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
            # Stop the host reading transcripts nobody will persist (deadline, client gone,
            # or an error here). A host that predates the frame drops it.
            with contextlib.suppress(Exception):
                host_registry.send_text(
                    host_conn,
                    encode_host_frame(HostImportLocalCancelFrame(request_id=request_id)),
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
    command = _host_command()
    if code == ImportErrorCode.HOST_DISCONNECTED:
        message = (
            f"{label} disconnected {progress}. Reconnect it (run `{command}`) and "
            "import again — sessions already imported are skipped."
        )
    elif code == ImportErrorCode.HOST_UNRESPONSIVE:
        silent = exc.fields.get("silent_seconds")
        quiet = f" (nothing for {silent} s)" if isinstance(silent, int) else ""
        message = (
            f"{label} stopped responding {progress}{quiet}. Check that the machine is "
            f"awake and `{command}` is running, then import again — sessions "
            "already imported are skipped."
        )
    elif code == ImportErrorCode.HOST_UNREACHABLE:
        silent = exc.fields.get("silent_seconds")
        quiet = f" (nothing heard for {_ago(silent)})" if isinstance(silent, int) else ""
        message = (
            f"{label} isn't responding{quiet}. Check that the machine is awake and "
            f"online and `{command}` is running, then try again."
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
            # This host re-reads every session on a re-run, so the same slow reads can hit
            # the limit again at the same point.
            message = (
                f"Imported {count} before the time limit. Import fewer sessions at a time, "
                "or update Omnigent on that machine so a re-run skips the ones already "
                "imported."
            )
    else:
        return exc
    fields = {
        key: value for key, value in exc.fields.items() if key not in ("import_code", "retryable")
    }
    name = getattr(host, "name", None)
    if isinstance(name, str):
        fields["host_name"] = name
    fields.update(processed=processed, imported=imported, total=total)
    return LocalImportError(
        message,
        import_code=code,
        code=exc.code,
        http_status=exc.http_status,
        fields=fields,
    )


def _host_failure_code(entry: dict[str, Any]) -> str:
    """The import code for one host-reported per-session failure.

    Newer hosts send a ``code`` for the kinds they classify. Older hosts send only a
    reason, which says the session is empty, that its SQLite module is missing, or
    (otherwise) that the transcript couldn't be read.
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
        fields={"error_id": error_id},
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
        error_id = failure.fields.get("error_id")
        add_audit_attrs(
            import_code=failure.import_code,
            error_id=error_id if isinstance(error_id, str) else None,
        )
        raise failure from exc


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


def _already_imported_error(message: str, session_id: str) -> LocalImportError:
    """The 409 for a duplicate import, naming the session that already exists."""
    return LocalImportError(
        message,
        import_code=ImportErrorCode.ALREADY_IMPORTED,
        code=ErrorCode.CONFLICT,
        fields={"session_id": session_id},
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
        replace_guard: Callable[[], Awaitable[str | None]] | None = None,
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
        succeeds, then ``replace_guard`` may refuse it with a reason. Resume
        does not take the import lock, so one landing between the guard and
        the delete is not caught. Returns ``(conversation id, title)``.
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
        if replace_conversation_id is not None and replace_guard is not None:
            refusal = await replace_guard()
            if refusal is not None:
                raise LocalImportError(
                    refusal, import_code=ImportErrorCode.INVALID_REQUEST, code=ErrorCode.FORBIDDEN
                )
        # Set once the row exists, so a rollback knows what to delete.
        created: list[str] = []

        async def _write() -> None:
            # A forced replacement under this same id drops the prior row first,
            # keeping its host binding; any other prior row is dropped once this
            # import has landed (below).
            if replace_conversation_id == conversation_id:
                await conversation_store.delete_conversation(
                    conversation_id, preserve_host_binding=resolved_host_id
                )
            try:
                conversation = await asyncio.to_thread(
                    conversation_store.create_conversation,
                    title=title,
                    agent_id=agent_id,
                    host_id=resolved_host_id,
                    workspace=workspace,
                    conversation_id=conversation_id,
                    project_id=resolved_create.project_id,
                )
            except ConversationAlreadyExistsError as exc:
                # Taken by a finished import, or by one that never got its external id.
                existing = await asyncio.to_thread(
                    conversation_store.get_conversation, conversation_id, label_keys=()
                )
                if existing is not None and existing.external_session_id is None:
                    raise _IncompleteImportError(source, external_session_id) from exc
                # The requested id is taken, so the row that holds the import is that id.
                raise _already_imported_error(
                    "This source session has already been imported", conversation_id
                ) from exc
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
            # Granted after the items: the owner's session list shows the row from
            # here, and a row it lists before its items land reads as unread.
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
            # thread, so its row is left in place. A committed replacement under the
            # same id is kept: its original is already gone.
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
        # The dedupe lookup and owner check read storage before the save does.
        with _store_failures_classified(conversation_store, request.url.path):
            return await _import_session(body, request, response)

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
                if existing.external_session_id is None:
                    # Only the import's own id is found without the external id.
                    raise _IncompleteImportError(body.source, body.external_session_id)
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
            replace_conversation_id=existing.id if existing is not None else None,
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
        return host_ping_interval_s(request.app.state)

    def _local_import_concurrency(request: Request) -> int:
        """Saves one local import may run at once, as the deployment configured them.

        Read per request, inside its request context, so a deployment can tune it per
        workspace; any failure of that read falls back to the default. Off while the
        import_concurrent_saves gate is off, whatever is configured.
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

    async def _replacement_refusal(
        conversation_id: str, source: ImportSource, user_id: str | None
    ) -> str | None:
        """Return why a forced import must not replace ``conversation_id``, or ``None``."""
        try:
            await require_access(
                user_id, conversation_id, LEVEL_OWNER, permission_store, conversation_store
            )
        except OmnigentError:
            return "Only the owner of the imported session can replace it."
        existing = await asyncio.to_thread(conversation_store.get_conversation, conversation_id)
        if existing is None:
            return None
        if existing.labels.get(IMPORT_SOURCE_LABEL_KEY) != source:
            return "Only a session imported from this harness can be replaced."
        if existing.runner_id is not None or await _has_items_added_after_import(existing.id):
            return "This session was resumed in Omnigent, so it can't be replaced."
        return None

    async def _has_items_added_after_import(conversation_id: str) -> bool:
        # One append stamps every imported item with the same second; a later
        # stamp means the session was used in Omnigent.
        first, last = await asyncio.gather(
            asyncio.to_thread(conversation_store.list_items, conversation_id, limit=1),
            asyncio.to_thread(
                conversation_store.list_items, conversation_id, limit=1, order="desc"
            ),
        )
        return (
            bool(first.data and last.data) and last.data[0].created_at != first.data[0].created_at
        )

    async def _import_local_core(
        body: LocalImportRequest,
        user_id: str | None,
        host_conn: HostConnection,
        counts: dict[str, int],
        failures: list[ImportFailureRef],
        skipped_sessions: list[ImportFailureRef],
        request_headers: Mapping[str, str],
        project_id: str | None = None,
        *,
        host: object | None = None,
        ping_interval_s: float | None = None,
        concurrency: int = 1,
    ) -> AsyncIterator[ImportedSessionRef | ImportProgress]:
        """Import the host's requested sessions, up to ``concurrency`` saves at once.

        Keeps reading the host's stream while earlier sessions save, bounded by
        ``concurrency`` saves and their estimated memory (:func:`_admits_save`); refs
        come out as saves finish, so their order may differ from the host's. Yields one
        ref per newly imported or replaced session, and an :class:`ImportProgress` after each
        processed session and each host heartbeat. Tracks the running tally in
        ``counts`` (``imported`` / ``already_imported`` / ``failed`` / ``skipped``):
        each failed session appends an :class:`ImportFailureRef` (with a reason and
        code) to ``failures``, so ``len(failures) == counts["failed"]``, and each
        session with no history to ``skipped_sessions``.

        Persists each session as its frame arrives, so a large batch never buffers.
        Raises if the host read drops mid-stream, after the saves already started have
        finished (retry is idempotent, and re-import of a success comes back as
        already-imported unless ``force`` replaces it, never a duplicate). A
        :class:`LocalImportError` for the host's liveness or the time limit carries a
        message naming the machine and how far the batch got.
        """
        assert host_registry is not None  # guaranteed by _resolve_import_target
        # Each session carries its own source (an "all" import mixes harnesses),
        # falling back to the request source for a single-harness import.
        valid_sources = set(get_args(ImportSource))
        counts["imported"] = 0
        counts["already_imported"] = 0
        counts["failed"] = 0
        counts["skipped"] = 0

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
            skipped_sessions.append(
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

        # The host's own running count of sessions it skipped unread (the server already
        # has them), from its heartbeats and done frame. Those are already imported.
        host_skipped = 0
        # The host's count of sessions it has finished, from its heartbeats.
        host_done = 0
        total: int | None = None

        def _note_skipped(reported: int) -> None:
            nonlocal host_skipped
            if reported > host_skipped:
                counts["already_imported"] += reported - host_skipped
                host_skipped = reported

        # The one place remembered ids are probed: only for a re-run whose host can skip
        # them, while the import_skip_known gate is on. Keyed by the registry's canonical
        # id, whatever spelling the client used.
        skip_ids = (
            await _still_imported_ids(
                conversation_store, _continue_skip_ids(user_id, host_conn.host_id)
            )
            if body.session_id is None and _skips_known_imports(host_conn)
            else []
        )
        # External ids this run confirmed are in the store (imported or already there),
        # remembered if the run stops early.
        confirmed: list[str] = []

        async def _import_one(session: Mapping[str, Any]) -> ImportedSessionRef | None:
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
            if not raw_items:
                # The resume check relies on every import writing at least one item.
                _skip(
                    external_session_id,
                    source,
                    "This session has no messages to import.",
                    ImportErrorCode.SESSION_EMPTY,
                )
                return None
            # The guard above rejected None and anything outside valid_sources
            # (get_args(ImportSource), which excludes "all"), so this is a concrete
            # harness — narrow off the request's ImportSource | "all".
            source = cast(ImportSource, source)
            # Held through the save and any cleanup, so a retry of this session in this
            # server waits for both.
            async with _hold_import_source(source, external_session_id):
                try:
                    existing = await asyncio.to_thread(
                        conversation_store.find_conversation_by_external_session_id,
                        external_session_id,
                    )
                    if existing is not None and not body.force:
                        counts["already_imported"] += 1
                        confirmed.append(external_session_id)
                        return None
                    # Only the transcript's conversion: a storage failure deriving from
                    # ValueError must still reach the store's classifier below. Off the
                    # event loop, as a near-cap session is 100,000 validations.
                    try:
                        items = await asyncio.to_thread(
                            lambda: [
                                ImportItemInput.model_validate(raw).to_item() for raw in raw_items
                            ]
                        )
                    except ValueError:
                        _fail(
                            external_session_id,
                            source,
                            "This session's data could not be imported.",
                        )
                        return None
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
                        replace_conversation_id=existing.id if existing is not None else None,
                        replace_guard=(
                            functools.partial(_replacement_refusal, existing.id, source, user_id)
                            if existing is not None
                            else None
                        ),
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
                except HTTPException:
                    # Host authorization can change during a batch. Retain the
                    # per-session failure handling instead of aborting the batch.
                    _fail(
                        external_session_id,
                        source,
                        "This session's host is no longer available to you.",
                        ImportErrorCode.INVALID_REQUEST,
                    )
                    return None
                except Exception as exc:  # noqa: BLE001 - one session's failure must not end the batch
                    # Storage errors (gRPC, DB driver, encryption) are not
                    # OmnigentErrors. One that escapes ends the stream mid-body,
                    # which the browser reports as a bare "network error".
                    failure = _store_failure(_classify_store_error(conversation_store, exc), exc)
                    error_id = failure.fields.get("error_id")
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

        # Set by the stream to the sessions the host couldn't read (no frame arrives for
        # them): a count (every host) plus per-session reasons (newer hosts). Folded into
        # ``failed`` after the loop.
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
            # Closing a stream parked at a yield runs its cleanup, which tells the host to stop.
            _keep_until_done(asyncio.get_running_loop().create_task(stream.aclose()))

        max_saves = max(1, concurrency)
        loop = asyncio.get_running_loop()
        # Each save task and the estimated memory of the session it holds. None when the save
        # started while overlap was not allowed, so no estimate was taken.
        in_flight: dict[asyncio.Task[ImportedSessionRef | None], int | None] = {}

        def _overlap_allowed() -> bool:
            """Whether a save may run beside the saves in flight right now.

            The deployment must allow several saves, and the live import_concurrent_saves gate,
            read at each admission, must be on. Turning the gate off admits nothing new beside
            the saves already running.
            """
            return max_saves > 1 and import_concurrent_saves_enabled()

        def _admission_cost(session: Any) -> int | None:
            """A waiting session's estimated cost, taken only while a save may overlap.

            None when overlap is not allowed, so no estimate is taken, and for a session still
            undecoded (lazy), which counts as the most expensive.
            """
            if not _overlap_allowed() or isinstance(session, LazyImportSessionPayload):
                return None
            return _session_save_cost(session)

        def _may_start_save(cost: int | None) -> bool:
            """Whether a waiting session may start a save now, given the saves in flight.

            Nothing in flight admits it. Beside a save it needs overlap to be allowed and the
            estimates to fit. A save that started with no estimate has an unknown cost, so
            nothing joins it.
            """
            if not in_flight:
                return True
            known = [estimate for estimate in in_flight.values() if estimate is not None]
            if not _overlap_allowed() or len(known) < len(in_flight):
                return False
            return _admits_save(known, cost)

        next_frame: asyncio.Task[Any] | None = None
        # A session read but not yet admitted. A lazy one is decoded only when it is about to
        # start, so it is held undecoded until then.
        waiting_session: Any = None
        # Reading more frames; ``stream_open`` stays set until the stream itself has
        # finished (ended or raised), which a deadline cut doesn't do.
        streaming = True
        stream_open = True
        stream_error: Exception | None = None
        # The stream stops at its own deadline; saves already running get a grace period
        # past it, then are cancelled (and rolled back).
        drain_by = (
            None
            if _LOCAL_IMPORT_STREAM_DEADLINE_S is None
            else time.monotonic() + _LOCAL_IMPORT_STREAM_DEADLINE_S + _LOCAL_IMPORT_DRAIN_GRACE_S
        )
        try:
            while streaming or in_flight or waiting_session is not None:
                if waiting_session is not None and _may_start_save(
                    _admission_cost(waiting_session)
                ):
                    session = waiting_session
                    if isinstance(session, LazyImportSessionPayload):
                        # Decoding runs off the loop, and the live gate can turn off while it does.
                        session = await asyncio.to_thread(session.take)
                    # Admission is checked again now the session is decoded. Nothing is awaited
                    # between this check and the task, so no other save can be admitted in between.
                    cost = _admission_cost(session)
                    if _may_start_save(cost):
                        waiting_session = None
                        # Copies this context (request, workspace, audit) like to_thread.
                        save = loop.create_task(_import_one(session))
                        in_flight[save] = cost
                    else:
                        waiting_session = session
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
                    # Saves still running this late would end past the proxy timeout. Undo
                    # them (none is reported or remembered); the re-run imports them.
                    for task in in_flight:
                        task.cancel()
                        _keep_until_done(task)
                    in_flight.clear()
                    # A host failure that ended the stream first is still the reason the
                    # import stopped.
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
        finally:
            # An early exit leaves saves here; each cancelled save rolls back through
            # _persist_import's shielded path. Nothing is awaited, since this also runs
            # under GeneratorExit.
            for task in in_flight:
                task.cancel()
                _keep_until_done(task)
            if next_frame is not None and not next_frame.done():
                # A pull cancelled mid-read runs the stream's cleanup itself; one cancelled
                # before it started is closed once it settles.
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
        # Fold in sessions the host enumerated but couldn't read. Newer hosts send a
        # per-session reason; older hosts send only a count, so synthesize a generic
        # reason for each so ``failed`` still equals ``len(failures)``.
        host_failures = stats.get("host_failures") or []
        if host_failures:
            for entry in host_failures:
                code = _host_failure_code(entry)
                reason = str(entry.get("reason") or "This session could not be read on the host.")
                if code in SKIPPED_IMPORT_CODES:
                    _skip(entry.get("external_session_id"), entry.get("source"), reason, code)
                    continue
                read_failure = entry.get("read_failure")
                _fail(
                    entry.get("external_session_id"),
                    entry.get("source"),
                    reason,
                    code,
                    read_failure=read_failure if isinstance(read_failure, str) else None,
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
        them; the server imports those not already imported. ``force`` replaces an
        existing import of the exact id unless it was resumed in Omnigent.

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
                skipped_sessions,
                request.headers,
                project_id,
                host=host,
                ping_interval_s=_ping_interval_s(request),
            ):
                # Progress is for the stream only; this response carries the final tally.
                if isinstance(ref, ImportedSessionRef):
                    sessions.append(ref)
        except OmnigentError as exc:
            report = _record_local_import_failure(exc)
            _finish(report)
            return JSONResponse(
                status_code=exc.http_status,
                content={"error": {**exc.fields, **report.body(), "code": exc.code}},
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
        as its save finishes (several may save at once, so not in the host's
        order), so the caller lists sessions as they arrive rather than waiting out
        the whole batch. While ``import_progress`` is on, ``{"event": "progress",
        "done", "total"}`` lines report how far the host has got. Each session that
        could not be imported emits one ``{"event": "failed", "external_session_id",
        "source", "reason", "code", "retryable"}`` line (after the successes), and a
        terminal ``{"event": "done", ...}`` carries the tally plus the full
        ``failures`` list. A mid-stream failure emits ``{"event": "error",
        "error_id", "message", "code", "retryable"}`` before ``done`` (the
        sessions read so far are already committed and a retry is idempotent). A
        stream that reaches its time limit ends this way with ``code``
        ``time_limit_reached``, and ``done`` carries ``"complete": false``.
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
                    skipped_sessions,
                    request.headers,
                    project_id,
                    host=host,
                    ping_interval_s=ping_interval_s,
                    concurrency=concurrency,
                ):
                    if isinstance(event, ImportProgress):
                        # Heartbeats and per-session updates often repeat a count. The gate is
                        # read as each one arrives, so turning progress off ends the lines.
                        if (
                            not import_progress_enabled()
                            or (event.done, event.total) == last_progress
                        ):
                            continue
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
