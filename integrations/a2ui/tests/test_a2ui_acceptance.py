"""Action delivery end to end at the server boundary, with the runner mocked at its HTTP edge.

One scenario: a ``wait=true`` render, two tabs pressing the same one-shot
button, the waiter returning the winner to a harness whose transcript never
records the tool output, a retry after a lost acknowledgement, and a runner
that dies holding a claimed tool result. Its recovery goes through the
server's real synthetic user message path, to a runner whose first
acknowledgement is lost.
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any

import httpx
import pytest
from a2ui_helpers import create_session
from fastapi import FastAPI

from omnigent.db.utils import now_epoch
from omnigent.runtime.agent_cache import AgentCache
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent_a2ui.delivery import A2uiDeliverySweeper, open_delivery
from omnigent_a2ui.protocol import CATALOG_ID
from omnigent_a2ui.runner import execute_a2ui_tool
from omnigent_a2ui.stores.action_store import COLLECTED_CLAIM_TTL_S, DELIVERY_RETRY_S

pytestmark = pytest.mark.asyncio


def _form(surface_id: str) -> list[dict[str, Any]]:
    return [
        {
            "version": "1.0",
            "createSurface": {
                "surfaceId": surface_id,
                "catalogId": CATALOG_ID,
                "metadata": {"extensions": {"omnigent_title": "Booking form"}},
            },
        },
        {
            "version": "1.0",
            "updateComponents": {
                "surfaceId": surface_id,
                "components": [
                    {"id": "root", "component": "Column", "children": ["date", "book"]},
                    {
                        "id": "date",
                        "component": "DateTimeInput",
                        "label": "Date",
                        "value": {"@path": "/d"},
                    },
                    {
                        "id": "book",
                        "component": "Button",
                        "child": "book_label",
                        "action": {
                            "event": {"name": "book", "context": {"date": {"@path": "/d"}}}
                        },
                    },
                    {"id": "book_label", "component": "Text", "text": "Book"},
                ],
            },
        },
    ]


def _press(action_id: str, revision: int = 1) -> dict[str, Any]:
    return {
        "action_id": action_id,
        "revision": revision,
        "component_id": "book",
        "name": "book",
        "context": {"date": "2026-12-04"},
    }


def _init_runtime(
    monkeypatch: pytest.MonkeyPatch, app: FastAPI, db_uri: str, tmp_path: Path
) -> None:
    """Initialize the runtime as the server's lifespan does; restored after the test."""
    from omnigent.runtime import _globals
    from omnigent.runtime import init as init_runtime

    for name in (
        "_conversation_store",
        "_agent_store",
        "_agent_cache",
        "_file_store",
        "_artifact_store",
        "_caps",
        "_terminal_registry",
        "_comment_store",
        "_policy_store",
    ):
        monkeypatch.setattr(_globals, name, getattr(_globals, name))
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    init_runtime(
        conversation_store=SqlAlchemyConversationStore(db_uri),
        agent_store=app.state.agent_store,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "runtime-cache"),
        artifact_store=artifacts,
    )


def _runner(received: list[str]) -> httpx.AsyncClient:
    """A runner that takes every event; the response to the first one is lost."""

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/events")
        received.append(json.loads(request.content)["content"][0]["text"])
        if len(received) == 1:
            raise httpx.ReadError("connection reset after the runner took it", request=request)
        return httpx.Response(202, json={"queued": True})

    return httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="http://runner")


