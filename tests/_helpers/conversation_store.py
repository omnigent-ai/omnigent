"""Real conversation-store variants shared by paging scenarios."""

from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore


class FullRowsStore(SqlAlchemyConversationStore):
    """Decline optional direct tree reads through the subclass opt-in contract."""
