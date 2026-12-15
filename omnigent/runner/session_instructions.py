"""Keeps the session instructions the server last sent for each session on this runner.

Every session-init envelope updates the saved text, so each native launch of a
session adds the same text. That includes the first launch, a terminal re-created
from the Terminal view or after it was closed for being idle, and a launch started
by a turn when the session has no terminal yet. An envelope with ``""`` clears the
saved text. An envelope without the field leaves it as it was; the server leaves
the field out when it could not read a provider. The framework skills the server
offers a session (``session_skills``) are kept the same way.
"""

from __future__ import annotations

_latest: dict[str, str] = {}
_latest_skills: dict[str, frozenset[str]] = {}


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


def remember_session_skills(session_id: str, names: list[str] | None) -> None:
    """Save the framework skills the session's latest init envelope offers it.

    ``[]`` clears them. ``None`` means the envelope had no such field, and leaves
    them as they are.
    """
    if names is None:
        return
    if names:
        _latest_skills[session_id] = frozenset(names)
    else:
        _latest_skills.pop(session_id, None)


def forget_session_instructions(session_id: str) -> None:
    """Remove the saved text and skills of a deleted session."""
    _latest.pop(session_id, None)
    _latest_skills.pop(session_id, None)


def latest_session_instructions(session_id: str) -> str | None:
    """Return the saved text that each native launch of *session_id* adds, or ``None``."""
    return _latest.get(session_id)


def latest_session_skills(session_id: str) -> frozenset[str]:
    """Return the framework skills the server last offered *session_id*, or none."""
    return _latest_skills.get(session_id, frozenset())
