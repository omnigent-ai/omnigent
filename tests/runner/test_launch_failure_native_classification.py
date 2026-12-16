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
    ],
)
def test_classify_native_turn_error_recognizes_common_provider_wordings(
    code: str, message: str, expected: str
) -> None:
    """Provider wordings for server errors, session safeguards, prompt length, and stream EOF."""
    assert classify_native_turn_error(code, message) == expected
