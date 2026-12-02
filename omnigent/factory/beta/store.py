"""Bounded storage for beta Factory features: keyed documents and day-bucketed events.

The beta contract ("Beta tables" in ``docs/DATABASE_BEST_PRACTICES.md``) applies:
data may be lost, payloads carry ``{"v": n}``, and reads skip rows they can't open.

- **Gate:** every call except the project-delete and retention ones asks the
  caller's gate first; when it's closed, reads return empty and writes are
  dropped, with no query.
- **Scopes and keys:** a kind's documents live only in its declared scope (a
  project, a user's own scope or the workspace's), and every key, written or read,
  must match its kind's opaque key format.
- **Pool:** the store has a small engine of its own, so beta load can't starve the
  core pool.
- **Bounded queries:** every query names a primary-key prefix and has a limit.
- **Document caps:** exact, per (project, kind) and per project, kept in counter
  rows updated in the write's transaction.
- **Event limits:** lossy. Each pod keeps a token bucket and a day count per
  (project, stream), and drops the excess. Counts are per pod and reset on restart,
  so with N pods a day can reach N times its cap.
- **Queue:** claims lease due items through ``FOR UPDATE SKIP LOCKED``; items that
  run out of attempts become dead-letter documents that expire like any other.
- **Retention:** ``omnigent.factory.beta.workers`` runs the purge and the
  deleted-project sweep here, in leased, paced batches.
"""

from __future__ import annotations

import hashlib
import logging
import math
import os
import re
import threading
import time
import uuid
from collections import Counter, OrderedDict, defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from functools import partial
from typing import Any, Generic, TypeVar

from sqlalchemy import LargeBinary, delete, select, tuple_, type_coerce, update
from sqlalchemy.exc import IntegrityError, StatementError
from sqlalchemy.orm import Session

from omnigent.db.beta_factory_models import (
    BETA_FACTORY_DOC_KEY_MAX_BYTES,
    SqlBetaFactoryDoc,
    SqlBetaFactoryEvent,
    SqlBetaFactoryQueue,
)
from omnigent.db.db_models import SqlProject, current_workspace_id
from omnigent.db.envelope import open_envelope
from omnigent.db.keyset import keyset_after
from omnigent.db.utils import (
    create_small_pool_engine,
    make_named_managed_session_maker,
    run_write_transaction,
)
from omnigent.factory.beta.kinds import (
    COUNTER_KIND_CODE,
    DEAD_LETTER_KIND_CODE,
    DOC_KINDS,
    EVENT_STREAMS,
    ID,
    LEASE_QUEUE_CODE,
    QUEUES,
    REVISION,
    DocKind,
    EventStream,
    Scope,
    WorkQueue,
    key_format,
)
from omnigent.util.uuid import InvalidUuidError, uuid_to_bytes

_logger = logging.getLogger(__name__)

#: The workspace's own scope id, for documents no project owns.
WORKSPACE_SCOPE = "0" * 32
#: Each user's scope id is these 8 bytes, then the first 8 of ``sha256(user_id)``.
USER_SCOPE_PREFIX = "0" * 15 + "1"
#: Reserved scope ids start with one of these; a uuid4 project id never does.
RESERVED_SCOPE_PREFIXES = ("0" * 16, USER_SCOPE_PREFIX)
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
#: Most items one claim leases.
CLAIM_MAX = 32
#: Longest retry delay.
BACKOFF_MAX_SECONDS = 3_600
#: Dead letters one project keeps, and for how long.
DEAD_LETTER_CAP = 1_000
DEAD_LETTER_TTL_DAYS = 7
#: Events of streams no longer registered are purged after this many days.
UNKNOWN_STREAM_TTL_DAYS = 90
#: Most projects one deleted-project page checks.
SWEEP_PAGE_MAX = 100

_HINT = "/*+ MAX_EXECUTION_TIME(1000) */"
_TOTAL_KEY = b"total"
_DAY_SECONDS = 86_400

# Keyed by the item's queue code, then its id.
_DEAD_LETTERS = DocKind(
    code=DEAD_LETTER_KIND_CODE,
    cap=DEAD_LETTER_CAP,
    key=key_format(REVISION, ID),
    ttl_days=DEAD_LETTER_TTL_DAYS,
)

_ItemT = TypeVar("_ItemT")
_T = TypeVar("_T")


class BetaStoreError(ValueError):
    """A beta read or write the store refuses."""


class BetaCapError(BetaStoreError):
    """A new document would pass its kind's or its scope's cap.

    :param limit: The limit's name: a kind's name, or ``"total"`` for the scope's.
    :param cap: The limit.
    """

    def __init__(self, limit: str, cap: int) -> None:
        what = "documents of all kinds" if limit == "total" else f"{limit} documents"
        super().__init__(f"at most {cap:,} {what} in one project or scope")
        self.limit, self.cap = limit, cap


class BetaRateLimitError(BetaStoreError):
    """This pod's write rate for the (scope, kind) is spent.

    :param retry_after_seconds: Seconds until one more write fits.
    """

    def __init__(self, message: str, *, retry_after_seconds: int) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


