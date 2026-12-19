"""Post terminal programs' notifications to the server as Inbox cards."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.terminals.program_notifications import (
    NotificationSource,
    ProgramNotificationForwarder,
)
from omnigent.terminals.program_status import ProgramNotification

_logger = logging.getLogger(__name__)

TERMINAL_NOTIFICATIONS_PATH = "/v1/inbox/terminal-notifications"

Post = Callable[..., Awaitable[httpx.Response]]


async def send_terminal_notification(
    post: Post, source: NotificationSource, notification: ProgramNotification
) -> None:
    """Send one notification; failures are logged, never raised or retried.

    :param post: The runner's authenticated server client's ``post``.
    :param source: The terminal the notification came from.
    :param notification: What its program raised.
    """
    payload: dict[str, Any] = {
        "terminal": source.terminal_name,
        "terminal_session": source.session_key,
        "body": notification.body,
    }
    if notification.title is not None:
        payload["title"] = notification.title
    try:
        response = await post(
            TERMINAL_NOTIFICATIONS_PATH,
            json=payload,
            headers={ORCHESTRATION_SOURCE_HEADER: source.conversation_id},
            timeout=30.0,
        )
    except httpx.HTTPError as exc:
        _logger.warning("Terminal notification not sent: %s", type(exc).__name__)
        return
    if response.status_code >= 400:
        # 404 or 405: a server that predates the route, or Inbox items are off.
        _logger.info(
            "Terminal notification refused: status=%s session=%s",
            response.status_code,
            source.conversation_id,
        )


def terminal_notification_forwarder(
    post: Post, loop: asyncio.AbstractEventLoop
) -> ProgramNotificationForwarder:
    """Build a forwarder whose notifications are sent on *loop*.

    :param post: The runner's authenticated server client's ``post``.
    :param loop: The loop that owns the server client.
    """

    def publish(source: NotificationSource, notification: ProgramNotification) -> None:
        asyncio.run_coroutine_threadsafe(
            send_terminal_notification(post, source, notification), loop
        )

    return ProgramNotificationForwarder(publish)
