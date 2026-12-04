"""The only module core Omnigent calls, through ``omnigent.a2ui_integration``."""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi import APIRouter

from omnigent.server.auth import AuthProvider
from omnigent.stores import ConversationStore
from omnigent.stores.permission_store import PermissionStore
from omnigent.tools.base import Tool
from omnigent_a2ui.runner import execute_a2ui_tool
from omnigent_a2ui.server.routes import register_a2ui_routes
from omnigent_a2ui.service import A2uiService
from omnigent_a2ui.stores.surface_store import A2uiSurfaceStore
from omnigent_a2ui.tools import A2UI_TOOL_NAMES, A2UI_TOOLS

_logger = logging.getLogger(__name__)

TOOL_CLASSES: tuple[type[Tool], ...] = A2UI_TOOLS
TOOL_NAMES: frozenset[str] = A2UI_TOOL_NAMES
SKILLS_DIR: Path = Path(__file__).resolve().parent / "skills"


def create_service(
    *,
    conversation_store: ConversationStore,
    db_uri: str,
    action_store_factory: Callable[[str], Any] | None = None,
) -> A2uiService | None:
    """The service over the registry in ``db_uri``, or ``None`` when it can't open."""
    del action_store_factory  # the action ledger arrives with wait=true support
    try:
        surfaces = A2uiSurfaceStore(db_uri)
    except Exception:
        _logger.warning("A2UI surface storage is unavailable", exc_info=True)
        return None
    return A2uiService(surface_store=surfaces, conversation_store=conversation_store)


def register_routes(
    router: APIRouter,
    *,
    conversation_store: ConversationStore,
    auth_provider: AuthProvider | None,
    permission_store: PermissionStore | None,
) -> None:
    """Add the ``/sessions/{id}/a2ui`` routes to the sessions router."""
    register_a2ui_routes(
        router,
        conversation_store=conversation_store,
        auth_provider=auth_provider,
        permission_store=permission_store,
    )


def open_surfaces(service: A2uiService, session_id: str) -> list[dict]:
    """The session's live, visible surfaces in the snapshot's ``OpenSurface`` shape."""
    return service.open_surfaces(session_id)


async def execute_tool(
    tool_name: str,
    arguments: str,
    *,
    server_client: Any,
    conversation_id: str | None,
    call_id: str | None,
    invocation_id: str | None,
    agent_name: str | None,
) -> str:
    """Run one ``sys_a2ui_*`` call from the runner against the server."""
    return await execute_a2ui_tool(
        tool_name,
        arguments,
        server_client=server_client,
        conversation_id=conversation_id,
        call_id=call_id,
        invocation_id=invocation_id,
        agent_name=agent_name,
    )
