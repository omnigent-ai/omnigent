"""What each person has read on a Factory board."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Literal

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.access import FactoryCaller
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.seen import SeenState
from omnigent.factory.ticket_store import TICKET_PAGE_MAX, OwnerSelection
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


def _read_view(ticket_id: str, last: int, updated_at: int, state: SeenState) -> dict[str, Any]:
    marker = state.seen.get(ticket_id)
    return {
        "ticket_id": ticket_id,
        "last_position": last,
        "seen_position": marker[0] if marker is not None else None,
        "unread": not state.is_read(ticket_id, last, updated_at),
    }


def read_state(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    *,
    stage_id: str | None = None,
    priority: Sequence[int] | None = None,
    order: Literal["newest", "priority"] = "newest",
    needs: str | None = None,
    owner: OwnerSelection = None,
    kind: str | None = None,
    after: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """What the caller has read of one page in the requested board order."""
    _require_reader(caller)
    if priority is not None or order == "priority":
        from omnigent.factory import tickets

        listing = tickets.list_tickets(
            factory,
            caller,
            stage_id=stage_id,
            priority=priority,
            order=order,
            needs=needs,
            owner=owner,
            kind=kind,
            after=after,
            limit=limit,
        )
        state = factory.seen.get(_reader(caller), caller.project.id)
        return {
            "data": [
                _read_view(row["id"], row["last_position"], row["updated_at"], state)
                for row in listing["data"]
            ],
            "next_cursor": listing["next_cursor"],
        }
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
        "data": [
            _read_view(ticket.id, ticket.next_event_position - 1, ticket.updated_at, state)
            for ticket in page.items
        ],
        "next_cursor": page.next_cursor,
    }
