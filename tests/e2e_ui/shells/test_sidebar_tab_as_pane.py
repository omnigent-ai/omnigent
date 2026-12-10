"""E2E: a workspace sidebar tab shown as a pane beside the chat, behind ``workspace_sidebar_v2``.

In the panes view, a shell opened in a sidebar tab can leave the sidebar for a pane of the
session's split: from Move out of sidebar in its tab menu, or by dragging its tab out of the strip
onto the panes, which previews the spot it takes. The tab then leaves the strip. The session,
flag and page setup are the panes view's own (``test_panes_view.py``). A Files tab shown as a
pane names its file once, in the pane's title row. The previews here are
checked only to sit over the pane or chat they split; their exact areas, and the other tab
kinds and edge cases, are in the component tests (``WorkspaceTabsPanel``, ``paneMove``).
"""

from __future__ import annotations

import re

import httpx
from playwright.sync_api import Locator, Page, expect

from tests.e2e_ui.conftest import open_right_rail
from tests.e2e_ui.shells import test_panes_view as panes_view
from tests.e2e_ui.shells.test_panes_view import (
    _AGENT_PANE,
    _TWO_FRAMES,
    _capture,
    _capture_both_schemes,
    _connected,
    _main_panes,
    _open,
    _select_view,
    _split_from,
)

# The panes view's terminal-first session, bound to the runner.
panes_session = panes_view.panes_session


def _open_sidebar_shell(page: Page) -> tuple[Locator, Locator]:
    """Open a shell in a new sidebar tab; return the sidebar and the shell's strip tab."""
    open_right_rail(page)
    sidebar = page.get_by_role("complementary", name="Workspace")
    expect(sidebar.get_by_role("group", name="Workspace history")).to_be_visible(timeout=60_000)
    sidebar.get_by_role("button", name="New tab", exact=True).click()
    sidebar.get_by_role("option", name=re.compile(r"^Terminal", re.IGNORECASE)).click()
    _connected(sidebar.get_by_test_id("terminal-view").last)
    tab = sidebar.get_by_role("tab", name=re.compile(r"^zsh"))
    expect(tab).to_have_count(1, timeout=30_000)
    return sidebar, tab


def _sidebar_shell_id(sidebar: Locator) -> str:
    """The runner's id for the shell the sidebar shows, to find it again once it's a pane."""
    shell_id = sidebar.get_by_test_id("terminal-view").last.get_attribute("data-terminal-id")
    assert shell_id, "the sidebar's shell has no terminal id"
    return shell_id


def _box(locator: Locator) -> dict[str, float]:
    box = locator.bounding_box()
    assert box is not None
    return box


def _drag_tab_over(page: Page, tab: Locator, x: float, y: float) -> None:
    """Press a strip tab, pull it out along the strip, and hold it over `x`, `y`."""
    box = _box(tab)
    page.mouse.move(box["x"] + 12, box["y"] + box["height"] / 2)
    page.mouse.down()
    page.mouse.move(box["x"] + 40, box["y"] + box["height"] / 2, steps=4)
    page.mouse.move(x, y, steps=12)


def _inside(inner: dict[str, float], outer: dict[str, float]) -> bool:
    return (
        inner["x"] >= outer["x"] - 1
        and inner["y"] >= outer["y"] - 1
        and inner["x"] + inner["width"] <= outer["x"] + outer["width"] + 1
        and inner["y"] + inner["height"] <= outer["y"] + outer["height"] + 1
    )


