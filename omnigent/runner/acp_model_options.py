"""Forward the models an ACP harness agent advertises to its session's model picker."""

from __future__ import annotations

import logging

import httpx

_logger = logging.getLogger("omnigent.runner.app")


async def post_acp_model_options(
    client: httpx.AsyncClient, *, session_id: str, models: list[object]
) -> None:
    """POST ``external_model_options`` so the session's picker lists *models*.

    Best-effort: a failure is logged and never raised into the turn.

    :param client: Omnigent HTTP client for the runner subprocess.
    :param session_id: The session the agent runs in.
    :param models: Picker rows from the harness, ``{"id", "displayName", "isDefault"}``.
    """
    try:
        response = await client.post(
            f"/v1/sessions/{session_id}/events",
            json={"type": "external_model_options", "data": {"models": models}},
        )
        response.raise_for_status()
    except Exception as exc:  # noqa: BLE001 — the picker list must never break the turn
        _logger.warning("acp model options post failed (session=%s): %s", session_id, exc)
