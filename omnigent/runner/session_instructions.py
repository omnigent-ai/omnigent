"""Fetch a launching native session's instructions from the server's providers.

The server answers with the text and the session's update note, or with nothing. The
runner adds the answer to the launch instructions as given, so it loads no feature
code, then confirms the launch included it, which is all that records it as
delivered. A lost answer or confirmation costs a repeat with the session's next
message, never the text. Nothing here logs the answer, which carries the nonce.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.runtime.instructions_notice import (
    STARTUP_INSTRUCTIONS_CONFIRM_PATH,
    STARTUP_INSTRUCTIONS_PATH,
)

if TYPE_CHECKING:
    import httpx

_logger = logging.getLogger(__name__)

# A slow server must not hold up the launch.
_FETCH_TIMEOUT_SECONDS = 5.0


@dataclass(frozen=True)
class StartupInstructions:
    """The text to add to a launch, and the digest to confirm once it's added."""

    text: str
    digest: str


async def _post(
    server_client: httpx.AsyncClient, path: str, session_id: str, body: dict[str, str] | None
) -> object:
    response = await asyncio.wait_for(
        server_client.post(path, headers={ORCHESTRATION_SOURCE_HEADER: session_id}, json=body),
        timeout=_FETCH_TIMEOUT_SECONDS,
    )
    return response.json() if response.status_code == 200 else None


async def session_startup_instructions(
    server_client: httpx.AsyncClient | None, session_id: str
) -> StartupInstructions | None:
    """The session's launch instructions from the server, or ``None`` when it has none.

    Never raises: an older server, a timeout or a bad answer launches without them, and
    the session's first message then carries them as an update instead.

    :param server_client: The runner's client for the Omnigent server.
    :param session_id: The session being launched or resumed.
    """
    if server_client is None:
        return None
    try:
        answer = await _post(server_client, STARTUP_INSTRUCTIONS_PATH, session_id, None)
    except Exception:
        # No failure on this path carries the response body, so the answer never reaches the log.
        _logger.debug("startup instructions unavailable for %s", session_id, exc_info=True)
        return None
    text = answer.get("instructions") if isinstance(answer, dict) else None
    digest = answer.get("digest") if isinstance(answer, dict) else None
    if not isinstance(text, str) or not text.strip() or not isinstance(digest, str):
        return None
    return StartupInstructions(text, digest)


async def confirm_session_startup_instructions(
    server_client: httpx.AsyncClient | None, session_id: str, digest: str
) -> None:
    """Tell the server the launch included the text with *digest*. Never raises."""
    if server_client is None:
        return
    try:
        await _post(
            server_client, STARTUP_INSTRUCTIONS_CONFIRM_PATH, session_id, {"digest": digest}
        )
    except Exception:
        _logger.debug("startup instructions unconfirmed for %s", session_id, exc_info=True)
