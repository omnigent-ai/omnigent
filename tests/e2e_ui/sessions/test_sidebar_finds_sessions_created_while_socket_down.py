"""A session created while the live-updates socket is down still reaches the sidebar.

The sidebar learns about new sessions from the ``WS /v1/sessions/updates`` stream,
which announces each one as it is created. While the socket is down (a server
restart, a rate-limit close, a network blip) those announcements go nowhere, and
the snapshot sent after the reconnect restates only the sessions the page already
watches. With the stream back up, the sidebar's own list refresh runs only every
few minutes, so a session created during the gap stayed missing until a reload.

The test closes the live socket the way a restarting server does (1012). For a few
seconds every redial is then dropped before the server answers it: the routed
socket opens and closes with 1012 again, so no snapshot ever arrives. In that
window another client (a CLI, a script, another tab) creates a session over REST,
and the sidebar must not list it yet. The test then lets the socket reconnect and
requires the session to appear soon after, without a reload. The outage stays far
shorter than the page's disconnected safety poll, so only a refresh tied to the
reconnect can find it.
"""

from __future__ import annotations

import time
import uuid

import httpx
import pytest
from playwright.sync_api import Page, WebSocketRoute, expect

from tests._helpers.session import post_session_bundle
from tests.e2e_ui.conftest import _build_hello_world_bundle

# How long the page's redials are refused; well short of the 45-60 s safety poll.
_OUTAGE_S = 8.0
# The socket's redials back off to at most 5 s at this point.
_RECONNECT_WITHIN_S = 20.0
# After the reconnect, the new session must be listed this soon.
_LISTED_WITHIN_S = 15.0


def _delete_session(base_url: str, session_id: str) -> None:
    httpx.delete(f"{base_url}/v1/sessions/{session_id}", timeout=10.0)


def _create_session(base_url: str, title: str) -> str:
    response = post_session_bundle(
        httpx.post,
        f"{base_url}/v1/sessions",
        _build_hello_world_bundle(),
        metadata={"title": title},
        timeout=30.0,
    )
    response.raise_for_status()
    return response.json()["session_id"]


@pytest.mark.timeout(180)
def test_session_created_while_the_updates_socket_is_down_reaches_the_sidebar(
    page: Page, live_server: str
) -> None:
    base_url = live_server
    uniq = uuid.uuid4().hex[:6]
    listed_id = _create_session(base_url, f"Listed before {uniq}")
    created: list[str] = [listed_id]
    try:
        refusing = {"on": False}
        connected: list[float] = []
        live: list[WebSocketRoute] = []
        to_close: list[WebSocketRoute] = []
        loads: list[str] = []

        def updates_socket(ws: WebSocketRoute) -> None:
            if refusing["on"]:
                # Closing from inside the handler blocks; the test thread closes it.
                to_close.append(ws)
                return
            connected.append(time.monotonic())
            live.append(ws)
            ws.connect_to_server()

        def wait(seconds: float) -> None:
            """Wait in the page, closing refused redials as they come."""
            end = time.monotonic() + seconds
            while time.monotonic() < end:
                while to_close:
                    to_close.pop().close(code=1012, reason="service restarting")
                page.wait_for_timeout(200)

        page.route_web_socket("**/v1/sessions/updates*", updates_socket)
        page.on("load", lambda p: loads.append(p.url))
        page.goto(f"{base_url}/")
        expect(page.locator(f'a[href="/c/{listed_id}"]').first).to_be_visible(timeout=60_000)
        deadline = time.monotonic() + 30
        while not connected:
            assert time.monotonic() < deadline, "the updates socket never connected"
            page.wait_for_timeout(200)
        wait(2.0)

        # The server restarts: the live socket closes, and redials are dropped unanswered.
        refusing["on"] = True
        for ws in live:
            ws.close(code=1012, reason="service restarting")
        wait(1.0)
        # Another client creates a session while the page has no socket.
        created_id = _create_session(base_url, f"Created while down {uniq}")
        created.append(created_id)
        wait(_OUTAGE_S)
        row = page.locator(f'a[href="/c/{created_id}"]').first
        assert not row.is_visible(), "the sidebar listed the session before the socket came back"

        # The server is back; the page's next redial connects.
        reconnects_before = len(connected)
        refusing["on"] = False
        lifted = time.monotonic()
        while len(connected) == reconnects_before:
            assert time.monotonic() - lifted < _RECONNECT_WITHIN_S, (
                f"the updates socket did not reconnect within {_RECONNECT_WITHIN_S:.0f} s"
            )
            wait(0.2)
        reconnected = connected[reconnects_before]

        listed_at = None
        while time.monotonic() - reconnected < _LISTED_WITHIN_S:
            if row.is_visible():
                listed_at = time.monotonic() - reconnected
                break
            wait(0.2)
        print(
            f"socket back {reconnected - lifted:.1f} s after the lift; session listed at"
            f" {listed_at if listed_at is None else round(listed_at, 1)} s after the reconnect;"
            f" page loads: {len(loads)}"
        )
        assert len(loads) == 1, f"the page reloaded: {loads}"
        assert listed_at is not None, (
            f"the session created while the socket was down was still missing from the sidebar"
            f" {_LISTED_WITHIN_S:.0f} s after the socket reconnected"
        )
    finally:
        for session_id in created:
            _delete_session(base_url, session_id)
