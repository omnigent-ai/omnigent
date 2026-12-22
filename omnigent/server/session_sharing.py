"""Server policy for granting another user or group access to a session.

The session share route applies these checks. Automations that share their runs
reuse them when they save and when they run. The functions take ``app.state`` and
plain values, not a request, so background paths can call them too.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import (
    LEVEL_EDIT,
    LEVEL_MANAGE,
    LEVEL_OWNER,
    LEVEL_READ,
    RESERVED_USER_LOCAL,
    RESERVED_USER_PUBLIC,
    SharingMode,
    workspace_sharing_blocked,
)
from omnigent.server.sharing_settings import PublicSharingMaxLevel

_logger = logging.getLogger(__name__)

# Levels a read-only sharing mode allows. Downstream deployments may patch this to add levels.
READ_ONLY_MODE_LEVELS: frozenset[int] = frozenset({LEVEL_READ})

# Levels an automation may grant; Edit would turn off its runs' orchestration. The
# permission store enforces it; widening it needs no migration.
SCHEDULED_TASK_GRANT_LEVELS: frozenset[int] = frozenset({LEVEL_READ})

# Levels a saved workflow may grant: people it is shared with view, run and copy it.
# The permission store enforces it; widening it needs no migration.
WORKFLOW_GRANT_LEVELS: frozenset[int] = frozenset({LEVEL_READ})

# Levels a space may grant: Can view, Can edit (records and versions) and Can manage.
# "Can use as template": create one's own space from its published code, without opening it.
# Below Can view, so a grant at any other level (or a group's) gives more.
LEVEL_SPACE_TEMPLATE = 0
SPACE_GRANT_LEVELS: frozenset[int] = frozenset(
    {LEVEL_SPACE_TEMPLATE, LEVEL_READ, LEVEL_EDIT, LEVEL_MANAGE}
)
# Levels a read-only sharing mode allows for a space on top of Can view: "Can use as template",
# which gives less than Can view (published code only, never the space's data). Only space
# grants add this; sessions, automations and workflows get READ_ONLY_MODE_LEVELS alone.
SPACE_EXTRA_READ_ONLY_LEVELS: frozenset[int] = frozenset({LEVEL_SPACE_TEMPLATE})
# The levels each share mode takes: a template-mode space only "Can use as template".
SPACE_GRANT_LEVELS_BY_MODE: dict[str, frozenset[int]] = {
    "space": frozenset({LEVEL_READ, LEVEL_EDIT, LEVEL_MANAGE}),
    "template": frozenset({LEVEL_SPACE_TEMPLATE}),
}


def factory_project_ids(storage_location: str, project_ids: list[str]) -> set[str]:
    """Factory-enabled projects among bounded primary-key candidates, without a Lead read."""
    from itertools import batched

    from omnigent.stores.project_store import factory_config_enabled
    from omnigent.stores.project_store.access import MAX_LEVELS_BATCH
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

    projects = SqlAlchemyProjectStore(storage_location)
    return {
        project.id
        for chunk in batched(dict.fromkeys(project_ids), MAX_LEVELS_BATCH)
        for project in projects.get_for_access(chunk).values()
        if factory_config_enabled(project.config)
    }


def require_session_share_allowed(storage_location: str, project_id: str | None) -> None:
    """Refuse session grants in a Factory project; its project's Share manages access."""
    if project_id and factory_project_ids(storage_location, [project_id]):
        raise OmnigentError(
            "This session gets access from its Factory project. Use the project's Share instead.",
            code=ErrorCode.FORBIDDEN,
        )


def is_reserved_grantee(user_id: str) -> bool:
    """Whether *user_id* names the local user or the public, ignoring case and outer space.

    A database collation can match more variants, such as accented ones on MySQL.
    """
    return user_id.strip().casefold() in (RESERVED_USER_LOCAL, RESERVED_USER_PUBLIC)


def _sharing_mode(state: Any) -> SharingMode:
    """Return the live sharing mode from ``app.state``; ``ON`` when hand-built without it."""
    return getattr(state, "sharing_mode", lambda: SharingMode.ON)()


def require_sharing_mode_allows_grant(
    state: Any,
    *,
    level: int,
    load_workspace: Callable[[], str | None],
    allow_unknown_workspace: bool = True,
    also_read_only: frozenset[int] = frozenset(),
) -> None:
    """Raise unless the sharing mode allows a new grant at *level*.

    Only new grants are gated; revoking, listing and owner grants never call this.
    The mode is read once. Checks run in this order: ``OFF`` refuses everything;
    ``RESTRICTED_READ_ONLY`` refuses a home or root workspace, even for read, and an
    unknown one unless *allow_unknown_workspace*; read-only modes refuse any level
    outside :data:`READ_ONLY_MODE_LEVELS` and *also_read_only*.

    :param state: ``app.state``, which carries the live policy callables.
    :param level: The level to grant, e.g. ``LEVEL_READ``.
    :param load_workspace: Returns the session's working directory, or ``None`` when
        unknown. Called only under ``RESTRICTED_READ_ONLY``, so a store read happens
        only when the policy needs it.
    :param allow_unknown_workspace: Whether ``RESTRICTED_READ_ONLY`` allows a grant
        without a known workspace. The session share route allows it; automation
        runs fail closed instead.
    :param also_read_only: Levels the caller's resource adds to what read-only modes allow
        (a space: :data:`SPACE_EXTRA_READ_ONLY_LEVELS`). Read at call time with
        :data:`READ_ONLY_MODE_LEVELS`, so a deployment that patches that constant still applies.
    :raises OmnigentError: ``FORBIDDEN`` naming the refused policy.
    """
    mode = _sharing_mode(state)
    if mode == SharingMode.OFF:
        raise OmnigentError(
            "Sharing has been disabled for this Omnigent server.",
            code=ErrorCode.FORBIDDEN,
        )
    if mode == SharingMode.RESTRICTED_READ_ONLY:
        workspace = load_workspace()
        # A home or root directory is too broad to expose, even read-only.
        if workspace_sharing_blocked(workspace):
            raise OmnigentError(
                "This session's working directory (a home or root directory) "
                "cannot be shared on this Omnigent server.",
                code=ErrorCode.FORBIDDEN,
            )
        if not workspace and not allow_unknown_workspace:
            raise OmnigentError(
                "This session has no known working directory, so it cannot be shared "
                "on this Omnigent server.",
                code=ErrorCode.FORBIDDEN,
            )
    read_only = mode in (SharingMode.READ_ONLY, SharingMode.RESTRICTED_READ_ONLY)
    if read_only and level not in READ_ONLY_MODE_LEVELS | also_read_only:
        raise OmnigentError(
            "Sharing is limited to read-only access on this Omnigent server.",
            code=ErrorCode.FORBIDDEN,
        )


