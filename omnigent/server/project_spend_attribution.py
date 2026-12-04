"""Split a project's spend by role and by ticket, for telemetry.

Spend is recorded per root session and UTC day (see ``ProjectSpend.root_days``).

**By role:** each root session's member (``member_key_for_session``) decides its role:
an identity is that role, the Lead is the Lead, and every person's own chats are pooled
as "People's own chats". A helper session with no role of its own counts for whoever
created it, walking ``created_by_session_id`` up to the first session that has one; only
helpers whose chain ends without one stay "Other agents". A side chat counts for the
session it was opened from (``omnigent.side_chat.source_id``), so a role's scheduled runs
and the side chats people open beside the Lead count for that role or the Lead. A Slack
thread's responder session (the server-owned ``omnigent.slack_responder`` label), with
its sub-agents, side chats and helpers, counts for the Lead. The rows sum to the
window's spend.

Each role's spend is split into its own sessions' turns (for the Lead, coordination,
across every Lead session since rollovers), helper sessions they started (sub-agents
count for their root), side chats, and Slack threads it answered; the parts sum to the
role's total to the cent.

**By ticket:** each turn's cost recorded in the usage log (``cost.recorded``) goes, as of
that moment, to:

1. Tickets the session (or a sub-agent under it) had acted on that day so far, created,
   commented, moved or edited, weighted by how many events it made on each, leaving out
   any that had been in a completed stage for over ``FINISHED_GRACE_S`` by then (so
   wrap-up turns still count, but later work doesn't keep crediting a finished ticket).
2. Else tickets linked to the session by then and not finished at that moment, split evenly.
3. Else it's unattributed.

A ticket is finished while it's in a completed stage; a reopened ticket counts again
from its reopening.

Later activity only affects later turns, so a ticket's total never drops. Any spend a
session-day has beyond its logged turns (before turns were logged, or with the usage log
off) is split by the same rules applied to the whole day.

Ticket rows plus ``unattributed_usd`` sum to the window's spend. Everything is computed from
indexed reads already made for telemetry (spend rows, ticket events, links); nothing is
stored.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, NamedTuple

from omnigent.server.project_kpis import DAY, StageHistories
from omnigent.server.project_status import LEAD_MEMBER_KEY, WORKERS_MEMBER_KEY, MemberKey
from omnigent.server.project_status_spend import micros_to_cents

#: Ticket rows returned in ``spend_by_ticket``; the rest are summed in ``other_tickets_usd``.
TOP_TICKETS = 10
#: How long a finished ticket keeps getting the turns of sessions that worked on it.
FINISHED_GRACE_S = 30 * 60
PEOPLE_ROLE = "people"
SpendRow = tuple[str, str, int, MemberKey]
#: Where a role's spend came from: its own sessions, the helpers they started, side chats.
OWN_PART, HELPERS_PART, SIDE_CHATS_PART, SLACK_PART = "own", "helpers", "side_chats", "slack"
SPEND_PARTS = (OWN_PART, HELPERS_PART, SIDE_CHATS_PART, SLACK_PART)
_PART_NAMES = {
    OWN_PART: "Own sessions",
    HELPERS_PART: "Helper sessions",
    SIDE_CHATS_PART: "Side chats",
    SLACK_PART: "Slack",
}
_MICROS_PER_CENT = 10_000


def _usd(micros: int) -> float:
    return micros_to_cents(micros) / 100


def _day_of(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, tz=UTC).date().isoformat()


def _day_bounds(day_utc: str) -> tuple[int, int]:
    start = int(datetime.fromisoformat(day_utc).replace(tzinfo=UTC).timestamp())
    return start, start + DAY


def role_key(member: MemberKey) -> str:
    """The role a member's spend counts for: an identity ID, ``people``, or the pool."""
    if member.startswith("user:"):
        return PEOPLE_ROLE
    return member


