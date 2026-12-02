"""Read state and the Inbox: what a person has read on a board, and what waits on them.

Both live in the person's ``factory_seen:<project>`` rows (:mod:`omnigent.factory.seen`),
filled at write time, so reading them scans no project or ticket:

- **cc:** a person's comment or ticket description that ``@``-mentions others cc's
  them. Each who can read the board gets an entry, until they read past it.
- **Asks:** a raised ask puts an entry in each routed person's row. When someone who
  may answer it acts on the ticket, or ``needs-human`` comes off, the entry comes out
  of every responder's row.

Fan-out runs after the ticket write commits and is best effort for each person: a
row that can't be updated is logged and counted, and the write still succeeds.

The Inbox reads the viewer's rows by primary-key prefix, re-checks access to each
project in one batch, then reads at most :data:`HUMAN_REQUEST_MAX` tickets by primary
key, dropping asks whose ticket no longer has ``needs-human``.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterable
from functools import lru_cache
from typing import Any

from opentelemetry import metrics as otel_metrics

from omnigent.entities import Project
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.access import FactoryCaller
from omnigent.factory.asks import ASK_EVENT, ASK_MEMBERS_MAX, ASK_RESPONDERS_MAX, needs_human
from omnigent.factory.assignees import project_roles
from omnigent.factory.mentions import mentioned_people, outside_code
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.seen import (
    CC_MAX_AGE_SECONDS,
    SEEN_ROWS_PAGE_MAX,
    SeenState,
    board_cursor_key,
)
from omnigent.factory.ticket_store import (
    INBOX_SETTLED_PAYLOAD_KEY,
    TICKET_PAGE_MAX,
    Ticket,
    parse_id,
)
from omnigent.runtime.telemetry import telemetry_enabled
from omnigent.server.auth import LEVEL_READ, RESERVED_USER_LOCAL

_logger = logging.getLogger(__name__)

#: Most tickets one Inbox page reads, by primary key.
HUMAN_REQUEST_MAX = 100
FAN_OUT_FAILURES_METRIC_NAME = "omnigent.factory.inbox.fan_out.failures"


def _reader(caller: FactoryCaller) -> str:
    """Whose row a caller's reads and marks use; a single-user server has one person."""
    return caller.user_id or RESERVED_USER_LOCAL


def _require_reader(caller: FactoryCaller) -> None:
    if caller.user_id is None and caller.project.user_id is not None:
        raise OmnigentError("Sign in to work on this board", code=ErrorCode.FORBIDDEN)
    if caller.level < LEVEL_READ:
        raise OmnigentError("This needs Viewer access to the project", code=ErrorCode.FORBIDDEN)


# ── Fan-out at write time ───────────────────────────────────────────────────


@lru_cache(maxsize=1)
def _fan_out_failures() -> Any:
    return otel_metrics.get_meter("omnigent.factory").create_counter(
        FAN_OUT_FAILURES_METRIC_NAME,
        unit="{row}",
        description="Inbox rows a committed ticket write couldn't update.",
    )


def _count_failures(change: str, failed: int) -> None:
    """Best-effort count of Inbox rows a write couldn't update."""
    if not telemetry_enabled():
        return
    try:
        _fan_out_failures().add(failed, attributes={"inbox.change": change})
    except Exception:  # metrics must not fail the write.
        _logger.debug("Couldn't count Inbox fan-out failures", exc_info=True)


def _update_each(
    factory: FactoryRuntime,
    project_id: str,
    ticket_id: str,
    users: Iterable[str],
    change: str,
    apply: Callable[[SeenState, int], None],
) -> int:
    """Apply *apply* to each person's row for the board, best effort.

    The ticket write has committed, so a row that can't be updated is logged by ids and
    error type (never the ticket's text or the row) and counted, and the rest go on.

    :returns: How many rows couldn't be updated.
    """
    errors: list[str] = []
    for user in dict.fromkeys(users):
        try:
            factory.seen.update(user, project_id, apply)
        except Exception as exc:  # noqa: BLE001 — a lost Inbox entry must not fail the write
            errors.append(type(exc).__name__)
    if errors:
        _logger.warning(
            "Couldn't update %d Inbox row(s) for %s on ticket %s in project %s: %s",
            len(errors),
            change,
            ticket_id,
            project_id,
            ", ".join(sorted(set(errors))),
        )
        _count_failures(change, len(errors))
    return len(errors)


