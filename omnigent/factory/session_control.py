"""Let a Factory project's router request its sessions' ordinary Stop action."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import Request

from omnigent.errors import ErrorCode, OmnigentError, WrongReplicaError
from omnigent.factory.access import FactoryCaller
from omnigent.factory.router_source import require_router_source
from omnigent.factory.runtime import FactoryRuntime
from omnigent.stores.conversation_store import SIDE_CHAT_SOURCE_LABEL_KEY
from omnigent.util.uuid import normalize_uuid


async def interrupt_session(
    request: Request,
    factory: FactoryRuntime,
    caller: FactoryCaller,
    session_id: str,
    *,
    route_only: bool = False,
) -> dict[str, Any]:
    """Check the project's router before using the ordinary interrupt handler."""

    def authorize() -> str:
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
        current_id = target_id
        seen: set[str] = set()
        effective_project = None
        while current_id and current_id not in seen and len(seen) < 32:
            seen.add(current_id)
            target = sessions.get_conversation(
                current_id, label_keys=(SIDE_CHAT_SOURCE_LABEL_KEY,)
            )
            if target is None:
                raise refusal
            effective_project = effective_project or target.project_id
            current_id = (
                target.parent_conversation_id
                or target.side_chat_parent_id
                or target.labels.get(SIDE_CHAT_SOURCE_LABEL_KEY)
            )
        if current_id or effective_project != project.id or target_id is None:
            raise refusal
        return target_id

    target_id = await asyncio.to_thread(authorize)
    handler = getattr(request.app.state, "session_interrupt", None)
    if handler is None:
        raise OmnigentError(
            "Interrupt isn't available on this server; ask the session's owner to press Stop",
            code=ErrorCode.RUNNER_UNAVAILABLE,
        )
    try:
        result = await handler(request, target_id, route_only=route_only)
    except WrongReplicaError as exc:
        raise OmnigentError(
            "This session is running on another server; ask its owner to press Stop",
            code=ErrorCode.RUNNER_UNAVAILABLE,
        ) from exc
    except OmnigentError as exc:
        if exc.code != ErrorCode.RUNNER_UNAVAILABLE:
            raise
        raise OmnigentError(
            f"{exc.message}; ask the session's owner to press Stop", code=exc.code
        ) from exc
    if not route_only:
        result["note"] = "Interrupt requested, using the same behavior as Stop."
    return result
