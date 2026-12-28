"""The beta document kinds and event streams, with the limits the store enforces.

This is the one registry of stored codes: features add their entries here and keep
none of their own. Codes are stored and imported by name, so entries are append-only:
never rename, reuse or renumber one. Codes below 100 are the store's own.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, fields
from enum import Enum
from functools import cached_property
from typing import Any


class Scope(Enum):
    """Where a kind's documents live."""

    #: Under the project's own id, so they go with the project.
    PROJECT = "project"
    #: Under each user's own scope id, so each user has their own caps and counters.
    USER = "user"
    #: Under the workspace's scope id, shared by all of the workspace's projects.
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
#: A non-negative integer, such as a revision or a position. Its width varies, so keys
#: don't sort by its value.
REVISION = KeyPart("revision", "0|[1-9][0-9]{0,17}", "1")
#: A UTC day, counted in days since the Unix epoch and padded with zeros to six digits,
#: so keys sort by day.
DAY = KeyPart("day", "[0-9]{6}", "020790")


def external_id(name: str, pattern: str, example: str) -> KeyPart:
    """An id another system issued, in the form *pattern* matches in full."""
    return KeyPart(name, pattern, example)


def literal(text: str) -> KeyPart:
    """A fixed word defined in code."""
    return KeyPart(repr(text), re.escape(text), text)


GIT_SHA = external_id("git_sha", "[0-9a-f]{40}", "0123456789abcdef0123456789abcdef01234567")
SLACK_ID = external_id("slack_id", "[A-Z0-9]{1,32}", "C0123456789")
SLACK_TS = external_id("slack_ts", r"[0-9]{1,12}\.[0-9]{1,8}", "1700000000.000100")
#: Top-level hourly reply markers use this non-numeric thread component, never a Slack timestamp.
SLACK_TOP_LEVEL = "top-level"
#: A session id in its public form, kept as an opaque token and never parsed.
SESSION_ID = external_id("session_id", "[0-9A-Za-z_-]{1,64}", "0e5d2c9a7b8f4e3d9c1a2b3c4d5e6f70")

#: An opaque id for one reply from a deployment's reply tool.
REPLY_ID = external_id("reply_id", "[0-9a-z-]{1,64}", "reply-0e5d2c9a7b8f")
#: An hourly marker prefix, padded so that keys sort by UTC hour.
HOUR = KeyPart("hour", "h[0-9]{7}", "h0500000")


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
class HeldBy:
    """The project documents that hold a workspace-wide claim.

    A claim keeps one key, such as a Slack channel, to one project document in the
    workspace. The claim and its holder are written and deleted together. A claim whose
    holder is gone is released by the retention sweep, or expires.

    :param kind: The holder's kind, which lives under a project.
    :param key_field: The holder's payload field that names the claim's key.
    """

    kind: str
    key_field: str

    def __str__(self) -> str:
        return f"{self.kind}.{self.key_field}"


#: Most documents one project keeps across its kinds.
PROJECT_DOC_CAP = 50_000


@dataclass(frozen=True)
class DocKind:
    """A document kind.

    :param code: Stored kind code.
    :param cap: Most documents one scope keeps of this kind.
    :param key: What its document keys may hold.
    :param scope: Where its documents live. A kind outside the project's scope needs a
        TTL, since deleting the project doesn't remove it. User kinds always need a TTL
        of at most 30 days, so deleting their preference cannot leave documents behind
        indefinitely.
    :param writes_per_second: Per-pod token-bucket refill for each (scope, kind).
    :param burst: Per-pod token-bucket size.
    :param ttl_days: Days a document lives after its last write; ``None`` lives with
        its scope.
    :param project_total_cap: Shared total allowed when this kind inserts a new key.
        Build rows stop at 40,000 so ordinary writes retain headroom.
    :param held_by: For a workspace-wide claim, the project documents that hold it.
        The retention sweep renews a held claim, so only one whose holder is gone, or
        that the sweep can't check for *ttl_days*, expires.
    :param max_decoded_bytes: Largest JSON a document may decompress to, read as damaged
        beyond it; ``None`` keeps the envelope's limit.
    """

    code: int
    cap: int
    key: KeyFormat
    scope: Scope = Scope.PROJECT
    writes_per_second: float = 2.0
    burst: int = 20
    ttl_days: int | None = None
    held_by: HeldBy | None = None
    project_total_cap: int = PROJECT_DOC_CAP
    max_decoded_bytes: int | None = None

    def __post_init__(self) -> None:
        if self.held_by is not None and self.scope is not Scope.WORKSPACE:
            raise ValueError(f"kind {self.code} isn't workspace-wide, so nothing holds it")
        if self.scope is Scope.USER and (self.ttl_days is None or not 0 < self.ttl_days <= 30):
            raise ValueError(f"user kind {self.code} needs ttl_days between 1 and 30")
        if self.scope is not Scope.PROJECT and self.ttl_days is None:
            raise ValueError(f"kind {self.code} lives outside a project, so it needs ttl_days")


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


