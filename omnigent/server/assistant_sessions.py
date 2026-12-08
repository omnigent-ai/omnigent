"""Which session is a person's assistant (Otto): the one seam the mailbox and the tools depend on.

The profile-backed implementation binds each owner to one assistant session through
the ``assistant_profiles`` row and the server-only ``omnigent.assistant`` label. The
label alone is never trusted. Until that implementation is installed on
``app.state.assistant_sessions``, :class:`NoAssistantSessions` answers "no
assistant" everywhere, so the mailbox, sends and the doorbell stay inert.
"""

from __future__ import annotations

from typing import Any, Protocol

from omnigent.db.utils import builtin_agent_id
from omnigent.entities.conversation import Conversation
from omnigent.server.assistant_settings import ASSISTANT_DEFAULT_PERMISSION_MODE
from omnigent.server.auth import RESERVED_USER_LOCAL, AuthProvider, canonical_grantee_id
from omnigent.server.permissions import session_owner_id
from omnigent.stores.assistant_profile_store import AssistantProfileStore
from omnigent.stores.conversation_store import (
    ASSISTANT_LABEL_KEY,
    ASSISTANT_PERMISSION_MODE_LABEL_KEY,
    ConversationStore,
    assistant_permission_mode_label,
)
from omnigent.stores.permission_store import PermissionStore

# The built-in agent every Otto session runs. Hidden from the agent picker.
ASSISTANT_AGENT_NAME = "assistant"
ASSISTANT_AGENT_ID = builtin_agent_id(ASSISTANT_AGENT_NAME)
ASSISTANT_AGENT_IDS: frozenset[str] = frozenset({ASSISTANT_AGENT_ID})
# The origin of the assistant messages Otto's ``tell_person`` posts to the chat. A
# background turn shows only these, so the unread pointer may name only these.
ASSISTANT_TELL_ORIGIN = "tell_person"


def assistant_owner_id(auth_provider: AuthProvider | None, user_id: str | None) -> str:
    """The owner Otto is keyed by: the caller's canonical identity, or the local owner.

    Every key and label for a person goes through here, so one person has one Otto
    however their identity is written.
    """
    if user_id is None:
        return RESERVED_USER_LOCAL
    return canonical_grantee_id(auth_provider, user_id)


class AssistantSessions(Protocol):
    """Resolves owners to their assistant session and back, in the request's workspace."""

    def session_for(self, owner_user_id: str) -> str | None:
        """The owner's current assistant session, or ``None`` when they have none."""
        ...

    def owner_of(self, session_id: str, *, include_former: bool = False) -> str | None:
        """The owner whose assistant *session_id* is, or ``None``.

        :param include_former: Also answer for a session a rollover replaced, so mail
            for it can follow the owner to their current one. Privileges never use it.
        """
        ...


class NoAssistantSessions:
    """No session is anyone's assistant."""

    def session_for(self, owner_user_id: str) -> str | None:
        del owner_user_id
        return None

    def owner_of(self, session_id: str, *, include_former: bool = False) -> str | None:
        del session_id, include_former
        return None


class ProfileAssistantSessions:
    """Assistant sessions bound through ``assistant_profiles``, the label and the owner."""

    def __init__(
        self,
        conversations: ConversationStore,
        permissions: PermissionStore | None,
        profiles: AssistantProfileStore,
        auth_provider: AuthProvider | None = None,
    ) -> None:
        """Initialize the resolver.

        :param conversations: Reads each session's label, root and owner.
        :param permissions: Permission store. Without one, no session has an owner, so
            none is an assistant.
        :param profiles: The per-person bindings.
        :param auth_provider: Canonicalizes the session's owner the way the label is.
        """
        self._conversations = conversations
        self._permissions = permissions
        self._profiles = profiles
        self._auth_provider = auth_provider

    def session_for(self, owner_user_id: str) -> str | None:
        """The owner's current bound Otto session, or ``None`` while none is bound."""
        profile = self._profiles.get(owner_user_id)
        return None if profile is None else profile.session_id

    def owner_of(self, session_id: str, *, include_former: bool = False) -> str | None:
        """The owner of Otto's *session_id*, or ``None``.

        Current-only by default: the label names the owner, the owner's profile row
        points at *session_id*, and the session's owner is that owner. With
        ``include_former``, a session the profile has moved past still answers while
        the label and the session's owner agree.
        """
        conversation = self._conversations.get_conversation(
            session_id, label_keys=(ASSISTANT_LABEL_KEY,)
        )
        if conversation is None:
            return None
        owner = (conversation.labels or {}).get(ASSISTANT_LABEL_KEY)
        if not owner:
            return None
        profile = self._profiles.get(owner)
        if profile is None:
            return None
        if profile.session_id != session_id and not include_former:
            return None
        if not self._owned_by(conversation, owner):
            return None
        return owner

    def _owned_by(self, conversation: Conversation, owner: str) -> bool:
        """Whether the session's owner grant is *owner*.

        Without sign-in the server records no owner grant, and the one local person
        owns every session, so a session with no owner grant belongs to the local owner.
        """
        session_owner = session_owner_id(self._conversations, self._permissions, conversation)
        if session_owner is None and owner == RESERVED_USER_LOCAL:
            return True
        return session_owner is not None and (
            assistant_owner_id(self._auth_provider, session_owner) == owner
        )


def set_assistant_label(
    conversations: ConversationStore,
    session_id: str,
    owner: str,
    *,
    permission_mode: str = ASSISTANT_DEFAULT_PERMISSION_MODE,
) -> None:
    """Write Otto's server-owned labels on *session_id*: who it works for and the mode its
    owner picked. Every label write goes through here."""
    conversations.set_labels(
        session_id,
        {
            ASSISTANT_LABEL_KEY: owner,
            ASSISTANT_PERMISSION_MODE_LABEL_KEY: assistant_permission_mode_label(
                permission_mode, session_id
            ),
        },
        server_owned=True,
    )


def assistant_sessions(app: Any) -> AssistantSessions:
    """The app's installed :class:`AssistantSessions`, or one that knows no assistant."""
    state = getattr(app, "state", None)
    sessions = getattr(state, "assistant_sessions", None)
    return sessions if sessions is not None else NoAssistantSessions()
