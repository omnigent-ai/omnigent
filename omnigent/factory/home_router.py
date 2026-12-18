"""Which session a project's Home space sends its actions to.

The Home tab shows one Space for a Factory project. When the project's owner links that
Space as the Home space, the Space's actions go to the project's router session (the Lead
unless the owner picked another role), instead of the owner's own space session. Every
check that decides this lives here, and each one fails closed: a missing or unexpected value
means the action keeps today's routing.
"""

from __future__ import annotations

from omnigent.factory.project_settings import (
    HOME_SPACE_SETTING,
    factory_settings,
    home_space_id_or_none,
)
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.ticket_store import parse_id


def home_space_router_session(
    factory: FactoryRuntime, project_id: str, space_id: str, viewer_id: str
) -> str | None:
    """The router session's ID when *space_id* is the Home space of the project *project_id*,
    *viewer_id* owns that project alone, and its router is live; otherwise ``None``.

    The checks, in order, each one a reason to return ``None``:

    - the viewer's Factory flag is on (a flag check, no query), the project ID parses, and the
      project exists in this workspace;
    - the viewer is the project's owner;
    - Factory is on for the project (the project's Factory opt-in and its Lead, with the
      owner's beta gate), which is :meth:`FactoryRuntime.project_active`;
    - the project's settings name *space_id* as its Home space;
    - nobody but the owner holds Edit or Manage on the project, so its input is not shared;
    - the router's session is live (not archived, closed or moved out of the project).

    The caller still checks that the session is one the viewer may take the Space's actions
    from (owner-private, not shared with editors) before registering it.
    """
    # The flag check runs no query, so an owner without Factory costs nothing more here.
    if not factory.enabled_for(viewer_id) or parse_id(project_id) is None:
        return None
    project = factory.project(project_id)
    if project is None or project.user_id != viewer_id:
        return None
    if not factory.project_active(project):
        return None
    settings = factory_settings(project.config)
    if home_space_id_or_none(settings.get(HOME_SPACE_SETTING)) != space_id:
        return None
    if factory.project_has_other_editors(project):
        return None
    router = factory.live_router_session(project)
    return router.id if router is not None else None
