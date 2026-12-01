"""Project access: who may open a project, and at which level.

A :class:`ProjectAccessProvider` answers project-level access questions for the
Factory project work: a caller's level on a project, the projects shared with a
user, a project's grants, and the session access a project confers. Deployments
inject one through ``create_app(project_access_provider=...)``.

Callers consult the provider only while the ``factory`` release feature is on
for the caller. With it off, project access stays owner-only, exactly as the
project store scopes it, and the provider is never called.

Servers with a project store default to the ``project_shares`` table. The
:class:`OwnerOnlyProjectAccessProvider` keeps owner-only behavior with no table:
a project's owner holds :data:`LEVEL_OWNER`, nobody else holds a level, and no
project can be shared.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Generic, Protocol, TypeVar, runtime_checkable

from omnigent.entities import Project
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import (
    LEVEL_COMMENT,
    LEVEL_EDIT,
    LEVEL_MANAGE,
    LEVEL_OWNER,
    LEVEL_READ,
    level_rank,
    level_satisfies,
)

# Grantable project levels; the owner comes from ``projects.user_id`` and is never granted.
GRANTABLE_LEVELS: tuple[int, ...] = (LEVEL_READ, LEVEL_COMMENT, LEVEL_EDIT, LEVEL_MANAGE)

# Most project ids one batch call may ask about.
MAX_LEVELS_BATCH = 200

__all__ = [
    "GRANTABLE_LEVELS",
    "LEVEL_COMMENT",
    "LEVEL_EDIT",
    "LEVEL_MANAGE",
    "LEVEL_OWNER",
    "LEVEL_READ",
    "MAX_LEVELS_BATCH",
    "Grant",
    "OwnerOnlyProjectAccessProvider",
    "Page",
    "ProjectAccessProvider",
    "higher_level",
    "level_rank",
    "level_satisfies",
    "session_level_via_project",
]

ItemT = TypeVar("ItemT")


def higher_level(first: int | None, second: int | None) -> int | None:
    """The more privileged of two levels by rank, never by number (COMMENT is 5).

    An unknown level ranks as no access, so it never wins over a known one.
    """
    if level_rank(second) > level_rank(first):
        return second
    return first if level_rank(first) > 0 else None


def session_level_via_project(project_level: int | None) -> int | None:
    """The session level a project level confers on the project's sessions.

    The owner gets MANAGE; everyone else gets their project level capped at EDIT.
    COMMENT confers READ, since session permissions have no comment level.
    Unknown levels confer nothing.
    """
    if project_level == LEVEL_OWNER:
        return LEVEL_MANAGE
    if level_satisfies(project_level, LEVEL_EDIT):
        return LEVEL_EDIT
    if level_satisfies(project_level, LEVEL_READ):
        return LEVEL_READ
    return None


@dataclass(frozen=True)
class Page(Generic[ItemT]):
    """One keyset page of a provider listing.

    :param items: The items on this page, in the provider's stable order.
    :param next_cursor: Pass it back as ``after`` for the next page; ``None`` on the last one.
    """

    items: list[ItemT]
    next_cursor: str | None = None


@dataclass(frozen=True)
class Grant:
    """A user's granted level on a project.

    :param user_id: The grantee.
    :param level: One of :data:`GRANTABLE_LEVELS`.
    :param granted_by: Who granted it, when the provider records that.
    """

    user_id: str
    level: int
    granted_by: str | None = None


@runtime_checkable
class ProjectAccessProvider(Protocol):
    """Pluggable project access, consulted only while ``factory`` is on for the caller."""

    def level(self, project: Project, user_id: str | None) -> int | None:
        """Return *user_id*'s ``LEVEL_*`` on *project*, or ``None`` without access."""
        ...

    def levels(self, project_ids: Sequence[str], user_id: str) -> dict[str, int]:
        """Return the levels granted to *user_id* beyond ownership on up to
        :data:`MAX_LEVELS_BATCH` projects.

        Like :meth:`grants` and :meth:`shared_with_me`, this covers only granted
        access: projects the user owns are left out (callers know those from the
        project store), as are projects the user can't open.
        """
        ...

    def shared_with_me(self, user_id: str, *, after: str | None, limit: int) -> Page[str]:
        """Return a page of ids of projects shared with *user_id*, excluding owned ones."""
        ...

    def grants(self, project: Project, *, after: str | None, limit: int) -> Page[Grant]:
        """Return a page of *project*'s grants, excluding its owner."""
        ...

    def grant(self, project: Project, user_id: str, level: int, *, actor: str) -> None:
        """Grant *user_id* *level* on *project*, replacing any earlier grant."""
        ...

    def revoke(self, project: Project, user_id: str, *, actor: str) -> None:
        """Remove *user_id*'s grant on *project*; a missing grant is not an error."""
        ...

    def session_levels(self, user_id: str, session_ids: Sequence[str]) -> dict[str, int]:
        """Return the session level each session's project gives *user_id*, leaving out the rest.

        Values are session levels from :func:`session_level_via_project`: READ, EDIT,
        or MANAGE for the project owner, never COMMENT or OWNER. Callers combine them
        with the session's own permissions by rank (:func:`higher_level`), not ``max``.
        """
        ...

    def on_project_created(self, project: Project) -> None:
        """Prepare provider state for a new project."""
        ...

    def on_project_deleted(self, project: Project) -> None:
        """Drop provider state for a deleted project."""
        ...


def _check_page_limit(limit: int) -> None:
    if limit < 1:
        raise ValueError("limit must be positive")


class OwnerOnlyProjectAccessProvider:
    """Owner-only project access with no table: the default, matching owner-private projects.

    The owner holds :data:`LEVEL_OWNER`; nobody else holds a level, listings are empty,
    and granting is refused.
    """

    def level(self, project: Project, user_id: str | None) -> int | None:
        return LEVEL_OWNER if project.user_id == user_id else None

    def levels(self, project_ids: Sequence[str], user_id: str) -> dict[str, int]:
        # Nothing is ever granted beyond ownership, so there are no levels to report.
        if len(project_ids) > MAX_LEVELS_BATCH:
            raise ValueError(f"at most {MAX_LEVELS_BATCH} project ids per call")
        del user_id
        return {}

    def shared_with_me(self, user_id: str, *, after: str | None, limit: int) -> Page[str]:
        del user_id, after
        _check_page_limit(limit)
        return Page(items=[])

    def grants(self, project: Project, *, after: str | None, limit: int) -> Page[Grant]:
        del project, after
        _check_page_limit(limit)
        return Page(items=[])

    def grant(self, project: Project, user_id: str, level: int, *, actor: str) -> None:
        del project, user_id, level, actor
        raise OmnigentError(
            "this server doesn't support sharing projects", code=ErrorCode.FORBIDDEN
        )

    def revoke(self, project: Project, user_id: str, *, actor: str) -> None:
        # Nothing was ever granted, so there is nothing to remove.
        del project, user_id, actor

    def session_levels(self, user_id: str, session_ids: Sequence[str]) -> dict[str, int]:
        del user_id, session_ids
        return {}

    def on_project_created(self, project: Project) -> None:
        del project

    def on_project_deleted(self, project: Project) -> None:
        del project
