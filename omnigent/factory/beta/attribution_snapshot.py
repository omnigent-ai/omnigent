"""Read immutable spend groups through their completed generation's head.

The snapshot builder owns source scans. Each page uses one primary-key range
between two exact head lookups, including the first page.
"""

import base64
import binascii
import contextlib
import json
import logging
import re
import time
import uuid
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from omnigent.db.beta_factory_models import BETA_FACTORY_DOC_KEY_MAX_BYTES
from omnigent.db.db_models import DEFAULT_WORKSPACE_ID, current_workspace_id, workspace_scope
from omnigent.factory.beta.cost import SPEND_DAYS_MAX
from omnigent.factory.beta.kinds import DOC_KINDS
from omnigent.factory.beta.store import (
    PAGE_MAX,
    BetaCapError,
    BetaRateLimitError,
    BetaStoreError,
    BetaUnreadableDocumentError,
    WorkerLease,
    day_of,
)
from omnigent.factory.identity_store import api_identity_id, identity_key
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY

if TYPE_CHECKING:
    from omnigent.factory.runtime import FactoryRuntime

_logger = logging.getLogger(__name__)

ROWS_KIND = "spend_attribution"
HEAD_KIND = "spend_attribution_head"
STEP_READ_MAX = 600
STEP_WRITE_MAX = 200
CLEANUP_MAX = 200
LEASE_SECONDS = 60
STEP_SECONDS = 10
HEAD_MAX = 3


class SnapshotUnavailable(BetaStoreError):
    """No complete readable generation can serve this window yet."""


class _IntermediateBuildError(SnapshotUnavailable):
    """Persisted build data cannot be replayed safely."""


class SnapshotCursorError(BetaStoreError):
    """A cursor cannot continue this dimension, window or generation."""


class SnapshotHead(BaseModel):
    """Complete public metadata copied atomically when a generation finishes."""

    model_config = ConfigDict(strict=True, extra="ignore", allow_inf_nan=False)
    v: Literal[1]
    generation: str = Field(pattern=r"^[0-9a-f]{32}$")
    days: int = Field(ge=1, le=SPEND_DAYS_MAX)
    first_day: int
    last_day: int
    as_of: float
    started_at: float
    building: bool = False
    unit: Literal["micro_usd"] = "micro_usd"
    total_micros: int
    unattributed_role_micros: int
    unattributed_ticket_micros: int
    partial: bool
    skipped: int = Field(ge=0)
    skipped_by_source: dict[str, int]
    approximate: Literal[True]
    approximation_reasons: list[str]
    limitations: str

    @model_validator(mode="after")
    def consistent_metadata(self) -> "SnapshotHead":
        if self.last_day - self.first_day + 1 != self.days:
            raise ValueError("Snapshot window does not match days")
        if any(value < 0 for value in self.skipped_by_source.values()):
            raise ValueError("Snapshot skip counts cannot be negative")
        if sum(self.skipped_by_source.values()) != self.skipped:
            raise ValueError("Snapshot skip counts do not reconcile")
        if self.skipped and not self.partial:
            raise ValueError("A snapshot with skipped rows is partial")
        return self


class CostPlan(BaseModel):
    """One accepted cost's fixed, conserved allocation during a build."""

    model_config = ConfigDict(strict=True, extra="ignore")
    v: Literal[1] = 1
    micros: int
    role: str | None
    shares: dict[str, int]
    weights_capped: bool = False
    skips: dict[str, int] = Field(default_factory=dict)

    @model_validator(mode="after")
    def conserved(self) -> "CostPlan":
        if self.role is not None and identity_key(self.role) is None:
            raise ValueError("Invalid allocation role")
        if len(self.shares) > 20 or any(
            identity_key(key) is None or key == "orchestrator" for key in self.shares
        ):
            raise ValueError("Invalid allocation tickets")
        if self.shares and sum(self.shares.values()) != self.micros:
            raise ValueError("Allocation does not conserve its cost")
        if any(value < 0 for value in self.skips.values()):
            raise ValueError("Invalid allocation skip count")
        return self


def _plan(payload: dict[str, Any]) -> CostPlan:
    try:
        return CostPlan.model_validate(payload)
    except ValidationError as exc:
        raise _IntermediateBuildError("The building snapshot cannot be read safely") from exc


def _cursor(project: str, dimension: str, head: SnapshotHead, last: str) -> str:
    return base64.urlsafe_b64encode(
        json.dumps([2, project, dimension, head.days, head.generation, last]).encode()
    ).decode()


def _after(project: str, dimension: str, days: int, cursor: str | None) -> tuple[str, str] | None:
    if cursor is None:
        return None
    try:
        if not isinstance(cursor, str) or not 1 <= len(cursor) <= 2048:
            raise ValueError()
        decoded = json.loads(base64.b64decode(cursor, altchars=b"-_", validate=True))
        if (
            not isinstance(decoded, list)
            or len(decoded) != 6
            or [type(value) for value in decoded] != [int, str, str, int, str, str]
            or decoded[1:4] != [project, dimension, days]
            or _generation(decoded[4]) is None
        ):
            raise ValueError()
        prefix = f"{decoded[4]}:{'r' if dimension == 'role' else 't'}:"
        if decoded[0] == 1:
            if identity_key(decoded[5]) is None or (
                dimension == "ticket" and decoded[5] == "orchestrator"
            ):
                raise ValueError()
            physical_key = (prefix + decoded[5]).encode()
        elif decoded[0] == 2:
            physical_key = bytes.fromhex(decoded[5])
            if not physical_key.startswith(prefix.encode()) or not (
                len(prefix) < len(physical_key) <= BETA_FACTORY_DOC_KEY_MAX_BYTES
            ):
                raise ValueError()
        else:
            raise ValueError()
        return decoded[4], physical_key.hex()
    except (ValueError, TypeError, UnicodeError, binascii.Error) as exc:
        raise SnapshotCursorError("Invalid attribution cursor for this snapshot") from exc


