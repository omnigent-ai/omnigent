"""Exercise JSON tool outputs through the adapter and SDK conversion."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from omnigent.inner.executor import ToolCallStatus, classify_tool_result
from omnigent.inner.openai_agents_sdk_executor import OpenAIAgentsSDKExecutor
from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
from omnigent.runtime.mcp_tool_result import encode_mcp_image_result
from tests._image_fixtures import _TINY_PNG_BASE64


class _DispatchCtx:
    """Stand-in for ``TurnContext`` that answers ``dispatch_tool`` with a canned result.

    Only the surface ``_bridge_one_dispatch`` reads is implemented, so a call to
    anything else fails loudly instead of returning a MagicMock.
    """

    def __init__(self, *, output: str | None = None, error: BaseException | None = None) -> None:
        self.response_id = "resp_openai_tool_output"
        self._output = output
        self._error = error

    async def dispatch_tool(self, *, call_id: str, name: str, arguments: str, agent: str) -> str:
        if self._error is not None:
            raise self._error
        assert self._output is not None, "test must give the ctx an output or an error"
        return self._output


async def _tool_turn(
    tool_executor: Callable[[str, dict[str, Any]], Awaitable[Any]],
    *,
    tool_name: str = "sys_space_read",
) -> tuple[Any, str]:
    """Run one FunctionTool callback and return ``(callback value, model text)``.

    The callback value is what the SDK keeps on the tool-output item for classification;
    the model text is that value after the SDK's own conversion to a function-call output.
    """
    from agents.items import ItemHelpers
    from openai.types.responses import ResponseFunctionToolCall

    from omnigent.inner.openai_agents_sdk_executor import _ensure_agents_sdk

    executor = OpenAIAgentsSDKExecutor(client=object())
    executor._tool_executor = tool_executor  # type: ignore[assignment]
    tools = executor._build_tools(
        _ensure_agents_sdk(),
        [
            {
                "name": tool_name,
                "description": "Read a space.",
                "parameters": {"type": "object", "properties": {}},
            }
        ],
    )
    # The bridge ignores the SDK's ToolContext, so None stands in for it.
    value = await tools[0].on_invoke_tool(None, "{}")  # type: ignore[arg-type]
    call = ResponseFunctionToolCall(
        arguments="{}", call_id="call_model_text", name=tool_name, type="function_call"
    )
    item: Any = ItemHelpers.tool_call_output_item(call, value)
    text = item["output"]
    assert isinstance(text, str), f"model must receive text, got {type(text).__name__}"
    return value, text


async def _bridge_turn(ctx: _DispatchCtx, *, tool_name: str = "sys_space_read") -> tuple[Any, str]:
    """Run one tool call through the adapter's stable bridge, as ``run_turn`` installs it."""
    executor = OpenAIAgentsSDKExecutor(client=object())
    adapter = ExecutorAdapter(executor_factory=lambda: executor)
    adapter._current_ctx = ctx  # type: ignore[assignment]
    adapter._current_agent = "agent"
    return await _tool_turn(adapter._stable_tool_executor, tool_name=tool_name)


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def test_dict_result_reaches_model_as_json() -> None:
    ctx = _DispatchCtx(output='{"space": {"read": true, "title": null}, "next_cursor": null}')

    _, text = _run(_bridge_turn(ctx))

    assert text == '{"space": {"read": true, "title": null}, "next_cursor": null}'


def test_error_result_reaches_model_as_json_and_classifies_as_error() -> None:
    ctx = _DispatchCtx(error=RuntimeError("space is locked"))

    value, text = _run(_bridge_turn(ctx))
    classification = classify_tool_result(value)

    assert text == '{"error": "space is locked"}'
    assert classification.status == ToolCallStatus.ERROR
    assert classification.error == "space is locked"


def test_non_json_output_is_wrapped_as_json_result() -> None:
    # Matches the other native harnesses: text that is not JSON is wrapped as {"result": ...}.
    ctx = _DispatchCtx(output="listing complete")

    _, text = _run(_bridge_turn(ctx))

    assert text == '{"result": "listing complete"}'


def test_list_result_reaches_model_as_json() -> None:
    ctx = _DispatchCtx(output='[{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]')

    _, text = _run(_bridge_turn(ctx))

    assert text == '{"result": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]}'


def test_dict_with_type_key_stays_json_text() -> None:
    # The SDK converts dicts shaped like its own text/image parts into structured parts.
    # The model must instead get the tool's own JSON, unchanged.
    ctx = _DispatchCtx(output='{"type": "text", "text": "hi"}')

    _, text = _run(_bridge_turn(ctx))

    assert text == '{"type": "text", "text": "hi"}'


def test_string_callback_value_passes_through_unchanged() -> None:
    async def raw_text_executor(tool_name: str, args: dict[str, Any]) -> str:
        return "already text, not JSON"

    value, text = _run(_tool_turn(raw_text_executor))

    assert value == "already text, not JSON"
    assert text == "already text, not JSON"


@pytest.mark.parametrize(
    ("is_error", "text", "expected_status", "expected_error"),
    [
        pytest.param(
            True,
            "capture failed",
            ToolCallStatus.ERROR,
            "capture failed",
            id="error-flag",
        ),
        pytest.param(
            False,
            '{"error": "example"}',
            ToolCallStatus.SUCCESS,
            "",
            id="success-with-error-looking-text",
        ),
    ],
)
def test_image_result_reaches_model_as_json_and_keeps_its_classification(
    is_error: bool,
    text: str,
    expected_status: ToolCallStatus,
    expected_error: str,
) -> None:
    # Keep the envelope marker so explicit image error flags control classification.
    output = encode_mcp_image_result(
        [
            {"type": "text", "text": text},
            {"type": "image", "data": _TINY_PNG_BASE64, "mimeType": "image/png"},
        ],
        is_error=is_error,
    )
    ctx = _DispatchCtx(output=output)

    value, model_text = _run(_bridge_turn(ctx))
    classification = classify_tool_result(value)

    assert model_text == output
    assert classification.status == expected_status
    assert classification.error == expected_error


def test_missing_tool_executor_reaches_model_as_json() -> None:
    executor = OpenAIAgentsSDKExecutor(client=object())
    from omnigent.inner.openai_agents_sdk_executor import _ensure_agents_sdk

    tools = executor._build_tools(
        _ensure_agents_sdk(),
        [{"name": "sys_space_read", "description": "", "parameters": {"type": "object"}}],
    )

    from agents.items import ItemHelpers
    from openai.types.responses import ResponseFunctionToolCall

    output = _run(tools[0].on_invoke_tool(None, "{}"))  # type: ignore[arg-type]
    call = ResponseFunctionToolCall(
        arguments="{}", call_id="call_missing", name="sys_space_read", type="function_call"
    )
    text = ItemHelpers.tool_call_output_item(call, output)["output"]

    assert text == '{"error": "No tool executor for \'sys_space_read\'"}'


def test_adapter_bridge_still_returns_dict_for_other_harnesses() -> None:
    # The conversion belongs to the openai-agents tool contract. The shared bridge keeps
    # returning the dict that the other harnesses serialize themselves.
    adapter = ExecutorAdapter(executor_factory=lambda: OpenAIAgentsSDKExecutor(client=object()))
    adapter._current_ctx = _DispatchCtx(output='{"space": {"read": true}}')  # type: ignore[assignment]
    adapter._current_agent = "agent"

    result = _run(adapter._stable_tool_executor("sys_space_read", {}))

    assert result == {"space": {"read": True}}
