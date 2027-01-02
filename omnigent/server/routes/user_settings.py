"""Per-user settings the server applies on the caller's behalf (``/v1/settings``)."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Request

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.server.auth import AuthProvider
from omnigent.server.feature_flags import Feature
from omnigent.server.mcp_identity import runner_authorized
from omnigent.server.owner_system_prompt import AGENT_SYSTEM_PROMPT_REFUSAL
from omnigent.server.permissions import session_memory_owner_id
from omnigent.server.routes._agent_origin import is_agent_connection
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.routes.memory import _MemoryPreferenceRoute
from omnigent.server.schemas import (
    CodingAgentModeSettings,
    DefaultSystemPromptRequest,
    DefaultSystemPromptResponse,
    ManagedMemorySettings,
    SessionTitleInstructionsRequest,
    SessionTitleInstructionsResponse,
)
from omnigent.server.server_config import SESSION_TITLE_INSTRUCTIONS_MAX_CHARS
from omnigent.stores.conversation_store import ConversationStore
from omnigent.stores.permission_store import PermissionStore
from omnigent.stores.user_settings_store import (
    SYSTEM_PROMPT_MAX_CHARS,
    CodingAgentMode,
    UserSettingsStore,
)


def create_user_settings_router(
    store: UserSettingsStore,
    auth_provider: AuthProvider | None = None,
    *,
    conversation_store: ConversationStore | None = None,
    permission_store: PermissionStore | None = None,
) -> APIRouter:
    """Build the caller-scoped settings router.

    :param store: Where the settings persist.
    :param auth_provider: Identifies the caller; ``None`` is single-user mode.
    :param conversation_store: Validates the runner binding for launch-time reads.
    :param permission_store: Resolves the session owner on multi-user servers.
    :returns: A configured :class:`APIRouter`.
    """
    router = APIRouter()
    memory_router = APIRouter(route_class=_MemoryPreferenceRoute)

    def read_memory_choice(request: Request) -> bool:
        source = (request.headers.get(ORCHESTRATION_SOURCE_HEADER) or "").strip()
        if source and permission_store is not None:
            # A bound runner may have no user credential, or one for a different user.
            if conversation_store is None:
                raise OmnigentError("Session lookup unavailable", code=ErrorCode.FORBIDDEN)
            session = conversation_store.get_conversation(source)
            if session is None or not runner_authorized(request, session, bound_only=True):
                raise OmnigentError("Session runner required", code=ErrorCode.FORBIDDEN)
            owner = session_memory_owner_id(conversation_store, session)
            if not owner.complete or owner.user_id is None:
                raise OmnigentError("Session owner unavailable", code=ErrorCode.FORBIDDEN)
            user_id = owner.user_id
        else:
            user_id = require_user(request, auth_provider)
        if source:
            return store.get_managed_memory_enabled(user_id=user_id, strict=True)
        return store.get_managed_memory_enabled(user_id=user_id)

    @memory_router.get("/settings/managed-memory", response_model=ManagedMemorySettings)
    async def get_managed_memory(request: Request) -> ManagedMemorySettings:
        enabled = await asyncio.to_thread(read_memory_choice, request)
        return ManagedMemorySettings(enabled=enabled)

    @memory_router.put("/settings/managed-memory", response_model=ManagedMemorySettings)
    async def save_managed_memory(
        request: Request, body: ManagedMemorySettings
    ) -> ManagedMemorySettings:
        user_id = require_user(request, auth_provider)
        enabled = await asyncio.to_thread(
            store.save_managed_memory_enabled, body.enabled, user_id=user_id
        )
        return ManagedMemorySettings(enabled=enabled)

    router.include_router(memory_router)

    def settle_coding_agent_mode(user_id: str | None, new_users_on_sdk: bool) -> CodingAgentMode:
        saved = store.get_coding_agent_mode(user_id=user_id)
        if saved is not None:
            return saved
        if not new_users_on_sdk:
            return "terminal"
        if permission_store is not None and user_id is not None:
            existing = bool(permission_store.list_for_user(user_id, limit=1))
        else:
            existing = conversation_store is not None and bool(
                conversation_store.list_conversations(limit=1, include_archived=True).data
            )
        return store.settle_coding_agent_mode("terminal" if existing else "sdk", user_id=user_id)

    @router.get("/settings/coding-agent-mode", response_model=CodingAgentModeSettings)
    async def get_coding_agent_mode(request: Request) -> CodingAgentModeSettings:
        """Read the caller's coding agent mode, settling it on first read."""
        user_id = require_user(request, auth_provider)
        new_users_on_sdk = request.app.state.feature_flags.enabled_for(
            Feature.SDK_CODING_AGENTS_FOR_NEW_USERS, user_id
        )
        mode = await asyncio.to_thread(settle_coding_agent_mode, user_id, new_users_on_sdk)
        return CodingAgentModeSettings(mode=mode)

    @router.put("/settings/coding-agent-mode", response_model=CodingAgentModeSettings)
    async def save_coding_agent_mode(
        request: Request, body: CodingAgentModeSettings
    ) -> CodingAgentModeSettings:
        """Save the caller's coding agent mode."""
        user_id = require_user(request, auth_provider)
        mode = await asyncio.to_thread(store.save_coding_agent_mode, body.mode, user_id=user_id)
        return CodingAgentModeSettings(mode=mode)

    @router.get(
        "/settings/session-title-instructions",
        response_model=SessionTitleInstructionsResponse,
    )
    async def get_session_title_instructions(
        request: Request,
    ) -> SessionTitleInstructionsResponse:
        """Read the caller's own title instructions."""
        user_id = require_user(request, auth_provider)
        instructions = await asyncio.to_thread(
            store.get_session_title_instructions, user_id=user_id
        )
        return SessionTitleInstructionsResponse(
            instructions=instructions, max_chars=SESSION_TITLE_INSTRUCTIONS_MAX_CHARS
        )

    @router.put(
        "/settings/session-title-instructions",
        response_model=SessionTitleInstructionsResponse,
    )
    async def save_session_title_instructions(
        request: Request, body: SessionTitleInstructionsRequest
    ) -> SessionTitleInstructionsResponse:
        """Save or clear the caller's title instructions."""
        user_id = require_user(request, auth_provider)
        try:
            instructions = await asyncio.to_thread(
                store.save_session_title_instructions, body.instructions, user_id=user_id
            )
        except ValueError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
        return SessionTitleInstructionsResponse(
            instructions=instructions, max_chars=SESSION_TITLE_INSTRUCTIONS_MAX_CHARS
        )

    @router.get(
        "/settings/default-system-prompt",
        response_model=DefaultSystemPromptResponse,
    )
    async def get_default_system_prompt(request: Request) -> DefaultSystemPromptResponse:
        """Read the caller's own default system prompt."""
        user_id = require_user(request, auth_provider)
        instructions = await asyncio.to_thread(store.get_default_system_prompt, user_id=user_id)
        return DefaultSystemPromptResponse(
            instructions=instructions, max_chars=SYSTEM_PROMPT_MAX_CHARS
        )

    @router.put(
        "/settings/default-system-prompt",
        response_model=DefaultSystemPromptResponse,
    )
    async def save_default_system_prompt(
        request: Request, body: DefaultSystemPromptRequest
    ) -> DefaultSystemPromptResponse:
        """Save or clear the caller's default system prompt; an agent may not change it."""
        if is_agent_connection(request):
            raise OmnigentError(AGENT_SYSTEM_PROMPT_REFUSAL, code=ErrorCode.FORBIDDEN)
        user_id = require_user(request, auth_provider)
        try:
            instructions = await asyncio.to_thread(
                store.save_default_system_prompt, body.instructions, user_id=user_id
            )
        except ValueError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
        return DefaultSystemPromptResponse(
            instructions=instructions, max_chars=SYSTEM_PROMPT_MAX_CHARS
        )

    return router
