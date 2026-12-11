"""LLM client error types and context-overflow detection."""

from __future__ import annotations

import re
from dataclasses import dataclass

from omnigent.errors import ErrorCategory, ErrorImpact, ErrorPhase, OmnigentError

# Provider ``exc.code`` / ``exc.body.error.code`` values that signal
# a context-window overflow.  Currently OpenAI-origin codes; add
# Anthropic / Gemini / other codes here as their SDKs start stamping
# structured codes on exceptions. Providers that only embed the signal
# in the error *message* are parsed by message detectors instead (e.g.
# :func:`detect_gemini_token_overflow`).
CONTEXT_EXCEEDED_CODES: frozenset[str] = frozenset(
    {
        # OpenAI / Databricks gateway
        "context_length_exceeded",
        "max_tokens_exceeded",
        "string_above_max_length",
    }
)


def is_context_length_exceeded(exc: BaseException) -> bool:
    """Return ``True`` when *exc* signals a context-window overflow.

    Walks ``exc.code``, ``exc.body``, and the ``__cause__`` /
    ``__context__`` chain so the check works regardless of which SDK
    raised the exception or how many layers of wrapping it went
    through.  New providers only need to add their error codes to
    :data:`CONTEXT_EXCEEDED_CODES`.

    Gemini reports overflow only in its message (its ``code`` is the HTTP
    status), so each exception's text is also checked with
    :func:`detect_gemini_token_overflow`.

    :param exc: The exception to inspect.
    :returns: ``True`` if any exception in the chain carries an error
        code from :data:`CONTEXT_EXCEEDED_CODES` or a Gemini token-limit
        rejection message.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        code = getattr(current, "code", None)
        if isinstance(code, str) and code in CONTEXT_EXCEEDED_CODES:
            return True
        if detect_gemini_token_overflow(str(current)) is not None:
            return True
        body = getattr(current, "body", None)
        if isinstance(body, dict):
            nested = body.get("error", body)
            if isinstance(nested, dict):
                nested_code = nested.get("code")
                if isinstance(nested_code, str) and nested_code in CONTEXT_EXCEEDED_CODES:
                    return True
        next_exc = current.__cause__ or current.__context__
        current = next_exc if isinstance(next_exc, BaseException) else None
    return False


# Databricks front-door rejection of an oversized request body; sizes are
# bytes, not tokens. The request/limit pair is matched directly as one adjacent
# group (no nested ``.*?`` wildcards) to stay linear-time on hostile input.
_CONTENT_LENGTH_PHRASE = re.compile(r"exceeds maximum allowed content length", re.IGNORECASE)
_REQUEST_LIMIT_PAIR = re.compile(
    r"RequestSize\(bytes\):\s*(\d+),\s*Limit\(bytes\):\s*(\d+)", re.IGNORECASE
)
# Gateway wording that states the cap without the byte fields.
_REQUEST_SIZE_LIMIT_WORDING = re.compile(
    r"request size exceeds the maximum allowed limit", re.IGNORECASE
)
# Shown in place of a request-size rejection; names both ways out of the overflow.
REQUEST_SIZE_OVERFLOW_GUIDANCE = (
    "Context limit reached — this conversation is too large for the model gateway's "
    "request size limit. Compact the conversation or start a new session to continue."
)

# Rough bytes-per-token ratio for expressing byte sizes in token units, e.g.
# a byte-cap rejection or a context-window estimate.
APPROX_BYTES_PER_TOKEN = 4


@dataclass(frozen=True)
class RequestSizeOverflow:
    """
    A request rejected for exceeding a byte-size content-length cap.

    :param request_bytes: Size of the rejected request, e.g. ``33967957``.
    :param limit_bytes: The deployment's content-length cap, e.g.
        ``33554432`` (the 32 MiB Databricks Apps front-door limit).
    """

    request_bytes: int
    limit_bytes: int

    @property
    def approx_request_tokens(self) -> int:
        """The request size expressed as an approximate token count."""
        return max(self.request_bytes // APPROX_BYTES_PER_TOKEN, 1)

    @property
    def approx_limit_tokens(self) -> int:
        """The byte cap expressed as an approximate token count."""
        return max(self.limit_bytes // APPROX_BYTES_PER_TOKEN, 1)


def detect_request_size_overflow(message: str) -> RequestSizeOverflow | None:
    """Parse a content-length cap rejection from an error *message*.

    Recognizes the Databricks front-door shape above. The byte cap and the
    model's token context window are independent limits; callers still map
    this rejection to ``context_length_exceeded`` because compaction shrinks
    the request body, making it recoverable rather than permanent.

    :param message: Error text that may embed the rejection, e.g. a raw
        response body or a harness-reported failure string.
    :returns: The parsed sizes, or ``None`` when *message* does not match.
    """
    phrase = _CONTENT_LENGTH_PHRASE.search(message)
    if phrase is None:
        return None
    pair = _REQUEST_LIMIT_PAIR.search(message, phrase.end())
    if pair is None:
        return None
    try:
        return RequestSizeOverflow(
            request_bytes=int(pair.group(1)),
            limit_bytes=int(pair.group(2)),
        )
    except ValueError:
        # Python caps int(str) at 4300 digits; a malformed oversized field must
        # not crash classification, so treat it as an unrecognized message.
        return None


# Gemini's token-limit rejection, limit first: "The input token count exceeds the
# maximum number of tokens allowed (1048576); input token count: 1051200."
_GEMINI_LIMIT_FIRST = re.compile(
    r"input token count exceeds the maximum number of tokens allowed \((\d+)\)", re.IGNORECASE
)
_GEMINI_COUNT_AFTER_LIMIT = re.compile(r"input token count:\s*(\d+)", re.IGNORECASE)
# Older Gemini wording, count first: "input token count (N) exceeds ... allowed (LIMIT)".
_GEMINI_COUNT_FIRST = re.compile(
    r"input token count \((\d+)\) exceeds the maximum number of tokens allowed \((\d+)\)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class TokenLimitOverflow:
    """
    A request rejected for exceeding the model's input token limit.

    :param limit_tokens: The model's input token limit, e.g. ``1048576``.
    :param request_tokens: The rejected request's token count, e.g. ``1051200``.
    """

    limit_tokens: int
    request_tokens: int


def detect_gemini_token_overflow(message: str) -> TokenLimitOverflow | None:
    """Parse a Gemini input-token-limit rejection from an error *message*.

    Recognizes the current limit-first wording and the older count-first one.

    :param message: Error text that may embed the rejection, e.g. a raw
        response body or ``str()`` of an SDK ``BadRequestError``.
    :returns: The parsed token counts, or ``None`` when *message* does not match.
    """
    try:
        count_first = _GEMINI_COUNT_FIRST.search(message)
        if count_first is not None:
            return TokenLimitOverflow(
                limit_tokens=int(count_first.group(2)),
                request_tokens=int(count_first.group(1)),
            )
        limit_first = _GEMINI_LIMIT_FIRST.search(message)
        if limit_first is None:
            return None
        count = _GEMINI_COUNT_AFTER_LIMIT.search(message, limit_first.end())
        if count is None:
            return None
        return TokenLimitOverflow(
            limit_tokens=int(limit_first.group(1)),
            request_tokens=int(count.group(1)),
        )
    except ValueError:
        # int() raises ValueError past Python's 4300-digit limit; treat as no match.
        return None


def is_request_size_rejection(message: str) -> bool:
    """Whether *message* is a gateway rejection for a request body over its byte cap.

    :param message: Error text, e.g. a raw response body or a harness-reported string.
    :returns: ``True`` for the sized front-door wording or the wording without byte fields.
    """
    return (
        detect_request_size_overflow(message) is not None
        or _REQUEST_SIZE_LIMIT_WORDING.search(message) is not None
    )


def llm_error_category(code: str) -> ErrorCategory:
    """Fault attribution for an LLM adapter error code.

    LLM codes are a separate namespace from :class:`~omnigent.errors.ErrorCode`
    (HTTP-status strings plus sentinel words), so they resolve here rather than
    through ``category_for_code``.

    :param code: The ``code`` on a :class:`RetryableLLMError` /
        :class:`PermanentLLMError`, e.g. ``"429"``, ``"timeout"``,
        ``"context_length_exceeded"``.
    :returns: The mapped :class:`~omnigent.errors.ErrorCategory`.
    """
    if code in CONTEXT_EXCEEDED_CODES:
        return ErrorCategory.USER
    if code in ("timeout", "connection_error"):
        # Transport failure. A provider-side network error/timeout is upstream; a
        # runner tunnel disconnect is really ours, but the code alone can't tell
        # them apart, so bias away from over-booking SERVER.
        return ErrorCategory.UPSTREAM
    if code.isdigit():
        status = int(code)
        if status in (401, 403):
            return ErrorCategory.CONFIG  # bad provider key / gateway
        if status == 429 or 500 <= status <= 599:
            return ErrorCategory.UPSTREAM
        return ErrorCategory.UNKNOWN  # other 4xx: our bad request vs provider policy
    return ErrorCategory.UNKNOWN


@dataclass
class LLMErrorDetail:
    """
    Structured detail about an LLM call failure.

    :param provider: Provider name, e.g. ``"openai"``, ``"anthropic"``.
        ``None`` when the provider cannot be determined.
    :param status_code: HTTP status code from the provider, e.g.
        ``429``. ``None`` for non-HTTP errors (timeouts, connection
        errors).
    :param response_body: Raw response body from the provider, e.g.
        ``'{"error": {"message": "Rate limit"}}'``. ``None`` when
        no response body is available.
    """

    provider: str | None = None
    status_code: int | None = None
    response_body: str | None = None


class RetryableLLMError(OmnigentError):
    """
    An LLM call failure that may be retried.

    Raised by the retry loop when the adapter throws a retryable
    exception (timeout or configured HTTP status code). Carries
    a string ``code`` for SSE events and structured ``detail``
    for diagnostics.

    :param message: Human-readable error description, e.g.
        ``"OpenAI rate limit exceeded"``.
    :param code: Error code string for SSE events, e.g.
        ``"429"``, ``"timeout"``, ``"connection_error"``.
    :param detail: Structured provider-specific detail.
        ``None`` when no additional detail is available.
    """

    def __init__(
        self,
        message: str,
        *,
        code: str = "unknown",
        detail: LLMErrorDetail | None = None,
    ) -> None:
        super().__init__(message, code=code)
        self.detail = detail

    @property
    def category(self) -> ErrorCategory:
        """Resolve attribution from the LLM code namespace, not ``ErrorCode``."""
        return llm_error_category(self.code)

    @property
    def impact(self) -> ErrorImpact:
        """Retryable by definition: transient unless retries exhaust and the turn
        fails, which the turn's terminal outcome records as blocking."""
        return ErrorImpact.TRANSIENT

    @property
    def phase(self) -> ErrorPhase:
        """LLM calls happen while a turn is running."""
        return ErrorPhase.TURN


