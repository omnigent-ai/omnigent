"""Bounded, viewer-specific wait and session facts for a page of ticket cards.

Agent hydration is best effort; unreadable recorded asks retain sanitized route errors.
Unavailable link totals are null, distinct from a known count of zero. A card that would
look stalled checks a few more of its links for a readable session that's still working.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from omnigent.db.utils import now_epoch
from omnigent.entities import Conversation, ResolvedAccess
from omnigent.factory.access import FactoryAccess, FactoryCaller
from omnigent.factory.asks import needs_human, open_ask
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.ticket_store import CARD_AGENTS_TOTAL_MAX, CARD_SESSIONS_MAX, parse_id
from omnigent.server.auth import LEVEL_READ, RESERVED_USER_PUBLIC, effective_admin
from omnigent.server.permissions import project_session_levels, resolved_allows
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY, runner_seen_is_fresh
from omnigent.stores.conversation_store.activity_error import LATEST_ACTIVITY_ERROR_LABEL_KEY

_logger = logging.getLogger(__name__)
CARD_CANDIDATES_MAX = 200
# A running session this long without an update draws the board's "possibly stalled" mark
# (`STALL_MS` in web/src/projectHome/FactoryTicketCardStatus.tsx).
CARD_STALL_S = 30 * 60
# Links past the newest ones that a stalled-looking card checks for a working session.
CARD_LOOKAHEAD_MAX = 20


def _readable(
    access: FactoryAccess, user_id: str | None, sessions: Sequence[Conversation]
) -> set[str]:
    """Use current top-level session policy without a per-session grant lookup."""
    if not sessions:
        return set()
    permissions = access.permission_store
    if permissions is None:
        return {session.id for session in sessions}
    if user_id is None:
        return set()
    if effective_admin(permissions.is_admin(user_id)):
        return {session.id for session in sessions}
    ids = [session.id for session in sessions]
    own = permissions.list_for_sessions(ids, user_id=user_id)
    public = permissions.list_for_sessions(ids, user_id=RESERVED_USER_PUBLIC)
    readable = {
        session_id
        for session_id in ids
        if resolved_allows(
            ResolvedAccess(
                is_admin=False,
                user_grant_level=max(
                    (grant.level for grant in own.get(session_id, [])), default=None
                ),
                public_grant_level=max(
                    (grant.level for grant in public.get(session_id, [])), default=None
                ),
            ),
            LEVEL_READ,
        )
    }
    remaining = [session for session in sessions if session.id not in readable]
    readable.update(
        session_id
        for session_id, level in project_session_levels(user_id, remaining).items()
        if level >= LEVEL_READ
    )
    return readable


def _wait(row: dict[str, Any], ask: dict[str, Any] | None) -> dict[str, Any] | None:
    if ask is not None:
        reason = ask["reason"]
        kind = (
            "person"
            if reason == "question"
            else "sign_off"
            if reason in ("owner-ok", "risk-ok", "product-ok")
            else "unknown"
        )
        return {
            "kind": kind,
            "reason": reason,
            "responders": ask["responders"],
            "raised_at": ask["raised_at"],
            "until": None,
        }
    label = next((label for label in row["labels"] if label["key"] == "waiting"), None)
    if label is None:
        return None
    until = None
    try:
        when = datetime.fromisoformat(label["value"].split()[0])
        if when.tzinfo is not None and when.timestamp() >= 0:
            until = int(when.timestamp())
    except (IndexError, ValueError, OverflowError):
        pass
    return {
        "kind": "until" if until is not None else "unknown",
        "reason": None,
        "responders": [],
        "raised_at": None,
        "until": until,
    }


def _agent_state(session: Conversation, now: int) -> str:
    """The roster's state words, from persisted approval, turn and error observations."""
    if session.archived:
        return "archived"
    if (session.pending_elicitation_count or 0) > 0 or (
        session.live_status == "running" and session.blocked_on
    ):
        return "waiting for approval"
    fresh = session.runner_id is not None and runner_seen_is_fresh(session.runner_last_seen, now)
    if session.live_status == "running":
        return "running" if fresh else "unknown"
    error = session.labels.get(LATEST_ACTIVITY_ERROR_LABEL_KEY)
    if error == "disconnected" and not fresh:
        return "disconnected"
    if error == "error" or (session.live_status == "failed" and error != "disconnected"):
        return "error"
    if session.background_work_running:
        return "running" if fresh else "unknown"
    return session.live_status or "unknown"


