"""Access to a project's board routes for callers other than its owner.

Where Factory runs for the project, Factory's level check decides: a read needs READ
and a write needs the router's ``write_level``, so a revoke, the sharing mode and the
owner's opt-out all apply. Elsewhere the feature board's membership decides, and a
viewer (a READ share) may read the board but write nothing.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from fastapi import Request

from omnigent.entities import Project
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.access import LEVEL_NAMES
from omnigent.server.auth import LEVEL_READ, AuthProvider
from omnigent.server.routes._auth_helpers import require_user
from omnigent.stores.project_store import ProjectStore
from omnigent.stores.project_store.access import refuse_viewer
from omnigent.util.uuid import InvalidUuidError, uuid_to_bytes

_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


async def _factory_runs_for(request: Request, project: Project) -> bool:
    """Whether Factory is on for the project, by the check its own routes use."""
    factory = getattr(request.app.state, "factory", None)
    return (
        factory is not None
        and factory.may_be_enabled()
        and await asyncio.to_thread(factory.project_active, project)
    )


async def factory_project(
    request: Request, projects: ProjectStore | None, project_id: str
) -> Project | None:
    """The project when Factory runs for it, else ``None``. *project_id* is a hex id."""
    if projects is None:
        return None
    project = (await asyncio.to_thread(projects.get_for_access, [project_id])).get(project_id)
    if project is None or not await _factory_runs_for(request, project):
        return None
    return project


def project_board_gate(
    projects: ProjectStore | None,
    *,
    auth_provider: AuthProvider | None,
    write_level: int,
    reading_posts: tuple[str, ...] = (),
) -> Callable[[Request], Awaitable[None]]:
    """A router dependency that applies the rules above to the path's ``project_id``.

    It does nothing for a route without a ``project_id``, or for the project's owner.

    :param reading_posts: Route path suffixes whose POST only reads, such as a search.
    """

    async def gate(request: Request) -> None:
        raw_project_id = request.path_params.get("project_id")
        if projects is None or not isinstance(raw_project_id, str):
            return
        user_id = require_user(request, auth_provider)
        if user_id is None:
            return
        try:
            project_id = uuid_to_bytes(raw_project_id).hex()
        except InvalidUuidError:
            return
        project = (await asyncio.to_thread(projects.get_for_access, [project_id])).get(project_id)
        if project is None or project.user_id == user_id:
            return
        route_path = getattr(request.scope.get("route"), "path", "")
        reading = request.method in _READ_METHODS or route_path.endswith(reading_posts)
        if await _factory_runs_for(request, project):
            needed = LEVEL_READ if reading else write_level
            factory = request.app.state.factory
            level = await asyncio.to_thread(factory.project_level, project, user_id)
            if level is None:
                raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
            if level < needed:
                raise OmnigentError(
                    f"This needs {LEVEL_NAMES[needed]} access to the project",
                    code=ErrorCode.FORBIDDEN,
                )
            return
        if not reading:
            refuse_viewer(await asyncio.to_thread(projects.role_of, project_id, user_id=user_id))

    return gate
