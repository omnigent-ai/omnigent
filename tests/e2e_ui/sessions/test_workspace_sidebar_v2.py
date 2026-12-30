"""E2E: the ``workspace_sidebar_v2`` flag shows the workspace sidebar as tabs.

With the flag on, a desktop client's sidebar is the tabs panel: a New Tab page, Files with
the tree and editor, each pull request as its own page, and Back and Forward through them.
A Files row's menu copies its path and a link to it.
A narrow desktop window shows the tabs in its Workspace drawer. A touch client, such as a
phone, keeps the classic drawers with the flag on, as every client does with the flag off;
there the tabs code never loads.

The flag is turned on by answering ``/v1/info`` with it added to the server's own features;
the server side of the flag is covered by ``tests/server/test_feature_flags.py``. Pull
requests come from the same stubs as ``test_github_tab.py``, so no ``gh`` runs. The Changes
journey runs on its own server and host, with ``workspace_api_server_access`` on, so its Git
reads go through the workspace API; there, Files shows a chain of only-child folders as one row
before any of them is opened. A reopened shell tab says it's connecting until the session
lists its shell, then shows its terminal.

A tab's Switch app, from its menu or ⌘K, closes it and shows a New tab in its spot.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import time
from collections.abc import Callable, Iterator, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import Locator, Page, Request, Route, expect

from tests._helpers.polling import poll_until
from tests._helpers.pull_request_ui import open_session_pull_requests
from tests._helpers.server_runner import server_runner
from tests.e2e_ui.chat.test_tasks_preview import _PLAN, _publish_todos
from tests.e2e_ui.conftest import _BUILD_OUTPUT, open_right_rail
from tests.e2e_ui.files.test_file_autosave import (
    _cleanup_session_workdir,
    _seed_file,
    _wait_for_persisted,
)
from tests.e2e_ui.github.test_github_tab import _PR_NUMBER, _stub_github
from tests.e2e_ui.shells.test_panes_view import _capture_both_schemes

_VIEWPORTS = {
    "desktop": {"width": 1440, "height": 900},
    # Below the shell's 1181px breakpoint a desktop window shows the sidebar as a drawer.
    "narrow-desktop": {"width": 700, "height": 900},
    "phone": {"width": 390, "height": 844},
}
# The tabs sidebar's lazily loaded chunks, including its ⌘K rows; the classic sidebar and
# touch and native mobile clients never request them.
_TABS_CHUNK = re.compile(
    r"/assets/(?:WorkspaceTabsHost|workspaceTabsSessions|featurePaletteRows)-[^/]*\.js"
)
# Text only the tabs sidebar's code carries (token class, history group, New Tab picker); an
# eager chunk or lazy load of that code would bring one here. Shortcut labels aren't markers:
# they live in the shared registry every page loads.
_TABS_CODE_MARKERS = (
    "cm-shiki-token",
    "Workspace history",
    "Open an app in this tab",
)
_PINNED_PAGES_KEY = "omnigent:pinned-workspace-tabs"
_ALL_PAGES = ["files", "changes", "github", "subagents", "tasks"]
_FILE = "tabs_sidebar_notes.py"
_EDIT = "# saved from the tabs sidebar"
_PR_TITLE = "Add the GitHub tab"


@pytest.fixture
def workspace_session(seeded_session: tuple[str, str]) -> Iterator[tuple[str, str]]:
    """The seeded session with one file in its workspace."""
    base_url, session_id = seeded_session
    _seed_file(base_url, session_id, _FILE, "print('hello')\n")
    try:
        yield seeded_session
    finally:
        _cleanup_session_workdir(session_id)


def _start_with_pinned_pages(page: Page, pages: list[str]) -> None:
    """Start the session's strips with ``pages`` pinned in Settings."""
    page.add_init_script(
        f"window.localStorage.setItem({_PINNED_PAGES_KEY!r}, {json.dumps(json.dumps(pages))})"
    )


def _start_with_no_pinned_pages(page: Page) -> None:
    """Start the session's strips with nothing pinned, for a journey that opens its own tabs."""
    _start_with_pinned_pages(page, [])


def _set_flag(page: Page, enabled: bool, *, settings_pins: bool = False) -> None:
    """Answer ``/v1/info`` with the server's own payload and the flag set to ``enabled``.

    With the flag on, a journey opens the tabs it needs, so its strips start with nothing
    pinned unless ``settings_pins`` keeps Settings as shipped.
    """
    if enabled and not settings_pins:
        _start_with_no_pinned_pages(page)

    def answer(route: Route) -> None:
        response = route.fetch()
        info = response.json()
        info["features"] = {**(info.get("features") or {}), "workspace_sidebar_v2": enabled}
        route.fulfill(response=response, json=info)

    page.route("**/v1/info", answer)


def _record_scripts(page: Page) -> list[str]:
    """Collect the URL of every script the page loads, eager or lazy."""
    scripts: list[str] = []

    def note(request: Request) -> None:
        if request.resource_type == "script" and request.url not in scripts:
            scripts.append(request.url)

    page.on("request", note)
    return scripts


def _script_bodies(page: Page, scripts: list[str]) -> dict[str, str]:
    """Each script's text, fetched again: a reload drops the bodies the page received."""
    assert scripts, "no scripts were recorded"
    return {url: page.request.get(url).text() for url in scripts}


def _expect_no_tabs_code(page: Page, scripts: list[str]) -> None:
    """No script the page loaded is, or contains, the tabs sidebar's code."""
    for url, body in _script_bodies(page, scripts).items():
        assert not _TABS_CHUNK.search(url), url
        for marker in _TABS_CODE_MARKERS:
            assert marker not in body, f"{url} carries {marker!r}"


def _open_session(page: Page, base_url: str, session_id: str, viewport: str) -> None:
    # These journeys check routing, saving and script loading, which don't vary by theme.
    page.set_viewport_size(_VIEWPORTS[viewport])
    page.goto(f"{base_url}/c/{session_id}")


def _expect_within(item: Locator, container: Locator) -> None:
    """``item`` is fully inside ``container`` and the window once any slide-in settles."""
    page = item.page
    viewport = page.viewport_size
    assert viewport is not None
    for _ in range(50):
        item_box = item.bounding_box()
        container_box = container.bounding_box()
        assert item_box is not None and container_box is not None
        container_right = container_box["x"] + container_box["width"]
        if (
            item_box["x"] >= container_box["x"] - 1
            and item_box["x"] + item_box["width"] <= container_right + 1
            and container_right <= viewport["width"] + 1
        ):
            return
        page.wait_for_timeout(100)
    raise AssertionError(f"{item_box} spills out of {container_box} in {viewport}")


def _open_app(page: Page, sidebar: Locator, app: str) -> None:
    """Open ``app`` in a new tab from the strip's "+", as a person would."""
    sidebar.get_by_role("button", name="New tab", exact=True).click()
    picker = sidebar.get_by_role("combobox", name="Open an app in this tab")
    expect(picker).to_be_focused(timeout=10_000)
    sidebar.get_by_role("option", name=re.compile(rf"^{re.escape(app)}", re.IGNORECASE)).click()


