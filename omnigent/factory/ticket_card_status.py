"""Bounded, viewer-specific wait and session facts for a page of ticket cards.

Agent hydration is best effort; unreadable recorded asks retain sanitized route errors.
Unavailable link totals are null, distinct from a known count of zero.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from fastapi import Request

from omnigent.db.utils import now_epoch
from omnigent.entities import Conversation, ResolvedAccess
from omnigent.factory.access import FactoryAccess, FactoryCaller
from omnigent.factory.asks import needs_human, open_ask
from omnigent.factory.assignees import identity_assignee
from omnigent.factory.project_settings import factory_settings
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.stages import project_stages
from omnigent.factory.stall import (
    UNTIMED_WAIT_QUIET_SECONDS,
    genuine_activity,
    stall_rules,
    stall_watched,
    untimed_wait_watched,
)
from omnigent.factory.ticket_store import CARD_AGENTS_TOTAL_MAX, CARD_SESSIONS_MAX, parse_id
from omnigent.server.auth import (
    LEVEL_READ,
    RESERVED_USER_PUBLIC,
    effective_admin,
    level_satisfies,
)
from omnigent.server.permissions import project_session_levels, resolved_allows
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY, runner_seen_is_fresh
from omnigent.stores.conversation_store.activity_error import LATEST_ACTIVITY_ERROR_LABEL_KEY

_logger = logging.getLogger(__name__)
CARD_CANDIDATES_MAX = 200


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
    return list(
        dict.fromkeys(
            ids[index]
            for index in range(CARD_SESSIONS_MAX)
            for ids in links.values()
            if index < len(ids)
        )
    )[:CARD_CANDIDATES_MAX]


@dataclass(frozen=True)
class _NamedSessions:
    sessions: dict[str, Conversation] = field(default_factory=dict)
    readable: set[str] = field(default_factory=set)
    names: dict[str, str] = field(default_factory=dict)
    roles: dict[str, str] = field(default_factory=dict)
    levels: dict[str, int | None] = field(default_factory=dict)
    owners: set[str] = field(default_factory=set)


def _named_sessions(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    access: FactoryAccess,
    session_ids: list[str],
    *,
    summaries: bool = False,
) -> _NamedSessions:
    """Read the sessions, which of them the caller can read, and those ones' names."""
    sessions = access.conversation_store.get_conversations(
        session_ids,
        label_keys=None
        if summaries
        else (LATEST_ACTIVITY_ERROR_LABEL_KEY, PROJECT_IDENTITY_LABEL_KEY),
    )
    eligible = [
        session
        for session in sessions.values()
        if session.parent_conversation_id is None
        and parse_id(session.project_id) == parse_id(caller.project.id)
    ]
    levels: dict[str, int | None] = {}
    owners: set[str] = set()
    if summaries:
        assert access.session_access is not None
        levels, owners = access.session_access(caller.principal_id, eligible)
        readable = {
            session.id
            for session in eligible
            if access.permission_store is None
            or level_satisfies(levels.get(session.id), LEVEL_READ)
        }
    else:
        readable = _readable(access, caller.principal_id, eligible)
    if not readable:
        return _NamedSessions(sessions, readable, levels=levels, owners=owners)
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
        return _NamedSessions(sessions, readable, levels=levels, owners=owners)
    names.update(role_names)
    # Only a role's current session carries its name, so only that one carries its id.
    roles = {
        session_id: identity_id
        for session_id in role_names
        if (identity_id := sessions[session_id].labels.get(PROJECT_IDENTITY_LABEL_KEY))
    }
    return _NamedSessions(sessions, readable, names, roles, levels, owners)


def name_linked_sessions(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    access: FactoryAccess,
    page: dict[str, Any],
) -> dict[str, Any]:
    """Add the card's name and role id to each link; unreadable ones are redacted."""
    named = (
        _named_sessions(factory, caller, access, [row["session_id"] for row in page["data"]])
        if page["data"]
        else _NamedSessions()
    )
    return _apply_session_names(page, named)


def _apply_session_names(page: dict[str, Any], named: _NamedSessions) -> dict[str, Any]:
    for row in page["data"]:
        session_id = row["session_id"]
        readable = session_id in named.readable
        row["name"] = (
            named.names.get(session_id) or named.sessions[session_id].title if readable else None
        )
        row["identity_id"] = named.roles.get(session_id) if readable else None
        row["redacted"] = not readable
    return page


async def summarize_linked_sessions(
    request: Request,
    factory: FactoryRuntime,
    caller: FactoryCaller,
    access: FactoryAccess,
    page: dict[str, Any],
) -> dict[str, Any]:
    """Reuse the roster's bulk reads for the authorized session snapshots."""
    named = (
        await asyncio.to_thread(
            _named_sessions,
            factory,
            caller,
            access,
            [row["session_id"] for row in page["data"]],
            summaries=True,
        )
        if page["data"]
        else _NamedSessions()
    )
    _apply_session_names(page, named)
    if access.auth_provider is None:
        named.owners.update(named.readable)
    assert access.session_summaries is not None
    snapshots = await access.session_summaries(
        request,
        [s for s in named.sessions.values() if s.id in named.readable],
        named.levels,
        named.owners,
        caller.principal_id,
    )
    for row in page["data"]:
        snapshot = snapshots.get(row["session_id"])
        row["session"] = snapshot.model_dump(mode="json") if snapshot is not None else None
    return page


