"""Shared persisted lifecycle state for role sessions across public-id stores."""

import asyncio

from omnigent.stores import ConversationStore
from omnigent.stores.conversation_store import FACTORY_STOPPED_BY_LABEL_KEY


async def clear_role_stop(conversations: ConversationStore, session_id: str) -> bool:
    """Clear the observed Stop marker through the store's public-id boundary."""
    labels = await asyncio.to_thread(
        conversations.get_labels, session_id, (FACTORY_STOPPED_BY_LABEL_KEY,)
    )
    stopped_by = labels.get(FACTORY_STOPPED_BY_LABEL_KEY)
    if stopped_by is None:
        return True
    return await asyncio.to_thread(
        conversations.replace_label_if,
        session_id,
        FACTORY_STOPPED_BY_LABEL_KEY,
        expected=stopped_by,
        value=None,
    )
