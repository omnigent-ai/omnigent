"""Classification of native provider context-window rejections."""

import pytest

from omnigent.runner.launch_failure import classify_native_turn_error, turn_error_display_message

_WINDOW_MESSAGE = (
    "prompt is too long: Your input exceeds the context window of this model. "
    "Please adjust your input and try again."
)
_GATEWAY_ERROR = (
    'API Error: 400 400 {"type":"error","error":{"type":"invalid_request_error",'
    '"message":"' + _WINDOW_MESSAGE + '","code":"BAD_REQUEST"}}'
)
_BYTE_CAP = (
    "Server received a request which exceeds maximum allowed content length. "
    "RequestSize(bytes): 33967957, Limit(bytes): 33554432"
)


@pytest.mark.parametrize("code", ["native_turn_error", "codex_turn_error"])
@pytest.mark.parametrize(
    "message",
    [_GATEWAY_ERROR, _WINDOW_MESSAGE, "prompt is too long: 250000 tokens > 200000 maximum"],
)
def test_context_window_rejection(code: str, message: str) -> None:
    classified = classify_native_turn_error(code, message)
    assert classified == "context_length_exceeded"
    display = turn_error_display_message(classified, message)
    assert "Compact the conversation" in display
    assert "start a new session" in display
    assert "gateway's request size limit" not in display


@pytest.mark.parametrize(
    ("code", "message", "expected"),
    [
        (
            "native_turn_error",
            "I think the prompt is too long for this task, let me shorten it",
            "native_turn_error",
        ),
        (
            "native_turn_error",
            "I think the prompt is too long, so I will trim a few tokens",
            "native_turn_error",
        ),
        (
            "native_turn_error",
            "The prompt is too long for the context window we have, let me shorten it",
            "native_turn_error",
        ),
        (
            "native_turn_error",
            "Claude Code ended the turn with an API error (max_output_tokens). "
            "prompt is too long: exceeds the context window",
            "output_limit_exceeded",
        ),
        (
            "native_turn_error",
            _BYTE_CAP + "; prompt is too long: exceeds the context window",
            "context_length_exceeded",
        ),
        ("workspace_missing", _GATEWAY_ERROR, "workspace_missing"),
    ],
)
def test_unrelated_and_more_specific_errors_keep_precedence(
    code: str, message: str, expected: str
) -> None:
    assert classify_native_turn_error(code, message) == expected
    if message.startswith(_BYTE_CAP):
        assert turn_error_display_message(expected, message) == message