def test_tabs_sidebar_files_history_and_pull_request(
    page: Page, workspace_session: tuple[str, str]
) -> None:
    """Files edits save and reopen; Back and Forward step, also from ⌘K; a PR opens as a tab."""
    base_url, session_id = workspace_session
    _stub_github(page)
    _set_flag(page, True)
    scripts = _record_scripts(page)
    _open_session(page, base_url, session_id, "desktop")
    open_right_rail(page)
    sidebar = page.get_by_role("complementary", name="Workspace")
    history = sidebar.get_by_role("group", name="Workspace history")
    expect(history).to_be_visible(timeout=60_000)
    # The classic rail's own tabs are gone.
    expect(sidebar.get_by_role("tab", name="Pull Requests", exact=True)).to_have_count(0)

    # Files: open the file from the tree, edit it, and the edit saves as it goes.
    _open_app(page, sidebar, "Files")
    file_row = sidebar.get_by_role("treeitem", name=re.compile(re.escape(_FILE)))
    expect(file_row).to_be_visible(timeout=30_000)
    file_row.click()
    editor = sidebar.locator(".cm-content")
    expect(editor).to_contain_text("print('hello')", timeout=30_000)
    editor.click()
    page.keyboard.press("ControlOrMeta+End")
    page.keyboard.type(f"\n{_EDIT}")
    _wait_for_persisted(base_url, session_id, _FILE, _EDIT)
    file_tab = sidebar.get_by_role("tab", name=re.compile(rf"^{re.escape(_FILE)}"))
    expect(file_tab).to_have_attribute("aria-selected", "true")
    _expect_within(file_tab, sidebar)

    # Back returns to the tree the file opened from; Forward to the file again.
    history.get_by_role("button", name="Back").click()
    expect(file_row).to_be_visible()
    expect(editor).to_have_count(0)
    history.get_by_role("button", name="Forward").click()
    expect(editor).to_contain_text(_EDIT)

    # ⌘K runs the same Back.
    page.keyboard.press("ControlOrMeta+k")
    palette = page.get_by_test_id("command-palette-input")
    expect(palette).to_be_focused(timeout=10_000)
    palette.fill("Go back in the workspace")
    page.get_by_role("option", name=re.compile("Go back in the workspace")).click()
    expect(palette).to_have_count(0)
    expect(file_row).to_be_visible()
    expect(editor).to_have_count(0)
    history.get_by_role("button", name="Forward").click()
    expect(editor).to_contain_text(_EDIT)

    # Reopening the session brings the tab back with the saved text.
    page.reload()
    open_right_rail(page)
    expect(sidebar.locator(".cm-content")).to_contain_text(_EDIT, timeout=30_000)

    # Pull requests: the list, then the pull request as its own tab.
    _open_app(page, sidebar, "Pull Requests")
    sidebar.get_by_role("button", name=re.compile(rf"#{_PR_NUMBER}\b")).first.click()
    pr_tab = sidebar.get_by_role("tab", name=re.compile(rf"#{_PR_NUMBER}"))
    expect(pr_tab).to_have_attribute("aria-selected", "true", timeout=30_000)
    _expect_within(pr_tab, sidebar)
    expect(sidebar.get_by_text(_PR_TITLE)).to_be_visible(timeout=30_000)
    sections = sidebar.get_by_role("tablist", name="Pull request")
    sections.get_by_role("tab", name="Comments 1", exact=True).click()
    expect(sidebar.get_by_text("Nice work!")).to_be_visible()
    sections.get_by_role("tab", name="Changes").click()
    expect(sidebar.get_by_role("button", name="src/app", exact=True)).to_be_visible()

    # Back steps through the pull request's sections.
    history.get_by_role("button", name="Back").click()
    expect(sections.get_by_role("tab", name="Comments 1", exact=True)).to_have_attribute(
        "aria-selected", "true"
    )

    # The PR's page and ⌘K both show the session's list in a tab of its own.
    list_tab = sidebar.get_by_role("tab", name=re.compile(r"^Pull requests"))
    sidebar.get_by_role("button", name="All pull requests").click()
    expect(list_tab).to_have_attribute("aria-selected", "true", timeout=30_000)
    pr_tab.click()
    page.keyboard.press("ControlOrMeta+k")
    palette = page.get_by_test_id("command-palette-input")
    expect(palette).to_be_focused(timeout=10_000)
    palette.fill("Show all pull requests")
    page.get_by_role("option", name=re.compile("Show all pull requests")).click()
    expect(list_tab).to_have_attribute("aria-selected", "true")
    expect(list_tab).to_have_count(1)

    # From another tab, the composer's link to its one PR shows that PR's tab again; it
    # waits for the selection to move, so the click's effect has landed.
    file_tab.click()
    expect(pr_tab).to_have_attribute("aria-selected", "false")
    open_tabs = sidebar.locator("[data-workspace-tab-id]").count()
    page.get_by_test_id("composer-pr-link").click()
    expect(pr_tab).to_have_attribute("aria-selected", "true")
    expect(sidebar.locator("[data-workspace-tab-id]")).to_have_count(open_tabs)

    # The chunks and markers the other journeys look for are in what the tabs sidebar loads.
    for chunk in ("WorkspaceTabsHost", "workspaceTabsSessions", "featurePaletteRows"):
        assert any(f"/assets/{chunk}-" in url for url in scripts), chunk
    bodies = _script_bodies(page, scripts).values()
    for marker in _TABS_CODE_MARKERS:
        assert any(marker in body for body in bodies), marker


def test_switch_app_puts_a_new_tab_in_the_tabs_place(
    page: Page, workspace_session: tuple[str, str], tmp_path: Path
) -> None:
    """A tab's menu and ⌘K's Switch app close the tab and show a New tab in its spot; Reopen
    closed tab's chord brings the closed tab back, and an app picked on the New tab opens there."""
    base_url, session_id = workspace_session
    _set_flag(page, True)
    _open_session(page, base_url, session_id, "desktop")
    open_right_rail(page)
    sidebar = page.get_by_role("complementary", name="Workspace")
    expect(sidebar.get_by_role("group", name="Workspace history")).to_be_visible(timeout=60_000)
    _open_app(page, sidebar, "Files")
    file_row = sidebar.get_by_role("treeitem", name=re.compile(re.escape(_FILE)))
    expect(file_row).to_be_visible(timeout=30_000)
    selected = sidebar.locator('[data-workspace-tab-id][aria-selected="true"]')
    files_tab = selected.get_attribute("data-workspace-tab-id") or ""
    files_spot = selected.get_attribute("data-workspace-tab-index") or ""
    picker = sidebar.get_by_role("combobox", name="Open an app in this tab")

    # From the tab's own menu: a New tab shows in the Files tab's spot.
    selected.click(button="right")
    switch_app = page.get_by_role("menuitem", name="Switch app", exact=True)
    expect(switch_app).to_be_visible(timeout=10_000)
    page.screenshot(path=str(tmp_path / "switch-app-menu.png"), animations="disabled")
    switch_app.click()
    expect(picker).to_be_visible(timeout=10_000)
    expect(sidebar.locator(f'[data-workspace-tab-id="{files_tab}"]')).to_have_count(0)
    expect(selected).to_have_attribute("data-workspace-tab-index", files_spot)
    page.screenshot(path=str(tmp_path / "switch-app.png"), animations="disabled")

    # Reopen closed tab's chord brings the Files tab back.
    page.keyboard.press("ControlOrMeta+Alt+Shift+KeyT")
    expect(file_row).to_be_visible(timeout=30_000)
    expect(picker).to_have_count(0)

    # ⌘K's row does the same, and Files picked on the New tab opens in that tab.
    page.keyboard.press("ControlOrMeta+k")
    palette = page.get_by_test_id("command-palette-input")
    expect(palette).to_be_focused(timeout=10_000)
    palette.fill("Switch app")
    page.get_by_role("option", name=re.compile("^Switch app in workspace tab")).click()
    expect(picker).to_be_visible(timeout=10_000)
    new_tab = selected.get_attribute("data-workspace-tab-id") or ""
    # The app's card, not the Recent row for the same page.
    sidebar.get_by_role("option", name=re.compile(r"^Files Browse")).click()
    expect(file_row).to_be_visible(timeout=30_000)
    expect(selected).to_have_attribute("data-workspace-tab-id", new_tab)


# Counts what the tab just left still draws, or takes a click at, over the 300ms after `tab` is
# selected.
_COUNT_GHOSTS = """
(tab) => {
  window.__ghosts = null;
  (async () => {
    const waitUntil = performance.now() + 5000;
    while (tab.getAttribute("aria-selected") !== "true" && performance.now() < waitUntil) {
      await new Promise((frame) => requestAnimationFrame(frame));
    }
    if (tab.getAttribute("aria-selected") !== "true") {
      window.__ghosts = "the tab was never selected";
      return;
    }
    const start = performance.now();
    let worst = 0;
    while (performance.now() - start < 300) {
      await new Promise((frame) => requestAnimationFrame(frame));
      for (const panel of document.querySelectorAll("[data-tab-hidden]")) {
        const left = [...panel.querySelectorAll("*")].filter((el) => {
          const box = el.getBoundingClientRect();
          if (box.width === 0) return false;
          const at = document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2);
          const drawn = el.checkVisibility({ opacityProperty: true, visibilityProperty: true });
          return drawn || (at !== null && panel.contains(at));
        });
        worst = Math.max(worst, left.length);
      }
    }
    window.__ghosts = worst;
  })();
}
"""


def test_switching_tabs_leaves_nothing_of_the_old_tab_showing_or_taking_clicks(
    page: Page, workspace_session: tuple[str, str]
) -> None:
    """Right after a switch, nothing of the tab just left is still drawn or takes a click."""
    base_url, session_id = workspace_session
    _set_flag(page, True)
    _open_session(page, base_url, session_id, "desktop")
    open_right_rail(page)
    sidebar = page.get_by_role("complementary", name="Workspace")
    expect(sidebar.get_by_role("group", name="Workspace history")).to_be_visible(timeout=60_000)
    _open_app(page, sidebar, "Files")
    expect(sidebar.get_by_role("treeitem").first).to_be_visible(timeout=30_000)
    _open_app(page, sidebar, "Diffs")
    page.wait_for_timeout(1_000)

    for name in ("Files", "Diffs"):
        tab = sidebar.get_by_role("tab", name=re.compile(rf"^{name}")).first
        expect(tab).to_have_attribute("aria-selected", "false")
        tab.evaluate(_COUNT_GHOSTS)
        tab.click()
        page.wait_for_function("window.__ghosts !== null")
        left = page.evaluate("window.__ghosts")
        assert left == 0, f"switching to {name} left {left} of its old tab drawn or clickable"


