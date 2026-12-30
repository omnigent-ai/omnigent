"""E2E: the tabs sidebar's Files tree resizes beside a file, and shows or hides.

The Diffs review's tree, docked at its right, keeps its share in full screen the same way.

With ``workspace_sidebar_v2`` on, the docked tree's edge drags or steps with the arrow
keys, keeps its width across a reload, and returns to its default on a double-click.
⇧⌘E (Ctrl+Shift+E elsewhere), ⌘K's Show Files tree / Hide Files tree and the toolbar
toggle all run the same toggle; on a narrow page they open the tree's popover. Seeded via
the filesystem PUT endpoint (no agent run); the width rules are in the unit tests
(``useRememberedPaneWidth``).

With no file open, the tree always shows, with no toggle, and Go to file shows beside it
only on a page wide enough to dock it.

On a real host's repository, the trees follow the rail: a 1280px window's default rail is too
narrow to dock the Files tree, a wider rail docks it, both trees widen with the rail at the
same share, and hiding the tree leaves the toolbar in place.
"""

from __future__ import annotations

import re
from collections.abc import Iterator

import pytest
from playwright.sync_api import Locator, Page, expect

from tests._helpers.polling import poll_until
from tests.e2e_ui.files._files_page import (
    is_mac,
    open_workspace,
    run_palette,
    seeded_workspace,
    set_rail_width,
)
from tests.e2e_ui.sessions.test_workspace_sidebar_v2 import (
    _open_app,
    git_session,  # noqa: F401 — shared real-host fixture
)

_HANDLE = "Resize the file tree"


@pytest.fixture
def readme_session(seeded_session: tuple[str, str]) -> Iterator[tuple[str, str]]:
    with seeded_workspace(seeded_session, {"README.md": "readme-sentinel\n"}) as session:
        yield session


def _toggle_tree_chord(page: Page) -> str:
    return "Meta+Shift+e" if is_mac(page) else "Control+Shift+e"


def _open_readme(page: Page, sidebar: Locator, *, full_screen: bool) -> Locator:
    """Opens README.md from the Files tab's tree and returns its page."""
    _open_app(page, sidebar, "Files")
    if full_screen:
        page.get_by_role("button", name="Full screen", exact=True).click()
    sidebar.get_by_role("treeitem", name="README.md", exact=True).click(timeout=30_000)
    place = sidebar.locator('[data-testid="workspace-files-place"]:visible')
    expect(place.get_by_text("readme-sentinel")).to_be_visible(timeout=30_000)
    return place


def _width(handle: Locator) -> int:
    return int(handle.get_attribute("aria-valuenow") or 0)


def test_the_docked_tree_resizes_and_keeps_its_width(
    page: Page, readme_session: tuple[str, str]
) -> None:
    base_url, session_id = readme_session
    sidebar = open_workspace(page, base_url, session_id)
    _open_readme(page, sidebar, full_screen=True)
    handle = page.get_by_role("separator", name=_HANDLE)
    expect(handle).to_be_visible(timeout=30_000)
    default = _width(handle)
    assert default > 0

    # The tree docks at the right: drag its left edge 80px narrower; the width saves once the
    # drag ends.
    box = handle.bounding_box()
    assert box is not None
    start_x, middle_y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    page.mouse.move(start_x, middle_y)
    page.mouse.down()
    page.mouse.move(start_x + 40, middle_y, steps=4)
    page.mouse.move(start_x + 80, middle_y, steps=4)
    page.mouse.up()
    expect(handle).not_to_have_attribute("aria-valuenow", str(default))
    dragged = _width(handle)
    assert abs(dragged - (default - 80)) <= 5, (dragged, default)

    # The arrow keys step it from the keyboard.
    handle.focus()
    page.keyboard.press("ArrowRight")
    stepped = str(dragged - 16)
    expect(handle).to_have_attribute("aria-valuenow", stepped)

    # A reload keeps the width.
    page.reload()
    sidebar.get_by_role("button", name="Full screen", exact=True).click()
    handle = page.get_by_role("separator", name=_HANDLE)
    expect(handle).to_have_attribute("aria-valuenow", stepped, timeout=60_000)

    # A double-click returns it to the default.
    handle.dblclick()
    expect(handle).to_have_attribute("aria-valuenow", str(default))


