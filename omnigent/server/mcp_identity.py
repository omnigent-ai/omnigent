"""Resolve MCP policy attribution without changing credential ownership."""

import asyncio

from fastapi import Request

from omnigent.entities import Conversation
from omnigent.entities.conversation import MessageData
from omnigent.factory.notifications import LEVEL_CAP_ACTOR_KEY
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from omnigent.server.auth import LEVEL_EDIT
from omnigent.server.permissions import check_session_access
from omnigent.server.routes._sessions.common import (
    _TURN_ACTOR_LABEL,
    _TURN_LEVEL_CAP_LABEL,
    _session_active_response_cache,
    _session_response_opener_cache,
)
from omnigent.server.routes._sessions.helpers import _build_actor
from omnigent.stores import ConversationStore
from omnigent.stores.permission_store import PermissionStore


def runner_authorized(
    request: Request, conversation: Conversation, *, bound_only: bool = False
) -> bool:
    """Check the session's runner binding, allowing server tokens unless bound_only is set."""
    token = (request.headers.get(RUNNER_TUNNEL_TOKEN_HEADER) or "").strip()
    allowed = getattr(request.app.state, "runner_tunnel_tokens", None)
    return bool(token) and (
        token_bound_runner_id(token) == conversation.runner_id
        or (not bound_only and allowed is not None and token in allowed)
    )


def mcp_policy_actor(
    request: Request, conversation: Conversation, caller: str | None
) -> dict[str, str] | None:
    """Use the recorded turn actor, and the session's level cap, only for a
    server-authorized runner. The cap is passed as written, so the tools refuse one they
    can't read."""
    if runner_authorized(request, conversation):
        actor = _build_actor(conversation.labels.get(_TURN_ACTOR_LABEL) or caller)
        cap = conversation.labels.get(_TURN_LEVEL_CAP_LABEL)
        if cap is not None:
            actor = {**(actor or {}), LEVEL_CAP_ACTOR_KEY: cap}
        return actor
    return _build_actor(caller)


async def mcp_turn_opener_actor(
    request: Request,
    conversation: Conversation,
    actor: dict[str, str] | None,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
    *,
    authorized_caller: str | None,
    ancestry: dict[str, Conversation | None] | None = None,
) -> dict[str, str] | None:
    """Prefer a verified runner turn's opening author, preserving the fallback actor."""
    turn_id = request.headers.get("X-Omnigent-Turn-Id")
    item_id = request.headers.get("X-Omnigent-Turn-Item-Id")

    def opener_is_active() -> bool:
        return _session_active_response_cache.get(conversation.id) == turn_id and (
            _session_response_opener_cache.get(conversation.id) == (turn_id, item_id)
        )

    if not (
        turn_id and item_id and runner_authorized(request, conversation) and opener_is_active()
    ):
        return actor
    item = await asyncio.to_thread(conversation_store.get_item, conversation.id, item_id)
    if not (
        item is not None
        and item.type == "message"
        and isinstance(item.data, MessageData)
        and item.data.role == "user"
        and item.created_by
        and opener_is_active()
    ):
        return actor
    author_allowed = (
        item.created_by == authorized_caller
        or permission_store is None
        or await asyncio.to_thread(
            check_session_access,
            item.created_by,
            conversation.id,
            LEVEL_EDIT,
            permission_store,
            conversation_store,
            conversation=conversation,
            ancestry=ancestry,
        )
    )
    if author_allowed and opener_is_active():
        return {**(actor or {}), "run_as": item.created_by}
    return actor
