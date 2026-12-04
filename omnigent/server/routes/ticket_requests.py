"""``GET /v1/inbox/ticket-requests``: project tickets waiting on the viewer's response.

``GET /v1/inbox/ticket-requests/sessions`` maps Inbox sessions to the ticket each
works on, so a card opens the ticket rather than the worker's chat.

A ticket's open ``needs-human`` ask goes to the people who must answer it (see
:func:`omnigent.server.product_approval.human_request_routing`) and leaves every
one of their Inboxes once any of them acts on the ticket or the label is removed.
On a project where Factory runs, the ask is Factory's: it goes to the people
Factory routed it to when it was raised, and its entry says ``board: "factory"`` so
the Inbox answers it through Factory's routes. Every ask entry carries ``board``.
A person cc'd with ``@name`` in a comment gets a ``reason: "cc"`` entry until they
read the ticket past that comment. A ticket people filed that nobody has picked up
gets a ``reason: "triage"`` entry for the project's owner (see
:mod:`omnigent.server.ticket_triage`).
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Annotated, Any

from fastapi import APIRouter, Query, Request

from omnigent.entities import Project
from omnigent.errors import OmnigentError
from omnigent.factory.asks import QUESTION
from omnigent.factory.caller_asks import CallerAsk, caller_asks
from omnigent.factory.project_settings import factory_settings
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.stages import project_stages
from omnigent.server import ticket_triage
from omnigent.server.auth import AuthProvider
from omnigent.server.needs_you import factory_running_ids
from omnigent.server.routes._auth_helpers import require_user
from omnigent.stores import ProjectStore
from omnigent.stores.project_ticket_store import HUMAN_REQUEST_MAX, ProjectTicketStore

BOARD_FEATURE = "board"
BOARD_FACTORY = "factory"
# A Factory ask's reason as the Inbox names it; a question is the owner's kind of ask.
_FACTORY_REASONS = {"product-ok": "product-ok", "risk-ok": "risk-ok"}


def _factory_stage(project: Project, stage_id: str) -> dict[str, str]:
    """The ticket's stage on its Factory board, by id and name."""
    try:
        stages = project_stages(factory_settings(project.config)).stages
    except OmnigentError:
        # A stored stage document that no longer validates: show the stage's id.
        stages = []
    name = next((stage.name for stage in stages if stage.id == stage_id), stage_id)
    return {"id": stage_id, "name": name}


def factory_ticket_request(found: CallerAsk) -> dict[str, Any]:
    """An open Factory ask, as the Inbox lists a ticket request, answered on Factory."""
    ask, ticket, project = found.ask, found.ticket, found.project
    return {
        "project_id": project.id,
        "project_name": project.name,
        "ticket_id": ticket.id,
        "title": ticket.title,
        "stage": _factory_stage(project, ticket.stage_id),
        "reason": _FACTORY_REASONS.get(ask.reason, "owner"),
        "ask_kind": "question" if ask.reason == QUESTION else "sign-off",
        "responders": sorted(ask.responders),
        "ask_position": ask.position,
        "raised_at": ask.raised_at if ask.raised_at is not None else ticket.updated_at,
        "raised_by_session_id": ask.raised_by_session_id,
        "raised_by_user_id": ask.asker,
        "question": ask.question,
        "board": BOARD_FACTORY,
    }


def _factory_projects(
    project_store: ProjectStore | None, factory: FactoryRuntime | None, user_id: str | None
) -> list[Project]:
    """The caller's projects where Factory runs now, by the server's own predicate."""
    if project_store is None or factory is None or not factory.may_be_enabled():
        return []
    projects = {project.id: project for project in project_store.list(user_id=user_id)}
    running = factory_running_ids(projects, factory)
    return [project for project_id, project in projects.items() if project_id in running]


def create_ticket_requests_router(
    store: ProjectTicketStore,
    *,
    auth_provider: AuthProvider | None = None,
    project_store: ProjectStore | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/inbox/ticket-requests")

    @router.get("")
    async def list_ticket_requests(request: Request) -> dict[str, Any]:
        user_id = require_user(request, auth_provider)
        cutoff = ticket_triage.inbox_cutoff()
        factory = getattr(request.app.state, "factory", None)
        running = await asyncio.to_thread(_factory_projects, project_store, factory, user_id)

        def triage() -> list[dict[str, Any]]:
            if cutoff is None:
                return []
            return store.triage_requests(user_id=user_id, before=cutoff)

        def factory_asks() -> tuple[list[dict[str, Any]], bool]:
            if not running:
                return [], True
            assert factory is not None
            scan = caller_asks(factory, user_id, running)
            return [factory_ticket_request(found) for found in scan.asks], scan.complete

        board_asks, cc, answered, untriaged, (on_factory, factory_complete) = await asyncio.gather(
            # A Factory project's asks are Factory's, routed as Factory recorded them.
            asyncio.to_thread(
                store.human_requests,
                user_id=user_id,
                exclude_project_ids=[project.id for project in running],
            ),
            asyncio.to_thread(store.ticket_cc, user_id=user_id),
            asyncio.to_thread(store.recent_answers, user_id=user_id),
            asyncio.to_thread(triage),
            asyncio.to_thread(factory_asks),
        )
        asks = _merged_asks(board_asks, on_factory, factory_complete)
        # A cc is informational (reason "cc") and sorts in with the asks by time; a
        # ticket that also asks the viewer shows once, as the ask. So does one the viewer
        # answered and that asks them again. An untriaged ticket (never one with an ask)
        # shows once, as triage.
        asked = {(item["project_id"], item["ticket_id"]) for item in asks["data"]}
        listed = asked | {(item["project_id"], item["ticket_id"]) for item in untriaged}
        cc = [item for item in cc if (item["project_id"], item["ticket_id"]) not in listed]
        answered = [
            item for item in answered if (item["project_id"], item["ticket_id"]) not in asked
        ]
        # Open asks, triage and cc's take the cap first, so answered entries never push
        # them out.
        open_items = sorted(
            [*asks["data"], *untriaged, *cc], key=lambda item: item["raised_at"], reverse=True
        )
        data = [*open_items[:HUMAN_REQUEST_MAX], *answered]
        return {
            **asks,
            "data": data,
            "has_more": asks["has_more"] or len(open_items) > HUMAN_REQUEST_MAX,
        }

    @router.get("/sessions")
    async def list_session_tickets(
        request: Request,
        session_id: Annotated[list[str], Query()],
    ) -> dict[str, Any]:
        """Map Inbox sessions to the one ticket each works on, so cards can open it."""
        user_id = require_user(request, auth_provider)
        tickets = await asyncio.to_thread(store.session_tickets, session_id, user_id=user_id)
        return {"data": tickets}

    return router


def _merged_asks(
    board_asks: dict[str, Any], factory_asks: Sequence[dict[str, Any]], factory_complete: bool
) -> dict[str, Any]:
    """Both boards' asks as one page, newest first, each tagged with its board."""
    data = [{**item, "board": BOARD_FEATURE} for item in board_asks["data"]]
    data.extend(factory_asks)
    data.sort(key=lambda item: item["raised_at"], reverse=True)
    return {
        **board_asks,
        "data": data[:HUMAN_REQUEST_MAX],
        "has_more": board_asks["has_more"] or len(data) > HUMAN_REQUEST_MAX,
        "is_complete": board_asks["is_complete"] and factory_complete,
    }
