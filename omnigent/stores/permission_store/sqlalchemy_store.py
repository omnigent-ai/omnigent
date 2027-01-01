"""SQLAlchemy-backed permission store."""

from __future__ import annotations

import collections
import os
import threading
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from functools import partial
from typing import TypeVar, cast

from sqlalchemy import (
    String,
    case,
    delete,
    exists,
    func,
    literal,
    or_,
    select,
    union_all,
    update,
)
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import InstrumentedAttribute, Session
from sqlalchemy.sql.dml import Insert
from sqlalchemy.sql.elements import ColumnElement

from omnigent.db.account_authority import (
    account_generation,
    account_registration,
    lock_account,
    require_active_account,
)
from omnigent.db.bind_limits import d1_ids_per_statement
from omnigent.db.db_models import (
    SqlScheduledTask,
    SqlScheduledTaskShare,
    SqlSessionPermission,
    SqlUser,
    SqlWorkflow,
    SqlWorkflowShare,
    current_workspace_id,
)
from omnigent.db.enum_codecs import encode_scheduled_task_state
from omnigent.db.utils import (
    NamedManagedSessionMaker,
    SchemaPolicy,
    get_or_create_engine,
    make_named_managed_session_maker,
    run_write_transaction,
    schema_options,
    shared_read_scope,
)
from omnigent.entities import (
    Account,
    ResolvedAccess,
    ScheduledTaskPermission,
    SessionPermission,
    WorkflowPermission,
)
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.managed_tasks import managed_task_header_message
from omnigent.server import session_sharing
from omnigent.server.auth import (
    LEVEL_OWNER,
    LEVEL_RANKS,
    RESERVED_USER_LOCAL,
    RESERVED_USER_PUBLIC,
    effective_admin,
    level_rank,
    level_satisfies,
)
from omnigent.server.feature_flags import bounded_store_reads_enabled
from omnigent.server.sharing_settings import effective_public_level
from omnigent.stores.permission_store import (
    MAX_GRANTEE_ID_CHARS,
    MAX_GRANTS_PAGE_SIZE,
    MAX_SHARED_SCHEDULED_TASKS_PAGE_SIZE,
    MAX_SHARED_WORKFLOWS_PAGE_SIZE,
    PermissionStore,
    require_grantee_id_fits,
)

# Sentinel rows excluded from list_users() — never real, actionable
# actors. Mirrors accounts_store._HIDDEN_LIST_USERS so the admin user
# list is identical across auth modes.
_HIDDEN_LIST_USERS = frozenset({RESERVED_USER_PUBLIC, RESERVED_USER_LOCAL})

# SQLite does not enforce these widths, so grants check MAX_GRANTEE_ID_CHARS themselves.
assert all(
    isinstance(column.type, String) and column.type.length == MAX_GRANTEE_ID_CHARS
    for column in (
        SqlScheduledTaskShare.__table__.c.user_id,
        SqlWorkflowShare.__table__.c.user_id,
        SqlUser.__table__.c.id,
    )
)
# Never automation or workflow grantees: neither is ever public, and ``local`` is the
# single-user identity rather than someone to share with.
_RESERVED_GRANTEES = frozenset({RESERVED_USER_PUBLIC, RESERVED_USER_LOCAL})

# Short-lived cache of resolve_access() results. The per-event access-control
# check on a busy session otherwise re-reads session_permissions + users on
# every streamed event, for a session whose grants are stable across the turn.
# Only a *positive* standing is cached — a no-access result is never stored, so
# a freshly granted user is authorized on their next request, not after the TTL.
# This store's own grant/revoke/reassign/set_admin writes evict, and a
# generation counter stops an in-flight reader from re-storing a pre-commit
# positive on top of that eviction, so once such a write returns this instance
# serves no stale decision. Role changes made through the separate accounts
# store (admin demote, user delete) are NOT evicted here and propagate within
# the TTL. Across replicas there is no invalidation broadcast either, so a
# revoke can be up to the TTL late elsewhere; that window is LEVEL_EDIT only —
# the destructive stop/kill path re-gates LEVEL_OWNER separately, and a deleted
# session still 404s on its uncached conversation read. Entries are keyed by
# (conversation_id, workspace_id, user_id): a session id can repeat across workspaces
# (two imports of one external session), so a decision in one never serves another.
# Eviction drops a session id's entries in every workspace, so it needs no workspace
# context,
# and the map is an LRU bounded by a hard entry cap so a long-lived replica
# cannot grow it without limit (resolve_access is on the snapshot path too, not
# just the hot event path). Set the TTL env to 0 to disable (zero overhead).
_RESOLVE_ACCESS_CACHE_TTL_ENV = "OMNIGENT_ACL_RESOLVE_CACHE_TTL_S"
_DEFAULT_RESOLVE_ACCESS_CACHE_TTL_S = 5.0
_RESOLVE_ACCESS_CACHE_MAX_ENTRIES_ENV = "OMNIGENT_ACL_RESOLVE_CACHE_MAX_ENTRIES"
_DEFAULT_RESOLVE_ACCESS_CACHE_MAX_ENTRIES = 50_000
_ResolveAccessCacheKey = tuple[str, int, str, str | None]


@dataclass(slots=True)
class _ResolveAccessCacheBucket:
    """A session's keys and their peak count since the last geometric rebuild."""

    keys: set[_ResolveAccessCacheKey]
    high_watermark: int


def _resolve_access_cache_ttl_s() -> float:
    """Read the resolve_access cache TTL (seconds) from the environment.

    Defaults to :data:`_DEFAULT_RESOLVE_ACCESS_CACHE_TTL_S`; a value <= 0
    disables the cache. An unparseable value falls back to the default.
    """
    raw = os.environ.get(_RESOLVE_ACCESS_CACHE_TTL_ENV)
    if raw is None:
        return _DEFAULT_RESOLVE_ACCESS_CACHE_TTL_S
    try:
        return max(float(raw), 0.0)
    except ValueError:
        return _DEFAULT_RESOLVE_ACCESS_CACHE_TTL_S


def _resolve_access_cache_max_entries() -> int:
    """Read the resolve_access cache entry cap from the environment.

    Defaults to :data:`_DEFAULT_RESOLVE_ACCESS_CACHE_MAX_ENTRIES`; ``0`` means
    unbounded. An unparseable value falls back to the default.
    """
    raw = os.environ.get(_RESOLVE_ACCESS_CACHE_MAX_ENTRIES_ENV)
    if raw is None:
        return _DEFAULT_RESOLVE_ACCESS_CACHE_MAX_ENTRIES
    try:
        return max(int(raw), 0)
    except ValueError:
        return _DEFAULT_RESOLVE_ACCESS_CACHE_MAX_ENTRIES


def _to_account(row: SqlUser) -> Account:
    """Convert a :class:`SqlUser` ORM row to an :class:`Account` entity.

    Strips ``password_hash`` — it never leaves the store via this
    conversion (see :class:`Account`). Mirrors
    ``accounts_store._to_account`` so both stores surface the same
    admin user shape.
    """
    return Account(
        id=row.id,
        is_admin=row.is_admin,
        created_at=row.created_at,
        last_login_at=row.last_login_at,
        has_password=row.password_hash is not None,
        account_generation=row.account_generation,
    )


def _to_entity(row: SqlSessionPermission) -> SessionPermission:
    """Convert a :class:`SqlSessionPermission` ORM row to a domain entity.

    :param row: The SQLAlchemy ORM row to convert.
    :returns: A :class:`SessionPermission` dataclass instance.
    """
    return SessionPermission(
        user_id=row.user_id,
        conversation_id=row.conversation_id,
        level=row.level,
    )


def _session_grant_level_probe(user_id: str, conversation_id: str) -> ColumnElement[int]:
    return (
        select(SqlSessionPermission.level)
        .where(
            SqlSessionPermission.workspace_id == current_workspace_id(),
            SqlSessionPermission.user_id == user_id,
            SqlSessionPermission.conversation_id == conversation_id,
        )
        .scalar_subquery()
    )