def require_public_grant_allowed(state: Any, *, level: int) -> None:
    """Raise unless a ``__public__`` grant at *level* is allowed.

    Checks the public-access kill switch first, then the public ceiling. The kill
    switch is independent of the sharing mode, so user-to-user sharing still works
    when it is off. Call :func:`require_sharing_mode_allows_grant` first.

    :param state: ``app.state``, which carries ``public_sharing`` and
        ``public_sharing_max_level``; a hand-built state defaults to enabled, read.
    :param level: The level to grant, e.g. ``LEVEL_READ``.
    :raises OmnigentError: ``FORBIDDEN`` when the kill switch is off, or
        ``INVALID_INPUT`` when *level* is above the ceiling.
    """
    if not getattr(state, "public_sharing", lambda: True)():
        raise OmnigentError(
            "Public access has been disabled for this Omnigent server.",
            code=ErrorCode.FORBIDDEN,
        )
    ceiling = getattr(state, "public_sharing_max_level", lambda: PublicSharingMaxLevel.READ)()
    if level > ceiling.level:
        raise OmnigentError(
            f"Public access is limited to {ceiling.value} (level {ceiling.level})",
            code=ErrorCode.INVALID_INPUT,
        )


def _is_public_grantee(user_id: str) -> bool:
    """Whether *user_id* names the public grantee, ignoring case and outer space."""
    return user_id.strip().casefold() == RESERVED_USER_PUBLIC


# Most grants a continuation fork copies; more is refused rather than copied in part.
CONTINUATION_MAX_GRANTS = 100


def drop_disallowed_continuation_grants(
    state: Any,
    grants: dict[str, int],
    *,
    load_workspace: Callable[[], str | None],
    allow_unknown_workspace: bool = True,
) -> dict[str, int]:
    """Return the *grants* a continuation may keep under the current sharing policy.

    Each non-owner grant passes the checks a new share does: the sharing mode and,
    for ``__public__`` (including case/whitespace variants), the public switch and
    ceiling. A grant a check refuses is dropped rather than failing the continuation.
    The owner's grant is kept so the continuation stays owned. Policy callables and
    *load_workspace* are read at most once per continuation.

    :param state: ``app.state``, which carries the live policy callables.
    :param grants: The source session's grants, as grantee to level.
    :param load_workspace: Returns the session's working directory, or ``None`` when unknown.
    :param allow_unknown_workspace: Whether ``RESTRICTED_READ_ONLY`` keeps a grant when the
        working directory is unknown. ``False`` drops it, failing closed.
    :returns: The grants to copy, in their original order.
    """
    if not any(level != LEVEL_OWNER for level in grants.values()):
        return dict(grants)

    mode = _sharing_mode(state)
    workspace = load_workspace() if mode == SharingMode.RESTRICTED_READ_ONLY else None
    has_public = any(
        _is_public_grantee(grantee) and level != LEVEL_OWNER for grantee, level in grants.items()
    )
    need_public = has_public and mode != SharingMode.OFF
    public_enabled = getattr(state, "public_sharing", lambda: True)() if need_public else True
    public_ceiling = (
        getattr(state, "public_sharing_max_level", lambda: PublicSharingMaxLevel.READ)()
        if need_public and public_enabled
        else PublicSharingMaxLevel.READ
    )
    snapshot = SimpleNamespace(
        sharing_mode=lambda: mode,
        public_sharing=lambda: public_enabled,
        public_sharing_max_level=lambda: public_ceiling,
    )

    kept: dict[str, int] = {}
    for grantee, level in grants.items():
        if level != LEVEL_OWNER:
            try:
                _require_continuation_grant_allowed(
                    snapshot,
                    grantee=grantee,
                    level=level,
                    load_workspace=lambda: workspace,
                    allow_unknown_workspace=allow_unknown_workspace,
                )
            except OmnigentError as exc:
                _logger.info(
                    "Dropped a level-%s grant copying onto a continuation: %s",
                    level,
                    exc.message,
                )
                continue
        kept[grantee] = level
    return kept


def _require_continuation_grant_allowed(
    state: Any,
    *,
    grantee: str,
    level: int,
    load_workspace: Callable[[], str | None],
    allow_unknown_workspace: bool = True,
) -> None:
    """Raise unless a new grant of *level* to *grantee* passes the session share route's checks."""
    require_sharing_mode_allows_grant(
        state,
        level=level,
        load_workspace=load_workspace,
        allow_unknown_workspace=allow_unknown_workspace,
    )
    if _is_public_grantee(grantee):
        require_public_grant_allowed(state, level=level)