def cc_recipients(factory: FactoryRuntime, caller: FactoryCaller, text: str) -> list[str]:
    """The people a person's *text* cc's: those it ``@``-mentions outside code who can
    read the board, other than the writer. Agents cc no one; they raise an ask."""
    if caller.source_session_id is not None or caller.user_id is None or "@" not in text:
        return []
    members = factory.project_members(caller.project, limit=ASK_MEMBERS_MAX)
    roles = project_roles(factory.identities, caller.project).names.values()
    others = [user for user in members if user != caller.user_id]
    named = mentioned_people(outside_code(text), others, roles=roles)
    return named[:ASK_RESPONDERS_MAX]


def fan_out_cc(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    ticket: Ticket,
    position: int,
    recipients: Iterable[str],
) -> int:
    """Put the comment or description at *position*, which cc'd *recipients*, in their Inbox.

    :returns: How many rows couldn't be updated.
    """
    entry = {
        "ticket_id": ticket.id,
        "position": position,
        "raised_at": ticket.updated_at,
        "raised_by": caller.user_id,
    }
    return _update_each(
        factory,
        ticket.project_id,
        ticket.id,
        recipients,
        "cc",
        lambda state, _now: state.add("cc", entry),
    )


def fan_out_ask(
    factory: FactoryRuntime,
    ticket: Ticket,
    position: int,
    responders: Iterable[str],
    *,
    replaced: Iterable[str] = (),
) -> int:
    """Put the ask raised at *position* in each responder's Inbox, and take the ask it
    replaced out of the rows of those no longer routed.

    :returns: How many rows couldn't be updated.
    """
    entry = {"ticket_id": ticket.id, "position": position, "raised_at": ticket.updated_at}
    routed = list(dict.fromkeys(responders))

    def add_current(state: SeenState, _now: int) -> None:
        # The locked projection must still match an unsettled committed ask.
        latest = factory.tickets.latest_event(ticket.project_id, ticket.id, ASK_EVENT)
        if (
            latest is not None
            and latest.position == position
            and latest.payload.get(INBOX_SETTLED_PAYLOAD_KEY) is not True
        ):
            state.add("asks", entry)

    failed = _update_each(
        factory,
        ticket.project_id,
        ticket.id,
        routed,
        "ask",
        add_current,
    )
    others = [user for user in dict.fromkeys(replaced) if user not in routed]
    return failed + withdraw_ask(
        factory, ticket.project_id, ticket.id, others, through_position=position - 1
    )


def withdraw_ask(
    factory: FactoryRuntime,
    project_id: str,
    ticket_id: str,
    responders: Iterable[str],
    *,
    through_position: int,
) -> int:
    """Withdraw asks through the settled generation, preserving any newer ask.

    :returns: How many rows couldn't be updated.
    """
    return _update_each(
        factory,
        project_id,
        ticket_id,
        responders,
        "withdraw",
        lambda state, _now: state.remove_ask(ticket_id, through_position),
    )


# ── Read state ──────────────────────────────────────────────────────────────


def mark_seen(
    factory: FactoryRuntime, caller: FactoryCaller, ticket_id: str, position: int
) -> dict[str, Any]:
    """Record that the caller has read *ticket_id* up to *position*, at most its latest."""
    _require_reader(caller)
    if caller.source_session_id is not None:
        raise OmnigentError("Only a person can mark a ticket read", code=ErrorCode.FORBIDDEN)
    ticket = factory.tickets.get_ticket(caller.project.id, ticket_id)
    if ticket is None:
        raise OmnigentError("Ticket not found", code=ErrorCode.NOT_FOUND)
    seen_to = min(max(position, 0), ticket.next_event_position - 1)
    state = factory.seen.update(
        _reader(caller),
        caller.project.id,
        lambda state, now: state.mark(ticket.id, seen_to, now),
    )
    return {"ticket_id": ticket.id, "seen_position": state.seen[ticket.id][0]}


def _read_view(ticket: Ticket, state: SeenState) -> dict[str, Any]:
    last = ticket.next_event_position - 1
    marker = state.seen.get(ticket.id)
    return {
        "ticket_id": ticket.id,
        "last_position": last,
        "seen_position": marker[0] if marker is not None else None,
        "unread": not state.is_read(ticket.id, last, ticket.updated_at),
    }


