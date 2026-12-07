"""Otto's agent routes for what it tells the person: ``tell_person`` and ``assistant_propose``.

Both serve Otto's own session only (see :mod:`._assistant_authority`). ``tell_person`` writes
one assistant message in that session and marks the mail it answers as told, through the
mailbox when the mailbox is installed. ``assistant_propose`` returns a validated card and writes
nothing. A card's person-only action comes back with its project and ticket as the person reads
them.
"""

from __future__ import annotations

import asyncio
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, Request

from omnigent.entities.conversation import ConversationItem
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runtime import session_stream
from omnigent.server.assistant_card_actions import resolve_card_action
from omnigent.server.assistant_messages import (
    TellRef,
    TellSuggestion,
    tell_item,
    validate_card,
    validate_tell,
    validate_tell_suggestions,
)
from omnigent.server.assistant_metrics import record_told
from omnigent.server.auth import AuthProvider
from omnigent.server.routes._assistant_authority import (
    agent_assistant,
    assistant_feature_gate,
)
from omnigent.server.schemas import OutputItemDoneEvent
from omnigent.stores import ConversationStore, PermissionStore, ProjectStore
from omnigent.stores.project_ticket_store import ProjectTicketStore


def _write_message(
    conversations: ConversationStore,
    session_id: str,
    text: str,
    refs: list[TellRef],
    suggestions: list[TellSuggestion],
) -> ConversationItem:
    persisted = conversations.append(session_id, [tell_item(text, refs, suggestions)])[0]
    event = OutputItemDoneEvent(type="response.output_item.done", item=persisted.to_api_dict())
    session_stream.publish(session_id, event.model_dump())
    return persisted


async def _mark_told(request: Request, owner: str, refs: list[TellRef]) -> int:
    """Mark the mail the references name as told. Returns the rows marked; 0 without a mailbox."""
    seqs = sorted({ref.mail_seq for ref in refs if ref.mail_seq is not None})
    mailbox = getattr(request.app.state, "assistant_mailbox", None)
    if mailbox is None or not seqs:
        return 0
    marked: int = await mailbox.mark_told(owner, seqs)
    return marked


def create_assistant_messages_router(
    *,
    conversations: ConversationStore,
    permissions: PermissionStore | None,
    auth_provider: AuthProvider | None,
    project_store: ProjectStore | None = None,
    ticket_store: ProjectTicketStore | None = None,
) -> APIRouter:
    """Build Otto's message and card routes (mounted under ``/v1``).

    :param conversations: Appends Otto's messages to its own session.
    :param permissions: Session permissions; ``None`` when sign-in is off.
    :param auth_provider: Auth provider; ``None`` when auth is off.
    :param project_store: Reads the project a card's action names; without it, and
        *ticket_store*, a card can't carry one.
    :param ticket_store: Reads the feature-board ticket a card's action names.
    """
    router = APIRouter(dependencies=[Depends(assistant_feature_gate)])

    @router.post("/assistant/agent/tell")
    async def tell_person(request: Request, body: Annotated[Any, Body()]) -> dict[str, Any]:
        _, owner, source = await agent_assistant(
            request,
            "Telling the person",
            auth_provider=auth_provider,
            conversations=conversations,
            permissions=permissions,
        )
        text, refs = validate_tell(body)
        suggestions = validate_tell_suggestions(body)
        item = await asyncio.to_thread(
            _write_message, conversations, source, text, refs, suggestions
        )
        marked = await _mark_told(request, owner, refs)
        await asyncio.to_thread(record_told, request.app, conversations, owner, source)
        return {"object": "assistant.told", "item_id": item.id, "marked": marked}

    @router.post("/assistant/agent/propose")
    async def propose(request: Request, body: Annotated[Any, Body()]) -> dict[str, Any]:
        user_id, _, _ = await agent_assistant(
            request,
            "Proposing a card",
            auth_provider=auth_provider,
            conversations=conversations,
            permissions=permissions,
        )
        card = validate_card(body)
        action = card["do"]
        if action is not None:
            if project_store is None or ticket_store is None:
                raise OmnigentError(
                    "This server has no projects, so a card can't carry an action",
                    code=ErrorCode.CONFLICT,
                )
            card["do"] = await asyncio.to_thread(
                resolve_card_action,
                action,
                user_id=user_id,
                project_store=project_store,
                ticket_store=ticket_store,
                factory=getattr(request.app.state, "factory", None),
            )
        return {"object": "assistant.card", **card}

    return router
