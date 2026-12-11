"""E2E: a session's space tab can be hidden and shown again, and a space opened from Spaces shows.

A full screen space also stays full screen when the window crosses the phone breakpoint, in
either direction, with its session's URL still naming it.

Hiding a space from a session's side panel (its ×) takes it off that session only. Opening the
space again from the Spaces list, the panel's "Open new" menu, the session's "Show space…" menu, or
a ``?space=`` link must show it in that session, not just open the session. Runs on a dedicated
server with the spaces feature on; a space's page is a static one, so no LLM or host runs.
"""

from __future__ import annotations

import os
import secrets

import pytest
from playwright.sync_api import Page, expect

from tests.e2e_ui.spaces.space_setup import STORY, shown_in, space_with_session, story

_UI_MS = 20_000
_DESKTOP = {"width": 1280, "height": 800}
_PHONE = {"width": 1000, "height": 800}
# Set to a directory to save screenshots of each step.
_SHOTS = os.environ.get("SPACE_TAB_REOPEN_SHOTS")
_HIDE = "Hide from this session"


def _unique_name() -> str:
    """A space name no other test on this shared server uses, so its list row is found alone."""
    return f"Quarterly review {secrets.token_hex(3)}"


def _tab(page: Page, name: str):
    return page.locator('[data-testid="space-rail-tab"]').filter(has_text=name)


def _hide(page: Page, name: str) -> None:
    """Hides the named space's tab from this session with its × button, the tab's last button."""
    tab = _tab(page, name)
    expect(tab).to_be_visible(timeout=_UI_MS)
    tab.locator("button").last.click()
    expect(tab).to_have_count(0, timeout=_UI_MS)


def _shot(page: Page, name: str) -> None:
    if _SHOTS:
        page.screenshot(path=os.path.join(_SHOTS, f"{name}.png"))


def test_a_hidden_space_opened_from_spaces_shows_full_screen_in_its_session(
    page: Page, spaces_server: str
) -> None:
    base = spaces_server
    name = _unique_name()
    space_id, session_id = space_with_session(base, name)
    page.set_viewport_size({"width": 1280, "height": 800})

    page.goto(f"{base}/c/{session_id}")
    _hide(page, name)
    # Hiding takes the space off this session only: the server keeps it as hidden, not gone.
    assert shown_in(base, session_id) == []

    # Spaces in the left navigation, then the space: the session opens with the space full screen.
    page.get_by_test_id("spaces-nav").click()
    page.get_by_test_id("spaces-list").get_by_test_id("space-row").filter(
        has_text=name
    ).get_by_role("button", name=f"Open {name}").click()
    expect(page).to_have_url(f"{base}/c/{session_id}?space={space_id}", timeout=_UI_MS)
    expect(story(page)).to_have_text(STORY, timeout=_UI_MS)
    _shot(page, "reopen_from_spaces_full_screen")
    assert shown_in(base, session_id) == [space_id]


def test_a_hidden_space_comes_back_from_the_open_new_menu(page: Page, spaces_server: str) -> None:
    base = spaces_server
    name = _unique_name()
    space_id, session_id = space_with_session(base, name)
    page.set_viewport_size({"width": 1280, "height": 800})

    page.goto(f"{base}/c/{session_id}")
    _hide(page, name)

    # The "+" menu lists the spaces this session can show, the hidden one marked as hidden.
    page.get_by_role("button", name="Open new").click()
    item = page.get_by_role("menuitem").filter(has_text=name)
    expect(item).to_contain_text("Hidden", timeout=_UI_MS)
    _shot(page, "open_new_menu_lists_hidden_space")
    item.click()

    expect(_tab(page, name)).to_be_visible(timeout=_UI_MS)
    expect(story(page)).to_have_text(STORY, timeout=_UI_MS)
    assert shown_in(base, session_id) == [space_id]


def test_a_hidden_space_comes_back_from_the_session_menu(page: Page, spaces_server: str) -> None:
    base = spaces_server
    name = _unique_name()
    space_id, session_id = space_with_session(base, name)
    page.set_viewport_size({"width": 1280, "height": 800})

    page.goto(f"{base}/c/{session_id}")
    _hide(page, name)

    page.get_by_role("banner").get_by_role("button", name="Conversation actions").click()
    page.get_by_role("menuitem", name="Show space…").click()
    page.get_by_role("menuitem").filter(has_text=name).click()

    expect(_tab(page, name)).to_be_visible(timeout=_UI_MS)
    expect(story(page)).to_have_text(STORY, timeout=_UI_MS)
    assert shown_in(base, session_id) == [space_id]


def test_a_space_link_to_a_hidden_space_shows_it_again(page: Page, spaces_server: str) -> None:
    base = spaces_server
    name = _unique_name()
    space_id, session_id = space_with_session(base, name)
    page.set_viewport_size({"width": 1280, "height": 800})

    page.goto(f"{base}/c/{session_id}")
    _hide(page, name)
    assert shown_in(base, session_id) == []

    # Reloading or opening the page's link names the space, which the session shows again.
    page.goto(f"{base}/c/{session_id}?space={space_id}")
    expect(story(page)).to_have_text(STORY, timeout=_UI_MS)
    assert shown_in(base, session_id) == [space_id]