def _upsert_grant(
    dialect: str,
    model: (type[SqlSessionPermission] | type[SqlScheduledTaskShare] | type[SqlWorkflowShare]),
    key: dict[str, str],
    level: int,
    *,
    ensure_minimum: bool = False,
    keep_existing: bool = False,
) -> Insert:
    """Build a grant upsert, replacing the level unless stronger access is preserved.

    :param key: The row's primary key columns other than ``workspace_id``.
    :param ensure_minimum: Atomically retain the higher existing or requested level.
    :param keep_existing: Leave an existing row exactly as it is.
    """
    key_columns = ["workspace_id", *key]
    if keep_existing:
        if dialect == "sqlite":
            return (
                sqlite_insert(model)
                .values(**key, level=level)
                .on_conflict_do_nothing(index_elements=key_columns)
            )
        if dialect == "mysql":
            # ``level = level`` keeps the stored value.
            return (
                mysql_insert(model)
                .values(**key, level=level)
                .on_duplicate_key_update(level=model.level)
            )
        return (
            pg_insert(model)
            .values(**key, level=level)
            .on_conflict_do_nothing(index_elements=key_columns)
        )
    if ensure_minimum:
        # Rank in SQL too: a raw compare would treat Comment (5) as above Edit and Manage.
        stored_rank = case(LEVEL_RANKS, value=model.level, else_=0)
        next_level = case((stored_rank < level_rank(level), level), else_=model.level)
    else:
        next_level = level
    if dialect == "sqlite":
        return (
            sqlite_insert(model)
            .values(**key, level=level)
            .on_conflict_do_update(index_elements=key_columns, set_={"level": next_level})
        )
    if dialect == "mysql":
        return (
            mysql_insert(model)
            .values(**key, level=level)
            .on_duplicate_key_update(level=next_level)
        )
    return (
        pg_insert(model)
        .values(**key, level=level)
        .on_conflict_do_update(index_elements=key_columns, set_={"level": next_level})
    )


def _reserved_grantee_error(user_id: str, resource: str = "An automation") -> OmnigentError:
    """The refusal of a reserved grantee on *resource*, e.g. ``"A workflow"``."""
    return OmnigentError(
        f"{resource} cannot be shared with {user_id!r}.",
        code=ErrorCode.INVALID_INPUT,
    )


def _require_storable_grant(
    user_id: str, level: int, *, levels: frozenset[int], resource: str, kinds: str
) -> None:
    """Refuse a grant a share table cannot hold or the store must never hold.

    :param levels: The levels the resource may grant.
    :param resource: The resource for messages, e.g. ``"A workflow"``.
    :param kinds: Its plural for messages, e.g. ``"Workflows"``.
    """
    require_grantee_id_fits(user_id)
    # A fast path; the grant rechecks under the key's collation, which folds accents too.
    if session_sharing.is_reserved_grantee(user_id):
        raise _reserved_grantee_error(user_id, resource)
    if level not in levels:
        raise OmnigentError(
            f"{kinds} cannot grant permission level {level!r}.",
            code=ErrorCode.INVALID_INPUT,
        )


def _require_storable_scheduled_task_grant(user_id: str, level: int) -> None:
    """Refuse an automation grant the share table cannot hold or the store must never hold."""
    _require_storable_grant(
        user_id,
        level,
        levels=session_sharing.SCHEDULED_TASK_GRANT_LEVELS,
        resource="An automation",
        kinds="Automations",
    )


def _require_storable_workflow_grant(user_id: str, level: int) -> None:
    """Refuse a workflow grant the share table cannot hold or the store must never hold."""
    _require_storable_grant(
        user_id,
        level,
        levels=session_sharing.WORKFLOW_GRANT_LEVELS,
        resource="A workflow",
        kinds="Workflows",
    )


def _lock_live_scheduled_task(session: Session, scheduled_task_id: str, grantee: str) -> None:
    """Lock a task's row before its grant rows, the order account deletion also takes.

    A task deleted before the lock refuses the grant, so none outlives it. The owner
    is compared in SQL, so a variant the column's collation matches is refused too.
    """
    row = session.execute(
        select(
            SqlScheduledTask.state, SqlScheduledTask.user_id == grantee, SqlScheduledTask.prompt
        )
        .where(
            SqlScheduledTask.workspace_id == current_workspace_id(),
            SqlScheduledTask.id == scheduled_task_id,
        )
        .with_for_update()
    ).one_or_none()
    if row is None or row[0] == encode_scheduled_task_state("deleted"):
        raise OmnigentError("Automation not found", code=ErrorCode.NOT_FOUND)
    if row[1]:
        raise OmnigentError(
            "An automation's owner cannot be granted access to it.",
            code=ErrorCode.INVALID_INPUT,
        )
    message = managed_task_header_message(row[2], "share")
    if message is not None:
        raise OmnigentError(message, code=ErrorCode.FORBIDDEN)


def _lock_workflow(session: Session, workflow_id: str, grantee: str) -> None:
    """Lock a workflow's row before its grant rows, the order account deletion also takes.

    A workflow deleted before the lock refuses the grant, so none outlives it. The owner
    is compared in SQL, so a variant the column's collation matches is refused too.
    """
    row = session.execute(
        select(SqlWorkflow.user_id == grantee)
        .where(SqlWorkflow.workspace_id == current_workspace_id(), SqlWorkflow.id == workflow_id)
        .with_for_update()
        .with_hint(SqlWorkflow, "FORCE INDEX (PRIMARY)", "mysql")
    ).one_or_none()
    if row is None:
        raise OmnigentError("Workflow not found", code=ErrorCode.NOT_FOUND)
    if row[0]:
        raise OmnigentError(
            "A workflow's owner cannot be granted access to it.",
            code=ErrorCode.INVALID_INPUT,
        )


_GrantRow = TypeVar("_GrantRow", SqlSessionPermission, SqlScheduledTaskShare, SqlWorkflowShare)
_Grant = TypeVar("_Grant")


def _grant_page(
    session: Session,
    model: type[_GrantRow],
    resource: ColumnElement[bool],
    to_entity: Callable[[_GrantRow], _Grant],
    *,
    limit: int,
    after_user_id: str | None,
) -> tuple[list[_Grant], str | None]:
    """Read one page of a resource's grants ordered by grantee.

    The cursor is the last returned user_id; the next page reads ``user_id > cursor``.

    :raises OmnigentError: ``INVALID_INPUT`` unless ``1 <= limit <= MAX_GRANTS_PAGE_SIZE``.
    """
    if not 1 <= limit <= MAX_GRANTS_PAGE_SIZE:
        raise OmnigentError(
            f"limit must be between 1 and {MAX_GRANTS_PAGE_SIZE}.",
            code=ErrorCode.INVALID_INPUT,
        )
    stmt = (
        select(model)
        .where(model.workspace_id == current_workspace_id(), resource)
        .order_by(model.user_id.asc())
        .limit(limit + 1)
    )
    if after_user_id is not None:
        stmt = stmt.where(model.user_id > after_user_id)
    rows = session.execute(stmt).scalars().all()
    page = rows[:limit]
    next_cursor = page[-1].user_id if len(rows) > limit else None
    return [to_entity(row) for row in page], next_cursor


_ShareModel = type[SqlScheduledTaskShare] | type[SqlWorkflowShare]


def _delete_grant_batch(
    session: Session,
    *,
    model: _ShareModel,
    match: ColumnElement[bool],
    key_column: InstrumentedAttribute[str],
    after: str | None,
    batch_size: int,
    proceed: Callable[[Session], bool] | None,
) -> tuple[str | None, int]:
    """Delete up to *batch_size* matching grants past *after*; return the last key and count."""
    if proceed is not None and not proceed(session):
        return None, 0
    stmt = (
        select(key_column)
        .where(model.workspace_id == current_workspace_id(), match)
        .order_by(key_column)
        .limit(batch_size)
    )
    if after is not None:
        stmt = stmt.where(key_column > after)
    keys = list(session.execute(stmt).scalars())
    if not keys:
        return None, 0
    result = cast(
        CursorResult[tuple[object]],
        session.execute(
            delete(model).where(
                model.workspace_id == current_workspace_id(),
                match,
                key_column.in_(keys),
            )
        ),
    )
    return keys[-1], result.rowcount


def _delete_grants_in_batches(
    session_maker: NamedManagedSessionMaker,
    operation_name: str,
    *,
    model: _ShareModel,
    match: ColumnElement[bool],
    key_column: InstrumentedAttribute[str],
    batch_size: int,
    proceed: Callable[[Session], bool] | None = None,
) -> int:
    """Walk an index over the matching grants, deleting one batch per transaction.

    Stops at an empty batch, or when *proceed* returns ``False`` at the start of one.
    """
    deleted, after = 0, None
    while True:
        after, count = run_write_transaction(
            session_maker,
            operation_name,
            partial(
                _delete_grant_batch,
                model=model,
                match=match,
                key_column=key_column,
                after=after,
                batch_size=batch_size,
                proceed=proceed,
            ),
        )
        if after is None:
            return deleted
        deleted += count


