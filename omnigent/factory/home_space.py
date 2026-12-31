"""Linking a Space to a project's Home tab from the Lead's own session.

``home_space_id`` is an owner-only setting, so the person's route stays human-only. The
Lead's tool may link one of the owner's published Spaces. Shared projects accept only the
current Home or a candidate built by that project's current Lead session. It never unlinks.
The Lead may instead record such a Space as the board's Home suggestion, under the same checks.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy.orm import Session

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.access import FactoryCaller, not_found
from omnigent.factory.project_settings import (
    HOME_SPACE_SETTING,
    HOME_SPACE_SUGGESTION_DISMISSED_SETTING,
    HOME_SPACE_SUGGESTION_SETTING,
    factory_settings,
    home_space_id_or_none,
)
from omnigent.planes.home_spaces import home_space_build_matches, home_space_configuration

if TYPE_CHECKING:
    from omnigent.entities import Project
    from omnigent.factory.runtime import FactoryRuntime
    from omnigent.stores.space_store import SpaceStore


def _refused(message: str) -> OmnigentError:
    return OmnigentError(message, code=ErrorCode.FORBIDDEN)


def _require_suggestable_space(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    project: Project,
    *,
    space_id: str,
    space_store: SpaceStore | None,
    spaces_on: bool,
    registration: str | None,
) -> tuple[str, bool, str | None]:
    """Check *space_id* may become the project's Home, for the owner, from the Lead's session.

    :returns: The owner, whether the project is shared, and its Home space as read before
        the lock.
    :raises OmnigentError: as :func:`link_home_space` describes.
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
    # Before the lock on purpose: grant scans and Space storage can be slow. Only the
    # current-Home assumption needs checking again against the locked project row.
    try:
        shared = factory.project_has_other_editors(project)
    except Exception as exc:
        raise _refused(
            "The project's sharing couldn't be checked, so its Home space is left"
        ) from exc
    current_home, _ = home_space_configuration(project, None)
    if (
        shared
        and space_id != current_home
        and not home_space_build_matches(
            space_store, space_id, project.id, caller.source_session_id
        )
    ):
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
    return owner, shared, current_home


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
        project's owner, and Spaces and the Factory beta are on;
        shared projects require the current Home or this Lead session's marked candidate;
        ``NOT_FOUND`` for a Space that isn't the owner's, is a template or isn't
        published.
    """
    owner, shared, current_home = _require_suggestable_space(
        factory,
        caller,
        project,
        space_id=space_id,
        space_store=space_store,
        spaces_on=spaces_on,
        registration=registration,
    )
    relies_on_current_home = shared and space_id == current_home
    previous: str | None = None

    def authorize(locked: Project, session: Session) -> None:
        # Still the owner's project on the locked row; what it replaces is read there too,
        # on every attempt, so a concurrent owner change is what the receipt names.
        nonlocal previous
        del session
        if locked.user_id != owner:
            raise not_found()
        previous, _ = home_space_configuration(locked, None)
        if relies_on_current_home and previous != current_home:
            raise OmnigentError(
                "The Home space changed.",
                code=ErrorCode.CONFLICT,
                details={"home_space_id": previous},
            )

    updated = factory.settings.update(
        project.id,
        actor_user_id=caller.user_id,
        changes={HOME_SPACE_SETTING: space_id},
        actor_level=caller.level,
        authorize=authorize,
        home_space_caller="agent",
    )
    if updated is None:
        raise not_found()
    return {
        "object": "project.home_space",
        "home_space_id": space_id,
        "previous_home_space_id": previous,
    }


def _home_already_linked(home_space_id: str) -> OmnigentError:
    return OmnigentError(
        "The project already has a Home space",
        code=ErrorCode.CONFLICT,
        details={"home_space_id": home_space_id},
    )


def suggest_home_space(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    project: Project,
    *,
    space_id: str,
    space_store: SpaceStore | None,
    spaces_on: bool,
    registration: str | None,
) -> dict[str, Any]:
    """Record *space_id* as the Space the board offers the owner for an empty Home tab.

    It takes the Space checks :func:`link_home_space` makes, but links nothing, so it
    doesn't need a turn the owner opened.

    :raises OmnigentError: as :func:`link_home_space` does, and ``CONFLICT`` once a Home
        space is linked or the owner has hidden the suggestion.
    """
    owner, _, current_home = _require_suggestable_space(
        factory,
        caller,
        project,
        space_id=space_id,
        space_store=space_store,
        spaces_on=spaces_on,
        registration=registration,
    )
    # A suggestion needs an empty Home, so the check's current-Home exception never applies;
    # under a stale read it would skip a shared project's candidate check.
    if current_home is not None:
        raise _home_already_linked(current_home)
    previous: str | None = None

    def authorize(locked: Project, session: Session) -> None:
        nonlocal previous
        del session
        if locked.user_id != owner:
            raise not_found()
        settings = factory_settings(locked.config)
        if settings.get(HOME_SPACE_SUGGESTION_DISMISSED_SETTING) is True:
            raise OmnigentError(
                "The owner hid the Home space suggestion for this project, so don't suggest "
                "another. They can link one from the project's ⋯ menu → Home space.",
                code=ErrorCode.CONFLICT,
            )
        home, _ = home_space_configuration(locked, None)
        if home is not None:
            raise _home_already_linked(home)
        previous = home_space_id_or_none(settings.get(HOME_SPACE_SUGGESTION_SETTING))

    updated = factory.settings.update(
        project.id,
        actor_user_id=caller.user_id,
        changes={HOME_SPACE_SUGGESTION_SETTING: space_id},
        actor_level=caller.level,
        authorize=authorize,
    )
    if updated is None:
        raise not_found()
    return {
        "object": "project.home_space_suggestion",
        "home_space_suggestion_id": space_id,
        "previous_home_space_suggestion_id": previous,
    }
