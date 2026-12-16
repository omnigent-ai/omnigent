"""Typed exceptions for the omnigent client."""

from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx

_BODY_PREVIEW_CHARS = 200

STALE_CURSOR_CODE = "stale_cursor"
"""Server error code for a pagination cursor whose row is gone."""


class OmnigentError(Exception):
    """Base exception for all omnigent client errors."""

    def __init__(self, message: str, status_code: int | None = None, code: str | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code


class AgentNotFoundError(OmnigentError):
    """Agent name or ID not found (HTTP 404)."""


class ResponseNotFoundError(OmnigentError):
    """Response ID not found (HTTP 404)."""


class FileNotFoundError(OmnigentError):
    """File ID not found (HTTP 404)."""


class ConversationNotFoundError(OmnigentError):
    """Conversation ID not found (HTTP 404)."""


class InvalidInputError(OmnigentError):
    """Bad request — invalid input, missing fields, etc. (HTTP 400)."""


class StaleCursorError(InvalidInputError):
    """
    A pagination cursor no longer resolves (HTTP 400, ``stale_cursor``).

    Raised when an ``after``/``before`` cursor names a row that has since
    been deleted, so the server cannot compute the keyset bound and refuses
    to guess. Enumeration cannot continue from this cursor — restart the
    walk from the first page, with no cursor, and de-duplicate by id if the
    caller keeps results across the restart.

    Subclasses :class:`InvalidInputError` so existing ``except
    InvalidInputError`` handlers keep catching it.
    """


class ConflictError(OmnigentError):
    """Resource conflict — duplicate name, stale state, etc. (HTTP 409)."""


class BundleInvalidError(OmnigentError):
    """Agent bundle is invalid — corrupt tarball, bad config, etc. (HTTP 400)."""


class RateLimitedError(OmnigentError):
    """Request was rate-limited (HTTP 429) — transient, safe to retry.

    :param retry_after_s: Seconds the server asked to wait, from its ``Retry-After``
        header or else the error body's ``limit.retry_after_s``; ``None`` when it named
        no wait.
    """

    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        code: str | None = None,
        *,
        retry_after_s: float | None = None,
    ):
        super().__init__(message, status_code, code)
        self.retry_after_s = retry_after_s


class ServerError(OmnigentError):
    """Internal server error (HTTP 5xx)."""


class ToolCallDenied(Exception):
    """Raised by ``on_tool_call_start`` hook to deny a client-side tool call.

    The exception message is sent back to the agent as the tool's output,
    so the agent knows the call was denied and can adapt.
    """


def raise_for_status(
    status_code: int,
    body: dict[str, object] | str,
    headers: Mapping[str, str] | None = None,
) -> None:
    """Raise a typed exception based on HTTP status code and error body.

    Uses the server's error ``code`` field for classification when
    available, falling back to status code only. Never relies on
    substring matching in error messages. *headers*, the response's,
    supply a 429's ``Retry-After``.
    """
    if status_code < 400:
        return

    if isinstance(body, dict):
        error = body.get("error", {})
        if isinstance(error, dict):
            code = str(error.get("code", ""))
            message = str(error.get("message", str(body)))
        else:
            code = ""
            message = str(body)
    else:
        code = ""
        message = str(body)

    # Use the server's error code for precise classification.
    _CODE_MAP: dict[str, type[OmnigentError]] = {
        "not_found": OmnigentError,
        "invalid_input": InvalidInputError,
        "conflict": ConflictError,
        "server_error": ServerError,
    }

    if status_code == 404:
        # 404 is always "not found" — the specific type (agent, response,
        # file, conversation) is determined by the endpoint the caller
        # hit, not the error message. Callers can catch the base
        # OmnigentError or the specific subclass at the call site.
        raise OmnigentError(message, status_code, code)

    if status_code == 409:
        raise ConflictError(message, status_code, code)

    if code == STALE_CURSOR_CODE:
        # Classified by code, not status: a stale cursor is recoverable
        # (restart the walk) where a generic 400 is not.
        raise StaleCursorError(message, status_code, code)

    if status_code == 400:
        raise InvalidInputError(message, status_code, code)

    if status_code == 429:
        retry_after_s = _retry_after_s(headers, body)
        when = f"in {math.ceil(retry_after_s)} s" if retry_after_s else "shortly"
        raise RateLimitedError(
            f"Rate limited by the server; retry {when}.",
            status_code,
            code,
            retry_after_s=retry_after_s,
        )

    if status_code >= 500:
        raise ServerError(message, status_code, code)

    raise OmnigentError(message, status_code, code)