def _agent(
    session_id: str,
    sessions: dict[str, Conversation],
    readable: set[str],
    names: dict[str, str],
    roles: dict[str, str],
    ask: dict[str, Any] | None,
    now: int,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "session_id": session_id,
        "name": None,
        "identity_id": None,
        # Hidden from the caller, as distinct from a readable session that has no name.
        "redacted": True,
        "state": "unknown",
        "last_update": None,
        "raised_ask": False,
        "can_respond": False,
    }
    if session_id not in readable:
        return row
    session = sessions[session_id]
    state = _agent_state(session, now)
    raised_ask = bool(
        ask and ask["reason"] == "question" and ask["raised_by_session_id"] == session_id
    )
    return {
        **row,
        "name": names.get(session_id) or session.title,
        "identity_id": roles.get(session_id),
        "redacted": False,
        "state": state,
        "last_update": session.updated_at,
        "raised_ask": raised_ask,
        # This is a session-state hint, not the viewer's permission to submit a response.
        "can_respond": not session.archived and (raised_ask or state == "waiting for approval"),
    }


def _candidates(links: dict[str, list[str]]) -> list[str]:
    """Share the page cap across cards before allocating each card's next agent."""
    depth = max((len(ids) for ids in links.values()), default=0)
    return list(
        dict.fromkeys(
            ids[index] for index in range(depth) for ids in links.values() if index < len(ids)
        )
    )[:CARD_CANDIDATES_MAX]


@dataclass(frozen=True)
class _NamedSessions:
    sessions: dict[str, Conversation] = field(default_factory=dict)
    readable: set[str] = field(default_factory=set)
    names: dict[str, str] = field(default_factory=dict)
    roles: dict[str, str] = field(default_factory=dict)

    def merged(self, other: _NamedSessions) -> _NamedSessions:
        return _NamedSessions(
            {**self.sessions, **other.sessions},
            self.readable | other.readable,
            {**self.names, **other.names},
            {**self.roles, **other.roles},
        )


def _running(session_id: str, named: _NamedSessions, now: int) -> Conversation | None:
    """The session when the caller can read it and its card row would say it's running."""
    if session_id not in named.readable:
        return None
    session = named.sessions[session_id]
    return session if _agent_state(session, now) == "running" else None


def _quiet(session: Conversation, now: int) -> bool:
    return session.updated_at is not None and now - session.updated_at >= CARD_STALL_S


def _quiet_running(session_id: str, named: _NamedSessions, now: int) -> bool:
    session = _running(session_id, named, now)
    return session is not None and _quiet(session, now)


def _looks_stalled(session_ids: list[str], named: _NamedSessions, now: int) -> bool:
    running = [
        session
        for session_id in session_ids
        if (session := _running(session_id, named, now)) is not None
    ]
    return bool(running) and all(_quiet(session, now) for session in running)


def _promote_working(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    access: FactoryAccess,
    links: dict[str, list[str]],
    totals: dict[str, int],
    named: _NamedSessions,
    now: int,
) -> tuple[dict[str, list[str]], _NamedSessions]:
    """Send a stalled-looking card's newest-active unsent session for its oldest quiet one."""
    stalled = [
        ticket_id
        for ticket_id, session_ids in links.items()
        if totals.get(ticket_id, 0) > len(session_ids) and _looks_stalled(session_ids, named, now)
    ]
    if not stalled:
        return links, named
    more = factory.tickets.card_session_ids(
        caller.project.id, stalled, skip=CARD_SESSIONS_MAX, limit=CARD_LOOKAHEAD_MAX
    )
    # Load only the sessions the first pass didn't, within the page's cap; a session another
    # card already sent can be promoted without another read.
    room = max(0, CARD_CANDIDATES_MAX - len(_candidates(links)))
    extra = [session_id for session_id in _candidates(more) if session_id not in named.sessions]
    if extra[:room]:
        named = named.merged(_named_sessions(factory, caller, access, extra[:room]))
    promoted = dict(links)
    for ticket_id in stalled:
        active = [
            (session.updated_at or 0, session_id)
            for session_id in more.get(ticket_id, [])
            if (session := _running(session_id, named, now)) is not None
            and not _quiet(session, now)
        ]
        if active:
            sent = links[ticket_id]
            # Waiting, failed and hidden rows stay; the card has at least one quiet running row.
            drop = max(
                index
                for index, session_id in enumerate(sent)
                if _quiet_running(session_id, named, now)
            )
            promoted[ticket_id] = [*sent[:drop], *sent[drop + 1 :], max(active)[1]]
    return promoted, named


