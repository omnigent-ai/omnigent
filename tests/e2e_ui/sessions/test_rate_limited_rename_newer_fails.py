"""E2E: a newer rename that fails while an older one's retry is in flight stays rolled back.

The user renames the session from the header menu. That ``PATCH`` gets the platform's 429
(``Retry-After: 1``), and the page sends it again once the limit allows; the test holds that
retry in flight. Meanwhile the user renames the session again from its sidebar row, and that
``PATCH`` fails with a 500, so the page rolls the row back to the name the server holds and
says so. Then the user sends a message, which refreshes the sidebar's
session list from the server. The row should keep the rolled-back name, never the failed one,
while the first rename's retry is still out; once the test lets that retry through, the row
shows the name the server then holds. Everything is the real server; only the renames' answers
come from the test.
"""

from __future__ import annotations

import json
import time
from urllib.parse import urlparse
from uuid import uuid4

import httpx
import pytest
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Locator, Page, Request, Route, expect

_TIMEOUT_MS = 30_000
_PLATFORM_LIMIT = {
    "headers": {"Retry-After": "1"},
    "body": {"error_code": "REQUEST_LIMIT_EXCEEDED", "message": "Too many requests."},
}


def _answer_renames(page: Page, session_id: str, first: str, failing: str) -> list[Route]:
    """Refuse the first rename once, hold its retry, and fail every rename to *failing*.

    :returns: The held retries, which the test lets through.
    """
    first_tries: list[float] = []
    held: list[Route] = []

    def handle(route: Route) -> None:
        if route.request.method != "PATCH":
            route.continue_()
            return
        title = (route.request.post_data_json or {}).get("title")
        if title == first:
            first_tries.append(time.monotonic())
            if len(first_tries) == 1:
                route.fulfill(
                    status=429,
                    headers={"Content-Type": "application/json", **_PLATFORM_LIMIT["headers"]},
                    body=json.dumps(_PLATFORM_LIMIT["body"]),
                )
                return
            if len(first_tries) == 2:
                held.append(route)
                return
        if title == failing:
            route.fulfill(
                status=500,
                headers={"Content-Type": "application/json"},
                body=json.dumps({"error": {"code": "internal_error", "message": "Try again."}}),
            )
            return
        route.continue_()

    page.route(f"**/v1/sessions/{session_id}", handle)
    return held


def _row_text(page: Page, session_id: str) -> str:
    """The sidebar row's text for the session, or "" while it isn't rendered."""
    row = page.locator("li").filter(has=page.locator(f'a[href="/c/{session_id}"]')).first
    try:
        return row.inner_text(timeout=2_000)
    except PlaywrightError:
        return ""


def _rename_from_header(page: Page, title: str) -> None:
    """Rename the open session from the header's actions menu."""
    page.get_by_role("button", name="Conversation actions").last.click()
    page.get_by_role("menuitem", name="Rename").first.click()
    title_box = page.locator("input:focus, textarea:focus").first
    title_box.fill(title)
    title_box.press("Enter")


def _rename_from_row(page: Page, row: Locator, title: str) -> None:
    """Rename a session inline from its sidebar row's menu."""
    row.hover()
    row.get_by_test_id("conversation-actions").click()
    page.get_by_test_id("rename-conversation").click()
    edit = page.get_by_test_id("rename-conversation-input")
    edit.fill(title)
    edit.press("Enter")


@pytest.mark.timeout(240)
def test_failed_rename_stays_rolled_back_while_an_older_retry_is_in_flight(
    page: Page, seeded_session: tuple[str, str]
) -> None:
    """A failed rename, then a list refresh, while an older rename's retry is out."""
    base_url, session_id = seeded_session
    tag = uuid4().hex[:6]
    old, first, failing = f"before-renames-{tag}", f"first-rename-{tag}", f"failed-rename-{tag}"
    httpx.patch(
        f"{base_url}/v1/sessions/{session_id}", json={"title": old}, timeout=10.0
    ).raise_for_status()

    list_fetches: list[float] = []

    def on_request(request: Request) -> None:
        if request.method == "GET" and urlparse(request.url).path == "/v1/sessions":
            list_fetches.append(time.monotonic())

    page.on("request", on_request)
    held = _answer_renames(page, session_id, first, failing)
    page.goto(f"{base_url}/c/{session_id}")
    row = page.locator("li").filter(has=page.locator(f'a[href="/c/{session_id}"]')).first
    expect(row).to_contain_text(old, timeout=_TIMEOUT_MS)
    composer = page.get_by_label("Message the agent")
    expect(composer).to_be_visible(timeout=_TIMEOUT_MS)

    _rename_from_header(page, first)
    expect(row).to_contain_text(first, timeout=10_000)
    retry_deadline = time.monotonic() + 15
    while not held and time.monotonic() < retry_deadline:
        page.wait_for_timeout(100)
    assert held, "the first rename was never sent again after its 429"

    # A newer rename while the first one's retry is in flight; it fails and rolls back.
    _rename_from_row(page, row, failing)
    expect(page.get_by_text(f'Couldn\'t rename the session to "{failing}"')).to_be_visible(
        timeout=10_000
    )
    expect(row).to_contain_text(old, timeout=10_000)
    failed_at = time.monotonic()
    # Sending a message refreshes the sidebar's list while the first rename's retry is out.
    composer.fill(f"hello after the failed rename {tag}")
    page.get_by_role("button", name="Send", exact=True).click()

    showed_failed: list[float] = []
    deadline = failed_at + 20
    while time.monotonic() < deadline:
        if failing in _row_text(page, session_id):
            showed_failed.append(round(time.monotonic() - failed_at, 1))
        refreshed_at = [at for at in list_fetches if at > failed_at]
        if refreshed_at and time.monotonic() - refreshed_at[0] > 4:
            break
        page.wait_for_timeout(250)
    refreshed = [round(at - failed_at, 1) for at in list_fetches if at > failed_at]

    # Let the first rename's retry through: the server now holds its name.
    held[0].continue_()

    def server_title() -> str | None:
        return httpx.get(f"{base_url}/v1/sessions/{session_id}", timeout=10.0).json().get("title")

    landed_deadline = time.monotonic() + 15
    while server_title() != first and time.monotonic() < landed_deadline:
        page.wait_for_timeout(250)

    # Positive evidence: the list refreshed while the first rename's retry was still out.
    assert refreshed, "the sidebar's list never refreshed after the failed rename"

    failures: list[str] = []
    if showed_failed:
        failures.append(
            f"the sidebar row kept the rolled-back name while the first rename's retry was out: "
            f"it showed the failed {failing!r} at {showed_failed[:6]} s after the failure "
            f"(list refreshed at {refreshed[:6]} s)"
        )
    landed = server_title()
    if landed != first:
        failures.append(f"the first rename landed once let through: title is {landed!r}")
    try:
        expect(row).to_contain_text(first, timeout=10_000)
    except AssertionError:
        failures.append(
            f"the sidebar row shows the server's name once the first rename settles: "
            f"{_row_text(page, session_id)!r}"
        )
    assert not failures, "failed rename in the sidebar:\n" + "\n".join(failures)
