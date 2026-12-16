"""Creation-time proof for source-owner attribution, without changing turn authority."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy.orm import Session

from omnigent.db.envelope import EnvelopeDecodeError
from omnigent.db.utils import now_epoch
from omnigent.entities import MessageData
from omnigent.factory.board_scan import SYSTEM_ACTOR
from omnigent.factory.ticket_store import (
    NOTIFICATION_QUEUED,
    Ticket,
    notification_batch,
    notification_singleton_input_id,
    notification_singleton_recipient,
)
from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID

if TYPE_CHECKING:
    from omnigent.factory.access import FactoryCaller
    from omnigent.factory.runtime import FactoryRuntime

# Background digests can wait ten minutes before delivery.
EVENT_MAX_AGE_SECONDS = 15 * 60
INPUT_MAX_AGE_SECONDS = 5 * 60


def verified_source_event(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    source: Ticket,
    event_id: str,
    session: Session,
) -> bool:
    """Require a recent, settled digest for this session and the current audit actor.

    Direct/legacy deliveries without a server-owned recipient reservation fail closed.
    A later human turn by the same actor remains indistinguishable within the age bound.
    """
    recipient = caller.source_session_id
    conversations = factory.conversation_store
    if recipient is None or conversations is None:
        return False
    try:
        event = factory.tickets.get_event(source.project_id, source.id, event_id, session=session)
        now = now_epoch()
        if (
            event is None
            or event.notification_state != NOTIFICATION_QUEUED
            or not 0 <= now - event.created_at <= EVENT_MAX_AGE_SECONDS
            or event.actor.user_id != caller.user_id
            or not (
                event.actor.session_id is not None
                or event.actor.agent_id == SYSTEM_ACTOR
                or event.actor.user_id == source.owner_id
            )
        ):
            return False
        try:
            batch = notification_batch(event)
        except EnvelopeDecodeError:
            if notification_singleton_recipient(event) != recipient:
                return False
            input_id = notification_singleton_input_id(event)
        else:
            if batch.session_id != recipient:
                return False
            input_id = batch.input_id
        item = conversations.get_item(recipient, input_id)
        return (
            item is not None
            and item.type == "message"
            and isinstance(item.data, MessageData)
            and item.data.role == "user"
            and item.response_id != PENDING_INPUT_RESPONSE_ID
            and item.created_by == event.actor.user_id
            and 0 <= now - item.created_at <= INPUT_MAX_AGE_SECONDS
        )
    except (EnvelopeDecodeError, ValueError):
        return False
