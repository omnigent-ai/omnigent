"""Optional activity observer for the Omnigent server.

A single sink interface the server calls where loggable activity occurs, one
method per operation. Inert until a host installs an observer via
:func:`set_activity_observer`; the call sites skip when none is installed, so
the default server behaviour is unchanged.

Design constraints:

- **Plain values.** Events carry plain Python values, not store or transport
  types. String fields hold the server's raw vocabulary, and the observer maps
  them to whatever the host records.
- **Never raises.** Call sites guard their emits, and :func:`stash_activity`
  swallows observer errors, so telemetry never perturbs request handling.
- **One process-wide observer**, installed at app build.
- **Outcome:** unary operations pass ``http_status``; turn completion is
  relay-driven and carries ``final_status`` instead.
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

_logger = logging.getLogger(__name__)


# ── Shared sub-records ───────────────────────────────────────────────


@dataclass(frozen=True)
class ModelUsage:
    """Per-model token usage for one turn (one entry per model invoked).

    A token bucket is ``None`` when the harness does not report it, so the
    observer can record NULL rather than a misleading 0."""

    model_id: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_creation_tokens: int | None = None


# ── Per-operation events ─────────────────────────────────────────────


@dataclass(frozen=True)
class CreateSessionActivity:
    """A session was created (POST /sessions or /fork)."""

    session_id: str
    agent_id: str | None = None
    is_fork: bool = False
    # "existing" | "bundled"
    agent_source: str | None = None
    # canonical harness id, e.g. "claude-native"
    harness: str | None = None
    is_sub_agent: bool = False
    parent_session_id: str | None = None
    root_conversation_id: str | None = None
    # "external" | "managed"
    host_type: str | None = None
    has_git_workspace: bool = False
    num_initial_items: int = 0
    # "on" | "off"; None = no override (defer to the agent default)
    cost_control_mode_override: str | None = None
    has_host: bool = False
    http_status: int | None = None


@dataclass(frozen=True)
class CreateEventActivity:
    """A user-driven input was submitted (POST /events, 202)."""

    session_id: str
    # "message" | "interrupt" | "stop_session" | "approval" | "slash_command"
    event_kind: str
    # "allow" | "deny" | "ask"; None when no verdict was evaluated
    policy_verdict: str | None = None
    model_override_present: bool = False
    client_tool_count: int = 0
    # The request's Content-Length; None when it had none, as a replayed input doesn't
    input_byte_size: int | None = None
    attachment_count: int = 0
    has_image: bool = False
    is_sub_agent: bool = False
    http_status: int | None = None


@dataclass(frozen=True)
class TurnCompletionActivity:
    """A turn reached a terminal state.

    The server hands the raw runner event to :meth:`ActivityObserver.on_turn_completion`;
    observers that want this structured record build it themselves."""

    session_id: str
    # "completed" | "failed" | "incomplete" | "cancelled"
    final_status: str
    root_conversation_id: str | None = None
    is_sub_agent: bool = False
    # Token buckets are ``None`` when unknown (for example a harness that does not
    # report cache creation, or before any usage is reported). A reported 0 is a
    # genuine 0.
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_creation_tokens: int | None = None
    usage_by_model: list[ModelUsage] = field(default_factory=list)
    error_code: str | None = None
    tool_call_count: int | None = None
    duration_ms: int | None = None
    time_to_first_token_ms: int | None = None


@dataclass(frozen=True)
class CreateCommentActivity:
    """A review comment was created (POST /comments)."""

    session_id: str
    comment_id: str | None = None
    http_status: int | None = None


@dataclass(frozen=True)
class UploadFileActivity:
    """A file was uploaded (POST /resources/files)."""

    session_id: str
    file_id: str | None = None
    size_bytes: int = 0
    content_type: str | None = None
    http_status: int | None = None


@dataclass(frozen=True)
class RunShellActivity:
    """A shell command ran in a session environment (POST …/shell)."""

    session_id: str
    environment_id: str | None = None
    command_byte_size: int = 0
    exit_code: int | None = None
    succeeded: bool = False
    duration_ms: int | None = None
    http_status: int | None = None


@dataclass(frozen=True)
class SetSessionPermissionActivity:
    """A session permission was set: granted or updated (PUT /permissions), or
    revoked (DELETE /permissions/{target}, ``level="none"``)."""

    session_id: str
    root_conversation_id: str | None = None
    # "read" | "edit" | "manage" | "none" ("none" = revoked)
    level: str | None = None
    http_status: int | None = None


@dataclass(frozen=True)
class SetSessionModelActivity:
    """A user changed a session's model on PATCH /sessions/{id} (model_override).

    Emitted only for an explicit user model change. ``created_with_smart_routing``
    reports whether the session was created with cost control on, read from the
    pre-update conversation row."""

    session_id: str
    root_conversation_id: str | None = None
    is_sub_agent: bool = False
    # "set" | "cleared"
    change: str | None = None
    # New model override id; None on a clear.
    model: str | None = None
    # Model override in force before this change; None when there was none.
    previous_model: str | None = None
    created_with_smart_routing: bool = False
    silent: bool = False
    http_status: int | None = None


# ── Observer interface ───────────────────────────────────────────────


class ActivityObserver(ABC):
    """Sink called once per loggable operation. Must not raise."""

    @abstractmethod
    def on_create_session(self, event: CreateSessionActivity) -> None: ...

    @abstractmethod
    def on_create_event(self, event: CreateEventActivity) -> None: ...

    @abstractmethod
    def on_turn_completion(
        self,
        session_id: str,
        evt_type: str,
        event: object,
        conv: object,
        *,
        duration_ms: int | None = None,
        time_to_first_token_ms: int | None = None,
        tool_call_count: int | None = None,
    ) -> None:
        """Relay-driven terminal event. Receives the raw runner event, the
        conversation, and per-turn timing. The observer extracts usage and builds
        its own record."""
        ...

    @abstractmethod
    def on_create_comment(self, event: CreateCommentActivity) -> None: ...

    @abstractmethod
    def on_upload_file(self, event: UploadFileActivity) -> None: ...

    @abstractmethod
    def on_run_shell(self, event: RunShellActivity) -> None: ...

    @abstractmethod
    def on_set_session_permission(self, event: SetSessionPermissionActivity) -> None: ...

    @abstractmethod
    def on_set_session_model(self, event: SetSessionModelActivity) -> None: ...

    def on_activity_emit_failed(  # noqa: B027 — optional hook; the default is a no-op
        self, activity: str, error_class: type[BaseException]
    ) -> None:
        """Called when emitting ``activity`` raised ``error_class``. The default
        does nothing; override it to count or report lost events. Must not raise."""


# Inert until a host installs one; otherwise ``get_activity_observer()`` returns
# None and the call sites skip.
_observer: ActivityObserver | None = None


def set_activity_observer(observer: ActivityObserver | None) -> None:
    """Install (or clear, with ``None``) the process-wide activity observer.
    Called once at app build by the host process."""
    global _observer
    _observer = observer


def get_activity_observer() -> ActivityObserver | None:
    """Return the installed observer, or ``None`` when none is installed.
    Call sites must skip on ``None``."""
    return _observer


# ── Request-scoped emission ──────────────────────────────────────────
#
# Unary routes call :func:`stash_activity`. Inside :func:`collect_activities` the
# event is queued and the collecting wrapper emits it after the handler returns.
# With no collector open, the event is dispatched to the installed observer
# immediately; with no observer it is dropped.
_pending_activities: ContextVar[list[object] | None] = ContextVar(
    "omnigent_pending_activities", default=None
)


def _dispatch_to(observer: ActivityObserver, event: object) -> None:
    """Route one activity dataclass to its observer method. Unknown types are ignored."""
    handler = _OBSERVER_DISPATCH.get(type(event))
    if handler is not None:
        handler(observer, event)


_OBSERVER_DISPATCH: dict[type, Callable[[ActivityObserver, Any], None]] = {
    CreateSessionActivity: lambda obs, e: obs.on_create_session(e),
    CreateEventActivity: lambda obs, e: obs.on_create_event(e),
    CreateCommentActivity: lambda obs, e: obs.on_create_comment(e),
    UploadFileActivity: lambda obs, e: obs.on_upload_file(e),
    RunShellActivity: lambda obs, e: obs.on_run_shell(e),
    SetSessionPermissionActivity: lambda obs, e: obs.on_set_session_permission(e),
    SetSessionModelActivity: lambda obs, e: obs.on_set_session_model(e),
}


def stash_activity(event: object) -> None:
    """Record a request-scoped activity event. Inside :func:`collect_activities`
    it is queued for the collector to emit at request end; otherwise it is sent
    to the installed observer now. Never raises."""
    pending = _pending_activities.get()
    if pending is not None:
        pending.append(event)
        return
    observer = get_activity_observer()
    if observer is None:
        return
    try:
        _dispatch_to(observer, event)
    except Exception:
        _logger.warning(
            "activity: observer emit failed for %s", type(event).__name__, exc_info=True
        )


@contextmanager
def collect_activities() -> Iterator[list[object]]:
    """Open a fresh per-request activity queue for the duration of the block.
    Within the block, :func:`stash_activity` appends to the yielded list; the
    caller emits that list after the handler returns."""
    pending: list[object] = []
    token = _pending_activities.set(pending)
    try:
        yield pending
    finally:
        _pending_activities.reset(token)
