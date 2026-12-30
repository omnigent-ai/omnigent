"""Per-user settings the server applies on the caller's behalf (``/v1/settings``)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.routing import APIRoute

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.server.auth import AuthProvider
from omnigent.server.mcp_identity import runner_authorized
from omnigent.server.permissions import session_memory_owner_id
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.routes.memory import _MemoryPreferenceRoute
from omnigent.server.routes.scheduled_task_permissions import request_from_agent
from omnigent.server.schemas import (
    CodexHookAutoApproveSettings,
    ManagedMemorySettings,
    SessionTitleInstructionsRequest,
    SessionTitleInstructionsResponse,
)
from omnigent.server.server_config import SESSION_TITLE_INSTRUCTIONS_MAX_CHARS
from omnigent.stores.conversation_store import ConversationStore
from omnigent.stores.permission_store import PermissionStore
from omnigent.stores.user_settings_store import UserSettingsStore


def create_user_settings_router(
    store: UserSettingsStore,
    auth_provider: AuthProvider | None = None,
    *,
    conversation_store: ConversationStore | None = None,
    permission_store: PermissionStore | None = None,
    codex_auto_approve_hooks_available: Callable[[], Awaitable[bool]] | None = None,
) -> APIRouter:
    """Build the caller-scoped settings router.

    :param store: Where the settings persist.
    :param auth_provider: Identifies the caller; ``None`` is single-user mode.
    :param conversation_store: Validates the runner binding for launch-time reads.
    :param permission_store: Resolves the session owner on multi-user servers.
    :param codex_auto_approve_hooks_available: Whether this request may use the Codex
        hook-review setting; ``None`` always allows it.
    :returns: A configured :class:`APIRouter`.
    """

    class _CodexHookPreferenceRoute(APIRoute):
        def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
            handler = super().get_route_handler()

            async def preference_handler(request: Request) -> Response:
                if (
                    codex_auto_approve_hooks_available is not None
                    and not await codex_auto_approve_hooks_available()
                ):
                    raise OmnigentError(
                        "Codex hook auto-approval is disabled", code=ErrorCode.NOT_FOUND
                    )
                return await handler(request)

            return preference_handler

    router = APIRouter()
    memory_router = APIRouter(route_class=_MemoryPreferenceRoute)
    codex_router = APIRouter(route_class=_CodexHookPreferenceRoute)

    def resolve_settings_reader(request: Request) -> tuple[str | None, bool]:
        """Return whose settings apply, and whether a runner is asking for its owner's."""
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
        return user_id, bool(source)

    def read_memory_choice(request: Request) -> bool:
        user_id, strict = resolve_settings_reader(request)
        return store.get_managed_memory_enabled(user_id=user_id, strict=strict)

    def read_codex_hook_choice(request: Request) -> bool:
        user_id, strict = resolve_settings_reader(request)
        return store.get_codex_auto_approve_hooks(user_id=user_id, strict=strict)

    @codex_router.get(
        "/settings/codex-auto-approve-hooks", response_model=CodexHookAutoApproveSettings
    )
    async def get_codex_auto_approve_hooks(request: Request) -> CodexHookAutoApproveSettings:
        enabled = await asyncio.to_thread(read_codex_hook_choice, request)
        return CodexHookAutoApproveSettings(enabled=enabled)

    @codex_router.put(
        "/settings/codex-auto-approve-hooks", response_model=CodexHookAutoApproveSettings
    )
    async def save_codex_auto_approve_hooks(
        request: Request, body: CodexHookAutoApproveSettings
    ) -> CodexHookAutoApproveSettings:
        if request_from_agent(request):
            raise OmnigentError(
                "Runner cannot change hook approval settings", code=ErrorCode.FORBIDDEN
            )
        user_id = require_user(request, auth_provider)
        enabled = await asyncio.to_thread(
            store.save_codex_auto_approve_hooks, body.enabled, user_id=user_id
        )
        return CodexHookAutoApproveSettings(enabled=enabled)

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
    router.include_router(codex_router)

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

    return router