def test_a_sidebar_shell_opens_as_a_pane_from_its_tab_menu(
    page: Page, panes_session: tuple[str, str]
) -> None:
    """A sidebar shell's tab menu offers Move out of sidebar, which opens the same shell beside the
    agent's terminal and takes its tab out of the strip, without dragging."""
    base_url, session_id = panes_session
    _open(page, base_url, session_id, floating=True)
    _select_view(page, "terminal")
    panes = _main_panes(page)
    _connected(panes.locator(_AGENT_PANE).get_by_test_id("terminal-view"))
    sidebar, tab = _open_sidebar_shell(page)
    panes_before = panes.get_by_test_id("terminal-view").count()
    shell_id = _sidebar_shell_id(sidebar)

    tab.click(button="right")
    page.get_by_role("menuitem", name="Move out of sidebar").click()

    shell_pane = panes.locator(f"[data-terminal-pane]:not({_AGENT_PANE})")
    expect(shell_pane).to_have_count(1, timeout=30_000)
    expect(panes.get_by_test_id("terminal-view")).to_have_count(panes_before + 1, timeout=30_000)
    pane_view = shell_pane.get_by_test_id("terminal-view")
    _connected(pane_view)
    # The pane runs that same shell, not a new one.
    expect(pane_view).to_have_attribute("data-terminal-id", shell_id)
    expect(sidebar.get_by_role("tab", name=re.compile(r"^zsh"))).to_have_count(0)


def test_a_shell_pane_dragged_onto_the_sidebar_rings_it_and_goes_back_there(
    page: Page, panes_session: tuple[str, str]
) -> None:
    """A sidebar shell opened as a pane, dragged by its row over the workspace sidebar, rings the
    sidebar as the spot it would go; the ring clears off it, and the drop makes it a tab again."""
    base_url, session_id = panes_session
    _open(page, base_url, session_id, floating=True)
    _select_view(page, "terminal")
    panes = _main_panes(page)
    _connected(panes.locator(_AGENT_PANE).get_by_test_id("terminal-view"))
    sidebar, tab = _open_sidebar_shell(page)
    shell_id = _sidebar_shell_id(sidebar)
    tab.click(button="right")
    page.get_by_role("menuitem", name="Move out of sidebar").click()
    shell_pane = panes.locator(f"[data-terminal-pane]:not({_AGENT_PANE})")
    expect(shell_pane).to_have_count(1, timeout=30_000)
    _connected(shell_pane.get_by_test_id("terminal-view"))
    expect(sidebar.get_by_role("tab", name=re.compile(r"^zsh"))).to_have_count(0)

    row = _box(shell_pane.locator("[data-pane-strip]"))
    page.mouse.move(row["x"] + 10, row["y"] + row["height"] / 2)
    page.mouse.down()
    page.mouse.move(row["x"] + 40, row["y"] + row["height"] / 2, steps=4)
    rail = _box(sidebar)
    page.mouse.move(rail["x"] + rail["width"] / 2, rail["y"] + rail["height"] / 2, steps=12)
    expect(sidebar).to_have_attribute("data-app-pane-drop-target", "")
    _capture(page, "pane-drop-over-sidebar")
    expect(sidebar).not_to_have_css("box-shadow", "none")
    # Back over the panes, the sidebar is no longer the drop's spot.
    panes_box = _box(panes)
    page.mouse.move(panes_box["x"] + 20, panes_box["y"] + panes_box["height"] / 2, steps=8)
    expect(sidebar).not_to_have_attribute("data-app-pane-drop-target", "")
    expect(sidebar).to_have_css("box-shadow", "none")
    page.mouse.move(rail["x"] + rail["width"] / 2, rail["y"] + rail["height"] / 2, steps=8)
    expect(sidebar).not_to_have_css("box-shadow", "none")

    page.mouse.up()
    expect(sidebar).to_have_css("box-shadow", "none")
    expect(shell_pane).to_have_count(0, timeout=30_000)
    expect(sidebar.get_by_role("tab", name=re.compile(r"^zsh"))).to_have_count(1)
    expect(
        sidebar.locator(f'[data-testid="terminal-view"][data-terminal-id="{shell_id}"]')
    ).to_have_count(1, timeout=30_000)


