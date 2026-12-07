"""Hard caps on the messages people and other agents can have waiting for one session.

A message waits either as a saved input on the session's queue or, once handed to
its runner, in the in-memory pending index until the agent's transcript shows it.
Both are counted, each message once. A send over a cap is refused before it is
queued, so the sender keeps the text and nothing is dropped silently.
"""

from __future__ import annotations

import asyncio
import logging
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Literal

from omnigent.entities.conversation import Conversation
from omnigent.errors import QueueFullError
from omnigent.runtime import pending_inputs
from omnigent.runtime.queue_notice import queue_note
from omnigent.server import session_queue_stats
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.schemas import PersonQueueStats, QueueClassStats, QueueStats

_logger = logging.getLogger(__name__)

# One person's messages waiting for one session, and everyone's together.
PERSON_CAP_PER_PERSON = 10
PERSON_CAP_ALL = 20
# Messages from other sessions waiting for this one.
PEER_CAP = 10

# The class of the message this request is sending, so a runner's "buffered" answer
# is counted against the right cap.
sending_class: ContextVar[str | None] = ContextVar("sending_class", default=None)


@dataclass
class Waiting:
    """What already waits for a session, by class."""

    person_by_sender: dict[str, int] = field(default_factory=dict)
    person: int = 0
    peer: int = 0
    automatic: int = 0
    timer: int = 0
    oldest_at: dict[str, float] = field(default_factory=dict)

    def _note(self, input_class: str, created_at: float) -> None:
        oldest = self.oldest_at.get(input_class)
        if oldest is None or created_at < oldest:
            self.oldest_at[input_class] = created_at


def count_waiting(
    conv: Conversation, saved: list[Any] | None, *, excluding: str | None = None
) -> Waiting:
    """
    Count the messages waiting for ``conv`` from its saved inputs and pending index.

    :param conv: The session.
    :param saved: Its saved inputs (``list_pending_inputs``), or ``None`` when it
        keeps no saved queue.
    :param excluding: Pending id of a message to leave out, e.g. the one being
        handed to the agent now.
    """
    from omnigent.server.startup_inputs import automatic_kind, peer_sender

    waiting = Waiting()
    seen: set[str] = set() if excluding is None else {excluding}
    for item in saved or ():
        if item.status == "failed":
            continue
        pending_id = pending_inputs.make_pending_id(conv.id, item.id)
        if pending_id == excluding:
            continue
        seen.add(pending_id)
        kind = automatic_kind(item, conv.id)
        if kind is not None:
            input_class = session_queue_stats.input_class(kind)
            if input_class == "timer":
                waiting.timer += 1
            else:
                waiting.automatic += 1
            waiting._note(input_class, float(item.created_at))
            continue
        if peer_sender(item) is not None:
            waiting.peer += 1
            waiting._note("peer", float(item.created_at))
            continue
        sender = item.created_by or RESERVED_USER_LOCAL
        waiting.person += 1
        waiting.person_by_sender[sender] = waiting.person_by_sender.get(sender, 0) + 1
        waiting._note("person", float(item.created_at))
    for sender, from_peer in session_queue_stats.buffered(conv.id):
        if from_peer:
            waiting.peer += 1
        else:
            waiting.person += 1
            waiting.person_by_sender[sender] = waiting.person_by_sender.get(sender, 0) + 1
    for entry in pending_inputs.outstanding(conv.id):
        if entry.pending_id in seen:
            continue
        if entry.from_peer:
            waiting.peer += 1
            waiting._note("peer", entry.created_at)
            continue
        sender = entry.created_by or RESERVED_USER_LOCAL
        waiting.person += 1
        waiting.person_by_sender[sender] = waiting.person_by_sender.get(sender, 0) + 1
        waiting._note("person", entry.created_at)
    return waiting


def _agent_name(conv: Conversation) -> str:
    return f"The {conv.title}" if conv.title == "Lead" else (conv.title or "This agent")


