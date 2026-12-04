"""Log HTTP requests that took unusually long, so a slow server names what was slow.

Quiet below the threshold, and rate-limited per route, so it can stay on in
production. Set ``OMNIGENT_SLOW_REQUEST_LOG_S`` to change the threshold, or to
``0`` to turn it off.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from omnigent.db.utils import StatementTally

_logger = logging.getLogger(__name__)

SLOW_REQUEST_ENV = "OMNIGENT_SLOW_REQUEST_LOG_S"
DEFAULT_SLOW_REQUEST_S = 5.0
# At most one line per route in this window; the next line counts the rest.
_PER_ROUTE_INTERVAL_S = 60.0
# Routes that wait on purpose until a person answers: a parked policy check, a
# harness's permission or elicitation request, and a Pi extension's dialog.
_LONG_POLL_ROUTE_SUFFIXES = (
    "/policies/evaluate",
    "permission-request",
    "elicitation-request",
    "/pi-extension-ui",
)


def slow_request_threshold_s() -> float:
    """The configured threshold in seconds; ``0`` means the log is off."""
    raw = os.environ.get(SLOW_REQUEST_ENV)
    if raw is None:
        return DEFAULT_SLOW_REQUEST_S
    try:
        return max(0.0, float(raw))
    except ValueError:
        return DEFAULT_SLOW_REQUEST_S


class SlowRequestLog:
    """Write one warning per route and window for requests over the threshold.

    :param threshold_s: Requests at least this long are logged; ``0`` logs none.
    :param clock: Monotonic clock, e.g. ``time.monotonic``; tests pass a fake.
    """

    def __init__(
        self,
        threshold_s: float | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._threshold_s = slow_request_threshold_s() if threshold_s is None else threshold_s
        self._clock = clock
        self._lock = threading.Lock()
        # Route -> (when it was last logged, slow requests not logged since).
        self._routes: dict[str, tuple[float, int]] = {}

    def observe(
        self,
        method: str,
        route: str,
        duration_s: float,
        status_code: int | None,
        *,
        in_flight: int,
        statements: StatementTally | None = None,
    ) -> bool:
        """Log the request if it was slow and its route wasn't logged lately.

        :param method: HTTP method, e.g. ``"GET"``.
        :param route: Route template, e.g. ``"/v1/sessions/{session_id}"``.
        :param duration_s: How long the server took to respond.
        :param status_code: The response status, or ``None`` when none was sent.
        :param in_flight: Requests the server was handling when this one finished.
        :param statements: The SQL statements the request ran, when they were timed.
        :returns: Whether a line was written.
        """
        if not self._threshold_s or duration_s < self._threshold_s:
            return False
        if route.endswith(_LONG_POLL_ROUTE_SUFFIXES):
            return False
        key = f"{method} {route}"
        now = self._clock()
        with self._lock:
            last, suppressed = self._routes.get(key, (None, 0))
            if last is not None and now - last < _PER_ROUTE_INTERVAL_S:
                self._routes[key] = (last, suppressed + 1)
                return False
            self._routes[key] = (now, 0)
        # The SQL share tells a slow database apart from a wait elsewhere.
        sql = (
            f", {statements.statements} SQL statements taking {statements.seconds:.1f} s"
            if statements is not None
            else ""
        )
        _logger.warning(
            "Slow request: %s %s took %.1f s (status %s, %d in flight%s)%s",
            method,
            route,
            duration_s,
            status_code if status_code is not None else "none",
            in_flight,
            sql,
            f"; {suppressed} more over {self._threshold_s:g} s since the last report"
            if suppressed
            else "",
        )
        return True