def delete_scheduled_task_grants(
    session_maker: NamedManagedSessionMaker, scheduled_task_id: str, *, batch_size: int
) -> int:
    """Delete a task's grants along the primary key, one bounded batch per transaction."""
    return _delete_grants_in_batches(
        session_maker,
        "delete_scheduled_task_grant_batch",
        model=SqlScheduledTaskShare,
        match=SqlScheduledTaskShare.scheduled_task_id == scheduled_task_id,
        key_column=SqlScheduledTaskShare.user_id,
        batch_size=batch_size,
    )


def delete_deleted_task_grants(
    session_maker: NamedManagedSessionMaker, scheduled_task_id: str, *, batch_size: int
) -> int:
    """Delete a deleted task's grants, one bounded batch per transaction.

    Each batch first locks the task row and stops unless the task is deleted or gone,
    so a live task, such as one a re-registered owner created, keeps its grants.
    """

    def task_is_deleted(session: Session) -> bool:
        state = session.execute(
            select(SqlScheduledTask.state)
            .where(
                SqlScheduledTask.workspace_id == current_workspace_id(),
                SqlScheduledTask.id == scheduled_task_id,
            )
            .with_for_update()
        ).scalar_one_or_none()
        return state is None or state == encode_scheduled_task_state("deleted")

    return _delete_grants_in_batches(
        session_maker,
        "delete_deleted_task_grant_batch",
        model=SqlScheduledTaskShare,
        match=SqlScheduledTaskShare.scheduled_task_id == scheduled_task_id,
        key_column=SqlScheduledTaskShare.user_id,
        batch_size=batch_size,
        proceed=task_is_deleted,
    )


def _account_is_deleted(user_id: str) -> Callable[[Session], bool]:
    """A batch check that locks *user_id*'s account and passes while it is deleted or gone."""

    def account_is_deleted(session: Session) -> bool:
        account = lock_account(session, user_id)
        return account is None or account.deleted_at is not None

    return account_is_deleted


def delete_deleted_account_grants(
    session_maker: NamedManagedSessionMaker, user_id: str, *, batch_size: int
) -> int:
    """Delete the automation grants a deleted account held, one bounded batch per transaction.

    Walks ``ix_scheduled_task_shares_user_id``. Each batch first locks the account and
    stops once the name belongs to a live account again, whose grants are its own.
    """
    account_is_deleted = _account_is_deleted(user_id)

    return _delete_grants_in_batches(
        session_maker,
        "delete_deleted_account_grant_batch",
        model=SqlScheduledTaskShare,
        match=SqlScheduledTaskShare.user_id == user_id,
        key_column=SqlScheduledTaskShare.scheduled_task_id,
        batch_size=batch_size,
        proceed=account_is_deleted,
    )


def holds_scheduled_task_grants(session: Session, user_id: str) -> bool:
    """Whether any grant to *user_id* remains in the workspace, in one indexed probe."""
    return session.execute(
        select(
            exists().where(
                SqlScheduledTaskShare.workspace_id == current_workspace_id(),
                SqlScheduledTaskShare.user_id == user_id,
            )
        )
    ).scalar_one()


def _to_scheduled_task_permission(row: SqlScheduledTaskShare) -> ScheduledTaskPermission:
    """Convert a :class:`SqlScheduledTaskShare` ORM row to a domain entity."""
    return ScheduledTaskPermission(
        user_id=row.user_id,
        scheduled_task_id=row.scheduled_task_id,
        level=row.level,
    )


def delete_workflow_grants(
    session_maker: NamedManagedSessionMaker, workflow_id: str, *, batch_size: int
) -> int:
    """Delete a workflow's grants along the primary key, one bounded batch per transaction."""
    return _delete_grants_in_batches(
        session_maker,
        "delete_workflow_grant_batch",
        model=SqlWorkflowShare,
        match=SqlWorkflowShare.workflow_id == workflow_id,
        key_column=SqlWorkflowShare.user_id,
        batch_size=batch_size,
    )


def delete_deleted_account_workflow_grants(
    session_maker: NamedManagedSessionMaker, user_id: str, *, batch_size: int
) -> int:
    """Delete the workflow grants a deleted account held, one bounded batch per transaction.

    Walks ``ix_workflow_shares_user_id``. Each batch first locks the account and stops
    once the name belongs to a live account again, whose grants are its own.
    """
    return _delete_grants_in_batches(
        session_maker,
        "delete_deleted_account_workflow_grant_batch",
        model=SqlWorkflowShare,
        match=SqlWorkflowShare.user_id == user_id,
        key_column=SqlWorkflowShare.workflow_id,
        batch_size=batch_size,
        proceed=_account_is_deleted(user_id),
    )


def holds_workflow_grants(session: Session, user_id: str) -> bool:
    """Whether any workflow grant to *user_id* remains in the workspace, in one indexed probe."""
    return session.execute(
        select(
            exists().where(
                SqlWorkflowShare.workspace_id == current_workspace_id(),
                SqlWorkflowShare.user_id == user_id,
            )
        )
    ).scalar_one()


def delete_grants_on_workflows(
    session: Session, workflow_ids: Sequence[str], *, batch_size: int
) -> int:
    """Delete up to *batch_size* grants on *workflow_ids* in the caller's transaction.

    For deleting workflows a bounded batch at a time: their grants go first, so none
    outlives its workflow. Each workflow's grants are read along its primary-key
    prefix, limited to the room left in the batch, so a batch scans ``O(batch_size)``
    rows however many other grants the workspace holds.

    :returns: The number of grants deleted; ``0`` once the workflows have none.
    """
    deleted = 0
    for workflow_id in sorted(workflow_ids):
        room = batch_size - deleted
        if room <= 0:
            break
        user_ids = list(
            session.execute(
                select(SqlWorkflowShare.user_id)
                .where(
                    SqlWorkflowShare.workspace_id == current_workspace_id(),
                    SqlWorkflowShare.workflow_id == workflow_id,
                )
                .order_by(SqlWorkflowShare.user_id)
                .limit(room)
            ).scalars()
        )
        if user_ids:
            session.execute(
                delete(SqlWorkflowShare).where(
                    SqlWorkflowShare.workspace_id == current_workspace_id(),
                    SqlWorkflowShare.workflow_id == workflow_id,
                    SqlWorkflowShare.user_id.in_(user_ids),
                )
            )
            deleted += len(user_ids)
    return deleted


def _to_workflow_permission(row: SqlWorkflowShare) -> WorkflowPermission:
    """Convert a :class:`SqlWorkflowShare` ORM row to a domain entity."""
    return WorkflowPermission(user_id=row.user_id, workflow_id=row.workflow_id, level=row.level)


def _shared_resource_ids(
    session: Session,
    grantee: InstrumentedAttribute[str],
    resource: InstrumentedAttribute[str],
    principals: Sequence[str],
    *,
    after: str | None,
    limit: int,
) -> tuple[list[str], bool]:
    """The first *limit* resource IDs past *after* shared with any principal, by ID.

    Each principal walks its share table's user index for at most ``limit + 1`` rows.
    The first ``limit + 1`` distinct IDs are each within their principal's window.

    :param grantee: The share table's ``user_id`` column.
    :param resource: Its resource ID column, e.g. ``SqlWorkflowShare.workflow_id``.
    :returns: ``(ids, has_more)``.
    """
    workspace = grantee.class_.workspace_id
    windows = []
    for principal in sorted(set(principals)):
        window = (
            select(resource)
            .where(workspace == current_workspace_id(), grantee == principal)
            .order_by(resource)
            .limit(limit + 1)
        )
        if after is not None:
            window = window.where(resource > after)
        windows.append(select(window.subquery().c[resource.key]))
    if not windows:
        return [], False
    candidates = sorted(set(session.execute(union_all(*windows)).scalars()))
    return candidates[:limit], len(candidates) > limit