def test_all_tabs_groups_the_tabs_and_closes_them_by_row_and_by_group(
    page: Page, workspace_session: tuple[str, str]
) -> None:
    """A file tab, a PR tab, then a new tab → All tabs lists them under Pull requests, Files
    and Other, the new one marked Current → ⌘⌫ closes the file → Close all closes the PR's tab.
    """
    base_url, session_id = workspace_session
    _stub_github(page)
    _set_flag(page, True)
    _open_session(page, base_url, session_id, "desktop")
    open_right_rail(page)
    sidebar = page.get_by_role("complementary", name="Workspace")
    expect(sidebar.get_by_role("group", name="Workspace history")).to_be_visible(timeout=60_000)

    _open_app(page, sidebar, "Files")
    sidebar.get_by_role("treeitem", name=re.compile(re.escape(_FILE))).click()
    expect(sidebar.locator(".cm-content")).to_contain_text("print('hello')", timeout=30_000)
    file_tab = sidebar.get_by_role("tab", name=re.compile(rf"^{re.escape(_FILE)}"))
    _open_app(page, sidebar, "Pull Requests")
    sidebar.get_by_role("button", name=re.compile(rf"#{_PR_NUMBER}\b")).first.click()
    pr_tab = sidebar.get_by_role("tab", name=re.compile(rf"#{_PR_NUMBER}"))
    expect(pr_tab).to_have_attribute("aria-selected", "true", timeout=30_000)
    sidebar.get_by_role("button", name="New tab", exact=True).click()
    expect(sidebar.get_by_role("combobox", name="Open an app in this tab")).to_be_focused()

    sidebar.get_by_role("button", name="All tabs").click()
    tab_list = page.get_by_role("listbox", name="Search tabs")
    other = tab_list.get_by_role("group", name=re.compile(r"^Other"))
    expect(other.get_by_role("option", name=re.compile("Current"))).to_have_count(1)
    files = tab_list.get_by_role("group", name=re.compile(r"^Files 1"))
    file_row = files.get_by_role("option", name=re.compile(re.escape(_FILE)))
    expect(file_row).to_be_visible()
    pulls = tab_list.get_by_role("group", name=re.compile(r"^Pull requests 1"))
    pr_row = pulls.get_by_role("option", name=re.compile(rf"#{_PR_NUMBER} {_PR_TITLE}"))
    expect(pr_row).to_contain_text("octocat")
    expect(pr_row).to_contain_text("Checks failing")

    # The pointer picks the file's row; the query keeps the keys, and ⌘⌫ closes that tab.
    file_row.hover()
    expect(file_row).to_have_attribute("aria-selected", "true")
    page.keyboard.press("ControlOrMeta+Backspace")
    expect(file_tab).to_have_count(0)
    expect(files).to_have_count(0)

    page.get_by_role("button", name="Close all pull request tabs").click()
    expect(pr_tab).to_have_count(0)
    expect(pulls).to_have_count(0)
    # The list stays open on what's left, with the new tab on screen.
    expect(other.get_by_role("option", name=re.compile("Current"))).to_have_count(1)


def test_a_new_strip_starts_on_the_new_tab_with_nothing_pinned(
    page: Page, workspace_session: tuple[str, str]
) -> None:
    """With Settings as shipped, a session's first strip pins no pages and shows its New tab."""
    base_url, session_id = workspace_session
    _set_flag(page, True, settings_pins=True)
    _open_session(page, base_url, session_id, "desktop")
    open_right_rail(page)
    sidebar = page.get_by_role("complementary", name="Workspace")
    expect(sidebar.get_by_role("group", name="Workspace history")).to_be_visible(timeout=60_000)
    new_tab = sidebar.get_by_role("tab", name="New tab", exact=True)
    expect(new_tab).to_have_attribute("aria-selected", "true", timeout=30_000)
    for page_name in ("Files", "Diffs", "Agents"):
        expect(sidebar.get_by_role("tab", name=re.compile(rf"^{page_name}"))).to_have_count(0)


def test_a_new_strip_starts_on_the_settings_pinned_pages(
    page: Page, workspace_session: tuple[str, str]
) -> None:
    """With every page pinned in Settings, a session's first strip shows them, on Files."""
    base_url, session_id = workspace_session
    _start_with_pinned_pages(page, _ALL_PAGES)
    _set_flag(page, True, settings_pins=True)
    _open_session(page, base_url, session_id, "desktop")
    open_right_rail(page)
    sidebar = page.get_by_role("complementary", name="Workspace")
    expect(sidebar.get_by_role("group", name="Workspace history")).to_be_visible(timeout=60_000)
    files_tab = sidebar.get_by_role("tab", name=re.compile(r"^Files"))
    expect(files_tab).to_have_attribute("aria-selected", "true", timeout=30_000)
    # Pull Requests and Tasks join only where the session offers them.
    for page_name in ("Diffs", "Agents"):
        expect(sidebar.get_by_role("tab", name=re.compile(rf"^{page_name}"))).to_have_count(1)
    expect(sidebar.get_by_role("tab", name="New tab", exact=True)).to_have_count(0)


def test_full_screen_chord_opens_the_sidebar_full_screen_and_leaves_it(
    page: Page, workspace_session: tuple[str, str]
) -> None:
    """⇧⌘F opens a closed sidebar straight into full screen, and leaves it again."""
    base_url, session_id = workspace_session
    _set_flag(page, True)
    _open_session(page, base_url, session_id, "desktop")
    sidebar = page.get_by_role("complementary", name="Workspace")
    collapse = page.locator("header.chat-header").get_by_role(
        "button", name="Collapse right panel", exact=True
    )
    expect(collapse).to_be_visible(timeout=60_000)
    collapse.click()
    expect(sidebar).to_have_count(0)
    # The session remembers the closed rail, so it reloads without the sidebar ever showing.
    page.reload()
    expect(page.get_by_role("button", name="Expand right panel")).to_be_visible(timeout=60_000)
    expect(sidebar).to_have_count(0)

    maximized = page.locator("[data-maximized]")
    # The chord binds once its code loads, which the closed rail doesn't wait for.
    deadline = time.monotonic() + 60
    while maximized.count() == 0:
        assert time.monotonic() < deadline, "⇧⌘F never opened the sidebar"
        page.keyboard.press("ControlOrMeta+Shift+F")
        with contextlib.suppress(AssertionError):
            expect(maximized).to_have_count(1, timeout=1_000)
    expect(sidebar.get_by_role("group", name="Workspace history")).to_be_visible(timeout=60_000)
    full_screen = page.get_by_role("button", name=re.compile(r"full screen", re.IGNORECASE))
    expect(full_screen).to_have_attribute("aria-pressed", "true")

    page.keyboard.press("ControlOrMeta+Shift+F")
    expect(full_screen).to_have_attribute("aria-pressed", "false")
    expect(maximized).to_have_count(0)


def test_files_menu_copies_the_path_and_a_link_to_the_file(
    page: Page, workspace_session: tuple[str, str]
) -> None:
    """A Files row's menu puts the file's path, then a link into the session, on the clipboard."""
    base_url, session_id = workspace_session
    page.context.grant_permissions(["clipboard-read", "clipboard-write"])
    _set_flag(page, True)
    _open_session(page, base_url, session_id, "desktop")
    open_right_rail(page)
    sidebar = page.get_by_role("complementary", name="Workspace")
    expect(sidebar.get_by_role("group", name="Workspace history")).to_be_visible(timeout=60_000)
    _open_app(page, sidebar, "Files")
    file_row = sidebar.get_by_role("treeitem", name=re.compile(re.escape(_FILE)))
    expect(file_row).to_be_visible(timeout=30_000)

    file_row.click(button="right")
    page.get_by_role("menuitem", name="Copy path", exact=True).click()
    expect(page.get_by_text("Copied path", exact=True)).to_be_visible(timeout=10_000)
    copied = page.evaluate("() => navigator.clipboard.readText()")
    assert copied.startswith("/") and copied.endswith(f"/{_FILE}"), copied

    file_row.click(button="right")
    page.get_by_role("menuitem", name="Copy link to file", exact=True).click()
    expect(page.get_by_text("Link copied", exact=True)).to_be_visible(timeout=10_000)
    link = page.evaluate("() => navigator.clipboard.readText()")
    assert re.search(rf"/c/{re.escape(session_id)}\?(?:.*&)?file={re.escape(_FILE)}", link), link


