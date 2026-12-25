"""E2E: with workspace sidebar v2 a session's panes sit edge to edge, with sharp corners.

Sidebar v2 is turned on by answering ``/v1/info`` with it added to the server's own features.
Set ``OMNIGENT_E2E_CAPTURES`` to a directory to keep the screenshots.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
from playwright.sync_api import Locator, Page, Route, expect

from tests.e2e_ui.conftest import open_right_rail
from tests.e2e_ui.desktop._mac_shell import MAC_SHELL_INIT_SCRIPT

_VIEWPORT = {"width": 1440, "height": 900}
_WORKSPACE = 'aside[aria-label="Workspace"]'
_CHAT_PANE = '[data-main-view="chat"] > main[data-session-id]'


def message_composer(page: Page) -> Locator:
    """The session's message box, there once its chat page shows."""
    return page.get_by_role("textbox", name="Message the agent")


_SETTLE_JS = """async () => {
  await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
  const finite = document.getAnimations().filter(
    animation => animation.effect?.getComputedTiming().endTime !== Infinity
  );
  await Promise.all(finite.map(animation => animation.finished.catch(() => {})));
}"""


def _settle(page: Page) -> None:
    """Wait for the transitions under way to end, so the pixels read are the ones the user sees."""
    page.evaluate(_SETTLE_JS)


def _set_features(page: Page, *, tabs_sidebar: bool = True) -> None:
    """Answer ``/v1/info`` with the tabs sidebar on, unless ``tabs_sidebar`` turns it off."""

    def answer(route: Route) -> None:
        response = route.fetch()
        info = response.json()
        info["features"] = {
            **(info.get("features") or {}),
            "workspace_sidebar_v2": tabs_sidebar,
        }
        route.fulfill(response=response, json=info)

    page.route("**/v1/info", answer)


def _open(
    page: Page,
    base_url: str,
    session_id: str,
    *,
    scheme: str,
    tabs_sidebar: bool = True,
) -> None:
    page.set_viewport_size(_VIEWPORT)
    page.emulate_media(color_scheme=scheme)
    _set_features(page, tabs_sidebar=tabs_sidebar)
    page.goto(f"{base_url}/c/{session_id}")
    expect(message_composer(page)).to_be_visible(timeout=30_000)
    _settle(page)


def _workspace_width(page: Page) -> float:
    """The workspace sidebar's width once its slide open, or a resize, has finished."""
    _settle(page)
    return page.locator(_WORKSPACE).evaluate("(el) => el.getBoundingClientRect().width")


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_the_chat_sits_edge_to_edge_with_sharp_corners(
    page: Page, seeded_session: tuple[str, str], scheme: str
) -> None:
    """The chat has no card: no rounded corner and no border; the dark sidebar keeps its edge."""
    base_url, session_id = seeded_session
    _open(page, base_url, session_id, scheme=scheme)
    geometry = page.evaluate(
        """(pane) => {
      const chat = getComputedStyle(document.querySelector(pane));
      const sidebar = getComputedStyle(document.querySelector(".conversations-sidebar"));
      return {
        chatRadius: chat.borderTopLeftRadius,
        chatBorder: chat.borderLeftWidth,
        sidebarBorder: sidebar.borderRightWidth,
      };
    }""",
        _CHAT_PANE,
    )
    assert geometry["chatRadius"] == "0px"
    assert geometry["chatBorder"] == "0px"
    assert geometry["sidebarBorder"] == ("1px" if scheme == "dark" else "0px")


_TOGGLE_SPOT_JS = """() => {
  const header = document.querySelector('header.chat-header');
  const toggle = header?.querySelector('button[aria-label$="right panel"]');
  if (!header || !toggle) return null;
  const headerBox = header.getBoundingClientRect();
  const box = toggle.getBoundingClientRect();
  return {
    fromHeaderEnd: headerBox.right - box.right,
    top: box.top,
    width: box.width,
    height: box.height,
    before: toggle.previousElementSibling?.getAttribute('aria-label') ?? null,
  };
}"""


def _toggle_spot(page: Page) -> dict[str, Any]:
    """Where the header's right-panel toggle sits in the header, once transitions end."""
    _settle(page)
    spot = page.evaluate(_TOGGLE_SPOT_JS)
    assert spot is not None, "the header shows no right-panel toggle"
    return spot


