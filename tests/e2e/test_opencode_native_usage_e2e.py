"""Scripted OpenCode SSE -> real forwarder -> server-process usage persistence."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from omnigent.harnesses.opencode_native.client import OpenCodeClient
from omnigent.harnesses.opencode_native.forwarder import OpenCodeNativeForwarder
from tests._helpers.live_server import isolated_local_server
from tests.e2e._opencode_native_helpers import opencode_agent_id


@pytest.mark.timeout(180)
async def test_authoritative_usage_after_history_reaches_server(tmp_path: Path) -> None:
    native_session_id = "ses_usage"
    model = {"providerID": "openai", "id": "gpt-4o"}
    history = [
        {
            "id": f"msg_{index}",
            "type": "assistant",
            "model": model,
            "cost": 0.001,
            "tokens": {"input": 100, "output": 1, "cache": {"read": 10, "write": 2}},
            "content": [],
            "time": {"created": 1, "completed": 2},
        }
        for index in range(128)
    ]
    frames = [
        {"type": "server.connected", "data": {}},
        {
            "type": "session.usage.updated",
            "data": {"cost": 10.0, "tokens": {"input": 1_000_000, "output": 5000}},
        },
        {
            "type": "session.step.started",
            "data": {"assistantMessageID": "msg_live", "model": model, "started": 3},
        },
        {
            "type": "session.text.ended",
            "data": {"assistantMessageID": "msg_live", "ordinal": 0, "text": "usage reply"},
        },
        {
            "type": "session.step.ended",
            "data": {
                "assistantMessageID": "msg_live",
                "finish": "stop",
                "cost": 0.002,
                "tokens": {"input": 101, "output": 2, "cache": {"read": 7, "write": 3}},
            },
        },
        {
            "type": "session.usage.updated",
            "data": {
                "cost": 10.5,
                "tokens": {
                    "input": 1_000_100,
                    "output": 5002,
                    "cache": {"read": 20_007},
                },
            },
        },
        {"type": "session.execution.succeeded", "data": {}},
    ]
    for frame in frames:
        frame["data"]["sessionID"] = native_session_id
    stream = "".join(f"data: {json.dumps(frame)}\n\n" for frame in frames)

    def scripted_opencode(request: httpx.Request) -> httpx.Response:
        # Only the upstream harness is scripted; Omnigent uses a real HTTP server.
        assert request.method == "GET"
        if request.url.path == "/api/event":
            return httpx.Response(200, text=stream, headers={"Content-Type": "text/event-stream"})
        if request.url.path == f"/api/session/{native_session_id}/message":
            return httpx.Response(200, json={"data": history})
        assert request.url.path in {
            f"/api/session/{native_session_id}/permission",
            f"/api/session/{native_session_id}/form",
        }
        return httpx.Response(200, json={"data": []})

    with isolated_local_server(tmp_path, env={"OMNIGENT_SKIP_WEB_UI": "true"}) as base_url:
        with httpx.Client(base_url=base_url, trust_env=False) as setup:
            created = setup.post("/v1/sessions", json={"agent_id": opencode_agent_id(setup)})
            created.raise_for_status()
            session_id = created.json()["id"]
        async with (
            httpx.AsyncClient(base_url=base_url, trust_env=False) as server,
            httpx.AsyncClient(
                base_url="http://opencode.test",
                transport=httpx.MockTransport(scripted_opencode),
            ) as upstream,
        ):
            forwarder = OpenCodeNativeForwarder(
                session_id=session_id,
                opencode_session_id=native_session_id,
                opencode_client=OpenCodeClient("http://opencode.test", client=upstream),
                server_client=server,
            )
            await forwarder.run(max_reconnects=0)
            snapshot = await server.get(f"/v1/sessions/{session_id}")
            snapshot.raise_for_status()
            session = snapshot.json()
            assert session["total_cost_usd"] == 10.5
            assert session["labels"]["omnigent.last_context_tokens"] == "111"
            assert (
                sum(usage["output_tokens"] for usage in session["usage_by_model"].values()) == 5002
            )
            items = await server.get(f"/v1/sessions/{session_id}/items")
            items.raise_for_status()
            assert [
                block["text"]
                for item in items.json()["data"]
                if item.get("role") == "assistant"
                for block in item.get("content", [])
                if block.get("type") == "output_text"
            ] == ["usage reply"]
