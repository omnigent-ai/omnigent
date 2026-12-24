"""Report what the server did to an observer the embedding application passes in.

An application that embeds the server can pass an observer to
:func:`omnigent.server.app.create_app` (``activity_observer=``) to learn about
these operations: a session created, forked or continued, an event posted to a
session, a session status, a comment, an upload, a shell command, a permission
or a model change, and the events the runner relay streams. No other operation is
reported. Of the events posted to a session, ``compact``, ``compaction``,
``clear``, ``mcp_elicitation``, ``run_in_background``, ``retry_session``,
``function_call_output``, a ``function_call`` that asks for a policy verdict
(``evaluate_policy``), ``subagent.status`` and the ``external_*`` events report
nothing, except ``external_session_status``, which is reported as a session
status, and a ``clear`` that moves the session into a new one, which is reported
as that new session. An event the server refuses with an error reports nothing
either, and neither does a runner's deferred wake that isn't run because the
actor it names can't edit the session. Each report is a frozen
:class:`ServerActivity` that holds the objects the server already had in hand at
that point, such as the request, its body and the stored session, so a report can
carry message content.

With no observer passed, the server installs a do-nothing observer, and no report
is built and no store read is made.

The observer is process-wide, because the runner relay has no request or app in
hand. The most recent ``create_app`` call installs it.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from fastapi import Request

    from omnigent.entities import Comment, Conversation
    from omnigent.runtime.agent_cache import AgentCache
    from omnigent.server.schemas import (
        CreatedSessionResponse,
        ErrorDetail,
        SessionCreateInput,
        SessionEventInput,
        SessionForkRequest,
        SessionResponse,
        UpdateSessionRequest,
    )
    from omnigent.stores import AgentStore, ConversationStore

_logger = logging.getLogger(__name__)


@dataclass(frozen=True, kw_only=True)
class ServerActivity:
    """One reported operation.

    :param session_id: The session it concerns; ``None`` for a failed create that left
        no session.
    :param http_status: The status the server answers with, or ``None`` when the
        operation failed or the report has no response of its own.
    """

    session_id: str | None
    http_status: int | None


@dataclass(frozen=True, kw_only=True)
class SessionCreated(ServerActivity):
    """A JSON ``POST /v1/sessions`` create stands, or it raised *error*.

    A create that fails before its session stands is reported once what it stored is
    undone. One that fails after its session stands, such as while launching it, is
    reported with that session. A create that returns an existing session it lost a
    race to isn't reported, and neither is one undone by a later step of its request.
    The server's own start of a project role's session runs this create with no HTTP
    request or response, so it has no *request* and an ``http_status`` of ``None``.

    :param actor_id: The authenticated user, or ``None`` with auth off.
    :param request: The create request; ``None`` for a role session's start.
    :param body: The create request's body.
    :param response: The new session, when the create stands.
    :param conversation: The new session's stored row, when the create stands.
    :param error: The exception the create raised, when it failed.
    """

    actor_id: str | None
    request: Request | None
    body: SessionCreateInput
    response: SessionResponse | None = None
    conversation: Conversation | None = None
    error: Exception | None = None


@dataclass(frozen=True, kw_only=True)
class BundledSessionCreated(ServerActivity):
    """A multipart create that uploads its agent finished, or raised *error*.

    Unlike a JSON create, a bundled create reports every failure of its request, with
    no session when its undo removed it. One that fails once its session stands, such
    as while launching it, is reported with that session.

    :param actor_id: The authenticated user, or ``None`` with auth off.
    :param request: The create request.
    :param result: The create's response, once its session stands.
    :param error: The exception the create raised, when it failed.
    """

    actor_id: str | None
    request: Request
    result: CreatedSessionResponse | None = None
    error: Exception | None = None


@dataclass(frozen=True, kw_only=True)
class SessionForked(ServerActivity):
    """``POST /v1/sessions/{id}/fork`` created a new session.

    :param actor_id: The authenticated user, or ``None`` with auth off.
    :param request: The fork request.
    :param body: The fork request's body.
    :param response: The new session.
    """

    actor_id: str | None
    request: Request
    body: SessionForkRequest
    response: SessionResponse


@dataclass(frozen=True, kw_only=True)
class SessionContinued(ServerActivity):
    """A rewind, a clear or a role restart the server runs moved a session into a new one.

    The new session is made by a fork, which isn't reported on its own. A native
    terminal's own ``/clear`` or ``/rewind`` goes through the create or fork route
    instead, and is reported as that. ``http_status`` is 200 for a rewind and 202 for
    a clear. It's ``None`` for a role restart, which has no response of its own.

    :param actor_id: The authenticated user, or ``None`` with auth off.
    :param request: The request that asked for it.
    :param reason: ``"rewind"``, ``"clear"`` or ``"role_restart"``.
    :param response: The new session.
    """

    actor_id: str | None
    request: Request
    reason: str
    response: SessionResponse


@dataclass(frozen=True, kw_only=True)
class InputReceived(ServerActivity):
    """An event posted to a session, such as a message or an interrupt, had its outcome.

    ``http_status`` is 202 for an event posted to the events route. It's ``None`` for
    one the server submits itself, such as a create's first message once its sandbox
    is up, a role restart's stop or a tool's interrupt. An event posted while its
    session starts is saved and answered 202, then reported with ``None`` when it's
    delivered.

    :param actor_id: The authenticated user, or ``None`` with auth off.
    :param body: The posted event.
    :param conversation: The session it was posted to.
    :param outcome: ``"accepted"``, ``"denied"`` (the input policy denied it),
        ``"rejected"`` (the dispatcher refused it) or ``"persisted_as_failure"``
        (stored as a failed turn).
    :param policy_verdict: ``"allow"`` when an input policy ran and passed, the
        policy's verdict when it denied the event, else ``None``.
    """

    actor_id: str | None
    body: SessionEventInput
    conversation: Conversation
    outcome: str
    policy_verdict: str | None = None


@dataclass(frozen=True, kw_only=True)
class SessionStatusReported(ServerActivity):
    """A harness's status report for a session was published.

    :param conversation: The session.
    :param status: The reported status, e.g. ``"idle"``.
    :param data: The report's data, as published.
    :param response_id: The turn the report names, or ``None``.
    :param error: The turn error the report carried, or ``None``.
    :param agent_store: The server's agent store.
    :param agent_cache: The server's agent cache.
    :param harness: The session's harness, when the server resolved it.
    :param harness_resolved: Whether the server resolved *harness*.
    """

    conversation: Conversation
    status: str
    data: Mapping[str, Any]
    response_id: str | None
    error: ErrorDetail | None
    agent_store: AgentStore
    agent_cache: AgentCache | None
    harness: str | None
    harness_resolved: bool


@dataclass(frozen=True, kw_only=True)
class CommentCreated(ServerActivity):
    """A comment was stored. ``http_status`` is ``None``; the response status follows.

    :param actor_id: The authenticated user, or ``None`` with auth off.
    :param comment: The stored comment.
    """

    actor_id: str | None
    comment: Comment


@dataclass(frozen=True, kw_only=True)
class FileUploaded(ServerActivity):
    """A file was stored in a session.

    ``http_status`` is ``None`` for a file that rides a session create. Such a file
    is reported once it's stored, so an observer can see one for a create that a
    later step of its request then undoes.

    :param actor_id: The authenticated user, or ``None`` with auth off.
    :param resource: The stored file's resource.
    :param size: Its size in bytes.
    :param content_type: Its content type.
    :param initial_input: Whether it rides a session create.
    """

    actor_id: str | None
    resource: Mapping[str, Any]
    size: int
    content_type: str
    initial_input: bool


@dataclass(frozen=True, kw_only=True)
class ShellCommandRun(ServerActivity):
    """A shell command request against a session's environment finished, or raised *error*.

    :param actor_id: The authenticated user, or ``None`` with auth off.
    :param environment_id: The environment it ran in.
    :param body: The request's body.
    :param error: The exception the request raised, when it failed.
    """

    actor_id: str | None
    environment_id: str
    body: Any
    error: Exception | None = None


@dataclass(frozen=True, kw_only=True)
class PermissionChanged(ServerActivity):
    """A session permission was granted or revoked.

    :param actor_id: The authenticated user, or ``None`` with auth off.
    :param grantee: The user whose permission changed.
    :param level: The granted level, or ``None`` on a revoke.
    """

    actor_id: str | None
    grantee: str
    level: int | None


@dataclass(frozen=True, kw_only=True)
class ModelChanged(ServerActivity):
    """A ``PATCH`` that set or cleared a session's model succeeded.

    :param actor_id: The authenticated user, or ``None`` with auth off.
    :param previous: The session as it was before the change.
    :param updated: The session after the change.
    :param body: The request's body.
    :param clear_model: Whether the model was cleared.
    :param deferred: Whether the change takes effect at the next turn.
    """

    actor_id: str | None
    previous: Conversation
    updated: Conversation
    body: UpdateSessionRequest
    clear_model: bool
    deferred: bool


class RelayStreamObserver(Protocol):
    """Watches the events of one runner relay stream for one session.

    The relay calls ``saw`` and ``delivered`` synchronously and awaits ``turn_ended``
    inline, on the server's event loop, so none may block; the event is the relay's
    live mapping, so treat it as read-only. An ``Exception`` any method raises is
    logged and never reaches the relay; a ``BaseException`` such as
    :class:`asyncio.CancelledError` propagates.
    """

    def saw(self, evt_type: str, event: Mapping[str, Any]) -> None:
        """An event the relay read, before it handles the event's type.

        The relay finishes some events before this point, and those aren't shown:
        session statuses, heartbeats, native turn signals, the failure of one
        queued input, and output from a runner the session stopped.
        """
        ...

    def delivered(self, evt_type: str, event: Mapping[str, Any]) -> None:
        """An event the relay goes on to publish as it read it.

        Not shown: events the relay publishes on their own path first (streamed
        deltas that carry no item, a terminal-pending status, a model-routing
        decision), and a failed response it drops.
        """
        ...

    async def turn_ended(self, event: Mapping[str, Any], *, response_id: object) -> None:
        """A terminal event the relay delivered, after the turn's state was reset.

        :param response_id: The turn's response id as the relay read it from the
            event, which may be ``None``.
        """
        ...


class ServerActivityObserver(Protocol):
    """Receives server activity reports.

    ``handle`` is awaited inline on the server's event loop, on the path that did the
    work, so it must not block. An ``Exception`` it raises is logged and never fails
    the request; a ``BaseException`` such as :class:`asyncio.CancelledError`
    propagates. A report's fields are live server objects, so treat them as
    read-only.
    """

    async def handle(self, activity: ServerActivity) -> None:
        """Receive one activity."""
        ...

    def relay_stream(
        self, session_id: str, conversation_store: ConversationStore
    ) -> RelayStreamObserver | None:
        """An observer for a relay stream that starts for *session_id*, or ``None``."""
        ...


class _NoObserver:
    """The installed observer when none was passed: it does nothing."""

    async def handle(self, activity: ServerActivity) -> None:
        del activity

    def relay_stream(
        self, session_id: str, conversation_store: ConversationStore
    ) -> RelayStreamObserver | None:
        del session_id, conversation_store
        return None


_NO_OBSERVER = _NoObserver()
_observer: ServerActivityObserver = _NO_OBSERVER


def install_server_activity_observer(observer: ServerActivityObserver | None) -> None:
    """Install *observer* process-wide, or the do-nothing observer for ``None``."""
    global _observer
    _observer = observer if observer is not None else _NO_OBSERVER


def server_activity_observed() -> bool:
    """Whether an observer other than the do-nothing one is installed."""
    return _observer is not _NO_OBSERVER


async def report_server_activity(activity: ServerActivity) -> None:
    """Hand *activity* to the installed observer; an observer's ``Exception`` is logged."""
    observer = _observer
    if observer is _NO_OBSERVER:
        return
    try:
        await observer.handle(activity)
    except Exception:
        _logger.warning(
            "server activity observer failed on %s", type(activity).__name__, exc_info=True
        )