def test_file_link_opens_its_comment_in_a_full_screen_sidebar(
    page: Page, workspace_session: tuple[str, str]
) -> None:
    """A ``?file=`` link with ``comment`` and ``fullscreen=1`` shows that thread, full screen,
    in a file tab that starts without the Files tree.

    Every page is pinned, so the strip takes its pinned pages as the link opens; the linked
    file keeps the selection.
    """
    base_url, session_id = workspace_session
    anchor = "hello"
    response = httpx.post(
        f"{base_url}/v1/sessions/{session_id}/comments",
        json={
            "path": _FILE,
            "body": "Say goodbye too",
            "start_index": "print('hello')".index(anchor),
            "end_index": "print('hello')".index(anchor) + len(anchor),
            "anchor_content": anchor,
        },
        timeout=10.0,
    )
    response.raise_for_status()
    comment_id = response.json()["id"]
    _start_with_pinned_pages(page, _ALL_PAGES)
    _set_flag(page, True, settings_pins=True)
    page.set_viewport_size(_VIEWPORTS["desktop"])
    page.goto(f"{base_url}/c/{session_id}?file={_FILE}&comment={comment_id}&fullscreen=1")

    sidebar = page.get_by_role("complementary", name="Workspace")
    viewer = sidebar.get_by_test_id("file-viewer")
    expect(viewer).to_contain_text("Say goodbye too", timeout=60_000)
    expect(page.locator("[data-maximized]")).to_have_count(1)
    # The link is handed to the tab, so a reload doesn't open it again.
    expect(page).not_to_have_url(re.compile(r"[?&](?:file|comment|fullscreen)="))
    expect(sidebar.get_by_role("tab", name=re.compile(r"^Agents"))).to_have_count(1)
    file_tab = sidebar.get_by_role("tab", name=re.compile(rf"^{re.escape(_FILE)}"))
    expect(file_tab).to_have_attribute("aria-selected", "true")
    expect(viewer).to_contain_text("Say goodbye too")
    # A file opened on its own shows without the Files tree, until the toolbar docks it.
    tree_header = sidebar.get_by_test_id("files-page-tree-header")
    expect(tree_header).to_have_count(0)
    sidebar.get_by_role("button", name="Show Files tree", exact=True).click()
    expect(tree_header).to_be_visible(timeout=15_000)


def test_tabs_sidebar_shell_tab_connects_then_shows_its_terminal(
    page: Page, terminal_session: tuple[str, str]
) -> None:
    """A reopened shell tab spins and says Connecting… until its shell is listed, then shows it."""
    base_url, session_id = terminal_session
    _set_flag(page, True)
    _open_session(page, base_url, session_id, "desktop")
    open_right_rail(page)
    sidebar = page.get_by_role("complementary", name="Workspace")
    expect(sidebar.get_by_role("group", name="Workspace history")).to_be_visible(timeout=60_000)
    _open_app(page, sidebar, "Terminal")
    terminal = sidebar.get_by_test_id("terminal-view").last
    expect(terminal).to_have_attribute("data-state", "connected", timeout=60_000)

    # Reopen the session while its shell list is held: the restored tab can't know its shell yet.
    # The page's clock stands still meanwhile, so the list read's deadline can't fire however
    # long the hold takes.
    held: list[Route] = []
    holding = True

    def hold_list(route: Route) -> None:
        if holding and route.request.method == "GET":
            held.append(route)
        else:
            route.continue_()

    page.route(re.compile(r"/v1/sessions/[^/]+/resources/terminals(?:\?.*)?$"), hold_list)
    page.clock.install()
    page.clock.pause_at(datetime.now(UTC) + timedelta(seconds=1))
    try:
        page.reload()
        open_right_rail(page)
        connecting = sidebar.get_by_test_id("terminal-tab-connecting")
        expect(connecting).to_contain_text("Connecting…", timeout=60_000)
        selected = sidebar.get_by_role("tab", selected=True)
        expect(selected.get_by_role("status", name="Loading")).to_be_visible()
        expect(sidebar.get_by_test_id("terminal-view")).to_have_count(0)
        assert held, "the shell list was never requested"
    finally:
        page.clock.resume()
        holding = False
        for route in held:
            route.continue_()

    expect(terminal).to_have_attribute("data-state", "connected", timeout=30_000)
    expect(connecting).to_have_count(0)
    expect(selected.get_by_role("status", name="Loading")).to_have_count(0)


def _press_palette(page: Page) -> Locator:
    """Open ⌘K once the session's page is up, and search it for the tabs' Back row."""
    actions = page.get_by_role("button", name=re.compile(r"^(?:Conversation|Session) actions$"))
    expect(actions).to_be_visible(timeout=30_000)
    page.keyboard.press("ControlOrMeta+k")
    palette = page.get_by_test_id("command-palette-input")
    expect(palette).to_be_focused(timeout=10_000)
    palette.fill("Go back in the workspace")
    return page.get_by_role("option", name=re.compile("Go back in the workspace"))


def test_flag_on_shows_the_tabs_in_a_narrow_windows_drawer(
    page: Page, seeded_session: tuple[str, str]
) -> None:
    """A narrow desktop window lists the tabs' ⌘K rows and opens them in the Workspace drawer."""
    base_url, session_id = seeded_session
    _stub_github(page)
    _set_flag(page, True)
    scripts = _record_scripts(page)
    _open_session(page, base_url, session_id, "narrow-desktop")

    expect(_press_palette(page)).to_have_count(1, timeout=10_000)
    page.keyboard.press("Escape")

    open_session_pull_requests(page, mobile=True)
    drawer = page.get_by_test_id("workspace-tabs-drawer")
    expect(drawer).to_have_attribute("data-state", "open", timeout=30_000)
    expect(page.get_by_test_id("github-panel-drawer")).not_to_have_attribute("data-state", "open")
    sidebar = drawer.get_by_role("complementary", name="Workspace")
    expect(sidebar.get_by_text(_PR_TITLE)).to_be_visible(timeout=30_000)
    _expect_within(sidebar.get_by_text(_PR_TITLE), drawer)
    for chunk in ("WorkspaceTabsHost", "workspaceTabsSessions", "featurePaletteRows"):
        assert any(f"/assets/{chunk}-" in url for url in scripts), chunk


@pytest.mark.browser_context_args(viewport=_VIEWPORTS["phone"], has_touch=True, is_mobile=True)
def test_flag_on_keeps_the_classic_drawers_on_a_touch_phone(
    page: Page, seeded_session: tuple[str, str]
) -> None:
    """A touch phone opens ⌘K and the PR drawer as before, and never loads the tabs."""
    base_url, session_id = seeded_session
    _stub_github(page)
    _set_flag(page, True)
    scripts = _record_scripts(page)
    _open_session(page, base_url, session_id, "phone")
    assert page.evaluate("matchMedia('(pointer: coarse)').matches"), "not a touch client"

    expect(_press_palette(page)).to_have_count(0)
    page.keyboard.press("Escape")
    expect(page.get_by_test_id("command-palette-input")).to_have_count(0)

    open_session_pull_requests(page, mobile=True)
    drawer = page.get_by_test_id("github-panel-drawer")
    expect(drawer).to_have_attribute("data-state", "open", timeout=30_000)
    expect(drawer.get_by_text(_PR_TITLE)).to_be_visible(timeout=30_000)
    _expect_within(drawer.get_by_text(_PR_TITLE), drawer)
    expect(page.get_by_test_id("workspace-tabs-drawer")).to_have_count(0)
    _expect_no_tabs_code(page, scripts)


@pytest.mark.parametrize("viewport", ["desktop", "phone"])
def test_flag_off_keeps_the_classic_sidebar(
    page: Page, seeded_session: tuple[str, str], viewport: str
) -> None:
    """Without the flag the sidebar is unchanged at both widths, and the tabs never load."""
    base_url, session_id = seeded_session
    _stub_github(page)
    _set_flag(page, False)
    scripts = _record_scripts(page)
    _open_session(page, base_url, session_id, viewport)

    if viewport == "phone":
        open_session_pull_requests(page, mobile=True)
        drawer = page.get_by_test_id("github-panel-drawer")
        expect(drawer).to_have_attribute("data-state", "open", timeout=30_000)
        expect(drawer.get_by_text(_PR_TITLE)).to_be_visible(timeout=30_000)
    else:
        open_right_rail(page)
        rail = page.get_by_role("complementary", name="Workspace")
        rail.get_by_role("tab", name="Pull Requests").click()
        expect(rail.get_by_text(_PR_TITLE)).to_be_visible(timeout=30_000)
        expect(rail.get_by_role("group", name="Workspace history")).to_have_count(0)
    _expect_no_tabs_code(page, scripts)


