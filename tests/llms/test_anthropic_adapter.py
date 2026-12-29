"""Tests for llms.adapters.anthropic — translation logic."""

import asyncio
import base64
import json
import logging

import httpx
import pytest

from omnigent.llms._responses_to_chat import chat_stream_to_response_events
from omnigent.llms.adapters.anthropic import (
    _anthropic_to_chat,
    _chat_to_anthropic,
    _clear_model_metadata_cache,
    _convert_assistant_message,
    _convert_tool_choice,
    _convert_tools,
    _get_anthropic_model_metadata,
    _stream_request,
    _stream_to_chat_chunks,
    _translate_part_to_anthropic,
)
from omnigent.llms.errors import ContextWindowExceededError, PermanentLLMError
from omnigent.llms.types import FunctionCallOutput, ResponseCompletedEvent
from omnigent.models.model_metadata import (
    ModelMetadata,
    ModelReasoningMetadata,
    ModelReasoningMode,
)
from omnigent.runtime.llm_retry import classify_llm_error


@pytest.fixture(autouse=True)
def _fresh_model_metadata_cache() -> None:
    _clear_model_metadata_cache()


def test_system_messages_extracted() -> None:
    messages = [
        {"role": "system", "content": "Be helpful."},
        {"role": "user", "content": "Hi"},
    ]
    payload = _chat_to_anthropic(messages, "claude-test", None, {})
    assert payload["system"] == "Be helpful."
    assert len(payload["messages"]) == 1
    assert payload["messages"][0]["role"] == "user"


def test_multiple_system_messages_joined() -> None:
    messages = [
        {"role": "system", "content": "Be helpful."},
        {"role": "system", "content": "Be concise."},
        {"role": "user", "content": "Hi"},
    ]
    payload = _chat_to_anthropic(messages, "claude-test", None, {})
    assert payload["system"] == "Be helpful.\nBe concise."


def test_assistant_tool_calls_converted() -> None:
    messages = [
        {"role": "user", "content": "Weather?"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {
                        "name": "get_weather",
                        "arguments": '{"city": "London"}',
                    },
                }
            ],
        },
    ]
    payload = _chat_to_anthropic(messages, "claude-test", None, {})
    assistant_msg = payload["messages"][1]
    assert assistant_msg["role"] == "assistant"
    assert assistant_msg["content"][0]["type"] == "tool_use"
    assert assistant_msg["content"][0]["id"] == "call_1"
    assert assistant_msg["content"][0]["input"] == {"city": "London"}


def test_tool_messages_converted_to_tool_result() -> None:
    messages = [
        {
            "role": "tool",
            "tool_call_id": "call_1",
            "content": "Sunny, 22C",
        }
    ]
    payload = _chat_to_anthropic(messages, "claude-test", None, {})
    msg = payload["messages"][0]
    assert msg["role"] == "user"
    assert msg["content"][0]["type"] == "tool_result"
    assert msg["content"][0]["tool_use_id"] == "call_1"


def test_temperature_halved() -> None:
    messages = [{"role": "user", "content": "Hi"}]
    payload = _chat_to_anthropic(messages, "claude-test", None, {"temperature": 1.0})
    assert payload["temperature"] == 0.5


def test_default_max_tokens() -> None:
    messages = [{"role": "user", "content": "Hi"}]
    payload = _chat_to_anthropic(messages, "claude-test", None, {})
    assert payload["max_tokens"] == 16384


def test_tools_converted() -> None:
    tools = [
        {
            "type": "function",
            "function": {
                "name": "get_weather",
                "description": "Get weather",
                "parameters": {"type": "object", "properties": {}},
            },
        }
    ]
    result = _convert_tools(tools)
    assert len(result) == 1
    assert result[0] == {
        "name": "get_weather",
        "description": "Get weather",
        "input_schema": {"type": "object", "properties": {}},
    }


