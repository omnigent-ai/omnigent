"""The desktop shell's menu commands, as the page receives them.

A shell that lists the Go menu's commands owns ⌘[ / ⌘]. An older shell, or a bridge from before
the list, leaves them to the page. File → Close (⌘W) closes the tabs sidebar's tab that has focus
before it leaves the session. Each case injects a stand-in for that shell's bridge before the app
loads.
"""

from __future__ import annotations

import re

import pytest
from playwright.sync_api import Page, expect

from tests.e2e_ui.conftest import open_right_rail
from tests.e2e_ui.desktop._mac_shell import MAC_SHELL_INIT_SCRIPT
from tests.e2e_ui.sessions.test_workspace_sidebar_v2 import (
    _ALL_PAGES,
    _search_tabs,
    _start_with_pinned_pages,
)
from tests.e2e_ui.shells.test_panes_view import _TWO_FRAMES, _capture, _set_flag

# The command bridge on top of the base shell; `%s` is the commands its menu routes, or null.
_COMMAND_BRIDGE = """
(() => {
  const routed = %s;
  window.__menuCommand = null;
  Object.assign(window.omnigentDesktop, {
    onDesktopCommand(callback) {
      window.__menuCommand = (command) => callback({ command, browserViewId: null });
      return () => {};
    },
    setDesktopCommandState() {},
    ...(routed ? { desktopCommands: Object.freeze(routed) } : {}),
  });
})();
"""

_GO_COMMANDS = '["close", "go-back", "go-forward", "quit"]'
_SETTINGS_SECTION = re.compile(r"/settings/[a-z-]+$")


def _boot_shell(page: Page, bridge: str | None) -> None:
    """Install the shell and its bridge as one script: init-script order isn't guaranteed."""
    page.add_init_script(MAC_SHELL_INIT_SCRIPT + (bridge or ""))


def _open_settings_from_home(page: Page, base_url: str) -> None:
    """Open the home page, then Settings in-app, so Back has a page to return to."""
    page.goto(f"{base_url}/")
    expect(page.get_by_role("heading", name="What should we build?")).to_be_visible(timeout=30_000)
    page.get_by_role("link", name="Settings", exact=True).click()
    # /settings redirects to its first section; wait for that, so a key never races it.
    expect(page).to_have_url(_SETTINGS_SECTION, timeout=10_000)


@pytest.mark.parametrize(
    "bridge",
    [None, _COMMAND_BRIDGE % "null"],
    ids=["shell-without-command-bridge", "bridge-without-command-list"],
)
def test_an_older_shell_leaves_back_and_forward_to_the_page(
    page: Page, live_server: str, bridge: str | None
) -> None:
    _boot_shell(page, bridge)
    _open_settings_from_home(page, live_server)

    page.keyboard.press("Meta+BracketLeft")
    expect(page).to_have_url(f"{live_server}/", timeout=10_000)
    page.keyboard.press("Meta+BracketRight")
    expect(page).to_have_url(_SETTINGS_SECTION, timeout=10_000)


def test_a_shell_that_lists_the_go_menu_owns_back_and_forward(
    page: Page, live_server: str
) -> None:
    _boot_shell(page, _COMMAND_BRIDGE % _GO_COMMANDS)
    _open_settings_from_home(page, live_server)
    settings_url = page.url

    # The menu's accelerator takes ⌘[, so the page leaves the key alone.
    page.keyboard.press("Meta+BracketLeft")
    page.wait_for_timeout(300)
    expect(page).to_have_url(settings_url)
    # The menu's Go Back reaches the page as a command.
    page.evaluate("window.__menuCommand('go-back')")
    expect(page).to_have_url(f"{live_server}/", timeout=10_000)
    # ⌘] is the menu's too, and its Go Forward steps back to Settings.
    page.keyboard.press("Meta+BracketRight")
    page.wait_for_timeout(300)
    expect(page).to_have_url(f"{live_server}/")
    page.evaluate("window.__menuCommand('go-forward')")
    expect(page).to_have_url(settings_url, timeout=10_000)


def test_the_menus_close_closes_the_workspace_sidebar_tab_that_has_focus(
    page: Page, seeded_session: tuple[str, str]
) -> None:
    """With the tabs sidebar, the menu's Close (⌘W) closes the sidebar tab focus is in, and the
    session stays open; with focus in the chat, Close leaves the session, as before."""
    base_url, session_id = seeded_session
    _boot_shell(page, _COMMAND_BRIDGE % _GO_COMMANDS)
    # Pinned pages fill the strip, so closing the opened New tab leaves none.
    _start_with_pinned_pages(page, _ALL_PAGES)
    _set_flag(page, True)
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(f"{base_url}/c/{session_id}")
    composer = page.get_by_placeholder("Send a message…")
    expect(composer).to_be_visible(timeout=30_000)
    open_right_rail(page)
    sidebar = page.get_by_role("complementary", name="Workspace")
    expect(sidebar.get_by_role("group", name="Workspace history")).to_be_visible(timeout=60_000)
    tabs = (
        _search_tabs(page, modifier="Meta")
        .get_by_role("option")
        .filter(has_not_text="Reopen closed tab")
    )
    expect(tabs.first).to_be_visible(timeout=10_000)
    tabs_before = tabs.count()
    page.keyboard.press("Escape")
    page.keyboard.press("Meta+Alt+Shift+KeyN")
    opened = sidebar.get_by_role("tab", selected=True)
    expect(opened).to_have_accessible_name(re.compile(r"^New tab"))
    _search_tabs(page, modifier="Meta")
    expect(tabs).to_have_count(tabs_before + 1)
    page.keyboard.press("Escape")
    opened.focus()
    _capture(page, "sidebar-tab-focused")

    page.evaluate("window.__menuCommand('close')")
    page.evaluate(_TWO_FRAMES)
    _capture(page, "after-close")
    expect(page).to_have_url(re.compile(f"/c/{session_id}$"))
    _search_tabs(page, modifier="Meta")
    expect(tabs).to_have_count(tabs_before)
    page.keyboard.press("Escape")
    expect(sidebar.get_by_role("tab", name=re.compile(r"^New tab"))).to_have_count(0)

    composer.focus()
    page.evaluate("window.__menuCommand('close')")
    expect(page).to_have_url(f"{base_url}/", timeout=10_000)
