"""Resolve a session's project MCP disables for its Claude and Codex harness launches.

The disables come from the session's own project, read under that project's owner,
whoever triggers the launch. Children are mostly stored unfiled, so a session
without a project uses its root session's. Only active harness families are
resolved, and while none is active nothing here reads anything.

The result rides each launch's own carrier (the session-init snapshot, the
launch-metadata read): absent means no project contribution, ``[]`` means
resolved and empty. A failed read leaves it absent, so the launch keeps the
host's own disables.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
from typing import TYPE_CHECKING

from omnigent.runner.session_init_protocol import SESSION_INIT_PAYLOAD_KEY
from omnigent.server.feature_flags import FeatureFlags, McpDisabledServersGate, active_harnesses

if TYPE_CHECKING:
    from omnigent.entities import Conversation
    from omnigent.mcp_disabled_servers import ServerKey
    from omnigent.stores.conversation_store import ConversationStore
    from omnigent.stores.project_store import ProjectStore

#: The session-init snapshot and launch-metadata field carrying the disables.
MCP_PROJECT_DISABLED_FIELD = "mcp_project_disabled"
_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ProjectMcpDisabledResolver:
    """The server's stores and gates for resolving project MCP disables."""

    project_store: ProjectStore
    conversation_store: ConversationStore | None
    gate: McpDisabledServersGate
    feature_flags: FeatureFlags

    def active_harnesses(self) -> list[str]:
        """The active families, read live and without I/O."""
        return active_harnesses(self.gate, self.feature_flags)

    def resolve(self, conversation: Conversation, active: list[str]) -> list[ServerKey]:
        """Read *conversation*'s project disables for the *active* families.

        At most a project and a preference primary-key read, plus one for the
        root session when *conversation* is an unfiled child.
        """
        project_id = conversation.project_id
        root_id = conversation.root_conversation_id
        if (
            project_id is None
            and root_id
            and root_id != conversation.id
            and self.conversation_store is not None
        ):
            root = self.conversation_store.get_conversation(root_id, label_keys=())
            project_id = root.project_id if root is not None else None
        if project_id is None:
            return []
        entries = self.project_store.resolve_mcp_disabled(project_id)
        return [entry for entry in entries or () if entry.harness in active]


_resolver: ProjectMcpDisabledResolver | None = None


def register_project_mcp_disabled_resolver(
    resolver: ProjectMcpDisabledResolver,
) -> Callable[[], None]:
    """Install *resolver* for this process, and return a function that removes it."""
    global _resolver
    _resolver = resolver

    def unregister() -> None:
        global _resolver
        if _resolver is resolver:
            _resolver = None

    return unregister


async def project_mcp_disabled_for(
    conversation: Conversation, *, store_slots: asyncio.Semaphore | None = None
) -> list[dict[str, str]] | None:
    """*conversation*'s project disables in wire form, or ``None`` to leave the field out.

    ``None`` without any read when no resolver is installed or no family is
    active; ``None`` after a failed read, which is logged.

    :param store_slots: The caller's limit on concurrent store reads, if it has one.
    """
    from omnigent.mcp_disabled_servers import server_key_entries

    resolver = _resolver
    if resolver is None:
        return None
    active = resolver.active_harnesses()
    if not active:
        return None
    try:
        async with store_slots or nullcontext():
            entries = await asyncio.to_thread(resolver.resolve, conversation, active)
    except Exception as error:
        _logger.warning(
            "mcp_project_disabled_resolve_failed session=%s error=%s; "
            "project MCP disables not applied",
            conversation.id,
            type(error).__name__,
            exc_info=True,
            extra={"session_id": conversation.id},
        )
        return None
    return server_key_entries(entries)


async def with_mcp_project_disabled(
    payload: dict[str, object],
    conversation: Conversation,
    *,
    store_slots: asyncio.Semaphore | None = None,
) -> dict[str, object]:
    """Add *conversation*'s project disables to a session-init *payload*'s snapshot.

    :param payload: A body from
        :func:`~omnigent.runner.session_init_protocol.build_runner_session_init_payload`.
    :returns: *payload* itself when the field stays out, else a copy carrying it.
    """
    envelope = payload.get(SESSION_INIT_PAYLOAD_KEY)
    if not isinstance(envelope, dict) or not isinstance(envelope.get("snapshot"), dict):
        return payload
    disabled = await project_mcp_disabled_for(conversation, store_slots=store_slots)
    if disabled is None:
        return payload
    snapshot = {**envelope["snapshot"], MCP_PROJECT_DISABLED_FIELD: disabled}
    return {**payload, SESSION_INIT_PAYLOAD_KEY: {**envelope, "snapshot": snapshot}}
