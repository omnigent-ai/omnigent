"""E2E: the sidebar's next page and session search recover by themselves after a 502 outage.

The server runs with ``serving_capacity`` on, which ``transient_read_retries`` follows.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Iterator
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

import httpx
import pytest
from playwright.sync_api import Locator, Page, Route, expect

from tests._helpers.compat import compat_server_cwd, server_executable, server_pythonpath
from tests._helpers.live_server import isolated_local_server
from tests.e2e_ui.conftest import _BUILD_OUTPUT, _REPO_ROOT, _register_extra_agent

# The first release whose server has transient_read_retries; an older one leaves it off.
pytestmark = pytest.mark.min_server_version("0.27.0")

# More than one sidebar page (30 rows), so the oldest sessions are on page 2.
_SESSIONS = 45
# Longer than the reads' own retries last, so the page has given up before the lift.
_OUTAGE_S = 50.0
# The read budget's backoff cap is 30 s, jittered to at most 45 s; plus page time.
_RECOVERS_WITHIN_S = 60.0
_PAGE_ERROR = "Some sessions could not be loaded."
_SEARCH_ERROR = "Couldn't load sessions."
_BODY = json.dumps({"detail": "Upstream unavailable."})


class _Gateway:
    """Answer the session-list reads that ``matches`` picks with 502 until lifted."""

    def __init__(self, matches: Callable[[dict[str, list[str]]], bool]) -> None:
        self.matches = matches
        self.failing = True
        self.failed: list[float] = []
        self.served: list[float] = []

    def handle(self, route: Route) -> None:
        url = urlparse(route.request.url)
        if route.request.method != "GET" or url.path != "/v1/sessions":
            route.continue_()
            return
        if not self.matches(parse_qs(url.query)):
            route.continue_()
            return
        if not self.failing:
            self.served.append(time.monotonic())
            route.continue_()
            return
        self.failed.append(time.monotonic())
        route.fulfill(status=502, headers={"content-type": "application/json"}, body=_BODY)


def _wait_until(page: Page, done: Callable[[], bool], timeout_s: float) -> None:
    deadline = time.monotonic() + timeout_s
    while not done() and time.monotonic() < deadline:
        # Wait through Playwright so the route handlers keep answering.
        page.wait_for_timeout(100)


@pytest.fixture(scope="module")
def capacity_server(built_spa: None, tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """A dedicated server with ``serving_capacity`` on; yields its URL."""
    with isolated_local_server(
        tmp_path_factory.mktemp("capacity_server"),
        env={
            "OMNIGENT_FEATURES": "serving_capacity",
            "OMNIGENT_WEB_UI_DIST": str(_BUILD_OUTPUT),
            "PYTHONPATH": server_pythonpath(_REPO_ROOT),
        },
        executable=server_executable(),
        cwd=compat_server_cwd(),
        health_timeout=180.0,
    ) as base_url:
        yield base_url


@pytest.fixture(scope="module")
def session_titles(capacity_server: str) -> list[str]:
    """Enough sessions for two sidebar pages; returns their titles."""
    agent_id = _register_extra_agent(capacity_server, f"pager-{uuid4().hex[:6]}", "Say hi.")
    assert agent_id, "the agent wasn't registered"
    titles = [f"Paged session {i:02d} {uuid4().hex[:6]}" for i in range(_SESSIONS)]
    with httpx.Client(base_url=capacity_server, timeout=30.0) as client:
        for title in titles:
            response = client.post(
                "/v1/sessions", json={"agent_id": agent_id, "initial_items": [], "title": title}
            )
            response.raise_for_status()
    return titles


def _session_links(page: Page) -> Locator:
    """The sidebar's links to the seeded sessions."""
    return page.get_by_role("link", name=re.compile(r"^Paged session "))


def _ride_out(page: Page, gateway: _Gateway, error: Locator) -> float:
    """Wait out the outage, check the page shows *error*, then lift it; returns when."""
    _wait_until(page, lambda: bool(gateway.failed), timeout_s=60)
    assert gateway.failed, "the read was never made"
    started = gateway.failed[0]
    _wait_until(page, lambda: time.monotonic() - started >= _OUTAGE_S, timeout_s=_OUTAGE_S + 5)
    expect(error).to_be_visible()
    gateway.failing = False
    return time.monotonic()


def _report(gateway: _Gateway, lifted: float) -> None:
    started = gateway.failed[0]
    print(
        f"502 reads during the outage at {[round(t - started, 1) for t in gateway.failed]} s; "
        f"reads after the lift at {[round(t - lifted, 1) for t in gateway.served]} s"
    )
    assert gateway.served, "the read wasn't made again after the lift"
    # Within the outage the reads backed off: no more than one a second on average.
    assert len(gateway.failed) <= _OUTAGE_S, gateway.failed


def test_sidebar_next_page_recovers_by_itself_after_a_502_outage(
    page: Page, capacity_server: str, session_titles: list[str]
) -> None:
    """A next sidebar page that gave up during a 502 outage loads once the gateway answers.

    :param page: Playwright page fixture.
    :param capacity_server: Base URL of the dedicated server.
    :param session_titles: Titles of the seeded sessions.
    """
    gateway = _Gateway(lambda params: "after" in params and "search_query" not in params)
    page.route("**/v1/sessions?*", gateway.handle)
    page.goto(capacity_server)
    sidebar = page.get_by_role("navigation").first
    expect(_session_links(page).first).to_be_visible(timeout=60_000)
    # Scroll the list's end into view, which asks for the next page.
    deadline = time.monotonic() + 30
    while not gateway.failed and time.monotonic() < deadline:
        _session_links(page).last.scroll_into_view_if_needed()
        sidebar.hover()
        page.mouse.wheel(0, 4000)
        page.wait_for_timeout(300)
    lifted = _ride_out(page, gateway, page.get_by_text(_PAGE_ERROR))

    try:
        # Every session is listed: the second page loaded.
        expect(_session_links(page)).to_have_count(_SESSIONS, timeout=_RECOVERS_WITHIN_S * 1_000)
        expect(page.get_by_text(_PAGE_ERROR)).to_have_count(0)
    finally:
        _report(gateway, lifted)


def test_session_search_recovers_by_itself_after_a_502_outage(
    page: Page, capacity_server: str, session_titles: list[str]
) -> None:
    """A session search that gave up during a 502 outage loads once the gateway answers.

    :param page: Playwright page fixture.
    :param capacity_server: Base URL of the dedicated server.
    :param session_titles: Titles of the seeded sessions.
    """
    needle = session_titles[3]
    gateway = _Gateway(lambda params: "search_query" in params)
    page.route("**/v1/sessions?*", gateway.handle)
    page.goto(capacity_server)
    expect(_session_links(page).first).to_be_visible(timeout=60_000)
    page.get_by_role("button", name="Search", exact=True).click()
    dialog = page.get_by_role("dialog")
    page.get_by_test_id("command-palette-input").fill(needle.split(" ")[-1])
    lifted = _ride_out(page, gateway, dialog.get_by_text(_SEARCH_ERROR))

    try:
        expect(dialog.get_by_text(needle)).to_be_visible(timeout=_RECOVERS_WITHIN_S * 1_000)
        expect(dialog.get_by_text(_SEARCH_ERROR)).to_have_count(0)
    finally:
        _report(gateway, lifted)
