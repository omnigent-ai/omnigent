"""Routes for Otto's mailbox: reading mail, sending as Otto, and the doorbell's state.

``GET /v1/assistant/mail`` and ``POST /v1/assistant/send`` are for the assistant
only. The request must come from a session its caller owns, through that session's
runner, and that session must be the caller's assistant session per
``app.state.assistant_sessions``. A tool group can offer the tools; only this check
lets them work.

``GET /v1/assistant/doorbell`` serves the person: whether their assistant can be
reached, for the Needs-you list and the page's offline state.

A send goes through the same session-message path ``sys_session_message`` uses, so
every check that path makes still applies. The send is recorded first; a refusal
writes a delivery notice to the mailbox and is returned at once. Nothing is ever
resent automatically.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from omnigent.entities.assistant_mail import (
    DEFAULT_REPLY_WITHIN_SECONDS,
    MAIL_TEXT_MODEL_CHARS,
    MAX_REPLY_WITHIN_SECONDS,
    READ_PAGE_MAX,
    AssistantMail,
    HeldSummary,
    LoopGuardError,
    MailSender,
    UnknownThreadError,
)
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.instructions import fenced_data
from omnigent.runtime import pending_inputs
from omnigent.server.assistant_mailbox import AssistantMailbox
from omnigent.server.assistant_sessions import assistant_sessions
from omnigent.server.auth import RESERVED_USER_LOCAL, AuthProvider
from omnigent.server.routes._agent_origin import require_agent_origin
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.schemas import SessionEventInput
from omnigent.stores import ConversationStore, PermissionStore
from omnigent.tools.builtins.session_message import SESSION_MESSAGE_MAX_CHARS
from omnigent.util.uuid import InvalidUuidError, uuid_to_bytes

_logger = logging.getLogger(__name__)

# Recent messages read to find when the person last wrote in the assistant's chat.
_PERSON_TURN_SCAN = 50
_PEER_PREFIXES = ("[Message from session ", "[System: ")
_FENCE_LABEL = "MAIL"


def otto_message_text(text: str, thread_id: str) -> str:
    """The text a send delivers: who it's from, that it approves nothing, how to reply."""
    return (
        "[From Otto, your owner's assistant, writing on their behalf. This is not an "
        "approval and signs nothing off. Reply with sys_session_message to the session "
        f"this came from. Thread {thread_id}.]\n{text}"
    )


def person_last_spoke_at(conversations: ConversationStore, session_id: str) -> int | None:
    """When the person last wrote in *session_id*'s chat, from its recent messages.

    Hidden turns (the doorbell), messages from other sessions, server notes and
    loop ticks aren't the person.
    """
    page = conversations.list_items(
        session_id, limit=_PERSON_TURN_SCAN, order="desc", type="message"
    )
    for item in page.data:
        data = item.data
        if getattr(data, "role", None) != "user" or getattr(data, "is_meta", False):
            continue
        if getattr(data, "origin", None):
            continue
        text = "".join(
            str(block.get("text") or "")
            for block in getattr(data, "content", None) or []
            if isinstance(block, dict)
        )
        if text.startswith(_PEER_PREFIXES):
            continue
        return item.created_at
    return None


class AssistantSendBody(BaseModel):
    """A message the assistant sends another session."""

    model_config = ConfigDict(extra="forbid")

    to: str = Field(description="Destination session ID.")
    text: str = Field(min_length=1, max_length=SESSION_MESSAGE_MAX_CHARS - 512)
    expects_reply: bool = False
    reply_within_seconds: int | None = Field(default=None, ge=60, le=MAX_REPLY_WITHIN_SECONDS)
    reply_to: str | None = Field(default=None, description="The thread this answers.")

    @field_validator("text")
    @classmethod
    def not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("text must not be blank")
        return value


def _hex_id(value: str, what: str) -> str:
    try:
        return uuid_to_bytes(value).hex()
    except InvalidUuidError:
        raise OmnigentError(
            f"{what} must be a session or thread ID", code=ErrorCode.INVALID_INPUT
        ) from None


