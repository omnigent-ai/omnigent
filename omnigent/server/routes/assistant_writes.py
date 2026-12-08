"""Otto's ask-first write routes, under ``/v1/assistant/agent/``.

Each route answers only the owner's Otto session, through ``agent_assistant``, and changes only
what the owner could change themselves. The tool's approval card runs before any of these routes
is called.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request

from omnigent.server.assistant_person_actions import (
    AssistantMandateProposal,
    AssistantPromptAnswer,
    AssistantSessionMode,
    AssistantSignOff,
    answer_prompt_for_owner,
    resolve_mandate_proposal_for_owner,
    set_session_mode_for_owner,
    sign_off_for_owner,
)
from omnigent.server.assistant_writes import (
    AssistantProjectCreate,
    AssistantRoleSessionOpen,
    AssistantSessionsArchive,
    AssistantTicketCreate,
    AssistantTicketUpdate,
    archive_owned_sessions,
    create_owned_project,
    create_owned_ticket,
    open_owned_role_session,
    project_create_response,
    update_owned_ticket,
)
from omnigent.server.auth import AuthProvider
from omnigent.server.routes._assistant_authority import agent_assistant, assistant_feature_gate
from omnigent.server.routes._sessions.common import get_server_runner_router
from omnigent.stores import ConversationStore, PermissionStore, ProjectStore
from omnigent.stores.project_ticket_store import ProjectTicketStore


def create_assistant_writes_router(
    *,
    conversations: ConversationStore,
    permissions: PermissionStore | None,
    project_store: ProjectStore,
    ticket_store: ProjectTicketStore,
    auth_provider: AuthProvider | None,
) -> APIRouter:
    """Build Otto's write routes (mounted under ``/v1``).

    :param conversations: Sessions the caller is checked against.
    :param permissions: Session permissions; ``None`` when sign-in is off.
    :param project_store: The projects a person owns or is shared on.
    :param ticket_store: The feature board's tickets.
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

    @router.post("/assistant/agent/tickets")
    async def agent_ticket_create(request: Request, body: AssistantTicketCreate) -> dict[str, Any]:
        user_id, owner, source = await agent_assistant(
            request,
            "Filing tickets",
            auth_provider=auth_provider,
            conversations=conversations,
            permissions=permissions,
        )
        return await create_owned_ticket(
            request,
            user_id,
            owner,
            source,
            body,
            project_store=project_store,
            ticket_store=ticket_store,
            auth_provider=auth_provider,
        )

    @router.post("/assistant/agent/tickets/update")
    async def agent_ticket_update(request: Request, body: AssistantTicketUpdate) -> dict[str, Any]:
        user_id, owner, source = await agent_assistant(
            request,
            "Editing tickets",
            auth_provider=auth_provider,
            conversations=conversations,
            permissions=permissions,
        )
        return await update_owned_ticket(
            request,
            user_id,
            owner,
            source,
            body,
            project_store=project_store,
            ticket_store=ticket_store,
            auth_provider=auth_provider,
        )

    @router.post("/assistant/agent/role-sessions")
    async def agent_role_session_open(
        request: Request, body: AssistantRoleSessionOpen
    ) -> dict[str, Any]:
        user_id, owner, source = await agent_assistant(
            request,
            "Opening role sessions",
            auth_provider=auth_provider,
            conversations=conversations,
            permissions=permissions,
        )
        opener = getattr(request.app.state, "ensure_project_identity_session", None)
        return await open_owned_role_session(
            request,
            user_id,
            owner,
            source,
            body,
            project_store=project_store,
            auth_provider=auth_provider,
            open_feature_session=opener,
        )

    @router.post("/assistant/agent/sessions/archive")
    async def agent_sessions_archive(
        request: Request, body: AssistantSessionsArchive
    ) -> dict[str, Any]:
        user_id, _, source = await agent_assistant(
            request,
            "Archiving sessions",
            auth_provider=auth_provider,
            conversations=conversations,
            permissions=permissions,
        )
        return await archive_owned_sessions(
            request,
            user_id,
            source,
            body,
            conversation_store=conversations,
            permission_store=permissions,
        )

    @router.post("/assistant/agent/sign-offs")
    async def agent_sign_off(request: Request, body: AssistantSignOff) -> dict[str, Any]:
        user_id, owner, source = await agent_assistant(
            request,
            "Giving sign-offs",
            auth_provider=auth_provider,
            conversations=conversations,
            permissions=permissions,
        )
        return await sign_off_for_owner(
            request,
            user_id,
            owner,
            source,
            body,
            project_store=project_store,
            ticket_store=ticket_store,
            auth_provider=auth_provider,
        )

    @router.post("/assistant/agent/prompts/answer")
    async def agent_prompt_answer(request: Request, body: AssistantPromptAnswer) -> dict[str, Any]:
        user_id, _, source = await agent_assistant(
            request,
            "Answering approval prompts",
            auth_provider=auth_provider,
            conversations=conversations,
            permissions=permissions,
        )
        state = request.app.state
        return await answer_prompt_for_owner(
            user_id,
            source,
            body,
            conversation_store=conversations,
            permission_store=permissions,
            agent_store=state.agent_store,
            runner_router=getattr(state, "runner_router", None) or get_server_runner_router(),
        )

    @router.post("/assistant/agent/sessions/permission-mode")
    async def agent_session_mode(request: Request, body: AssistantSessionMode) -> dict[str, Any]:
        user_id, _, source = await agent_assistant(
            request,
            "Changing a session's permission mode",
            auth_provider=auth_provider,
            conversations=conversations,
            permissions=permissions,
        )
        state = request.app.state
        return await set_session_mode_for_owner(
            request,
            user_id,
            source,
            body,
            conversation_store=conversations,
            permission_store=permissions,
            agent_store=state.agent_store,
            agent_cache=getattr(state, "agent_cache", None),
            runner_router=getattr(state, "runner_router", None) or get_server_runner_router(),
        )

    @router.post("/assistant/agent/mandate-proposals")
    async def agent_mandate_proposal(
        request: Request, body: AssistantMandateProposal
    ) -> dict[str, Any]:
        user_id, owner, _ = await agent_assistant(
            request,
            "Accepting mandate proposals",
            auth_provider=auth_provider,
            conversations=conversations,
            permissions=permissions,
        )
        return await resolve_mandate_proposal_for_owner(
            request,
            user_id,
            owner,
            body,
            project_store=project_store,
            conversation_store=conversations,
            auth_provider=auth_provider,
        )

    return router
