"""The owner's saved system prompts, added to their sessions' instructions when they start.

A person's default prompt applies to all their sessions. A project's prompt applies to
the sessions filed in it. Both are read for the session's owner, so another person's
project text never reaches a session.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.permissions import session_memory_owner_id

if TYPE_CHECKING:
    from collections.abc import Callable

    from omnigent.entities import Conversation
    from omnigent.stores.conversation_store import ConversationStore
    from omnigent.stores.project_store import ProjectStore
    from omnigent.stores.user_settings_store import UserSettingsStore

#: Key of the project's prompt inside its free-form config.
PROJECT_SYSTEM_PROMPT_KEY = "system_prompt"
#: Refusal for an agent's request to change a saved prompt: it becomes instructions later.
AGENT_SYSTEM_PROMPT_REFUSAL = "Only a person can change a system prompt, not an agent"

DEFAULT_SYSTEM_PROMPT_HEADING = (
    "## Default system prompt\n"
    "The owner of this session saved these instructions for all their sessions."
)
PROJECT_SYSTEM_PROMPT_HEADING = (
    "## Project system prompt\n"
    "The owner of this session saved these instructions for every session in this project. "
    "Where they conflict with the owner's default system prompt, follow these."
)


class OwnerSystemPromptProvider:
    """The owner's default prompt and their project's prompt, for each session they own.

    :param settings_store: Where each owner's default prompt is saved.
    :param conversation_store: Resolves the root session whose owner the text belongs to.
    :param project_store: Reads the session's project, or ``None`` without projects.
    :param single_user: Whether the server runs without authentication; every session
        then belongs to the local user.
    :param feature_flags: Read at each use, so turning the flag off stops the text
        from the next session start.
    """

    #: claude-sdk also gets the text, so both Claude harnesses behave the same.
    for_sdk_harnesses = True

    def __init__(
        self,
        settings_store: UserSettingsStore,
        conversation_store: ConversationStore,
        project_store: ProjectStore | None,
        *,
        single_user: bool,
        feature_flags: Callable[[], FeatureFlags],
    ) -> None:
        self._settings_store = settings_store
        self._conversation_store = conversation_store
        self._project_store = project_store
        self._single_user = single_user
        self._feature_flags = feature_flags

    def applies(self, conversation: Conversation) -> bool:
        """Only the flag is read here, on the event loop."""
        del conversation  # The flag alone decides, so no session read is needed.
        return self._feature_flags().may_be_enabled(Feature.DEFAULT_SYSTEM_PROMPT)

    def current_instructions(self, conversation: Conversation) -> str | None:
        """Return the owner's default and project prompts, or ``None`` when neither is set."""
        owner_id: str | None = None
        if not self._single_user:
            owner_id = session_memory_owner_id(self._conversation_store, conversation).user_id
            if owner_id is None:
                return None
        if not self._feature_flags().enabled_for(Feature.DEFAULT_SYSTEM_PROMPT, owner_id):
            return None
        blocks: list[str] = []
        default = self._settings_store.get_default_system_prompt(user_id=owner_id)
        if default:
            blocks.append(f"{DEFAULT_SYSTEM_PROMPT_HEADING}\n\n{default}")
        if conversation.project_id is not None and self._project_store is not None:
            # Scoped to the owner, so a project someone else owns reads as absent.
            project = self._project_store.get(conversation.project_id, user_id=owner_id)
            project_prompt = project.config.get(PROJECT_SYSTEM_PROMPT_KEY) if project else None
            if isinstance(project_prompt, str) and project_prompt.strip():
                blocks.append(f"{PROJECT_SYSTEM_PROMPT_HEADING}\n\n{project_prompt.strip()}")
        return "\n\n".join(blocks) or None