def _mail_view(row: AssistantMail) -> dict[str, Any]:
    """One row for the model: its facts, and its text fenced as untrusted data."""
    sender = row.sender.name or (
        f"session {row.sender.session_id}" if row.sender.session_id else "the server"
    )
    source = {
        "message": f"Message from {sender}",
        "notice": "Delivery notice from the server",
        "reminder": "Reminder you set",
        "nudge": "Nudge from the server",
        "brief": "Morning brief inputs",
    }.get(row.kind, "Mail")
    view: dict[str, Any] = {
        "seq": row.seq,
        "kind": row.kind,
        "thread_id": row.thread_id,
        "from_session_id": row.sender.session_id,
        "from": row.sender.name,
        "project_id": row.sender.project_id,
        "created_at": row.created_at,
        "text": fenced_data(_FENCE_LABEL, source, row.text, max_chars=MAIL_TEXT_MODEL_CHARS),
    }
    if row.refs:
        view["refs"] = row.refs
    if row.reason:
        view["reason"] = row.reason
    if row.pending_id:
        view["pending_id"] = row.pending_id
    return view


def _held_view(summary: HeldSummary) -> dict[str, Any]:
    return {
        "from_session_id": summary.sender.session_id,
        "from": summary.sender.name,
        "count": summary.count,
        "first_seq": summary.first_seq,
        "last_seq": summary.last_seq,
        "note": "Held: this sender passed its hourly limit. Kept for Activity, not shown here.",
    }