#: The store's own per-(scope, kind) and per-scope document counters.
COUNTER_KIND_CODE = 0
#: Reserved for old dead-letter documents. Never reuse this kind code.
DEAD_LETTER_KIND_CODE = 1
#: Worker leases, one queue row per worker.
LEASE_QUEUE_CODE = 0
#: Queue code 100 held slack_out. It must never be reused.
RESERVED_QUEUE_CODES = frozenset({100})
#: The first code a feature's kind or stream may take.
FEATURE_CODE_MIN = 100

#: Largest JSON one connection rule may hold, enforced on read and write. It keeps a
#: 50-rule page to about 200 KiB of JSON for the server to encode.
CONNECTION_RULE_MAX_BYTES = 4 * 1024
#: Largest JSON one delivery receipt or watcher checkpoint may hold, enforced on read
#: and write. Provider ids and cursors are far smaller.
DELIVERY_RECORD_MAX_BYTES = 16 * 1024
#: Largest JSON a destination's delivery backlog may hold: room for about 1,500 rules.
DELIVERY_BACKLOG_MAX_BYTES = 256 * 1024


def fields_with_extensions(
    model: type[Any], payload: dict[str, Any], *, version: int | None = None
) -> dict[str, Any]:
    """Split a stored payload into *model*'s fields and an ``extra`` of the fields it
    doesn't know, so a reader keeps what a newer writer added.

    :param version: The payload's required ``"v"``, which ``extra`` then leaves out.
    :raises ValueError: When *payload* isn't an object or has another version.
    """
    if not isinstance(payload, dict):
        raise ValueError("Stored document fields must be objects")
    if version is not None and (type(payload.get("v")) is not int or payload["v"] != version):
        raise ValueError("Unsupported stored document version")
    known = {definition.name for definition in fields(model)} - {"extra"}
    values = {key: value for key, value in payload.items() if key in known}
    values["extra"] = {
        key: value
        for key, value in payload.items()
        if key not in known and key != "extra" and (version is None or key != "v")
    }
    return values


def payload_with_extensions(
    values: dict[str, Any], *, version: int | None = None
) -> dict[str, Any]:
    """A record's fields, from ``asdict``, with the ``extra`` ones put back for storing.

    A field named ``extra`` is dropped, as :func:`fields_with_extensions` never reads one.

    :param version: The ``"v"`` to store, if any.
    """
    stored = {key: value for key, value in values["extra"].items() if key != "extra"}
    stored.update((key, value) for key, value in values.items() if key != "extra")
    return stored if version is None else {**stored, "v": version}