def test_the_header_toggle_beside_share_opens_and_closes_the_sidebar_from_one_spot(
    page: Page, seeded_session: tuple[str, str]
) -> None:
    """The header's toggle stays right after Share, open or collapsed, and the open sidebar's
    corner holds a separate X that closes it too."""
    base_url, session_id = seeded_session
    _open(page, base_url, session_id, scheme="light")
    open_right_rail(page)
    header = page.locator("header.chat-header")
    sidebar = page.locator(_WORKSPACE)
    collapse = header.get_by_role("button", name="Collapse right panel", exact=True)
    expand = header.get_by_role("button", name="Expand right panel", exact=True)
    close = sidebar.get_by_role("button", name="Close right panel", exact=True)
    expect(collapse).to_be_visible()
    expect(collapse.locator("svg.lucide-panel-right-close")).to_have_count(1)
    expect(close).to_be_visible()
    expect(close.locator("svg.lucide-x")).to_have_count(1)
    expect(sidebar.get_by_role("button", name="Collapse right panel")).to_have_count(0)
    open_spot = _toggle_spot(page)
    if target := os.environ.get("OMNIGENT_E2E_CAPTURES"):
        page.screenshot(path=str(Path(target, "sidebar-open-light.png")), animations="disabled")

    collapse.click()
    expect(sidebar).to_have_attribute("data-rail-state", "closed")
    expect(expand).to_be_visible()
    collapsed_spot = _toggle_spot(page)
    if target := os.environ.get("OMNIGENT_E2E_CAPTURES"):
        page.screenshot(
            path=str(Path(target, "sidebar-collapsed-light.png")), animations="disabled"
        )
    # Single-user mode hides Share, so the menu that precedes it is the toggle's neighbour.
    # Same neighbour, same end of the header, same row and size: the toggle never jumps.
    assert open_spot["before"] == collapsed_spot["before"] == "Session actions", (
        open_spot,
        collapsed_spot,
    )
    for key in ("fromHeaderEnd", "top", "width", "height"):
        assert abs(open_spot[key] - collapsed_spot[key]) <= 0.5, (key, open_spot, collapsed_spot)

    expand.click()
    expect(close).to_be_visible()
    close.click()
    expect(sidebar).to_have_attribute("data-rail-state", "closed")
    expect(expand).to_be_visible()


_HEADER_TOGGLE_JS = """() => {
  const toggle = document.querySelector(
    'header.chat-header button[aria-label="Collapse right panel"]'
  );
  if (!toggle) return false;
  const box = toggle.getBoundingClientRect();
  const hit = document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2);
  return box.width > 0 && box.right <= window.innerWidth && !!hit && toggle.contains(hit);
}"""


def test_a_narrow_desktop_window_keeps_the_header_toggle_reachable(
    page: Page, seeded_session: tuple[str, str]
) -> None:
    """The desktop app keeps both sidebars open in a narrow window, which squeezes the workspace
    sidebar. At every width the header's Collapse right panel shows whole and takes clicks, and
    the sidebar's own X shows only while the sidebar is at least 240px wide."""
    base_url, session_id = seeded_session
    page.add_init_script(MAC_SHELL_INIT_SCRIPT)
    _open(page, base_url, session_id, scheme="light")
    open_right_rail(page)
    _workspace_width(page)
    close = page.locator(_WORKSPACE).get_by_role("button", name="Close right panel", exact=True)
    shown_by_sidebar_width: dict[int, bool] = {}
    # Below the chat's comfort minimum the chat cedes width so the sidebar stays usable,
    # so the scan starts where even that leaves the sidebar too narrow for its own button.
    for width in range(640, 1201, 40):
        page.set_viewport_size({"width": width, "height": 900})
        page.wait_for_timeout(120)  # custom-lint: disable=sleep-then-assert -- a resize's layout
        assert page.evaluate(_HEADER_TOGGLE_JS), width
        _settle(page)
        # The X's container query measures the sidebar's content box, inside its border.
        sidebar_width = page.locator(_WORKSPACE).evaluate("(el) => el.clientWidth")
        shown_by_sidebar_width[sidebar_width] = close.is_visible()
        assert shown_by_sidebar_width[sidebar_width] == (sidebar_width >= 240), (
            width,
            shown_by_sidebar_width,
        )
    # The sweep crosses the 240px boundary, so both sides of it were checked.
    assert set(shown_by_sidebar_width.values()) == {True, False}, shown_by_sidebar_width