def _commit(repository: Path, path: str, subject: str, extra_lines: int = 0) -> None:
    (repository / path).write_text(
        f"{subject}\n" + "".join(f"line {index}\n" for index in range(extra_lines))
    )
    for args in (("add", path), ("commit", "-q", "-m", subject)):
        subprocess.run(
            ["git", "-c", "user.name=Example", "-c", "user.email=dev@example.com", *args],
            cwd=repository,
            check=True,
        )


@pytest.fixture
def git_session(built_spa: None, tmp_path: Path) -> Iterator[tuple[str, str]]:
    """A session on a real host whose workspace is a repository on a feature branch.

    ``main`` has one commit, tagged ``v1.0``, and is ``origin``'s default branch;
    ``feature`` adds two more, the last with the longer file.
    """
    with git_session_on_host(tmp_path) as session:
        yield session


@contextlib.contextmanager
def git_session_on_host(
    tmp_path: Path, host_env: Mapping[str, str | None] | None = None
) -> Iterator[tuple[str, str]]:
    """:func:`git_session`'s session, with ``host_env`` added to the host's environment."""
    repository = tmp_path / "repository"
    repository.mkdir()
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repository, check=True)
    # Otherwise the host's untracked-cache probe briefly writes mtime-test-*/ files into the
    # repository, and a listing that lands then shows a file that's gone when its diff loads.
    subprocess.run(["git", "config", "core.untrackedCache", "true"], cwd=repository, check=True)
    _commit(repository, "base.txt", "Add the base")
    subprocess.run(["git", "tag", "v1.0"], cwd=repository, check=True)
    # All branch changes compares with the merge base of origin's default branch.
    for args in (
        ("remote", "add", "origin", str(origin)),
        ("push", "-q", "origin", "main"),
        ("remote", "set-head", "origin", "main"),
    ):
        subprocess.run(["git", *args], cwd=repository, check=True)
    subprocess.run(["git", "checkout", "-q", "-b", "feature"], cwd=repository, check=True)
    _commit(repository, "feature_first.txt", "Add the first feature file")
    _commit(repository, "feature_last.txt", "Add the last feature file", extra_lines=5)
    server_env = {
        "OMNIGENT_FEATURES": "workspace_api_server_access",
        "OMNIGENT_WEB_UI_DIST": str(_BUILD_OUTPUT),
    }
    with (
        server_runner(tmp_path / "stack", server_env=server_env) as stack,
        httpx.Client(base_url=stack.base_url, timeout=60.0, trust_env=False) as client,
    ):
        stack.start_host(env=host_env)
        agents = client.get("/v1/agents", params={"limit": 100})
        agents.raise_for_status()
        # An SDK agent needs no CLI on the host, and no turn runs here.
        agent_id = next(
            agent["id"] for agent in agents.json()["data"] if agent.get("harness") == "claude-sdk"
        )
        created = client.post(
            "/v1/sessions",
            json={
                "agent_id": agent_id,
                "host_id": stack.host_id,
                "workspace": str(repository),
            },
        )
        created.raise_for_status()
        yield stack.base_url, created.json()["id"]


def test_a_rich_files_show_changes_opens_the_changes_review(
    page: Page, git_session: tuple[str, str]
) -> None:
    """A changed Markdown file's Show changes opens the Diffs tab, as a text file's does."""
    base_url, session_id = git_session
    httpx.put(
        f"{base_url}/v1/sessions/{session_id}/resources/environments/default/filesystem/notes.md",
        json={"content": "# Notes\n", "encoding": "utf-8"},
        timeout=10.0,
        trust_env=False,
    ).raise_for_status()
    _set_flag(page, True)
    _open_session(page, base_url, session_id, "desktop")
    open_right_rail(page)
    sidebar = page.get_by_role("complementary", name="Workspace")
    expect(sidebar.get_by_role("group", name="Workspace history")).to_be_visible(timeout=60_000)
    _open_app(page, sidebar, "Files")
    sidebar.locator('[role="treeitem"][data-item-path="notes.md"]').click(timeout=30_000)
    viewer = sidebar.get_by_test_id("file-viewer").filter(visible=True)
    expect(viewer).to_be_visible(timeout=30_000)
    expect(viewer.get_by_role("button", name="Show diff")).to_have_count(0)
    viewer.get_by_role("button", name="Show changes").click(timeout=30_000)
    expect(sidebar.get_by_test_id("workspace-changes-place").filter(visible=True)).to_be_visible(
        timeout=30_000
    )


def test_changes_compare_branches_and_tags_through_the_workspace_api(
    page: Page, git_session: tuple[str, str]
) -> None:
    """The picker suggests branches and tags; each comparison lists its files and is a step.

    Diff options then sorts the files by size, and the order outlasts a reload.
    """
    base_url, session_id = git_session
    _set_flag(page, True)
    _open_session(page, base_url, session_id, "desktop")
    open_right_rail(page)
    sidebar = page.get_by_role("complementary", name="Workspace")
    expect(sidebar.get_by_role("group", name="Workspace history")).to_be_visible(timeout=60_000)
    _open_app(page, sidebar, "Diffs")

    def compare(choice: str) -> Locator:
        sidebar.get_by_role("button", name="Change compared revisions").click()
        picker = page.get_by_role("dialog", name="Compared revisions")
        picker.get_by_role("group", name="Compare").get_by_role("button", name=choice).click()
        expect(picker).to_have_count(0)
        return sidebar.get_by_role("button", name="Change compared revisions")

    def changed(name: str) -> Locator:
        return sidebar.get_by_role("button", name=f"Copy path {name}", exact=True)

    # The branch's two commits, against where it left main, each with its diff.
    expect(compare("All branch changes")).to_contain_text("All branch changes", timeout=30_000)
    for name in ("feature_first.txt", "feature_last.txt"):
        expect(changed(name)).to_be_visible(timeout=30_000)
    expect(changed("base.txt")).to_have_count(0)
    expect(sidebar.get_by_text("Add the first feature file", exact=True)).to_be_visible(
        timeout=30_000
    )
    expect(sidebar.get_by_text("Couldn't load this diff.", exact=False)).to_have_count(0)

    # Base and Head suggest the repository's branches and tag.
    sidebar.get_by_role("button", name="Change compared revisions").click()
    picker = page.get_by_role("dialog", name="Compared revisions")
    expect(picker.get_by_role("combobox", name="Base revision")).to_be_visible()
    suggested = picker.locator("datalist").first
    for name in ("feature", "main", "v1.0"):
        expect(suggested.locator(f'option[value="{name}"]')).to_have_count(1, timeout=30_000)
    page.keyboard.press("Escape")

    # The last commit alone.
    expect(compare("Last commit")).to_contain_text("Last commit", timeout=30_000)
    expect(changed("feature_last.txt")).to_be_visible(timeout=30_000)
    expect(changed("feature_first.txt")).to_have_count(0)
    expect(sidebar.get_by_text("Add the last feature file", exact=True)).to_be_visible(
        timeout=30_000
    )
    expect(sidebar.get_by_text("Not available on this host yet.")).to_have_count(0)

    # Each pick is a step: Back shows All branch changes again, and Forward the last commit.
    history = sidebar.get_by_role("group", name="Workspace history")
    trigger = sidebar.get_by_role("button", name="Change compared revisions")
    history.get_by_role("button", name="Back").click()
    expect(trigger).to_contain_text("All branch changes", timeout=30_000)
    expect(changed("feature_first.txt")).to_be_visible(timeout=30_000)
    history.get_by_role("button", name="Forward").click()
    expect(trigger).to_contain_text("Last commit", timeout=30_000)
    expect(changed("feature_first.txt")).to_have_count(0, timeout=30_000)

    # A reload keeps the visit and what it compares.
    page.reload()
    open_right_rail(page)
    expect(trigger).to_contain_text("Last commit", timeout=60_000)
    history.get_by_role("button", name="Back").click()
    expect(trigger).to_contain_text("All branch changes", timeout=30_000)

    # Diff options sorts by size: the longer file moves above the one before it by path.
    def shows_above(name: str, other: str) -> bool:
        first = changed(name).bounding_box()
        second = changed(other).bounding_box()
        return first is not None and second is not None and first["y"] < second["y"]

    def expect_first(name: str, other: str) -> None:
        try:
            poll_until(lambda: shows_above(name, other), timeout_s=10, interval_s=0.1)
        except AssertionError:
            raise AssertionError(f"{name}'s diff never showed above {other}'s") from None

    expect_first("feature_first.txt", "feature_last.txt")
    sidebar.get_by_role("button", name="Diff options").click()
    panel = page.get_by_role("dialog", name="Diff options")
    panel.get_by_role("radio", name="By size, largest first").click()
    # The panel stays open to show the choice, and Escape closes it.
    expect(panel.get_by_role("radio", name="By size, largest first")).to_be_checked()
    page.keyboard.press("Escape")
    expect(panel).to_have_count(0)
    expect_first("feature_last.txt", "feature_first.txt")
    page.reload()
    open_right_rail(page)
    expect(changed("feature_first.txt")).to_be_visible(timeout=60_000)
    expect_first("feature_last.txt", "feature_first.txt")


