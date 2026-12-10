"""Forward the models an ACP harness agent advertises to its session's model picker."""

from __future__ import annotations

import asyncio
import logging

import httpx

_logger = logging.getLogger("omnigent.runner.app")
# Turn finalization waits for this post, and the runner's client has no read deadline.
_POST_TIMEOUT_S = 10.0
# The last list each session's server accepted. A failed post is not recorded, so
# the next turn retries; a reconnect clears it, since a restarted server forgot it.
_delivered: dict[str, list[object]] = {}


def forget_delivered() -> None:
    """Resend every session's list on its next turn, e.g. after the server restarted."""
    _delivered.clear()


async def post_acp_model_options(
    client: httpx.AsyncClient, *, session_id: str, models: list[object]
) -> None:
    """POST ``external_model_options`` so the session's picker lists *models*.

    Skips a list the server already accepted for this session. Best-effort and
    bounded: a failure or a stalled server is logged and never raised into the turn.

    :param client: Omnigent HTTP client for the runner subprocess.
    :param session_id: The session the agent runs in.
    :param models: Picker rows from the harness, ``{"id", "displayName", "isDefault"}``.
    """
    if _delivered.get(session_id) == models:
        return
    try:
        response = await asyncio.wait_for(
            client.post(
                f"/v1/sessions/{session_id}/events",
                json={"type": "external_model_options", "data": {"models": models}},
            ),
            timeout=_POST_TIMEOUT_S,
        )
        response.raise_for_status()
    except Exception as exc:  # noqa: BLE001 — the picker list must never break the turn
        _logger.warning("acp model options post failed (session=%s): %s", session_id, exc)
        return
    _delivered[session_id] = models
