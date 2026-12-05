"""Keep other sessions out of a person's assistant chat: their messages go to its mailbox.

A person's assistant (Otto) has one chat, between it and the person. What other
sessions send it is mail: :func:`divert_to_mailbox` stores a session message aimed at
the assistant's session, or a session it replaced, in the owner's mailbox instead of
posting it as a chat turn. :func:`refuse_foreign_writer` refuses every other write an
agent aims there, unless it is the assistant's own runner, and
:func:`refuse_outside_timer` refuses a timer no one but the assistant itself set, since
a timer's firing is a hidden wake that skips the event checks.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from starlette.requests import Request

from omnigent.entities.conversation import Conversation
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from omnigent.server.assistant_sessions import assistant_owner_id, assistant_sessions
from omnigent.server.auth import AuthProvider
from omnigent.server.session_credentials import CredentialCheck, check_session_credential
from omnigent.tools.builtins.session_message import SESSION_MESSAGE_MAX_CHARS
from omnigent.util.uuid import normalize_uuid

if TYPE_CHECKING:
    from omnigent.stores.conversation_store import ConversationStore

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


async def refuse_foreign_writer(
    app: Any,
    conv: Conversation,
    *,
    runner_id: str | None,
    named_source: str | None,
    peer_message: bool,
    credential: CredentialCheck | None = None,
) -> None:
    """Refuse a write to an assistant's session from any agent but the assistant itself.

    Only the person and the assistant's own runner write there: a message, a command or
    a transcript event from any other agent would show in its chat, even one sent with
    the person's credentials. Other sessions use ``sys_session_message``, whose message
    passes here and goes to the mailbox.

    :param runner_id: The runner the request's token is bound to, or ``None`` for a person.
    :param named_source: The session the request names as its source, if any.
    :param peer_message: Whether the event is a session message.
    :param credential: The request's credential check for *conv*. The assistant's runner
        counts only with the assistant's own credential, which its sessions always need.
    """
    if peer_message:
        return
    source_id = (named_source or "").strip()
    if source_id:
        with suppress(ValueError):
            source_id = normalize_uuid(source_id)
    names_another = bool(source_id) and source_id != conv.id
    if not names_another and (
        runner_id is None
        or (
            conv.runner_id is not None
            and runner_id == conv.runner_id
            and credential is not CredentialCheck.REFUSED
        )
    ):
        return
    if await assistant_owner(app, conv.id) is None:
        return
    raise OmnigentError(
        "That session is a person's assistant; only it and the person write there. "
        "Message it with sys_session_message, which goes to its mailbox",
        code=ErrorCode.FORBIDDEN,
    )


async def refuse_outside_timer(
    request: Request, conv: Conversation, conversations: ConversationStore
) -> None:
    """Refuse a timer on an assistant's session unless the assistant itself sets it.

    A timer's firing is a hidden wake that skips the event checks, so anyone else's
    timer could put text in the assistant's chat. The assistant's own timer comes from
    its runner, whose token is bound to the session; nothing else qualifies, the person's
    ``/loop`` included. The doorbell needs no timer.
    """
    if await assistant_owner(request.app, conv.id) is None:
        return
    token = (request.headers.get(RUNNER_TUNNEL_TOKEN_HEADER) or "").strip()
    if (
        token
        and conv.runner_id
        and token_bound_runner_id(token) == conv.runner_id
        # Another session on the assistant's runner holds the token too.
        and await asyncio.to_thread(check_session_credential, request, conv.id, conversations)
        is not CredentialCheck.REFUSED
    ):
        return
    raise OmnigentError(
        "That session is a person's assistant; only it can set timers on itself",
        code=ErrorCode.FORBIDDEN,
    )
