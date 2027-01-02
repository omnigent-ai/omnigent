"""Shared helpers for bounded HTTP retry delays."""

from __future__ import annotations

import asyncio
import json
import math
import random
import time
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx

_clock = time.monotonic
_sleep = asyncio.sleep


def clearly_unaccepted(error: httpx.HTTPError) -> bool:
    """Whether the connection failed before a request could be sent."""
    return isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout))


#: Statuses a gateway or a busy server answers without doing the work: safe to re-send
#: a read or an idempotent write (transient-error retry policy, section 1).
TRANSIENT_STATUSES = frozenset({502, 503, 504})
#: Methods that have the same effect sent twice as once.
IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "PUT", "DELETE"})


def transient_failure(
    method: str,
    *,
    status: int | None = None,
    error: httpx.HTTPError | None = None,
    url: httpx.URL | str | None = None,
) -> bool:
    """Whether a request of *method* may be re-sent after this failure.

    A connect failure sent nothing, so any request may go again, except to this machine:
    a refused loopback connection means no local server is running, not a rollout blip.
    A 502, 503 or 504, or a reset or a read timeout before the response arrives, leaves a
    write's outcome unknown, so only reads and idempotent writes go again.

    :param method: The request's HTTP method, e.g. ``"GET"``.
    :param status: The response status, e.g. ``503``; ``None`` for a transport failure.
    :param error: The transport failure, e.g. an ``httpx.ReadTimeout``.
    :param url: The request's URL, e.g. ``"http://127.0.0.1:28700/v1/sessions"``;
        defaults to the one *error* carries.
    :returns: ``True`` when the policy re-sends it.
    """
    if error is not None and clearly_unaccepted(error):
        return not _is_loopback(url if url is not None else _failed_url(error))
    if method.upper() not in IDEMPOTENT_METHODS:
        return False
    if error is not None:
        return isinstance(
            error,
            (httpx.ReadError, httpx.ReadTimeout, httpx.RemoteProtocolError, httpx.WriteError),
        )
    return status in TRANSIENT_STATUSES


def _failed_url(error: httpx.HTTPError) -> httpx.URL | None:
    """Return the URL of the request *error* failed, or ``None`` when it carries none."""
    try:
        return error.request.url
    except RuntimeError:  # raised below the client, before httpx attaches the request
        return None


def _is_loopback(url: httpx.URL | str | None) -> bool:
    """Whether *url* addresses this machine, e.g. ``http://127.0.0.1:28700``."""
    from omnigent_client._http import is_loopback_url

    return url is not None and is_loopback_url(str(url))


def transient_retries_enabled() -> bool:
    """Whether this process's ``OMNIGENT_FEATURES`` turns on ``transient_error_retries``."""
    from omnigent.server.feature_flags import Feature, resolve_feature_flags

    try:
        return resolve_feature_flags().enabled(Feature.TRANSIENT_ERROR_RETRIES)
    except ValueError:
        return False  # an unreadable OMNIGENT_FEATURES leaves the feature off


def transient_wait_reason(response: httpx.Response | None) -> str:
    """Say why a CLI request waits before it is sent again, e.g. ``"Rate limited by the server"``.

    :param response: The failed response, or ``None`` for a transport failure.
    """
    if response is None:
        return "Couldn't reach the server"
    if response.status_code == 429:
        return "Rate limited by the server"
    return f"Server temporarily unavailable ({response.status_code})"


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


def retry_wait_seconds(
    response: httpx.Response | None,
    *,
    backoff: float,
    max_hint: float = 120.0,
    hint_jitter: float = 0.2,
) -> float:
    """Return a jittered wait before retrying a failed request, for loops that never give up.

    The wait is half to all of *backoff*, so a capped schedule keeps its jitter at the
    cap. A ``Retry-After`` on *response* is a floor: capped at *max_hint* and spread over
    the following *hint_jitter* fraction so clients told the same hint don't return
    together. A repeated short hint still lets the caller's backoff grow.

    :param response: The failed response, or ``None`` for a transport failure.
    :param backoff: The caller's current backoff step in seconds, e.g. ``4.0``.
    :param max_hint: Longest server hint honored, in seconds.
    :param hint_jitter: Fraction of the hint added at most, e.g. ``0.2``.
    :returns: Seconds to wait.
    """
    wait = backoff * (1 + random.random()) / 2
    hint = _retry_after_seconds(response) if response is not None else None
    if hint is not None:
        wait = max(wait, min(hint, max_hint) * (1 + random.random() * hint_jitter))
    return wait


