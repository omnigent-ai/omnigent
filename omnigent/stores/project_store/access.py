"""Project access: membership, and who may open a project at which level.

A project's owner, ``projects.user_id``, may share it with users as a ``member``
or a ``manager``; a Manager may also invite and remove ordinary members.
Everything else owner-only stays with the owner. The helpers here are shared by
the project, ticket, conversation and permission stores so every gate agrees on
who may open a project and the sessions filed in it.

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

Callers consult the provider only while the ``factory`` release feature is on
for the caller. With it off, project access stays owner-only, exactly as the
project store scopes it, and the provider is never called.

Servers with a project store default to the ``project_shares`` table. The
:class:`DefaultProjectAccessProvider` needs no table: it gives the owner MANAGE
and nobody else a level. It can't share a project, so projects stay owner-only.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Generic, Literal, Protocol, TypeVar, runtime_checkable

from sqlalchemy import ColumnElement, Select, asc, func, or_, select, union
from sqlalchemy.orm import QueryableAttribute, Session

from omnigent.db.db_models import (
    SqlConversationMetadata,
    SqlProject,
    SqlProjectShare,
    SqlSessionPermission,
    current_workspace_id,
)
from omnigent.entities import Project
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_OWNER, LEVEL_READ

# The project levels, all grantable to anyone but the owner, whose MANAGE isn't a grant.
GRANTABLE_LEVELS: tuple[int, ...] = (LEVEL_READ, LEVEL_EDIT, LEVEL_MANAGE)

# Most project ids one batch call may ask about.
MAX_LEVELS_BATCH = 200

__all__ = [
    "GRANTABLE_LEVELS",
    "LEVEL_EDIT",
    "LEVEL_MANAGE",
    "LEVEL_OWNER",
    "LEVEL_READ",
    "MAX_LEVELS_BATCH",
    "SHARE_ROLES",
    "WRITE_ROLES",
    "DefaultProjectAccessProvider",
    "Grant",
    "Page",
    "ProjectAccessProvider",
    "ProjectRole",
    "ShareRole",
    "accessible_project_ids",
    "can_write",
    "find_share",
    "matching_shares",
    "project_conversation_ids",
    "project_role",
    "project_session_owners",
    "refuse_viewer",
    "same_member",
    "same_user_id",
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

    def session_levels(self, user_id: str, session_ids: Sequence[str]) -> dict[str, int]:
        """Return the session level each session's project gives *user_id*, leaving out the rest.

        Values come from :func:`session_level_via_project`, so they are READ or EDIT.
        Callers combine them with the session's own level using ``max``.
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

    def session_levels(self, user_id: str, session_ids: Sequence[str]) -> dict[str, int]:
        del user_id, session_ids
        return {}

    def on_project_created(self, project: Project) -> None:
        del project

    def on_project_deleted(self, project: Project) -> None:
        del project


ProjectRole = Literal["owner", "manager", "member", "viewer"]
ShareRole = Literal["manager", "member"]
SHARE_ROLES: tuple[ShareRole, ...] = ("member", "manager")
#: The roles that may write to a project's board, identities and settings. A viewer reads only.
WRITE_ROLES: frozenset[str] = frozenset({"owner", "manager", "member"})


def can_write(role: ProjectRole | None) -> bool:
    """Whether a caller holding *role* may write to the project; ``False`` without access."""
    return role in WRITE_ROLES


def refuse_viewer(role: ProjectRole | None, action: str = "change this project") -> None:
    """Refuse a viewer's write: READ grants no writes. Callers check visibility first."""
    if role == "viewer":
        raise OmnigentError(f"Viewers can't {action}", code=ErrorCode.FORBIDDEN)


def same_member(
    column: ColumnElement[str] | QueryableAttribute[str], user_id: str
) -> ColumnElement[bool]:
    """Match a stored member ID to a signed-in ID, ignoring letter case.

    A sign-in header may carry ``Ann@example.com`` while the owner typed ``ann@example.com``.
    """
    return func.lower(column) == func.lower(user_id)


def same_user_id(left: str | None, right: str | None) -> bool:
    """Whether two user IDs name the same person, ignoring letter case."""
    return left is not None and right is not None and left.lower() == right.lower()


