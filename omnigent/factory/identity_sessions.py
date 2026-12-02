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
import weakref
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Request

from omnigent.db.db_models import current_workspace_id
from omnigent.entities import Conversation
from omnigent.errors import ErrorCode, OmnigentError, WrongReplicaError
from omnigent.factory.access import FactoryAccess, FactoryCaller, factory_for
from omnigent.factory.identity_store import ProjectIdentity, api_identity_id
from omnigent.factory.module import gate
from omnigent.factory.runtime import FactoryRuntime, IdentitySessionLive
from omnigent.server.schemas import ProjectSessionCreateRequest

_ID_MAX_CHARS = 64
# One start at a time per identity on this server, so two quick clicks make one session;
# across servers the binding's compare-and-set keeps one.
_starting: "weakref.WeakValueDictionary[tuple[int, str, str], asyncio.Lock]" = (
    weakref.WeakValueDictionary()
)


def _identity_to_start(
    factory: FactoryRuntime, caller: FactoryCaller, identity_id: str
) -> tuple[ProjectIdentity, Conversation | None]:
    """The identity *caller* may start, and its live session if it has one."""
    project = caller.project
    identity = factory.identities.get_identity(project.id, identity_id)
    if identity is None:
        raise OmnigentError("Identity not found", code=ErrorCode.NOT_FOUND)
    factory.check_identity_start(
        project,
        identity,
        source_session_id=caller.source_session_id,
        from_agent=caller.source_session_id is not None,
    )
    return identity, factory.live_identity_session(project, identity)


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
    found, _ = await asyncio.to_thread(_identity_to_start, factory, caller, identity_id)
    key = (current_workspace_id(), project.id, found.id)
    lock = _starting.get(key)
    if lock is None:
        lock = _starting[key] = asyncio.Lock()
    async with lock:
        # Read again under the lock: a start that just finished has bound its session.
        identity, live = await asyncio.to_thread(_identity_to_start, factory, caller, found.id)
        created = live is None
        if live is None:
            create = getattr(request.app.state, "session_create", None)
            if create is None:
                raise OmnigentError(
                    "This server can't start sessions", code=ErrorCode.RUNNER_UNAVAILABLE
                )
            body = ProjectSessionCreateRequest(
                project_id=project.id, project_identity_id=identity.id, title=identity.name
            )
            try:
                started = await create(
                    request, caller.user_id, body, identity_source=caller.source_session_id
                )
            except WrongReplicaError as exc:
                current = await asyncio.to_thread(
                    factory.identities.get_identity, project.id, identity.id
                )
                if current is not None and current.active_session_id != identity.active_session_id:
                    raise OmnigentError(
                        "The identity session was created, but its host moved before launch; "
                        "open the session to retry its launch",
                        code=ErrorCode.RUNNER_UNAVAILABLE,
                    ) from exc
                raise
            except IdentitySessionLive as busy:
                # Another server's start bound its session since the read above.
                session_id, created = busy.session_id, False
            else:
                session_id = started.id
        else:
            session_id = live.id
    await factory.wait_identity_session_ready(session_id)
    return {
        "object": "project.identity.session",
        "identity_id": api_identity_id(identity.id),
        "session_id": session_id,
        "created": created,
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
        factory = factory_for(request, caller.user_id)
        return await start_identity_session(request, factory, caller, identity_id)

    return router
