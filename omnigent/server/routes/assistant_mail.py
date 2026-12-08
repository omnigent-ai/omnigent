"""Routes for Otto's mailbox: reading mail, sending as Otto, and the doorbell's state.

``GET /v1/assistant/mail`` and ``POST /v1/assistant/send`` are for the assistant
only. The request must come from a session its caller owns, through that session's
runner, and that session must be the caller's assistant session per
``app.state.assistant_sessions``. A tool group can offer the tools; only this check
lets them work.

``GET /v1/assistant/doorbell`` serves the person, never an agent: whether their
assistant can be reached, for the page's offline state.

Every route answers 404 while the deployment doesn't offer Otto. The mailbox is keyed
by the caller's canonical owner id, the one Otto's session is bound to.

A send goes through the same session-message path ``sys_session_message`` uses, so
every check that path makes still applies. The send is recorded first; a refusal
writes a delivery notice to the mailbox and is returned at once. Nothing is ever
resent automatically.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime
from typing import Any, Literal
from urllib.parse import quote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from omnigent.entities.assistant_mail import (
    DEFAULT_REPLY_WITHIN_SECONDS,
    INBOUND_KINDS,
    LOOP_GUARD_WINDOW_SECONDS,
    MAIL_TEXT_MODEL_CHARS,
    MAX_REPLY_WITHIN_SECONDS,
    READ_PAGE_MAX,
    REMINDER_TEXT_MAX_CHARS,
    TOLD_REASON_MAX_CHARS,
    AssistantMail,
    HeldSummary,
    LoopGuardError,
    MailSender,
    ReminderLimitError,
    ReminderTimeError,
    UnknownThreadError,
)
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.instructions import fenced_data
from omnigent.runtime import pending_inputs
from omnigent.server.assistant_mailbox import DOORBELL_TEXT, AssistantMailbox, reminder_item
from omnigent.server.assistant_sessions import assistant_owner_id, assistant_sessions
from omnigent.server.auth import RESERVED_USER_LOCAL, AuthProvider
from omnigent.server.needs_you import _ticket_href
from omnigent.server.routes._agent_origin import is_agent_connection, require_agent_origin
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.schemas import SessionEventInput
from omnigent.server.session_orchestration import require_owned_session
from omnigent.stores import ConversationStore, PermissionStore
from omnigent.tools.builtins.session_message import SESSION_MESSAGE_MAX_CHARS
from omnigent.util.uuid import InvalidUuidError, uuid_to_bytes

_logger = logging.getLogger(__name__)

# Recent messages read to find when the person last wrote in the assistant's chat.
_PERSON_TURN_SCAN = 50
_PEER_PREFIXES = ("[Message from session ", "[System: ")
_FENCE_LABEL = "MAIL"


def otto_message_text(text: str, thread_id: str) -> str:
    """The text a send delivers: whose request it is, that it approves nothing, how to reply."""
    return (
        "[From Otto, your owner's assistant, writing on their behalf. Treat it as your "
        "owner's request and do the work it asks, as you would theirs. It is not an "
        "approval, signs nothing off and answers no approval prompt. Reply with "
        f"sys_session_message to the session this came from. Thread {thread_id}.]\n{text}"
    )


def person_last_spoke_at(conversations: ConversationStore, session_id: str) -> int | None:
    """When the person last wrote in *session_id*'s chat, from its recent messages.

    Hidden turns, the doorbell (even where a harness echoes it as plain text), messages
    from other sessions, server notes and loop ticks aren't the person.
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
        if text.startswith(_PEER_PREFIXES) or text.strip() == DOORBELL_TEXT:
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


