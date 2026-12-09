"""Validate immutable session caps and preserve them through continuation."""

from __future__ import annotations

from collections.abc import Mapping

from omnigent.entities import Conversation
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.session_level_cap import TURN_LEVEL_CAP_LABEL


def has_level_cap(labels: Mapping[str, str] | None) -> bool:
    """Whether the server has stored a cap, including one that cannot be read."""
    return labels is not None and TURN_LEVEL_CAP_LABEL in labels


def refuse_capped_identity_session(project_identity_id: str | None) -> None:
    """Keep identity sessions independent of the internal capped-session creator."""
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

    written = source.labels.get(TURN_LEVEL_CAP_LABEL)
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
