"""In-process implementations of requests between the planes."""

import asyncio
from typing import Any

from fastapi import Request

from omnigent.db.db_models import current_workspace_id
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.planes.api import RoleSessionReply, RoleSessionRequest, TurnDeliveryRequest
from omnigent.server.schemas import ProjectSessionCreateRequest
from omnigent.server.startup_inputs import ManagedStartupInputs, deliver_turn
from omnigent.stores.conversation_store import (
    PROJECT_IDENTITY_LABEL_KEY,
    PROJECT_IDENTITY_PENDING_LABEL_KEY,
    ConversationAlreadyExistsError,
)


class InProcessTurnDelivery:
    """Resolve and deliver a turn on the session side of the interface."""

    def __init__(self, app: Any, inputs: ManagedStartupInputs | None) -> None:
        self._app = app
        self._inputs = inputs

    async def deliver(self, session_id: str, request: TurnDeliveryRequest) -> bool | None:
        if self._inputs is None or request.workspace_id != current_workspace_id():
            return False
        conv = await asyncio.to_thread(self._inputs.conversations.get_conversation, session_id)
        if conv is None or conv.project_id != request.project_id:
            return False
        return await deliver_turn(
            self._app,
            self._inputs,
            conv,
            request.text,
            user_id=request.user_id,
            stable_id=request.stable_id,
            automatic=request.automatic,
        )


class InProcessRoleSessions:
    """Run session creation using only settings supplied by the project plane."""

    def __init__(self, app: Any, conversations: Any) -> None:
        self._app = app
        self._conversations = conversations

    async def create(self, request: RoleSessionRequest) -> RoleSessionReply:
        if (
            request.workspace_id != current_workspace_id()
            or not self._app.state.factory_enabled_for(request.user_id)
        ):
            raise OmnigentError("Role session not found", code=ErrorCode.NOT_FOUND)
        deadline = asyncio.get_running_loop().time() + 15
        while True:
            if asyncio.get_running_loop().time() >= deadline:
                raise OmnigentError(
                    "The role session is still starting; retry the request",
                    code=ErrorCode.RUNNER_UNAVAILABLE,
                )
            existing = await asyncio.to_thread(
                self._conversations.get_conversation, request.session_id
            )
            if existing is not None:
                if (
                    existing.project_id != request.project_id
                    or existing.labels.get(PROJECT_IDENTITY_LABEL_KEY) != request.identity_id
                ):
                    raise OmnigentError(
                        "Session id belongs to another role", code=ErrorCode.CONFLICT
                    )
                if existing.archived:
                    raise OmnigentError("Role session is archived", code=ErrorCode.NOT_FOUND)
                if PROJECT_IDENTITY_PENDING_LABEL_KEY not in existing.labels:
                    owner = await asyncio.to_thread(
                        self._conversations.get_session_owner, existing.id, owner_only=True
                    )
                    if self._app.state.permission_store is not None and owner != request.user_id:
                        raise OmnigentError(
                            "Session belongs to another owner", code=ErrorCode.CONFLICT
                        )
                    return RoleSessionReply(session_id=existing.id, created=False)
                if asyncio.get_running_loop().time() >= deadline:
                    raise OmnigentError(
                        "The role session is still starting; retry the request",
                        code=ErrorCode.RUNNER_UNAVAILABLE,
                    )
                await asyncio.sleep(0.05)
                continue
            if not request.fields.get("agent_id"):
                raise OmnigentError(
                    "The earlier role start was rolled back; retry the request",
                    code=ErrorCode.RUNNER_UNAVAILABLE,
                )
            body = ProjectSessionCreateRequest.model_validate(
                {
                    **request.fields,
                    "project_id": request.project_id,
                    "title": request.title,
                }
            )
            context = Request({"type": "http", "app": self._app, "headers": []})
            try:
                session = await self._app.state.session_create(
                    context,
                    request.user_id,
                    body,
                    identity_source=request.identity_source,
                    role_session=request,
                )
            except ConversationAlreadyExistsError:
                # The session's primary key arbitrates creates on different replicas.
                await asyncio.sleep(0.05)
                continue
            return RoleSessionReply(session_id=session.id, created=True)