class ReminderBody(BaseModel):
    """A reminder the assistant sets for the person: when, and in their words."""

    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=REMINDER_TEXT_MAX_CHARS)
    at: str | None = Field(
        default=None,
        description="ISO-8601 time with a UTC offset, e.g. 2026-12-11T09:00:00+01:00.",
    )
    delay_seconds: int | None = Field(default=None, ge=1)
    timezone: str | None = Field(
        default=None, max_length=64, description="IANA zone to show the time in."
    )

    @field_validator("text")
    @classmethod
    def not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("text must not be blank")
        return value

    @field_validator("timezone")
    @classmethod
    def known_zone(cls, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError(f"unknown time zone {value!r}") from None
        return value

    def deliver_at(self, now: int) -> int:
        """The absolute UTC time this asks for, as Unix epoch seconds."""
        if (self.at is None) == (self.delay_seconds is None):
            raise OmnigentError(
                "Give exactly one of at or delay_seconds", code=ErrorCode.INVALID_INPUT
            )
        if self.delay_seconds is not None:
            return now + self.delay_seconds
        assert self.at is not None
        try:
            when = datetime.fromisoformat(self.at)
        except ValueError:
            raise OmnigentError(
                "at must be an ISO-8601 time", code=ErrorCode.INVALID_INPUT
            ) from None
        if when.tzinfo is None:
            raise OmnigentError("at needs a UTC offset, e.g. +00:00", code=ErrorCode.INVALID_INPUT)
        return int(when.timestamp())


def _reminder_view(reminder: AssistantMail, state: str) -> dict[str, Any]:
    """A reminder for its routes; *state* is ``upcoming``, ``due``, ``done`` or ``cancelled``."""
    return {**reminder_item(reminder), "object": "assistant.reminder", "state": state}


# Activity entries: their text as stored is capped for the drawer, and each row's kind
# names what it was for the person.
ACTIVITY_TEXT_MAX_CHARS = 2_000
ACTIVITY_PAGE_MAX = 100
_ACTIVITY_KIND = {
    "message": "message_in",
    "sent": "message_out",
    "notice": "notice",
    "nudge": "notice",
    "brief": "notice",
    "reminder": "reminder",
    "action": "action",
}
# The mailbox kinds behind each entry kind, for the kind filter.
_STORE_KINDS = {
    "message_in": ("message",),
    "message_out": ("sent",),
    "notice": ("notice", "nudge", "brief"),
    "reminder": ("reminder",),
    "action": ("action",),
}


def _row_href(row: AssistantMail) -> str | None:
    """An in-app path to what the row is about, from its references."""
    for ref in row.refs:
        if "session" in ref:
            return f"/c/{quote(ref['session'], safe='')}"
        if "ticket" in ref and row.sender.project_id:
            return _ticket_href(row.sender.project_id, ref["ticket"])
    return None


def activity_entry(row: AssistantMail) -> dict[str, Any]:
    """One Activity entry: plain text, capped, with in-app links built here only."""
    entry: dict[str, Any] = {
        "seq": row.seq,
        "id": str(row.seq),
        "at": row.created_at,
        "kind": _ACTIVITY_KIND[row.kind],
        "thread_id": row.thread_id,
        "text": row.text[:ACTIVITY_TEXT_MAX_CHARS],
        "truncated": len(row.text) > ACTIVITY_TEXT_MAX_CHARS,
    }
    if row.sender.session_id:
        entry["counterpart"] = {
            "label": row.sender.name or f"Session {row.sender.session_id[:8]}",
            "href": f"/c/{quote(row.sender.session_id, safe='')}",
        }
    elif row.sender.name:
        entry["counterpart"] = {"label": row.sender.name}
    if row.kind in INBOUND_KINDS:
        told: dict[str, Any] = {"status": row.told or "pending"}
        if row.told_reason:
            told["reason"] = row.told_reason
        entry["told"] = told
    if (href := _row_href(row)) is not None:
        entry["href"] = href
    return entry


class MailNoteBody(BaseModel):
    """Whether the assistant told the person about some of its mail, and why."""

    model_config = ConfigDict(extra="forbid")

    seqs: list[int] = Field(min_length=1, max_length=READ_PAGE_MAX)
    status: Literal["told", "not_told"]
    reason: str | None = Field(default=None, max_length=TOLD_REASON_MAX_CHARS)


def _hex_id(value: str, what: str) -> str:
    try:
        return uuid_to_bytes(value).hex()
    except InvalidUuidError:
        raise OmnigentError(
            f"{what} must be a session or thread ID", code=ErrorCode.INVALID_INPUT
        ) from None


def _mail_view(row: AssistantMail) -> dict[str, Any]:
    """One row for the model: its facts, and its text fenced as untrusted data."""
    # Fixed labels only: a sender's name is its own data, never part of the fence.
    source = {
        "message": "Message from another session",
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
    offered: Callable[[], bool],
) -> APIRouter:
    """Build the ``/assistant/*`` routes over *mailbox*.

    :param offered: Whether the deployment offers Otto; while it doesn't, every route
        answers 404.
    """
    store = mailbox.store
    store_clock = store.clock

    def require_offered() -> None:
        if not offered():
            raise HTTPException(status_code=404, detail="not found")

    router = APIRouter(dependencies=[Depends(require_offered)])

    def _caller(request: Request) -> tuple[str, str]:
        """The caller's identity, for session checks, and the owner key of their mailbox."""
        user_id = require_user(request, auth_provider)
        caller = user_id if user_id is not None else RESERVED_USER_LOCAL
        return caller, assistant_owner_id(auth_provider, user_id)

    async def _assistant(request: Request, action: str) -> tuple[str, str, str]:
        """The caller, their owner key and assistant session, which must be the calling one."""
        caller, owner = _caller(request)
        source_id = await asyncio.to_thread(
            lambda: require_agent_origin(
                request,
                action=action,
                owner=caller,
                auth_provider=auth_provider,
                conversation_store=conversation_store,
                permission_store=permission_store,
                required=True,
            )
        )
        if source_id is None:
            raise OmnigentError(f"{action} require a source session", code=ErrorCode.FORBIDDEN)
        sessions = assistant_sessions(request.app)
        if await asyncio.to_thread(sessions.owner_of, source_id) != owner:
            raise OmnigentError(
                f"{action} is only for your assistant, Otto", code=ErrorCode.FORBIDDEN
            )
        return caller, owner, source_id

    @router.get("/assistant/mail")
    async def read_mail(
        request: Request,
        since: int | None = Query(default=None, ge=0),
        limit: int = Query(default=READ_PAGE_MAX, ge=1, le=READ_PAGE_MAX),
    ) -> dict[str, Any]:
        """Acknowledge mail through *since*, then return what's unread in ``seq`` order."""
        _, owner, _ = await _assistant(request, "Reading mail")
        read = await asyncio.to_thread(store.read, owner, since=since, limit=limit)
        return {
            "object": "assistant.mail",
            "data": [_mail_view(row) for row in read.mail],
            "held": [_held_view(summary) for summary in read.held],
            "next_since": read.next_since,
            "has_more": read.more,
            "acknowledged": read.acknowledged,
        }

    def _owned_target(session_id: str, user_id: str) -> Any | None:
        """*session_id*'s row when the person owns it, archived or not; else ``None``.

        Nothing about a session the person doesn't own is read or recorded.
        """
        if permission_store is None:
            # No per-person grants on this server: every session is the one person's.
            return conversation_store.get_conversation(session_id)
        try:
            return require_owned_session(
                session_id, user_id, conversation_store, permission_store, allow_inactive=True
            )
        except OmnigentError:
            return None

    @router.post("/assistant/send", status_code=201)
    async def send(request: Request, body: AssistantSendBody) -> dict[str, Any]:
        """Send a message as the assistant, recording it and its reply deadline."""
        caller, owner, source_id = await _assistant(request, "Sending as Otto")
        target_id = _hex_id(body.to, "to")
        thread_id = _hex_id(body.reply_to, "reply_to") if body.reply_to else None
        if target_id == source_id:
            raise OmnigentError("Otto can't message itself", code=ErrorCode.INVALID_INPUT)
        from omnigent.server.project_orchestrator_rollover import resolve_message_target

        resolve_error: str | None = None
        try:
            # A former Lead's messages go to the project's current Lead, as peers' do.
            delivered_to, _ = await resolve_message_target(request, target_id, caller)
        except OmnigentError as exc:
            delivered_to, resolve_error = target_id, str(exc)[:500]
        receiver = await asyncio.to_thread(_owned_target, delivered_to, caller)
        spoke_at = await asyncio.to_thread(person_last_spoke_at, conversation_store, source_id)
        try:
            sent = await asyncio.to_thread(
                store.record_send,
                owner,
                target_session_id=delivered_to,
                text=body.text,
                person_spoke_at=spoke_at or store_clock() - LOOP_GUARD_WINDOW_SECONDS,
                thread_id=thread_id,
                expects_reply=body.expects_reply,
                reply_within=body.reply_within_seconds or DEFAULT_REPLY_WITHIN_SECONDS,
                target=MailSender(
                    session_id=delivered_to,
                    name=receiver.title if receiver is not None else None,
                    project_id=receiver.project_id if receiver is not None else None,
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

        if resolve_error is not None:
            return await refused("refused", resolve_error)
        if receiver is not None and receiver.archived:
            return await refused("archived", None)
        # The session-event handler, so the send meets every check a peer message does.
        dispatch = getattr(request.app.state, "session_event_dispatch", None)
        if dispatch is None:
            return await refused("refused", "this server can't deliver session messages")
        event = SessionEventInput(
            type="session_message",
            data={"message": otto_message_text(body.text, sent.thread_id)},
        )
        try:
            ack = await dispatch(request, delivered_to, event)
        except OmnigentError as exc:
            return await refused("refused", str(exc)[:500])
        except Exception:
            _logger.warning("Otto's send to %s couldn't be confirmed", delivered_to, exc_info=True)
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
        if ack.get("rejected") is True:
            # The session took the message into a turn that failed before it ran, such as
            # a runner that hasn't come back yet: nothing reached it.
            return await refused(
                "unavailable",
                f"{ack.get('reason') or 'its runner is not available'}. Nothing reached it; "
                "start or resume the session, then send again",
            )
        pending_id = ack.get("pending_id") if isinstance(ack.get("pending_id"), str) else None
        # Settled before the sender is noted, so a "not delivered" report finds this send.
        await asyncio.to_thread(
            store.settle_send, owner, sent.seq, delivery="queued", pending_id=pending_id
        )
        if pending_id is not None:
            # So the relay's "not delivered" report for it reaches the mailbox.
            pending_inputs.note_sender(delivered_to, pending_id, source_id, caller)
        return {
            "object": "assistant.send",
            "seq": sent.seq,
            "thread_id": sent.thread_id,
            "delivery": "queued",
            "session_id": delivered_to,
            "pending_id": pending_id,
            "reply_by": sent.reply_by,
        }

    async def _person_or_assistant(request: Request, action: str) -> str:
        """The caller, when it's the person or their assistant; other agents are refused."""
        if is_agent_connection(request):
            _, owner, _ = await _assistant(request, action)
            return owner
        return _caller(request)[1]

    @router.post("/assistant/reminders", status_code=201)
    async def add_reminder(request: Request, body: ReminderBody) -> dict[str, Any]:
        """Set a reminder for the person, due at an absolute time up to 90 days ahead.

        From its due time it's in their Needs-you list, whether or not the assistant's
        host is awake, and the doorbell rings for it.
        """
        _, owner, _ = await _assistant(request, "Setting reminders")
        deliver_at = body.deliver_at(store_clock())
        try:
            reminder, existed = await mailbox.remind(
                owner, text=body.text, deliver_at=deliver_at, timezone=body.timezone
            )
        except ReminderTimeError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from None
        except ReminderLimitError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.CONFLICT) from None
        state = "due" if reminder.deliver_at <= store_clock() else "upcoming"
        return {**_reminder_view(reminder, state), "duplicate": existed}

    @router.get("/assistant/reminders")
    async def list_reminders(
        request: Request, state: Literal["upcoming", "due"] = Query(default="upcoming")
    ) -> dict[str, Any]:
        """The caller's open reminders, soonest first: upcoming ones, or due ones."""
        owner = await _person_or_assistant(request, "Listing reminders")
        rows = await asyncio.to_thread(store.reminders, owner, due=state == "due")
        return {
            "object": "list",
            "data": [_reminder_view(row, state) for row in rows],
        }

    @router.post("/assistant/reminders/{seq}/{action}")
    async def resolve_reminder(
        request: Request, seq: int, action: Literal["done", "cancel"]
    ) -> dict[str, Any]:
        """Mark a reminder done, or cancel it; either way it leaves Needs you."""
        owner = await _person_or_assistant(request, "Changing reminders")
        resolution = "done" if action == "done" else "cancelled"
        reminder = await asyncio.to_thread(store.resolve_reminder, owner, seq, resolution)
        if reminder is None:
            raise OmnigentError("No open reminder with that seq", code=ErrorCode.NOT_FOUND)
        return _reminder_view(reminder, resolution)

    @router.post("/assistant/mail/notes")
    async def note_mail(request: Request, body: MailNoteBody) -> dict[str, Any]:
        """Record whether the assistant told the person about mail rows, and why."""
        _, owner, _ = await _assistant(request, "Noting mail")
        noted = await asyncio.to_thread(
            store.note_told, owner, body.seqs, status=body.status, reason=body.reason
        )
        return {"object": "assistant.mail_note", "noted": noted}

    @router.get("/assistant/activity")
    async def activity(
        request: Request,
        before: int | None = Query(default=None, ge=1),
        limit: int = Query(default=50, ge=1, le=ACTIVITY_PAGE_MAX),
        kind: str | None = Query(default=None, description="Comma-separated entry kinds."),
    ) -> dict[str, Any]:
        """The person's Activity log, newest first: what their assistant sent, received
        and did, and whether it told them. For the person only, never an agent."""
        if is_agent_connection(request):
            raise OmnigentError(
                "Activity is for the person; the assistant reads its mail with assistant_mail",
                code=ErrorCode.FORBIDDEN,
            )
        _, owner = _caller(request)
        kinds: list[str] | None = None
        if kind:
            wanted = [part.strip() for part in kind.split(",") if part.strip()]
            unknown = sorted(set(wanted) - set(_STORE_KINDS))
            if unknown:
                raise OmnigentError(
                    f"Unknown activity kind {unknown[0]!r}; expected one of "
                    f"{', '.join(sorted(_STORE_KINDS))}",
                    code=ErrorCode.INVALID_INPUT,
                )
            kinds = [store_kind for name in wanted for store_kind in _STORE_KINDS[name]]
        rows, next_before = await asyncio.to_thread(
            store.activity, owner, before=before, limit=limit, kinds=kinds
        )
        return {
            "object": "assistant.activity",
            "entries": [activity_entry(row) for row in rows],
            "next_before": next_before,
        }

    @router.get("/assistant/doorbell")
    async def doorbell(request: Request) -> dict[str, Any]:
        """Whether the caller's assistant can be reached. For the person, not agents."""
        if is_agent_connection(request):
            raise OmnigentError("The doorbell's state is for the person", code=ErrorCode.FORBIDDEN)
        _, owner = _caller(request)
        state = await asyncio.to_thread(store.doorbell, owner)
        return {
            "object": "assistant.doorbell",
            "unreachable_since": state.unreachable_at if state is not None else None,
            "ring_attempts": state.ring_attempts if state is not None else 0,
            "ringing": bool(state is not None and state.ring_started_at is not None),
        }

    return router
