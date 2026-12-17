"""Real store setup for an accepted Factory digest, with explicit author and recipient."""

from omnigent.entities import MessageData, NewConversationItem
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.ticket_store import (
    NOTIFICATION_DIGEST_PENDING,
    NOTIFICATION_QUEUED,
    EventActor,
    TicketEvent,
    notification_singleton_input_id,
)


def saved_ticket_digest(
    factory: FactoryRuntime,
    project_id: str,
    ticket_id: str,
    recipient: str,
    actor: EventActor,
    *,
    singleton: bool = False,
    server_delivery: bool = True,
) -> tuple[TicketEvent, str]:
    event = factory.tickets.append_event(
        project_id,
        ticket_id,
        kind="comment",
        payload={"text": "Follow-up work", "audience": "agents"},
        actor=actor,
        notification_state=NOTIFICATION_DIGEST_PENDING,
    )
    assert event is not None and factory.conversation_store is not None
    batch = None
    if singleton:
        reserved = factory.tickets.reserve_notification_singleton(event, session_id=recipient)
        assert reserved is not None
        input_id = notification_singleton_input_id(reserved)
    else:
        batch = factory.tickets.reserve_notification_batch(
            [event], session_id=recipient, text="Follow-up work"
        )
        assert batch is not None
        input_id = batch.input_id
    factory.conversation_store.append(
        recipient,
        [
            NewConversationItem(
                type="message",
                response_id="delivered-turn",
                stable_id=input_id,
                data=MessageData(role="user", content=[]).model_copy(
                    update={"ticket_delivery": recipient if server_delivery else None}
                ),
                created_by=actor.user_id,
            )
        ],
    )
    if batch is not None:
        assert factory.tickets.settle_notification_batch(batch, NOTIFICATION_QUEUED)
    else:
        assert factory.tickets.set_notification_state(event, NOTIFICATION_QUEUED)
    return event, input_id
