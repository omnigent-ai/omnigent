"""SQLAlchemy-backed policy store."""

from __future__ import annotations

import base64
import json
from collections.abc import Callable, Sequence
from typing import Any

from sqlalchemy import Select, asc, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from omnigent.db.db_models import (
    SqlPolicy,
    current_workspace_id,
    normalize_uuid,
    policy_name_cksum,
)
from omnigent.db.enum_codecs import (
    decode_policy_scope,
    decode_policy_type,
    encode_policy_scope,
    encode_policy_type,
)
from omnigent.db.keyset import keyset_after
from omnigent.db.utils import (
    SchemaPolicy,
    get_or_create_engine,
    make_named_managed_session_maker,
    now_epoch,
    release_shared_read_session,
    run_write_transaction,
    schema_options,
)
from omnigent.entities import Policy
from omnigent.server.feature_flags import bounded_store_reads_p1_enabled
from omnigent.stores import policy_store as policy_store_module
from omnigent.stores.policy_store import (
    ManagedSessionPolicy,
    PolicyStore,
    SessionPolicyLimitExceeded,
    SessionPolicyNameConflict,
)

# Keyset page size for bounded ``list_defaults`` reads over ``ix_policies_scope_session``.
_LIST_DEFAULT_POLICIES_PAGE_SIZE = 500


def _to_entity(row: SqlPolicy) -> Policy:
    """
    Convert a :class:`SqlPolicy` ORM row to a :class:`Policy` entity.

    :param row: The SQLAlchemy ORM row to convert.
    :returns: A :class:`Policy` dataclass instance.
    """
    return Policy(
        id=row.id,
        name=row.name,
        session_id=row.session_id,
        scope=decode_policy_scope(row.scope),
        created_at=row.created_at,
        type=decode_policy_type(row.type),
        handler=row.handler,
        factory_params=json.loads(row.factory_params) if row.factory_params else None,
        enabled=bool(row.enabled),
        updated_at=row.updated_at,
        created_by=row.created_by,
        workspace_id=row.workspace_id,
    )


# How often a managed sync runs before a lost insert race is reported.
_SYNC_MANAGED_ATTEMPTS = 3


def _bounded_session_rows(session: Session, session_id: str) -> list[SqlPolicy]:
    """The session's policies, refusing a session that holds more than the read limit.

    Seeks ``ix_policies_scope_session`` and reads in its ``id`` order, so the
    limit bounds the rows examined as well as the rows returned.
    """
    limit = policy_store_module.MANAGED_SESSION_POLICY_READ_LIMIT
    rows = list(
        session.execute(
            select(SqlPolicy)
            .where(SqlPolicy.workspace_id == current_workspace_id())
            .where(SqlPolicy.scope == encode_policy_scope("session"))
            .where(SqlPolicy.session_id == session_id)
            .order_by(asc(SqlPolicy.id))
            .limit(limit + 1)
        )
        .scalars()
        .all()
    )
    if len(rows) > limit:
        raise SessionPolicyLimitExceeded(f"session {session_id} holds more than {limit} policies")
    return rows


def _name_taken_query(
    name: str,
    *,
    session_id: str | None = None,
    exclude_policy_id: str | None = None,
) -> Select[tuple[str]]:
    """Select one policy id holding ``name`` in a session, or among defaults when no session.

    Naming the scope lets the planner seek ix_policies_scope_session as well as
    ix_policies_name_cksum and take whichever range is smaller.
    """
    query = (
        select(SqlPolicy.id)
        .where(SqlPolicy.workspace_id == current_workspace_id())
        .where(SqlPolicy.name_cksum == policy_name_cksum(name))
    )
    if session_id is None:
        query = query.where(SqlPolicy.scope == encode_policy_scope("default"))
    else:
        query = query.where(SqlPolicy.scope == encode_policy_scope("session")).where(
            SqlPolicy.session_id == session_id
        )
    if exclude_policy_id is not None:
        query = query.where(SqlPolicy.id != exclude_policy_id)
    return query.limit(1)


