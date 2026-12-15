"""Self-compaction tool registration and runner dispatch."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import Mock

import pytest

from omnigent.runner.tool_dispatch import (
    build_native_relay_tool_schemas,
    execute_tool,
)
from omnigent.spec.types import AgentSpec
from omnigent.tools.builtins.session_compact import SysSessionCompactTool
from omnigent.tools.manager import ToolManager


@pytest.mark.parametrize("spec", [AgentSpec(spec_version=1), None])
def test_self_compaction_is_available_without_a_target_argument(spec: AgentSpec | None) -> None:
    schema = SysSessionCompactTool().get_schema()["function"]
    assert schema["parameters"] == {
        "type": "object",
        "properties": {},
        "required": [],
        "additionalProperties": False,
    }
    relay_schema = next(
        tool for tool in build_native_relay_tool_schemas(spec) if tool["name"] == schema["name"]
    )
    assert relay_schema == schema
    if spec is not None:
        assert schema["name"] in ToolManager(spec).get_tool_names()


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", ['{"session_id":"conv_other"}', '{"force":true}'])
async def test_self_compaction_refuses_arguments(arguments: str) -> None:
    request_compaction = Mock()

    output = await execute_tool(
        tool_name="sys_session_compact",
        arguments=arguments,
        conversation_id="conv_current",
        request_compaction=request_compaction,
    )

    assert json.loads(output) == {"error": "sys_session_compact takes no arguments"}
    request_compaction.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("session_id", [None, ""])
async def test_self_compaction_requires_session_identity(session_id: str | None) -> None:
    request_compaction = Mock()

    output = await execute_tool(
        tool_name="sys_session_compact",
        arguments="{}",
        conversation_id=session_id,
        request_compaction=request_compaction,
    )

    assert json.loads(output) == {"error": "sys_session_compact requires a session id"}
    request_compaction.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "request_compaction",
    [
        None,
        Mock(return_value={"error": "compaction is not supported by this harness"}),
    ],
    ids=["unavailable", "refusal"],
)
async def test_self_compaction_reports_the_scheduler_answer(
    request_compaction: Mock | None,
) -> None:
    """A missing scheduler or a scheduler refusal passes through verbatim."""
    output = await execute_tool(
        tool_name="sys_session_compact",
        arguments="{}",
        conversation_id="conv_current",
        request_compaction=request_compaction,
    )

    expected = (
        {"error": "sys_session_compact is unavailable on this runner"}
        if request_compaction is None
        else request_compaction.return_value
    )
    assert json.loads(output) == expected


@pytest.mark.asyncio
async def test_async_self_compaction_requires_a_direct_call() -> None:
    request_compaction = Mock(return_value={"queued": True})
    inbox: asyncio.Queue[dict[str, object]] = asyncio.Queue()
    tasks: dict[str, tuple[asyncio.Task[str], asyncio.Event]] = {}

    output = await execute_tool(
        tool_name="sys_call_async",
        arguments=json.dumps({"tool": "sys_session_compact", "args": "{}"}),
        conversation_id="conv_current",
        session_inbox=inbox,
        session_async_tasks=tasks,
        request_compaction=request_compaction,
    )

    assert output == (
        "Error: call sys_session_compact directly so compaction follows the current turn"
    )
    assert tasks == {}
    assert inbox.empty()
    request_compaction.assert_not_called()
