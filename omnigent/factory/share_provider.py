"""Project sharing over the ``project_shares`` table.

:class:`SqlProjectShareProvider` implements
:class:`~omnigent.stores.project_store.access.ProjectAccessProvider` for servers
that keep their own grants. A grant is READ, EDIT or MANAGE, compared as ints;
any other stored level, such as an older server's 5 for a commenter, reads as no
access. A project's owner (``projects.user_id``) holds MANAGE without a grant: it's
never stored or listed, and nobody can revoke or lower it. A grant applies only
while the project has turned Factory on, so turning it off falls back to
owner-only access and turning it back on restores the grants.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from itertools import batched
from typing import Any

from sqlalchemy import and_, delete, select
from sqlalchemy.orm import Session

from omnigent.db.account_authority import require_active_account
from omnigent.db.bind_limits import d1_ids_per_statement
from omnigent.db.db_models import (
    SqlConversationMetadata,
    SqlPreference,
    SqlProject,
    SqlProjectIdentity,
    SqlProjectShare,
    current_workspace_id,
)
from omnigent.db.keyset import keyset_after
from omnigent.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    now_epoch,
    run_write_transaction,
)
from omnigent.entities import Conversation, Project
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.identity_store import LEAD_IDENTITY_UUID, parse_id
from omnigent.factory.project_settings import (
    SqlAlchemyFactorySettingsStore,
    factory_enabled,
)
from omnigent.factory.seen import seen_key
from omnigent.factory.ticket_store import DELETE_BATCH
from omnigent.server.feature_flags import bounded_store_reads_enabled
from omnigent.stores.project_store import APPROVAL_MEMBERSHIP
from omnigent.stores.project_store.access import (
    GRANTABLE_LEVELS,
    LEVEL_MANAGE,
    MAX_LEVELS_BATCH,
    Grant,
    Page,
    session_level_via_project,
)
from omnigent.stores.project_store.sqlalchemy_store import decode_config, encode_config

SHARE_PAGE_MAX = 100
_USER_ID_MAX_CHARS = 128


def _membership_changed(row: SqlProject) -> None:
    """Invalidate delegated decisions atomically without opening sealed policy or growing it."""
    from uuid import uuid4

    config = decode_config(row.config)
    if APPROVAL_MEMBERSHIP in config:
        config[APPROVAL_MEMBERSHIP] = uuid4().hex
        row.config = encode_config(config, seal=False, enforce_limit=False)
        row.updated_at = now_epoch()


def _page_limit(limit: int) -> int:
    if limit < 1:
        raise ValueError("limit must be positive")
    return min(limit, SHARE_PAGE_MAX)


def _batch(ids: Sequence[str]) -> list[str]:
    if len(ids) > MAX_LEVELS_BATCH:
        raise ValueError(f"at most {MAX_LEVELS_BATCH} ids per call")
    return list(dict.fromkeys(parsed for value in ids if (parsed := parse_id(value))))


def _granted(level: int | None, owner_id: str | None, user_id: str, turned_on: bool) -> int | None:
    """*user_id*'s stored grant on a project with this owner and opt-in state, if it
    applies: READ, EDIT or MANAGE, not the owner, and the project has Factory on."""
    if level not in GRANTABLE_LEVELS or owner_id == user_id:
        return None
    return level if turned_on else None


def delete_project_shares_batch(
    session: Session, project_id: str, *, preserve_user_id: str | None = None
) -> int:
    """Delete one indexed batch, retaining a deleting Manager's grant across retries."""
    query = select(SqlProjectShare.user_id).where(
        SqlProjectShare.workspace_id == current_workspace_id(),
        SqlProjectShare.project_id == project_id,
    )
    if preserve_user_id is not None:
        query = query.where(SqlProjectShare.user_id != preserve_user_id)
    users = list(session.scalars(query.limit(DELETE_BATCH)))
    if users:
        session.execute(
            delete(SqlPreference).where(
                SqlPreference.workspace_id == current_workspace_id(),
                SqlPreference.user_id.in_(users),
                SqlPreference.key == seen_key(project_id),
            )
        )
        session.execute(
            delete(SqlProjectShare).where(
                SqlProjectShare.workspace_id == current_workspace_id(),
                SqlProjectShare.project_id == project_id,
                SqlProjectShare.user_id.in_(users),
            )
        )
    return len(users)


