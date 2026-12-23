"""Report what the server did to an observer the embedding application passes in.

An application that embeds the server can pass an observer to
:func:`omnigent.server.app.create_app` (``activity_observer=``) to learn about
user-visible operations: a session created, an input received, a turn ended, a
comment, an upload, a shell command, a permission or a model change. Each report
is a frozen :class:`ServerActivity` that carries the facts the server already
held when the operation's outcome was known.

With no observer passed, the server installs a do-nothing observer, and call sites
build nothing, read nothing and await nothing for it.

The observer is process-wide, because some reports (the runner relay's turn end)
come from code that has no request or app in hand. The most recent ``create_app``
call installs it.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar, Protocol

from fastapi import HTTPException

from omnigent.runtime.conversation_events import TERMINAL_RESPONSE_EVENT_TYPES

if TYPE_CHECKING:
    from omnigent.entities import Conversation
    from omnigent.server.schemas import SessionResponse
    from omnigent.stores.conversation_store import (
        ConversationActivityFacts,
        ConversationStore,
    )

_logger = logging.getLogger(__name__)


def _reported_number(value: object) -> int | float | None:
    """A usage count as reported: an int or float other than a bool, else ``None``."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


@dataclass(frozen=True, kw_only=True)
class SessionFacts:
    """A session's identity and placement, from a row the server already holds.

    :param id: The session id, e.g. ``"conv_abc123"``.
    :param agent_id: The bound agent's id, or ``None``.
    :param kind: ``"default"`` or ``"sub_agent"``.
    :param parent_id: The session that spawned it, or ``None``.
    :param root_id: Its top-level session.
    :param host_id: The host it runs on, or ``None``.
    :param model_override: The per-session model override, or ``None``.
    :param cost_control_mode_override: The per-session cost-control mode, or ``None``.
    """

    id: str
    agent_id: str | None
    kind: str | None
    parent_id: str | None
    root_id: str | None
    host_id: str | None
    model_override: str | None
    cost_control_mode_override: str | None

    @classmethod
    def of(cls, conv: Conversation) -> SessionFacts:
        """Facts of a stored conversation."""
        return cls(
            id=conv.id,
            agent_id=conv.agent_id,
            kind=conv.kind,
            parent_id=conv.parent_conversation_id,
            root_id=conv.root_conversation_id,
            host_id=conv.host_id,
            model_override=conv.model_override,
            cost_control_mode_override=conv.cost_control_mode_override,
        )

    @classmethod
    def of_response(cls, resp: SessionResponse) -> SessionFacts:
        """Facts of a session response, which carries the same fields as its row."""
        return cls(
            id=resp.id,
            agent_id=resp.agent_id,
            kind=resp.kind,
            parent_id=resp.parent_session_id,
            root_id=resp.root_conversation_id,
            host_id=resp.host_id,
            model_override=resp.model_override,
            cost_control_mode_override=resp.cost_control_mode_override,
        )

    @classmethod
    def of_projection(cls, facts: ConversationActivityFacts) -> SessionFacts:
        """Facts of the store's narrow activity projection."""
        return cls(
            id=facts.id,
            agent_id=facts.agent_id,
            kind=facts.kind,
            parent_id=facts.parent_conversation_id,
            root_id=facts.root_conversation_id,
            host_id=facts.host_id,
            model_override=facts.model_override,
            cost_control_mode_override=facts.cost_control_mode_override,
        )


@dataclass(frozen=True, kw_only=True)
class TurnUsage:
    """Usage the terminal event reported for one turn, as reported.

    Counts are carried unjudged: a reported 0 stays 0, and a negative or non-finite
    number is passed on as it came. A count that isn't an int or float is ``None``.

    :param model: The model the turn reported, or ``None``.
    :param input_tokens: Input tokens, as reported.
    :param output_tokens: Output tokens, as reported.
    :param cache_read_input_tokens: Cache-read input tokens, as reported.
    :param cache_creation_input_tokens: Cache-creation input tokens, as reported.
    """

    model: str | None
    input_tokens: int | float | None
    output_tokens: int | float | None
    cache_read_input_tokens: int | float | None
    cache_creation_input_tokens: int | float | None

    @classmethod
    def of(cls, usage: object) -> TurnUsage | None:
        """The usage in a terminal event's ``response.usage``, or ``None`` if it isn't a dict."""
        if not isinstance(usage, Mapping):
            return None
        model = usage.get("model")
        return cls(
            model=model if isinstance(model, str) else None,
            input_tokens=_reported_number(usage.get("input_tokens")),
            output_tokens=_reported_number(usage.get("output_tokens")),
            cache_read_input_tokens=_reported_number(usage.get("cache_read_input_tokens")),
            cache_creation_input_tokens=_reported_number(usage.get("cache_creation_input_tokens")),
        )


