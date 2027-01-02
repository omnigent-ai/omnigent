"""Tests for LLM error classification and context-overflow detection."""

from __future__ import annotations

import json
import time
from unittest.mock import MagicMock

import httpx
import pytest

from omnigent.errors import ErrorCategory, ErrorImpact, ErrorPhase
from omnigent.llms.errors import (
    ContextWindowExceededError,
    PermanentLLMError,
    RetryableLLMError,
    llm_error_category,
)
from omnigent.runtime.llm_retry import (
    _MAX_OVERFLOW_DETECTION_CHARS,
    classify_llm_error,
)


@pytest.fixture()
def retryable_status_codes() -> list[int]:
    """
    Default retryable HTTP status codes used across classification tests.

    :returns: List of retryable status codes, e.g. ``[429, 500, 502, 503]``.
    """
    return [429, 500, 502, 503]


def _make_http_status_error(status_code: int, body: str = "error") -> httpx.HTTPStatusError:
    """
    Build a minimal ``httpx.HTTPStatusError`` for testing.

    :param status_code: HTTP status code for the mock response, e.g. ``429``.
    :param body: Response body text, e.g. ``"rate limited"``.
    :returns: An ``httpx.HTTPStatusError`` with the given status and body.
    """
    request = httpx.Request("POST", "http://test")
    response = httpx.Response(status_code, text=body, request=request)
    return httpx.HTTPStatusError("error", request=request, response=response)


# ── classify_llm_error ───────────────────────────────────────────────


def test_classify_timeout_is_retryable(
    retryable_status_codes: list[int],
) -> None:
    """
    Timeout exceptions must be classified as retryable with code='timeout'.
    """
    exc = httpx.TimeoutException("timeout")

    result = classify_llm_error(exc, retryable_status_codes)

    # Timeouts are always transient — must produce RetryableLLMError.
    # Failure would mean timeouts are treated as permanent, skipping retry.
    assert isinstance(result, RetryableLLMError)
    # Code must be "timeout" so SSE events can distinguish timeout retries.
    # Failure would mean downstream consumers misidentify the error type.
    assert result.code == "timeout"


def test_classify_retryable_http_status(
    retryable_status_codes: list[int],
) -> None:
    """
    HTTP 429 must be classified as retryable when 429 is in the retryable list.
    """
    exc = _make_http_status_error(429, body="rate limited")

    result = classify_llm_error(exc, retryable_status_codes)

    # 429 is in retryable_status_codes — must produce RetryableLLMError.
    # Failure would mean rate-limited requests are not retried.
    assert isinstance(result, RetryableLLMError)
    # Code must be the string form of the status code for SSE events.
    # Failure would mean the retry event carries the wrong error code.
    assert result.code == "429"


def test_classify_non_retryable_http_status(
    retryable_status_codes: list[int],
) -> None:
    """
    HTTP 401 must be classified as permanent when not in the retryable list.
    """
    exc = _make_http_status_error(401, body="unauthorized")

    result = classify_llm_error(exc, retryable_status_codes)

    # 401 is not in retryable_status_codes — must produce PermanentLLMError.
    # Failure would mean auth failures are retried, wasting time.
    assert isinstance(result, PermanentLLMError)
    # Code must be the string form of the status code.
    # Failure would mean the error event carries the wrong code.
    assert result.code == "401"


def test_classify_http_413_byte_cap_is_context_overflow(
    retryable_status_codes: list[int],
) -> None:
    """A 413 byte-cap rejection classifies as a context-window overflow."""
    body = (
        "Server received a request which exceeds maximum allowed content "
        "length. RequestSize(bytes): 33967957, Limit(bytes): 33554432"
    )
    exc = _make_http_status_error(413, body=body)

    result = classify_llm_error(exc, retryable_status_codes)

    # An edge may report the byte cap as 413 (Payload Too Large); it must still
    # surface as a context overflow so the workflow can compact-retry.
    assert isinstance(result, ContextWindowExceededError)
    assert result.code == "context_length_exceeded"
    # Byte sizes are carried as approximate tokens (bytes // 4).
    assert result.max_context_tokens == 33554432 // 4
    assert result.actual_tokens == 33967957 // 4


