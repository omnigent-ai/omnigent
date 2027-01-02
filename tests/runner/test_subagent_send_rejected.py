"""Sub-agent send paths treat HTTP 202 ``{"rejected": true}`` replies as errors."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from omnigent.runner import subagent_work, tool_dispatch
from omnigent.spec.types import AgentSpec

_PARENT_ID = "conv_parent_rejected"
_CHILD_ID = "conv_child_rejected"
_OFFLINE_REASON = "The host for this session is offline."


def _cleanup_child(child_id: str) -> None:
    subagent_work.unregister_child_session(child_id)
    subagent_work.unregister_subagent_work(child_id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("events_body", "expected_fragment"),
    [
        (
            {
                "queued": True,
                "item_id": "item_1",
                "rejected": True,
                "reason": _OFFLINE_REASON,
            },
            _OFFLINE_REASON,
        ),
        (
            {"queued": True, "item_id": "item_2", "rejected": True},
            "message was rejected before a turn started",
        ),
    ],
)
async def test_send_to_existing_session_handles_202_rejected(
    events_body: dict[str, object],
    expected_fragment: str,
) -> None:
    calls: list[tuple[str, str]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append((req.method, req.url.path))
        if req.method == "GET" and req.url.path == f"/v1/sessions/{_CHILD_ID}":
            return httpx.Response(
                200,
                json={
                    "id": _CHILD_ID,
                    "parent_session_id": _PARENT_ID,
                    "labels": {},
                    "title": "worker:worker-1",
                    "agent_id": "agent_1",
                    "busy": False,
                },
            )
        if req.method == "PATCH" and req.url.path == f"/v1/sessions/{_CHILD_ID}":
            return httpx.Response(200, json={"id": _CHILD_ID, "labels": {}})
        if req.method == "POST" and req.url.path == f"/v1/sessions/{_CHILD_ID}/events":
            return httpx.Response(202, json=events_body)
        return httpx.Response(404)

    try:
        async with httpx.AsyncClient(
            base_url="http://omnigent.local",
            transport=httpx.MockTransport(handler),
        ) as client:
            result = await tool_dispatch._send_to_existing_session(
                _CHILD_ID,
                "run step 2",
                server_client=client,
                conversation_id=_PARENT_ID,
                publish_event=None,
                created_by=None,
            )
        assert result.startswith("Error: failed to send message to child:")
        assert expected_fragment in result
        assert subagent_work.get_subagent_work(_CHILD_ID) is None
        assert ("DELETE", f"/v1/sessions/{_CHILD_ID}") not in calls
        assert calls.count(("PATCH", f"/v1/sessions/{_CHILD_ID}")) == 2
    finally:
        _cleanup_child(_CHILD_ID)


@pytest.mark.asyncio
async def test_send_to_in_flight_child_handles_202_rejected() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST" and req.url.path == f"/v1/sessions/{_CHILD_ID}/events":
            return httpx.Response(
                202,
                json={
                    "queued": True,
                    "item_id": "item_3",
                    "rejected": True,
                    "reason": _OFFLINE_REASON,
                },
            )
        return httpx.Response(404)

    try:
        async with httpx.AsyncClient(
            base_url="http://omnigent.local",
            transport=httpx.MockTransport(handler),
        ) as client:
            result = await tool_dispatch._send_to_in_flight_child(
                _CHILD_ID,
                "steer message",
                server_client=client,
                conversation_id=_PARENT_ID,
                agent="worker",
                title="worker-1",
                child_display_title="worker:worker-1",
                wrapper_label=None,
                created_by=None,
            )
        assert result.startswith("Error: failed to steer in-flight sub-agent")
        assert _OFFLINE_REASON in result
        assert subagent_work.get_subagent_work(_CHILD_ID) is None
    finally:
        _cleanup_child(_CHILD_ID)


@pytest.mark.asyncio
async def test_execute_subagent_tool_tears_down_child_on_202_rejected() -> None:
    calls: list[tuple[str, str]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append((req.method, req.url.path))
        if req.method == "GET" and req.url.path == f"/v1/sessions/{_PARENT_ID}":
            return httpx.Response(
                200,
                json={"id": _PARENT_ID, "agent_id": "agent_parent", "labels": {}},
            )
        if req.method == "GET" and req.url.path == f"/v1/sessions/{_PARENT_ID}/child_sessions":
            return httpx.Response(200, json={"data": []})
        if req.method == "POST" and req.url.path == "/v1/sessions":
            return httpx.Response(201, json={"id": _CHILD_ID, "session_id": _CHILD_ID})
        if req.method == "POST" and req.url.path == f"/v1/sessions/{_CHILD_ID}/events":
            return httpx.Response(
                202,
                json={
                    "queued": True,
                    "item_id": "item_4",
                    "rejected": True,
                    "reason": _OFFLINE_REASON,
                },
            )
        if req.method == "DELETE" and req.url.path == f"/v1/sessions/{_CHILD_ID}":
            return httpx.Response(200, json={"deleted": True})
        return httpx.Response(404)

    spec = AgentSpec(
        spec_version=1,
        name="parent",
        sub_agents=[AgentSpec(spec_version=1, name="worker", description="helper")],
    )
    try:
        async with httpx.AsyncClient(
            base_url="http://omnigent.local",
            transport=httpx.MockTransport(handler),
        ) as client:
            result = await tool_dispatch._execute_subagent_tool(
                {"agent": "worker", "title": "worker-1", "args": "do work"},
                server_client=client,
                conversation_id=_PARENT_ID,
                agent_spec=spec,
                session_inbox=asyncio.Queue(),
            )
        assert result.startswith("Error: failed to send message to child:")
        assert _OFFLINE_REASON in result
        assert subagent_work.get_subagent_work(_CHILD_ID) is None
        assert ("DELETE", f"/v1/sessions/{_CHILD_ID}") in calls
    finally:
        _cleanup_child(_CHILD_ID)


@pytest.mark.asyncio
async def test_send_to_existing_session_allows_normal_202_queued() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and req.url.path == f"/v1/sessions/{_CHILD_ID}":
            return httpx.Response(
                200,
                json={
                    "id": _CHILD_ID,
                    "parent_session_id": _PARENT_ID,
                    "labels": {},
                    "title": "worker:worker-1",
                    "agent_id": "agent_1",
                    "busy": False,
                },
            )
        if req.method == "PATCH" and req.url.path == f"/v1/sessions/{_CHILD_ID}":
            return httpx.Response(200, json={"id": _CHILD_ID, "labels": {}})
        if req.method == "POST" and req.url.path == f"/v1/sessions/{_CHILD_ID}/events":
            return httpx.Response(202, json={"queued": True, "item_id": "item_ok"})
        return httpx.Response(404)

    try:
        async with httpx.AsyncClient(
            base_url="http://omnigent.local",
            transport=httpx.MockTransport(handler),
        ) as client:
            result = await tool_dispatch._send_to_existing_session(
                _CHILD_ID,
                "run step 2",
                server_client=client,
                conversation_id=_PARENT_ID,
                publish_event=None,
                created_by=None,
            )
        payload = json.loads(result)
        assert payload["status"] == "launching"
        assert subagent_work.get_subagent_work(_CHILD_ID) is not None
    finally:
        _cleanup_child(_CHILD_ID)
