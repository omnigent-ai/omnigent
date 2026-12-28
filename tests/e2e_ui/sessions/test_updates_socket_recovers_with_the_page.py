"""The live-updates socket comes back with the rest of the page once a rate limit lifts.

Under a browser-wide rate limit the page's reads are refused with 429 and a
``Retry-After``, which opens a page-wide window that the updates socket's redials
wait out too. The browser sees a refused upgrade only as a dropped connection. When
the limit lifts, the first read that gets through tells the page it's over, so the
socket should redial then, not after the rest of the window it was waiting out.

The test refuses every ``/v1`` read with ``429, Retry-After: 30`` and every
updates-socket upgrade. Clicking around sends a read that is refused, so the page
holds a window while the socket redials into it. It then lifts the limit, opens a
page it hasn't visited so a read gets through, and requires the socket to be back
within a few seconds of that read. The
refusals stay short of the socket's stretched cap, so only the window can hold it back.
"""

from __future__ import annotations

import json
import time

from playwright.sync_api import Page, Route, WebSocketRoute, expect

# How long after the read that opens the window the limit lifts; the socket has redialed
# into the window by then (its own waits are at most 5 s this early).
_LIFT_AFTER_WINDOW_OPENS_S = 8.0
# The socket must be back this soon after the first read that gets through.
_BACK_AFTER_FIRST_SUCCESS_S = 5.0
# Long enough to see a socket held back by the ~30 s window.
_WATCH_AFTER_LIFT_S = 45.0

_REFUSAL = {
    "status": 429,
    "headers": {"Content-Type": "application/json", "Retry-After": "30"},
    "body": json.dumps(
        {
            "error": {
                "code": "rate_limited",
                "message": "Too many requests; retry in 30 s.",
                "limit": {"name": "reads", "scope": "user", "retry_after_s": 30},
            }
        }
    ),
}


def test_updates_socket_comes_back_with_the_first_read_after_a_limit(
    page: Page, seeded_session: tuple[str, str]
) -> None:
    base_url, _ = seeded_session
    refusing = {"on": False}
    refused_reads: list[float] = []
    reads_through: list[float] = []
    dials: list[float] = []
    connected: list[float] = []
    to_close: list[WebSocketRoute] = []
    live: list[WebSocketRoute] = []

    def reads(route: Route) -> None:
        if refusing["on"]:
            refused_reads.append(time.monotonic())
            route.fulfill(**_REFUSAL)
            return
        route.continue_()

    def answered(response) -> None:
        if "/v1/" in response.url and response.ok and not refusing["on"]:
            reads_through.append(time.monotonic())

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
    page.on("response", answered)
    page.goto(f"{base_url}/")
    expect(page.get_by_role("link", name="Automations")).to_be_visible(timeout=60_000)
    deadline = time.monotonic() + 30
    while not connected:
        assert time.monotonic() < deadline, "the updates socket never connected"
        page.wait_for_timeout(200)

    def wait(seconds: float) -> None:
        """Wait in the page, closing refused upgrades as they come."""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            while to_close:
                to_close.pop().close(code=1011, reason="")
            page.wait_for_timeout(200)

    # The limit starts: every read and every upgrade is refused.
    page.route("**/v1/**", reads)
    refusing["on"] = True
    for ws in live:
        ws.close(code=1011, reason="")
    wait(10.0)
    # The user moves around the page; a read it sends is refused and opens the page's window.
    # A page whose data is still fresh sends none, so go on to the next until one is refused.
    refused_before = len(refused_reads)
    for name in ("Workflows", "Inbox"):
        page.get_by_role("link", name=name).click()
        wait(2.0)
        if len(refused_reads) > refused_before:
            break
    assert len(refused_reads) > refused_before, (
        "no read was refused, so the page never opened a rate-limit window"
    )
    window_opened = refused_reads[refused_before]
    wait(max(0.0, window_opened + _LIFT_AFTER_WINDOW_OPENS_S - time.monotonic()))

    # The limit lifts, and the user's next click gets a read through.
    refusing["on"] = False
    wait(0.5)
    reconnects_before = len(connected)
    reads_before = len(reads_through)
    page.get_by_role("link", name="Automations").click()
    lifted = time.monotonic()
    while len(connected) == reconnects_before and time.monotonic() - lifted < _WATCH_AFTER_LIFT_S:
        wait(0.2)

    after_lift = reads_through[reads_before:]
    first_read = after_lift[0] - lifted if after_lift else None
    back = connected[reconnects_before] - lifted if len(connected) > reconnects_before else None
    print(
        f"window opened {window_opened - lifted:.1f} s; refused upgrades at"
        f" {[round(d - lifted, 1) for d in dials]} s; first read through at"
        f" {first_read if first_read is None else round(first_read, 1)} s; socket back at"
        f" {back if back is None else round(back, 1)} s (relative to the lift)"
    )
    assert first_read is not None, "no read got through after the limit lifted"
    assert back is not None, f"the socket stayed down {_WATCH_AFTER_LIFT_S:.0f} s after the lift"
    assert back - first_read <= _BACK_AFTER_FIRST_SUCCESS_S, (
        f"the socket came back {back - first_read:.1f} s after the first read got through,"
        " waiting out the rest of the page's rate-limit window"
    )