def _retry_after_s(
    headers: Mapping[str, str] | None, body: dict[str, object] | str
) -> float | None:
    """The wait a 429 asks for: ``Retry-After`` (seconds or an HTTP date), else the body's."""
    value = headers.get("retry-after") if headers is not None else None
    if value is not None:
        try:
            seconds = float(value)
        except ValueError:
            try:
                retry_at = parsedate_to_datetime(value)
            except (TypeError, ValueError, OverflowError):
                retry_at = None
            if retry_at is not None:
                if retry_at.tzinfo is None:
                    retry_at = retry_at.replace(tzinfo=UTC)
                seconds = (retry_at - datetime.now(UTC)).total_seconds()
            else:
                seconds = math.nan
        if math.isfinite(seconds) and seconds > 0:
            return seconds
    error = body.get("error") if isinstance(body, dict) else None
    limit = error.get("limit") if isinstance(error, dict) else None
    hint = limit.get("retry_after_s") if isinstance(limit, dict) else None
    if isinstance(hint, (int, float)) and not isinstance(hint, bool):
        if math.isfinite(hint) and hint > 0:
            return float(hint)
    return None


def response_body(resp: httpx.Response) -> dict[str, object] | str:
    """
    Decode an HTTP response body for status handling.

    Server errors and proxy/auth failures are not guaranteed to
    return JSON. This helper preserves structured JSON error
    envelopes when available and falls back to raw response text
    otherwise.

    :param resp: HTTP response returned by httpx.
    :returns: Parsed JSON object, or raw text when the body is not
        a JSON object.
    """
    try:
        data = resp.json()
    except ValueError:
        return resp.text
    if isinstance(data, dict):
        return data
    return resp.text


def require_json_object(resp: httpx.Response, endpoint: str) -> dict[str, object]:
    """
    Check the HTTP status and decode a successful response as a JSON object.

    A non-JSON success response can signal a protocol, base URL or auth
    problem. Report the status, content type and a short body preview
    instead of leaking ``JSONDecodeError``.

    :param resp: HTTP response returned by httpx.
    :param endpoint: Human-readable endpoint label, e.g.
        ``"GET /v1/conversations"``.
    :returns: Parsed JSON object body.
    :raises OmnigentError: On HTTP errors or if the body is not a JSON object.
    """
    # Parsing an error envelope eagerly would decode large snapshots and pages twice.
    if resp.status_code >= 400:
        raise_for_status(resp.status_code, response_body(resp), resp.headers)
    try:
        data = resp.json()
    except ValueError as exc:
        content_type = resp.headers.get("content-type")
        content_type_detail = (
            f"content-type={content_type}"
            if content_type is not None
            else "no content-type header"
        )
        preview = _response_text_preview(resp.text)
        raise OmnigentError(
            f"{endpoint} returned non-JSON response "
            f"(status={resp.status_code}, {content_type_detail}): {preview}",
            resp.status_code,
        ) from exc
    if not isinstance(data, dict):
        raise OmnigentError(
            f"{endpoint} returned JSON {type(data).__name__}, expected object",
            resp.status_code,
        )
    return data


def _response_text_preview(text: str) -> str:
    """
    Return a compact, single-line response body preview.

    :param text: Raw response text from HTTPX.
    :returns: Whitespace-normalized body preview, capped at
        ``_BODY_PREVIEW_CHARS`` characters, or ``"<empty body>"``.
    """
    preview = " ".join(text.split())[:_BODY_PREVIEW_CHARS]
    if preview:
        return preview
    return "<empty body>"