@dataclass(frozen=True, kw_only=True)
class UsageTotals:
    """A session's cumulative usage counters at a turn end, across all its turns so far.

    :param input_tokens: The stored total, or ``None`` when the key is absent.
    :param output_tokens: The stored total, or ``None`` when the key is absent.
    :param cache_read_input_tokens: The stored total, or ``None`` when the key is absent.
    :param cache_creation_input_tokens: The stored total, or ``None`` when the key is absent.
    :param models: The models the session's usage is broken down by, in stored order.
    """

    input_tokens: int | float | None
    output_tokens: int | float | None
    cache_read_input_tokens: int | float | None
    cache_creation_input_tokens: int | float | None
    models: tuple[str, ...] = ()

    @classmethod
    def of(cls, session_usage: object) -> UsageTotals | None:
        """The totals in a session's stored usage, or ``None`` if it isn't a dict."""
        if not isinstance(session_usage, Mapping):
            return None
        by_model = session_usage.get("by_model")
        return cls(
            input_tokens=_reported_number(session_usage.get("input_tokens")),
            output_tokens=_reported_number(session_usage.get("output_tokens")),
            cache_read_input_tokens=_reported_number(session_usage.get("cache_read_input_tokens")),
            cache_creation_input_tokens=_reported_number(
                session_usage.get("cache_creation_input_tokens")
            ),
            models=tuple(str(key) for key in by_model) if isinstance(by_model, Mapping) else (),
        )


@dataclass(frozen=True, kw_only=True)
class ServerActivity:
    """One reported operation. Subclasses name it with a class-level :attr:`name`.

    :param session_id: The session it concerns; ``None`` only for a failed create.
    :param http_status: The status the server answered with, or ``None`` when the
        report has no response of its own (a turn end) or the response status is
        set after the report (a comment).
    """

    name: ClassVar[str]

    session_id: str | None
    http_status: int | None


@dataclass(frozen=True, kw_only=True)
class SessionCreated(ServerActivity):
    """A session was created, forked or continued in a new session.

    :param actor_id: The authenticated user, or ``None`` with auth off.
    :param origin: ``"create"``, ``"bundled_create"``, ``"fork"``, ``"rewind"``,
        ``"clear"`` or ``"role_restart"``.
    :param continuation: Whether the new session continues the source (a rewind, a
        clear, a role restart, or a fork asked to continue).
    :param session: The new session, or ``None`` when the create failed.
    :param harness: The new session's harness, or ``None``.
    :param host_is_managed_sandbox: Whether its host is a managed sandbox.
    :param requested_host_type: The host type the request asked for (create, fork).
    :param host_id_requested: Whether the request named a host (create).
    :param requested_parent_id: The parent the request named (create).
    :param git_requested: Whether the request asked for a git workspace (create).
    :param initial_item_count: How many initial items the request carried (create).
    :param requested_cost_control_mode: The cost-control mode the request asked for.
    :param succeeded: Whether the create succeeded.
    :param failure_kind: ``"http_exception"``, ``"omnigent_error"`` or ``"other"``
        when it failed, else ``None``.
    """

    name: ClassVar[str] = "omnigent.session.created"

    actor_id: str | None
    origin: str
    continuation: bool
    session: SessionFacts | None
    harness: str | None = None
    host_is_managed_sandbox: bool = False
    requested_host_type: str | None = None
    host_id_requested: bool = False
    requested_parent_id: str | None = None
    git_requested: bool = False
    initial_item_count: int = 0
    requested_cost_control_mode: str | None = None
    succeeded: bool = True
    failure_kind: str | None = None


@dataclass(frozen=True, kw_only=True)
class InputReceived(ServerActivity):
    """A session input (a message, an interrupt, a stop or a slash command) had its outcome.

    Approvals and runner-relayed events are not inputs and are not reported.

    :param actor_id: The authenticated user, or ``None`` with auth off.
    :param outcome: ``"accepted"`` (queued or handled), ``"denied"`` (the input policy
        denied it), ``"rejected"`` (the dispatcher refused it) or
        ``"persisted_as_failure"`` (stored as a failed turn).
    :param session: The session the input was posted to.
    :param event_type: ``"message"``, ``"interrupt"``, ``"stop_session"`` or
        ``"slash_command"``.
    :param role: The message role, or ``None`` for other kinds.
    :param policy_verdict: ``"allow"`` when the input policy ran and passed; the
        policy's own verdict when it returned one; ``None`` when no policy step ran.
    :param model_override_present: Whether the input asked for a model.
    :param client_tool_count: How many client tools the input declared.
    :param message_origin: The message's declared ``origin``, when it is a string.
    :param input_bytes: The JSON size of the input's data, or 0.
    :param attachment_count: How many file attachments it carried.
    :param has_image: Whether any attachment is an image.
    """

    name: ClassVar[str] = "omnigent.session.input_received"

    actor_id: str | None
    outcome: str
    session: SessionFacts
    event_type: str
    role: str | None = None
    policy_verdict: str | None = None
    model_override_present: bool = False
    client_tool_count: int = 0
    message_origin: str | None = None
    input_bytes: int = 0
    attachment_count: int = 0
    has_image: bool = False


