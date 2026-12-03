"""Keep a session's level cap from reaching other sessions.

Server code can create a session with a level cap (see ``_TURN_LEVEL_CAP_LABEL``),
so that it does less in its project than its user could. Every other session the user
has runs at the user's own level. So a capped session can't create sessions, be copied
into one, or message one: children, sub-agents, forks, side chats, siblings, workers
and automations that run anywhere else are all refused. A cap that can't be read
refuses too, since the label alone marks the session as capped.

The one exception is a continuation of the session itself, made by ``/clear`` or
``/rewind``. It replaces the session, so it keeps the session's cap, written in its
own insert.

The checks here read the label of a session row the caller has already loaded with
its labels, so they run no query of their own, and they hold whether or not Factory
is on.
"""

from __future__ import annotations

from collections.abc import Mapping

from omnigent.entities import Conversation
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.routes._sessions.common import _TURN_LEVEL_CAP_LABEL


def has_level_cap(labels: Mapping[str, str] | None) -> bool:
    """Whether a session's *labels* give it a level cap, whether or not it can be read."""
    return labels is not None and _TURN_LEVEL_CAP_LABEL in labels


def refuse_capped_source(source: Conversation | None, action: str) -> None:
    """Refuse *action* for *source* when it has a level cap.

    :param source: The session the request comes from or names, loaded with its
        labels, or ``None``.
    :param action: What the session would do, completing "A session with a level cap
        can't ...", e.g. ``"start other sessions"``.
    :raises OmnigentError: ``FORBIDDEN`` when *source* has a level cap.
    """
    if source is not None and has_level_cap(source.labels):
        raise OmnigentError(f"A session with a level cap can't {action}", code=ErrorCode.FORBIDDEN)


def refuse_capped_identity_session(project_identity_id: str | None) -> None:
    """Refuse a level cap on a project identity's session.

    An identity's session takes the identity's work and messages from the whole
    project, and it starts its own sessions, so it can't work under a cap.

    :raises OmnigentError: ``INVALID_INPUT`` when *project_identity_id* names one.
    """
    if project_identity_id is not None:
        raise OmnigentError(
            "An identity's session can't have a level cap", code=ErrorCode.INVALID_INPUT
        )


def continuation_level_cap(source: Conversation, requested: int | None = None) -> int | None:
    """The level cap of a session that continues *source*: the lower of *source*'s cap
    and *requested*, or ``None`` when neither has one.

    :param source: The session being continued, loaded with its labels.
    :param requested: A cap the creator asks for as well, or ``None``.
    :raises OmnigentError: ``FORBIDDEN`` when *source*'s cap can't be read, so the
        continuation never runs at its user's own level instead.
    """
    from omnigent.factory.notifications import read_level_cap

    written = source.labels.get(_TURN_LEVEL_CAP_LABEL)
    if written is None:
        return requested
    try:
        cap = read_level_cap(written)
    except OmnigentError as exc:
        raise OmnigentError(
            "This session's level cap can't be read, so it can't continue in a new session",
            code=ErrorCode.FORBIDDEN,
        ) from exc
    return cap if requested is None else min(cap, requested)
