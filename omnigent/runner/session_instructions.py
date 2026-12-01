"""The session instructions the server last sent for each session on this runner.

Set from every session-init envelope, so each native launch of a session adds the
same text: the first launch, a terminal re-created from the Terminal view or after
an idle reap, and a cold boot alike.
"""

from __future__ import annotations

_latest: dict[str, str] = {}


def remember_session_instructions(session_id: str, text: str | None) -> None:
    """Keep *text* from the session's latest init envelope; ``None`` clears it."""
    if text is None:
        _latest.pop(session_id, None)
    else:
        _latest[session_id] = text


def forget_session_instructions(session_id: str) -> None:
    """Drop a deleted session's text."""
    _latest.pop(session_id, None)


def latest_session_instructions(session_id: str) -> str | None:
    """The text every native launch of *session_id* adds, or ``None``."""
    return _latest.get(session_id)