def _box_width(locator: Locator) -> float:
    box = locator.bounding_box()
    assert box is not None
    return box["width"]


def _share(tree: Locator, page_locator: Locator) -> float:
    return _box_width(tree) / _box_width(page_locator)


def test_the_tree_keeps_its_share_in_full_screen(
    page: Page, readme_session: tuple[str, str]
) -> None:
    """Full screen widens the docked tree in proportion; a share chosen there stays after."""
    base_url, session_id = readme_session
    sidebar = open_workspace(page, base_url, session_id)
    page.set_viewport_size({"width": 1920, "height": 1000})
    place = _open_readme(page, sidebar, full_screen=False)
    set_rail_width(page, sidebar, 820)
    handle = page.get_by_role("separator", name=_HANDLE)
    expect(handle).to_have_count(1, timeout=10_000)
    tree = handle.locator("xpath=..")
    docked_page = _box_width(place)
    docked_share = _box_width(tree) / docked_page

    sidebar.get_by_role("button", name="Full screen", exact=True).click()
    # The conversations sidebar slides away too; wait until the page starts at the window's edge.
    poll_until(
        lambda: (place.bounding_box() or {"x": 1920})["x"] < 5, timeout_s=10, interval_s=0.1
    )
    poll_until(
        lambda: abs(_box_width(tree) / _box_width(place) - docked_share) < 0.01,
        timeout_s=10,
        interval_s=0.1,
    )

    # Start the drag only after the full-screen transition settles.
    previous_box: dict[str, float] | None = None

    def handle_is_stable() -> bool:
        nonlocal previous_box
        current_box = handle.bounding_box()
        stable = current_box is not None and current_box == previous_box
        previous_box = current_box
        return stable

    poll_until(handle_is_stable, timeout_s=10, interval_s=0.1)

    # A wider tree dragged in full screen is kept as its share of the page.
    box = handle.bounding_box()
    assert box is not None
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + 200)
    page.mouse.down()
    page.mouse.move(box["x"] - 200, box["y"] + 200, steps=8)
    page.mouse.up()
    chosen_share = _box_width(tree) / _box_width(place)
    assert chosen_share > docked_share + 0.05, (chosen_share, docked_share)
    page.get_by_role("button", name="Exit full screen", exact=True).click()
    poll_until(lambda: _box_width(place) < docked_page + 5, timeout_s=10, interval_s=0.1)
    poll_until(
        lambda: abs(_box_width(tree) / _box_width(place) - chosen_share) < 0.01,
        timeout_s=10,
        interval_s=0.1,
    )


def test_the_diffs_tree_keeps_its_share_in_full_screen(
    page: Page,
    git_session: tuple[str, str],  # noqa: F811 — pytest injects the imported fixture
) -> None:
    """One drag of the rail's edge widens the Diffs tree with the review, at the same share; a
    tree widened from its left edge keeps that share in full screen, past 360px."""
    base_url, session_id = git_session
    sidebar = open_workspace(page, base_url, session_id)
    page.set_viewport_size({"width": 1920, "height": 1000})
    _open_app(page, sidebar, "Diffs")
    expect(sidebar.get_by_role("button", name="Copy path feature_last.txt")).to_be_visible(
        timeout=30_000
    )
    review = sidebar.locator('[data-testid="diff-review"]:visible').first
    tree = sidebar.locator("[data-diff-review-tree-column]:visible").first
    set_rail_width(page, sidebar, 780)
    expect(tree).to_be_visible(timeout=10_000)
    narrow_tree, narrow_share = _box_width(tree), _share(tree, review)
    set_rail_width(page, sidebar, 1000)
    poll_until(lambda: _box_width(tree) > narrow_tree + 50, timeout_s=10, interval_s=0.1)
    poll_until(
        lambda: abs(_share(tree, review) - narrow_share) < 0.01, timeout_s=10, interval_s=0.1
    )

    set_rail_width(page, sidebar, 820)
    edge = sidebar.get_by_role("separator", name="Resize changed files")
    expect(edge).to_have_count(1, timeout=10_000)
    # The tree docks at the review's right, so its left edge widens it leftward.
    edge.focus()
    for _ in range(3):
        page.keyboard.press("ArrowLeft")
    docked_review = _box_width(review)
    chosen_share = _box_width(tree) / docked_review

    def keeps_share() -> bool:
        return abs(_box_width(tree) / _box_width(review) - chosen_share) < 0.01

    sidebar.get_by_role("button", name="Full screen", exact=True).click()
    poll_until(lambda: _box_width(review) > docked_review + 600, timeout_s=10, interval_s=0.1)
    poll_until(keeps_share, timeout_s=10, interval_s=0.1)
    assert _box_width(tree) > 360, _box_width(tree)

    page.get_by_role("button", name="Exit full screen", exact=True).click()
    poll_until(lambda: _box_width(review) < docked_review + 5, timeout_s=10, interval_s=0.1)
    poll_until(keeps_share, timeout_s=10, interval_s=0.1)