class _GuardedRelayStream:
    """Calls a relay stream observer so that none of its errors reach the relay."""

    def __init__(self, stream: RelayStreamObserver) -> None:
        self._stream = stream

    def saw(self, evt_type: str, event: Mapping[str, Any]) -> None:
        try:
            self._stream.saw(evt_type, event)
        except Exception:
            _logger.warning("server activity relay observer failed on %s", evt_type, exc_info=True)

    def delivered(self, evt_type: str, event: Mapping[str, Any]) -> None:
        try:
            self._stream.delivered(evt_type, event)
        except Exception:
            _logger.warning("server activity relay observer failed on %s", evt_type, exc_info=True)

    async def turn_ended(self, event: Mapping[str, Any], *, response_id: object) -> None:
        try:
            await self._stream.turn_ended(event, response_id=response_id)
        except Exception:
            _logger.warning("server activity relay observer failed on a turn end", exc_info=True)


def open_relay_stream(
    session_id: str, conversation_store: ConversationStore
) -> RelayStreamObserver | None:
    """The installed observer's observer for a relay stream that starts, or ``None``.

    ``None`` with no observer, without calling anything, and when the observer
    returns ``None`` or raises an ``Exception``, which is logged.
    """
    observer = _observer
    if observer is _NO_OBSERVER:
        return None
    try:
        stream = observer.relay_stream(session_id, conversation_store)
    except Exception:
        _logger.warning("server activity relay observer failed to open", exc_info=True)
        return None
    return _GuardedRelayStream(stream) if stream is not None else None
