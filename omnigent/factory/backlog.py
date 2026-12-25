"""Advisory role backlog snapshots and cooldowns, local to one runtime/replica."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from cachetools import LRUCache

from omnigent.db.db_models import current_workspace_id
from omnigent.entities import Conversation, ConversationItem
from omnigent.harness_plugins import harness_capabilities
from omnigent.inner.native_attachments import framework_context_ids, framework_text_notice_block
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


@dataclass
class _Note:
    id: str
    key: tuple[int, str]
    project_id: str | None
    text: str
    ticket_generations: dict[str, str]
    accepted_at: float = 0
    injected_at: float = 0


class RoleBacklog:
    def __init__(self) -> None:
        self.enabled: Callable[[], bool] = lambda: False
        self.stalls: LRUCache[tuple[int, str, str], _Stall] = LRUCache(1024)
        self.notes: LRUCache[tuple[int, str], _Note] = LRUCache(1024)
        self.attempts: LRUCache[str, _Note] = LRUCache(1024)
        self.reservations: LRUCache[tuple[int, str], str] = LRUCache(1024)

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
        if self._unavailable(key, now):
            return content
        stalled: dict[str, str] = {}
        for ticket_key, stall in list(self.stalls.items()):
            if now - stall.observed_at >= OLDEST_WAIT_SECONDS:
                del self.stalls[ticket_key]
            elif (
                ticket_key[:2] == (key[0], conversation.project_id) and stall.session_id == key[1]
            ):
                stalled[ticket_key[2]] = stall.generation
        queued = [
            item for item in waiting if item.type == "message" and item.status == "in_progress"
        ]
        age = max(0, now - min((item.created_at for item in queued), default=now))
        if len(queued) < WAITING_COUNT and age < OLDEST_WAIT_SECONDS and not stalled:
            return content
        if not await asyncio.to_thread(self.enabled):
            return content
        if self._unavailable(key, time.time()):
            return content
        note = (
            f"Factory catch-up: {len(queued)} waiting messages; oldest {int(age // 60)} min. "
            f"Stalled assigned tickets: {', '.join(stalled) or 'none'}.\n{RECOVERY_GUIDANCE}"
        )
        attempt = _Note(uuid.uuid4().hex, key, conversation.project_id, note, stalled)
        self.notes[key] = self.attempts[attempt.id] = attempt
        self.reservations[key] = attempt.id
        return [{**framework_text_notice_block(note), "context_id": attempt.id}, *content]

    def _unavailable(self, key: tuple[int, str], now: float) -> bool:
        note = self.notes.get(key)
        return key in self.reservations or (
            note is not None and 0 < note.accepted_at > now - NOTE_COOLDOWN_SECONDS
        )

    def release(self, conversation: Conversation, content: list[dict[str, Any]]) -> None:
        """Release only this forward's reservation, retaining attempts for delayed receipts."""
        key = (current_workspace_id(), conversation.id)
        if self.reservations.get(key) in framework_context_ids(content):
            self.reservations.pop(key, None)

    def delivered(
        self,
        conversation: Conversation,
        content: list[dict[str, Any]],
        *,
        context_injected: bool,
    ) -> None:
        """Record runner acceptance separately from confirmed context injection."""
        key = (current_workspace_id(), conversation.id)
        for attempt_id in framework_context_ids(content):
            note = self.attempts.get(attempt_id)
            if note is None or note.key != key:
                continue
            self._accepted(note)
            if context_injected:
                self.confirmed(conversation.id, attempt_id)

    def _accepted(self, note: _Note) -> None:
        if self.reservations.get(note.key) == note.id:
            self.reservations.pop(note.key, None)
        if not note.accepted_at:
            note.accepted_at = time.time()
        current = self.notes.get(note.key)
        if current is None or current.accepted_at < note.accepted_at:
            self.notes[note.key] = note

    def confirmed(self, session_id: str, attempt_id: str) -> None:
        """Apply a harness receipt to its original attempt, including an early receipt."""
        note = self.attempts.get(attempt_id)
        if note is None or note.key != (current_workspace_id(), session_id) or note.injected_at:
            return
        self._accepted(note)
        note.injected_at = time.time()
        for ticket_key, stall in self.stalls.items():
            if (
                ticket_key[:2] == (note.key[0], note.project_id)
                and stall.session_id == session_id
                and not stall.noted_at
                and note.ticket_generations.get(ticket_key[2]) == stall.generation
            ):
                stall.noted_at = note.injected_at
