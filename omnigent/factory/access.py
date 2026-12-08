"""Gate Factory routes by the project owner's flag, opt-in and the caller's grant.

A globally disabled Factory runs no query. Otherwise the project row identifies the
owner before any Factory data is read. Shared visitors do not need their own opt-in.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from fastapi import Request

from omnigent.entities import Project
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.ticket_store import EventActor
from omnigent.server.assistant_source import assistant_source
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_READ, AuthProvider
from omnigent.server.routes._agent_origin import require_agent_origin
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.routes.scheduled_task_permissions import request_from_agent
from omnigent.stores import ConversationStore, PermissionStore

#: How each level is shown to people.
LEVEL_NAMES = {
    LEVEL_READ: "Viewer",
    LEVEL_EDIT: "Editor",
    LEVEL_MANAGE: "Manager",
}


@dataclass(frozen=True)
class FactoryCaller:
    """Who is calling a Factory route, on which project, at what level.

    :param user_id: The caller, or ``None`` on a single-user server.
    :param project: The project, read whoever owns it.
    :param level: The caller's level on it, READ, EDIT or MANAGE; MANAGE for its owner,
        which a Manager holds too, so :attr:`is_owner` never reads it.
    :param source_session_id: The verified agent session the request came from, or
        ``None`` for a person.
    :param assistant: The source is the person's own verified Otto, giving their
        sign-offs for them.
    """

    user_id: str | None
    project: Project
    level: int
    source_session_id: str | None = None
    assistant: bool = False

    @property
    def is_owner(self) -> bool:
        """Whether the caller owns the project, by ``projects.user_id``, never a level."""
        return self.project.user_id == self.user_id

    @property
    def actor(self) -> EventActor:
        """The caller as recorded on activity it causes."""
        return EventActor(user_id=self.user_id, session_id=self.source_session_id)


@dataclass(frozen=True)
class FactoryAccess:
    """What a Factory router needs to authenticate callers."""

    auth_provider: AuthProvider | None
    conversation_store: ConversationStore
    permission_store: PermissionStore | None


def not_found() -> OmnigentError:
    return OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)


def available_factory(request: Request) -> FactoryRuntime:
    """The server's Factory unless globally disabled. Runs no query."""
    factory: FactoryRuntime | None = getattr(request.app.state, "factory", None)
    if factory is None or not factory.may_be_enabled():
        raise not_found()
    return factory


def factory_for(request: Request, user_id: str | None) -> FactoryRuntime:
    """The server's Factory when it's on for the project owner *user_id*. Runs no query.

    :raises OmnigentError: ``NOT_FOUND`` otherwise.
    """
    factory: FactoryRuntime | None = getattr(request.app.state, "factory", None)
    if factory is None or not factory.enabled_for(user_id):
        raise not_found()
    return factory


async def require_project(
    request: Request,
    project_id: str,
    access: FactoryAccess,
    *,
    min_level: int = LEVEL_READ,
    human_only: bool = False,
    owner_only: bool = False,
    active: bool = True,
    cleanup: bool = False,
) -> FactoryCaller:
    """Pass the Factory gate for *project_id*, or raise.

    :param min_level: The least level the route needs.
    :param human_only: Refuse requests a runner makes for an agent.
    :param owner_only: Only the project's owner, by ``projects.user_id``, may call; a
        Manager can't.
    :param active: Require the project to have turned Factory on; only the opt-in
        itself is reachable without it.
    :param cleanup: Allow human Manager cleanup even when feature flags are disabled.
    :raises OmnigentError: ``NOT_FOUND`` while Factory is off for the project owner or the
        project, or without access; ``FORBIDDEN`` for a caller who can see the
        project but lacks the level, or an agent on a route for people.
    """
    if cleanup:
        min_level = max(min_level, LEVEL_MANAGE)
        human_only = True
    user_id = require_user(request, access.auth_provider)
    factory = (
        getattr(request.app.state, "factory", None) if cleanup else available_factory(request)
    )
    if factory is None:
        raise not_found()

    def resolve() -> FactoryCaller:
        caller = project_access(
            factory,
            project_id,
            user_id,
            min_level=min_level,
            owner_only=owner_only,
            active=active,
            cleanup=cleanup,
        )
        from_agent = request_from_agent(request)
        # On an owner-only route, the owner's own Otto acts as the owner; no other agent does.
        if human_only and from_agent and not (owner_only and assistant_source(request)):
            raise OmnigentError(
                "Only a person can do this, not an agent", code=ErrorCode.FORBIDDEN
            )
        # An agent's request must name the session it came from, bound to its runner.
        source = (
            require_agent_origin(
                request,
                action="Factory requests from an agent",
                owner=user_id or "",
                auth_provider=access.auth_provider,
                conversation_store=access.conversation_store,
                permission_store=access.permission_store,
                required=True,
            )
            if from_agent
            else None
        )
        return FactoryCaller(user_id, caller.project, caller.level, source)

    return await asyncio.to_thread(resolve)


def project_access(
    factory: FactoryRuntime,
    project_id: str,
    user_id: str | None,
    *,
    min_level: int = LEVEL_READ,
    owner_only: bool = False,
    active: bool = True,
    cleanup: bool = False,
) -> FactoryCaller:
    """Resolve project access for HTTP and browser updates, without caching grants."""
    if not cleanup and not factory.may_be_enabled():
        raise not_found()
    project = factory.project(project_id, refresh_gate=not cleanup)
    if (
        project is None
        or (not cleanup and not factory.enabled_for(project.user_id))
        or (not cleanup and active and not factory.project_active(project))
    ):
        raise not_found()
    if owner_only:
        level = LEVEL_MANAGE if project.user_id == user_id else None
    else:
        level = (
            factory.project_cleanup_level(project, user_id)
            if cleanup
            else factory.project_level(project, user_id)
        )
    if level is None:
        raise not_found()
    if level < min_level:
        raise OmnigentError(
            f"This needs {LEVEL_NAMES[min_level]} access to the project",
            code=ErrorCode.FORBIDDEN,
        )
    return FactoryCaller(user_id, project, level)