def test_classify_http_413_without_overflow_stays_permanent(
    retryable_status_codes: list[int],
) -> None:
    """A generic 413 with no byte-cap phrase stays a permanent error."""
    exc = _make_http_status_error(413, body="payload too large")

    result = classify_llm_error(exc, retryable_status_codes)

    # No content-length phrase — the 413 gate must not over-classify.
    assert isinstance(result, PermanentLLMError)
    assert result.code == "413"


@pytest.mark.parametrize(
    ("status_code", "body", "expected_max", "expected_actual"),
    [
        pytest.param(
            400,
            json.dumps(
                {
                    "error": {
                        "code": "context_length_exceeded",
                        "message": (
                            "This model's maximum context length is 128000 tokens. "
                            "However, you requested 142000 tokens."
                        ),
                        "details": "x" * 1200,
                    }
                }
            ),
            128000,
            142000,
            id="openai-json-over-1000-chars",
        ),
        pytest.param(
            413,
            f"{'x' * 1200} exceeds maximum allowed content length. "
            "RequestSize(bytes): 33967957, Limit(bytes): 33554432",
            33554432 // 4,
            33967957 // 4,
            id="byte-cap-after-1000-chars",
        ),
        pytest.param(
            413,
            "exceeds maximum allowed content length. "
            f"RequestSize(bytes): {'9' * 2000}, Limit(bytes): {'8' * 2000}",
            int("8" * 2000) // 4,
            int("9" * 2000) // 4,
            id="byte-cap-oversized-counts",
        ),
        pytest.param(
            400,
            "prompt is too long: 210141 tokens > 200000 maximum " + "x" * 70000,
            200000,
            210141,
            id="anthropic-prefix-over-detection-budget",
        ),
    ],
)
def test_classify_http_context_overflow_survives_body_truncation(
    retryable_status_codes: list[int],
    status_code: int,
    body: str,
    expected_max: int,
    expected_actual: int,
) -> None:
    """Overflow detection reads the full body while detail text stays truncated."""
    exc = _make_http_status_error(status_code, body=body)

    result = classify_llm_error(exc, retryable_status_codes)

    assert isinstance(result, ContextWindowExceededError)
    assert result.code == "context_length_exceeded"
    assert result.max_context_tokens == expected_max
    assert result.actual_tokens == expected_actual
    assert result.detail is not None
    assert result.detail.response_body == body[:1000] + "..."
    # Preserve exact formatted content while bounding oversized captured counts.
    expected_message = f"Context window exceeded: {expected_actual} tokens > {expected_max} max"
    if len(expected_message) > 1000:
        expected_message = expected_message[:1000] + "..."
    assert str(result) == expected_message


def test_classify_http_skips_json_parsing_above_body_budget(
    retryable_status_codes: list[int],
) -> None:
    """Oversized JSON bodies skip full JSON parsing while keeping display bounded."""
    body = json.dumps(
        {
            "error": {
                "code": "context_length_exceeded",
                "message": (
                    "This model's maximum context length is 128000 tokens. "
                    "However, you requested 142000 tokens."
                ),
                "details": "x" * _MAX_OVERFLOW_DETECTION_CHARS,
            }
        }
    )
    assert len(body) > _MAX_OVERFLOW_DETECTION_CHARS
    exc = _make_http_status_error(400, body=body)

    result = classify_llm_error(exc, retryable_status_codes)

    assert isinstance(result, PermanentLLMError)
    assert result.code == "400"
    assert result.detail is not None
    assert result.detail.response_body == body[:1000] + "..."