async def wait_out_rate_limits(
    send: Callable[[], Awaitable[httpx.Response]],
    *,
    budget_s: float = 60.0,
    base_s: float = 1.0,
    max_s: float = 60.0,
) -> httpx.Response:
    """Send a request, sending it again after each 429 until *budget_s* runs out.

    Each wait comes from :func:`retry_wait_seconds`: ``Retry-After`` is a floor and the
    jittered backoff doubles from *base_s* to *max_s*, so a repeated short hint still
    spaces the sends out. A backoff that would end past the budget is cut short, so a
    last send goes out as the budget ends; a ``Retry-After`` past it stops at once.

    With the ``transient_error_retries`` feature on (``OMNIGENT_FEATURES``), a failure
    :func:`transient_failure` allows for the request's method is waited out the same way:
    a 502, 503 or 504, a reset or a read timeout on a read or an idempotent write, and a
    connect failure to another machine on any request. A write without a key, such as a
    ``POST``, is never sent again after its outcome became unknown. *send* is expected to
    read the whole response, as ``client.get(path)`` does, so a read failed partway is
    sent again in full, and not follow redirects: a response that followed one isn't
    waited out, but a redirect followed inside *send* can't be told apart from a direct
    request when it fails in transport. The feature is read at each transient failure and
    again before its resend.

    :param send: Builds and sends one attempt, e.g. ``lambda: client.get(path)``.
    :param budget_s: Seconds to keep trying, counted from the first send, e.g. ``60.0``.
    :param base_s: First backoff step in seconds, e.g. ``1.0``.
    :param max_s: Largest backoff step in seconds, e.g. ``60.0``.
    :returns: The first response that isn't a 429 or a re-sendable failure, else the
        last one.
    :raises httpx.TransportError: The last transport failure, once it isn't re-sendable
        or the budget is spent.
    """
    deadline = _clock() + budget_s
    backoff = base_s
    last_send = False
    while True:
        response: httpx.Response | None = None
        failure: httpx.TransportError | None = None
        try:
            response = await send()
        except httpx.TransportError as error:
            # A failure that took the whole budget, such as a read timeout, ends it.
            if last_send or not _transient_send_failure(error=error) or _clock() >= deadline:
                raise
            failure = error
        else:
            limited = response.status_code == 429
            if last_send or not (limited or _transient_send_failure(response=response)):
                return response
            if not limited and _clock() >= deadline:
                return response
        remaining = deadline - _clock()
        if response is not None and (_retry_after_seconds(response) or 0.0) > remaining:
            return response
        wait = retry_wait_seconds(response, backoff=backoff, max_hint=remaining)
        if wait >= remaining:
            wait, last_send = remaining, True
        backoff = min(backoff * 2, max_s)
        if response is not None:
            await response.aclose()
        await _sleep(wait)
        if (response is None or response.status_code != 429) and not transient_retries_enabled():
            # Turned off during the wait: hand back the failure instead of sending again.
            if response is None:
                assert failure is not None
                raise failure
            return response


def _transient_send_failure(
    *, response: httpx.Response | None = None, error: httpx.TransportError | None = None
) -> bool:
    """Whether :func:`wait_out_rate_limits` sends again after this failure.

    The method comes from the request the response or error carries; without one, the
    failure isn't re-sent. The feature is read at each failure, so it applies from the
    moment it is turned on.
    """
    status = response.status_code if response is not None else None
    if response is not None and status not in TRANSIENT_STATUSES:
        return False
    carrier = response if response is not None else error
    if carrier is None:
        return False
    try:
        request = carrier.request
        # After a redirect the failure is the redirected request's, not the original
        # write's, so it doesn't say whether that write was taken.
        if response is not None and response.history:
            return False
    except (AttributeError, RuntimeError):  # a stand-in or one built without a request
        return False
    return (
        transient_failure(request.method, status=status, error=error, url=request.url)
        and transient_retries_enabled()
    )


class RateLimitGate:
    """Hold back every request from one client while a rate limit lasts.

    Each 429 the client receives sets a wait with :func:`retry_wait_seconds`. Its
    backoff doubles from *base_s* up to *max_s* on every consecutive 429, whichever
    request received it, so new requests don't restart the backoff at its fastest
    step. Only a successful request resets it.

    :param base_s: First backoff step in seconds, e.g. ``1.0``.
    :param max_s: Largest backoff step in seconds, e.g. ``60.0``.
    """

    def __init__(self, *, base_s: float = 1.0, max_s: float = 60.0) -> None:
        self._base_s = base_s
        self._max_s = max_s
        self._strikes = 0
        self._until = 0.0

    def remaining_s(self) -> float:
        """Return how many seconds requests must still wait, or ``0.0``."""
        return max(0.0, self._until - _clock())

    def record_rate_limit(self, response: httpx.Response) -> float:
        """Record a 429 *response*; return the wait it set for every request."""
        backoff = min(self._base_s * 2 ** min(self._strikes, 32), self._max_s)
        self._strikes += 1
        wait = retry_wait_seconds(response, backoff=backoff)
        self._until = max(self._until, _clock() + wait)
        return wait

    def reset(self) -> None:
        """Restart the backoff after a request succeeded."""
        self._strikes = 0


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


def is_rate_limited(status: int, headers: Mapping[str, str], *, message: str = "") -> bool:
    """Whether a 429, or a 403 with rate-limit headers or *message*, is a provider's throttle.

    A 403 without those signs is a refusal, not a rate limit.
    """
    if status != 403:
        return status == 429
    lowered = {key.lower(): value for key, value in headers.items()}
    return (
        lowered.get("x-ratelimit-remaining") == "0"
        or "retry-after" in lowered
        or "rate limit" in message.lower()
    )


def rate_limit_close_hint(reason: str | None) -> tuple[bool, float | None]:
    """Return whether a 1013 close reason is a server rate limit, and its hint.

    Rate-limited and shed sockets close with 1013 and a compact JSON reason, e.g.
    ``{"code": "rate_limited", "limit": "ws_messages", "retry_after_s": 5}``. Other
    1013 closes, such as a handshake timeout, carry plain text and are not limits.

    :param reason: The close reason text, or ``None``.
    :returns: ``(True, seconds)`` for a rate-limit payload, with ``None`` seconds
        when it has no positive ``retry_after_s``; ``(False, None)`` otherwise.
    """
    try:
        payload = json.loads(reason or "")
    except ValueError:
        return False, None
    if not isinstance(payload, dict) or (
        payload.get("code") not in ("rate_limited", "load_shed") and "retry_after_s" not in payload
    ):
        return False, None
    hint = payload.get("retry_after_s")
    if isinstance(hint, bool) or not isinstance(hint, (int, float)):
        return True, None
    delay = float(hint)
    return True, (delay if math.isfinite(delay) and delay > 0 else None)