def test_the_tree_shows_and_hides_from_the_chord_the_palette_and_the_toolbar(
    page: Page, readme_session: tuple[str, str]
) -> None:
    base_url, session_id = readme_session
    sidebar = open_workspace(page, base_url, session_id)
    place = _open_readme(page, sidebar, full_screen=True)
    header = place.get_by_test_id("files-page-tree-header")
    expect(header).to_be_visible(timeout=30_000)

    page.keyboard.press(_toggle_tree_chord(page))
    expect(header).to_have_count(0)
    expect(place.get_by_role("button", name="Show Files tree")).to_be_visible()
    run_palette(page, "Show Files tree")
    expect(header).to_be_visible()
    place.get_by_role("button", name="Hide Files tree").click()
    expect(header).to_have_count(0)
    run_palette(page, "Show Files tree")
    expect(header).to_be_visible()


def test_with_no_file_open_the_tree_always_shows_and_go_to_file_only_beside_it(
    page: Page, readme_session: tuple[str, str]
) -> None:
    """An empty Files tab has one toolbar, the tree's, and no toggle; Go to file needs room."""
    base_url, session_id = readme_session
    sidebar = open_workspace(page, base_url, session_id)
    _open_app(page, sidebar, "Files")
    place = sidebar.locator('[data-testid="workspace-files-place"]:visible')
    header = place.get_by_test_id("files-page-tree-header")
    expect(header).to_be_visible(timeout=30_000)
    expect(place.get_by_role("treeitem", name="README.md", exact=True)).to_be_visible()
    toggles = place.get_by_role("button", name=re.compile(r"^(Show|Hide) Files tree$"))
    # The page's own Go to file, not the tree header's "Go to file in workspace…".
    go_to_file = place.get_by_role("button", name=re.compile(r"^Go to file(?! in workspace)"))

    # Too narrow to dock: the tree is the page, with nothing drawn under it.
    expect(toggles).to_have_count(0)
    expect(place.get_by_text("Open a file", exact=True)).to_have_count(0)
    expect(go_to_file).to_have_count(0)
    # The chord that hides the tree beside a file leaves it here.
    page.keyboard.press(_toggle_tree_chord(page))
    expect(header).to_be_visible()

    # Wide enough to dock: the tree sits beside Go to file, still with no toggle.
    page.get_by_role("button", name="Full screen", exact=True).click()
    expect(go_to_file).to_be_visible()
    expect(toggles).to_have_count(0)
    tree_box, button_box = header.bounding_box(), go_to_file.bounding_box()
    assert tree_box is not None and button_box is not None
    assert button_box["x"] + button_box["width"] <= tree_box["x"]

    # A file brings back its toolbar and the toggle.
    place.get_by_role("treeitem", name="README.md", exact=True).click()
    expect(place.get_by_text("readme-sentinel")).to_be_visible(timeout=30_000)
    expect(place.get_by_role("button", name="Hide Files tree")).to_be_visible()


def test_a_narrow_page_opens_the_tree_popover_from_the_chord(
    page: Page, readme_session: tuple[str, str]
) -> None:
    base_url, session_id = readme_session
    sidebar = open_workspace(page, base_url, session_id)
    _open_readme(page, sidebar, full_screen=False)
    popover = page.get_by_role("dialog", name="Workspace files")
    expect(popover).to_have_count(0)

    page.keyboard.press(_toggle_tree_chord(page))
    expect(popover).to_be_visible()
    expect(popover.get_by_test_id("files-page-tree-header")).to_be_visible()
    expect(page.get_by_role("separator", name=_HANDLE)).to_have_count(0)

    page.keyboard.press(_toggle_tree_chord(page))
    expect(popover).to_have_count(0)
    run_palette(page, "Show Files tree")
    expect(popover).to_be_visible()


