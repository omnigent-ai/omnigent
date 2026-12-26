"""Wire-boundary regression tests for MCP image tool results on openai-agents."""

from __future__ import annotations

import base64
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from openai import AsyncOpenAI
from openai.types.responses import (
    Response,
    ResponseCompletedEvent,
    ResponseCreatedEvent,
    ResponseFunctionToolCall,
    ResponseOutputItemAddedEvent,
    ResponseOutputItemDoneEvent,
    ResponseOutputMessage,
    ResponseOutputText,
)

from omnigent.inner.executor import (
    ExecutorConfig,
    ToolCallComplete,
    ToolCallStatus,
    TurnComplete,
)
from omnigent.inner.openai_agents_sdk_executor import OpenAIAgentsSDKExecutor
from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
from omnigent.runtime.mcp_tool_result import encode_mcp_image_result
from tests._image_fixtures import _TINY_JPEG_BASE64, _TINY_PNG_BASE64

_TOOLS = [
    {
        "name": "browser_take_screenshot",
        "description": "Capture a screenshot.",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "read_dom",
        "description": "Read DOM text.",
        "parameters": {"type": "object", "properties": {}},
    },
]


class _StubTurnCtx:
    """Minimal TurnContext double for ``ExecutorAdapter._stable_tool_executor``."""

    def __init__(self, outputs: dict[str, str]) -> None:
        self.response_id = "resp_wire_test"
        self._outputs = outputs

    async def dispatch_tool(self, *, call_id: str, name: str, arguments: str, agent: str) -> str:
        del call_id, arguments, agent
        return self._outputs[name]


_GEMINI = "system.ai.gemini-4-neon"
_GATEWAY = "http://127.0.0.1/ai-gateway/mlflow/v1"
_PNG = {"type": "image", "data": _TINY_PNG_BASE64, "mimeType": "image/png"}


def _chat_sse(delta: dict[str, Any], finish_reason: str = "stop") -> httpx.Response:
    def frame(data: dict[str, Any], finish: str | None) -> str:
        chunk = {
            "id": "chatcmpl_1",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": _GEMINI,
            "choices": [{"index": 0, "delta": data, "finish_reason": finish}],
        }
        return f"data: {json.dumps(chunk)}\n\n"

    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        text=frame(delta, None) + frame({}, finish_reason) + "data: [DONE]\n\n",
    )


def _screenshot_call(call_id: str) -> httpx.Response:
    call = {
        "index": 0,
        "id": call_id,
        "type": "function",
        "function": {"name": "browser_take_screenshot", "arguments": "{}"},
    }
    return _chat_sse({"tool_calls": [call]}, finish_reason="tool_calls")


def _responses_sse(item: ResponseFunctionToolCall | ResponseOutputMessage) -> httpx.Response:
    base = Response(
        id="resp_1",
        created_at=0.0,
        model="gpt-5.4",
        object="response",
        output=[],
        parallel_tool_calls=True,
        tool_choice="auto",
        tools=[],
    )
    events = [
        ResponseCreatedEvent(response=base, sequence_number=0, type="response.created"),
        ResponseOutputItemAddedEvent(
            item=item, output_index=0, sequence_number=1, type="response.output_item.added"
        ),
        ResponseOutputItemDoneEvent(
            item=item, output_index=0, sequence_number=2, type="response.output_item.done"
        ),
        ResponseCompletedEvent(
            response=base.model_copy(update={"output": [item], "status": "completed"}),
            sequence_number=3,
            type="response.completed",
        ),
    ]
    body = "".join(f"event: {ev.type}\ndata: {ev.model_dump_json()}\n\n" for ev in events)
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        content=body.encode("utf-8"),
    )


async def _collect_turn(
    executor: OpenAIAgentsSDKExecutor,
    messages: list[dict[str, Any]],
    *,
    model: str,
) -> list[Any]:
    return [
        event
        async for event in executor.run_turn(
            messages=messages,
            tools=_TOOLS,
            system_prompt="Inspect screenshots accurately.",
            config=ExecutorConfig(model=model),
        )
    ]


