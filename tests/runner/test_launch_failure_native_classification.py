"""Unit tests for native turn error classification edge cases."""

from __future__ import annotations

import pytest

from omnigent.runner.launch_failure import classify_native_turn_error


@pytest.mark.parametrize(
    ("code", "message", "expected"),
    [
        (
            "native_turn_error",
            "Claude Code ended the turn with an API error (server_error).",
            "transient_upstream_error",
        ),
        (
            "native_turn_error",
            "API Error: Opus 5.5's safeguards flagged this session (https://www.anthropic.com/)",
            "content_policy_refusal",
        ),
        (
            "native_turn_error",
            "Pi model error: fetch failed: Headers Timeout Error (UND_ERR_HEADERS_TIMEOUT)",
            "transient_upstream_error",
        ),
        (
            "native_turn_error",
            "Pi model error: OpenAI Responses stream ended before a terminal response event",
            "transient_upstream_error",
        ),
        (
            "native_turn_error",
            "API Error: Can't reach the API server — check your internet or DNS (ENOTFOUND)",
            "transient_upstream_error",
        ),
        (
            "native_turn_error",
            "API Error: Your computer went to sleep mid-response. The response above may be "
            "incomplete.",
            "transient_upstream_error",
        ),
        (
            "native_turn_error",
            "API Error: Connection dropped (ECONNRESET). Check the gateway set in "
            "ANTHROPIC_BASE_URL, then try again.",
            "transient_upstream_error",
        ),
        (
            "native_turn_error",
            "API Error: Connection refused — a firewall or proxy may be blocking it "
            "(ECONNREFUSED)",
            "transient_upstream_error",
        ),
        (
            "native_turn_error",
            "Pi model error: Provider stopped with: MALFORMED_RESPONSE",
            "transient_upstream_error",
        ),
        (
            "native_turn_error",
            "Pi model error: Provider stopped with: MALFORMED_FUNCTION_CALL",
            "transient_upstream_error",
        ),
        (
            "native_turn_error",
            "Request timed out. If the API is slow to answer, or a proxy or gateway holds "
            "responses, set API_TIMEOUT_MS above 120000.",
            "transient_upstream_error",
        ),
        (
            "native_turn_error",
            "This content was flagged for possible cybersecurity risk. If this seems wrong, "
            "try rephrasing your request.",
            "content_policy_refusal",
        ),
        (
            "codex_turn_error",
            "This content was flagged for possible cybersecurity risk. If this seems wrong, "
            "try rephrasing your request.",
            "content_policy_refusal",
        ),
        (
            "codex_turn_error",
            "This request was blocked by our safety systems. Reason: Potentially unintended "
            "activity.",
            "content_policy_refusal",
        ),
        (
            "codex_turn_error",
            "Invalid prompt: your prompt was flagged as potentially violating our usage "
            "policy. Please try again with a different prompt.",
            "content_policy_refusal",
        ),
        (
            "native_turn_error",
            "API Error: 400 BAD_REQUEST: Request to model example-model was blocked due to: "
            "SAFETY",
            "content_policy_refusal",
        ),
        (
            "codex_turn_error",
            "Codex ran out of room in the model's context window. Start a new thread or clear "
            "earlier history before retrying.",
            "context_length_exceeded",
        ),
        (
            "codex_turn_error",
            "Incomplete response returned, reason: max_output_tokens\n\nThe model reached its "
            "response length limit. Ask it to continue or split the request.",
            "output_limit_exceeded",
        ),
    ],
)
def test_classify_native_turn_error_recognizes_common_provider_wordings(
    code: str, message: str, expected: str
) -> None:
    """Provider wordings for server errors, refusals, limits, network loss and stream EOF."""
    assert classify_native_turn_error(code, message) == expected


@pytest.mark.parametrize(
    ("code", "message"),
    [
        # An assistant quoting a refusal is not a refusal.
        ("native_turn_error", "The model said: This request was blocked by our safety systems."),
        # A 401 keeps its code even when the text mentions a connection.
        ("native_turn_error", "API Error: 401 Invalid Token (connection dropped (ECONNRESET))"),
        ("native_turn_error", "Something unrelated went wrong"),
    ],
)
def test_classify_native_turn_error_keeps_the_generic_code_for_other_text(
    code: str, message: str
) -> None:
    assert classify_native_turn_error(code, message) == code
