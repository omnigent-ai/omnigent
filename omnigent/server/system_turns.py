"""Turns the server posts into a session, marked as system turns.

The server writes some user-role turns itself: reliability checks, memory reviews,
landing notices, catch-up notes, the Lead's rollover handoff, relayed Slack and
cross-project messages. They are stored with the session owner as their author, so
in a session other people can see, they would read as if the owner had typed them.
A first line ``[System: <label>]`` marks one as the server's: the web shows it as a
muted system note, never as a person's message, and the Lead's rollover handoff
doesn't count it as an owner message.
"""

from __future__ import annotations

from collections.abc import Iterable

SYSTEM_HEADER_PREFIX = "[System: "


def system_turn(text: str, label: str, *, own_headers: Iterable[str] = ()) -> str:
    """Return *text* with a ``[System: <label>]`` first line.

    *label* must be a fixed string, never text from a person: a ``]`` or line break in
    it would end the marker early. A turn that already opens with one of the producer's
    own fixed headers, ``[<header>] ``, has it folded into the marker instead, so
    ``"[Memory review] Look back"`` becomes ``"[System: Memory review]\\nLook back"``.
    Anything else, including a header naming a person, stays in the body unchanged.

    :param text: The turn's text.
    :param label: The marker's label, e.g. ``"Catch-up"``.
    :param own_headers: Fixed headers the producer writes, e.g. ``("Reliability check",)``.
    """
    if text.startswith(SYSTEM_HEADER_PREFIX):
        return text
    for header in (label, *own_headers):
        opening = f"[{header}]"
        if text.startswith(opening) and text[len(opening) : len(opening) + 1] in (" ", "\n"):
            return f"{SYSTEM_HEADER_PREFIX}{header}]\n{text[len(opening) + 1 :].lstrip(chr(10))}"
    return f"{SYSTEM_HEADER_PREFIX}{label}]\n{text}"


# Labels of the server's housekeeping notes: they carry nothing a person or another
# session said, so they aren't new work for a role (a memory review skips them).
# Relayed Slack and Lead messages and file-comment hand-offs do carry requests.
HOUSEKEEPING_LABELS = frozenset(
    {
        "Reliability check",
        "Memory review",
        "Branch merge",
        "Landing queue",
        "Catch-up",
        "Lead handoff",
        "Stuck tool call resolved",
    }
)


def is_housekeeping_turn(text: str) -> bool:
    """Whether *text* is one of the server's housekeeping notes, marked or from before."""
    return any(
        text.startswith((f"{SYSTEM_HEADER_PREFIX}{label}]", f"[{label}]"))
        for label in HOUSEKEEPING_LABELS
    )
