"""Read-only decisions before a pending event is disclosed or answered on its source."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from omnigent.entities import Project
from omnigent.factory.beta.acceptance import (
    OPEN_DELIVERY_STATES,
    DeliveryReason,
    PendingDelivery,
    authority_lost,
)
from omnigent.factory.beta.connection_rules import ConnectionRule, connection_owner
from omnigent.factory.beta.source_access import NotVisible, Revoked, SourceGrant, Unknown
from omnigent.factory.beta.source_access import Reason as SourceReason
from omnigent.factory.connectors.types import Item

ItemFetch = Item | NotVisible | Revoked | Unknown
#: :func:`~omnigent.factory.beta.source_access.fetch_source_item`, bound to its runtime.
FetchItem = Callable[..., Awaitable[ItemFetch]]
#: :func:`~omnigent.factory.beta.source_access.check_source_grant`, bound: it re-reads the
#: source scope and grants no posting rights.
CheckPermission = Callable[..., Awaitable[SourceGrant]]
SourceReplyReason = Literal[
    "replies_off",
    "not_delivered",
    "delivery_invalidated",
    "rule_paused",
    "ticket_not_linked",
    "link_mismatch",
    "source_access_revoked",
    "source_access_unknown",
]


@dataclass(frozen=True)
class DisclosureDecision:
    action: Literal["disclose", "invalidate", "defer", "skip"]
    reason: DeliveryReason | None = None
    item: Item | None = field(default=None, repr=False, compare=False)


@dataclass(frozen=True, repr=False)
class TicketLink:
    """A Factory-confirmed link from a source item to a ticket, in the ticket's current project.

    :param scope_key: The ``scope_key`` of the item's source; a GitHub item number is unique
        only within its repository.
    :param ticket_project_id: The project the ticket is in now, or ``None`` once it's gone.
    """

    provider_instance: str
    scope_key: str
    item_id: str
    ticket_id: str
    ticket_project_id: str | None


@dataclass(frozen=True)
class SourceReplyDecision:
    action: Literal["wait", "block", "cancel", "post"]
    reason: DeliveryReason | SourceReplyReason | SourceReason | None = None


def _rule_authority(
    record: PendingDelivery, rule: ConnectionRule | None, projects: Mapping[str, Project]
) -> ConnectionRule | Literal["paused"] | DeliveryReason:
    """The rule while it still authorizes *record*, ``"paused"``, or why authority was lost.

    :param projects: Projects by id, the rule's among them, whoever owns them.
    """
    if rule is None:
        return DeliveryReason.ACCESS_UNAVAILABLE
    if rule.desired_state == "paused":
        return "paused"
    lost = authority_lost(rule, record)
    if lost is not None:
        return lost
    # The user value, until a team rule's account_ref records its team.
    project = projects.get(rule.project_id)
    if project is None or connection_owner(project).id != rule.account_ref.principal_user_id:
        return DeliveryReason.ACCESS_UNAVAILABLE
    return rule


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
) -> DisclosureDecision:
    """Skip terminal receipts and check disclosure authority without writing state.

    A paused rule or an unknown answer from the source defers, which leaves the receipt
    as it is until a later pass.
    """
    if record.state not in OPEN_DELIVERY_STATES:
        return DisclosureDecision("skip")
    authority = _rule_authority(record, current_rule, projects)
    if isinstance(authority, DeliveryReason):
        return DisclosureDecision("invalidate", authority)
    if authority == "paused":
        return DisclosureDecision("defer")
    result = await fetch_item(item_id=record.item_id, **_source_ask(authority))
    if isinstance(result, Item):
        return DisclosureDecision("disclose", item=result)
    if isinstance(result, Revoked):
        return DisclosureDecision("invalidate", DeliveryReason.ACCESS_UNAVAILABLE)
    if isinstance(result, NotVisible):
        return DisclosureDecision("invalidate", DeliveryReason.SOURCE_ITEM_UNAVAILABLE)
    return DisclosureDecision("defer")


async def decide_source_reply(
    record: PendingDelivery,
    *,
    allow_reply: bool,
    ticket_id: str | None,
    current_rule: ConnectionRule | None,
    ticket_link: TicketLink | None,
    projects: Mapping[str, Project],
    fetch_item: FetchItem,
    post_permission: CheckPermission,
) -> SourceReplyDecision:
    """Whether the Lead's reply on *record*'s source item may go ahead now; read-only, and
    checked again on every attempt. Callers post only on ``post``, and only to the record's
    own item. ``post`` doesn't mean the Owner may post there: *post_permission* only re-reads
    the source scope.

    :param allow_reply: The connection's current Allow setting, read by the caller for each
        attempt and passed in.
    :param ticket_id: The ticket the reply links to, or ``None`` for an answer without one.
        A linked ticket must be linked to this item in its rule's source, and in the record's
        project, which is its connection's project.
    """
    if not allow_reply:
        return SourceReplyDecision("cancel", "replies_off")
    if record.state in OPEN_DELIVERY_STATES:
        return SourceReplyDecision("wait", "not_delivered")
    if record.state != "delivered":
        return SourceReplyDecision("cancel", "delivery_invalidated")
    authority = _rule_authority(record, current_rule, projects)
    if isinstance(authority, DeliveryReason):
        return SourceReplyDecision("cancel", authority)
    if authority == "paused":
        return SourceReplyDecision("wait", "rule_paused")
    if ticket_id is not None:
        # The Lead can resend without the ticket, so a missing link cancels.
        if ticket_link is None:
            return SourceReplyDecision("cancel", "ticket_not_linked")
        linked = (
            ticket_link.provider_instance,
            ticket_link.scope_key,
            ticket_link.item_id,
            ticket_link.ticket_project_id,
            ticket_link.ticket_id,
        )
        if linked != (
            record.provider_instance,
            authority.scope_key,
            record.item_id,
            authority.project_id,
            ticket_id,
        ):
            return SourceReplyDecision("cancel", "link_mismatch")
    ask = _source_ask(authority)
    item = await fetch_item(item_id=record.item_id, **ask)
    if isinstance(item, Revoked):
        return SourceReplyDecision("cancel", DeliveryReason.ACCESS_UNAVAILABLE)
    if isinstance(item, NotVisible):
        return SourceReplyDecision("cancel", DeliveryReason.SOURCE_ITEM_UNAVAILABLE)
    if isinstance(item, Unknown):
        return _unknown_reply(item, DeliveryReason.ACCESS_UNAVAILABLE)
    permission = await post_permission(**ask)
    if isinstance(permission, Revoked):
        return SourceReplyDecision("cancel", "source_access_revoked")
    if isinstance(permission, Unknown):
        return _unknown_reply(permission, "source_access_unknown")
    return SourceReplyDecision("post")


def _unknown_reply(
    answer: Unknown, reason: DeliveryReason | SourceReplyReason
) -> SourceReplyDecision:
    """Factory being off for now is the one unknown answer that isn't worth blocking on."""
    if answer.reason == "factory_disabled":
        return SourceReplyDecision("wait", answer.reason)
    return SourceReplyDecision("block", reason)
