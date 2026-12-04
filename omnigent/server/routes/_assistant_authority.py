"""Who may call Otto's routes: the person, or Otto's own agent acting for that person.

Person routes refuse agent-origin calls. Agent routes verify the calling session through
``require_agent_origin`` and then require it to be the owner's current Otto session, so a
tool group that merely offers the tools grants nothing on the server.
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import Request

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.assistant_sessions import (
    AssistantSessions,
    assistant_owner_id,
    assistant_sessions,
)
from omnigent.server.assistant_settings import owner_key
from omnigent.server.auth import AuthProvider
from omnigent.server.feature_flags import Feature
from omnigent.server.routes._agent_origin import require_agent_origin
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.routes.scheduled_task_permissions import request_from_agent
from omnigent.stores import ConversationStore, PermissionStore


def assistant_feature_enabled(app: Any) -> bool:
    """Whether Otto's routes are on: the ``assistant`` feature flag, off by default."""
    features = getattr(app.state, "feature_flags", None)
    return features is not None and features.enabled(Feature.ASSISTANT)


def assistant_feature_gate(request: Request) -> None:
    """Answer 404 for Otto's routes while Otto's feature flag is off."""
    if not assistant_feature_enabled(request.app):
        raise OmnigentError("Not found", code=ErrorCode.NOT_FOUND)


def person_owner(request: Request, auth_provider: AuthProvider | None) -> tuple[str | None, str]:
    """``(user_id, owner)`` of a person's call. Refuses a call a runner made for an agent.

    :raises OmnigentError: ``FORBIDDEN`` for an agent-origin call.
    """
    if request_from_agent(request):
        raise OmnigentError(
            "Otto's settings are for the person; agents cannot change them",
            code=ErrorCode.FORBIDDEN,
        )
    user_id = require_user(request, auth_provider)
    return user_id, assistant_owner_id(auth_provider, user_id)


async def agent_assistant(
    request: Request,
    action: str,
    *,
    auth_provider: AuthProvider | None,
    conversations: ConversationStore,
    permissions: PermissionStore | None,
) -> tuple[str | None, str, str]:
    """``(user_id, owner, source_session_id)`` of an Otto agent's call.

    The calling session must verify through its runner and be the owner's current Otto session.

    :raises OmnigentError: ``FORBIDDEN`` when the caller isn't Otto acting for its owner.
    """
    user_id = require_user(request, auth_provider)
    # Otto's profile, label and settings use the canonical owner; the runner check
    # compares the session's own owner grant, so it takes the caller's id as given.
    owner = assistant_owner_id(auth_provider, user_id)
    sessions: AssistantSessions = assistant_sessions(request.app)
    source = await asyncio.to_thread(
        require_agent_origin,
        request,
        action=action,
        owner=owner_key(user_id),
        auth_provider=auth_provider,
        conversation_store=conversations,
        permission_store=permissions,
        required=True,
    )
    assert source is not None
    if await asyncio.to_thread(sessions.owner_of, source) != owner:
        raise OmnigentError(f"{action} is only for your assistant, Otto", code=ErrorCode.FORBIDDEN)
    return user_id, owner, source
