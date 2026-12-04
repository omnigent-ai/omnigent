"""Otto's agent routes for what it tells the person: ``tell_person`` and ``assistant_propose``.

Both serve Otto's own session only (see :mod:`._assistant_authority`). ``tell_person`` writes
one assistant message in that session and marks the mail it answers as told, through the
mailbox when the mailbox is installed. ``assistant_propose`` returns a validated card and writes
nothing.
"""

from __future__ import annotations

import asyncio
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, Request

from omnigent.entities.conversation import ConversationItem
from omnigent.runtime import session_stream
from omnigent.server.assistant_messages import TellRef, tell_item, validate_card, validate_tell
from omnigent.server.assistant_metrics import record_told
from omnigent.server.auth import AuthProvider
from omnigent.server.routes._assistant_authority import (
    agent_assistant,
    assistant_feature_gate,
)
from omnigent.server.schemas import OutputItemDoneEvent
from omnigent.stores import ConversationStore, PermissionStore


def _write_message(
    conversations: ConversationStore, session_id: str, text: str, refs: list[TellRef]
) -> ConversationItem:
    persisted = conversations.append(session_id, [tell_item(text, refs)])[0]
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
) -> APIRouter:
    """Build Otto's message and card routes (mounted under ``/v1``).

    :param conversations: Appends Otto's messages to its own session.
    :param permissions: Session permissions; ``None`` when sign-in is off.
    :param auth_provider: Auth provider; ``None`` when auth is off.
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
        item = await asyncio.to_thread(_write_message, conversations, source, text, refs)
        marked = await _mark_told(request, owner, refs)
        await asyncio.to_thread(record_told, request.app, conversations, owner, source)
        return {"object": "assistant.told", "item_id": item.id, "marked": marked}

    @router.post("/assistant/agent/propose")
    async def propose(request: Request, body: Annotated[Any, Body()]) -> dict[str, Any]:
        await agent_assistant(
            request,
            "Proposing a card",
            auth_provider=auth_provider,
            conversations=conversations,
            permissions=permissions,
        )
        return {"object": "assistant.card", **validate_card(body)}

    return router