def read_state(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    *,
    stage_id: str | None = None,
    after: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """What the caller has read of one page of the board's tickets, newest first."""
    _require_reader(caller)
    try:
        page = factory.tickets.list_tickets(
            caller.project.id,
            stage_id=stage_id,
            after=after,
            limit=min(max(limit, 1), TICKET_PAGE_MAX),
        )
    except ValueError as exc:
        raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
    state = factory.seen.get(_reader(caller), caller.project.id)
    return {
        "data": [_read_view(ticket, state) for ticket in page.items],
        "next_cursor": page.next_cursor,
    }


# ── The Inbox ───────────────────────────────────────────────────────────────


def _item(project: Project, ticket: Ticket, reason: str, entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "project_id": project.id,
        "project_name": project.name,
        "ticket_id": ticket.id,
        "title": ticket.title,
        "stage_id": ticket.stage_id,
        "reason": reason,
        "position": entry["position"],
        "raised_at": entry["raised_at"],
        "raised_by": entry.get("raised_by"),
    }


REQUEST_CURSOR_MAX_CHARS = 8192


def _request_cursor(
    after: str | None,
) -> tuple[list[str] | None, str | None, tuple[Any, ...] | None]:
    """Decode a frozen set of boards and the last consumed candidate within it."""
    if after is None:
        return None, None, None
    try:
        if not after.startswith("inbox:"):
            board_cursor_key(after)
            return None, after, None
        if len(after) > REQUEST_CURSOR_MAX_CHARS or not after.startswith("inbox:"):
            raise ValueError
        boards, next_page, candidate = json.loads(after[6:])
        if (
            not isinstance(boards, list)
            or not 1 <= len(boards) <= SEEN_ROWS_PAGE_MAX
            or any(not isinstance(value, str) or parse_id(value) != value for value in boards)
            or (next_page is not None and not isinstance(next_page, str))
            or not isinstance(candidate, list)
            or len(candidate) != 5
            or type(candidate[0]) is not int
            or type(candidate[4]) is not int
            or not isinstance(candidate[1], str)
            or not isinstance(candidate[2], str)
            or parse_id(candidate[1]) is None
            or parse_id(candidate[2]) is None
            or candidate[3] not in ("ask", "cc")
        ):
            raise ValueError
        if next_page is not None:
            board_cursor_key(next_page)
        return boards, next_page, tuple(candidate)
    except (ValueError, TypeError):
        raise OmnigentError("malformed cursor", code=ErrorCode.INVALID_INPUT) from None


def _candidate_key(item: tuple[str, str, dict[str, Any], SeenState]) -> tuple[Any, ...]:
    project_id, reason, entry, _state = item
    return (-entry["raised_at"], project_id, entry["ticket_id"], reason, entry["position"])


def requests(
    factory: FactoryRuntime,
    user_id: str | None,
    *,
    now: int,
    after: str | None = None,
    limit: int = SEEN_ROWS_PAGE_MAX,
) -> dict[str, Any]:
    """The viewer's open asks and unread cc's across one page of their boards, newest first.

    :param after: The opaque ``next_cursor`` of the previous page.
    """
    if not user_id or user_id == RESERVED_USER_LOCAL:
        return {"object": "list", "data": [], "next_cursor": None, "asks_more": False}
    board_ids, cursor, consumed = _request_cursor(after)
    if board_ids is None:
        rows, cursor = factory.seen.boards(user_id, after=cursor, limit=limit)
        board_ids = [project_id for project_id, _ in rows]
    else:
        rows = factory.seen.get_many(user_id, board_ids)
    waiting = {project_id: state for project_id, state in rows if state.asks or state.cc}
    visible = factory.visible_projects(user_id, list(waiting))
    candidates: list[tuple[str, str, dict[str, Any], SeenState]] = []
    for project_id, state in waiting.items():
        if project_id not in visible:
            continue
        candidates += [(project_id, "ask", entry, state) for entry in state.asks]
        candidates += [
            (project_id, "cc", entry, state)
            for entry in state.cc
            if entry["raised_at"] >= now - CC_MAX_AGE_SECONDS
        ]
    candidates.sort(key=_candidate_key)
    if consumed is not None:
        candidates = [item for item in candidates if _candidate_key(item) > consumed]
    items: list[dict[str, Any]] = []
    read: dict[tuple[str, str], Ticket | None] = {}
    last_consumed = consumed
    for candidate in candidates:
        project_id, reason, entry, state = candidate
        key = (project_id, entry["ticket_id"])
        if key not in read:
            if len(read) >= HUMAN_REQUEST_MAX:
                cursor = "inbox:" + json.dumps(
                    [board_ids, cursor, last_consumed], separators=(",", ":")
                )
                break
            read[key] = factory.tickets.get_ticket(project_id, entry["ticket_id"])
        last_consumed = _candidate_key(candidate)
        ticket = read[key]
        if ticket is None:
            continue
        if reason == "ask" and needs_human(ticket.labels) is None:
            continue
        if reason == "cc" and state.read_past(ticket.id, entry["position"]):
            continue
        items.append(_item(visible[project_id][0], ticket, reason, entry))
    return {
        "object": "list",
        "data": items,
        "next_cursor": cursor,
        "asks_more": any(state.asks_more for state in waiting.values()),
    }
