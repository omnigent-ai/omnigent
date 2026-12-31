"""An interrupt while an Omnigent tool waits must not cost the session its tools.

``TurnContext._cancel_pending`` cancels the future that ``dispatch_tool`` awaits.
The ``CancelledError`` surfaces inside the MCP tool handler although nobody
cancelled the handler's own task. If it gets out, the MCP server's task group
shuts the server down, and every later call in the session fails with
``SDK MCP server 'omnigent' stopped: its run() returned``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import claude_agent_sdk
import pytest
from claude_agent_sdk._internal.query import Query

from omnigent.inner.claude_sdk_executor import _build_mcp_tools
from omnigent.runtime.harnesses._scaffold import TurnContext

_SCHEMA = {
    "name": "any_tool",
    "description": "",
    "parameters": {"type": "object", "properties": {}},
}


def _query(executor: Callable[[str, dict[str, Any]], Awaitable[Any]]) -> Query:
    server = claude_agent_sdk.create_sdk_mcp_server(
        name="omnigent", tools=_build_mcp_tools([_SCHEMA], executor)
    )["instance"]
    query = Query.__new__(Query)
    query.__init__(  # type: ignore[misc]
        transport=None,  # type: ignore[arg-type]
        is_streaming_mode=True,
        sdk_mcp_servers={"omnigent": server},
    )
    return query


async def _send(query: Query, method: str, params: dict[str, Any], msg_id: int) -> dict[str, Any]:
    return await query._handle_sdk_mcp_request(
        "omnigent", {"jsonrpc": "2.0", "id": msg_id, "method": method, "params": params}
    )


async def _start(query: Query) -> None:
    await _send(
        query,
        "initialize",
        {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"},
        },
        0,
    )
    await query._handle_sdk_mcp_request(
        "omnigent", {"jsonrpc": "2.0", "method": "notifications/initialized"}
    )


@pytest.mark.asyncio
async def test_tools_still_work_after_an_interrupted_call() -> None:
    turn = TurnContext("resp_1", asyncio.Queue(), asyncio.Event())
    waiting = asyncio.Event()
    calls = 0

    async def executor(name: str, args: dict[str, Any]) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            waiting.set()
            return {"result": await turn.dispatch_tool("call_1", name, "{}", "agent")}
        return {"result": "works"}

    query = _query(executor)
    await _start(query)
    call = {"name": "any_tool", "arguments": {}}
    first = asyncio.create_task(_send(query, "tools/call", call, 1))
    await asyncio.wait_for(waiting.wait(), 5)
    await asyncio.sleep(0.05)
    turn._cancel_pending()  # what the interrupt route does

    interrupted = await asyncio.wait_for(first, 5)
    assert interrupted["result"]["isError"] is True
    assert "interrupted" in interrupted["result"]["content"][0]["text"]

    after = await asyncio.wait_for(_send(query, "tools/call", call, 2), 5)
    assert not after["result"].get("isError")
    assert "works" in after["result"]["content"][0]["text"]


@pytest.mark.asyncio
async def test_a_cancelled_handler_task_still_raises() -> None:
    waiting = asyncio.Event()

    async def executor(name: str, args: dict[str, Any]) -> dict[str, Any]:
        waiting.set()
        await asyncio.Event().wait()
        return {}

    tool = _build_mcp_tools([_SCHEMA], executor)[0]
    task = asyncio.create_task(tool.handler({}))  # type: ignore[arg-type]
    await asyncio.wait_for(waiting.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)