@asynccontextmanager
async def _wire(
    responses: list[httpx.Response],
    *,
    model: str = _GEMINI,
    enabled: str = f"gpt-5.4, {_GEMINI}",
    base_url: str = _GATEWAY,
) -> AsyncIterator[tuple[OpenAIAgentsSDKExecutor, list[dict[str, Any]]]]:
    from omnigent.inner.openai_agents_sdk_harness import _build_openai_agents_sdk_executor
    from omnigent.runtime.harnesses.process_manager import _build_harness_spawn_env

    captured: list[dict[str, Any]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        assert responses, f"unexpected extra request to {request.url.path}"
        return responses.pop(0)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http_client:
        client = AsyncOpenAI(
            api_key="test-key", base_url=base_url, max_retries=0, http_client=http_client
        )
        with (
            pytest.MonkeyPatch.context() as settings,
            patch(
                "omnigent.inner.openai_agents_sdk_executor._get_openai_async_client",
                return_value=client,
            ),
        ):
            for suffix in (
                "DATABRICKS_PROFILE",
                "GATEWAY_HOST",
                "GATEWAY_BASE_URL",
                "GATEWAY_AUTH_COMMAND",
                "USE_RESPONSES",
                "REASONING_ITEM_ID_POLICY",
                "API_KEY",
            ):
                settings.delenv(f"HARNESS_OPENAI_AGENTS_{suffix}", raising=False)
            image_models = "HARNESS_OPENAI_AGENTS_IMAGE_TOOL_MODELS"
            if enabled:
                settings.setenv(image_models, enabled)
            else:
                settings.delenv(image_models, raising=False)
            model_key = "HARNESS_OPENAI_AGENTS_MODEL"
            harness = _build_harness_spawn_env({model_key: model})
            assert harness.get(image_models) == (enabled or None)
            settings.setenv(model_key, harness[model_key])
            executor = _build_openai_agents_sdk_executor()
        assert isinstance(executor, OpenAIAgentsSDKExecutor)
        yield executor, captured


async def _image_turn(
    executor: OpenAIAgentsSDKExecutor,
    blocks: list[dict[str, Any]],
    *,
    model: str,
    is_error: bool = False,
) -> list[Any]:
    async def tool_result(_name: str, _args: dict[str, Any]) -> dict[str, Any]:
        return json.loads(encode_mcp_image_result(blocks, is_error=is_error))

    executor._tool_executor = tool_result
    return await _collect_turn(
        executor,
        [{"role": "user", "content": "Inspect the screenshot.", "session_id": "sess_wire"}],
        model=model,
    )


async def test_chat_completions_wire_delivers_mcp_image_via_followup_user_message() -> None:
    queued = [
        # Sub-turn 1: two parallel gateway Gemini tool calls with name-shaped IDs + signatures.
        _chat_sse(
            {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "browser_take_screenshot",
                        "type": "function",
                        "thoughtSignature": "sig-shot-1",
                        "function": {"name": "browser_take_screenshot", "arguments": "{}"},
                    },
                    {
                        "index": 1,
                        "id": "read_dom",
                        "type": "function",
                        "thoughtSignature": "sig-dom-2",
                        "function": {"name": "read_dom", "arguments": "{}"},
                    },
                ]
            },
            finish_reason="tool_calls",
        ),
        # Sub-turn 2: model reads the image and answers.
        _chat_sse({"role": "assistant", "content": "Banner says ALERT 4815."}),
        # Turn 2: follow-up user turn replaying session history.
        _chat_sse({"role": "assistant", "content": "Yellow text on green."}),
    ]
    async with _wire(queued) as (executor, captured):
        adapter = ExecutorAdapter(executor_factory=lambda: executor)
        adapter._current_ctx = _StubTurnCtx(  # type: ignore[assignment]
            {
                "browser_take_screenshot": encode_mcp_image_result(
                    [
                        {"type": "text", "text": "captured viewport"},
                        {"type": "image", "data": _TINY_PNG_BASE64, "mimeType": "image/png"},
                        {"type": "text", "text": "scale=1x"},
                    ],
                    is_error=False,
                ),
                "read_dom": '{"canvas_only": true}',
            }
        )
        adapter._current_agent = "vision-reviewer"
        executor._tool_executor = adapter._stable_tool_executor

        turn1_messages = [
            {
                "role": "user",
                "content": "Take a screenshot and read the banner.",
                "session_id": "sess_chat_wire_1",
            }
        ]
        events1 = await _collect_turn(executor, turn1_messages, model="system.ai.gemini-4-neon")
        completions = [ev for ev in events1 if isinstance(ev, ToolCallComplete)]
        assert len(completions) == 2
        assert all(ev.status == ToolCallStatus.SUCCESS for ev in completions)
        shot_call_id = completions[0].metadata["call_id"]
        dom_call_id = completions[1].metadata["call_id"]
        assert shot_call_id.startswith("call_") and dom_call_id.startswith("call_")
        assert shot_call_id != dom_call_id
        assert any(
            isinstance(ev, TurnComplete) and "ALERT 4815" in (ev.response or "") for ev in events1
        )

        assert len(captured) == 2
        second_messages = captured[1]["messages"]
        roles = [msg["role"] for msg in second_messages]
        assert roles == ["system", "user", "assistant", "tool", "tool", "user"]

        assistant_msg = second_messages[2]
        assert [tc["id"] for tc in assistant_msg["tool_calls"]] == [shot_call_id, dom_call_id]
        assert [tc["thoughtSignature"] for tc in assistant_msg["tool_calls"]] == [
            "sig-shot-1",
            "sig-dom-2",
        ]

        shot_tool_msg = second_messages[3]
        assert shot_tool_msg["tool_call_id"] == shot_call_id
        assert shot_tool_msg["content"] == "captured viewport\nscale=1x"
        assert "__omnigent_mcp_image_result__" not in json.dumps(second_messages)

        dom_tool_msg = second_messages[4]
        assert dom_tool_msg["tool_call_id"] == dom_call_id
        assert json.loads(dom_tool_msg["content"]) == {"canvas_only": True}

        image_user_msg = second_messages[5]
        assert image_user_msg["content"] == [
            {
                "type": "text",
                "text": f"[Image returned by tool browser_take_screenshot ({shot_call_id})]",
            },
            {
                "type": "image_url",
                "image_url": {
                    "url": f"data:image/png;base64,{_TINY_PNG_BASE64}",
                    "detail": "auto",
                },
            },
        ]

        # Replay must put the image after both tool replies and before the answer.
        turn2_messages = [
            *turn1_messages,
            {
                "role": "assistant",
                "content": "Banner says ALERT 4815.",
                "session_id": "sess_chat_wire_1",
            },
            {
                "role": "user",
                "content": "What colors were used?",
                "session_id": "sess_chat_wire_1",
            },
        ]
        await _collect_turn(executor, turn2_messages, model="system.ai.gemini-4-neon")
        assert len(captured) == 3
        turn2_wire_messages = captured[2]["messages"]
        assert [msg["role"] for msg in turn2_wire_messages] == [
            "system",
            "user",
            "assistant",
            "tool",
            "tool",
            "user",
            "assistant",
            "user",
        ]
        assert turn2_wire_messages[5] == image_user_msg
        assert turn2_wire_messages[6]["content"] == "Banner says ALERT 4815."
        assert turn2_wire_messages[7]["content"] == "What colors were used?"


