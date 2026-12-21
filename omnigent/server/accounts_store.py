"""Accounts-mode credentials, durable revocation, and token issuance.

Accounts and permission stores share the users table. Accounts mode owns
passwords, generation IDs, deletion tombstones, and invite/magic-login tokens.
Header/OIDC identities leave the accounts-specific columns unset.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Callable
from typing import Protocol, cast

from sqlalchemy import and_, delete, exists, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from omnigent.db.account_authority import (
    account_authority_scope,
    account_registration,
    current_account_user,
    lock_account,
    require_active_account,
    session_account_owner_query,
)
from omnigent.db.db_models import (
    SqlAccountToken,
    SqlConnection,
    SqlConversationMetadata,
    SqlDeviceGrant,
    SqlHost,
    SqlInboxItem,
    SqlPreference,
    SqlProject,
    SqlScheduledTask,
    SqlSessionPermission,
    SqlSessionReadState,
    SqlUser,
    SqlUserDailyCost,
    SqlWorkflow,
    current_workspace_id,
)
from omnigent.db.enum_codecs import (
    decode_account_token_kind,
    encode_account_token_kind,
    encode_device_grant_status,
    encode_scheduled_task_state,
)
from omnigent.db.keyset import keyset_after
from omnigent.db.utils import (
    SchemaPolicy,
    get_or_create_engine,
    make_named_managed_session_maker,
    run_write_transaction,
    schema_options,
)
from omnigent.entities import Account, AccountToken
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import RESERVED_USER_LOCAL, RESERVED_USER_PUBLIC
from omnigent.spaces.access import workspace_registration
from omnigent.stores.permission_store.sqlalchemy_store import (
    delete_deleted_account_grants,
    delete_deleted_account_workflow_grants,
    delete_deleted_task_grants,
    delete_grants_on_workflows,
    holds_scheduled_task_grants,
    holds_workflow_grants,
)

_logger = logging.getLogger(__name__)


class DeletedAccountResources(Protocol):
    """An account's resources kept outside this database (its spaces).

    They belong to one registration of the username (see :func:`account_registration`),
    which a password change keeps and a new registration replaces, so nothing outside the
    database has to change when credentials rotate, and a username registered again never
    reaches what the deleted registration left behind.
    """

    def delete_owned(self, user_id: str, registration: str | None) -> bool:
        """Delete some of what the deleted registration *registration* of *user_id* owns
        there, in bounded work; ``True`` once nothing is left. Later calls go on."""

    def resume(self) -> None:
        """Go on, in bounded work, with cleanups earlier calls left unfinished."""


_HIDDEN_LIST_USERS = frozenset({RESERVED_USER_PUBLIC, RESERVED_USER_LOCAL})


def _to_account(row: SqlUser) -> Account:
    """Convert a :class:`SqlUser` ORM row to an :class:`Account` entity.

    Strips ``password_hash`` — it never leaves the store via this
    conversion. Callers that need the hash use
    :meth:`SqlAlchemyAccountStore.get_password_hash` explicitly.
    """
    return Account(
        id=row.id,
        is_admin=row.is_admin,
        created_at=row.created_at,
        last_login_at=row.last_login_at,
        has_password=row.password_hash is not None,
        account_generation=row.account_generation,
    )


def _revoke_durable_authority(session: Session, user_id: str, *, now: int) -> None:
    """Disable everything *user_id* owns that could act without them present.

    Runs inside the caller's ``delete_user`` transaction. Hosts mirror
    :meth:`HostStore.delete_host`: bound sessions are detached, launch
    credentials cleared, and rows with pending sandbox cleanup are kept
    as tombstones instead of being dropped.
    """
    workspace_id = current_workspace_id()
    session.execute(
        delete(SqlUserDailyCost).where(
            SqlUserDailyCost.workspace_id == workspace_id,
            SqlUserDailyCost.user_id == user_id,
        )
    )
    session.execute(
        delete(SqlConnection).where(
            SqlConnection.workspace_id == workspace_id,
            SqlConnection.user_id == user_id,
        )
    )
    project_ids = select(SqlProject.id).where(
        SqlProject.workspace_id == workspace_id,
        SqlProject.user_id == user_id,
    )
    session.execute(
        update(SqlConversationMetadata)
        .where(
            SqlConversationMetadata.workspace_id == workspace_id,
            SqlConversationMetadata.project_id.in_(project_ids),
        )
        .values(project_id=None)
    )
    session.execute(
        delete(SqlProject).where(
            SqlProject.workspace_id == workspace_id,
            SqlProject.user_id == user_id,
        )
    )
    session.execute(
        update(SqlScheduledTask)
        .where(
            SqlScheduledTask.workspace_id == workspace_id,
            SqlScheduledTask.user_id == user_id,
            SqlScheduledTask.state != encode_scheduled_task_state("deleted"),
        )
        .values(state=encode_scheduled_task_state("deleted"), next_run_at=None, updated_at=now)
    )
    session.execute(
        update(SqlDeviceGrant)
        .where(
            SqlDeviceGrant.workspace_id == workspace_id,
            SqlDeviceGrant.user_id == user_id,
            SqlDeviceGrant.status != encode_device_grant_status("revoked"),
        )
        .values(
            status=encode_device_grant_status("revoked"),
            refresh_token_hash=None,
            prev_refresh_token_hash=None,
        )
    )
    from omnigent.stores.host_store import delete_host_in_session

    hosts = (
        session.execute(
            select(SqlHost)
            .where(
                SqlHost.workspace_id == workspace_id,
                SqlHost.user_id == user_id,
            )
            .order_by(SqlHost.host_id)
            .with_for_update()
        )
        .scalars()
        .all()
    )
    for host in hosts:
        delete_host_in_session(session, host)


def _carry_registration_work(session: Session, user_id: str, *, old: str, new: str) -> None:
    """Move *user_id*'s scheduled tasks and hosts from generation *old* to *new*.

    Runs under the account lock when the generation rotates. Tasks and hosts belong
    to the registration, so they keep working; grants and magic links stay revoked.
    Like :func:`_revoke_durable_authority`, this updates every row the user owns in
    one transaction, which only accounts mode does, and only on a password change.
    """
    workspace_id = current_workspace_id()
    session.execute(
        update(SqlScheduledTask)
        .where(
            SqlScheduledTask.workspace_id == workspace_id,
            SqlScheduledTask.user_id == user_id,
            SqlScheduledTask.account_generation == old,
        )
        .values(account_generation=new)
    )
    session.execute(
        update(SqlHost)
        .where(
            SqlHost.workspace_id == workspace_id,
            SqlHost.user_id == user_id,
            SqlHost.account_generation == old,
        )
        .values(account_generation=new)
    )


def _to_account_token(row: SqlAccountToken) -> AccountToken:
    """Convert a :class:`SqlAccountToken` row to a domain entity."""
    return AccountToken(
        id=row.id,
        kind=decode_account_token_kind(row.kind),
        user_id=row.user_id,
        created_by=row.created_by,
        created_at=row.created_at,
        expires_at=row.expires_at,
        invited_is_admin=row.invited_is_admin,
        account_generation=row.account_generation,
    )


class SqlAlchemyAccountStore:
    """SQLAlchemy-backed persistence for accounts-mode credentials and tokens.

    Concrete class (no ABC) — accounts persistence has exactly one
    backend today and a Protocol can be extracted later if a second
    appears. Constructor matches PermissionStore so the wiring in
    ``create_app`` is mechanical.

    :param storage_location: SQLAlchemy database URI, e.g.
        ``"sqlite:///omnigent.db"``. Shares the connection pool
        with PermissionStore via :func:`get_or_create_engine`.
    """

    # Owned resources deleted per transaction, and tasks read per page.
    _cleanup_batch_size = 100

    def __init__(self, storage_location: str, *, schema_policy: SchemaPolicy = "create") -> None:
        self.storage_location = storage_location
        self._engine = get_or_create_engine(storage_location, **schema_options(schema_policy))
        self._session = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.account_store",
        )
        # Immediate session: for the last-admin invariant in delete_user,
        # which must lock the current admin set before counting it. On
        # SQLite, ``BEGIN IMMEDIATE`` acquires the write lock before the
        # first read, so a second concurrent delete/demote blocks instead
        # of reading the same stale admin count. On other dialects this is
        # a no-op — those paths lock explicitly with ``SELECT ... FOR
        # UPDATE`` instead (see ``_supports_for_update``).
        self._session_immediate = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.account_store",
            immediate=True,
        )
        self._supports_for_update = self._engine.dialect.name != "sqlite"
        self._spaces: DeletedAccountResources | None = None

    def attach_spaces(self, spaces: DeletedAccountResources) -> None:
        """Delete a deleted account's spaces too, which live outside this database.

        :param spaces: Usually :class:`omnigent.spaces.accounts.DeletedAccountSpaces`.
        """
        self._spaces = spaces

    # ── User credentials (extends rows in the `users` table) ──────

    def create_user_with_password(
        self,
        user_id: str,
        password_hash: str,
        *,
        is_admin: bool = False,
    ) -> Account:
        """Insert a user row with a password hash.

        Used by ``/auth/register`` (invite redemption), by the
        first-boot admin bootstrap, and by admin "create user"
        flows. Re-registration replaces a tombstone with a fresh generation.
        Raises if an active user already exists — registration
        UX should check uniqueness first to give a clean error.

        :param user_id: Chosen username, e.g. ``"alice"``.
        :param password_hash: Pre-hashed password (see
            :mod:`omnigent.server.passwords`). Plaintext never
            crosses this boundary.
        :param is_admin: Admin flag at creation. Defaults False;
            the first-boot admin bootstrap passes True.
        :returns: The created :class:`Account`.
        :raises ValueError: If a user with this id already exists.
        :raises OmnigentError: ``CONFLICT`` while a deleted account's automation or
            workflow grants, workflows or Inbox items under this name remain;
            retrying can succeed.
        """
        now = int(time.time())
        # Finish any held-grant cleanup a deletion left, so the name inherits nothing.
        delete_deleted_account_grants(
            self._session_immediate, user_id, batch_size=self._cleanup_batch_size
        )
        delete_deleted_account_workflow_grants(
            self._session_immediate, user_id, batch_size=self._cleanup_batch_size
        )
        self._delete_deleted_workflows(user_id)
        self._delete_deleted_inbox_items(user_id)
        try:
            # Best effort: reads skip rows written before this registration.
            self._delete_deleted_read_states(user_id)
        except Exception:
            _logger.exception("Read state cleanup deferred for a deleted account")
        try:
            # Best effort: the new registration never reaches the deleted one's spaces.
            self._delete_deleted_spaces(user_id)
        except Exception:
            _logger.exception("Space cleanup deferred for a deleted account")

        def write(session: Session) -> Account:
            existing = lock_account(session, user_id)
            if existing is not None and existing.deleted_at is None:
                raise ValueError(f"user {user_id!r} already exists")
            if holds_scheduled_task_grants(session, user_id):
                raise OmnigentError(
                    "A deleted account's automation grants are still being removed. Try again.",
                    code=ErrorCode.CONFLICT,
                )
            if holds_workflow_grants(session, user_id):
                raise OmnigentError(
                    "A deleted account's workflow grants are still being removed. Try again.",
                    code=ErrorCode.CONFLICT,
                )
            if existing is not None and self._owned_workflow_ids(session, user_id, limit=1):
                raise OmnigentError(
                    "A deleted account's workflows are still being removed. Try again.",
                    code=ErrorCode.CONFLICT,
                )
            if existing is not None and self._owned_inbox_item_ids(session, user_id, limit=1):
                raise OmnigentError(
                    "A deleted account's Inbox items are still being removed. Try again.",
                    code=ErrorCode.CONFLICT,
                )
            row = existing or SqlUser(id=user_id)
            row.is_admin = is_admin
            row.password_hash = password_hash
            # The creation second names this registration (account_registration), so it must
            # differ from the deleted one's even when the name is registered again at once.
            previous = existing.created_at if existing is not None else None
            row.created_at = now if previous is None else max(now, previous + 1)
            row.last_login_at = None
            row.deleted_at = None
            row.account_generation = uuid.uuid4().hex
            session.add(row)
            try:
                session.flush()
            except IntegrityError as exc:
                # TOCTOU: another worker / request inserted the same
                # user_id between our SELECT and our INSERT. Surface
                # as the same ValueError the SELECT path raises so
                # callers handle uniqueness violation in one place.
                raise ValueError(f"user {user_id!r} already exists") from exc
            return _to_account(row)

        return run_write_transaction(self._session_immediate, "create_user_with_password", write)

    def get_user(self, user_id: str) -> Account | None:
        """Look up a user by id. Returns ``None`` if missing."""
        with self._session("select_user_by_id") as session:
            row = session.get(SqlUser, (current_workspace_id(), user_id))
            return _to_account(row) if row is not None and row.deleted_at is None else None

    def with_runner_authority(
        self, runner_id: str, issue: Callable[[str], str | None]
    ) -> str | None:
        """Mint for the session owner while locking both session and host authority."""
        query = (
            session_account_owner_query()
            .add_columns(
                SqlHost.host_id,
                SqlHost.user_id.label("host_owner"),
                SqlHost.account_generation.label("host_generation"),
                SqlConversationMetadata.id.label("session_id"),
            )
            .join(
                SqlConversationMetadata,
                and_(
                    SqlSessionPermission.workspace_id == SqlConversationMetadata.workspace_id,
                    SqlSessionPermission.conversation_id == SqlConversationMetadata.id,
                ),
            )
            .join(
                SqlHost,
                and_(
                    SqlConversationMetadata.workspace_id == SqlHost.workspace_id,
                    SqlConversationMetadata.host_id == SqlHost.host_id,
                ),
            )
            .where(
                SqlHost.workspace_id == current_workspace_id(),
                SqlHost.deleted_at.is_(None),
                SqlConversationMetadata.runner_id == runner_id,
            )
            .order_by(None)
            .order_by(SqlConversationMetadata.id, SqlUser.id)
            .limit(1)
        )

        def write(session: Session) -> str | None:
            snapshot = session.execute(query).one_or_none()
            if snapshot is None:
                return None
            owner, generation = snapshot.session_owner, snapshot.session_generation
            require_active_account(
                session,
                owner,
                generation=generation,
                related_accounts={snapshot.host_owner: snapshot.host_generation},
            )
            # Re-read the binding after acquiring the account lock. Deletion
            # can remove ownership while the first snapshot waits for that lock.
            current = session.execute(
                query.with_for_update().execution_options(populate_existing=True)
            ).one_or_none()
            if current != snapshot:
                return None
            with account_authority_scope(owner, generation):
                return issue(owner)

        return run_write_transaction(self._session_immediate, "authorize_runner", write)

    def is_admin(self, user_id: str) -> bool:
        """Whether ``user_id`` has the admin flag set.

        Duplicates :meth:`PermissionStore.is_admin` reading the
        same column on ``users`` — kept here so the accounts
        routes don't have to wire in a PermissionStore reference
        just to gate admin endpoints. The two stores agree by
        construction (single source of truth: the column).
        """
        with self._session("select_user_admin_status") as session:
            row = session.get(SqlUser, (current_workspace_id(), user_id))
            return row is not None and row.deleted_at is None and row.is_admin

    def set_admin(self, user_id: str, is_admin: bool) -> None:
        """Set the admin flag on an existing user row.

        The accounts-mode counterpart to
        :meth:`PermissionStore.set_admin` — both write the same
        ``users.is_admin`` column (single source of truth). Used by
        the file-backed admin-list promotion at login
        (:func:`omnigent.server.admin_list.promote_if_listed`), which
        only ever promotes (passes ``True``). No-op if the row is
        missing (the login path ensures it first).

        :param user_id: The username to update, e.g. ``"alice"``.
        :param is_admin: The flag value to set.
        """

        def write(session: Session) -> None:
            require_active_account(session, user_id)
            session.execute(
                update(SqlUser)
                .where(
                    SqlUser.workspace_id == current_workspace_id(),
                    SqlUser.id == user_id,
                )
                .values(is_admin=is_admin)
            )

        run_write_transaction(self._session_immediate, "set_user_admin_status", write)

    def list_users(self) -> list[Account]:
        """Return all users for the admin members page.

        Excludes two sentinel rows that aren't actionable in
        accounts mode:

        - ``"__public__"`` — anonymous-grant sentinel, never a
          real user.
        - ``"local"`` — backfilled by the original session-permissions
          migration so pre-accounts deploys had a default owner row
          for existing conversations. In accounts mode the name is
          reserved (can't authenticate, can't be reset, can't be
          promoted), so showing it as an "External" member on the
          Members page is dead weight. The row stays in the DB so
          a deploy that ever flipped back to header single-user
          mode would still find its legacy permission grants.

        Result is unordered; UI sorts.
        """
        with self._session("list_users") as session:
            rows = (
                session.execute(
                    select(SqlUser).where(SqlUser.workspace_id == current_workspace_id())
                )
                .scalars()
                .all()
            )
            return [
                _to_account(r)
                for r in rows
                if r.id not in _HIDDEN_LIST_USERS and r.deleted_at is None
            ]

    def _locked_admin_ids(self, session: Session, *, include: tuple[str, ...] = ()) -> list[str]:
        """Return every admin's user id, locked against concurrent change.

        Must be called on a session opened via ``self._session_immediate``
        (SQLite) or ``self._session`` with ``_supports_for_update`` True
        (other dialects) — see callers. On Postgres this issues
        ``SELECT ... FOR UPDATE`` on the admin rows, so a second
        transaction doing the same read blocks until this one commits
        instead of observing the same stale count. On SQLite the
        immediate session already holds the write lock, so no per-row
        clause is needed.

        Excludes ``_HIDDEN_LIST_USERS`` (``"local"``, ``"__public__"``)
        the same way :meth:`list_users` does — the legacy ``"local"``
        row can carry ``is_admin=True`` from the pre-accounts backfill,
        but it's reserved and can't authenticate in accounts mode, so
        counting it as a real admin would let the actual last admin
        get deleted believing a usable admin remains.
        """
        query = (
            select(SqlUser)
            .where(
                SqlUser.workspace_id == current_workspace_id(),
                or_(SqlUser.is_admin.is_(True), SqlUser.id.in_(include)),
            )
            .order_by(SqlUser.id)
        )
        if self._supports_for_update:
            query = query.with_for_update()
        rows = session.execute(query.execution_options(populate_existing=True)).scalars().all()
        return [
            row.id
            for row in rows
            if row.is_admin and row.deleted_at is None and row.id not in _HIDDEN_LIST_USERS
        ]

    def delete_user(self, user_id: str) -> bool | None:
        """Tombstone an account and revoke the durable authority it owns,
        refusing to remove the last admin.

        In the same transaction as the tombstone this also removes
        the user's ``session_permissions`` rows, marks their scheduled
        tasks ``deleted`` (so the scheduler never fires them again),
        revokes their device/refresh grants (so no further access tokens
        can be minted), and deletes or tombstones their hosts (so an
        unattended run has nowhere to land). Because everything shares
        one transaction, a partial failure rolls back the whole delete
        rather than leaving authority behind. After it commits, the
        scheduled task grants the user held, those on their tasks, saved
        workflows, Inbox items and session read state are deleted in bounded
        batches, and then their spaces when :meth:`attach_spaces` was called.
        Re-registration finishes any interrupted workflow, Inbox or read-state
        cleanup before reusing the username.

        The admin-invariant check and the delete run in the same locked
        transaction (see :meth:`_locked_admin_ids`), so this is atomic
        against a concurrent delete of a different admin — unlike a
        plain read-then-delete, the two can't both observe "an admin
        remains" and both apply.

        JWT authentication checks the stored generation and tombstone on every
        request, including requests reaching another server replica.

        :returns: ``True`` if deleted, ``False`` if refused because
            ``user_id`` is the last remaining admin, ``None`` if no such
            user exists.
        """

        def write(session: Session) -> bool | None:
            # Acquire the complete lock set in username order, including the
            # actor and target, before checking the last-admin invariant.
            actor = current_account_user()
            include = (user_id, actor) if actor is not None else (user_id,)
            admin_ids = self._locked_admin_ids(session, include=include)
            require_active_account(session, None)
            target = lock_account(session, user_id)
            if target is None or target.deleted_at is not None:
                return None
            if target.is_admin:
                other_admins = [uid for uid in admin_ids if uid != user_id]
                if not other_admins:
                    return False
            session.execute(
                delete(SqlSessionPermission).where(
                    SqlSessionPermission.workspace_id == current_workspace_id(),
                    SqlSessionPermission.user_id == user_id,
                )
            )
            _revoke_durable_authority(session, user_id, now=int(time.time()))
            session.execute(
                delete(SqlPreference).where(
                    SqlPreference.workspace_id == current_workspace_id(),
                    SqlPreference.user_id == user_id,
                )
            )
            target.deleted_at = int(time.time())
            target.password_hash = None
            target.is_admin = False
            session.execute(
                delete(SqlAccountToken).where(
                    SqlAccountToken.workspace_id == current_workspace_id(),
                    or_(SqlAccountToken.user_id == user_id, SqlAccountToken.created_by == user_id),
                )
            )
            return True

        deleted = run_write_transaction(self._session_immediate, "delete_user", write)
        if deleted:
            self._delete_scheduled_task_grants(user_id)
            try:
                # Held grants first, as a re-registered name must not inherit them.
                delete_deleted_account_workflow_grants(
                    self._session_immediate, user_id, batch_size=self._cleanup_batch_size
                )
            except Exception:
                _logger.exception("Workflow grant cleanup deferred for a deleted account")
            try:
                self._delete_deleted_workflows(user_id)
            except Exception:
                _logger.exception("Workflow cleanup deferred for a deleted account")
            try:
                self._delete_deleted_inbox_items(user_id)
            except Exception:
                _logger.exception("Inbox cleanup deferred for a deleted account")
            try:
                self._delete_deleted_read_states(user_id)
            except Exception:
                _logger.exception("Read state cleanup deferred for a deleted account")
            try:
                self._delete_deleted_spaces(user_id)
            except Exception:
                _logger.exception("Space cleanup deferred for a deleted account")
        return deleted

    def _delete_deleted_spaces(self, user_id: str) -> None:
        """Delete a tombstoned account's spaces and shelf, which live in the space store.

        Deletes only the tombstoned registration's spaces, so a cleanup that resumes after
        the username was registered again never deletes the new account's.
        """
        if self._spaces is None:
            return
        with self._session("select_user_by_id") as session:
            row = session.get(SqlUser, (current_workspace_id(), user_id))
            tombstoned = row is not None and row.deleted_at is not None
            registration = account_registration(row.created_at) if row is not None else None
        if tombstoned:
            # Noted with the workspace, so a cleanup another workspace's request resumes
            # still deletes only this one's spaces.
            self._spaces.delete_owned(user_id, workspace_registration(registration))
        else:
            # Each registration also moves other deleted accounts' cleanups along.
            self._spaces.resume()

    def _owned_workflow_ids(
        self, session: Session, user_id: str, *, limit: int, lock: bool = False
    ) -> list[str]:
        """Read a bounded page through the unique owner-and-name index.

        :param lock: Lock the rows, as a grant does, so no grant lands on one meanwhile.
        """
        stmt = (
            select(SqlWorkflow.id)
            .where(
                SqlWorkflow.workspace_id == current_workspace_id(),
                SqlWorkflow.user_id == user_id,
            )
            .order_by(SqlWorkflow.name)
            .limit(limit)
            .with_hint(SqlWorkflow, "FORCE INDEX (uq_workflows_user_id_name)", "mysql")
        )
        return list(session.scalars(stmt.with_for_update() if lock else stmt))

    def _delete_deleted_workflows(self, user_id: str) -> None:
        """Finish bounded cleanup before a tombstoned username can be registered again.

        Each transaction deletes one bounded batch: grants on the account's workflows
        while any remain, so none outlives its workflow, then the workflows.
        """

        def delete_batch(session: Session) -> bool:
            """Delete one batch; ``True`` while more may remain."""
            account = lock_account(session, user_id)
            if account is None or account.deleted_at is None:
                return False
            # Locked before their grants are read, the order a grant takes, so a grant
            # already in flight commits first and is deleted here, or finds no workflow.
            ids = self._owned_workflow_ids(
                session, user_id, limit=self._cleanup_batch_size, lock=True
            )
            if not ids:
                return False
            if delete_grants_on_workflows(session, ids, batch_size=self._cleanup_batch_size):
                return True
            session.execute(
                delete(SqlWorkflow).where(
                    SqlWorkflow.workspace_id == current_workspace_id(),
                    SqlWorkflow.id.in_(sorted(ids)),
                )
            )
            return len(ids) == self._cleanup_batch_size

        while run_write_transaction(
            self._session_immediate, "delete_deleted_account_workflow_batch", delete_batch
        ):
            pass

    def _owned_inbox_item_ids(self, session: Session, user_id: str, *, limit: int) -> list[str]:
        """Read a bounded page through the owner's ``ix_inbox_items_user_created`` index."""
        return list(
            session.scalars(
                select(SqlInboxItem.id)
                .where(
                    SqlInboxItem.workspace_id == current_workspace_id(),
                    SqlInboxItem.user_id == user_id,
                )
                .order_by(SqlInboxItem.created_at, SqlInboxItem.id)
                .limit(limit)
                .with_hint(SqlInboxItem, "FORCE INDEX (ix_inbox_items_user_created)", "mysql")
            )
        )

    def _delete_deleted_inbox_items(self, user_id: str) -> None:
        """Delete a tombstoned account's Inbox items, one bounded batch per transaction.

        Each batch re-checks the tombstone under the account lock, so cleanup
        that runs late never deletes a re-registered account's new items.
        """

        def delete_batch(session: Session) -> int:
            account = lock_account(session, user_id)
            if account is None or account.deleted_at is None:
                return 0
            ids = self._owned_inbox_item_ids(session, user_id, limit=self._cleanup_batch_size)
            if ids:
                session.execute(
                    delete(SqlInboxItem).where(
                        SqlInboxItem.workspace_id == current_workspace_id(),
                        SqlInboxItem.id.in_(sorted(ids)),
                    )
                )
            return len(ids)

        while (
            run_write_transaction(
                self._session_immediate, "delete_deleted_account_inbox_batch", delete_batch
            )
            == self._cleanup_batch_size
        ):
            pass

    def _delete_deleted_read_states(self, user_id: str) -> None:
        """Delete a tombstoned account's session read state, one bounded batch per transaction.

        Each batch re-checks the tombstone under the account lock, so cleanup
        that runs late never deletes a re-registered account's new state.
        """

        def delete_batch(session: Session) -> int:
            account = lock_account(session, user_id)
            if account is None or account.deleted_at is None:
                return 0
            session_ids = list(
                session.scalars(
                    select(SqlSessionReadState.session_id)
                    .where(
                        SqlSessionReadState.workspace_id == current_workspace_id(),
                        SqlSessionReadState.user_id == user_id,
                    )
                    .order_by(SqlSessionReadState.session_id)
                    .limit(self._cleanup_batch_size)
                )
            )
            if session_ids:
                session.execute(
                    delete(SqlSessionReadState).where(
                        SqlSessionReadState.workspace_id == current_workspace_id(),
                        SqlSessionReadState.user_id == user_id,
                        SqlSessionReadState.session_id.in_(session_ids),
                    )
                )
            return len(session_ids)

        while (
            run_write_transaction(
                self._session_immediate, "delete_deleted_account_read_state_batch", delete_batch
            )
            == self._cleanup_batch_size
        ):
            pass

    def _delete_scheduled_task_grants(self, user_id: str) -> None:
        """Delete a deleted account's automation grants once its deletion has committed.

        Each bounded batch commits on its own. Held grants go first, as a re-registered
        name must not inherit them; grants on its tombstoned tasks are already inert. The
        owner's tasks are found by name, so only deleted ones are touched: a replacement
        account's live tasks keep their grants. A failure is logged, and registration
        finishes the held grants before reusing the name.
        """
        try:
            delete_deleted_account_grants(
                self._session_immediate, user_id, batch_size=self._cleanup_batch_size
            )
            after: tuple[int, str] | None = None
            while True:
                task_keys = self._owned_task_keys(user_id, after=after)
                for _, task_id in task_keys:
                    delete_deleted_task_grants(
                        self._session_immediate, task_id, batch_size=self._cleanup_batch_size
                    )
                if len(task_keys) < self._cleanup_batch_size:
                    return
                after = task_keys[-1]
        except Exception:
            _logger.exception("Automation grant cleanup deferred for a deleted account")

    def _owned_task_keys(
        self, user_id: str, *, after: tuple[int, str] | None
    ) -> list[tuple[int, str]]:
        """Page an owner's tasks, deleted ones too, along ``ix_scheduled_tasks_user_scope``."""
        columns = (SqlScheduledTask.created_at, SqlScheduledTask.id)
        stmt = (
            select(*columns)
            .where(
                SqlScheduledTask.workspace_id == current_workspace_id(),
                SqlScheduledTask.user_id == user_id,
            )
            .order_by(*columns)
            .limit(self._cleanup_batch_size)
        )
        if after is not None:
            stmt = stmt.where(keyset_after(self._engine.dialect.name, columns, after))
        with self._session("list_deleted_account_tasks") as session:
            return [(created_at, task_id) for created_at, task_id in session.execute(stmt)]

    def login_snapshot(self, user_id: str) -> tuple[str | None, str | None]:
        """Read the password and generation together before password verification."""
        with self._session("authenticate_account") as session:
            row = session.get(SqlUser, (current_workspace_id(), user_id))
            if row is None or row.deleted_at is not None:
                return None, None
            return row.password_hash, row.account_generation

    def accepts_generation(self, user_id: str, generation: str) -> bool:
        """Read revocation state on every accounts authentication attempt."""
        with self._session("validate_account_authority") as session:
            row = session.get(SqlUser, (current_workspace_id(), user_id))
            return (
                row is not None and row.deleted_at is None and row.account_generation == generation
            )

    def get_password_hash(self, user_id: str) -> str | None:
        """Fetch a user's password hash for verification.

        ONLY method that surfaces the hash. Routes that call this
        must pass the result straight into
        :func:`omnigent.server.passwords.verify_password` — never
        log, return, or store the value elsewhere.
        """
        with self._session("select_password_hash") as session:
            row = session.get(SqlUser, (current_workspace_id(), user_id))
            return row.password_hash if row is not None and row.deleted_at is None else None

    def update_password(
        self, user_id: str, password_hash: str, *, revoke_sessions: bool = False
    ) -> str | None:
        """Replace a user's stored password hash.

        Used by self-serve ``/auth/users/me/password``, admin-initiated
        reset, and the login-time rehash. Provision a generation when a
        passwordless sharing identity first receives credentials. With
        *revoke_sessions*, an existing generation is rotated: session and
        runner JWTs, refresh and device grants, and magic links carry the
        generation they were issued under, so the per-request check rejects
        them afterwards on every replica, while the user's scheduled tasks
        and hosts move to the new generation. Otherwise the generation stays
        unchanged. No-op if the user does not exist (the route should 404
        first).

        :returns: The account generation after the write, or ``None`` when
            the user does not exist.
        """

        def write(session: Session) -> str | None:
            generation = require_active_account(session, user_id)
            new_generation = generation
            if generation is None or revoke_sessions:
                new_generation = uuid.uuid4().hex
                if generation is not None:
                    _carry_registration_work(session, user_id, old=generation, new=new_generation)
            result = cast(
                CursorResult[tuple[object]],
                session.execute(
                    update(SqlUser)
                    .where(
                        SqlUser.workspace_id == current_workspace_id(),
                        SqlUser.id == user_id,
                    )
                    .values(password_hash=password_hash, account_generation=new_generation)
                ),
            )
            return new_generation if result.rowcount == 1 else None

        return run_write_transaction(self._session_immediate, "update_password", write)

    def mark_logged_in(self, user_id: str, when_epoch_seconds: int) -> None:
        """Bump ``last_login_at`` on every successful login.

        :param when_epoch_seconds: Login timestamp. Tests pass a
            fixed value for determinism.
        """

        def write(session: Session) -> None:
            require_active_account(session, user_id)
            session.execute(
                update(SqlUser)
                .where(
                    SqlUser.workspace_id == current_workspace_id(),
                    SqlUser.id == user_id,
                )
                .values(last_login_at=when_epoch_seconds)
            )

        run_write_transaction(self._session_immediate, "mark_user_logged_in", write)

    # ── Account tokens (invite + magic-link) ──────────────────────

    def create_token(
        self,
        token_id: str,
        *,
        kind: str,
        user_id: str | None,
        created_by: str | None,
        created_at: int,
        expires_at: int,
        invited_is_admin: bool = False,
    ) -> AccountToken:
        """Persist a new invite or magic token.

        The token id (the secret) is generated by the caller —
        see :func:`secrets.token_urlsafe`. The store does not
        validate entropy. Bounds:

        - ``kind`` must be ``"invite"`` or ``"magic"``
          (enforced by a DB check constraint).
        - For ``"invite"``, ``user_id`` is ``None`` and
          ``created_by`` is the admin's id.
        - For ``"magic"``, ``user_id`` is the user being signed
          in and ``created_by`` is ``None`` (self-issued).

        :raises ValueError: On an unknown kind. Fail fast so the
            DB-level error never has to surface to the route.
        """
        if kind not in ("invite", "magic"):
            raise ValueError(f"unknown token kind {kind!r}")

        def write(session: Session) -> AccountToken:
            generation = require_active_account(session, user_id)
            row = SqlAccountToken(
                account_generation=generation,
                id=token_id,
                kind=encode_account_token_kind(kind),
                user_id=user_id,
                created_by=created_by,
                created_at=created_at,
                expires_at=expires_at,
                invited_is_admin=invited_is_admin,
            )
            session.add(row)
            session.flush()
            return _to_account_token(row)

        return run_write_transaction(self._session_immediate, "create_account_token", write)

    def redeem_token(
        self, token_id: str, *, kind: str, now_epoch_seconds: int
    ) -> AccountToken | None:
        """Atomically mark a token as redeemed.

        A naive "SELECT then UPDATE" race would let two concurrent
        requests both succeed. A single
        ``UPDATE … WHERE redeemed_at IS NULL`` + rowcount check
        makes the redeem step itself atomic — at most one caller
        sees ``rowcount == 1`` even under concurrent redeem
        attempts.

        Returns ``None`` for missing / wrong-kind / already-redeemed
        / expired tokens. Caller can't distinguish (intentional —
        opaque-to-bruteforce-guessing).
        """

        def write(session: Session) -> AccountToken | None:
            result = cast(
                CursorResult[tuple[object]],
                session.execute(
                    update(SqlAccountToken)
                    .where(
                        and_(
                            SqlAccountToken.workspace_id == current_workspace_id(),
                            SqlAccountToken.id == token_id,
                            SqlAccountToken.kind == encode_account_token_kind(kind),
                            SqlAccountToken.redeemed_at.is_(None),
                            SqlAccountToken.expires_at > now_epoch_seconds,
                        )
                    )
                    .values(redeemed_at=now_epoch_seconds)
                ),
            )
            if result.rowcount == 0:
                return None
            row = session.get(SqlAccountToken, (current_workspace_id(), token_id))
            return _to_account_token(row) if row is not None else None

        return run_write_transaction(self._session_immediate, "redeem_account_token", write)

    def purge_expired_tokens(self, now_epoch_seconds: int) -> int:
        """Delete tokens whose ``expires_at`` is in the past.

        Called periodically (e.g. on app startup) so the table
        doesn't accumulate stale rows. Single-use enforcement is
        via ``redeemed_at`` regardless of expiry, so purging is
        purely housekeeping.

        :returns: The number of rows deleted.
        """

        def write(session: Session) -> int:
            result = cast(
                CursorResult[tuple[object]],
                session.execute(
                    delete(SqlAccountToken).where(
                        SqlAccountToken.workspace_id == current_workspace_id(),
                        SqlAccountToken.expires_at <= now_epoch_seconds,
                    )
                ),
            )
            return result.rowcount

        return run_write_transaction(
            self._session_immediate,
            "purge_expired_account_tokens",
            write,
        )

    # ── OIDC invited emails (opt-in pre-authorization) ────────────
    #
    # No dedicated table: the OIDC invite reuses the existing
    # ``account_tokens`` rows (kind="invite"). The
    # single-use token is minted with ``user_id=NULL``; at the OIDC
    # callback we atomically redeem it AND stamp the redeeming email
    # into ``user_id``. That stamped, redeemed row IS the durable
    # pre-authorization — ``is_email_invited`` just looks for one. This
    # keeps the OSS-only invite feature from adding a table that would
    # ship (empty, unused) into the hosted / Databricks-Apps schema.

    def redeem_oidc_invite(self, token_id: str, email: str, *, now_epoch_seconds: int) -> bool:
        """Atomically redeem an OIDC invite token and bind it to ``email``.

        A single ``UPDATE … WHERE redeemed_at IS NULL`` makes redemption
        single-use even under concurrent callbacks, and stamps
        ``user_id=email`` so the redeemed row doubles as the durable
        pre-authorization that :meth:`is_email_invited` later finds.

        :param token_id: The invite token secret from the invite URL.
        :param email: The IdP-returned email, lowercased by the caller,
            e.g. ``"contractor@gmail.com"``.
        :param now_epoch_seconds: Current time; the token must not be
            expired or already redeemed.
        :returns: ``True`` if this call redeemed the token, ``False`` if
            it was missing / wrong-kind / already-redeemed / expired.
        """

        def write(session: Session) -> bool:
            result = cast(
                CursorResult[tuple[object]],
                session.execute(
                    update(SqlAccountToken)
                    .where(
                        and_(
                            SqlAccountToken.workspace_id == current_workspace_id(),
                            SqlAccountToken.id == token_id,
                            SqlAccountToken.kind == encode_account_token_kind("invite"),
                            SqlAccountToken.redeemed_at.is_(None),
                            SqlAccountToken.expires_at > now_epoch_seconds,
                        )
                    )
                    .values(redeemed_at=now_epoch_seconds, user_id=email)
                ),
            )
            return result.rowcount == 1

        return run_write_transaction(self._session_immediate, "redeem_oidc_invite", write)

    def is_email_invited(self, email: str) -> bool:
        """Whether ``email`` redeemed an OIDC invite (durable pre-auth).

        Looks for a redeemed invite token stamped with this email by
        :meth:`redeem_oidc_invite`. Persists across logins, so an invited
        off-domain user stays admitted. Accounts-mode invites leave
        ``user_id`` NULL, so they never match here.

        :param email: The email to check, lowercased, e.g.
            ``"contractor@gmail.com"``.
        :returns: ``True`` if a redeemed invite token is bound to it.
        """
        with self._session("select_email_invitation_status") as session:
            return session.execute(
                select(
                    exists().where(
                        and_(
                            SqlAccountToken.workspace_id == current_workspace_id(),
                            SqlAccountToken.kind == encode_account_token_kind("invite"),
                            SqlAccountToken.user_id == email,
                            SqlAccountToken.redeemed_at.is_not(None),
                        )
                    )
                )
            ).scalar_one()
