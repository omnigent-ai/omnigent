"""Tests for naming the responsible actor on deferred runner wakes."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest

from omnigent.runner import subagent_work, tool_dispatch
from omnigent.runner.tool_dispatch import (
    DeferredWakeActorUnavailable,
    _deferred_wake_actor,
    execute_tool,
)

ACTOR = "bob@example.com"
NOT_RUN_BODY = {"queued": False, "actor_without_edit": True}


def _client(handler: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://server")


@pytest.mark.asyncio
async def test_wake_post_names_actor_and_reports_not_run() -> None:
    """A wake naming an actor carries the deferred-wake marker and reports a notice as not run."""
    posted: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        posted.append(json.loads(request.content))
        return httpx.Response(200, json=NOT_RUN_BODY)

    async with _client(handler) as client:
        outcome = await subagent_work._post_subagent_wake(
            client, "conv_parent", "[System: result ready]", created_by=ACTOR, stable_id="s1"
        )

    assert outcome is subagent_work.WakeOutcome.NOT_RUN
    assert posted[0]["created_by"] == ACTOR
    assert posted[0]["data"]["origin"] == subagent_work.DEFERRED_WAKE_ORIGIN


@pytest.mark.asyncio
async def test_wake_post_without_actor_is_unmarked_and_delivered() -> None:
    """A wake that names no actor keeps the previous body and counts as delivered."""
    posted: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        posted.append(json.loads(request.content))
        return httpx.Response(200, json={"queued": True})

    async with _client(handler) as client:
        outcome = await subagent_work._post_subagent_wake(
            client, "conv_parent", "[System: result ready]", stable_id="s2"
        )

    assert outcome is subagent_work.WakeOutcome.DELIVERED
    assert "created_by" not in posted[0]
    assert "origin" not in posted[0]["data"]


@pytest.mark.asyncio
async def test_actor_from_dispatch_needs_no_metadata_read() -> None:
    """A dispatch that carries its caller names that caller without reading the session."""
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(500)

    async with _client(handler) as client:
        actor = await _deferred_wake_actor(
            caller_user_id=ACTOR, server_client=client, conversation_id="conv_parent"
        )

    assert actor == ACTOR
    assert requests == []


@pytest.mark.asyncio
async def test_unreadable_turn_actor_refuses_the_deferred_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the turn actor can't be read, the actor is unknown and the work is refused."""
    monkeypatch.setattr(tool_dispatch, "_DEFERRED_WAKE_ACTOR_RETRY_DELAY_S", 0)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    async with _client(handler) as client:
        with pytest.raises(DeferredWakeActorUnavailable):
            await _deferred_wake_actor(
                caller_user_id=None, server_client=client, conversation_id="conv_parent"
            )


@pytest.mark.asyncio
async def test_timer_firing_is_attributed_and_stops_on_not_run() -> None:
    """Each firing names the actor who set the timer; a not-run answer stops the timer."""
    posted: list[dict[str, Any]] = []
    fired = asyncio.Event()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={})
        posted.append(json.loads(request.content))
        fired.set()
        return httpx.Response(200, json=NOT_RUN_BODY)

    async with _client(handler) as client:
        await execute_tool(
            tool_name="sys_timer_set",
            arguments=json.dumps({"seconds": 0.01, "repeat": True, "note": "check"}),
            conversation_id="conv_parent",
            server_client=client,
            caller_user_id=ACTOR,
        )
        await asyncio.wait_for(fired.wait(), timeout=1.0)
        await asyncio.sleep(0.05)

    assert len(posted) == 1
    assert posted[0]["created_by"] == ACTOR
    assert posted[0]["data"]["origin"] == subagent_work.DEFERRED_WAKE_ORIGIN