@pytest.mark.parametrize(
    ("openai_choice", "expected"),
    [
        ("none", {"type": "none"}),
        ("auto", {"type": "auto"}),
        ("required", {"type": "any"}),
        (
            {"type": "function", "function": {"name": "foo"}},
            {"type": "tool", "name": "foo"},
        ),
    ],
)
def test_tool_choice_mapping(
    openai_choice: str | dict,
    expected: dict,
) -> None:
    assert _convert_tool_choice(openai_choice) == expected


def test_anthropic_text_response_to_chat() -> None:
    resp = {
        "id": "msg_123",
        "model": "claude-test",
        "content": [{"type": "text", "text": "Hello!"}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 10, "output_tokens": 5},
    }
    chat = _anthropic_to_chat(resp)
    assert chat["model"] == "claude-test"
    assert chat["choices"][0]["message"]["content"] == "Hello!"
    assert chat["choices"][0]["finish_reason"] == "stop"
    assert chat["usage"]["prompt_tokens"] == 10
    assert chat["usage"]["completion_tokens"] == 5
    assert chat["usage"]["total_tokens"] == 15


def test_anthropic_zero_usage_total_is_zero_not_none() -> None:
    """A genuine zero token total stays ``0``, not ``None``.

    The non-streaming usage builder used ``(a or 0) + (b or 0) or None``, whose
    precedence collapses a real ``0`` total to ``None`` — yielding an
    inconsistent ``prompt=0, completion=0, total=None`` and disagreeing with the
    streaming path, which reports ``input + output`` directly.

    Regression guard: pre-fix ``total_tokens`` is ``None`` here.
    """
    resp = {
        "id": "msg_0",
        "model": "claude-test",
        "content": [{"type": "text", "text": ""}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 0, "output_tokens": 0},
    }
    chat = _anthropic_to_chat(resp)
    assert chat["usage"]["prompt_tokens"] == 0
    assert chat["usage"]["completion_tokens"] == 0
    assert chat["usage"]["total_tokens"] == 0, (
        f"total_tokens is {chat['usage']['total_tokens']!r}, expected 0 — a real "
        "zero total must not collapse to None."
    )


def test_anthropic_missing_usage_counts_are_treated_as_zero() -> None:
    """Missing non-streaming usage counts normalize to zero."""
    resp = {
        "id": "msg_missing_usage",
        "model": "claude-test",
        "content": [{"type": "text", "text": ""}],
        "stop_reason": "end_turn",
        "usage": {},
    }

    chat = _anthropic_to_chat(resp)

    assert chat["usage"] == {
        "prompt_tokens": None,
        "completion_tokens": None,
        "total_tokens": 0,
    }


def test_anthropic_tool_use_response_to_chat() -> None:
    resp = {
        "id": "msg_456",
        "model": "claude-test",
        "content": [
            {
                "type": "tool_use",
                "id": "tu_1",
                "name": "get_weather",
                "input": {"city": "London"},
            }
        ],
        "stop_reason": "tool_use",
        "usage": {"input_tokens": 10, "output_tokens": 20},
    }
    chat = _anthropic_to_chat(resp)
    tool_calls = chat["choices"][0]["message"]["tool_calls"]
    assert len(tool_calls) == 1
    assert tool_calls[0]["id"] == "tu_1"
    assert tool_calls[0]["function"]["name"] == "get_weather"
    assert json.loads(tool_calls[0]["function"]["arguments"]) == {"city": "London"}
    assert chat["choices"][0]["finish_reason"] == "tool_calls"


def test_anthropic_max_tokens_stop_reason() -> None:
    resp = {
        "id": "msg_789",
        "model": "claude-test",
        "content": [{"type": "text", "text": "Truncat"}],
        "stop_reason": "max_tokens",
        "usage": {"input_tokens": 5, "output_tokens": 100},
    }
    chat = _anthropic_to_chat(resp)
    assert chat["choices"][0]["finish_reason"] == "length"


# ── Multimodal content translation ──────────────────────