def test_files_shows_a_folder_chain_as_one_row_through_the_workspace_api(
    page: Page, git_session: tuple[str, str], tmp_path: Path
) -> None:
    """The host reports ``com/example/app`` with the root listing, so no folder needs opening."""
    base_url, session_id = git_session
    chain = tmp_path / "repository" / "com" / "example" / "app"
    chain.mkdir(parents=True)
    (chain / "Main.java").write_text("class Main {}\n")
    _set_flag(page, True)
    _open_session(page, base_url, session_id, "desktop")
    open_right_rail(page)
    sidebar = page.get_by_role("complementary", name="Workspace")
    # The tabs sidebar loads lazily; a cold start can outlast the click's default timeout.
    expect(sidebar.get_by_role("group", name="Workspace history")).to_be_visible(timeout=60_000)
    _open_app(page, sidebar, "Files")

    merged = sidebar.get_by_role("treeitem", name="com / example / app", exact=True)
    expect(merged).to_be_visible(timeout=30_000)
    expect(sidebar.get_by_role("treeitem", name="com", exact=True)).to_have_count(0)
    merged.click()
    expect(sidebar.get_by_role("treeitem", name="Main.java", exact=True)).to_be_visible(
        timeout=15_000
    )


_BIG_FOLDER_FILES = 1200
# Scroll the tree that holds `row` to its end.
_SCROLL_TREE_TO_END = """(row) => {
  for (let node = row.parentElement; node; node = node.parentElement) {
    const scrolls = /(auto|scroll)/.test(getComputedStyle(node).overflowY);
    if (scrolls && node.scrollHeight > node.clientHeight + 4) {
      node.scrollTop = node.scrollHeight;
      return;
    }
  }
}"""


def test_files_lists_a_folder_longer_than_one_listing_page_to_its_last_file(
    page: Page, seeded_session: tuple[str, str]
) -> None:
    """A folder past one REST listing page of 1,000 entries lists all of them."""
    # The runner's listing answers 1,000 entries a page, as a session's usually does.
    base_url, session_id = seeded_session
    environment = httpx.get(
        f"{base_url}/v1/sessions/{session_id}/resources/environments/default", timeout=10.0
    )
    environment.raise_for_status()
    # Nothing may have written to the workspace yet, so its root is made along with the folder.
    big = Path(environment.json()["metadata"]["root"]) / "big"
    big.mkdir(parents=True)
    try:
        _list_big_folder_to_its_end(page, base_url, session_id, big)
    finally:
        shutil.rmtree(big, ignore_errors=True)


def _list_big_folder_to_its_end(page: Page, base_url: str, session_id: str, big: Path) -> None:
    for index in range(_BIG_FOLDER_FILES):
        (big / f"f{index:04d}.txt").write_text(f"file {index}\n")
    # Listed over REST, whose endpoint answers 1,000 entries a page; the workspace API's host
    # may list a whole folder in one page.
    page.route(
        "**/workspace/omnigent.api.workspace.v1alpha1.WorkspaceService/ListDirectory",
        lambda route: route.fulfill(
            status=404,
            content_type="application/json",
            body='{"code": "not_found", "message": "listed over REST"}',
        ),
    )
    _set_flag(page, True)
    _open_session(page, base_url, session_id, "desktop")
    open_right_rail(page)
    sidebar = page.get_by_role("complementary", name="Workspace")
    expect(sidebar.get_by_role("group", name="Workspace history")).to_be_visible(timeout=60_000)
    _open_app(page, sidebar, "Files")

    sidebar.get_by_role("treeitem", name="big", exact=True).click()
    # Rows are virtualized and the host may list in any order, so a row's set size says how
    # many entries the folder holds.
    listed_file = sidebar.get_by_role("treeitem", name=re.compile(r"^f\d{4}\.txt$")).first
    expect(listed_file).to_have_attribute("aria-setsize", str(_BIG_FOLDER_FILES), timeout=30_000)
    # Scrolled to its end, the tree reaches the folder's last file.
    last = sidebar.get_by_role("treeitem", name=f"f{_BIG_FOLDER_FILES - 1:04d}.txt", exact=True)
    for _ in range(20):
        if last.count():
            break
        listed_file.evaluate(_SCROLL_TREE_TO_END)
        page.wait_for_timeout(200)
    expect(last).to_be_visible(timeout=15_000)


def test_files_lists_git_ignored_files_marked_as_ignored_only_once_switched_on(
    page: Page, git_session: tuple[str, str], tmp_path: Path
) -> None:
    """Files leaves out what Git ignores; the options switch lists it, marked, until it's off."""
    base_url, session_id = git_session
    repository = tmp_path / "repository"
    (repository / ".gitignore").write_text("build/\n")
    (repository / "build").mkdir()
    (repository / "build" / "app.bin").write_text("x")
    _set_flag(page, True)
    _open_session(page, base_url, session_id, "desktop")
    open_right_rail(page)
    sidebar = page.get_by_role("complementary", name="Workspace")
    expect(sidebar.get_by_role("group", name="Workspace history")).to_be_visible(timeout=60_000)
    _open_app(page, sidebar, "Files")
    # A full-screen workspace docks the tree, with its options in the tree's header.
    page.get_by_role("button", name="Full screen", exact=True).click()
    build = sidebar.get_by_role("treeitem", name=re.compile(r"^build\b"))
    expect(sidebar.get_by_role("treeitem", name="base.txt", exact=True)).to_be_visible(
        timeout=30_000
    )
    expect(build).to_have_count(0)

    def switch_ignored_files() -> None:
        sidebar.get_by_test_id("files-page-tree-header").get_by_role(
            "button", name="Tree options", exact=True
        ).click()
        page.get_by_role("menuitemcheckbox", name="Show git-ignored files").click()

    switch_ignored_files()
    expect(build).to_have_attribute("data-item-git-status", "ignored", timeout=30_000)
    expect(sidebar.get_by_role("treeitem", name="base.txt", exact=True)).not_to_have_attribute(
        "data-item-git-status", "ignored"
    )

    switch_ignored_files()
    expect(build).to_have_count(0, timeout=30_000)


def test_files_hides_git_ignored_folders_where_other_folders_rules_are_slow_to_read(
    page: Page, git_session: tuple[str, str], tmp_path: Path
) -> None:
    """In a checkout with two million files, the ignore check outran its deadline and the tree
    showed every ignored folder. A folder whose rules never finish reading stands in for it."""
    base_url, session_id = git_session
    repository = tmp_path / "repository"
    (repository / ".gitignore").write_text("build/\n")
    (repository / "build").mkdir()
    (repository / "build" / "app.bin").write_text("x")
    (repository / "docs").mkdir()
    _commit(repository, "docs/guide.md", "Add the guide")
    os.mkfifo(repository / "docs" / ".gitignore")
    _set_flag(page, True)
    _open_session(page, base_url, session_id, "desktop")
    open_right_rail(page)
    sidebar = page.get_by_role("complementary", name="Workspace")
    expect(sidebar.get_by_role("group", name="Workspace history")).to_be_visible(timeout=60_000)
    _open_app(page, sidebar, "Files")
    page.get_by_role("button", name="Full screen", exact=True).click()
    # An ignore check reading every folder's rules would block on the FIFO and list `build`.
    expect(sidebar.get_by_role("treeitem", name="docs", exact=True)).to_be_visible(timeout=30_000)
    for scheme in ("light", "dark"):
        page.emulate_media(color_scheme=scheme)
        sidebar.screenshot(path=str(tmp_path / f"files-tree-{scheme}.png"))

    expect(sidebar.get_by_role("treeitem", name=re.compile(r"^build\b"))).to_have_count(0)