def test_a_sidebar_shell_dragged_over_a_split_previews_once_in_the_main_column(
    page: Page, panes_session: tuple[str, str]
) -> None:
    """Dragging a sidebar shell's tab over the main column's split previews its spot once, in the
    main column only, though the sidebar shows that shell meanwhile; the drop opens it there."""
    base_url, session_id = panes_session
    _open(page, base_url, session_id, floating=True)
    _select_view(page, "terminal")
    panes = _main_panes(page)
    agent = _connected(panes.locator(_AGENT_PANE).get_by_test_id("terminal-view"))
    _split_from(page, panes, agent)
    _select_view(page, "chat")
    expect(panes.locator("[data-chat-pane-body]")).to_be_visible(timeout=30_000)
    sidebar, tab = _open_sidebar_shell(page)
    shell_id = _sidebar_shell_id(sidebar)

    panes_before = panes.get_by_test_id("terminal-view").count()
    main_shell = panes.locator(f"[data-terminal-pane]:not({_AGENT_PANE})").first
    target = _box(main_shell)
    _drag_tab_over(
        page, tab, target["x"] + target["width"] / 2, target["y"] + target["height"] * 0.8
    )
    previews = page.locator("[data-pane-drop]")
    expect(previews.first).to_be_visible()
    # Where each preview draws, so a failure names the surface that drew one too many.
    where = previews.evaluate_all(
        "els => els.map(el => el.closest('aside') ? 'workspace sidebar' : 'main column')"
    )
    assert where == ["main column"], where
    _capture(page, "tab-drop-over-split")
    preview = _box(previews.first)
    assert _inside(preview, target), (preview, target)

    page.mouse.up()
    expect(previews).to_have_count(0)
    expect(panes.get_by_test_id("terminal-view")).to_have_count(panes_before + 1, timeout=30_000)
    # The dragged shell itself now runs in a pane, and left the strip for it.
    _connected(panes.locator(f'[data-testid="terminal-view"][data-terminal-id="{shell_id}"]'))
    expect(sidebar.get_by_role("tab", name=re.compile(r"^zsh"))).to_have_count(0)


def test_a_sidebar_shell_dragged_over_a_lone_chat_previews_and_opens_beside_it(
    page: Page, panes_session: tuple[str, str]
) -> None:
    """With only the chat in the main column, a sidebar shell's tab dragged over it previews its
    spot, and the drop opens it beside the chat."""
    base_url, session_id = panes_session
    _open(page, base_url, session_id, floating=True)
    # The agent's terminal is up, so the chat can become its pane.
    _select_view(page, "terminal")
    _connected(_main_panes(page).locator(_AGENT_PANE).get_by_test_id("terminal-view"))
    _select_view(page, "chat")
    composer = page.get_by_placeholder("Send a message…")
    expect(composer).to_be_visible(timeout=30_000)
    sidebar, tab = _open_sidebar_shell(page)
    shell_id = _sidebar_shell_id(sidebar)

    chat = _box(page.locator("[data-main-view] > main[data-session-id]").first)
    _drag_tab_over(page, tab, chat["x"] + chat["width"] * 0.85, chat["y"] + chat["height"] / 2)
    preview = page.locator("[data-pane-drop]")
    expect(preview).to_have_count(1)
    expect(preview).to_be_visible()
    assert _inside(_box(preview), chat), (_box(preview), chat)
    _capture(page, "tab-drop-over-lone-chat")

    page.mouse.up()
    panes = _main_panes(page)
    expect(panes.locator("[data-chat-pane-body]")).to_be_visible(timeout=30_000)
    # The shell's pane beside the chat's, and its tab out of the strip.
    shell_pane = panes.locator(f"[data-terminal-pane]:not({_AGENT_PANE})")
    expect(shell_pane).to_have_count(1, timeout=30_000)
    # That pane runs the dragged shell itself.
    expect(shell_pane.get_by_test_id("terminal-view")).to_have_attribute(
        "data-terminal-id", shell_id
    )
    expect(sidebar.get_by_role("tab", name=re.compile(r"^zsh"))).to_have_count(0)