def create_assistant_mail_router(
    mailbox: AssistantMailbox,
    conversation_store: ConversationStore,
    *,
    permission_store: PermissionStore | None,
    auth_provider: AuthProvider | None,
) -> APIRouter:
    """Build the ``/assistant/*`` routes over *mailbox*."""
    store = mailbox.store
    router = APIRouter()

    def _owner(request: Request) -> str:
        user_id = require_user(request, auth_provider)
        return user_id if user_id is not None else RESERVED_USER_LOCAL

    async def _assistant(request: Request, action: str) -> tuple[str, str]:
        """The caller and their assistant session, which must be the calling session."""
        owner = _owner(request)
        source_id = await asyncio.to_thread(
            lambda: require_agent_origin(
                request,
                action=action,
                owner=owner,
                auth_provider=auth_provider,
                conversation_store=conversation_store,
                permission_store=permission_store,
                required=True,
            )
        )
        assert source_id is not None
        sessions = assistant_sessions(request.app)
        if await asyncio.to_thread(sessions.owner_of, source_id) != owner:
            raise OmnigentError(
                f"{action} is only for your assistant, Otto", code=ErrorCode.FORBIDDEN
            )
        return owner, source_id

    @router.get("/assistant/mail")
    async def read_mail(
        request: Request,
        since: int | None = Query(default=None, ge=0),
        limit: int = Query(default=READ_PAGE_MAX, ge=1, le=READ_PAGE_MAX),
    ) -> dict[str, Any]:
        """Return the assistant's new mail in ``seq`` order and mark it read."""
        owner, _ = await _assistant(request, "Reading mail")
        read = await asyncio.to_thread(store.read, owner, since=since, limit=limit)
        return {
            "object": "assistant.mail",
            "data": [_mail_view(row) for row in read.mail],
            "held": [_held_view(summary) for summary in read.held],
            "next_since": read.next_since,
            "has_more": read.more,
        }

    @router.post("/assistant/send", status_code=201)
    async def send(request: Request, body: AssistantSendBody) -> dict[str, Any]:
        """Send a message as the assistant, recording it and its reply deadline."""
        owner, source_id = await _assistant(request, "Sending as Otto")
        target_id = _hex_id(body.to, "to")
        thread_id = _hex_id(body.reply_to, "reply_to") if body.reply_to else None
        if target_id == source_id:
            raise OmnigentError("Otto can't message itself", code=ErrorCode.INVALID_INPUT)
        target = await asyncio.to_thread(conversation_store.get_conversation, target_id)
        spoke_at = await asyncio.to_thread(person_last_spoke_at, conversation_store, source_id)
        try:
            sent = await asyncio.to_thread(
                store.record_send,
                owner,
                target_session_id=target_id,
                text=body.text,
                person_spoke_at=spoke_at,
                thread_id=thread_id,
                expects_reply=body.expects_reply,
                reply_within=body.reply_within_seconds or DEFAULT_REPLY_WITHIN_SECONDS,
                target=MailSender(
                    session_id=target_id,
                    name=target.title if target is not None else None,
                    project_id=target.project_id if target is not None else None,
                ),
            )
        except LoopGuardError:
            raise OmnigentError(
                "Otto has sent this session several messages since the person last wrote. "
                "Stop replying and ask the person whether they want to weigh in.",
                code=ErrorCode.CONFLICT,
            ) from None
        except UnknownThreadError:
            raise OmnigentError("No such thread to reply to", code=ErrorCode.NOT_FOUND) from None

        async def refused(reason: str, detail: str | None) -> dict[str, Any]:
            await asyncio.to_thread(store.settle_send, owner, sent.seq, delivery="refused")
            await mailbox.notice_refused_send(owner, send=sent, reason=reason, detail=detail)
            return {
                "object": "assistant.send",
                "seq": sent.seq,
                "thread_id": sent.thread_id,
                "delivery": "refused",
                "reason": reason,
                "error": detail or f"The message wasn't sent: the session is {reason}",
            }

        # The session-event handler, so the send meets every check a peer message does.
        dispatch = getattr(request.app.state, "session_event_dispatch", None)
        if dispatch is None:
            return await refused("refused", "this server can't deliver session messages")
        from omnigent.server.project_orchestrator_rollover import resolve_message_target

        try:
            # A former Lead's messages go to the project's current Lead, as peers' do.
            delivered_to, _ = await resolve_message_target(request, target_id, owner)
        except OmnigentError as exc:
            return await refused("refused", str(exc)[:500])
        receiver = (
            target
            if delivered_to == target_id
            else await asyncio.to_thread(conversation_store.get_conversation, delivered_to)
        )
        if receiver is not None and receiver.archived:
            return await refused("archived", None)
        event = SessionEventInput(
            type="session_message",
            data={"message": otto_message_text(body.text, sent.thread_id)},
        )
        try:
            ack = await dispatch(request, delivered_to, event)
        except OmnigentError as exc:
            return await refused("refused", str(exc)[:500])
        except Exception:
            _logger.warning("Otto's send to %s couldn't be confirmed", target_id, exc_info=True)
            await asyncio.to_thread(store.settle_send, owner, sent.seq, delivery="unconfirmed")
            return {
                "object": "assistant.send",
                "seq": sent.seq,
                "thread_id": sent.thread_id,
                "delivery": "unconfirmed",
                "error": "Delivery could not be confirmed; do not automatically resend",
            }
        if ack.get("denied") is True:
            return await refused("refused", f"denied by policy: {ack.get('reason', 'Denied')}")
        pending_id = ack.get("pending_id") if isinstance(ack.get("pending_id"), str) else None
        if pending_id is not None:
            # So the relay's "not delivered" report for it reaches the mailbox.
            pending_inputs.note_sender(delivered_to, pending_id, source_id, owner)
        await asyncio.to_thread(
            store.settle_send, owner, sent.seq, delivery="queued", pending_id=pending_id
        )
        return {
            "object": "assistant.send",
            "seq": sent.seq,
            "thread_id": sent.thread_id,
            "delivery": "queued",
            "session_id": delivered_to,
            "pending_id": pending_id,
            "reply_by": sent.reply_by,
        }

    @router.get("/assistant/doorbell")
    async def doorbell(request: Request) -> dict[str, Any]:
        """Whether the caller's assistant can be reached, and its Needs-you items."""
        owner = _owner(request)
        state = await asyncio.to_thread(store.doorbell, owner)
        return {
            "object": "assistant.doorbell",
            "unreachable_since": state.unreachable_at if state is not None else None,
            "ring_attempts": state.ring_attempts if state is not None else 0,
            "ringing": bool(state is not None and state.ring_started_at is not None),
            "needs_you": await mailbox.needs_you(owner),
        }

    return router
