"""The beta document kinds, event streams and work queues, with the limits the store enforces.

This is the one registry of stored codes: features add their entries here and keep
none of their own. Codes are stored and imported by name, so entries are append-only:
never rename, reuse or renumber one. Codes below 100 are the store's own.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from functools import cached_property


class Scope(Enum):
    """Where a kind's documents live."""

    #: Under the project's own id, so they go with the project.
    PROJECT = "project"
    #: Under each user's own scope id, so each user has their own caps and counters.
    USER = "user"
    #: Under the workspace's scope id, such as a reverse map that keeps a claim unique.
    WORKSPACE = "workspace"


@dataclass(frozen=True)
class KeyPart:
    """One ``:``-separated part of a document key.

    :param name: How the part reads in a key format, e.g. ``"id"``.
    :param pattern: The regular expression the part must match in full.
    :param example: A value it matches.
    """

    name: str
    pattern: str
    example: str


#: A uuid in its bare 32-character hex form.
ID = KeyPart("id", "[0-9a-f]{32}", "6f1c0b8e2d4a4f0e9b7a3c5d1e2f4a6b")
#: A sha256 hex digest, cut to its first 32 characters.
HASH = KeyPart("hash", "[0-9a-f]{32}", "9f86d081884c7d659a2feaa0c55ad015")
#: A non-negative integer, such as a revision, a position or a day.
REVISION = KeyPart("revision", "0|[1-9][0-9]{0,17}", "1")


def external_id(name: str, pattern: str, example: str) -> KeyPart:
    """An id another system issued, in the form *pattern* matches in full."""
    return KeyPart(name, pattern, example)


def literal(text: str) -> KeyPart:
    """A fixed word defined in code."""
    return KeyPart(repr(text), re.escape(text), text)


GIT_SHA = external_id("git_sha", "[0-9a-f]{40}", "0123456789abcdef0123456789abcdef01234567")
SLACK_ID = external_id("slack_id", "[A-Z0-9]{1,32}", "C0123456789")
SLACK_TS = external_id("slack_ts", r"[0-9]{1,12}\.[0-9]{1,8}", "1700000000.000100")
#: A session id in its public form, kept as an opaque token and never parsed.
SESSION_ID = external_id("session_id", "[0-9A-Za-z_-]{1,64}", "0e5d2c9a7b8f4e3d9c1a2b3c4d5e6f70")


@dataclass(frozen=True)
class KeyFormat:
    """The keys a document kind allows: any one of *shapes*, its parts joined by ``:``.

    Keys are stored as plain text and indexed, so they hold only opaque values: ids,
    hashes, revisions, other systems' ids and fixed words. A name, title, path, URL or
    anything a person or agent wrote goes in the encrypted payload instead.
    """

    shapes: tuple[tuple[KeyPart, ...], ...]

    @cached_property
    def _pattern(self) -> re.Pattern[str]:
        return re.compile(
            "|".join(
                "(?:" + ":".join(f"(?:{part.pattern})" for part in shape) + ")"
                for shape in self.shapes
            )
        )

    def matches(self, key: str) -> bool:
        """Whether *key* has one of this format's shapes."""
        return self._pattern.fullmatch(key) is not None

    def example(self) -> str:
        """A key of the first shape."""
        return ":".join(part.example for part in self.shapes[0])

    def __str__(self) -> str:
        return " | ".join(":".join(part.name for part in shape) for shape in self.shapes)


def key_format(*parts: KeyPart) -> KeyFormat:
    """Keys of these parts, in order, joined by ``:``."""
    return KeyFormat((parts,))


def one_of(*formats: KeyFormat) -> KeyFormat:
    """Keys of any of these formats."""
    return KeyFormat(tuple(shape for format_ in formats for shape in format_.shapes))


@dataclass(frozen=True)
class OwnedBy:
    """The project document that owns a document kept outside the project's scope.

    Deleting the project removes each owner document together with the document its
    payload's *key_field* names, while that one's payload still names the project
    (``project_id``).

    :param kind: The owner's kind, which lives under the project.
    :param key_field: The owner's payload field holding the owned document's key.
    """

    kind: str
    key_field: str

    def __str__(self) -> str:
        return f"{self.kind}.{self.key_field}"


