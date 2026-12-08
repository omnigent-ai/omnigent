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
from omnigent.entities import Agent, Conversation
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.access import FactoryAccess, FactoryCaller, factory_for
from omnigent.factory.agent_rules import usable_by_identities
from omnigent.factory.identity_store import ProjectIdentity, api_identity_id
from omnigent.factory.module import gate
from omnigent.factory.runtime import FactoryRuntime, IdentitySessionLive
from omnigent.native.native_coding_agents import NATIVE_CODING_AGENTS
from omnigent.server.auth import RESERVED_USER_LOCAL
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


def default_project_agent(request: Request, factory: FactoryRuntime) -> Agent | None:
    """Choose the first registered native agent allowed by the server."""
    suppressed = getattr(request.app.state, "suppressed_agent_names", ())
    for native in NATIVE_CODING_AGENTS:
        if native.agent_name in suppressed:
            continue
        agent = factory.agent_store.get_by_name(native.agent_name) if factory.agent_store else None
        if agent is not None and agent.operator_authored:
            return agent
    return None


def _default_agent_for(
    request: Request,
    factory: FactoryRuntime,
    caller: FactoryCaller,
    project: Any,
    identity: ProjectIdentity,
) -> str | None:
    """The agent to start *identity* with when neither it nor its project saved one.

    A role with a saved selection keeps it. Without one, the server's first native agent
    runs it, once a host that could run it is online.

    :raises OmnigentError: ``FACTORY_ROLE_AGENT_REQUIRED`` when no host is online or no
        native agent is usable.
    """
    saved = (
        identity.agent_id
        or identity.session_overrides.get("agent_id")
        or project.config.get("agent_id")
    )
    if saved:
        return None
    saved_host = identity.session_overrides.get("host_id") or project.config.get("host_id")
    sandbox = saved_host == "__sandbox__" or project.config.get("host_type") == "managed"
    hosts = getattr(request.app.state, "host_store", None)
    if saved_host and not sandbox and hosts is not None:
        from omnigent.server.routes._host_launch import resolve_host_owner

        resolve_host_owner(user_id=caller.user_id, host_id=saved_host, host_store=hosts)
    online = (
        hosts.is_online(saved_host)
        if hosts is not None and saved_host and not sandbox
        else hosts.owner_may_have_online_host(project.user_id or RESERVED_USER_LOCAL)
        if hosts is not None and not sandbox
        else False
    )
    if not online and not sandbox:
        raise OmnigentError(
            f"Connect a host to start the {identity.name}",
            code=ErrorCode.FACTORY_ROLE_AGENT_REQUIRED,
        )
    agent = default_project_agent(request, factory)
    if agent is None:
        raise OmnigentError(
            f"Choose an agent for the {identity.name}",
            code=ErrorCode.FACTORY_ROLE_AGENT_REQUIRED,
        )
    if not usable_by_identities(agent, project):
        raise OmnigentError(
            "Choose an agent for this role", code=ErrorCode.FACTORY_ROLE_AGENT_REQUIRED
        )
    return agent.id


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
            # Set only when chosen here: an explicit agent_id would skip the project's defaults.
            default_agent = _default_agent_for(request, factory, caller, project, identity)
            if default_agent is not None:
                body = body.model_copy(update={"agent_id": default_agent})
            try:
                started = await create(
                    request, caller.user_id, body, identity_source=caller.source_session_id
                )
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

    @router.post("/projects/{project_id}/factory/identities/{identity_id}/session")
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