def _named_sessions(
    factory: FactoryRuntime, caller: FactoryCaller, access: FactoryAccess, session_ids: list[str]
) -> _NamedSessions:
    """Read the sessions, which of them the caller can read, and those ones' names."""
    sessions = access.conversation_store.get_conversations(
        session_ids, label_keys=(LATEST_ACTIVITY_ERROR_LABEL_KEY, PROJECT_IDENTITY_LABEL_KEY)
    )
    eligible = [
        session
        for session in sessions.values()
        if session.parent_conversation_id is None
        and parse_id(session.project_id) == parse_id(caller.project.id)
    ]
    readable = _readable(access, caller.principal_id, eligible)
    if not readable:
        return _NamedSessions(sessions, readable)
    names: dict[str, str] = {}
    try:
        role_names = factory.identities.active_session_names(caller.project.id, list(readable))
        if factory.agent_store is not None:
            agents = factory.agent_store.get_names(
                list(
                    {
                        session.agent_id
                        for session in sessions.values()
                        if session.id in readable and session.agent_id is not None
                    }
                )
            )
            names = {
                session.id: agents[session.agent_id]
                for session in sessions.values()
                if session.id in readable and session.agent_id in agents
            }
    except Exception as exc:  # noqa: BLE001 -- Wrappers can carry private cipher diagnostics.
        # Readable sessions keep their states and fall back to their titles.
        _logger.warning("Could not read linked session names (%s)", type(exc).__name__)
        return _NamedSessions(sessions, readable)
    names.update(role_names)
    # Only a role's current session carries its name, so only that one carries its id.
    roles = {
        session_id: identity_id
        for session_id in role_names
        if (identity_id := sessions[session_id].labels.get(PROJECT_IDENTITY_LABEL_KEY))
    }
    return _NamedSessions(sessions, readable, names, roles)


def name_linked_sessions(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    access: FactoryAccess,
    page: dict[str, Any],
) -> dict[str, Any]:
    """Add the card's name and role id to each link; ones the caller can't read are redacted."""
    rows = page["data"]
    named = (
        _named_sessions(factory, caller, access, [row["session_id"] for row in rows])
        if rows
        else _NamedSessions()
    )
    for row in rows:
        session_id = row["session_id"]
        readable = session_id in named.readable
        row["name"] = (
            named.names.get(session_id) or named.sessions[session_id].title if readable else None
        )
        row["identity_id"] = named.roles.get(session_id) if readable else None
        row["redacted"] = not readable
    return page


def enrich_ticket_page(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    access: FactoryAccess,
    page: dict[str, Any],
) -> dict[str, Any]:
    """Add recorded waits and independent agent rows without inferring progress."""
    rows = page["data"]
    if not rows:
        return page
    now = now_epoch()
    ticket_ids = [row["id"] for row in rows]
    asks = factory.tickets.card_asks(
        caller.project.id, [row["id"] for row in rows if needs_human(row["labels"]) is not None]
    )
    totals = None
    links: dict[str, list[str]] = {}
    named = _NamedSessions()
    try:
        totals = factory.tickets.card_session_totals(caller.project.id, ticket_ids)
        links = factory.tickets.card_session_ids(caller.project.id, ticket_ids)
        named = _named_sessions(factory, caller, access, _candidates(links))
        links, named = _promote_working(factory, caller, access, links, totals, named, now)
    except Exception as exc:  # noqa: BLE001 -- Wrappers can carry private cipher diagnostics.
        _logger.warning("Could not read ticket card agent status (%s)", type(exc).__name__)
    for row in rows:
        ask = open_ask(
            row["labels"],
            asks.get(row["id"]),
            requested_by=row["requested_by"],
            owner=caller.project.user_id,
        )
        row["ask"] = ask.view() if ask is not None else None
        row["card_status"] = {
            "observed_at": now,
            "wait": _wait(row, row["ask"]),
            "agents": [
                _agent(
                    session_id,
                    named.sessions,
                    named.readable,
                    named.names,
                    named.roles,
                    row["ask"],
                    now,
                )
                for session_id in links[row["id"]]
            ]
            if row["id"] in links
            else None,
            "agents_total": min(totals.get(row["id"], 0), CARD_AGENTS_TOTAL_MAX)
            if totals is not None
            else None,
            "agents_total_capped": totals.get(row["id"], 0) > CARD_AGENTS_TOTAL_MAX
            if totals is not None
            else None,
        }
    return page
