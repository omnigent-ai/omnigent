"""Cross-project intake checks the named target before looking up an agent's source."""

import asyncio
from typing import Annotated, Any

from fastapi import APIRouter, BackgroundTasks, Depends, Query, Request

from omnigent.db.db_models import current_workspace_id
from omnigent.entities import Project
from omnigent.factory import board_reads, intake
from omnigent.factory.access import FactoryAccess, available_factory, not_found
from omnigent.factory.beta.routes import BetaCaller, BetaGate, BetaRoute
from omnigent.factory.runtime import collect_ticket_writes
from omnigent.factory.ticket_routes import handle_ticket_writes
from omnigent.inner._subprocess_lifecycle import to_thread_joined
from omnigent.planes.api import TicketIntakeRequest
from omnigent.planes.ticket_writes import dispatch_ticket_write, ticket_write_actor
from omnigent.server.auth import LEVEL_MANAGE
from omnigent.server.mcp_identity import mcp_policy_actor
from omnigent.server.routes._agent_origin import require_agent_origin
from omnigent.server.routes._auth_helpers import require_user


def create_intake_router(access: FactoryAccess) -> APIRouter:
    router = APIRouter(route_class=BetaRoute, include_in_schema=False)
    path = "/projects/{project_id}/tickets/intake"

    async def ready(request: Request, project_id: str) -> Project:
        factory = available_factory(request)
        require_user(request, access.auth_provider)
        return await asyncio.to_thread(board_reads.core_project, factory, project_id)

    @router.post(path, status_code=201)
    async def file(
        request: Request,
        project_id: str,
        body: intake.IntakeTicket,
        background: BackgroundTasks,
        target: Annotated[Project, Depends(ready)],
    ) -> dict[str, Any]:
        user_id = require_user(request, access.auth_provider)
        prepared: intake.PreparedIntake | None = None

        def create(remote: bool = False) -> dict[str, Any] | TicketIntakeRequest:
            nonlocal prepared
            if not remote and prepared is not None:
                return intake.file_ticket(
                    request.app.state.factory,
                    prepared.source,
                    prepared.actor,
                    intake.FileTicket(project_id=project_id, **body.model_dump()),
                    projects=prepared.projects,
                )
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
            from omnigent.factory.notifications import LEVEL_CAP_ACTOR_KEY
            from omnigent.server.factory_turn_cap import effective_level_cap, enabled

            factory = available_factory(request)
            actor = mcp_policy_actor(request, source, user_id)
            own_project = board_reads.core_project(factory, source.project_id)
            if enabled(request.app, own_project.user_id):
                # An outstanding forwarded input caps this route as it caps the tools.
                cap = effective_level_cap(source.labels, forwarded=True, actor=actor)
                if cap is not None:
                    actor = {**(actor or {}), LEVEL_CAP_ACTOR_KEY: str(cap)}
            if remote:
                prepared = intake.prepare_intake(
                    factory, source, actor, project_id, projects=(own_project, target)
                )
                return TicketIntakeRequest(
                    workspace_id=current_workspace_id(),
                    ingress="route",
                    project_id=project_id,
                    source_project_id=source.project_id or "",
                    actor=ticket_write_actor(
                        prepared.source, (prepared.actor or {}).get("run_as")
                    ),
                    **body.model_dump(),
                )
            return intake.file_ticket(
                factory,
                source,
                actor,
                intake.FileTicket(project_id=project_id, **body.model_dump()),
            )

        async def prepare() -> TicketIntakeRequest:
            result = await to_thread_joined(create, True)
            assert isinstance(result, TicketIntakeRequest)
            return result

        # Push the filed ticket's events after the response, as the ticket routes do.
        push = getattr(request.app.state, "factory_push", None)
        with collect_ticket_writes() as changes:
            try:
                # Joined, so a cancelled request waits for the commit and its changes.
                result = await dispatch_ticket_write(request.app.state.factory, prepare)
                if result is None:
                    result = await to_thread_joined(create)
            except BaseException:
                await handle_ticket_writes(None, push, changes)
                raise
        await handle_ticket_writes(background, push, changes)
        assert isinstance(result, dict)
        return result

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
