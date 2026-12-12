"""Slack code channels: a Slack channel that is one agent session (Slack Code).

See https://docs.slack.dev/ai/slack-code. Opt-in with ``OMNIGENT_SLACK_CODE_CHANNELS``;
the service routes code-channel messages, and this module detects code channels and
sets the Slack session's status.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from typing import Any, Literal

AGENT_CHANNEL = "agent_channel"
# A channel that is not (or could not be read as) a code channel is asked again after
# this long, so a scope added later or a transient error does not stick.
NOT_CODE_CHANNEL_TTL_S = 300.0
# Bounds each status call: it runs on every turn and must never hold one up.
STATUS_TIMEOUT_S = 5.0

SessionStatus = Literal["processing", "active"]

_logger = logging.getLogger(__name__)


class CodeChannelDetector:
    """Whether a channel is a code channel, from ``conversations.info``, cached.

    A code channel reports ``properties.record_channel.record_type`` as
    ``agent_channel``. Without the scope to read a channel it counts as ordinary.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        # Code channel id -> the user who started its Slack agent session, if known.
        self._code_channels: dict[str, str | None] = {}
        self._not_until: dict[str, float] = {}

    def initiator(self, channel_id: str) -> str | None:
        """The user who started the channel's Slack agent session, if known."""
        return self._code_channels.get(channel_id)

    async def is_code_channel(self, client: Any, channel_id: str) -> bool:
        if channel_id in self._code_channels:
            return True
        if self._not_until.get(channel_id, 0.0) > self._clock():
            return False
        try:
            response = await client.conversations_info(channel=channel_id)
            channel = response.get("channel") or {}
        except Exception as exc:
            _logger.warning("conversations.info failed channel=%s: %s", channel_id, exc)
            channel = {}
        properties = channel.get("properties") or {}
        record = properties.get("record_channel") or {}
        if record.get("record_type") == AGENT_CHANNEL:
            session = properties.get("agent_session") or {}
            initiator = session.get("encoded_initiator_user_id") or channel.get("creator")
            self._code_channels[channel_id] = str(initiator) if initiator else None
            return True
        self._not_until[channel_id] = self._clock() + NOT_CODE_CHANNEL_TTL_S
        return False


async def set_session_status(client: Any, channel_id: str, status: SessionStatus) -> None:
    """Set the code channel's Slack session status; best-effort, never raises.

    ``processing`` shows the turn running and makes Slack's Stop button live. Goes
    through ``api_call``: the typed method needs a newer slack_sdk than the floor.
    """
    try:
        await asyncio.wait_for(
            client.api_call(
                "agents.sessions.setStatus",
                json={"channel_id": channel_id, "status": status},
            ),
            timeout=STATUS_TIMEOUT_S,
        )
    except Exception as exc:
        _logger.warning(
            "agents.sessions.setStatus failed channel=%s status=%s: %s", channel_id, status, exc
        )
