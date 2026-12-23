"""Linking a Space to a project's Home tab from the Lead's own session.

``home_space_id`` is an owner-only setting, so the person's route stays human-only. This is
the narrow path the Lead's tool takes instead: for a project its owner works in alone, the
Lead may link, or replace with, one of the owner's published Spaces. It never unlinks.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy.orm import Session

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.access import FactoryCaller, not_found
from omnigent.factory.project_settings import (
    HOME_SPACE_SETTING,
    factory_settings,
    home_space_id_or_none,
)

if TYPE_CHECKING:
    from omnigent.entities import Project
    from omnigent.factory.runtime import FactoryRuntime
    from omnigent.stores.space_store import SpaceStore


def _refused(message: str) -> OmnigentError:
    return OmnigentError(message, code=ErrorCode.FORBIDDEN)


def link_home_space(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    project: Project,
    *,
    space_id: str,
    space_store: SpaceStore | None,
    spaces_on: bool,
    registration: str | None,
) -> dict[str, Any]:
    """Make *space_id* the project's Home space, for the owner, from the Lead's session.

    The caller has already shown the call comes from the project's Lead in its own session.
    Every check here refuses when it can't be answered.

    :param registration: The owner's account registration, as Spaces record it.
    :raises OmnigentError: ``FORBIDDEN`` unless the person the session acts for is the
        project's owner, Spaces and the Factory beta are on, and nobody else may edit the
        project; ``NOT_FOUND`` for a Space that isn't the owner's, is a template or isn't
        published.
    """
    from omnigent.spaces.access import owned_by
    from omnigent.spaces.service import space_is_published, space_share_mode

    owner = project.user_id
    if (
        owner is None
        or caller.user_id != owner
        or not caller.is_owner
        or caller.source_session_id is None
    ):
        raise _refused("Only the project's owner can have its Home space linked")
    if not spaces_on or space_store is None or not factory.beta_ready():
        raise _refused("Spaces aren't available here")
    if home_space_id_or_none(space_id) is None:
        raise OmnigentError("space_id must be a space id", code=ErrorCode.INVALID_INPUT)
    # Before the lock on purpose: Home stays owner-only and linking grants no access to the
    # Space, so a grant landing in the window only links the owner's own Space.
    try:
        shared = factory.project_has_other_editors(project)
    except Exception as exc:
        raise _refused(
            "The project's sharing couldn't be checked, so its Home space is left"
        ) from exc
    if shared:
        raise _refused("The Home space of a project others can edit is the owner's to choose")
    space_missing = OmnigentError(
        "No published Space of the owner's with that id", code=ErrorCode.NOT_FOUND
    )
    space = space_store.get(space_id)
    if space is None or not owned_by(space, owner, registration):
        raise space_missing
    if space_share_mode(space_store, space) == "template" or not space_is_published(
        space_store, space
    ):
        raise space_missing
    previous: str | None = None

    def authorize(locked: Project, session: Session) -> None:
        # Still the owner's project on the locked row; what it replaces is read there too,
        # on every attempt, so a concurrent owner change is what the receipt names.
        nonlocal previous
        del session
        if locked.user_id != owner:
            raise not_found()
        previous = home_space_id_or_none(factory_settings(locked.config).get(HOME_SPACE_SETTING))

    updated = factory.settings.update(
        project.id,
        actor_user_id=caller.user_id,
        changes={HOME_SPACE_SETTING: space_id},
        actor_level=caller.level,
        authorize=authorize,
    )
    if updated is None:
        raise not_found()
    return {
        "object": "project.home_space",
        "home_space_id": space_id,
        "previous_home_space_id": previous,
    }
