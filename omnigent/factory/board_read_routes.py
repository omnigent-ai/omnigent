"""Factory board reads, with verified runner origins and a human audit view."""

import asyncio
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import ValidationError

from omnigent.entities import Conversation
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory import board_reads
from omnigent.factory.access import (
    FactoryAccess,
    FactoryCaller,
    available_factory,
    not_found,
    project_access,
)
from omnigent.factory.tickets import require_level
from omnigent.server.auth import LEVEL_MANAGE
from omnigent.server.mcp_identity import mcp_policy_actor
from omnigent.server.routes._agent_origin import require_agent_origin
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.routes.scheduled_task_permissions import request_from_agent


@dataclass(frozen=True)
class BoardReadCaller:
    """An authenticated target reader and the verified source, when an agent calls."""

    target: FactoryCaller
    source: Conversation | None
    actor: dict[str, str] | None


def create_board_read_router(access: FactoryAccess) -> APIRouter:
    from omnigent.factory.beta.routes import BetaRoute

    router = APIRouter(route_class=BetaRoute, include_in_schema=False)
    path = "/projects/{project_id}/board-reads"

    async def ready(request: Request, project_id: str) -> BoardReadCaller:
        factory = available_factory(request)
        user_id = require_user(request, access.auth_provider)

        def resolve() -> BoardReadCaller:
            # Check the named target before looking up the caller's session.
            target = board_reads.core_project(factory, project_id)
            source = None
            actor = None
            acting_user = user_id
            if request_from_agent(request):
                source_id = require_agent_origin(
                    request,
                    action="Reading another board",
                    owner=user_id or "",
                    auth_provider=access.auth_provider,
                    conversation_store=access.conversation_store,
                    permission_store=access.permission_store,
                    required=True,
                )
                source = (
                    access.conversation_store.get_conversation(source_id) if source_id else None
                )
                if source is None:
                    raise not_found()
                own_project = board_reads.core_project(factory, source.project_id)
                actor = mcp_policy_actor(request, source, user_id)
                from omnigent.server.factory_turn_cap import effective_level_cap, enabled

                if enabled(request.app, own_project.user_id):
                    cap = effective_level_cap(source.labels, forwarded=True, actor=actor)
                    if cap is not None:
                        actor = {**(actor or {}), "level_cap": str(cap)}

                acting_user = (actor or {}).get("run_as") or None
            caller = project_access(factory, target.id, acting_user)
            return BoardReadCaller(caller, source, actor)

        return await asyncio.to_thread(resolve)

    async def read(request: Request, caller: BoardReadCaller, **arguments: Any) -> dict[str, Any]:
        if caller.source is None:
            raise OmnigentError("Board reads require an agent session", code=ErrorCode.FORBIDDEN)
        try:
            parsed = board_reads.BoardRead(project_id=caller.target.project.id, **arguments)
        except ValidationError as exc:
            raise OmnigentError(
                "Invalid board read arguments", code=ErrorCode.INVALID_INPUT
            ) from exc
        return await asyncio.to_thread(
            board_reads.read_board, available_factory(request), caller.source, caller.actor, parsed
        )

    dark = [Depends(ready)]

    @router.get(path + "/tickets", dependencies=dark)
    async def tickets(
        request: Request,
        caller: Annotated[BoardReadCaller, Depends(ready)],
        stage_id: str | None = Query(default=None, max_length=64),
        after: str | None = Query(default=None, max_length=200),
        limit: int = Query(default=50, ge=1, le=100),
    ) -> dict[str, Any]:
        return await read(
            request, caller, action="list", stage_id=stage_id, after=after, limit=limit
        )

    @router.get(path + "/tickets/{ticket_id}", dependencies=dark)
    async def ticket(
        request: Request, ticket_id: str, caller: Annotated[BoardReadCaller, Depends(ready)]
    ) -> dict[str, Any]:
        return await read(request, caller, action="get", ticket_id=ticket_id)

    @router.get(path + "/tickets/{ticket_id}/comments", dependencies=dark)
    async def comments(
        request: Request,
        ticket_id: str,
        caller: Annotated[BoardReadCaller, Depends(ready)],
        after: str | None = Query(default=None, max_length=200),
        limit: int = Query(default=50, ge=1, le=100),
    ) -> dict[str, Any]:
        return await read(
            request, caller, action="comments", ticket_id=ticket_id, after=after, limit=limit
        )

    @router.get(path + "/stages", dependencies=dark)
    async def stages(
        request: Request,
        caller: Annotated[BoardReadCaller, Depends(ready)],
        after: str | None = Query(default=None, max_length=200),
        limit: int = Query(default=50, ge=1, le=100),
    ) -> dict[str, Any]:
        return await read(request, caller, action="stages", after=after, limit=limit)

    async def manager(caller: Annotated[BoardReadCaller, Depends(ready)]) -> FactoryCaller:
        if caller.source is not None:
            raise OmnigentError("Only a person can read the audit", code=ErrorCode.FORBIDDEN)
        require_level(caller.target, LEVEL_MANAGE)
        return caller.target

    @router.get(path + "/audit", dependencies=dark)
    async def audit(
        request: Request,
        caller: Annotated[FactoryCaller, Depends(manager)],
        after: str | None = Query(default=None, max_length=200),
        limit: int = Query(default=50, ge=1, le=100),
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            board_reads.read_audit,
            available_factory(request),
            caller.project,
            caller.user_id,
            after=after,
            limit=limit,
        )

    return router
