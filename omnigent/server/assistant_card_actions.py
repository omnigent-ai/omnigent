"""What a "you do it" card's action touches, read with the person's own access.

Otto only drafts the action. The card shows the project and ticket the person's own request will
change, as the person can read them, so it never shows a name Otto made up. Otto names projects it
can't use for writes too: a sign-off on a shared project is the person's to give.
"""

from __future__ import annotations

from typing import Any

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory import tickets as factory_tickets
from omnigent.factory.runtime import FactoryRuntime
from omnigent.server.assistant_project_reads import ReadProject, resolve_project
from omnigent.server.needs_you import BOARD_FACTORY
from omnigent.server.project_landing import APPROVED_LABEL
from omnigent.server.project_links import ticket_web_path
from omnigent.stores import ProjectStore
from omnigent.stores.project_ticket_store import ProjectTicketStore

# The most of a ticket's open question a sign-off card shows.
ASK_MAX_CHARS = 500


def resolve_card_action(
    action: dict[str, str],
    *,
    user_id: str | None,
    project_store: ProjectStore,
    ticket_store: ProjectTicketStore,
    factory: FactoryRuntime | None,
) -> dict[str, Any]:
    """The validated *action* with its project and ticket as the person reads them.

    :param action: A :func:`~omnigent.server.assistant_messages.validate_card_action` result.
    :param user_id: The person whose Otto proposes the card.
    :returns: The action, its ``project`` as ``{id, name, board}`` and, for a ticket action, its
        ``ticket`` as ``{id, title, number, href}``. A sign-off's ticket also has its open
        ``ask`` and the ``approved`` commit, each ``None`` when the ticket has none.
    :raises OmnigentError: ``NOT_FOUND`` for a project or ticket the person can't read;
        ``FORBIDDEN`` or ``CONFLICT`` when the person can't turn Factory on for the project.
    """
    read = resolve_project(
        action["project"], user_id=user_id, project_store=project_store, factory=factory
    )
    resolved: dict[str, Any] = {
        **action,
        "project": {"id": read.project.id, "name": read.project.name, "board": read.board},
    }
    if action["action"] == "factory_on":
        _check_factory_on(read, factory)
        return resolved
    ticket = _read_ticket(read, action["ticket"], ticket_store=ticket_store, factory=factory)
    number = ticket.get("number")
    resolved["ticket"] = {
        "id": str(ticket["id"]),
        "title": str(ticket.get("title") or ""),
        "number": number if isinstance(number, int) and not isinstance(number, bool) else None,
        "href": ticket_web_path(read.project.id, str(ticket["id"])),
    }
    if action["action"] == "sign_off":
        resolved["ticket"]["ask"] = _open_question(ticket)
        resolved["ticket"]["approved"] = _label_value(ticket, APPROVED_LABEL)
    return resolved


def _open_question(ticket: dict[str, Any]) -> str | None:
    """What the ticket's open ask asks: a feature board's ``waiting_on``, Factory's ``ask``."""
    ask = ticket.get("waiting_on") or ticket.get("ask")
    question = ask.get("question") if isinstance(ask, dict) else None
    if not isinstance(question, str):
        return None
    return question.strip()[:ASK_MAX_CHARS] or None


def _label_value(ticket: dict[str, Any], key: str) -> str | None:
    for label in ticket.get("labels") or []:
        if isinstance(label, dict) and label.get("key") == key:
            value = label.get("value")
            if not isinstance(value, str):
                return None
            return value.strip() or None
    return None


def _check_factory_on(read: ReadProject, factory: FactoryRuntime | None) -> None:
    if factory is None or not factory.enabled_for(read.project.user_id):
        raise OmnigentError("Factory isn't available for this project", code=ErrorCode.CONFLICT)
    if not read.owned:
        raise OmnigentError(
            "Only the project's owner can turn Factory on", code=ErrorCode.FORBIDDEN
        )
    if read.board == BOARD_FACTORY:
        raise OmnigentError("Factory is already on for this project", code=ErrorCode.CONFLICT)


def _read_ticket(
    read: ReadProject,
    ticket_id: str,
    *,
    ticket_store: ProjectTicketStore,
    factory: FactoryRuntime | None,
) -> dict[str, Any]:
    if read.factory_caller is not None and factory is not None:
        return factory_tickets.get_ticket(factory, read.factory_caller, ticket_id)
    ticket: dict[str, Any] = ticket_store.get(read.project.id, ticket_id, user_id=read.user_id)
    return ticket
