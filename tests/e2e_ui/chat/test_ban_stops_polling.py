"""E2E: a ban stops the page's traffic and says so, instead of polling for good.

When an administrator disables a user's execution, the server answers each of
their requests with a 403 and closes their session-updates socket with 4004. A
page open at that moment must stop polling, retrying and reconnecting, keep the
user where they are (no sign-in), and show the server's message with a way to
reload.

The test opens a real session page, lets it settle, then bans, and every later
socket dial is refused. The page learns of the ban in one of the two ways the
server tells it:

- a request is refused: every API request gets the ban 403, the user sends a
  message, and the open socket then drops. Both 403 shapes are covered: today's
  ``detail`` text, and ``error.code == "user_blocked"`` with a message other
  than the default text, so the code alone has to be recognized;
- the open socket is closed with 4004. API requests still pass through to the
  server, so only the close can stop them.

From a few seconds after that first refusal, no request or socket dial may go
out for 25 s.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any
from urllib.parse import urlparse

import pytest
from playwright.sync_api import Page, Route, WebSocketRoute

_COMPOSER = "Send a message…"
# Every API read and write, and the liveness probe; the page and its assets load.
_API = re.compile(r"://[^/]+/(v1/|health)")
_UPDATES_SOCKET = re.compile(r"/v1/sessions/updates")
_BAN_CLOSE_CODE = 4004
# A dropped connection, e.g. an ingress recycling it.
_GOING_AWAY_CLOSE_CODE = 1001
_BAN_DETAIL = "Execution is temporarily disabled by an administrator."
_CODED_MESSAGE = "Sessions are paused for this account by an administrator."
# (how the page learns of the ban, message it must show, 403 body)
_BANS: dict[str, tuple[str, str, dict[str, Any]]] = {
    "403-detail-text": ("request", _BAN_DETAIL, {"detail": _BAN_DETAIL}),
    "403-user-blocked-code": (
        "request",
        _CODED_MESSAGE,
        {"detail": _CODED_MESSAGE, "error": {"code": "user_blocked", "message": _CODED_MESSAGE}},
    ),
    "4004-close": ("socket", _BAN_DETAIL, {"detail": _BAN_DETAIL}),
}
# In-flight requests and the first refusals land in this window after the first refusal.
_SETTLE_S = 3.0
# Then nothing may go out for this long.
_QUIET_S = 25.0


class _Ban:
    """Pass traffic through until the ban, then record each attempt and refuse it."""

    def __init__(self, body: dict[str, Any], refuse_requests: bool) -> None:
        self.body = body
        self.refuse_requests = refuse_requests
        self.banned = False
        # Every API request sent after the ban, refused or not.
        self.requests: list[tuple[float, str]] = []
        self.socket_dials: list[float] = []
        self.open_sockets: list[WebSocketRoute] = []
        self.socket_closes: list[tuple[float, int]] = []

    def answer(self, route: Route) -> None:
        if not self.banned:
            route.continue_()
            return
        self.requests.append((time.monotonic(), urlparse(route.request.url).path))
        if not self.refuse_requests:
            route.continue_()
            return
        route.fulfill(
            status=403, headers={"content-type": "application/json"}, body=json.dumps(self.body)
        )

    def dial(self, ws: WebSocketRoute) -> None:
        self.socket_dials.append(time.monotonic())
        if not self.banned:
            ws.connect_to_server()
        self.open_sockets.append(ws)

    def close_sockets(self, code: int, reason: str = "") -> None:
        # Closing a socket inside its route handler would block the sync API.
        while self.open_sockets:
            self.open_sockets.pop().close(code=code, reason=reason)
            self.socket_closes.append((time.monotonic(), code))


@pytest.mark.parametrize("ban", list(_BANS), ids=list(_BANS))
def test_ban_stops_polling_and_shows_the_block(
    page: Page, seeded_session: tuple[str, str], ban: str
) -> None:
    """After a ban the page goes quiet, stays put and shows the server's message.

    :param page: Playwright page fixture.
    :param seeded_session: ``(base_url, session_id)`` for a server-backed session.
    :param ban: How the server tells the page, and which 403 shape it sends.
    """
    base_url, session_id = seeded_session
    signal, message, body = _BANS[ban]
    state = _Ban(body, refuse_requests=signal == "request")
    page.route(_API, state.answer)
    page.route_web_socket(_UPDATES_SOCKET, state.dial)
    page.goto(f"{base_url}/c/{session_id}")
    composer = page.get_by_placeholder(_COMPOSER)
    composer.wait_for(timeout=30_000)
    # Positive evidence the page is live: its updates socket is connected.
    deadline = time.monotonic() + 15
    while not state.socket_dials and time.monotonic() < deadline:
        page.wait_for_timeout(100)
    assert state.socket_dials, "the session-updates socket never connected"
    page_url = page.url

    state.banned = True
    banned_at = time.monotonic()
    if signal == "socket":
        state.close_sockets(_BAN_CLOSE_CODE, _BAN_DETAIL)
        first_refusal = state.socket_closes[0][0]
    else:
        composer.fill("Are you there?")
        composer.press("Enter")
        deadline = time.monotonic() + 10
        while not state.requests and time.monotonic() < deadline:
            page.wait_for_timeout(100)
        assert state.requests, "the message send never reached the ban"
        first_refusal = state.requests[0][0]
    while time.monotonic() < first_refusal + _SETTLE_S + _QUIET_S:
        # The open socket drops, and any later dial is refused.
        if signal == "socket":
            state.close_sockets(_BAN_CLOSE_CODE, _BAN_DETAIL)
        elif time.monotonic() >= first_refusal + 1:
            state.close_sockets(_GOING_AWAY_CLOSE_CODE)
        # Wait through Playwright so the route handlers keep answering.
        page.wait_for_timeout(100)

    quiet_from = first_refusal + _SETTLE_S
    late_requests = [
        (round(at - banned_at, 1), path) for at, path in state.requests if at >= quiet_from
    ]
    late_dials = [round(at - banned_at, 1) for at in state.socket_dials if at >= quiet_from]
    problems = []
    if not state.socket_closes:
        problems.append("the open socket was never closed")
    if late_requests:
        problems.append(
            f"{len(late_requests)} requests went out {_SETTLE_S:.0f}-"
            f"{_SETTLE_S + _QUIET_S:.0f} s after the first refusal: {late_requests[:15]}"
        )
    if late_dials:
        problems.append(f"the updates socket redialed after the ban at {late_dials} s")
    if not page.get_by_text(message, exact=True).first.is_visible():
        problems.append(f"the page doesn't show the server's message {message!r}")
    if not page.get_by_role("button", name="Reload", exact=True).is_visible():
        problems.append("the page offers no Reload")
    if page.get_by_text("Your sign-in expired").count():
        problems.append("the page asks the user to sign in again")
    if page.url != page_url:
        problems.append(f"the page navigated from {page_url} to {page.url}")
    assert not problems, "\n".join(problems)
