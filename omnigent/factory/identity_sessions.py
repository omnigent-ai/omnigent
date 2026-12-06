"""Starting or resuming the session an identity, the Lead included, works in.

An identity's sessions run with the project owner's credentials. The owner starts
any identity's session in person; the owner's verified agent sessions in the project
start any but the Lead's. Each start goes through the server's own session create
with the identity named, so it gets the identity's overrides, label and
active-session binding, and the usual create-time checks, and takes no creator's
placement or mode. No identity's session starts with an agent or sub-agent whose spec
skips approval, nor with launch args or a mode that skips it. Session create never
replaces a live identity session; this route resumes it.
"""

# No ``from __future__ import annotations``: FastAPI must see the route's dependency
# annotations, which are local to the router factory, as real objects.
import asyncio
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Request

from omnigent.db.db_models import current_workspace_id
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.access import FactoryAccess, FactoryCaller, factory_for
from omnigent.factory.identity_store import ProjectIdentity, api_identity_id
from omnigent.factory.module import gate
from omnigent.factory.runtime import FactoryRuntime
from omnigent.planes.api import RoleSessionReply, RoleSessionRequest
from omnigent.stores.conversation_store import (
    PROJECT_IDENTITY_LABEL_KEY,
    PROJECT_IDENTITY_PENDING_LABEL_KEY,
)
from omnigent.util.session_lifecycle import is_session_closed

_ID_MAX_CHARS = 64


async def start_identity_session(
    request: Request, factory: FactoryRuntime, caller: FactoryCaller, identity_id: str
) -> dict[str, Any]:
    """Resume the identity's live session, or start one.

    ``created`` says whether a session started; when two starts race, both report
    the one that won.

    :raises OmnigentError: ``FORBIDDEN`` for anyone but the owner or, for any
        identity but the Lead, the owner's verified agent sessions in the project;
        ``NOT_FOUND`` without the identity; ``INVALID_INPUT`` for a retired identity
        or settings the session can't start with.
    """
    # Only the project's user and their own agents: a Manager's agents act as that Manager.
    if caller.project.user_id != caller.user_id:
        raise OmnigentError(
            "Only the project owner can start an identity's session", code=ErrorCode.FORBIDDEN
        )
    await asyncio.to_thread(
        factory.require_coordination, caller.source_session_id, "Starting identity sessions"
    )
    project = caller.project

    def check_existing_start() -> None:
        identity = factory.identities.get_identity(project.id, identity_id)
        if identity is None:
            raise OmnigentError("Identity not found", code=ErrorCode.NOT_FOUND)
        factory.check_identity_start(
            project,
            identity,
            source_session_id=caller.source_session_id,
            from_agent=caller.source_session_id is not None,
        )
        # Legacy public creates and continuations share pending-start cleanup.
        # Finish it outside the role lock because it may write the session store.
        factory.live_identity_session(project, identity)

    await asyncio.to_thread(check_existing_start)

    def prepare(identity: ProjectIdentity) -> tuple[str, RoleSessionRequest | RoleSessionReply]:
        factory.check_identity_start(
            project,
            identity,
            source_session_id=caller.source_session_id,
            from_agent=caller.source_session_id is not None,
        )
        existing = (
            factory._sessions.get_conversation(identity.active_session_id)
            if factory._sessions is not None and identity.active_session_id is not None
            else None
        )
        pending = (
            existing is not None and existing.labels.get(PROJECT_IDENTITY_PENDING_LABEL_KEY) == "1"
        )
        live = (
            existing is not None
            and not existing.archived
            and not is_session_closed(existing.labels, existing.title)
            and existing.labels.get(PROJECT_IDENTITY_LABEL_KEY) == identity.id
            and (existing.project_id == project.id or (pending and existing.project_id is None))
        )
        if live and existing is not None and not pending:
            return existing.id, RoleSessionReply(session_id=existing.id, created=False)
        fields: dict[str, Any] = {}
        if live and existing is not None:
            session_id = existing.id
        else:
            start = factory.identity_session_fields(
                project,
                identity.id,
                explicit={"project_id", "project_identity_id", "title"},
                source_session_id=caller.source_session_id,
                identity=identity,
                check_live=False,
            )
            fields = start.fields
            for field in ("agent_id", "workspace", "git"):
                if field not in fields and field in project.config:
                    fields[field] = project.config[field]
            if not fields.get("agent_id"):
                raise OmnigentError("agent_id is required", code=ErrorCode.INVALID_INPUT)
            from omnigent.factory.role_launch import require_role_launch_flags

            require_role_launch_flags(project.config.get("terminal_launch_args"))
            session_id = (
                identity.active_session_id
                if identity.active_session_id is not None and existing is None
                else uuid.uuid4().hex
            )
        return session_id, RoleSessionRequest(
            workspace_id=current_workspace_id(),
            project_id=project.id,
            identity_id=identity.id,
            session_id=session_id,
            user_id=caller.user_id,
            title=identity.name,
            fields=fields,
            identity_source=caller.source_session_id,
        )

    create_request = await asyncio.to_thread(
        factory.identities.claim_active_session, project.id, identity_id, prepare
    )
    if isinstance(create_request, RoleSessionReply):
        started = create_request
    else:
        try:
            async with asyncio.timeout(15):
                started = await request.app.state.role_sessions.create(create_request)
        except TimeoutError as exc:
            raise OmnigentError(
                "The role session is still starting; retry the request",
                code=ErrorCode.RUNNER_UNAVAILABLE,
            ) from exc
    return {
        "object": "project.identity.session",
        "identity_id": api_identity_id(identity_id),
        "session_id": started.session_id,
        "created": started.created,
    }


def create_identity_session_router(access: FactoryAccess) -> APIRouter:
    router = APIRouter(include_in_schema=False)
    # The start checks the project's owner itself, by id rather than by level.
    owner = Annotated[FactoryCaller, Depends(gate(access))]

    @router.post("/projects/{project_id}/identities/{identity_id}/session")
    async def start_session(
        request: Request,
        identity_id: Annotated[str, Path(max_length=_ID_MAX_CHARS)],
        caller: owner,
    ) -> dict[str, Any]:
        """Resume the identity's live session, or start one.

        The owner may, in person; the owner's verified agents in the project may for
        any identity but the Lead (``orchestrator``).
        """
        factory = factory_for(request, caller.project.user_id)
        return await start_identity_session(request, factory, caller, identity_id)

    return router