@dataclass(frozen=True, kw_only=True)
class TurnEnded(ServerActivity):
    """A turn reached its terminal event.

    A native terminal turn can be seen twice, with the same ``response_id``: once by
    the runner relay (``observed_at="stream"``) and once by its terminal status report
    (``observed_at="status"``). The server doesn't dedupe the two, because an
    observer that dropped one sighting would then lose the turn; consumers that want
    one report per turn key on ``(session_id, response_id)``.

    Usage values are carried as reported, and may be negative or non-finite.

    :param response_id: The turn's response id, or ``None``.
    :param terminal_event: e.g. ``"response.completed"``.
    :param observed_at: ``"stream"`` or ``"status"``.
    :param session: The session, or ``None`` when its read raised or found none.
    :param session_read_error: The exception class name when the session read
        raised, else ``None``.
    :param usage: The turn's reported usage (stream only).
    :param session_usage: The session's cumulative usage after this turn.
    :param error_code: The terminal error's code, or ``None``.
    :param duration_ms: From the turn's first ``response.in_progress`` to its terminal
        event; ``None`` when the turn was never timed.
    :param time_to_first_token_ms: From that start to the first text delta, or ``None``.
    :param tool_call_count: Function calls the turn made, or ``None`` when untimed.
    :param harness: The session's harness (status only).
    :param status: The reported status (status only).
    :param turn_outcome: The reported ``turn_outcome``, when it is a string (status only).
    :param turn_completed: Whether an ``idle`` status reported ``turn_completed``
        (status only).
    """

    name: ClassVar[str] = "omnigent.turn.ended"

    response_id: str | None
    terminal_event: str
    observed_at: str
    session: SessionFacts | None
    session_read_error: str | None = None
    usage: TurnUsage | None = None
    session_usage: UsageTotals | None = None
    error_code: str | None = None
    duration_ms: int | None = None
    time_to_first_token_ms: int | None = None
    tool_call_count: int | None = None
    harness: str | None = None
    status: str | None = None
    turn_outcome: str | None = None
    turn_completed: bool = False


@dataclass(frozen=True, kw_only=True)
class CommentCreated(ServerActivity):
    """A comment was stored. ``http_status`` is ``None``; the response status follows.

    :param actor_id: The authenticated user, or ``None`` with auth off.
    :param comment_id: The new comment's id.
    """

    name: ClassVar[str] = "omnigent.comment.created"

    actor_id: str | None
    comment_id: str


@dataclass(frozen=True, kw_only=True)
class FileUploaded(ServerActivity):
    """A session file upload finished.

    :param actor_id: The authenticated user, or ``None`` with auth off.
    :param file_id: The stored file's id, or ``None`` when the upload failed.
    :param size_bytes: The upload's size in bytes, when known.
    :param content_type: The declared content type, when given.
    :param with_session_create: Whether the upload came with a session create.
    :param succeeded: Whether the upload was stored.
    :param failure_kind: ``"http_exception"``, ``"omnigent_error"`` or ``"other"``
        when it failed, else ``None``.
    """

    name: ClassVar[str] = "omnigent.file.uploaded"

    actor_id: str | None
    file_id: str | None
    size_bytes: int | None
    content_type: str | None
    with_session_create: bool = False
    succeeded: bool = True
    failure_kind: str | None = None


@dataclass(frozen=True, kw_only=True)
class ShellCommandRun(ServerActivity):
    """A shell command request against a session's environment finished.

    :param actor_id: The authenticated user, or ``None`` with auth off.
    :param environment_id: The environment it ran in.
    :param command_length: The command's length in characters, or 0.
    :param succeeded: Whether the host answered it.
    :param failure_kind: ``"http_exception"``, ``"omnigent_error"`` or ``"other"``
        when it failed, else ``None``.
    """

    name: ClassVar[str] = "omnigent.shell.command_run"

    actor_id: str | None
    environment_id: str
    command_length: int = 0
    succeeded: bool = True
    failure_kind: str | None = None


