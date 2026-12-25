"""E2E: a session's tabs sidebar holds several Files tabs, each browsing on its own.

With ``workspace_sidebar_v2`` on, picking Files on a New tab opens a fresh, empty Files tab
even while another Files tab shows a file. Each tab's tree opens files in that tab, the
tabs share the session's tree folder, and every empty one is called Files. Which tab ⌘K and
a file tab's close pick, and how Files tabs restore and reopen, are in the unit tests
(``planOpen``, ``workspaceTabsStore``). Seeded via the filesystem PUT endpoint (no agent run).
"""

from __future__ import annotations

import re
from collections.abc import Iterator

import pytest
from playwright.sync_api import Locator, Page, expect

from tests.e2e_ui.files._files_page import (
    open_from_tree,
    open_workspace,
    run_palette,
    seeded_workspace,
)
from tests.e2e_ui.sessions.test_workspace_sidebar_v2 import _open_app

_FILES = {
    "libs/widgets/OWNERS": "owner-sentinel\n",
    "libs/widgets/notes.md": "notes-sentinel\n",
    "README.md": "readme-sentinel\n",
}
# A tab's name starts with its label; an empty Files tab beside a file is called "File tree".
_EMPTY_FILES_TAB = re.compile(r"^File tree(\s|$)")


@pytest.fixture
def nested_session(seeded_session: tuple[str, str]) -> Iterator[tuple[str, str]]:
    with seeded_workspace(seeded_session, _FILES) as session:
        yield session


def _place(sidebar: Locator) -> Locator:
    return sidebar.locator('[data-testid="workspace-files-place"]:visible')


def _tab(sidebar: Locator, name: re.Pattern[str]) -> Locator:
    return sidebar.get_by_role("tab", name=name)


def _new_files_tab(sidebar: Locator) -> None:
    """Pick the Files app on a new New tab, not a Recent row for an open Files tab."""
    sidebar.page.keyboard.press("ControlOrMeta+Alt+Shift+KeyN")
    picker = sidebar.get_by_role("combobox", name="Open an app in this tab")
    expect(picker).to_be_focused(timeout=10_000)
    sidebar.get_by_role("option", name=re.compile(r"^Files Browse")).click()


def test_files_on_a_new_tab_opens_a_fresh_files_tab_whose_tree_stays_in_it(
    page: Page, nested_session: tuple[str, str]
) -> None:
    base_url, session_id = nested_session
    sidebar = open_workspace(page, base_url, session_id)
    _open_app(page, sidebar, "Files")
    # A full-screen workspace docks each tab's tree beside its file.
    page.get_by_role("button", name="Full screen", exact=True).click()
    open_from_tree(_place(sidebar), "libs/widgets/notes.md")
    expect(_place(sidebar).get_by_text("notes-sentinel")).to_be_visible(timeout=30_000)
    run_palette(page, "Show active file’s folder as tree root")
    notes_tab = _tab(sidebar, re.compile(r"^notes\.md"))
    expect(notes_tab).to_have_count(1)

    # Files on a New tab is a fresh, empty Files tab, beside the one showing notes.md.
    _new_files_tab(sidebar)
    fresh = _tab(sidebar, _EMPTY_FILES_TAB)
    expect(fresh).to_have_attribute("aria-selected", "true", timeout=15_000)
    expect(notes_tab).to_have_count(1)
    place = _place(sidebar)
    expect(place.get_by_text("notes-sentinel")).to_have_count(0)
    # Its tree shows the session's folder, as the other tab's does.
    header = place.get_by_test_id("files-page-tree-header")
    expect(header).to_contain_text("widgets", timeout=30_000)

    # A click in its tree opens the file in this tab, leaving notes.md where it was.
    place.get_by_role("treeitem", name="OWNERS", exact=True).click()
    owners_tab = _tab(sidebar, re.compile(r"^OWNERS"))
    expect(owners_tab).to_have_attribute("aria-selected", "true", timeout=15_000)
    expect(_place(sidebar).get_by_text("owner-sentinel")).to_be_visible(timeout=30_000)
    notes_tab.click()
    expect(_place(sidebar).get_by_text("notes-sentinel")).to_be_visible(timeout=30_000)

    # Two more are two more Files tabs, each called File tree.
    _new_files_tab(sidebar)
    _new_files_tab(sidebar)
    expect(_tab(sidebar, _EMPTY_FILES_TAB)).to_have_count(2, timeout=15_000)
    expect(owners_tab).to_have_count(1)
    expect(notes_tab).to_have_count(1)
