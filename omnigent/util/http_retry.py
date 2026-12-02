"""Bounded HTTP read retries and retry-delay helpers."""

from __future__ import annotations

import asyncio
import math
import random
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

_TRANSIENT_READ_STATUSES = frozenset({408, 429, 499, 500, 502, 503, 504})
_sleep = asyncio.sleep


async def get_with_transient_retry(
    client: httpx.AsyncClient,
    url: str,
    *,
    delays_s: tuple[float, ...] = (0.5, 1.0, 2.0),
    max_retry_after_s: float = 2.0,
    **kwargs: Any,
) -> httpx.Response:
    """Retry an idempotent GET within a bounded schedule, returning its final response.

    Authentication and missing-resource responses stop immediately. Cancellation
    propagates; exhausted transport failures retain their original exception.
    ``Retry-After`` pauses use the same bounded policy as native launch requests.
    """
    for attempt in range(len(delays_s) + 1):
        response: httpx.Response | None = None
        try:
            response = await client.get(url, **kwargs)
        except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError):
            if attempt == len(delays_s):
                raise
        else:
            if response.status_code not in _TRANSIENT_READ_STATUSES or attempt == len(delays_s):
                return response
        delay = delays_s[attempt]
        if response is not None:
            delay = bounded_retry_after_seconds(
                response, fallback=delay, max_delay=max_retry_after_s
            )
        await _sleep(delay)
    raise AssertionError("unreachable GET retry state")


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
    value = response.headers.get("retry-after")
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
