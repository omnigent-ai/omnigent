"""Memory review: a periodic nudge for each project role to keep its memory current.

A role saves memories only when it remembers to. When a project turns this on
(``config["memory_review"] = {"enabled": true}``), the reliability loop asks each
role's main session, once it has finished new work and sat idle, to look back over
that work and save what a later session would need. A fact that contradicts an
existing memory goes to a person as a ticket marked Needs response instead of
overwriting it.

The review runs in the role's own session, so it reuses that session's context,
persona and memory rules, and costs one turn on the role's own model.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

CONFIG_KEY = "memory_review"
PREFIX = "Memory review"
# At most one review per role this often, and only after new work.
_DEFAULT_HOURS = 24.0
_MIN_HOURS = 1.0
# The role's session must have been idle this long, so its work is finished.
_DEFAULT_IDLE_MINUTES = 15.0
# Reviews sent per project in one loop pass, so a big team isn't nudged at once.
MAX_PER_PASS = 3


@dataclass(frozen=True)
class ReviewSettings:
    enabled: bool
    interval_s: float
    idle_s: float


def review_settings(config: dict[str, Any]) -> ReviewSettings:
    """The project's memory-review settings; off unless the project turns it on."""
    raw = config.get(CONFIG_KEY)
    raw = raw if isinstance(raw, dict) else {}
    hours = raw.get("hours", _DEFAULT_HOURS)
    hours = float(hours) if isinstance(hours, (int, float)) and hours >= _MIN_HOURS else None
    idle = raw.get("idle_minutes", _DEFAULT_IDLE_MINUTES)
    idle = float(idle) if isinstance(idle, (int, float)) and idle >= 0 else None
    return ReviewSettings(
        enabled=raw.get("enabled") is True,
        interval_s=(hours or _DEFAULT_HOURS) * 3600,
        idle_s=(_DEFAULT_IDLE_MINUTES if idle is None else idle) * 60,
    )


@dataclass
class RoleReview:
    """When a role was last asked to review its memory, and how far its session had got.

    ``position`` counts the session's items, so new work means new items; a rename or a
    label edit moves ``activity_at`` but adds none. ``settled`` turns true once the
    review's own turn has finished.
    """

    at: float = 0.0
    activity_at: int = 0
    settled: bool = False
    position: int = 0
    # When this review or baseline was recorded: new work is counted from here.
    seen_at: float = 0.0


# A saved review from before positions were kept; the next pass sets a baseline for it.
NEEDS_BASELINE = -1


def baseline(*, activity_at: int, position: int, now: float) -> RoleReview:
    """Where a role stood when the loop first saw it with reviews on: no review is due
    for work done before that, so turning reviews on doesn't review idle roles."""
    return RoleReview(
        at=0.0, activity_at=activity_at, settled=True, position=position, seen_at=now
    )


def settle(
    last: RoleReview, *, status: str, activity_at: int, position: int, new_turns: int
) -> None:
    """Absorb the review turn once the session is idle after it.

    :param new_turns: Turns since the review was sent that count as new work (see
        ``is_housekeeping_turn``). With none, the turn is absorbed; when a person also
        wrote, nothing is, so the next review (after the interval) covers what they asked.
    """
    if last.settled or status != "idle" or position <= last.position:
        return
    last.settled = True
    if new_turns == 0:
        last.activity_at, last.position = activity_at, position


def absorb_housekeeping(last: RoleReview, *, activity_at: int, position: int, now: float) -> None:
    """Fold turns that are only the server's housekeeping notes into the baseline."""
    last.activity_at, last.position, last.seen_at = activity_at, position, now


def review_due(
    last: RoleReview,
    settings: ReviewSettings,
    *,
    status: str,
    activity_at: int,
    position: int,
    now: float,
) -> bool:
    """Whether to ask a role to review its memory now.

    Only an idle session with new items since the last review (or its baseline), quiet
    for at least ``idle_s``, and at least ``interval_s`` after the last review. A review
    still running, or one that never ran, adds no new work of its own, so it isn't
    retried until the role does more.
    """
    if status != "idle" or activity_at <= 0 or now - activity_at < settings.idle_s:
        return False
    return position > last.position and now - last.at >= settings.interval_s


def review_message(since: float | None) -> str:
    """The note asking a role's session to review its memory."""
    window = (
        "since your last memory review"
        if since
        else "so far in this session, and in earlier sessions for this role you can read"
    )
    return (
        f"[{PREFIX}] Look back over your work {window}, and keep this role's project "
        "memory current:\n"
        "- Save what a later session for this role couldn't work out on its own, such as "
        "decisions, preferences, constraints and gotchas, with memory_write: your own notes "
        "in your area, project-wide facts under /project/. Check memory_list or "
        "memory_search first, and update an existing memory rather than adding a "
        "near-duplicate.\n"
        "- If something you learned contradicts an existing memory, or would change it in a "
        "major way, don't overwrite it. Ask a person: create a ticket titled "
        "'Memory check: <topic>' that quotes the current memory and the new fact, with the "
        "label needs-human set to the exact question (which one is right).\n"
        "- Bring your working state up to date.\n"
        "Don't save secrets, credentials or one-off task details. Reply in one line: what you "
        "saved, updated or asked about, or that nothing needed saving."
    )