class PermanentLLMError(OmnigentError):
    """
    An LLM call failure that should NOT be retried.

    Raised when the adapter throws a non-retryable exception
    (auth failure, bad request, connection refused).

    :param message: Human-readable error description.
    :param code: Error code string for SSE events, e.g.
        ``"401"``, ``"connection_error"``.
    :param detail: Structured provider-specific detail.
        ``None`` when no additional detail is available.
    """

    def __init__(
        self,
        message: str,
        *,
        code: str = "unknown",
        detail: LLMErrorDetail | None = None,
    ) -> None:
        super().__init__(message, code=code)
        self.detail = detail

    @property
    def category(self) -> ErrorCategory:
        """Resolve attribution from the LLM code namespace, not ``ErrorCode``.

        ``ContextWindowExceededError`` inherits this; its
        ``context_length_exceeded`` code resolves to ``USER``.
        """
        return llm_error_category(self.code)

    @property
    def impact(self) -> ErrorImpact:
        """Not retried, so blocking by default. ``ContextWindowExceededError``
        overrides this back to transient (it recovers via compaction)."""
        return ErrorImpact.BLOCKING

    @property
    def phase(self) -> ErrorPhase:
        """LLM calls happen while a turn is running (inherited by the context
        overflow subclass)."""
        return ErrorPhase.TURN