def test_user_message_with_image_data_uri() -> None:
    """
    User message with image_url data URI translates to Anthropic
    base64 image source.
    """
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Describe this"},
                {
                    "type": "image_url",
                    "image_url": {"url": "data:image/png;base64,abc123"},
                },
            ],
        },
    ]
    payload = _chat_to_anthropic(messages, "claude-test", None, {})
    content = payload["messages"][0]["content"]
    # Two blocks: text + image.
    assert len(content) == 2
    assert content[0] == {"type": "text", "text": "Describe this"}
    assert content[1] == {
        "type": "image",
        "source": {
            "type": "base64",
            "media_type": "image/png",
            "data": "abc123",
        },
    }


def test_user_message_with_external_url() -> None:
    """
    External image URL translates to Anthropic URL source type.
    """
    part = {
        "type": "image_url",
        "image_url": {"url": "https://example.com/photo.png"},
    }
    result = _translate_part_to_anthropic(part)
    assert result == {
        "type": "image",
        "source": {"type": "url", "url": "https://example.com/photo.png"},
    }


def test_user_message_with_file_data() -> None:
    """
    input_file with file_data translates to Anthropic document type.
    """
    part = {
        "type": "input_file",
        "file_data": "data:application/pdf;base64,JVBERi0xLjQK",
    }
    result = _translate_part_to_anthropic(part)
    assert result == {
        "type": "document",
        "source": {
            "type": "base64",
            "media_type": "application/pdf",
            "data": "JVBERi0xLjQK",
        },
    }


def test_user_message_with_file_data_text_markdown() -> None:
    """
    input_file with a text/markdown MIME uses Anthropic's "text" source
    type (decoded UTF-8 string), not "base64".

    Anthropic's document block only accepts application/pdf for the
    base64 source type; all other text-like files must use source.type
    "text" with the decoded content.  Sending text/markdown as base64
    triggers a 400: "Input should be 'application/pdf'".
    """
    md_content = "# Hello\nThis is **markdown**."
    encoded = base64.b64encode(md_content.encode()).decode()
    part = {
        "type": "input_file",
        "file_data": f"data:text/markdown;base64,{encoded}",
    }
    result = _translate_part_to_anthropic(part)
    assert result == {
        "type": "document",
        "source": {
            "type": "text",
            "media_type": "text/plain",
            "data": md_content,
        },
    }


def test_string_user_content_passes_through() -> None:
    """
    String user content passes through unchanged — no translation
    needed for text-only messages.
    """
    messages = [{"role": "user", "content": "Hello"}]
    payload = _chat_to_anthropic(messages, "claude-test", None, {})
    # String content passed through as-is.
    assert payload["messages"][0]["content"] == "Hello"


# ── Header building ──────────────────────────────────────


def test_build_headers_with_api_key() -> None:
    """API key is set in the x-api-key header."""
    from omnigent.llms.adapters.anthropic import _build_headers

    headers = _build_headers(api_key_override="sk-test-123")
    assert headers["x-api-key"] == "sk-test-123"
    assert headers["anthropic-version"] == "2023-06-01"
    assert headers["Content-Type"] == "application/json"


def test_build_headers_raises_without_api_key() -> None:
    """Missing API key raises OmnigentError."""
    from omnigent.errors import OmnigentError
    from omnigent.llms.adapters.anthropic import _build_headers

    with pytest.raises(OmnigentError, match="api_key"):
        _build_headers(api_key_override=None)


# ── Reasoning effort ─────────────────────────────────────


def test_effort_to_budget_low() -> None:
    from omnigent.llms.adapters.anthropic import _effort_to_budget

    assert _effort_to_budget("low", 16384) == 1024


def test_effort_to_budget_medium() -> None:
    from omnigent.llms.adapters.anthropic import _effort_to_budget

    assert _effort_to_budget("medium", 16384) == 4096


def test_effort_to_budget_high() -> None:
    from omnigent.llms.adapters.anthropic import _effort_to_budget

    assert _effort_to_budget("high", 16384) == 8192


def test_effort_to_budget_low_clamped_to_max_tokens() -> None:
    """When max_tokens is less than the effort's budget, clamp to max_tokens."""
    from omnigent.llms.adapters.anthropic import _effort_to_budget

    assert _effort_to_budget("low", 512) == 512