async def test_actions_reach_the_agent_once_through_waits_retries_and_a_dead_runner(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.server.routes import sessions
    from omnigent.server.routes._sessions import orchestration

    # The message path checks the session's input policies, which need the runtime.
    _init_runtime(monkeypatch, app, db_uri, tmp_path)
    # The ledger and the sweep share one clock, so each sweep sees only what is due by then.
    clock = [now_epoch()]
    monkeypatch.setattr("omnigent_a2ui.stores.action_store.now_epoch", lambda: clock[0])

    received: list[str] = []
    runner = _runner(received)

    async def runner_client(session_id: str, runner_router: object) -> httpx.AsyncClient:
        return runner

    monkeypatch.setattr(sessions, "_get_runner_client", runner_client)
    # The relay streams the turn's output from the runner; this runner has none.
    monkeypatch.setattr(orchestration, "_ensure_runner_relay", lambda *_, **__: None)
    conversations = SqlAlchemyConversationStore(db_uri)
    deps = open_delivery(conversations, runner_router=None, agent_store=app.state.agent_store)
    assert deps is not None
    app.state.a2ui_delivery = deps
    session_id = await create_session(client)
    url = f"/v1/sessions/{session_id}/a2ui"

    # 1. The agent renders with wait=true; its tool call holds until the user acts.
    # A native harness calls through the MCP relay, which knows no call or invocation id.
    # Codex's relay doesn't mirror MCP calls, so no tool output reaches the transcript.
    tool_call = asyncio.create_task(
        execute_a2ui_tool(
            "sys_a2ui_render",
            json.dumps({"messages": _form("booking"), "wait": True, "wait_seconds": 30}),
            server_client=client,
            conversation_id=session_id,
            call_id=None,
            invocation_id=None,
            agent_name="travel-agent",
            harness="codex-native",
        )
    )
    listed: list[dict[str, Any]] = []
    for _ in range(100):
        listed = (await client.get(f"/v1/sessions/{session_id}")).json()["open_surfaces"]
        if listed and listed[0]["waiter_open"]:
            break
        await asyncio.sleep(0.05)
    [surface] = listed
    assert surface["waiter_open"] is True

    # 2. Two tabs press the one-shot button: one wins, the other sees it consumed.
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as other_tab:
        first, second = await asyncio.gather(
            client.post(f"{url}/surfaces/{surface['instance_id']}/actions", json=_press("a" * 32)),
            other_tab.post(
                f"{url}/surfaces/{surface['instance_id']}/actions", json=_press("b" * 32)
            ),
        )
    winner, loser = (first, second) if first.status_code == 200 else (second, first)
    assert winner.status_code == 200 and winner.json()["delivery"] == "tool_result"
    assert (loser.status_code, loser.json()["error"]["code"]) == (409, "CONSUMED")
    winning_id = winner.json()["action_id"]

    # 3. The waiter hands the winning action to the agent as its tool result.
    result = json.loads(await asyncio.wait_for(tool_call, timeout=10))
    assert result["status"] == "action"
    assert result["action"]["action_id"] == winning_id
    assert result["action"]["context"] == {"date": "2026-12-04"}

    # 4. A lost acknowledgement: the retry gets the identical receipt.
    retried = await client.post(
        f"{url}/surfaces/{surface['instance_id']}/actions", json=_press(winning_id)
    )
    assert retried.status_code == 200 and retried.json() == winner.json()

    # 5. A runner dies after collecting a claim, before recording its output.
    rendered = (
        await client.post(
            f"{url}/render",
            json={
                "op_id": "call_render_2",
                "messages": _form("booking-2"),
                "owner_invocation_id": "inv_2",
                "wait": True,
                "producer": {"kind": "tool", "name": "travel-agent"},
            },
        )
    ).json()
    [second_surface] = rendered["surfaces"]
    pressed = await client.post(
        f"{url}/surfaces/{second_surface['instance_id']}/actions", json=_press("c" * 32)
    )
    collected = await client.post(
        f"{url}/waiters/{rendered['waiter_id']}/wait", json={"timeout_s": 5}
    )
    assert pressed.json()["delivery"] == "tool_result"
    assert collected.json()["action"]["action_id"] == "c" * 32
    assert received == []

    # The sweep recovers the dead runner's claim as a message. The runner takes
    # it but its acknowledgement is lost, so the retry posts it again.
    sweeper = A2uiDeliverySweeper(deps)
    clock[0] += COLLECTED_CLAIM_TTL_S + 1
    await sweeper.run_once(clock[0])
    assert len(received) == 1
    undelivered = deps.actions.get_action(session_id, "c" * 32)
    assert undelivered is not None and undelivered.status == "claimed"
    clock[0] += DELIVERY_RETRY_S
    await sweeper.run_once(clock[0])
    clock[0] += 3_600
    await sweeper.run_once(clock[0])

    # The first action reached the agent once, as its tool result; only the dead
    # runner's action comes as a message.
    first, retry = received
    assert retry == first
    assert winning_id not in first
    block = re.search(r"Submitted values:\n```json\n(.*?)\n```", first, re.DOTALL)
    assert block is not None and json.loads(block.group(1))["action_id"] == "c" * 32
    assert "may duplicate an earlier tool result" in first
    assert first.splitlines()[0].endswith("submitted Booking form")
    # The transcript holds the message once: the retry reused its stable id.
    texts = [
        item.data.content[0]["text"]
        for item in conversations.list_items(session_id, type="message").data
        if item.data.role == "user"
    ]
    assert texts == [first]
    delivered = deps.actions.get_action(session_id, "c" * 32)
    assert delivered is not None and delivered.status == "delivered"