#: Feature document kinds by name. A later change brings back the Inbox's attention
#: list, so its code, 109, stays reserved. Never give it to another kind.
DOC_KINDS: dict[str, DocKind] = {
    # KPI revisions: the project's, and each identity's.
    "kpi_rev": DocKind(code=100, cap=1_000, key=key_format(REVISION)),
    "role_kpi_rev": DocKind(code=101, cap=5_000, key=key_format(ID, REVISION)),
    # Rebuilt from ticket events: ticket, then position.
    "stage_moves": DocKind(code=102, cap=20_000, key=key_format(ID, REVISION)),
    # Keyed by the sha256 of the PR's canonical URL; the URL is in the payload.
    "merged_prs": DocKind(
        code=103,
        cap=4_000,
        key=key_format(ID, HASH),
        writes_per_second=100,
        burst=200,
        project_total_cap=40_000,
    ),
    "line_stats": DocKind(code=104, cap=5_000, key=key_format(GIT_SHA)),
    # The project counter enforces one binding in the channel claim transaction.
    "slack_binding": DocKind(code=105, cap=1, key=key_format(ID)),
    # Room for multiple scopes per provider while bounding project watcher inventory.
    # A rule stays small, so a page of them stays small to decode and to return.
    "connection_rule": DocKind(
        code=122, cap=100, key=key_format(ID), max_decoded_bytes=CONNECTION_RULE_MAX_BYTES
    ),
    # One per rule. Every accepted page writes its rule's checkpoint and its destination's
    # receipts, so their write tokens leave room for a full set of rules polling together.
    "watcher_checkpoint": DocKind(
        code=126,
        cap=100,
        key=key_format(ID),
        writes_per_second=10,
        burst=100,
        max_decoded_bytes=DELIVERY_RECORD_MAX_BYTES,
    ),
    "pending_delivery": DocKind(
        code=127,
        cap=10_000,
        key=key_format(external_id("digest", "[0-9a-f]{64}", "0" * 64)),
        writes_per_second=10,
        burst=100,
        max_decoded_bytes=DELIVERY_RECORD_MAX_BYTES,
    ),
    "delivery_backlog": DocKind(
        code=128,
        cap=1,
        key=key_format(literal("backlog")),
        max_decoded_bytes=DELIVERY_BACKLOG_MAX_BYTES,
    ),
    # Each forwarded connection event, then each hour's forward counts for the project and
    # for each rule. The purge drops a document the day after its TTL ends, so at 60 forwards
    # an hour, up to 8 days of records and 2 days of counters come to about 14,400, under half
    # of the cap.
    "connection_forward": DocKind(
        code=129,
        cap=32_000,
        key=one_of(
            key_format(external_id("digest", "[0-9a-f]{64}", "0" * 64)),
            key_format(HOUR, literal("project")),
            key_format(HOUR, ID),
        ),
        ttl_days=7,
    ),
    # Binding, then the thread's Slack timestamp.
    "slack_thread": DocKind(code=106, cap=10_000, key=key_format(ID, SLACK_TS), ttl_days=30),
    # Two documents per reply, enough for 20 replies an hour over 30 days. Slack and GitHub
    # replies share the kind and its hourly project limit; a GitHub item is its issue's hash.
    "slack_msg": DocKind(
        code=107,
        cap=30_000,
        key=one_of(
            key_format(literal("r"), REPLY_ID),
            key_format(HOUR, SLACK_ID, SLACK_TS, REPLY_ID),
            key_format(HOUR, SLACK_ID, literal(SLACK_TOP_LEVEL), REPLY_ID),
            key_format(HOUR, literal("github"), HASH, REPLY_ID),
        ),
        ttl_days=30,
    ),
    "work_rules_proposal": DocKind(code=123, cap=50, key=key_format(ID), ttl_days=90),
    "work_rules_outcome": DocKind(code=124, cap=100, key=key_format(ID), ttl_days=30),
    # Each Lead session's newest proposal and whether it still waits; only that one
    # can be accepted, so a proposal this doesn't name stays inert.
    "work_rules_current": DocKind(code=125, cap=1_000, key=key_format(SESSION_ID), ttl_days=90),
    "mandate_proposal": DocKind(code=108, cap=50, key=key_format(ID)),
    # How a person resolved a mandate proposal, and its text, keyed by its id, so its
    # chat card can still show them once the proposal is gone. Each holds up to a
    # mandate's 32 KB.
    "mandate_outcome": DocKind(code=121, cap=100, key=key_format(ID), ttl_days=30),
    # Keyed by the sha256 of the memory's path; the path is in the payload.
    "memory": DocKind(code=110, cap=1_000, key=key_format(HASH)),
    # Day, then root session. Each holds that session tree's integer micro-dollar
    # total for the day, which ``omnigent.factory.beta.cost`` adds to in place.
    "cost_day": DocKind(code=111, cap=20_000, key=key_format(DAY, SESSION_ID), ttl_days=400),
    # The current KPI revision: the project's, or an identity's.
    "kpi_head": DocKind(
        code=112, cap=50, key=one_of(key_format(literal("project")), key_format(ID))
    ),
    "merged_prs_refresh": DocKind(code=113, cap=1, key=key_format(literal("refresh"))),
    # Channel to binding, so each channel is linked to one project in the workspace.
    "slack_channel": DocKind(
        code=114,
        cap=10_000,
        key=key_format(SLACK_ID),
        scope=Scope.WORKSPACE,
        ttl_days=30,
        held_by=HeldBy("slack_binding", "channel_id"),
    ),
    # One rolling read window per source project, retained through a short outage.
    "board_read_window": DocKind(code=115, cap=500, key=key_format(ID), ttl_days=2),
    "ticket_intake_window": DocKind(code=116, cap=500, key=key_format(ID), ttl_days=2),
    "spend_attribution": DocKind(
        code=117,
        cap=20_000,
        key=one_of(
            key_format(ID, literal("r"), ID),
            key_format(ID, literal("r"), literal("orchestrator")),
            key_format(ID, literal("t"), ID),
            key_format(
                ID,
                literal("a"),
                external_id("session_id", "[0-9A-Za-z_-]{1,53}", SESSION_ID.example),
                DAY,
                ID,
            ),
            key_format(
                ID,
                literal("l"),
                external_id("session_id", "[0-9A-Za-z_-]{1,60}", SESSION_ID.example),
                ID,
            ),
            key_format(ID, literal("a"), literal("i"), ID, DAY, ID),
            key_format(ID, literal("l"), literal("i"), ID, ID),
            key_format(ID, literal("c"), ID),
            key_format(ID, literal("s"), DAY, SESSION_ID),
        ),
        writes_per_second=100,
        burst=200,
        project_total_cap=40_000,
    ),
    "spend_attribution_head": DocKind(
        code=118,
        cap=3,
        key=key_format(external_id("days", r"[1-9][0-9]?|[1-3][0-9]{2}|400", "30")),
        writes_per_second=100,
        burst=200,
        project_total_cap=40_000,
    ),
    "merged_prs_cursor": DocKind(
        code=120, cap=2_000, key=key_format(HASH), writes_per_second=10, burst=50, ttl_days=1
    ),
    "merged_prs_staging": DocKind(
        code=119,
        cap=2_000,
        key=key_format(ID, ID, HASH),
        writes_per_second=100,
        burst=200,
        project_total_cap=40_000,
    ),
}


