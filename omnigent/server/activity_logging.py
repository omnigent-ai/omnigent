"""Log what the server did to the embedding application's observer, not to the server's Python log.

An application that embeds the server can pass an observer to
:func:`omnigent.server.app.create_app` (``activity_observer=``). The server hands it one
:class:`ActivityLog` for each operation below as the operation ends. No other
operation is logged. Each log holds the
objects the server already had in hand, such as the request, its body and the stored
session, so it can carry message content, and the request's headers and cookies, which
can hold the caller's credentials, even for a refused operation. Its ``attributes`` hold
decisions the server made along the way, under the names listed with each operation; one
the operation didn't reach is absent.

When its request is cancelled, a create still runs to its end and is logged, with two
exceptions. A create that names a ``parent_session_id`` stops with its request and isn't
logged. Any other multipart create that uploads its agent isn't logged, though the work
it started still finishes. A rewind is the same: it isn't logged, but its move into the
new session still finishes.

``session.created``
    A ``POST /v1/sessions`` create, or one of its orchestrated forms
    (``POST /v1/sessions/orchestrated`` and ``POST /v1/sessions/orchestrated/host``), or
    the server's own start of a project role's session, which has no request and an
    ``http_status`` of ``None``. A JSON create is logged once the route has run its own
    checks, such as of its body and first input, and starts creating the session: a
    request those checks refuse isn't logged, and a refusal after that is. A multipart
    create that uploads its agent logs every failure once its form is read. ``bundled``:
    ``True`` for that multipart create. ``joined``: ``True`` when the create lost a race
    to start a project identity's session to one that became ready; it then returns that
    session or raises an error. A role's start never sets it: it logs the session it
    stores, even when it then loses that race and returns the winner or fails.
``session.forked``
    ``POST /v1/sessions/{id}/fork``.
``session.continued``
    A rewind or a role restart moved a session into a new one, made by a fork that isn't
    logged on its own; ``conversation`` is the session it moved from. ``reason``:
    ``"rewind"`` or ``"role_restart"``.
``session.input``
    An event the server handled for a session: posted to the events route (``202``),
    sent by its runner, or submitted by the server itself, such as a create's first
    message, a role restart's stop or a tool's interrupt. ``outcome``: ``"accepted"``,
    ``"denied"`` (an input policy denied it), ``"rejected"`` (the dispatcher refused it)
    or ``"persisted_as_failure"`` (stored as a failed turn), for an event that starts,
    steers or stops a turn. ``policy_verdict``: ``"allow"`` when the input-policy check
    let the event through, including an approved ask; its verdict when it denied the
    event. A run of transcript items an events batch stores in one call logs each
    item once the run is stored; a run that fails logs none of its items. A batch
    entry the server handled logs ``http_status`` ``202``, even when a later entry
    fails the request. An event saved while its session starts logs twice: when
    the events route saves it (``202``, with no ``outcome``), and when the server
    delivers it (its ``outcome``, with no ``http_status``).
``session.status``
    A status edge a session's harness reported, logged at once rather than with the
    ``session.input`` that carried it. A trailing idle that a failed session holds back
    from its shown status is still logged. ``status``, ``response_id``,
    ``turn_outcome`` (a string), ``turn_completed`` (a bool), each ``None`` when the
    harness sent another type, ``error_code`` (the turn error's code), and ``harness``
    when the server resolved the session's harness to handle an idle.
``session.turn_ended``
    A turn relayed from a session's runner ended, logged after the relay has tried
    to store its terminal event; ``body`` is that event. ``response_id`` (the turn's),
    ``latency_ms`` (from the turn's ``response.in_progress`` to its end),
    ``first_token_ms`` (to its first text delta, ``None`` without one) and
    ``tool_calls`` (its completed function calls); all three are ``None`` when the
    relay saw no start of the turn.
``comment.created``
    ``POST /v1/sessions/{id}/comments``.
``file.uploaded``
    ``POST /v1/sessions/{id}/resources/files``. ``size`` (bytes) and ``content_type``.
``shell.run``
    A shell command request against a session's environment. ``environment_id``.
``session.permission_changed``
    A session permission grant or revoke. ``grantee``, and ``level``: the granted
    level, ``None`` on a revoke.
``session.updated``
    ``PATCH /v1/sessions/{id}``. When it set or cleared the model, once that change
    stands (a live one once the terminal applied it): ``model`` (the new model, ``None``
    when cleared), ``clear_model`` and ``deferred`` (it takes effect at the next turn),
    with ``conversation`` the session as it was before.

With no observer passed, nothing is logged.

The observer is process-wide, since the relay logs with no request or app to hand:
the most recent ``create_app`` call installs it.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from omnigent.entities import Conversation

_logger = logging.getLogger(__name__)

Attribute = str | int | float | bool | None


@dataclass(kw_only=True, eq=False)
class ActivityLog:
    """One logged operation, filled in as the operation runs.

    :param name: The operation, e.g. ``"session.created"``; see the module docstring.
    :param session_id: The session it concerns. A create's is ``None`` until its
        session is stored, and again once a failure undoes it. The undo is best effort:
        a step of it that fails goes to the server's Python log, and this is ``None``
        even when that step was the delete, which leaves the session stored.
    :param http_status: The status the server answers with, or the one the error
        carries when the operation failed; ``None`` when there is none, as for an
        operation with no response of its own.
    :param request: The request, or the context the server submitted an event with.
    :param body: The request's body, the submitted event, or the event that ended a
        relayed turn.
    :param result: What the operation returns. When a create fails after storing its
        session and the server doesn't try to undo it, that session is kept here too.
        ``session.input``, ``session.status``, ``session.turn_ended``,
        ``session.permission_changed`` and a role restart's ``session.continued`` leave
        it ``None``.
    :param conversation: The stored session the operation worked on.
    :param error: The exception the operation raised, when it failed.
    :param attributes: The decisions it made, by name.
    """

    name: str
    session_id: str | None = None
    http_status: int | None = None
    request: Any = None
    body: Any = None
    result: Any = None
    conversation: Conversation | None = None
    error: Exception | None = None
    attributes: dict[str, Attribute] = field(default_factory=dict)


class ServerActivityObserver(Protocol):
    """Receives the server's activity logs.

    ``handle`` is called synchronously on the server's event loop, on the path that did
    the work, so it must not block or wait; an observer queues its own I/O. An
    ``Exception`` it raises goes to the server's Python log and never fails the operation.
    A log's fields are live server objects, so treat them as read-only.
    """

    def handle(self, activity: ActivityLog) -> None:
        """Receive one log."""
        ...


_observer: ServerActivityObserver | None = None


def install_server_activity_observer(observer: ServerActivityObserver | None) -> None:
    """Install *observer* process-wide; with ``None``, nothing is logged."""
    global _observer
    _observer = observer


@contextlib.contextmanager
def activity_log(
    name: str,
    *,
    session_id: str | None = None,
    http_status: int | None = None,
    request: Any = None,
    body: Any = None,
    result: Any = None,
    conversation: Conversation | None = None,
    **attributes: Attribute,
) -> Iterator[ActivityLog]:
    """Log the operation the ``with`` block runs, once, as the block ends.

    The block fills in the log as it learns things. A block that ends normally is
    logged as it stands; one that raises an ``Exception`` is logged with it as
    ``error`` and with the HTTP status it carries, then the exception propagates. A
    cancellation isn't logged.
    """
    activity = ActivityLog(
        name=name,
        session_id=session_id,
        http_status=http_status,
        request=request,
        body=body,
        result=result,
        conversation=conversation,
        attributes=dict(attributes),
    )
    try:
        yield activity
    except Exception as exc:
        activity.error = exc
        activity.http_status = _http_status(exc)
        _hand(activity)
        raise
    _hand(activity)


def log_activity(name: str, **fields: Any) -> None:
    """Log an operation that has nothing left to run, as :func:`activity_log` does."""
    with activity_log(name, **fields):
        pass


def _http_status(exc: Exception) -> int | None:
    """The HTTP status *exc* carries, as an ``OmnigentError`` or ``HTTPException`` does."""
    for attr in ("http_status", "status_code"):
        status = getattr(exc, attr, None)
        if isinstance(status, int):
            return status
    return None


def _hand(activity: ActivityLog) -> None:
    """Hand *activity* to the installed observer; its ``Exception`` goes to the Python log."""
    observer = _observer
    if observer is None:
        return
    try:
        observer.handle(activity)
    except Exception:
        _logger.warning("server activity observer failed on %s", activity.name, exc_info=True)
