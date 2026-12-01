"""Each Slack thread is answered by its own fresh session, not by the Lead.

The Lead's long-running session has seen the whole board, so its Slack answers
could carry unrelated context into a channel other people read. A thread's
responder starts with only that thread: it may read the board, reply in its own
thread and ask the Lead for real work. The server refuses its board writes.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING

from fastapi import Request

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.stores.conversation_store import (
    SIDE_CHAT_SOURCE_LABEL_KEY,
    SLACK_RESPONDER_LABEL_KEY,
)
from omnigent.util.uuid import normalize_uuid

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from omnigent.entities import Conversation, Project
    from omnigent.stores import ConversationStore
    from omnigent.stores.project_slack_store import SlackBinding

# New responder sessions one Slack link may start per rolling hour.
NEW_RESPONDERS_PER_LINK_HOUR = 20
# How far up a caller's parents and side-chat sources the check looks.
_MAX_LINEAGE_DEPTH = 32
# One lock per link, so two deliveries for a new thread start one responder.
_creation_locks: dict[str, asyncio.Lock] = {}


@dataclass(frozen=True)
class SlackResponder:
    """The session answering one Slack thread of a project's link."""

    session_id: str
    binding_id: str
    thread_ts: str


def responder_label(binding_id: str, thread_ts: str) -> str:
    return f"{binding_id}:{thread_ts}"


def responder_title(thread_ts: str) -> str:
    """A stable title, so the thread's later messages find the same responder."""
    return f"Slack thread {thread_ts}"


def responder_of(conversation: Conversation) -> SlackResponder | None:
    """The thread *conversation* answers, from its server-owned label, else ``None``."""
    value = (conversation.labels or {}).get(SLACK_RESPONDER_LABEL_KEY) or ""
    binding_id, _, thread_ts = value.partition(":")
    if not binding_id or not thread_ts:
        return None
    return SlackResponder(normalize_uuid(conversation.id), binding_id, thread_ts)


def calling_responder_lineage(
    request: Request, conversations: ConversationStore
) -> SlackResponder | None:
    """The responder the calling agent runs under, itself or as a sub-agent or side chat.

    Requests without the orchestration-source header (people) never are. A lineage
    deeper than the bound is treated as a responder, so it is refused rather than let in.
    """
    raw_source = (request.headers.get(ORCHESTRATION_SOURCE_HEADER) or "").strip()
    current_id = normalize_uuid(raw_source) if raw_source else None
    seen: set[str] = set()
    while current_id is not None:
        if current_id in seen or len(seen) >= _MAX_LINEAGE_DEPTH:
            return SlackResponder(current_id, "", "")
        seen.add(current_id)
        current = conversations.get_conversation(current_id)
        if current is None:
            return None
        found = responder_of(current)
        if found is not None:
            return found
        source = current.side_chat_parent_id or (current.labels or {}).get(
            SIDE_CHAT_SOURCE_LABEL_KEY
        )
        parent = source or current.parent_conversation_id
        current_id = normalize_uuid(parent) if parent else None
    return None


def refuse_slack_responder(
    request: Request, conversations: ConversationStore, action: str
) -> None:
    """Raise 403 when the caller runs under a Slack thread's responder.

    :param action: What was attempted, for the message, e.g. ``"Commenting"``.
    """
    if ORCHESTRATION_SOURCE_HEADER not in request.headers:
        return
    if calling_responder_lineage(request, conversations) is not None:
        raise OmnigentError(
            f"{action} is refused for a Slack thread's responder. Ask the project's Lead "
            'with sys_session_message(session_id="lead") and say what the person wants.',
            code=ErrorCode.FORBIDDEN,
        )


def responder_write_guard(
    conversations: ConversationStore | None, action: str
) -> Callable[[Request], Awaitable[None]]:
    """A router dependency refusing every write a responder lineage makes; reads pass."""

    async def guard(request: Request) -> None:
        if conversations is None or request.method in ("GET", "HEAD", "OPTIONS"):
            return
        await asyncio.to_thread(refuse_slack_responder, request, conversations, action)

    return guard


async def find_responder(
    conversations: ConversationStore, project: Project, binding_id: str, thread_ts: str
) -> str | None:
    """The live responder session for the thread, if one was started."""
    page = await asyncio.to_thread(
        conversations.list_conversations,
        limit=20,
        title=responder_title(thread_ts),
        owned_by=project.user_id,
    )
    label = responder_label(binding_id, thread_ts)
    for conversation in page.data:
        if (
            conversation.project_id == project.id
            and not conversation.archived
            and (conversation.labels or {}).get(SLACK_RESPONDER_LABEL_KEY) == label
        ):
            return normalize_uuid(conversation.id)
    return None


async def ensure_responder(
    request: Request,
    project: Project,
    binding: SlackBinding,
    thread_ts: str,
    *,
    conversations: ConversationStore,
    may_start: Callable[[], bool],
) -> str | None:
    """The thread's responder session, starting it on the project's agent and host if needed.

    :param may_start: Asked only when a new session is needed; ``False`` means the
        link has started too many this hour.
    :returns: The session id, or ``None`` when *may_start* refused a new one.
    :raises OmnigentError: ``RUNNER_UNAVAILABLE`` when it can't start, so the watcher retries.
    """
    from omnigent.server.project_main_session import (
        default_project_agent_id,
        project_session_payload,
    )

    lock = _creation_locks.setdefault(binding.id, asyncio.Lock())
    async with lock:
        found = await find_responder(conversations, project, binding.id, thread_ts)
        if found is not None:
            return found
        if not may_start():
            return None
        create = getattr(request.app.state, "project_session_create", None)
        unavailable = "This Slack thread's responder couldn't start; the watcher will retry"
        if create is None:
            raise OmnigentError(unavailable, code=ErrorCode.RUNNER_UNAVAILABLE)
        label = responder_label(binding.id, thread_ts)

        async def label_responder(session_id: str) -> None:
            # Server-owned, so it is written here before launch, never seeded by a client.
            await asyncio.to_thread(
                conversations.set_labels, session_id, {SLACK_RESPONDER_LABEL_KEY: label}
            )

        try:
            payload = await project_session_payload(
                request,
                project,
                {
                    "project_id": project.id,
                    "title": responder_title(thread_ts),
                    "agent_id": project.config.get("agent_id"),
                },
            )
            if not payload.get("agent_id"):
                payload["agent_id"] = await default_project_agent_id(
                    request,
                    getattr(request.app.state, "agent_store", None),
                    payload.get("host_id"),
                )
            created = await create(request, project.user_id, payload, label_responder)
        except OmnigentError as exc:
            raise OmnigentError(unavailable, code=ErrorCode.RUNNER_UNAVAILABLE) from exc
        session_id = getattr(created, "id", None) or getattr(created, "session_id", None)
        if not isinstance(session_id, str):
            raise OmnigentError(unavailable, code=ErrorCode.RUNNER_UNAVAILABLE)
        return normalize_uuid(session_id)
