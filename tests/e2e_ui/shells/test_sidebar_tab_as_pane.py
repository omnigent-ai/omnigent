"""E2E: a workspace sidebar tab shown as a pane beside the chat, behind ``workspace_sidebar_v2``.

In the panes view, a shell opened in a sidebar tab can leave the sidebar for a pane of the
session's split: from Open as Pane in its tab menu, or by dragging its tab out of the strip
onto the panes, which previews the spot it takes. The tab then leaves the strip. The session,
flag and page setup are the panes view's own (``test_panes_view.py``). The previews here are
checked only to sit over the pane or chat they split; their exact areas, and the other tab
kinds and edge cases, are in the component tests (``WorkspaceTabsPanel``, ``paneMove``).
"""

from __future__ import annotations

import re

from playwright.sync_api import Locator, Page, expect

from tests.e2e_ui.conftest import open_right_rail
from tests.e2e_ui.shells import test_panes_view as panes_view
from tests.e2e_ui.shells.test_panes_view import (
    _AGENT_PANE,
    _capture,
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
    """A sidebar shell's tab menu offers Open as Pane, which opens the same shell beside the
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
    page.get_by_role("menuitem", name="Open as Pane").click()

    shell_pane = panes.locator(f"[data-terminal-pane]:not({_AGENT_PANE})")
    expect(shell_pane).to_have_count(1, timeout=30_000)
    expect(panes.get_by_test_id("terminal-view")).to_have_count(panes_before + 1, timeout=30_000)
    pane_view = shell_pane.get_by_test_id("terminal-view")
    _connected(pane_view)
    # The pane runs that same shell, not a new one.
    expect(pane_view).to_have_attribute("data-terminal-id", shell_id)
    expect(sidebar.get_by_role("tab", name=re.compile(r"^zsh"))).to_have_count(0)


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
