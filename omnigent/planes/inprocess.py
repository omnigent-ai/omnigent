"""In-process implementations of requests between the planes."""

import asyncio
from typing import Any

from fastapi import Request
from pydantic import ValidationError

from omnigent.db.account_authority import account_authority_scope
from omnigent.db.db_models import current_workspace_id
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.project_settings import factory_settings
from omnigent.planes.api import RoleSessionReply, RoleSessionRequest, TurnDeliveryRequest
from omnigent.server.schemas import ProjectSessionCreateRequest
from omnigent.server.startup_inputs import ManagedStartupInputs, deliver_turn
from omnigent.stores import ConversationStore
from omnigent.stores.conversation_store import (
    PROJECT_IDENTITY_LABEL_KEY,
    PROJECT_IDENTITY_PENDING_LABEL_KEY,
    ConversationAlreadyExistsError,
)

_ROLE_CREATE_FIELDS = frozenset(
    {
        "agent_id",
        "workspace",
        "git",
        "host_id",
        "model_override",
        "reasoning_effort",
        "harness_override",
        "permission_mode",
        "terminal_launch_args",
        "cost_control_mode_override",
        "subagent_routing_override",
        "mcp_registry_services",
    }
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

    def __init__(self, app: Any, conversations: ConversationStore) -> None:
        self._app = app
        self._conversations = conversations

    async def create(self, request: RoleSessionRequest) -> RoleSessionReply:
        if request.authority is not None:
            with account_authority_scope(request.authority.user_id, request.authority.generation):
                return await self._create(request)
        return await self._create(request)

    async def _create(self, request: RoleSessionRequest) -> RoleSessionReply:
        if request.workspace_id != current_workspace_id():
            raise OmnigentError("Role session not found", code=ErrorCode.NOT_FOUND)
        if not self._app.state.factory_enabled_for(request.user_id):
            raise OmnigentError(
                "Role session creation is unavailable", code=ErrorCode.RUNNER_UNAVAILABLE
            )
        factory = self._app.state.factory
        projects = factory._project_store if factory is not None else None
        project = (
            await asyncio.to_thread(projects.get, request.project_id, user_id=request.user_id)
            if projects is not None
            else None
        )
        if project is None or factory_settings(project.config).get("enabled") is not True:
            raise OmnigentError(
                "Role session creation is unavailable", code=ErrorCode.RUNNER_UNAVAILABLE
            )
        if request.user_id is not None and self._app.state.permission_store is not None:
            await asyncio.to_thread(self._app.state.permission_store.ensure_user, request.user_id)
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
                if existing.labels.get(PROJECT_IDENTITY_LABEL_KEY) != request.identity_id:
                    raise OmnigentError(
                        "Session id belongs to another role", code=ErrorCode.CONFLICT
                    )
                if (
                    existing.project_id is None
                    and existing.labels.get(PROJECT_IDENTITY_PENDING_LABEL_KEY) == "1"
                ):
                    await asyncio.sleep(0.05)
                    continue
                if existing.project_id != request.project_id:
                    raise OmnigentError("Session is in another project", code=ErrorCode.CONFLICT)
                if existing.archived or existing.agent_id is None:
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
                await asyncio.sleep(0.05)
                continue
            if not request.fields:
                raise OmnigentError(
                    "The pending role session was removed; retry the request",
                    code=ErrorCode.RUNNER_UNAVAILABLE,
                )
            if not request.fields.get("agent_id"):
                raise OmnigentError(
                    "agent_id is required to start this role",
                    code=ErrorCode.INVALID_INPUT,
                )
            try:
                body = ProjectSessionCreateRequest.model_validate(
                    {
                        **{
                            key: value
                            for key, value in request.fields.items()
                            if key in _ROLE_CREATE_FIELDS
                        },
                        "project_id": request.project_id,
                        "title": request.title,
                    }
                )
            except ValidationError as exc:
                raise OmnigentError(
                    "Invalid role session settings", code=ErrorCode.INVALID_INPUT
                ) from exc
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
