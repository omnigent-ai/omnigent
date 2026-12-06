"""A project's Lead stops another of its sessions' current turn, as Escape in that chat does."""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any

import httpx
from fastapi import APIRouter, Request

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.server.auth import AuthProvider
from omnigent.server.board_mcp import forwarded_headers
from omnigent.server.routes.project_lead_messages import calling_lead
from omnigent.stores import ConversationStore, PermissionStore, ProjectStore
from omnigent.util.uuid import InvalidUuidError, uuid_to_bytes

_REFUSAL = "Only this project's Lead can interrupt its sessions"


def _identifier(value: str, message: str) -> str:
    try:
        return uuid_to_bytes(value).hex()
    except InvalidUuidError:
        raise OmnigentError(message, code=ErrorCode.NOT_FOUND) from None


_ERROR_CODES = frozenset(
    value for name, value in vars(ErrorCode).items() if name.isupper() and isinstance(value, str)
)


def _relayed_error(response: httpx.Response) -> OmnigentError:
    """The events route's refusal, as the same error for the Lead's call."""
    message, code = "The session's turn could not be interrupted", ErrorCode.INTERNAL_ERROR
    with contextlib.suppress(ValueError, KeyError, TypeError, AttributeError):
        error = response.json()["error"]
        message = str(error.get("message") or message)
        if error.get("code") in _ERROR_CODES:
            code = error["code"]
    return OmnigentError(message, code=code)


def create_project_session_interrupts_router(
    conversations: ConversationStore,
    projects: ProjectStore,
    *,
    auth_provider: AuthProvider | None = None,
    permissions: PermissionStore | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/projects/{project_id}/sessions/{session_id}")

    @router.post("/interrupt")
    async def interrupt_project_session(
        request: Request, project_id: str, session_id: str
    ) -> dict[str, Any]:
        """Stop another session's current turn, as Escape in its chat does.

        Only the project's Lead can call it, through its own runner, for a session filed
        in that project; people stop a turn from the session's chat. The session keeps its
        context, the cancelled turn's tool call ends, and messages queued to the session go
        in next. Nothing touches the session's processes, and the caller still needs edit
        access to the session, as a person stopping it would.
        """
        _, source, project = await calling_lead(
            request,
            "Interrupting a session",
            refusal=_REFUSAL,
            people_hint="People stop a session's turn with Stop in its chat",
            auth_provider=auth_provider,
            conversations=conversations,
            projects=projects,
            permissions=permissions,
        )
        if _identifier(project_id, "Project not found") != project.id:
            raise OmnigentError(_REFUSAL, code=ErrorCode.FORBIDDEN)
        target_id = _identifier(session_id, "Session not found in this project")
        if target_id == source.id:
            raise OmnigentError(
                "The Lead can't interrupt its own turn", code=ErrorCode.INVALID_INPUT
            )
        target = await asyncio.to_thread(conversations.get_conversation, target_id)
        if target is None or target.archived or target.project_id != project.id:
            raise OmnigentError("Session not found in this project", code=ErrorCode.NOT_FOUND)
        # The same interrupt a person's Stop sends, with that route's own access check.
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=request.app),
            base_url="http://omnigent.internal",
            # The events route checks this Lead again, so it needs the calling session.
            headers={**forwarded_headers(request), ORCHESTRATION_SOURCE_HEADER: source.id},
        ) as client:
            response = await client.post(
                f"/v1/sessions/{target_id}/events", json={"type": "interrupt", "data": {}}
            )
        if response.status_code >= 400:
            raise _relayed_error(response)
        return {"session_id": target_id, "interrupted": True}

    return router
