"""Seed future-writer saved rows without relaxing the current admission ceiling."""

from sqlalchemy import update

from omnigent.db.db_models import SqlConversationItem, current_workspace_id
from omnigent.entities.conversation import ConversationItem, NewConversationItem
from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore


def seed_saved_inputs(
    store: SqlAlchemyConversationStore,
    conversation_id: str,
    items: list[NewConversationItem],
) -> list[ConversationItem]:
    """Persist caller-specified statuses as data from a future, larger-cap writer."""
    rows = store.append(
        conversation_id,
        [item.model_copy(update={"response_id": "seed_history"}) for item in items],
    )
    with store._conv_session_immediate("seed_future_saved_inputs") as session:
        session.execute(
            update(SqlConversationItem)
            .where(
                SqlConversationItem.workspace_id == current_workspace_id(),
                SqlConversationItem.conversation_id == conversation_id,
                SqlConversationItem.id.in_([item.id for item in rows]),
            )
            .values(response_id=PENDING_INPUT_RESPONSE_ID)
        )
    return [item.model_copy(update={"response_id": PENDING_INPUT_RESPONSE_ID}) for item in rows]
