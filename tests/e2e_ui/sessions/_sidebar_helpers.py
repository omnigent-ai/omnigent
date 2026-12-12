"""Shared session and sidebar setup for browser journeys through the real server."""

import re
import time
from collections.abc import Iterator

import httpx
import pytest
from playwright.sync_api import Locator, Page, Route, expect

from tests.e2e_ui.conftest import _server_state


def wait_for_sidebar_collapse(page: Page) -> None:
    """Wait for the closed sidebar to release its layout width before measuring."""
    page.wait_for_function(
        "() => [...document.querySelectorAll('.conversations-sidebar')]"
        ".every((sidebar) => sidebar.getBoundingClientRect().width === 0)"
    )
    page.evaluate(
        "() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)))"
    )


def wait_for_sidebar_peek(page: Page) -> Locator:
    """Wait for the peeking sidebar to open and finish its slide-in animation."""
    aside = page.locator("aside.conversations-sidebar")
    expect(aside).to_have_class(re.compile(r"\bis-peek\b"))
    expect(aside).to_have_css("pointer-events", "auto")
    aside.evaluate(
        """async (el) => {
            await new Promise((done) => requestAnimationFrame(done));
            await Promise.allSettled(el.getAnimations().map((animation) => animation.finished));
            await new Promise((done) =>
                requestAnimationFrame(() => requestAnimationFrame(done))
            );
        }"""
    )
    return aside


def sidebar_row(page: Page, session_id: str) -> Locator:
    """Locate the sidebar row (``<li>``) for *session_id* by its href."""
    return page.locator("li").filter(has=page.locator(f'a[href="/c/{session_id}"]'))


def unread_dot(row: Locator) -> Locator:
    """Locate the row's unread dot: the unseen session-state badge."""
    return row.locator('[data-testid="session-state-badge"][data-state="unseen"]')


def patch_session(base_url: str, session_id: str, **fields: object) -> None:
    """PATCH session fields such as ``title`` or ``archived`` over the API."""
    response = httpx.patch(f"{base_url}/v1/sessions/{session_id}", json=fields, timeout=10.0)
    response.raise_for_status()


def session_archived(base_url: str, session_id: str) -> bool:
    """Whether the server reports the session archived, e.g. inside ``poll_until``."""
    response = httpx.get(f"{base_url}/v1/sessions/{session_id}", timeout=10.0)
    response.raise_for_status()
    return response.json()["archived"] is True


_FORK_PATH = re.compile(r"/v1/sessions/[^/?]+/fork$")


def owns_live_server(config: pytest.Config) -> bool:
    """Whether ``live_server`` is this pytest process's own spawned server.

    False for ``--ui-base-url`` and the prepared repro instance, whose sessions belong to others.
    """
    return not _server_state.get("workflow_owned") and not config.getoption("--ui-base-url")


def mark_other_sessions_read(config: pytest.Config, base_url: str, keep_id: str) -> None:
    """On this process's own server, mark every session but ``keep_id`` read.

    Each xdist worker's tests share one server, so sessions earlier tests left would add to an
    unread or inbox count. On a shared server this does nothing and the count stands as before.
    """
    if not owns_live_server(config):
        return
    response = httpx.get(
        f"{base_url}/v1/sessions",
        params={"visibility": "all", "include_archived": "true", "limit": 1000},
        timeout=10.0,
    )
    response.raise_for_status()
    now = int(time.time())
    for item in response.json()["data"]:
        if item["id"] == keep_id:
            continue
        httpx.put(
            f"{base_url}/v1/sessions/{item['id']}/read-state",
            json={"last_seen": max(now, int(item.get("updated_at") or 0)), "unread": False},
            timeout=10.0,
        ).raise_for_status()


def delete_forked_sessions(config: pytest.Config, page: Page, base_url: str) -> Iterator[None]:
    """Fixture body: at teardown, delete the sessions this test's fork requests created.

    A route reads each fork's id before the browser sees the response, so a fork is removed even
    if the test fails right after the server creates it. Nothing is deleted on a shared server.
    A test's own fork route must call ``route.fallback()`` so this one still runs.
    """
    created: list[str] = []

    def record(route: Route) -> None:
        if route.request.method != "POST":
            route.fallback()
            return
        response = route.fetch()
        if response.ok:
            created.append(response.json()["id"])
        route.fulfill(response=response)

    page.route(_FORK_PATH, record)
    yield
    if not owns_live_server(config):
        return
    for fork_id in created:
        deleted = httpx.delete(f"{base_url}/v1/sessions/{fork_id}", timeout=10.0)
        if deleted.status_code not in (200, 204, 404):
            pytest.fail(f"deleting forked session {fork_id} returned {deleted.status_code}")


def enable_grouping_ui(page: Page, enabled: bool = True) -> None:
    """Advertise the ``sidebar_grouping_ui`` release flag on the live server's info."""

    def serve_info(route: Route) -> None:
        response = route.fetch()
        info = response.json()
        info["features"] = {**info.get("features", {}), "sidebar_grouping_ui": enabled}
        route.fulfill(response=response, json=info)

    page.route("**/v1/info", serve_info)


def open_session_filters(page: Page) -> None:
    """Open the sidebar's Owner submenu."""
    page.get_by_test_id("session-filter").click()
    page.get_by_test_id("session-display-menu").click()


def choose_session_filter(page: Page, value: str) -> None:
    """Choose owners and the separate archive toggle, then close the menu."""
    page.get_by_test_id("session-filter").click()
    archive = page.get_by_test_id("session-filter-archived")
    if (archive.get_attribute("aria-checked") == "true") != (value == "archived"):
        archive.click()
    if value == "archived":
        page.keyboard.press("Escape")
        return
    page.get_by_test_id("session-display-menu").click()
    for owner in ("mine", "shared"):
        option = page.get_by_test_id(f"session-owner-{owner}")
        expect(option).to_be_visible()
        checked = value == "all" or value == owner
        if (option.get_attribute("aria-checked") == "true") != checked:
            option.click()
        expect(option).to_have_attribute("aria-checked", str(checked).lower())
    page.keyboard.press("Escape")
    page.keyboard.press("Escape")
