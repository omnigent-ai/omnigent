"""E2E: a ban stops the page's traffic and says so, instead of polling for good.

When an administrator disables a user's execution, the server answers each of
their requests with a 403 and closes their session-updates socket with 4004. A
page open at that moment must stop polling, retrying and reconnecting, keep the
user where they are (no sign-in), and show the server's message with a way to
reload.

The test opens a real session page, lets it settle, then bans: every API request
gets the ban 403 and the updates socket is closed with 4004. After a few seconds
for in-flight requests and the first refusals, no request or socket dial may go
out. Both 403 shapes are covered: today's ``detail`` text, and the structured
``error.code == "user_blocked"`` (with a message other than the default text, so
the code alone has to be recognized).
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
_BAN_DETAIL = "Execution is temporarily disabled by an administrator."
_CODED_MESSAGE = "Sessions are paused for this account by an administrator."
_BANS: dict[str, tuple[str, dict[str, Any]]] = {
    "detail-text": (_BAN_DETAIL, {"detail": _BAN_DETAIL}),
    "user-blocked-code": (
        _CODED_MESSAGE,
        {"detail": _CODED_MESSAGE, "error": {"code": "user_blocked", "message": _CODED_MESSAGE}},
    ),
}
# In-flight requests and the first refusals land in this window after the ban.
_SETTLE_S = 5.0
# Then nothing may go out for this long.
_QUIET_S = 25.0


class _Ban:
    """Pass traffic through until the ban, then refuse it and record each attempt."""

    def __init__(self, message: str, body: dict[str, Any]) -> None:
        self.message = message
        self.body = body
        self.banned_at: float | None = None
        self.refused: list[tuple[float, str]] = []
        self.socket_dials: list[float] = []
        self.open_sockets: list[WebSocketRoute] = []

    def answer(self, route: Route) -> None:
        if self.banned_at is None:
            route.continue_()
            return
        self.refused.append((time.monotonic(), urlparse(route.request.url).path))
        route.fulfill(
            status=403, headers={"content-type": "application/json"}, body=json.dumps(self.body)
        )

    def dial(self, ws: WebSocketRoute) -> None:
        self.socket_dials.append(time.monotonic())
        if self.banned_at is None:
            ws.connect_to_server()
        self.open_sockets.append(ws)

    def close_sockets(self) -> None:
        # Closing a socket inside its route handler would block the sync API.
        if self.banned_at is None:
            return
        while self.open_sockets:
            self.open_sockets.pop().close(code=_BAN_CLOSE_CODE, reason=self.message)


@pytest.mark.parametrize("ban", list(_BANS), ids=list(_BANS))
def test_ban_stops_polling_and_shows_the_block(
    page: Page, seeded_session: tuple[str, str], ban: str
) -> None:
    """After a ban the page goes quiet, stays put and shows the server's message.

    :param page: Playwright page fixture.
    :param seeded_session: ``(base_url, session_id)`` for a server-backed session.
    :param ban: Which ban 403 shape the server sends.
    """
    base_url, session_id = seeded_session
    message, body = _BANS[ban]
    state = _Ban(message, body)
    page.route(_API, state.answer)
    page.route_web_socket(_UPDATES_SOCKET, state.dial)
    page.goto(f"{base_url}/c/{session_id}")
    page.get_by_placeholder(_COMPOSER).wait_for(timeout=30_000)
    # Positive evidence the page is live: its updates socket is connected.
    deadline = time.monotonic() + 15
    while not state.socket_dials and time.monotonic() < deadline:
        page.wait_for_timeout(100)
    assert state.socket_dials, "the session-updates socket never connected"
    page_url = page.url

    state.banned_at = time.monotonic()
    while time.monotonic() < state.banned_at + _SETTLE_S + _QUIET_S:
        state.close_sockets()
        # Wait through Playwright so the route handlers keep answering.
        page.wait_for_timeout(100)

    quiet_from = state.banned_at + _SETTLE_S
    late_requests = [
        (round(at - state.banned_at, 1), path) for at, path in state.refused if at >= quiet_from
    ]
    late_dials = [round(at - state.banned_at, 1) for at in state.socket_dials if at >= quiet_from]
    problems = []
    if not state.refused:
        problems.append("no request reached the ban")
    if late_requests:
        problems.append(
            f"{len(late_requests)} requests went out {_SETTLE_S:.0f}-"
            f"{_SETTLE_S + _QUIET_S:.0f} s after the ban: {late_requests[:15]}"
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