def test_reasoning_effort_adds_thinking_to_payload() -> None:
    """Unknown model metadata preserves fixed-budget thinking."""
    messages = [{"role": "user", "content": "Hi"}]
    payload = _chat_to_anthropic(
        messages,
        "claude-test",
        None,
        {"reasoning_effort": "high", "temperature": 0.4, "top_p": 0.9},
    )
    assert payload["thinking"]["type"] == "enabled"
    assert payload["thinking"]["budget_tokens"] == 8192
    assert "temperature" not in payload
    assert "top_p" not in payload


def test_adaptive_reasoning_uses_effort_and_removes_sampling_controls() -> None:
    """Live adaptive metadata selects the modern Anthropic payload."""
    metadata = ModelMetadata(
        reasoning=ModelReasoningMetadata(
            modes=frozenset({ModelReasoningMode.ADAPTIVE}),
            efforts=frozenset({"low", "medium", "high", "xhigh", "max"}),
        )
    )

    payload = _chat_to_anthropic(
        [{"role": "user", "content": "Hi"}],
        "claude-opus-4-8",
        None,
        {"reasoning_effort": "high", "temperature": 0.4, "top_p": 0.9},
        model_metadata=metadata,
    )

    assert payload["thinking"] == {"type": "adaptive"}
    assert payload["output_config"] == {"effort": "high"}
    assert "temperature" not in payload
    assert "top_p" not in payload


def test_fixed_budget_metadata_keeps_budget_tokens() -> None:
    """Extended-thinking-only models retain the legacy budget payload."""
    metadata = ModelMetadata(
        reasoning=ModelReasoningMetadata(
            modes=frozenset({ModelReasoningMode.FIXED_BUDGET}),
        )
    )

    payload = _chat_to_anthropic(
        [{"role": "user", "content": "Hi"}],
        "claude-haiku-4-5",
        None,
        {"reasoning_effort": "medium", "temperature": 0.4, "top_p": 0.9},
        model_metadata=metadata,
    )

    assert payload["thinking"] == {"type": "enabled", "budget_tokens": 4096}
    assert "output_config" not in payload
    assert "temperature" not in payload
    assert "top_p" not in payload


def test_adaptive_reasoning_rejects_unsupported_model_effort() -> None:
    """The live model effort ladder narrows generic Anthropic validation."""
    metadata = ModelMetadata(
        reasoning=ModelReasoningMetadata(
            modes=frozenset({ModelReasoningMode.ADAPTIVE}),
            efforts=frozenset({"low", "medium", "high", "max"}),
        )
    )

    with pytest.raises(PermanentLLMError, match=r"xhigh.*not supported"):
        _chat_to_anthropic(
            [{"role": "user", "content": "Hi"}],
            "claude-sonnet-4-6",
            None,
            {"reasoning_effort": "xhigh"},
            model_metadata=metadata,
        )