class BetaValueTooLargeError(BetaStoreError):
    """A key or payload exceeds its column's stored-size limit."""


class BetaClaimTakenError(BetaStoreError):
    """Another document that still exists holds the claim a write asked for.

    :param kind: The claim's kind.
    """

    def __init__(self, kind: str) -> None:
        super().__init__(f"another document holds this {kind}")
        self.kind = kind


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


@dataclass(frozen=True)
class Claimed:
    """What :meth:`SqlAlchemyBetaFactoryStore.put_with_reverse_doc` did with its claim.

    :param took_over: It replaced the claim of a holder that was gone.
    """

    took_over: bool


@dataclass(frozen=True)
class QueueItem:
    """A claimed work item; ``attempts`` counts this claim."""

    queue: str
    id: str
    project_id: str
    payload: dict[str, Any]
    attempts: int
    created_at: int


def user_scope(user_id: str | None) -> str:
    """*user_id*'s own scope id (``None`` is a single-user server's one user)."""
    return USER_SCOPE_PREFIX + hashlib.sha256((user_id or "").encode()).digest()[:8].hex()


def is_reserved_scope(scope_id: str) -> bool:
    """Whether *scope_id* (bare hex) is a reserved scope rather than a project's id."""
    return scope_id.startswith(RESERVED_SCOPE_PREFIXES)


def scope_of(scope_id: str) -> Scope | None:
    """Which kind of scope *scope_id* (bare hex) is; ``None`` for an unassigned reserved id."""
    if not is_reserved_scope(scope_id):
        return Scope.PROJECT
    if scope_id == WORKSPACE_SCOPE:
        return Scope.WORKSPACE
    return Scope.USER if scope_id.startswith(USER_SCOPE_PREFIX) else None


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


@dataclass(frozen=True)
class _Reverse:
    """A project kind, the workspace-scope kind its documents claim, and the owner's
    payload field that holds each claim's key."""

    source: DocKind
    reverse: DocKind
    key_field: str


def _project(value: str) -> str:
    try:
        return uuid_to_bytes(value).hex()
    except InvalidUuidError as exc:
        raise BetaStoreError("not an id") from exc


def _doc_kind(name: str, scope_id: str) -> DocKind:
    """The kind *name*, refused outside its declared scope."""
    if name not in DOC_KINDS:
        raise BetaStoreError(f"unknown document kind {name!r}")
    spec = DOC_KINDS[name]
    if scope_of(scope_id) is not spec.scope:
        raise BetaStoreError(f"{name} documents live only in a {spec.scope.value} scope")
    return spec


def paired_kinds() -> frozenset[str]:
    """Both kinds of every ``owned_by`` pair in the registry: each owner kind, and the
    workspace-scope kind it owns.

    Only the paired writes and the project-delete cleaner change these documents, so
    neither side of a pair is ever written or deleted without the other.
    """
    return frozenset(
        name
        for owned, kind in DOC_KINDS.items()
        if kind.owned_by is not None
        for name in (owned, kind.owned_by.kind)
    )


def _refuse_paired(kind: str) -> None:
    """Refuse a plain write or delete of a kind from an ``owned_by`` pair."""
    if kind in paired_kinds():
        raise BetaStoreError(
            f"{kind} documents are written and deleted only together with the documents "
            "they're paired with"
        )


def _reverse_kinds(kind: str, project: str, reverse_kind: str) -> _Reverse:
    """*kind* under *project*, with the workspace-scope *reverse_kind* it owns."""
    source, reverse = _doc_kind(kind, project), _doc_kind(reverse_kind, WORKSPACE_SCOPE)
    if reverse.owned_by is None or reverse.owned_by.kind != kind:
        raise BetaStoreError(f"{reverse_kind} documents aren't owned by {kind} documents")
    return _Reverse(source, reverse, reverse.owned_by.key_field)


def _limit_name(code: int) -> str:
    names = [name for name, kind in DOC_KINDS.items() if kind.code == code]
    return names[0] if names else "dead_letter"


def _retry_after(rate: float) -> int:
    """Seconds until an empty bucket refilling at *rate* holds a token again."""
    return max(1, math.ceil(1 / rate))


def _stream(name: str) -> EventStream:
    if name not in EVENT_STREAMS:
        raise BetaStoreError(f"unknown event stream {name!r}")
    return EVENT_STREAMS[name]


def _queue(name: str) -> WorkQueue:
    if name not in QUEUES:
        raise BetaStoreError(f"unknown work queue {name!r}")
    return QUEUES[name]


def _lease_id(name: str) -> str:
    return hashlib.blake2b(name.encode(), digest_size=16).hexdigest()


def _lease_pk(name: str) -> tuple[Any, ...]:
    return (
        SqlBetaFactoryQueue.workspace_id == current_workspace_id(),
        SqlBetaFactoryQueue.queue == LEASE_QUEUE_CODE,
        SqlBetaFactoryQueue.id == _lease_id(name),
    )


