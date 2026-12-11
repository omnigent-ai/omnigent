"""Keeps the session instructions the server last sent for each session on this runner.

Every session-init envelope updates the saved text, so each native launch of a
session adds the same text. That includes the first launch, a terminal re-created
from the Terminal view or after it was closed for being idle, and a launch started
by a turn when the session has no terminal yet. An envelope with ``""`` clears the
saved text. An envelope without the field leaves it as it was; the server leaves
the field out when it could not read a provider.
"""

from __future__ import annotations

_latest: dict[str, str] = {}


def remember_session_instructions(session_id: str, text: str | None) -> None:
    """Save *text* from the session's latest init envelope.

    ``""`` clears the saved text. ``None`` means the envelope had no such field,
    and leaves the saved text as it is.
    """
    if text is None:
        return
    if text:
        _latest[session_id] = text
    else:
        _latest.pop(session_id, None)


def forget_session_instructions(session_id: str) -> None:
    """Remove the saved text of a deleted session."""
    _latest.pop(session_id, None)


def latest_session_instructions(session_id: str) -> str | None:
    """Return the saved text that each native launch of *session_id* adds, or ``None``."""
    return _latest.get(session_id)


def instructions_changed_since_delivery(session_id: str, current: str) -> bool:
    """Whether *current* differs from the text last delivered for *session_id*.

    A session that never received text compares as ``""``. Reads only this
    process's memory, so a per-turn check costs nothing.
    """
    return (_latest.get(session_id) or "") != current
