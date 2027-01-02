"""Deliver a connection's pending receipt to its project's router, then record the answer."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from omnigent.factory.beta.acceptance import (
    DeliveryReason,
    PendingDelivery,
    TransitionDeliveryResult,
)
from omnigent.factory.beta.connection_rules import ConnectionRuleStore
from omnigent.factory.beta.disclosure import _rule_authority
from omnigent.factory.connection_deliveries import ConnectionDelivery
from omnigent.factory.managed_tasks import PROVIDERS
from omnigent.factory.notifications import TurnActor

if TYPE_CHECKING:
    from omnigent.entities import Conversation
    from omnigent.factory.notifications import DeliverTurn
    from omnigent.factory.runtime import FactoryRuntime

#: What sends a connection delivery's turn, which nobody typed.
CONNECTION_DELIVERY_AUTOMATIC = "connection_delivery"


@dataclass(frozen=True)
class ReceiptDelivery:
    """Where one delivery of a receipt stands.

    :param state: ``delivered`` or ``invalidated`` once the router's session answered, or
        ``invalidated`` when the connection no longer authorizes the receipt. ``pending``
        when its rule is paused, there's no live router or the answer was to retry; the
        receipt then stays pending, and a later forward of the same occurrence retries it.
    :param transition: The receipt's state change, for a decided state.
    """

    state: Literal["delivered", "invalidated", "pending"]
    transition: TransitionDeliveryResult | None = None


async def deliver_receipt(
    factory: FactoryRuntime,
    deliver: DeliverTurn,
    owner_scope: Callable[[str | None], AbstractContextManager[object]],
    project_id: str,
    receipt: PendingDelivery,
    text: str,
    *,
    level_cap: int | None,
) -> ReceiptDelivery:
    """Send *text* for *receipt* to its project's live router as one turn by the receipt's
    principal, in that principal's account scope, then record the session's answer.

    Right before sending, the connection must still authorize the receipt and the
    principal must still own the project. The turn carries the receipt's connection
    delivery, whose notice dispatch adds. Its stable id is the receipt's key, so a retry
    finds the turn it saved before instead of adding another. A sent turn is never taken
    back.

    The turn goes to the receipt's recorded session, even after the project's router
    changes, since an unanswered send may have saved it there. Only that session's
    refusal for good moves the receipt to the current router. A session that was deleted
    or left the project counts as such a refusal and gets nothing.

    :param owner_scope: The server's Factory owner scope, at the account's current generation.
    :param level_cap: The most the turn may do, kept until the Lead finishes it.
    """
    principal = receipt.principal_user_id
    project = await asyncio.to_thread(factory.project, project_id)
    router = (
        await asyncio.to_thread(factory.live_router_session, project)
        if project is not None
        else None
    )
    if project is None or router is None:
        return ReceiptDelivery("pending")
    rule = await asyncio.to_thread(
        ConnectionRuleStore(factory.beta).get, project.id, receipt.connection_id
    )
    # Disclosure's own rule and owner checks, in its order.
    authority = _rule_authority(receipt, rule, {project.id: project})
    if authority == "paused":
        return ReceiptDelivery("pending")
    if isinstance(authority, DeliveryReason):
        return await _record(factory, project.id, receipt, "invalidated", authority)
    delivery = ConnectionDelivery(
        PROVIDERS[receipt.provider].source,
        receipt.provider_instance,
        receipt.connection_id,
        project.id,
        receipt.dedup_key,
    )
    target = receipt.target_session_id
    if target is None:
        # Record where the turn goes before sending it, so a retry goes there too.
        if not await asyncio.to_thread(
            factory.beta.retarget_delivery, project.id, receipt.dedup_key, None, router.id
        ):
            return ReceiptDelivery("pending")
        target = router.id
    session = router
    if target != router.id:
        sessions = factory.conversation_store
        session = await asyncio.to_thread(sessions.get_conversation, target) if sessions else None
        if session is not None and session.project_id != project.id:
            # A session that left the project is treated like a deleted one.
            session = None

    async def send(to: Conversation) -> bool | None:
        return await deliver(
            to,
            text,
            actor=TurnActor(principal, level_cap),
            stable_id=receipt.dedup_key[:32],
            automatic=CONNECTION_DELIVERY_AUTOMATIC,
            connection_delivery=delivery.saved(),
        )

    # Only a principal who still owns the project sends in its account's scope.
    scope = await asyncio.to_thread(owner_scope, principal)
    with scope:
        # A deleted session holds no turn, like one that refused it for good.
        saved = await send(session) if session is not None else False
        if saved is False and target != router.id:
            moved = await asyncio.to_thread(
                factory.beta.retarget_delivery, project.id, receipt.dedup_key, target, router.id
            )
            saved = await send(router) if moved else None
    if saved is None:
        return ReceiptDelivery("pending")
    if saved:
        return await _record(factory, project.id, receipt, "delivered", None)
    # The router's session refused the turn for good.
    return await _record(
        factory, project.id, receipt, "invalidated", DeliveryReason.ACCESS_UNAVAILABLE
    )


async def _record(
    factory: FactoryRuntime,
    project_id: str,
    receipt: PendingDelivery,
    target: Literal["delivered", "invalidated"],
    reason: DeliveryReason | None,
) -> ReceiptDelivery:
    transition = await asyncio.to_thread(
        factory.beta.transition_delivery, project_id, receipt.dedup_key, "pending", target, reason
    )
    return ReceiptDelivery(target, transition)
