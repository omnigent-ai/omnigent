"""Regression tests for MCP dead-lifecycle detection and recovery (#20389)."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest
from mcp.types import CallToolResult, TextContent

from omnigent.spec.types import MCPServerConfig, RetryPolicy
from omnigent.tools.mcp import McpServerConnection, McpServerDisabledError


def _make_conn(name: str = "http-srv") -> McpServerConnection:
    return McpServerConnection(
        config=MCPServerConfig(
            name=name,
            url="http://127.0.0.1:8081/mcp",
            retry=RetryPolicy(max_retries=2, backoff_base_s=0.001, backoff_max_s=0.001),
        )
    )


def _ok_result(text: str = "ok") -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=text)], isError=False)


async def test_inflight_call_aborts_without_retry_when_lifecycle_dies() -> None:
    """An in-flight call fails promptly and is not retried when the lifecycle task ends."""
    conn = _make_conn()
    lifecycle_gate = asyncio.Event()
    call_started = asyncio.Event()
    call_cancelled = asyncio.Event()

    async def fake_lifecycle() -> None:
        await lifecycle_gate.wait()
        conn._session = None

    async def hanging_call_tool(**_kwargs: object) -> CallToolResult:
        call_started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            call_cancelled.set()
            raise
        raise AssertionError("unreachable")

    fake_session = AsyncMock()
    fake_session.call_tool = AsyncMock(side_effect=hanging_call_tool)
    conn._session = fake_session
    conn._lifecycle_task = asyncio.create_task(fake_lifecycle())

    reconnect_mock = AsyncMock()
    conn._reconnect = reconnect_mock  # type: ignore[method-assign]

    call_task = asyncio.create_task(conn.call_tool("slow", {}))
    await asyncio.wait_for(call_started.wait(), timeout=1.0)

    # Simulate steady-state transport crash ending the lifecycle task.
    lifecycle_gate.set()

    with pytest.raises(RuntimeError, match="may have already executed"):
        await asyncio.wait_for(call_task, timeout=1.0)

    await asyncio.wait_for(call_cancelled.wait(), timeout=1.0)
    assert reconnect_mock.await_count == 0
    assert not conn._call_lock.locked()
    assert conn._breaker._consecutive_failures == 1


async def test_subsequent_call_after_dead_lifecycle_reconnects_and_succeeds() -> None:
    """A call after steady-state lifecycle death reconnects instead of failing permanently."""
    conn = _make_conn()
    dead_task: asyncio.Task[None] = asyncio.create_task(asyncio.sleep(0))
    await dead_task
    conn._lifecycle_task = dead_task
    conn._session = None

    new_session = AsyncMock()
    new_session.call_tool = AsyncMock(return_value=_ok_result("recovered"))

    async def fake_reconnect() -> None:
        conn._session = new_session
        conn._lifecycle_task = asyncio.create_task(asyncio.Event().wait())

    reconnect_mock = AsyncMock(side_effect=fake_reconnect)
    conn._reconnect = reconnect_mock  # type: ignore[method-assign]

    try:
        result = await asyncio.wait_for(conn.call_tool("fast", {}), timeout=1.0)
        assert result == "recovered"
        assert reconnect_mock.await_count == 1
        assert conn._breaker._consecutive_failures == 0
    finally:
        if conn._lifecycle_task is not None and not conn._lifecycle_task.done():
            conn._lifecycle_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await conn._lifecycle_task


async def test_concurrent_calls_on_dead_lifecycle_reconnect_once() -> None:
    """Concurrent calls hitting a dead lifecycle serialize reconnect and only reconnect once."""
    conn = _make_conn()
    dead_task: asyncio.Task[None] = asyncio.create_task(asyncio.sleep(0))
    await dead_task
    conn._lifecycle_task = dead_task
    conn._session = None

    new_session = AsyncMock()
    new_session.call_tool = AsyncMock(return_value=_ok_result("ok"))

    async def slow_reconnect() -> None:
        await asyncio.sleep(0.02)
        conn._session = new_session
        conn._lifecycle_task = asyncio.create_task(asyncio.Event().wait())

    reconnect_mock = AsyncMock(side_effect=slow_reconnect)
    conn._reconnect = reconnect_mock  # type: ignore[method-assign]

    try:
        r1, r2 = await asyncio.wait_for(
            asyncio.gather(conn.call_tool("fast", {}), conn.call_tool("fast", {})),
            timeout=1.0,
        )
        assert r1 == "ok"
        assert r2 == "ok"
        assert reconnect_mock.await_count == 1
    finally:
        if conn._lifecycle_task is not None and not conn._lifecycle_task.done():
            conn._lifecycle_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await conn._lifecycle_task


async def test_call_tool_after_close_still_refuses_without_reconnecting() -> None:
    """Explicit close() clears _lifecycle_task so later calls fail without reconnecting."""
    conn = _make_conn()
    conn._session = AsyncMock()
    conn._close_event = asyncio.Event()
    conn._lifecycle_task = asyncio.create_task(conn._close_event.wait())
    await conn.close()

    reconnect_mock = AsyncMock()
    conn._reconnect = reconnect_mock  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="has no live session"):
        await conn.call_tool("fast", {})
    assert reconnect_mock.await_count == 0


async def test_failed_dead_lifecycle_reconnect_trips_circuit_breaker() -> None:
    """Repeated reconnect failures on a dead lifecycle count toward the circuit breaker."""
    conn = _make_conn()
    conn._breaker.failure_threshold = 2

    dead_task: asyncio.Task[None] = asyncio.create_task(asyncio.sleep(0))
    await dead_task
    conn._lifecycle_task = dead_task
    conn._session = None

    reconnect_mock = AsyncMock(side_effect=ConnectionError("upstream down"))
    conn._reconnect = reconnect_mock  # type: ignore[method-assign]

    with pytest.raises(ConnectionError, match="upstream down"):
        await conn.call_tool("fast", {})
    with pytest.raises(ConnectionError, match="upstream down"):
        await conn.call_tool("fast", {})

    with pytest.raises(McpServerDisabledError):
        await conn.call_tool("fast", {})
    assert reconnect_mock.await_count == 2


async def test_elicitation_retry_aborts_when_lifecycle_dies() -> None:
    """call_tool_with_elicitation also aborts promptly when the lifecycle task exits mid-call."""
    conn = _make_conn()
    lifecycle_gate = asyncio.Event()
    call_started = asyncio.Event()

    async def fake_lifecycle() -> None:
        await lifecycle_gate.wait()
        conn._session = None

    async def hanging_send_request(*_args: object, **_kwargs: object) -> CallToolResult:
        call_started.set()
        await asyncio.Future()
        raise AssertionError("unreachable")

    fake_session = AsyncMock()
    fake_session.send_request = AsyncMock(side_effect=hanging_send_request)
    conn._session = fake_session
    conn._lifecycle_task = asyncio.create_task(fake_lifecycle())

    call_task = asyncio.create_task(
        conn.call_tool_with_elicitation("slow", {}, input_responses={"e1": {"action": "accept"}})
    )
    await asyncio.wait_for(call_started.wait(), timeout=1.0)
    lifecycle_gate.set()

    with pytest.raises(RuntimeError, match="may have already executed"):
        await asyncio.wait_for(call_task, timeout=1.0)
    assert not conn._call_lock.locked()
