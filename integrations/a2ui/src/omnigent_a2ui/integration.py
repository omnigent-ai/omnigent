"""The only module core Omnigent calls, through ``omnigent.a2ui_integration``."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from fastapi import APIRouter

from omnigent.server.auth import AuthProvider
from omnigent.stores import ConversationStore
from omnigent.stores.permission_store import PermissionStore
from omnigent.tools.base import Tool
from omnigent_a2ui.delivery import start_background as start_delivery
from omnigent_a2ui.runner import execute_a2ui_tool
from omnigent_a2ui.server.routes import register_a2ui_routes
from omnigent_a2ui.service import A2uiService
from omnigent_a2ui.stores.action_store import A2uiActionStore
from omnigent_a2ui.stores.surface_store import A2uiSurfaceStore
from omnigent_a2ui.tools import A2UI_TOOL_NAMES, A2UI_TOOLS
from omnigent_a2ui.waiters import WaiterSignals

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
    """The service over the registry and action ledger in ``db_uri``, or ``None``."""
    try:
        surfaces = A2uiSurfaceStore(db_uri)
        actions = (action_store_factory or A2uiActionStore)(db_uri)
    except Exception:
        _logger.warning("A2UI surface storage is unavailable", exc_info=True)
        return None
    return A2uiService(
        surface_store=surfaces, conversation_store=conversation_store, action_store=actions
    )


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
    harness: str | None = None,
) -> str:
    """Run one ``sys_a2ui_*`` call from the runner against the server.

    ``harness`` is the session's harness; ``pi-native`` renders ``wait=true``
    batches without waiting, since it can't hold a tool call open.
    """
    return await execute_a2ui_tool(
        tool_name,
        arguments,
        server_client=server_client,
        conversation_id=conversation_id,
        call_id=call_id,
        invocation_id=invocation_id,
        agent_name=agent_name,
        harness=harness,
    )


async def end_waits(app_state: Any, session_id: str) -> None:
    """Close the session's open waits once its turn stopped; later clicks become messages.

    A native harness doesn't cancel the tool call a stopped turn left waiting,
    and that call's wait would otherwise take a click the agent never sees.
    """
    service: A2uiService | None = getattr(app_state, "a2ui_service", None)
    if service is None or service.action_store is None:
        return
    closed = await asyncio.to_thread(service.action_store.close_open_waiters, session_id)
    signals: WaiterSignals | None = getattr(app_state, "a2ui_waiter_signals", None)
    if signals is not None:
        # A wait still running on one of them returns still_open at once.
        for waiter_id in closed:
            signals.notify(waiter_id)


def start_background(
    app: Any,
    *,
    conversation_store: ConversationStore,
    runner_router: Any,
    agent_store: Any,
) -> Callable[[], Awaitable[None]]:
    """Start the action delivery sweep; returns the coroutine function that stops it."""
    return start_delivery(
        app,
        conversation_store=conversation_store,
        runner_router=runner_router,
        agent_store=agent_store,
    )
