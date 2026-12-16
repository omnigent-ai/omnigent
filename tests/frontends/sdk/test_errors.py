"""Unit tests for SDK HTTP error decoding helpers."""

from __future__ import annotations

import httpx
import pytest
from omnigent_client._errors import OmnigentError, require_json_object, response_body


def test_response_body_returns_text_for_non_json_error() -> None:
    """Non-JSON error bodies are preserved as text for status handling."""
    resp = httpx.Response(
        502,
        headers={"content-type": "text/html"},
        text="<html><title>Bad gateway</title></html>",
    )

    assert response_body(resp) == "<html><title>Bad gateway</title></html>"


def test_response_body_returns_json_error_object() -> None:
    """Structured server error envelopes stay structured."""
    body = {"error": {"code": "invalid_input", "message": "bad request"}}
    resp = httpx.Response(400, json=body)

    assert response_body(resp) == body


def test_require_json_object_rejects_html_success_response() -> None:
    """Successful HTML fallback pages raise ``OmnigentError`` with context."""
    resp = httpx.Response(
        200,
        headers={"content-type": "text/html; charset=utf-8"},
        text="<!doctype html><title>Omnigent</title>",
    )

    with pytest.raises(OmnigentError) as exc_info:
        require_json_object(resp, "GET /v1/conversations")

    message = str(exc_info.value)
    assert "GET /v1/conversations returned non-JSON response" in message
    assert "status=200" in message
    assert "text/html" in message
    assert "Omnigent" in message
    assert exc_info.value.status_code == 200


def test_require_json_object_rejects_json_array_success_response() -> None:
    """Success endpoints expecting objects reject other JSON types."""
    resp = httpx.Response(200, json=[])

    with pytest.raises(OmnigentError) as exc_info:
        require_json_object(resp, "GET /v1/conversations")

    assert str(exc_info.value) == "GET /v1/conversations returned JSON list, expected object"
    assert exc_info.value.status_code == 200


def test_require_json_object_reports_empty_body_without_content_type() -> None:
    """Empty non-JSON bodies report the missing response details explicitly."""
    resp = httpx.Response(200, content=b"")

    with pytest.raises(OmnigentError) as exc_info:
        require_json_object(resp, "GET /v1/conversations")

    message = str(exc_info.value)
    assert "status=200" in message
    assert "no content-type header" in message
    assert "<empty body>" in message


def test_require_json_object_preserves_rate_limit_code_and_header() -> None:
    from omnigent_client._errors import RateLimitedError

    resp = httpx.Response(429, headers={"Retry-After": "7"}, json={"error": {"code": "busy"}})
    with pytest.raises(RateLimitedError) as exc_info:
        require_json_object(resp, "GET /v1/sessions")

    assert exc_info.value.code == "busy"
    assert exc_info.value.retry_after_s == 7


def test_raise_for_status_429_raises_rate_limited_error() -> None:
    """HTTP 429 maps to the typed transient error, not the base class.

    Callers that absorb momentary rate-limits (e.g. the resume
    picker's bounded session-list retry) need to catch exactly the
    transient case without also swallowing 4xx client bugs.
    """
    from omnigent_client._errors import RateLimitedError, raise_for_status

    body = {"error": {"code": "rate_limited", "message": "rate limited"}}
    with pytest.raises(RateLimitedError) as exc_info:
        raise_for_status(429, body)

    assert exc_info.value.status_code == 429
    assert exc_info.value.code == "rate_limited"
    # Still an OmnigentError, so existing broad handlers keep working.
    assert isinstance(exc_info.value, OmnigentError)


@pytest.mark.parametrize(
    ("headers", "body", "retry_after_s", "message"),
    [
        ({"retry-after": "7"}, {}, 7.0, "Rate limited by the server; retry in 7 s."),
        (
            {"retry-after": "12"},
            {"error": {"limit": {"retry_after_s": 30}}},
            12.0,
            "Rate limited by the server; retry in 12 s.",
        ),
        (
            {},
            {"error": {"code": "rate_limited", "limit": {"retry_after_s": 9}}},
            9.0,
            "Rate limited by the server; retry in 9 s.",
        ),
        (
            {"retry-after": "0"},
            "Too Many Requests",
            None,
            "Rate limited by the server; retry shortly.",
        ),
        (None, {"message": "platform limit"}, None, "Rate limited by the server; retry shortly."),
    ],
    ids=["header", "header_before_body", "body_limit", "no_usable_wait", "platform_body"],
)
def test_raise_for_status_429_carries_the_servers_wait(
    headers: dict[str, str] | None,
    body: dict[str, object] | str,
    retry_after_s: float | None,
    message: str,
) -> None:
    from omnigent_client._errors import RateLimitedError, raise_for_status

    with pytest.raises(RateLimitedError) as exc_info:
        raise_for_status(429, body, headers)

    assert exc_info.value.retry_after_s == retry_after_s
    assert str(exc_info.value) == message


def test_raise_for_status_429_reads_an_http_date_retry_after() -> None:
    from datetime import UTC, datetime, timedelta
    from email.utils import format_datetime

    from omnigent_client._errors import RateLimitedError, raise_for_status

    retry_at = format_datetime(datetime.now(UTC) + timedelta(seconds=90), usegmt=True)
    with pytest.raises(RateLimitedError) as exc_info:
        raise_for_status(429, {}, {"retry-after": retry_at})

    assert exc_info.value.retry_after_s is not None
    assert 80 <= exc_info.value.retry_after_s <= 90


def test_raise_for_status_stale_cursor_raises_stale_cursor_error() -> None:
    """``stale_cursor`` is classified by code so a paging walk can restart.

    A stale cursor is recoverable — reissue from page 1 — where a generic
    400 is a caller bug, so it needs its own type. It stays an
    ``InvalidInputError`` so existing broad 400 handlers keep working.
    """
    from omnigent_client._errors import (
        InvalidInputError,
        StaleCursorError,
        raise_for_status,
    )

    body = {
        "error": {
            "code": "stale_cursor",
            "message": "pagination cursor 'msg_gone' no longer exists",
        }
    }
    with pytest.raises(StaleCursorError) as exc_info:
        raise_for_status(400, body)

    assert exc_info.value.status_code == 400
    assert exc_info.value.code == "stale_cursor"
    assert isinstance(exc_info.value, InvalidInputError)


def test_raise_for_status_plain_400_is_not_a_stale_cursor() -> None:
    """An ordinary 400 must not be mistaken for a restartable cursor."""
    from omnigent_client._errors import (
        InvalidInputError,
        StaleCursorError,
        raise_for_status,
    )

    body = {"error": {"code": "invalid_input", "message": "bad limit"}}
    with pytest.raises(InvalidInputError) as exc_info:
        raise_for_status(400, body)

    assert not isinstance(exc_info.value, StaleCursorError)
