"""Otto's ask-first write routes, under ``/v1/assistant/agent/``.

Each route answers only the owner's Otto session, through ``agent_assistant``, and changes only a
project the owner owns. The tool's approval card runs before any of these routes is called.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request

from omnigent.server.assistant_writes import (
    AssistantProjectCreate,
    create_owned_project,
    project_create_response,
)
from omnigent.server.auth import AuthProvider
from omnigent.server.routes._assistant_authority import agent_assistant, assistant_feature_gate
from omnigent.stores import ConversationStore, PermissionStore, ProjectStore


def create_assistant_writes_router(
    *,
    conversations: ConversationStore,
    permissions: PermissionStore | None,
    project_store: ProjectStore,
    auth_provider: AuthProvider | None,
) -> APIRouter:
    """Build Otto's write routes (mounted under ``/v1``).

    :param conversations: Sessions the caller is checked against.
    :param permissions: Session permissions; ``None`` when sign-in is off.
    :param project_store: The projects a person owns or is shared on.
    :param auth_provider: Auth provider; ``None`` when auth is off.
    """
    router = APIRouter(dependencies=[Depends(assistant_feature_gate)])

    @router.post("/assistant/agent/projects")
    async def agent_project_create(
        request: Request, body: AssistantProjectCreate
    ) -> dict[str, Any]:
        user_id, _, _ = await agent_assistant(
            request,
            "Creating a project",
            auth_provider=auth_provider,
            conversations=conversations,
            permissions=permissions,
        )
        project = await create_owned_project(
            request,
            user_id,
            body.name,
            project_store=project_store,
            conversation_store=conversations,
            permission_store=permissions,
        )
        return project_create_response(project)

    return router
