"""Runner-side status reads that must not report a working session as idle."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from omnigent.runner.tool_dispatch import _execute_session_query_tool, execute_tool
from tests.runner.conftest import _build_lifecycle_app, _runner_client

SID = "8e32600337d08f59ad381caf96a90659"
AGENT = "880b5afda28ad55ff74cbeb9b5fc67fb"


async def _init_session(client: httpx.AsyncClient) -> None:
    resp = await client.post("/v1/sessions", json={"session_id": SID, "agent_id": AGENT})
    assert resp.status_code in (200, 201), resp.text


def _publish_native_status(app: Any, status: str) -> None:
    """Drive the callback a native terminal's status poller drives on each edge."""
    publisher = app.state.session_resource_registry._session_status_publisher
    assert publisher is not None
    publisher(SID, status, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("native_status", ["running", "waiting", "failed", "idle"])
async def test_runner_session_status_reports_native_terminal_turns(native_status: str) -> None:
    """Native delivery returns once the prompt is typed, so the pane status is the turn."""
    app, _pm, _hc = _build_lifecycle_app()
    async with _runner_client(app) as client:
        await _init_session(client)
        _publish_native_status(app, native_status)
        resp = await client.get(f"/v1/sessions/{SID}")
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == native_status


def _server(
    *,
    runner_status_online: bool,
    snapshot_online: Any,
    calls: list[str],
    snapshot_runner_id: str = "runner_1",
) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1/runners/runner_1/status":
            calls.append("runner_status")
            return httpx.Response(
                200, json={"runner_id": "runner_1", "online": runner_status_online}
            )
        if path == "/v1/sessions/conv_target":
            if request.url.params["include_liveness"] == "true":
                calls.append("snapshot_liveness")
                return httpx.Response(
                    200,
                    json={
                        "id": "conv_target",
                        "runner_id": snapshot_runner_id,
                        "runner_online": snapshot_online,
                    },
                )
            return httpx.Response(
                200,
                json={"id": "conv_target", "status": "running", "runner_id": "runner_1"},
            )
        if path == "/v1/sessions":
            return httpx.Response(
                200,
                json={
                    "object": "list",
                    "data": [
                        {
                            "id": "conv_target",
                            "agent_name": "a",
                            "title": "t",
                            "status": "running",
                            "runner_id": "runner_1",
                            "parent_session_id": None,
                        }
                    ],
                },
            )
        if path == "/v1/sessions/conv_caller/child_sessions":
            return httpx.Response(200, json={"object": "list", "data": []})
        if path == "/v1/sessions/conv_caller":
            return httpx.Response(200, json={"id": "conv_caller", "parent_session_id": None})
        return httpx.Response(404, json={"error": path})

    return httpx.MockTransport(handler)


async def _get_info(transport: httpx.MockTransport) -> dict[str, Any]:
    async with httpx.AsyncClient(transport=transport, base_url="http://server") as client:
        output = await execute_tool(
            tool_name="sys_session_get_info",
            arguments=json.dumps({"session_id": "conv_target"}),
            server_client=client,
            conversation_id="conv_caller",
        )
    return json.loads(output)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("runner_status_online", "snapshot_online", "expected_online", "expected_calls"),
    [
        # The status route sees only its replica's tunnels; the snapshot also reads the stamp.
        (False, True, True, ["runner_status", "snapshot_liveness"]),
        (False, False, False, ["runner_status", "snapshot_liveness"]),
        (True, False, True, ["runner_status"]),
    ],
)
async def test_get_info_confirms_an_offline_answer_with_the_snapshot(
    runner_status_online: bool,
    snapshot_online: bool,
    expected_online: bool,
    expected_calls: list[str],
) -> None:
    calls: list[str] = []
    transport = _server(
        runner_status_online=runner_status_online, snapshot_online=snapshot_online, calls=calls
    )
    info = await _get_info(transport)
    assert info["status"] == "running"
    assert info["runner_online"] is expected_online
    assert calls == expected_calls


@pytest.mark.asyncio
async def test_get_info_ignores_the_snapshot_of_a_rebound_session() -> None:
    """A session moved to another runner meanwhile reports that runner's liveness."""
    calls: list[str] = []
    transport = _server(
        runner_status_online=False,
        snapshot_online=True,
        calls=calls,
        snapshot_runner_id="runner_2",
    )
    info = await _get_info(transport)
    assert info["runner_online"] is False
    assert calls == ["runner_status", "snapshot_liveness"]


@pytest.mark.asyncio
async def test_session_list_settles_a_replica_local_offline_answer() -> None:
    calls: list[str] = []
    transport = _server(runner_status_online=False, snapshot_online=True, calls=calls)
    async with httpx.AsyncClient(transport=transport, base_url="http://server") as client:
        out = json.loads(
            await _execute_session_query_tool(
                "sys_session_list",
                json.dumps({}),
                conversation_id="conv_caller",
                server_client=client,
            )
        )
    assert [row["runner_online"] for row in out["sessions"]] == [True]
    assert calls == ["runner_status", "snapshot_liveness"]


def _stream_endpoint(app: Any) -> Any:
    for route in app.routes:
        if getattr(route, "path", None) == "/v1/sessions/{session_id}/stream":
            return route.endpoint
    raise AssertionError("runner stream route not found")


async def _next_event(stream: Any) -> dict[str, Any]:
    while True:
        payload = json.loads((await stream.__anext__()).decode().removeprefix("data: ").strip())
        if payload.get("type") != "session.heartbeat":
            return payload


@pytest.mark.asyncio
async def test_stream_redelivers_an_interrupted_status_before_newer_ones() -> None:
    """A status a closed stream may not have delivered keeps its place in line.

    Re-queued behind a newer edge, a turn's ``idle`` would arrive after the next
    turn's ``running`` and leave the server idle for that whole turn.
    """
    app, _pm, _hc = _build_lifecycle_app()
    endpoint = _stream_endpoint(app)
    async with _runner_client(app) as client:
        await _init_session(client)
        queues = app.state.session_event_queues
        queues.pop(SID, None)

        first = (await endpoint(session_id=SID)).body_iterator
        await first.__anext__()
        queues[SID].put_nowait({"type": "session.status", "status": "idle"})
        queues[SID].put_nowait({"type": "session.status", "status": "running"})
        assert (await _next_event(first))["status"] == "idle"
        # Torn down while parked at the idle frame's yield.
        await first.aclose()

        second = (await endpoint(session_id=SID)).body_iterator
        await second.__anext__()
        order = [(await _next_event(second))["status"], (await _next_event(second))["status"]]
        await second.aclose()
    assert order == ["idle", "running"]
