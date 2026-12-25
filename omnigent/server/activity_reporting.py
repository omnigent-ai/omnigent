"""Report what the server did to an observer the embedding application passes in.

An application that embeds the server can pass an observer to
:func:`omnigent.server.app.create_app` (``activity_observer=``). The server hands it one
:class:`ActivityReport` for each operation below as the operation ends, and shows it the
events the runner relay streams. No other operation is reported. A report holds the
objects the server already had in hand, such as the request, its body and the stored
session, so it can carry message content. Its ``attributes`` hold decisions the server
made along the way, under the names listed with each operation; one the operation
didn't reach is absent.

``session.created``
    A ``POST /v1/sessions`` create, or the server's own start of a project role's
    session, which has no request and an ``http_status`` of ``None``. A JSON create is
    reported from the point it starts to store its session, so a request refused before
    that isn't reported; a multipart create that uploads its agent reports every failure
    of its request. ``bundled``: ``True`` for that multipart create. ``joined``: ``True``
    when the create lost a race to start a project identity's session and returns the
    session that won.
``session.forked``
    ``POST /v1/sessions/{id}/fork``.
``session.continued``
    A rewind or a role restart moved a session into a new one, made by a fork that isn't
    reported on its own; ``conversation`` is the session it moved from. ``reason``:
    ``"rewind"`` or ``"role_restart"``.
``session.input``
    An event the server handled for a session: posted to the events route (``202``),
    sent by its runner, or submitted by the server itself, such as a create's first
    message, a role restart's stop or a tool's interrupt. ``outcome``: ``"accepted"``,
    ``"denied"`` (an input policy denied it), ``"rejected"`` (the dispatcher refused it)
    or ``"persisted_as_failure"`` (stored as a failed turn), for an event that starts,
    steers or stops a turn. ``policy_verdict``: ``"allow"`` when an input policy ran and
    passed, its verdict when it denied the event.
``session.status``
    A harness's status for a session was published, reported at once rather than with
    the ``session.input`` that carried it. ``status``, ``response_id``,
    ``turn_outcome``, ``turn_completed``, ``error_code`` (the turn error's code), and
    ``harness`` when the server resolved the session's harness to handle the status.
``comment.created``
    ``POST /v1/sessions/{id}/comments`` stored a comment. A refused one isn't reported.
``file.uploaded``
    ``POST /v1/sessions/{id}/resources/files``. ``size`` (bytes) and ``content_type``.
``shell.run``
    A shell command request against a session's environment. ``environment_id``.
``session.permission_changed``
    A session permission was granted or revoked; a refused change isn't reported.
    ``grantee``, and ``level``: the granted level, ``None`` on a revoke.
``session.updated``
    ``PATCH /v1/sessions/{id}``. When it set or cleared the model, once that change
    stands (a live one once the terminal applied it): ``model`` (the new model, ``None``
    when cleared), ``clear_model`` and ``deferred`` (it takes effect at the next turn),
    with ``conversation`` the session as it was before.

With no observer passed, the server installs a do-nothing observer.

The observer is process-wide, because the runner relay has no request or app in
hand. The most recent ``create_app`` call installs it.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from omnigent.entities import Conversation
    from omnigent.stores import ConversationStore

_logger = logging.getLogger(__name__)

Attribute = str | int | float | bool | None


@dataclass(kw_only=True, eq=False)
class ActivityReport:
    """One reported operation, filled in as the operation runs.

    :param name: The operation, e.g. ``"session.created"``; see the module docstring.
    :param session_id: The session it concerns. A create's is ``None`` until its
        session is stored, and again once a failure undoes it.
    :param actor_id: The authenticated user, or ``None`` with auth off.
    :param http_status: The status the server answers with, or the one the error
        carries when the operation failed; ``None`` when there is none, as for an
        operation with no response of its own.
    :param request: The request, or the context the server submitted an event with.
    :param body: The request's body, or the submitted event.
    :param result: What the operation returns. A failed create's session that stands
        is kept here too.
    :param conversation: The stored session the operation worked on.
    :param error: The exception the operation raised, when it failed.
    :param attributes: The decisions it made, by name.
    """

    name: str
    session_id: str | None = None
    actor_id: str | None = None
    http_status: int | None = None
    request: Any = None
    body: Any = None
    result: Any = None
    conversation: Conversation | None = None
    error: Exception | None = None
    attributes: dict[str, Attribute] = field(default_factory=dict)


class RelayStreamObserver(Protocol):
    """Watches the events of one runner relay stream for one session.

    The relay calls each method synchronously on the server's event loop, so none may
    block or wait; the event is the relay's live mapping, so treat it as read-only. An
    ``Exception`` any method raises is logged and never reaches the relay.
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

    def turn_ended(self, event: Mapping[str, Any], *, response_id: object) -> None:
        """A terminal event the relay delivered, after the turn's state was reset.

        :param response_id: The turn's response id as the relay read it from the
            event, which may be ``None``.
        """
        ...


