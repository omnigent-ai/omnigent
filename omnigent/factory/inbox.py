"""What each person has read on a Factory board."""

from __future__ import annotations

from typing import Any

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
    factory: FactoryRuntime,
    caller: FactoryCaller,
    ticket_id: str,
    position: int,
    *,
    incarnation: str | None = None,
) -> dict[str, Any]:
    """Record that the caller has read *ticket_id* up to *position*, at most its latest."""
    _require_reader(caller)
    if caller.source_session_id is not None:
        raise OmnigentError("Only a person can mark a ticket read", code=ErrorCode.FORBIDDEN)
    ticket, current_incarnation = factory.tickets.ticket_for_read_marker(
        caller.project.id, ticket_id
    )
    if ticket is None:
        raise OmnigentError("Ticket not found", code=ErrorCode.NOT_FOUND)
    if incarnation is not None and incarnation != current_incarnation:
        return {"ticket_id": ticket.id, "seen_position": None}
    seen_to = min(max(position, 0), ticket.next_event_position - 1)
    marker_key = (
        f"{ticket.id}:{current_incarnation}" if current_incarnation is not None else ticket.id
    )
    state = factory.seen.update(
        _reader(caller),
        caller.project.id,
        lambda state, now: state.mark(marker_key, seen_to, now),
        keep=marker_key,
    )
    return {"ticket_id": ticket.id, "seen_position": state.seen[marker_key][0]}


def _read_view(
    ticket: Ticket, state: SeenState, incarnation: str | None = None, *, uncertain: bool = False
) -> dict[str, Any]:
    last = ticket.next_event_position - 1
    marker_key = f"{ticket.id}:{incarnation}" if incarnation is not None else ticket.id
    marker = None if uncertain else state.seen.get(marker_key)
    # An old board floor cannot mark a same-second replacement import read.
    read = (
        marker is not None and marker[0] >= last
        if incarnation is not None
        else state.is_read(ticket.id, last, ticket.updated_at)
    )
    return {
        "ticket_id": ticket.id,
        "last_position": last,
        "seen_position": marker[0] if marker is not None else None,
        "unread": uncertain or not read,
        **(
            {"incarnation": incarnation}
            if incarnation not in (None, "legacy") and not uncertain
            else {}
        ),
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
    ids = [ticket.id for ticket in page.items]
    evidence = factory.tickets.ticket_incarnation_page(caller.project.id, ids)
    if state.overflow or evidence.values or evidence.unreadable:
        # Revalidate incarnations under the seen lock before pruning retained markers.
        # Older writers can remove the optional hint, so import pages check the row.
        state, evidence = factory.seen.read_imports(
            _reader(caller),
            caller.project.id,
            ids,
            lambda checked: factory.tickets.ticket_incarnation_page(caller.project.id, checked),
        )
    return {
        "data": [
            _read_view(
                ticket,
                state,
                evidence.values.get(ticket.id),
                uncertain=ticket.id in evidence.unreadable,
            )
            for ticket in page.items
        ],
        "next_cursor": page.next_cursor,
    }