# --- The trees as the rail's width changes, on a real host's repository ---------------------


def _open_base_file(page: Page, sidebar: Locator) -> Locator:
    """Opens the repository's ``base.txt`` from the Files tab's tree and returns its page."""
    _open_app(page, sidebar, "Files")
    sidebar.get_by_role("treeitem", name="base.txt", exact=True).click(timeout=30_000)
    place = sidebar.locator('[data-testid="workspace-files-place"]:visible')
    expect(place.get_by_text("Add the base")).to_be_visible(timeout=30_000)
    return place


def test_the_default_layout_docks_no_files_tree_until_the_rail_is_widened(
    page: Page,
    git_session: tuple[str, str],  # noqa: F811 — pytest injects the imported fixture
) -> None:
    """In a 1280px window the default rail is too narrow to dock the tree beside a file, so it
    opens as a popover; a wider rail docks it."""
    base_url, session_id = git_session
    sidebar = open_workspace(page, base_url, session_id, viewport={"width": 1280, "height": 860})
    place = _open_base_file(page, sidebar)
    handle = page.get_by_role("separator", name=_HANDLE)
    expect(handle).to_have_count(0)
    # The toolbar's toggle opens the tree as a popover beside the file.
    place.get_by_role("button", name="Show Files tree").click()
    popover = page.get_by_role("dialog", name="Workspace files")
    expect(popover).to_be_visible(timeout=10_000)
    page.keyboard.press("Escape")
    expect(popover).to_have_count(0)

    page.set_viewport_size({"width": 1920, "height": 1000})
    set_rail_width(page, sidebar, 820)
    expect(handle).to_have_count(1, timeout=10_000)
    expect(place.get_by_test_id("files-page-tree-header")).to_be_visible()


def test_the_files_tree_widens_with_the_rail_and_keeps_its_share(
    page: Page,
    git_session: tuple[str, str],  # noqa: F811 — pytest injects the imported fixture
) -> None:
    """One drag of the rail's edge widens the docked Files tree with the page it's in."""
    base_url, session_id = git_session
    sidebar = open_workspace(page, base_url, session_id, viewport={"width": 1920, "height": 1000})
    place = _open_base_file(page, sidebar)
    set_rail_width(page, sidebar, 780)
    handle = page.get_by_role("separator", name=_HANDLE)
    expect(handle).to_have_count(1, timeout=10_000)
    tree = handle.locator("xpath=..")
    narrow_tree, narrow_share = _box_width(tree), _share(tree, place)

    set_rail_width(page, sidebar, 1000)
    poll_until(lambda: _box_width(tree) > narrow_tree + 50, timeout_s=10, interval_s=0.1)
    poll_until(
        lambda: abs(_share(tree, place) - narrow_share) < 0.01, timeout_s=10, interval_s=0.1
    )


def test_hiding_and_showing_the_tree_leaves_the_toolbar_in_place(
    page: Page,
    git_session: tuple[str, str],  # noqa: F811 — pytest injects the imported fixture
) -> None:
    """The toolbar's tree toggle and the file's actions stay where they were as the docked
    tree hides and shows."""
    base_url, session_id = git_session
    sidebar = open_workspace(page, base_url, session_id, viewport={"width": 1920, "height": 1000})
    place = _open_base_file(page, sidebar)
    set_rail_width(page, sidebar, 820)
    header = place.get_by_test_id("files-page-tree-header")
    expect(header).to_be_visible(timeout=10_000)
    actions = place.get_by_role("button", name="File actions")

    def edges() -> tuple[int, int]:
        toggle = place.get_by_role("button", name=re.compile(r"^(Hide|Show) Files tree$"))
        toggle_box, actions_box = toggle.bounding_box(), actions.bounding_box()
        assert toggle_box is not None and actions_box is not None
        return (round(toggle_box["x"]), round(actions_box["x"] + actions_box["width"]))

    before = edges()
    place.get_by_role("button", name="Hide Files tree").click()
    expect(header).to_have_count(0)
    assert edges() == before
    place.get_by_role("button", name="Show Files tree").click()
    expect(header).to_be_visible()
    assert edges() == before
