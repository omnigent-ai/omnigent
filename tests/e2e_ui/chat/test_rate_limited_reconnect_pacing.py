"""E2E: a rate-limited page waits out the limit instead of retrying on its own clock.

While the server answers 429, the chat page keeps reopening its live session
stream and the session-updates socket, and its panels keep retrying their reads.
These tests open a real session page with every API request answered 429 and
time each retry from the browser's side:

- With a ``Retry-After`` (the server's own limits), no stream reopen or panel
  retry comes sooner than the server asked.
- Under a platform proxy's 429, which carries no hint or only ``Retry-After: 1``,
  the waits keep growing past the reconnect backoff's 5 s cap instead of
  retrying at that cap, or every second, forever.
- A session-updates socket closed with 1013 and a ``retry_after_s`` reason
  waits that long before it reconnects.
"""

from __future__ import annotations

import itertools
import json
import re
import time
from collections.abc import Callable
from urllib.parse import urlparse

import pytest
from playwright.sync_api import Page, Route, WebSocketRoute

_COMPOSER = "Send a message…"
# Every API read and write, and the liveness probe; the page and its assets load.
_API = re.compile(r"://[^/]+/(v1/|health)")
_UPDATES_SOCKET = re.compile(r"/v1/sessions/updates")
_SERVER_LIMIT_BODY: dict[str, object] = {
    "error": {
        "code": "rate_limited",
        "message": "Too many requests; retry in 10 s.",
        "limit": {"name": "sessions_read", "scope": "user", "retry_after_s": 10},
    }
}
_PLATFORM_LIMIT_BODY: dict[str, object] = {
    "error_code": "REQUEST_LIMIT_EXCEEDED",
    "message": "Too many requests. Please wait a moment and try again.",
}


class _RateLimiter:
    """Answer every API request with 429 and record when each one arrived."""

    def __init__(self, retry_after_s: int | None, body: dict[str, object]) -> None:
        self.retry_after_s = retry_after_s
        self.body = body
        self.requests: list[tuple[float, str]] = []
        self.socket_opens: list[float] = []
        self.unanswered_sockets: list[WebSocketRoute] = []

    def answer(self, route: Route) -> None:
        self.requests.append((time.monotonic(), urlparse(route.request.url).path))
        headers = {"content-type": "application/json"}
        if self.retry_after_s is not None:
            headers["retry-after"] = str(self.retry_after_s)
        route.fulfill(status=429, headers=headers, body=json.dumps(self.body))

    def refuse_socket(self, ws: WebSocketRoute) -> None:
        self.socket_opens.append(time.monotonic())
        self.unanswered_sockets.append(ws)

    def close_refused_sockets(self) -> None:
        # A rejected upgrade reaches the page as a socket that closes at once.
        while self.unanswered_sockets:
            self.unanswered_sockets.pop().close()

    def times(self, path: str) -> list[float]:
        return [at for at, request_path in self.requests if request_path == path]


def _gaps(times: list[float]) -> list[float]:
    return [round(later - earlier, 2) for earlier, later in itertools.pairwise(times)]


def _wait_until(
    page: Page, done: Callable[[], bool], timeout_s: float, close_sockets: Callable[[], None]
) -> None:
    deadline = time.monotonic() + timeout_s
    while not done() and time.monotonic() < deadline:
        # Closing a socket inside its route handler would block the sync API.
        close_sockets()
        # Wait through Playwright so the route handlers keep answering.
        page.wait_for_timeout(100)


def _open_rate_limited(page: Page, base_url: str, session_id: str, limiter: _RateLimiter) -> float:
    page.route(_API, limiter.answer)
    page.route_web_socket(_UPDATES_SOCKET, limiter.refuse_socket)
    started = time.monotonic()
    page.goto(f"{base_url}/c/{session_id}")
    return started


