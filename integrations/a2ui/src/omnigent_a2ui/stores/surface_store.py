"""Persistent registry of the A2UI surface instances each session renders.

Rows of ``a2ui_surfaces`` live in the database that holds the session's
metadata. Accepting a batch writes in two steps, because conversation items may
live in another database: :meth:`A2uiSurfaceStore.stage` commits the new
revision as pending (with any waiter, via its ``in_transaction`` hook), the
caller appends the transcript item, then :meth:`A2uiSurfaceStore.commit_revision`
marks the revision committed. A revision left pending is rolled back by
:meth:`A2uiSurfaceStore.rollback_stale_pending` once it is older than five
minutes.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import and_, delete, func, select
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from omnigent.db.db_models import (
    A2UI_SESSION_MUTATION_TIMES_MAX_STORED_BYTES,
    A2UI_SURFACE_OPS_MAX_STORED_BYTES,
    A2UI_SURFACE_STATE_MAX_STORED_BYTES,
    SqlA2uiSessionHead,
    SqlA2uiSurface,
    current_workspace_id,
)
from omnigent.db.envelope import seal
from omnigent.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    now_epoch,
    run_write_transaction,
)

SurfaceStatus = Literal["live", "closed"]

_STATUS_CODES: dict[str, int] = {"live": 1, "closed": 2}
_STATUS_NAMES = {code: name for name, code in _STATUS_CODES.items()}
_PRODUCER_CODES: dict[str, int] = {"tool": 1, "mcp": 2}
_PRODUCER_NAMES = {code: name for name, code in _PRODUCER_CODES.items()}

# Operation ids kept per instance for retry detection.
MAX_SURFACE_OPS = 50
# Window of the per-session mutation rate cap, and of retry lookups on closed rows.
MUTATION_WINDOW_S = 60
# A pending revision older than this is rolled back by the next write.
PENDING_TIMEOUT_S = 300
# Reads are bounded: live rows are capped per session, closed ones by the rate cap.
_MAX_ROWS_PER_READ = 200
_SQLITE_FAMILY = frozenset({"sqlite", "cloudflare_d1"})


class SurfaceConflictError(Exception):
    """Another write changed the instance first, or its ``surface_id`` is already live."""


class SurfaceQuotaError(Exception):
    """Staging would leave the session with more live instances than allowed."""


class SurfaceRateError(Exception):
    """Staging would pass the session's per-minute change cap."""


class SurfaceTooLargeError(Exception):
    """A value staging would store doesn't fit its column."""

    def __init__(self, instance_id: str, stored: int, limit: int) -> None:
        super().__init__(f"{instance_id} would store {stored} bytes; the limit is {limit}")
        self.instance_id = instance_id
        self.stored = stored
        self.limit = limit


@dataclass(frozen=True)
class SurfaceOp:
    """One accepted operation on an instance.

    ``fingerprint`` digests what the operation asked for, so a retry that
    reuses ``op_id`` for something else can be told apart.
    """

    op_id: str
    revision: int
    waiter_id: str | None = None
    fingerprint: str | None = None


@dataclass(frozen=True)
class SurfaceRow:
    """One surface instance as the registry holds it.

    ``state_json`` is the :class:`~omnigent_a2ui.protocol.SurfaceState` at
    ``revision``; ``committed_state_json`` is the one at ``committed_revision``
    (``None`` before the first commit).
    """

    session_id: str
    instance_id: str
    surface_id: str
    status: SurfaceStatus
    revision: int
    committed_revision: int
    producer_kind: str
    producer_name: str
    title: str
    anchor_item_id: str | None
    state_json: str
    committed_state_json: str | None
    ops: tuple[SurfaceOp, ...]
    pending_since: int | None
    created_at: int
    closed_at: int | None

    @property
    def interactive(self) -> bool:
        """Whether users can act on it: tool surfaces are, MCP surfaces display only."""
        return self.producer_kind == "tool"

    @property
    def pending(self) -> bool:
        return self.revision > self.committed_revision

    def op(self, op_id: str) -> SurfaceOp | None:
        return next((op for op in self.ops if op.op_id == op_id), None)


