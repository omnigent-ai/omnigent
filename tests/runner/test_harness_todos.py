"""The runner's post of an in-process agent's todo checklist to its session."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from omnigent.runner import harness_todos


def _todos(label: str) -> list[object]:
    return [{"content": label, "status": "pending", "activeForm": label}]


@pytest.mark.asyncio
async def test_lists_reach_the_session_in_order_and_a_burst_keeps_its_latest() -> None:
    """The turn never waits; a list reported mid-post replaces any still unposted one."""
    release = asyncio.Event()
    seen: list[tuple[str, dict[str, object]]] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, json.loads(request.content)))
        if len(seen) == 1:
            await release.wait()
        return httpx.Response(200, json={"queued": False})

    background: set[asyncio.Task[object]] = set()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://server.invalid"
    ) as client:
        for label in ("first", "stale", "latest"):
            harness_todos.report_session_todos(
                client, session_id="conv_1", todos=_todos(label), background=background
            )
            await asyncio.sleep(0)
        # The first post is still waiting on the server, yet the caller is free.
        assert len(seen) == 1 and len(background) == 1
        release.set()
        await asyncio.gather(*background)
    assert seen == [
        (
            "/v1/sessions/conv_1/events",
            {"type": "external_session_todos", "data": {"todos": _todos(label)}},
        )
        for label in ("first", "latest")
    ]
    assert background == set()


@pytest.mark.asyncio
async def test_a_failed_or_stalled_post_never_stops_later_lists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(harness_todos, "_POST_TIMEOUT_S", 0.05)
    posted: list[object] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        posted.append(json.loads(request.content)["data"]["todos"])
        if len(posted) == 1:
            return httpx.Response(503)
        if len(posted) == 2:
            await asyncio.sleep(3600)
        return httpx.Response(200, json={})

    background: set[asyncio.Task[object]] = set()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://server.invalid"
    ) as client:
        for label in ("refused", "stalled", "delivered"):
            harness_todos.report_session_todos(
                client, session_id="conv_1", todos=_todos(label), background=background
            )
            await asyncio.wait_for(asyncio.gather(*background), timeout=5)
    assert posted == [_todos("refused"), _todos("stalled"), _todos("delivered")]
