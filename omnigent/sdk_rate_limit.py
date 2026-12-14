"""Wait out a server rate limit in the CLI's SDK client, then re-send the request.

The REPL, ``omnigent run`` and the session pickers reach the server through
:func:`omnigent.cli_auth.open_sdk_client`, whose transport is wrapped in
:class:`RateLimitRetryTransport`. A 429 means the server did not take the request, so
re-sending a write doesn't apply it twice. An administrator ban (403) and every other
response pass straight through.

With the ``transient_error_retries`` feature on (``OMNIGENT_FEATURES``), the same budget
also rides out a 502, 503 or 504, a reset or a read timeout on a read or an idempotent
write, and a connect failure on any request: the gateway answers those during a server
rollout, and a person shouldn't see the command fail for them.
"""

from __future__ import annotations

import asyncio
import contextvars
import math
import sys
import time

import httpx

from omnigent.util.http_retry import retry_wait_seconds, transient_failure

#: How long one request keeps being re-sent before its last 429 is returned.
RATE_LIMIT_RETRY_BUDGET_S = 60.0
_INITIAL_BACKOFF_S = 1.0
_MAX_BACKOFF_S = 30.0

_quiet = contextvars.ContextVar("quiet_rate_limit_retries", default=False)
_clock = time.monotonic
_sleep = asyncio.sleep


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
        self._transient = _transient_retries_enabled()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        """Send *request*, waiting out each 429 while the retry budget lasts.

        With ``transient_error_retries`` on, transient failures (see
        :func:`~omnigent.util.http_retry.transient_failure`) are waited out the same way.

        :param request: The request to send.
        :returns: The first response that isn't a re-sendable failure, else the last one.
        :raises httpx.TransportError: The last transport failure, once the budget is spent.
        """
        deadline: float | None = None
        while True:
            response: httpx.Response | None = None
            try:
                response = await self._transport.handle_async_request(request)
            except httpx.TransportError as error:
                if not (
                    self._transient
                    and transient_failure(request.method, error=error)
                    and _resendable(request)
                ):
                    raise
                failure: httpx.TransportError | None = error
            else:
                failure = None
                status = response.status_code
                retryable = status == 429 or (
                    self._transient and transient_failure(request.method, status=status)
                )
                if not retryable:
                    self._backoff_s = _INITIAL_BACKOFF_S
                    return response
                if not _resendable(request):
                    return response
            now = _clock()
            deadline = deadline or now + RATE_LIMIT_RETRY_BUDGET_S
            delay = retry_wait_seconds(response, backoff=self._backoff_s)
            self._backoff_s = min(self._backoff_s * 2, _MAX_BACKOFF_S)
            if now + delay > deadline:
                if response is None:
                    assert failure is not None
                    raise failure
                return response
            if response is not None:
                await response.aclose()
            if not _quiet.get():
                print(
                    f"{_wait_reason(response)}; retrying in {math.ceil(delay)} s.",
                    file=sys.stderr,
                    flush=True,
                )
            await _sleep(delay)

    async def aclose(self) -> None:
        """Close the wrapped transport."""
        await self._transport.aclose()


def _wait_reason(response: httpx.Response | None) -> str:
    if response is None:
        return "Couldn't reach the server"
    if response.status_code == 429:
        return "Rate limited by the server"
    return f"Server temporarily unavailable ({response.status_code})"


def _transient_retries_enabled() -> bool:
    """Whether this process's ``OMNIGENT_FEATURES`` turns on transient-error retries."""
    from omnigent.server.feature_flags import Feature, resolve_feature_flags

    try:
        return resolve_feature_flags().enabled(Feature.TRANSIENT_ERROR_RETRIES)
    except ValueError:
        return False  # an unreadable OMNIGENT_FEATURES leaves the feature off
