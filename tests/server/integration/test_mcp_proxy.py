"""Integration tests for the MCP proxy endpoint ``POST /v1/sessions/{id}/mcp``.

Covers JSON-RPC validation, method routing, and error paths that do
not require a live runner connection, and when a watcher's ``sys_watch_set``
skips its approval card.  The MCP endpoint proxies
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
from omnigent.server.auth import LEVEL_OWNER, RESERVED_USER_LOCAL
from omnigent.server.feature_flags import Feature
from omnigent.server.routes import sessions as sessions_routes
from omnigent.server.routes._sessions.common import (
    _CLAUDE_NATIVE_LAUNCH_PERMISSION_MODE_LABEL_KEY,
    _pending_policy_ask_writes,
)
from omnigent.stores.conversation_store import SCHEDULED_TASK_ORIGIN_LABEL_KEY
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests._helpers.import_host_harness import serving_features
from tests._helpers.statements import recorded_statements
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
    [{"name": [], "arguments": {}}, [1]],
    ids=["list-name", "list"],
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


_WATCH_CARD = "Agent wants to attach a background watcher to this session"
_TASK_CARD = "Agent wants to create scheduled task 'nightly triage'"
_WATCH_CALL = {"name": "sys_watch_set", "arguments": {"command": "git status"}}
_TASK_CALL = {"name": "sys_scheduled_task_create", "arguments": _VALID_TASK}


def _configure_claude_session(
    store: Any,
    permissions: SqlAlchemyPermissionStore,
    session_id: str,
    *,
    mode: str,
    labels: dict[str, str],
) -> None:
    """Make *session_id* a Claude Code session in *mode* that the local user owns."""
    store.update_conversation(
        session_id,
        harness_override="claude-native",
        terminal_launch_args=PERMISSION_LAUNCH_ARGS["claude-native"][mode],
    )
    store.set_labels(session_id, {_CLAUDE_NATIVE_LAUNCH_PERMISSION_MODE_LABEL_KEY: mode, **labels})
    permissions.grant(RESERVED_USER_LOCAL, session_id, LEVEL_OWNER)


def _build_person_chain(
    db_uri: str,
    root_id: str,
    *,
    root_mode: str,
    middle_labels: dict[str, str] | None,
) -> str:
    """Configure the root, add an optional middle session, and add an automatic worker.

    Returns the worker's id.
    """
    store = get_conversation_store()
    permissions = SqlAlchemyPermissionStore(db_uri)
    root = store.get_conversation(root_id)
    assert root is not None
    permissions.ensure_user(RESERVED_USER_LOCAL)
    _configure_claude_session(store, permissions, root_id, mode=root_mode, labels={})
    parent_id = root_id
    if middle_labels is not None:
        middle = store.create_conversation(
            agent_id=root.agent_id, parent_conversation_id=parent_id
        )
        _configure_claude_session(store, permissions, middle.id, mode="auto", labels=middle_labels)
        parent_id = middle.id
    worker = store.create_conversation(agent_id=root.agent_id, parent_conversation_id=parent_id)
    _configure_claude_session(store, permissions, worker.id, mode="auto", labels={})
    return worker.id


async def _call_guarded_tool(
    client: httpx.AsyncClient,
    session_id: str,
    runner_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    call: dict[str, Any],
) -> dict[str, Any]:
    """Send a ``tools/call`` to *session_id*'s MCP route with the runner mocked."""
    monkeypatch.setattr(
        sessions_routes, "_get_runner_client", AsyncMock(return_value=runner_client)
    )
    response = await client.post(
        f"/v1/sessions/{session_id}/mcp", json=_jsonrpc("tools/call", params=call)
    )
    return response.json()


