"""Read-only decisions before a pending event is disclosed or its ticket is linked back."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from omnigent.entities import Project
from omnigent.entities.project import is_project_owner
from omnigent.factory.beta.acceptance import (
    OPEN_DELIVERY_STATES,
    DeliveryReason,
    PendingDelivery,
    rule_authority_digest,
)
from omnigent.factory.beta.connection_rules import ConnectionRule
from omnigent.factory.beta.source_access import NotVisible, Revoked, SourceGrant, Unknown
from omnigent.factory.connectors.types import Item

ItemFetch = Item | NotVisible | Revoked | Unknown
#: :func:`~omnigent.factory.beta.source_access.fetch_source_item`, bound to its runtime.
FetchItem = Callable[..., Awaitable[ItemFetch]]
#: :func:`~omnigent.factory.beta.source_access.check_source_grant` for posting, bound.
CheckPermission = Callable[..., Awaitable[SourceGrant]]
TicketLinkReason = Literal[
    "post_ticket_link_off",
    "not_delivered",
    "delivery_invalidated",
    "rule_paused",
    "ticket_not_linked",
    "ticket_unavailable",
    "factory_disabled",
    "post_permission_revoked",
    "post_permission_unknown",
]


@dataclass(frozen=True)
class DisclosureDecision:
    action: Literal["disclose", "hold", "invalidate", "defer", "skip"]
    reason: DeliveryReason | None = None
    item: Item | None = field(default=None, repr=False, compare=False)


@dataclass(frozen=True, repr=False)
class TicketLink:
    """A Factory-confirmed link from a source item to its ticket's current project.

    :param ticket_project_id: The project the ticket is in now, or ``None`` once it's gone.
    """

    provider_instance: str
    item_id: str
    ticket_project_id: str | None


@dataclass(frozen=True)
class TicketLinkPostDecision:
    action: Literal["wait", "block", "cancel", "post"]
    reason: DeliveryReason | TicketLinkReason | None = None


def _rule_authority(
    record: PendingDelivery, rule: ConnectionRule | None, projects: Mapping[str, Project]
) -> ConnectionRule | Literal["paused"] | DeliveryReason:
    """The rule while it still authorizes *record*, ``"paused"``, or why authority was lost.

    :param projects: The rule's source and the record's destination, whoever owns them.
    """
    if rule is None:
        return DeliveryReason.ACCESS_UNAVAILABLE
    if rule.desired_state == "paused":
        return "paused"
    principal = rule.account_ref.principal_user_id
    if (rule.id, principal) != (record.connection_id, record.principal_user_id):
        return DeliveryReason.ACCESS_UNAVAILABLE
    if not is_project_owner(projects.get(rule.project_id), principal):
        return DeliveryReason.ACCESS_UNAVAILABLE
    if record.destination_project_id != rule.destination_project_id:
        return DeliveryReason.ACCESS_UNAVAILABLE
    if not is_project_owner(projects.get(record.destination_project_id), principal):
        return DeliveryReason.ACCESS_UNAVAILABLE
    if rule_authority_digest(rule) != record.authority_digest:
        return DeliveryReason.CONNECTION_CHANGED
    if (record.provider, record.provider_instance) != (rule.provider, rule.provider_instance):
        return DeliveryReason.ACCESS_UNAVAILABLE
    return rule


def _audience_grew(
    readers_at_accept: frozenset[str] | None,
    approved_audience: frozenset[str],
    current_readers: frozenset[str],
) -> bool:
    """Whether someone now reads the destination who neither did at acceptance nor was
    approved since; without the readers at acceptance, there's no evidence it didn't."""
    if readers_at_accept is None:
        return True
    return not current_readers <= readers_at_accept | approved_audience


def _source_ask(rule: ConnectionRule) -> dict[str, Any]:
    """The keywords both source reads take, from the rule that authorizes them."""
    return {
        "project_id": rule.project_id,
        "connection_ref": rule.account_ref.connection_ref,
        "principal_user_id": rule.account_ref.principal_user_id,
        "provider": rule.provider,
        "provider_instance": rule.provider_instance,
        "source_scope": rule.source_scope,
        "scope_key": rule.scope_key,
    }


async def decide_disclosure(
    record: PendingDelivery,
    *,
    current_rule: ConnectionRule | None,
    projects: Mapping[str, Project],
    fetch_item: FetchItem,
    readers_at_accept: frozenset[str] | None,
    approved_audience: frozenset[str],
    current_readers: frozenset[str],
) -> DisclosureDecision:
    """Skip terminal receipts and check disclosure authority without writing state.

    :param current_readers: Everyone with read access or higher on the destination now.
    """
    if record.state not in OPEN_DELIVERY_STATES:
        return DisclosureDecision("skip")
    authority = _rule_authority(record, current_rule, projects)
    if isinstance(authority, DeliveryReason):
        return DisclosureDecision("invalidate", authority)
    if authority == "paused":
        return DisclosureDecision("defer")
    if _audience_grew(readers_at_accept, approved_audience, current_readers):
        return DisclosureDecision("hold", DeliveryReason.AUDIENCE_CHANGED)
    result = await fetch_item(item_id=record.item_id, **_source_ask(authority))
    if isinstance(result, Item):
        return DisclosureDecision("disclose", item=result)
    if isinstance(result, Revoked):
        return DisclosureDecision("invalidate", DeliveryReason.ACCESS_UNAVAILABLE)
    if isinstance(result, NotVisible):
        return DisclosureDecision("invalidate", DeliveryReason.SOURCE_ITEM_UNAVAILABLE)
    return DisclosureDecision("hold", DeliveryReason.ACCESS_UNAVAILABLE)


async def decide_ticket_link_post(
    record: PendingDelivery,
    *,
    current_rule: ConnectionRule | None,
    ticket_link: TicketLink | None,
    projects: Mapping[str, Project],
    fetch_item: FetchItem,
    post_permission: CheckPermission,
    readers_at_accept: frozenset[str] | None,
    approved_audience: frozenset[str],
    current_readers: frozenset[str],
) -> TicketLinkPostDecision:
    """Whether a delivered item's ticket link may be posted on it now; read-only, and
    checked again on every attempt."""
    if current_rule is None or not current_rule.post_ticket_link:
        return TicketLinkPostDecision("cancel", "post_ticket_link_off")
    if record.state in OPEN_DELIVERY_STATES:
        return TicketLinkPostDecision("wait", "not_delivered")
    if record.state != "delivered":
        return TicketLinkPostDecision("cancel", "delivery_invalidated")
    authority = _rule_authority(record, current_rule, projects)
    if isinstance(authority, DeliveryReason):
        return TicketLinkPostDecision("cancel", authority)
    if authority == "paused":
        return TicketLinkPostDecision("wait", "rule_paused")
    if ticket_link is None:
        return TicketLinkPostDecision("wait", "ticket_not_linked")
    if (ticket_link.provider_instance, ticket_link.item_id, ticket_link.ticket_project_id) != (
        record.provider_instance,
        record.item_id,
        record.destination_project_id,
    ):
        return TicketLinkPostDecision("cancel", "ticket_unavailable")
    ask = _source_ask(authority)
    item = await fetch_item(item_id=record.item_id, **ask)
    if isinstance(item, Revoked):
        return TicketLinkPostDecision("cancel", DeliveryReason.ACCESS_UNAVAILABLE)
    if isinstance(item, NotVisible):
        return TicketLinkPostDecision("cancel", DeliveryReason.SOURCE_ITEM_UNAVAILABLE)
    if isinstance(item, Unknown):
        return TicketLinkPostDecision("block", DeliveryReason.ACCESS_UNAVAILABLE)
    permission = await post_permission(**ask)
    if isinstance(permission, Revoked):
        return TicketLinkPostDecision("cancel", "post_permission_revoked")
    if isinstance(permission, Unknown):
        # Factory being off for now is the one unknown that isn't worth blocking on.
        if permission.reason == "factory_disabled":
            return TicketLinkPostDecision("wait", "factory_disabled")
        return TicketLinkPostDecision("block", "post_permission_unknown")
    if _audience_grew(readers_at_accept, approved_audience, current_readers):
        return TicketLinkPostDecision("block", DeliveryReason.AUDIENCE_CHANGED)
    return TicketLinkPostDecision("post")
