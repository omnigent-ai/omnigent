"""Wire-boundary regression tests for MCP image tool results on openai-agents."""

from __future__ import annotations

import asyncio
import base64
import json
import os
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


def _chat_sse(*deltas: dict[str, Any], finish_reason: str = "stop") -> httpx.Response:
    frames: list[str] = []
    for delta in deltas:
        chunk = {
            "id": "chatcmpl_1",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "system.ai.gemini-4-neon",
            "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
        }
        frames.append(f"data: {json.dumps(chunk)}\n\n")
    done_chunk = {
        "id": "chatcmpl_1",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "system.ai.gemini-4-neon",
        "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}],
    }
    frames.append(f"data: {json.dumps(done_chunk)}\n\ndata: [DONE]\n\n")
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        content="".join(frames).encode("utf-8"),
    )


def _responses_sse(items: list[Any], *, model: str = "gpt-5.4") -> httpx.Response:
    base = Response(
        id="resp_1",
        created_at=0.0,
        model=model,
        object="response",
        output=[],
        parallel_tool_calls=True,
        tool_choice="auto",
        tools=[],
    )
    events: list[Any] = [
        ResponseCreatedEvent(response=base, sequence_number=0, type="response.created")
    ]
    seq = 1
    for idx, item in enumerate(items):
        events.append(
            ResponseOutputItemAddedEvent(
                item=item,
                output_index=idx,
                sequence_number=seq,
                type="response.output_item.added",
            )
        )
        seq += 1
        events.append(
            ResponseOutputItemDoneEvent(
                item=item,
                output_index=idx,
                sequence_number=seq,
                type="response.output_item.done",
            )
        )
        seq += 1
    events.append(
        ResponseCompletedEvent(
            response=base.model_copy(update={"output": items, "status": "completed"}),
            sequence_number=seq,
            type="response.completed",
        )
    )
    body = "".join(f"event: {ev.type}\ndata: {ev.model_dump_json()}\n\n" for ev in events)
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        content=body.encode("utf-8"),
    )


def _make_mock_openai_client(
    responses: list[httpx.Response],
    captured: list[dict[str, Any]],
    *,
    base_url: str,
) -> tuple[AsyncOpenAI, httpx.AsyncClient]:
    queue = list(responses)

    async def _handler(request: httpx.Request) -> httpx.Response:
        captured.append(
            {
                "path": request.url.path,
                "body": json.loads(request.content.decode("utf-8")),
            }
        )
        assert queue, f"unexpected extra model request #{len(captured)} to {request.url.path}"
        return queue.pop(0)

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    client = AsyncOpenAI(
        api_key="test-key",
        base_url=base_url,
        max_retries=0,
        http_client=http_client,
    )
    return client, http_client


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


def _spawn_executor(
    client: AsyncOpenAI,
    model: str,
    enabled: str = "gpt-5.4, system.ai.gemini-4-neon",
) -> OpenAIAgentsSDKExecutor:
    """Pass the host setting through both subprocess environments and the real factory."""
    from omnigent.cli import _build_host_daemon_env
    from omnigent.host.connect import _build_runner_env
    from omnigent.inner.openai_agents_sdk_harness import _build_openai_agents_sdk_executor
    from omnigent.runtime.harnesses.process_manager import _build_harness_spawn_env

    key = "HARNESS_OPENAI_AGENTS_IMAGE_TOOL_MODELS"
    with patch.dict(os.environ, {key: enabled} if enabled else {}, clear=True):
        daemon = _build_host_daemon_env(server_url=None)
    runner = _build_runner_env(
        daemon,
        server_url="http://localhost",
        runner_id="runner-test",
        binding_token="test",
        workspace="/tmp",
        parent_pid=1,
    )
    with patch.dict(os.environ, runner, clear=True):
        harness = _build_harness_spawn_env({"HARNESS_OPENAI_AGENTS_MODEL": model})
    with (
        patch.dict(os.environ, harness, clear=True),
        patch(
            "omnigent.inner.openai_agents_sdk_executor._get_openai_async_client",
            return_value=client,
        ),
    ):
        return _build_openai_agents_sdk_executor()