@pytest.mark.asyncio
async def test_model_metadata_lookup_uses_models_api_and_caches() -> None:
    """Per-model capability metadata is fetched once per cache window."""
    requests_seen: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append(request)
        return httpx.Response(
            200,
            json={
                "id": "claude-opus-4-8",
                "max_input_tokens": 1_000_000,
                "capabilities": {
                    "thinking": {
                        "supported": True,
                        "types": {
                            "enabled": {"supported": False},
                            "adaptive": {"supported": True},
                        },
                    },
                    "effort": {
                        "supported": True,
                        "low": {"supported": True},
                        "high": {"supported": True},
                    },
                },
            },
        )

    transport = httpx.MockTransport(_handler)
    headers = {"x-api-key": "sk-test", "anthropic-version": "2023-06-01"}
    first = await _get_anthropic_model_metadata(
        headers,
        "https://api.anthropic.com/v1",
        "claude-opus-4-8",
        transport=transport,
    )
    second = await _get_anthropic_model_metadata(
        headers,
        "https://api.anthropic.com/v1",
        "claude-opus-4-8",
        transport=transport,
    )

    assert len(requests_seen) == 1
    assert str(requests_seen[0].url) == ("https://api.anthropic.com/v1/models/claude-opus-4-8")
    assert first == second
    assert first is not None
    assert first.reasoning is not None
    assert first.reasoning.modes == frozenset({ModelReasoningMode.ADAPTIVE})
    assert first.reasoning.efforts == frozenset({"low", "high"})
    assert first.context_window == 1_000_000


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider_base", "models_url"),
    [
        (
            "https://gateway.example.com/anthropic/v4",
            "https://gateway.example.com/anthropic/v4/models",
        ),
        ("https://gateway.example.com/v4/", "https://gateway.example.com/v4/models"),
        ("https://gateway.example.com/v10", "https://gateway.example.com/v10/models"),
        ("https://gateway.example.com/v1beta", "https://gateway.example.com/v1beta/v1/models"),
        ("https://gateway.example.com/v4/proxy", "https://gateway.example.com/v4/proxy/v1/models"),
        ("https://gateway.example.com/v٤", "https://gateway.example.com/v%D9%A4/v1/models"),
        ("https://v4", "https://v4/v1/models"),
    ],
)
async def test_model_metadata_lookup_keeps_a_versioned_base(
    provider_base: str, models_url: str
) -> None:
    """Only a final ASCII version path segment suppresses the default ``/v1``."""
    requests_seen: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append(request)
        if str(request.url) != f"{models_url}/claude-opus-4-8":
            return httpx.Response(404, json={"error": {"type": "not_found_error"}})
        return httpx.Response(200, json={"id": "claude-opus-4-8", "max_input_tokens": 200_000})

    metadata = await _get_anthropic_model_metadata(
        {"x-api-key": "test-key", "anthropic-version": "2023-06-01"},
        provider_base,
        "claude-opus-4-8",
        transport=httpx.MockTransport(_handler),
    )

    assert [str(request.url) for request in requests_seen] == [f"{models_url}/claude-opus-4-8"]
    assert metadata is not None
    assert metadata.context_window == 200_000


