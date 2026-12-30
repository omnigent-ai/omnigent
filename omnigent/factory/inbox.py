"""What each person has read on a Factory board."""

from __future__ import annotations

from typing import Any, Literal

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.access import FactoryCaller
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.seen import SeenState
from omnigent.factory.ticket_store import TICKET_PAGE_MAX, Ticket
from omnigent.server.auth import LEVEL_READ, RESERVED_USER_LOCAL


def _reader(caller: FactoryCaller) -> str:
    """Whose row a caller's reads and marks use; a single-user server has one person."""
    return caller.user_id or RESERVED_USER_LOCAL


def _require_reader(caller: FactoryCaller) -> None:
    if caller.user_id is None and caller.project.user_id is not None:
        raise OmnigentError("Sign in to work on this board", code=ErrorCode.FORBIDDEN)
    if caller.level < LEVEL_READ:
        raise OmnigentError("This needs Viewer access to the project", code=ErrorCode.FORBIDDEN)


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
        keep=ticket.id,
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
    order: Literal["newest", "priority"] = "newest",
    after: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Read markers for the same order and cursor as a ticket page.

    Priority order requires a stage; cursors cannot cross listing orders.
    """
    _require_reader(caller)
    if order == "priority" and stage_id is None:
        raise OmnigentError("priority order requires stage_id", code=ErrorCode.INVALID_INPUT)
    try:
        page = factory.tickets.list_tickets(
            caller.project.id,
            stage_id=stage_id,
            order=order,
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
