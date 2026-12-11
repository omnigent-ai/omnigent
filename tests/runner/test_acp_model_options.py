"""The runner's post of an ACP agent's model list to its session."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from omnigent.runner import acp_model_options


@pytest.fixture(autouse=True)
def _forget_deliveries() -> None:
    acp_model_options.forget_delivered()


@pytest.mark.asyncio
async def test_a_post_to_a_stalled_server_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    """A server that never answers must not leave the detached post running forever."""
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
async def test_reporting_does_not_wait_for_the_server() -> None:
    """The caller gets control back at once; the post is tracked until it ends."""
    release = asyncio.Event()
    posted: list[object] = []

    async def slow(request: httpx.Request) -> httpx.Response:
        await release.wait()
        posted.append(json.loads(request.content)["data"]["models"])
        return httpx.Response(200, json={})

    background: set[asyncio.Task[object]] = set()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(slow), base_url="http://server.invalid"
    ) as client:
        acp_model_options.report_acp_model_options(
            client, session_id="conv_1", models=[{"id": "m"}], background=background
        )
        # The server has not answered, yet the caller (a turn) is already free.
        assert posted == [] and len(background) == 1
        release.set()
        await asyncio.gather(*background)
        await asyncio.sleep(0)
    assert posted == [[{"id": "m"}]]
    assert background == set()


@pytest.mark.asyncio
async def test_each_list_is_posted_until_the_server_has_it() -> None:
    """Unchanged lists are skipped once accepted; a failure or reconnect sends again."""
    statuses = [503, 200, 200, 200]
    posted: list[object] = []

    def respond(request: httpx.Request) -> httpx.Response:
        posted.append(json.loads(request.content)["data"]["models"])
        return httpx.Response(statuses[len(posted) - 1], json={})

    models = [{"id": "m"}]
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://server.invalid"
    ) as client:
        for _ in range(3):
            await acp_model_options.post_acp_model_options(
                client, session_id="conv_1", models=models
            )
        acp_model_options.forget_delivered()
        await acp_model_options.post_acp_model_options(client, session_id="conv_1", models=models)
    # Failed, retried and accepted, skipped, then resent after the reconnect.
    assert posted == [models, models, models]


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
