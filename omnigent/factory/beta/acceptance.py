"""Restricted delivery receipts and watcher checkpoint contracts."""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import asdict, dataclass, field, replace
from enum import Enum
from typing import TYPE_CHECKING, Any, Literal

from omnigent.db.utils import env_int
from omnigent.factory.beta.kinds import fields_with_extensions, payload_with_extensions
from omnigent.factory.connectors.types import (
    COVERAGE_GAP_REASONS,
    RETRY_REASONS,
    CheckpointState,
    SourceOccurrence,
)

if TYPE_CHECKING:
    from omnigent.factory.beta.connection_rules import ConnectionRule

CONNECTION_BACKLOG_LIMIT = 1_000
PROJECT_BACKLOG_LIMIT = 5_000
#: The most occurrences one accepted page may hold; a watcher splits larger pages.
PAGE_OCCURRENCE_LIMIT = 500
OVERLAP_SECONDS = 300
#: Days a delivered or invalidated receipt stays as dedupe history.
DELIVERY_RETENTION_DAYS = 7
#: The most forwarded items a project accepts in one clock hour, each waking its router.
FORWARDED_ITEMS_PER_HOUR = 60
DeliveryState = Literal["pending", "held", "invalidated", "delivered"]
DeliveryTarget = Literal["held", "invalidated", "delivered"]
OPEN_DELIVERY_STATES = frozenset({"pending", "held"})
ALLOWED_DELIVERY_TRANSITIONS = frozenset(
    {
        ("pending", "held"),
        ("pending", "invalidated"),
        ("pending", "delivered"),
        ("held", "invalidated"),
        ("held", "delivered"),
    }
)


AUTHORITY_FIELDS = frozenset(
    {
        "project_id",
        "provider",
        "provider_instance",
        "source_scope",
        "scope_key",
        "account_ref",
        "events",
        "filters",
    }
)


def forwarded_items_per_hour() -> int:
    """:data:`FORWARDED_ITEMS_PER_HOUR`, or a lower limit the server sets in
    ``OMNIGENT_FACTORY_FORWARDED_ITEMS_PER_HOUR``."""
    return env_int(
        "OMNIGENT_FACTORY_FORWARDED_ITEMS_PER_HOUR",
        FORWARDED_ITEMS_PER_HOUR,
        minimum=1,
        maximum=FORWARDED_ITEMS_PER_HOUR,
    )


def rule_authority_digest(rule: ConnectionRule) -> str:
    """Bind a receipt to the rule's project and source authority, excluding watcher lifecycle."""
    payload = {name: value for name, value in asdict(rule).items() if name in AUTHORITY_FIELDS}
    payload["events"] = sorted(set(rule.events))
    return (
        "v1:"
        + hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
    )


class DeliveryReason(str, Enum):
    ACCESS_UNAVAILABLE = "access_unavailable"
    SOURCE_ITEM_UNAVAILABLE = "source_item_unavailable"
    CONNECTION_CHANGED = "connection_changed"


def authority_lost(rule: ConnectionRule, record: PendingDelivery) -> DeliveryReason | None:
    """Why *rule* no longer authorizes *record*, or ``None``."""
    if rule_authority_digest(rule) != record.authority_digest:
        return DeliveryReason.CONNECTION_CHANGED
    # The digest covers neither the rule's id nor the provider and instance of the event.
    if (rule.id, rule.provider, rule.provider_instance) != (
        record.connection_id,
        record.provider,
        record.provider_instance,
    ):
        return DeliveryReason.ACCESS_UNAVAILABLE
    return None


@dataclass(frozen=True, repr=False)
class PendingDelivery:
    # This is the complete pre-disclosure allowlist; source identifiers stay restricted.
    dedup_key: str
    connection_id: str
    authority_digest: str = field(repr=False)
    principal_user_id: str
    provider: str
    provider_instance: str
    item_id: str
    event: str
    occurrence_id: str
    occurred_at: float | None
    state: DeliveryState
    created_at: int
    reason: DeliveryReason | None = None
    #: The session its turn is sent to; it changes only before a send or after a refusal.
    target_session_id: str | None = None
    extra: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.state not in {"pending", "held", "invalidated", "delivered"} or (
            (self.state in {"pending", "delivered"}) != (self.reason is None)
        ):
            raise ValueError("Invalid delivery state or reason")
        if self.reason is not None and not isinstance(self.reason, DeliveryReason):
            raise ValueError("Invalid delivery reason")
        if self.target_session_id is not None and type(self.target_session_id) is not str:
            raise ValueError("Invalid delivery target")

    def to_payload(self) -> dict[str, Any]:
        payload = payload_with_extensions(asdict(self), version=1)
        if self.reason is None:
            payload.pop("reason")
        else:
            payload["reason"] = self.reason.value
        if self.target_session_id is None:
            payload.pop("target_session_id")
        return payload

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> PendingDelivery:
        try:
            values = fields_with_extensions(cls, payload, version=1)
            values.setdefault("authority_digest", "")
            if "reason" in values:
                values["reason"] = DeliveryReason(values["reason"])
            return cls(**values)
        except (KeyError, TypeError, ValueError):
            raise ValueError("Unreadable delivery record") from None


def _finite_or_none(value: Any) -> bool:
    return value is None or (type(value) in {int, float} and math.isfinite(value))


