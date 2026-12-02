"""Bounded storage for beta Factory features: keyed documents and day-bucketed events.

The beta contract ("Beta tables" in ``docs/DATABASE_BEST_PRACTICES.md``) applies:
data may be lost, payloads carry ``{"v": n}``, and reads skip rows they can't open.

- **Gate:** every call except :meth:`~SqlAlchemyBetaFactoryStore.delete_project`
  asks the caller's gate first; when it's closed, reads return empty and writes are
  dropped, with no query.
- **Pool:** the store has a small engine of its own, so beta load can't starve the
  core pool.
- **Bounded queries:** every query names a primary-key prefix and has a limit.
- **Document caps:** exact, per (project, kind) and per project, kept in counter
  rows updated in the write's transaction.
- **Event limits:** lossy. Each pod keeps a token bucket and a day count per
  (project, stream), and drops the excess. Counts are per pod and reset on restart,
  so with N pods a day can reach N times its cap.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Generic, TypeVar

import zstandard
from sqlalchemy import LargeBinary, delete, select, tuple_, type_coerce, update
from sqlalchemy.exc import IntegrityError, StatementError
from sqlalchemy.orm import Session

from omnigent.db.beta_factory_models import (
    BETA_FACTORY_DOC_KEY_MAX_BYTES,
    SqlBetaFactoryDoc,
    SqlBetaFactoryEvent,
)
from omnigent.db.db_models import current_workspace_id
from omnigent.db.envelope import EnvelopeCipherUnavailableError, open_envelope
from omnigent.db.keyset import keyset_after
from omnigent.db.utils import (
    create_small_pool_engine,
    make_named_managed_session_maker,
    run_write_transaction,
)
from omnigent.factory.beta.kinds import (
    COUNTER_KIND_CODE,
    DOC_KINDS,
    EVENT_STREAMS,
    DocKind,
    EventStream,
)
from omnigent.util.uuid import InvalidUuidError, uuid_to_bytes

_logger = logging.getLogger(__name__)

#: Reserved project ids: the workspace's own scope, and the per-user scope, whose
#: document keys start with the user's hash. Caps count per scope, so under
#: USER_SCOPE they cover every user; a feature needing per-user caps enforces them.
WORKSPACE_SCOPE = "0" * 32
USER_SCOPE = "0" * 31 + "1"
#: Largest page a read returns.
PAGE_MAX = 100
#: Most events one append writes.
APPEND_MAX = 50
#: Most days one event read covers.
DAY_RANGE_MAX = 31
#: Most documents one project keeps across its kinds.
PROJECT_DOC_CAP = 50_000
#: Most rows one project-delete call removes.
DELETE_BATCH = 200
#: The beta pool's connections per pod, and how long a checkout waits.
POOL_SIZE = 2
POOL_TIMEOUT_SECONDS = 2.0
#: Most buckets and day counts a pod keeps; the least recently used go first.
TRACKED_KEYS_MAX = 10_000

_HINT = "/*+ MAX_EXECUTION_TIME(1000) */"
_TOTAL_KEY = b"total"
_DAY_SECONDS = 86_400
#: What reading a damaged row raises: ValueError for a bad envelope, JSON or UTF-8,
#: ZstdError for a corrupt compression frame, the missing-cipher error for encrypted
#: data, and RecursionError for JSON nested too deeply to parse.
_UNREADABLE = (ValueError, zstandard.ZstdError, EnvelopeCipherUnavailableError, RecursionError)

_ItemT = TypeVar("_ItemT")
_T = TypeVar("_T")


class BetaStoreError(ValueError):
    """A beta read or write the store refuses."""


class BetaCapError(BetaStoreError):
    """A new document would pass its kind's or its project's cap."""


class BetaRateLimitError(BetaStoreError):
    """This pod's write rate for the (project, kind) is spent."""


class BetaValueTooLargeError(BetaStoreError):
    """A key or payload exceeds its column's stored-size limit."""


@dataclass(frozen=True)
class Page(Generic[_ItemT]):
    """One keyset page; pass ``next_cursor`` back as ``after``, ``None`` on the last."""

    items: list[_ItemT]
    next_cursor: str | None = None


@dataclass(frozen=True)
class Doc:
    project_id: str
    kind: str
    key: str
    payload: dict[str, Any]
    updated_at: int
    expires_day: int | None


@dataclass(frozen=True)
class Event:
    project_id: str
    stream: str
    day: int
    id: str
    payload: dict[str, Any]
    created_at: int


