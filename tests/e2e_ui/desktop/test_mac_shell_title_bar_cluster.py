"""Grouping of the macOS desktop shell's title-bar sidebar controls."""

from __future__ import annotations

import re

import pytest
from playwright.sync_api import Page, expect

from tests.e2e_ui.desktop._mac_shell import MAC_SHELL_INIT_SCRIPT

_VIEWPORT = {"width": 1280, "height": 860}
# Matches the cluster's gap-1 spacing between neighbouring 24px buttons, plus rounding.
_GROUPED_GAP_PX = 8
# The cluster's right inset from the open sidebar's edge (0.75rem).
_SIDEBAR_EDGE_INSET_PX = 12


def test_collapse_sidebar_sits_with_back_and_forward(
    request: pytest.FixtureRequest, seeded_session_pair: tuple[str, str, str]
) -> None:
    base_url, first_session, second_session = seeded_session_pair
    page: Page = request.getfixturevalue("page")
    page.add_init_script(MAC_SHELL_INIT_SCRIPT)
    page.set_viewport_size(_VIEWPORT)
    page.goto(f"{base_url}/c/{first_session}")
    expect(page.get_by_role("textbox", name="Message the agent")).to_be_visible(timeout=30_000)
    expect(page.locator("html")).to_have_attribute("data-electron-mac", "true")

    sidebar = page.locator('aside[aria-label="Conversations"]')
    sidebar.locator(f'a[href="/c/{second_session}"]').click()
    expect(page).to_have_url(re.compile(rf"/c/{re.escape(second_session)}$"))

    title_bar = page.locator(".electron-sidebar-header-actions")
    collapse = title_bar.get_by_role("button", name="Close sidebar", exact=True)
    back = title_bar.get_by_role("button", name="Back", exact=True)
    forward = title_bar.get_by_role("button", name="Forward", exact=True)
    expect(back).to_be_enabled()
    expect(collapse).to_be_visible()

    collapse_box = collapse.bounding_box()
    back_box = back.bounding_box()
    forward_box = forward.bounding_box()
    sidebar_box = sidebar.bounding_box()
    assert collapse_box and back_box and forward_box and sidebar_box
    gap = back_box["x"] - (collapse_box["x"] + collapse_box["width"])
    assert gap <= _GROUPED_GAP_PX, (
        f"Collapse sidebar at x={collapse_box['x']:.0f} sits {gap:.0f}px left of Back at "
        f"x={back_box['x']:.0f} (sidebar right edge {sidebar_box['x'] + sidebar_box['width']:.0f})"
    )

    docked_right = sidebar_box["x"] + sidebar_box["width"] - _SIDEBAR_EDGE_INSET_PX
    forward_right = forward_box["x"] + forward_box["width"]
    assert abs(forward_right - docked_right) <= 1, (
        f"Forward ends at x={forward_right:.0f}, not docked at the sidebar's right edge "
        f"x={docked_right:.0f}"
    )
