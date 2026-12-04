"""Otto's person routes: ``GET /v1/assistant`` and ``POST /v1/assistant/seen``.

Both are for the person, never an agent: an agent-origin call is refused. The first
``GET`` provisions the person's Otto session, so the page needs no separate setup.
``GET ?provision=false`` only reads, for the parts of the app that poll Otto's status
on every page: a person who has never opened Otto gets ``not_started`` and no session.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, StrictStr

from omnigent.db.utils import now_epoch
from omnigent.entities.conversation import Conversation, ConversationItem
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.assistant_metrics import AssistantMetrics, assistant_metrics
from omnigent.server.assistant_needs_you import owner_needs_you
from omnigent.server.assistant_provisioning import AssistantStart, ensure_assistant_session
from omnigent.server.assistant_sessions import ASSISTANT_TELL_ORIGIN, assistant_owner_id
from omnigent.server.auth import AuthProvider
from omnigent.server.needs_you import NEEDS_YOU_LIMIT_DEFAULT
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.routes.scheduled_task_permissions import request_from_agent
from omnigent.server.routes.sessions import SessionLiveness
from omnigent.stores import ProjectStore
from omnigent.stores.assistant_profile_store import AssistantProfileStore
from omnigent.stores.conversation_store import ConversationStore
from omnigent.stores.project_ticket_store import ProjectTicketStore
from omnigent.util.uuid import InvalidUuidError, uuid_to_bytes

# The chat's newest assistant message is found within this many pages of messages.
_UNREAD_SCAN_PAGES = 5
_UNREAD_PAGE_SIZE = 100
_PREVIEW_MAX_CHARS = 140
_WORKING_STATUSES = frozenset({"running", "waiting"})
_HOST_OFFLINE_REASON = "Otto's host is offline. Connect it, or turn on managed sandboxes."
_SESSION_MISSING_REASON = "Otto's session can't be found."

OttoState = Literal["ready", "starting", "working", "offline", "not_started"]


class AssistantStatus(BaseModel):
    """What the Otto page shows for the person.

    :param session_id: Otto's session, or ``None`` until it can start.
    :param state: ``ready``, ``starting`` (provisioning or launching), ``working``
        (a turn is running), ``offline`` (the host isn't reachable) or ``not_started``
        (a read that doesn't provision, for a person without an Otto session yet).
    :param offline_reason: A short reason when ``state`` is ``offline``.
    :param needs_you_count: Items that need the person. ``0`` until the needs-you read is served.
    :param unread: Whether Otto has posted output after the person's last-seen position.
    :param unread_item_id: The id of Otto's newest unread assistant message, in the id
        space ``POST /v1/assistant/seen`` takes; ``None`` when ``unread`` is false.
    :param unread_preview: The first line of that message, as plain text capped at 140
        characters; ``None`` when ``unread`` is false.
    :param first_run: Whether Otto's session has no messages yet.
    """

    session_id: str | None
    state: OttoState
    offline_reason: str | None
    needs_you_count: int
    unread: bool
    unread_item_id: str | None
    unread_preview: str | None
    first_run: bool


class AssistantSeen(BaseModel):
    """Body of ``POST /v1/assistant/seen``.

    :param item_id: The newest item the chat has shown.
    """

    model_config = ConfigDict(extra="forbid")

    item_id: StrictStr


def _state_for(
    conversation: Conversation, liveness: SessionLiveness
) -> tuple[OttoState, str | None]:
    if liveness.host_online is False:
        return "offline", _HOST_OFFLINE_REASON
    # A session with no host is still being bound to its sandbox, and a runner that is
    # not connected yet is launched by the next message.
    if conversation.host_id is None or not liveness.runner_online:
        return "starting", None
    if conversation.live_status in _WORKING_STATUSES:
        return "working", None
    return "ready", None


def _newest_chat_reply(
    conversations: ConversationStore, session_id: str
) -> ConversationItem | None:
    """The newest assistant message the chat shows, walking back past hidden background text.

    A background turn, started by a doorbell rather than a person, shows only what Otto
    passes to ``tell_person``. Walking newest-first, a tell is the answer. Other assistant
    text is a candidate, which a person's turn confirms and a background turn discards.
    """
    cursor: str | None = None
    candidate: ConversationItem | None = None
    for _ in range(_UNREAD_SCAN_PAGES):
        page = conversations.list_items(
            session_id,
            limit=_UNREAD_PAGE_SIZE,
            after=cursor,
            order="desc",
            type="message",
        )
        for item in page.data:
            role = getattr(item.data, "role", None)
            origin = getattr(item.data, "origin", None)
            if role == "assistant":
                if origin == ASSISTANT_TELL_ORIGIN:
                    return item
                if candidate is None:
                    candidate = item
            elif role == "user":
                if getattr(item.data, "is_meta", False) or origin is not None:
                    # A doorbell or other hidden turn: its own text is not shown.
                    candidate = None
                elif candidate is not None:
                    # A person's turn: its reply is shown.
                    return candidate
        if not page.has_more or not page.data:
            return None
        cursor = page.data[-1].id
    return None


def _first_line(item: ConversationItem) -> str:
    """The item's first non-empty text line, capped; empty when it has no text."""
    blocks = getattr(item.data, "content", None) or []
    text = "\n".join(
        block["text"]
        for block in blocks
        if isinstance(block, dict) and isinstance(block.get("text"), str)
    )
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return (lines[0] if lines else "")[:_PREVIEW_MAX_CHARS]


def _unread_item(
    conversations: ConversationStore, session_id: str, last_seen: int
) -> ConversationItem | None:
    """The chat message Otto's unread dot points at, when it sits at or after *last_seen*."""
    item = _newest_chat_reply(conversations, session_id)
    if item is None:
        return None
    # The store's boundary is the position after the item, so "at or after" is "above".
    boundary = conversations.transcript_boundary_after_item(session_id, item.id)
    if boundary is None or boundary <= last_seen:
        return None
    return item


def create_assistant_router(
    *,
    conversations: ConversationStore,
    profiles: AssistantProfileStore,
    project_store: ProjectStore | None,
    ticket_store: ProjectTicketStore | None,
    auth_provider: AuthProvider | None,
    liveness_lookup: Callable[[list[str]], dict[str, SessionLiveness]],
    offered: Callable[[], bool],
) -> APIRouter:
    """Build the Otto routes (mounted under ``/v1``).

    :param conversations: Reads Otto's session, its messages and its label.
    :param profiles: The per-person bindings and the seen position.
    :param project_store: Projects the needs-you read covers; ``None`` counts nothing.
    :param ticket_store: Tickets the needs-you read covers; ``None`` counts nothing.
    :param auth_provider: Auth provider; ``None`` when auth is off.
    :param liveness_lookup: Resolves runner and host reachability for sessions.
    :param offered: Whether the deployment offers Otto to this request; while it doesn't,
        every route answers 404 and nothing is provisioned.
    """

    def require_offered() -> None:
        if not offered():
            raise HTTPException(status_code=404, detail="not found")

    router = APIRouter(dependencies=[Depends(require_offered)])

    def _caller(request: Request) -> str | None:
        """The caller's identity, or ``None`` on a local server. Refuses agent-origin calls."""
        if request_from_agent(request):
            raise OmnigentError(
                "Otto's page is for the person; agents cannot use it", code=ErrorCode.FORBIDDEN
            )
        return require_user(request, auth_provider)

    def _no_session(state: OttoState, reason: str | None, needs_you_count: int) -> AssistantStatus:
        return AssistantStatus(
            session_id=None,
            state=state,
            offline_reason=reason,
            needs_you_count=needs_you_count,
            unread=False,
            unread_item_id=None,
            unread_preview=None,
            first_run=True,
        )

    def _needs_you_count(
        user_id: str | None,
        owner: str,
        factory: Any,
        assistant_mail: Any = None,
        metrics: AssistantMetrics | None = None,
    ) -> int:
        if project_store is None or ticket_store is None:
            return 0
        page = owner_needs_you(
            user_id,
            owner=owner,
            project_store=project_store,
            ticket_store=ticket_store,
            conversation_store=conversations,
            factory=factory,
            profiles=profiles,
            limit=NEEDS_YOU_LIMIT_DEFAULT,
            now=now_epoch(),
            assistant_mail=assistant_mail,
            metrics=metrics,
        )
        return len(page.items)

    def _status(session_id: str, owner: str, needs_you_count: int) -> AssistantStatus:
        conversation = conversations.get_conversation(session_id)
        if conversation is None:
            return _no_session("offline", _SESSION_MISSING_REASON, needs_you_count)
        state, reason = _state_for(conversation, liveness_lookup([session_id])[session_id])
        profile = profiles.get(owner)
        last_seen = profile.last_seen_position if profile is not None else 0
        unread_item = _unread_item(conversations, session_id, last_seen)
        return AssistantStatus(
            session_id=session_id,
            state=state,
            offline_reason=reason,
            needs_you_count=needs_you_count,
            unread=unread_item is not None,
            unread_item_id=unread_item.id if unread_item is not None else None,
            unread_preview=_first_line(unread_item) if unread_item is not None else None,
            first_run=not conversations.list_items(session_id, limit=1, type="message").data,
        )

    def _seen_position(owner: str, item_id: str) -> int | None:
        """The boundary after *item_id* in the owner's current Otto session, if it is there."""
        profile = profiles.get(owner)
        if profile is None or profile.session_id is None:
            return None
        try:
            uuid_to_bytes(item_id)
        except InvalidUuidError:
            return None
        return conversations.transcript_boundary_after_item(profile.session_id, item_id)

    @router.get("/assistant", response_model=AssistantStatus)
    async def read_assistant(
        request: Request,
        provision: Annotated[bool, Query()] = True,
    ) -> AssistantStatus:
        user_id = _caller(request)
        owner = assistant_owner_id(auth_provider, user_id)
        factory = getattr(request.app.state, "factory", None)
        # The mailbox's items count too: due reminders and "Otto couldn't be reached".
        mail_store = getattr(getattr(request.app.state, "assistant_mailbox", None), "store", None)
        if not provision:
            profile = await asyncio.to_thread(profiles.get, owner)
            needs_you_count = await asyncio.to_thread(
                _needs_you_count,
                user_id,
                owner,
                factory,
                mail_store,
                assistant_metrics(request.app),
            )
            if profile is None or profile.session_id is None:
                return _no_session("not_started", None, needs_you_count)
            return await asyncio.to_thread(_status, profile.session_id, owner, needs_you_count)
        start: AssistantStart = await ensure_assistant_session(
            request, owner, user_id=user_id, profiles=profiles, conversations=conversations
        )
        needs_you_count = await asyncio.to_thread(
            _needs_you_count, user_id, owner, factory, mail_store, assistant_metrics(request.app)
        )
        if start.session_id is None:
            state: OttoState = "offline" if start.offline_reason is not None else "starting"
            return _no_session(state, start.offline_reason, needs_you_count)
        return await asyncio.to_thread(_status, start.session_id, owner, needs_you_count)

    @router.post("/assistant/seen", status_code=204)
    async def mark_assistant_seen(request: Request, body: AssistantSeen) -> Response:
        owner = assistant_owner_id(auth_provider, _caller(request))
        position = await asyncio.to_thread(_seen_position, owner, body.item_id)
        if position is None:
            raise OmnigentError("That item isn't in Otto's session", code=ErrorCode.NOT_FOUND)
        await asyncio.to_thread(profiles.advance_last_seen, owner, position)
        return Response(status_code=204)

    return router