def test_retries_wait_out_retry_after(page: Page, seeded_session: tuple[str, str]) -> None:
    """No stream reopen or panel retry comes sooner than the server's Retry-After.

    :param page: Playwright page fixture.
    :param seeded_session: ``(base_url, session_id)`` for a server-backed session.
    """
    base_url, session_id = seeded_session
    limiter = _RateLimiter(retry_after_s=10, body=_SERVER_LIMIT_BODY)
    started = _open_rate_limited(page, base_url, session_id, limiter)
    stream_path = f"/v1/sessions/{session_id}/stream"
    _wait_until(
        page,
        lambda: len(limiter.times(stream_path)) >= 3 and len(limiter.times("/v1/hosts")) >= 2,
        timeout_s=45,
        close_sockets=limiter.close_refused_sockets,
    )
    elapsed_s = time.monotonic() - started

    stream = limiter.times(stream_path)
    hosts = limiter.times("/v1/hosts")
    assert len(stream) >= 3, f"the stream stopped reopening: {limiter.requests}"
    assert min(_gaps(stream)) >= 9.5, f"stream reopened early: gaps {_gaps(stream)}"
    assert len(hosts) >= 2, f"the hosts read stopped retrying: {limiter.requests}"
    assert min(_gaps(hosts)) >= 9.5, f"hosts read retried early: gaps {_gaps(hosts)}"
    # A refused upgrade carries no status, so the socket paces itself on the page's 429s.
    assert len(limiter.socket_opens) <= 1 + elapsed_s / 8, (
        f"updates socket dialed {len(limiter.socket_opens)} times in {elapsed_s:.0f} s: "
        f"gaps {_gaps(limiter.socket_opens)}"
    )


@pytest.mark.parametrize("retry_after_s", [None, 1], ids=["no-retry-after", "retry-after-1s"])
def test_retries_keep_backing_off_under_a_platform_limit(
    page: Page, seeded_session: tuple[str, str], retry_after_s: int | None
) -> None:
    """Under a proxy's 429, with no hint or a 1 s one, waits grow past the 5 s reconnect cap.

    :param page: Playwright page fixture.
    :param seeded_session: ``(base_url, session_id)`` for a server-backed session.
    :param retry_after_s: The proxy's ``Retry-After``, which stays short however long it limits.
    """
    base_url, session_id = seeded_session
    # Keep jitter near its midpoint so gaps reach the threshold within the budget.
    # Seed varying draws rather than repeating IDs that use Math.random.
    page.add_init_script("""\
        let seed = 123456789;
        Math.random = () => {
            seed |= 0;
            seed = (seed + 0x6d2b79f5) | 0;
            let value = Math.imul(seed ^ (seed >>> 15), 1 | seed);
            value = (value + Math.imul(value ^ (value >>> 7), 61 | value)) ^ value;
            return 0.25 + (((value ^ (value >>> 14)) >>> 0) / 4294967296) * 0.5;
        };
    """)
    limiter = _RateLimiter(retry_after_s=retry_after_s, body=_PLATFORM_LIMIT_BODY)
    _open_rate_limited(page, base_url, session_id, limiter)
    stream_path = f"/v1/sessions/{session_id}/stream"

    def backed_off(times: list[float]) -> bool:
        # Without the rate limit's backoff a reconnect waits at most 5 s. Asking for much more can
        # miss a wait just short of it, and the next one can outlast the test.
        return max(_gaps(times), default=0.0) >= 6.0

    _wait_until(
        page,
        lambda: backed_off(limiter.times(stream_path)) and backed_off(limiter.socket_opens),
        timeout_s=60,
        close_sockets=limiter.close_refused_sockets,
    )

    stream = limiter.times(stream_path)
    assert backed_off(stream), f"stream kept reopening at the cap: gaps {_gaps(stream)}"
    assert backed_off(limiter.socket_opens), (
        f"updates socket kept redialing at the cap: gaps {_gaps(limiter.socket_opens)}"
    )


def test_updates_socket_waits_out_a_rate_limit_close(
    page: Page, seeded_session: tuple[str, str]
) -> None:
    """A 1013 close with ``retry_after_s`` holds the socket's next dial that long.

    :param page: Playwright page fixture.
    :param seeded_session: ``(base_url, session_id)`` for a server-backed session.
    """
    base_url, session_id = seeded_session
    retry_after_s = 8
    opens: list[float] = []
    unanswered: list[WebSocketRoute] = []
    reason = json.dumps(
        {"code": "rate_limited", "limit": "ws_connect", "retry_after_s": retry_after_s},
        separators=(",", ":"),
    )

    def accept(ws: WebSocketRoute) -> None:
        opens.append(time.monotonic())
        unanswered.append(ws)

    def close_rate_limited() -> None:
        while unanswered:
            unanswered.pop().close(code=1013, reason=reason)

    page.route_web_socket(_UPDATES_SOCKET, accept)
    page.goto(f"{base_url}/c/{session_id}")
    page.get_by_placeholder(_COMPOSER).wait_for(timeout=30_000)
    _wait_until(page, lambda: len(opens) >= 3, timeout_s=40, close_sockets=close_rate_limited)

    assert len(opens) >= 3, f"the updates socket stopped redialing: {opens}"
    assert min(_gaps(opens)) >= retry_after_s - 0.5, f"socket redialed early: gaps {_gaps(opens)}"