@dataclass(frozen=True)
class DeliveryBacklog:
    """A destination's open receipt counts, and the project of each connection that feeds it."""

    open: int = 0
    by_connection: dict[str, int] = field(default_factory=dict)
    project_by_connection: dict[str, str] = field(default_factory=dict)
    #: The clock hour of ``wakes``: the forwarded receipts accepted in it.
    wake_hour: int | None = None
    wakes: int = 0
    extra: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_payload(cls, payload: dict[str, Any], *, repair: bool = False) -> DeliveryBacklog:
        """Read a stored backlog; a repair accepts counts that no longer add up."""
        backlog = cls(**fields_with_extensions(cls, payload, version=1))
        if not (
            type(backlog.open) is int
            and backlog.open >= 0
            and isinstance(backlog.by_connection, dict)
            and all(type(count) is int and count >= 0 for count in backlog.by_connection.values())
            and (repair or sum(backlog.by_connection.values()) == backlog.open)
            and isinstance(backlog.project_by_connection, dict)
            and all(isinstance(value, str) for value in backlog.project_by_connection.values())
            and (backlog.wake_hour is None or type(backlog.wake_hour) is int)
            and type(backlog.wakes) is int
            and backlog.wakes >= 0
        ):
            raise ValueError("Unreadable delivery backlog")
        return backlog

    def wakes_in(self, hour: int) -> int:
        """The forwarded receipts accepted in clock *hour*; an earlier hour's don't count."""
        return self.wakes if self.wake_hour == hour else 0

    def with_open_change(self, connection_id: str, delta: int) -> DeliveryBacklog:
        """This backlog with *delta* more open receipts for *connection_id*, or fewer when
        it's negative. A connection whose count reaches zero leaves ``by_connection``.

        :raises BetaStoreError: When a count would go below zero, so the backlog needs repair.
        """
        if not delta:
            return self
        # The store imports this module, so its error is imported on use.
        from omnigent.factory.beta.store import BetaStoreError

        counts = dict(self.by_connection)
        count = counts.get(connection_id, 0) + delta
        total = self.open + delta
        if count < 0 or total < 0:
            raise BetaStoreError("Delivery backlog needs repair")
        if count:
            counts[connection_id] = count
        else:
            counts.pop(connection_id, None)
        return replace(self, open=total, by_connection=counts)

    def recounted(self, counts: dict[str, int], sources: dict[str, str]) -> DeliveryBacklog:
        """This backlog rebuilt from each connection's open receipts, for *sources*."""
        return replace(
            self,
            open=sum(counts.values()),
            by_connection=dict(counts),
            project_by_connection=sources,
        )

    def to_payload(self) -> dict[str, Any]:
        payload = payload_with_extensions(asdict(self), version=1)
        if self.wake_hour is None:
            # A backlog no forward has woken its router through stores no wake count.
            del payload["wake_hour"], payload["wakes"]
        return payload


@dataclass(frozen=True)
class WatcherCheckpoint:
    """How far one rule's watcher has durably accepted its source."""

    cursor: str | None = field(default=None, repr=False)
    complete: bool = False
    low_water: float | None = None
    high_water: float | None = None
    coverage_gap: str | None = None
    retry_reason: str | None = None
    #: The rule's source authority this progress was read under.
    authority_digest: str | None = field(default=None, repr=False)
    extra: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> WatcherCheckpoint:
        values = fields_with_extensions(cls, payload, version=1)
        # A checkpoint written before high water was kept starts it at its low water.
        values.setdefault("high_water", values.get("low_water"))
        checkpoint = cls(**values)
        if not (
            (checkpoint.cursor is None or isinstance(checkpoint.cursor, str))
            and _finite_or_none(checkpoint.low_water)
            and _finite_or_none(checkpoint.high_water)
        ):
            raise ValueError("Unreadable watcher checkpoint")
        return checkpoint

    @property
    def previous_cursor(self) -> str | CheckpointState | None:
        return CheckpointState.COMPLETE if self.complete else self.cursor

    def to_payload(self) -> dict[str, Any]:
        return payload_with_extensions(asdict(self), version=1)


def delivery_key(rule: ConnectionRule, occurrence: SourceOccurrence) -> str:
    values = (rule.project_id, occurrence.identity)
    return hashlib.sha256(
        json.dumps(values, ensure_ascii=True, separators=(",", ":")).encode()
    ).hexdigest()


@dataclass(frozen=True)
class AcceptPageResult:
    accepted: int = 0
    duplicate: int = 0
    dropped: int = 0
    stale: bool = False
    backlog_full: bool = False
    gated: bool = False
    new_cursor: str | CheckpointState | None = field(default=None, repr=False)
    coverage_gap: str | None = None
    retry_reason: str | None = None


@dataclass(frozen=True)
class AcceptForwardedResult:
    """One forwarded occurrence's acceptance.

    :param receipt: Its pending receipt, to deliver: a new one, or one still pending from
        an earlier forward of the same occurrence.
    :param duplicate: It already has a receipt that isn't pending.
    :param dropped: It is too large for a receipt.
    :param retry_after: Seconds until the next clock hour, when its destination has
        accepted :func:`forwarded_items_per_hour` forwarded occurrences in this one.
    """

    receipt: PendingDelivery | None = field(default=None, repr=False)
    duplicate: bool = False
    dropped: bool = False
    stale: bool = False
    backlog_full: bool = False
    gated: bool = False
    retry_after: int | None = None


@dataclass(frozen=True)
class TransitionDeliveryResult:
    changed: bool = False
    mismatch: bool = False
    invalid_transition: bool = False
    gated: bool = False


@dataclass(frozen=True)
class RecountDeliveryBacklogResult:
    recounted: bool = False
    gated: bool = False


@dataclass(frozen=True)
class DisconnectConnectionDeliveriesResult:
    disconnected: bool = False
    incomplete: bool = False
    rule_present: bool = False
    invalidated: int = 0
    gated: bool = False


def checkpoint_reason(value: str | None, *, gap: bool = False) -> str | None:
    if value is None:
        return None
    allowed = COVERAGE_GAP_REASONS if gap else RETRY_REASONS
    return value if value in allowed else ("coverage_gap" if gap else "retry_required")