def test_chat_completions_wire_delivers_mcp_image_via_followup_user_message() -> None:
    """Chat-completions wire keeps tool outputs contiguous/text-only and appends user image."""

    async def _scenario() -> None:
        captured: list[dict[str, Any]] = []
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
        client, http_client = _make_mock_openai_client(
            queued,
            captured,
            base_url="http://127.0.0.1/ai-gateway/mlflow/v1",
        )
        try:
            executor = _spawn_executor(client, "system.ai.gemini-4-neon")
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
            events1 = await _collect_turn(
                executor, turn1_messages, model="system.ai.gemini-4-neon"
            )
            completions = [ev for ev in events1 if isinstance(ev, ToolCallComplete)]
            assert len(completions) == 2
            assert all(ev.status == ToolCallStatus.SUCCESS for ev in completions)
            shot_call_id = completions[0].metadata["call_id"]
            dom_call_id = completions[1].metadata["call_id"]
            assert shot_call_id.startswith("call_") and dom_call_id.startswith("call_")
            assert shot_call_id != dom_call_id
            assert any(
                isinstance(ev, TurnComplete) and "ALERT 4815" in ev.response for ev in events1
            )

            assert len(captured) == 2
            second_messages = captured[1]["body"]["messages"]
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

            # Turn 2: verify persisted session history keeps synthetic image user message
            # immediately after tool messages and before Turn 1's assistant answer.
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
            turn2_wire_messages = captured[2]["body"]["messages"]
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
            assert turn2_wire_messages[6]["content"] == "Banner says ALERT 4815."
            assert turn2_wire_messages[7]["content"] == "What colors were used?"
        finally:
            await http_client.aclose()

    asyncio.run(_scenario())


def test_responses_api_wire_delivers_ordered_mcp_image_parts_in_function_call_output() -> None:
    """Responses API wire unwraps MCP image envelopes directly inside function_call_output."""

    async def _scenario() -> None:
        captured: list[dict[str, Any]] = []
        queued = [
            _responses_sse(
                [
                    ResponseFunctionToolCall(
                        id="fc_1",
                        call_id="call_resp_img_1",
                        name="browser_take_screenshot",
                        arguments="{}",
                        type="function_call",
                        status="completed",
                    )
                ]
            ),
            _responses_sse(
                [
                    ResponseOutputMessage(
                        id="msg_1",
                        content=[
                            ResponseOutputText(
                                annotations=[],
                                text="Verified two charts.",
                                type="output_text",
                            )
                        ],
                        role="assistant",
                        status="completed",
                        type="message",
                    )
                ]
            ),
        ]
        client, http_client = _make_mock_openai_client(
            queued,
            captured,
            base_url="http://127.0.0.1/v1",
        )
        try:
            executor = _spawn_executor(client, "gpt-5.4")

            async def _tool_exec(_name: str, _args: dict[str, Any]) -> dict[str, Any]:
                return json.loads(
                    encode_mcp_image_result(
                        [
                            {"type": "text", "text": "first"},
                            {"type": "image", "data": _TINY_PNG_BASE64, "mimeType": "image/png"},
                            {"type": "text", "text": "between"},
                            {
                                "type": "image",
                                "data": _TINY_JPEG_BASE64,
                                "mimeType": "image/jpeg",
                            },
                            {"type": "text", "text": "last"},
                        ],
                        is_error=False,
                    )
                )

            executor._tool_executor = _tool_exec
            events = await _collect_turn(
                executor,
                [{"role": "user", "content": "Inspect charts.", "session_id": "sess_resp_wire_1"}],
                model="gpt-5.4",
            )
            completions = [ev for ev in events if isinstance(ev, ToolCallComplete)]
            assert len(completions) == 1
            assert completions[0].status == ToolCallStatus.SUCCESS
            assert completions[0].metadata == {"call_id": "call_resp_img_1"}

            assert len(captured) == 2
            wire_input = captured[1]["body"]["input"]
            tool_outputs = [
                item for item in wire_input if item.get("type") == "function_call_output"
            ]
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
        finally:
            await http_client.aclose()

    asyncio.run(_scenario())


