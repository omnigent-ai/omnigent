"""Integration tests for the MCP proxy endpoint ``POST /v1/sessions/{id}/mcp``.

Covers JSON-RPC validation, method routing, and error paths that do
not require a live runner connection.  The MCP endpoint proxies
JSON-RPC requests to the runner's MCP servers; these tests exercise
the validation layer and error handling on the AP server side.

Uses the shared ``client`` fixture from ``tests/server/conftest.py``
which wires a real ``RunnerRouter`` with an empty tunnel registry,
so the endpoint is reachable and runner-dependent methods return the
"no runner bound" application error.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from omnigent.native.permission_modes import PERMISSION_LAUNCH_ARGS
from omnigent.runtime import get_conversation_store
from omnigent.server.routes import sessions as sessions_routes
from omnigent.server.routes._sessions.common import _pending_policy_ask_writes
from tests.server.helpers import create_test_session

pytestmark = pytest.mark.asyncio


# ── Helpers ───────────────────────────────────────────────


def _jsonrpc(
    method: str,
    rpc_id: int = 1,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a JSON-RPC 2.0 request envelope.

    :param method: JSON-RPC method name, e.g. ``"tools/list"``.
    :param rpc_id: Request id echoed in the response, e.g. ``1``.
    :param params: Optional method parameters.
    :returns: A dict ready to POST as JSON.
    """
    body: dict[str, Any] = {"jsonrpc": "2.0", "id": rpc_id, "method": method}
    if params is not None:
        body["params"] = params
    return body


async def _post_mcp(
    client: httpx.AsyncClient,
    session_id: str,
    body: Any,
) -> httpx.Response:
    """POST to the MCP proxy endpoint with a JSON body.

    :param client: The test HTTP client.
    :param session_id: Target session id.
    :param body: JSON-serialisable request body.
    :returns: The HTTP response.
    """
    return await client.post(f"/v1/sessions/{session_id}/mcp", json=body)


async def _post_mcp_raw(
    client: httpx.AsyncClient,
    session_id: str,
    raw: str | bytes,
    content_type: str = "application/json",
) -> httpx.Response:
    """POST raw bytes to the MCP proxy endpoint.

    :param client: The test HTTP client.
    :param session_id: Target session id.
    :param raw: Raw body content.
    :param content_type: Content-Type header value.
    :returns: The HTTP response.
    """
    data = raw if isinstance(raw, bytes) else raw.encode()
    return await client.post(
        f"/v1/sessions/{session_id}/mcp",
        content=data,
        headers={"Content-Type": content_type},
    )


# ── Tests: JSON-RPC validation layer ─────────────────────


async def test_mcp_invalid_json_returns_parse_error(
    client: httpx.AsyncClient,
) -> None:
    """Malformed JSON body returns a JSON-RPC parse error (-32700)."""
    session = await create_test_session(client, name="mcp-bad-json")
    resp = await _post_mcp_raw(client, session["id"], "not valid json{{{")
    assert resp.status_code == 200  # JSON-RPC errors travel in the body
    payload = resp.json()
    assert payload["error"]["code"] == -32700
    assert "Parse error" in payload["error"]["message"]


async def test_mcp_non_object_body_returns_invalid_request(
    client: httpx.AsyncClient,
) -> None:
    """A JSON array body returns a JSON-RPC invalid request error (-32600)."""
    session = await create_test_session(client, name="mcp-non-object")
    resp = await _post_mcp(client, session["id"], [1, 2, 3])
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["error"]["code"] == -32600
    assert "expected JSON object" in payload["error"]["message"]


@pytest.mark.parametrize(
    "params",
    [
        {"name": [], "arguments": {}},
        {"name": {}, "arguments": {}},
        {"name": 1, "arguments": {}},
        {"name": "", "arguments": {}},
        {"arguments": {}},
        {"name": "sys_terminal_launch", "arguments": []},
        [1],
    ],
    ids=["list-name", "object-name", "number-name", "empty-name", "no-name", "list-args", "list"],
)
async def test_the_pi_ask_path_refuses_a_malformed_tool_call(
    client: httpx.AsyncClient, params: Any
) -> None:
    """A malformed ``tools/call`` on Pi's ask-only path is an invalid-params error, not a 500."""
    session = await create_test_session(client, name="mcp-pi-ask-malformed")
    resp = await client.post(
        f"/v1/sessions/{session['id']}/mcp/pi-ask",
        json={"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": params},
    )
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["id"] == 7
    assert payload["error"]["code"] == -32602