async def test_responses_preserves_ordered_image_parts_in_tool_output() -> None:
    call = ResponseFunctionToolCall(
        id="fc_1",
        call_id="call_resp_img_1",
        name="browser_take_screenshot",
        arguments="{}",
        type="function_call",
        status="completed",
    )
    answer = ResponseOutputMessage(
        id="msg_1",
        role="assistant",
        status="completed",
        type="message",
        content=[
            ResponseOutputText(annotations=[], text="Verified two charts.", type="output_text")
        ],
    )
    queued = [_responses_sse(call), _responses_sse(answer)]
    async with _wire(queued, model="gpt-5.4", base_url="http://127.0.0.1/v1") as (
        executor,
        captured,
    ):
        events = await _image_turn(
            executor,
            [
                {"type": "text", "text": "first"},
                _PNG,
                {"type": "text", "text": "between"},
                {"type": "image", "data": _TINY_JPEG_BASE64, "mimeType": "image/jpeg"},
                {"type": "text", "text": "last"},
            ],
            model="gpt-5.4",
        )
        completions = [ev for ev in events if isinstance(ev, ToolCallComplete)]
        assert len(completions) == 1
        assert completions[0].status == ToolCallStatus.SUCCESS
        assert completions[0].metadata == {"call_id": "call_resp_img_1"}

        assert len(captured) == 2
        wire_input = captured[1]["input"]
        tool_outputs = [item for item in wire_input if item.get("type") == "function_call_output"]
        assert len(tool_outputs) == 1
        assert tool_outputs[0]["call_id"] == "call_resp_img_1"
        assert tool_outputs[0]["output"] == [
            {"type": "input_text", "text": "first"},
            {"type": "input_image", "image_url": f"data:image/png;base64,{_TINY_PNG_BASE64}"},
            {"type": "input_text", "text": "between"},
            {
                "type": "input_image",
                "image_url": f"data:image/jpeg;base64,{_TINY_JPEG_BASE64}",
            },
            {"type": "input_text", "text": "last"},
        ]


