"""Tell a session when a message it sent to another session never reached that agent.

A peer message is acknowledged as ``queued`` once the server takes it, before the
receiving agent has it. If the receiver's turn then fails before the message is
typed in, the message is kept in the receiver's history but its agent never sees it.
This sends the sender a short system turn instead of leaving it to assume delivery.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
from typing import Any

from omnigent.runtime import pending_inputs

_logger = logging.getLogger(__name__)

NOTICE_LABEL = "Message not delivered"
# Sends in flight, kept so the event loop does not drop them.
# custom-lint: disable-next=workspace-scoped-cache -- holds task objects, which are unique
_sending: set[asyncio.Task[None]] = set()


def notice_text(message: pending_inputs.UndeliveredMessage) -> str:
    """The notice the sending session gets, naming the message by its ``pending_id``."""
    return (
        f"Your sys_session_message to session `{message.conversation_id}` (pending_id "
        f"`{message.pending_id}`) was not delivered: that session's agent never received it. "
        "The text is kept in that session's history. Send it again if it still matters."
    )


async def send_notice(app: Any, message: pending_inputs.UndeliveredMessage) -> None:
    """Queue the notice for the sender the way the server queues its other system turns.

    A person's assistant gets it in its mailbox instead, never as a chat turn.
    """
    from starlette.datastructures import Headers

    from omnigent.server.schemas import SessionEventInput
    from omnigent.server.system_turns import system_turn

    if await _notice_assistant(app, message):
        return
    inputs = getattr(app.state, "startup_inputs", None)
    if inputs is None:
        return
    text = system_turn(notice_text(message), NOTICE_LABEL)
    await inputs.enqueue(
        message.sender_session_id,
        SessionEventInput(
            type="message",
            data={"role": "user", "content": [{"type": "input_text", "text": text}]},
        ),
        user_id=message.sender_user_id,
        headers=Headers(),
        first=False,
    )
    await inputs.deliver_pending(app, message.sender_session_id)
    _logger.info(
        "Told session %s that its message %s to %s was not delivered",
        message.sender_session_id,
        message.pending_id,
        message.conversation_id,
        extra={"session_id": message.sender_session_id},
    )


async def _notice_assistant(app: Any, message: pending_inputs.UndeliveredMessage) -> bool:
    """Write the notice to the mailbox when the sender is someone's assistant.

    :returns: Whether the sender is an assistant, so no chat turn may be queued.
    """
    from omnigent.server.assistant_sessions import assistant_sessions

    owner = await asyncio.to_thread(
        assistant_sessions(app).owner_of, message.sender_session_id, include_former=True
    )
    if owner is None:
        return False
    mailbox = getattr(app.state, "assistant_mailbox", None)
    if mailbox is None:
        _logger.warning(
            "Dropped the not-delivered notice for assistant session %s: no mailbox",
            message.sender_session_id,
        )
        return True
    await mailbox.notice_undelivered(
        owner, target_session_id=message.conversation_id, pending_id=message.pending_id
    )
    _logger.info(
        "Told %s's assistant that its message %s to %s was not delivered",
        owner,
        message.pending_id,
        message.conversation_id,
        extra={"session_id": message.sender_session_id},
    )
    return True


def install(app: Any) -> None:
    """Send notices from this server; call it on the server's event loop."""
    loop = asyncio.get_running_loop()

    def start(message: pending_inputs.UndeliveredMessage) -> None:
        task = asyncio.create_task(
            send_notice(app, message), name=f"undelivered-notice:{message.pending_id}"
        )
        _sending.add(task)

        def done(finished: asyncio.Task[None]) -> None:
            _sending.discard(finished)
            if not finished.cancelled() and finished.exception() is not None:
                _logger.warning(
                    "Could not tell session %s that its message %s was not delivered",
                    message.sender_session_id,
                    message.pending_id,
                    exc_info=finished.exception(),
                    extra={"session_id": message.sender_session_id},
                )

        task.add_done_callback(done)

    def listener(message: pending_inputs.UndeliveredMessage) -> None:
        # Settlement can run off the event loop; keep the caller's workspace scope.
        loop.call_soon_threadsafe(start, message, context=contextvars.copy_context())

    pending_inputs.set_undelivered_listener(listener)


def uninstall() -> None:
    """Stop sending notices, as on server shutdown."""
    pending_inputs.set_undelivered_listener(None)