# ── Tests: method dispatch ────────────────────────────────


async def test_mcp_initialize_returns_capabilities(
    client: httpx.AsyncClient,
) -> None:
    """The ``initialize`` method returns protocol version and capabilities."""
    session = await create_test_session(client, name="mcp-init")
    resp = await _post_mcp(client, session["id"], _jsonrpc("initialize"))
    assert resp.status_code == 200
    payload = resp.json()
    assert "result" in payload
    result = payload["result"]
    assert result["protocolVersion"] == "2024-11-05"
    assert "tools" in result["capabilities"]
    assert result["serverInfo"]["name"] == "omnigent-mcp-proxy"
    # Echoes the request id.
    assert payload["id"] == 1


async def test_mcp_initialize_echoes_rpc_id(
    client: httpx.AsyncClient,
) -> None:
    """The response echoes the caller's JSON-RPC id."""
    session = await create_test_session(client, name="mcp-init-id")
    resp = await _post_mcp(client, session["id"], _jsonrpc("initialize", rpc_id=99))
    assert resp.status_code == 200
    assert resp.json()["id"] == 99


async def test_mcp_unknown_method_returns_method_not_found(
    client: httpx.AsyncClient,
) -> None:
    """An unknown JSON-RPC method returns -32601 (method not found)."""
    session = await create_test_session(client, name="mcp-unknown")
    resp = await _post_mcp(client, session["id"], _jsonrpc("resources/list", rpc_id=42))
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["id"] == 42
    assert payload["error"]["code"] == -32601
    assert "Method not found" in payload["error"]["message"]
    assert "resources/list" in payload["error"]["message"]


# ── Tests: tools/list without runner ──────────────────────


async def test_mcp_tools_list_no_runner_returns_error(
    client: httpx.AsyncClient,
) -> None:
    """``tools/list`` with no runner bound returns a -32000 application error."""
    session = await create_test_session(client, name="mcp-list-no-runner")
    resp = await _post_mcp(client, session["id"], _jsonrpc("tools/list", rpc_id=5))
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["id"] == 5
    assert payload["error"]["code"] == -32000
    assert "No runner bound" in payload["error"]["message"]


# ── Tests: tools/call validation ──────────────────────────


async def test_mcp_tools_call_missing_name_returns_error(
    client: httpx.AsyncClient,
) -> None:
    """``tools/call`` without a ``name`` param returns an application error."""
    session = await create_test_session(client, name="mcp-call-no-name")
    resp = await _post_mcp(
        client,
        session["id"],
        _jsonrpc("tools/call", rpc_id=9, params={}),
    )
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["error"]["code"] == -32000
    assert "Missing tool name" in payload["error"]["message"]


# ── Tests: nonexistent session ────────────────────────────


async def test_mcp_nonexistent_session_returns_error(
    client: httpx.AsyncClient,
) -> None:
    """MCP on a nonexistent session returns an error.

    The session lookup (``_require_access``) runs before the JSON-RPC
    dispatch.  Without a permission store the access check is a no-op,
    so the request reaches the JSON-RPC layer.  ``tools/list`` then
    fails with "No runner bound" because the tunnel registry has no
    binding for the nonexistent session.
    """
    resp = await _post_mcp(
        client,
        "3628cfc9b00f747da23485e2534458a6",
        _jsonrpc("tools/list", rpc_id=10),
    )
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["id"] == 10
    assert payload["error"]["code"] == -32000
    assert "No runner bound" in payload["error"]["message"]


# ── Tests: Pi's ask-only path ─────────────────────────────

_VALID_TASK = {
    "name": "nightly triage",
    "prompt": "Triage new issues.",
    "permission_mode": None,
    "rrule": "FREQ=DAILY;BYHOUR=9",
}