def check_doc_kinds(registry: Mapping[str, DocKind]) -> None:
    """Refuse *registry* on duplicate or reserved codes, or a claim holder outside a project.

    :raises ValueError: Naming the first duplicate or reserved code, or such claim.
    """
    seen: dict[int, str] = {}
    for name, kind in registry.items():
        if kind.code < FEATURE_CODE_MIN:
            raise ValueError(f"kind code {kind.code} is reserved ({name!r} may not use it)")
        if kind.code in seen:
            raise ValueError(
                f"kind code {kind.code} is shared by {seen[kind.code]!r} and {name!r}"
            )
        seen[kind.code] = name
    for name, kind in registry.items():
        holder = kind.held_by
        if holder is not None and (
            holder.kind not in registry or registry[holder.kind].scope is not Scope.PROJECT
        ):
            raise ValueError(f"{name}'s holder {holder.kind!r} isn't a kind under a project")


check_doc_kinds(DOC_KINDS)

#: Retired stream codes. Never reuse one for another stream.
RESERVED_STREAM_CODES = frozenset({101})

#: Feature event streams by name.
EVENT_STREAMS: dict[str, EventStream] = {
    "usage": EventStream(code=100, ttl_days=30),
    "slack_audit": EventStream(code=102, ttl_days=90),
    "board_reads": EventStream(code=103, ttl_days=30),
    "ticket_intakes": EventStream(code=104, ttl_days=30),
    "work_rules_audit": EventStream(code=105, ttl_days=90),
}


def check_event_streams(registry: Mapping[str, EventStream]) -> None:
    """Refuse *registry* on duplicate or reserved stream codes.

    :raises ValueError: Naming the first duplicate or reserved code.
    """
    seen: dict[int, str] = {}
    for name, stream in registry.items():
        if stream.code < FEATURE_CODE_MIN or stream.code in RESERVED_STREAM_CODES:
            raise ValueError(f"stream code {stream.code} is reserved ({name!r} may not use it)")
        if stream.code in seen:
            raise ValueError(
                f"stream code {stream.code} is shared by {seen[stream.code]!r} and {name!r}"
            )
        seen[stream.code] = name


check_event_streams(EVENT_STREAMS)
