"""Bounded storage for beta Factory features: keyed documents and day-bucketed events.

The beta contract ("Beta tables" in ``docs/DATABASE_BEST_PRACTICES.md``) applies:
data may be lost, payloads carry ``{"v": n}``, and reads skip rows they can't open.

- **Gate:** every call except the project-delete and retention ones asks the
  caller's gate first; when it's closed, reads return empty and writes are
  dropped, with no query.
- **Scopes and keys:** a kind's documents live only in its declared scope (a
  project, a user's own scope or the workspace's), and every key, written or read,
  must match its kind's opaque key format.
- **Pool:** the store uses the shared database engine and its connection settings.
- **Bounded queries:** every query names a primary-key prefix and has a limit.
- **Document caps:** exact, per (project, kind) and per project, kept in counter
  rows updated in the write's transaction.
- **Totals:** ``add_to_totals`` adds integers to documents in place, under row
  locks, and never writes over a total it can't read.
- **Event limits:** ``append_events`` is lossy. Each pod keeps a token bucket and a day count per
  (project, stream), and drops the excess. Counts are per pod and reset on restart,
  so with N pods a day can reach N times its cap.
- **Claims:** a workspace-wide claim (``DocKind.held_by``) and the project document
  that holds it are written and deleted in one transaction. A claim is taken over
  only once its holder is gone, and nothing is decided while the cipher is
  unavailable.
- **Retention:** ``omnigent.factory.beta.workers`` runs the purge and the
  deleted-project sweep here, in leased, paced batches. The sweep also renews each
  held claim's expiry and releases a claim whose holder is gone.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import secrets
import threading
import time
from collections import Counter, OrderedDict, defaultdict
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import partial
from itertools import batched
from typing import TYPE_CHECKING, Any, Generic, Literal, TypeVar, cast, overload

import zstandard
from sqlalchemy import (
    LargeBinary,
    Table,
    and_,
    bindparam,
    delete,
    or_,
    select,
    tuple_,
    type_coerce,
    update,
)
from sqlalchemy.exc import IntegrityError, SQLAlchemyError, StatementError
from sqlalchemy.orm import Session

from omnigent.db.account_authority import require_active_account
from omnigent.db.beta_factory_models import (
    BETA_FACTORY_DOC_KEY_MAX_BYTES,
    BETA_FACTORY_DOC_PAYLOAD_MAX_STORED_BYTES,
    BETA_FACTORY_EVENT_PAYLOAD_MAX_STORED_BYTES,
    BETA_FACTORY_QUEUE_PAYLOAD_MAX_STORED_BYTES,
    SqlBetaFactoryDoc,
    SqlBetaFactoryEvent,
    SqlBetaFactoryQueue,
)
from omnigent.db.db_models import (
    DEFAULT_WORKSPACE_ID,
    SqlPreference,
    SqlProject,
    current_workspace_id,
    workspace_scope,
)
from omnigent.db.envelope import (
    DEFAULT_ENVELOPE_DOMAIN,
    FACTORY_ENVELOPE_DOMAIN,
    EnvelopeCipherUnavailableError,
    EnvelopeDecodeError,
    EnvelopedJSON,
    EnvelopeSizeError,
    open_envelope,
    open_envelope_values,
    open_json_envelope_page,
    seal_envelopes,
)
from omnigent.db.keyset import keyset_after
from omnigent.db.preference_rows import (
    insert_preference_row_if_missing,
    upsert_preference_row,
)
from omnigent.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    run_write_transaction,
)
from omnigent.factory.background import ProjectFilter
from omnigent.factory.beta.acceptance import (
    ALLOWED_DELIVERY_TRANSITIONS,
    CONNECTION_BACKLOG_LIMIT,
    DELIVERY_RETENTION_DAYS,
    OPEN_DELIVERY_STATES,
    OVERLAP_SECONDS,
    PAGE_OCCURRENCE_LIMIT,
    PROJECT_BACKLOG_LIMIT,
    AcceptForwardedResult,
    AcceptPageResult,
    DeliveryBacklog,
    DeliveryReason,
    DeliveryState,
    DeliveryTarget,
    DisconnectConnectionDeliveriesResult,
    PendingDelivery,
    RecountDeliveryBacklogResult,
    TransitionDeliveryResult,
    WatcherCheckpoint,
    authority_lost,
    checkpoint_reason,
    delivery_key,
    forwarded_items_per_hour,
    rule_authority_digest,
)
from omnigent.factory.beta.kinds import (
    COUNTER_KIND_CODE,
    DOC_KINDS,
    EVENT_STREAMS,
    ID,
    LEASE_QUEUE_CODE,
    PROJECT_DOC_CAP,
    DocKind,
    EventStream,
    HeldBy,
    Scope,
    key_format,
)
from omnigent.factory.beta.kpi_models import parse_revision
from omnigent.factory.connectors.types import (
    CheckpointState,
    PageResult,
    SourceOccurrence,
    unseen_occurrences,
)
from omnigent.factory.managed_tasks import managed_task_run_allowed
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.util.uuid import InvalidUuidError, uuid_to_bytes

if TYPE_CHECKING:
    from omnigent.factory.beta.connection_rules import ConnectionRule

_logger = logging.getLogger(__name__)

#: Maximum admitted requests from one source project to one target in a rolling hour.
TICKET_INTAKES_PER_HOUR = 10

#: The workspace's own scope id, for documents no project owns.
WORKSPACE_SCOPE = "0" * 32
#: Each user's scope id is these 8 reserved bytes followed by 8 random bytes.
USER_SCOPE_PREFIX = "0" * 15 + "1"
#: Reserved scope ids start with one of these; a uuid4 project id never does.
RESERVED_SCOPE_PREFIXES = ("0" * 16, USER_SCOPE_PREFIX)
#: Largest page a read returns.
PAGE_MAX = 100
#: Most events one append writes.
APPEND_MAX = 50
#: Most totals one :meth:`SqlAlchemyBetaFactoryStore.add_to_totals` call changes.
ADD_MAX = 100
#: Most days one event read covers.
DAY_RANGE_MAX = 31
#: Most rows one project-delete call removes.
DELETE_BATCH = 200
#: Most buckets and day counts a pod keeps; the least recently used go first.
TRACKED_KEYS_MAX = 10_000
#: Events of streams no longer registered are purged after this many days.
UNKNOWN_STREAM_TTL_DAYS = 90
#: Retain an interrupted worker's resume state for at most this long without renewal.
WORKER_LEASE_RETENTION_SECONDS = 7 * 86_400
#: Most projects one deleted-project page checks.
SWEEP_PAGE_MAX = 100

# Each sweep seek reads one primary-key range entry.
SWEEP_SEEK_MAX_EXECUTION_MS = 1000

_HINT = "/*+ MAX_EXECUTION_TIME(1000) */"
#: Most keys one ``IN`` list looks up: one accepted page's worth.
_KEY_LOOKUP_BATCH = PAGE_OCCURRENCE_LIMIT
_TOTAL_KEY = b"total"
_USER_SCOPE_KEY = "factory_user_scope"
_RESERVED_SCOPE_TTL_DAYS = 30
_DAY_SECONDS = 86_400
# Damage is permanent; cipher outages propagate so callers can retry.
_UNREADABLE = (ValueError, zstandard.ZstdError, RecursionError)
_NOT_DECODED = object()


_ItemT = TypeVar("_ItemT")
_T = TypeVar("_T")


class BetaStoreError(ValueError):
    """A beta read or write the store refuses."""


class BetaUnreadableDocumentError(BetaStoreError):
    """A present document cannot be decoded safely."""


class BetaKpiDefinitionsUnreadableError(BetaStoreError):
    """An unreadable KPI head prevents a safe append."""


class BetaRevisionConflictError(BetaStoreError):
    """A revision changed since the caller read it."""


class BetaNotCalculatedError(BetaRevisionConflictError):
    """The merged-PR list has no finished snapshot; ``building`` says a build is underway."""

    def __init__(self, message: str, *, building: bool) -> None:
        super().__init__(message)
        self.building = building


class BetaRefreshBusyError(BetaRevisionConflictError):
    """Another refresh holds the project's merged-PR build lease."""


class _KpiHeadAdvanced(BetaRevisionConflictError):
    """A missing KPI head appeared; replay the transaction before choosing a revision."""


class BetaUnreadableCounterError(BetaStoreError):
    """A counter cannot be read, so its owner's write must roll back."""

    def __init__(self, workspace: int, project: str) -> None:
        super().__init__("a beta counter cannot be read")
        self.owner = (workspace, project)


@dataclass(frozen=True)
class PurgeBatch:
    """Rows deleted and candidates scanned by one bounded retention page."""

    deleted: int
    scanned: int
    cursor: list[Any] | None = None


@dataclass
class _DocumentPurgeState:
    excluded: set[tuple[int, str]] = field(default_factory=set)
    after: tuple[Any, ...] | None = None


def _purge_cursor(saved: Any) -> tuple[Any, ...] | None:
    """Decode a saved expiry-index key, restarting the walk if it is malformed."""
    if saved is None:
        return None
    valid = (
        isinstance(saved, list)
        and len(saved) == 5
        and type(saved[0]) is int
        and -(2**31) <= saved[0] < 2**31
        and type(saved[1]) is int
        and -(2**63) <= saved[1] < 2**63
        and isinstance(saved[2], str)
        and type(saved[3]) is int
        and -(2**15) <= saved[3] < 2**15
        and isinstance(saved[4], str)
        and len(saved[4]) <= BETA_FACTORY_DOC_KEY_MAX_BYTES * 2
    )
    if valid:
        try:
            project, key = uuid_to_bytes(saved[2]), bytes.fromhex(saved[4])
            if len(project) == 16 and len(saved[4]) == len(key) * 2:
                return (saved[0], saved[1], project.hex(), saved[3], key)
        except ValueError:
            pass
    _logger.warning("Restarting beta lease purge: cursor has an invalid shape")
    return None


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
    """Another document, which isn't known to be gone, holds the claim a write asked for.

    :param kind: The claim's kind.
    :param holder_project_id: The holding project, if the claim identifies it reliably.
    """

    def __init__(self, kind: str, holder_project_id: str | None = None) -> None:
        super().__init__(f"another document holds this {kind}")
        self.kind = kind
        self.holder_project_id = holder_project_id


@dataclass(frozen=True)
class Page(Generic[_ItemT]):
    """One keyset page; pass ``next_cursor`` back as ``after``, ``None`` on the last.

    ``unreadable`` counts the rows in the page that couldn't be read and were left out.
    Document pages also return all physical keys in ``raw_keys`` for reconciliation.
    """

    items: list[_ItemT]
    next_cursor: str | None = None
    unreadable: int = 0
    raw_keys: tuple[bytes, ...] = ()


@dataclass(frozen=True)
class Additions:
    """What one :meth:`SqlAlchemyBetaFactoryStore.add_to_totals` call did with each key.

    :param added: Keys whose totals now include their amounts, new documents included.
    :param unreadable: Keys whose documents couldn't be read. They were left as they
        were, and their amounts were dropped.
    :param refused: New keys past their kind's or the project's cap. Nothing was
        written for them.
    :param deferred: Keys past this pod's write rate. Nothing was written for them, so
        the caller may try them again later.
    """

    added: tuple[str, ...] = ()
    unreadable: tuple[str, ...] = ()
    refused: tuple[str, ...] = ()
    deferred: tuple[str, ...] = ()


@dataclass(frozen=True)
class WorkerLease:
    """The owner token and workspace of an acquired worker lease."""

    name: str
    holder: str
    workspace_id: int = DEFAULT_WORKSPACE_ID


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
    """What :meth:`SqlAlchemyBetaFactoryStore.put_with_claim` did with its claim.

    :param took_over: It replaced the claim of a holder that was gone.
    """

    took_over: bool


@dataclass(frozen=True)
class DocReservation:
    """Whether a document was created, already existed, or met a full marker prefix."""

    created: bool
    existing: dict[str, Any] | None = None
    full: str | None = None
    payload: dict[str, Any] | None = None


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


@dataclass(frozen=True)
class _Pair:
    """A workspace-wide claim kind, the project kind whose documents hold it, and the
    holder's payload field that names each claim's key."""

    holder: DocKind
    claim: DocKind
    key_field: str


def claim_kinds() -> list[str]:
    """The registry's claim kinds (those with ``held_by``), in name order."""
    return sorted(name for name, kind in DOC_KINDS.items() if kind.held_by is not None)


def held_claim(kind: str) -> str | None:
    """The claim kind *kind*'s documents hold, or None when they hold none."""
    claims = (claim for claim in claim_kinds() if _held_by(DOC_KINDS[claim]).kind == kind)
    return next(claims, None)


def paired_kinds() -> frozenset[str]:
    """Every claim kind and the kind that holds it.

    Only the paired writes change these documents, so neither a claim nor its holder
    is written or deleted without the other.
    """
    return frozenset(
        name for claim in claim_kinds() for name in (claim, _held_by(DOC_KINDS[claim]).kind)
    )


def _held_by(claim: DocKind) -> HeldBy:
    if claim.held_by is None:
        raise BetaStoreError(f"kind {claim.code} isn't a claim")
    return claim.held_by


def _refuse_paired(kind: str) -> None:
    """Refuse a plain write or delete of a claim or of the kind that holds it."""
    if kind in paired_kinds():
        raise BetaStoreError(
            f"{kind} documents are written and deleted only together with the documents "
            "they're paired with"
        )


def _pair(kind: str, project: str, claim_kind: str) -> _Pair:
    """*kind* under *project*, with the workspace-wide *claim_kind* its documents hold."""
    holder, claim = _doc_kind(kind, project), _doc_kind(claim_kind, WORKSPACE_SCOPE)
    if claim.held_by is None or claim.held_by.kind != kind:
        raise BetaStoreError(f"{claim_kind} documents aren't held by {kind} documents")
    return _Pair(holder, claim, claim.held_by.key_field)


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


def _past_prefix(prefix: str) -> bytes:
    """An upper bound for the keys that start with *prefix*: they all sort before it."""
    start = prefix.encode()
    # UTF-8 never holds 0xff, so bumping the last byte bounds the prefix.
    return start[:-1] + bytes([start[-1] + 1])


def _limit(limit: int) -> int:
    if limit < 1:
        raise BetaStoreError("limit must be positive")
    return min(limit, PAGE_MAX)


def _metadata_changed(current: dict[str, Any], expected: dict[str, Any] | None) -> bool:
    """Whether a locked document no longer holds the metadata its caller expected."""
    return expected is not None and any(
        current.get(name) != value for name, value in expected.items()
    )


def _require_version(payload: dict[str, Any]) -> None:
    if not isinstance(payload, dict) or type(payload.get("v")) is not int:
        raise BetaStoreError('a payload is a dict with an integer "v"')


def _payload(
    stored: bytes, *, domain: str = FACTORY_ENVELOPE_DOMAIN, max_decoded_bytes: int | None = None
) -> dict[str, Any]:
    """The versioned payload in *stored*; raises one of :data:`_UNREADABLE` if it has none."""
    payload = open_envelope(stored, domain=domain, max_decoded_bytes=max_decoded_bytes)
    _require_version(payload)
    return payload


def _opened(stored: bytes, *, domain: str = FACTORY_ENVELOPE_DOMAIN) -> dict[str, Any] | None:
    """The stored payload, or ``None`` when it isn't a readable versioned payload."""
    try:
        return _payload(stored, domain=domain)
    except _UNREADABLE:
        return None


def _readable(stored: bytes, *, max_decoded_bytes: int | None = None) -> dict[str, Any]:
    """The stored payload, or ``{}`` when it's damaged for good.

    :raises EnvelopeCipherUnavailableError: When it's encrypted and can't be opened now,
        so nothing is known about it yet.
    """
    try:
        return _payload(stored, max_decoded_bytes=max_decoded_bytes)
    except EnvelopeCipherUnavailableError:
        raise
    except _UNREADABLE:
        return {}


def _open_page(
    workspace: int,
    stored: Sequence[bytes],
    *,
    max_decoded_bytes: int | Sequence[int | None] | None = None,
) -> list[dict[str, Any] | None]:
    """Open a page of *workspace*'s stored payloads with one cipher call.

    :param max_decoded_bytes: The kind's decoded limit, or one per payload for a mixed page.
    :returns: Each payload in order, ``None`` for one that's damaged for good.
    :raises EnvelopeCipherUnavailableError: When the page can't be opened now, so
        nothing is known about any of it.
    """
    limits = (
        max_decoded_bytes
        if isinstance(max_decoded_bytes, Sequence)
        else [max_decoded_bytes] * len(stored)
    )
    columns = {
        limit: EnvelopedJSON(
            BETA_FACTORY_DOC_PAYLOAD_MAX_STORED_BYTES,
            domain=FACTORY_ENVELOPE_DOMAIN,
            max_decoded_bytes=limit,
        )
        for limit in set(limits)
    }
    opened = open_envelope_values(
        workspace, [(value, columns[limit]) for value, limit in zip(stored, limits, strict=True)]
    )
    return [value if isinstance(value, dict) else None for value in opened]


