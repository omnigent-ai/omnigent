"""``GET /v1/assistant/needs-you``: what needs the caller's action, across both board kinds.

Returns ``{"items": [...], "has_more": bool}``: one cursor-free page in Needs you order,
capped by ``limit`` (default 50, at most 100). ``has_more`` is true when items past the cap
were left out. Each item's ``id`` stays the same while its ask, prompt or session does.
"""

from __future__ import annotations

import asyncio
from typing import Annotated, Any

from fastapi import APIRouter, Query, Request

from omnigent.db.utils import now_epoch
from omnigent.server.assistant_metrics import assistant_metrics
from omnigent.server.assistant_needs_you import owner_needs_you
from omnigent.server.assistant_sessions import assistant_owner_id
from omnigent.server.auth import AuthProvider
from omnigent.server.needs_you import NEEDS_YOU_LIMIT_DEFAULT, NEEDS_YOU_LIMIT_MAX
from omnigent.server.routes._auth_helpers import require_user
from omnigent.stores import ConversationStore, ProjectStore
from omnigent.stores.assistant_profile_store import AssistantProfileStore
from omnigent.stores.project_ticket_store import ProjectTicketStore


def create_needs_you_router(
    project_store: ProjectStore,
    ticket_store: ProjectTicketStore,
    conversation_store: ConversationStore,
    *,
    auth_provider: AuthProvider | None = None,
    profiles: AssistantProfileStore | None = None,
) -> APIRouter:
    """``GET /v1/assistant/needs-you``, with the person's flags in and their snoozes out.

    :param profiles: The per-person settings holding flags and snoozes; ``None`` shows the
        sources alone.
    """
    router = APIRouter(prefix="/assistant")

    @router.get("/needs-you")
    async def get_needs_you(
        request: Request,
        limit: Annotated[int, Query(ge=1, le=NEEDS_YOU_LIMIT_MAX)] = NEEDS_YOU_LIMIT_DEFAULT,
    ) -> dict[str, Any]:
        user_id = require_user(request, auth_provider)
        page = await asyncio.to_thread(
            owner_needs_you,
            user_id,
            owner=assistant_owner_id(auth_provider, user_id),
            project_store=project_store,
            ticket_store=ticket_store,
            conversation_store=conversation_store,
            factory=getattr(request.app.state, "factory", None),
            profiles=profiles,
            limit=limit,
            now=now_epoch(),
            assistant_mail=getattr(
                getattr(request.app.state, "assistant_mailbox", None), "store", None
            ),
            metrics=assistant_metrics(request.app),
        )
        return page.view()

    return router