def test_classify_http_oversized_prefix_preserves_digit_boundary(
    retryable_status_codes: list[int],
) -> None:
    """Trimming at the detection budget does not fabricate a closing digit boundary."""
    prefix = "100000 + 42000 > 12800"
    body = " " * (_MAX_OVERFLOW_DETECTION_CHARS - len(prefix)) + prefix + "9" * 10
    exc = _make_http_status_error(400, body=body)

    result = classify_llm_error(exc, retryable_status_codes)

    assert isinstance(result, PermanentLLMError)
    assert result.code == "400"


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(
            f"prompt is too long: {'9' * 5000} tokens > 128000 maximum",
            id="oversized-prompt-count",
        ),
        pytest.param(
            f"{'9' * 5000} + 1 > 2",
            id="oversized-sum-lhs",
        ),
        pytest.param(
            '{"error": {"code": "context_length_exceeded", "message": 12345}}',
            id="integer-error-message",
        ),
    ],
)
def test_classify_http_oversized_numbers_stay_permanent(
    retryable_status_codes: list[int],
    body: str,
) -> None:
    """Oversized numeric tokens and JSON integers do not raise ValueError."""
    exc = _make_http_status_error(400, body=body)

    result = classify_llm_error(exc, retryable_status_codes)

    assert isinstance(result, PermanentLLMError)
    assert result.code == "400"


def test_classify_http_overflow_survives_unrelated_oversized_json_integer(
    retryable_status_codes: list[int],
) -> None:
    """An unrelated huge JSON integer does not hide a valid OpenAI overflow."""
    body = (
        f'{{"big": {"9" * 5000}, "error": {{"code": "context_length_exceeded", '
        '"message": "This model\'s maximum context length is 128000 tokens. '
        'However, you requested 142000 tokens."}}'
    )
    exc = _make_http_status_error(400, body=body)

    result = classify_llm_error(exc, retryable_status_codes)

    assert isinstance(result, ContextWindowExceededError)
    assert result.max_context_tokens == 128000
    assert result.actual_tokens == 142000


def test_classify_http_deeply_nested_json_falls_back_to_status(
    retryable_status_codes: list[int],
) -> None:
    """Deeply nested JSON does not raise RecursionError out of classification."""
    exc = _make_http_status_error(400, body="[" * 12000 + "0" + "]" * 12000)

    result = classify_llm_error(exc, retryable_status_codes)

    assert isinstance(result, PermanentLLMError)
    assert result.code == "400"


def test_classify_http_deeply_nested_json_still_detects_text_overflow(
    retryable_status_codes: list[int],
) -> None:
    """A RecursionError in JSON decoding falls through to text overflow detection."""
    body = "[" * 12000 + '"prompt is too long: 210141 tokens > 200000 maximum"' + "]" * 12000
    exc = _make_http_status_error(400, body=body)

    result = classify_llm_error(exc, retryable_status_codes)

    assert isinstance(result, ContextWindowExceededError)
    assert result.max_context_tokens == 200000
    assert result.actual_tokens == 210141


def test_classify_http_long_digit_run_stays_linear(
    retryable_status_codes: list[int],
) -> None:
    """An 8x digit-run growth stays near-linear instead of quadratic (~64x, seconds)."""

    def _best_elapsed(length: int) -> tuple[RetryableLLMError | PermanentLLMError, float]:
        exc = _make_http_status_error(400, body=json.dumps({"padding": "9" * length}))
        best = float("inf")
        last: RetryableLLMError | PermanentLLMError | None = None
        for _ in range(3):
            started = time.perf_counter()
            last = classify_llm_error(exc, retryable_status_codes)
            best = min(best, time.perf_counter() - started)
        assert last is not None
        return last, best

    _, small_elapsed = _best_elapsed(4000)
    result, large_elapsed = _best_elapsed(32000)

    assert isinstance(result, PermanentLLMError)
    assert result.code == "400"
    # Best-of-3 reduces scheduler jitter; quadratic backtracking grows ~64x (~5s here).
    assert large_elapsed <= max(small_elapsed * 20, 0.05)