@pytest.mark.parametrize("ask_mode", [True, False], ids=["pi-ask", "ordinary-pi"])
@pytest.mark.parametrize(
    ("launch", "card"),
    [
        (
            {"name": "sys_terminal_launch", "arguments": {"terminal": "bash", "session": "s1"}},
            "Pi wants to run sys_terminal_launch('bash/s1'). Approve?",
        ),
        (
            {"name": "sys_watch_set", "arguments": {"command": "git status"}},
            "Agent wants to attach a background watcher to this session",
        ),
        (
            {
                "name": "sys_reminder_set",
                "arguments": {"message": "deploy", "delay_seconds": 1800},
            },
            "Agent wants to set a reminder for this session",
        ),
        (
            {"name": "sys_scheduled_task_create", "arguments": _VALID_TASK},
            "Agent wants to create scheduled task 'nightly triage'",
        ),
        (
            {
                "name": "sys_scheduled_task_update",
                "arguments": {**_VALID_TASK, "scheduled_task_id": "sched_0123456789abcdef"},
            },
            "Agent wants to update scheduled task sched_0123456789abcdef",
        ),
    ],
    ids=["terminal", "watch", "reminder", "task-create", "task-update"],
)
async def test_the_pi_ask_path_runs_a_bridged_tool_only_after_its_guard_asks(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    ask_mode: bool,
    launch: dict[str, Any],
    card: str,
) -> None:
    """Pi's ask-only path asks once before a terminal command or task change, then runs it.

    It takes only a ``tools/call`` of a tool Pi's ask mode asks before, and refuses
    one in a session whose engine holds no Pi guard, so no call runs unasked. A
    scheduled-task change gets only the scheduled-task review's card.
    """
    session_id = (await create_test_session(client, name="pi-ask"))["id"]
    await asyncio.to_thread(
        get_conversation_store().update_conversation,
        session_id,
        harness_override="pi-native",
        terminal_launch_args=PERMISSION_LAUNCH_ARGS["pi-native"]["ask"] if ask_mode else None,
    )
    executions: list[dict[str, Any]] = []

    def runner(request: httpx.Request) -> httpx.Response:
        executions.append(json.loads(request.content))
        return httpx.Response(200, json={"result": {"output": "launched"}})

    path = f"/v1/sessions/{session_id}/mcp/pi-ask"
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(runner), base_url="http://runner.test"
    ) as runner_client:
        monkeypatch.setattr(
            sessions_routes, "_get_runner_client", AsyncMock(return_value=runner_client)
        )
        read = {"name": "sys_terminal_read", "arguments": {}}
        for body in (_jsonrpc("tools/list"), _jsonrpc("tools/call", params=read)):
            refused = (await client.post(path, json=body)).json()
            assert refused["error"]["code"] == -32601, refused
        first = (await client.post(path, json=_jsonrpc("tools/call", params=launch))).json()
        if not ask_mode:
            assert "isn't in Pi's ask mode" in first["error"]["message"], first
            assert executions == []
            return
        result = first["result"]
        assert result["resultType"] == "input_required", result
        [(elicitation_id, card_request)] = result["inputRequests"].items()
        # One guard asked: merged ASKs would join their reasons into this card.
        message = card_request["params"]["message"]
        assert card in message
        assert message.count("Approve?") == 1, message
        assert executions == []
        retry = {
            **launch,
            "requestState": result["requestState"],
            "inputResponses": {elicitation_id: {"action": "accept"}},
        }
        try:
            retried = (await client.post(path, json=_jsonrpc("tools/call", params=retry))).json()
        finally:
            _pending_policy_ask_writes.pop(elicitation_id, None)
    assert retried["result"]["content"] == [{"type": "text", "text": "launched"}], retried
    [execution] = executions
    assert execution["params"].get("watchApprovalChecked", False) is (
        launch["name"] == "sys_watch_set"
    )