def _add_worktree(tmp_path: Path) -> None:
    """A worktree `.worktrees/wt` with its own change, beside one in the workspace."""
    repository = tmp_path / "repository"
    # Kept out of the workspace's own changes, as a project's ignore file would.
    with (repository / ".git" / "info" / "exclude").open("a") as exclude:
        exclude.write(".worktrees/\n")
    subprocess.run(
        ["git", "worktree", "add", "-q", "-b", "wt", ".worktrees/wt"], cwd=repository, check=True
    )
    (repository / ".worktrees" / "wt" / "only_in_worktree.txt").write_text("worktree\n")
    (repository / "only_in_workspace.txt").write_text("workspace\n")


def _changed(sidebar: Locator, name: str) -> Locator:
    return sidebar.get_by_role("button", name=f"Copy path {name}", exact=True)


def _pick_comparison(page: Page, sidebar: Locator, choice: str) -> None:
    sidebar.get_by_role("button", name="Change compared revisions").click()
    picker = page.get_by_role("dialog", name="Compared revisions")
    picker.get_by_role("group", name="Compare").get_by_role("button", name=choice).click()
    expect(picker).to_have_count(0)


def _pick_worktree_in_diffs(page: Page, sidebar: Locator) -> Locator:
    """Diffs' folder name → the worktree `.worktrees/wt`; returns the folder name."""
    folder = sidebar.get_by_test_id("changes-review-folder")
    expect(folder).to_have_text("repository", timeout=30_000)
    expect(_changed(sidebar, "only_in_workspace.txt")).to_be_visible(timeout=30_000)
    folder.click()
    picker = page.get_by_test_id("workspace-picker")
    expect(picker).to_be_visible(timeout=15_000)
    # The browser hides dot-folders until asked to show them.
    picker.get_by_test_id("workspace-picker-show-hidden").click()
    picker.get_by_test_id("workspace-picker-entry-.worktrees").click()
    picker.get_by_test_id("workspace-picker-entry-wt").click()
    expect(picker.get_by_test_id("workspace-picker-breadcrumbs")).to_contain_text("wt")
    picker.get_by_test_id("workspace-picker-select").click()
    expect(folder).to_have_text("wt", timeout=30_000)
    return folder


def test_diffs_folder_name_picks_a_worktree_that_files_follows(
    page: Page, git_session: tuple[str, str], tmp_path: Path
) -> None:
    """Diffs' folder name → pick a worktree inside the workspace → Diffs lists the worktree's
    own change; a comparison changed there and Back keep the worktree; Files shows its folder →
    the workspace again from ⌘K moves both back."""
    base_url, session_id = git_session
    _add_worktree(tmp_path)
    _set_flag(page, True)
    _open_session(page, base_url, session_id, "desktop")
    open_right_rail(page)
    sidebar = page.get_by_role("complementary", name="Workspace")
    expect(sidebar.get_by_role("group", name="Workspace history")).to_be_visible(timeout=60_000)
    _open_app(page, sidebar, "Diffs")

    folder = _pick_worktree_in_diffs(page, sidebar)

    # Diffs reviews the worktree on its own: its change, and none of the workspace's.
    expect(_changed(sidebar, "only_in_worktree.txt")).to_be_visible(timeout=30_000)
    expect(_changed(sidebar, "only_in_workspace.txt")).to_have_count(0)
    expect(sidebar.get_by_text("Not available on this host yet.")).to_have_count(0)

    # A comparison changed in the worktree is a step there: Back returns to the worktree's
    # previous comparison, not to the workspace's.
    trigger = sidebar.get_by_role("button", name="Change compared revisions")
    _pick_comparison(page, sidebar, "All branch changes")
    expect(trigger).to_contain_text("All branch changes", timeout=30_000)
    _pick_comparison(page, sidebar, "Last commit")
    expect(trigger).to_contain_text("Last commit", timeout=30_000)
    sidebar.get_by_role("group", name="Workspace history").get_by_role(
        "button", name="Back"
    ).click()
    expect(trigger).to_contain_text("All branch changes", timeout=30_000)
    expect(folder).to_have_text("wt")
    expect(_changed(sidebar, "only_in_worktree.txt")).to_be_visible(timeout=30_000)

    # Files moved with it.
    _open_app(page, sidebar, "Files")
    expect(sidebar.get_by_test_id("files-page-tree-header")).to_contain_text("wt", timeout=30_000)
    expect(sidebar.get_by_role("treeitem", name="only_in_worktree.txt", exact=True)).to_be_visible(
        timeout=30_000
    )

    # Back to the workspace from ⌘K while Diffs is on screen, and Files follows.
    strip = sidebar.get_by_role("tablist", name="Workspace tabs")
    strip.get_by_role("tab", name=re.compile(r"^Diffs")).click()
    page.keyboard.press("ControlOrMeta+k")
    palette = page.get_by_test_id("command-palette-input")
    expect(palette).to_be_focused(timeout=10_000)
    palette.fill("Show repository in Diffs")
    page.get_by_role("option", name=re.compile("Show repository in Diffs")).first.click()
    expect(folder).to_have_text("repository", timeout=30_000)
    expect(_changed(sidebar, "only_in_workspace.txt")).to_be_visible(timeout=30_000)
    strip.get_by_role("tab", name="Files", exact=True).click()
    expect(
        sidebar.get_by_role("treeitem", name="only_in_workspace.txt", exact=True)
    ).to_be_visible(timeout=30_000)


def test_back_and_reload_bring_diffs_back_to_a_visits_worktree(
    page: Page, git_session: tuple[str, str], tmp_path: Path
) -> None:
    """A worktree's comparison in Diffs → Files returns to the workspace → Back, then a reload,
    each show Diffs in that worktree with that comparison → a folder Files picks afterwards
    stays."""
    base_url, session_id = git_session
    _add_worktree(tmp_path)
    _set_flag(page, True)
    _open_session(page, base_url, session_id, "desktop")
    open_right_rail(page)
    sidebar = page.get_by_role("complementary", name="Workspace")
    history = sidebar.get_by_role("group", name="Workspace history")
    expect(history).to_be_visible(timeout=60_000)
    _open_app(page, sidebar, "Diffs")
    folder = _pick_worktree_in_diffs(page, sidebar)
    trigger = sidebar.get_by_role("button", name="Change compared revisions")
    _pick_comparison(page, sidebar, "All branch changes")
    expect(trigger).to_contain_text("All branch changes", timeout=30_000)

    # Files moves back to the workspace, and takes the session's folder with it.
    _open_app(page, sidebar, "Files")
    expect(sidebar.get_by_test_id("files-page-tree-header")).to_contain_text("wt", timeout=30_000)
    sidebar.get_by_role("button", name="Back to working folder").click()
    expect(
        sidebar.get_by_role("treeitem", name="only_in_workspace.txt", exact=True)
    ).to_be_visible(timeout=30_000)

    # Back onto the Diffs visit shows its worktree again, with its comparison.
    history.get_by_role("button", name="Back").click()
    expect(folder).to_have_text("wt", timeout=30_000)
    expect(trigger).to_contain_text("All branch changes", timeout=30_000)
    expect(_changed(sidebar, "only_in_worktree.txt")).to_be_visible(timeout=30_000)

    # A reload forgets the session's folder; the saved Diffs visit brings it back.
    page.reload()
    expect(folder).to_have_text("wt", timeout=60_000)
    expect(trigger).to_contain_text("All branch changes", timeout=30_000)
    expect(_changed(sidebar, "only_in_worktree.txt")).to_be_visible(timeout=30_000)

    # A folder Files picks afterwards stays: Diffs follows it, and nothing pulls it back.
    strip = sidebar.get_by_role("tablist", name="Workspace tabs")
    strip.get_by_role("tab", name="Files", exact=True).click()
    sidebar.get_by_role("button", name="Back to working folder").click()
    expect(
        sidebar.get_by_role("treeitem", name="only_in_workspace.txt", exact=True)
    ).to_be_visible(timeout=30_000)
    strip.get_by_role("tab", name=re.compile(r"^Diffs")).click()
    expect(folder).to_have_text("repository", timeout=30_000)
    expect(_changed(sidebar, "only_in_workspace.txt")).to_be_visible(timeout=30_000)


