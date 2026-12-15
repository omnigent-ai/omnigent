"""Who answers a person's ticket comment, and the turns ticket activity becomes.

A person usually means one agent, so a comment wakes one session rather than every
session on the ticket: the roles it ``@``-mentions, else the first of
:func:`responder_order`. Text people and agents wrote reaches an agent inside a
fenced block it can't close, marked as data rather than the owner's instructions.
"""

from __future__ import annotations

import json
from collections.abc import Iterable

from omnigent.factory.board_scan import SYSTEM_ACTOR
from omnigent.factory.instructions import fenced_data
from omnigent.factory.ticket_store import (
    BATCH_TEXT_MAX_BYTES,
    Ticket,
    TicketEvent,
    TicketValueTooLargeError,
    public_event_payload,
)

#: Why a session gets a person's comment.
MENTIONED = "They @mentioned you."
ASKER = "It follows up on the question you asked on this ticket."
LATEST = "It follows your latest comment on this ticket."
ASSIGNEE = "You're the ticket's assignee."
WORKER = "You're working on this ticket."
ROUTER = "No agent on the ticket could take it, so it comes to you as the project's router."
MENTIONED_AWAY = (
    "The roles they @mentioned aren't running, so it comes to you as the project's router."
)
#: Longest text a turn quotes; the ticket holds all of it.
QUOTE_MAX_CHARS = 3_000
_REPLY = (
    "Read the ticket with omnigent_factory__ticket_get, then reply on it with "
    "omnigent_factory__ticket_comment in plain words for them, and act on it if it asks "
    "for work you can do."
)


def fenced(label: str, source: str, text: str) -> str:
    """*text*, which *source* wrote, as data inside a ``<<<label`` block.

    Runs of ``<`` or ``>`` are spaced out so the text can't close the block or open
    another, and tags that frame the project's instructions are defused.
    """
    return fenced_data(label, source, text, max_chars=QUOTE_MAX_CHARS)


def responder_order(
    *,
    asker: str | None,
    latest: str | None,
    assignee: str | None,
    workers: Iterable[str],
    router: str | None,
) -> list[tuple[str, str]]:
    """The sessions to offer a person's comment, best first, each with why.

    :param asker: The session whose open ask the comment answers.
    :param latest: The session that wrote the ticket's latest agent comment.
    :param assignee: The session of the role the ticket is assigned to.
    :param workers: The ticket's other linked sessions, the active worker first.
    :param router: The project's router session, the last resort.
    """
    order = [(asker, ASKER), (latest, LATEST), (assignee, ASSIGNEE)]
    order += [(worker, WORKER) for worker in workers]
    order.append((router, ROUTER))
    chosen: dict[str, str] = {}
    for session_id, why in order:
        if session_id is not None:
            chosen.setdefault(session_id, why)
    return list(chosen.items())


def _ticket_text(ticket: Ticket, text: str) -> str:
    return f"Ticket title: {ticket.title}\n\n{text}"


# web/src/lib/ticketUpdateMessage.ts parses this text into chat ticket cards; change both together.
def comment_turn(ticket: Ticket, author: str | None, text: str, why: str) -> str:
    """The turn a session gets for a person's comment."""
    person = author or "The project owner"
    return (
        f"{person} commented on ticket `{ticket.id}`. {why}\n\n"
        f"{fenced('TICKET_COMMENT', f'Ticket comment from {person}', _ticket_text(ticket, text))}"
        f"\n\nOnly you were asked to answer it. {_REPLY}"
    )


# web/src/lib/ticketUpdateMessage.ts parses this text into chat ticket cards; change both together.
def review_turn(ticket: Ticket, stage_name: str) -> str:
    """The turn the Reviewer gets when a ticket moves into the review stage."""
    description = _ticket_text(ticket, ticket.description or "(no description)")
    return (
        f"Ticket `{ticket.id}` entered the review stage, so it's yours to review.\n\n"
        f"{fenced('STAGE', 'The stage name as people wrote it', stage_name)}\n\n"
        f"{fenced('TICKET', 'The ticket as people wrote it', description)}\n\n"
        "Read it and its activity with omnigent_factory__ticket_get and "
        "omnigent_factory__ticket_events, review the work it hands over, and post your "
        "findings as one comment with omnigent_factory__ticket_comment."
    )


# Reserve this many bytes for each long snapshot, including its truncation marker.
BATCH_SNAPSHOT_MIN_BYTES = 128
_TRUNCATED_SNAPSHOT = "… [truncated]"


# web/src/lib/ticketUpdateMessage.ts parses this text into chat ticket cards; change both together.
def ticket_batch_turn(events: list[TicketEvent]) -> str:
    """Quote snapshots within 8 KiB, or require a split to keep useful content."""
    heading = (
        "Ticket activity for you as the project's router. Read the tickets and triage the work.\n"
    )
    members: list[tuple[str, str, str]] = []
    closing = "\nTICKET_EVENT>>>"
    for event in events:
        if event.actor.agent_id == SYSTEM_ACTOR:
            who = "System"
        elif event.actor.session_id is not None:
            who = f"session {event.actor.session_id}"
        else:
            who = event.actor.user_id or "the project owner"
        source = f"Ticket activity from {who}"
        opening = fenced_data("TICKET_EVENT", source, "").removesuffix(closing)
        snapshot = json.dumps(public_event_payload(event), ensure_ascii=False, sort_keys=True)
        # Budget the defused text, since escaping delimiter runs can expand it.
        snapshot = (
            fenced_data("TICKET_EVENT", source, snapshot)
            .removeprefix(opening)
            .removesuffix(closing)
        )
        prefix = f"\nTicket `{event.ticket_id}`: {event.kind}.\n" + opening
        members.append((prefix, snapshot, closing))
    available = (
        BATCH_TEXT_MAX_BYTES
        - len(heading.encode())
        - sum(len(prefix.encode()) + len(suffix.encode()) for prefix, _, suffix in members)
    )
    minimums = [
        min(len(snapshot.encode()), BATCH_SNAPSHOT_MIN_BYTES) for _, snapshot, _ in members
    ]
    if available < sum(minimums):
        raise TicketValueTooLargeError("notification snapshots require a smaller batch")
    extra = (available - sum(minimums)) // max(1, len(members))
    parts = [heading]
    for (prefix, snapshot, suffix), minimum in zip(members, minimums, strict=True):
        budget = minimum + extra
        if len(snapshot.encode()) > budget:
            snapshot = (
                snapshot.encode()[: budget - len(_TRUNCATED_SNAPSHOT.encode())].decode(
                    errors="ignore"
                )
                + _TRUNCATED_SNAPSHOT
            )
        parts.append(prefix + snapshot + suffix)
    return "".join(parts)


# web/src/lib/ticketUpdateMessage.ts parses this text into chat ticket cards; change both together.
def relay_turn(ticket: Ticket, author_session_id: str, text: str, *, to_reviewer: bool) -> str:
    """The turn that passes an agent's comment on a ticket in review to the other side."""
    role = "the ticket's worker" if to_reviewer else "the Reviewer"
    then = (
        "Re-review what it points to and post your findings."
        if to_reviewer
        else "Address what it raises, then say on the ticket what changed."
    )
    source = f"Ticket comment from session {author_session_id}"
    return (
        f"Session `{author_session_id}`, {role}, commented on ticket `{ticket.id}`, which is "
        f"in review.\n\n{fenced('TICKET_COMMENT', source, _ticket_text(ticket, text))}\n\n"
        f"{then} Reply with omnigent_factory__ticket_comment."
    )