@dataclass(frozen=True)
class DocKind:
    """A document kind.

    :param code: Stored kind code.
    :param cap: Most documents one scope keeps of this kind.
    :param key: What its document keys may hold.
    :param scope: Where its documents live. A kind outside the project's scope needs a
        TTL or an owner. User kinds always need a TTL of at most 30 days, so
        deleting their preference cannot leave documents behind indefinitely.
    :param writes_per_second: Per-pod token-bucket refill for each (scope, kind).
    :param burst: Per-pod token-bucket size.
    :param ttl_days: Days a document lives after its last write; ``None`` lives with
        its scope.
    :param owned_by: For a kind outside the project's scope, the project document it
        goes with when the project is deleted.
    """

    code: int
    cap: int
    key: KeyFormat
    scope: Scope = Scope.PROJECT
    writes_per_second: float = 2.0
    burst: int = 20
    ttl_days: int | None = None
    owned_by: OwnedBy | None = None

    def __post_init__(self) -> None:
        if self.scope is Scope.USER and (self.ttl_days is None or not 0 < self.ttl_days <= 30):
            raise ValueError(f"user kind {self.code} needs ttl_days between 1 and 30")
        if self.scope is Scope.PROJECT:
            if self.owned_by is not None:
                raise ValueError(f"kind {self.code} lives under a project, so it has no owner")
        elif self.ttl_days is None and self.owned_by is None:
            raise ValueError(
                f"kind {self.code} lives outside a project, so it needs ttl_days or owned_by"
            )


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


#: The store's own per-(scope, kind) and per-scope document counters.
COUNTER_KIND_CODE = 0
#: Queue items that ran out of attempts, kept as documents until they expire.
DEAD_LETTER_KIND_CODE = 1
#: Worker leases, one queue row per worker.
LEASE_QUEUE_CODE = 0
#: The first code a feature's kind, stream or queue may take.
FEATURE_CODE_MIN = 100

#: Feature document kinds by name.
DOC_KINDS: dict[str, DocKind] = {
    # KPI revisions: the project's, and each identity's.
    "kpi_rev": DocKind(code=100, cap=1_000, key=key_format(REVISION)),
    "role_kpi_rev": DocKind(code=101, cap=5_000, key=key_format(ID, REVISION)),
    # Rebuilt from ticket events: ticket, then position.
    "stage_moves": DocKind(code=102, cap=20_000, key=key_format(ID, REVISION)),
    # Keyed by the sha256 of the PR's canonical URL; the URL is in the payload.
    "merged_prs": DocKind(code=103, cap=2_000, key=key_format(HASH)),
    "line_stats": DocKind(code=104, cap=5_000, key=key_format(GIT_SHA)),
    "slack_binding": DocKind(code=105, cap=50, key=key_format(ID)),
    # Binding, then the thread's or message's Slack timestamp.
    "slack_thread": DocKind(code=106, cap=10_000, key=key_format(ID, SLACK_TS), ttl_days=30),
    "slack_msg": DocKind(code=107, cap=20_000, key=key_format(ID, SLACK_TS), ttl_days=30),
    "mandate_proposal": DocKind(code=108, cap=50, key=key_format(ID)),
    "attention": DocKind(
        code=109, cap=500, key=key_format(SESSION_ID), scope=Scope.USER, ttl_days=30
    ),
    # Keyed by the sha256 of the memory's path; the path is in the payload.
    "memory": DocKind(code=110, cap=1_000, key=key_format(HASH)),
    # Day, then root session.
    "cost_day": DocKind(code=111, cap=20_000, key=key_format(REVISION, SESSION_ID), ttl_days=400),
    # The current KPI revision: the project's, or an identity's.
    "kpi_head": DocKind(
        code=112, cap=50, key=one_of(key_format(literal("project")), key_format(ID))
    ),
    "merged_prs_refresh": DocKind(code=113, cap=1, key=key_format(literal("refresh"))),
    # Channel to binding, so each channel is claimed once. A TTL would release a live
    # binding's claim, so it goes with its binding instead.
    "slack_channel": DocKind(
        code=114,
        cap=10_000,
        key=key_format(SLACK_ID),
        scope=Scope.WORKSPACE,
        owned_by=OwnedBy("slack_binding", "channel_id"),
    ),
}


def check_doc_kinds(registry: Mapping[str, DocKind]) -> None:
    """Refuse *registry* if a kind's owner isn't one of its kinds living under a project.

    :raises ValueError: Naming the first such kind.
    """
    for name, kind in registry.items():
        owner = kind.owned_by
        if owner is not None and (
            owner.kind not in registry or registry[owner.kind].scope is not Scope.PROJECT
        ):
            raise ValueError(f"{name}'s owner {owner.kind!r} isn't a kind under a project")


check_doc_kinds(DOC_KINDS)

#: Feature event streams by name.
EVENT_STREAMS: dict[str, EventStream] = {
    "usage": EventStream(code=100, ttl_days=30),
    # Integer micro-dollar deltas, folded into ``cost_day`` documents.
    "cost": EventStream(code=101, ttl_days=30),
    "slack_audit": EventStream(code=102, ttl_days=90),
}

#: Feature work queues by name.
QUEUES: dict[str, WorkQueue] = {
    "slack_out": WorkQueue(code=100),
}
