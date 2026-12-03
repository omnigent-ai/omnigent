"""The beta document kinds and event streams, with the limits the beta store enforces.

Codes are stored, so they are append-only: never reuse or renumber one.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class DocKind:
    """A document kind.

    :param code: Stored kind code.
    :param cap: Most documents one project (or reserved scope) keeps of this kind.
    :param writes_per_second: Per-pod token-bucket refill for each (project, kind).
    :param burst: Per-pod token-bucket size.
    :param ttl_days: Days a document lives after its last write; ``None`` lives with the project.
    """

    code: int
    cap: int
    writes_per_second: float = 2.0
    burst: int = 20
    ttl_days: int | None = None


@dataclass(frozen=True)
class EventStream:
    """An event stream.

    :param code: Stored stream code.
    :param ttl_days: Days its events are kept.
    :param day_cap: Most events per (project, stream, day), counted on each pod.
    :param rows_per_second: Per-pod token-bucket refill for each (project, stream).
    :param burst: Per-pod token-bucket size.
    """

    code: int
    ttl_days: int
    day_cap: int = 50_000
    rows_per_second: float = 5.0
    burst: int = 50


@dataclass(frozen=True)
class WorkQueue:
    """A leased work queue.

    :param code: Stored queue code.
    :param max_attempts: Claims an item gets before it becomes a dead letter.
    :param lease_seconds: How long a claim holds an item before it is due again.
    :param backoff_seconds: The first retry's delay; each later retry doubles it.
    :param writes_per_second: Per-pod token-bucket refill for each (project, queue).
    :param burst: Per-pod token-bucket size.
    """

    code: int
    max_attempts: int = 5
    lease_seconds: int = 60
    backoff_seconds: int = 30
    writes_per_second: float = 2.0
    burst: int = 20


#: The store's own per-(project, kind) and per-project document counters.
COUNTER_KIND_CODE = 0
#: Queue items that ran out of attempts, kept as documents until they expire.
DEAD_LETTER_KIND_CODE = 1
#: Worker leases, one queue row per worker.
LEASE_QUEUE_CODE = 0

#: Feature document kinds by name. Codes are append-only.
DOC_KINDS: dict[str, DocKind] = {}

#: Feature event streams by name. Codes are append-only.
EVENT_STREAMS: dict[str, EventStream] = {}

#: Feature work queues by name. Codes are append-only.
QUEUES: dict[str, WorkQueue] = {}