@pytest.mark.asyncio
async def test_model_metadata_lookup_does_not_cache_failures(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A transient lookup failure is retried on the next request."""
    requests_seen = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal requests_seen
        requests_seen += 1
        if requests_seen == 1:
            return httpx.Response(503)
        return httpx.Response(200, json={"id": "claude-opus-4-8"})

    transport = httpx.MockTransport(_handler)
    headers = {"x-api-key": "sk-test", "anthropic-version": "2023-06-01"}

    with caplog.at_level(logging.WARNING, logger="omnigent.llms.adapters.anthropic"):
        first = await _get_anthropic_model_metadata(
            headers,
            "https://api.anthropic.com/v1",
            "claude-opus-4-8",
            transport=transport,
        )
    second = await _get_anthropic_model_metadata(
        headers,
        "https://api.anthropic.com/v1",
        "claude-opus-4-8",
        transport=transport,
    )

    assert first is None
    assert second is not None
    assert requests_seen == 2
    assert "fixed-budget fallback may be unsupported" in caplog.text


@pytest.mark.asyncio
async def test_model_metadata_lookup_deduplicates_concurrent_fetches() -> None:
    """Concurrent cold lookups share one Models API request."""
    requests_seen = 0

    async def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal requests_seen
        requests_seen += 1
        await asyncio.sleep(0)
        return httpx.Response(200, json={"id": "claude-opus-4-8"})

    transport = httpx.MockTransport(_handler)
    headers = {"x-api-key": "sk-test", "anthropic-version": "2023-06-01"}

    first, second = await asyncio.gather(
        _get_anthropic_model_metadata(
            headers,
            "https://api.anthropic.com/v1",
            "claude-opus-4-8",
            transport=transport,
        ),
        _get_anthropic_model_metadata(
            headers,
            "https://api.anthropic.com/v1",
            "claude-opus-4-8",
            transport=transport,
        ),
    )

    assert first == second
    assert first is not None
    assert requests_seen == 1


# ── Stop sequences ───────────────────────────────────────


def test_stop_string_wrapped_in_list() -> None:
    """A single stop string is wrapped in a list."""
    messages = [{"role": "user", "content": "Hi"}]
    payload = _chat_to_anthropic(messages, "claude-test", None, {"stop": "END"})
    assert payload["stop_sequences"] == ["END"]


def test_stop_list_passed_through() -> None:
    """A list of stop sequences passes through unchanged."""
    messages = [{"role": "user", "content": "Hi"}]
    payload = _chat_to_anthropic(messages, "claude-test", None, {"stop": ["END", "STOP"]})
    assert payload["stop_sequences"] == ["END", "STOP"]


# ── Streaming SSE parsing ────────────────────────────────


@pytest.mark.asyncio
async def test_stream_to_chat_chunks_text_delta() -> None:
    """Text deltas in the SSE stream produce Chat Completions chunks."""
    from omnigent.llms.adapters.anthropic import _stream_to_chat_chunks

    lines = [
        "data: "
        + '{"type": "message_start", "message": {"id": "msg_1",'
        + ' "model": "claude-test",'
        + ' "usage": {"input_tokens": 10}}}',
        'data: {"type": "content_block_start", "content_block": {"type": "text"}}',
        'data: {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Hello"}}',
        'data: {"type": "content_block_delta", "delta": {"type": "text_delta", "text": " world"}}',
        "data: "
        + '{"type": "message_delta",'
        + ' "delta": {"stop_reason": "end_turn"},'
        + ' "usage": {"output_tokens": 5}}',
    ]

    async def _aiter():
        for line in lines:
            yield line

    chunks = [c async for c in _stream_to_chat_chunks(_aiter())]
    # Two text delta chunks + one final chunk with usage
    text_chunks = [c for c in chunks if c["choices"][0]["delta"].get("content")]
    assert len(text_chunks) == 2
    assert text_chunks[0]["choices"][0]["delta"]["content"] == "Hello"
    assert text_chunks[1]["choices"][0]["delta"]["content"] == " world"

    # Final chunk has usage
    final = chunks[-1]
    assert final["usage"]["prompt_tokens"] == 10
    assert final["usage"]["completion_tokens"] == 5


@pytest.mark.asyncio
async def test_stream_to_chat_chunks_tool_use() -> None:
    """Tool use blocks in the SSE stream produce tool_calls in chunks."""
    from omnigent.llms.adapters.anthropic import _stream_to_chat_chunks

    lines = [
        "data: "
        + '{"type": "message_start", "message": {"id": "msg_2",'
        + ' "model": "claude-test",'
        + ' "usage": {"input_tokens": 5}}}',
        "data: "
        + '{"type": "content_block_start",'
        + ' "content_block": {"type": "tool_use",'
        + ' "id": "tu_1", "name": "get_weather"}}',
        "data: "
        + '{"type": "content_block_delta",'
        + ' "delta": {"type": "input_json_delta",'
        + ' "partial_json": "{\\"city\\":"}}',
        "data: "
        + '{"type": "content_block_delta",'
        + ' "delta": {"type": "input_json_delta",'
        + ' "partial_json": "\\"London\\"}"}}',
        "data: "
        + '{"type": "message_delta",'
        + ' "delta": {"stop_reason": "tool_use"},'
        + ' "usage": {"output_tokens": 10}}',
    ]

    async def _aiter():
        for line in lines:
            yield line

    chunks = [c async for c in _stream_to_chat_chunks(_aiter())]
    # First chunk: tool_call start with id and name
    tool_start = chunks[0]
    tc = tool_start["choices"][0]["delta"]["tool_calls"][0]
    assert tc["id"] == "tu_1"
    assert tc["function"]["name"] == "get_weather"


@pytest.mark.parametrize(
    "middle_events",
    [
        pytest.param(
            ['data: {"type": "content_block_stop", "index": 0}'],
            id="no-input-delta",
        ),
        pytest.param(
            [
                'data: {"type": "content_block_delta", "index": 0,'
                ' "delta": {"type": "input_json_delta", "partial_json": ""}}',
                'data: {"type": "content_block_stop", "index": 0}',
            ],
            id="empty-input-delta",
        ),
        pytest.param([], id="no-content-block-stop"),
    ],
)
@pytest.mark.asyncio
async def test_stream_to_chat_chunks_zero_argument_tool_gets_empty_object(
    middle_events: list[str],
) -> None:
    """Zero-argument streamed tool calls emit {} so next-turn replay succeeds."""
    lines = [
        'data: {"type": "message_start", "message": {"id": "msg_zero",'
        ' "model": "claude-test", "usage": {"input_tokens": 5}}}',
        'data: {"type": "content_block_start", "index": 0,'
        ' "content_block": {"type": "tool_use", "id": "tu_now",'
        ' "name": "current_time", "input": {}}}',
        *middle_events,
        'data: {"type": "message_delta", "delta": {"stop_reason": "tool_use"},'
        ' "usage": {"output_tokens": 4}}',
    ]

    async def _aiter():
        for line in lines:
            yield line

    events = [
        event
        async for event in chat_stream_to_response_events(
            _stream_to_chat_chunks(_aiter()),
            model="claude-test",
        )
    ]
    completed = events[-1]
    assert isinstance(completed, ResponseCompletedEvent)
    tool_calls = [
        output for output in completed.response.output if isinstance(output, FunctionCallOutput)
    ]
    assert [(call.call_id, call.name, call.arguments) for call in tool_calls] == [
        ("tu_now", "current_time", "{}")
    ]
    replayed = _convert_assistant_message(
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": tool_calls[0].call_id,
                    "type": "function",
                    "function": {
                        "name": tool_calls[0].name,
                        "arguments": tool_calls[0].arguments,
                    },
                }
            ],
        }
    )
    assert replayed["content"][0]["input"] == {}


@pytest.mark.asyncio
async def test_stream_to_chat_chunks_interleaved_tool_use_routes_by_block_index() -> None:
    """Deltas and stops target the matching tool call when SSE block indices interleave."""
    lines = [
        'data: {"type": "message_start", "message": {"id": "msg_multi",'
        ' "model": "claude-test", "usage": {"input_tokens": 5}}}',
        'data: {"type": "content_block_start", "index": 0,'
        ' "content_block": {"type": "tool_use", "id": "tu_0",'
        ' "name": "get_weather", "input": {}}}',
        'data: {"type": "content_block_start", "index": 1,'
        ' "content_block": {"type": "tool_use", "id": "tu_1",'
        ' "name": "current_time", "input": {}}}',
        'data: {"type": "content_block_delta", "index": 0,'
        ' "delta": {"type": "input_json_delta", "partial_json": "{\\"city\\": \\"London\\"}"}}',
        'data: {"type": "content_block_stop", "index": 0}',
        'data: {"type": "content_block_stop", "index": 1}',
        'data: {"type": "message_delta", "delta": {"stop_reason": "tool_use"},'
        ' "usage": {"output_tokens": 8}}',
    ]

    async def _aiter():
        for line in lines:
            yield line

    events = [
        event
        async for event in chat_stream_to_response_events(
            _stream_to_chat_chunks(_aiter()),
            model="claude-test",
        )
    ]
    completed = events[-1]
    assert isinstance(completed, ResponseCompletedEvent)
    tool_calls = [
        output for output in completed.response.output if isinstance(output, FunctionCallOutput)
    ]
    assert [(call.call_id, call.name, json.loads(call.arguments)) for call in tool_calls] == [
        ("tu_0", "get_weather", {"city": "London"}),
        ("tu_1", "current_time", {}),
    ]


@pytest.mark.asyncio
async def test_stream_skips_non_data_lines() -> None:
    """Non-data lines are silently skipped."""
    from omnigent.llms.adapters.anthropic import _stream_to_chat_chunks

    lines = [
        "event: message_start",
        "data: "
        + '{"type": "message_start", "message":'
        + ' {"id": "msg_3", "model": "claude-test",'
        + ' "usage": {}}}',
        ": comment line",
        "",
        "data: "
        + '{"type": "message_delta",'
        + ' "delta": {"stop_reason": "end_turn"},'
        + ' "usage": {"output_tokens": 1}}',
    ]

    async def _aiter():
        for line in lines:
            yield line

    chunks = [c async for c in _stream_to_chat_chunks(_aiter())]
    # Only the message_delta produces a chunk; message_start only sets metadata
    assert len(chunks) == 1


# ── Tool choice edge case ────────────────────────────────


def test_tool_choice_unknown_falls_back_to_auto() -> None:
    """Unknown tool_choice values fall back to auto."""
    assert _convert_tool_choice("unknown_value") == {"type": "auto"}


# ── Top P passthrough ────────────────────────────────────


def test_top_p_passed_through() -> None:
    messages = [{"role": "user", "content": "Hi"}]
    payload = _chat_to_anthropic(messages, "claude-test", None, {"top_p": 0.9})
    assert payload["top_p"] == 0.9


# ── Non-function tools skipped ───────────────────────────


def test_non_function_tools_skipped() -> None:
    """Non-function tool types are filtered out."""
    tools = [
        {"type": "not_function", "whatever": {}},
        {
            "type": "function",
            "function": {
                "name": "real_fn",
                "parameters": {},
            },
        },
    ]
    result = _convert_tools(tools)
    assert len(result) == 1
    assert result[0]["name"] == "real_fn"


# ── Unrecognized content part passthrough ────────────────


def test_unrecognized_part_passes_through() -> None:
    """Unrecognized content part types pass through as-is."""
    part = {"type": "input_audio", "data": "base64data"}
    result = _translate_part_to_anthropic(part)
    assert result is part


# ── Max completion tokens alias ──────────────────────────


def test_max_completion_tokens_alias() -> None:
    """max_completion_tokens is an alias for max_tokens."""
    messages = [{"role": "user", "content": "Hi"}]
    payload = _chat_to_anthropic(messages, "claude-test", None, {"max_completion_tokens": 2048})
    assert payload["max_tokens"] == 2048


# ── Streaming error body buffering ───────────────────────


def test_streamed_400_overflow_classified_as_context_window_exceeded(
    serve_streamed_response,
) -> None:
    """
    A streamed HTTP 400 buffers the error body before raising so
    ``classify_llm_error`` can detect context-window overflow.

    Without the ``aread()`` guard in ``_stream_request`` the body of a
    streamed error response is never read; ``exc.response.text`` then
    raises ``ResponseNotRead``, degrades to
    ``"<unreadable response body>"``, and a genuine overflow 400 is
    misclassified as a plain ``PermanentLLMError`` — the workflow's
    compact-and-retry path never fires.

    Failure meaning: the guard has been removed and streaming
    Anthropic overflow errors no longer trigger compaction.
    """
    overflow_body = json.dumps(
        {
            "type": "error",
            "error": {
                "type": "invalid_request_error",
                "message": ("prompt is too long: 210141 tokens > 200000 maximum"),
            },
        }
    ).encode()
    serve_streamed_response(400, overflow_body)

    async def _run() -> Exception:
        gen = _stream_request(
            headers={},
            payload={"model": "claude-test", "stream": True},
            base_url="https://fake-host/v1",
        )
        try:
            async for _ in gen:
                pass
        except httpx.HTTPStatusError as exc:
            return classify_llm_error(exc, [429, 500, 502, 503])
        raise AssertionError("Expected HTTPStatusError was not raised")

    err = asyncio.run(_run())

    assert isinstance(err, ContextWindowExceededError)
    assert err.max_context_tokens == 200000
    assert err.actual_tokens == 210141
    assert err.detail is not None
    assert "prompt is too long" in (err.detail.response_body or "")