#: The payload field of a claim that names the document holding it, next to its ``project_id``.
CLAIM_HOLDER_KEY = "holder_key"
#: A claim's ``project_id``: a project's id in bare hex.
_PROJECT_ID = key_format(ID)


def _claim_holder(pair: _Pair, claim: dict[str, Any]) -> tuple[str, str] | None:
    """The project and document key *claim* names, or ``None`` when it can't be told.

    A claim that's damaged, malformed or of a version this code doesn't know may
    still be held. It's never taken over, renewed or released, only left to expire.
    """
    project, key = claim.get("project_id"), claim.get(CLAIM_HOLDER_KEY)
    if (
        type(claim.get("v")) is int
        and claim["v"] == 1
        and isinstance(project, str)
        and _PROJECT_ID.matches(project)
        and isinstance(key, str)
        and pair.holder.key.matches(key)
    ):
        return project, key
    return None


def cipher_unavailable(error: BaseException) -> bool:
    """Whether *error* means the cipher couldn't be reached, however the store wrapped it.

    A failed read of a counter arrives as :class:`BetaUnreadableCounterError`, and a
    failed encryption of a write as SQLAlchemy's ``StatementError``. Nothing was
    changed, so the same call works once the cipher is back.
    """
    if isinstance(error, StatementError):
        error = error.orig or error
    if isinstance(error, BetaUnreadableCounterError):
        error = error.__cause__ or error
    return isinstance(error, EnvelopeCipherUnavailableError)


def _log_skipped(error: Exception, project: str, row: str) -> None:
    # Log only the error's type, since its message can quote bytes of the payload.
    _logger.warning(
        "Skipped an unreadable beta row in workspace %d, project %s: %s (%s)",
        current_workspace_id(),
        project,
        row,
        type(error).__name__,
    )


def _log_cipher_unavailable(error: Exception, project: str, row: str) -> None:
    _logger.warning(
        "Left a beta row in place while the cipher is unavailable in workspace %d, "
        "project %s: %s (%s)",
        current_workspace_id(),
        project,
        row,
        type(error).__name__,
    )


def _counter_value(stored: bytes | None, workspace: int, project: str, key: bytes) -> int:
    """Read a counter without treating an unreadable value as zero."""
    try:
        payload = _payload(stored) if stored is not None else {"v": 1, "n": 0}
        return max(0, int(payload.get("n", 0)))
    except (*_UNREADABLE, EnvelopeCipherUnavailableError, TypeError, OverflowError) as error:
        _logger.warning(
            "Skipped an unreadable beta counter in workspace %d, project %s: %s (%s)",
            workspace,
            project,
            key.hex(),
            type(error).__name__,
        )
        raise BetaUnreadableCounterError(workspace, project) from error


def _opened_lease(stored: bytes) -> dict[str, Any] | None:
    lease = _opened(stored, domain=DEFAULT_ENVELOPE_DOMAIN)
    if (
        lease is None
        or lease["v"] != 1
        or not isinstance(lease.get("holder"), str)
        or not isinstance(lease.get("state"), dict)
    ):
        return None
    return lease


def _doc_pk(workspace: int, project: str, code: int, key: bytes) -> tuple[Any, ...]:
    return (
        SqlBetaFactoryDoc.workspace_id == workspace,
        SqlBetaFactoryDoc.project_id == project,
        SqlBetaFactoryDoc.kind == code,
        SqlBetaFactoryDoc.doc_key == key,
    )


_RAW_DOC_PAYLOAD = type_coerce(SqlBetaFactoryDoc.payload, LargeBinary)
#: Each document kind's decoded limit, by stored kind code.
DECODED_LIMITS = {kind.code: kind.max_decoded_bytes for kind in DOC_KINDS.values()}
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


def _locked_payload(
    session: Session, pk: tuple[Any, ...], *, lock: bool = True
) -> dict[str, Any] | None:
    """Lock a document's row, unless *lock* is false; its payload (``{}`` when damaged),
    or ``None`` when missing.

    :raises EnvelopeCipherUnavailableError: When the payload can't be opened now.
    """
    query = select(_RAW_DOC_PAYLOAD, SqlBetaFactoryDoc.kind).where(*pk)
    row = session.execute(query.with_for_update() if lock else query).first()
    return None if row is None else _readable(row[0], max_decoded_bytes=DECODED_LIMITS.get(row[1]))


class _DeliveryBacklogFull(Exception):
    """Roll back a refused page's whole transaction, even a newly initialized kind lock."""


class _WakeLimitReached(Exception):
    """Roll back a refused forward's whole transaction, as a full backlog does."""


@dataclass(frozen=True)
class _Acceptance:
    """What one accept step read and wrote, for its caller's records in the same transaction.

    :param rule: The current rule, read under its row lock.
    :param candidates: The occurrences the caller chose under the locks.
    :param keys: Each candidate's receipt key, by its identity.
    :param fresh: The unseen candidates, including any too large to keep.
    :param receipts: The receipts written.
    :param oversized: How many fresh candidates were too large for a receipt.
    :param stored_payloads: The stored receipts' payloads by key, when the caller read them.
    """

    workspace: int
    now: int
    rule: ConnectionRule
    candidates: Sequence[SourceOccurrence]
    keys: dict[tuple[str, ...], str]
    fresh: Sequence[SourceOccurrence]
    receipts: list[PendingDelivery]
    oversized: int
    stored_payloads: dict[str, dict[str, Any] | None] = field(default_factory=dict)


class _DeliveryStateMismatch(Exception):
    """Roll back even a newly initialized kind lock on a transition mismatch."""


def decoded_size_fits(kind: str, payload: dict[str, Any]) -> bool:
    """Whether *payload*'s JSON fits its kind's decoded limit, counted in UTF-8 bytes."""
    limit = DOC_KINDS[kind].max_decoded_bytes
    text = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    return limit is None or len(text.encode("utf-8")) <= limit


def require_decoded_limit(kind: str, payload: dict[str, Any], *, label: str) -> None:
    """Refuse *payload* when its kind's readers would treat it as damaged.

    :raises BetaStoreError: When its JSON is larger than the kind's decoded limit.
    """
    if not decoded_size_fits(kind, payload):
        raise BetaStoreError(f"{label} holds at most {DOC_KINDS[kind].max_decoded_bytes} bytes")


def _compare_locked(
    session: Session, pk: tuple[Any, ...], matches: Callable[[dict[str, Any]], bool] | None
) -> dict[str, Any] | None:
    """Lock a document's row; its payload when it's present, readable and *matches*,
    ``{}`` when it's damaged or doesn't match, or ``None`` when missing.

    :raises EnvelopeCipherUnavailableError: When the payload can't be opened now.
    """
    current = _locked_payload(session, pk)
    if current and matches is not None and not matches(current):
        return {}
    return current


def _read_record(read: Callable[[Any], _T], payload: Any, message: str) -> _T:
    """*payload* read by *read*, or :class:`BetaStoreError` with *message* if it can't be."""
    try:
        return read(payload)
    except (KeyError, TypeError, ValueError):
        raise BetaStoreError(message) from None


def _delivery_backlog(payload: dict[str, Any] | None, *, repair: bool = False) -> DeliveryBacklog:
    if payload is None:
        return DeliveryBacklog()
    read = partial(DeliveryBacklog.from_payload, repair=repair)
    return _read_record(read, payload, "Unreadable delivery backlog")


def _locked_delivery_backlog(
    session: Session, workspace: int, destination: str, *, repair: bool = False
) -> DeliveryBacklog:
    pk = _doc_pk(workspace, destination, DOC_KINDS["delivery_backlog"].code, b"backlog")
    return _delivery_backlog(_locked_payload(session, pk), repair=repair)


def _locked_rule(
    session: Session, workspace: int, project: str, connection_id: str, *, lock: bool = True
) -> tuple[Any, ...] | None:
    """Lock a connection's rule row in *project*, or only read it when *lock* is false; its
    primary key, or ``None`` when missing."""
    spec = DOC_KINDS["connection_rule"]
    pk = _doc_pk(workspace, project, spec.code, _key(spec, connection_id))
    query = select(SqlBetaFactoryDoc.updated_at).where(*pk)
    found = session.execute(query.with_for_update() if lock else query)
    return None if found.first() is None else pk


def _watcher_checkpoint(payload: dict[str, Any] | None) -> WatcherCheckpoint:
    if payload is None:
        return WatcherCheckpoint()
    return _read_record(WatcherCheckpoint.from_payload, payload, "Unreadable watcher checkpoint")


def _delivery_record(payload: dict[str, Any] | None) -> PendingDelivery:
    return _read_record(PendingDelivery.from_payload, payload, "Unreadable delivery record")


def _open_counts(records: Sequence[PendingDelivery]) -> Counter[str]:
    """Each connection's open receipts among *records*."""
    return Counter(
        record.connection_id for record in records if record.state in OPEN_DELIVERY_STATES
    )


def _stored_keys(
    session: Session,
    workspace: int,
    project: str,
    kind: int,
    keys: Collection[str],
    *,
    payloads: bool = False,
) -> dict[str, dict[str, Any] | None]:
    """Which of *keys* name a stored document of *kind* in *project*, read by key; with
    *payloads*, each with its payload (``{}`` when damaged), else ``None``."""
    return {
        row[0].decode(): _readable(row[1], max_decoded_bytes=DECODED_LIMITS.get(kind))
        if payloads
        else None
        for chunk in batched(keys, _KEY_LOOKUP_BATCH)
        for row in session.execute(
            select(SqlBetaFactoryDoc.doc_key, *([_RAW_DOC_PAYLOAD] if payloads else []))
            .prefix_with(_HINT, dialect="mysql")
            .with_hint(SqlBetaFactoryDoc, "FORCE INDEX (PRIMARY)", "mysql")
            .where(
                SqlBetaFactoryDoc.workspace_id == workspace,
                SqlBetaFactoryDoc.project_id == project,
                SqlBetaFactoryDoc.kind == kind,
                SqlBetaFactoryDoc.doc_key.in_([key.encode() for key in chunk]),
            )
            .limit(len(chunk))
        )
    }


