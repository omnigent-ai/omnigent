"""Per-user inbox attention, refreshed once for each session's latest user message."""

from __future__ import annotations

from typing import TYPE_CHECKING

from omnigent.entities import MessageData

if TYPE_CHECKING:
    from omnigent.factory.runtime import FactoryRuntime, SessionTurnEnd


def turn_end(runtime: FactoryRuntime, event: SessionTurnEnd) -> None:
    """Use the event owner's gate before reading messages or opening beta storage."""
    project_id = event.conversation.project_id
    if not runtime.enabled_for(event.owner_id) or not project_id or not runtime.beta_ready():
        return
    if not runtime.beta_open(project_id):
        return
    sessions = runtime.conversation_store
    boundary = event.conversation.next_position
    if sessions is None or boundary is None:
        return
    after = None
    # The hook reads at most ten pages. If it finds no user message in them,
    # the next turn end tries again.
    for _ in range(10):
        page = sessions.list_items(
            event.conversation.id,
            type="message",
            order="desc",
            limit=100,
            after=after,
            before_position=boundary,
        )
        for item in page.data:
            if (
                isinstance(item.data, MessageData)
                and item.data.role == "user"
                and (not item.data.is_meta or item.data.user_authored)
            ):
                runtime.beta.put_attention(
                    project_id,
                    event.owner_id,
                    event.conversation.id,
                    item.id,
                    event.status,
                    generation=boundary,
                )
                return
        if not page.has_more or not page.data:
            return
        after = page.data[-1].id