def spend_by_role(
    rows: Iterable[SpendRow],
    role_names: Mapping[str, str],
    part_of: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Spend per role, largest first, each split into its parts.

    :param role_names: Identity member keys to names.
    :param part_of: Root session IDs to their :data:`SPEND_PARTS` entry, from
        :func:`credit_roles`; a root not in it counts as the role's own.
    """
    micros: dict[str, int] = defaultdict(int)
    parts: dict[str, dict[str, int]] = defaultdict(lambda: dict.fromkeys(SPEND_PARTS, 0))
    for root, _day, amount, member in rows:
        key = role_key(member)
        micros[key] += amount
        parts[key][(part_of or {}).get(root, OWN_PART)] += amount
    labels = {
        LEAD_MEMBER_KEY: "Lead",
        WORKERS_MEMBER_KEY: "Other agents",
        PEOPLE_ROLE: "People's own chats",
    }
    result = [
        {
            "key": key,
            "name": labels.get(key) or role_names.get(key) or "Removed role",
            "identity_id": key.removeprefix("identity:") if key.startswith("identity:") else None,
            "spend_usd": _usd(amount),
            "parts": [
                {
                    "key": part,
                    "name": "Coordination"
                    if part == OWN_PART and key == LEAD_MEMBER_KEY
                    else _PART_NAMES[part],
                    "spend_usd": cents / 100,
                }
                for part, cents in _split_cents(amount, parts[key]).items()
            ],
        }
        for key, amount in micros.items()
    ]
    return sorted(result, key=lambda row: (-row["spend_usd"], row["name"]))


def _split_cents(total_micros: int, parts: Mapping[str, int]) -> dict[str, int]:
    """Round *parts* to cents so they sum to the rounded total, largest remainders first."""
    cents = {part: micros // _MICROS_PER_CENT for part, micros in parts.items()}
    short = micros_to_cents(total_micros) - sum(cents.values())
    by_remainder = sorted(parts, key=lambda part: -(parts[part] % _MICROS_PER_CENT))
    for part in by_remainder[:short]:
        cents[part] += 1
    return cents


#: Longest creator chain followed; deeper (or cyclic) chains stay "Other agents".
MAX_CREATOR_DEPTH = 10


class SessionParents(NamedTuple):
    """What a session's spend can count for: who created it, where it was opened, and
    whether it answers a Slack thread (from the server-owned responder label)."""

    creator: str | None = None
    side_chat_source: str | None = None
    slack_responder: bool = False


def _slack_role(member: MemberKey | None, slack_member: MemberKey) -> MemberKey:
    """A Slack responder counts for its own role when it has one, else *slack_member*."""
    return member if member is not None and member.startswith("identity:") else slack_member


def credit_roles(
    rows: list[SpendRow],
    parents_of: Callable[[list[str]], dict[str, SessionParents]],
    member_of: Callable[[list[str]], dict[str, MemberKey]],
    slack_member: MemberKey = LEAD_MEMBER_KEY,
) -> tuple[list[SpendRow], dict[str, str]]:
    """Re-credit helpers, side chats and Slack responders to their role, and say which
    part each root is.

    A side chat counts for the session it was opened from; an "Other agents" helper for
    its creator. Either way the walk goes on through further side chats and helpers up to
    the first session with a role of its own (``MAX_CREATOR_DEPTH`` hops); a chain that
    ends without one keeps the row's own member. A Slack thread's responder, or a chain
    reaching one first, counts for the responder's own role if it has one, else
    *slack_member*, as the ``slack`` part.

    :param parents_of: Session IDs to their :class:`SessionParents`, for those with any.
    :param member_of: Session IDs to their member keys.
    :param slack_member: The role that answers the project's Slack threads.
    :returns: The re-credited rows, and each root's part: ``slack`` under a Slack
        responder, ``side_chats`` for a side chat, ``helpers`` for an "Other agents"
        session, ``own`` otherwise.
    """
    roots = sorted({root for root, _, _, _ in rows})
    own = {root: member for root, _, _, member in rows}
    parents = parents_of(roots) if roots else {}
    part_of: dict[str, str] = {}
    current: dict[str, str] = {}
    resolved: dict[str, MemberKey] = {}
    for root in roots:
        found = parents.get(root, SessionParents())
        if found.slack_responder:
            part_of[root] = SLACK_PART
            resolved[root] = _slack_role(own[root], slack_member)
        elif found.side_chat_source and own[root] != LEAD_MEMBER_KEY:
            part_of[root] = SIDE_CHATS_PART
            current[root] = found.side_chat_source
        elif own[root] == WORKERS_MEMBER_KEY:
            part_of[root] = HELPERS_PART
            if found.creator:
                current[root] = found.creator
        else:
            part_of[root] = OWN_PART
    seen: dict[str, set[str]] = {root: {root} for root in current}
    for _ in range(MAX_CREATOR_DEPTH):
        current = {root: at for root, at in current.items() if at not in seen[root]}
        if not current:
            break
        ids = sorted(set(current.values()))
        members = member_of(ids)
        links = parents_of(ids)
        nxt: dict[str, str] = {}
        for root, at in current.items():
            seen[root].add(at)
            found = links.get(at, SessionParents())
            member = members.get(at)
            if found.slack_responder:
                part_of[root] = SLACK_PART
                resolved[root] = _slack_role(member, slack_member)
                continue
            if member is None:
                continue
            if found.side_chat_source:
                nxt[root] = found.side_chat_source
            elif member == WORKERS_MEMBER_KEY:
                if found.creator:
                    nxt[root] = found.creator
            else:
                resolved[root] = member
        current = nxt
    credited = [
        (root, day, micros, resolved.get(root, member)) for root, day, micros, member in rows
    ]
    return credited, part_of


def finished_at(histories: StageHistories) -> dict[str, int]:
    """When each ticket now in a completed stage last entered it."""
    done: dict[str, int] = {}
    for ticket_id, history in histories.items():
        if history and history[-1]["is_complete"]:
            done[ticket_id] = history[-1]["at"]
    return done


FinishedSpans = Mapping[str, Sequence[tuple[int, int | None]]]


def finished_spans(histories: StageHistories) -> dict[str, list[tuple[int, int | None]]]:
    """Each ticket's ``(start, end)`` stretches in a completed stage; ``end`` is ``None`` now."""
    spans: dict[str, list[tuple[int, int | None]]] = {}
    for ticket_id, history in histories.items():
        found: list[tuple[int, int | None]] = []
        start: int | None = None
        for entry in history:
            if entry["is_complete"] and start is None:
                start = entry["at"]
            elif not entry["is_complete"] and start is not None:
                found.append((start, entry["at"]))
                start = None
        if start is not None:
            found.append((start, None))
        if found:
            spans[ticket_id] = found
    return spans


def _finished_by(spans: FinishedSpans, ticket_id: str, moment: int, grace: int = 0) -> bool:
    """Whether *ticket_id* had been finished for at least *grace* seconds at *moment*."""
    return any(
        start + grace <= moment and (end is None or moment < end)
        for start, end in spans.get(ticket_id, ())
    )


def _split(micros: int, weights: Mapping[str, int]) -> dict[str, int]:
    """Whole micro-dollars in proportion to *weights*; the remainder goes to the heaviest."""
    total = sum(weights.values())
    shares = {key: micros * weight // total for key, weight in weights.items()}
    heaviest = max(weights, key=lambda key: (weights[key], key))
    shares[heaviest] += micros - sum(shares.values())
    return shares


def ticket_credits(
    rows: Iterable[SpendRow],
    root_of: Mapping[str, str],
    activity: Iterable[tuple[str, str, int]],
    links: Iterable[tuple[str, str, int]],
    finished: Mapping[str, int],
    turns: Iterable[tuple[str, int, int]] = (),
    spans: FinishedSpans | None = None,
) -> Iterator[tuple[str, str | None, int]]:
    """Each session-day's spend as ``(root_id, ticket_id, micros)`` credits (see the module
    docstring); ``ticket_id`` is ``None`` for spend no ticket gets.

    A session-day's credits depend only on that session and day, so passing a subset of
    roots (with their activity, links and turns) credits those roots exactly as the whole
    project would.

    :param root_of: Session ID to its root session ID; unknown sessions are their own root.
    :param activity: ``(ticket_id, session_id, at)`` for each ticket event a session made.
    :param links: ``(ticket_id, session_id, linked_at)`` for each ticket-session link.
    :param finished: When each currently finished ticket entered its completed stage.
    :param turns: ``(session_id, at, micros)`` for each logged turn's cost.
    :param spans: Each ticket's stretches in a completed stage (:func:`finished_spans`);
        without them, each finished ticket counts as finished from *finished* on.
    """
    done: FinishedSpans = (
        spans if spans is not None else {key: [(at, None)] for key, at in finished.items()}
    )
    acted: dict[tuple[str, str], Counter[str]] = defaultdict(Counter)
    acted_at: dict[tuple[str, str], list[tuple[int, str]]] = defaultdict(list)
    for ticket_id, session_id, at in activity:
        day = _day_of(at)
        root_id = root_of.get(session_id, session_id)
        acted[(root_id, day)][ticket_id] += 1
        acted_at[(root_id, day)].append((at, ticket_id))
    logged: dict[tuple[str, str], list[tuple[int, int]]] = defaultdict(list)
    for session_id, at, micros in turns:
        logged[(root_of.get(session_id, session_id), _day_of(at))].append((at, micros))
    linked: dict[str, list[tuple[str, int]]] = defaultdict(list)
    for ticket_id, session_id, linked_at in links:
        linked[root_of.get(session_id, session_id)].append((ticket_id, linked_at))

    def credit(
        root_id: str, micros: int, weights: Mapping[str, int]
    ) -> Iterator[tuple[str, str | None, int]]:
        if not weights:
            yield root_id, None, micros
            return
        for ticket_id, share in _split(micros, weights).items():
            yield root_id, ticket_id, share

    def open_links_at(root_id: str, moment: int) -> dict[str, int]:
        return dict.fromkeys(
            {
                ticket_id
                for ticket_id, linked_at in linked.get(root_id, ())
                if linked_at <= moment and not _finished_by(done, ticket_id, moment)
            },
            1,
        )

    for root_id, day, micros, _member in rows:
        key = (root_id, day)
        turns_today = sorted(logged.get(key, ()))
        logged_total = sum(amount for _, amount in turns_today)
        spent = 0
        for at, amount in turns_today:
            # Never more than the day's recorded spend, so the totals still add up.
            share = amount if logged_total <= micros else amount * micros // logged_total
            so_far = Counter(
                ticket
                for event_at, ticket in acted_at.get(key, ())
                if event_at <= at and not _finished_by(done, ticket, at, FINISHED_GRACE_S)
            )
            yield from credit(root_id, share, so_far or open_links_at(root_id, at))
            spent += share
        remainder = micros - spent
        if remainder <= 0:
            continue
        weights: Mapping[str, int] = acted.get(key) or {}
        if not weights:
            start, end = _day_bounds(day)
            weights = dict.fromkeys(
                {
                    ticket_id
                    for ticket_id, linked_at in linked.get(root_id, ())
                    if linked_at < end and finished.get(ticket_id, end) >= start
                },
                1,
            )
        yield from credit(root_id, remainder, weights)


def ticket_spend_by_root(
    ticket_id: str,
    rows: Iterable[SpendRow],
    root_of: Mapping[str, str],
    activity: Iterable[tuple[str, str, int]],
    links: Iterable[tuple[str, str, int]],
    finished: Mapping[str, int],
    turns: Iterable[tuple[str, int, int]] = (),
    spans: FinishedSpans | None = None,
) -> dict[str, int]:
    """Each root session's micro-dollars credited to *ticket_id* (see :func:`ticket_credits`)."""
    by_root: dict[str, int] = defaultdict(int)
    for root_id, credited, micros in ticket_credits(
        rows, root_of, activity, links, finished, turns, spans
    ):
        if credited == ticket_id:
            by_root[root_id] += micros
    return {root_id: micros for root_id, micros in by_root.items() if micros > 0}


def spend_by_ticket(
    rows: Iterable[SpendRow],
    root_of: Mapping[str, str],
    activity: Iterable[tuple[str, str, int]],
    links: Iterable[tuple[str, str, int]],
    finished: Mapping[str, int],
    titles: Mapping[str, str | None],
    top: int = TOP_TICKETS,
    turns: Iterable[tuple[str, int, int]] = (),
    spans: FinishedSpans | None = None,
) -> dict[str, Any]:
    """Spend per ticket (see :func:`ticket_credits`), the top *top* tickets first."""
    per_ticket: dict[str, int] = defaultdict(int)
    unattributed = 0
    for _root_id, ticket_id, micros in ticket_credits(
        rows, root_of, activity, links, finished, turns, spans
    ):
        if ticket_id is None:
            unattributed += micros
        else:
            per_ticket[ticket_id] += micros
    ranked = sorted(per_ticket.items(), key=lambda item: (-item[1], item[0]))
    return {
        "tickets": [
            {"ticket_id": ticket_id, "title": titles.get(ticket_id), "spend_usd": _usd(micros)}
            for ticket_id, micros in ranked[:top]
        ],
        "tickets_with_spend": len(ranked),
        "other_tickets_usd": _usd(sum(micros for _, micros in ranked[top:])),
        "attributed_usd": _usd(sum(per_ticket.values())),
        "unattributed_usd": _usd(unattributed),
    }
