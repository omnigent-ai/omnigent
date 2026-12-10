"""An idle page backs its live-updates socket off when every upgrade is refused.

A rate limit at the edge refuses the updates socket's upgrade, which the browser
sees only as a dropped connection, so nothing tells the page it is being limited.
On a page that sends nothing else, the socket used to redial every five seconds for
as long as the refusal lasted. This refuses every upgrade on an idle page for about
two minutes:
- The first minute keeps today's pace, so a short outage such as a server restart
  reconnects as quickly as before.
- After that, the socket slows down.
Once upgrades are let through again, the socket reconnects soon after the page's
next successful request.
"""

from __future__ import annotations

import time

import pytest
from playwright.sync_api import Page, WebSocketRoute, expect

_REFUSE_S = 125.0
# The first minute keeps the old pace; the second must be far quieter than its ~12+ redials.
_EARLY_WINDOW = (0.0, 55.0)
_LATE_WINDOW = (65.0, _REFUSE_S)
_MIN_EARLY_DIALS = 9
_MAX_LATE_DIALS = 6
_RECONNECT_AFTER_REQUEST_S = 7.0


@pytest.mark.timeout(420)
def test_idle_page_backs_off_a_refused_updates_socket(
    page: Page, seeded_session: tuple[str, str]
) -> None:
    base_url, _ = seeded_session
    refusing = {"on": False}
    dials: list[float] = []
    connected: list[float] = []
    to_close: list[WebSocketRoute] = []

    live: list[WebSocketRoute] = []

    def updates_socket(ws: WebSocketRoute) -> None:
        if refusing["on"]:
            dials.append(time.monotonic())
            # Closing from inside the handler blocks; the test thread closes it.
            to_close.append(ws)
            return
        connected.append(time.monotonic())
        live.append(ws)
        ws.connect_to_server()

    page.route_web_socket("**/v1/sessions/updates*", updates_socket)
    page.goto(f"{base_url}/")
    expect(page.get_by_role("link", name="Automations")).to_be_visible(timeout=60_000)
    deadline = time.monotonic() + 30
    while not connected:
        assert time.monotonic() < deadline, "the updates socket never connected"
        page.wait_for_timeout(200)

    # Every upgrade is refused from now on; drop the live socket so the page redials.
    refusing["on"] = True
    started = time.monotonic()
    for ws in live:
        ws.close(code=1011, reason="")
    while time.monotonic() - started < _REFUSE_S:
        while to_close:
            to_close.pop().close(code=1011, reason="")
        page.wait_for_timeout(200)

    offsets = [dial - started for dial in dials]
    early = [t for t in offsets if _EARLY_WINDOW[0] <= t < _EARLY_WINDOW[1]]
    late = [t for t in offsets if _LATE_WINDOW[0] <= t < _LATE_WINDOW[1]]
    assert len(early) >= _MIN_EARLY_DIALS, (
        f"the first minute redialed only {len(early)} times; a short outage would recover slowly"
    )
    assert len(late) <= _MAX_LATE_DIALS, (
        f"the socket kept redialing at the short cap: {len(late)} dials in the second minute"
    )

    # Upgrades are let through again. The page's next request gets an answer, and the
    # socket comes back soon after it instead of sitting out a long wait.
    refusing["on"] = False
    while to_close:
        to_close.pop().close(code=1011, reason="")
    reconnects_before = len(connected)
    page.get_by_role("link", name="Automations").click()
    clicked = time.monotonic()
    while len(connected) == reconnects_before:
        assert time.monotonic() - clicked < _RECONNECT_AFTER_REQUEST_S, (
            "the socket didn't reconnect soon after a request got through"
        )
        page.wait_for_timeout(200)
