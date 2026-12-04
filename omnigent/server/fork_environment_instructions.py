"""Tell a fork in a new environment that its source's local files stayed behind.

A fork copies its source's conversation, not its files. When the fork runs on
another host or in another workspace directory, anything the source left
uncommitted or local-only is absent, and agents otherwise read that as a fault to
debug. :class:`ForkEnvironmentInstructionsProvider` is a session-instructions
provider (see :mod:`omnigent.server.session_instructions`), so the guidance
reaches the fork's native launches through the session-init message.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from omnigent.runner.routing import routing_host_session
from omnigent.stores.conversation_store import (
    FORK_SOURCE_LABEL_KEY,
    SIDE_CHAT_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
)

if TYPE_CHECKING:
    from omnigent.entities import Conversation
    from omnigent.stores.conversation_store import ConversationStore

#: Fixed framework text; nothing from the session or its labels is spliced in.
FORK_ENVIRONMENT_INSTRUCTIONS = (
    "## Forked session workspace\n"
    "This session was forked from another session that ran on a different host or "
    "in a different workspace directory. The earlier conversation came with the "
    "fork, but the source's files did not: this workspace was set up separately, "
    "for example as a fresh clone or a new worktree. Uncommitted changes, untracked "
    "or git-ignored files, build outputs and other local-only state from the source "
    "session may be missing here, and paths or the branch mentioned earlier may "
    "differ. That is expected after such a fork, not a fault to debug. When the "
    "conversation refers to a file that isn't here, check whether it was committed "
    "and pushed; if it wasn't, tell the user it stayed in the source session's "
    "workspace and ask them to commit and push it or share its contents, instead of "
    "investigating why it is missing."
)

#: The source's labels routing reads; host and workspace are conversation columns.
_ROUTING_LABEL_KEYS = (SIDE_CHAT_LABEL_KEY, SIDE_CHAT_SOURCE_LABEL_KEY)


def _workspace_key(workspace: str | None) -> str | None:
    """Compare workspace paths without a trailing separator; ``None`` when unknown."""
    if not workspace:
        return None
    return workspace.rstrip("/\\") or workspace


def _environment(
    conversation: Conversation, conversation_store: ConversationStore
) -> tuple[str | None, str | None]:
    """The host whose runner serves *conversation* and the directory it works in.

    A side chat has no host or workspace of its own; it uses its source's.
    """
    owner = routing_host_session(conversation, conversation_store)
    host_id = owner.host_id if owner is not None else None
    workspace = conversation.workspace or (owner.workspace if owner is not None else None)
    return host_id, _workspace_key(workspace)


def fork_runs_in_new_environment(
    fork: Conversation, conversation_store: ConversationStore
) -> bool:
    """Whether *fork* is bound to another host or workspace than its fork source.

    Only a fork whose source had a workspace carries the fork-source label. A fork
    not yet bound to a host, or whose source is gone, is not compared.

    :param fork: The session being initialized on a runner.
    :param conversation_store: Store holding the fork's source.
    :returns: ``True`` when the source's local files can't be in the fork's workspace.
    """
    source_id = fork.labels.get(FORK_SOURCE_LABEL_KEY)
    if not source_id or source_id == fork.id:
        return False
    fork_host, fork_workspace = _environment(fork, conversation_store)
    if fork_host is None:
        return False
    source = conversation_store.get_conversation(source_id, label_keys=_ROUTING_LABEL_KEYS)
    if source is None:
        return False
    source_host, source_workspace = _environment(source, conversation_store)
    if source_host is not None and source_host != fork_host:
        return True
    return (
        fork_workspace is not None
        and source_workspace is not None
        and fork_workspace != source_workspace
    )


class ForkEnvironmentInstructionsProvider:
    """Guidance for forks bound to another host or workspace than their source.

    :param conversation_store: The server's conversation store, read on the
        session-init worker thread for the fork's source.
    """

    def __init__(self, conversation_store: ConversationStore) -> None:
        self._conversation_store = conversation_store

    def applies(self, conversation: Conversation) -> bool:
        """Only forks are read, so every other session's init needs no thread."""
        return bool(conversation.labels.get(FORK_SOURCE_LABEL_KEY))

    def current_instructions(self, conversation: Conversation) -> str | None:
        """Return the guidance when the fork left its source's environment."""
        if fork_runs_in_new_environment(conversation, self._conversation_store):
            return FORK_ENVIRONMENT_INSTRUCTIONS
        return None