@pytest.mark.parametrize("slow_server", [False, True], ids=["prompt-server", "slow-server"])
def test_diff_file_link_opens_its_diff_in_diffs(
    page: Page, git_session: tuple[str, str], tmp_path: Path, slow_server: bool
) -> None:
    """A ``?file=`` link with ``diff=1`` to a changed file opens Diffs on that file's diff,
    also when the server says the tabs sidebar is on only after the page has loaded."""
    base_url, session_id = git_session
    (tmp_path / "repository" / "base.txt").write_text("Add the base\nedited for the link\n")
    _set_flag(page, True)
    # Until the server answers, the classic sidebar shows the file, and its viewer takes
    # ``diff`` off the URL while the file's diff loads. A slow server answers only once it has,
    # and the classic file's diff and changes stay unanswered until the link is handed over,
    # so ``diff`` can't come back first.
    held: dict[str, list[Route]] = {"info": [], "changes": []}
    released: set[str] = set()

    def hold(kind: str) -> Callable[[Route], None]:
        def handle(route: Route) -> None:
            if kind in released:
                route.fallback()
            else:
                held[kind].append(route)

        return handle

    def release(kind: str) -> None:
        released.add(kind)
        for route in held[kind]:
            route.fallback()

    if slow_server:
        page.route("**/v1/info", hold("info"))
        page.route("**/resources/environments/default/changes", hold("changes"))
        page.route("**/resources/environments/default/diff/**", hold("changes"))
    page.set_viewport_size(_VIEWPORTS["desktop"])
    page.goto(f"{base_url}/c/{session_id}?file=base.txt&diff=1")
    if slow_server:
        page.wait_for_function(
            """() => {
              const params = new URLSearchParams(location.search);
              return params.get("file") === "base.txt" && !params.has("diff");
            }""",
            timeout=30_000,
        )
        assert held["info"], "the app asked the server nothing before the viewer took diff off"
        # The router writes the URL at once but renders it in a transition; let that render
        # land before the answer, so the shell reads the rewritten link.
        page.evaluate(
            """async () => {
              for (let frame = 0; frame < 30; frame += 1) {
                await new Promise((resolve) => requestAnimationFrame(resolve));
              }
            }"""
        )
        assert "diff=" not in page.evaluate("location.search")
        release("info")
        expect(page).not_to_have_url(re.compile(r"[?&]file="), timeout=60_000)
        release("changes")

    sidebar = page.get_by_role("complementary", name="Workspace")
    strip = sidebar.get_by_role("tablist", name="Workspace tabs")
    diffs = strip.get_by_role("tab", name=re.compile(r"^Diffs"))
    expect(diffs).to_have_attribute("aria-selected", "true", timeout=60_000)
    expect(sidebar.get_by_role("button", name="Copy path base.txt", exact=True)).to_be_visible(
        timeout=30_000
    )
    expect(sidebar.get_by_text("edited for the link")).to_be_visible(timeout=30_000)
    # The link is handed to the tab, so a reload doesn't open it again.
    expect(page).not_to_have_url(re.compile(r"[?&](?:file|diff)="))


# Records the tabs sidebar's selected tab on every frame, until stopped.
_RECORD_SELECTED_TAB = """() => {
  window.__selectedTabs = [];
  window.__recording = true;
  const sample = () => {
    if (!window.__recording) return;
    const sidebar = document.querySelector('aside[aria-label="Workspace"]');
    const tab = sidebar?.querySelector('[role="tab"][aria-selected="true"]');
    window.__selectedTabs.push(tab?.textContent?.trim() ?? null);
    requestAnimationFrame(sample);
  };
  requestAnimationFrame(sample);
}"""


def test_switching_back_to_a_session_with_tasks_keeps_its_own_tab(
    page: Page, seeded_session_pair: tuple[str, str, str]
) -> None:
    """A session with tasks keeps the tab its sidebar last showed when you switch back to it;
    the switch doesn't select Tasks or move the keyboard into the sidebar."""
    base_url, tasks_id, other_id = seeded_session_pair
    _publish_todos(base_url, tasks_id, _PLAN)
    _set_flag(page, True)
    _open_session(page, base_url, tasks_id, "desktop")
    expect(page.get_by_test_id("tasks-preview")).to_be_visible(timeout=30_000)
    open_right_rail(page)
    sidebar = page.get_by_role("complementary", name="Workspace")
    _open_app(page, sidebar, "Files")
    expect(sidebar.get_by_role("tab", selected=True)).to_contain_text("Files", timeout=10_000)
    _capture_both_schemes(page, "tasks-session-on-files")

    page.locator(f'a[href$="/c/{other_id}"]').first.click()
    expect(page).to_have_url(re.compile(f"/c/{other_id}"), timeout=30_000)
    expect(page.get_by_test_id("tasks-preview")).to_have_count(0, timeout=30_000)

    page.evaluate(_RECORD_SELECTED_TAB)
    row = page.locator(f'a[href$="/c/{tasks_id}"]').first
    row.click()
    expect(page).to_have_url(re.compile(f"/c/{tasks_id}"), timeout=30_000)
    expect(page.get_by_test_id("tasks-preview")).to_be_visible(timeout=30_000)
    # Keep sampling well past the moment the session's tasks are known.
    sampled = page.evaluate("window.__selectedTabs.length")
    page.wait_for_function(f"window.__selectedTabs.length >= {sampled + 60}", timeout=30_000)
    page.evaluate("window.__recording = false")
    selected = page.evaluate("window.__selectedTabs")
    _capture_both_schemes(page, "tasks-session-after-switch")
    assert not [name for name in selected if name and name.startswith("Tasks")], selected
    expect(sidebar.get_by_role("tab", selected=True)).to_contain_text("Files")
    assert not page.evaluate(
        "document.querySelector('aside[aria-label=\"Workspace\"]')"
        "?.contains(document.activeElement) ?? false"
    )


_WATCH = """(() => {
  const log = (window.__log = []);
  const at = (...rest) => log.push([Math.round(performance.now()), ...rest]);
  let shown = false, main = null, banner = null;
  const look = () => {
    const now = !!document.querySelector('[data-testid="command-palette-input"]');
    if (now !== shown) at(now ? "palette shown" : "palette gone", location.pathname);
    shown = now;
    const m = document.querySelector("main"), b = document.querySelector("header");
    if (m !== main) at("main replaced", !!m);
    if (b !== banner) at("header replaced", !!b);
    main = m; banner = b;
  };
  new MutationObserver(look).observe(document, { childList: true, subtree: true });
  const name = (e) => e && e.tagName + "." + (e.dataset?.testid ?? e.getAttribute?.("aria-label"));
  addEventListener("keydown", (e) => at("key", e.key, e.ctrlKey, name(e.target)), true);
  addEventListener("focusin", (e) => at("focus", name(e.target)), true);
  for (const type of ["resize", "popstate", "blur", "pointerdown", "beforeunload"])
    addEventListener(type, (e) => at(type, e.target === window), true);
  const real = window.fetch;
  window.fetch = async (input, init) => {
    const url = input.url ?? String(input);
    const answer = await real(input, init);
    at("answer", answer.status, url.replace(location.origin, "").slice(0, 70));
    return answer;
  };
})()"""


@pytest.mark.parametrize("attempt", range(16))
def test_diagnose_narrow_palette(
    page: Page, seeded_session: tuple[str, str], attempt: int
) -> None:
    base_url, session_id = seeded_session
    _stub_github(page)
    _set_flag(page, True)
    page.add_init_script(_WATCH)
    slow = [
        "/v1/info",
        "/v1/me",
        "/v1/harnesses",
        "/v1/hosts",
        "include_items=false",
        "/agent",
        "/items?",
        "/stream",
        "/health",
        "/resources/github",
        "/resources/environments",
        "/resources/terminals",
        "/v1/sessions?",
        "/v1/sessions/projects",
        "/v1/extensions",
        "/assets/",
    ][attempt]
    page.add_init_script(
        "const wait = (ms) => new Promise((done) => setTimeout(done, ms));"
        "const plain = window.fetch;"
        f"window.fetch = async (input, init) => {{ const url = input.url ?? String(input);"
        f"const answer = await plain(input, init); if (url.includes({json.dumps(slow)}))"
        "await wait(1500); return answer; };"
    )
    if slow == "/assets/":
        started: set[str] = set()

        def hold(route: Route) -> None:
            if "alette" in route.request.url and route.request.url not in started:
                started.add(route.request.url)
                page.wait_for_timeout(300)
            route.continue_()

        page.route("**/assets/**", hold)
    _open_session(page, base_url, session_id, "narrow-desktop")
    actions = page.get_by_role("button", name=re.compile(r"^(?:Conversation|Session) actions$"))
    expect(actions).to_be_visible(timeout=30_000)
    page.keyboard.press("ControlOrMeta+k")
    palette = page.get_by_test_id("command-palette-input")
    page.evaluate("window.__log.push([Math.round(performance.now()), 'pressed'])")
    page.wait_for_timeout(4000)
    lost = palette.count() == 0
    print("PALETTE", attempt, slow, "LOST" if lost else "ok")
    if lost or attempt == 0:
        print("WATCH", attempt, json.dumps(page.evaluate("window.__log")))
