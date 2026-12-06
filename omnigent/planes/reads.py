"""Named reads of session state that the project plane may use."""

from omnigent.stores import ConversationStore


def existing_session_ids(conversations: ConversationStore, session_ids: list[str]) -> set[str]:
    """Read existence in one batch without inferring it from a viewer's access."""
    return set(conversations.get_conversations(session_ids, label_keys=()))
