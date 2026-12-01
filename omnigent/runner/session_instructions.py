"""The session instructions the server last sent for each session on this runner.

Set from every session-init envelope, so each native launch of a session adds the
same text: the first launch, a terminal re-created from the Terminal view or after
an idle reap, and a cold boot alike. An envelope's ``""`` clears it; one without the
field, as after a provider the server couldn't read, leaves it as it was.
"""

from __future__ import annotations

_latest: dict[str, str] = {}


def remember_session_instructions(session_id: str, text: str | None) -> None:
    """Keep *text* from the session's latest init envelope.

    ``""`` clears it; ``None``, an envelope without the field, leaves it.
    """
    if text is None:
        return
    if text:
        _latest[session_id] = text
    else:
        _latest.pop(session_id, None)


def forget_session_instructions(session_id: str) -> None:
    """Drop a deleted session's text."""
    _latest.pop(session_id, None)


def latest_session_instructions(session_id: str) -> str | None:
    """The text every native launch of *session_id* adds, or ``None``."""
    return _latest.get(session_id)