def read_snapshot(
    runtime: "FactoryRuntime",
    project: str,
    *,
    dimension: str,
    days: int = 30,
    after: str | None = None,
    limit: int = 50,
    _ticket_id: str | None = None,
) -> dict[str, Any]:
    """Read one completed generation without reconstructing its sources.

    A replaced or missing head refuses a page, including replacement during its
    group read. Midnight does not change a completed snapshot's fixed window.
    Totals and source skips describe the generation; page_skipped counts only
    damaged groups omitted from this page. Either kind of damage marks it partial.
    """
    if (
        dimension not in {"role", "ticket"}
        or type(days) is not int
        or not 1 <= days <= SPEND_DAYS_MAX
        or type(limit) is not int
        or not 1 <= limit <= PAGE_MAX
    ):
        raise SnapshotCursorError("Invalid attribution dimension, days or limit")
    continuation = _after(project, dimension, days, after)
    try:
        saved = runtime.beta.get_doc(project, HEAD_KIND, str(days), require_readable=True)
        head = _finished_head(saved.payload, days) if saved is not None else None
        if head is None:
            raise ValueError("No valid finished snapshot head")
    except (BetaUnreadableDocumentError, ValidationError, ValueError) as exc:
        raise SnapshotUnavailable(
            "This hasn't been calculated yet; an Editor can refresh it"
        ) from exc
    prefix = f"{head.generation}:{'r' if dimension == 'role' else 't'}:"
    if continuation is not None and continuation[0] != head.generation:
        raise SnapshotCursorError("Invalid attribution cursor for this snapshot")
    exact_unreadable = 0
    if _ticket_id is None:
        page = runtime.beta.list_docs(
            project,
            ROWS_KIND,
            prefix=prefix,
            after=continuation[1] if continuation is not None else None,
            limit=limit,
            require_enabled=True,
        )
        rows, skipped, next_cursor = page.items, page.unreadable, page.next_cursor
    else:
        if dimension != "ticket" or identity_key(_ticket_id) != _ticket_id:
            raise SnapshotCursorError("Invalid ticket for this snapshot")
        try:
            row = runtime.beta.get_doc(
                project, ROWS_KIND, prefix + _ticket_id, require_readable=True
            )
        except BetaUnreadableDocumentError:
            row, exact_unreadable = None, 1
        rows, skipped, next_cursor = [row] if row is not None else [], exact_unreadable, None
    try:
        latest = runtime.beta.get_doc(project, HEAD_KIND, str(days), require_readable=True)
        latest_head = _finished_head(latest.payload, days) if latest is not None else None
    except BetaUnreadableDocumentError as exc:
        raise SnapshotUnavailable("The attribution snapshot changed; restart from page 1") from exc
    if latest_head is None or latest_head.generation != head.generation:
        raise SnapshotUnavailable("The attribution snapshot changed; restart from page 1")
    field = "identity_id" if dimension == "role" else "ticket_id"
    items: list[dict[str, Any]] = []
    for row in rows:
        key = row.key.removeprefix(prefix)
        if (
            not row.key.startswith(prefix)
            or identity_key(key) is None
            or (dimension == "ticket" and key == "orchestrator")
            or type(row.payload.get("v")) is not int
            or row.payload["v"] != 1
            or type(row.payload.get("micros")) is not int
        ):
            skipped += 1
            continue
        items.append({field: key, "micros": row.payload["micros"]})
    return {
        **head.model_dump(exclude={"v", "days"}),
        "partial": head.partial or bool(skipped),
        "page_skipped": skipped,
        "totals_scope": "generation",
        "items": items,
        "next_cursor": _cursor(project, dimension, head, next_cursor)
        if next_cursor is not None
        else None,
    }


def read_ticket_snapshot(
    runtime: "FactoryRuntime", project: str, ticket_id: str, *, days: int = 30
) -> dict[str, Any]:
    """Read one ticket's immutable allocation, with no group/source scan or build."""
    page = read_snapshot(runtime, project, dimension="ticket", days=days, _ticket_id=ticket_id)
    items = page.pop("items")
    page.pop("next_cursor")
    # Absence is a known zero only when the generation has no source/group damage.
    micros = items[0]["micros"] if items else None if page["partial"] else 0
    return {**page, "ticket_id": ticket_id, "micros": micros}


def _staging_session(runtime: "FactoryRuntime", session_id: str, *, activity: bool) -> str:
    # Reserve the compact marker so a raw link prefix cannot include compact rows.
    if (
        session_id != "i"
        and len(session_id) <= (53 if activity else 60)
        and re.fullmatch(r"[0-9A-Za-z_-]+", session_id)
    ):
        return session_id
    stored = runtime._session_ids().to_stored(session_id)
    return f"i:{stored}" if stored is not None else session_id


class SnapshotRefreshConflict(BetaStoreError):
    """Another refresh owns the project's snapshot build."""


class _StepFull(Exception):
    """The next source item's worst case would exceed this step's budget."""


class StepBudget:
    """Reserve reads and logical document writes before starting a source item.

    Document writes can also mutate accounting or queue rows in the same transaction.
    """

    def __init__(self) -> None:
        self.reads = 0
        self.writes = 0
        self.deadline = time.monotonic() + STEP_SECONDS

    def reserve(self, *, reads: int, writes: int) -> None:
        if (
            self.reads + reads > STEP_READ_MAX
            or self.writes + writes > STEP_WRITE_MAX
            # Leave time to flush contributions before saving their source position.
            or time.monotonic() >= self.deadline - 2
        ):
            raise _StepFull()
        self.reads += reads
        self.writes += writes


