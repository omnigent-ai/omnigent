"""Shared helpers for bounded HTTP retry delays."""

from __future__ import annotations

import asyncio
import json
import math
import random
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx

_clock = time.monotonic
_sleep = asyncio.sleep


def clearly_unaccepted(error: httpx.HTTPError) -> bool:
    """Whether the connection failed before a request could be sent."""
    return isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout))


async def retry_unaccepted[T](
    operation: Callable[[float], Awaitable[T]],
    *,
    budget: float,
    retryable: Callable[[httpx.HTTPError], bool] = clearly_unaccepted,
) -> T:
    """Retry clearly unaccepted requests within one deadline, including request time.

    The operation receives the remaining timeout. A caller may recognize explicit
    server refusals, but an HTTP status alone cannot prove a write was not accepted.
    Ambiguous failures propagate immediately so a write without a key is never replayed.
    """
    deadline = _clock() + budget
    backoff = 0.5
    while True:
        remaining = deadline - _clock()
        try:
            async with asyncio.timeout(remaining):
                return await operation(remaining)
        except httpx.HTTPError as error:
            if not retryable(error):
                raise
            remaining = deadline - _clock()
            response = error.response if isinstance(error, httpx.HTTPStatusError) else None
            delay = jittered_retry_delay(response, backoff=backoff, max_delay=remaining)
            if delay is None or delay >= remaining:
                raise
            await _sleep(delay)
            if _clock() >= deadline:
                raise
            backoff = min(backoff * 2, 5.0)


def bounded_retry_after_seconds(
    response: httpx.Response,
    *,
    fallback: float,
    max_delay: float,
) -> float:
    """Return a bounded ``Retry-After`` delay, or the fallback.

    A zero or past hint uses the fallback, so repeated hints cannot cause
    back-to-back retries.
    """
    delay = _retry_after_seconds(response)
    return fallback if delay is None else min(delay, max_delay)


def jittered_retry_delay(
    response: httpx.Response | None,
    *,
    backoff: float,
    max_delay: float,
) -> float | None:
    """Add jitter without retrying before a server's ``Retry-After`` hint.

    Return ``None`` if the hint exceeds the caller's wait limit, so the caller
    can stop retrying instead of shortening the server's requested delay.
    """
    retry_after = _retry_after_seconds(response) if response is not None else None
    delay = max(backoff, retry_after or 0.0)
    if delay > max_delay:
        return None
    return delay + random.uniform(0.0, min(backoff, max_delay - delay))


def _retry_after_seconds(response: httpx.Response) -> float | None:
    return parse_retry_after(response.headers.get("retry-after"))


def parse_retry_after(value: str | None) -> float | None:
    """Return a ``Retry-After`` header value in seconds, or ``None`` when unusable.

    :param value: The header value, delta-seconds or an HTTP date, e.g. ``"3"``.
    :returns: A positive delay, e.g. ``3.0``; ``None`` for a missing, malformed,
        zero or past value.
    """
    if value is None:
        return None
    try:
        delay = float(value)
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(value)
        except (TypeError, ValueError, OverflowError):
            return None
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=UTC)
        delay = (retry_at - datetime.now(UTC)).total_seconds()
    if not math.isfinite(delay) or delay <= 0:
        return None
    return delay


def close_reason_retry_after(reason: str | None) -> float | None:
    """Return the ``retry_after_s`` hint from a rate-limit WebSocket close reason.

    Servers close a rate-limited socket with 1013 and a compact JSON reason,
    e.g. ``{"code": "rate_limited", "limit": "ws_messages", "retry_after_s": 5}``.

    :param reason: The close reason text, or ``None``.
    :returns: The positive hint in seconds, or ``None`` when the reason carries none.
    """
    if not reason:
        return None
    try:
        payload = json.loads(reason)
    except ValueError:
        return None
    hint = payload.get("retry_after_s") if isinstance(payload, dict) else None
    if isinstance(hint, bool) or not isinstance(hint, (int, float)):
        return None
    delay = float(hint)
    return delay if math.isfinite(delay) and delay > 0 else None
