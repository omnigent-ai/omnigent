"""DeepSeek Harness gateway configuration helpers.

``dsh`` reaches a non-DeepSeek model through an OpenAI-compatible route mounted
in its session overlay, so Omnigent has to hand it an API root. This module
owns the validation of that root, mirroring ``gemini_gateway``.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from omnigent.errors import ErrorCode, OmnigentError

__all__ = ["validate_deepseek_base_url"]


def validate_deepseek_base_url(value: str) -> str:
    """Return an HTTP(S) API root for a DeepSeek Harness gateway route.

    :param value: The base URL an operator typed or a provider reported.
    :returns: The URL without a trailing slash.
    :raises OmnigentError: When the value is not a bare http(s) API root.
    """
    value = value.strip().rstrip("/")
    error = (
        "DeepSeek Harness gateway URL must be an http:// or https:// API root "
        "without credentials, a query, or a fragment."
    )
    try:
        parsed = urlsplit(value)
        valid = (
            parsed.scheme in {"http", "https"}
            and bool(parsed.hostname)
            and not parsed.username
            and not parsed.password
            and not parsed.query
            and not parsed.fragment
        )
        # Reading the port is what rejects "https://h:x"; "https://[" already
        # raised in urlsplit. One handler covers both.
        _ = parsed.port
    except ValueError:
        raise OmnigentError(error, code=ErrorCode.INVALID_INPUT) from None
    if not valid:
        raise OmnigentError(error, code=ErrorCode.INVALID_INPUT)
    return value