async def test_the_pi_ask_path_runs_a_scheduled_task_change_only_where_the_review_asks(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the scheduled-task review in its engine, a Pi ``ask`` session's watcher doesn't run.

    The Pi guard lets the change through for the review to ask, so it alone isn't enough.
    """
    from omnigent.server.scheduled import harness_settings

    session_id = (await create_test_session(client, name="pi-ask"))["id"]
    await asyncio.to_thread(
        get_conversation_store().update_conversation,
        session_id,
        harness_override="pi-native",
        terminal_launch_args=PERMISSION_LAUNCH_ARGS["pi-native"]["ask"],
    )
    monkeypatch.setattr(harness_settings, "scheduled_task_review", lambda *_args: "check")
    executions: list[httpx.Request] = []

    def runner(request: httpx.Request) -> httpx.Response:
        executions.append(request)
        return httpx.Response(200, json={"result": {"output": "watching"}})

    watch = {"name": "sys_watch_set", "arguments": {"command": "git status"}}
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(runner), base_url="http://runner.test"
    ) as runner_client:
        monkeypatch.setattr(
            sessions_routes, "_get_runner_client", AsyncMock(return_value=runner_client)
        )
        refused = (
            await client.post(
                f"/v1/sessions/{session_id}/mcp/pi-ask", json=_jsonrpc("tools/call", params=watch)
            )
        ).json()
    assert "sys_watch_set wasn't run" in refused.get("error", {}).get("message", ""), refused
    assert executions == []


async def test_the_pi_ask_path_runs_sys_call_async_whose_inner_call_asks_once(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``sys_call_async`` reaches the runner on Pi's ask-only path, and its inner call asks once.

    The outer call asks nothing itself; the runner's check of the inner terminal command
    raises the only card, and Approve lets it run.
    """
    from omnigent.runner.tool_dispatch import _evaluate_async_tool_call_policy
    from omnigent.runtime import session_stream

    session_id = (await create_test_session(client, name="pi-ask"))["id"]
    await asyncio.to_thread(
        get_conversation_store().update_conversation,
        session_id,
        harness_override="pi-native",
        terminal_launch_args=PERMISSION_LAUNCH_ARGS["pi-native"]["ask"],
    )
    inner_checks: list[asyncio.Task[bool]] = []

    async def runner(request: httpx.Request) -> httpx.Response:
        params = json.loads(request.content).get("params") or {}
        if params.get("name") != "sys_call_async":
            return httpx.Response(200, json={})  # The card's popup forward.
        arguments = params["arguments"]
        # Like the runner, check the inner call in the background and return a handle.
        check = _evaluate_async_tool_call_policy(
            arguments["tool"], arguments["args"], server_client=client, conversation_id=session_id
        )
        inner_checks.append(asyncio.create_task(check))
        return httpx.Response(200, json={"result": {"output": "handle_1"}})

    async def first_card() -> dict[str, Any]:
        async for event in session_stream.subscribe(session_id):
            if event.get("type") == "response.elicitation_request":
                return event
        raise AssertionError("the session stream ended without a card")

    call = {
        "name": "sys_call_async",
        "arguments": {
            "tool": "sys_terminal_launch",
            "args": json.dumps({"terminal": "bash", "session": "s1"}),
        },
    }
    card = asyncio.create_task(first_card())
    await asyncio.sleep(0.05)
    try:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(runner), base_url="http://runner.test"
        ) as runner_client:
            monkeypatch.setattr(
                sessions_routes, "_get_runner_client", AsyncMock(return_value=runner_client)
            )
            result = (
                await client.post(
                    f"/v1/sessions/{session_id}/mcp/pi-ask",
                    json=_jsonrpc("tools/call", params=call),
                )
            ).json()
            assert result["result"]["content"] == [{"type": "text", "text": "handle_1"}], result
            [inner] = inner_checks
            event = await asyncio.wait_for(card, timeout=5)
            assert event["params"]["policy_name"] == "__ask_before_pi_changes"
            assert "sys_terminal_launch" in event["params"]["message"]
            assert not inner.done()
            response = await client.post(
                f"/v1/sessions/{session_id}/elicitations/{event['elicitation_id']}/resolve",
                json={"action": "accept"},
            )
            assert response.status_code == 202, response.text
            # One resolution settles the inner call: a second card would park it again.
            assert await asyncio.wait_for(inner, timeout=5) is True
    finally:
        tasks = [card, *inner_checks]
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