def _delete_exact_project_shares_batch(session: Session, project_id: str) -> int:
    """Remove grants and only their exact grantees' seen preferences in one batch."""
    shares = list(
        session.scalars(
            select(SqlProjectShare)
            .where(
                SqlProjectShare.workspace_id == current_workspace_id(),
                SqlProjectShare.project_id == project_id,
            )
            .limit(DELETE_BATCH)
            .with_for_update()
        )
    )
    if shares:
        users = {share.user_id for share in shares}
        key = seen_key(project_id)
        preferences = session.scalars(
            select(SqlPreference)
            .where(
                SqlPreference.workspace_id == current_workspace_id(),
                SqlPreference.user_id.in_(users),
                SqlPreference.key == key,
            )
            .limit(DELETE_BATCH)
            .with_for_update()
        )
        for preference in preferences:
            if preference.user_id in users and preference.key == key:
                session.delete(preference)
        for share in shares:
            session.delete(share)
    return len(shares)


class SqlProjectShareProvider:
    """Per-user project grants, stored in ``project_shares``.

    :param storage_location: SQLAlchemy database URI, e.g. ``"sqlite:///omnigent.db"``.
    """

    # session_levels takes its caller's loaded rows, so a wrapping policy passes them on.
    accepts_session_rows = True

    def __init__(self, storage_location: str) -> None:
        self._storage_location = storage_location
        self._settings = SqlAlchemyFactorySettingsStore(storage_location)
        self._engine = get_or_create_engine(storage_location)
        self._session = make_named_managed_session_maker(
            self._engine, query_name_prefix="omnigent.factory.share_provider"
        )
        self._session_immediate = make_named_managed_session_maker(
            self._engine, query_name_prefix="omnigent.factory.share_provider", immediate=True
        )

    def level(self, project: Project, user_id: str | None) -> int | None:
        if project.user_id == user_id:
            return LEVEL_MANAGE
        if (
            user_id is None
            or not factory_enabled(project.config)
            or not self._settings.lead_exists(project.id)
        ):
            return None
        return self.cleanup_level(project, user_id)

    def level_for_active_project(self, project: Project, user_id: str | None) -> int | None:
        """Read the grant after the caller verified Factory opt-in and the Lead."""
        return self.cleanup_level(project, user_id)

    def cleanup_level(self, project: Project, user_id: str | None) -> int | None:
        """Read an existing grant for cleanup without opening encrypted role data."""
        if project.user_id == user_id:
            return LEVEL_MANAGE
        if user_id is None:
            return None
        with self._session("select_project_share") as session:
            return self._stored_level(session, project, user_id)

    def level_in_transaction(
        self, project: Project, user_id: str | None, *, session: Session
    ) -> int | None:
        """Check a locked project's opt-in and grant on the caller's write connection."""
        if project.user_id == user_id:
            return LEVEL_MANAGE
        if (
            user_id is None
            or not factory_enabled(project.config)
            or session.get(
                SqlProjectIdentity, (current_workspace_id(), project.id, LEAD_IDENTITY_UUID)
            )
            is None
        ):
            return None
        return self._stored_level(session, project, user_id)

    @staticmethod
    def _stored_level(session: Session, project: Project, user_id: str) -> int | None:
        row = session.get(SqlProjectShare, (current_workspace_id(), project.id, user_id))
        # MySQL may match another opaque identity under its default collation.
        return (
            row.level
            if row is not None and row.user_id == user_id and row.level in GRANTABLE_LEVELS
            else None
        )

    def levels(self, project_ids: Sequence[str], user_id: str) -> dict[str, int]:
        ids = _batch(project_ids)
        if not ids:
            return {}
        stmt = (
            select(
                SqlProjectShare.project_id,
                SqlProjectShare.level,
                SqlProject.user_id,
                SqlProject.config,
                SqlProjectShare.user_id,
            )
            .join(SqlProject, self._project_of_share())
            .where(
                SqlProjectShare.workspace_id == current_workspace_id(),
                SqlProjectShare.user_id == user_id,
                SqlProjectShare.project_id.in_(ids),
            )
        )
        with self._session("select_project_share_levels") as session:
            rows = [
                (project_id, level, owner_id, config)
                for project_id, level, owner_id, config, grantee in session.execute(stmt)
                if grantee == user_id
            ]
        turned_on = self._settings.projects_turned_on(
            {project_id: decode_config(config) for project_id, _, _, config in rows}
        )
        return {
            project_id: level
            for project_id, stored, owner_id, config in rows
            if (level := _granted(stored, owner_id, user_id, project_id in turned_on)) is not None
        }

    def shared_with_me(self, user_id: str, *, after: str | None, limit: int) -> Page[str]:
        """Projects shared with *user_id* by id, served by ``ix_project_shares_user``.

        A page can hold fewer than *limit* ids, since grants that don't apply are
        skipped, including collation-only user matches. Keep reading while ``next_cursor`` is set.
        """
        limit = _page_limit(limit)
        stmt = select(
            SqlProjectShare.project_id,
            SqlProjectShare.level,
            SqlProjectShare.user_id,
        ).where(
            SqlProjectShare.workspace_id == current_workspace_id(),
            SqlProjectShare.user_id == user_id,
        )
        if after is not None:
            cursor = parse_id(after)
            if cursor is None:
                raise ValueError("malformed cursor")
            stmt = stmt.where(SqlProjectShare.project_id > cursor)
        stmt = stmt.order_by(SqlProjectShare.project_id).limit(limit + 1)
        with self._session("list_projects_shared_with_user") as session:
            rows = session.execute(stmt).all()
            page = rows[:limit]
            exact = [
                (project_id, level) for project_id, level, grantee in page if grantee == user_id
            ]
            projects = (
                {
                    project_id: (owner_id, config)
                    for project_id, owner_id, config in session.execute(
                        select(SqlProject.id, SqlProject.user_id, SqlProject.config).where(
                            SqlProject.workspace_id == current_workspace_id(),
                            SqlProject.id.in_([project_id for project_id, _ in exact]),
                        )
                    )
                }
                if exact
                else {}
            )
        turned_on = self._settings.projects_turned_on(
            {project_id: decode_config(config) for project_id, (_, config) in projects.items()}
        )
        return Page(
            [
                project_id
                for project_id, stored in exact
                if project_id in projects
                and _granted(stored, projects[project_id][0], user_id, project_id in turned_on)
                is not None
            ],
            page[-1][0] if len(rows) > limit else None,
        )

    def grants(self, project: Project, *, after: str | None, limit: int) -> Page[Grant]:
        """The project's stored grants by user id, including any that don't apply right now.

        Rows with an unknown level, or naming the owner, are never listed.
        """
        limit = _page_limit(limit)
        stmt = select(SqlProjectShare).where(
            SqlProjectShare.workspace_id == current_workspace_id(),
            SqlProjectShare.project_id == project.id,
        )
        if after is not None:
            stmt = stmt.where(
                keyset_after(self._engine.dialect.name, (SqlProjectShare.user_id,), (after,))
            )
        stmt = stmt.order_by(SqlProjectShare.user_id).limit(limit + 1)
        with self._session("list_project_shares") as session:
            rows = list(session.execute(stmt).scalars())
        page = rows[:limit]
        return Page(
            [
                Grant(user_id=row.user_id, level=row.level, granted_by=row.created_by)
                for row in page
                if row.level in GRANTABLE_LEVELS and row.user_id != project.user_id
            ],
            page[-1].user_id if len(rows) > limit else None,
        )

    def grant(self, project: Project, user_id: str, level: int, *, actor: str) -> None:
        """Grant *user_id* *level*, replacing an earlier grant.

        The actor must own the project or hold ``LEVEL_MANAGE`` on it, checked on
        the locked project row.

        :raises OmnigentError: ``INVALID_INPUT`` for a level other than READ, EDIT or
            MANAGE, a bad user id, or the owner, whose MANAGE can't be granted or
            lowered; ``FORBIDDEN`` when the actor can't share the project;
            ``NOT_FOUND`` when it no longer exists.
        """
        if level not in GRANTABLE_LEVELS:
            raise OmnigentError(f"level {level} can't be granted", code=ErrorCode.INVALID_INPUT)
        if not user_id or len(user_id) > _USER_ID_MAX_CHARS:
            raise OmnigentError("user id must be 1-128 characters", code=ErrorCode.INVALID_INPUT)

        def write(session: Session) -> None:
            row = self._authorized_project(session, project.id, actor, leaving=None)
            if user_id == row.user_id:
                raise OmnigentError(
                    "The owner already has access to this project", code=ErrorCode.INVALID_INPUT
                )
            share = session.get(SqlProjectShare, (current_workspace_id(), row.id, user_id))
            if share is not None and share.user_id != user_id:
                raise OmnigentError(
                    "A different user ID already uses this share key", code=ErrorCode.CONFLICT
                )
            if share is None or share.level != level:
                _membership_changed(row)
            if share is None:
                session.add(
                    SqlProjectShare(
                        project_id=row.id,
                        user_id=user_id,
                        level=level,
                        created_at=now_epoch(),
                        created_by=actor,
                    )
                )
            elif share.level != level:
                share.level, share.created_by = level, actor

        run_write_transaction(self._session_immediate, "grant_project_share", write)

    def revoke(self, project: Project, user_id: str, *, actor: str) -> None:
        """Remove *user_id*'s grant. The owner, a manager, or the user themselves may.

        :raises OmnigentError: ``INVALID_INPUT`` for the owner, whose access comes from
            owning the project; ``FORBIDDEN`` when the actor can't change its grants.
        """

        def write(session: Session) -> None:
            row = self._authorized_project(session, project.id, actor, leaving=user_id)
            if user_id == row.user_id:
                raise OmnigentError(
                    "The project owner's access can't be revoked", code=ErrorCode.INVALID_INPUT
                )
            share = session.get(
                SqlProjectShare, (current_workspace_id(), row.id, user_id), with_for_update=True
            )
            if share is not None and share.user_id == user_id:
                _membership_changed(row)
                session.delete(share)
            key = seen_key(row.id)
            preference = session.get(
                SqlPreference, (current_workspace_id(), user_id, key), with_for_update=True
            )
            if preference is not None and preference.user_id == user_id and preference.key == key:
                session.delete(preference)

        run_write_transaction(self._session_immediate, "revoke_project_share", write)

    def session_levels(
        self,
        user_id: str,
        session_ids: Sequence[str],
        *,
        sessions: Mapping[str, Conversation] | None = None,
    ) -> dict[str, int]:
        """Levels on sessions filed in projects that have turned Factory on.

        When this access check already read every session's project, only the caller's
        shares are read; otherwise one query joins each session to its project and share.
        """
        ids = _batch(session_ids)
        if not ids:
            return {}
        if (known := self._policy_session_rows(user_id, ids, sessions)) is not None:
            return self._session_levels(user_id, known)
        metadata = SqlConversationMetadata
        stmt = (
            select(
                metadata.id,
                SqlProject.id,
                SqlProject.user_id,
                SqlProject.config,
                SqlProjectShare.level,
                SqlProjectShare.user_id,
            )
            .join(
                SqlProject,
                and_(
                    SqlProject.workspace_id == metadata.workspace_id,
                    SqlProject.id == metadata.project_id,
                ),
            )
            .outerjoin(
                SqlProjectShare,
                and_(
                    SqlProjectShare.workspace_id == metadata.workspace_id,
                    SqlProjectShare.project_id == metadata.project_id,
                    SqlProjectShare.user_id == user_id,
                ),
            )
            .where(metadata.workspace_id == current_workspace_id(), metadata.id.in_(ids))
        )
        with self._session("select_project_session_levels") as session:
            rows = session.execute(stmt).all()
        return self._session_levels(
            user_id,
            [
                (sid, pid, owner, decode_config(config), *share)
                for sid, pid, owner, config, *share in rows
            ],
        )

    def _session_levels(
        self,
        user_id: str,
        rows: Sequence[tuple[str, str, str | None, Mapping[str, Any], int | None, str | None]],
    ) -> dict[str, int]:
        turned_on = self._settings.projects_turned_on(
            {project_id: config for _, project_id, _, config, _, _ in rows}
        )
        levels: dict[str, int] = {}
        for session_id, project_id, owner_id, _config, stored, grantee in rows:
            if owner_id == user_id:
                project_level = LEVEL_MANAGE if project_id in turned_on else None
            else:
                project_level = _granted(
                    stored if grantee == user_id else None,
                    owner_id,
                    user_id,
                    project_id in turned_on,
                )
            if (level := session_level_via_project(project_level)) is not None:
                levels[session_id] = level
        return levels

    def _policy_session_rows(
        self, user_id: str, ids: Sequence[str], sessions: Mapping[str, Conversation] | None
    ) -> list[tuple[str, str, str | None, Mapping[str, Any], int | None, str | None]] | None:
        """Each session's project and the caller's share, when this check read every project."""
        from omnigent.server.session_sharing import read_session_policy_project

        known = {
            session_id: project
            for session_id in ids
            if sessions is not None
            and (session := sessions.get(session_id)) is not None
            and session.project_id is not None
            and (
                project := read_session_policy_project(self._storage_location, session.project_id)
            )
            is not None
        }
        if len(known) < len(ids):
            return None

        def read_shares(
            session: Session, project_ids: Collection[str]
        ) -> dict[str, tuple[int | None, str | None]]:
            return {
                project_id: (level, grantee)
                for project_id, level, grantee in session.execute(
                    select(
                        SqlProjectShare.project_id, SqlProjectShare.level, SqlProjectShare.user_id
                    ).where(
                        SqlProjectShare.workspace_id == current_workspace_id(),
                        SqlProjectShare.project_id.in_(project_ids),
                        SqlProjectShare.user_id == user_id,
                    )
                )
            }

        project_ids = {project.id for project in known.values()}
        with self._session("select_project_session_levels") as session:
            if (
                self._engine.dialect.name == "cloudflare_d1"
                and bounded_store_reads_enabled()
                and len(project_ids) > d1_ids_per_statement(2)
            ):
                shares = {
                    project_id: grant
                    for chunk in batched(project_ids, d1_ids_per_statement(2))
                    for project_id, grant in read_shares(session, chunk).items()
                }
            else:
                shares = read_shares(session, project_ids)
        return [
            (
                session_id,
                project.id,
                project.user_id,
                project.config,
                *shares.get(project.id, (None, None)),
            )
            for session_id, project in known.items()
        ]

    def on_project_created(self, project: Project) -> None:
        del project

    def on_project_deleted(self, project: Project) -> None:
        """Commit one batch of grant cleanup; ask the caller to retry a full batch."""
        cleanup = (
            _delete_exact_project_shares_batch
            if factory_enabled(project.config)
            else delete_project_shares_batch
        )
        deleted = run_write_transaction(
            self._session_immediate,
            "delete_project_shares",
            lambda session: cleanup(session, project.id),
        )
        if deleted == DELETE_BATCH:
            raise OmnigentError(
                "Project share cleanup is incomplete; try deleting it again",
                code=ErrorCode.CONFLICT,
            )

    @staticmethod
    def _project_of_share() -> Any:
        return and_(
            SqlProject.workspace_id == SqlProjectShare.workspace_id,
            SqlProject.id == SqlProjectShare.project_id,
        )

    def _authorized_project(
        self, session: Session, project_id: str, actor: str | None, *, leaving: str | None
    ) -> SqlProject:
        """The locked project row, if *actor* may change its grants.

        The owner may (a ``None`` actor only on a single-user server, where the owner
        is ``None`` too), as may a manager while Factory is on, and anyone removing
        their own grant (*leaving*).
        """
        require_active_account(session, actor)
        row = session.get(SqlProject, (current_workspace_id(), project_id), with_for_update=True)
        if row is None:
            raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
        if actor == row.user_id or (leaving is not None and actor == leaving):
            return row
        if actor is None:
            raise OmnigentError(
                "Sharing a project needs a signed-in user", code=ErrorCode.FORBIDDEN
            )
        share = session.get(SqlProjectShare, (current_workspace_id(), project_id, actor))
        # Keep the Lead read in the locked transaction to avoid another pooled connection.
        if (
            share is None
            or share.user_id != actor
            or share.level != LEVEL_MANAGE
            or not factory_enabled(decode_config(row.config))
            or session.get(
                SqlProjectIdentity, (current_workspace_id(), project_id, LEAD_IDENTITY_UUID)
            )
            is None
        ):
            raise OmnigentError(
                "Only the project owner or a manager can share it", code=ErrorCode.FORBIDDEN
            )
        return row
