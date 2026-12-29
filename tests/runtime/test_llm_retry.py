"""Tests for LLM retry logic: classification, backoff, and retry loop."""

from __future__ import annotations

import json
import time
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest

from omnigent.errors import ErrorCategory, ErrorImpact, ErrorPhase
from omnigent.llms.errors import (
    ContextWindowExceededError,
    LLMErrorDetail,
    PermanentLLMError,
    RetryableLLMError,
    llm_error_category,
)
from omnigent.runtime.llm_retry import (
    _MAX_OVERFLOW_DETECTION_CHARS,
    classify_llm_error,
    compute_backoff_delay,
    detail_to_dict,
    execute_with_retry,
)
from omnigent.spec.types import RetryPolicy


@pytest.fixture()
def retryable_status_codes() -> list[int]:
    """
    Default retryable HTTP status codes used across classification tests.

    :returns: List of retryable status codes, e.g. ``[429, 500, 502, 503]``.
    """
    return [429, 500, 502, 503]


@pytest.fixture()
def retry_config_fast() -> RetryPolicy:
    """
    Retry config with minimal backoff for fast tests.

    Uses tiny backoff values so ``time.sleep`` (patched out) durations
    are negligible even if the patch were removed.

    :returns: A :class:`RetryPolicy` with 3 attempts and near-zero backoff.
    """
    return RetryPolicy(
        max_retries=3,
        backoff_base_s=0.001,
        backoff_max_s=0.01,
        retryable_status_codes=[429, 500, 502, 503],
    )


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


# ── compute_backoff_delay ────────────────────────────────────────────


def test_compute_backoff_basic() -> None:
    """
    Backoff delay must be at most base * 2^index (before cap), with jitter.

    Formula: ``base * (2 ** attempt_index)``, then cap at ``backoff_max_s``,
    then jitter via uniform(0.5, 1.5).
    """
    base = 2.0
    max_delay = 30.0

    delay = compute_backoff_delay(attempt_index=2, backoff_base_s=base, backoff_max_s=max_delay)

    deterministic = min(base * (2**2), max_delay)
    # Delay must not exceed deterministic * 1.5 (max jitter multiplier).
    # Failure would mean the exponential formula, cap, or jitter is broken.
    assert delay <= deterministic * 1.5
    # Jitter multiplier is uniform(0.5, 1.5), so delay >= 50% of deterministic.
    # Failure would mean jitter range is wrong (too aggressive).
    assert delay >= deterministic * 0.5


def test_compute_backoff_capped() -> None:
    """
    Backoff delay must be capped at backoff_max_s even when base*2^index exceeds it.
    """
    # base=10, index=3 → 80, but max=5 should cap it.
    delay = compute_backoff_delay(attempt_index=3, backoff_base_s=10.0, backoff_max_s=5.0)

    # Delay must never exceed backoff_max_s * 1.5 (max jitter).
    # Failure would mean the cap is not applied, causing excessive waits.
    assert delay <= 5.0 * 1.5
    # Jitter floor is 50% of the cap.
    assert delay >= 5.0 * 0.5


# ── execute_with_retry ───────────────────────────────────────────────


def test_execute_with_retry_success_first_attempt(
    retry_config_fast: RetryPolicy,
) -> None:
    """
    When call_fn succeeds on the first attempt, no retry callback fires.
    """
    call_fn = MagicMock(return_value="ok")
    on_retry = MagicMock()

    result = execute_with_retry(call_fn, retry_config_fast, on_retry)

    # call_fn succeeds immediately — result must be the return value.
    # Failure would mean the retry loop doesn't propagate success.
    assert result == "ok"
    # call_fn must be called exactly once (no unnecessary retries).
    # Failure would mean the loop retries even on success.
    assert call_fn.call_count == 1
    # on_retry must never fire when the first attempt succeeds.
    # Failure would mean spurious retry events are emitted.
    assert on_retry.call_count == 0


