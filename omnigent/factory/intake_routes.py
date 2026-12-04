"""Cross-project intake checks the named target before looking up an agent's source."""

import asyncio
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request

from omnigent.factory import board_reads, intake
from omnigent.factory.access import FactoryAccess, available_factory, not_found
from omnigent.factory.beta.routes import BetaCaller, BetaGate, BetaRoute
from omnigent.server.auth import LEVEL_MANAGE
from omnigent.server.mcp_identity import mcp_policy_actor
from omnigent.server.routes._agent_origin import require_agent_origin
from omnigent.server.routes._auth_helpers import require_user


def create_intake_router(access: FactoryAccess) -> APIRouter:
    router = APIRouter(route_class=BetaRoute, include_in_schema=False)
    path = "/projects/{project_id}/tickets/intake"

    async def ready(request: Request, project_id: str) -> None:
        factory = available_factory(request)
        require_user(request, access.auth_provider)
        await asyncio.to_thread(board_reads.core_project, factory, project_id)

    @router.post(path, status_code=201, dependencies=[Depends(ready)])
    async def file(request: Request, project_id: str, body: intake.IntakeTicket) -> dict[str, Any]:
        user_id = require_user(request, access.auth_provider)

        def create() -> dict[str, Any]:
            source_id = require_agent_origin(
                request,
                action="Filing a ticket in another project",
                owner=user_id or "",
                auth_provider=access.auth_provider,
                conversation_store=access.conversation_store,
                permission_store=access.permission_store,
                required=True,
            )
            source = access.conversation_store.get_conversation(source_id) if source_id else None
            if source is None:
                raise not_found()
            return intake.file_ticket(
                available_factory(request),
                source,
                mcp_policy_actor(request, source, user_id),
                intake.FileTicket(project_id=project_id, **body.model_dump()),
            )

        return await asyncio.to_thread(create)

    manager = BetaGate(access.auth_provider).project(min_level=LEVEL_MANAGE)

    @router.get(path + "/audit", dependencies=[Depends(ready)])
    async def audit(
        request: Request,
        caller: Annotated[BetaCaller, Depends(manager)],
        after: str | None = Query(default=None, max_length=200),
        limit: int = Query(default=50, ge=1, le=100),
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            intake.read_audit,
            available_factory(request),
            caller.project,
            after=after,
            limit=limit,
        )

    return router