class ServerActivityObserver(Protocol):
    """Receives server activity reports.

    ``handle`` is called synchronously on the server's event loop, on the path that did
    the work, so it must not block or wait; an observer queues its own I/O. An
    ``Exception`` it raises is logged and never fails the operation. A report's fields
    are live server objects, so treat them as read-only.
    """

    def handle(self, report: ActivityReport) -> None:
        """Receive one report."""
        ...

    def relay_stream(
        self, session_id: str, conversation_store: ConversationStore
    ) -> RelayStreamObserver | None:
        """An observer for a relay stream that starts for *session_id*, or ``None``."""
        ...


class _NoObserver:
    """The installed observer when none was passed: it does nothing."""

    def handle(self, report: ActivityReport) -> None:
        del report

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


@contextlib.contextmanager
def activity_report(
    name: str,
    *,
    session_id: str | None = None,
    actor_id: str | None = None,
    http_status: int | None = None,
    request: Any = None,
    body: Any = None,
    result: Any = None,
    conversation: Conversation | None = None,
    **attributes: Attribute,
) -> Iterator[ActivityReport]:
    """Report the operation the ``with`` block runs, once, as the block ends.

    The block fills in the report as it learns things. A block that ends normally is
    reported as it stands; one that raises an ``Exception`` is reported with it as
    ``error`` and with the HTTP status it carries, then the exception propagates. A
    cancellation isn't reported.
    """
    report = ActivityReport(
        name=name,
        session_id=session_id,
        actor_id=actor_id,
        http_status=http_status,
        request=request,
        body=body,
        result=result,
        conversation=conversation,
        attributes=dict(attributes),
    )
    try:
        yield report
    except Exception as exc:
        report.error = exc
        report.http_status = _http_status(exc)
        _hand(report)
        raise
    _hand(report)


def report_activity(name: str, **fields: Any) -> None:
    """Report an operation that has nothing left to run, as :func:`activity_report` does."""
    with activity_report(name, **fields):
        pass


def _http_status(exc: Exception) -> int | None:
    """The HTTP status *exc* carries, as an ``OmnigentError`` or ``HTTPException`` does."""
    for attr in ("http_status", "status_code"):
        status = getattr(exc, attr, None)
        if isinstance(status, int):
            return status
    return None


def _hand(report: ActivityReport) -> None:
    """Hand *report* to the installed observer; an observer's ``Exception`` is logged."""
    observer = _observer
    if observer is _NO_OBSERVER:
        return
    try:
        observer.handle(report)
    except Exception:
        _logger.warning("server activity observer failed on %s", report.name, exc_info=True)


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

    def turn_ended(self, event: Mapping[str, Any], *, response_id: object) -> None:
        try:
            self._stream.turn_ended(event, response_id=response_id)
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