def _workspace_toolbar_open_sidebar(page: Page):
    """The panel's "Open sidebar" button, shown while a desktop full screen hides the sidebar."""
    return page.get_by_role("toolbar", name="Workspace tabs").get_by_label("Open sidebar")


@pytest.mark.parametrize(
    ("start", "then"),
    [
        pytest.param(_DESKTOP, [_PHONE, _DESKTOP], id="desktop-first"),
        pytest.param(_PHONE, [_DESKTOP, _PHONE], id="phone-first"),
    ],
)
def test_a_full_screen_space_survives_crossing_the_phone_breakpoint(
    page: Page, spaces_server: str, start: dict[str, int], then: list[dict[str, int]]
) -> None:
    """Each resize keeps the space shown and the URL naming it; desktop shows the open sidebar."""
    base = spaces_server
    space_id, session_id = space_with_session(base, f"Breakpoint {start['width']}")
    url = f"{base}/c/{session_id}?space={space_id}"
    page.set_viewport_size(start)
    page.goto(url)
    for viewport in then:
        expect(story(page)).to_have_text(STORY, timeout=_UI_MS)
        expect(page).to_have_url(url, timeout=_UI_MS)
        page.set_viewport_size(viewport)
        if viewport == _DESKTOP:
            # The desktop panel is full screen: its sidebar is closed behind it.
            expect(_workspace_toolbar_open_sidebar(page)).to_be_visible(timeout=_UI_MS)
    expect(story(page)).to_have_text(STORY, timeout=_UI_MS)
    expect(page).to_have_url(url, timeout=_UI_MS)


def test_space_full_screen_mode_memory_and_sidebar_rules(page: Page, spaces_server: str) -> None:
    """Verifies (a) new-tab URL collapses sidebar, (b) left-nav open remembers full-screen mode
    while keeping sidebar unchanged, and (c) right-sidebar Full screen keeps sidebar unchanged."""
    base = spaces_server
    name = _unique_name()
    space_id, session_id = space_with_session(base, name)
    page.set_viewport_size(_DESKTOP)
    sidebar = page.locator('aside[aria-label="Conversations"]')
    spaces_nav = page.get_by_test_id("spaces-nav")
    rail = page.get_by_role("complementary", name="Workspace")

    def open_from_spaces_list() -> None:
        spaces_nav.click()
        page.get_by_test_id("spaces-list").get_by_test_id("space-row").filter(
            has_text=name
        ).get_by_role("button", name=f"Open {name}").click()

    # (a) Opening a space URL in a fresh browser tab opens full screen with sidebar collapsed.
    page.goto(f"{base}/space/{space_id}")
    expect(page).to_have_url(f"{base}/c/{session_id}?space={space_id}", timeout=_UI_MS)
    expect(story(page)).to_have_text(STORY, timeout=_UI_MS)
    expect(_workspace_toolbar_open_sidebar(page)).to_be_visible(timeout=_UI_MS)
    expect(sidebar).to_have_attribute("inert", "", timeout=_UI_MS)

    # Expand the left navigation sidebar, switch to Spaces, and reopen from left navigation:
    # (b) opens in remembered full-screen mode and keeps the left sidebar expanded.
    _workspace_toolbar_open_sidebar(page).click()
    expect(sidebar).not_to_have_attribute("inert", "", timeout=_UI_MS)
    open_from_spaces_list()
    expect(page).to_have_url(f"{base}/c/{session_id}?space={space_id}", timeout=_UI_MS)
    expect(story(page)).to_have_text(STORY, timeout=_UI_MS)
    expect(sidebar).not_to_have_attribute("inert", "", timeout=_UI_MS)

    # Exit full screen (docked beside the session); sidebar stays expanded.
    rail.get_by_role("button", name="Open session").click()
    expect(page).to_have_url(f"{base}/c/{session_id}", timeout=_UI_MS)
    expect(sidebar).not_to_have_attribute("inert", "", timeout=_UI_MS)

    # Switch to Spaces and open the space again from left navigation:
    # (b) remembers docked mode and keeps the left sidebar expanded.
    open_from_spaces_list()
    expect(page).to_have_url(f"{base}/c/{session_id}", timeout=_UI_MS)
    expect(_tab(page, name)).to_be_visible(timeout=_UI_MS)
    expect(story(page)).to_have_text(STORY, timeout=_UI_MS)
    expect(sidebar).not_to_have_attribute("inert", "", timeout=_UI_MS)

    # (c) Clicking Full screen from the right sidebar enters full screen, keeping sidebar expanded.
    rail.get_by_role("button", name="Full screen").click()
    expect(page).to_have_url(f"{base}/c/{session_id}?space={space_id}", timeout=_UI_MS)
    expect(story(page)).to_have_text(STORY, timeout=_UI_MS)
    expect(sidebar).not_to_have_attribute("inert", "", timeout=_UI_MS)

    # Switch to Spaces and return: (b) remembers full-screen mode and keeps sidebar expanded.
    open_from_spaces_list()
    expect(page).to_have_url(f"{base}/c/{session_id}?space={space_id}", timeout=_UI_MS)
    expect(story(page)).to_have_text(STORY, timeout=_UI_MS)
    expect(sidebar).not_to_have_attribute("inert", "", timeout=_UI_MS)