class ContextWindowExceededError(PermanentLLMError):
    """
    The LLM rejected the request because the prompt exceeded the
    model's context window. Unlike other permanent errors, this one
    is recoverable after compaction — the caller can compact the
    conversation history and retry.

    Subclasses :class:`PermanentLLMError` so existing ``except
    PermanentLLMError`` catch blocks still work. If the workflow does
    not specifically catch this subclass, the error propagates as
    fatal — the safe default.

    :param message: Human-readable description, e.g.
        ``"Context window exceeded: 142000 tokens > 128000 max"``.
    :param code: Error code string, e.g.
        ``"context_length_exceeded"``.
    :param detail: Structured provider detail. ``None`` when
        unavailable.
    :param max_context_tokens: The model's context window size as
        reported by the provider, e.g. ``128000``.
    :param actual_tokens: The token count the provider measured for
        the rejected request, e.g. ``142000``.
    """

    def __init__(
        self,
        message: str,
        *,
        code: str,
        detail: LLMErrorDetail | None = None,
        max_context_tokens: int,
        actual_tokens: int,
    ) -> None:
        super().__init__(message, code=code, detail=detail)
        self.max_context_tokens = max_context_tokens
        self.actual_tokens = actual_tokens

    @property
    def impact(self) -> ErrorImpact:
        """Recoverable by compacting the history and retrying, so transient. The
        turn's terminal outcome still records blocking if the workflow does not
        catch it and the turn fails."""
        return ErrorImpact.TRANSIENT
