"""Keeps the session instructions the server last sent for each session on this runner.

Every session-init envelope updates the saved text, so each native launch of a
session adds the same text. That includes the first launch, a terminal re-created
from the Terminal view or after it was closed for being idle, and a launch started
by a turn when the session has no terminal yet. An envelope with ``""`` clears the
saved text. An envelope without the field leaves it as it was; the server leaves
the field out when it could not read a provider. The framework skills the server
offers a session (``session_skills``) are kept the same way.
Processes without a launch record after restart or eviction wait until their next launch.
Unknown removals are not announced, avoiding removal notices for non-Factory sessions.
Terminal-only users receive edits on the next routed message or relaunch.
"""

from __future__ import annotations

from omnigent.runtime.project_instructions_notice import (
    PROJECT_INSTRUCTIONS_REMOVED_NOTICE,
    PROJECT_INSTRUCTIONS_UPDATED_NOTICE,
)

_latest: dict[str, str] = {}
_latest_skills: dict[str, frozenset[str]] = {}
_given: dict[str, str | None] = {}
_GIVEN_MAX = 4096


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
    _given.pop(session_id, None)


def latest_session_instructions(session_id: str) -> str | None:
    """Return the saved text that each native launch of *session_id* adds, or ``None``."""
    return _latest.get(session_id)


def latest_session_skills(session_id: str) -> frozenset[str]:
    """Return the framework skills the server last offered *session_id*, or none."""
    return _latest_skills.get(session_id, frozenset())


def remember_given_instructions(session_id: str, text: str | None) -> None:
    """Record launch or completed delivery text with bounded session memory."""
    if len(_given) >= _GIVEN_MAX and session_id not in _given:
        _given.pop(next(iter(_given)))
    _given[session_id] = text


def transfer_session_instructions(source_session_id: str, target_session_id: str) -> None:
    """Carry the launch record when the same Claude process changes sessions."""
    if source_session_id in _given:
        remember_given_instructions(target_session_id, _given[source_session_id])
    else:
        _given.pop(target_session_id, None)


def session_instructions_update(session_id: str) -> str | None:
    """Return changed text only for a process this runner knows has the hidden hook."""
    if session_id not in _given:
        return None
    current = latest_session_instructions(session_id)
    if current == _given[session_id]:
        return None
    return (
        PROJECT_INSTRUCTIONS_UPDATED_NOTICE + current
        if current
        else PROJECT_INSTRUCTIONS_REMOVED_NOTICE
    )
