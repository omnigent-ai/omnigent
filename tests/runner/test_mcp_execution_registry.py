"""Tests for runner-owned MCP execution retention across tunnel requests."""

from __future__ import annotations

import asyncio

import pytest

from omnigent.runner import mcp_execution_registry as mcp_execution_registry_mod
from omnigent.runner.mcp_execution_registry import (
    McpExecutionConflict,
    McpExecutionRegistry,
    McpExecutionResult,
)


@pytest.mark.asyncio
async def test_cancelled_tunnel_waiter_reattaches_without_reexecuting() -> None:
    """Cancelling one waiter must not cancel or duplicate external work."""
    registry = McpExecutionRegistry()
    started = asyncio.Event()
    release = asyncio.Event()
    invocations = 0

    async def _external_work() -> McpExecutionResult:
        nonlocal invocations
        invocations += 1
        started.set()
        await release.wait()
        return McpExecutionResult(status_code=200, content={"result": {"output": "done"}})

    request = {
        "method": "tools/call",
        "params": {"name": "deploy", "arguments": {"environment": "prod"}},
    }
    first_waiter = asyncio.create_task(
        registry.execute(
            session_id="conv_restart",
            operation_id="mcpop_restart",
            step="initial",
            params=request,
            run=_external_work,
        )
    )
    await started.wait()
    first_waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first_waiter

    assert registry.has_operation("conv_restart", "mcpop_restart")
    second_waiter = asyncio.create_task(
        registry.execute(
            session_id="conv_restart",
            operation_id="mcpop_restart",
            step="initial",
            params=request,
            run=_external_work,
        )
    )
    release.set()

    assert await second_waiter == McpExecutionResult(
        status_code=200,
        content={"result": {"output": "done"}},
    )
    assert invocations == 1


@pytest.mark.asyncio
async def test_live_operation_lease_survives_result_eviction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A live proxy call must retain completed steps until it returns."""
    monkeypatch.setattr(mcp_execution_registry_mod, "_COMPLETED_TTL_S", 0.0)
    monkeypatch.setattr(mcp_execution_registry_mod, "_MAX_COMPLETED", 0)
    registry = McpExecutionRegistry()
    invocations = 0

    async def _external_work() -> McpExecutionResult:
        nonlocal invocations
        invocations += 1
        return McpExecutionResult(status_code=200, content={"result": {"output": "done"}})

    registry.retain_operation("conv_restart", "mcpop_restart")
    assert registry.has_operation("conv_restart", "mcpop_restart")

    request = {"name": "deploy", "arguments": {}}
    first = await registry.execute(
        session_id="conv_restart",
        operation_id="mcpop_restart",
        step="initial",
        params=request,
        run=_external_work,
    )
    second = await registry.execute(
        session_id="conv_restart",
        operation_id="mcpop_restart",
        step="initial",
        params=request,
        run=_external_work,
    )

    assert first == second
    assert invocations == 1

    registry.release_operation("conv_restart", "mcpop_restart")
    assert not registry.has_operation("conv_restart", "mcpop_restart")


@pytest.mark.asyncio
async def test_operation_admission_scope_rejects_a_different_session() -> None:
    registry = McpExecutionRegistry()
    registry.retain_operation("session-one", "operation-one")

    async def work() -> McpExecutionResult:
        assert registry.current_operation_can_execute("session-one")
        assert not registry.current_operation_can_execute("session-two")
        return McpExecutionResult(status_code=200, content={})

    await registry.execute(
        session_id="session-one", operation_id="operation-one", step="call", params={}, run=work
    )
    registry.release_operation("session-one", "operation-one")
    assert registry.current_operation_can_execute("session-two")


@pytest.mark.asyncio
async def test_reattach_rejects_changed_execution_parameters() -> None:
    """One operation id cannot be reused to execute different external work."""
    registry = McpExecutionRegistry()
    invocations = 0

    async def _external_work() -> McpExecutionResult:
        nonlocal invocations
        invocations += 1
        return McpExecutionResult(status_code=200, content={"result": {"output": "done"}})

    await registry.execute(
        session_id="conv_restart",
        operation_id="mcpop_restart",
        step="initial",
        params={"arguments": {"environment": "prod"}},
        run=_external_work,
    )

    with pytest.raises(McpExecutionConflict, match="parameters changed"):
        await registry.execute(
            session_id="conv_restart",
            operation_id="mcpop_restart",
            step="initial",
            params={"arguments": {"environment": "staging"}},
            run=_external_work,
        )

    assert invocations == 1


@pytest.mark.asyncio
async def test_reserved_operation_cannot_attach_or_start_work() -> None:
    registry = McpExecutionRegistry()
    registry.retain_operation("session", "operation")
    assert registry.has_operation("session", "operation")
    assert not registry.has_started_execution("session", "operation")
    with pytest.raises(RuntimeError, match="not attached"):
        await registry.attach(
            session_id="session", operation_id="operation", step="initial", params={}
        )
    assert not registry.has_started_execution("session", "operation")


@pytest.mark.asyncio
@pytest.mark.parametrize("completed", [False, True])
async def test_attach_reuses_started_execution(completed: bool) -> None:
    registry = McpExecutionRegistry()
    started, release = asyncio.Event(), asyncio.Event()
    invocations = 0

    async def work():
        nonlocal invocations
        invocations += 1
        started.set()
        await release.wait()
        return McpExecutionResult(200, {"result": {"output": "original"}})

    if completed:
        release.set()
    first = asyncio.create_task(
        registry.execute(
            session_id="session",
            operation_id="operation",
            step="initial",
            params={"name": "tool"},
            run=work,
        )
    )
    try:
        await started.wait()
        if completed:
            await first
        assert registry.has_started_execution("session", "operation")
        attached = asyncio.create_task(
            registry.attach(
                session_id="session",
                operation_id="operation",
                step="initial",
                params={"name": "tool"},
            )
        )
        release.set()
        assert await attached == await first
        assert invocations == 1
        with pytest.raises(McpExecutionConflict):
            await registry.attach(
                session_id="session",
                operation_id="operation",
                step="initial",
                params={"name": "different"},
            )
    finally:
        release.set()
        await first
