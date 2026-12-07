"""Bounded, viewer-specific wait and session facts for a page of ticket cards."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from omnigent.db.utils import now_epoch
from omnigent.entities import Conversation, ResolvedAccess
from omnigent.factory.access import FactoryAccess, FactoryCaller
from omnigent.factory.asks import needs_human, open_ask
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.ticket_store import CARD_SESSIONS_MAX, parse_id
from omnigent.server.auth import LEVEL_READ, RESERVED_USER_PUBLIC, effective_admin
from omnigent.server.permissions import project_session_levels, resolved_allows
from omnigent.stores.conversation_store import runner_seen_is_fresh

_logger = logging.getLogger(__name__)
_UNKNOWN_WORKER = {"running": None, "last_activity_at": None}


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


def _worker(
    ids: list[str], sessions: dict[str, Conversation], readable: set[str], now: int
) -> dict[str, Any]:
    if len(ids) > CARD_SESSIONS_MAX or any(session_id not in readable for session_id in ids):
        return dict(_UNKNOWN_WORKER)
    if not ids:
        return {"running": False, "last_activity_at": None}
    running: list[bool | None] = []
    for session_id in ids:
        session = sessions[session_id]
        if session.archived:
            running.append(False)
        elif session.runner_id is None or not runner_seen_is_fresh(session.runner_last_seen, now):
            running.append(None)
        elif session.live_status in ("running", "idle", "waiting", "failed"):
            running.append(session.live_status == "running")
        else:
            running.append(None)
    return {
        "running": True if True in running else None if None in running else False,
        "last_activity_at": max(sessions[session_id].updated_at for session_id in ids),
    }


def enrich_ticket_page(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    access: FactoryAccess,
    page: dict[str, Any],
) -> dict[str, Any]:
    """Add persisted asks and readable session facts; never open transcripts or infer progress."""
    rows = page["data"]
    if not rows:
        return page
    now = now_epoch()
    asks = factory.tickets.card_asks(
        caller.project.id, [row["id"] for row in rows if needs_human(row["labels"]) is not None]
    )
    sessions: dict[str, Conversation] = {}
    readable: set[str] = set()
    links: dict[str, list[str]] = {}
    try:
        links = factory.tickets.card_session_ids(caller.project.id, [row["id"] for row in rows])
        ids = list(
            dict.fromkeys(
                session_id
                for values in links.values()
                if len(values) <= CARD_SESSIONS_MAX
                for session_id in values
            )
        )
        sessions = access.conversation_store.get_conversations(ids, label_keys=())
        eligible = [
            session
            for session in sessions.values()
            if session.parent_conversation_id is None
            and parse_id(session.project_id) == parse_id(caller.project.id)
        ]
        readable = _readable(access, caller.user_id, eligible)
    except Exception:
        _logger.exception("Could not read ticket card session status")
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
            "worker": _worker(links[row["id"]], sessions, readable, now)
            if row["id"] in links
            else dict(_UNKNOWN_WORKER),
        }
    return page
