"""E2E: with workspace sidebar v2 a session's panes sit edge to edge, with sharp corners.

Sidebar v2 is turned on by answering ``/v1/info`` with it added to the server's own features.
Set ``OMNIGENT_E2E_CAPTURES`` to a directory to keep the screenshots.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from playwright.sync_api import Locator, Page, Route, expect

from tests.e2e_ui.conftest import open_right_rail, open_session_tool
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


_HEADER_TOGGLES = (
    'header.chat-header button[aria-label="Collapse right panel"], '
    'header.chat-header button[aria-label="Expand right panel"]'
)


def test_the_sidebar_closes_from_its_corner_x_and_reopens_from_the_tool_strip(
    page: Page, seeded_session: tuple[str, str]
) -> None:
    """The open sidebar's corner ends with an X that closes it, the tool strip reopens it, and
    the header shows no right-panel toggle in either state."""
    base_url, session_id = seeded_session
    _open(page, base_url, session_id, scheme="light")
    open_right_rail(page)
    sidebar = page.locator(_WORKSPACE)
    header_toggles = page.locator(_HEADER_TOGGLES)
    close = sidebar.get_by_role("button", name="Close right panel", exact=True)
    expect(close).to_be_visible()
    expect(close.locator("svg.lucide-x")).to_have_count(1)
    expect(sidebar.get_by_role("button", name="Collapse right panel")).to_have_count(0)
    expect(header_toggles).to_have_count(0)
    if target := os.environ.get("OMNIGENT_E2E_CAPTURES"):
        clip = {"x": _VIEWPORT["width"] - 420, "y": 0, "width": 420, "height": 90}
        for scheme in ("light", "dark"):
            page.emulate_media(color_scheme=scheme)
            page.wait_for_timeout(200)  # custom-lint: disable=sleep-then-assert -- theme repaint
            page.screenshot(
                path=str(Path(target, f"sidebar-close-open-{scheme}.png")),
                clip=clip,
                animations="disabled",
            )
        page.emulate_media(color_scheme="light")
    close.click()
    expect(sidebar).to_have_attribute("data-rail-state", "closed")
    expand = page.get_by_role("toolbar", name="Session tools").get_by_role(
        "button", name="Agents", exact=True
    )
    expect(expand).to_be_visible()
    expect(header_toggles).to_have_count(0)
    expect(close).not_to_be_visible()
    if target := os.environ.get("OMNIGENT_E2E_CAPTURES"):
        clip = {"x": _VIEWPORT["width"] - 420, "y": 0, "width": 420, "height": 90}
        page.screenshot(
            path=str(Path(target, "sidebar-close-closed-light.png")),
            clip=clip,
            animations="disabled",
        )

    expand.click()
    expect(close).to_be_visible()
    expect(header_toggles).to_have_count(0)


_SELECTED_TOOL_JS = """() => {
  const tool = document.querySelector(
    '[role="toolbar"][aria-label="Session tools"] button[aria-pressed="true"]');
  if (!tool) return false;
  const box = tool.getBoundingClientRect();
  const hit = document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2);
  return box.width > 0 && box.right <= window.innerWidth && !!hit && tool.contains(hit);
}"""


def test_a_narrow_desktop_window_keeps_the_selected_tool_reachable(
    page: Page, seeded_session: tuple[str, str]
) -> None:
    """The desktop app keeps both sidebars open in a narrow window, which squeezes the workspace
    sidebar. At every width the tool strip's selected tool, which collapses the sidebar, shows
    whole and takes clicks. While the sidebar has any width its own X isn't hidden, even below the
    240px at which a sidebar without the strip hides it. A sidebar squeezed past its controls
    clips the X, and then the strip's selected tool is what closes the panel."""
    base_url, session_id = seeded_session
    page.add_init_script(MAC_SHELL_INIT_SCRIPT)
    _open(page, base_url, session_id, scheme="light")
    # A new strip opens on its New tab, which no tool owns, so pick one for the strip to select.
    open_session_tool(page, "Files")
    _workspace_width(page)
    close = page.locator(_WORKSPACE).get_by_role("button", name="Close right panel", exact=True)
    sidebar_widths: dict[int, int] = {}
    for width in range(800, 1201, 40):
        page.set_viewport_size({"width": width, "height": 900})
        page.wait_for_timeout(120)  # custom-lint: disable=sleep-then-assert -- a resize's layout
        assert page.evaluate(_SELECTED_TOOL_JS), width
        _settle(page)
        # The X's container query measures the sidebar's content box, inside its border.
        sidebar_widths[width] = page.locator(_WORKSPACE).evaluate("(el) => el.clientWidth")
        if sidebar_widths[width] > 0:
            assert close.is_visible(), (width, sidebar_widths)
    # A sidebar with width but under 240px is where one without the strip would hide its X.
    assert any(0 < each < 240 for each in sidebar_widths.values()), sidebar_widths