# A stand-in for the desktop shell's embedded browser. The real page is a native view the shell
# paints over the window at the bounds the web app reports, so this one paints a box there while
# a view is attached and not suppressed.
_NATIVE_BROWSER_STAND_IN = """
(() => {
  const view = { active: null, bounds: {}, suppressed: false };
  window.__nativeBrowserView = view;
  const paint = () => {
    let box = document.getElementById("native-browser-view");
    const bounds = view.active !== null ? view.bounds[view.active] : undefined;
    if (!bounds || view.suppressed) {
      box?.remove();
      return;
    }
    if (!box) {
      box = document.createElement("div");
      box.id = "native-browser-view";
      box.textContent = "Native browser view";
      box.style.cssText =
        "position:fixed;z-index:2147483647;pointer-events:none;display:flex;" +
        "align-items:center;justify-content:center;background:#e8f0fe;color:#1a3d8f;" +
        "font:600 18px system-ui;border:2px solid #1a3d8f;box-sizing:border-box";
      document.documentElement.appendChild(box);
    }
    Object.assign(box.style, {
      left: `${bounds.x}px`,
      top: `${bounds.y}px`,
      width: `${bounds.width}px`,
      height: `${bounds.height}px`,
    });
  };
  const unsubscribe = () => () => {};
  window.omnigentDesktop = {
    kind: "electron",
    setBadgeCount() {},
    notify: () => Promise.resolve(false),
    onNotificationActivated: unsubscribe,
    getServerPicker: () => Promise.resolve(null),
    switchServer: () => Promise.resolve(),
    openServerSetup() {},
    browserOpenOrNavigate: () => Promise.resolve({ ok: true }),
    browserHasView: () => Promise.resolve({ exists: true, url: "https://example.com/" }),
    browserSetActive(viewId) {
      view.active = viewId;
      paint();
      return Promise.resolve({ ok: true });
    },
    browserResize(viewId, bounds) {
      view.bounds[viewId] = bounds;
      paint();
      return Promise.resolve({ ok: true });
    },
    browserSetSuppressed(suppressed) {
      view.suppressed = suppressed;
      paint();
      return Promise.resolve({ ok: true });
    },
    onBrowserViewCreated: unsubscribe,
    onBrowserHostActiveChanged: unsubscribe,
    onBrowserViewClosed: unsubscribe,
    onBrowserUrlChanged: unsubscribe,
    onBrowserNavState: unsubscribe,
  };
})();
"""


def test_a_browser_tab_shown_as_a_pane_hides_its_page_while_another_pane_is_maximized(
    page: Page, panes_session: tuple[str, str]
) -> None:
    """A sidebar Browser tab opened as a pane beside the chat shows its page in that pane; with
    the chat's pane maximized, the page leaves the window, and restoring the panes brings it back.
    """
    base_url, session_id = panes_session
    page.add_init_script(_NATIVE_BROWSER_STAND_IN)
    _open(page, base_url, session_id, floating=True)
    _select_view(page, "terminal")
    panes = _main_panes(page)
    _connected(panes.locator(_AGENT_PANE).get_by_test_id("terminal-view"))
    _select_view(page, "chat")
    expect(page.get_by_placeholder("Send a message…")).to_be_visible(timeout=30_000)

    open_right_rail(page)
    sidebar = page.get_by_role("complementary", name="Workspace")
    expect(sidebar.get_by_role("group", name="Workspace history")).to_be_visible(timeout=60_000)
    sidebar.get_by_role("button", name="New tab", exact=True).click()
    sidebar.get_by_role("option", name=re.compile(r"^Browser", re.IGNORECASE)).click()
    tab = sidebar.get_by_role("tab", selected=True)
    tab.click(button="right")
    page.get_by_role("menuitem", name="Move out of sidebar").click()

    browser_pane = panes.locator(f"[data-terminal-pane]:not({_AGENT_PANE})")
    expect(browser_pane).to_have_count(1, timeout=30_000)
    native_view = page.locator("#native-browser-view")
    expect(native_view).to_be_visible(timeout=10_000)
    assert _inside(_box(native_view), _box(browser_pane)), (_box(native_view), _box(browser_pane))
    _capture(page, "browser-pane-beside-chat")

    chat_pane = panes.locator(_AGENT_PANE)
    chat_pane.locator("[data-pane-strip]").hover()
    chat_pane.get_by_test_id("pane-strip-maximize").click()
    expect(chat_pane).to_have_attribute("data-pane-zoomed", "", timeout=10_000)
    expect(browser_pane).to_have_attribute("data-pane-hidden", "")
    page.evaluate(_TWO_FRAMES)
    _capture(page, "chat-pane-maximized")
    expect(native_view).to_have_count(0, timeout=5_000)

    chat_pane.locator("[data-pane-strip]").dblclick(position={"x": 200, "y": 10})
    expect(browser_pane).not_to_have_attribute("data-pane-hidden", "", timeout=10_000)
    expect(native_view).to_be_visible(timeout=10_000)
    assert _inside(_box(native_view), _box(browser_pane)), (_box(native_view), _box(browser_pane))


