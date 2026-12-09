"""E2E: the tabs sidebar's Back and Forward on a Browser tab, under a stand-in desktop shell.

A shell that can step a page from outside its pane and says where it can step gets one pair of
arrows on a Browser tab: the sidebar's, which step the page first. An older shell keeps the
page's own arrows, and the sidebar's step the workspace as before. Plain Chromium stands in for
Electron with a ``window.omnigentDesktop`` stub; no LLM turn is involved.
"""

from __future__ import annotations

import re

from playwright.sync_api import Locator, Page, expect

from tests._helpers.polling import poll_until
from tests.e2e_ui.conftest import open_right_rail
from tests.e2e_ui.shells.test_panes_view import _TWO_FRAMES, _capture_both_schemes, _open

# The shell's embedded browser, recording each page step in ``window.__pageSteps``. With
# ``navState`` it reports where the page can step, as current shells do; without it, it has
# no back/forward events and its probe says only that the view exists, as older ones do.
_SHELL = """
((navState) => {
  window.__pageSteps = [];
  let canGoBack = true;
  let canGoForward = false;
  const unsubscribe = () => () => {};
  const shell = {
    kind: "electron",
    setBadgeCount() {},
    notify: () => Promise.resolve(false),
    onNotificationActivated: unsubscribe,
    getServerPicker: () => Promise.resolve(null),
    switchServer: () => Promise.resolve(),
    openServerSetup() {},
    browserOpenOrNavigate: () => Promise.resolve({ ok: true }),
    browserHasView: () =>
      Promise.resolve(
        navState
          ? { exists: true, url: "https://example.com/two", canGoBack, canGoForward }
          : { exists: true, url: "https://example.com/two" },
      ),
    browserSetActive: () => Promise.resolve({ ok: true }),
    browserResize: () => Promise.resolve({ ok: true }),
    browserGoBack(viewId) {
      window.__pageSteps.push(`back:${viewId}`);
      canGoBack = false;
      canGoForward = true;
      return Promise.resolve({ ok: true, canGoBack, canGoForward });
    },
    browserGoForward(viewId) {
      window.__pageSteps.push(`forward:${viewId}`);
      canGoBack = true;
      canGoForward = false;
      return Promise.resolve({ ok: true, canGoBack, canGoForward });
    },
    onBrowserViewCreated: unsubscribe,
    onBrowserHostActiveChanged: unsubscribe,
    onBrowserViewClosed: unsubscribe,
    onBrowserUrlChanged: unsubscribe,
  };
  if (navState) shell.onBrowserNavState = unsubscribe;
  window.omnigentDesktop = shell;
})(%s);
"""


def _open_browser_tab(page: Page, base_url: str, session_id: str, *, nav_state: bool) -> Locator:
    """Open the session with the stand-in shell and a Browser tab in its tabs sidebar."""
    page.add_init_script(_SHELL % ("true" if nav_state else "false"))
    _open(page, base_url, session_id)
    expect(page.get_by_placeholder("Send a message…")).to_be_visible(timeout=30_000)
    open_right_rail(page)
    sidebar = page.get_by_role("complementary", name="Workspace")
    expect(sidebar.get_by_role("group", name="Workspace history")).to_be_visible(timeout=60_000)
    sidebar.get_by_role("button", name="New tab", exact=True).click()
    sidebar.get_by_role("option", name=re.compile(r"^Browser", re.IGNORECASE)).click()
    pane = sidebar.locator("[data-browser-pane-conversation]")
    expect(pane.get_by_role("textbox", name="Address bar")).to_have_value(
        "https://example.com/two", timeout=30_000
    )
    return sidebar


def _page_steps(page: Page) -> list[str]:
    return page.evaluate("window.__pageSteps")


def test_a_capable_shell_steps_a_browser_tabs_page_with_the_sidebars_arrows(
    page: Page, seeded_session: tuple[str, str]
) -> None:
    """The page's own arrows give way to the sidebar's, whose Back steps the page while it can,
    then the workspace."""
    base_url, session_id = seeded_session
    sidebar = _open_browser_tab(page, base_url, session_id, nav_state=True)
    pane = sidebar.locator("[data-browser-pane-conversation]")
    view_id = pane.get_attribute("data-browser-pane-conversation")
    expect(pane.get_by_role("button", name="Go back")).to_have_count(0)
    expect(pane.get_by_role("button", name="Reload")).to_be_visible()
    _capture_both_schemes(page, "browser-tab-one-pair")

    sidebar.get_by_test_id("workspace-history-back").click()
    poll_until(lambda: _page_steps(page) == [f"back:{view_id}"], timeout_s=10)
    # Back left the page able to go forward, so Forward steps the page too.
    sidebar.get_by_test_id("workspace-history-forward").click()
    poll_until(
        lambda: _page_steps(page) == [f"back:{view_id}", f"forward:{view_id}"], timeout_s=10
    )


def test_an_older_shell_keeps_the_pages_own_arrows_and_the_workspaces_back(
    page: Page, seeded_session: tuple[str, str]
) -> None:
    """Without back/forward events, the page keeps its arrows, and the sidebar's never step it."""
    base_url, session_id = seeded_session
    sidebar = _open_browser_tab(page, base_url, session_id, nav_state=False)
    pane = sidebar.locator("[data-browser-pane-conversation]")
    expect(pane.get_by_role("button", name="Go back")).to_be_visible()
    expect(pane.get_by_role("button", name="Go forward")).to_be_visible()
    _capture_both_schemes(page, "browser-tab-older-shell")

    sidebar.get_by_test_id("workspace-history-back").click()
    sidebar.get_by_test_id("workspace-history-forward").click()
    page.evaluate(_TWO_FRAMES)
    assert _page_steps(page) == []