async def test_error_status_survives_corrupt_image_omission() -> None:
    corrupt = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"x" * 9000).decode("ascii")
    queued = [
        _screenshot_call("call_err_1"),
        _chat_sse({"role": "assistant", "content": "Saw error state."}),
    ]
    async with _wire(queued, base_url="http://127.0.0.1/v1") as (executor, captured):
        events = await _image_turn(
            executor,
            [{"type": "text", "text": "dialog crashed"}, _PNG, {**_PNG, "data": corrupt}],
            model=_GEMINI,
            is_error=True,
        )
        completions = [ev for ev in events if isinstance(ev, ToolCallComplete)]
        assert len(completions) == 1
        assert completions[0].status == ToolCallStatus.ERROR
        assert completions[0].error == "dialog crashed"
        assert completions[0].metadata == {"call_id": "call_err_1"}

        second_messages = captured[1]["messages"]
        tool_msg = next(msg for msg in second_messages if msg["role"] == "tool")
        assert tool_msg["tool_call_id"] == "call_err_1"
        assert tool_msg["content"] == (
            "Error:\ndialog crashed\n[image/png image omitted: invalid or oversized image payload]"
        )
        assert corrupt[:64] not in json.dumps(second_messages)

        user_image_msg = second_messages[-1]
        assert user_image_msg["role"] == "user"
        assert user_image_msg["content"] == [
            {
                "type": "text",
                "text": "[Error image returned by tool browser_take_screenshot (call_err_1)]",
            },
            {
                "type": "image_url",
                "image_url": {
                    "url": f"data:image/png;base64,{_TINY_PNG_BASE64}",
                    "detail": "auto",
                },
            },
        ]


@pytest.mark.parametrize("enabled", ["", _GEMINI])
async def test_unlisted_turn_model_keeps_text_only_tool_output(enabled: str) -> None:
    queued = [
        _screenshot_call("call_glm_1"),
        _chat_sse({"role": "assistant", "content": "Using saved path fallback."}),
    ]
    async with _wire(queued, enabled=enabled) as (executor, captured):
        await _image_turn(
            executor,
            [{"type": "text", "text": "Saved screenshot metadata"}, _PNG],
            model="system.ai.glm-5-3",
        )
        second_messages = captured[1]["messages"]
        assert [msg["role"] for msg in second_messages] == [
            "system",
            "user",
            "assistant",
            "tool",
        ]
        assert second_messages[3] == {
            "role": "tool",
            "tool_call_id": "call_glm_1",
            "content": (
                "Saved screenshot metadata\n[image/png image omitted: image input not enabled]"
            ),
        }
        assert "image_url" not in json.dumps(second_messages)
        assert _TINY_PNG_BASE64[:24] not in json.dumps(second_messages)
