"""Let a Factory project's router request its sessions' ordinary Stop action."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import Request

from omnigent.db.db_models import current_workspace_id
from omnigent.entities import Conversation
from omnigent.errors import ErrorCode, OmnigentError, WrongReplicaError
from omnigent.factory.access import FactoryCaller
from omnigent.factory.router_source import require_router_source
from omnigent.factory.runtime import FactoryRuntime
from omnigent.planes.api import SessionInterruptRequest
from omnigent.stores.conversation_store import SIDE_CHAT_SOURCE_LABEL_KEY, ConversationStore
from omnigent.util.uuid import normalize_uuid

_logger = logging.getLogger(__name__)

# Let the receiver's 5-second runner timeout finish before the hop times out.
_CROSS_REPLICA_INTERRUPT_TIMEOUT_S = 10.0


def session_in_project(
    sessions: ConversationStore,
    session_id: str,
    project_id: str,
    *,
    target_label_keys: tuple[str, ...] = (),
) -> Conversation | None:
    """Return the target if its bounded parent and side-chat ancestry confirms the project."""
    target: Conversation | None = None
    current_id: str | None = session_id
    seen: set[str] = set()
    effective_project: str | None = None
    while current_id and current_id not in seen and len(seen) < 32:
        seen.add(current_id)
        keys = (SIDE_CHAT_SOURCE_LABEL_KEY,)
        if target is None and target_label_keys:
            keys = tuple(sorted({SIDE_CHAT_SOURCE_LABEL_KEY, *target_label_keys}))
        current = sessions.get_conversation(current_id, label_keys=keys)
        if current is None:
            return None
        target = target or current
        effective_project = effective_project or current.project_id
        current_id = (
            current.parent_conversation_id
            or current.side_chat_parent_id
            or current.labels.get(SIDE_CHAT_SOURCE_LABEL_KEY)
        )
    return target if not current_id and effective_project == project_id else None


async def interrupt_session(
    request: Request,
    factory: FactoryRuntime,
    caller: FactoryCaller,
    session_id: str,
    *,
    route_only: bool = False,
) -> dict[str, Any]:
    """Check the project's router before using the ordinary interrupt handler."""

    def authorize() -> tuple[str, Conversation, str, ConversationStore]:
        refusal = OmnigentError(
            "Only the project's router can interrupt its sessions", code=ErrorCode.FORBIDDEN
        )
        _, project = require_router_source(
            request, factory, caller, action="Interrupting sessions", refusal=refusal
        )
        sessions = factory.conversation_store
        if sessions is None:
            raise refusal
        target_id = normalize_uuid(session_id)
        if target_id is None:
            raise refusal
        target = session_in_project(sessions, target_id, project.id)
        if target is None:
            raise refusal
        return target_id, target, project.id, sessions

    target_id, target, project_id, sessions = await asyncio.to_thread(authorize)
    handler = getattr(request.app.state, "session_interrupt", None)
    if handler is None:
        raise OmnigentError(
            "Interrupt isn't available on this server; ask the session's owner to press Stop",
            code=ErrorCode.RUNNER_UNAVAILABLE,
        )
    try:
        result: dict[str, Any] = await handler(request, target_id, route_only=route_only)
    except WrongReplicaError as exc:
        refusal = OmnigentError(
            "This session is running on another server; ask its owner to press Stop",
            code=ErrorCode.RUNNER_UNAVAILABLE,
        )
        delivery = getattr(request.app.state, "turn_delivery", None)
        interrupt = getattr(delivery, "interrupt", None)
        if (
            interrupt is None
            or getattr(delivery, "interrupt_reaches_other_replicas", False) is not True
        ):
            raise refusal from exc
        from omnigent.server.agent_session_scope import require_session_events
        from omnigent.server.auth import LEVEL_EDIT
        from omnigent.server.routes._auth_helpers import get_user_id, require_access_and_level
        from omnigent.server.schemas import SessionEventInput

        await require_session_events(
            request, target_id, [SessionEventInput(type="interrupt", data={})]
        )
        await require_access_and_level(
            get_user_id(request, request.app.state.mcp_registry_auth),
            target_id,
            LEVEL_EDIT,
            request.app.state.permission_store,
            sessions,
            loaded=target,
            label_keys=(),
        )
        if route_only:
            return {}
        try:
            async with asyncio.timeout(_CROSS_REPLICA_INTERRUPT_TIMEOUT_S):
                reply = await interrupt(
                    SessionInterruptRequest(
                        workspace_id=current_workspace_id(),
                        project_id=project_id,
                        session_id=target_id,
                    )
                )
        except Exception as remote_error:
            _logger.warning(
                "Couldn't confirm stop for session %s (%s)",
                target_id,
                type(remote_error).__name__,
            )
            raise OmnigentError(
                "Couldn't confirm the stop on the server running this session; "
                "its queued messages may already be cancelled. "
                "Check the session before stopping it again.",
                code=ErrorCode.RUNNER_UNAVAILABLE,
            ) from remote_error
        if getattr(reply, "result", None) != "stopped":
            raise refusal from exc
        result = {"queued": False}
    except OmnigentError as exc:
        if exc.code != ErrorCode.RUNNER_UNAVAILABLE:
            raise
        raise OmnigentError(
            f"{exc.message}; ask the session's owner to press Stop", code=exc.code
        ) from exc
    if not route_only:
        result["note"] = "Interrupt requested, using the same behavior as Stop."
    return result
