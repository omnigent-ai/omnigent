"""Let a Factory project's live router request its sessions' ordinary Stop action."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import Request

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.access import FactoryCaller
from omnigent.factory.runtime import FactoryRuntime
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.stores.conversation_store import SIDE_CHAT_SOURCE_LABEL_KEY
from omnigent.util.uuid import normalize_uuid


async def interrupt_session(
    request: Request, factory: FactoryRuntime, caller: FactoryCaller, session_id: str
) -> dict[str, Any]:
    """Check the live Lead and project before using the ordinary interrupt handler."""

    def authorize() -> str:
        refusal = OmnigentError(
            "Only the project's live Lead can interrupt its sessions", code=ErrorCode.FORBIDDEN
        )
        source_id = normalize_uuid(request.headers.get("X-Omnigent-Session-Id", ""))
        token = (request.headers.get(RUNNER_TUNNEL_TOKEN_HEADER) or "").strip()
        sessions = factory.conversation_store
        if not source_id or source_id != caller.source_session_id or sessions is None:
            raise refusal
        source = sessions.get_conversation(source_id, label_keys=())
        if (
            source is None
            or not token
            or source.runner_id != token_bound_runner_id(token)
            or (
                ORCHESTRATION_SOURCE_HEADER in request.headers
                and normalize_uuid(request.headers[ORCHESTRATION_SOURCE_HEADER]) != source_id
            )
        ):
            raise refusal
        project = factory.project(caller.project.id)
        if project is None or not factory.project_active(project):
            raise refusal
        router = factory.live_router_session(project)
        if router is None or router.id != source_id:
            raise refusal
        factory.require_coordination(source_id, "Interrupting sessions")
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
            "Interrupt isn't available on this server", code=ErrorCode.RUNNER_UNAVAILABLE
        )
    result = await handler(request, target_id)
    return {**result, "note": "Interrupt requested, using the same behavior as Stop."}