class SqlAlchemyPolicyStore(PolicyStore):
    """
    SQLAlchemy-backed implementation of :class:`PolicyStore`.

    Persists policies in a relational database via SQLAlchemy ORM.
    Supports both session-scoped (``session_id`` set) and
    server-wide default (``session_id IS NULL``) policies.
    """

    def __init__(self, storage_location: str, *, schema_policy: SchemaPolicy = "create") -> None:
        """
        Initialize the SQLAlchemy policy store.

        Creates or reuses a SQLAlchemy engine and session
        factory for the given database URI.

        :param storage_location: SQLAlchemy database URI,
            e.g. ``"sqlite:///chat.db"``.
        """
        super().__init__(storage_location)
        self._engine = get_or_create_engine(storage_location, **schema_options(schema_policy))
        self._session = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.policy_store",
        )
        self._unshared_session = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.policy_store",
            reuse_shared_reads=False,
        )
        self._session_immediate = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.policy_store",
            immediate=True,
        )

    # ── Session-scoped policy methods ────────────────────────────

    def create(
        self,
        policy_id: str,
        session_id: str,
        name: str,
        type: str,
        handler: str,
        factory_params: dict[str, Any] | None = None,
        enabled: bool = True,
    ) -> Policy:
        """Insert a new session-scoped policy.

        Raises ``IntegrityError`` on ``(session_id, name)`` collision.
        Session-name uniqueness is enforced here in the application
        layer (the table carries no unique constraint) so names are
        unique within a session while different sessions may reuse a
        name.
        """
        created_at = now_epoch()
        encoded_params = json.dumps(factory_params) if factory_params else None

        def write(session: Session) -> Policy:
            existing = session.scalar(_name_taken_query(name, session_id=session_id))
            if existing is not None:
                raise IntegrityError(
                    "Duplicate session policy name",
                    params={"name": name},
                    orig=Exception(f"UNIQUE constraint: name={name!r}"),
                )
            row = SqlPolicy(
                id=policy_id,
                name=name,
                session_id=session_id,
                scope=encode_policy_scope("session"),
                created_at=created_at,
                updated_at=None,
                type=encode_policy_type(type),
                handler=handler,
                factory_params=encoded_params,
                enabled=enabled,
            )
            session.add(row)
            session.flush()
            return _to_entity(row)

        return run_write_transaction(self._session_immediate, "insert_policy", write)

    def get(self, policy_id: str, session_id: str) -> Policy | None:
        """Return the policy if it belongs to the given session."""
        with self._session("select_policy_by_id") as session:
            row = session.get(SqlPolicy, (current_workspace_id(), policy_id))
            if row is None or row.session_id != normalize_uuid(session_id):
                return None
            return _to_entity(row)

    def list_for_session(self, session_id: str) -> list[Policy]:
        """List policies for a session ordered by ``created_at ASC``.

        Filters on ``scope='session'`` in addition to ``session_id`` —
        redundant for correctness (a real ``session_id`` never matches a
        default, which has ``session_id IS NULL``) but required so the
        query can seek ``ix_policies_scope_session`` (scope leads
        session_id in that key). Without it the planner falls back to a
        full workspace scan.
        """
        with self._session("list_session_policies") as session:
            stmt = (
                select(SqlPolicy)
                .where(SqlPolicy.workspace_id == current_workspace_id())
                .where(SqlPolicy.scope == encode_policy_scope("session"))
                .where(SqlPolicy.session_id == session_id)
                .order_by(asc(SqlPolicy.created_at), asc(SqlPolicy.id))
            )
            rows = session.execute(stmt).scalars().all()
            return [_to_entity(r) for r in rows]

    def update(
        self,
        policy_id: str,
        session_id: str,
        *,
        name: str | None = None,
        handler: str | None = None,
        enabled: bool | None = None,
        factory_params: dict[str, Any] | None = None,
    ) -> Policy | None:
        """
        Update mutable fields. Returns ``None`` if not found or
        wrong session.
        """
        updated_at = now_epoch()

        def write(session: Session) -> Policy | None:
            row = session.get(SqlPolicy, (current_workspace_id(), policy_id))
            if row is None or row.session_id != normalize_uuid(session_id):
                return None
            changed = False
            if name is not None and row.name != name:
                # Session-name uniqueness is enforced here in the application
                # layer (no unique constraint on the table), so this check is
                # the guard, not just a nicer error.
                conflict = session.scalar(
                    _name_taken_query(name, session_id=session_id, exclude_policy_id=policy_id)
                )
                if conflict is not None:
                    raise IntegrityError(
                        "Duplicate session policy name",
                        params={"name": name},
                        orig=Exception(f"UNIQUE constraint: name={name!r}"),
                    )
                row.name = name
                # Column defaults don't fire on UPDATE — recompute the digest.
                row.name_cksum = policy_name_cksum(name)
                changed = True
            if handler is not None and row.handler != handler:
                row.handler = handler
                changed = True
            if enabled is not None and bool(row.enabled) != enabled:
                row.enabled = enabled
                changed = True
            if factory_params is not None:
                encoded = json.dumps(factory_params)
                if row.factory_params != encoded:
                    row.factory_params = encoded
                    changed = True
            if changed:
                row.updated_at = updated_at
            session.flush()
            return _to_entity(row)

        return run_write_transaction(self._session_immediate, "update_policy", write)

    def sync_managed(
        self,
        session_id: str,
        policies: Sequence[ManagedSessionPolicy],
        *,
        manages: Callable[[str, str], bool],
    ) -> int:
        """Bring the session's managed policies to *policies* in one transaction."""
        now = now_epoch()
        wanted: dict[str, ManagedSessionPolicy] = {}
        for policy in policies:
            policy_id = normalize_uuid(policy.policy_id)
            if policy_id is None:
                raise ValueError("A managed policy needs an ID")
            wanted[policy_id] = policy

        def write(session: Session) -> int:
            rows = _bounded_session_rows(session, session_id)
            by_id = {row.id: row for row in rows}
            holders = {row.name: row.id for row in rows}
            for policy_id, policy in wanted.items():
                if holders.get(policy.name, policy_id) != policy_id:
                    raise SessionPolicyNameConflict(policy.name)
            changed = 0
            for row in rows:
                if row.id not in wanted and manages(row.id, row.name):
                    session.delete(row)
                    changed += 1
            for policy_id, policy in wanted.items():
                encoded = json.dumps(policy.factory_params) if policy.factory_params else None
                row = by_id.get(policy_id)
                if row is None:
                    session.add(
                        SqlPolicy(
                            id=policy_id,
                            name=policy.name,
                            session_id=session_id,
                            scope=encode_policy_scope("session"),
                            created_at=now,
                            updated_at=None,
                            type=encode_policy_type("python"),
                            handler=policy.handler,
                            factory_params=encoded,
                            enabled=True,
                        )
                    )
                    changed += 1
                    continue
                current = (row.name, row.handler, row.factory_params, bool(row.enabled))
                if current == (policy.name, policy.handler, encoded, True) and (
                    row.type == encode_policy_type("python")
                ):
                    continue
                if row.name != policy.name:
                    row.name = policy.name
                    row.name_cksum = policy_name_cksum(policy.name)
                row.type = encode_policy_type("python")
                row.handler = policy.handler
                row.factory_params = encoded
                row.enabled = True
                row.updated_at = now
                changed += 1
            return changed

        # A sync racing this one for the same session can insert the same rows first.
        # That insert fails here on the primary key; the next attempt reads its rows.
        for attempt in range(_SYNC_MANAGED_ATTEMPTS):
            try:
                return run_write_transaction(
                    self._session_immediate, "sync_managed_policies", write
                )
            except IntegrityError:
                if attempt == _SYNC_MANAGED_ATTEMPTS - 1:
                    raise
        raise AssertionError("unreachable")

    def list_managed(
        self, session_id: str, *, manages: Callable[[str, str], bool]
    ) -> list[Policy]:
        """The session's policies that *manages* accepts, from a bounded read."""
        with self._session("list_managed_session_policies") as session:
            return [
                _to_entity(row)
                for row in _bounded_session_rows(session, session_id)
                if manages(row.id, row.name)
            ]

    def delete(self, policy_id: str, session_id: str) -> bool:
        """Delete a policy. Idempotent: returns ``False`` if not found."""

        def write(session: Session) -> bool:
            row = session.get(SqlPolicy, (current_workspace_id(), policy_id))
            if row is None or row.session_id != normalize_uuid(session_id):
                return False
            session.delete(row)
            return True

        return run_write_transaction(self._session_immediate, "delete_policy", write)

    # ── Default (server-wide) policy methods ─────────────────────

    def create_default(
        self,
        policy_id: str,
        name: str,
        type: str,
        handler: str,
        factory_params: dict[str, Any] | None = None,
        enabled: bool = True,
        created_by: str | None = None,
    ) -> Policy:
        """Insert a new default policy (``session_id=NULL``).

        Raises ``IntegrityError`` on name collision among defaults.

        The table carries no unique constraint, so default-name
        uniqueness is enforced here explicitly (by name digest).
        """

        created_at = now_epoch()
        encoded_params = json.dumps(factory_params) if factory_params else None

        def write(session: Session) -> Policy:
            # Default-name uniqueness is enforced here (no DB constraint):
            # scan for an existing default with the same name digest.
            existing = session.scalar(_name_taken_query(name))
            if existing is not None:
                raise IntegrityError(
                    "Duplicate default policy name",
                    params={"name": name},
                    orig=Exception(f"UNIQUE constraint: name={name!r}"),
                )
            row = SqlPolicy(
                id=policy_id,
                name=name,
                session_id=None,
                scope=encode_policy_scope("default"),
                created_at=created_at,
                updated_at=None,
                type=encode_policy_type(type),
                handler=handler,
                factory_params=encoded_params,
                enabled=enabled,
                created_by=created_by,
            )
            session.add(row)
            session.flush()
            return _to_entity(row)

        return run_write_transaction(self._session_immediate, "insert_default_policy", write)

    def get_default(self, policy_id: str) -> Policy | None:
        """Return a default policy by ID (``scope = 'default'``)."""
        with self._session("select_default_policy_by_id") as session:
            row = session.get(SqlPolicy, (current_workspace_id(), policy_id))
            if row is None or row.scope != encode_policy_scope("default"):
                return None
            return _to_entity(row)

    def list_defaults(self) -> list[Policy]:
        """List all default policies ordered by ``created_at ASC``."""
        if bounded_store_reads_p1_enabled():
            workspace_id = current_workspace_id()
            default_scope = encode_policy_scope("default")
            dialect_name = self._engine.dialect.name
            release_shared_read_session(self._engine)
            policies: list[Policy] = []
            # Walk the NULL session_id slice first, then any legacy non-NULL session_id
            # rows under default scope, preserving full parity over ix_policies_scope_session.
            after_id: str | None = None
            while True:
                null_stmt = (
                    select(SqlPolicy)
                    .with_hint(SqlPolicy, "FORCE INDEX (ix_policies_scope_session)", "mysql")
                    .where(
                        SqlPolicy.workspace_id == workspace_id,
                        SqlPolicy.scope == default_scope,
                        SqlPolicy.session_id.is_(None),
                    )
                )
                if after_id is not None:
                    null_stmt = null_stmt.where(
                        keyset_after(dialect_name, (SqlPolicy.id,), (after_id,))
                    )
                # Ordering by (session_id, id) lets PostgreSQL satisfy the NULL slice
                # directly from ix_policies_scope_session without residual filtering.
                null_stmt = null_stmt.order_by(asc(SqlPolicy.session_id), asc(SqlPolicy.id)).limit(
                    _LIST_DEFAULT_POLICIES_PAGE_SIZE
                )
                with self._unshared_session("list_default_policies") as session:
                    page = list(session.execute(null_stmt).scalars().all())
                policies.extend(_to_entity(row) for row in page)
                if len(page) < _LIST_DEFAULT_POLICIES_PAGE_SIZE:
                    break
                after_id = page[-1].id

            after_non_null: tuple[str, str] | None = None
            while True:
                non_null_stmt = (
                    select(SqlPolicy)
                    .with_hint(SqlPolicy, "FORCE INDEX (ix_policies_scope_session)", "mysql")
                    .where(
                        SqlPolicy.workspace_id == workspace_id,
                        SqlPolicy.scope == default_scope,
                        SqlPolicy.session_id.is_not(None),
                    )
                )
                if after_non_null is not None:
                    non_null_stmt = non_null_stmt.where(
                        keyset_after(
                            dialect_name,
                            (SqlPolicy.session_id, SqlPolicy.id),
                            after_non_null,
                        )
                    )
                non_null_stmt = non_null_stmt.order_by(
                    asc(SqlPolicy.session_id), asc(SqlPolicy.id)
                ).limit(_LIST_DEFAULT_POLICIES_PAGE_SIZE)
                with self._unshared_session("list_default_policies") as session:
                    page = list(session.execute(non_null_stmt).scalars().all())
                policies.extend(_to_entity(row) for row in page)
                if len(page) < _LIST_DEFAULT_POLICIES_PAGE_SIZE:
                    break
                last = page[-1]
                assert last.session_id is not None
                after_non_null = (last.session_id, last.id)

            # Preserve each dialect's exact SQL ``ORDER BY created_at, id`` tie-break order:
            # Cloudflare D1 stores Uuid16 as standard base64 text, whereas binary dialects
            # order raw 16-byte UUIDs identically to lowercase hex.
            if dialect_name == "cloudflare_d1":
                policies.sort(
                    key=lambda policy: (
                        policy.created_at,
                        base64.b64encode(bytes.fromhex(policy.id)).decode("ascii"),
                    )
                )
            elif after_non_null is None and all(p.session_id is None for p in policies):
                policies.sort(key=lambda policy: policy.created_at)
            else:
                policies.sort(key=lambda policy: (policy.created_at, policy.id))
            return policies

        with self._session("list_default_policies") as session:
            stmt = (
                select(SqlPolicy)
                .where(SqlPolicy.workspace_id == current_workspace_id())
                .where(SqlPolicy.scope == encode_policy_scope("default"))
                .order_by(asc(SqlPolicy.created_at), asc(SqlPolicy.id))
            )
            rows = session.execute(stmt).scalars().all()
            return [_to_entity(r) for r in rows]

    def update_default(
        self,
        policy_id: str,
        *,
        name: str | None = None,
        handler: str | None = None,
        enabled: bool | None = None,
    ) -> Policy | None:
        """
        Update mutable fields of a default policy. Returns ``None``
        if not found or not a default policy.
        """
        updated_at = now_epoch()

        def write(session: Session) -> Policy | None:
            row = session.get(SqlPolicy, (current_workspace_id(), policy_id))
            if row is None or row.scope != encode_policy_scope("default"):
                return None
            changed = False
            if name is not None and row.name != name:
                # Default-policy name uniqueness is enforced here in the
                # application layer (no partial unique index — MySQL has
                # none), so this check is the guard, not just a nicer error.
                conflict = session.scalar(_name_taken_query(name, exclude_policy_id=policy_id))
                if conflict is not None:
                    raise IntegrityError(
                        "Duplicate default policy name",
                        params={"name": name},
                        orig=Exception(f"UNIQUE constraint: name={name!r}"),
                    )
                row.name = name
                # Column defaults don't fire on UPDATE — recompute the digest.
                row.name_cksum = policy_name_cksum(name)
                changed = True
            if handler is not None and row.handler != handler:
                row.handler = handler
                changed = True
            if enabled is not None and bool(row.enabled) != enabled:
                row.enabled = enabled
                changed = True
            if changed:
                row.updated_at = updated_at
            session.flush()
            return _to_entity(row)

        return run_write_transaction(self._session_immediate, "update_default_policy", write)

    def delete_default(self, policy_id: str) -> bool:
        """Delete a default policy. Idempotent."""

        def write(session: Session) -> bool:
            row = session.get(SqlPolicy, (current_workspace_id(), policy_id))
            if row is None or row.scope != encode_policy_scope("default"):
                return False
            session.delete(row)
            return True

        return run_write_transaction(self._session_immediate, "delete_default_policy", write)