@dataclass(frozen=True, kw_only=True)
class PermissionChanged(ServerActivity):
    """A session permission was granted or revoked.

    :param actor_id: The authenticated user, or ``None`` with auth off.
    :param session: The session, or ``None`` when it couldn't be read.
    :param level: The granted level, or ``None`` on a revoke.
    :param revoked: Whether it was a revoke.
    """

    name: ClassVar[str] = "omnigent.session.permission_changed"

    actor_id: str | None
    session: SessionFacts | None
    level: int | None
    revoked: bool = False


@dataclass(frozen=True, kw_only=True)
class ModelChanged(ServerActivity):
    """A session's model was set or cleared.

    :param actor_id: The authenticated user, or ``None`` with auth off.
    :param previous: The session as it was before the change.
    :param change: ``"set"`` or ``"cleared"``.
    :param model: The new model, or ``None`` when cleared.
    :param silent: Whether the change was made without telling the agent.
    :param deferred: Whether it takes effect at the next turn.
    """

    name: ClassVar[str] = "omnigent.session.model_changed"

    actor_id: str | None
    previous: SessionFacts
    change: str
    model: str | None
    silent: bool = False
    deferred: bool = False


class ServerActivityObserver(Protocol):
    """Receives server activity reports.

    ``handle`` is called synchronously on the path that did the work, so it must
    return quickly. An ``Exception`` it raises is logged and never fails the request;
    a ``BaseException`` such as :class:`asyncio.CancelledError` propagates.

    An observer may also define ``takes(activity_type, *, observed_at=None,
    session_id=None, response_id=None) -> bool`` to say whether it wants an activity
    at all. The server asks it only where building the activity costs work on a hot
    path: when a relay stream starts, at each turn end the relay delivers, and before
    a status turn end's harness check. ``observed_at`` is passed for
    :class:`TurnEnded` only. ``session_id`` and ``response_id`` are set only at a
    relay turn end, where ``response_id`` is the turn's response id, or ``None`` when
    it has none, so an observer can decline a turn it has already counted. An
    observer that defines ``takes`` accepts all four arguments; one without it takes
    everything.

    A ``True`` answer at a relay turn end commits the server: it then reads the
    session once and reports exactly one :class:`TurnEnded` for that turn end, unless
    a ``BaseException`` such as a cancel propagates first.
    """

    def handle(self, activity: ServerActivity) -> None:
        """Receive one activity."""
        ...


class _NoObserver:
    """The installed observer when none was passed: it takes and does nothing."""

    def handle(self, activity: ServerActivity) -> None:
        del activity


_NO_OBSERVER = _NoObserver()
_observer: ServerActivityObserver = _NO_OBSERVER


def install_server_activity_observer(observer: ServerActivityObserver | None) -> None:
    """Install *observer* process-wide, or the do-nothing observer for ``None``."""
    global _observer
    _observer = observer if observer is not None else _NO_OBSERVER


def server_activity_observed() -> bool:
    """Whether an observer other than the do-nothing one is installed."""
    return _observer is not _NO_OBSERVER


def server_activity_taken(
    activity_type: type[ServerActivity],
    *,
    observed_at: str | None = None,
    session_id: str | None = None,
    response_id: str | None = None,
) -> bool:
    """Whether the installed observer wants *activity_type*.

    ``False`` with no observer, without calling anything. Otherwise the observer's
    ``takes``, called with all four arguments, or ``True`` when it has none. A
    ``takes`` that raises an ``Exception`` is logged and counts as ``False``.
    """
    observer = _observer
    if observer is _NO_OBSERVER:
        return False
    takes = getattr(observer, "takes", None)
    if takes is None:
        return True
    try:
        return bool(
            takes(
                activity_type,
                observed_at=observed_at,
                session_id=session_id,
                response_id=response_id,
            )
        )
    except Exception:
        _logger.warning(
            "server activity observer's takes failed for %s", activity_type.name, exc_info=True
        )
        return False


def report_server_activity(activity: ServerActivity) -> None:
    """Hand *activity* to the installed observer; an observer's ``Exception`` is logged."""
    observer = _observer
    if observer is _NO_OBSERVER:
        return
    try:
        observer.handle(activity)
    except Exception:
        _logger.warning("server activity observer failed on %s", activity.name, exc_info=True)


