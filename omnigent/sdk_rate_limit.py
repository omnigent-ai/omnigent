"""Wait out a server rate limit in the CLI's SDK client, then re-send the request.

The REPL, ``omnigent run`` and the session pickers reach the server through
:func:`omnigent.cli_auth.open_sdk_client`, whose transport is wrapped in
:class:`RateLimitRetryTransport`. A 429 means the server did not take the request, so
re-sending a write doesn't apply it twice. Only a 429 is retried: an administrator ban
(403) and every other response pass straight through.
"""

from __future__ import annotations

import asyncio
import contextvars
import math
import random
import sys
import time

import httpx

from omnigent.util.http_retry import bounded_retry_after_seconds

#: How long one request keeps being re-sent before its last 429 is returned.
RATE_LIMIT_RETRY_BUDGET_S = 60.0
_INITIAL_BACKOFF_S = 1.0
_MAX_BACKOFF_S = 30.0

_quiet = contextvars.ContextVar("quiet_rate_limit_retries", default=False)
_clock = time.monotonic
_sleep = asyncio.sleep


def retry_wait_seconds(
    response: httpx.Response | None,
    *,
    backoff: float,
    max_hint: float = 120.0,
    hint_jitter: float = 0.2,
) -> float:
    """Return a jittered wait before re-sending a rate-limited request.

    Half to all of *backoff*, or the response's ``Retry-After`` (capped at *max_hint*)
    plus up to *hint_jitter* of it, whichever is longer.

    :param response: The 429 response, or ``None``.
    :param backoff: The current backoff step in seconds, e.g. ``4.0``.
    :param max_hint: Longest server hint honored, in seconds.
    :param hint_jitter: Fraction of the hint added at most, e.g. ``0.2``.
    :returns: Seconds to wait.
    """
    wait = backoff * (1 + random.random()) / 2
    hint = 0.0
    if response is not None:
        hint = bounded_retry_after_seconds(response, fallback=0.0, max_delay=max_hint)
    if hint > 0:
        wait = max(wait, hint * (1 + random.random() * hint_jitter))
    return wait


def quiet_context() -> contextvars.Context:
    """A copy of the current context whose rate-limited requests are retried silently.

    For background work the user didn't ask for, e.g.
    ``asyncio.create_task(poll(), context=quiet_context())``.
    """
    context = contextvars.copy_context()
    context.run(_quiet.set, True)
    return context


def _resendable(request: httpx.Request) -> bool:
    """Whether *request*'s body can be sent again: in memory, or files httpx re-reads."""
    from omnigent.session_host import _resends_from_its_files

    return isinstance(request.stream, httpx.ByteStream) or _resends_from_its_files(request.stream)


class RateLimitRetryTransport(httpx.AsyncBaseTransport):
    """Re-send a request the server answered with 429, for up to the retry budget.

    Each wait is the larger of the server's ``Retry-After`` and a jittered backoff that
    doubles on every 429, across requests, until a response that isn't one. A request
    whose next wait would pass :data:`RATE_LIMIT_RETRY_BUDGET_S`, or whose streamed body
    can't be re-read, gets its 429 back.

    :param transport: The transport requests go through, e.g. the session router.
    """

    def __init__(self, transport: httpx.AsyncBaseTransport) -> None:
        self._transport = transport
        self._backoff_s = _INITIAL_BACKOFF_S

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        """Send *request*, waiting out each 429 while the retry budget lasts.

        :param request: The request to send.
        :returns: The first response that isn't a re-sendable 429, else the last 429.
        """
        deadline: float | None = None
        while True:
            response = await self._transport.handle_async_request(request)
            if response.status_code != 429:
                self._backoff_s = _INITIAL_BACKOFF_S
                return response
            if not _resendable(request):
                return response
            now = _clock()
            deadline = deadline or now + RATE_LIMIT_RETRY_BUDGET_S
            delay = retry_wait_seconds(response, backoff=self._backoff_s)
            self._backoff_s = min(self._backoff_s * 2, _MAX_BACKOFF_S)
            if now + delay > deadline:
                return response
            await response.aclose()
            if not _quiet.get():
                print(
                    f"Rate limited by the server; retrying in {math.ceil(delay)} s.",
                    file=sys.stderr,
                    flush=True,
                )
            await _sleep(delay)

    async def aclose(self) -> None:
        """Close the wrapped transport."""
        await self._transport.aclose()
