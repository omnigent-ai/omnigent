"""Exercise JSON tool outputs through the adapter and SDK conversion."""

from __future__ import annotations

import asyncio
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


async def _callback_output(ctx: _DispatchCtx, *, tool_name: str = "sys_space_read") -> Any:
    """Return what the SDK's FunctionTool callback hands back for one tool call.

    The SDK keeps this value on the tool-output item for result classification.
    Wiring mirrors ``ExecutorAdapter.run_turn``: the adapter's stable bridge is installed
    on the executor and reads the current turn's ctx at call time.
    """
    from omnigent.inner.openai_agents_sdk_executor import _ensure_agents_sdk

    executor = OpenAIAgentsSDKExecutor(client=object())
    adapter = ExecutorAdapter(executor_factory=lambda: executor)
    executor._tool_executor = adapter._stable_tool_executor  # type: ignore[assignment]
    adapter._current_ctx = ctx  # type: ignore[assignment]
    adapter._current_agent = "agent"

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
    return await tools[0].on_invoke_tool(None, "{}")  # type: ignore[arg-type]


async def _model_text(ctx: _DispatchCtx, *, tool_name: str = "sys_space_read") -> str:
    """Return the text the model receives: the callback value after the SDK's conversion."""
    from agents.items import ItemHelpers
    from openai.types.responses import ResponseFunctionToolCall

    output = await _callback_output(ctx, tool_name=tool_name)
    call = ResponseFunctionToolCall(
        arguments="{}", call_id="call_model_text", name=tool_name, type="function_call"
    )
    # The same conversion the SDK applies to every function-call result before the model call.
    item: Any = ItemHelpers.tool_call_output_item(call, output)
    text = item["output"]
    assert isinstance(text, str), f"model must receive text, got {type(text).__name__}"
    return text


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def test_dict_result_reaches_model_as_json() -> None:
    ctx = _DispatchCtx(output='{"space": {"read": true, "title": null}, "next_cursor": null}')

    text = _run(_model_text(ctx))

    assert text == '{"space": {"read": true, "title": null}, "next_cursor": null}'


def test_error_result_reaches_model_as_json_and_classifies_as_error() -> None:
    ctx = _DispatchCtx(error=RuntimeError("space is locked"))

    text = _run(_model_text(ctx))
    classification = classify_tool_result(_run(_callback_output(ctx)))

    assert text == '{"error": "space is locked"}'
    assert classification.status == ToolCallStatus.ERROR
    assert classification.error == "space is locked"


def test_non_json_output_is_wrapped_as_json_result() -> None:
    # Matches the other native harnesses: text that is not JSON is wrapped as {"result": ...}.
    ctx = _DispatchCtx(output="listing complete")

    text = _run(_model_text(ctx))

    assert text == '{"result": "listing complete"}'


def test_list_result_reaches_model_as_json() -> None:
    ctx = _DispatchCtx(output='[{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]')

    text = _run(_model_text(ctx))

    assert text == '{"result": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]}'


def test_dict_with_type_key_stays_json_text() -> None:
    # The SDK converts dicts shaped like its own text/image parts into structured parts.
    # The model must instead get the tool's own JSON, unchanged.
    ctx = _DispatchCtx(output='{"type": "text", "text": "hi"}')

    text = _run(_model_text(ctx))

    assert text == '{"type": "text", "text": "hi"}'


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
    # The envelope marker stays in the model text: the classifier parses that JSON and
    # needs the marker to read the error flag. The model saw this marker before too.
    output = encode_mcp_image_result(
        [
            {"type": "text", "text": text},
            {"type": "image", "data": _TINY_PNG_BASE64, "mimeType": "image/png"},
        ],
        is_error=is_error,
    )
    ctx = _DispatchCtx(output=output)

    model_text = _run(_model_text(ctx))
    classification = classify_tool_result(_run(_callback_output(ctx)))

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