def _failure_status(exc: BaseException) -> tuple[int, str]:
    """The status a failed operation answered with, and the kind of failure.

    :returns: ``(status, "http_exception")`` for an HTTP exception,
        ``(status, "omnigent_error")`` for an error carrying an int ``http_status``,
        else ``(500, "other")``.
    """
    if isinstance(exc, HTTPException):
        return exc.status_code, "http_exception"
    status = getattr(exc, "http_status", None)
    if isinstance(status, int) and not isinstance(status, bool):
        return status, "omnigent_error"
    return 500, "other"


class RelayTurnTimer:
    """Times the runner relay's turns and reports each delivered terminal event.

    A turn is armed by its first ``response.in_progress`` since the last terminal.
    Only an armed turn records its first text delta and counts its function calls,
    so a turn that never streamed (a native one) reports ``None`` timings.
    """

    def __init__(self) -> None:
        self.started_at: float | None = None
        self.first_token_at: float | None = None
        self.tool_calls = 0

    def saw_stream_event(self, evt_type: str) -> None:
        """Feed an event's type as the relay first sees it (arming and first token)."""
        if evt_type == "response.in_progress":
            if self.started_at is None:
                self.started_at = time.monotonic()
        elif (
            evt_type == "response.output_text.delta"
            and self.started_at is not None
            and self.first_token_at is None
        ):
            self.first_token_at = time.monotonic()

    async def saw_delivered_event(
        self,
        evt_type: str,
        event: Mapping[str, Any],
        *,
        session_id: str,
        turn_response_id: object,
        conversation_store: ConversationStore,
    ) -> None:
        """Feed an event the relay delivered; a terminal one is reported, then resets."""
        if evt_type == "response.output_item.done":
            item = event.get("item")
            if (
                self.started_at is not None
                and isinstance(item, Mapping)
                and item.get("type") == "function_call"
            ):
                self.tool_calls += 1
            return
        if evt_type not in TERMINAL_RESPONSE_EVENT_TYPES:
            return
        now = time.monotonic()
        if self.started_at is not None:
            duration_ms: int | None = int((now - self.started_at) * 1000)
            ttft_ms = (
                int((self.first_token_at - self.started_at) * 1000)
                if self.first_token_at is not None
                else None
            )
            tool_calls: int | None = self.tool_calls
        else:
            duration_ms = ttft_ms = tool_calls = None
        self.started_at = None
        self.first_token_at = None
        self.tool_calls = 0
        await _report_relay_turn_end(
            evt_type,
            event,
            session_id=session_id,
            response_id=(
                turn_response_id
                if isinstance(turn_response_id, str) and turn_response_id
                else None
            ),
            conversation_store=conversation_store,
            duration_ms=duration_ms,
            time_to_first_token_ms=ttft_ms,
            tool_call_count=tool_calls,
        )


async def _report_relay_turn_end(
    evt_type: str,
    event: Mapping[str, Any],
    *,
    session_id: str,
    response_id: str | None,
    conversation_store: ConversationStore,
    duration_ms: int | None,
    time_to_first_token_ms: int | None,
    tool_call_count: int | None,
) -> None:
    """Report the relay's turn end, reading the session's facts and usage once.

    The activity's own fields are built first. Then the observer is asked, with the
    turn's key, whether it takes this turn end; a ``False`` costs no read and no
    report.
    """
    try:
        response = event.get("response")
        response = response if isinstance(response, Mapping) else {}
        error = response.get("error")
        code = error.get("code") if isinstance(error, Mapping) else None
        usage = TurnUsage.of(response.get("usage"))
    except Exception:
        _logger.warning("server activity: relay turn end not built", exc_info=True)
        return
    if not server_activity_taken(
        TurnEnded, observed_at="stream", session_id=session_id, response_id=response_id
    ):
        return
    session: SessionFacts | None = None
    totals: UsageTotals | None = None
    read_error: str | None = None
    try:
        facts = await asyncio.to_thread(
            conversation_store.get_activity_facts, session_id, with_usage=True
        )
        if facts is not None:
            session, totals = (
                SessionFacts.of_projection(facts),
                UsageTotals.of(facts.session_usage),
            )
    except Exception as exc:  # noqa: BLE001 — the report goes out with the error's class
        read_error = type(exc).__name__
        _logger.debug("server activity: relay turn end session read failed: %s", read_error)
    report_server_activity(
        TurnEnded(
            session_id=session_id,
            http_status=None,
            response_id=response_id,
            terminal_event=evt_type,
            observed_at="stream",
            session=session,
            session_read_error=read_error,
            usage=usage,
            session_usage=totals,
            error_code=code if isinstance(code, str) else None,
            duration_ms=duration_ms,
            time_to_first_token_ms=time_to_first_token_ms,
            tool_call_count=tool_call_count,
        )
    )
