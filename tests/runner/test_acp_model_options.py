"""The runner's post of an ACP agent's model list to its session."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from omnigent.runner import acp_model_options


@pytest.mark.asyncio
async def test_a_stalled_server_cannot_hold_the_turn_open(monkeypatch: pytest.MonkeyPatch) -> None:
    """Turn finalization awaits this post, so a server that never answers must time out."""
    monkeypatch.setattr(acp_model_options, "_POST_TIMEOUT_S", 0.05)

    async def stall(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(3600)
        return httpx.Response(204)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(stall), base_url="http://server.invalid"
    ) as client:
        await asyncio.wait_for(
            acp_model_options.post_acp_model_options(
                client, session_id="conv_1", models=[{"id": "m"}]
            ),
            timeout=5,
        )


@pytest.mark.asyncio
async def test_the_model_list_reaches_the_session_events_route() -> None:
    seen: list[tuple[str, dict[str, object]]] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"queued": False})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(record), base_url="http://server.invalid"
    ) as client:
        await acp_model_options.post_acp_model_options(
            client, session_id="conv_1", models=[{"id": "m", "isDefault": True}]
        )
    assert seen == [
        (
            "/v1/sessions/conv_1/events",
            {
                "type": "external_model_options",
                "data": {"models": [{"id": "m", "isDefault": True}]},
            },
        )
    ]