def find_share(
    session: Session, workspace_id: int, project_id: str, user_id: str
) -> SqlProjectShare | None:
    """Return *user_id*'s share of a project: an exact match, else one differing in case."""
    exact = session.get(SqlProjectShare, (workspace_id, project_id, user_id))
    if exact is not None:
        return exact
    return session.scalar(
        select(SqlProjectShare)
        .where(
            SqlProjectShare.workspace_id == workspace_id,
            SqlProjectShare.project_id == project_id,
            same_member(SqlProjectShare.user_id, user_id),
        )
        .order_by(asc(SqlProjectShare.created_at), asc(SqlProjectShare.user_id))
        .limit(1)
    )


def matching_shares(
    session: Session, workspace_id: int, project_id: str, user_id: str
) -> list[SqlProjectShare]:
    """Every share of a project naming *user_id* in any letter case, an exact match first."""
    rows = session.scalars(
        select(SqlProjectShare)
        .where(
            SqlProjectShare.workspace_id == workspace_id,
            SqlProjectShare.project_id == project_id,
            same_member(SqlProjectShare.user_id, user_id),
        )
        .order_by(asc(SqlProjectShare.created_at), asc(SqlProjectShare.user_id))
    ).all()
    return sorted(rows, key=lambda share: share.user_id != user_id)


def project_role(
    session: Session, row: SqlProject | None, user_id: str | None
) -> ProjectRole | None:
    """Return the caller's role on a loaded project row, or ``None`` without access.

    A READ share is a ``viewer``, which may read the board and write nothing. A share
    at an unknown level gives no access, as Factory's grants do.
    """
    if row is None:
        return None
    if row.user_id == user_id:
        return "owner"
    if user_id is None:
        return None
    share = find_share(session, row.workspace_id, row.id, user_id)
    if share is None or share.level not in GRANTABLE_LEVELS:
        return None
    if share.level == LEVEL_READ:
        return "viewer"
    if share.level == LEVEL_MANAGE or share.role == "manager":
        return "manager"
    return "member"


def accessible_project_ids(user_id: str | None) -> Select[tuple[str]]:
    """SELECT the ids of projects *user_id* owns or was shared."""
    workspace = current_workspace_id()
    owned = select(SqlProject.id).where(
        SqlProject.workspace_id == workspace,
        SqlProject.user_id.is_(None) if user_id is None else SqlProject.user_id == user_id,
    )
    if user_id is None:
        return owned
    shared = select(SqlProjectShare.project_id).where(
        SqlProjectShare.workspace_id == workspace,
        same_member(SqlProjectShare.user_id, user_id),
    )
    return select(union(owned, shared).subquery().c[0])


def project_session_owners(user_id: str) -> Select[tuple[str, str | None]]:
    """SELECT ``(session id, project owner)`` for sessions *user_id* reaches via a project.

    Only sessions owned by the project's owner or a current member count, so a
    session filed in the project by anyone else grants nothing through it.
    """
    participant_owned = (
        select(SqlSessionPermission.conversation_id)
        .where(
            SqlSessionPermission.workspace_id == SqlConversationMetadata.workspace_id,
            SqlSessionPermission.conversation_id == SqlConversationMetadata.id,
            SqlSessionPermission.level >= LEVEL_OWNER,
            or_(
                SqlSessionPermission.user_id == SqlProject.user_id,
                func.lower(SqlSessionPermission.user_id).in_(
                    select(func.lower(SqlProjectShare.user_id)).where(
                        SqlProjectShare.workspace_id == SqlProject.workspace_id,
                        SqlProjectShare.project_id == SqlProject.id,
                    )
                ),
            ),
        )
        .exists()
    )
    return (
        select(SqlConversationMetadata.id, SqlProject.user_id)
        .join(
            SqlProject,
            (SqlProject.workspace_id == SqlConversationMetadata.workspace_id)
            & (SqlProject.id == SqlConversationMetadata.project_id),
        )
        .where(
            SqlConversationMetadata.workspace_id == current_workspace_id(),
            SqlProject.id.in_(accessible_project_ids(user_id)),
            participant_owned,
        )
    )


def project_conversation_ids(user_id: str) -> Select[tuple[str]]:
    """SELECT ids of sessions *user_id* reaches through project membership."""
    return select(project_session_owners(user_id).subquery().c[0])
