"""Keep other sessions out of a person's assistant chat: their messages go to its mailbox.

A person's assistant (Otto) has one chat, between it and the person. What other
sessions send it is mail: :func:`divert_to_mailbox` stores a session message aimed at
the assistant's session, or a session it replaced, in the owner's mailbox instead of
posting it as a chat turn. :func:`refuse_raw_input` refuses an agent's plain user
message aimed there, and :func:`refuse_outside_timer` refuses a timer no one but the
assistant itself set, since a timer's firing is a hidden wake that skips the event
checks.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from starlette.requests import Request

from omnigent.entities.conversation import Conversation
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.server.assistant_sessions import assistant_owner_id, assistant_sessions
from omnigent.server.auth import AuthProvider
from omnigent.tools.builtins.session_message import SESSION_MESSAGE_MAX_CHARS
from omnigent.util.uuid import normalize_uuid

_logger = logging.getLogger(__name__)

_MAILBOX_OFF = (
    "That session is a person's assistant, which takes other sessions' messages only "
    "through its mailbox, and this server isn't running assistants' mailboxes"
)


async def assistant_owner(app: Any, session_id: str) -> str | None:
    """The owner whose assistant *session_id* is, or was before a rollover."""
    sessions = assistant_sessions(app)
    return await asyncio.to_thread(sessions.owner_of, session_id, include_former=True)


async def divert_to_mailbox(
    request: Request,
    conv: Conversation,
    source: Conversation,
    message: object,
    *,
    user_id: str | None,
    auth_provider: AuthProvider | None,
) -> dict[str, bool | str] | None:
    """Put a verified session message for an assistant in its owner's mailbox.

    Call after the sender checks and before anything is saved. A message for a session
    a rollover replaced reaches the same mailbox, since the mailbox is the owner's. While
    the server offers no assistant, there's no mailbox and the message is refused.

    :param source: The verified sending session.
    :param user_id: The sending session's owner, compared by canonical owner id.
    :returns: The acknowledgement to return instead of queuing a turn, or ``None`` when
        *conv* is nobody's assistant.
    :raises OmnigentError: The assistant isn't the caller's, the server runs no mailbox,
        or the message isn't text.
    """
    owner = await assistant_owner(request.app, conv.id)
    if owner is None:
        return None
    if owner != assistant_owner_id(auth_provider, user_id):
        raise OmnigentError("That session is someone else's assistant", code=ErrorCode.FORBIDDEN)
    mailbox = getattr(request.app.state, "assistant_mailbox", None)
    if mailbox is None:
        raise OmnigentError(_MAILBOX_OFF, code=ErrorCode.FORBIDDEN)
    if (
        not isinstance(message, str)
        or not message.strip()
        or len(message) > SESSION_MESSAGE_MAX_CHARS
    ):
        raise OmnigentError(
            f"Provide a message of 1–{SESSION_MESSAGE_MAX_CHARS} characters",
            code=ErrorCode.INVALID_INPUT,
        )
    result = await mailbox.deliver_inbound(
        owner,
        source.id,
        message,
        sender_name=source.title,
        sender_project_id=source.project_id,
    )
    _logger.info(
        "Put a message from session %s in %s's assistant mailbox",
        source.id,
        owner,
        extra={"session_id": conv.id},
    )
    return {
        "queued": True,
        "mailbox": True,
        "seq": str(result.seq),
        "thread_id": result.thread_id,
        "held": result.held,
    }


async def refuse_raw_input(request: Request, conv: Conversation) -> None:
    """Refuse a plain user message another session's agent aims at an assistant.

    Such a message would land in the assistant's chat as if the person wrote it. Other
    sessions message it with ``sys_session_message``, which reaches its mailbox.
    """
    named = (request.headers.get(ORCHESTRATION_SOURCE_HEADER) or "").strip()
    if not named:
        return
    try:
        source_id = normalize_uuid(named)
    except ValueError:
        source_id = named
    if source_id == conv.id or await assistant_owner(request.app, conv.id) is None:
        return
    raise OmnigentError(
        "That session is a person's assistant. Message it with sys_session_message; "
        "other sessions' messages go to its mailbox",
        code=ErrorCode.FORBIDDEN,
    )


async def refuse_outside_timer(request: Request, conv: Conversation) -> None:
    """Refuse a timer on an assistant's session unless the assistant itself sets it.

    A timer's firing is a hidden wake that skips the event checks, so anyone else's
    timer could put text in the assistant's chat. The assistant's own timer comes from
    its runner, whose token is bound to the session; nothing else qualifies, the person's
    ``/loop`` included. The doorbell needs no timer.
    """
    if await assistant_owner(request.app, conv.id) is None:
        return
    token = (request.headers.get(RUNNER_TUNNEL_TOKEN_HEADER) or "").strip()
    if token and conv.runner_id and token_bound_runner_id(token) == conv.runner_id:
        return
    raise OmnigentError(
        "That session is a person's assistant; only it can set timers on itself",
        code=ErrorCode.FORBIDDEN,
    )
