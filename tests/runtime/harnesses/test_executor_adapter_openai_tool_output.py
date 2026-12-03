"""Tool results reach the model as JSON text on the openai-agents harness.

The Agents SDK passes a non-string tool return value through ``str()``, so a
result dict used to reach the model as a Python repr (single quotes, ``True``,
``None``). These tests drive a tool call through the adapter's real tool bridge
(``ExecutorAdapter._stable_tool_executor``) into the real SDK ``FunctionTool``,
then through the SDK's own function-call-output conversion, and assert the exact
text the model receives.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from omnigent.inner.openai_agents_sdk_executor import OpenAIAgentsSDKExecutor
from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
from omnigent.runtime.mcp_tool_result import encode_mcp_image_result

# A 1x1 PNG; the adapter does not validate image bytes, but a real image keeps the fixture honest.
_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kg"
    "AAAABJRU5ErkJggg=="
)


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


async def _model_text(ctx: _DispatchCtx, *, tool_name: str = "sys_space_read") -> str:
    """Return the text the model receives for one tool call on the openai-agents path.

    Wiring mirrors ``ExecutorAdapter.run_turn``: the adapter's stable bridge is installed
    on the executor and reads the current turn's ctx at call time.
    """
    from agents.items import ItemHelpers
    from openai.types.responses import ResponseFunctionToolCall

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
    output = await tools[0].on_invoke_tool(None, "{}")  # type: ignore[arg-type]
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


def test_error_result_reaches_model_as_json() -> None:
    ctx = _DispatchCtx(error=RuntimeError("space is locked"))

    text = _run(_model_text(ctx))

    assert text == '{"error": "space is locked"}'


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


def test_image_result_reaches_model_as_mcp_shaped_json() -> None:
    # The internal image envelope is unwrapped to MCP shape; the envelope key is not leaked.
    output = encode_mcp_image_result(
        [
            {"type": "text", "text": "screenshot"},
            {"type": "image", "data": _PNG_B64, "mimeType": "image/png"},
        ],
        is_error=False,
    )
    ctx = _DispatchCtx(output=output)

    text = _run(_model_text(ctx))

    assert text == json.dumps(
        {
            "content": [
                {"type": "text", "text": "screenshot"},
                {"type": "image", "data": _PNG_B64, "mimeType": "image/png"},
            ],
            "isError": False,
        }
    )


def test_image_error_result_reaches_model_with_error_flag() -> None:
    # An envelope needs an image block to be recognized, so the error result carries one.
    output = encode_mcp_image_result(
        [
            {"type": "text", "text": "capture failed"},
            {"type": "image", "data": _PNG_B64, "mimeType": "image/png"},
        ],
        is_error=True,
    )
    ctx = _DispatchCtx(output=output)

    text = _run(_model_text(ctx))

    assert text == json.dumps(
        {
            "content": [
                {"type": "text", "text": "capture failed"},
                {"type": "image", "data": _PNG_B64, "mimeType": "image/png"},
            ],
            "isError": True,
        }
    )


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