def test_execute_with_retry_retries_on_timeout(
    retry_config_fast: RetryPolicy,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Timeout on first call must trigger one retry; second success is returned.
    """
    # Patch time.sleep to avoid real delays in tests.
    monkeypatch.setattr("omnigent.runtime.llm_retry.time.sleep", lambda _: None)

    call_fn = MagicMock(side_effect=[httpx.TimeoutException("timeout"), "recovered"])
    on_retry = MagicMock()

    result = execute_with_retry(call_fn, retry_config_fast, on_retry)

    # Second call succeeds — result must be "recovered".
    # Failure would mean the retry loop doesn't return the recovery value.
    assert result == "recovered"
    # call_fn must be called twice: initial failure + one retry.
    # Failure would mean too many or too few attempts.
    assert call_fn.call_count == 2
    # on_retry must fire exactly once (before the single retry).
    # Failure would mean retry events are missing or duplicated.
    assert on_retry.call_count == 1


def test_execute_with_retry_permanent_error_no_retry(
    retry_config_fast: RetryPolicy,
) -> None:
    """
    A permanent error (401) must raise immediately without any retry.
    """
    exc = _make_http_status_error(401, body="unauthorized")
    call_fn = MagicMock(side_effect=exc)
    on_retry = MagicMock()

    with pytest.raises(PermanentLLMError) as exc_info:
        execute_with_retry(call_fn, retry_config_fast, on_retry)

    # PermanentLLMError must be raised, not RetryableLLMError.
    # Failure would mean non-retryable errors are silently retried.
    assert exc_info.value.code == "401"
    # call_fn must be called exactly once — no retry on permanent errors.
    # Failure would mean wasted attempts on auth failures.
    assert call_fn.call_count == 1
    # on_retry must never fire for permanent errors.
    # Failure would mean false retry events are emitted to clients.
    assert on_retry.call_count == 0


def test_execute_with_retry_exhausted_raises(
    retry_config_fast: RetryPolicy,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    When all attempts fail with retryable errors, RetryableLLMError is raised.
    """
    # Patch time.sleep to avoid real delays in tests.
    monkeypatch.setattr("omnigent.runtime.llm_retry.time.sleep", lambda _: None)

    call_fn = MagicMock(
        side_effect=httpx.TimeoutException("timeout"),
    )
    on_retry = MagicMock()

    with pytest.raises(RetryableLLMError) as exc_info:
        execute_with_retry(call_fn, retry_config_fast, on_retry)

    # After exhausting all attempts, RetryableLLMError must be raised.
    # Failure would mean the loop silently returns None or hangs.
    assert exc_info.value.code == "timeout"
    # Total tries = max_retries + 1 (initial + retries). With
    # max_retries=3 → 4 tries.
    # Failure would mean the loop exits early or retries beyond the limit.
    assert call_fn.call_count == retry_config_fast.max_retries + 1
    # on_retry fires between tries, so max_retries times.
    # Failure would mean retry events don't match the actual retry count.
    assert on_retry.call_count == retry_config_fast.max_retries


# ── SSE retry event structure ────────────────────────────────────────


def test_retry_event_structure_on_timeout(
    retry_config_fast: RetryPolicy,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Timeout retry event must contain the exact SSE payload structure.

    Verifies every field of the ``response.retry`` event dict passed
    to ``on_retry`` when a timeout triggers a retry.
    """
    # Patch time.sleep to avoid real delays in tests.
    monkeypatch.setattr("omnigent.runtime.llm_retry.time.sleep", lambda _: None)

    call_fn = MagicMock(
        side_effect=[httpx.TimeoutException("timeout"), "ok"],
    )
    captured_events: list[dict[str, Any]] = []

    def on_retry(event: dict[str, Any]) -> None:
        """Capture retry events for inspection."""
        captured_events.append(event)

    execute_with_retry(call_fn, retry_config_fast, on_retry)

    # Exactly one retry event must be captured.
    # Failure would mean the retry loop emitted wrong number of events.
    assert len(captured_events) == 1
    event = captured_events[0]

    # "type" must be "response.retry" — the SSE event discriminator.
    # Failure would break client-side event routing.
    assert event["type"] == "response.retry"

    # "source" must be "llm" — distinguishes LLM retries from others.
    # Failure would cause clients to misattribute the retry source.
    assert event["source"] == "llm"

    # "attempt" must be 2 — next attempt number, 1-based.
    # First call is attempt 1, so the retry targets attempt 2.
    # Failure would mean attempt numbering is off-by-one.
    assert event["attempt"] == 2

    # "max_retries" must match the retry config value.
    # Failure would give clients wrong retry budget information.
    assert event["max_attempts"] == retry_config_fast.max_retries + 1

    # "delay_seconds" must be a positive float (backoff duration).
    # Failure would mean the backoff calculation produced invalid delay.
    assert isinstance(event["delay_seconds"], float)
    assert event["delay_seconds"] >= 0

    # "error.code" must be "timeout" for timeout-triggered retries.
    # Failure would mean the error classification is wrong.
    assert event["error"]["code"] == "timeout"

    # "error.message" must contain "timed out" from the classification.
    # Failure would mean the human-readable message is malformed.
    assert "timed out" in event["error"]["message"]

    # "error.detail" must be None because LLMErrorDetail() has all
    # None fields, which detail_to_dict converts to None.
    # Failure would mean empty details leak into the SSE payload.
    assert event["error"]["detail"] is None


def test_retry_event_structure_on_http_429(
    retry_config_fast: RetryPolicy,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    HTTP 429 retry event must carry status code and body in error detail.

    Verifies the ``error.code`` and ``error.detail`` fields when a
    rate-limit response triggers a retry.
    """
    # Patch time.sleep to avoid real delays in tests.
    monkeypatch.setattr("omnigent.runtime.llm_retry.time.sleep", lambda _: None)

    exc = _make_http_status_error(429, body="rate limited")
    call_fn = MagicMock(side_effect=[exc, "ok"])
    captured_events: list[dict[str, Any]] = []

    def on_retry(event: dict[str, Any]) -> None:
        """Capture retry events for inspection."""
        captured_events.append(event)

    execute_with_retry(call_fn, retry_config_fast, on_retry)

    # Exactly one retry event must be captured.
    # Failure would mean wrong number of retry events emitted.
    assert len(captured_events) == 1
    event = captured_events[0]

    # "error.code" must be "429" — the string form of the status code.
    # Failure would mean HTTP status is not propagated correctly.
    assert event["error"]["code"] == "429"

    # "error.detail" must be a dict with status_code and response_body.
    # Failure would mean provider diagnostics are lost in the SSE event.
    assert event["error"]["detail"] == {
        "status_code": 429,
        "response_body": "rate limited",
    }

    # Top-level fields must still follow the standard structure.
    # Failure would mean the event schema is inconsistent across errors.
    assert event["type"] == "response.retry"
    assert event["source"] == "llm"
    assert event["attempt"] == 2
    assert event["max_attempts"] == retry_config_fast.max_retries + 1
    assert isinstance(event["delay_seconds"], float)
    assert event["delay_seconds"] >= 0


# ── detail_to_dict ───────────────────────────────────────────────────


def test_detail_to_dict_with_all_fields() -> None:
    """
    detail_to_dict must include all non-None fields from LLMErrorDetail.
    """
    detail = LLMErrorDetail(
        provider="openai",
        status_code=429,
        response_body='{"error": "rate limit"}',
    )

    result = detail_to_dict(detail)

    # All three fields are set — dict must contain all of them.
    # Failure would mean some fields are silently dropped.
    assert result == {
        "provider": "openai",
        "status_code": 429,
        "response_body": '{"error": "rate limit"}',
    }


def test_detail_to_dict_with_none() -> None:
    """
    detail_to_dict(None) must return None — no detail to serialize.
    """
    result = detail_to_dict(None)

    # None input must produce None output, not an empty dict.
    # Failure would mean the SSE payload contains a spurious empty dict.
    assert result is None


def test_detail_to_dict_with_empty_detail() -> None:
    """
    detail_to_dict with all-None fields must return None, not empty dict.

    An LLMErrorDetail with no fields set (e.g. timeout errors) produces
    an empty dict internally, which is collapsed to None to keep the
    SSE JSON payload clean.
    """
    detail = LLMErrorDetail()

    result = detail_to_dict(detail)

    # All fields are None → empty dict → collapsed to None.
    # Failure would mean empty dicts leak into the SSE event payload.
    assert result is None


@pytest.mark.parametrize(
    "code,expected",
    [
        ("timeout", ErrorCategory.UPSTREAM),
        ("connection_error", ErrorCategory.UPSTREAM),
        ("429", ErrorCategory.UPSTREAM),
        ("503", ErrorCategory.UPSTREAM),
        ("401", ErrorCategory.CONFIG),
        ("403", ErrorCategory.CONFIG),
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