#: A key prefix may hold only characters some key format allows.
_KEY_PREFIX = re.compile("[0-9A-Za-z_.:-]*")


def _key(spec: DocKind, key: str) -> bytes:
    """*key* as stored, refused unless it matches its kind's opaque key format."""
    raw = key.encode()
    if not raw:
        raise BetaStoreError("a document key can't be empty")
    if len(raw) > BETA_FACTORY_DOC_KEY_MAX_BYTES:
        raise BetaValueTooLargeError(f"a key is at most {BETA_FACTORY_DOC_KEY_MAX_BYTES} bytes")
    if not spec.key.matches(key):
        # The key isn't echoed: one that fails may hold text that must not be logged.
        raise BetaStoreError(f"a key of this kind has the form {spec.key}")
    return raw


def _limit(limit: int) -> int:
    if limit < 1:
        raise BetaStoreError("limit must be positive")
    return min(limit, PAGE_MAX)


def _require_version(payload: dict[str, Any]) -> None:
    if not isinstance(payload, dict) or type(payload.get("v")) is not int:
        raise BetaStoreError('a payload is a dict with an integer "v"')


def _opened(stored: bytes) -> dict[str, Any] | None:
    """The stored payload, or ``None`` when it isn't a readable versioned payload."""
    try:
        payload = open_envelope(stored)
    except ValueError:
        return None
    return payload if isinstance(payload, dict) and type(payload.get("v")) is int else None


#: The payload field of a claim that names the document holding it, next to its ``project_id``.
CLAIM_OWNER_KEY = "owner_key"
#: A claim's ``project_id``: a project's id in bare hex.
_PROJECT_ID = key_format(ID)


def _doc_pk(workspace: int, project: str, code: int, key: bytes) -> tuple[Any, ...]:
    return (
        SqlBetaFactoryDoc.workspace_id == workspace,
        SqlBetaFactoryDoc.project_id == project,
        SqlBetaFactoryDoc.kind == code,
        SqlBetaFactoryDoc.doc_key == key,
    )


_RAW_DOC_PAYLOAD = type_coerce(SqlBetaFactoryDoc.payload, LargeBinary)
_DOC_COLUMNS = (
    SqlBetaFactoryDoc.doc_key,
    _RAW_DOC_PAYLOAD,
    SqlBetaFactoryDoc.updated_at,
    SqlBetaFactoryDoc.expires_day,
)
_RAW_QUEUE_PAYLOAD = type_coerce(SqlBetaFactoryQueue.payload, LargeBinary)
_EVENT_COLUMNS = (
    SqlBetaFactoryEvent.day,
    SqlBetaFactoryEvent.id,
    type_coerce(SqlBetaFactoryEvent.payload, LargeBinary),
    SqlBetaFactoryEvent.created_at,
)


def _holder(claim: dict[str, Any]) -> tuple[Any, Any]:
    """The project and the document key a claim's payload names."""
    return claim.get("project_id"), claim.get(CLAIM_OWNER_KEY)


