"""E2E: a pinned space's session-state marker lines up with the session rows' markers.

The session list reserves a scrollbar gutter. Where scrollbars take room, as in a desktop
browser, the gutter is a few pixels wide; a phone overlays its scrollbars, so it takes none.
The pinned list keeps the same gutter, and its marker sits at the same edge as a session row's,
so the dots form one column in both modes. Each test checks which mode it ran in. Folded, the
Spaces row carries the hidden pins' marker, in the same column.
"""

from __future__ import annotations

from collections.abc import Callable

import httpx
import pytest
from playwright.sync_api import Browser, Page, expect

from tests.e2e_ui.spaces.space_setup import session, space_with_session

_UI_MS = 30_000
_MARKER_CENTERS = """() => {
  const pinned = document.querySelector('ul[aria-label="Pinned spaces"]');
  const badges = [...document.querySelectorAll('[data-testid="session-state-badge"]')];
  const center = (badge) => {
    const box = badge.getBoundingClientRect();
    return (box.left + box.right) / 2;
  };
  return {
    pinned: badges.filter((badge) => pinned.contains(badge)).map(center),
    sessions: badges.filter((badge) => !pinned.contains(badge)).map(center),
    gutter: pinned.offsetWidth - pinned.clientWidth,
  };
}"""

# Measured together, so a sidebar still sliding in moves every marker alike.
_FOLDED_MARKER_CENTERS = """() => {
  const center = (badge) => {
    const box = badge.getBoundingClientRect();
    return (box.left + box.right) / 2;
  };
  const folded = document.querySelector(
    '[data-testid="pinned-spaces-hidden-state"] [data-testid="session-state-badge"]',
  );
  const sessions = [...document.querySelectorAll('[data-testid="session-state-badge"]')].filter(
    (badge) => badge !== folded,
  );
  return { spaces: center(folded), sessions: sessions.map(center) };
}"""


def _mark_unread(base: str, session_id: str) -> None:
    httpx.put(
        f"{base}/v1/sessions/{session_id}/read-state",
        json={"last_seen": 0, "unread": True},
        timeout=10.0,
    ).raise_for_status()


def _check_markers_line_up(page: Page, base: str, *, scrollbars_take_room: bool) -> None:
    space_id, space_session = space_with_session(base, "Launch board")
    httpx.put(
        f"{base}/v1/spaces/{space_id}/pin", json={"pinned": True}, timeout=10.0
    ).raise_for_status()
    other = session(base)
    for session_id in (space_session, other):
        _mark_unread(base, session_id)
    page.goto(f"{base}/c/{session(base)}")
    toggle = page.get_by_role("button", name="Open sidebar")
    if toggle.is_visible():
        toggle.click()
    pinned = page.get_by_role("list", name="Pinned spaces")
    # The tests share a server, so an earlier test's pinned space can show a marker too.
    expect(pinned.get_by_test_id("session-state-badge").first).to_be_visible(timeout=_UI_MS)
    centers = page.evaluate(_MARKER_CENTERS)
    assert centers["pinned"] and centers["sessions"], centers
    assert (centers["gutter"] > 0) is scrollbars_take_room, centers
    column = centers["pinned"][0]
    for center in centers["pinned"] + centers["sessions"]:
        assert abs(center - column) < 1, centers

    # Fold the pins: Spaces now carries their marker, still in the session markers' column.
    spaces = page.get_by_test_id("spaces-nav")
    spaces.focus()
    spaces.press("ArrowLeft")
    expect(spaces).to_have_attribute("aria-expanded", "false", timeout=_UI_MS)
    expect(page.get_by_test_id("pinned-spaces-hidden-state")).to_be_visible(timeout=_UI_MS)
    folded = page.evaluate(_FOLDED_MARKER_CENTERS)
    assert folded["sessions"], folded
    for center in folded["sessions"]:
        assert abs(center - folded["spaces"]) < 1, folded


@pytest.mark.browser_context_args(
    viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True
)
@pytest.mark.timeout(240)
def test_on_a_phone_the_pinned_marker_lines_up_with_the_session_markers(
    page: Page, spaces_server: str
) -> None:
    _check_markers_line_up(page, spaces_server, scrollbars_take_room=False)


@pytest.mark.timeout(240)
def test_on_desktop_the_pinned_marker_lines_up_with_the_session_markers(
    launch_browser: Callable[..., Browser], spaces_server: str
) -> None:
    # Headless Chromium hides scrollbars by default; keep them so the gutter takes real
    # width, as it does in desktop browsers.
    browser = launch_browser(ignore_default_args=["--hide-scrollbars"])
    try:
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        _check_markers_line_up(page, spaces_server, scrollbars_take_room=True)
    finally:
        browser.close()
