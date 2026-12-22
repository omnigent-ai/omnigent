"""Advisory role backlog snapshots and cooldowns, local to one runtime/replica."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from cachetools import LRUCache

from omnigent.db.db_models import current_workspace_id
from omnigent.entities import Conversation, ConversationItem
from omnigent.harness_plugins import harness_capabilities
from omnigent.inner.native_attachments import framework_text_notice_block
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY

WAITING_COUNT = 5
OLDEST_WAIT_SECONDS = 30 * 60
NOTE_COOLDOWN_SECONDS = 15 * 60
RECOVERY_GUIDANCE = (
    "You may answer waiting messages in one turn by priority, reply briefly to FYIs, "
    "delegate within your helper limit, compact, stop your own stuck helper, hand a ticket "
    "back with a reason, or ask the Lead. Do not drop messages or mark them read unseen; "
    "skip any review, test or gate; set approval labels; change instructions; interrupt "
    "other roles; raise your limits; or contact the owner outside the ask flow."
)


@dataclass
class _Stall:
    session_id: str
    generation: str
    observed_at: float
    noted_at: float = 0


class RoleBacklog:
    def __init__(self) -> None:
        self.enabled: Callable[[], bool] = lambda: False
        self.stalls: LRUCache[tuple[int, str, str], _Stall] = LRUCache(1024)
        self.notes: LRUCache[tuple[int, str], tuple[float, str, tuple[str, ...]]] = LRUCache(1024)

    def observe(
        self,
        project_id: str,
        ticket_id: str,
        session_id: str | None,
        generation: str,
        behind: bool,
        now: float,
    ) -> float:
        """Remember an existing scan result and return this generation's first note time."""
        key = (current_workspace_id(), project_id, ticket_id)
        if not behind or not session_id:
            self.stalls.pop(key, None)
            return 0
        previous = self.stalls.get(key)
        if previous is None or (previous.session_id, previous.generation) != (
            session_id,
            generation,
        ):
            previous = self.stalls[key] = _Stall(session_id, generation, now)
        previous.observed_at = now
        return previous.noted_at

    async def content(
        self,
        conversation: Conversation,
        content: list[dict[str, Any]],
        waiting: Sequence[ConversationItem],
        harness: str | None,
    ) -> list[dict[str, Any]]:
        """Add transient context without changing saved messages or their authority."""
        from omnigent.server.message_sender import _is_harness_command

        capabilities = harness_capabilities().get(harness or "")
        if (
            not conversation.labels.get(PROJECT_IDENTITY_LABEL_KEY)
            or capabilities is None
            or not capabilities.factory_backlog_notes
            or _is_harness_command(content, harness)
            or (harness == "claude-native" and conversation.live_status in ("running", "waiting"))
        ):
            return content
        now = time.time()
        key = (current_workspace_id(), conversation.id)
        if key in self.notes and 0 < self.notes[key][0] > now - NOTE_COOLDOWN_SECONDS:
            return content
        stalled = []
        for ticket_key, stall in list(self.stalls.items()):
            if now - stall.observed_at >= OLDEST_WAIT_SECONDS:
                del self.stalls[ticket_key]
            elif (
                ticket_key[:2] == (key[0], conversation.project_id) and stall.session_id == key[1]
            ):
                stalled.append(ticket_key[2])
        queued = [
            item for item in waiting if item.type == "message" and item.status == "in_progress"
        ]
        age = max(0, now - min((item.created_at for item in queued), default=now))
        if len(queued) < WAITING_COUNT and age < OLDEST_WAIT_SECONDS and not stalled:
            return content
        if not await asyncio.to_thread(self.enabled):
            return content
        if key in self.notes and 0 < self.notes[key][0] > time.time() - NOTE_COOLDOWN_SECONDS:
            return content
        note = (
            f"Factory catch-up: {len(queued)} waiting messages; oldest {int(age // 60)} min. "
            f"Stalled assigned tickets: {', '.join(stalled) or 'none'}.\n{RECOVERY_GUIDANCE}"
        )
        self.notes[key] = (0, note, tuple(stalled))
        return [framework_text_notice_block(note), *content]

    def delivered(
        self,
        conversation: Conversation,
        content: list[dict[str, Any]],
        *,
        context_injected: bool = True,
    ) -> None:
        """Start cooldown on successful forwarding, and grace on confirmed injection."""
        key = (current_workspace_id(), conversation.id)
        note = self.notes.get(key)
        if (
            note is not None
            and not note[0]
            and any(block.get("context") == note[1] for block in content)
        ):
            delivered_at = time.time()
            self.notes[key] = (delivered_at, note[1], note[2])
            if not context_injected:
                return
            for ticket_key, stall in self.stalls.items():
                if (
                    ticket_key[:2] == (key[0], conversation.project_id)
                    and stall.session_id == key[1]
                    and not stall.noted_at
                    and ticket_key[2] in note[2]
                ):
                    stall.noted_at = delivered_at