class BuildState(BaseModel):
    """Small checkpoint; contributions live in the generation's fenced rows."""

    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)
    # Old checkpoints may already contain allocations made with v1 ticket staging.
    v: Literal[2] = 2
    generation: str = Field(pattern=r"^[0-9a-f]{32}$")
    days: int = Field(ge=1, le=SPEND_DAYS_MAX)
    first_day: int
    last_day: int
    served_at_start: str | None = None
    started_at: int | None = None
    phase: Literal["reset", "events", "links", "cost", "apply", "totals", "switch", "cleanup"] = (
        "events"
    )
    ticket_after: str | None = None
    ticket: str | None = None
    ticket_upper: str | None = None
    source_after: str | None = None
    sources_read: int = 0
    total_micros: int = 0
    unattributed_role_micros: int = 0
    unattributed_ticket_micros: int = 0
    skips: dict[str, int] = Field(default_factory=dict)
    reasons: list[str] = Field(default_factory=list)
    cleanup: list[str] = Field(default_factory=list, max_length=3)

    def skip(self, source: str, count: int = 1) -> None:
        self.skips[source] = self.skips.get(source, 0) + count

    def reason(self, reason: str) -> None:
        if reason not in self.reasons:
            self.reasons.append(reason)


def _valid_staging(payload: dict[str, Any], kind: str) -> bool:
    if type(payload.get("v")) is not int or payload["v"] != (2 if kind == "c" else 1):
        return False
    applied = payload.get("applied")
    if not isinstance(applied, dict) or any(
        not isinstance(key, str) or not isinstance(value, str) for key, value in applied.items()
    ):
        return False
    if kind == "a":
        return type(payload.get("n")) is int and payload["n"] > 0
    if kind == "c" and (
        not isinstance(payload.get("eligible"), str)
        or re.fullmatch(r"[0-9a-f]{1,100}", payload["eligible"]) is None
    ):
        return False
    return (
        type(payload.get("at")) is int
        and payload["at"] >= 0
        and (kind == "l" or type(payload.get("complete")) is bool)
    )