def day_of(epoch_seconds: float) -> int:
    """Days since the epoch (UTC), the unit of event days and document expiry."""
    return int(epoch_seconds // _DAY_SECONDS)


class _PodLimits:
    """This pod's token buckets and day counts, bounded to :data:`TRACKED_KEYS_MAX` each."""

    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._buckets: OrderedDict[tuple[Any, ...], tuple[float, float]] = OrderedDict()
        self._days: OrderedDict[tuple[Any, ...], int] = OrderedDict()

    def take(self, key: tuple[Any, ...], rate: float, burst: int, wanted: int) -> int:
        """Take up to *wanted* tokens from *key*'s bucket; returns how many it got."""
        with self._lock:
            now = self._clock()
            tokens, last = self._buckets.pop(key, (float(burst), now))
            tokens = min(float(burst), tokens + max(0.0, now - last) * rate)
            granted = min(wanted, int(tokens))
            self._keep(self._buckets, key, (tokens - granted, now))
            return granted

    def count(self, key: tuple[Any, ...], cap: int, wanted: int) -> int:
        """Count up to *wanted* more against *key*'s cap; returns how many fit."""
        with self._lock:
            used = self._days.pop(key, 0)
            granted = max(0, min(wanted, cap - used))
            self._keep(self._days, key, used + granted)
            return granted

    @staticmethod
    def _keep(items: OrderedDict[tuple[Any, ...], Any], key: tuple[Any, ...], value: Any) -> None:
        items[key] = value
        if len(items) > TRACKED_KEYS_MAX:
            items.popitem(last=False)


def _project(value: str) -> str:
    try:
        return uuid_to_bytes(value).hex()
    except InvalidUuidError as exc:
        raise BetaStoreError("not an id") from exc


def _doc_kind(name: str) -> DocKind:
    if name not in DOC_KINDS:
        raise BetaStoreError(f"unknown document kind {name!r}")
    return DOC_KINDS[name]


def _stream(name: str) -> EventStream:
    if name not in EVENT_STREAMS:
        raise BetaStoreError(f"unknown event stream {name!r}")
    return EVENT_STREAMS[name]


def _key(key: str) -> bytes:
    raw = key.encode()
    if not raw:
        raise BetaStoreError("a document key can't be empty")
    if len(raw) > BETA_FACTORY_DOC_KEY_MAX_BYTES:
        raise BetaValueTooLargeError(f"a key is at most {BETA_FACTORY_DOC_KEY_MAX_BYTES} bytes")
    return raw


def _limit(limit: int) -> int:
    if limit < 1:
        raise BetaStoreError("limit must be positive")
    return min(limit, PAGE_MAX)


def _require_version(payload: dict[str, Any]) -> None:
    if not isinstance(payload, dict) or type(payload.get("v")) is not int:
        raise BetaStoreError('a payload is a dict with an integer "v"')


def _payload(stored: bytes) -> dict[str, Any]:
    """The versioned payload in *stored*; raises one of :data:`_UNREADABLE` if it has none."""
    payload = open_envelope(stored)
    _require_version(payload)
    return payload


def _opened(stored: bytes) -> dict[str, Any] | None:
    """The stored payload, or ``None`` when it isn't a readable versioned payload."""
    try:
        return _payload(stored)
    except _UNREADABLE:
        return None


def _log_skipped(error: Exception, project: str, row: str) -> None:
    # Log only the error's type, since its message can quote bytes of the payload.
    _logger.warning(
        "Skipped an unreadable beta row in workspace %d, project %s: %s (%s)",
        current_workspace_id(),
        project,
        row,
        type(error).__name__,
    )


def _doc_pk(workspace: int, project: str, code: int, key: bytes) -> tuple[Any, ...]:
    return (
        SqlBetaFactoryDoc.workspace_id == workspace,
        SqlBetaFactoryDoc.project_id == project,
        SqlBetaFactoryDoc.kind == code,
        SqlBetaFactoryDoc.doc_key == key,
    )


_DOC_COLUMNS = (
    SqlBetaFactoryDoc.doc_key,
    type_coerce(SqlBetaFactoryDoc.payload, LargeBinary),
    SqlBetaFactoryDoc.updated_at,
    SqlBetaFactoryDoc.expires_day,
)
_EVENT_COLUMNS = (
    SqlBetaFactoryEvent.day,
    SqlBetaFactoryEvent.id,
    type_coerce(SqlBetaFactoryEvent.payload, LargeBinary),
    SqlBetaFactoryEvent.created_at,
)


class SqlAlchemyBetaFactoryStore:
    """Beta Factory documents and events, through a small connection pool of their own.

    :param storage_location: SQLAlchemy database URI, e.g. ``"sqlite:///omnigent.db"``.
    :param gate: Whether beta work may run now for a project id or reserved scope id.
    :param clock: Seconds since the epoch.
    """

    def __init__(
        self,
        storage_location: str,
        *,
        gate: Callable[[str], bool],
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._engine = create_small_pool_engine(
            storage_location, pool_size=POOL_SIZE, pool_timeout=POOL_TIMEOUT_SECONDS
        )
        prefix = "omnigent.factory.beta.store"
        # Each read returns its connection at once, so a shared read scope can't hold the pool.
        self._session = make_named_managed_session_maker(
            self._engine, query_name_prefix=prefix, reuse_shared_reads=False
        )
        self._session_immediate = make_named_managed_session_maker(
            self._engine, query_name_prefix=prefix, immediate=True
        )
        self._gate = gate
        self._clock = clock
        self._limits = _PodLimits(clock)

    def close(self) -> None:
        """Close the beta pool's connections."""
        self._engine.dispose()

    # ── Documents ───────────────────────────────────────────────────────────

    def put_doc(self, project_id: str, kind: str, key: str, payload: dict[str, Any]) -> bool:
        """Write a document, replacing one with the same key; ``False`` when gated off.

        A new key counts toward its kind's cap and :data:`PROJECT_DOC_CAP`.

        :raises BetaRateLimitError: When this pod's rate for (project, kind) is spent.
        :raises BetaCapError: When a new key would pass a cap. Don't retry it in a loop.
        :raises BetaValueTooLargeError: When the key or stored payload is too large.
        """
        project, spec, raw_key = _project(project_id), _doc_kind(kind), _key(key)
        _require_version(payload)
        if not self._gate(project):
            return False
        workspace = current_workspace_id()
        bucket = ("doc", workspace, project, spec.code)
        if not self._limits.take(bucket, spec.writes_per_second, spec.burst, 1):
            raise BetaRateLimitError(f"too many {kind} writes for this project")
        now = int(self._clock())
        expires = None if spec.ttl_days is None else day_of(now) + spec.ttl_days
        pk = _doc_pk(workspace, project, spec.code, raw_key)

        def write(session: Session) -> None:
            values = {"payload": payload, "updated_at": now, "expires_day": expires}
            found = select(SqlBetaFactoryDoc.updated_at).where(*pk).with_for_update()
            if session.execute(found).first() is not None:
                session.execute(update(SqlBetaFactoryDoc).where(*pk).values(**values))
                return
            self._count(session, workspace, project, spec, 1, now)
            session.add(
                SqlBetaFactoryDoc(
                    workspace_id=workspace,
                    project_id=project,
                    kind=spec.code,
                    doc_key=raw_key,
                    **values,
                )
            )

        try:
            self._write("put_doc", write)
        except BetaCapError as exc:
            _logger.warning("Refused a beta document over its cap: %s", exc)
            raise
        return True

    def get_doc(self, project_id: str, kind: str, key: str) -> Doc | None:
        """The document, or ``None`` when missing, unreadable or gated off."""
        project, spec, raw_key = _project(project_id), _doc_kind(kind), _key(key)
        if not self._gate(project):
            return None
        stmt = select(*_DOC_COLUMNS).where(
            *_doc_pk(current_workspace_id(), project, spec.code, raw_key)
        )
        with self._session("select_doc") as session:
            row = session.execute(stmt).first()
        return self._doc(project, kind, row) if row is not None else None

    def list_docs(
        self,
        project_id: str,
        kind: str,
        *,
        prefix: str = "",
        after: str | None = None,
        limit: int = 50,
    ) -> Page[Doc]:
        """A kind's documents in key order, optionally only keys starting with *prefix*."""
        project, spec, limit = _project(project_id), _doc_kind(kind), _limit(limit)
        if not self._gate(project):
            return Page([])
        key = SqlBetaFactoryDoc.doc_key
        stmt = (
            select(*_DOC_COLUMNS)
            .prefix_with(_HINT, dialect="mysql")
            .where(
                SqlBetaFactoryDoc.workspace_id == current_workspace_id(),
                SqlBetaFactoryDoc.project_id == project,
                SqlBetaFactoryDoc.kind == spec.code,
            )
        )
        if prefix:
            start = prefix.encode()
            # UTF-8 never holds 0xff, so bumping the last byte bounds the prefix.
            stmt = stmt.where(key >= start, key < start[:-1] + bytes([start[-1] + 1]))
        if after is not None:
            try:
                stmt = stmt.where(key > bytes.fromhex(after))
            except ValueError as exc:
                raise BetaStoreError("malformed cursor") from exc
        with self._session("list_docs") as session:
            rows = list(session.execute(stmt.order_by(key).limit(limit + 1)))
        page = rows[:limit]
        docs = [doc for row in page if (doc := self._doc(project, kind, row)) is not None]
        return Page(docs, page[-1].doc_key.hex() if len(rows) > limit else None)

    def delete_doc(self, project_id: str, kind: str, key: str) -> bool:
        """Delete a document, freeing its place under the caps.

        :returns: Whether it existed; ``False`` when gated off.
        """
        project, spec, raw_key = _project(project_id), _doc_kind(kind), _key(key)
        if not self._gate(project):
            return False
        workspace = current_workspace_id()
        pk = _doc_pk(workspace, project, spec.code, raw_key)
        now = int(self._clock())

        def write(session: Session) -> bool:
            found = select(SqlBetaFactoryDoc.updated_at).where(*pk).with_for_update()
            if session.execute(found).first() is None:
                return False
            session.execute(delete(SqlBetaFactoryDoc).where(*pk))
            self._count(session, workspace, project, spec, -1, now)
            return True

        return self._write("delete_doc", write)

    # ── Events ──────────────────────────────────────────────────────────────

    def append_events(
        self, project_id: str, stream: str, payloads: Sequence[dict[str, Any]]
    ) -> int:
        """Append events to today's bucket of *stream*; returns how many were written.

        Events past this pod's rate or day count for (project, stream) are dropped
        and logged. Returns ``0`` when gated off.

        :raises BetaStoreError: For more than :data:`APPEND_MAX` events.
        :raises BetaValueTooLargeError: When a stored payload is too large; nothing is written.
        """
        project, spec = _project(project_id), _stream(stream)
        if len(payloads) > APPEND_MAX:
            raise BetaStoreError(f"append at most {APPEND_MAX} events at once")
        for payload in payloads:
            _require_version(payload)
        if not payloads or not self._gate(project):
            return 0
        workspace, now = current_workspace_id(), self._clock()
        day = day_of(now)
        granted = self._limits.take(
            ("events", workspace, project, spec.code),
            spec.rows_per_second,
            spec.burst,
            len(payloads),
        )
        granted = self._limits.count((workspace, project, spec.code, day), spec.day_cap, granted)
        if granted < len(payloads):
            _logger.warning(
                "Dropped %d beta %s events over this pod's limits", len(payloads) - granted, stream
            )
        kept = payloads[:granted]

        def write(session: Session) -> None:
            session.add_all(
                SqlBetaFactoryEvent(
                    workspace_id=workspace,
                    project_id=project,
                    stream=spec.code,
                    day=day,
                    # Time-ordered: milliseconds, then 80 random bits.
                    id=f"{int(now * 1000):012x}{os.urandom(10).hex()}",
                    payload=payload,
                    created_at=int(now),
                )
                for payload in kept
            )

        if kept:
            self._write("append_events", write)
        return len(kept)

    def read_events(
        self,
        project_id: str,
        stream: str,
        *,
        first_day: int,
        last_day: int,
        after: str | None = None,
        limit: int = 50,
    ) -> Page[Event]:
        """A stream's events from *first_day* through *last_day*, oldest first.

        Days are days since the epoch, as :func:`day_of` returns.
        """
        project, spec, limit = _project(project_id), _stream(stream), _limit(limit)
        if not 0 <= last_day - first_day < DAY_RANGE_MAX:
            raise BetaStoreError(f"read 1 to {DAY_RANGE_MAX} days at once")
        if not self._gate(project):
            return Page([])
        columns = (SqlBetaFactoryEvent.day, SqlBetaFactoryEvent.id)
        stmt = (
            select(*_EVENT_COLUMNS)
            .prefix_with(_HINT, dialect="mysql")
            .where(
                SqlBetaFactoryEvent.workspace_id == current_workspace_id(),
                SqlBetaFactoryEvent.project_id == project,
                SqlBetaFactoryEvent.stream == spec.code,
                SqlBetaFactoryEvent.day.between(first_day, last_day),
            )
        )
        if after is not None:
            day, _, last_id = after.partition(":")
            try:
                cursor = (int(day), _project(last_id))
            except ValueError as exc:
                raise BetaStoreError("malformed cursor") from exc
            stmt = stmt.where(keyset_after(self._engine.dialect.name, columns, cursor))
        with self._session("read_events") as session:
            rows = list(session.execute(stmt.order_by(*columns).limit(limit + 1)))
        page = rows[:limit]
        events = [
            event for row in page if (event := self._event(project, stream, row)) is not None
        ]
        next_cursor = f"{page[-1].day}:{page[-1].id}" if len(rows) > limit else None
        return Page(events, next_cursor)

    # ── Project delete ──────────────────────────────────────────────────────

    def delete_project(self, project_id: str) -> int:
        """Delete up to :data:`DELETE_BATCH` of a project's beta rows; returns how many.

        Not gated: it runs when the project is deleted. Events go first, then
        documents, with the counters last. Callers loop, pacing, until it returns 0.
        """
        project, workspace = _project(project_id), current_workspace_id()
        tables: tuple[tuple[Any, tuple[Any, ...], tuple[Any, ...]], ...] = (
            (
                SqlBetaFactoryEvent,
                (SqlBetaFactoryEvent.stream, SqlBetaFactoryEvent.day, SqlBetaFactoryEvent.id),
                (SqlBetaFactoryEvent.stream, SqlBetaFactoryEvent.day, SqlBetaFactoryEvent.id),
            ),
            (
                SqlBetaFactoryDoc,
                (SqlBetaFactoryDoc.kind, SqlBetaFactoryDoc.doc_key),
                (SqlBetaFactoryDoc.kind.desc(), SqlBetaFactoryDoc.doc_key.desc()),
            ),
        )
        for model, key, order in tables:
            scope = (model.workspace_id == workspace, model.project_id == project)
            batch = select(*key).where(*scope).order_by(*order).limit(DELETE_BATCH)

            def write(
                session: Session,
                model: Any = model,
                key: Any = key,
                scope: Any = scope,
                batch: Any = batch,
            ) -> int:
                keys = [tuple(row) for row in session.execute(batch)]
                if not keys:
                    return 0
                result = session.execute(delete(model).where(*scope, tuple_(*key).in_(keys)))
                return int(getattr(result, "rowcount", 0))

            deleted = self._write("delete_project_rows", write)
            if deleted:
                return deleted
        return 0

    # ── Internals ───────────────────────────────────────────────────────────

    def _doc(self, project: str, kind: str, row: Any) -> Doc | None:
        try:
            key, payload = row.doc_key.decode(), _payload(row[1])
        except _UNREADABLE as error:
            _log_skipped(error, project, f"{kind} document with hex key {row.doc_key.hex()}")
            return None
        return Doc(project, kind, key, payload, row.updated_at, row.expires_day)

    def _event(self, project: str, stream: str, row: Any) -> Event | None:
        try:
            payload = _payload(row[2])
        except _UNREADABLE as error:
            _log_skipped(error, project, f"{stream} event {row.day}:{row.id}")
            return None
        return Event(project, stream, row.day, row.id, payload, row.created_at)

    def _count(
        self, session: Session, workspace: int, project: str, spec: DocKind, delta: int, now: int
    ) -> None:
        """Move the (project, kind) and project counters by *delta*, refusing to pass a cap.

        Any other path that deletes documents, such as the expiry purge, must move
        these counters too, or capped kinds with a TTL fill up for good.
        """
        for key, cap in ((spec.code.to_bytes(2, "big"), spec.cap), (_TOTAL_KEY, PROJECT_DOC_CAP)):
            pk = _doc_pk(workspace, project, COUNTER_KIND_CODE, key)
            found = session.execute(
                select(SqlBetaFactoryDoc.payload).where(*pk).with_for_update()
            ).first()
            count = max(0, int(found.payload.get("n", 0)) if found is not None else 0) + delta
            if delta > 0 and count > cap:
                raise BetaCapError(f"at most {cap} documents (kind code {spec.code} or total)")
            values = {"payload": {"v": 1, "n": max(0, count)}, "updated_at": now}
            if found is not None:
                session.execute(update(SqlBetaFactoryDoc).where(*pk).values(**values))
                continue
            session.add(
                SqlBetaFactoryDoc(
                    workspace_id=workspace,
                    project_id=project,
                    kind=COUNTER_KIND_CODE,
                    doc_key=key,
                    expires_day=None,
                    **values,
                )
            )

    def _write(self, operation: str, callback: Callable[[Session], _T]) -> _T:
        """Run a write transaction, replaying once a lost race to insert the same new key."""
        for attempt in (0, 1):
            try:
                return run_write_transaction(self._session_immediate, operation, callback)
            except IntegrityError:
                if attempt:
                    raise
            except StatementError as exc:
                if isinstance(exc.orig, ValueError):
                    raise BetaValueTooLargeError(str(exc.orig)) from exc
                raise
        raise AssertionError("unreachable")