class SqlAlchemyBetaFactoryStore:
    """Beta Factory documents and events, through the shared database engine.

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
        self._engine = get_or_create_engine(storage_location)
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
        self.project_sweep_cursor: list[Any] | None = None

    def close(self) -> None:
        """Leave the shared database engine open for other stores."""

    def now(self) -> float:
        """The store's clock, used for feature timestamps as well as expiry."""
        return self._clock()

    def get_user_scope(self, user_id: str | None) -> str | None:
        """Read the caller's stored scope, without creating one when it is missing.

        Callers pass only the authenticated user or an event's owner, after checking
        the project's opt-in. ``None`` uses the single-user preference namespace.
        The beta gate checks the account of the current request or hook, so a hook
        must run in the event owner's account scope before it calls this method.
        """
        if not self._gate(USER_SCOPE_PREFIX + "0" * 16):
            return None
        with self._session("get_user_scope") as session:
            scope = session.execute(
                select(SqlPreference.value).where(
                    SqlPreference.workspace_id == current_workspace_id(),
                    SqlPreference.user_id == (RESERVED_USER_LOCAL if user_id is None else user_id),
                    SqlPreference.key == _USER_SCOPE_KEY,
                )
            ).scalar_one_or_none()
        if isinstance(scope, str) and re.fullmatch(USER_SCOPE_PREFIX + r"[0-9a-f]{16}", scope):
            return scope
        return None

    def ensure_user_scope(self, user_id: str | None) -> str | None:
        """Return the caller's scope, creating it on their first write.

        Returns None while the beta gate is closed.

        Use :meth:`get_user_scope` for reads and check the project's opt-in first.
        The beta gate checks the account of the current request or hook, so a hook
        must run in the event owner's account scope before it calls this method.
        """
        scope = self.get_user_scope(user_id)
        if scope is not None:
            return scope
        if not self._gate(USER_SCOPE_PREFIX + "0" * 16):
            return None
        scope = USER_SCOPE_PREFIX + secrets.token_bytes(8).hex()

        def write(session: Session) -> str:
            require_active_account(session, user_id)
            preference_user = RESERVED_USER_LOCAL if user_id is None else user_id
            insert_preference_row_if_missing(
                session, user_id=preference_user, key=_USER_SCOPE_KEY, value=scope
            )
            saved = session.scalar(
                select(SqlPreference.value)
                .where(
                    SqlPreference.workspace_id == current_workspace_id(),
                    SqlPreference.user_id == preference_user,
                    SqlPreference.key == _USER_SCOPE_KEY,
                )
                .with_for_update()
            )
            if isinstance(saved, str) and re.fullmatch(USER_SCOPE_PREFIX + r"[0-9a-f]{16}", saved):
                return saved
            # Only a malformed existing preference is replaced, under the row lock.
            upsert_preference_row(
                session, user_id=preference_user, key=_USER_SCOPE_KEY, value=scope
            )
            return scope

        return self._write("create_user_scope", write)

    # ── Documents ───────────────────────────────────────────────────────────

    def put_doc(
        self,
        project_id: str,
        kind: str,
        key: str,
        payload: dict[str, Any],
        *,
        insert_only: bool = False,
        lease: WorkerLease | None = None,
        conflict_message: str | None = None,
    ) -> bool:
        """Write a document, replacing one with the same key; ``False`` when gated off.

        A new key counts toward its kind's cap and :data:`PROJECT_DOC_CAP`. A claim, or
        a kind that holds one, is refused; :meth:`put_with_claim` writes those.

        With ``insert_only``, an existing key is left untouched and returns False, or
        raises :class:`BetaRevisionConflictError` with *conflict_message*.
        A concurrent insert replays the transaction and checks the key again.
        A leased write raises if its project gate closes.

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
            if lease is not None:
                raise BetaStoreError("Factory is off for this project")
            return False
        workspace = current_workspace_id()
        self._take_write(workspace, project, kind, spec)
        now = int(self._clock())

        def write(session: Session) -> bool:
            self._assert_lease(session, lease)
            if (
                insert_only
                and session.execute(
                    select(SqlBetaFactoryDoc.updated_at)
                    .where(*_doc_pk(workspace, project, spec.code, raw_key))
                    .with_for_update()
                ).first()
                is not None
            ):
                if conflict_message is not None:
                    raise BetaRevisionConflictError(conflict_message)
                return False
            self._upsert(
                session, workspace, project, spec, raw_key, now, payload, insert_only=insert_only
            )
            return True

        try:
            return self._write("put_doc", write)
        except BetaCapError as exc:
            _logger.warning("Refused a beta document over its cap: %s", exc)
            raise

    # Delivery, invalidation, repair and disconnect removal belong here;
    # callers must use these operations rather than write states or counters directly.
    def accept_page(
        self, rule: ConnectionRule, task_id: str, page: PageResult
    ) -> AcceptPageResult:
        """Fence a watcher by its task, run state and fetched authority; retain receipts
        atomically before confirming its page. A page holds at most
        ``PAGE_OCCURRENCE_LIMIT`` occurrences; a larger one raises ``ValueError`` before
        any database work."""
        if len(page.occurrences) > PAGE_OCCURRENCE_LIMIT:
            raise ValueError(f"A page holds at most {PAGE_OCCURRENCE_LIMIT} occurrences")
        project = _project(rule.project_id)
        checkpoint_spec = _doc_kind("watcher_checkpoint", project)
        rule_key = _key(_doc_kind("connection_rule", project), rule.id)
        authority = rule_authority_digest(rule)
        checkpoint = WatcherCheckpoint()

        def window(session: Session, workspace: int) -> list[SourceOccurrence]:
            nonlocal checkpoint
            checkpoint = _watcher_checkpoint(
                _locked_payload(
                    session, _doc_pk(workspace, project, checkpoint_spec.code, rule_key)
                )
            )
            if checkpoint.authority_digest != authority:
                # Progress read under another source authority starts over.
                checkpoint = WatcherCheckpoint()
            low_water = checkpoint.low_water
            floor = None if low_water is None else low_water - OVERLAP_SECONDS
            return [
                occurrence
                for occurrence in page.occurrences
                if floor is None
                or occurrence.occurred_at is None
                or occurrence.occurred_at.timestamp() >= floor
            ]

        def confirm(session: Session, accepted: _Acceptance) -> AcceptPageResult:
            low_water, high_water = checkpoint.low_water, checkpoint.high_water
            for occurrence in accepted.fresh:
                if occurrence.occurred_at is not None:
                    occurred_at = occurrence.occurred_at.timestamp()
                    high_water = (
                        max(high_water, occurred_at) if high_water is not None else occurred_at
                    )
            cursor = page.confirmed_cursor(checkpoint.previous_cursor, durably_accepted=True)
            gap = checkpoint_reason(page.coverage_gap, gap=True)
            retry = checkpoint_reason(page.retry_reason)
            if cursor is CheckpointState.COMPLETE and not gap and not retry:
                low_water = high_water
            if gap is None and len(accepted.candidates) < len(page.occurrences):
                # Occurrences older than the re-read window were dropped unseen.
                gap = "late_occurrence"
            if gap is None and accepted.oversized:
                gap = "oversized_occurrence"
            self._put_delivery_doc(
                session,
                accepted.workspace,
                project,
                "watcher_checkpoint",
                rule_key,
                accepted.now,
                replace(
                    checkpoint,
                    cursor=None if isinstance(cursor, CheckpointState) else cursor,
                    complete=cursor is CheckpointState.COMPLETE,
                    low_water=low_water,
                    high_water=high_water,
                    coverage_gap=gap,
                    retry_reason=retry,
                    authority_digest=authority,
                ),
            )
            return AcceptPageResult(
                len(accepted.receipts),
                len(accepted.candidates) - len(accepted.fresh),
                len(page.occurrences) - len(accepted.candidates) + accepted.oversized,
                new_cursor=cursor,
                coverage_gap=gap,
                retry_reason=retry,
            )

        outcome = self._accept(
            rule,
            task_id,
            "accept_connection_page",
            window,
            confirm,
            also_writes=("watcher_checkpoint",),
        )
        if isinstance(outcome, AcceptPageResult):
            return outcome
        if outcome == "backlog_full":
            return AcceptPageResult(backlog_full=True, new_cursor=checkpoint.previous_cursor)
        return AcceptPageResult(stale=outcome == "stale", gated=outcome == "gated")

    def accept_forwarded(
        self,
        rule: ConnectionRule,
        task_id: str,
        occurrence: SourceOccurrence,
        *,
        target_session_id: str | None = None,
    ) -> AcceptForwardedResult:
        """Accept one occurrence its watcher forwards, through the same step as a page.

        A forwarded occurrence moves no checkpoint. One already accepted whose receipt is
        still pending under the same authority returns that receipt again, so a retried
        delivery keeps its key and its target.

        :param target_session_id: The session a new receipt's turn goes to.
        """

        def settle(_session: Session, accepted: _Acceptance) -> AcceptForwardedResult:
            if accepted.receipts:
                return AcceptForwardedResult(receipt=accepted.receipts[0])
            if accepted.oversized:
                return AcceptForwardedResult(dropped=True)
            stored = accepted.stored_payloads.get(accepted.keys[occurrence.identity])
            try:
                receipt = PendingDelivery.from_payload(stored) if stored else None
            except ValueError:
                receipt = None
            if (
                receipt is not None
                and receipt.state == "pending"
                and receipt.authority_digest == rule_authority_digest(accepted.rule)
            ):
                return AcceptForwardedResult(receipt=receipt)
            return AcceptForwardedResult(duplicate=True)

        outcome = self._accept(
            rule,
            task_id,
            "accept_forwarded_occurrence",
            lambda *_: [occurrence],
            settle,
            wake_limit=forwarded_items_per_hour(),
            target_session_id=target_session_id,
            read_stored=True,
        )
        if isinstance(outcome, AcceptForwardedResult):
            return outcome
        if outcome == "wake_limit":
            return AcceptForwardedResult(retry_after=3600 - int(self._clock()) % 3600)
        return AcceptForwardedResult(
            stale=outcome == "stale",
            gated=outcome == "gated",
            backlog_full=outcome == "backlog_full",
        )

    def _accept(
        self,
        rule: ConnectionRule,
        task_id: str,
        operation: str,
        candidates: Callable[[Session, int], Sequence[SourceOccurrence]],
        settle: Callable[[Session, _Acceptance], _T],
        *,
        also_writes: Sequence[str] = (),
        wake_limit: int | None = None,
        target_session_id: str | None = None,
        read_stored: bool = False,
    ) -> _T | Literal["stale", "gated", "backlog_full", "wake_limit"]:
        """The one accept step: fence the watcher by its task, run state and *rule*'s
        authority, then retain a receipt for each unseen occurrence atomically, within
        its destination's backlog limits.

        :param candidates: The occurrences to accept, chosen once the locks are held.
        :param settle: Writes the caller's own records in the same transaction.
        :param also_writes: Other kinds *settle* writes, each spending a write token.
        :param wake_limit: The most receipts that wake the destination's router in one
            clock hour, counted in its backlog; ``None`` for receipts that wake nothing.
        :param target_session_id: The session the new receipts' turns go to.
        :param read_stored: Read the stored receipts' payloads with their keys, for *settle*.
        """
        # The rules module imports the store, so its reader is imported on use.
        from omnigent.factory.beta.connection_rules import read_connection_rule

        project = _project(rule.project_id)
        if not self._gate(project):
            return "gated"
        workspace, now = current_workspace_id(), int(self._clock())
        rule_spec = _doc_kind("connection_rule", project)
        receipt_spec = DOC_KINDS["pending_delivery"]
        rule_key = _key(rule_spec, rule.id)
        authority = rule_authority_digest(rule)
        for kind in also_writes:
            self._take_write(workspace, project, kind, _doc_kind(kind, project))
        self._take_write(workspace, project, "pending_delivery", receipt_spec)

        def fences(stored: dict[str, Any]) -> bool:
            return (
                managed_task_run_allowed(stored, task_id)
                and rule_authority_digest(read_connection_rule(stored)) == authority
            )

        def write(session: Session) -> _T | Literal["stale", "gated"]:
            payload = _compare_locked(
                session, _doc_pk(workspace, project, rule_spec.code, rule_key), fences
            )
            if not payload:
                return "stale"
            current = read_connection_rule(payload)
            destination = _project(current.project_id)
            if not self._gate(destination):
                return "gated"
            # All receipt writers serialize on the destination kind before counting.
            self._lock_kind(session, workspace, destination, receipt_spec, now)
            chosen = candidates(session, workspace)
            backlog = _locked_delivery_backlog(session, workspace, destination)
            keys = {item.identity: delivery_key(current, item) for item in chosen}
            lookup = set(keys.values())
            stored_payloads = _stored_keys(
                session, workspace, destination, receipt_spec.code, lookup, payloads=read_stored
            )
            stored_keys = set(stored_payloads)
            fresh = unseen_occurrences(
                chosen,
                frozenset(identity for identity, key in keys.items() if key in stored_keys),
            )
            pending = [
                PendingDelivery(
                    dedup_key=keys[occurrence.identity],
                    connection_id=current.id,
                    authority_digest=authority,
                    principal_user_id=current.account_ref.principal_user_id,
                    provider=occurrence.provider,
                    provider_instance=occurrence.provider_instance,
                    item_id=occurrence.item_id,
                    event=occurrence.event,
                    occurrence_id=occurrence.occurrence_id,
                    occurred_at=(
                        occurrence.occurred_at.timestamp() if occurrence.occurred_at else None
                    ),
                    state="pending",
                    created_at=now,
                    target_session_id=target_session_id,
                )
                for occurrence in fresh
            ]
            # An occurrence too large for its receipt is dropped for good, as a coverage gap.
            fitting = [
                item
                for item in pending
                if decoded_size_fits("pending_delivery", item.to_payload())
            ]
            oversized, pending = len(pending) - len(fitting), fitting
            connection_count = backlog.by_connection.get(current.id, 0)
            try:
                if (
                    connection_count + len(pending) > CONNECTION_BACKLOG_LIMIT
                    or backlog.open + len(pending) > PROJECT_BACKLOG_LIMIT
                    # Until a destination is fed only by its own rules, they bound it.
                    or (
                        current.id not in backlog.project_by_connection
                        and len(backlog.project_by_connection) >= rule_spec.cap
                    )
                ):
                    raise _DeliveryBacklogFull
                # Read under the backlog's lock; an older clock counts in the stored hour.
                hour = max(int(self._clock()) // 3600, backlog.wake_hour or 0)
                woken = backlog.wakes_in(hour)
                if wake_limit is not None and woken + len(pending) > wake_limit:
                    raise _WakeLimitReached
                if pending:
                    # One counter move and one insert per page, not per receipt.
                    self._count(session, workspace, destination, receipt_spec, len(pending), now)
                    session.add_all(
                        SqlBetaFactoryDoc(
                            workspace_id=workspace,
                            project_id=destination,
                            kind=receipt_spec.code,
                            doc_key=receipt.dedup_key.encode(),
                            payload=receipt.to_payload(),
                            updated_at=now,
                        )
                        for receipt in pending
                    )
                if stored_keys:
                    # A terminal receipt re-read in the window stays as dedupe history.
                    kept = day_of(now) + DELIVERY_RETENTION_DAYS
                    session.execute(
                        update(SqlBetaFactoryDoc)
                        .with_hint("FORCE INDEX (PRIMARY)", dialect_name="mysql")
                        .where(
                            SqlBetaFactoryDoc.workspace_id == workspace,
                            SqlBetaFactoryDoc.project_id == destination,
                            SqlBetaFactoryDoc.kind == receipt_spec.code,
                            SqlBetaFactoryDoc.doc_key.in_([key.encode() for key in stored_keys]),
                            SqlBetaFactoryDoc.expires_day < kept,
                        )
                        .values(expires_day=kept)
                    )
                written = replace(
                    backlog.with_open_change(current.id, len(pending)),
                    # The connection registers only with an accepted occurrence.
                    project_by_connection={**backlog.project_by_connection, current.id: project},
                )
                if wake_limit is not None and pending:
                    written = replace(written, wake_hour=hour, wakes=woken + len(pending))
                self._put_delivery_doc(
                    session, workspace, destination, "delivery_backlog", b"backlog", now, written
                )
                return settle(
                    session,
                    _Acceptance(
                        workspace,
                        now,
                        current,
                        chosen,
                        keys,
                        fresh,
                        pending,
                        oversized,
                        stored_payloads,
                    ),
                )
            except BetaCapError as error:
                if error.limit == "pending_delivery":
                    raise _DeliveryBacklogFull from error
                raise

        try:
            return self._write_delivery(operation, write)
        except _DeliveryBacklogFull:
            return "backlog_full"
        except _WakeLimitReached:
            return "wake_limit"

    def transition_delivery(
        self,
        project_id: str,
        dedup_key: str,
        from_state: DeliveryState,
        to_state: DeliveryTarget,
        reason: DeliveryReason | None = None,
    ) -> TransitionDeliveryResult:
        """Transition atomically. Holding or delivering a receipt requires its connection's
        current authority to still match the receipt's, compared under the locks."""
        from omnigent.factory.beta.connection_rules import read_connection_rule

        destination = _project(project_id)
        spec = DOC_KINDS["pending_delivery"]
        backlog_spec = DOC_KINDS["delivery_backlog"]
        raw_key = _key(spec, dedup_key)
        if not self._gate(destination):
            return TransitionDeliveryResult(gated=True)
        if (from_state, to_state) not in ALLOWED_DELIVERY_TRANSITIONS or (
            to_state == "held" and reason is DeliveryReason.CONNECTION_CHANGED
        ):
            return TransitionDeliveryResult(invalid_transition=True)
        workspace, now = current_workspace_id(), int(self._clock())
        self._take_write(workspace, destination, "pending_delivery", spec)
        receipt_pk = _doc_pk(workspace, destination, spec.code, raw_key)
        backlog_pk = _doc_pk(workspace, destination, backlog_spec.code, b"backlog")
        recheck = to_state in {"held", "delivered"}

        def write(session: Session) -> TransitionDeliveryResult:
            owner: PendingDelivery | None = None
            source_project = destination
            rule_pk: tuple[Any, ...] | None = None
            if recheck:
                # Locate without locks, then lock the rule before the destination, as
                # accept_page does; its authority is compared once both are held.
                located = _locked_payload(session, receipt_pk, lock=False)
                if located is None:
                    raise _DeliveryStateMismatch
                owner = _delivery_record(located)
                sources = _delivery_backlog(
                    _locked_payload(session, backlog_pk, lock=False), repair=True
                ).project_by_connection
                source_project = _project(sources.get(owner.connection_id, destination))
                if not self._gate(source_project):
                    return TransitionDeliveryResult(gated=True)
                rule_pk = _locked_rule(session, workspace, source_project, owner.connection_id)
                if rule_pk is None:
                    raise _DeliveryStateMismatch
            self._lock_kind(session, workspace, destination, spec, now)
            payload = _compare_locked(
                session, receipt_pk, lambda stored: _delivery_record(stored).state == from_state
            )
            if not payload:
                raise _DeliveryStateMismatch
            current = _delivery_record(payload)
            backlog = _locked_delivery_backlog(session, workspace, destination)
            if rule_pk is not None:

                def authorizes(stored: dict[str, Any]) -> bool:
                    rule = read_connection_rule(stored)
                    return rule.desired_state == "active" and authority_lost(rule, current) is None

                if (
                    owner is None
                    or current.connection_id != owner.connection_id
                    or backlog.project_by_connection.get(current.connection_id, destination)
                    != source_project
                    or not _compare_locked(session, rule_pk, authorizes)
                ):
                    raise _DeliveryStateMismatch
            delta = int(to_state in OPEN_DELIVERY_STATES) - int(from_state in OPEN_DELIVERY_STATES)
            if delta:
                self._put_delivery_doc(
                    session,
                    workspace,
                    destination,
                    "delivery_backlog",
                    b"backlog",
                    now,
                    backlog.with_open_change(current.connection_id, delta),
                )
            self._write_delivery_state(
                session, workspace, destination, current, to_state, reason, now
            )
            return TransitionDeliveryResult(changed=True)

        try:
            return self._write_delivery("transition_delivery", write)
        except _DeliveryStateMismatch:
            return TransitionDeliveryResult(mismatch=True)

    def retarget_delivery(
        self, project_id: str, dedup_key: str, expected: str | None, target: str
    ) -> bool:
        """Point a pending receipt's turn at *target* while its recorded target is still
        *expected*; whether it now does. A caller moves it only before a first send, or
        after its target refused the turn for good, so no two sessions get the turn.
        """
        destination = _project(project_id)
        if not self._gate(destination):
            return False
        spec = DOC_KINDS["pending_delivery"]
        workspace, now = current_workspace_id(), int(self._clock())
        self._take_write(workspace, destination, "pending_delivery", spec)
        receipt_pk = _doc_pk(workspace, destination, spec.code, _key(spec, dedup_key))

        def matches(stored: dict[str, Any]) -> bool:
            record = _delivery_record(stored)
            return record.state == "pending" and record.target_session_id == expected

        def write(session: Session) -> bool:
            self._lock_kind(session, workspace, destination, spec, now)
            payload = _compare_locked(session, receipt_pk, matches)
            if not payload:
                return False
            moved = replace(_delivery_record(payload), target_session_id=target)
            self._write_delivery_state(
                session, workspace, destination, moved, "pending", None, now
            )
            return True

        return self._write_delivery("retarget_delivery", write)

    def recount_delivery_backlog(self, project_id: str) -> RecountDeliveryBacklogResult:
        """Repair only, never per poll: rebuild every destination count, reading its
        receipts a primary-key page at a time under the destination's receipt lock."""
        destination = _project(project_id)
        if not self._gate(destination):
            return RecountDeliveryBacklogResult(gated=True)
        workspace, now = current_workspace_id(), int(self._clock())
        spec = DOC_KINDS["pending_delivery"]
        self._take_write(workspace, destination, "delivery_backlog", DOC_KINDS["delivery_backlog"])

        def write(session: Session) -> RecountDeliveryBacklogResult:
            self._lock_kind(session, workspace, destination, spec, now)
            counts: Counter[str] = Counter()
            after = b""
            # The receipt cap fills at most cap // PAGE_MAX pages; one more reads the empty end.
            for _ in range(spec.cap // PAGE_MAX + 1):
                records, next_page = self._scan_delivery_records(
                    session, workspace, destination, after
                )
                counts.update(_open_counts(records))
                if next_page is None:
                    break
                after = next_page
            else:
                raise BetaStoreError("Delivery receipts exceed their cap")
            backlog = _locked_delivery_backlog(session, workspace, destination, repair=True)
            sources = self._live_delivery_registry(session, workspace, backlog)
            self._put_delivery_doc(
                session,
                workspace,
                destination,
                "delivery_backlog",
                b"backlog",
                now,
                backlog.recounted(counts, sources),
            )
            return RecountDeliveryBacklogResult(recounted=True)

        return self._write_delivery("recount_delivery_backlog", write)

    def disconnect_connection_deliveries(
        self, project_id: str, connection_id: str
    ) -> DisconnectConnectionDeliveriesResult:
        """Disconnect a connection whose rule is gone: cancel its open receipts, a page of
        receipts per transaction, and keep every receipt.

        Receipts are the destination's dedupe history while retained: a connection made again
        for the same source within DELIVERY_RETENTION_DAYS doesn't deliver an occurrence twice.
        After the purge, a re-granted rule starts from a fresh checkpoint and may deliver again
        what the provider still serves; the Lead checks for an existing ticket first. While the
        rule exists nothing is written. Each page takes its cancellations off the connection's
        open count. Once no count is left, the last page removes only this connection from the
        backlog's registry. A count left is a receipt accepted behind the cursor, so the call
        reports incomplete and a later call scans again.
        """
        destination = _project(project_id)
        _key(DOC_KINDS["connection_rule"], connection_id)
        if not self._gate(destination):
            return DisconnectConnectionDeliveriesResult(gated=True)
        workspace, now = current_workspace_id(), int(self._clock())
        spec = DOC_KINDS["pending_delivery"]
        self._take_write(workspace, destination, "pending_delivery", spec)
        backlog_pk = _doc_pk(
            workspace, destination, DOC_KINDS["delivery_backlog"].code, b"backlog"
        )
        start = b""

        def write(session: Session) -> tuple[int, bytes | None, bool] | None:
            registry = _delivery_backlog(
                _locked_payload(session, backlog_pk, lock=False), repair=True
            )
            source = _project(registry.project_by_connection.get(connection_id, destination))
            # Lock the rule before the destination, as accept_page does.
            if _locked_rule(session, workspace, source, connection_id) is not None:
                return None
            self._lock_kind(session, workspace, destination, spec, now)
            # PostgreSQL doesn't lock a missing row, so a rule recreated and accepted before the
            # kind lock is found only by reading it again. A plain read keeps the lock order.
            if _locked_rule(session, workspace, source, connection_id, lock=False) is not None:
                return None
            # A locking read: the plain registry read above fixed a MySQL snapshot before
            # the locks, and a plain scan would miss receipts an accept committed meanwhile.
            records, next_page = self._scan_delivery_records(
                session, workspace, destination, start, lock=True
            )
            backlog = _locked_delivery_backlog(session, workspace, destination, repair=True)
            invalidated = _open_counts(records)[connection_id]
            for record in records:
                if record.connection_id == connection_id and record.state in OPEN_DELIVERY_STATES:
                    self._write_delivery_state(
                        session,
                        workspace,
                        destination,
                        record,
                        "invalidated",
                        DeliveryReason.ACCESS_UNAVAILABLE,
                        now,
                    )
            backlog = backlog.with_open_change(connection_id, -invalidated)
            # The connection keeps its registry entry while it has a count, so a stop between
            # pages, or a receipt accepted behind the cursor, leaves counts that match.
            finished = next_page is None and connection_id not in backlog.by_connection
            if finished:
                others = {
                    connection: project
                    for connection, project in backlog.project_by_connection.items()
                    if connection != connection_id
                }
                backlog = replace(backlog, project_by_connection=others)
            self._put_delivery_doc(
                session,
                workspace,
                destination,
                "delivery_backlog",
                b"backlog",
                now,
                backlog,
            )
            return invalidated, next_page, finished

        invalidated = 0
        while True:
            batch = self._write_delivery("disconnect_connection_deliveries", write)
            if batch is None:
                return DisconnectConnectionDeliveriesResult(
                    rule_present=True, invalidated=invalidated
                )
            count, next_page, finished = batch
            invalidated += count
            if finished:
                return DisconnectConnectionDeliveriesResult(
                    disconnected=True, invalidated=invalidated
                )
            if next_page is None:
                return DisconnectConnectionDeliveriesResult(
                    incomplete=True, invalidated=invalidated
                )
            start = next_page
            if not self._gate(destination):
                return DisconnectConnectionDeliveriesResult(gated=True, invalidated=invalidated)

    def _scan_delivery_records(
        self,
        session: Session,
        workspace: int,
        destination: str,
        after: bytes = b"",
        *,
        lock: bool = False,
    ) -> tuple[list[PendingDelivery], bytes | None]:
        """A primary-key page of *destination*'s receipts after *after*, and the key the next
        page starts after, ``None`` on the last page; *lock* reads them ``FOR UPDATE``."""
        spec = DOC_KINDS["pending_delivery"]
        query = (
            select(SqlBetaFactoryDoc.doc_key, _RAW_DOC_PAYLOAD)
            .prefix_with(_HINT, dialect="mysql")
            .with_hint(SqlBetaFactoryDoc, "FORCE INDEX (PRIMARY)", "mysql")
            .where(
                SqlBetaFactoryDoc.workspace_id == workspace,
                SqlBetaFactoryDoc.project_id == destination,
                SqlBetaFactoryDoc.kind == spec.code,
                keyset_after(self._engine.dialect.name, (SqlBetaFactoryDoc.doc_key,), (after,)),
            )
            .order_by(SqlBetaFactoryDoc.doc_key)
            .limit(PAGE_MAX)
        )
        rows = session.execute(query.with_for_update() if lock else query).all()
        stored = [row[1] for row in rows]
        payloads = _open_page(workspace, stored, max_decoded_bytes=spec.max_decoded_bytes)
        last = rows[-1][0] if len(rows) == PAGE_MAX else None
        return [_delivery_record(payload) for payload in payloads], last

    @staticmethod
    def _live_delivery_registry(
        session: Session, workspace: int, backlog: DeliveryBacklog
    ) -> dict[str, str]:
        sources = backlog.project_by_connection
        grouped: dict[str, list[str]] = defaultdict(list)
        for connection_id, project in sources.items():
            grouped[project].append(connection_id)
        live = set()
        for project, connection_ids in grouped.items():
            live.update(
                _stored_keys(
                    session, workspace, project, DOC_KINDS["connection_rule"].code, connection_ids
                )
            )
        return {key: value for key, value in sources.items() if key in live}

    def _write_delivery_state(
        self,
        session: Session,
        workspace: int,
        destination: str,
        current: PendingDelivery,
        to_state: DeliveryState,
        reason: DeliveryReason | None,
        now: int,
    ) -> PendingDelivery:
        try:
            changed = replace(current, state=to_state, reason=reason)
        except ValueError:
            raise BetaStoreError("Invalid delivery transition reason") from None
        self._put_delivery_doc(
            session,
            workspace,
            destination,
            "pending_delivery",
            current.dedup_key.encode(),
            now,
            changed,
            exists=True,
            # A terminal receipt stays as dedupe history until the purge deletes it.
            ttl_days=None if to_state in OPEN_DELIVERY_STATES else DELIVERY_RETENTION_DAYS,
        )
        return changed

    def _put_delivery_doc(
        self,
        session: Session,
        workspace: int,
        project: str,
        kind: str,
        key: bytes,
        now: int,
        record: PendingDelivery | DeliveryBacklog | WatcherCheckpoint,
        *,
        exists: bool | None = None,
        ttl_days: int | None = None,
    ) -> None:
        """Write a delivery record no larger than its kind's readers accept, expiring
        *ttl_days* from now; ``None`` uses its kind's time to live."""
        payload = record.to_payload()
        require_decoded_limit(kind, payload, label=f"A {kind} document")
        self._upsert(
            session,
            workspace,
            project,
            DOC_KINDS[kind],
            key,
            now,
            payload,
            exists=exists,
            ttl_days=ttl_days,
        )

    def _write_delivery(self, operation: str, callback: Callable[[Session], _T]) -> _T:
        try:
            return self._write(operation, callback)
        except BetaValueTooLargeError:
            raise BetaValueTooLargeError("Unable to persist delivery data") from None
        except SQLAlchemyError:
            raise BetaStoreError("Unable to persist delivery data") from None

    def append_kpi_revision(
        self,
        project_id: str,
        head_key: str,
        payload: dict[str, Any],
        *,
        base_revision: int | None = None,
        replace_unreadable: bool = False,
    ) -> dict[str, Any] | None:
        """Append a KPI revision and advance its head in one transaction.

        Lock the head before choosing the revision. A race to create the first head
        retries the transaction, including the optional base revision check. Caps,
        malformed heads and failed writes leave both documents unchanged.
        """
        project = _project(project_id)
        head_spec = _doc_kind("kpi_head", project)
        head_raw = _key(head_spec, head_key)
        kind = "kpi_rev" if head_key == "project" else "role_kpi_rev"
        spec = _doc_kind(kind, project)
        _require_version(payload)
        if base_revision is not None and (type(base_revision) is not int or base_revision < 0):
            raise BetaStoreError("base_revision must be a non-negative integer")
        if type(replace_unreadable) is not bool or (replace_unreadable and base_revision is None):
            raise BetaStoreError("Replacing unreadable KPIs requires an explicit base_revision")
        if not self._gate(project):
            return None
        workspace, now = current_workspace_id(), int(self._clock())
        for name, item in ((kind, spec), ("kpi_head", head_spec)):
            self._take_write(workspace, project, name, item)

        def write(session: Session) -> dict[str, Any]:
            row = session.execute(
                select(*_DOC_COLUMNS)
                .where(*_doc_pk(workspace, project, head_spec.code, head_raw))
                .with_for_update()
            ).first()
            revision = 0
            if row is not None:
                doc = self._doc(project, "kpi_head", row)
                if (
                    doc is None
                    or type(doc.payload.get("v")) is not int
                    or doc.payload["v"] != 1
                    or type(doc.payload.get("revision")) is not int
                    or not 1 <= doc.payload["revision"] < 10**18
                ):
                    raise BetaKpiDefinitionsUnreadableError("The KPI head cannot be read safely")
                revision = doc.payload["revision"]
            if base_revision is not None and base_revision != revision:
                raise BetaRevisionConflictError("The KPIs changed; read them before saving again")
            if revision:
                current_key = str(revision) if kind == "kpi_rev" else f"{head_key}:{revision}"
                current_row = session.execute(
                    select(*_DOC_COLUMNS).where(
                        *_doc_pk(workspace, project, spec.code, _key(spec, current_key))
                    )
                ).first()
                current_doc = (
                    self._doc(project, kind, current_row) if current_row is not None else None
                )
                if parse_revision(
                    current_doc.payload if current_doc is not None else None, revision
                ) is None and not (replace_unreadable and base_revision == revision):
                    raise BetaRevisionConflictError(
                        "The current KPI definitions cannot be read; set replace_unreadable=true "
                        "with base_revision equal to the current revision to replace them"
                    )
            revision += 1
            key = str(revision) if kind == "kpi_rev" else f"{head_key}:{revision}"
            raw = _key(spec, key)
            if (
                session.execute(
                    select(SqlBetaFactoryDoc.updated_at).where(
                        *_doc_pk(workspace, project, spec.code, raw)
                    )
                ).first()
                is not None
            ):
                if (
                    row is None
                    and session.execute(
                        select(SqlBetaFactoryDoc.updated_at)
                        .where(*_doc_pk(workspace, project, head_spec.code, head_raw))
                        .with_for_update()
                    ).first()
                    is not None
                ):
                    raise _KpiHeadAdvanced("The KPIs changed; read them before saving again")
                raise BetaStoreError("The next KPI revision already exists")
            saved = {**payload, "revision": revision, "created_at": now}
            self._upsert(session, workspace, project, spec, raw, now, saved, insert_only=True)
            self._upsert(
                session,
                workspace,
                project,
                head_spec,
                head_raw,
                now,
                {"v": 1, "revision": revision},
                exists=row is not None,
            )
            return saved

        return self._write("append_kpi_revision", write)

    def get_doc(
        self, project_id: str, kind: str, key: str, *, require_readable: bool = False
    ) -> Doc | None:
        """The document, or ``None`` when missing, permanently damaged or gated off.

        :param require_readable: Refuse a present damaged document instead of returning ``None``.
        :raises EnvelopeCipherUnavailableError: A temporary cipher outage prevents the read.
        """
        project = _project(project_id)
        spec = _doc_kind(kind, project)
        _key(spec, key)
        if not self._gate(project):
            return None
        return self.get_doc_after_gate(project, kind, key, require_readable=require_readable)

    def get_doc_after_gate(
        self, project_id: str, kind: str, key: str, *, require_readable: bool = False
    ) -> Doc | None:
        """Read one primary key after the caller has freshly checked availability.

        Forwarding checks core opt-in before these reads and resolves the router
        afterwards, so it must not enter the cached gate's identity lookup here.
        """
        project = _project(project_id)
        spec = _doc_kind(kind, project)
        raw_key = _key(spec, key)
        stmt = select(*_DOC_COLUMNS).where(
            *_doc_pk(current_workspace_id(), project, spec.code, raw_key)
        )
        with self._session("select_doc") as session:
            row = session.execute(stmt).first()
        doc = self._doc(project, kind, row) if row is not None else None
        if row is not None and doc is None and require_readable:
            raise BetaUnreadableDocumentError("The document cannot be read safely")
        return doc

    def get_docs(self, project_id: str, kind: str, keys: Sequence[str]) -> dict[str, Doc]:
        """Read at most one page of exact keys in one query and cipher call.

        Missing and permanently damaged documents are omitted. A temporary
        cipher outage raises, just as it does for :meth:`get_doc`.
        """
        return {doc.key: doc for doc in self.get_docs_page(project_id, kind, keys).items}

    def get_docs_page(self, project_id: str, kind: str, keys: Sequence[str]) -> Page[Doc]:
        """Read exact keys in one query and cipher call, counting present damaged rows.

        Missing keys are absent from both ``items`` and ``raw_keys``. Cipher outages raise.
        """
        project = _project(project_id)
        spec = _doc_kind(kind, project)
        if len(keys) > PAGE_MAX:
            raise BetaStoreError(f"At most {PAGE_MAX} document keys may be read together")
        raw_keys = list(dict.fromkeys(_key(spec, key) for key in keys))
        if not raw_keys or not self._gate(project):
            return Page([])
        workspace = current_workspace_id()
        stmt = (
            select(*_DOC_COLUMNS)
            .prefix_with(_HINT, dialect="mysql")
            .with_hint(SqlBetaFactoryDoc, "FORCE INDEX (PRIMARY)", "mysql")
            .where(
                SqlBetaFactoryDoc.workspace_id == workspace,
                SqlBetaFactoryDoc.project_id == project,
                SqlBetaFactoryDoc.kind == spec.code,
                SqlBetaFactoryDoc.doc_key.in_(raw_keys),
            )
            .limit(len(raw_keys))
        )
        with self._session("get_docs") as session:
            rows = list(session.execute(stmt))
        payloads = _open_page(
            workspace, [row[1] for row in rows], max_decoded_bytes=spec.max_decoded_bytes
        )
        docs = [
            doc
            for row, payload in zip(rows, payloads, strict=True)
            if (doc := self._doc(project, kind, row, payload)) is not None
        ]
        return Page(
            docs,
            unreadable=len(rows) - len(docs),
            raw_keys=tuple(row.doc_key for row in rows),
        )

    def list_docs(
        self,
        project_id: str,
        kind: str,
        *,
        prefix: str = "",
        first_prefix: str = "",
        last_prefix: str = "",
        after: str | None = None,
        limit: int = 50,
        require_enabled: bool = False,
    ) -> Page[Doc]:
        """A kind's documents in key order, optionally only keys starting with *prefix*.

        *first_prefix* and *last_prefix* list a range of keys: every key from the first
        one that starts with *first_prefix* through the last one that starts with
        *last_prefix*. Leave either out to leave that end of the range open. However
        many prefixes the range spans, each page is one read of a primary-key range.
        With *require_enabled*, a closed gate raises instead of returning an empty page.
        """
        project, limit = _project(project_id), _limit(limit)
        _doc_kind(kind, project)
        if not all(_KEY_PREFIX.fullmatch(text) for text in (prefix, first_prefix, last_prefix)):
            raise BetaStoreError("a key prefix holds only characters keys may hold")
        if not self._gate(project):
            if require_enabled:
                raise BetaStoreError("Factory is off for this project")
            return Page([])
        return self.list_docs_after_gate(
            project,
            kind,
            prefix=prefix,
            first_prefix=first_prefix,
            last_prefix=last_prefix,
            after=after,
            limit=limit,
        )

    def list_docs_after_gate(
        self,
        project_id: str,
        kind: str,
        *,
        prefix: str = "",
        first_prefix: str = "",
        last_prefix: str = "",
        after: str | None = None,
        limit: int = 50,
    ) -> Page[Doc]:
        """Read a bounded document page after a caller has checked access or deletion."""
        project, limit = _project(project_id), _limit(limit)
        spec = _doc_kind(kind, project)
        if not all(_KEY_PREFIX.fullmatch(text) for text in (prefix, first_prefix, last_prefix)):
            raise BetaStoreError("a key prefix holds only characters keys may hold")
        key = SqlBetaFactoryDoc.doc_key
        stmt = (
            select(*_DOC_COLUMNS)
            .prefix_with(_HINT, dialect="mysql")
            # MySQL could otherwise read the kind's documents through the index by age
            # and sort them, instead of reading only the key range in key order.
            .with_hint(SqlBetaFactoryDoc, "FORCE INDEX (PRIMARY)", "mysql")
            .where(
                SqlBetaFactoryDoc.workspace_id == current_workspace_id(),
                SqlBetaFactoryDoc.project_id == project,
                SqlBetaFactoryDoc.kind == spec.code,
            )
        )
        if prefix:
            stmt = stmt.where(key >= prefix.encode(), key < _past_prefix(prefix))
        if first_prefix:
            stmt = stmt.where(key >= first_prefix.encode())
        if last_prefix:
            stmt = stmt.where(key < _past_prefix(last_prefix))
        if after is not None:
            try:
                stmt = stmt.where(key > bytes.fromhex(after))
            except ValueError as exc:
                raise BetaStoreError("malformed cursor") from exc
        with self._session("list_docs") as session:
            rows = list(session.execute(stmt.order_by(key).limit(limit + 1)))
        page = rows[:limit]
        payloads = open_json_envelope_page(
            current_workspace_id(),
            [row[1] for row in page],
            max_stored_bytes=BETA_FACTORY_DOC_PAYLOAD_MAX_STORED_BYTES,
            domain=FACTORY_ENVELOPE_DOMAIN,
            max_decoded_bytes=spec.max_decoded_bytes,
        )
        docs = [
            doc
            for row, payload in zip(page, payloads, strict=True)
            if (doc := self._doc(project, kind, row, payload)) is not None
        ]
        next_cursor = page[-1].doc_key.hex() if len(rows) > limit else None
        return Page(
            docs,
            next_cursor,
            unreadable=len(page) - len(docs),
            raw_keys=tuple(row.doc_key for row in page),
        )

    def delete_doc(self, project_id: str, kind: str, key: str) -> bool:
        """Delete a document, freeing its place under the caps. A claim, or a kind that
        holds one, is refused; :meth:`delete_with_claim` deletes those.

        :returns: Whether it existed; ``False`` when gated off.
        """
        project = _project(project_id)
        spec = _doc_kind(kind, project)
        _refuse_paired(kind)
        return self._delete_doc(project, spec, _key(spec, key))

    def delete_doc_by_raw_key(
        self, project_id: str, kind: str, key: bytes, *, lease: WorkerLease | None = None
    ) -> bool:
        """Delete a physical key from ``list_docs``, including one that cannot be decoded."""
        project = _project(project_id)
        spec = _doc_kind(kind, project)
        _refuse_paired(kind)
        if not isinstance(key, bytes) or len(key) > BETA_FACTORY_DOC_KEY_MAX_BYTES:
            raise BetaStoreError(
                "a physical document key must be bytes no longer than "
                f"{BETA_FACTORY_DOC_KEY_MAX_BYTES} bytes"
            )
        return self._delete_doc(project, spec, key, lease=lease)

    def _delete_doc(
        self, project: str, spec: DocKind, raw_key: bytes, *, lease: WorkerLease | None = None
    ) -> bool:
        if not self._gate(project):
            if lease is not None:
                raise BetaStoreError("Factory is off for this project")
            return False
        workspace = current_workspace_id()
        pk = _doc_pk(workspace, project, spec.code, raw_key)
        now = int(self._clock())

        def write(session: Session) -> bool:
            self._assert_lease(session, lease)
            found = select(SqlBetaFactoryDoc.updated_at).where(*pk).with_for_update()
            if session.execute(found).first() is None:
                return False
            session.execute(delete(SqlBetaFactoryDoc).where(*pk))
            self._count(session, workspace, project, spec, -1, now)
            return True

        return self._write("delete_doc", write)

    def reserve_doc(
        self,
        project_id: str,
        kind: str,
        key: str,
        payload: dict[str, Any],
        *,
        marker: str,
        limits: Sequence[tuple[str, int]],
        reopen: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
    ) -> DocReservation | None:
        """Reserve a new key and its marker atomically, under the kind counter's lock.

        An existing key returns its payload without writing. Each ``(prefix, most)``
        limit counts marker keys only, bounded to ``most + 1`` rows. A full prefix
        returns without writing either document. Both new documents count toward
        the normal caps and expire under the kind's TTL. A closed gate returns None.
        ``reopen`` may return a replacement payload for an existing key, keeping its
        expiry and reusing its marker. It must have no effects and may run again on retry.
        """
        project = _project(project_id)
        spec = _doc_kind(kind, project)
        raw_key, raw_marker = _key(spec, key), _key(spec, marker)
        _refuse_paired(kind)
        _require_version(payload)
        if raw_key == raw_marker:
            raise BetaStoreError("a reservation's marker needs a key of its own")
        for prefix, most in limits:
            if not prefix or not _KEY_PREFIX.fullmatch(prefix) or not marker.startswith(prefix):
                raise BetaStoreError("each limit counts a prefix of the marker's key")
            if type(most) is not int or not 0 < most <= PAGE_MAX:
                raise BetaStoreError(f"a limit allows from 1 to {PAGE_MAX} documents")
        if not self._gate(project):
            return None
        workspace, now = current_workspace_id(), int(self._clock())
        self._take_write(workspace, project, kind, spec)
        pk = _doc_pk(workspace, project, spec.code, raw_key)

        def write(session: Session) -> DocReservation:
            self._lock_kind(session, workspace, project, spec, now)
            row = session.execute(select(_RAW_DOC_PAYLOAD).where(*pk).with_for_update()).first()
            reserved_payload = payload
            if row is not None:
                current = _readable(row[0], max_decoded_bytes=spec.max_decoded_bytes)
                replacement = reopen(current) if reopen is not None and current else None
                if replacement is None:
                    return DocReservation(created=False, existing=current)
                _require_version(replacement)
                reserved_payload = replacement
            marker_exists = (
                row is not None
                and session.execute(
                    select(SqlBetaFactoryDoc.doc_key).where(
                        *_doc_pk(workspace, project, spec.code, raw_marker)
                    )
                ).first()
                is not None
            )
            if not marker_exists:
                for prefix, most in limits:
                    if (
                        self._key_count(session, workspace, project, spec, prefix, most + 1)
                        >= most
                    ):
                        return DocReservation(created=False, full=prefix)
            if row is None:
                self._upsert(
                    session, workspace, project, spec, raw_key, now, reserved_payload, exists=False
                )
            else:
                session.execute(
                    update(SqlBetaFactoryDoc)
                    .where(*pk)
                    .values(payload=reserved_payload, updated_at=now)
                )
            if not marker_exists:
                self._upsert(session, workspace, project, spec, raw_marker, now, {"v": 1})
            return DocReservation(created=True, payload=reserved_payload)

        return self._write("reserve_doc", write)

    @overload
    def update_doc(
        self,
        project_id: str,
        kind: str,
        key: str,
        change: Callable[[dict[str, Any]], dict[str, Any] | None],
        *,
        matches: Callable[[dict[str, Any]], bool] | None = None,
        renew: bool = False,
        create: dict[str, Any] | None = None,
        claim_kind: str | None = None,
        take_quota: bool = True,
        conflict_message: str | None = None,
        return_payload: Literal[False] = False,
    ) -> bool: ...

    @overload
    def update_doc(
        self,
        project_id: str,
        kind: str,
        key: str,
        change: Callable[[dict[str, Any]], dict[str, Any] | None],
        *,
        matches: Callable[[dict[str, Any]], bool] | None = None,
        renew: bool = False,
        create: dict[str, Any] | None = None,
        claim_kind: str | None = None,
        take_quota: bool = True,
        conflict_message: str | None = None,
        return_payload: Literal[True],
    ) -> dict[str, Any] | None: ...

    def update_doc(
        self,
        project_id: str,
        kind: str,
        key: str,
        change: Callable[[dict[str, Any]], dict[str, Any] | None],
        *,
        matches: Callable[[dict[str, Any]], bool] | None = None,
        renew: bool = False,
        create: dict[str, Any] | None = None,
        claim_kind: str | None = None,
        take_quota: bool = True,
        conflict_message: str | None = None,
        return_payload: bool = False,
    ) -> bool | dict[str, Any] | None:
        """Change an existing payload under its row lock, keeping its original expiry
        unless ``renew`` restarts its kind's time to live from now.

        The callback may run again after a transaction retry and must have no other
        effect. None leaves the document alone. Missing or damaged documents are
        left untouched, unless ``create`` is written in their place in the same
        transaction. Returns whether it wrote a document; False when gated off.
        ``matches`` compares the current payload under the same lock before changing it.
        With *claim_kind*, *kind* holds that claim, and *change* must keep its key.
        Without *take_quota*, the write doesn't spend a write token. With
        *conflict_message*, a missing or damaged document, or one ``matches`` refuses,
        raises :class:`BetaRevisionConflictError` under the lock instead of returning False.
        With *return_payload*, return the final payload from the successful transaction,
        including on a no-op, or None when refused, rather than whether it wrote.

        :raises BetaCapError: When ``create`` would pass a cap. Don't retry it in a loop.
        """
        project = _project(project_id)
        spec = (
            _doc_kind(kind, project)
            if claim_kind is None
            else _pair(kind, project, claim_kind).holder
        )
        raw_key = _key(spec, key)
        if claim_kind is None:
            _refuse_paired(kind)
        if create is not None:
            if matches is not None or claim_kind is not None:
                raise BetaStoreError("create can't be combined with matches or claim_kind")
            _require_version(create)
        if not self._gate(project):
            return None if return_payload else False
        workspace, now = current_workspace_id(), int(self._clock())
        if take_quota:
            self._take_write(workspace, project, kind, spec)
        pk = _doc_pk(workspace, project, spec.code, raw_key)

        def refused() -> bool | None:
            if conflict_message is not None:
                raise BetaRevisionConflictError(conflict_message)
            return None if return_payload else False

        def write(session: Session) -> bool | dict[str, Any] | None:
            current = _compare_locked(session, pk, matches)
            if not current:
                if create is None:
                    return refused()
                # A concurrent insert of this key replays the transaction, which then
                # finds that row and runs the change against it.
                exists = current is not None
                self._upsert(
                    session, workspace, project, spec, raw_key, now, create, exists=exists
                )
                return create if return_payload else True
            changed = change(current)
            if changed is None:
                return current if return_payload else False
            _require_version(changed)
            values: dict[str, Any] = {"payload": changed, "updated_at": now}
            if renew and spec.ttl_days is not None:
                values["expires_day"] = day_of(now) + spec.ttl_days
            session.execute(update(SqlBetaFactoryDoc).where(*pk).values(**values))
            return changed if return_payload else True

        return self._write("update_claim_metadata" if claim_kind else "update_doc", write)

    # ── Documents that hold a workspace-wide claim ──────────────────────────

    def update_claim_metadata(
        self,
        project_id: str,
        kind: str,
        key: str,
        metadata: dict[str, Any],
        *,
        claim_kind: str | None,
        expected_metadata: dict[str, Any] | None = None,
    ) -> bool:
        """Update an existing document's metadata without recreating it.

        With *claim_kind*, the document holds that claim and keeps its key; None is a plain
        compare-and-write of a document that holds no claim.
        """
        return self._update_claim_metadata(
            project_id,
            kind,
            key,
            metadata,
            claim_kind=claim_kind,
            expected_metadata=expected_metadata,
            cleanup=False,
        )

    def cleanup_claim_metadata(
        self,
        project_id: str,
        kind: str,
        key: str,
        metadata: dict[str, Any],
        *,
        claim_kind: str | None,
        expected_metadata: dict[str, Any],
    ) -> bool:
        """Guard deletion, release or roll back metadata without consuming a write token.

        Cleanup only changes an existing holder after checking its expected metadata.
        Like deleting a holder, it remains available when the write quota is exhausted.
        """
        return self._update_claim_metadata(
            project_id,
            kind,
            key,
            metadata,
            claim_kind=claim_kind,
            expected_metadata=expected_metadata,
            cleanup=True,
        )

    def _update_claim_metadata(
        self,
        project_id: str,
        kind: str,
        key: str,
        metadata: dict[str, Any],
        *,
        claim_kind: str | None,
        expected_metadata: dict[str, Any] | None,
        cleanup: bool,
    ) -> bool:
        if cleanup and not expected_metadata:
            raise BetaStoreError("Claim cleanup requires expected metadata")
        key_field = _pair(kind, _project(project_id), claim_kind).key_field if claim_kind else None
        if (key_field is not None and key_field in metadata) or "v" in metadata:
            raise BetaStoreError("Claim metadata cannot change its key or version")

        # A mismatch returns False, not a conflict, so the transaction still commits.
        def change(current: dict[str, Any]) -> dict[str, Any] | None:
            if current.get("v") != 1 or _metadata_changed(current, expected_metadata):
                return None
            return {**current, **metadata}

        return self.update_doc(
            project_id, kind, key, change, claim_kind=claim_kind, take_quota=not cleanup
        )

    def put_with_claim(
        self, project_id: str, kind: str, key: str, payload: dict[str, Any], *, claim_kind: str
    ) -> Claimed | None:
        """Write a project's *kind* document and the workspace-wide *claim_kind* claim
        its payload names, in one transaction: both are written, or neither is.

        The claim's key is the payload field that ``DocKind.held_by`` names. The claim's
        payload names this project in bare hex (``project_id``) and this document
        (:data:`CLAIM_HOLDER_KEY`). A claim held for another document is taken over only
        once that holder is gone: its project no longer exists, or its document is
        missing, damaged for good, or names another claim. A claim that doesn't say who
        holds it (damaged, malformed, or of a version this code doesn't know) is refused
        until it expires. When this document named a different claim before, that claim
        is released. The project's gate and write rate cover both writes.

        :returns: Whether the claim was taken over; ``None`` when gated off.
        :raises BetaClaimTakenError: When a holder that isn't known to be gone has the claim.
        :raises EnvelopeCipherUnavailableError: When a payload the decision needs can't
            be opened now. Nothing is written.
        :raises BetaRateLimitError: When this pod's rate for (project, kind) is spent.
        :raises BetaCapError: When the document or its claim would pass a cap.
        :raises BetaValueTooLargeError: When a key or stored payload is too large.
        """
        project = _project(project_id)
        pair = _pair(kind, project, claim_kind)
        raw_key = _key(pair.holder, key)
        _require_version(payload)
        target = payload.get(pair.key_field)
        if not isinstance(target, str):
            raise BetaStoreError(f"a {kind} payload names its {claim_kind} in {pair.key_field}")
        raw_target = _key(pair.claim, target)
        if not self._gate(project):
            return None
        workspace = current_workspace_id()
        self._take_write(workspace, project, kind, pair.holder)
        now = int(self._clock())
        claim = {"v": 1, "project_id": project, CLAIM_HOLDER_KEY: key}
        holder_pk = _doc_pk(workspace, project, pair.holder.code, raw_key)
        claim_pk = _doc_pk(workspace, WORKSPACE_SCOPE, pair.claim.code, raw_target)

        def write(session: Session) -> Claimed:
            # Lock the document, then claims, then counters; the sweep skips locked claims.
            current = _locked_payload(session, holder_pk)
            held = _locked_payload(session, claim_pk)
            took_over = False
            holder = None if held is None else _claim_holder(pair, held)
            if held is not None and holder != (project, key):
                if holder is None or self._holds(session, workspace, pair, holder, target):
                    raise BetaClaimTakenError(
                        claim_kind, holder_project_id=holder[0] if holder is not None else None
                    )
                took_over = True
            previous = (current or {}).get(pair.key_field)
            if previous != target:
                self._release(session, workspace, (project, key), pair, previous, now)
            # A lookup that found no row locked nothing, so another write may have added
            # the row since. The insert then fails, and the replayed write sees that row.
            self._upsert(
                session,
                workspace,
                WORKSPACE_SCOPE,
                pair.claim,
                raw_target,
                now,
                claim,
                exists=held is not None,
            )
            self._upsert(
                session,
                workspace,
                project,
                pair.holder,
                raw_key,
                now,
                payload,
                exists=current is not None,
            )
            return Claimed(took_over)

        try:
            return self._write("put_doc_with_claim", write)
        except BetaCapError as exc:
            _logger.warning("Refused a beta document over its cap: %s", exc)
            raise

    def delete_with_claim(
        self,
        project_id: str,
        kind: str,
        key: str,
        *,
        claim_kind: str | None,
        expected_metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Delete a project's *kind* document and, in the same transaction, the
        workspace-wide *claim_kind* claim its payload names, while that claim still
        names this document. With *claim_kind* None, a document that holds no claim is
        deleted under the same check.

        A damaged document is deleted without its claim, which the retention sweep
        then releases. Expected metadata is compared under the document lock before
        releasing its claim; a mismatch raises :class:`BetaRevisionConflictError`.

        :returns: The deleted document's payload (``{}`` when it was damaged), or
            ``None`` when there was none or the gate is closed.
        :raises EnvelopeCipherUnavailableError: When the document or its claim can't be
            opened now. Nothing is deleted.
        """
        project = _project(project_id)
        if claim_kind is None:
            _refuse_paired(kind)
        pair = _pair(kind, project, claim_kind) if claim_kind else None
        holder = pair.holder if pair is not None else _doc_kind(kind, project)
        raw_key = _key(holder, key)
        if not self._gate(project):
            return None
        workspace, now = current_workspace_id(), int(self._clock())
        pk = _doc_pk(workspace, project, holder.code, raw_key)

        def write(session: Session) -> dict[str, Any] | None:
            current = _locked_payload(session, pk)
            if current is None:
                return None
            if _metadata_changed(current, expected_metadata):
                raise BetaRevisionConflictError("The document changed before deletion")
            if pair is not None:
                self._release(
                    session, workspace, (project, key), pair, current.get(pair.key_field), now
                )
            session.execute(delete(SqlBetaFactoryDoc).where(*pk))
            self._count(session, workspace, project, holder, -1, now)
            return current

        return self._write("delete_doc_with_claim", write)

    def add_to_totals(
        self, project_id: str, kind: str, amounts: Mapping[str, int], *, field: str
    ) -> Additions | None:
        """Add integer amounts to a project's document totals in place, in one transaction.

        Each document holds ``{"v": 1, field: total}``. The call locks the documents
        of all the keys at once, by primary key and in key order, then adds each amount
        to its document's total, or creates the document with the amount as its total.
        Two servers adding to the same document therefore wait for each other, and
        neither loses the other's addition. When both create the same document at once,
        the one that loses the race to insert it runs its transaction again and adds to
        the other's total. Every document written expires its kind's TTL after this
        write, and each new one counts toward the caps.

        A damaged document that can't be read, or one whose total isn't an integer, is
        left as it is and its amount is dropped, since writing the amount alone would
        lose the total. New keys past a cap are refused. Keys past this pod's write rate for
        (project, kind) are left untouched, so the caller can try them again.

        :param amounts: Integer amounts by key, at most :data:`ADD_MAX` of them. When
            the write rate allows only some keys, the first ones in this order go
            ahead, so pass the oldest first.
        :param field: The payload field that holds each document's total.
        :returns: What happened to each key, or ``None`` when gated off.
        :raises BetaStoreError: For more than :data:`ADD_MAX` keys, an amount that isn't
            an integer, a kind that doesn't live in a project, or a paired kind.
        :raises EnvelopeCipherUnavailableError: When a temporary cipher outage prevents
            reading a document. Nothing is written then.
        """
        project = _project(project_id)
        spec = _doc_kind(kind, project)
        if spec.scope is not Scope.PROJECT:
            raise BetaStoreError("only a project's documents keep totals")
        _refuse_paired(kind)
        if len(amounts) > ADD_MAX:
            raise BetaStoreError(f"add to at most {ADD_MAX} totals at once")
        raw_keys = {key: _key(spec, key) for key in amounts}
        if any(type(amount) is not int for amount in amounts.values()):
            raise BetaStoreError("an amount must be an integer")
        if not amounts:
            return Additions()
        if not self._gate(project):
            return None
        workspace, now = current_workspace_id(), int(self._clock())
        granted = self._limits.take(
            ("doc", workspace, project, spec.code),
            spec.writes_per_second,
            spec.burst,
            len(amounts),
        )
        keys = list(amounts)
        taken, deferred = keys[:granted], tuple(keys[granted:])
        if not taken:
            return Additions(deferred=deferred)
        docs = SqlBetaFactoryDoc
        locked = (
            select(docs.doc_key, type_coerce(docs.payload, LargeBinary))
            .with_hint(docs, "FORCE INDEX (PRIMARY)", dialect_name="mysql")
            .where(
                docs.workspace_id == workspace,
                docs.project_id == project,
                docs.kind == spec.code,
                docs.doc_key.in_(sorted(raw_keys[key] for key in taken)),
            )
            .order_by(docs.doc_key)
            .limit(len(taken))
            .with_for_update()
        )
        expires = None if spec.ttl_days is None else day_of(now) + spec.ttl_days

        def write(session: Session) -> tuple[list[str], dict[str, str], list[str]]:
            # Everything this callback decides is rebuilt on each attempt, since a lost
            # race to insert the same new key replays the whole transaction.
            stored = {row.doc_key: row[1] for row in session.execute(locked)}
            changed: list[dict[str, Any]] = []
            unreadable: dict[str, str] = {}
            new: list[str] = []
            for key in taken:
                found = stored.get(raw_keys[key])
                if found is None:
                    new.append(key)
                    continue
                try:
                    payload = _payload(found)
                except _UNREADABLE as error:
                    unreadable[key] = type(error).__name__
                    continue
                total = payload.get(field)
                if payload["v"] != 1 or type(total) is not int:
                    unreadable[key] = "unknown payload"
                    continue
                changed.append(
                    {
                        "workspace_id": workspace,
                        "project_id": project,
                        "kind": spec.code,
                        "doc_key": raw_keys[key],
                        "payload": {**payload, field: total + amounts[key]},
                        "updated_at": now,
                        "expires_day": expires,
                    }
                )
            if changed:
                # One UPDATE statement, run for each changed document by its primary key.
                session.execute(update(docs), changed)
            room = self._room(session, workspace, project, spec) if new else 0
            created, refused = new[:room], new[room:]
            if created:
                self._count(session, workspace, project, spec, len(created), now)
                session.add_all(
                    docs(
                        workspace_id=workspace,
                        project_id=project,
                        kind=spec.code,
                        doc_key=raw_keys[key],
                        payload={"v": 1, field: amounts[key]},
                        updated_at=now,
                        expires_day=expires,
                    )
                    for key in created
                )
            kept = set(unreadable) | set(refused)
            return [key for key in taken if key not in kept], unreadable, refused

        added, unreadable, refused = self._write("add_to_totals", write)
        if unreadable:
            # Log only the error types, since an error's message can quote the payload.
            _logger.warning(
                "Kept %d unreadable beta %s totals in workspace %d, project %s, and dropped "
                "their additions (%s)",
                len(unreadable),
                kind,
                workspace,
                project,
                ", ".join(sorted(set(unreadable.values()))),
            )
        if refused:
            _logger.warning(
                "Refused %d new beta %s totals in workspace %d, project %s, over a cap",
                len(refused),
                kind,
                workspace,
                project,
            )
        return Additions(tuple(added), tuple(unreadable), tuple(refused), deferred)

    # ── Events ──────────────────────────────────────────────────────────────

    def record_board_read(
        self, project_id: str, source_project_id: str, payload: dict[str, Any]
    ) -> bool:
        """Atomically reserve one of 300 reads per hour and write its audit entry.

        The target project row serializes writers across replicas, including the
        first read of a source project. Unlike usage events, these entries cannot
        be dropped: a quota, storage or encryption failure refuses the read.
        """
        project, source = _project(project_id), _project(source_project_id)
        spec = _doc_kind("board_read_window", project)
        stream = _stream("board_reads")
        key = _key(spec, source)
        _require_version(payload)
        if not self._gate(project):
            return False
        workspace = current_workspace_id()

        def write(session: Session) -> bool:
            exists = session.execute(
                select(SqlProject.id)
                .where(SqlProject.workspace_id == workspace, SqlProject.id == project)
                .with_for_update()
            ).scalar_one_or_none()
            if exists is None:
                return False
            now = int(self._clock())
            stored = session.execute(
                select(type_coerce(SqlBetaFactoryDoc.payload, LargeBinary))
                .where(*_doc_pk(workspace, project, spec.code, key))
                .with_for_update()
            ).scalar_one_or_none()
            previous = _payload(stored) if stored is not None else {"v": 1, "times": []}
            times = previous.get("times")
            if (
                previous.get("v") != 1
                or not isinstance(times, list)
                or len(times) > 300
                or any(type(value) is not int or value < 0 for value in times)
            ):
                raise BetaStoreError("the board read quota cannot be read")
            recent = [value for value in times if value > now - 3600]
            if len(recent) >= 300:
                raise BetaRateLimitError("300 board reads per hour", retry_after_seconds=3600)
            self._upsert(
                session, workspace, project, spec, key, now, {"v": 1, "times": [*recent, now]}
            )
            session.add(
                SqlBetaFactoryEvent(
                    workspace_id=workspace,
                    project_id=project,
                    stream=stream.code,
                    day=day_of(now),
                    id=f"{now * 1000:012x}{os.urandom(10).hex()}",
                    created_at=now,
                    payload=payload,
                )
            )
            return True

        return self._write("record_board_read", write)

    def record_ticket_intake(
        self, project_id: str, source_project_id: str, payload: dict[str, Any]
    ) -> bool:
        """Atomically reserve one of 10 intakes per hour and write its audit entry.

        The target project row serializes writers across replicas, including the
        first intake from a source project. Unlike usage events, these admissions cannot
        be dropped: a quota, storage or encryption failure refuses the intake.
        """
        project, source = _project(project_id), _project(source_project_id)
        spec = _doc_kind("ticket_intake_window", project)
        stream = _stream("ticket_intakes")
        key = _key(spec, source)
        _require_version(payload)
        if not self._gate(project):
            return False
        workspace = current_workspace_id()

        def write(session: Session) -> bool:
            exists = session.execute(
                select(SqlProject.id)
                .with_hint(SqlProject, "FORCE INDEX (PRIMARY)", "mysql")
                .where(SqlProject.workspace_id == workspace, SqlProject.id == project)
                .with_for_update()
            ).scalar_one_or_none()
            if exists is None:
                return False
            now = int(self._clock())
            stored = session.execute(
                select(type_coerce(SqlBetaFactoryDoc.payload, LargeBinary))
                .with_hint(SqlBetaFactoryDoc, "FORCE INDEX (PRIMARY)", "mysql")
                .where(*_doc_pk(workspace, project, spec.code, key))
                .with_for_update()
            ).scalar_one_or_none()
            previous = _payload(stored) if stored is not None else {"v": 1, "times": []}
            times = previous.get("times")
            if (
                previous.get("v") != 1
                or not isinstance(times, list)
                or len(times) > TICKET_INTAKES_PER_HOUR
                or any(type(value) is not int or value < 0 for value in times)
            ):
                raise BetaStoreError("the ticket intake quota cannot be read")
            recent = [value for value in times if value > now - 3600]
            if len(recent) >= TICKET_INTAKES_PER_HOUR:
                raise BetaRateLimitError(
                    f"{TICKET_INTAKES_PER_HOUR} ticket intakes per hour", retry_after_seconds=3600
                )
            self._upsert(
                session,
                workspace,
                project,
                spec,
                key,
                now,
                {"v": 1, "times": [*recent, now]},
                exists=stored is not None,
            )
            session.add(
                SqlBetaFactoryEvent(
                    workspace_id=workspace,
                    project_id=project,
                    stream=stream.code,
                    day=day_of(now),
                    id=f"{now * 1000:012x}{os.urandom(10).hex()}",
                    created_at=now,
                    payload=payload,
                )
            )
            return True

        return self._write("record_ticket_intake", write)

    def append_events(
        self,
        project_id: str,
        stream: str,
        payloads: Sequence[dict[str, Any]],
        *,
        event_ids: Sequence[str] | None = None,
        created_at: int | None = None,
    ) -> int:
        """Append events to a UTC bucket of *stream*; returns how many were written.

        Events past this pod's rate or day count for (project, stream) are dropped
        and logged. Returns ``0`` when gated off.

        Callers retrying an event may supply stable ids and a stable timestamp.
        Each id is inserted once in that timestamp's UTC bucket. Events outside
        the stream's retention window are dropped.

        :raises BetaStoreError: For more than :data:`APPEND_MAX` events.
        :raises BetaValueTooLargeError: When a stored payload is too large; nothing is written.
        """
        project, spec = _project(project_id), _stream(stream)
        if len(payloads) > APPEND_MAX:
            raise BetaStoreError(f"append at most {APPEND_MAX} events at once")
        if event_ids is not None:
            event_ids = [_project(value) for value in event_ids]
            if len(event_ids) != len(payloads) or len(set(event_ids)) != len(event_ids):
                raise BetaStoreError("supply one distinct id per event")
        for payload in payloads:
            _require_version(payload)
        if not payloads or not self._gate(project):
            return 0
        workspace, now = current_workspace_id(), self._clock()
        if created_at is not None and (type(created_at) is not int or created_at < 0):
            raise BetaStoreError("an event timestamp must be a non-negative integer")
        timestamp = int(now) if created_at is None else created_at
        milliseconds = int(now * 1000) if created_at is None else created_at * 1000
        day = day_of(timestamp)
        if not day_of(now) - spec.ttl_days < day <= day_of(now):
            return 0
        granted = self._limits.take(
            ("events", workspace, project, spec.code),
            spec.rows_per_second,
            spec.burst,
            len(payloads),
        )
        granted = self._limits.count((workspace, project, spec.code, day), spec.day_cap, granted)
        if granted < len(payloads):
            _logger.warning(
                "Dropped %d beta %s events over this pod's limits",
                len(payloads) - granted,
                stream,
            )
        kept = payloads[:granted]

        def write(session: Session) -> int:
            ids = (
                list(event_ids[:granted])
                if event_ids is not None
                else [f"{milliseconds:012x}{os.urandom(10).hex()}" for _ in kept]
            )
            existing: set[str] = set()
            if event_ids is not None:
                table = SqlBetaFactoryEvent
                existing = set(
                    session.scalars(
                        select(table.id)
                        .where(
                            table.workspace_id == workspace,
                            table.project_id == project,
                            table.stream == spec.code,
                            table.day == day,
                            table.id.in_(ids),
                        )
                        .limit(APPEND_MAX)
                    )
                )
            pending = [
                (id_, payload)
                for id_, payload in zip(ids, kept, strict=True)
                if id_ not in existing
            ]
            if not pending:
                return 0
            sealed = seal_envelopes(
                workspace,
                [payload for _, payload in pending],
                max_stored_bytes=BETA_FACTORY_EVENT_PAYLOAD_MAX_STORED_BYTES,
                domain=FACTORY_ENVELOPE_DOMAIN,
            )
            session.execute(
                cast(Table, SqlBetaFactoryEvent.__table__)
                .insert()
                .values(payload=bindparam("payload", type_=LargeBinary)),
                [
                    {
                        "workspace_id": workspace,
                        "project_id": project,
                        "stream": spec.code,
                        "day": day,
                        # Time-ordered: milliseconds, then 80 random bits.
                        "id": id_,
                        "payload": payload,
                        "created_at": timestamp,
                    }
                    for (id_, _), payload in zip(pending, sealed, strict=True)
                ],
            )
            return len(pending)

        if kept:
            return self._write("append_events", write)
        return 0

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
            .with_hint(SqlBetaFactoryEvent, "FORCE INDEX (PRIMARY)", dialect_name="mysql")
            .prefix_with(_HINT, dialect="mysql")
            .where(
                SqlBetaFactoryEvent.workspace_id == current_workspace_id(),
                SqlBetaFactoryEvent.project_id == project,
                SqlBetaFactoryEvent.stream == spec.code,
            )
        )
        cursor: tuple[int, str] | None = None
        if after is not None:
            day, _, last_id = after.partition(":")
            # Match the event day's signed 32-bit column range.
            if re.fullmatch(r"[0-9]{1,10}", day) is None or int(day) > 2**31 - 1:
                raise BetaStoreError("malformed cursor")
            try:
                cursor = (int(day), _project(last_id))
            except ValueError as exc:
                raise BetaStoreError("malformed cursor") from exc
        with self._session("read_events") as session:
            if cursor is not None and first_day <= cursor[0] <= last_day:
                # Fix the day before seeking by id, including on older SQLite versions.
                rows = list(
                    session.execute(
                        stmt.where(
                            SqlBetaFactoryEvent.day == cursor[0],
                            SqlBetaFactoryEvent.id > cursor[1],
                        )
                        .order_by(*columns)
                        .limit(limit + 1)
                    )
                )
                if len(rows) < limit + 1 and cursor[0] < last_day:
                    rows.extend(
                        session.execute(
                            stmt.where(SqlBetaFactoryEvent.day.between(cursor[0] + 1, last_day))
                            .order_by(*columns)
                            .limit(limit + 1 - len(rows))
                        )
                    )
            elif cursor is None or cursor[0] < first_day:
                rows = list(
                    session.execute(
                        stmt.where(SqlBetaFactoryEvent.day.between(first_day, last_day))
                        .order_by(*columns)
                        .limit(limit + 1)
                    )
                )
            else:
                rows = []
        page = rows[:limit]
        payloads = open_json_envelope_page(
            current_workspace_id(),
            [row[2] for row in page],
            max_stored_bytes=BETA_FACTORY_EVENT_PAYLOAD_MAX_STORED_BYTES,
            domain=FACTORY_ENVELOPE_DOMAIN,
        )
        events = [
            event
            for row, payload in zip(page, payloads, strict=True)
            if (event := self._event(project, stream, row, payload)) is not None
        ]
        next_cursor = f"{page[-1].day}:{page[-1].id}" if len(rows) > limit else None
        return Page(events, next_cursor, unreadable=len(page) - len(events))

    # ── Project delete ──────────────────────────────────────────────────────

    def delete_project(self, project_id: str) -> int:
        """Delete up to :data:`DELETE_BATCH` of a project's beta rows; returns how many.

        Not gated: it runs when the project is deleted. Events go first, then
        documents, with the counters last. Callers loop, pacing, until it returns 0.
        The claim sweep removes the workspace-wide claims the project's documents held.
        Callers go through ``omnigent.factory.beta.cleanup``.

        :raises BetaStoreError: For a reserved scope, which no project delete removes.
        """
        project, workspace = _project(project_id), current_workspace_id()
        if is_reserved_scope(project):
            raise BetaStoreError("a reserved scope isn't a project")
        tables: tuple[tuple[Any, tuple[Any, ...], tuple[Any, ...]], ...] = (
            (
                SqlBetaFactoryEvent,
                (
                    SqlBetaFactoryEvent.stream,
                    SqlBetaFactoryEvent.day,
                    SqlBetaFactoryEvent.id,
                ),
                (
                    SqlBetaFactoryEvent.stream,
                    SqlBetaFactoryEvent.day,
                    SqlBetaFactoryEvent.id,
                ),
            ),
            (
                SqlBetaFactoryDoc,
                (SqlBetaFactoryDoc.kind, SqlBetaFactoryDoc.doc_key),
                (SqlBetaFactoryDoc.kind.desc(), SqlBetaFactoryDoc.doc_key.desc()),
            ),
        )
        for model, key, order in tables:
            scope = (model.workspace_id == workspace, model.project_id == project)
            batch = (
                select(*key)
                .with_hint(model, "FORCE INDEX (PRIMARY)", dialect_name="mysql")
                .where(*scope)
                .order_by(*order)
                .limit(DELETE_BATCH)
            )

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

    # ── Worker leases ───────────────────────────────────────────────────────

    def _assert_lease(self, session: Session, lease: WorkerLease | None) -> None:
        """Check ownership under a row lock held until the document mutation commits."""
        if lease is None:
            return
        with workspace_scope(lease.workspace_id):
            found = session.execute(
                select(SqlBetaFactoryQueue.lease_until, _RAW_QUEUE_PAYLOAD)
                .where(*_lease_pk(lease.name))
                .with_for_update()
            ).first()
            if (
                found is None
                or found.lease_until is None
                or found.lease_until <= int(self._clock())
                or (_opened_lease(found[1]) or {}).get("holder") != lease.holder
            ):
                raise BetaRateLimitError(
                    "The worker lease is no longer held", retry_after_seconds=5
                )

    def acquire_lease(
        self,
        name: str,
        holder: str,
        seconds: int,
        *,
        state: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Take or renew the worker lease *name* for *seconds*.

        Not gated, like the retention work it serializes. The lease is a queue row in
        the workspace in scope, and it keeps the worker's saved state between runs.

        :param state: Replaces the saved state when given.
        :returns: The saved state when *holder* now holds the lease, else ``None``.
        """
        if state is not None and not isinstance(state, dict):
            raise BetaStoreError("worker lease state must be a dict")
        now, pk = int(self._clock()), _lease_pk(name)
        values = {"lease_until": now + seconds, "due_at": now + seconds}

        def write(session: Session) -> dict[str, Any] | None:
            found = session.execute(
                select(SqlBetaFactoryQueue.lease_until, _RAW_QUEUE_PAYLOAD)
                .where(*pk)
                .with_for_update()
            ).first()
            lease = (
                _opened(found[1], domain=DEFAULT_ENVELOPE_DOMAIN) if found is not None else None
            )
            reason = None
            if not isinstance(lease, dict):
                reason = "payload is not a readable object"
            elif lease.get("v") != 1:
                reason = "unsupported version"
            elif not isinstance(lease.get("holder"), str):
                reason = "holder is not a string"
            elif not isinstance(lease.get("state"), dict):
                reason = "state is not an object"
            held = found is not None and found.lease_until is not None and found.lease_until > now
            if held and (reason is not None or lease is None or lease["holder"] != holder):
                return None
            if found is not None and reason is not None:
                # Repair the row on acquisition, so later renewals do not log it again.
                _logger.warning("Discarding saved state for beta lease %s: %s", name, reason)
            saved = lease["state"] if reason is None and lease is not None else {}
            if state is not None:
                saved = state
            [sealed] = seal_envelopes(
                current_workspace_id(),
                [{"v": 1, "holder": holder, "state": saved}],
                max_stored_bytes=BETA_FACTORY_QUEUE_PAYLOAD_MAX_STORED_BYTES,
                domain=DEFAULT_ENVELOPE_DOMAIN,
            )
            payload = type_coerce(sealed, LargeBinary)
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

    def checkpoint_lease(
        self, name: str, holder: str, seconds: int, *, state: dict[str, Any]
    ) -> None:
        """Save state only while the existing, unexpired lease still belongs to holder."""
        if not isinstance(state, dict):
            raise BetaStoreError("worker lease state must be a dict")
        workspace = current_workspace_id()

        def write(session: Session) -> None:
            self._assert_lease(session, WorkerLease(name, holder, workspace))
            [sealed] = seal_envelopes(
                workspace,
                [{"v": 1, "holder": holder, "state": state}],
                max_stored_bytes=BETA_FACTORY_QUEUE_PAYLOAD_MAX_STORED_BYTES,
                domain=DEFAULT_ENVELOPE_DOMAIN,
            )
            now = int(self._clock())
            result = session.execute(
                update(SqlBetaFactoryQueue)
                .where(*_lease_pk(name), SqlBetaFactoryQueue.lease_until > now)
                .values(
                    payload=type_coerce(sealed, LargeBinary),
                    lease_until=now + seconds,
                    due_at=now + seconds,
                )
            )
            if int(getattr(result, "rowcount", 0)) != 1:
                raise BetaRateLimitError(
                    "The worker lease is no longer held", retry_after_seconds=5
                )

        self._write("checkpoint_worker_lease", write)

    def release_lease(self, name: str, holder: str, *, completed: bool = False) -> None:
        """Release an owned lease; delete completed work, otherwise keep its resume state."""
        pk = _lease_pk(name)

        def write(session: Session) -> None:
            found = session.execute(
                select(_RAW_QUEUE_PAYLOAD).where(*pk).with_for_update()
            ).first()
            if found is not None and (_opened_lease(found[0]) or {}).get("holder") == holder:
                if completed:
                    session.execute(delete(SqlBetaFactoryQueue).where(*pk))
                else:
                    session.execute(
                        update(SqlBetaFactoryQueue).where(*pk).values(lease_until=None)
                    )

        self._write("release_worker_lease", write)

    # ── Retention ───────────────────────────────────────────────────────────

    def purge_steps(self, after: Any = None) -> list[Callable[[], int | PurgeBatch]]:
        """The purge's steps; each call deletes up to :data:`DELETE_BATCH` expired rows.

        Expired documents first, then each registered stream's events past a TTL shorter
        than the longest, one stream per step, then all events past the longest, then
        abandoned worker leases. Runs across workspaces; callers must hold the global
        purge lease, which sits in ``DEFAULT_WORKSPACE_ID`` (0) so that every pod
        contends for the same one.
        Not gated: retention runs while Factory is off.
        """
        longest = max(
            (
                UNKNOWN_STREAM_TTL_DAYS,
                *(stream.ttl_days for stream in EVENT_STREAMS.values()),
            )
        )
        state = _DocumentPurgeState(after=_purge_cursor(after))
        return [
            partial(self._purge_documents, state),
            *(
                partial(self._purge_events, stream.code, stream.ttl_days)
                for stream in EVENT_STREAMS.values()
                # The catch-all step below already purges a stream kept as long as the longest.
                if stream.ttl_days < longest
            ),
            partial(self._purge_events, None, longest),
            self._purge_worker_leases,
        ]

    def retire_queue_rows(self, after: Any = None) -> PurgeBatch:
        """Retire non-lease rows from one primary-key page, without opening payloads.

        Every row read counts toward the bound, including code-0 leases that are
        kept. The purge saves the returned cursor separately from its document cursor.
        """
        queue = SqlBetaFactoryQueue
        key = (queue.workspace_id, queue.queue, queue.id)
        page = (
            select(*key)
            .prefix_with(_HINT, dialect="mysql")
            .with_hint(queue, "FORCE INDEX (PRIMARY)", dialect_name="mysql")
            .order_by(*key)
            .limit(DELETE_BATCH)
            .with_for_update()
        )
        if (
            isinstance(after, list)
            and len(after) == 3
            and type(after[0]) is int
            and -(2**63) <= after[0] < 2**63
            and type(after[1]) is int
            and -(2**15) <= after[1] < 2**15
            and isinstance(after[2], str)
        ):
            try:
                cursor = (after[0], after[1], _project(after[2]))
            except BetaStoreError:
                pass
            else:
                page = page.where(keyset_after(self._engine.dialect.name, key, cursor))

        def write(session: Session) -> PurgeBatch:
            rows = [tuple(row) for row in session.execute(page)]
            retired = [row for row in rows if row[1] != LEASE_QUEUE_CODE]
            if retired:
                session.execute(delete(queue).where(tuple_(*key).in_(retired)))
            cursor = list(rows[-1]) if len(rows) == DELETE_BATCH else None
            return PurgeBatch(len(retired), len(rows), cursor)

        return self._write("retire_work_queue_rows", write)

    def _purge_worker_leases(self) -> int:
        """Delete abandoned default-workspace leases through the queue's due-time index."""
        leases, now = SqlBetaFactoryQueue, int(self._clock())
        scope = (
            leases.workspace_id == DEFAULT_WORKSPACE_ID,
            leases.queue == LEASE_QUEUE_CODE,
        )
        batch = (
            select(leases.id, leases.lease_until)
            .with_hint(leases, "FORCE INDEX (ix_beta_factory_queue_due)", dialect_name="mysql")
            .where(*scope, leases.due_at < now - WORKER_LEASE_RETENTION_SECONDS)
            .order_by(leases.due_at, leases.id)
            .limit(DELETE_BATCH)
            .with_for_update(skip_locked=True)
        )

        def write(session: Session) -> int:
            # Renewal updates due_at and lease_until together under the same row lock.
            ids = [
                row.id
                for row in session.execute(batch)
                if row.lease_until is None or row.lease_until <= now
            ]
            if ids:
                session.execute(delete(leases).where(*scope, leases.id.in_(ids)))
            return len(ids)

        return self._write("purge_worker_leases", write)

    def _purge_documents(self, state: _DocumentPurgeState) -> PurgeBatch:
        """Delete a batch of expired documents and move their counters down with them."""
        docs, now = SqlBetaFactoryDoc, int(self._clock())
        key = (docs.workspace_id, docs.project_id, docs.kind, docs.doc_key)
        expiry_key = (docs.expires_day, *key)
        batch = (
            select(*expiry_key)
            .with_hint(docs, "FORCE INDEX (ix_beta_factory_docs_expiry)", dialect_name="mysql")
            .where(docs.expires_day < day_of(now))
            .order_by(*expiry_key)
            .limit(DELETE_BATCH)
            .with_for_update(skip_locked=True)
        )

        if state.after is not None:
            batch = batch.where(keyset_after(self._engine.dialect.name, expiry_key, state.after))

        def write(session: Session) -> tuple[PurgeBatch, tuple[Any, ...] | None]:
            candidates = [tuple(row) for row in session.execute(batch)]
            per_project: defaultdict[tuple[int, str], list[tuple[Any, ...]]] = defaultdict(list)
            for _, workspace, project, kind, doc_key in candidates:
                if (workspace, project) not in state.excluded:
                    per_project[(workspace, project)].append((workspace, project, kind, doc_key))
            deleted = 0
            for (workspace, project), rows in sorted(per_project.items()):
                try:
                    # A bad owner's counters must not roll back healthy owners in this page.
                    with session.begin_nested() as scope_savepoint:
                        counted = [row for row in rows if row[2] != COUNTER_KIND_CODE]
                        counters = [row for row in rows if row[2] == COUNTER_KIND_CODE]
                        counter_keys = {row[3] for row in counters}
                        if counted:
                            counter_keys.update(row[2].to_bytes(2, "big") for row in counted)
                            counter_keys.add(_TOTAL_KEY)
                        # The page may hold the total while a writer holds a kind counter.
                        # Acquire every needed counter without waiting before changing rows.
                        available = True
                        locked_keys: set[bytes] = set()
                        for lock_keys in (
                            sorted(counter_keys - {_TOTAL_KEY}),
                            [_TOTAL_KEY] if _TOTAL_KEY in counter_keys else [],
                        ):
                            if not lock_keys:
                                continue
                            counter_read = (
                                select(docs.doc_key)
                                .with_hint(docs, "FORCE INDEX (PRIMARY)", dialect_name="mysql")
                                .where(
                                    docs.workspace_id == workspace,
                                    docs.project_id == project,
                                    docs.kind == COUNTER_KIND_CODE,
                                )
                                .order_by(docs.doc_key)
                            )
                            locked = set(
                                session.execute(
                                    counter_read.where(docs.doc_key.in_(lock_keys))
                                    .limit(len(lock_keys))
                                    .with_for_update(skip_locked=True)
                                ).scalars()
                            )
                            locked_keys.update(locked)
                            if len(locked) != len(lock_keys):
                                # A plain read distinguishes locked rows from absent ones.
                                # Missing counters are left alone, even if a writer inserts one.
                                present = session.execute(
                                    counter_read.where(
                                        docs.doc_key.in_(sorted(set(lock_keys) - locked))
                                    ).limit(1)
                                ).first()
                                if present is not None:
                                    available = False
                                    break
                        if not available:
                            # Lock contention does not exclude the scope from the next walk.
                            scope_savepoint.rollback()
                            continue
                        if counted:
                            session.execute(delete(docs).where(tuple_(*key).in_(counted)))
                        for code, count in sorted(Counter(row[2] for row in counted).items()):
                            if code.to_bytes(2, "big") not in locked_keys:
                                continue
                            self._move_counter(
                                session,
                                workspace,
                                project,
                                code.to_bytes(2, "big"),
                                -count,
                                None,
                                now,
                            )
                        if counted and _TOTAL_KEY in locked_keys:
                            self._move_counter(
                                session,
                                workspace,
                                project,
                                _TOTAL_KEY,
                                -len(counted),
                                None,
                                now,
                            )
                        # Check once per scope after its document deletes. Writers lock
                        # their kind counter and the total before inserting a document.
                        if counters:
                            remaining = session.execute(
                                select(1)
                                .select_from(docs)
                                .with_hint(docs, "FORCE INDEX (PRIMARY)", dialect_name="mysql")
                                .where(
                                    docs.workspace_id == workspace,
                                    docs.project_id == project,
                                    docs.kind > COUNTER_KIND_CODE,
                                )
                                .order_by(docs.kind, docs.doc_key)
                                .limit(1)
                            ).first()
                            if remaining is None:
                                session.execute(delete(docs).where(tuple_(*key).in_(counters)))
                            else:
                                counters = []
                except BetaUnreadableCounterError:
                    state.excluded.add((workspace, project))
                else:
                    deleted += len(counted) + len(counters)
            after = candidates[-1] if len(candidates) == DELETE_BATCH else None
            cursor = [*after[:4], after[4].hex()] if after is not None else None
            return PurgeBatch(deleted, len(candidates), cursor), after

        result, state.after = self._write("purge_documents", write)
        return result

    def _purge_events(self, stream: int | None, ttl_days: int) -> int:
        """Delete a batch of events older than *ttl_days*, of one stream or of any."""
        events = SqlBetaFactoryEvent
        key = (
            events.day,
            events.workspace_id,
            events.project_id,
            events.stream,
            events.id,
        )
        index = (
            "ix_beta_factory_events_purge"
            if stream is None
            else "ix_beta_factory_events_purge_by_stream"
        )
        batch = (
            select(*key)
            .prefix_with(_HINT, dialect="mysql")
            .with_hint(events, f"FORCE INDEX ({index})", dialect_name="mysql")
        )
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
        self, after: list[Any] | None = None, *, filter_projects: ProjectFilter | None = None
    ) -> tuple[list[tuple[int, str]], list[Any] | None]:
        """A page of ``(workspace, project)`` pairs whose beta rows outlive their project.

        Walks documents, then events, one distinct (workspace, project) per primary-key
        seek, at most :data:`SWEEP_PAGE_MAX` per call, and checks the page against
        ``projects`` by primary key. Reserved scopes are never reported. Not gated.

        :param after: The cursor the previous page returned.
        :param filter_projects: Filter only the existence checks, keeping the raw page cursor.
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
                stmt = (
                    select(*columns)
                    .prefix_with(
                        f"/*+ MAX_EXECUTION_TIME({SWEEP_SEEK_MAX_EXECUTION_MS}) */",
                        dialect="mysql",
                    )
                    .prefix_with(
                        "/* queryName=omnigent.factory.beta.store."
                        f"next_{model.__tablename__}_project */",
                        dialect="mysql",
                    )
                    .with_hint(model, "FORCE INDEX (PRIMARY)", dialect_name="mysql")
                )
                if cursor is not None:
                    stmt = stmt.where(keyset_after(self._engine.dialect.name, columns, cursor))
                row = session.execute(
                    stmt.order_by(*cast(Table, model.__table__).primary_key.columns).limit(1)
                ).first()
                if row is None:
                    table_index, cursor = table_index + 1, None
                    continue
                cursor = (row.workspace_id, row.project_id)
                page.append(cursor)

        # Release the discovery connection before waiting for the ownership hook.
        page = [
            (workspace, project) for workspace, project in page if not is_reserved_scope(project)
        ]
        owned = (
            filter_projects([project for _, project in page])
            if filter_projects is not None and page
            else None
        )
        candidates: defaultdict[int, list[str]] = defaultdict(list)
        for workspace, project in page:
            if owned is None or project in owned:
                candidates[workspace].append(project)
        with self._session("find_deleted_projects") as session:
            for workspace, ids in sorted(candidates.items()):
                existing = select(SqlProject.id).where(
                    SqlProject.workspace_id == workspace, SqlProject.id.in_(ids)
                )
                found = set(session.execute(existing).scalars())
                missing += [(workspace, project) for project in ids if project not in found]
        if table_index >= len(tables):
            return missing, None
        return missing, [table_index, *(cursor or ())]

    def next_claim_workspace(
        self, claim_kind: str, after: int | None = None
    ) -> tuple[int | None, int | None]:
        """Find the next workspace, after *after*, that holds *claim_kind* claims.

        Reads keys only, one primary-key seek per workspace it passes, at most
        :data:`SWEEP_PAGE_MAX` per call. Not gated.

        :returns: ``(workspace, workspace)`` for the workspace found; ``(None, last)``
            when the seeks ran out at workspace *last*, to pass back as *after*; and
            ``(None, None)`` once no workspace is left.
        """
        docs, code = SqlBetaFactoryDoc, _doc_kind(claim_kind, WORKSPACE_SCOPE).code
        columns = (docs.workspace_id, docs.project_id, docs.kind)
        seek = (
            select(*columns)
            .prefix_with(_HINT, dialect="mysql")
            .with_hint(docs, "FORCE INDEX (PRIMARY)", "mysql")
            .order_by(*columns)
            .limit(1)
        )
        dialect = self._engine.dialect.name
        with self._session("find_claim_workspace") as session:
            if after is None:
                first = session.execute(seek).first()
                if first is None:
                    return None, None
                candidate = first.workspace_id
            else:
                candidate = after + 1
            for _ in range(SWEEP_PAGE_MAX):
                # The workspace's scope id sorts before every project's and user's.
                at_or_after = keyset_after(
                    dialect, columns, (candidate, WORKSPACE_SCOPE, code), inclusive=True
                )
                row = session.execute(seek.where(at_or_after)).first()
                if row is None:
                    return None, None
                if tuple(row) == (candidate, WORKSPACE_SCOPE, code):
                    return candidate, candidate
                # A later workspace's first row may sort after where its claims would be.
                candidate = candidate + 1 if row.workspace_id == candidate else row.workspace_id
        return None, candidate - 1

    def sweep_claims(self, claim_kind: str, after: str | None = None) -> PurgeBatch:
        """Check one page of the workspace in scope's *claim_kind* claims against their holders.

        A claim whose holder still names it has its expiry renewed, at most once a day.
        A claim whose holder is gone is released: its project no longer exists, or its
        document is missing, damaged for good, or names another claim. A claim is left
        to expire when it doesn't say who holds it, or its holder's document doesn't say
        what it names. The page's claims are opened with one cipher call and their
        holders with another; when the cipher is unavailable during any read or write,
        the whole page is left as it is. The page is read by primary key under row locks,
        skipping claims a write holds, so each decision is about the claim as it is now.
        Not gated.
        Callers hold the global sweep lease and run it in the claims' workspace.

        :param after: The hex key the previous page's cursor returned.
        :returns: The claims released and scanned; ``cursor`` is ``[hex key]`` while the
            workspace has more claims. A cipher outage leaves the page unchanged and
            clears the cursor so the walk moves to the next workspace.
        """
        claim = _doc_kind(claim_kind, WORKSPACE_SCOPE)
        pair = _Pair(DOC_KINDS[_held_by(claim).kind], claim, _held_by(claim).key_field)
        docs, workspace, now = SqlBetaFactoryDoc, current_workspace_id(), int(self._clock())
        scope = (
            docs.workspace_id == workspace,
            docs.project_id == WORKSPACE_SCOPE,
            docs.kind == claim.code,
        )
        page = (
            select(docs.doc_key, _RAW_DOC_PAYLOAD, docs.expires_day)
            .with_hint(docs, "FORCE INDEX (PRIMARY)", "mysql")
            .where(*scope)
            .order_by(docs.doc_key)
            .limit(DELETE_BATCH)
            .with_for_update(skip_locked=True)
        )
        if after is not None:
            try:
                page = page.where(docs.doc_key > bytes.fromhex(after))
            except ValueError as exc:
                raise BetaStoreError("malformed cursor") from exc
        renewed = day_of(now) + (claim.ttl_days or 0)

        skipped = PurgeBatch(0, 0, None)

        def write(session: Session) -> PurgeBatch:
            nonlocal skipped
            rows = list(session.execute(page))
            more = len(rows) == DELETE_BATCH
            cursor = [rows[-1].doc_key.hex()] if more else None
            skipped = PurgeBatch(0, len(rows))
            payloads = _open_page(workspace, [row[1] for row in rows])
            named = {
                row.doc_key: holder
                for row, payload in zip(rows, payloads, strict=True)
                if (holder := _claim_holder(pair, payload or {})) is not None
            }
            held = self._held_targets(session, workspace, pair, set(named.values()))
            if len(named) < len(rows):
                _logger.warning(
                    "Left %d %s claims that don't say who holds them to expire in workspace %d",
                    len(rows) - len(named),
                    claim_kind,
                    workspace,
                )
            renew, released = [], 0
            for row in rows:
                holder = named.get(row.doc_key)
                if holder is None or holder not in held:
                    # It can't be told who holds the claim, or what its holder names.
                    continue
                target = held[holder]
                if target == row.doc_key.decode():
                    if row.expires_day != renewed:
                        renew.append(row.doc_key)
                    continue
                try:
                    # A damaged counter must not stop the rest of the page.
                    with session.begin_nested():
                        session.execute(delete(docs).where(*scope, docs.doc_key == row.doc_key))
                        self._count(session, workspace, WORKSPACE_SCOPE, claim, -1, now)
                except BetaUnreadableCounterError as error:
                    if cipher_unavailable(error):
                        raise
                    continue
                released += 1
            if renew:
                session.execute(
                    update(docs).where(*scope, docs.doc_key.in_(renew)).values(expires_day=renewed)
                )
                session.execute(
                    update(docs)
                    .where(
                        docs.workspace_id == workspace,
                        docs.project_id == WORKSPACE_SCOPE,
                        docs.kind == COUNTER_KIND_CODE,
                        docs.doc_key.in_((claim.code.to_bytes(2, "big"), _TOTAL_KEY)),
                        or_(docs.expires_day.is_(None), docs.expires_day < renewed),
                    )
                    .values(expires_day=renewed)
                    .execution_options(synchronize_session=False)
                )
            return PurgeBatch(released, len(rows), cursor)

        try:
            return self._write("sweep_claims", write)
        except (
            EnvelopeCipherUnavailableError,
            BetaUnreadableCounterError,
            StatementError,
        ) as error:
            if not cipher_unavailable(error):
                raise
            # The transaction has rolled back. Skip the rest of this workspace so
            # later workspaces can still be checked.
            _logger.warning(
                "Left a page of %s claims unchanged while the cipher is unavailable "
                "in workspace %d (%s)",
                claim_kind,
                workspace,
                type(error).__name__,
            )
            return skipped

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
    def _held_targets(
        session: Session, workspace: int, pair: _Pair, holders: set[tuple[str, str]]
    ) -> dict[tuple[str, str], str | None]:
        """The claim key each of *holders* (project, document key) names now.

        ``None`` means the holder is gone: its project no longer exists, or its document
        is missing or damaged for good. A holder with an unsupported version or no
        readable claim key is left out, since it can't be told what it holds. Reads the projects
        in one query and the documents in another, both by primary key, and opens the
        documents with one cipher call.

        :raises EnvelopeCipherUnavailableError: When the documents can't be opened now.
        """
        targets: dict[tuple[str, str], str | None] = dict.fromkeys(holders)
        if not holders:
            return targets
        docs = SqlBetaFactoryDoc
        projects = {project for project, _ in holders}
        live = set(
            session.execute(
                select(SqlProject.id).where(
                    SqlProject.workspace_id == workspace, SqlProject.id.in_(projects)
                )
            ).scalars()
        )
        wanted: defaultdict[str, list[bytes]] = defaultdict(list)
        for project, key in sorted(holders):
            if project in live:
                wanted[project].append(key.encode())
        if not wanted:
            return targets
        found = list(
            session.execute(
                select(docs.project_id, docs.doc_key, _RAW_DOC_PAYLOAD)
                .with_hint(docs, "FORCE INDEX (PRIMARY)", "mysql")
                .where(
                    or_(
                        *(
                            and_(
                                docs.workspace_id == workspace,
                                docs.project_id == project,
                                docs.kind == pair.holder.code,
                                docs.doc_key.in_(keys),
                            )
                            for project, keys in wanted.items()
                        )
                    ),
                )
            )
        )
        payloads = _open_page(workspace, [row[2] for row in found])
        for row, payload in zip(found, payloads, strict=True):
            if payload is None:
                continue
            holder, target = (row.project_id, row.doc_key.decode()), payload.get(pair.key_field)
            if (
                type(payload.get("v")) is int
                and payload["v"] == 1
                and isinstance(target, str)
                and pair.claim.key.matches(target)
            ):
                targets[holder] = target
            else:
                del targets[holder]
        return targets

    def _holds(
        self, session: Session, workspace: int, pair: _Pair, holder: tuple[str, str], target: str
    ) -> bool:
        """Whether *holder* isn't known to be gone, so it keeps the claim *target*.

        :raises EnvelopeCipherUnavailableError: When the holder's document can't be
            opened now.
        """
        held = self._held_targets(session, workspace, pair, {holder})
        return holder not in held or held[holder] == target

    def _release(
        self,
        session: Session,
        workspace: int,
        holder: tuple[str, str],
        pair: _Pair,
        target: Any,
        now: int,
    ) -> None:
        """Delete the claim *target* while it names *holder*, freeing its place under the caps.

        :raises EnvelopeCipherUnavailableError: When the claim can't be opened now.
        """
        if not isinstance(target, str) or not pair.claim.key.matches(target):
            return
        pk = _doc_pk(workspace, WORKSPACE_SCOPE, pair.claim.code, target.encode())
        claim = _locked_payload(session, pk)
        if claim is not None and _claim_holder(pair, claim) == holder:
            session.execute(delete(SqlBetaFactoryDoc).where(*pk))
            self._count(session, workspace, WORKSPACE_SCOPE, pair.claim, -1, now)

    def _doc(self, project: str, kind: str, row: Any, payload: Any = _NOT_DECODED) -> Doc | None:
        try:
            key = row.doc_key.decode()
            if payload is _NOT_DECODED:
                spec = DOC_KINDS.get(kind)
                payload = _payload(
                    row[1], max_decoded_bytes=spec.max_decoded_bytes if spec else None
                )
            if isinstance(payload, EnvelopeDecodeError):
                raise payload
            _require_version(payload)
        except _UNREADABLE as error:
            _log_skipped(error, project, f"{kind} document with hex key {row.doc_key.hex()}")
            return None
        return Doc(project, kind, key, payload, row.updated_at, row.expires_day)

    def _event(
        self, project: str, stream: str, row: Any, payload: Any = _NOT_DECODED
    ) -> Event | None:
        try:
            if payload is _NOT_DECODED:
                payload = _payload(row[2])
            if isinstance(payload, EnvelopeDecodeError):
                raise payload
            _require_version(payload)
        except _UNREADABLE as error:
            _log_skipped(error, project, f"{stream} event {row.day}:{row.id}")
            return None
        return Event(project, stream, row.day, row.id, payload, row.created_at)

    def _upsert(
        self,
        session: Session,
        workspace: int,
        project: str,
        spec: DocKind,
        key: bytes,
        now: int,
        payload: dict[str, Any],
        *,
        insert_only: bool = False,
        exists: bool | None = None,
        ttl_days: int | None = None,
    ) -> None:
        """Write a document, counting new keys.

        :param insert_only: Insert without looking up or replacing an existing row.
        :param exists: Whether the caller found the row when it locked it; ``None``
            looks the row up here unless *insert_only* is set.
        :param ttl_days: Days until it expires; ``None`` uses its kind's time to live.
        """
        pk = _doc_pk(workspace, project, spec.code, key)
        if insert_only:
            exists = False
        elif exists is None:
            found = session.execute(
                select(SqlBetaFactoryDoc.updated_at).where(*pk).with_for_update()
            ).first()
            exists = found is not None
        _require_version(payload)
        ttl_days = spec.ttl_days if ttl_days is None else ttl_days
        expires = None if ttl_days is None else day_of(now) + ttl_days
        values = {"payload": payload, "updated_at": now, "expires_day": expires}
        if exists:
            if is_reserved_scope(project):
                self._count(session, workspace, project, spec, 0, now)
            session.execute(update(SqlBetaFactoryDoc).where(*pk).values(**values))
            return
        self._count(session, workspace, project, spec, 1, now)
        session.add(
            SqlBetaFactoryDoc(
                workspace_id=workspace,
                project_id=project,
                kind=spec.code,
                doc_key=key,
                **values,
            )
        )

    def _lock_kind(
        self, session: Session, workspace: int, project: str, spec: DocKind, now: int
    ) -> None:
        """Lock the kind counter, creating it at zero if this is its first write."""
        key = spec.code.to_bytes(2, "big")
        pk = _doc_pk(workspace, project, COUNTER_KIND_CODE, key)
        found = session.execute(
            select(SqlBetaFactoryDoc.updated_at).where(*pk).with_for_update()
        ).first()
        if found is None:
            # A competing insert loses its unique-key race and _write retries it.
            self._move_counter(session, workspace, project, key, 0, spec.cap, now)

    @staticmethod
    def _key_count(
        session: Session, workspace: int, project: str, spec: DocKind, prefix: str, limit: int
    ) -> int:
        """Count a bounded primary-key range without loading any payloads."""
        docs = SqlBetaFactoryDoc
        rows = session.execute(
            select(docs.doc_key)
            .prefix_with(_HINT, dialect="mysql")
            .with_hint(docs, "FORCE INDEX (PRIMARY)", "mysql")
            .where(
                docs.workspace_id == workspace,
                docs.project_id == project,
                docs.kind == spec.code,
                docs.doc_key >= prefix.encode(),
                docs.doc_key < _past_prefix(prefix),
            )
            .limit(limit)
        )
        return len(rows.all())

    def _count(
        self,
        session: Session,
        workspace: int,
        project: str,
        spec: DocKind,
        delta: int,
        now: int,
    ) -> None:
        """Move the (project, kind) and project counters by *delta*, refusing to pass a cap.

        Every path that deletes documents moves these counters in its transaction, or
        capped kinds would fill up for good. Kind counters lock before the total.
        """
        kind_key = spec.code.to_bytes(2, "big")
        self._move_counter(session, workspace, project, kind_key, delta, spec.cap, now)
        self._move_counter(
            session,
            workspace,
            project,
            _TOTAL_KEY,
            delta,
            min(PROJECT_DOC_CAP, spec.project_total_cap),
            now,
        )

    def _room(self, session: Session, workspace: int, project: str, spec: DocKind) -> int:
        """How many more documents of *spec* both caps allow, read under the counters' locks.

        It locks the kind's counter before the total, the order :meth:`_count` uses.
        """
        left = []
        for key, cap in (
            (spec.code.to_bytes(2, "big"), spec.cap),
            (_TOTAL_KEY, min(PROJECT_DOC_CAP, spec.project_total_cap)),
        ):
            stored = session.execute(
                select(type_coerce(SqlBetaFactoryDoc.payload, LargeBinary))
                .where(*_doc_pk(workspace, project, COUNTER_KIND_CODE, key))
                .with_for_update()
            ).scalar_one_or_none()
            left.append(cap - _counter_value(stored, workspace, project, key))
        return max(0, min(left))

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
            select(
                type_coerce(SqlBetaFactoryDoc.payload, LargeBinary),
                SqlBetaFactoryDoc.expires_day,
            )
            .where(*pk)
            .with_for_update()
        ).first()
        reserved = is_reserved_scope(project)
        if reserved and found is None and delta < 0:
            return
        count = (
            _counter_value(None if found is None else found[0], workspace, project, key) + delta
        )
        if cap is not None and delta > 0 and count > cap:
            limit = "total" if key == _TOTAL_KEY else _limit_name(int.from_bytes(key, "big"))
            raise BetaCapError(limit, cap)
        expires = None
        if reserved:
            if delta >= 0:
                expires = day_of(now) + _RESERVED_SCOPE_TTL_DAYS
            elif found is not None:
                expires = found.expires_day
        values = {
            "payload": {"v": 1, "n": max(0, count)},
            "updated_at": now,
            "expires_day": expires,
        }
        if found is not None:
            session.execute(update(SqlBetaFactoryDoc).where(*pk).values(**values))
            return
        session.add(
            SqlBetaFactoryDoc(
                workspace_id=workspace,
                project_id=project,
                kind=COUNTER_KIND_CODE,
                doc_key=key,
                **values,
            )
        )

    def _write(self, operation: str, callback: Callable[[Session], _T]) -> _T:
        """Run a write transaction, replaying once a lost race to insert the same new key."""
        for attempt in (0, 1):
            try:
                return run_write_transaction(self._session_immediate, operation, callback)
            except (IntegrityError, _KpiHeadAdvanced):
                if attempt:
                    raise
            except EnvelopeSizeError as exc:
                raise BetaValueTooLargeError(str(exc)) from exc
            except StatementError as exc:
                if isinstance(exc.orig, ValueError):
                    raise BetaValueTooLargeError(str(exc.orig)) from exc
                raise
        raise AssertionError("unreachable")
