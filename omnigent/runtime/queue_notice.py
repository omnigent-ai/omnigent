"""What an agent is told about the messages waiting for it, and how to act on a backlog.

The queue line rides each message handed to a busy session as hidden framework
context, never as message text, so it costs nothing while nothing else waits.
The guidance it points to is part of every agent's framework instructions.
"""

from __future__ import annotations

from typing import Literal

FALLING_BEHIND_HEADING = "When you fall behind"

FALLING_BEHIND_INSTRUCTION = (
    f"## {FALLING_BEHIND_HEADING}\n"
    "When your input line says you're falling behind:\n"
    "1. Batch: answer related messages together in one reply, not one by one.\n"
    "2. Say so once: tell the people waiting that you're behind and roughly when you'll get "
    "to them. Don't repeat it on every message.\n"
    "3. Hand work off: delegate tickets and sub-tasks to roles or helper sessions instead of "
    "doing them all yourself.\n"
    "4. Slow your own checks: lengthen your recurring timers and polls until you've caught up.\n"
    "5. Cut the noise: skip @mentions, broadcasts and peer messages that aren't needed.\n"
    "6. If a message you send to another session is refused because it's overloaded, don't "
    "resend it. Put it on the ticket instead, where it'll be read when that session catches up."
)


def wait_text(seconds: float) -> str:
    """A wait as people read it: ``"40 s"`` under a minute, else whole minutes (``"9 min"``)."""
    whole = max(0, int(seconds))
    return f"{whole} s" if whole < 60 else f"{whole // 60} min"


def queue_note(
    *,
    state: Literal["busy", "over"] | None,
    waiting: int,
    oldest_wait_s: float | None,
    busy_s: float,
    queued_while_busy_s: float,
    window_s: float,
    people_limit: tuple[int, int] | None = None,
    one_person: bool = False,
) -> str | None:
    """
    The line for a message handed to a session while others wait, or ``None``.

    :param state: ``busy`` or ``over`` from the session's utilization; anything
        calmer adds no line of its own.
    :param waiting: Messages still waiting besides the one being handed over.
    :param oldest_wait_s: How long the oldest of them has waited, if known.
    :param busy_s: Seconds spent in turns over the utilization window.
    :param queued_while_busy_s: Seconds of that with messages waiting.
    :param window_s: The utilization window, e.g. 300 for the last 5 minutes.
    :param people_limit: ``(queued, cap)`` when people's messages are at a cap.
    :param one_person: The cap reached is one person's, not everyone's together.
    :returns: The line, e.g. ``"Queue: 3 waiting, the oldest for 2 min. You've been
        busy 80% of the last 5 minutes."``, or ``None`` when there's nothing to say.
    """
    if waiting <= 0:
        return None
    minutes = round(window_s / 60)
    oldest = "" if oldest_wait_s is None else f", the oldest for {wait_text(oldest_wait_s)}"
    parts: list[str] = []
    if state == "over":
        waited_minutes = max(1, int(queued_while_busy_s // 60))
        parts.append(
            f"You're falling behind: {waiting} waiting{oldest}, and messages have waited "
            f"while you worked for {waited_minutes} of the last {minutes} minutes. "
            f'See "{FALLING_BEHIND_HEADING}" in your instructions.'
        )
    elif state == "busy":
        percent = min(100, round(100 * busy_s / window_s))
        parts.append(
            f"Queue: {waiting} waiting{oldest}. "
            f"You've been busy {percent}% of the last {minutes} minutes."
        )
    if people_limit is not None:
        queued, cap = people_limit
        parts.append(
            f"One person's messages are at the limit ({queued} of {cap}). "
            "Their new ones are refused until you catch up."
            if one_person
            else f"Messages from people are at the limit ({queued} of {cap}). "
            "New ones are refused until you catch up."
        )
    return " ".join(parts) or None