def _locked_payload(session: Session, pk: tuple[Any, ...]) -> dict[str, Any] | None:
    """Lock a document's row; its payload (``{}`` when unreadable), or ``None`` when missing."""
    row = session.execute(select(_RAW_DOC_PAYLOAD).where(*pk).with_for_update()).first()
    return None if row is None else _opened(row[0]) or {}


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

        A new key counts toward its kind's cap and :data:`PROJECT_DOC_CAP`. A kind from
        an ``owned_by`` pair is refused; :meth:`put_with_reverse_doc` writes it.

        :raises BetaRateLimitError: When this pod's rate for (project, kind) is spent.
        :raises BetaCapError: When a new key would pass a cap. Don't retry it in a loop.
        :raises BetaValueTooLargeError: When the key or stored payload is too large.
        """
        project = _project(project_id)
        spec = _doc_kind(kind, project)
        raw_key = _key(spec, key)
        _refuse_paired(kind)
        _require_version(payload)
        if not self._gate(project):
            return False
        workspace = current_workspace_id()
        self._take_write(workspace, project, kind, spec)
        now = int(self._clock())

        def write(session: Session) -> None:
            self._upsert(session, workspace, project, spec, raw_key, now, lambda _: payload)

        try:
            self._write("put_doc", write)
        except BetaCapError as exc:
            _logger.warning("Refused a beta document over its cap: %s", exc)
            raise
        return True

    def get_doc(self, project_id: str, kind: str, key: str) -> Doc | None:
        """The document, or ``None`` when missing, unreadable or gated off."""
        project = _project(project_id)
        spec = _doc_kind(kind, project)
        raw_key = _key(spec, key)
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
        project, limit = _project(project_id), _limit(limit)
        spec = _doc_kind(kind, project)
        if not _KEY_PREFIX.fullmatch(prefix):
            raise BetaStoreError("a key prefix holds only characters keys may hold")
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
        """Delete a document, freeing its place under the caps. A kind from an
        ``owned_by`` pair is refused; :meth:`delete_with_reverse_doc` deletes it.

        :returns: Whether it existed; ``False`` when gated off.
        """
        project = _project(project_id)
        spec = _doc_kind(kind, project)
        raw_key = _key(spec, key)
        _refuse_paired(kind)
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

    # ── Documents with a workspace-scope claim ──────────────────────────────

    def put_with_reverse_doc(
        self, project_id: str, kind: str, key: str, payload: dict[str, Any], *, reverse_kind: str
    ) -> Claimed | None:
        """Write a project's *kind* document and the workspace-scope *reverse_kind* claim
        its payload names, in one transaction: both are written, or neither is.

        The claim's key is the payload's field that ``DocKind.owned_by`` names. The claim's
        payload names this project in bare hex (``project_id``) and this document
        (:data:`CLAIM_OWNER_KEY`); the project-delete cleaner matches the first. A claim
        held for another document is taken over only once that holder is gone: its
        project no longer exists, or its document no longer names the claim. When this
        document named a different claim before, that claim is released. The project's
        gate and write rate cover both writes, since the claim belongs to the document.

        :returns: Whether the claim was taken over; ``None`` when gated off.
        :raises BetaClaimTakenError: When a holder that isn't gone has the claim.
        :raises BetaRateLimitError: When this pod's rate for (project, kind) is spent.
        :raises BetaCapError: When the document or its claim would pass a cap.
        :raises BetaValueTooLargeError: When a key or stored payload is too large.
        """
        project = _project(project_id)
        pair = _reverse_kinds(kind, project, reverse_kind)
        raw_key = _key(pair.source, key)
        _require_version(payload)
        target = payload.get(pair.key_field)
        if not isinstance(target, str):
            raise BetaStoreError(f"a {kind} payload names its {reverse_kind} in {pair.key_field}")
        raw_target = _key(pair.reverse, target)
        if not self._gate(project):
            return None
        workspace = current_workspace_id()
        self._take_write(workspace, project, kind, pair.source)
        now = int(self._clock())
        claim = {"v": 1, "project_id": project, CLAIM_OWNER_KEY: key}
        source_pk = _doc_pk(workspace, project, pair.source.code, raw_key)
        claim_pk = _doc_pk(workspace, WORKSPACE_SCOPE, pair.reverse.code, raw_target)

        def write(session: Session) -> Claimed:
            # Rows lock in the project-delete cleaner's order: the document, then its claim.
            current = _locked_payload(session, source_pk)
            held = _locked_payload(session, claim_pk)
            took_over = False
            if held is not None and _holder(held) != (project, key):
                if self._holds(session, workspace, pair, held, target):
                    raise BetaClaimTakenError(reverse_kind)
                took_over = True
            self._upsert(
                session, workspace, WORKSPACE_SCOPE, pair.reverse, raw_target, now, lambda _: claim
            )
            self._upsert(session, workspace, project, pair.source, raw_key, now, lambda _: payload)
            previous = (current or {}).get(pair.key_field)
            if previous != target:
                self._release(session, workspace, project, pair, previous, now)
            return Claimed(took_over)

        try:
            return self._write("put_doc_with_claim", write)
        except BetaCapError as exc:
            _logger.warning("Refused a beta document over its cap: %s", exc)
            raise

    def delete_with_reverse_doc(
        self, project_id: str, kind: str, key: str, *, reverse_kind: str
    ) -> dict[str, Any] | None:
        """Delete a project's *kind* document and, in the same transaction, the
        workspace-scope *reverse_kind* claim its payload names, while that claim still
        names this project.

        :returns: The deleted document's payload (``{}`` when it couldn't be read), or
            ``None`` when there was none or the gate is closed.
        """
        project = _project(project_id)
        pair = _reverse_kinds(kind, project, reverse_kind)
        raw_key = _key(pair.source, key)
        if not self._gate(project):
            return None
        workspace, now = current_workspace_id(), int(self._clock())

        def write(session: Session) -> dict[str, Any] | None:
            current = _locked_payload(
                session, _doc_pk(workspace, project, pair.source.code, raw_key)
            )
            if current is not None:
                self._delete_with_claim(session, workspace, project, pair, raw_key, current, now)
            return current

        return self._write("delete_doc_with_claim", write)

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
            Event(project, stream, row.day, row.id, payload, row.created_at)
            for row in page
            if (payload := _opened(row[2])) is not None
        ]
        next_cursor = f"{page[-1].day}:{page[-1].id}" if len(rows) > limit else None
        return Page(events, next_cursor)

    # ── Project delete ──────────────────────────────────────────────────────

    def delete_project(self, project_id: str) -> int:
        """Delete up to :data:`DELETE_BATCH` of a project's beta rows; returns how many.

        Not gated: it runs when the project is deleted. Events go first, then
        documents, with the counters last. Callers loop, pacing, until it returns 0.
        Run the kinds' cleaners (``omnigent.factory.beta.cleanup``) first.

        :raises BetaStoreError: For a reserved scope, which no project delete removes.
        """
        project, workspace = _project(project_id), current_workspace_id()
        if is_reserved_scope(project):
            raise BetaStoreError("a reserved scope isn't a project")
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

    def delete_with_reverse_docs(
        self, project_id: str, kind: str, *, reverse_kind: str, key_field: str
    ) -> int:
        """Delete up to :data:`DELETE_BATCH` of a project's *kind* documents, each with the
        workspace-scope *reverse_kind* document its payload's *key_field* names.

        Each batch is one transaction, so a reverse document never outlives the document
        that points at it. A reverse document goes only while its payload's
        ``project_id`` is this project's, so a claim another project has taken since
        stays. Not gated: it runs when the project is deleted.

        :returns: How many *kind* documents went; callers loop until it returns 0.
        """
        project, workspace = _project(project_id), current_workspace_id()
        pair = _Reverse(
            _doc_kind(kind, project), _doc_kind(reverse_kind, WORKSPACE_SCOPE), key_field
        )
        docs, now = SqlBetaFactoryDoc, int(self._clock())
        batch = (
            select(*_DOC_COLUMNS)
            .where(docs.workspace_id == workspace, docs.project_id == project)
            .where(docs.kind == pair.source.code)
            .order_by(docs.doc_key)
            .limit(DELETE_BATCH)
            .with_for_update()
        )

        def write(session: Session) -> int:
            rows = list(session.execute(batch))
            for row in rows:
                payload = _opened(row[1]) or {}
                self._delete_with_claim(
                    session, workspace, project, pair, row.doc_key, payload, now
                )
            return len(rows)

        return self._write("delete_docs_with_reverse", write)

    # ── Queue ───────────────────────────────────────────────────────────────

    def enqueue(
        self, queue: str, project_id: str, payload: dict[str, Any], *, delay_seconds: int = 0
    ) -> str | None:
        """Add a work item, due after *delay_seconds*; its id, or ``None`` when gated off.

        :raises BetaRateLimitError: When this pod's rate for (project, queue) is spent.
        :raises BetaValueTooLargeError: When the stored payload is too large.
        """
        project, spec = _project(project_id), _queue(queue)
        _require_version(payload)
        if not self._gate(project):
            return None
        workspace = current_workspace_id()
        bucket = ("queue", workspace, project, spec.code)
        if not self._limits.take(bucket, spec.writes_per_second, spec.burst, 1):
            raise BetaRateLimitError(
                f"too many {queue} items for this project",
                retry_after_seconds=_retry_after(spec.writes_per_second),
            )
        now, item_id = int(self._clock()), uuid.uuid4().hex

        def write(session: Session) -> None:
            session.add(
                SqlBetaFactoryQueue(
                    workspace_id=workspace,
                    queue=spec.code,
                    id=item_id,
                    project_id=project,
                    due_at=now + max(0, delay_seconds),
                    lease_until=None,
                    attempts=0,
                    payload=payload,
                    created_at=now,
                )
            )

        self._write("enqueue_work", write)
        return item_id

    def claim(self, queue: str, *, limit: int = CLAIM_MAX) -> list[QueueItem]:
        """Lease up to *limit* (at most :data:`CLAIM_MAX`) due items of *queue*, earliest first.

        A claim extends an item's ``due_at`` to the end of its lease, so it comes back
        if it isn't acked or retried in time. Claims run per workspace, through the due
        index. Items for projects whose gate is closed, or whose payload can't be
        read, are dropped; items past their attempts become dead letters.
        """
        spec, workspace, now = _queue(queue), current_workspace_id(), int(self._clock())
        table, until = SqlBetaFactoryQueue, now + spec.lease_seconds
        scope = (table.workspace_id == workspace, table.queue == spec.code)
        due = (
            select(
                table.id,
                table.project_id,
                table.attempts,
                _RAW_QUEUE_PAYLOAD,
                table.created_at,
            )
            .where(*scope, table.due_at <= now)
            .order_by(table.due_at, table.id)
            .limit(min(max(1, limit), CLAIM_MAX))
            .with_for_update(skip_locked=True)
        )

        def write(session: Session) -> list[Any]:
            rows = list(session.execute(due))
            if rows:
                session.execute(
                    update(table)
                    .where(*scope, table.id.in_([row.id for row in rows]))
                    .values(lease_until=until, due_at=until, attempts=table.attempts + 1)
                )
            return rows

        items, dropped = [], []
        for row in self._write("claim_work", write):
            payload = _opened(row[3])
            item = QueueItem(
                queue, row.id, row.project_id, payload or {}, row.attempts + 1, row.created_at
            )
            if payload is None or not self._gate(row.project_id):
                dropped.append(row.id)
            elif row.attempts >= spec.max_attempts:
                # Its last claim's lease ran out with no ack or retry.
                self._dead_letter(spec, replace(item, attempts=row.attempts))
            else:
                items.append(item)
        if dropped:
            self._drop(spec.code, dropped)
        return items

    def ack(self, item: QueueItem) -> bool:
        """Delete a finished item; whether it was still queued."""
        return self._drop(_queue(item.queue).code, [item.id]) > 0

    def retry(self, item: QueueItem) -> None:
        """Make a failed item due again after a doubling backoff, or a dead letter once
        it has used its attempts."""
        spec = _queue(item.queue)
        if item.attempts >= spec.max_attempts:
            self._dead_letter(spec, item)
            return
        workspace, now = current_workspace_id(), int(self._clock())
        delay = min(BACKOFF_MAX_SECONDS, spec.backoff_seconds * 2 ** max(0, item.attempts - 1))
        table = SqlBetaFactoryQueue
        pk = (table.workspace_id == workspace, table.queue == spec.code, table.id == item.id)

        def write(session: Session) -> None:
            session.execute(update(table).where(*pk).values(due_at=now + delay, lease_until=None))

        self._write("retry_work", write)

    # ── Worker leases ───────────────────────────────────────────────────────

    def acquire_lease(
        self, name: str, holder: str, seconds: int, *, state: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        """Take or renew the worker lease *name* for *seconds*.

        Not gated, like the retention work it serializes. The lease is a queue row in
        the workspace in scope, and it keeps the worker's saved state between runs.

        :param state: Replaces the saved state when given.
        :returns: The saved state when *holder* now holds the lease, else ``None``.
        """
        now, pk = int(self._clock()), _lease_pk(name)
        values = {"lease_until": now + seconds, "due_at": now + seconds}

        def write(session: Session) -> dict[str, Any] | None:
            found = session.execute(
                select(SqlBetaFactoryQueue.lease_until, _RAW_QUEUE_PAYLOAD)
                .where(*pk)
                .with_for_update()
            ).first()
            lease = (_opened(found[1]) if found is not None else None) or {}
            held = found is not None and found.lease_until is not None and found.lease_until > now
            if held and lease.get("holder") != holder:
                return None
            saved = lease.get("state", {}) if state is None else state
            payload = {"v": 1, "holder": holder, "state": saved}
            if found is not None:
                session.execute(
                    update(SqlBetaFactoryQueue).where(*pk).values(payload=payload, **values)
                )
                return saved
            session.add(
                SqlBetaFactoryQueue(
                    workspace_id=current_workspace_id(),
                    queue=LEASE_QUEUE_CODE,
                    id=_lease_id(name),
                    project_id=WORKSPACE_SCOPE,
                    attempts=0,
                    payload=payload,
                    created_at=now,
                    **values,
                )
            )
            return saved

        return self._write("acquire_worker_lease", write)

    def release_lease(self, name: str, holder: str) -> None:
        """Give up the worker lease *name* if *holder* holds it, keeping its saved state."""
        pk = _lease_pk(name)

        def write(session: Session) -> None:
            found = session.execute(
                select(_RAW_QUEUE_PAYLOAD).where(*pk).with_for_update()
            ).first()
            if found is not None and (_opened(found[0]) or {}).get("holder") == holder:
                session.execute(update(SqlBetaFactoryQueue).where(*pk).values(lease_until=None))

        self._write("release_worker_lease", write)

    # ── Retention ───────────────────────────────────────────────────────────

    def purge_steps(self) -> list[Callable[[], int]]:
        """The purge's steps; each call deletes up to :data:`DELETE_BATCH` expired rows.

        Expired documents first, then each stream's events past its TTL, then any
        event past the longest TTL. Each runs across workspaces over a purge index, so
        its lease must sit in one fixed workspace, ``DEFAULT_WORKSPACE_ID`` (0), for
        every pod to contend for it; :func:`~omnigent.factory.beta.workers.run_purge`
        takes it there. Not gated: retention runs while Factory is off.
        """
        streams = list(EVENT_STREAMS.values())
        longest = max([UNKNOWN_STREAM_TTL_DAYS, *(stream.ttl_days for stream in streams)])
        return [
            self._purge_documents,
            *(partial(self._purge_events, stream.code, stream.ttl_days) for stream in streams),
            partial(self._purge_events, None, longest),
        ]

    def _purge_documents(self) -> int:
        """Delete a batch of expired documents and move their counters down with them."""
        docs, now = SqlBetaFactoryDoc, int(self._clock())
        key = (docs.workspace_id, docs.project_id, docs.kind, docs.doc_key)
        batch = (
            select(*key)
            .where(docs.expires_day < day_of(now))
            .order_by(docs.expires_day, *key)
            .limit(DELETE_BATCH)
            .with_for_update(skip_locked=True)
        )

        def write(session: Session) -> int:
            rows = [tuple(row) for row in session.execute(batch)]
            if rows:
                session.execute(delete(docs).where(tuple_(*key).in_(rows)))
            per_project: defaultdict[tuple[int, str], Counter[int]] = defaultdict(Counter)
            for workspace, project, kind, _ in rows:
                per_project[(workspace, project)][kind] += 1
            for (workspace, project), kinds in sorted(per_project.items()):
                for code, count in sorted(kinds.items()):
                    kind_key = code.to_bytes(2, "big")
                    self._move_counter(session, workspace, project, kind_key, -count, None, now)
                total = -sum(kinds.values())
                self._move_counter(session, workspace, project, _TOTAL_KEY, total, None, now)
            return len(rows)

        return self._write("purge_documents", write)

    def _purge_events(self, stream: int | None, ttl_days: int) -> int:
        """Delete a batch of events older than *ttl_days*, of one stream or of any."""
        events = SqlBetaFactoryEvent
        key = (events.day, events.workspace_id, events.project_id, events.stream, events.id)
        batch = select(*key).prefix_with(_HINT, dialect="mysql")
        batch = batch.where(events.day < day_of(self._clock()) - ttl_days)
        if stream is not None:
            batch = batch.where(events.stream == stream)
        batch = batch.order_by(*key).limit(DELETE_BATCH)

        def write(session: Session) -> int:
            rows = [tuple(row) for row in session.execute(batch)]
            if not rows:
                return 0
            result = session.execute(delete(events).where(tuple_(*key).in_(rows)))
            return int(getattr(result, "rowcount", 0))

        return self._write("purge_events", write)

    def deleted_projects(
        self, after: list[Any] | None = None
    ) -> tuple[list[tuple[int, str]], list[Any] | None]:
        """A page of ``(workspace, project)`` pairs whose beta rows outlive their project.

        Walks documents, then events, one distinct (workspace, project) per primary-key
        seek, at most :data:`SWEEP_PAGE_MAX` per call, and checks the page against
        ``projects`` by primary key. Reserved scopes are never reported. Not gated.

        :param after: The cursor the previous page returned.
        :returns: The missing projects, and the next cursor, ``None`` once both tables
            are walked.
        """
        tables = (SqlBetaFactoryDoc, SqlBetaFactoryEvent)
        table_index = 0 if after is None else int(after[0])
        cursor = None if after is None else (tuple(after[1:]) or None)
        page: list[tuple[int, str]] = []
        missing: list[tuple[int, str]] = []
        with self._session("find_deleted_projects") as session:
            while len(page) < SWEEP_PAGE_MAX and table_index < len(tables):
                model = tables[table_index]
                columns = (model.workspace_id, model.project_id)
                stmt = select(*columns).prefix_with(_HINT, dialect="mysql")
                if cursor is not None:
                    stmt = stmt.where(keyset_after(self._engine.dialect.name, columns, cursor))
                row = session.execute(stmt.order_by(*columns).limit(1)).first()
                if row is None:
                    table_index, cursor = table_index + 1, None
                    continue
                cursor = (row.workspace_id, row.project_id)
                page.append(cursor)
            for workspace in sorted({workspace for workspace, _ in page}):
                ids = [
                    project
                    for owner, project in page
                    if owner == workspace and not is_reserved_scope(project)
                ]
                existing = select(SqlProject.id).where(
                    SqlProject.workspace_id == workspace, SqlProject.id.in_(ids)
                )
                found = set(session.execute(existing).scalars()) if ids else set()
                missing += [(workspace, project) for project in ids if project not in found]
        if table_index >= len(tables):
            return missing, None
        return missing, [table_index, *(cursor or ())]

    # ── Internals ───────────────────────────────────────────────────────────

    def _take_write(self, workspace: int, scope_id: str, kind: str, spec: DocKind) -> None:
        """Spend one of this pod's write tokens for (scope, kind).

        :raises BetaRateLimitError: When none is left.
        """
        bucket = ("doc", workspace, scope_id, spec.code)
        if not self._limits.take(bucket, spec.writes_per_second, spec.burst, 1):
            raise BetaRateLimitError(
                f"too many {kind} writes for this project or scope",
                retry_after_seconds=_retry_after(spec.writes_per_second),
            )

    @staticmethod
    def _holds(
        session: Session, workspace: int, pair: _Reverse, claim: dict[str, Any], target: str
    ) -> bool:
        """Whether *claim*'s holder isn't gone: its project still exists, and its document
        still names the claim's key, *target*."""
        project, key = _holder(claim)
        if not (
            isinstance(project, str)
            and _PROJECT_ID.matches(project)
            and isinstance(key, str)
            and pair.source.key.matches(key)
        ):
            return False
        exists = select(SqlProject.id).where(
            SqlProject.workspace_id == workspace, SqlProject.id == project
        )
        if session.execute(exists).first() is None:
            return False
        document = select(_RAW_DOC_PAYLOAD).where(
            *_doc_pk(workspace, project, pair.source.code, key.encode())
        )
        row = session.execute(document).first()
        return row is not None and (_opened(row[0]) or {}).get(pair.key_field) == target

    def _release(
        self, session: Session, workspace: int, project: str, pair: _Reverse, target: Any, now: int
    ) -> None:
        """Delete the claim *target* while it names *project*, freeing its place under the caps."""
        if not isinstance(target, str) or not pair.reverse.key.matches(target):
            return
        pk = _doc_pk(workspace, WORKSPACE_SCOPE, pair.reverse.code, target.encode())
        claim = _locked_payload(session, pk)
        if claim is not None and claim.get("project_id") == project:
            session.execute(delete(SqlBetaFactoryDoc).where(*pk))
            self._count(session, workspace, WORKSPACE_SCOPE, pair.reverse, -1, now)

    def _delete_with_claim(
        self,
        session: Session,
        workspace: int,
        project: str,
        pair: _Reverse,
        key: bytes,
        payload: dict[str, Any],
        now: int,
    ) -> None:
        """Delete one of *project*'s documents, with the claim its *payload* names."""
        self._release(session, workspace, project, pair, payload.get(pair.key_field), now)
        session.execute(
            delete(SqlBetaFactoryDoc).where(*_doc_pk(workspace, project, pair.source.code, key))
        )
        self._count(session, workspace, project, pair.source, -1, now)

    def _doc(self, project: str, kind: str, row: Any) -> Doc | None:
        payload = _opened(row[1])
        if payload is None:
            return None
        return Doc(project, kind, row.doc_key.decode(), payload, row.updated_at, row.expires_day)

    def _upsert(
        self,
        session: Session,
        workspace: int,
        project: str,
        spec: DocKind,
        key: bytes,
        now: int,
        make: Callable[[dict[str, Any] | None], dict[str, Any]],
    ) -> None:
        """Write *key*'s document as ``make(current payload or None)``, counting a new key."""
        pk = _doc_pk(workspace, project, spec.code, key)
        found = session.execute(
            select(type_coerce(SqlBetaFactoryDoc.payload, LargeBinary))
            .where(*pk)
            .with_for_update()
        ).first()
        payload = make(None if found is None else _opened(found[0]))
        _require_version(payload)
        expires = None if spec.ttl_days is None else day_of(now) + spec.ttl_days
        values = {"payload": payload, "updated_at": now, "expires_day": expires}
        if found is not None:
            session.execute(update(SqlBetaFactoryDoc).where(*pk).values(**values))
            return
        self._count(session, workspace, project, spec, 1, now)
        session.add(
            SqlBetaFactoryDoc(
                workspace_id=workspace, project_id=project, kind=spec.code, doc_key=key, **values
            )
        )

    def _count(
        self, session: Session, workspace: int, project: str, spec: DocKind, delta: int, now: int
    ) -> None:
        """Move the (project, kind) and project counters by *delta*, refusing to pass a cap.

        Every path that deletes documents moves these counters in its transaction, or
        capped kinds would fill up for good. Kind counters lock before the total.
        """
        kind_key = spec.code.to_bytes(2, "big")
        self._move_counter(session, workspace, project, kind_key, delta, spec.cap, now)
        self._move_counter(session, workspace, project, _TOTAL_KEY, delta, PROJECT_DOC_CAP, now)

    def _move_counter(
        self,
        session: Session,
        workspace: int,
        project: str,
        key: bytes,
        delta: int,
        cap: int | None,
        now: int,
    ) -> None:
        pk = _doc_pk(workspace, project, COUNTER_KIND_CODE, key)
        found = session.execute(
            select(SqlBetaFactoryDoc.payload).where(*pk).with_for_update()
        ).first()
        count = max(0, int(found.payload.get("n", 0)) if found is not None else 0) + delta
        if cap is not None and delta > 0 and count > cap:
            limit = "total" if key == _TOTAL_KEY else _limit_name(int.from_bytes(key, "big"))
            raise BetaCapError(limit, cap)
        values = {"payload": {"v": 1, "n": max(0, count)}, "updated_at": now}
        if found is not None:
            session.execute(update(SqlBetaFactoryDoc).where(*pk).values(**values))
            return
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

    def _drop(self, code: int, ids: list[str]) -> int:
        """Delete queue items of this workspace by id; returns how many."""
        table, workspace = SqlBetaFactoryQueue, current_workspace_id()

        def write(session: Session) -> int:
            result = session.execute(
                delete(table).where(
                    table.workspace_id == workspace, table.queue == code, table.id.in_(ids)
                )
            )
            return int(getattr(result, "rowcount", 0))

        return self._write("drop_work", write)

    def _dead_letter(self, spec: WorkQueue, item: QueueItem) -> None:
        """Replace an item that ran out of attempts with a dead-letter document. The
        item is dropped instead when its project's dead letters are full or it won't fit."""
        workspace, now = current_workspace_id(), int(self._clock())
        letter = {"v": 1, "queue": item.queue, "attempts": item.attempts, "item": item.payload}
        table, key = SqlBetaFactoryQueue, f"{spec.code}:{item.id}".encode()

        def write(session: Session) -> None:
            session.execute(
                delete(table).where(
                    table.workspace_id == workspace, table.queue == spec.code, table.id == item.id
                )
            )
            self._upsert(
                session, workspace, item.project_id, _DEAD_LETTERS, key, now, lambda _: letter
            )

        try:
            self._write("dead_letter_work", write)
        except (BetaCapError, BetaValueTooLargeError) as exc:
            _logger.warning(
                "Dropped beta work item %s of queue %s without a dead letter (%s)",
                item.id,
                item.queue,
                type(exc).__name__,
            )
            self._drop(spec.code, [item.id])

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