class BuildStep:
    """Accumulate a bounded phase, then write each affected row once.

    The checkpoint advances only after all writes succeed. A failed flush replays
    the same source range; persisted per-row markers suppress repeated additions.
    """

    def __init__(
        self,
        runtime: "FactoryRuntime",
        project: str,
        state: BuildState,
        lease: WorkerLease,
    ) -> None:
        self.runtime = runtime
        self.project = project
        self.state = state.model_copy(deep=True)
        self.lease = lease
        self.budget = StepBudget()
        self.pending: dict[str, dict[str, Any]] = {}
        self.dirty: set[str] = set()

    def apply(
        self,
        suffix: str,
        source: str,
        *,
        additions: dict[str, int] | None = None,
        values: dict[str, Any] | None = None,
    ) -> None:
        key = f"{self.state.generation}:{suffix}"
        if key not in self.pending:
            try:
                found = self.runtime.beta.get_doc(
                    self.project, ROWS_KIND, key, require_readable=True
                )
            except BetaUnreadableDocumentError:
                if suffix.startswith(("a:", "c:")):
                    return
                raise _IntermediateBuildError(
                    "The building snapshot cannot be read safely"
                ) from None
            if suffix.startswith("c:") and found is not None and found.payload.get("v") == 1:
                # Old staging describes only the latest cutoff, not closed intervals.
                raise _IntermediateBuildError("The building snapshot needs fresh ticket staging")
            if found is not None and suffix.startswith(("a:", "c:")):
                if not _valid_staging(found.payload, suffix[0]):
                    return
            version = 2 if suffix.startswith("c:") else 1
            payload = dict(found.payload) if found is not None else {"v": version, "applied": {}}
            if (
                type(payload.get("v")) is not int
                or payload["v"] != version
                or not isinstance(payload.get("applied"), dict)
                or (
                    found is not None
                    and suffix.startswith(("r:", "t:"))
                    and type(payload.get("micros")) is not int
                )
            ):
                raise _IntermediateBuildError("The building snapshot cannot be read safely")
            self.pending[key] = payload
        payload = self.pending[key]
        applied = payload["applied"]
        position = applied.get(self.state.phase, "")
        if not isinstance(position, str):
            raise _IntermediateBuildError("The building snapshot cannot be read safely")
        if source <= position:
            return
        for field, amount in (additions or {}).items():
            previous = payload.get(field, 0)
            if type(previous) is not int:
                raise _IntermediateBuildError("The building snapshot cannot be read safely")
            payload[field] = previous + amount
        if suffix.startswith("c:") and values is not None:
            # Events arrive in position order. Replay must skip the marker above
            # before changing this bitmap: reopening and completion do not commute.
            eligible = int(payload.get("eligible", format((1 << self.state.days) - 1, "x")), 16)
            offset = day_of(values["at"]) - self.state.first_day
            if values["complete"]:
                # Completion day is inclusive because costs have only daily precision.
                eligible &= (1 << max(0, min(self.state.days, offset + 1))) - 1
            else:
                eligible |= ((1 << self.state.days) - 1) ^ (
                    (1 << max(0, min(self.state.days, offset))) - 1
                )
            payload["eligible"] = format(eligible, "x")
        payload.update(values or {})
        payload["applied"] = {**applied, self.state.phase: source}
        self.dirty.add(key)

    def flush(self) -> None:
        # Freeze each source plan before any aggregate can record its marker.
        for key in sorted(self.dirty, key=lambda key: (":s:" not in key, key)):
            if time.monotonic() >= self.budget.deadline:
                raise BetaRateLimitError("The refresh step ran out of time", retry_after_seconds=1)
            self.runtime.beta.put_doc(
                self.project, ROWS_KIND, key, self.pending[key], lease=self.lease
            )

    def sessions(self, ids: set[str]) -> dict[str, Any]:
        # Reuse the project filter and codec validation before UUID-backed hydration.
        from omnigent.factory.beta.kpi_values import _sessions

        found = _sessions(self.runtime, self.project, ids)
        missing = {row.root_conversation_id for row in found.values()} - found.keys()
        found.update(_sessions(self.runtime, self.project, missing))
        return found

    def next_ticket(self) -> bool:
        page = self.runtime.tickets.list_tickets(
            self.project, after=self.state.ticket_after, limit=1
        )
        if not page.items:
            return False
        row = page.items[0]
        self.state.ticket = row.id
        self.state.ticket_after = f"{row.created_at}:{row.id}"
        position = f"{row.created_at:020d}:{row.id}"
        if self.state.ticket_upper is None:
            self.state.ticket_upper = position
        if position > self.state.ticket_upper or (
            self.state.started_at is not None and row.created_at > self.state.started_at
        ):
            self.state.ticket = None
        self.state.source_after = None
        return True

    def events(self) -> None:
        while True:
            # Ticket page + event page + existence check + actor/root hydration
            # + the activity and completion rows. Reserve before any of those reads.
            self.budget.reserve(reads=24, writes=2)
            if self.state.ticket is None and not self.next_ticket():
                self.state.phase = "links"
                self.state.ticket_after = None
                self.state.source_after = None
                return
            if self.state.ticket is None:
                continue
            page = self.runtime.tickets.list_events(
                self.project,
                self.state.ticket,
                after=self.state.source_after,
                limit=1,
            )
            self.state.skip("ticket_events", getattr(page, "unreadable", 0))
            for event in page.items:
                if self.state.started_at is not None and event.created_at > self.state.started_at:
                    continue
                source = f"{event.position:010d}:{event.id}"
                day = day_of(event.created_at)
                if (
                    self.state.first_day <= day <= self.state.last_day
                    and event.kind in {"created", "updated", "comment"}
                    and event.actor.session_id
                ):
                    sessions = self.sessions({event.actor.session_id})
                    actor = sessions.get(event.actor.session_id)
                    if actor is not None:
                        session = _staging_session(
                            self.runtime, actor.root_conversation_id, activity=True
                        )
                        self.apply(
                            f"a:{session}:{day:06d}:{self.state.ticket}",
                            source,
                            additions={"n": 1},
                        )
                stage = event.payload.get("stage")
                if (
                    event.kind in {"created", "updated"}
                    and isinstance(stage, dict)
                    and isinstance(stage.get("id"), str)
                ):
                    self.apply(
                        f"c:{self.state.ticket}",
                        source,
                        values={
                            "complete": bool(stage.get("is_complete")),
                            "at": event.created_at,
                        },
                    )
                self.state.sources_read += 1
            self.state.source_after = page.next_cursor
            if page.next_cursor is None:
                self.state.ticket = None

    def links(self) -> None:
        while True:
            self.budget.reserve(reads=16, writes=1)
            if self.state.ticket is None and not self.next_ticket():
                self.state.phase = "cost"
                self.state.source_after = None
                return
            if self.state.ticket is None:
                continue
            page = self.runtime.tickets.ticket_sessions(
                self.project,
                self.state.ticket,
                after=self.state.source_after,
                limit=1,
            )
            self.state.skip("ticket_links", getattr(page, "unreadable", 0))
            for link in page.items:
                if self.state.started_at is not None and link.created_at > self.state.started_at:
                    continue
                found = self.sessions({link.session_id})
                session = found.get(link.session_id)
                if session is not None:
                    link_session = _staging_session(
                        self.runtime, session.root_conversation_id, activity=False
                    )
                    key = f"{self.state.generation}:l:{link_session}:{self.state.ticket}"
                    saved: dict[str, Any] | None = self.pending.get(key)
                    if saved is None:
                        try:
                            row = self.runtime.beta.get_doc(
                                self.project, ROWS_KIND, key, require_readable=True
                            )
                        except BetaUnreadableDocumentError:
                            continue
                        if row is not None and not _valid_staging(row.payload, "l"):
                            continue
                        saved = (
                            dict(row.payload)
                            if row
                            else {"v": 1, "applied": {}, "at": link.created_at}
                        )
                        self.pending[key] = saved
                    # Minimum is replay-safe regardless of the deployment's stored ID order.
                    saved["at"] = min(saved["at"], link.created_at)
                    self.dirty.add(key)
                self.state.sources_read += 1
            self.state.source_after = page.next_cursor
            if page.next_cursor is None:
                self.state.ticket = None

    def weights(self, root: str, day: int) -> dict[str, int]:
        activity_session = _staging_session(self.runtime, root, activity=True)
        prefix = f"{self.state.generation}:a:{activity_session}:{day:06d}:"
        page = self.runtime.beta.list_docs(
            self.project, ROWS_KIND, prefix=prefix, limit=20, require_enabled=True
        )
        self.state.skip("spend_attribution", page.unreadable)
        if page.next_cursor is not None:
            self.state.reason("weights_capped")
        invalid = sum(not _valid_staging(row.payload, "a") for row in page.items)
        self.state.skip("spend_attribution", invalid)
        if page.unreadable or invalid:
            return {}
        if page.items:
            return {row.key.removeprefix(prefix): row.payload["n"] for row in page.items}
        link_session = _staging_session(self.runtime, root, activity=False)
        prefix = f"{self.state.generation}:l:{link_session}:"
        page = self.runtime.beta.list_docs(
            self.project, ROWS_KIND, prefix=prefix, limit=20, require_enabled=True
        )
        self.state.skip("spend_attribution", page.unreadable)
        if page.next_cursor is not None:
            self.state.reason("weights_capped")
        invalid = sum(not _valid_staging(row.payload, "l") for row in page.items)
        self.state.skip("spend_attribution", invalid)
        if page.unreadable or invalid:
            return {}
        completions = self.runtime.beta.get_docs_page(
            self.project,
            ROWS_KIND,
            [f"{self.state.generation}:c:{row.key.removeprefix(prefix)}" for row in page.items],
        )
        if any(row.payload.get("v") == 1 for row in completions.items):
            raise _IntermediateBuildError("The building snapshot needs fresh ticket staging")
        invalid = completions.unreadable + sum(
            not _valid_staging(row.payload, "c")
            or int(row.payload["eligible"], 16).bit_length() > self.state.days
            for row in completions.items
        )
        self.state.skip("spend_attribution", invalid)
        if invalid:
            return {}
        by_key = {row.key: row for row in completions.items}
        result = {}
        for row in page.items:
            ticket = row.key.removeprefix(prefix)
            completion = by_key.get(f"{self.state.generation}:c:{ticket}")
            eligible = completion is None or bool(
                int(completion.payload["eligible"], 16) & (1 << (day - self.state.first_day))
            )
            if row.payload["at"] < (day + 1) * 86_400 and eligible:
                result[ticket] = 1
        return result

    def cost(self) -> None:
        while True:
            # The source plan, both weight ranges, completion reads, and all
            # auxiliary reads inside its one fenced plan write.
            self.budget.reserve(reads=100, writes=1)
            page = self.runtime.beta.list_docs(
                self.project,
                "cost_day",
                first_prefix=f"{self.state.first_day:06d}:",
                last_prefix=f"{self.state.last_day:06d}:",
                after=self.state.source_after,
                limit=1,
                require_enabled=True,
            )
            self.state.skip("cost_day", page.unreadable)
            for row in page.items:
                day, _, root = row.key.partition(":")
                amount = row.payload.get("micros")
                if (
                    type(row.payload.get("v")) is not int
                    or row.payload["v"] != 1
                    or type(amount) is not int
                    or not DOC_KINDS["cost_day"].key.matches(row.key)
                ):
                    self.state.skip("cost_day")
                    continue
                plan_key = f"{self.state.generation}:s:{row.key}"
                frozen = self.runtime.beta.get_docs(self.project, ROWS_KIND, [plan_key]).get(
                    plan_key
                )
                if frozen is None:
                    session = self.sessions({root}).get(root)
                    stored_role = (
                        identity_key(session.labels.get(PROJECT_IDENTITY_LABEL_KEY))
                        if session
                        else None
                    )
                    role = api_identity_id(stored_role) if stored_role is not None else None
                    skipped_before = dict(self.state.skips)
                    weights = self.weights(root, int(day)) if session is not None else {}
                    shares = {}
                    if weights:
                        total = sum(weights.values())
                        shares = {key: amount * weight // total for key, weight in weights.items()}
                        shares[max(weights, key=lambda key: (weights[key], key))] += amount - sum(
                            shares.values()
                        )
                    plan = {
                        "micros": amount,
                        "role": role,
                        "shares": shares,
                        "weights_capped": "weights_capped" in self.state.reasons,
                        "skips": {
                            key: value - skipped_before.get(key, 0)
                            for key, value in self.state.skips.items()
                            if value > skipped_before.get(key, 0)
                        },
                    }
                    _plan(plan)
                    self.apply(f"s:{row.key}", row.key, values=plan)
                else:
                    plan = _plan(frozen.payload)
                    if plan.weights_capped:
                        self.state.reason("weights_capped")
                    for source, count in plan.skips.items():
                        self.state.skip(source, count)
                self.state.sources_read += 1
            self.state.source_after = page.next_cursor
            if page.next_cursor is None:
                self.state.phase = "apply"
                self.state.total_micros = 0
                self.state.unattributed_role_micros = 0
                self.state.unattributed_ticket_micros = 0
                return

    def apply_costs(self) -> None:
        while True:
            # One immutable plan, up to 21 group reads, and the auxiliary
            # lease/document/counter reads in the fenced writes.
            self.budget.reserve(reads=120, writes=21)
            page = self.runtime.beta.list_docs(
                self.project,
                ROWS_KIND,
                prefix=f"{self.state.generation}:s:",
                after=self.state.source_after,
                limit=1,
                require_enabled=True,
            )
            if page.unreadable:
                raise _IntermediateBuildError("The building snapshot cannot be read safely")
            for row in page.items:
                source = row.key.removeprefix(f"{self.state.generation}:s:")
                plan = _plan(row.payload)
                if plan.role is not None:
                    self.apply(f"r:{plan.role}", source, additions={"micros": plan.micros})
                for ticket, amount in plan.shares.items():
                    self.apply(f"t:{ticket}", source, additions={"micros": amount})
            self.state.source_after = page.next_cursor
            if page.next_cursor is None:
                self.state.phase = "totals"
                return

    def totals(self) -> None:
        self.budget.reserve(reads=PAGE_MAX + 1, writes=0)
        page = self.runtime.beta.list_docs(
            self.project,
            ROWS_KIND,
            prefix=f"{self.state.generation}:s:",
            after=self.state.source_after,
            limit=PAGE_MAX,
            require_enabled=True,
        )
        if page.unreadable:
            raise _IntermediateBuildError("The building snapshot cannot be read safely")
        for row in page.items:
            plan = _plan(row.payload)
            self.state.total_micros += plan.micros
            if plan.role is None:
                self.state.unattributed_role_micros += plan.micros
            if not plan.shares:
                self.state.unattributed_ticket_micros += plan.micros
        self.state.source_after = page.next_cursor
        if page.next_cursor is None:
            self.state.phase = "switch"

    def run(self) -> BuildState:
        with contextlib.suppress(_StepFull):
            {
                "events": self.events,
                "links": self.links,
                "cost": self.cost,
                "apply": self.apply_costs,
                "totals": self.totals,
            }[self.state.phase]()
        self.flush()
        return self.state


def _generation(value: Any) -> str | None:
    if isinstance(value, str) and len(value) == 32 and all(c in "0123456789abcdef" for c in value):
        return value
    return None


def _cleanup_generations(payload: dict[str, Any]) -> list[str]:
    pending = payload.get("pending_cleanup", [])
    if (
        not isinstance(pending, list)
        or len(pending) > HEAD_MAX
        or any(_generation(value) is None for value in pending)
        or len(set(pending)) != len(pending)
    ):
        raise SnapshotUnavailable("The snapshot cleanup state cannot be read safely")
    return list(pending)


def _finished_head(payload: dict[str, Any], days: int) -> SnapshotHead | None:
    try:
        head = SnapshotHead.model_validate(payload)
    except ValidationError:
        return None
    return head if head.days == days and type(payload.get("v")) is int else None


def _named_generations(key: str, payload: dict[str, Any]) -> set[str] | None:
    """Return the generations a valid finished head or build manifest protects."""
    if not key.isascii() or not key.isdigit() or not 1 <= int(key) <= SPEND_DAYS_MAX:
        return None
    if type(payload.get("v")) is not int or payload["v"] != 1:
        return None
    if _finished_head(payload, int(key)) is None:
        if payload.get("generation") is not None or type(payload.get("building")) is not bool:
            return None
    building = payload.get("building_generation")
    if building is not None and _generation(building) is None:
        return None
    try:
        pending = _cleanup_generations(payload)
    except SnapshotUnavailable:
        return None
    named = set(pending)
    named.update(
        generation
        for value in (payload.get("generation"), building)
        if (generation := _generation(value)) is not None
    )
    return named


def reset_step(
    runtime: "FactoryRuntime",
    project: str,
    state: BuildState,
    lease: WorkerLease,
    protected: set[str],
) -> BuildState:
    """Reclaim one page of rows unnamed by any valid window's head.

    The lease checkpoint advances after the fenced deletes. Replaying a stopped
    page can only encounter fewer orphan rows, and never touches a named generation.
    """
    next_state = state.model_copy(deep=True)
    page = runtime.beta.list_docs(
        project,
        ROWS_KIND,
        after=state.source_after,
        limit=min(PAGE_MAX, CLEANUP_MAX, (STEP_READ_MAX - 30) // 5),
        require_enabled=True,
    )
    protected_keys = {generation.encode() for generation in protected}
    deadline = time.monotonic() + STEP_SECONDS
    for key in page.raw_keys:
        if key.partition(b":")[0] not in protected_keys:
            if time.monotonic() >= deadline:
                raise BetaRateLimitError("The reset step ran out of time", retry_after_seconds=1)
            runtime.beta.delete_doc_by_raw_key(project, ROWS_KIND, key, lease=lease)
    next_state.source_after = page.next_cursor
    if page.next_cursor is None:
        next_state.phase = "events"
    return next_state


def start_build(
    runtime: "FactoryRuntime",
    project: str,
    state: BuildState,
    lease: WorkerLease,
    saved: dict[str, Any],
) -> dict[str, Any]:
    """Name a building generation durably before its first row is written.

    A damaged lease can then be repaired without losing its orphaned generation.
    The served generation and its public metadata stay unchanged.
    """
    served = _generation(saved.get("generation"))
    if served != state.served_at_start:
        raise SnapshotRefreshConflict("The attribution snapshot changed during refresh")
    pending = _cleanup_generations(saved)
    abandoned = _generation(saved.get("building_generation"))
    if (
        abandoned is not None
        and abandoned not in {state.generation, served}
        and abandoned not in pending
    ):
        pending.append(abandoned)
    if len(pending) >= HEAD_MAX:
        raise SnapshotRefreshConflict("Old attribution snapshots need cleanup before a refresh")
    payload = {
        **saved,
        "v": 1,
        "building": True,
        "building_generation": state.generation,
        "pending_cleanup": pending,
    }
    runtime.beta.put_doc(project, HEAD_KIND, str(state.days), payload, lease=lease)
    return payload


def finish_build(
    runtime: "FactoryRuntime",
    project: str,
    state: BuildState,
    lease: WorkerLease,
    saved: dict[str, Any],
    *,
    now: float,
) -> dict[str, Any]:
    """Switch one head under its build lease, or recognize its completed replay."""
    if saved.get("generation") == state.generation:
        return saved
    if (
        _generation(saved.get("generation")) != state.served_at_start
        or saved.get("building_generation") != state.generation
    ):
        raise SnapshotRefreshConflict("The attribution snapshot changed during refresh")
    pending = _cleanup_generations(saved)
    if state.served_at_start is not None and state.served_at_start not in pending:
        pending.append(state.served_at_start)
    if len(pending) > HEAD_MAX:
        raise SnapshotRefreshConflict("Old attribution snapshots need cleanup before a refresh")
    skips = {key: count for key, count in state.skips.items() if count}
    head = SnapshotHead(
        v=1,
        generation=state.generation,
        days=state.days,
        first_day=state.first_day,
        last_day=state.last_day,
        as_of=float(now),
        started_at=float(state.started_at if state.started_at is not None else now),
        total_micros=state.total_micros,
        unattributed_role_micros=state.unattributed_role_micros,
        unattributed_ticket_micros=state.unattributed_ticket_micros,
        partial=bool(skips),
        skipped=sum(skips.values()),
        skipped_by_source=skips,
        approximate=True,
        approximation_reasons=[
            "lossy_collection",
            "daily_activity_or_link_weights",
            "current_root_role_labels",
            *state.reasons,
        ],
        limitations=(
            "Daily totals have no per-turn ticket costs. Role history, helper creators "
            "and side-chat ancestry are not reconstructed. Unlinked or missing sessions "
            "remain unattributed."
        ),
    )
    payload = {
        **head.model_dump(),
        "pending_cleanup": pending,
        "staging_cleanup": True,
        "building_generation": None,
    }
    runtime.beta.put_doc(project, HEAD_KIND, str(state.days), payload, lease=lease)
    return payload


def cleanup_step(
    runtime: "FactoryRuntime",
    project: str,
    days: int,
    saved: dict[str, Any],
    lease: WorkerLease,
) -> tuple[dict[str, Any], int]:
    """Delete one bounded range, preserving its durable queue across interruptions.

    This runs before headroom is checked. A completed generation keeps its public
    groups while its staging prefixes are drained; retired generations lose all
    their rows. Deletes are fenced by the same lease as head writes.
    """
    deadline = time.monotonic() + STEP_SECONDS
    pending = _cleanup_generations(saved)
    served = _generation(saved.get("generation"))
    if served in pending:
        payload = {**saved, "pending_cleanup": [value for value in pending if value != served]}
        runtime.beta.put_doc(project, HEAD_KIND, str(days), payload, lease=lease)
        return payload, 0
    prefixes = [generation + ":" for generation in pending]
    if saved.get("staging_cleanup") is True and served is not None:
        parts = saved.get("staging_parts", ["a", "l", "c", "s"])
        if not isinstance(parts, list) or any(part not in {"a", "l", "c", "s"} for part in parts):
            raise SnapshotUnavailable("The snapshot cleanup state cannot be read safely")
        prefixes.extend(f"{served}:{part}:" for part in parts)
    if not prefixes:
        return saved, 0
    prefix = prefixes[0]
    # Each delete also reads its lease, document and two counters. Leave
    # room for those reads, the lookahead and the final head write.
    page = runtime.beta.list_docs(
        project,
        ROWS_KIND,
        prefix=prefix,
        limit=min(CLEANUP_MAX - 1, (STEP_READ_MAX - 20) // 5),
        require_enabled=True,
    )
    for key in page.raw_keys:
        if time.monotonic() >= deadline:
            raise BetaRateLimitError("The cleanup step ran out of time", retry_after_seconds=1)
        runtime.beta.delete_doc_by_raw_key(project, ROWS_KIND, key, lease=lease)
    if page.next_cursor is not None:
        return saved, len(page.raw_keys)
    payload = dict(saved)
    if pending:
        payload["pending_cleanup"] = pending[1:]
    else:
        # Remember which staging prefix was drained without an extra scan.
        remaining = saved.get("staging_parts", ["a", "l", "c", "s"])
        if not isinstance(remaining, list) or any(
            part not in {"a", "l", "c", "s"} for part in remaining
        ):
            raise SnapshotUnavailable("The snapshot cleanup state cannot be read safely")
        payload["staging_parts"] = remaining[1:]
        payload["staging_cleanup"] = bool(remaining[1:])
    if time.monotonic() >= deadline:
        raise BetaRateLimitError("The cleanup step ran out of time", retry_after_seconds=1)
    runtime.beta.put_doc(project, HEAD_KIND, str(days), payload, lease=lease)
    return payload, len(page.raw_keys)


def _progress(
    saved: dict[str, Any], state: BuildState | None, *, complete: bool = False
) -> dict[str, Any]:
    served = _generation(saved.get("generation"))
    return {
        "complete": complete,
        "building": not complete,
        "generation": served,
        "building_generation": None if complete else saved.get("building_generation"),
        "started_at": saved.get("started_at") if served else None,
        "refreshed_at": saved.get("as_of") if served else None,
        "total_micros": saved.get("total_micros") if served else None,
        "unattributed_role_micros": saved.get("unattributed_role_micros") if served else None,
        "unattributed_ticket_micros": saved.get("unattributed_ticket_micros") if served else None,
        "skips": saved.get("skipped_by_source") if served else None,
        "progress": None
        if complete
        else {
            "phase": state.phase if state is not None else "cleanup",
            "sources_read": state.sources_read if state is not None else 0,
        },
    }


def _abandon(
    runtime: "FactoryRuntime", project: str, days: int, saved: dict[str, Any], lease: WorkerLease
) -> dict[str, Any]:
    pending = _cleanup_generations(saved)
    abandoned = _generation(saved.get("building_generation"))
    if abandoned is not None and abandoned != saved.get("generation") and abandoned not in pending:
        pending.append(abandoned)
    if len(pending) > HEAD_MAX:
        raise SnapshotUnavailable("The snapshot cleanup queue is full")
    payload = {**saved, "pending_cleanup": pending, "building": False, "building_generation": None}
    runtime.beta.put_doc(project, HEAD_KIND, str(days), payload, lease=lease)
    return payload


def refresh_snapshot(
    runtime: "FactoryRuntime", project: str, *, days: int = 30, now: float | None = None
) -> dict[str, Any]:
    """Advance one phase with an 8s soft / 10s hard phase clock.

    A project lease also serializes eviction across its three window heads.
    Cleanup runs before headroom checks and never reconstructs any source data.
    Lease/head/recovery setup and final checkpoint/release are outside the clock;
    a single database call can overrun it. The caller owns the Editor gate.
    """
    if type(days) is not int or not 1 <= days <= SPEND_DAYS_MAX:
        raise SnapshotCursorError("Invalid attribution days")
    now = time.time() if now is None else now
    holder = uuid.uuid4().hex
    name = f"spend:{current_workspace_id()}:{project}"
    lease = WorkerLease(name, holder)
    if not runtime.beta_open(project):
        raise BetaStoreError("Factory is off for this project")
    with workspace_scope(DEFAULT_WORKSPACE_ID):
        checkpoint = runtime.beta.acquire_lease(name, holder, LEASE_SECONDS)
    if checkpoint is None:
        raise SnapshotRefreshConflict("A refresh is already running")

    def save_checkpoint(state: BuildState) -> None:
        if not runtime.beta_open(project):
            raise BetaStoreError("Factory is off for this project")
        with workspace_scope(DEFAULT_WORKSPACE_ID):
            runtime.beta.checkpoint_lease(name, holder, LEASE_SECONDS, state=state.model_dump())

    completed = False
    failed = False
    try:
        try:
            doc = runtime.beta.get_doc(project, HEAD_KIND, str(days), require_readable=True)
        except BetaUnreadableDocumentError:
            doc = None
        saved = dict(doc.payload) if doc else {}
        valid_target = _named_generations(str(days), saved) is not None
        finished = _finished_head(saved, days)
        if not valid_target:
            saved = {**finished.model_dump(), "building": False} if finished is not None else {}
        try:
            state = BuildState.model_validate(checkpoint) if checkpoint else None
        except ValidationError:
            state = None
        if state is not None and state.days != days:
            raise SnapshotRefreshConflict(
                f"A saved refresh for days={state.days} is unfinished; resume with "
                f"days={state.days} until complete, then refresh days={days}"
            )
        if state is not None and (
            (
                finished is not None
                and saved.get("generation") not in {state.served_at_start, state.generation}
            )
            or (finished is None and state.served_at_start is not None)
            or (
                state.phase != "reset"
                and (
                    not valid_target
                    or (
                        saved.get("building_generation") != state.generation
                        and (finished is None or finished.generation != state.generation)
                    )
                )
            )
        ):
            # Only a named build or completed publication can resume a checkpoint.
            state = None
        if state is None and saved.get("building_generation") is not None:
            saved = _abandon(runtime, project, days, saved, lease)
        if (
            state is not None
            and finished is not None
            and saved.get("generation") == state.generation
        ):
            completed = True
            return _progress(saved, state, complete=True)

        # At most three heads, independent of source history. This also lets
        # refresh reclaim rows left by a completed build for another window.
        heads = runtime.beta.list_docs(project, HEAD_KIND, limit=HEAD_MAX, require_enabled=True)
        protected: set[str] = set()
        for head in heads.items:
            if head.key.isascii() and head.key.isdigit():
                served = _finished_head(head.payload, int(head.key))
                if served is not None:
                    protected.add(served.generation)
        valid_heads = [
            head for head in heads.items if _named_generations(head.key, head.payload) is not None
        ]
        for head in valid_heads:
            protected.update(_named_generations(head.key, head.payload) or set())
        if finished is not None:
            # Cleanup metadata damage must not make readable groups orphaned.
            protected.add(finished.generation)
        for head in valid_heads:
            eviction = head.payload.get("pending_eviction")
            if eviction is not None:
                if not isinstance(eviction, str) or eviction == head.key or not eviction.isdigit():
                    raise SnapshotUnavailable("The snapshot eviction state cannot be read safely")
                runtime.beta.delete_doc_by_raw_key(
                    project, HEAD_KIND, eviction.encode(), lease=lease
                )
                payload = {
                    key: value for key, value in head.payload.items() if key != "pending_eviction"
                }
                runtime.beta.put_doc(project, HEAD_KIND, head.key, payload, lease=lease)
                progress = _progress(saved, state)
                progress["progress"]["phase"] = "cleanup"
                return progress
        for head in valid_heads:
            if _cleanup_generations(head.payload) or head.payload.get("staging_cleanup"):
                updated, _ = cleanup_step(runtime, project, int(head.key), head.payload, lease)
                if head.key == str(days):
                    saved = updated
                progress = _progress(saved, state)
                progress["progress"]["phase"] = "cleanup"
                return progress

        if state is None:
            # A fourth window evicts the oldest served head. First preserve its
            # generation in another head, so a crash cannot orphan its rows.
            if str(days).encode() not in heads.raw_keys and len(heads.raw_keys) == HEAD_MAX:
                valid_keys = {head.key.encode() for head in valid_heads}
                damaged = next((key for key in heads.raw_keys if key not in valid_keys), None)
                if damaged is not None:
                    runtime.beta.delete_doc_by_raw_key(project, HEAD_KIND, damaged, lease=lease)
                    progress = _progress(saved, None)
                    progress["progress"]["phase"] = "cleanup"
                    return progress
                victim = min(
                    valid_heads,
                    key=lambda head: (
                        served.as_of
                        if (served := _finished_head(head.payload, int(head.key))) is not None
                        else 0,
                        head.key,
                    ),
                )
                protector = next(head for head in valid_heads if head.key != victim.key)
                queued = _cleanup_generations(protector.payload)
                for generation in (
                    victim.payload.get("generation"),
                    victim.payload.get("building_generation"),
                ):
                    generation = _generation(generation)
                    if generation is not None and generation not in queued:
                        queued.append(generation)
                if len(queued) > HEAD_MAX:
                    raise SnapshotRefreshConflict(
                        "Old attribution snapshots need cleanup before a refresh"
                    )
                runtime.beta.put_doc(
                    project,
                    HEAD_KIND,
                    protector.key,
                    {
                        **protector.payload,
                        "pending_cleanup": queued,
                        "pending_eviction": victim.key,
                    },
                    lease=lease,
                )
                progress = _progress(saved, state)
                progress["progress"]["phase"] = "cleanup"
                return progress
            last = day_of(now)
            state = BuildState(
                generation=uuid.uuid4().hex,
                days=days,
                first_day=last - days + 1,
                last_day=last,
                served_at_start=_generation(saved.get("generation")),
                started_at=int(now),
                phase="events" if finished is not None and valid_target else "reset",
            )
            save_checkpoint(state)
            if state.phase != "reset":
                saved = start_build(runtime, project, state, lease, saved)
                return _progress(saved, state)
        if state.phase == "reset":
            state = reset_step(runtime, project, state, lease, protected)
            save_checkpoint(state)
            if state.phase != "reset":
                saved = start_build(runtime, project, state, lease, saved)
            return _progress(saved, state)
        if saved.get("building_generation") != state.generation:
            saved = start_build(runtime, project, state, lease, saved)
            return _progress(saved, state)
        if state.phase == "switch":
            saved = finish_build(runtime, project, state, lease, saved, now=now)
            completed = True
            return _progress(saved, state, complete=True)
        try:
            next_state = BuildStep(runtime, project, state, lease).run()
        except (BetaCapError, _IntermediateBuildError):
            _abandon(runtime, project, days, saved, lease)
            completed = True
            raise
        save_checkpoint(next_state)
        return _progress(saved, next_state)
    except BaseException:
        failed = True
        raise
    finally:
        try:
            gate_open = runtime.beta_open(project)
        except Exception:
            if not failed:
                raise
            _logger.exception("Could not check the Factory gate after a snapshot refresh failed")
            gate_open = False
        if gate_open:
            with workspace_scope(DEFAULT_WORKSPACE_ID):
                runtime.beta.release_lease(name, holder, completed=completed)
