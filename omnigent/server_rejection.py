"""Recognize and handle the server's rate-limit and administrator-ban rejections.

A 429 is retryable and never an auth failure: the CLI's clients wait it out and
re-send for up to :data:`RATE_LIMIT_RETRY_BUDGET_S`. The administrator ban is a 403
whose body carries ``detail`` :data:`BAN_DETAIL` (or ``error.code == "user_blocked"``);
it is terminal, so callers must not retry it, refresh credentials or sign in again.

:func:`rejection_of` also reports a 502, 503 or 504, and :func:`transport_failure_of` a
dropped, failed or timed-out connection, as a transient failure: the user is told to
retry, not shown a crash report or advice about stale hosts.
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import click
import httpx

from omnigent.util.http_retry import bounded_retry_after_seconds, jittered_retry_delay

BAN_DETAIL = "Execution is temporarily disabled by an administrator."
BAN_ERROR_CODE = "user_blocked"
#: CLI exit codes for a rejected command: sysexits ``EX_TEMPFAIL`` and ``EX_NOPERM``.
RATE_LIMITED_EXIT_CODE = 75
BANNED_EXIT_CODE = 77
#: Statuses that mean the server, or a gateway in front of it, can't answer right now.
TRANSIENT_STATUS_CODES = frozenset({502, 503, 504})
#: Transport failures that mean the server couldn't be reached or the connection dropped.
TRANSIENT_TRANSPORT_ERRORS = (
    httpx.NetworkError,
    httpx.TimeoutException,
    httpx.RemoteProtocolError,
)
#: How long the CLI keeps re-sending a rate-limited request before reporting the limit.
RATE_LIMIT_RETRY_BUDGET_S = 60.0
_RATE_LIMIT_INITIAL_BACKOFF_S = 1.0


@dataclass(frozen=True)
class ServerRejection:
    """A rate limit, an administrator ban, or a transient server failure.

    :param banned: ``True`` for the administrator ban, ``False`` for a rate limit or a
        transient failure, which exit with the retryable code.
    :param message: What to tell the user, e.g. ``"Rate limited by the server; retry in 7 s."``.
    """

    banned: bool
    message: str

    @property
    def exit_code(self) -> int:
        """The CLI exit code for this rejection."""
        return BANNED_EXIT_CODE if self.banned else RATE_LIMITED_EXIT_CODE


def rate_limited(retry_after_s: float | None) -> ServerRejection:
    """Build the rate-limit rejection, naming the wait when the server gave one.

    :param retry_after_s: The server's ``Retry-After`` in seconds, if any.
    :returns: The rejection.
    """
    return ServerRejection(
        banned=False, message=f"Rate limited by the server; retry {_when(retry_after_s)}."
    )


def server_unavailable(status_code: int, retry_after_s: float | None = None) -> ServerRejection:
    """Build the transient rejection for a 502, 503 or 504.

    :param status_code: The status, e.g. ``503``.
    :param retry_after_s: The server's ``Retry-After`` in seconds, if any.
    :returns: The rejection, e.g. ``"Server unavailable (503); retry shortly."``.
    """
    return ServerRejection(
        banned=False, message=f"Server unavailable ({status_code}); retry {_when(retry_after_s)}."
    )


def transient_server_error(response: httpx.Response) -> ServerRejection | None:
    """Classify *response* as a transient server failure (a 502, 503 or 504), or not.

    :param response: The server's response.
    :returns: The rejection, or ``None`` for any other response.
    """
    if response.status_code not in TRANSIENT_STATUS_CODES:
        return None
    retry_after_s = bounded_retry_after_seconds(response, fallback=0.0, max_delay=math.inf)
    return server_unavailable(response.status_code, retry_after_s or None)


def _when(retry_after_s: float | None) -> str:
    return f"in {math.ceil(retry_after_s)} s" if retry_after_s else "shortly"


def server_rejection(response: httpx.Response) -> ServerRejection | None:
    """Classify *response* as a rate limit, an administrator ban, or neither.

    :param response: The server's response.
    :returns: The rejection, or ``None`` for any other response.
    """
    if response.status_code == 429:
        return rate_limited(
            bounded_retry_after_seconds(response, fallback=0.0, max_delay=math.inf) or None
        )
    if response.status_code != 403:
        return None
    try:
        body = response.json()
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    error = body.get("error")
    detail = body.get("detail")
    if detail == BAN_DETAIL or (isinstance(error, dict) and error.get("code") == BAN_ERROR_CODE):
        return ServerRejection(
            banned=True, message=detail if isinstance(detail, str) else BAN_DETAIL
        )
    return None


def rejection_of(exc: BaseException | None) -> ServerRejection | None:
    """Find a rate limit, ban or transient server failure behind *exc*, following its cause chain.

    :param exc: An error raised by a CLI command, e.g. an ``httpx.HTTPStatusError``
        or a ``click.ClickException`` raised from one.
    :returns: The rejection, or ``None`` when the error is something else.
    """
    from omnigent_client._errors import OmnigentError

    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, ServerRejectionError):
            return exc.rejection
        if isinstance(exc, httpx.HTTPStatusError):
            return server_rejection(exc.response) or transient_server_error(exc.response)
        if isinstance(exc, OmnigentError):
            if exc.status_code == 429:
                return rate_limited(None)
            if exc.status_code == 403 and (exc.code == BAN_ERROR_CODE or BAN_DETAIL in str(exc)):
                return ServerRejection(banned=True, message=BAN_DETAIL)
            if exc.status_code is not None and exc.status_code in TRANSIENT_STATUS_CODES:
                return server_unavailable(exc.status_code)
        exc = exc.__cause__
    return None


def transport_failure_of(exc: BaseException | None) -> ServerRejection | None:
    """Find a failed, dropped or timed-out connection behind *exc*, following its cause chain.

    :param exc: An error a CLI command raised, e.g. an ``httpx.RemoteProtocolError``.
    :returns: The transient rejection, e.g. ``"Couldn't reach the server
        (RemoteProtocolError: Server disconnected ...); retry shortly."``, or ``None``.
    """
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, TRANSIENT_TRANSPORT_ERRORS):
            detail = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
            # A refused or unresolvable connection may be a wrong URL, not a blip.
            connect = isinstance(exc, httpx.ConnectError)
            hint = "check the URL, or retry shortly" if connect else "retry shortly"
            return ServerRejection(
                banned=False, message=f"Couldn't reach the server ({detail}); {hint}."
            )
        exc = exc.__cause__
    return None


class ServerRejectionError(click.ClickException):
    """A command the server rejected or couldn't serve; ``main()`` exits with its rejection's code.

    :param rejection: The server's rejection.
    :param context: Optional lead-in naming what already happened, e.g.
        ``"Session conv_1 was created, but its message was not sent: "``.
    """

    def __init__(self, rejection: ServerRejection, context: str = "") -> None:
        super().__init__(f"{context}{rejection.message}")
        self.rejection = rejection


class _RateLimitPacer:
    """Paces the re-sends of one rate-limited request, within the retry budget.

    Each wait is the larger of the server's ``Retry-After`` and a jittered backoff
    that doubles per 429, so a re-send never comes before the server allows it.
    """

    def __init__(self) -> None:
        self._deadline = time.monotonic() + RATE_LIMIT_RETRY_BUDGET_S
        self._backoff_s = _RATE_LIMIT_INITIAL_BACKOFF_S

    def next_delay(self, response: httpx.Response) -> float | None:
        """Return how long to wait before re-sending after *response*, telling the user.

        :param response: The 429 response.
        :returns: The wait in seconds, or ``None`` when it would end past the budget.
        """
        delay = jittered_retry_delay(
            response, backoff=self._backoff_s, max_delay=self._deadline - time.monotonic()
        )
        self._backoff_s *= 2
        if delay is not None:
            click.echo(f"Rate limited by the server; retrying in {math.ceil(delay)} s.", err=True)
        return delay


def send_waiting_out_rate_limits(
    send: Callable[[], httpx.Response],
    *,
    resendable: Callable[[httpx.Response], bool] = lambda response: response.status_code == 429,
    stop: threading.Event | None = None,
) -> httpx.Response:
    """Send with *send*, and again after each 429 while the retry budget lasts.

    :param send: Sends the request once, e.g. ``lambda: httpx.get(url)``.
    :param resendable: Whether *send* may run again after this response; any 429 by
        default.
    :param stop: Once set, e.g. when the user interrupts a batch, the wait ends at once and
        the last 429 is returned, closed, instead of being sent again.
    :returns: The first response that is not a re-sendable 429, else the last 429.
    """
    pacer: _RateLimitPacer | None = None
    while True:
        response = send()
        if not resendable(response) or (stop is not None and stop.is_set()):
            return response
        pacer = pacer or _RateLimitPacer()
        delay = pacer.next_delay(response)
        if delay is None:
            return response
        response.close()
        if stop is None:
            time.sleep(delay)
        elif stop.wait(delay):
            return response


def _resendable_rate_limit(request: httpx.Request, response: httpx.Response) -> bool:
    """Whether *response* is a 429 for a request whose body can be sent again.

    In-memory bodies can, and so can multipart uploads whose files httpx re-reads.
    """
    if response.status_code != 429:
        return False
    from omnigent.session_host import _resends_from_its_files

    return isinstance(request.stream, httpx.ByteStream) or _resends_from_its_files(request.stream)


class RateLimitRetryingClient(httpx.Client):
    """An ``httpx.Client`` that waits out a 429 and re-sends the request.

    A 429 means the server did not take the request, so a re-sent write is not
    applied twice. Once the next wait would pass :data:`RATE_LIMIT_RETRY_BUDGET_S`,
    the last 429 is returned. Other responses, timeouts and dropped connections, and
    requests whose streamed body can't be re-read, are unchanged.
    """

    def send(self, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        """Send *request*, re-sending it after each 429 while the retry budget lasts.

        :param request: The request to send.
        :param kwargs: :meth:`httpx.Client.send` options, e.g. ``stream=True``.
        :returns: The first response that is not a re-sendable 429, else the last 429.
        """
        send_once = super().send
        return send_waiting_out_rate_limits(
            lambda: send_once(request, **kwargs),
            resendable=lambda response: _resendable_rate_limit(request, response),
        )
