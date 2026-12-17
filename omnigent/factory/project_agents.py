"""A Factory project's agents: listing them, forking one in and promoting one out.

A project agent is one of the owner's agents that belongs to one project. Forking
copies one of the owner's own agents into the project as an independent copy;
promoting makes a project agent personal, so every project can use it. Identities
reuse agents by reference (see :mod:`omnigent.factory.agent_rules`).
"""

# No ``from __future__ import annotations``: FastAPI must see the routes' dependency
# annotations, which are local to the router factory, as real objects.
import asyncio
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from omnigent.db.utils import generate_agent_id
from omnigent.entities import Agent
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.access import FactoryAccess, FactoryCaller, factory_for
from omnigent.factory.agent_rules import agent_owner, is_owner_agent
from omnigent.factory.module import gate
from omnigent.factory.role_agents import is_minted_role_agent
from omnigent.server.bundles import copy_agent_bundle

PROJECT_AGENT_PAGE_MAX = 50
_ID_MAX_CHARS = 64
_NAME_MAX_CHARS = 200


def _agent_view(agent: Agent) -> dict[str, Any]:
    return {
        "object": "project.agent",
        "id": agent.id,
        "name": agent.name,
        "description": agent.description,
        "project_id": agent.project_id,
        "created_at": agent.created_at,
        "updated_at": agent.updated_at,
    }


def _require_owner_in_person(caller: FactoryCaller, action: str) -> None:
    # The owner is the project's user, whatever level sharing gives anyone else.
    if caller.project.user_id != caller.user_id or caller.source_session_id is not None:
        raise OmnigentError(
            f"Only the project owner, in person, can {action}", code=ErrorCode.FORBIDDEN
        )


def list_project_agents(
    factory: Any, caller: FactoryCaller, *, after: str | None, limit: int
) -> dict[str, Any]:
    project = caller.project
    page = factory.agent_store.list_project_agents(
        agent_owner(project), project.id, limit=limit, after=after
    )
    return {
        "object": "list",
        "data": [_agent_view(agent) for agent in page.data],
        "next_cursor": page.last_id if page.has_more else None,
    }


def fork_agent(
    factory: Any, caller: FactoryCaller, source_id: str, *, name: str | None
) -> dict[str, Any]:
    """Copy one of the owner's own agents into the project; the copy doesn't follow it."""
    _require_owner_in_person(caller, "add an agent to the project")
    project = caller.project
    source = factory.agent_store.get(source_id)
    if source is None or not is_owner_agent(source, project):
        raise OmnigentError("Agent not found", code=ErrorCode.NOT_FOUND)
    agent_id = generate_agent_id()
    location = copy_agent_bundle(factory.artifact_store, source.bundle_location, agent_id)
    agent = factory.agent_store.create_project_agent(
        agent_id,
        name.strip() if name and name.strip() else source.name,
        location,
        owner=agent_owner(project),
        project_id=project.id,
        # A fork is the owner's own addition, so it stops reading as one Factory
        # minted for a role.
        description=None if is_minted_role_agent(source) else source.description,
    )
    return _agent_view(agent)


def promote_agent(factory: Any, caller: FactoryCaller, agent_id: str) -> dict[str, Any]:
    """Make a project agent personal, so every project, and any session, can use it."""
    _require_owner_in_person(caller, "make a project agent personal")
    agent = factory.agent_store.promote_project_agent(
        agent_id, owner=agent_owner(caller.project), project_id=caller.project.id
    )
    if agent is None:
        raise OmnigentError("Agent not found", code=ErrorCode.NOT_FOUND)
    return _agent_view(agent)


class AgentFork(BaseModel):
    """One of the owner's agents to copy into the project."""

    model_config = ConfigDict(extra="forbid")

    agent_id: str = Field(min_length=1, max_length=_ID_MAX_CHARS)
    name: str | None = Field(default=None, max_length=_NAME_MAX_CHARS)


def create_project_agent_router(access: FactoryAccess) -> APIRouter:
    router = APIRouter(include_in_schema=False)
    reader = Annotated[FactoryCaller, Depends(gate(access))]
    # Each action checks the project's owner itself, by id rather than by level.
    owner_in_person = Annotated[FactoryCaller, Depends(gate(access, human_only=True))]
    agents_path = "/projects/{project_id}/agents"

    def runtime(request: Request, caller: FactoryCaller) -> Any:
        factory = factory_for(request, caller.project.user_id)
        if factory.agent_store is None or not factory.agent_store.supports_user_agents:
            raise OmnigentError(
                "This server doesn't keep project agents", code=ErrorCode.INVALID_INPUT
            )
        return factory

    @router.get(agents_path)
    async def list_agents(
        request: Request,
        caller: reader,
        after: str | None = Query(default=None, max_length=_ID_MAX_CHARS),
        limit: int = Query(default=PROJECT_AGENT_PAGE_MAX, ge=1, le=PROJECT_AGENT_PAGE_MAX),
    ) -> dict[str, Any]:
        """The project's agents, newest first."""
        return await asyncio.to_thread(
            list_project_agents, runtime(request, caller), caller, after=after, limit=limit
        )

    @router.post(agents_path + "/fork")
    async def fork(request: Request, body: AgentFork, caller: owner_in_person) -> dict[str, Any]:
        """Copy one of the owner's agents into the project; the owner only, in person."""
        return await asyncio.to_thread(
            fork_agent, runtime(request, caller), caller, body.agent_id, name=body.name
        )

    @router.post(agents_path + "/{agent_id}/promote")
    async def promote(
        request: Request,
        agent_id: Annotated[str, Path(max_length=_ID_MAX_CHARS)],
        caller: owner_in_person,
    ) -> dict[str, Any]:
        """Make a project agent personal; the owner only, in person."""
        return await asyncio.to_thread(promote_agent, runtime(request, caller), caller, agent_id)

    return router
