"""Factory board reads, with verified runner origins and a human audit view."""

import asyncio
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import ValidationError

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory import board_reads
from omnigent.factory.access import (
    FactoryAccess,
    FactoryCaller,
    available_factory,
    not_found,
    require_project,
)
from omnigent.server.auth import LEVEL_MANAGE
from omnigent.server.mcp_identity import mcp_policy_actor
from omnigent.server.routes._agent_origin import require_agent_origin
from omnigent.server.routes._auth_helpers import require_user


def create_board_read_router(access: FactoryAccess) -> APIRouter:
    from omnigent.factory.beta.routes import BetaRoute

    router = APIRouter(route_class=BetaRoute, include_in_schema=False)
    path = "/projects/{project_id}/board-reads"

    async def ready(request: Request, project_id: str) -> None:
        await asyncio.to_thread(board_reads.core_project, available_factory(request), project_id)

    async def read(request: Request, project_id: str, **arguments: Any) -> dict[str, Any]:
        factory = available_factory(request)
        user_id = require_user(request, access.auth_provider)

        def run() -> dict[str, Any]:
            source_id = require_agent_origin(
                request,
                action="Reading another board",
                owner=user_id or "",
                auth_provider=access.auth_provider,
                conversation_store=access.conversation_store,
                permission_store=access.permission_store,
                required=True,
            )
            source = access.conversation_store.get_conversation(source_id) if source_id else None
            if source is None:
                raise not_found()
            actor = mcp_policy_actor(request, source, user_id)
            try:
                parsed = board_reads.BoardRead(project_id=project_id, **arguments)
            except ValidationError as exc:
                raise OmnigentError(
                    "Invalid board read arguments", code=ErrorCode.INVALID_INPUT
                ) from exc
            return board_reads.read_board(factory, source, actor, parsed)

        return await asyncio.to_thread(run)

    dark = [Depends(ready)]

    @router.get(path + "/tickets", dependencies=dark)
    async def tickets(
        request: Request,
        project_id: str,
        stage_id: str | None = Query(default=None, max_length=64),
        after: str | None = Query(default=None, max_length=200),
        limit: int = Query(default=50, ge=1, le=100),
    ) -> dict[str, Any]:
        return await read(
            request, project_id, action="list", stage_id=stage_id, after=after, limit=limit
        )

    @router.get(path + "/tickets/{ticket_id}", dependencies=dark)
    async def ticket(request: Request, project_id: str, ticket_id: str) -> dict[str, Any]:
        return await read(request, project_id, action="get", ticket_id=ticket_id)

    @router.get(path + "/tickets/{ticket_id}/comments", dependencies=dark)
    async def comments(
        request: Request,
        project_id: str,
        ticket_id: str,
        after: str | None = Query(default=None, max_length=200),
        limit: int = Query(default=50, ge=1, le=100),
    ) -> dict[str, Any]:
        return await read(
            request, project_id, action="comments", ticket_id=ticket_id, after=after, limit=limit
        )

    @router.get(path + "/stages", dependencies=dark)
    async def stages(request: Request, project_id: str) -> dict[str, Any]:
        return await read(request, project_id, action="stages")

    async def manager(request: Request, project_id: str) -> FactoryCaller:
        factory = available_factory(request)
        await asyncio.to_thread(board_reads.core_project, factory, project_id)
        return await require_project(
            request, project_id, access, min_level=LEVEL_MANAGE, human_only=True
        )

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
