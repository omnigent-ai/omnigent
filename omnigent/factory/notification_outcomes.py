"""Report Factory notification decisions without putting ticket content in telemetry."""

from __future__ import annotations

import contextvars
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from opentelemetry import metrics

from omnigent.factory.ticket_store import NOTIFICATION_DIGEST_PENDING, NOTIFICATION_SKIPPED
from omnigent.runtime.telemetry import telemetry_guarded
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY

if TYPE_CHECKING:
    from omnigent.db.db_models import SqlProjectTicketEvent
    from omnigent.entities import Conversation
    from omnigent.factory.notifications import DeliverTurn
    from omnigent.factory.ticket_store import PendingNotification, TicketEvent

_logger = logging.getLogger("omnigent.factory.notifications")

Reason = Literal["routine", "no_taker", "no_host", "expired", "lost_access", "relay_limit"]


@dataclass
class Decision:
    """Carry one event's routing decisions until the store confirms settlement."""

    reason: Reason | None = None
    role_id: str | None = None
    message: str = "Ticket notification skipped"
    missed: list[tuple[Reason, str]] = field(default_factory=list)
    # A claim can finish an optional delivery before the event itself settles.
    notices: dict[str, Reason] = field(default_factory=dict)
    mention_order: list[str] | None = None
    role_names: dict[str, str] = field(default_factory=dict, repr=False)

    def record(self, event: PendingNotification | TicketEvent, state: int) -> None:
        if state == NOTIFICATION_SKIPPED:
            record_skip(event, self.reason, self.role_id, self.message)
            if self.role_id and self.reason:
                self.notices[self.role_id] = self.reason
        elif state == NOTIFICATION_DIGEST_PENDING and self.reason == "relay_limit":
            # The digest still goes to the router, but the relay was suppressed.
            record_miss(event, self.reason, self.role_id)
            if self.role_id:
                self.notices[self.role_id] = self.reason
        self.record_misses(event)

    def record_misses(self, event: PendingNotification | TicketEvent) -> None:
        for reason, role_id in self.missed:
            record_miss(event, reason, role_id)
            self.notices[role_id] = reason
        self.missed.clear()


@telemetry_guarded
def record_outcome(
    outcome: Literal["delivered", "skipped", "missed", "failed", "deferred"],
    reason: Reason | None = None,
) -> None:
    """Count notification attempts and decisions. A digest is one attempt."""
    attributes: dict[str, str] = {"outcome": outcome}
    if reason is not None:
        attributes["reason"] = reason
    metrics.get_meter("omnigent.factory.notifications").create_counter(
        "omnigent.factory.notification.outcomes",
        description=(
            "Notification attempts, skipped events and missed role deliveries. "
            "Only local turns report no_host. Two-process HTTP turns omit it."
        ),
    ).add(1, attributes=attributes)


def session_role(session: Conversation) -> str | None:
    return session.labels.get(PROJECT_IDENTITY_LABEL_KEY)


def log_notice(
    event: PendingNotification | TicketEvent | SqlProjectTicketEvent,
    message: str,
    role_id: str | None = None,
    reason: Reason | None = None,
) -> None:
    if reason is not None:
        message += f" reason={reason}"
    log = _logger.info if reason == "routine" else _logger.warning
    log(
        message + " project=%s ticket=%s position=%d role_id=%s",
        event.project_id,
        event.ticket_id,
        event.position,
        role_id or "-",
    )


def record_miss(
    event: PendingNotification | TicketEvent, reason: Reason | None, role_id: str | None
) -> None:
    record_outcome("missed", reason)
    log_notice(event, "Ticket notification missed role", role_id, reason)


def record_skip(
    event: PendingNotification | TicketEvent | None,
    reason: Reason | None = None,
    role_id: str | None = None,
    message: str = "Ticket notification skipped",
) -> None:
    record_outcome("skipped", reason)
    if event is None:
        return
    if reason == "lost_access":
        message += " (author no longer has access)"
    log_notice(event, message, role_id, reason)


# Only the local transport knows which retry came from a missing host.
# The shared delivery protocol also returns None for other replicas' turns.
no_host_retry: contextvars.ContextVar[bool | None] = contextvars.ContextVar(
    "factory_no_host_retry", default=None
)


async def observed_turn(
    deliver: DeliverTurn,
    event: TicketEvent | None,
    session: Conversation,
    text: str,
    *,
    optional_misses: dict[str, Reason] | None = None,
    **options: Any,
) -> bool | None:
    token = no_host_retry.set(False)
    try:
        accepted = await deliver(session, text, **options)
        if accepted is None and no_host_retry.get():
            outcome = "failed" if optional_misses is not None else "deferred"
            record_outcome(outcome, "no_host")
            if optional_misses is not None and event is not None:
                role_id = session_role(session)
                if role_id:
                    optional_misses[role_id] = "no_host"
                log_notice(event, "Notification failed", role_id, "no_host")
        return accepted
    finally:
        no_host_retry.reset(token)