def test_errored_and_guarded_image_envelopes_preserve_error_status_and_bounds() -> None:
    """isError=True classifies as ERROR and prefixes Error:, while invalid huge images collapse."""

    async def _scenario() -> None:
        captured: list[dict[str, Any]] = []
        oversized_invalid_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"x" * 9000).decode(
            "ascii"
        )
        queued = [
            _chat_sse(
                {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_err_1",
                            "type": "function",
                            "function": {"name": "browser_take_screenshot", "arguments": "{}"},
                        }
                    ]
                },
                finish_reason="tool_calls",
            ),
            _chat_sse({"role": "assistant", "content": "Saw error state."}),
        ]
        client, http_client = _make_mock_openai_client(
            queued,
            captured,
            base_url="http://127.0.0.1/v1",
        )
        try:
            executor = _spawn_executor(client, "system.ai.gemini-4-neon")

            async def _tool_exec(_name: str, _args: dict[str, Any]) -> dict[str, Any]:
                return json.loads(
                    encode_mcp_image_result(
                        [
                            {"type": "text", "text": "dialog crashed"},
                            {"type": "image", "data": _TINY_PNG_BASE64, "mimeType": "image/png"},
                            {
                                "type": "image",
                                "data": oversized_invalid_b64,
                                "mimeType": "image/png",
                            },
                        ],
                        is_error=True,
                    )
                )

            executor._tool_executor = _tool_exec
            events = await _collect_turn(
                executor,
                [{"role": "user", "content": "Check crash.", "session_id": "sess_err_wire_1"}],
                model="system.ai.gemini-4-neon",
            )
            completions = [ev for ev in events if isinstance(ev, ToolCallComplete)]
            assert len(completions) == 1
            assert completions[0].status == ToolCallStatus.ERROR
            assert completions[0].error == "dialog crashed"
            assert completions[0].metadata == {"call_id": "call_err_1"}

            second_messages = captured[1]["body"]["messages"]
            tool_msg = next(msg for msg in second_messages if msg["role"] == "tool")
            assert tool_msg["tool_call_id"] == "call_err_1"
            assert tool_msg["content"] == (
                "Error:\ndialog crashed\n"
                "[image/png image omitted: invalid or oversized image payload]"
            )
            assert oversized_invalid_b64[:64] not in json.dumps(second_messages)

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
        finally:
            await http_client.aclose()

    asyncio.run(_scenario())


@pytest.mark.parametrize("enabled", ["", "system.ai.gemini-4-neon"])
def test_unlisted_turn_model_keeps_text_only_tool_output(
    enabled: str,
) -> None:
    """An override must not inherit the configured model's image support."""

    async def _scenario() -> None:
        captured: list[dict[str, Any]] = []
        queued = [
            _chat_sse(
                {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_glm_1",
                            "type": "function",
                            "function": {"name": "browser_take_screenshot", "arguments": "{}"},
                        }
                    ]
                },
                finish_reason="tool_calls",
            ),
            _chat_sse({"role": "assistant", "content": "Using saved path fallback."}),
        ]
        client, http_client = _make_mock_openai_client(
            queued,
            captured,
            base_url="http://127.0.0.1/ai-gateway/mlflow/v1",
        )
        try:
            executor = _spawn_executor(client, "system.ai.gemini-4-neon", enabled)

            async def _tool_exec(_name: str, _args: dict[str, Any]) -> dict[str, Any]:
                return json.loads(
                    encode_mcp_image_result(
                        [
                            {"type": "text", "text": "Saved screenshot metadata"},
                            {"type": "image", "data": _TINY_PNG_BASE64, "mimeType": "image/png"},
                        ],
                        is_error=False,
                    )
                )

            executor._tool_executor = _tool_exec
            await _collect_turn(
                executor,
                [{"role": "user", "content": "Capture page.", "session_id": "sess_glm_wire_1"}],
                model="system.ai.glm-5-3",
            )
            second_messages = captured[1]["body"]["messages"]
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
        finally:
            await http_client.aclose()

    asyncio.run(_scenario())
