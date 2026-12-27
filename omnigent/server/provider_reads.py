"""Bounded, read-only requests to a provider's API as one connected account.

Each request has a timeout and is sent at most once, never retried or slept on. Its
answer is kept up to a cap on its decoded bytes and parsed once. A rate limit seen on
an account's request, in its status, headers or body, pauses that account's later
requests until the provider's retry window ends; a paused request fails without sending.
"""

from __future__ import annotations

import json
import math
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

import httpx
from cachetools import LRUCache

from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.factory.connectors.types import ResponseClass, classify_response
from omnigent.util.http_retry import parse_retry_after

#: Longest one request may wait for each step of its answer, in seconds.
READ_TIMEOUT_S = 6.0
#: Longest a caller's batch of reads may take, in seconds.
READ_DEADLINE_S = 15.0
#: Most decoded bytes of one answer that are kept. The largest pages read are GitHub's check
#: runs and commit statuses, 100 to a page; 100 runs whose output summaries all reach
#: GitHub's 65,535-character limit are about 6.5 MB, so normal pages fit.
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
#: Most bytes of an answer with status 400 or more that are parsed for its message.
_ERROR_BODY_MAX_BYTES = 64 * 1024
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


@dataclass(frozen=True)
class Answer:
    """A provider's answer to one request."""

    status: int
    headers: httpx.Headers
    #: The decoded JSON body; ``None`` when it isn't JSON or is over the size cap.
    body: Any
    #: ``ok`` only for a 200 with a JSON body; any other answer classified as ok is ``failed``.
    outcome: ResponseClass


def client(
    base_url: str, *, transport: httpx.AsyncBaseTransport | None = None
) -> httpx.AsyncClient:
    """A client for *base_url* whose requests time out; *transport* is for tests."""
    return httpx.AsyncClient(base_url=base_url, timeout=READ_TIMEOUT_S, transport=transport)


def rate_limit_pause_s(
    headers: Mapping[str, str], *, epoch_now: float, fallback_s: float
) -> float:
    """Bound a provider cooldown, falling back when its timing cannot pause reads."""
    pause = fallback_s
    if "retry-after" in headers:
        pause = parse_retry_after(headers["retry-after"]) or fallback_s
    # The reset header times only a spent allowance, not a secondary limit.
    elif headers.get("x-ratelimit-remaining") == "0":
        try:
            pause = float(headers.get("x-ratelimit-reset", "")) - epoch_now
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
) -> Answer | None:
    """GET *path*, or POST the GraphQL *query* to it, as *scope*'s account.

    :param scope: The account whose rate limit pauses this request; ``None`` for
        requests without credentials, which no account's pause covers.
    :returns: The answer, or ``None`` when the request couldn't be sent. An answer
        over :data:`MAX_RESPONSE_BYTES`, or whose body can't be classified, is ``failed``
        without a body; ``send`` itself pauses no account for it.
    :raises ProviderReadError: ``rate_limited`` while *scope* is paused, before
        sending; ``timeout`` when the provider didn't answer in time.
    """
    if scope is not None and now() < _rate_limited_until.get(scope, float("-inf")):
        raise ProviderReadError(path, reason="rate_limited")
    method = "GET" if query is None else "POST"
    try:
        async with http.stream(method, path, headers=headers, json=query) as response:
            content = bytearray()
            async for chunk in response.aiter_bytes():
                if len(content) + len(chunk) > MAX_RESPONSE_BYTES:
                    return Answer(response.status_code, response.headers, None, "failed")
                content.extend(chunk)
    except httpx.TimeoutException as exc:
        raise ProviderReadError(path, reason="timeout") from exc
    except httpx.HTTPError:
        return None
    try:
        # Past the budget, an error answer is classified by its status and headers alone.
        small = response.status_code < 400 or len(content) <= _ERROR_BODY_MAX_BYTES
        body = json.loads(content) if small else None
    except (ValueError, RecursionError):
        body = None
    try:
        outcome = classify_response(body, response.status_code, headers=response.headers)
    except (AttributeError, TypeError):  # A body whose ``errors`` aren't a list of objects.
        return Answer(response.status_code, response.headers, None, "failed")
    if outcome == "ok" and (response.status_code != 200 or body is None):
        outcome = "failed"
    if scope is not None and outcome == "rate_limited":
        until = now() + rate_limit_pause_s(
            response.headers, epoch_now=time.time(), fallback_s=_RATE_LIMIT_PAUSE_S
        )
        _rate_limited_until[scope] = max(_rate_limited_until.get(scope, until), until)
    return Answer(response.status_code, response.headers, body, outcome)


def clear_pauses() -> None:
    """Forget every account's rate-limit pause (tests)."""
    _rate_limited_until.clear()
