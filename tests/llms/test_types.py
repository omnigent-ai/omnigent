"""Tests for llms.types — dataclass construction and edge cases."""

from omnigent.llms.types import (
    NATIVE_TOOL_OUTPUT_TYPES,
    FunctionCallOutput,
    MessageOutput,
    NativeToolOutputAddedEvent,
    OutputText,
    Response,
    ResponseCompletedEvent,
    ResponseReasoningStartedEvent,
    ResponseReasoningSummaryTextDeltaEvent,
    ResponseReasoningTextDeltaEvent,
    ResponseTextDeltaEvent,
    Usage,
)

# ── OutputText ──────────────────────────────────────────


def test_output_text_defaults() -> None:
    ot = OutputText(text="Hello")
    assert ot.text == "Hello"
    assert ot.type == "output_text"
    assert ot.annotations is None


# ── MessageOutput ───────────────────────────────────────


def test_message_output_defaults() -> None:
    mo = MessageOutput(content=[OutputText(text="Hi")])
    assert mo.type == "message"
    assert len(mo.content) == 1
    assert mo.content[0].text == "Hi"


# ── FunctionCallOutput ──────────────────────────────────


def test_function_call_output_defaults() -> None:
    fc = FunctionCallOutput(call_id="c1", name="fn", arguments="{}")
    assert fc.type == "function_call"
    assert fc.call_id == "c1"
    assert fc.name == "fn"
    assert fc.arguments == "{}"


# ── NATIVE_TOOL_OUTPUT_TYPES ────────────────────────────


def test_native_tool_output_types_is_frozenset() -> None:
    assert isinstance(NATIVE_TOOL_OUTPUT_TYPES, frozenset)
    assert "web_search_call" in NATIVE_TOOL_OUTPUT_TYPES
    assert "file_search_call" in NATIVE_TOOL_OUTPUT_TYPES
    assert "code_interpreter_call" in NATIVE_TOOL_OUTPUT_TYPES
    assert "mcp_call" in NATIVE_TOOL_OUTPUT_TYPES


# ── Usage ───────────────────────────────────────────────


def test_usage_defaults_to_none() -> None:
    u = Usage()
    assert u.input_tokens is None
    assert u.output_tokens is None
    assert u.total_tokens is None


# ── Response ────────────────────────────────────────────


def test_response_no_usage() -> None:
    resp = Response(output=[], model="test-model")
    assert resp.usage is None


# ── Streaming event types ───────────────────────────────


def test_response_text_delta_event_defaults() -> None:
    e = ResponseTextDeltaEvent(delta="Hello")
    assert e.type == "response.output_text.delta"
    assert e.delta == "Hello"


def test_response_reasoning_text_delta_event_defaults() -> None:
    e = ResponseReasoningTextDeltaEvent(delta="thinking")
    assert e.type == "response.reasoning_text.delta"


def test_response_reasoning_summary_text_delta_event_defaults() -> None:
    e = ResponseReasoningSummaryTextDeltaEvent(delta="summary")
    assert e.type == "response.reasoning_summary_text.delta"


def test_response_reasoning_started_event_defaults() -> None:
    e = ResponseReasoningStartedEvent()
    assert e.type == "response.reasoning.started"


def test_native_tool_output_added_event_defaults() -> None:
    item = {"type": "web_search_call", "id": "ws_1"}
    e = NativeToolOutputAddedEvent(item=item)
    assert e.type == "response.output_item.done"
    assert e.item is item


def test_response_completed_event_defaults() -> None:
    resp = Response(output=[], model="test")
    e = ResponseCompletedEvent(response=resp)
    assert e.type == "response.completed"
    assert e.response is resp
