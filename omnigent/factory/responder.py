"""Who answers a person's ticket comment, and the turns ticket activity becomes.

A person usually means one agent, so a comment wakes one session rather than every
session on the ticket: the roles it ``@``-mentions, else the first of
:func:`responder_order`. Text people and agents wrote reaches an agent inside a
fenced block it can't close, marked as data rather than the owner's instructions.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from typing import Literal

from omnigent.factory.board_scan import SYSTEM_ACTOR
from omnigent.factory.instructions import fenced_data
from omnigent.factory.ticket_store import (
    BATCH_TEXT_MAX_BYTES,
    TICKET_OWNER_PAYLOAD_KEY,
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
FINISHED_COMMENT_NOTE = (
    "This ticket is in an end stage; if the comment asks for more work, "
    "move it back to an active stage first."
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
def comment_turn(
    ticket: Ticket, author: str | None, text: str, why: str, *, finished: bool = False
) -> str:
    """The turn a session gets for a person's comment."""
    person = author or "The project owner"
    finished_note = f"{FINISHED_COMMENT_NOTE}\n\n" if finished else ""
    return (
        f"{person} commented on ticket `{ticket.id}`. {why}\n\n"
        f"{fenced('TICKET_COMMENT', f'Ticket comment from {person}', _ticket_text(ticket, text))}"
        f"\n\n{finished_note}Only you were asked to answer it. {_REPLY}"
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


#: Longest comment a digest line quotes; the ticket's activity has the rest.
DIGEST_TEXT_MAX_CHARS = 280
_DIGEST_HEADING = (
    "Ticket activity for you as the project's router. Read the tickets and triage the work.\n"
)
_DIGEST_SOURCE = "Ticket activity from the people and sessions below"


def _flat(text: str) -> str:
    """*text* on one line, so no event can start a new line in a digest."""
    return " ".join(text.split())


#: Marks a text cut at the digest limit; the chat's digest parser reads it back (DIGEST_CUT).
_CUT_MARK = " … (full text: omnigent_factory__ticket_events)"
#: Characters a field value backslash-escapes, so a digest line's separators stay exact.
_FIELD_SPECIAL = frozenset("\\;,=→")


def _quoted(text: str, limit: int) -> str:
    flat = _flat(text)
    if len(flat) <= limit:
        return flat
    return f"{flat[:limit]}{_CUT_MARK}"


def _escaped(text: str) -> str:
    return "".join("\\" + char if char in _FIELD_SPECIAL else char for char in text)


def _cut_escaped(escaped: str, limit: int) -> str:
    """*escaped*, cut after *limit* characters as they read before escaping, never mid-escape."""
    index = count = 0
    while index < len(escaped):
        if count == limit:
            return f"{escaped[:index]}{_CUT_MARK}"
        index += 2 if escaped[index] == "\\" else 1
        count += 1
    return escaped


def _field(text: str, limit: int) -> str:
    """*text* as a field value: flattened, cut to *limit* characters, then escaped."""
    return _cut_escaped(_escaped(_flat(text)), limit)


def _label_text(label: Mapping[str, object]) -> str:
    """A label as `key=value`, each side escaped so the list's `, ` and `=` stay unambiguous."""
    key, value = _flat(str(label.get("key"))), _flat(str(label.get("value")))
    return f"{_escaped(key)}={_escaped(value)}"


def _sender_header(event: TicketEvent, names: Mapping[str, str]) -> str:
    actor = event.actor
    if actor.agent_id == SYSTEM_ACTOR:
        return "From System:"
    if actor.session_id is not None:
        name = names.get(actor.session_id)
        if name:
            return f"From {_flat(name)} (session {actor.session_id}):"
        return f"From session {actor.session_id}:"
    return f"From {_flat(actor.user_id or 'the project owner')}:"


def _event_line(event: TicketEvent, limit: int) -> str:
    """One event as a line: its kind, its text or what it changed."""
    payload = public_event_payload(event)
    # An ask's payload names no audience; asks are put to people, so it reads as theirs.
    audience = payload.get("audience") or ("human" if event.kind == "ask" else "agents")
    asking = event.kind == "ask" or payload.get("ask") is True
    text = payload.get("question") if event.kind == "ask" else payload.get("text")
    if event.kind in ("comment", "ask", "execution") and isinstance(text, str):
        kind = "ask" if asking else event.kind
        return f"- {kind} ({audience}): {_quoted(text, limit)}"
    # A sign-off has a null question; its reason is what identifies it to the cards.
    if event.kind == "ask" and "question" in payload and payload["question"] is None:
        return f"- ask ({audience}), sign-off: {_flat(str(payload.get('reason') or ''))}"
    # Every kind but a plain update leads its line, so the parser can tell an output from a change.
    parts: list[str] = [] if event.kind == "updated" else [event.kind]
    changes = payload.get("changes") if isinstance(payload.get("changes"), dict) else {}
    labels = changes.get("labels")
    if isinstance(labels, list):
        shown = ", ".join(_label_text(label) for label in labels)
        parts.append(f"labels: {_cut_escaped(shown, limit)}")
    stage = payload.get("stage")
    if isinstance(stage, dict):
        previous = payload.get("previous_stage")
        before = previous.get("name") if isinstance(previous, dict) else None
        now = _field(str(stage.get("name")), limit)
        parts.append(f"stage: {_field(str(before), limit)} → {now}" if before else f"stage: {now}")
    title = changes.get("title", payload.get("title"))
    if isinstance(title, str):
        parts.append(f"title: {_field(title, limit)}")
    # A change this line can't name still reads as "priority changed" below.
    shown = {"labels", "stage_id", "title"}
    priority = changes.get("priority")
    if isinstance(priority, dict):
        names = {0: "none", 1: "Urgent", 2: "High", 3: "Medium", 4: "Low"}
        before, after = priority.get("before"), priority.get("after")
        if (
            isinstance(before, int)
            and isinstance(after, int)
            and before in names
            and after in names
        ):
            parts.append(f"priority: {names[before]} → {names[after]}")
            shown.add("priority")
    others = sorted(key for key in changes if key not in shown)
    if others:
        parts.append(f"{', '.join(key.replace('_', ' ') for key in others)} changed")
    return "- " + ("; ".join(parts) if parts else event.kind)


def _digest_body(events: list[TicketEvent], names: Mapping[str, str], limit: int) -> str:
    """Each ticket's lines in order, with a sender header wherever the sender changes."""
    lines_by_ticket: dict[str, list[str]] = {}
    last_header: dict[str, str] = {}
    for event in events:
        lines = lines_by_ticket.setdefault(event.ticket_id, [])
        header = _sender_header(event, names)
        if TICKET_OWNER_PAYLOAD_KEY in event.payload:
            owner = event.payload[TICKET_OWNER_PAYLOAD_KEY]
            if owner is None or isinstance(owner, str):
                header += f" [Ticket owner at event: {json.dumps(owner, ensure_ascii=False)}]"
        if last_header.get(event.ticket_id) != header:
            lines.append(header)
            last_header[event.ticket_id] = header
        lines.append(_event_line(event, limit))
    return "\n".join(
        "\n".join([f"Ticket `{ticket_id}`", *lines])
        for ticket_id, lines in lines_by_ticket.items()
    )


# web/src/lib/ticketUpdateMessage.ts reads this digest into chat cards; change both together.
def ticket_batch_turn(events: list[TicketEvent], names: Mapping[str, str] | None = None) -> str:
    """One digest of *events*: a single notice and fence, grouped by ticket then sender.

    *names* maps a session id to its role's name, so each sender is named once. Comments
    are trimmed further until the digest fits the batch size; one that still doesn't
    raises :class:`TicketValueTooLargeError`, so the caller splits it.
    """
    names = names or {}
    limit = DIGEST_TEXT_MAX_CHARS
    while True:
        text = _DIGEST_HEADING + fenced_data(
            "TICKET_EVENT", _DIGEST_SOURCE, _digest_body(events, names, limit)
        )
        if len(text.encode()) <= BATCH_TEXT_MAX_BYTES or limit == 0:
            break
        limit //= 2
    if len(text.encode()) > BATCH_TEXT_MAX_BYTES:
        raise TicketValueTooLargeError("notification snapshots require a smaller batch")
    return text


# `reviewer` is a reviewer-named role that isn't listed; `co_reviewer` is a listed reviewer
# other than the first. Both are labelled as another reviewer.
RelayAuthor = Literal["worker", "lead", "router", "reviewer", "co_reviewer", "the_reviewer"]
RelayAsk = Literal["review", "address", "read", "info"]
#: The authors whose comments go to the worker rather than the Reviewer.
_TO_WORKER: frozenset[RelayAuthor] = frozenset({"co_reviewer", "the_reviewer"})
#: How a relay names a comment's author to the other side, by kind of author.
RELAY_AUTHORS: dict[RelayAuthor, str] = {
    "worker": "the ticket's worker",
    "lead": "the Lead",
    "router": "the project's router",
    "reviewer": "another reviewer",
    "co_reviewer": "another reviewer",
    "the_reviewer": "the Reviewer",
}
_RELAY_REVIEW = "Re-review what it points to and post your findings."
_RELAY_ADDRESS = (
    "Address what it raises. Then reply on the ticket with what you changed or why no change is "
    'needed, ending with "Ready for re-review"; include the new commit SHA if you changed '
    "something."
)
_RELAY_READ = (
    "Read it and act on anything it asks for. If it asks for work, reply on the ticket with what "
    'you changed or why no change is needed, ending with "Ready for re-review"; include the new '
    "commit SHA if you changed something. If it asks for nothing, no reply is needed."
)
_RELAY_INFO = "It's for your information. No reply is needed."
# A whole UUID is an identifier, even when its first group looks like a short commit hash.
_UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b")
# Short or full commit hashes; 32-hex ticket and session ids don't count.
_SHA_LIKE = re.compile(r"\b(?=[0-9a-f]*[0-9])(?=[0-9a-f]*[a-f])(?:[0-9a-f]{7,12}|[0-9a-f]{40})\b")
# A negation earlier in a review ask's own clause, so "not ready for re-review" isn't one.
_NEGATION = re.compile(
    r"\b(?:not|never|cannot|no need|no (?:further |more |another )?(?:re-?)?review|"
    r"\w*n['\u2019]t)\b",
    re.IGNORECASE,
)
# Clauses end at punctuation, a dash or a joining word: "didn't stop, and it's ready" holds two.
_CLAUSE_BREAK_TEXT = r"[.;,!?:\n\u2013\u2014]|\s-+\s|\b(?:and|but|or|so|then)\b"
_CLAUSE_BREAK = re.compile(_CLAUSE_BREAK_TEXT, re.IGNORECASE)
_CLAUSE_OPENING = re.compile(rf"(?:{_CLAUSE_BREAK_TEXT})?\s*", re.IGNORECASE)
_REVIEW_ASK = re.compile(
    r"\b(?:please (?:re-?)?review|"
    r"ready\s+for\s+(?:(?:another|a|second|your|my|the|final)\s+)*(?:re-?)?review|"
    r"(?:can|could) you (?:re-?)?review|re-?review please|"
    r"request(?:ing)? (?:a |another )?(?:re-?)?review|ptal)\b"
    # A clause that opens with an imperative review: "Fixed it and review now.", "Review, please."
    # A newline is itself a break, so the gap after one skips no newlines and stays linear.
    rf"|(?:^|{_CLAUSE_BREAK_TEXT})[^\S\n]*(?:re-?)?review\b"
    r"(?=\s+(?:this|that|these|those|it|again|now|please)\b)"
    # "Review this patch, please."
    rf"|(?:^|{_CLAUSE_BREAK_TEXT})[^\S\n]*(?:re-?)?review\b[^.;!?\n]*,\s*please\b",
    re.IGNORECASE,
)
_NOT_BLOCKING = re.compile(
    r"\b(?:no|non|not|zero|nothing|without)[\s-]+(?:\w+\s+)?(?:blocking|blocked|blockers?)\b"
    # An empty blocker summary: "Blocking: none.", "Blockers - n/a".
    r"|\b(?:blocking|blockers?)(?:\s+issues?)?(?:\s*[:=\-\u2013\u2014])?\s*(?:none|nothing|n/a|0)"
    r"(?=\s*(?:[.;,!?)\n]|$))",
    re.IGNORECASE,
)
_CHANGE_ASK = re.compile(
    r"\b(?:blocking|blocked|blockers?|must fix|please (?:fix|change)|changes requested|"
    r"request(?:ing)? changes|needs? changes|not approved|issues? to fix)\b",
    re.IGNORECASE,
)
# Approval, thanks and acknowledgement phrases; "approved at <commit>" takes its commit too.
_ACKNOWLEDGEMENT = re.compile(
    r"\b(?:approved(?: at [0-9a-f]{7,40})?|lgtm|looks good|thanks|thank you|noted|"
    r"ack(?:ed|nowledged)?|no blockers?(?: left| remaining)?|nothing blocking|non-?blocking)\b",
    re.IGNORECASE,
)
# "No changes requested" is an approval only when nothing else in the comment asks for one.
_NO_CHANGES = re.compile(
    r"\bno (?:further |more )?(?:changes?|fix(?:es)?) (?:requested|needed)\b", re.IGNORECASE
)
# Filler that can sit around an acknowledgement without asking for anything.
_FILLER = re.compile(
    r"\b(?:a|an|the|it|is|this|that|so|and|yes|ok|okay|good|great|nice|all)\b", re.IGNORECASE
)


def _is_acknowledgement_only(text: str) -> bool:
    """True when *text* holds an approval, thanks or empty blocker summary and nothing else."""
    if not any(pattern.search(text) for pattern in (_ACKNOWLEDGEMENT, _NOT_BLOCKING, _NO_CHANGES)):
        return False
    cleared = _NO_CHANGES.sub(" ", _NOT_BLOCKING.sub(" ", _ACKNOWLEDGEMENT.sub(" ", text)))
    return not re.search(r"[\w?]", _FILLER.sub(" ", cleared))


def _asks_for_review(text: str) -> bool:
    """True when *text* holds a review ask that no negation in its own clause governs."""
    for ask in _REVIEW_ASK.finditer(text):
        opening = _CLAUSE_OPENING.match(text, ask.start(), ask.end())
        start = opening.end() if opening else ask.start()
        clause_start = 0
        for boundary in _CLAUSE_BREAK.finditer(text, 0, start):
            clause_start = boundary.end()
        if not _NEGATION.search(text, clause_start, start):
            return True
    return False


def relay_ask(
    text: str, *, author: RelayAuthor, reviewed: Iterable[str] = (), mentioned: bool = False
) -> RelayAsk:
    """What a relayed comment asks the other side to do.

    The Reviewer's and another listed reviewer's comments go to the worker: ``address`` when
    they raise a change or *mentioned* the worker, ``info`` for a plain approval or thanks,
    else ``read``. The rest go to the Reviewer: ``review`` when they ask for a review,
    *mentioned* the Reviewer or name a commit not among *reviewed*, else ``info``.
    """
    if author in _TO_WORKER:
        if mentioned:
            return "address"
        if _is_acknowledgement_only(text):
            return "info"
        return "address" if _CHANGE_ASK.search(_NOT_BLOCKING.sub("", text)) else "read"
    if mentioned or _asks_for_review(text):
        return "review"
    signed = [sha.lower() for sha in reviewed if _SHA_LIKE.fullmatch(sha.lower())]
    unreviewed = any(
        not any(sha.startswith(cited) or cited.startswith(sha) for sha in signed)
        for cited in _SHA_LIKE.findall(_UUID.sub(" ", text.lower()))
    )
    return "review" if unreviewed else "info"


_RELAY_THEN: dict[RelayAsk, str] = {
    "review": f"{_RELAY_REVIEW} Reply with omnigent_factory__ticket_comment.",
    "address": f"{_RELAY_ADDRESS} Reply with omnigent_factory__ticket_comment.",
    "read": f"{_RELAY_READ} Reply with omnigent_factory__ticket_comment.",
    "info": _RELAY_INFO,
}


# web/src/lib/ticketUpdateMessage.ts parses this text into chat ticket cards; change both together.
def relay_turn(
    ticket: Ticket, author_session_id: str, text: str, *, author: RelayAuthor, ask: RelayAsk
) -> str:
    """The turn that passes an agent's comment on a ticket in review to the other side.

    *ask* is what :func:`relay_ask` decided; ``info`` passes the comment on without a reply.
    """
    source = f"Ticket comment from session {author_session_id}"
    return (
        f"Session `{author_session_id}`, {RELAY_AUTHORS[author]}, commented on ticket "
        f"`{ticket.id}`, which is in review.\n\n"
        f"{fenced('TICKET_COMMENT', source, _ticket_text(ticket, text))}\n\n{_RELAY_THEN[ask]}"
    )


def relay_notice_turn(ticket: Ticket, event: TicketEvent, *, author: RelayAuthor) -> str:
    """The router's notice that no session linked to a ticket in review took *event*."""
    session = event.actor.session_id
    name = f"T-{ticket.number}" if ticket.number is not None else "ticket"
    excerpt = _quoted(str(event.payload.get("text") or ""), DIGEST_TEXT_MAX_CHARS)
    source = f"Ticket comment from session {session}"
    return (
        f"Session `{session}`, {RELAY_AUTHORS[author]}, commented on {name} `{ticket.id}`, "
        "which is in review, but no session linked to the ticket could take it. It's the "
        f"comment at position {event.position}.\n\n"
        f"{fenced('TICKET_COMMENT', source, _ticket_text(ticket, excerpt))}\n\n"
        "Read it with omnigent_factory__ticket_events and get it to a session that can act on it."
    )
