"""Bounded, read-only requests to a provider's API as one connected account.

Each request has a timeout and is sent at most once, never retried or slept on.
A rate limit seen on an account's request pauses that account's later requests
until the provider's retry window ends; a paused request fails without sending.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from typing import Any

import httpx
from cachetools import LRUCache

from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.util.http_retry import is_rate_limited, parse_retry_after

#: Longest one request may wait for each step of its answer, in seconds.
READ_TIMEOUT_S = 6.0
#: Longest pause a provider's rate-limit headers may set.
PAUSE_MAX_S = 3600.0
_RATE_LIMIT_PAUSE_S = 60.0

# Until when each account's requests are paused for a rate limit, on the caller's clock.
_rate_limited_until: WorkspaceScopedCache[str, float] = WorkspaceScopedCache(
    lambda: LRUCache(maxsize=4096)
)


class ProviderReadError(Exception):
    """The provider didn't answer a request."""

    def __init__(self, path: str, *, reason: str = "provider_error") -> None:
        super().__init__(path)
        self.reason = reason


def client(
    base_url: str, *, transport: httpx.AsyncBaseTransport | None = None
) -> httpx.AsyncClient:
    """A client for *base_url* whose requests time out; *transport* is for tests."""
    return httpx.AsyncClient(base_url=base_url, timeout=READ_TIMEOUT_S, transport=transport)


def rate_limit_pause_s(response: httpx.Response, *, epoch_now: float, fallback_s: float) -> float:
    """Bound a provider cooldown, falling back when its timing cannot pause reads."""
    if "retry-after" in response.headers:
        pause = parse_retry_after(response.headers["retry-after"]) or fallback_s
    else:
        try:
            pause = float(response.headers.get("x-ratelimit-reset", "")) - epoch_now
        except ValueError:
            pause = fallback_s
    if not math.isfinite(pause) or pause <= 0:
        pause = fallback_s
    return min(pause, PAUSE_MAX_S)


async def send(
    http: httpx.AsyncClient,
    path: str,
    *,
    headers: dict[str, str],
    scope: str | None,
    query: dict[str, Any] | None = None,
    now: Callable[[], float] = time.monotonic,
) -> httpx.Response | None:
    """GET *path*, or POST the GraphQL *query* to it, as *scope*'s account.

    :param scope: The account whose rate limit pauses this request; ``None`` for
        requests without credentials, which no account's pause covers.
    :returns: The response, or ``None`` when the request couldn't be sent.
    :raises ProviderReadError: ``rate_limited`` while *scope* is paused, before
        sending; ``timeout`` when the provider didn't answer in time.
    """
    if scope is not None and now() < _rate_limited_until.get(scope, float("-inf")):
        raise ProviderReadError(path, reason="rate_limited")
    try:
        if query is None:
            response = await http.get(path, headers=headers)
        else:
            response = await http.post(path, headers=headers, json=query)
    except httpx.TimeoutException as exc:
        raise ProviderReadError(path, reason="timeout") from exc
    except httpx.HTTPError:
        return None
    if scope is not None and is_rate_limited(response.status_code, response.headers):
        until = now() + rate_limit_pause_s(
            response, epoch_now=time.time(), fallback_s=_RATE_LIMIT_PAUSE_S
        )
        _rate_limited_until[scope] = max(_rate_limited_until.get(scope, until), until)
    return response


def clear_pauses() -> None:
    """Forget every account's rate-limit pause (tests)."""
    _rate_limited_until.clear()
