"""Project access: who may open a project, and at which level.

A :class:`ProjectAccessProvider` answers project-level access questions for the
Factory project work: a caller's level on a project, the projects shared with a
user, a project's grants, and the session access a project confers. Deployments
inject one through ``create_app(project_access_provider=...)``.

A project has three levels, compared as plain ints: :data:`LEVEL_READ` (viewer),
:data:`LEVEL_EDIT` (editor, which commenting needs) and :data:`LEVEL_MANAGE`
(manager). The project's owner, ``projects.user_id``, holds MANAGE. That MANAGE
isn't a grant: it isn't stored or listed, and a Manager can't revoke or lower it.
Rules only the owner may use key on ``projects.user_id``, never on a level, since
Managers hold MANAGE too.

Access checks consult the provider only while the ``factory`` release feature is
on for the caller. With it off, project access stays owner-only. Project deletion
may still ask the provider to clean up grants.

Servers with a project store default to the ``project_shares`` table. The
:class:`DefaultProjectAccessProvider` needs no table: it gives the owner MANAGE
and nobody else a level. It can't share a project, so projects stay owner-only.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Generic, Protocol, TypeVar, runtime_checkable

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

from omnigent.entities import Conversation, Project
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_READ

# The project levels, all grantable to anyone but the owner, whose MANAGE isn't a grant.
GRANTABLE_LEVELS: tuple[int, ...] = (LEVEL_READ, LEVEL_EDIT, LEVEL_MANAGE)

# Most project ids one batch call may ask about.
MAX_LEVELS_BATCH = 200

__all__ = [
    "GRANTABLE_LEVELS",
    "LEVEL_EDIT",
    "LEVEL_MANAGE",
    "LEVEL_READ",
    "MAX_LEVELS_BATCH",
    "DefaultProjectAccessProvider",
    "Grant",
    "Page",
    "ProjectAccessProvider",
    "ProjectGrantCleanup",
    "session_level_via_project",
]

ItemT = TypeVar("ItemT")


def session_level_via_project(project_level: int | None) -> int | None:
    """The session level a project level confers on the project's sessions.

    MANAGE and EDIT confer EDIT, READ confers READ, and any other value confers
    nothing. The owner's access to their own sessions comes from owning those
    sessions, not from this mapping.
    """
    if project_level in (LEVEL_MANAGE, LEVEL_EDIT):
        return LEVEL_EDIT
    if project_level == LEVEL_READ:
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
    """Pluggable project access, consulted only while ``factory`` is on for the caller.

    The owner's MANAGE comes from ``projects.user_id`` and isn't a grant: providers
    don't store it, :meth:`grants` never lists it, and nobody can revoke or lower it.
    Owner-only rules check ``projects.user_id``; never infer the owner from MANAGE.
    """

    def level(self, project: Project, user_id: str | None) -> int | None:
        """Return *user_id*'s level on *project*, MANAGE for its owner, or ``None``."""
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
        """Return a page of *project*'s grants; the owner holds none, so is never listed."""
        ...

    def grant(self, project: Project, user_id: str, level: int, *, actor: str) -> None:
        """Grant *user_id* *level* on *project*, replacing any earlier grant.

        Must refuse a grant naming the project's owner, whose MANAGE can't be lowered.
        """
        ...

    def revoke(self, project: Project, user_id: str, *, actor: str) -> None:
        """Remove *user_id*'s grant on *project*; a missing grant is not an error.

        Revoking never removes the owner's MANAGE, which isn't a grant.
        """
        ...

    def session_levels(
        self,
        user_id: str,
        session_ids: Sequence[str],
        *,
        sessions: Mapping[str, Conversation] | None = None,
    ) -> dict[str, int]:
        """Return the session level each session's project gives *user_id*, leaving out the rest.

        Values come from :func:`session_level_via_project`, so they are READ or EDIT.
        Callers combine them with the session's own level using ``max``.
        Optional *sessions* supplies already-loaded rows, with ``workspace``, for policy checks;
        a supplied row without one counts as an unknown directory and isn't re-read.
        """
        ...

    def on_project_created(self, project: Project) -> None:
        """Prepare provider state for a new project."""
        ...

    def on_project_deleted(self, project: Project) -> None:
        """Drop provider state for a deleted project."""
        ...


@runtime_checkable
class ProjectGrantCleanup(Protocol):
    """Optional grant cleanup within the project deletion transaction."""

    def cleanup_project_grants(self, project: Project, *, session: Session) -> bool:
        """Clean up one batch of grants in the project deletion transaction.

        Return True when finished. False commits the batch and asks the caller to
        retry deletion. This hook must tolerate transaction retries; external
        side effects belong in the provider's ``on_project_deleted`` after the commit.
        """
        ...


def _check_page_limit(limit: int) -> None:
    if limit < 1:
        raise ValueError("limit must be positive")


class DefaultProjectAccessProvider:
    """The default project access, with no table: the owner holds :data:`LEVEL_MANAGE`.

    Nobody else holds a level, listings are empty and granting is refused, so
    projects stay owner-only because they can't be shared.
    """

    def level(self, project: Project, user_id: str | None) -> int | None:
        return LEVEL_MANAGE if project.user_id == user_id else None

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

    def session_levels(
        self,
        user_id: str,
        session_ids: Sequence[str],
        *,
        sessions: Mapping[str, Conversation] | None = None,
    ) -> dict[str, int]:
        del user_id, session_ids, sessions
        return {}

    def on_project_created(self, project: Project) -> None:
        del project

    def on_project_deleted(self, project: Project) -> None:
        del project

    def cleanup_project_grants(self, project: Project, *, session: Session) -> bool:
        del project, session
        return True
