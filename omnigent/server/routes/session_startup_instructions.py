"""The runner-only routes that give a launching native session its instructions.

The runner fetches the text and a digest of it, then confirms the digest once its
launch includes the text; only the confirmation records it as delivered, so a lost
answer or confirmation costs a repeat with the next message, never the text. Only the
session's own runner may call either route: the request names its source session and
carries that session's runner tunnel token, checked before anything else, so other
callers learn nothing, not even whether any provider is registered. The answer holds
the session's update nonce, so it never goes to a client, and nothing here logs it.
"""

from __future__ import annotations

import asyncio
from typing import Annotated

from fastapi import APIRouter, Request
from pydantic import BaseModel, StringConstraints

from omnigent.entities import Conversation
from omnigent.runtime.instructions_notice import (
    STARTUP_INSTRUCTIONS_CONFIRM_PATH,
    STARTUP_INSTRUCTIONS_PATH,
)
from omnigent.server.auth import RESERVED_USER_LOCAL, AuthProvider
from omnigent.server.routes._agent_origin import require_agent_origin
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.session_instructions import (
    confirm_session_instructions,
    has_session_instructions_providers,
    startup_session_instructions,
)
from omnigent.stores import ConversationStore, PermissionStore


class StartupInstructions(BaseModel):
    """Text to add to the session's launch instructions, or ``None`` for nothing."""

    instructions: str | None = None
    #: Confirm this once the launch includes the text.
    digest: str | None = None


class StartupConfirmation(BaseModel):
    digest: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class StartupConfirmed(BaseModel):
    recorded: bool


def create_session_startup_instructions_router(
    *,
    auth_provider: AuthProvider | None,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
) -> APIRouter:
    """Build the router; mount it with ``prefix="/v1"``."""
    router = APIRouter()

    def source_session(request: Request) -> Conversation | None:
        """The calling runner's session, once it's checked; ``None`` with no provider."""
        user_id = require_user(request, auth_provider)
        session_id = require_agent_origin(
            request,
            action="Startup instructions",
            owner=user_id if user_id is not None else RESERVED_USER_LOCAL,
            auth_provider=auth_provider,
            conversation_store=conversation_store,
            permission_store=permission_store,
            required=True,
        )
        if session_id is None or not has_session_instructions_providers():
            return None
        return conversation_store.get_conversation(session_id)

    def answer(request: Request) -> StartupInstructions:
        conversation = source_session(request)
        launch = (
            startup_session_instructions(conversation_store, conversation)
            if conversation is not None
            else None
        )
        if launch is None:
            return StartupInstructions()
        return StartupInstructions(instructions=launch.text, digest=launch.digest)

    def confirm(request: Request, digest: str) -> StartupConfirmed:
        conversation = source_session(request)
        return StartupConfirmed(
            recorded=conversation is not None
            and confirm_session_instructions(conversation_store, conversation, digest)
        )

    # Called only by a session's runner, so hidden from the public API reference.
    @router.post(STARTUP_INSTRUCTIONS_PATH.removeprefix("/v1"), include_in_schema=False)
    async def startup_instructions(request: Request) -> StartupInstructions:
        return await asyncio.to_thread(answer, request)

    @router.post(STARTUP_INSTRUCTIONS_CONFIRM_PATH.removeprefix("/v1"), include_in_schema=False)
    async def confirm_startup_instructions(
        request: Request, body: StartupConfirmation
    ) -> StartupConfirmed:
        return await asyncio.to_thread(confirm, request, body.digest)

    return router
