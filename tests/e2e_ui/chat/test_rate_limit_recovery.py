"""E2E: the page says it is rate limited, and recovers by itself when the limit lifts.

A chat page opened while the server answers every API request with 429 runs
out of retries: the conversation shows "Couldn't load this conversation" and
reads such as the harness list give up. These tests lift the limit and expect
the page to come back without a click, and expect a calm notice while the
limit lasts.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from urllib.parse import urlparse

from playwright.sync_api import Page, Route, expect

_COMPOSER = "Send a message…"
_API = re.compile(r"://[^/]+/(v1/|health)")
_LOAD_ERROR = "Couldn't load this conversation"
_NOTICE = "Too many requests right now"


class _Limiter:
    """Answer every API request with 429 until lifted, then let it through."""

    def __init__(self, retry_after_s: int | None) -> None:
        self.retry_after_s = retry_after_s
        self.limited = True
        self.refused: list[tuple[float, str]] = []
        self.served: list[tuple[float, str]] = []

    def handle(self, route: Route) -> None:
        path = urlparse(route.request.url).path
        if not self.limited:
            self.served.append((time.monotonic(), path))
            route.continue_()
            return
        self.refused.append((time.monotonic(), path))
        headers = {"content-type": "application/json"}
        if self.retry_after_s is not None:
            headers["retry-after"] = str(self.retry_after_s)
        body = {"error_code": "REQUEST_LIMIT_EXCEEDED", "message": "Too many requests."}
        route.fulfill(status=429, headers=headers, body=json.dumps(body))

    def count(self, attempts: list[tuple[float, str]], path: str) -> int:
        return sum(1 for _, attempt_path in attempts if attempt_path == path)


def _wait_until(page: Page, done: Callable[[], bool], timeout_s: float) -> None:
    deadline = time.monotonic() + timeout_s
    while not done() and time.monotonic() < deadline:
        # Wait through Playwright so the route handler keeps answering.
        page.wait_for_timeout(100)


def test_throttled_page_recovers_when_the_limit_lifts(
    page: Page, seeded_session: tuple[str, str]
) -> None:
    """A conversation and a read that gave up during the limit load again after it.

    :param page: Playwright page fixture.
    :param seeded_session: ``(base_url, session_id)`` for a server-backed session.
    """
    base_url, session_id = seeded_session
    limiter = _Limiter(retry_after_s=3)
    page.route(_API, limiter.handle)
    page.goto(f"{base_url}/c/{session_id}")

    expect(page.get_by_text(_LOAD_ERROR)).to_be_visible(timeout=60_000)
    # The harness list's first read and all three of its retries were refused.
    _wait_until(page, lambda: limiter.count(limiter.refused, "/v1/harnesses") >= 4, timeout_s=60)
    assert limiter.count(limiter.refused, "/v1/harnesses") >= 4, limiter.refused

    limiter.limited = False
    expect(page.get_by_placeholder(_COMPOSER)).to_be_visible(timeout=30_000)
    expect(page.get_by_text(_LOAD_ERROR)).to_have_count(0)
    _wait_until(page, lambda: limiter.count(limiter.served, "/v1/harnesses") >= 1, timeout_s=15)
    assert limiter.count(limiter.served, "/v1/harnesses") >= 1, (
        f"the harness list was never read again after the limit lifted: {limiter.served}"
    )


def test_rate_limit_notice_shows_while_limited_and_clears(
    page: Page, seeded_session: tuple[str, str]
) -> None:
    """A rate-limited page says so, and the notice clears once requests get through.

    :param page: Playwright page fixture.
    :param seeded_session: ``(base_url, session_id)`` for a server-backed session.
    """
    base_url, session_id = seeded_session
    limiter = _Limiter(retry_after_s=None)
    page.route(_API, limiter.handle)
    page.goto(f"{base_url}/c/{session_id}")

    notice = page.get_by_role("status").filter(has_text=_NOTICE)
    expect(notice).to_be_visible(timeout=30_000)
    expect(notice).to_contain_text(re.compile(r"Retrying"))

    limiter.limited = False
    expect(notice).to_have_count(0, timeout=60_000)
    expect(page.get_by_placeholder(_COMPOSER)).to_be_visible(timeout=30_000)
