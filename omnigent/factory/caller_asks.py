"""The open Factory asks routed to one person, read from each project's newest tickets.

Labels are encrypted, so no index finds ``needs-human``. The read is bounded instead:
up to :data:`ASK_PROJECTS_MAX` Factory projects, and each one's newest
:data:`ASK_SCAN_MAX` tickets. An ask on an older ticket isn't found, and the result
says so through ``complete``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from omnigent.entities import Project
from omnigent.errors import OmnigentError
from omnigent.factory.access import project_access
from omnigent.factory.asks import ASK_EVENT, Ask, needs_human, open_ask
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.ticket_store import TICKET_PAGE_MAX, Ticket
from omnigent.server.auth import LEVEL_READ

#: Most Factory projects one read checks.
ASK_PROJECTS_MAX = 50
#: Newest tickets one project's read checks.
ASK_SCAN_MAX = 500


@dataclass(frozen=True)
class CallerAsk:
    """An open ask routed to the caller, with its ticket and project."""

    project: Project
    ticket: Ticket
    ask: Ask


@dataclass(frozen=True)
class CallerAsks:
    """The asks a read found, and whether every bound left everything in view.

    :param complete: False when a project or ticket bound cut the read short.
    """

    asks: list[CallerAsk]
    complete: bool


def caller_asks(
    factory: FactoryRuntime, user_id: str | None, projects: Sequence[Project]
) -> CallerAsks:
    """The open asks *user_id* is routed to among *projects*, newest tickets only.

    Projects where Factory is off, or the caller has no access, are skipped.
    """
    found: list[CallerAsk] = []
    complete = len(projects) <= ASK_PROJECTS_MAX
    for candidate in projects[:ASK_PROJECTS_MAX]:
        try:
            project = project_access(factory, candidate.id, user_id, min_level=LEVEL_READ).project
        except OmnigentError:
            continue
        tickets, scanned_all = _newest_tickets(factory, project.id)
        complete = complete and scanned_all
        for ticket in tickets:
            if needs_human(ticket.labels) is None:
                continue
            latest = factory.tickets.latest_event(project.id, ticket.id, ASK_EVENT)
            ask = open_ask(
                ticket.labels, latest, requested_by=ticket.requested_by, owner=project.user_id
            )
            if ask is not None and user_id in ask.responders:
                found.append(CallerAsk(project, ticket, ask))
    return CallerAsks(found, complete)


def _newest_tickets(factory: FactoryRuntime, project_id: str) -> tuple[list[Ticket], bool]:
    """Up to :data:`ASK_SCAN_MAX` of a project's newest tickets, and whether that's all."""
    tickets: list[Ticket] = []
    cursor: str | None = None
    while len(tickets) < ASK_SCAN_MAX:
        page = factory.tickets.list_tickets(
            project_id,
            after=cursor,
            limit=min(TICKET_PAGE_MAX, ASK_SCAN_MAX - len(tickets)),
        )
        tickets.extend(page.items)
        cursor = page.next_cursor
        if cursor is None:
            return tickets, True
    return tickets, False