class SqlAlchemyPermissionStore(PermissionStore):
    """SQLAlchemy-backed implementation of :class:`PermissionStore`.

    Persists session permissions in a relational database via
    SQLAlchemy ORM. Uses dialect-aware upsert for grants
    (SQLite ``ON CONFLICT DO UPDATE``, PostgreSQL
    ``ON CONFLICT ... DO UPDATE``).
    """

    # Grants deleted per transaction; tests shrink it to span several batches.
    _cleanup_batch_size = 100

    def __init__(self, storage_location: str, *, schema_policy: SchemaPolicy = "create") -> None:
        """Initialize the SQLAlchemy permission store.

        :param storage_location: SQLAlchemy database URI,
            e.g. ``"sqlite:///omnigent.db"``.
        """
        super().__init__(storage_location)
        self._engine = get_or_create_engine(storage_location, **schema_options(schema_policy))
        self._session = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.permission_store",
        )
        self._session_immediate = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.permission_store",
            immediate=True,
        )
        # resolve_access cache (see _RESOLVE_ACCESS_CACHE_TTL_ENV). An LRU keyed
        # (conversation_id, workspace_id, user_id, account_generation) -> (expiry, access).
        # Grant/revoke drop a session id's entries in every workspace — including the
        # shared __public__ grant, which affects every user of that session — without
        # depending on the ambient workspace context.
        # The hard entry cap bounds memory on a long-lived replica. Per store
        # instance, so each replica caches independently and tests get a fresh
        # cache with each store. ``_resolve_cache_clock`` is injectable for
        # deterministic TTL tests.
        self._resolve_cache_ttl_s = _resolve_access_cache_ttl_s()
        self._resolve_cache_max_entries = _resolve_access_cache_max_entries()
        self._resolve_cache: collections.OrderedDict[
            _ResolveAccessCacheKey, tuple[float, ResolvedAccess]
        ] = collections.OrderedDict()
        # Invalidate one session's viewers without scanning unrelated cached sessions.
        self._resolve_cache_keys_by_session: dict[str, _ResolveAccessCacheBucket] = {}
        self._resolve_cache_lock = threading.Lock()
        self._resolve_cache_clock: Callable[[], float] = time.monotonic
        # Bumped by every invalidation. resolve_access samples it before its DB
        # read and refuses to store a result sampled under an older generation,
        # so a reader whose snapshot predates a concurrent grant/revoke commit
        # cannot re-poison the cache after that write already evicted.
        self._resolve_cache_generation = 0

    def grant(
        self,
        user_id: str,
        conversation_id: str,
        level: int,
        *,
        ensure_minimum: bool = False,
    ) -> SessionPermission:
        """Upsert a permission grant. See base class for contract."""

        def write(session: Session) -> int:
            require_active_account(session, user_id)
            dialect = self._engine.dialect.name
            session.execute(
                _upsert_grant(
                    dialect,
                    SqlSessionPermission,
                    {"user_id": user_id, "conversation_id": conversation_id},
                    level,
                    ensure_minimum=ensure_minimum,
                )
            )
            if dialect == "mysql" and user_id != RESERVED_USER_PUBLIC:
                # The key's collation can treat a private grantee as the public ID.
                public_alias = session.scalar(
                    select(SqlSessionPermission.user_id).where(
                        SqlSessionPermission.workspace_id == current_workspace_id(),
                        SqlSessionPermission.conversation_id == conversation_id,
                        SqlSessionPermission.user_id == user_id,
                        SqlSessionPermission.user_id == RESERVED_USER_PUBLIC,
                    )
                )
                if public_alias is not None:
                    raise _reserved_grantee_error(user_id, "A session")
            session.flush()
            if ensure_minimum:
                return session.execute(
                    select(SqlSessionPermission.level).where(
                        SqlSessionPermission.workspace_id == current_workspace_id(),
                        SqlSessionPermission.user_id == user_id,
                        SqlSessionPermission.conversation_id == conversation_id,
                    )
                ).scalar_one()
            return level

        granted_level = run_write_transaction(
            self._session_immediate,
            "grant_permission",
            write,
        )
        # Evict after commit: the grant changed this session's access picture.
        self._invalidate_resolve_cache_for_session(conversation_id)
        return SessionPermission(
            user_id=user_id,
            conversation_id=conversation_id,
            level=granted_level,
        )

    def grant_if_absent(self, user_id: str, conversation_id: str, level: int) -> bool:
        """Insert a grant unless the grantee holds one. See base class for contract.

        The insert leaves an existing row unchanged, so a stored grant never changes.
        A locking read finds an existing grant first; on MySQL its gap lock and on
        SQLite the write lock hold off a concurrent insert. On PostgreSQL and
        CockroachDB a grant can still commit between the read and the insert, so the
        insert's ``RETURNING`` row decides whether it wrote one.
        """

        def write(session: Session) -> bool:
            require_active_account(session, user_id)
            held = session.execute(
                select(SqlSessionPermission.level)
                .where(
                    SqlSessionPermission.workspace_id == current_workspace_id(),
                    SqlSessionPermission.user_id == user_id,
                    SqlSessionPermission.conversation_id == conversation_id,
                )
                .with_for_update()
            ).first()
            if held is not None:
                return False
            dialect = self._engine.dialect.name
            insert = _upsert_grant(
                dialect,
                SqlSessionPermission,
                {"user_id": user_id, "conversation_id": conversation_id},
                level,
                keep_existing=True,
            )
            if dialect in ("postgresql", "cockroachdb"):
                # ON CONFLICT DO NOTHING returns no row when a concurrent grant won.
                inserted = session.execute(insert.returning(SqlSessionPermission.user_id))
                return inserted.first() is not None
            session.execute(insert)
            return True

        written = run_write_transaction(
            self._session_immediate, "grant_permission_if_absent", write
        )
        if written:
            self._invalidate_resolve_cache_for_session(conversation_id)
        return written

    def revoke(self, user_id: str, conversation_id: str) -> bool:
        """Remove a permission grant. See base class for contract."""

        def write(session: Session) -> bool:
            result = cast(
                CursorResult[tuple[object]],
                session.execute(
                    delete(SqlSessionPermission).where(
                        SqlSessionPermission.workspace_id == current_workspace_id(),
                        SqlSessionPermission.user_id == user_id,
                        SqlSessionPermission.conversation_id == conversation_id,
                    )
                ),
            )
            return result.rowcount > 0

        deleted = run_write_transaction(
            self._session_immediate,
            "revoke_permission",
            write,
        )
        # Evict after commit: a revoke must not be served stale from this
        # instance's cache.
        self._invalidate_resolve_cache_for_session(conversation_id)
        return deleted

    def revoke_if_level(self, user_id: str, conversation_id: str, level: int) -> bool:
        """Remove a grant still at *level* in one conditional delete. See base class."""

        def write(session: Session) -> bool:
            result = cast(
                CursorResult[tuple[object]],
                session.execute(
                    delete(SqlSessionPermission).where(
                        SqlSessionPermission.workspace_id == current_workspace_id(),
                        SqlSessionPermission.user_id == user_id,
                        SqlSessionPermission.conversation_id == conversation_id,
                        SqlSessionPermission.level == level,
                    )
                ),
            )
            return result.rowcount > 0

        deleted = run_write_transaction(
            self._session_immediate, "revoke_permission_at_level", write
        )
        # Evict after commit, as revoke does.
        self._invalidate_resolve_cache_for_session(conversation_id)
        return deleted

    def get(self, user_id: str, conversation_id: str) -> SessionPermission | None:
        """Look up a single grant. See base class for contract."""
        with self._session("select_permission") as session:
            row = session.get(
                SqlSessionPermission, (current_workspace_id(), user_id, conversation_id)
            )
            return _to_entity(row) if row is not None else None

    def reassign_user_grants(self, from_user_id: str, to_user_id: str) -> int:
        """Move all of one user's session grants to another user.

        Used on a single-user loopback server's first accounts setup to
        hand the new admin the sessions previously owned by the reserved
        ``local`` user, so pre-accounts chats stay visible after opting
        into accounts. For each grant on *from_user_id*: if *to_user_id*
        has no grant for that conversation, repoint the grant; otherwise
        drop the duplicate ``from`` grant. The destination user row is
        ensured first so the ``session_permissions.user_id`` foreign key
        (``users.id``) holds.

        :param from_user_id: Source grantee whose grants move, e.g.
            ``"local"``.
        :param to_user_id: Destination grantee that receives them, e.g.
            ``"alice"``.
        :returns: The number of grants repointed to *to_user_id*.
        """

        def write(session: Session) -> tuple[int, bool]:
            require_active_account(session, to_user_id)
            # FK target: ensure the destination users.id row exists. Don't
            # downgrade an existing admin flag; only create it if missing.
            if session.get(SqlUser, (current_workspace_id(), to_user_id)) is None:
                session.add(SqlUser(id=to_user_id, is_admin=False))
                session.flush()
            rows = (
                session.execute(
                    select(SqlSessionPermission).where(
                        SqlSessionPermission.workspace_id == current_workspace_id(),
                        SqlSessionPermission.user_id == from_user_id,
                    )
                )
                .scalars()
                .all()
            )
            if not rows:
                return 0, False
            conversation_ids = [r.conversation_id for r in rows]
            # Single query: which conversation_ids does to_user already hold?
            existing_to = set(
                session.execute(
                    select(SqlSessionPermission.conversation_id).where(
                        SqlSessionPermission.workspace_id == current_workspace_id(),
                        SqlSessionPermission.user_id == to_user_id,
                        SqlSessionPermission.conversation_id.in_(conversation_ids),
                    )
                ).scalars()
            )
            # Partition into duplicates (to_user already has access) vs. reassigns.
            duplicate_ids = [cid for cid in conversation_ids if cid in existing_to]
            reassign_ids = [cid for cid in conversation_ids if cid not in existing_to]
            # Bulk delete duplicates (to_user already has the grant).
            if duplicate_ids:
                session.execute(
                    delete(SqlSessionPermission).where(
                        SqlSessionPermission.workspace_id == current_workspace_id(),
                        SqlSessionPermission.user_id == from_user_id,
                        SqlSessionPermission.conversation_id.in_(duplicate_ids),
                    )
                )
            # Bulk UPDATE reassigns in one statement.
            if reassign_ids:
                # user_id is part of the PK, so use a Core UPDATE.
                session.execute(
                    update(SqlSessionPermission)
                    .where(
                        SqlSessionPermission.workspace_id == current_workspace_id(),
                        SqlSessionPermission.user_id == from_user_id,
                        SqlSessionPermission.conversation_id.in_(reassign_ids),
                    )
                    .values(user_id=to_user_id)
                )
            return len(reassign_ids), True

        moved, changed = run_write_transaction(
            self._session_immediate,
            "reassign_user_grants",
            write,
        )
        # Grants moved between users across sessions; drop this store's cache
        # only when the transaction found source grants to change.
        if changed:
            self._invalidate_resolve_cache_all()
        return moved

    def list_for_session(
        self,
        conversation_id: str,
        *,
        limit: int = 100,
        after_user_id: str | None = None,
    ) -> tuple[list[SessionPermission], str | None]:
        """Return grants on a session with cursor pagination. See base class for contract."""
        with self._session("list_session_permissions") as session:
            return _grant_page(
                session,
                SqlSessionPermission,
                SqlSessionPermission.conversation_id == conversation_id,
                _to_entity,
                limit=limit,
                after_user_id=after_user_id,
            )

    def list_for_sessions(
        self,
        conversation_ids: list[str],
        *,
        user_id: str | None = None,
        after_user_ids: Mapping[str, str] | None = None,
    ) -> dict[str, list[SessionPermission]]:
        """Return grants, applying ``conversation_id != root OR user_id > last``
        for each bound in ``after_user_ids``. See base class for contract.
        """
        if not conversation_ids:
            return {}

        def read(session: Session, ids: list[str]) -> list[SessionPermission]:
            # Convert to entities inside the session so ORM attributes are
            # accessed while the session is still open (avoids DetachedInstanceError).
            return [
                _to_entity(r)
                for r in session.execute(
                    select(SqlSessionPermission).where(
                        SqlSessionPermission.workspace_id == current_workspace_id(),
                        SqlSessionPermission.conversation_id.in_(ids),
                        *(
                            [SqlSessionPermission.user_id == user_id]
                            if user_id is not None
                            else []
                        ),
                        *(
                            or_(
                                SqlSessionPermission.conversation_id != conversation_id,
                                SqlSessionPermission.user_id > last_user_id,
                            )
                            for conversation_id, last_user_id in (after_user_ids or {}).items()
                            if conversation_id in ids
                        ),
                    )
                )
                .scalars()
                .all()
            ]

        with self._session("list_permissions_for_sessions") as session:
            if (
                self._engine.dialect.name == "cloudflare_d1"
                and bounded_store_reads_enabled()
                and len(conversation_ids)
                + 2 * sum(cid in conversation_ids for cid in (after_user_ids or {}))
                > d1_ids_per_statement(1 + (user_id is not None))
            ):
                budget = d1_ids_per_statement(1 + (user_id is not None))
                chunks: list[list[str]] = []
                chunk: list[str] = []
                used = 0
                for conversation_id in dict.fromkeys(conversation_ids):
                    cost = 1 + 2 * (conversation_id in (after_user_ids or {}))
                    if used + cost > budget:
                        chunks.append(chunk)
                        chunk, used = [], 0
                    chunk.append(conversation_id)
                    used += cost
                chunks.append(chunk)
                entities = [entity for chunk in chunks for entity in read(session, chunk)]
            else:
                entities = read(session, conversation_ids)
        result: dict[str, list[SessionPermission]] = {cid: [] for cid in conversation_ids}
        for entity in entities:
            result[entity.conversation_id].append(entity)
        return result

    def list_direct_for_sessions_limited(
        self, conversation_ids: Sequence[str], *, limit: int
    ) -> dict[str, list[SessionPermission]]:
        """Return at most *limit* direct grants per session, by user id, in one statement.

        Each session reads its own bounded range of ``ix_session_permissions_conversation_id``.
        """
        ids = list(dict.fromkeys(conversation_ids))
        if not ids:
            return {}
        workspace = current_workspace_id()
        windows = [
            select(
                select(SqlSessionPermission)
                .where(
                    SqlSessionPermission.workspace_id == workspace,
                    SqlSessionPermission.conversation_id == conversation_id,
                )
                .order_by(SqlSessionPermission.user_id)
                .limit(limit)
                .subquery()
            )
            for conversation_id in ids
        ]
        query = select(SqlSessionPermission).from_statement(union_all(*windows))
        with self._session("list_bounded_permissions_for_sessions") as session:
            entities = [_to_entity(row) for row in session.scalars(query)]
        result: dict[str, list[SessionPermission]] = {
            conversation_id: [] for conversation_id in ids
        }
        for entity in sorted(entities, key=lambda grant: grant.user_id):
            result[entity.conversation_id].append(entity)
        return result

    def list_for_user(self, user_id: str, *, limit: int = 1000) -> list[SessionPermission]:
        """Return all grants for a user. See base class for contract."""
        with self._session("list_user_permissions") as session:
            rows = (
                session.execute(
                    select(SqlSessionPermission)
                    .where(
                        SqlSessionPermission.workspace_id == current_workspace_id(),
                        SqlSessionPermission.user_id == user_id,
                    )
                    .limit(limit)
                )
                .scalars()
                .all()
            )
            return [_to_entity(r) for r in rows]

    def ensure_user(self, user_id: str, *, is_admin: bool = False) -> None:
        """Upsert a user row. See base class for contract."""

        def write(session: Session) -> None:
            require_active_account(session, user_id)
            dialect = self._engine.dialect.name
            values = {"id": user_id, "is_admin": is_admin}
            stmt: Insert
            if dialect == "sqlite":
                stmt = (
                    sqlite_insert(SqlUser)
                    .values(**values)
                    .on_conflict_do_nothing(index_elements=["workspace_id", "id"])
                )
            elif dialect == "mysql":
                # ON DUPLICATE KEY UPDATE with a no-op to silently skip conflicts.
                stmt = (
                    mysql_insert(SqlUser)
                    .values(**values)
                    .on_duplicate_key_update(id=literal(user_id))
                )
            else:
                stmt = (
                    pg_insert(SqlUser)
                    .values(**values)
                    .on_conflict_do_nothing(index_elements=["workspace_id", "id"])
                )
            session.execute(stmt)

        run_write_transaction(self._session_immediate, "ensure_user", write)

    def get_user(self, user_id: str) -> Account | None:
        """Read the target identity without creating it. See base class."""
        with self._session("read_target_account") as session:
            row = session.get(SqlUser, (current_workspace_id(), user_id))
            return _to_account(row) if row is not None and row.deleted_at is None else None

    def validate_account_authority(self, user_id: str | None) -> None:
        """Validate the captured actor under the same account lock as grant writes."""
        run_write_transaction(
            self._session_immediate,
            "validate_account_authority",
            lambda session: require_active_account(session, user_id),
        )

    def deleted_accounts(self, user_ids: Sequence[str]) -> set[str]:
        """Return the given IDs a deleted account's key matches. See base class.

        Compared in SQL, one primary-key probe each in a single statement, so a
        spelling the key's collation equates with a deleted account counts, as it
        would at login, and comes back as given.
        """
        wanted = sorted(set(user_ids))
        if not wanted:
            return set()
        probes = [
            case(
                (
                    exists().where(
                        SqlUser.workspace_id == current_workspace_id(),
                        SqlUser.id == user_id,
                        SqlUser.deleted_at.is_not(None),
                    ),
                    literal(True),
                ),
                else_=literal(False),
            )
            for user_id in wanted
        ]
        with self._session("read_deleted_accounts") as session:
            deleted = session.execute(select(*probes)).one()
        return {user_id for user_id, gone in zip(wanted, deleted, strict=True) if gone}

    def outlived_accounts(self, user_ids: Sequence[str]) -> set[str]:
        """Accounts this request authenticated as that are gone. See base class."""
        wanted = sorted({u for u in user_ids if account_generation(u) is not None})
        if not wanted:
            return set()
        with self._session("read_outlived_accounts") as session:
            rows = session.execute(
                select(SqlUser.id, SqlUser.deleted_at, SqlUser.account_generation).where(
                    SqlUser.workspace_id == current_workspace_id(), SqlUser.id.in_(wanted)
                )
            ).all()
        live = {row.id: row.account_generation for row in rows if row.deleted_at is None}
        return {
            user_id
            for user_id in wanted
            if user_id in live and live[user_id] != account_generation(user_id)
        } | {row.id for row in rows if row.deleted_at is not None and row.id not in live}

    def account_registrations(self, user_ids: Sequence[str]) -> dict[str, str]:
        """Name each live account's registration. See base class.

        One primary-key probe per ID in a single statement, so each comes back as given.
        """
        wanted = sorted(set(user_ids))
        if not wanted:
            return {}
        probes = [
            select(SqlUser.created_at)
            .where(
                SqlUser.workspace_id == current_workspace_id(),
                SqlUser.id == user_id,
                SqlUser.deleted_at.is_(None),
                # The account this request authenticated as, not one registered under the
                # name since: a request that outlived its account names no registration.
                *(
                    [SqlUser.account_generation == generation]
                    if (generation := account_generation(user_id)) is not None
                    else []
                ),
            )
            .scalar_subquery()
            for user_id in wanted
        ]
        with self._session("read_account_registrations") as session:
            created = session.execute(select(*probes)).one()
        found = {
            user_id: account_registration(created_at)
            for user_id, created_at in zip(wanted, created, strict=True)
        }
        return {user_id: name for user_id, name in found.items() if name is not None}

    def account_registration_state(self, user_id: str) -> tuple[str | None, bool]:
        """One primary-key read for the registration and whether the account is gone.

        Same answers as the three batch reads it replaces: a deleted row is gone with no
        registration; a live row the request didn't authenticate as (its generation differs
        from the captured one) names none and is gone; otherwise the row's own registration.
        """
        with self._session("read_account_registration_state") as session:
            row = session.execute(
                select(SqlUser.created_at, SqlUser.deleted_at, SqlUser.account_generation).where(
                    SqlUser.workspace_id == current_workspace_id(), SqlUser.id == user_id
                )
            ).one_or_none()
        if row is None:
            return None, False
        if row.deleted_at is not None:
            return None, True
        generation = account_generation(user_id)
        if generation is not None and row.account_generation != generation:
            return None, True
        return account_registration(row.created_at), False

    def user_exists(self, user_id: str) -> bool:
        """Check for a user row. See base class for contract."""
        with self._session("select_user_exists") as session:
            return session.execute(
                select(
                    exists().where(
                        SqlUser.workspace_id == current_workspace_id(),
                        SqlUser.id == user_id,
                        SqlUser.deleted_at.is_(None),
                    )
                )
            ).scalar_one()

    def list_users(self, *, limit: int = 1000) -> list[Account]:
        """List every real user row. See base class for contract."""
        with self._session("list_users") as session:
            rows = (
                session.execute(
                    select(SqlUser)
                    .where(SqlUser.workspace_id == current_workspace_id())
                    .limit(limit)
                )
                .scalars()
                .all()
            )
            return [
                _to_account(r)
                for r in rows
                if r.id not in _HIDDEN_LIST_USERS and r.deleted_at is None
            ]

    def is_admin(self, user_id: str) -> bool:
        """Check the admin flag. See base class for contract."""
        with self._session("select_user_admin_status") as session:
            return bool(
                session.execute(
                    select(SqlUser.is_admin).where(
                        SqlUser.workspace_id == current_workspace_id(),
                        SqlUser.id == user_id,
                        SqlUser.deleted_at.is_(None),
                    )
                ).scalar_one_or_none()
            )

    def set_admin(self, user_id: str, is_admin: bool) -> None:
        """Set the admin flag on an existing user. See base class for contract."""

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
        # The admin flag flips access on every session for this user; drop
        # this store's cache.
        self._invalidate_resolve_cache_all()

    def check_access(
        self,
        user_id: str | None,
        conversation_id: str,
        required_level: int,
        *,
        project_id: str | None = None,
    ) -> bool:
        """Check grant-level access, filtering a filed root's grants through the store seam."""
        return self._check_access(user_id, conversation_id, required_level, project_id)[0]

    def check_access_with_snapshot(
        self, user_id: str | None, root_id: str, required_level: int, *, project_id: str | None
    ) -> tuple[bool, Callable[[], ResolvedAccess]]:
        """See base class; one read decides and gives it, unless a subclass overrides the check."""
        if type(self).check_access is not SqlAlchemyPermissionStore.check_access:
            return super().check_access_with_snapshot(
                user_id, root_id, required_level, project_id=project_id
            )
        allowed, decided = self._check_access(user_id, root_id, required_level, project_id)
        return allowed, lambda: decided

    def _check_access(
        self,
        user_id: str | None,
        conversation_id: str,
        required_level: int,
        project_id: str | None,
    ) -> tuple[bool, ResolvedAccess]:
        decided = ResolvedAccess(False, None, None)
        if user_id is None:
            return False, decided

        def allows(access: ResolvedAccess) -> bool:
            return any(
                level_satisfies(level, required_level)
                for level in (
                    access.user_grant_level,
                    effective_public_level(access.public_grant_level),
                )
            )

        def filtered_allows(access: ResolvedAccess) -> bool:
            nonlocal decided
            if project_id is not None:
                access = self.filter_session_access(
                    user_id, conversation_id, access, project_id=project_id
                )
            decided = access
            return allows(access)

        def last_read() -> AbstractContextManager[None]:
            # While Factory may be on, the filter's project read reuses the checkout of the
            # grant read before it, so each grant read keeps main's own checkout.
            from omnigent.server.session_sharing import factory_session_policy_enabled

            if project_id is not None and factory_session_policy_enabled():
                return shared_read_scope()
            return nullcontext()

        with last_read():
            grant = self.get(user_id, conversation_id)
            user_level = grant.level if grant is not None else None
            if level_satisfies(user_level, required_level):
                return filtered_allows(ResolvedAccess(False, user_level, None)), decided
        with last_read():
            public_grant = self.get(RESERVED_USER_PUBLIC, conversation_id)
            public_level = public_grant.level if public_grant is not None else None
            access = ResolvedAccess(False, user_level, public_level)
            return allows(access) and filtered_allows(access), decided

    def get_permission_level(
        self,
        user_id: str | None,
        conversation_id: str,
    ) -> int | None:
        """Return the user's effective permission level. See base class for contract."""
        if user_id is None:
            return None
        if effective_admin(self.is_admin(user_id)):
            return LEVEL_OWNER
        if type(self).get is not SqlAlchemyPermissionStore.get:
            # Deployment stores may translate ids or add policy in their lookup.
            grant = self.get(user_id, conversation_id)
            public_grant = self.get(RESERVED_USER_PUBLIC, conversation_id)
            user_level = grant.level if grant is not None else None
            public_level = public_grant.level if public_grant is not None else None
        else:
            # Scalar probes preserve database collation semantics for principal ids.
            probes = [
                _session_grant_level_probe(principal, conversation_id)
                for principal in (user_id, RESERVED_USER_PUBLIC)
            ]
            with self._session("get_permission_level") as session:
                user_level, public_level = session.execute(select(*probes)).one()
        levels = [
            level
            for level in (
                user_level,
                effective_public_level(public_level),
            )
            if level is not None
        ]
        return max(levels, key=level_rank) if levels else None

    def _resolve_cache_lookup(self, conversation_id: str, user_id: str) -> ResolvedAccess | None:
        """Return a live cached resolve_access result, or ``None`` on miss/expiry."""
        now = self._resolve_cache_clock()
        key = (conversation_id, current_workspace_id(), user_id, account_generation(user_id))
        with self._resolve_cache_lock:
            entry = self._resolve_cache.get(key)
            if entry is None:
                return None
            expiry, access = entry
            if now >= expiry:
                self._remove_resolve_cache_key(key)
                return None
            self._resolve_cache.move_to_end(key)  # LRU: mark most-recently used
            return access

    def _remove_resolve_cache_key(self, key: _ResolveAccessCacheKey) -> None:
        """Remove an entry and its session index; the caller holds the cache lock."""
        del self._resolve_cache[key]
        bucket = self._resolve_cache_keys_by_session[key[0]]
        bucket.keys.remove(key)
        if not bucket.keys:
            del self._resolve_cache_keys_by_session[key[0]]
        elif 2 * len(bucket.keys) <= bucket.high_watermark:
            # Sets retain capacity after removal; geometric rebuilds bound it
            # to live keys while keeping removal amortized O(1).
            bucket.keys = set(iter(bucket.keys))
            bucket.high_watermark = len(bucket.keys)

    def _resolve_cache_generation_now(self) -> int:
        """Sample the invalidation generation before a read begins."""
        with self._resolve_cache_lock:
            return self._resolve_cache_generation

    def _resolve_cache_store(
        self,
        conversation_id: str,
        user_id: str,
        access: ResolvedAccess,
        generation: int,
    ) -> None:
        """Cache one *granted* resolve_access result until now + TTL.

        Dropped when *generation* is stale — an invalidation landed while this
        result was being read, so the value may predate that write and must not
        be stored on top of the eviction it already performed. Enforces the LRU
        entry cap so the cache cannot grow without bound on a long-lived replica.
        """
        key = (conversation_id, current_workspace_id(), user_id, account_generation(user_id))
        expiry = self._resolve_cache_clock() + self._resolve_cache_ttl_s
        with self._resolve_cache_lock:
            if generation != self._resolve_cache_generation:
                return
            self._resolve_cache[key] = (expiry, access)
            bucket = self._resolve_cache_keys_by_session.get(conversation_id)
            if bucket is None:
                self._resolve_cache_keys_by_session[conversation_id] = _ResolveAccessCacheBucket(
                    {key}, 1
                )
            else:
                bucket.keys.add(key)
                bucket.high_watermark = max(bucket.high_watermark, len(bucket.keys))
            self._resolve_cache.move_to_end(key)
            max_entries = self._resolve_cache_max_entries
            if max_entries > 0:
                while len(self._resolve_cache) > max_entries:
                    self._remove_resolve_cache_key(next(iter(self._resolve_cache)))

    def _invalidate_resolve_cache_for_session(self, conversation_id: str) -> None:
        """Drop every cached decision for one session (all users + ``__public__``)."""
        with self._resolve_cache_lock:
            self._resolve_cache_generation += 1
            bucket = self._resolve_cache_keys_by_session.pop(conversation_id, None)
            if bucket is not None:
                for key in bucket.keys:
                    del self._resolve_cache[key]

    def _invalidate_resolve_cache_all(self) -> None:
        """Drop the whole cache — for admin-flag or bulk-grant changes."""
        with self._resolve_cache_lock:
            self._resolve_cache_generation += 1
            self._resolve_cache.clear()
            self._resolve_cache_keys_by_session.clear()

    def resolve_access(
        self,
        user_id: str | None,
        conversation_id: str,
    ) -> ResolvedAccess:
        """Resolve admin flag + user + public grants together. See base class."""
        if user_id is None:
            return ResolvedAccess(
                is_admin=False,
                user_grant_level=None,
                public_grant_level=None,
            )
        workspace_id = current_workspace_id()
        cache_enabled = self._resolve_cache_ttl_s > 0
        generation = 0
        if cache_enabled:
            cached = self._resolve_cache_lookup(conversation_id, user_id)
            if cached is not None:
                return cached
            # Sampled before the read: an invalidation landing while the rows
            # below are being fetched makes this result unstorable, so a write
            # committed mid-read can't be undone by a stale positive.
            generation = self._resolve_cache_generation_now()
        # Scalar primary-key probes share one round trip without loading account
        # payloads or comparing database principal ids in Python.
        admin_probe = (
            select(SqlUser.is_admin)
            .where(
                SqlUser.workspace_id == workspace_id,
                SqlUser.id == user_id,
                SqlUser.deleted_at.is_(None),
            )
            .scalar_subquery()
        )
        with self._session("resolve_access") as session:
            is_admin, user_level, public_level = session.execute(
                select(
                    admin_probe,
                    _session_grant_level_probe(user_id, conversation_id),
                    _session_grant_level_probe(RESERVED_USER_PUBLIC, conversation_id),
                )
            ).one()
            access = ResolvedAccess(
                is_admin=bool(is_admin),
                user_grant_level=user_level,
                public_grant_level=public_level,
            )
        # Cache only a positive standing: a no-access result is left uncached so
        # a freshly granted user is authorized on their next request, not after
        # the TTL elapses.
        if cache_enabled and (
            access.is_admin
            or access.user_grant_level is not None
            or access.public_grant_level is not None
        ):
            self._resolve_cache_store(conversation_id, user_id, access, generation)
        return access

    def has_any_grants(self, conversation_id: str) -> bool:
        """Check for any permission rows. See base class for contract."""
        with self._session("select_user_grant_presence") as session:
            return session.execute(
                select(
                    exists().where(
                        SqlSessionPermission.workspace_id == current_workspace_id(),
                        SqlSessionPermission.conversation_id == conversation_id,
                    )
                )
            ).scalar_one()

    # ── Scheduled task grants ─────────────────────────────────────────────

    @property
    def supports_scheduled_task_grants(self) -> bool:
        """Grants persist in ``scheduled_task_shares``. See base class."""
        return True

    def grant_for_scheduled_task(
        self,
        user_id: str,
        scheduled_task_id: str,
        level: int,
    ) -> ScheduledTaskPermission:
        """Upsert a scheduled task grant. See base class for contract.

        Locks the accounts, then the task, then the grant row.

        :raises OmnigentError: ``INVALID_INPUT`` for an over-wide ID, a reserved
            grantee, the task's owner, or a level outside
            :data:`~omnigent.server.session_sharing.SCHEDULED_TASK_GRANT_LEVELS`;
            ``NOT_FOUND`` when the task is missing or deleted; the account errors
            of :meth:`grant`.
        """
        _require_storable_scheduled_task_grant(user_id, level)

        def write(session: Session) -> None:
            require_active_account(session, user_id)
            _lock_live_scheduled_task(session, scheduled_task_id, user_id)
            session.execute(
                _upsert_grant(
                    self._engine.dialect.name,
                    SqlScheduledTaskShare,
                    {"scheduled_task_id": scheduled_task_id, "user_id": user_id},
                    level,
                )
            )
            # The stored key's collation may match a reserved ID the fast path let through.
            reserved = session.execute(
                select(SqlScheduledTaskShare.user_id).where(
                    SqlScheduledTaskShare.workspace_id == current_workspace_id(),
                    SqlScheduledTaskShare.scheduled_task_id == scheduled_task_id,
                    SqlScheduledTaskShare.user_id == user_id,
                    SqlScheduledTaskShare.user_id.in_(sorted(_RESERVED_GRANTEES)),
                )
            ).first()
            if reserved is not None:
                raise _reserved_grantee_error(user_id)

        run_write_transaction(self._session_immediate, "grant_scheduled_task_permission", write)
        return ScheduledTaskPermission(
            user_id=user_id,
            scheduled_task_id=scheduled_task_id,
            level=level,
        )

    def revoke_for_scheduled_task(self, user_id: str, scheduled_task_id: str) -> bool:
        """Remove a scheduled task grant. See base class for contract."""

        def write(session: Session) -> bool:
            result = cast(
                CursorResult[tuple[object]],
                session.execute(
                    delete(SqlScheduledTaskShare).where(
                        SqlScheduledTaskShare.workspace_id == current_workspace_id(),
                        SqlScheduledTaskShare.scheduled_task_id == scheduled_task_id,
                        SqlScheduledTaskShare.user_id == user_id,
                    )
                ),
            )
            return result.rowcount > 0

        return run_write_transaction(
            self._session_immediate, "revoke_scheduled_task_permission", write
        )

    def list_for_scheduled_task(
        self,
        scheduled_task_id: str,
        *,
        limit: int = 100,
        after_user_id: str | None = None,
    ) -> tuple[list[ScheduledTaskPermission], str | None]:
        """Return a scheduled task's grants with cursor pagination. See base class."""
        with self._session("list_scheduled_task_permissions") as session:
            return _grant_page(
                session,
                SqlScheduledTaskShare,
                SqlScheduledTaskShare.scheduled_task_id == scheduled_task_id,
                _to_scheduled_task_permission,
                limit=limit,
                after_user_id=after_user_id,
            )

    def scheduled_task_ids_with_grants(
        self, scheduled_task_ids: Collection[str]
    ) -> frozenset[str]:
        """Return the requested task ids with grants, probing one share row per task."""
        ids = list(dict.fromkeys(scheduled_task_ids))
        if not ids:
            return frozenset()
        workspace = current_workspace_id()
        probes = [
            select(
                select(SqlScheduledTaskShare.scheduled_task_id)
                .where(
                    SqlScheduledTaskShare.workspace_id == workspace,
                    SqlScheduledTaskShare.scheduled_task_id == task_id,
                )
                .limit(1)
                .subquery()
                .c.scheduled_task_id
            )
            for task_id in ids
        ]
        with self._session("find_shared_scheduled_tasks") as session:
            return frozenset(session.scalars(union_all(*probes)))

    def resolve_scheduled_task_access(
        self,
        principals: Sequence[str],
        scheduled_task_id: str,
    ) -> int | None:
        """Return the highest level any principal holds. See base class for contract."""
        if not principals:
            return None
        with self._session("resolve_scheduled_task_access") as session:
            return session.execute(
                select(func.max(SqlScheduledTaskShare.level)).where(
                    SqlScheduledTaskShare.workspace_id == current_workspace_id(),
                    SqlScheduledTaskShare.scheduled_task_id == scheduled_task_id,
                    SqlScheduledTaskShare.user_id.in_(list(principals)),
                )
            ).scalar_one()

    def list_scheduled_tasks_shared_with(
        self,
        principals: Sequence[str],
        *,
        limit: int = 50,
        after_scheduled_task_id: str | None = None,
    ) -> tuple[list[str], str | None]:
        """Page the live tasks shared with any principal. See base class for contract.

        Each principal walks ``ix_scheduled_task_shares_user_id`` past the cursor for at
        most ``limit + 1`` rows, so a page reads ``O(len(principals) * limit)`` grants,
        then that page's tasks by primary key.
        """
        if not 1 <= limit <= MAX_SHARED_SCHEDULED_TASKS_PAGE_SIZE:
            raise OmnigentError(
                f"limit must be between 1 and {MAX_SHARED_SCHEDULED_TASKS_PAGE_SIZE}.",
                code=ErrorCode.INVALID_INPUT,
            )
        if not principals:
            return [], None
        with self._session("list_scheduled_tasks_shared_with_caller") as session:
            scanned, has_more = _shared_resource_ids(
                session,
                SqlScheduledTaskShare.user_id,
                SqlScheduledTaskShare.scheduled_task_id,
                principals,
                after=after_scheduled_task_id,
                limit=limit,
            )
            if not scanned:
                return [], None
            live = set(
                session.execute(
                    select(SqlScheduledTask.id).where(
                        SqlScheduledTask.workspace_id == current_workspace_id(),
                        SqlScheduledTask.id.in_(scanned),
                        SqlScheduledTask.state != encode_scheduled_task_state("deleted"),
                    )
                ).scalars()
            )
        next_cursor = scanned[-1] if has_more else None
        return [task_id for task_id in scanned if task_id in live], next_cursor

    def delete_for_scheduled_task(self, scheduled_task_id: str) -> int:
        """Delete every grant on a scheduled task, one batch per transaction. See base class."""
        return delete_scheduled_task_grants(
            self._session_immediate, scheduled_task_id, batch_size=self._cleanup_batch_size
        )

    # ── Workflow grants ───────────────────────────────────────────────────

    @property
    def supports_workflow_grants(self) -> bool:
        """Grants persist in ``workflow_shares``. See base class."""
        return True

    def grant_for_workflow(self, user_id: str, workflow_id: str, level: int) -> WorkflowPermission:
        """Upsert a workflow grant. See base class for contract.

        Locks the accounts, then the workflow, then the grant row.

        :raises OmnigentError: ``INVALID_INPUT`` for an over-wide ID, a reserved
            grantee, the workflow's owner, or a level outside
            :data:`~omnigent.server.session_sharing.WORKFLOW_GRANT_LEVELS`;
            ``NOT_FOUND`` when the workflow is missing; the account errors of
            :meth:`grant`.
        """
        _require_storable_workflow_grant(user_id, level)

        def write(session: Session) -> None:
            require_active_account(session, user_id)
            _lock_workflow(session, workflow_id, user_id)
            session.execute(
                _upsert_grant(
                    self._engine.dialect.name,
                    SqlWorkflowShare,
                    {"workflow_id": workflow_id, "user_id": user_id},
                    level,
                )
            )
            # The stored key's collation may match a reserved ID the fast path let through.
            reserved = session.execute(
                select(SqlWorkflowShare.user_id).where(
                    SqlWorkflowShare.workspace_id == current_workspace_id(),
                    SqlWorkflowShare.workflow_id == workflow_id,
                    SqlWorkflowShare.user_id == user_id,
                    SqlWorkflowShare.user_id.in_(sorted(_RESERVED_GRANTEES)),
                )
            ).first()
            if reserved is not None:
                raise _reserved_grantee_error(user_id, "A workflow")

        run_write_transaction(self._session_immediate, "grant_workflow_permission", write)
        return WorkflowPermission(user_id=user_id, workflow_id=workflow_id, level=level)

    def revoke_for_workflow(self, user_id: str, workflow_id: str) -> bool:
        """Remove a workflow grant. See base class for contract."""

        def write(session: Session) -> bool:
            result = cast(
                CursorResult[tuple[object]],
                session.execute(
                    delete(SqlWorkflowShare).where(
                        SqlWorkflowShare.workspace_id == current_workspace_id(),
                        SqlWorkflowShare.workflow_id == workflow_id,
                        SqlWorkflowShare.user_id == user_id,
                    )
                ),
            )
            return result.rowcount > 0

        return run_write_transaction(self._session_immediate, "revoke_workflow_permission", write)

    def list_for_workflow(
        self,
        workflow_id: str,
        *,
        limit: int = 100,
        after_user_id: str | None = None,
    ) -> tuple[list[WorkflowPermission], str | None]:
        """Return a workflow's grants with cursor pagination. See base class."""
        with self._session("list_workflow_permissions") as session:
            return _grant_page(
                session,
                SqlWorkflowShare,
                SqlWorkflowShare.workflow_id == workflow_id,
                _to_workflow_permission,
                limit=limit,
                after_user_id=after_user_id,
            )

    def resolve_workflow_access(self, principals: Sequence[str], workflow_id: str) -> int | None:
        """Return the highest level any principal holds. See base class for contract."""
        if not principals:
            return None
        with self._session("resolve_workflow_access") as session:
            return session.execute(
                select(func.max(SqlWorkflowShare.level)).where(
                    SqlWorkflowShare.workspace_id == current_workspace_id(),
                    SqlWorkflowShare.workflow_id == workflow_id,
                    SqlWorkflowShare.user_id.in_(list(principals)),
                )
            ).scalar_one()

    def list_workflows_shared_with(
        self,
        principals: Sequence[str],
        *,
        limit: int = 50,
        after_workflow_id: str | None = None,
    ) -> tuple[list[str], str | None]:
        """Page the workflows shared with any principal. See base class for contract.

        Each principal walks ``ix_workflow_shares_user_id`` past the cursor for at most
        ``limit + 1`` rows, so a page reads ``O(len(principals) * limit)`` grants, then
        that page's workflows by primary key.
        """
        if not 1 <= limit <= MAX_SHARED_WORKFLOWS_PAGE_SIZE:
            raise OmnigentError(
                f"limit must be between 1 and {MAX_SHARED_WORKFLOWS_PAGE_SIZE}.",
                code=ErrorCode.INVALID_INPUT,
            )
        if not principals:
            return [], None
        with self._session("list_workflows_shared_with_caller") as session:
            scanned, has_more = _shared_resource_ids(
                session,
                SqlWorkflowShare.user_id,
                SqlWorkflowShare.workflow_id,
                principals,
                after=after_workflow_id,
                limit=limit,
            )
            if not scanned:
                return [], None
            live = set(
                session.execute(
                    select(SqlWorkflow.id)
                    .where(
                        SqlWorkflow.workspace_id == current_workspace_id(),
                        SqlWorkflow.id.in_(scanned),
                    )
                    .with_hint(SqlWorkflow, "FORCE INDEX (PRIMARY)", "mysql")
                ).scalars()
            )
        next_cursor = scanned[-1] if has_more else None
        return [workflow_id for workflow_id in scanned if workflow_id in live], next_cursor

    def delete_for_workflow(self, workflow_id: str) -> int:
        """Delete every grant on a workflow, one batch per transaction. See base class."""
        return delete_workflow_grants(
            self._session_immediate, workflow_id, batch_size=self._cleanup_batch_size
        )