@pytest.mark.parametrize(
    ("root_mode", "middle_labels", "skips_watcher_card", "task_review_on"),
    [
        pytest.param("auto", None, True, True, id="same-mode-person-chain"),
        pytest.param("auto", None, True, False, id="same-mode-person-chain-task-review-off"),
        pytest.param(
            "bypassPermissions",
            None,
            False,
            True,
            id="automatic-worker-under-full-access-root",
        ),
        pytest.param(
            "auto",
            {SCHEDULED_TASK_ORIGIN_LABEL_KEY: "sched_0123456789abcdef"},
            False,
            True,
            id="automation-in-chain",
        ),
    ],
)
async def test_a_watcher_from_a_person_started_chain_runs_without_its_card(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    root_mode: str,
    middle_labels: dict[str, str] | None,
    skips_watcher_card: bool,
    task_review_on: bool,
) -> None:
    """A worker's ``sys_watch_set`` skips its card only in a person's chain.

    In that chain, with ``worker_task_chain_review`` on, creating an automation from the
    same worker gets the review a person's session in that mode would, so one that would
    run skipping approval still asks. Off, every automation it creates asks.
    """
    flags = {Feature.WORKER_TASK_CHAIN_REVIEW} if task_review_on else set()
    root_id = (await create_test_session(client, name="watch-root"))["id"]
    worker_id = await asyncio.to_thread(
        _build_person_chain,
        db_uri,
        root_id,
        root_mode=root_mode,
        middle_labels=middle_labels,
    )
    executions: list[dict[str, Any]] = []

    def runner(request: httpx.Request) -> httpx.Response:
        executions.append(json.loads(request.content))
        return httpx.Response(200, json={"result": {"output": "ran"}})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(runner), base_url="http://runner.test"
    ) as runner_client:
        watch = await _call_guarded_tool(
            client, worker_id, runner_client, monkeypatch, _WATCH_CALL
        )
        if skips_watcher_card:
            assert watch["result"].get("resultType") != "input_required", watch
            [execution] = executions
            assert execution["params"]["watchApprovalChecked"] is True
            executions.clear()
        else:
            assert watch["result"].get("resultType") == "input_required", watch
            [(elicitation_id, card)] = watch["result"]["inputRequests"].items()
            assert _WATCH_CARD in card["params"]["message"], card
            _pending_policy_ask_writes.pop(elicitation_id, None)
            assert executions == []

        call = _TASK_CALL
        if skips_watcher_card and task_review_on:
            with serving_features(flags):
                task = await _call_guarded_tool(
                    client, worker_id, runner_client, monkeypatch, _TASK_CALL
                )
            assert task["result"].get("resultType") != "input_required", task
            [execution] = executions
            assert execution["params"]["name"] == "sys_scheduled_task_create"
            executions.clear()
            widened = {**_VALID_TASK, "permission_mode": "bypassPermissions"}
            call = {**_TASK_CALL, "arguments": widened}
        with serving_features(flags):
            task = await _call_guarded_tool(client, worker_id, runner_client, monkeypatch, call)
        assert task["result"]["resultType"] == "input_required", task
        [(task_elicitation_id, task_card)] = task["result"]["inputRequests"].items()
        assert _TASK_CARD in task_card["params"]["message"], task_card
        _pending_policy_ask_writes.pop(task_elicitation_id, None)
        assert executions == []


# Statements of one watch hop for a two-session chain, PRAGMA checkouts excluded.
_WATCH_HOP_QUERIES = 18


async def test_a_watch_hop_statement_count_is_fixed(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Load guard: the chain check reads a fixed set of rows for a two-session chain.

    A change that adds reads per session, per grant or per request shows up as a new count.
    """
    root_id = (await create_test_session(client, name="reload-watch-root"))["id"]
    worker_id = await asyncio.to_thread(
        _build_person_chain, db_uri, root_id, root_mode="auto", middle_labels=None
    )
    executions: list[dict[str, Any]] = []

    def runner(request: httpx.Request) -> httpx.Response:
        executions.append(json.loads(request.content))
        return httpx.Response(200, json={"result": {"output": "ran"}})

    with recorded_statements(db_uri) as statements:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(runner), base_url="http://runner.test"
        ) as runner_client:
            watch = await _call_guarded_tool(
                client, worker_id, runner_client, monkeypatch, _WATCH_CALL
            )
    assert watch["result"].get("resultType") != "input_required", watch
    # Connection checkouts emit PRAGMAs, which vary with the pool and are not counted.
    queries = [sql for sql in statements if not sql.startswith("PRAGMA")]
    assert len(queries) == _WATCH_HOP_QUERIES, queries


async def test_the_task_change_chain_review_reads_one_owner_per_session_and_none_while_off(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Load guard: off, a worker's task create reads no owners; on, one per chain session.

    The create widens its permission mode, so it asks either way and only the chain review
    differs. The chain's rows were already loaded by the policy build.
    """
    root_id = (await create_test_session(client, name="task-review-root"))["id"]
    worker_id = await asyncio.to_thread(
        _build_person_chain, db_uri, root_id, root_mode="auto", middle_labels=None
    )

    def runner(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"result": {"output": "ran"}})

    widened = {
        **_TASK_CALL,
        "arguments": {**_VALID_TASK, "permission_mode": "bypassPermissions"},
    }
    owner_reads: dict[bool, int] = {}
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(runner), base_url="http://runner.test"
    ) as runner_client:
        for on in (False, True):
            with (
                serving_features({Feature.WORKER_TASK_CHAIN_REVIEW} if on else set()),
                recorded_statements(db_uri) as statements,
            ):
                task = await _call_guarded_tool(
                    client, worker_id, runner_client, monkeypatch, widened
                )
            assert task["result"]["resultType"] == "input_required", task
            [elicitation_id] = task["result"]["inputRequests"]
            _pending_policy_ask_writes.pop(elicitation_id, None)
            owner_reads[on] = sum("FROM session_permissions" in sql for sql in statements)
    assert owner_reads == {False: 0, True: 2}