def test_classify_unknown_exception(
    retryable_status_codes: list[int],
) -> None:
    """
    Generic exceptions must be classified as permanent.
    """
    exc = Exception("something unexpected")

    result = classify_llm_error(exc, retryable_status_codes)

    # Generic exceptions are not retryable — must produce PermanentLLMError.
    # Failure would mean unknown errors are retried indefinitely.
    assert isinstance(result, PermanentLLMError)
    assert result.code == "unknown_error"


def test_classify_connection_error_is_retryable(
    retryable_status_codes: list[int],
) -> None:
    """
    ``ConnectionError`` (tunnel disconnect, socket reset) must be retryable.

    The tunnel registry raises bare ``ConnectionError`` when the
    runner WebSocket closes mid-request. This is transient — the
    runner reconnects with backoff — so the retry loop must fire.
    """
    exc = ConnectionError("tunnel closed before request completed")

    result = classify_llm_error(exc, retryable_status_codes)

    assert isinstance(result, RetryableLLMError)
    assert result.code == "connection_error"


@pytest.mark.parametrize(
    "code,expected",
    [
        ("timeout", ErrorCategory.UPSTREAM),
        ("429", ErrorCategory.UPSTREAM),
        ("503", ErrorCategory.UPSTREAM),
        ("401", ErrorCategory.CONFIG),
        ("400", ErrorCategory.UNKNOWN),
        ("unknown_error", ErrorCategory.UNKNOWN),
        ("context_length_exceeded", ErrorCategory.USER),
    ],
)
def test_llm_error_category(code: str, expected: ErrorCategory) -> None:
    """LLM codes resolve in their own namespace, not through ErrorCode."""
    assert llm_error_category(code) == expected


def test_classified_llm_errors_carry_category(retryable_status_codes: list[int]) -> None:
    """The classifier's results expose the right fault attribution.

    A provider 429 is upstream, a provider 401 is config (bad key), a timeout is
    upstream. This is what the retry log and any dashboard read off ``.category``.
    """
    rate_limited = classify_llm_error(
        httpx.HTTPStatusError(
            "429", request=MagicMock(), response=httpx.Response(429, text="slow down")
        ),
        retryable_status_codes,
    )
    assert rate_limited.category is ErrorCategory.UPSTREAM

    bad_key = classify_llm_error(
        httpx.HTTPStatusError(
            "401", request=MagicMock(), response=httpx.Response(401, text="unauthorized")
        ),
        retryable_status_codes,
    )
    assert bad_key.category is ErrorCategory.CONFIG

    timed_out = classify_llm_error(httpx.TimeoutException("slow"), retryable_status_codes)
    assert timed_out.category is ErrorCategory.UPSTREAM


def test_llm_error_impact() -> None:
    """Retryable is transient; permanent blocks; context-overflow recovers.

    The context-window case is the notable one: it subclasses PermanentLLMError
    but is transient because the workflow can compact and retry.
    """
    assert RetryableLLMError("rate limited", code="429").impact is ErrorImpact.TRANSIENT
    assert PermanentLLMError("bad key", code="401").impact is ErrorImpact.BLOCKING
    assert (
        ContextWindowExceededError(
            "too big",
            code="context_length_exceeded",
            max_context_tokens=1000,
            actual_tokens=2000,
        ).impact
        is ErrorImpact.TRANSIENT
    )


def test_llm_error_phase_is_turn() -> None:
    """LLM failures happen while a turn is running, regardless of code."""
    assert RetryableLLMError("rate limited", code="429").phase is ErrorPhase.TURN
    assert PermanentLLMError("bad key", code="401").phase is ErrorPhase.TURN
    assert (
        ContextWindowExceededError(
            "too big",
            code="context_length_exceeded",
            max_context_tokens=1000,
            actual_tokens=2000,
        ).phase
        is ErrorPhase.TURN
    )
