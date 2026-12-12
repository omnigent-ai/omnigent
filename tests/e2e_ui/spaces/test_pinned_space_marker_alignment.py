"""E2E: a pinned space's session-state marker lines up with the session rows' markers.

A phone overlays its scrollbars, so the session list's reserved scrollbar gutter takes no
room there. The pinned list keeps the same gutter, and its marker sits at the same edge as a
session row's, so the dots form one column whether scrollbars take room or overlay.
"""

from __future__ import annotations

import httpx
import pytest
from playwright.sync_api import Page, expect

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
  };
}"""


def _mark_unread(base: str, session_id: str) -> None:
    httpx.put(
        f"{base}/v1/sessions/{session_id}/read-state",
        json={"last_seen": 0, "unread": True},
        timeout=10.0,
    ).raise_for_status()


def _check_markers_line_up(page: Page, base: str) -> None:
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
    column = centers["pinned"][0]
    for center in centers["pinned"] + centers["sessions"]:
        assert abs(center - column) < 1, centers


@pytest.mark.browser_context_args(
    viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True
)
@pytest.mark.timeout(240)
def test_on_a_phone_the_pinned_marker_lines_up_with_the_session_markers(
    page: Page, spaces_server: str
) -> None:
    _check_markers_line_up(page, spaces_server)


@pytest.mark.browser_context_args(viewport={"width": 1440, "height": 900})
@pytest.mark.timeout(240)
def test_on_desktop_the_pinned_marker_lines_up_with_the_session_markers(
    page: Page, spaces_server: str
) -> None:
    _check_markers_line_up(page, spaces_server)