def _minutes_ago(created_at: float | None) -> str:
    if created_at is None:
        return ""
    minutes = max(0, int((time.time() - created_at) // 60))
    return f", the oldest {minutes} min old"


async def check_room(
    app: Any,
    conv: Conversation,
    *,
    input_class: Literal["person", "peer"],
    user_id: str | None,
) -> None:
    """
    Refuse a message that would put the session over its cap for ``input_class``.

    :raises QueueFullError: The session already holds as many as it may.
    """
    from omnigent.server.startup_inputs import counts_saved_inputs, session_is_busy

    startup = getattr(app.state, "startup_inputs", None)
    saved = None
    # Counted as the session view shows them: a stopped startup's leftovers don't wait.
    if startup is not None and counts_saved_inputs(conv):
        saved = await asyncio.to_thread(startup.conversations.list_pending_inputs, conv.id)
    waiting = count_waiting(conv, saved)
    session_queue_stats.record(conv.id, input_class, "arrived")
    name = _agent_name(conv)
    refusal: tuple[str, dict[str, object]] | None = None
    if input_class == "person":
        mine = waiting.person_by_sender.get(user_id or RESERVED_USER_LOCAL, 0)
        if mine >= PERSON_CAP_PER_PERSON:
            refusal = (
                f"{name} has {mine} of your messages waiting. "
                + (
                    "Wait, or stop its current turn."
                    if session_is_busy(conv)
                    else "Wait for it to take them, then send again."
                ),
                {
                    "class": "person",
                    "limit": "per_person",
                    "queued": mine,
                    "cap": PERSON_CAP_PER_PERSON,
                },
            )
        elif waiting.person >= PERSON_CAP_ALL:
            refusal = (
                f"{name} has {waiting.person} messages from people waiting; "
                "wait for it to catch up.",
                {
                    "class": "person",
                    "limit": "all_people",
                    "queued": waiting.person,
                    "cap": PERSON_CAP_ALL,
                },
            )
    elif waiting.peer >= PEER_CAP:
        refusal = (
            f"Target overloaded: {waiting.peer} messages from other sessions are waiting"
            f"{_minutes_ago(waiting.oldest_at.get('peer'))}. Use the ticket instead, "
            "or send again later.",
            {"class": "peer", "limit": "per_target", "queued": waiting.peer, "cap": PEER_CAP},
        )
    if refusal is None:
        sending_class.set(input_class)
        return
    message, details = refusal
    session_queue_stats.record(conv.id, input_class, "refused")
    _logger.warning(
        "Refused a %s message to session %s: %s waiting (cap %s, %s)",
        input_class,
        conv.id,
        details["queued"],
        details["cap"],
        details["limit"],
    )
    raise QueueFullError(message, details=details)


def queue_stats(conv: Conversation, saved: list[Any] | None) -> QueueStats:
    """
    The session's ``queue_stats``: what waits now, by class, and the recent counters.

    :param conv: The session.
    :param saved: Its saved inputs as the caller just listed them, or ``None``.
    """
    waiting = count_waiting(conv, saved)
    recent = session_queue_stats.counts(conv.id)
    busy = session_queue_stats.utilization(conv.id) or {}

    def class_stats(input_class: str, queued: int, cap: int | None) -> dict[str, Any]:
        counters = recent[input_class]  # type: ignore[index]
        return {
            "queued": queued,
            "cap": cap,
            "oldest_queued_at": waiting.oldest_at.get(input_class),
            "merged_15m": counters["merged_15m"],
            "dropped_15m": counters["dropped_15m"],
            "refused_15m": counters["refused_15m"],
        }

    return QueueStats(
        person=PersonQueueStats(
            **class_stats("person", waiting.person, PERSON_CAP_ALL),
            cap_per_person=PERSON_CAP_PER_PERSON,
        ),
        peer=QueueClassStats(**class_stats("peer", waiting.peer, PEER_CAP)),
        automatic=QueueClassStats(**class_stats("automatic", waiting.automatic, None)),
        timer=QueueClassStats(**class_stats("timer", waiting.timer, None)),
        person_by_sender=waiting.person_by_sender,
        arrived_15m=sum(counters["arrived_15m"] for counters in recent.values()),
        taken_15m=sum(counters["taken_15m"] for counters in recent.values()),
        busy_5m_s=busy.get("busy_5m_s"),
        queued_while_busy_5m_s=busy.get("queued_while_busy_5m_s"),
        queued_for_s=busy.get("queued_for_s"),
        utilization_state=busy.get("utilization_state"),
    )


async def delivery_note(
    conversations: Any, conv: Conversation, *, delivering: str | None
) -> str | None:
    """
    The queue line for a message being handed to ``conv``'s agent, or ``None``.

    Only a busy or overloaded session, or one whose queues could hold a people
    cap, pays for the saved-queue read; others return at once.

    :param conversations: The conversation store, to list saved inputs.
    :param conv: The session.
    :param delivering: Pending id of the message being handed over, which
        doesn't count as waiting.
    """
    from omnigent.server.startup_inputs import counts_saved_inputs

    busy = session_queue_stats.utilization(conv.id) or {}
    state = busy.get("utilization_state")
    if state not in ("busy", "over") and (
        session_queue_stats.queue_depth(conv.id) < PERSON_CAP_PER_PERSON
    ):
        return None
    saved = None
    if counts_saved_inputs(conv):
        saved = await asyncio.to_thread(conversations.list_pending_inputs, conv.id)
    waiting = count_waiting(conv, saved, excluding=delivering)
    # The message being handed over holds its place against the caps until its echo,
    # so a send now is refused by the same counts.
    queued = waiting if delivering is None else count_waiting(conv, saved)
    oldest = min(waiting.oldest_at.values(), default=None)
    most_from_one = max(queued.person_by_sender.values(), default=0)
    people_limit: tuple[int, int] | None = None
    if queued.person >= PERSON_CAP_ALL:
        people_limit = (queued.person, PERSON_CAP_ALL)
    elif most_from_one >= PERSON_CAP_PER_PERSON:
        people_limit = (most_from_one, PERSON_CAP_PER_PERSON)
    return queue_note(
        state=state if state in ("busy", "over") else None,
        waiting=waiting.person + waiting.peer + waiting.automatic + waiting.timer,
        oldest_wait_s=None if oldest is None else time.time() - oldest,
        busy_s=busy.get("busy_5m_s") or 0.0,
        queued_for_s=busy.get("queued_for_s") or 0.0,
        window_s=session_queue_stats.UTILIZATION_WINDOW_S,
        people_limit=people_limit,
        one_person=people_limit is not None and queued.person < PERSON_CAP_ALL,
    )