def test_a_files_tab_shown_as_a_pane_names_its_file_once(
    page: Page, panes_session: tuple[str, str]
) -> None:
    """A Files tab's breadcrumbs end in the file's name in the sidebar; moved out as a pane, the
    pane's title row names the file and the breadcrumbs show only its folders."""
    base_url, session_id = panes_session
    # The session's workspace starts empty; the file to show goes in before the page loads.
    httpx.put(
        f"{base_url}/v1/sessions/{session_id}"
        "/resources/environments/default/filesystem/src/answer.ts",
        json={"content": "export const answer = 42;\n", "encoding": "utf-8"},
        timeout=10.0,
    ).raise_for_status()
    page.set_viewport_size({"width": 1440, "height": 900})
    _open(page, base_url, session_id, floating=True)
    _select_view(page, "chat")
    expect(page.get_by_placeholder("Send a message…")).to_be_visible(timeout=30_000)

    open_right_rail(page)
    sidebar = page.get_by_role("complementary", name="Workspace")
    expect(sidebar.get_by_role("group", name="Workspace history")).to_be_visible(timeout=60_000)
    strip = sidebar.get_by_role("tablist", name="Workspace tabs")
    strip.get_by_role("tab", name="Files", exact=True).click()
    sidebar.get_by_role("treeitem", name="src", exact=True).click(timeout=30_000)
    sidebar.get_by_role("treeitem", name="answer.ts", exact=True).click(timeout=30_000)
    path = sidebar.get_by_role("navigation", name="File path")
    expect(path).to_contain_text("answer.ts", timeout=30_000)
    _capture_both_schemes(page, "files-tab-in-sidebar")

    tab = sidebar.get_by_role("tab", selected=True)
    tab.click(button="right")
    page.get_by_role("menuitem", name="Move out of sidebar").click()

    panes = _main_panes(page)
    files_pane = panes.locator(f"[data-terminal-pane]:not({_AGENT_PANE})")
    expect(files_pane).to_have_count(1, timeout=30_000)
    expect(files_pane.locator("[data-pane-strip]")).to_contain_text("answer.ts")
    pane_path = files_pane.get_by_role("navigation", name="File path")
    expect(pane_path).to_contain_text("src", timeout=30_000)
    _capture_both_schemes(page, "files-tab-as-pane")
    expect(pane_path).not_to_contain_text("answer.ts")
    # The file's folder lists its own items, so the file's siblings stay a click away.
    pane_path.get_by_role("button", name="src", exact=True).click()
    folder = page.get_by_role("dialog", name="Browse src")
    expect(folder.get_by_role("treeitem", name="answer.ts", exact=True)).to_be_visible(
        timeout=30_000
    )
