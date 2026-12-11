"""E2E: a rename the rate limiter holds back keeps its new name in the sidebar until it lands.

The rename's ``PATCH`` gets the platform's 429 (``Retry-After: 1``) for 20 s, so the page
waits it out, showing the new name. Meanwhile the user sends a message, which refreshes the
sidebar's session list from the server, which still holds the old name. The sidebar row
should keep the new name the whole time, and after the limit lifts, when the rename lands.
Everything is the real server; only the rename's answers come from an in-test limiter.
"""

from __future__ import annotations

import json
import time
from urllib.parse import urlparse
from uuid import uuid4

import httpx
import pytest
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page, Request, Route, expect

_TIMEOUT_MS = 30_000
_LIMIT_S = 20.0
_PLATFORM_LIMIT = {
    "headers": {"Retry-After": "1"},
    "body": {"error_code": "REQUEST_LIMIT_EXCEEDED", "message": "Too many requests."},
}


def _throttle_for(page: Page, url_glob: str, method: str, seconds: float) -> list[float]:
    """Answer ``method`` requests to ``url_glob`` with the platform's 429 for ``seconds``.

    The limit starts at the first such request.

    :returns: When each refused request came, in seconds after the first.
    """
    refused: list[float] = []
    started: list[float] = []

    def handle(route: Route) -> None:
        if route.request.method != method:
            route.continue_()
            return
        now = time.monotonic()
        if not started:
            started.append(now)
        if now - started[0] >= seconds:
            route.continue_()
            return
        refused.append(round(now - started[0], 2))
        route.fulfill(
            status=429,
            headers={"Content-Type": "application/json", **_PLATFORM_LIMIT["headers"]},
            body=json.dumps(_PLATFORM_LIMIT["body"]),
        )

    page.route(url_glob, handle)
    return refused


def _row_text(page: Page, session_id: str) -> str:
    """The sidebar row's text for the session, or "" while it isn't rendered."""
    row = page.locator("li").filter(has=page.locator(f'a[href="/c/{session_id}"]')).first
    try:
        return row.inner_text(timeout=2_000)
    except PlaywrightError:
        return ""


@pytest.mark.timeout(240)
def test_sidebar_keeps_a_pending_rename_over_a_list_refresh(
    page: Page, seeded_session: tuple[str, str]
) -> None:
    """A rename waiting out a 429, then a list refresh: the row keeps the new name throughout."""
    base_url, session_id = seeded_session
    tag = uuid4().hex[:6]
    old, new = f"before-limit-{tag}", f"renamed-under-limit-{tag}"
    httpx.patch(
        f"{base_url}/v1/sessions/{session_id}", json={"title": old}, timeout=10.0
    ).raise_for_status()

    list_fetches: list[float] = []

    def on_request(request: Request) -> None:
        if request.method == "GET" and urlparse(request.url).path == "/v1/sessions":
            list_fetches.append(time.monotonic())

    page.on("request", on_request)
    page.goto(f"{base_url}/c/{session_id}")
    row = page.locator("li").filter(has=page.locator(f'a[href="/c/{session_id}"]')).first
    expect(row).to_contain_text(old, timeout=_TIMEOUT_MS)
    composer = page.get_by_label("Message the agent")
    expect(composer).to_be_visible(timeout=_TIMEOUT_MS)
    refused = _throttle_for(page, f"**/v1/sessions/{session_id}", "PATCH", _LIMIT_S)

    page.get_by_role("button", name="Conversation actions").last.click()
    page.get_by_role("menuitem", name="Rename").first.click()
    title_box = page.locator("input:focus, textarea:focus").first
    title_box.fill(new)
    title_box.press("Enter")
    expect(row).to_contain_text(new, timeout=10_000)
    renamed_at = time.monotonic()
    # Sending a message refreshes the sidebar's list while the rename still waits.
    composer.fill(f"hello while the rename waits {tag}")
    page.get_by_role("button", name="Send", exact=True).click()

    def server_title() -> str | None:
        return httpx.get(f"{base_url}/v1/sessions/{session_id}", timeout=10.0).json().get("title")

    showed_old: list[float] = []
    landed_at: float | None = None
    deadline = renamed_at + 75
    while time.monotonic() < deadline:
        if old in _row_text(page, session_id):
            showed_old.append(round(time.monotonic() - renamed_at, 1))
        if landed_at is None and server_title() == new:
            landed_at = time.monotonic()
        if landed_at is not None and time.monotonic() - landed_at > 5:
            break
        page.wait_for_timeout(250)

    # Positive evidence: the limiter held the rename back, and the list refreshed meanwhile.
    assert refused, "the limiter never refused the rename"
    refreshed = [
        round(at - renamed_at, 1)
        for at in list_fetches
        if at > renamed_at and (landed_at is None or at < landed_at)
    ]
    assert refreshed, "the sidebar's list never refreshed while the rename waited"

    failures: list[str] = []
    if landed_at is None:
        failures.append(f"the rename landed after the limit lifted: title is {server_title()!r}")
    if showed_old:
        failures.append(
            f"the sidebar row kept the new name while the rename waited: it showed {old!r} at "
            f"{showed_old[:6]} s after the rename (list refreshed at {refreshed[:6]} s)"
        )
    final = _row_text(page, session_id)
    if new not in final:
        failures.append(f"the sidebar row shows the new name after the rename lands: {final!r}")
    assert not failures, "pending rename in the sidebar:\n" + "\n".join(failures)
