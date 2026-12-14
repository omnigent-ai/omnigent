"""E2E: a rename's late answer doesn't paint over the newer name the server holds.

Two renames of one session, the first from its sidebar row and the second from
the chat header (each place disables only its own Rename while it waits). The
first reaches the server, but its answer is held back on the way to the page
until the second rename has landed and shown. The server then holds the second
name, so the page should keep showing it when the first rename's answer finally
arrives. Everything is the real server; only the delivery of one response is
delayed.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from uuid import uuid4

import httpx
from playwright.sync_api import APIResponse, Page, Route, expect

from tests._helpers.sidebar import session_actions_panel

_TIMEOUT_MS = 30_000


def _wait_for(page: Page, check: Callable[[], bool], timeout_s: float) -> bool:
    """Wait for ``check``, through Playwright so the route handlers keep answering."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if check():
            return True
        page.wait_for_timeout(250)
    return check()


def _rename_from_sidebar(page: Page, session_id: str, title: str) -> None:
    row = page.locator("li").filter(has=page.locator(f'a[href="/c/{session_id}"]'))
    # Hover first so the desktop hover-revealed kebab trigger is interactable.
    row.hover()
    session_actions_panel(page).get_by_test_id("conversation-actions").click()
    page.get_by_test_id("rename-conversation").click()
    edit = page.get_by_test_id("rename-conversation-input")
    expect(edit).to_be_visible()
    edit.fill(title)
    edit.press("Enter")


def _rename_from_header(page: Page, title: str) -> None:
    page.get_by_role("button", name="Conversation actions").last.click()
    page.get_by_role("menuitem", name="Rename").first.click()
    title_box = page.locator("input:focus, textarea:focus").first
    title_box.fill(title)
    title_box.press("Enter")


def test_late_answer_to_an_older_rename_keeps_the_newer_name(
    page: Page, seeded_session: tuple[str, str]
) -> None:
    """The first rename's answer arrives after the second's: the page keeps the second name."""
    base_url, session_id = seeded_session
    tag = uuid4().hex[:6]
    first, second = f"first-name-{tag}", f"second-name-{tag}"
    page.goto(f"{base_url}/c/{session_id}")
    expect(page.get_by_role("button", name="Conversation actions").last).to_be_visible(
        timeout=_TIMEOUT_MS
    )
    held: list[tuple[Route, APIResponse]] = []
    passed: list[str] = []

    def handle(route: Route) -> None:
        if route.request.method != "PATCH":
            route.continue_()
            return
        if not held:
            # The first rename reaches the server now; only its answer to the page waits.
            held.append((route, route.fetch()))
            return
        passed.append(route.request.url)
        route.continue_()

    page.route(f"**/v1/sessions/{session_id}", handle)

    def server_title() -> str | None:
        return httpx.get(f"{base_url}/v1/sessions/{session_id}", timeout=10.0).json().get("title")

    failures: list[str] = []
    _rename_from_sidebar(page, session_id, first)
    if not _wait_for(page, lambda: server_title() == first and len(held) == 1, timeout_s=20):
        failures.append(f"the first rename reached the server: title is {server_title()!r}")
    _rename_from_header(page, second)
    if not _wait_for(page, lambda: server_title() == second, timeout_s=20):
        failures.append(f"the second rename reached the server: title is {server_title()!r}")
    expect(page.get_by_text(second).first).to_be_visible(timeout=_TIMEOUT_MS)

    # Now the first rename's answer arrives, late. Watch the page from that moment: the stale
    # name can show for a moment before a later refresh puts the server's name back.
    route, response = held[0]
    route.fulfill(response=response)
    showed_first = False
    deadline = time.monotonic() + 3
    while not showed_first and time.monotonic() < deadline:
        showed_first = page.get_by_text(first).count() > 0
        page.wait_for_timeout(50)

    if server_title() != second:
        failures.append(f"the server holds the second name: title is {server_title()!r}")
    if showed_first:
        failures.append("the page went back to the first name after its late answer")
    if not page.get_by_text(second).count():
        failures.append("the page no longer shows the second name")
    if len(passed) != 1:
        failures.append(f"exactly one more rename went to the server: saw {len(passed)}")
    assert not failures, "late rename answer:\n" + "\n".join(failures)
