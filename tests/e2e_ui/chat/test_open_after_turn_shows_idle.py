"""A chat whose first load outlasts a whole turn settles on idle.

Opening a session's page reads a snapshot of the session while its live
stream starts. When a turn starts and finishes before that snapshot arrives,
the snapshot (read mid-turn) still says running, and the page kept it: the
finished turn showed the Working indicator and Interrupt for about a minute,
until the page's periodic status check, while the server was already idle.
This holds the page's snapshot read, runs a whole turn through the API with
the page's stream open, releases the snapshot read mid-turn, and requires the
page to show the session idle.
"""

from __future__ import annotations

import re
import time
from urllib.parse import urlsplit

import httpx
from playwright.sync_api import Page, Response, Route, expect

from tests.e2e_ui.conftest import configure_mock_llm

_COMPOSER = "Send a message…"
_WORKING = '[data-testid="working-indicator"]'
_MARKER = "turn-during-first-load"
# Long enough to read the snapshot while the turn runs; the page's snapshot
# read times out after 15 s, so the whole hold stays well inside that.
_TURN_DELAY_S = 2.0
# A page tracking the session's live status settles within a few seconds;
# the stale status lasted until the page's 60 s status check.
_SETTLE_MS = 8_000


def _server_status(base_url: str, session_id: str) -> str | None:
    resp = httpx.get(f"{base_url}/v1/sessions/{session_id}", timeout=10.0)
    resp.raise_for_status()
    return resp.json().get("status")


def _wait_server_status(page: Page, base_url: str, session_id: str, status: str) -> None:
    deadline = time.monotonic() + 30
    while _server_status(base_url, session_id) != status:
        assert time.monotonic() < deadline, f"the server never reported the session {status}"
        page.wait_for_timeout(50)


def test_chat_settles_on_idle_when_a_turn_ends_during_its_first_load(
    page: Page,
    seeded_session: tuple[str, str],
    mock_llm_server_url: str,
) -> None:
    base_url, session_id = seeded_session
    configure_mock_llm(
        mock_llm_server_url,
        [{"text": "finished during the first load", "delay": _TURN_DELAY_S}],
        key="turn_during_first_load",
        match=_MARKER,
    )

    held: list[Route] = []

    def hold_first_snapshot(route: Route) -> None:
        if route.request.method == "GET" and not held:
            held.append(route)
            return
        route.continue_()

    page.route(
        re.compile(rf"/v1/sessions/{re.escape(session_id)}(\?[^/]*)?$"), hold_first_snapshot
    )
    streams: list[Response] = []
    stream_path = f"/v1/sessions/{session_id}/stream"
    page.on(
        "response",
        lambda response: (
            streams.append(response) if urlsplit(response.url).path == stream_path else None
        ),
    )
    page.goto(f"{base_url}/c/{session_id}")

    deadline = time.monotonic() + 30
    while not (held and streams):
        assert time.monotonic() < deadline, "the page never read the session and opened its stream"
        page.wait_for_timeout(50)

    resp = httpx.post(
        f"{base_url}/v1/sessions/{session_id}/events",
        json={
            "type": "message",
            "data": {"role": "user", "content": [{"type": "input_text", "text": _MARKER}]},
        },
        timeout=30.0,
    )
    resp.raise_for_status()
    _wait_server_status(page, base_url, session_id, "running")
    snapshot = held[0].fetch()
    assert snapshot.json()["status"] == "running", "the held snapshot was not read mid-turn"
    _wait_server_status(page, base_url, session_id, "idle")
    # The turn's last live edges reach the page before its snapshot does.
    page.wait_for_timeout(1_000)
    held[0].fulfill(response=snapshot)

    expect(page.get_by_text("finished during the first load")).to_be_visible(timeout=30_000)
    expect(page.get_by_placeholder(_COMPOSER)).to_be_visible()
    expect(page.locator(_WORKING), "the finished turn is still shown working").to_have_count(
        0, timeout=_SETTLE_MS
    )
    expect(page.get_by_role("button", name="Interrupt", exact=True)).to_have_count(0)