def _dumps(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def stored_size(value: Any) -> int:
    """Bytes ``value`` takes in its column: its compressed JSON envelope."""
    return len(seal(value))


def _check_size(instance_id: str, value: Any, max_bytes: int) -> None:
    stored = 0 if value is None else stored_size(value)
    if stored > max_bytes:
        raise SurfaceTooLargeError(instance_id, stored, max_bytes)


def check_row_sizes(rows: Sequence[SurfaceRow]) -> None:
    """Raise :class:`SurfaceTooLargeError` for a row whose state or ops won't fit their columns."""
    for row in rows:
        _check_size(
            row.instance_id, json.loads(row.state_json), A2UI_SURFACE_STATE_MAX_STORED_BYTES
        )
        _check_size(row.instance_id, _encode_ops(row.ops), A2UI_SURFACE_OPS_MAX_STORED_BYTES)


def _encode_ops(ops: Sequence[SurfaceOp]) -> list[list[Any]]:
    return [[op.op_id, op.revision, op.waiter_id, op.fingerprint] for op in ops[-MAX_SURFACE_OPS:]]


def _decode_ops(raw: list[list[Any]]) -> tuple[SurfaceOp, ...]:
    return tuple(
        SurfaceOp(
            op_id=entry[0],
            revision=entry[1],
            waiter_id=entry[2],
            fingerprint=entry[3] if len(entry) > 3 else None,
        )
        for entry in raw
    )


def _recent_times(times: list[int], now: int) -> list[int]:
    return [moment for moment in times if moment > now - MUTATION_WINDOW_S]


def _row(sql: SqlA2uiSurface, session_id: str) -> SurfaceRow:
    pending = sql.revision > sql.committed_revision
    if pending:
        committed = None if sql.committed_state is None else _dumps(sql.committed_state)
    else:
        committed = _dumps(sql.state)
    return SurfaceRow(
        session_id=session_id,
        instance_id=sql.instance_id,
        surface_id=sql.surface_id,
        status=_STATUS_NAMES[sql.status],  # type: ignore[arg-type]
        revision=sql.revision,
        committed_revision=sql.committed_revision,
        producer_kind=_PRODUCER_NAMES[sql.producer_kind],
        producer_name=sql.producer_name,
        title=sql.title,
        anchor_item_id=sql.anchor_item_id,
        state_json=_dumps(sql.state),
        committed_state_json=committed,
        ops=_decode_ops(sql.op_ids),
        pending_since=sql.pending_since,
        created_at=sql.created_at,
        closed_at=sql.closed_at,
    )


class A2uiSurfaceStore:
    """SQLAlchemy-backed registry of each session's A2UI surface instances."""

    def __init__(self, db_uri: str) -> None:
        """Open the store.

        :param db_uri: SQLAlchemy URI of the database holding
            ``omnigent_conversation_metadata``, e.g. ``"sqlite:///omnigent.db"``.
        """
        engine = get_or_create_engine(db_uri)
        self._engine = engine
        self._dialect = engine.dialect.name
        self._session = make_named_managed_session_maker(
            engine, query_name_prefix="omnigent.a2ui_surfaces"
        )
        self._session_immediate = make_named_managed_session_maker(
            engine, query_name_prefix="omnigent.a2ui_surfaces", immediate=True
        )

    @staticmethod
    def _key(session_id: str, instance_id: str) -> Any:
        return and_(
            SqlA2uiSurface.workspace_id == current_workspace_id(),
            SqlA2uiSurface.conversation_id == session_id,
            SqlA2uiSurface.instance_id == instance_id,
        )

    def _locked(
        self, session: Session, session_id: str, instance_id: str
    ) -> SqlA2uiSurface | None:
        statement = select(SqlA2uiSurface).where(self._key(session_id, instance_id))
        return session.scalars(statement.with_for_update()).one_or_none()

    def get(self, session_id: str, instance_id: str) -> SurfaceRow | None:
        """The instance, live or closed, or ``None``."""
        with self._session("read_surface") as session:
            sql = session.scalars(
                select(SqlA2uiSurface).where(self._key(session_id, instance_id))
            ).one_or_none()
            return None if sql is None else _row(sql, session_id)

    def list_live(self, session_id: str) -> list[SurfaceRow]:
        """The session's live instances, oldest first."""
        with self._session("list_live_surfaces") as session:
            rows = session.scalars(
                select(SqlA2uiSurface)
                .where(
                    SqlA2uiSurface.workspace_id == current_workspace_id(),
                    SqlA2uiSurface.conversation_id == session_id,
                    SqlA2uiSurface.status == _STATUS_CODES["live"],
                )
                .limit(_MAX_ROWS_PER_READ)
            ).all()
            return sorted(
                (_row(sql, session_id) for sql in rows),
                key=lambda row: (row.created_at, row.instance_id),
            )

    def live_by_surface_id(self, session_id: str) -> dict[str, SurfaceRow]:
        """The session's live instances keyed by ``surface_id``."""
        return {row.surface_id: row for row in self.list_live(session_id)}

    def list_recent(self, session_id: str, window_s: int = MUTATION_WINDOW_S) -> list[SurfaceRow]:
        """Live instances plus those closed within ``window_s`` seconds.

        Two index ranges, live rows and recently closed ones, so the read stays
        bounded however many surfaces the session closed long ago.
        """
        cutoff = now_epoch() - window_s
        with self._session("list_recently_closed_surfaces") as session:
            closed = session.scalars(
                select(SqlA2uiSurface)
                .where(
                    SqlA2uiSurface.workspace_id == current_workspace_id(),
                    SqlA2uiSurface.conversation_id == session_id,
                    SqlA2uiSurface.status == _STATUS_CODES["closed"],
                    SqlA2uiSurface.closed_at >= cutoff,
                )
                .limit(_MAX_ROWS_PER_READ)
            ).all()
            recently_closed = [_row(sql, session_id) for sql in closed]
        return [*self.list_live(session_id), *recently_closed]

    def check_rate(self, session_id: str, changes: int, max_mutations: int) -> None:
        """Raise :class:`SurfaceRateError` if ``changes`` more would pass the cap now.

        Reads without the head lock, to refuse a call before it is validated;
        :meth:`stage` checks again under the lock.
        """
        with self._session("read_session_mutation_times") as session:
            times = session.scalars(
                select(SqlA2uiSessionHead.recent_mutation_times).where(
                    SqlA2uiSessionHead.workspace_id == current_workspace_id(),
                    SqlA2uiSessionHead.conversation_id == session_id,
                )
            ).one_or_none()
        recent = _recent_times(list(times or ()), now_epoch())
        if len(recent) + changes > max_mutations:
            raise SurfaceRateError(f"more than {max_mutations} surface changes a minute")

    def stage(
        self,
        session_id: str,
        rows: list[SurfaceRow],
        *,
        max_live: int | None = None,
        max_mutations: int | None = None,
        in_transaction: Callable[[Session], None] | None = None,
    ) -> None:
        """Upsert rows as pending revisions, then run the hook in the same transaction.

        The session's head row is locked first, so these checks hold across
        replicas. A new instance must be at revision 1 with no other live
        instance of its ``surface_id``; an existing one must be live at
        ``revision - 1``. Otherwise :class:`SurfaceConflictError`, and nothing
        is written. Creating an instance that would leave more than
        ``max_live`` live raises :class:`SurfaceQuotaError`, and passing
        ``max_mutations`` changes in the last minute, one per row,
        :class:`SurfaceRateError`. Only ``revision``, ``title``, ``state_json``
        and ``ops`` change on an update.
        """
        check_row_sizes(rows)

        def write(session: Session) -> None:
            now = now_epoch()
            head = self._lock_head(session, session_id, now)
            times = _recent_times(list(head.recent_mutation_times), now)
            if max_mutations is not None and len(times) + len(rows) > max_mutations:
                raise SurfaceRateError(f"more than {max_mutations} surface changes a minute")
            times += [now] * len(rows)
            _check_size(session_id, times, A2UI_SESSION_MUTATION_TIMES_MAX_STORED_BYTES)
            head.recent_mutation_times = times
            created = [self._stage_one(session, session_id, row, now) for row in rows]
            session.flush()
            if (
                any(created)
                and max_live is not None
                and self._live_count(session, session_id) > (max_live)
            ):
                raise SurfaceQuotaError(f"a session can have at most {max_live} live surfaces")
            if in_transaction is not None:
                in_transaction(session)

        run_write_transaction(self._session_immediate, "stage", write)

    def _lock_head(self, session: Session, session_id: str, now: int) -> SqlA2uiSessionHead:
        """Lock and return the session's head row, creating it on the first render."""
        values = {
            "workspace_id": current_workspace_id(),
            "conversation_id": session_id,
            "created_at": now,
            "recent_mutation_times": [],
        }
        if self._dialect == "mysql":
            statement = (
                mysql_insert(SqlA2uiSessionHead)
                .values(**values)
                .on_duplicate_key_update(created_at=SqlA2uiSessionHead.created_at)
            )
        elif self._dialect in _SQLITE_FAMILY:
            statement = sqlite_insert(SqlA2uiSessionHead).values(**values).on_conflict_do_nothing()
        else:
            statement = pg_insert(SqlA2uiSessionHead).values(**values).on_conflict_do_nothing()
        session.execute(statement)
        # SQLite has no FOR UPDATE; its immediate transaction already holds the write lock.
        return session.scalars(
            select(SqlA2uiSessionHead)
            .where(
                SqlA2uiSessionHead.workspace_id == current_workspace_id(),
                SqlA2uiSessionHead.conversation_id == session_id,
            )
            .with_for_update()
        ).one()

    @staticmethod
    def _live_count(session: Session, session_id: str) -> int:
        return session.execute(
            select(func.count()).where(
                SqlA2uiSurface.workspace_id == current_workspace_id(),
                SqlA2uiSurface.conversation_id == session_id,
                SqlA2uiSurface.status == _STATUS_CODES["live"],
            )
        ).scalar_one()

    def _stage_one(self, session: Session, session_id: str, row: SurfaceRow, now: int) -> bool:
        """Stage one row; returns whether it created the instance."""
        state = json.loads(row.state_json)
        existing = self._locked(session, session_id, row.instance_id)
        if existing is None:
            if row.revision != 1:
                raise SurfaceConflictError(f"instance {row.instance_id} no longer exists")
            duplicate = session.scalars(
                select(SqlA2uiSurface.instance_id)
                .where(
                    SqlA2uiSurface.workspace_id == current_workspace_id(),
                    SqlA2uiSurface.conversation_id == session_id,
                    SqlA2uiSurface.status == _STATUS_CODES["live"],
                    SqlA2uiSurface.surface_id == row.surface_id,
                )
                .limit(1)
            ).first()
            if duplicate is not None:
                raise SurfaceConflictError(f"surface {row.surface_id!r} is already live")
            session.add(
                SqlA2uiSurface(
                    workspace_id=current_workspace_id(),
                    conversation_id=session_id,
                    instance_id=row.instance_id,
                    surface_id=row.surface_id,
                    status=_STATUS_CODES["live"],
                    revision=1,
                    committed_revision=0,
                    producer_kind=_PRODUCER_CODES[row.producer_kind],
                    producer_name=row.producer_name,
                    title=row.title,
                    anchor_item_id=None,
                    state=state,
                    committed_state=None,
                    op_ids=_encode_ops(row.ops),
                    pending_since=now,
                    created_at=now,
                    closed_at=None,
                )
            )
            return True
        if existing.status != _STATUS_CODES["live"] or existing.revision != row.revision - 1:
            raise SurfaceConflictError(f"instance {row.instance_id} changed since it was read")
        if existing.revision == existing.committed_revision:
            # The committed state is the rollback target while this revision is pending.
            existing.committed_state = existing.state
        existing.revision = row.revision
        existing.title = row.title
        existing.state = state
        existing.op_ids = _encode_ops(row.ops)
        existing.pending_since = now
        return False

    def attach_waiter(
        self,
        session: Session,
        session_id: str,
        instance_ids: Sequence[str],
        op_id: str,
        waiter_id: str,
    ) -> None:
        """Record ``waiter_id`` on ``op_id`` of each instance, from a :meth:`stage` hook."""
        for instance_id in instance_ids:
            sql = session.scalars(
                select(SqlA2uiSurface).where(self._key(session_id, instance_id))
            ).one()
            sql.op_ids = [
                [entry[0], entry[1], waiter_id if entry[0] == op_id else entry[2], *entry[3:]]
                for entry in sql.op_ids
            ]

    def commit_revision(
        self,
        session_id: str,
        instance_id: str,
        revision: int,
        anchor_item_id: str | None,
        *,
        closed: bool = False,
    ) -> None:
        """Mark ``revision`` committed once its item is in the transcript.

        Idempotent. ``anchor_item_id`` is kept only when the instance has none;
        ``closed`` closes the instance with this revision.
        """

        def write(session: Session) -> None:
            sql = self._locked(session, session_id, instance_id)
            if sql is None or sql.revision < revision:
                return
            if sql.committed_revision < revision:
                sql.committed_revision = revision
                if revision == sql.revision:
                    sql.committed_state = None
                    sql.pending_since = None
            if anchor_item_id is not None and sql.anchor_item_id is None:
                sql.anchor_item_id = anchor_item_id
            if closed and sql.status == _STATUS_CODES["live"]:
                sql.status = _STATUS_CODES["closed"]
                sql.closed_at = now_epoch()

        run_write_transaction(self._session_immediate, "commit_revision", write)

    def rollback_stale_pending(
        self,
        session_id: str,
        instance_id: str,
        older_than_s: int = PENDING_TIMEOUT_S,
        *,
        op_id: str | None = None,
    ) -> None:
        """Undo a revision pending for at least ``older_than_s`` seconds.

        An instance whose creation never committed is removed. With ``op_id``,
        only a revision that op staged is undone.
        """

        def write(session: Session) -> None:
            sql = self._locked(session, session_id, instance_id)
            if sql is None or sql.revision == sql.committed_revision or sql.pending_since is None:
                return
            if now_epoch() - sql.pending_since < older_than_s:
                return
            if op_id is not None and [op_id, sql.revision] not in [op[:2] for op in sql.op_ids]:
                return
            if sql.committed_revision == 0:
                session.execute(delete(SqlA2uiSurface).where(self._key(session_id, instance_id)))
                return
            sql.revision = sql.committed_revision
            sql.state = sql.committed_state
            sql.committed_state = None
            sql.pending_since = None
            sql.op_ids = [op for op in sql.op_ids if op[1] <= sql.committed_revision]

        run_write_transaction(self._session_immediate, "rollback_stale_pending", write)