def _stored_labels(labels: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The labels as stored, where a role's assignee is ``identity:<id>`` not its name."""
    return [
        {**label, "value": identity_assignee(label["identity_id"])}
        if label.get("key") == "assignee" and label.get("identity_id")
        else label
        for label in labels
    ]


# Sessions in these states may still be working, or the card can't tell that they aren't.
_WORKING_OR_UNKNOWN = frozenset({"running", "waiting", "waiting for approval", "unknown"})


def _stall_claimable(
    ticket_id: str,
    agents: list[dict[str, Any]] | None,
    totals: Mapping[str, int] | None,
    links: Mapping[str, list[str]],
    sessions: Mapping[str, Conversation],
) -> bool:
    """Whether the card may claim a stall: every linked session is in view and not working.

    The agent sample holds only the newest links, so a ticket with more links than that
    can't be checked and makes no claim.
    """
    if totals is None or totals.get(ticket_id, 0) > len(links.get(ticket_id, [])):
        return False
    # A failed turn reads as "error" even while the session's background work still runs.
    if any(
        sessions[session_id].background_work_running
        for session_id in links.get(ticket_id, [])
        if session_id in sessions
    ):
        return False
    return not any(agent["state"] in _WORKING_OR_UNKNOWN for agent in agents or [])


def _stall_clocks(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    rows: Sequence[dict[str, Any]],
    link_totals: Mapping[str, int] | None,
) -> dict[str, dict[str, int]]:
    """Each card's stall clock, decided by the board scanner's rules and activity signal.

    A fixed number of batched reads per page: the roles when a card is role-assigned,
    and one activity read for the cards the scanner would watch.
    """
    if link_totals is None:
        return {}
    settings = caller.project.config
    board = project_stages(factory_settings(settings)).stages
    rules = stall_rules(settings, board)
    first_stage = board[0].id if board else ""
    watched = [row for row in rows if row["stage_id"] in rules.watched]
    labels_of = {row["id"]: _stored_labels(row["labels"]) for row in watched}
    if not rules.enabled or not watched:
        return {}
    # The page already read its roles: a shown assignee names its role unless it was removed.
    roles = {
        label["identity_id"]: label["value"]
        for row in watched
        for label in row["labels"]
        if label.get("key") == "assignee" and label.get("identity_id") and not label.get("removed")
    }
    # A role's untimed wait is watched only after a day of silence, which the clock shows.
    quiet = {
        row["id"]
        for row in watched
        if untimed_wait_watched(
            labels_of[row["id"]], row["stage_id"], first_stage, rules.watched, roles
        )
    }
    candidates = [
        row
        for row in watched
        if row["id"] in quiet
        or stall_watched(
            labels_of[row["id"]],
            row["stage_id"],
            rules.watched,
            roles,
            linked=link_totals.get(row["id"], 0) > 0,
        )
    ]
    if not candidates:
        return {}
    activity = factory.tickets.scan_ticket_activity(
        caller.project.id, [row["id"] for row in candidates]
    )
    clocks: dict[str, dict[str, int]] = {}
    for row in candidates:
        genuine = genuine_activity(activity.get(row["id"], []))
        if genuine is not None:
            after = rules.minutes_for(row["stage_id"]) * 60
            if row["id"] in quiet:
                after = max(after, UNTIMED_WAIT_QUIET_SECONDS)
            clocks[row["id"]] = {"idle_since": genuine.created_at, "after_s": int(after)}
    return clocks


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
    except Exception as exc:  # noqa: BLE001 -- Wrappers can carry private cipher diagnostics.
        _logger.warning("Could not read ticket card agent status (%s)", type(exc).__name__)
    try:
        stalls = _stall_clocks(factory, caller, rows, totals)
    except Exception as exc:  # noqa: BLE001 -- Wrappers can carry private cipher diagnostics.
        _logger.warning("Could not read ticket card stall clocks (%s)", type(exc).__name__)
        stalls = {}
    settings = factory_settings(caller.project.config)
    for row in rows:
        ask = open_ask(
            row["labels"],
            asks.get(row["id"]),
            requested_by=row["requested_by"],
            stage_id=row["stage_id"],
            owner=caller.project.user_id,
            settings=settings,
        )
        row["ask"] = ask.view(owner=caller.project.user_id) if ask is not None else None
        agents = (
            [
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
            else None
        )
        row["card_status"] = {
            "observed_at": now,
            "wait": _wait(row, row["ask"]),
            "agents": agents,
            "agents_total": min(totals.get(row["id"], 0), CARD_AGENTS_TOTAL_MAX)
            if totals is not None
            else None,
            "agents_total_capped": totals.get(row["id"], 0) > CARD_AGENTS_TOTAL_MAX
            if totals is not None
            else None,
            "stall": stalls.get(row["id"])
            if _stall_claimable(row["id"], agents, totals, links, named.sessions)
            else None,
        }
    return page
