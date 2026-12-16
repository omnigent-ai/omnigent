"""E2E: with ``files_tree_auto_refresh`` on, the Files tree follows files written
and deleted straight on disk, through the real server, runner and filesystem."""

from __future__ import annotations

import re
import shutil
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import Locator, Page, expect

from tests.e2e_ui._quick_pick_palette import enable_quick_pick_palette, override_ui_flag
from tests.e2e_ui.conftest import open_right_rail

# One 5 s poll, plus a listing round trip and the tree's redraw.
_REFRESHED_WITHIN_MS = 15_000


def _workspace_root(base_url: str, session_id: str) -> Path:
    response = httpx.get(
        f"{base_url}/v1/sessions/{session_id}/resources/environments/default", timeout=30.0
    )
    response.raise_for_status()
    return Path(response.json()["metadata"]["root"])


def _scratch_folder(request: pytest.FixtureRequest, root: Path, name: str) -> Path:
    """A folder in the shared workspace checkout, removed when the test ends."""
    folder = root / name
    folder.mkdir(parents=True, exist_ok=True)
    request.addfinalizer(lambda: shutil.rmtree(folder, ignore_errors=True))
    return folder


def _open_files_tab(page: Page, base_url: str, session_id: str) -> Locator:
    page.goto(f"{base_url}/c/{session_id}")
    open_right_rail(page)
    rail = page.get_by_role("complementary", name="Workspace")
    rail.get_by_role("tab", name=re.compile("^Files")).click()
    return rail


def test_files_tree_follows_files_created_and_deleted_on_disk(
    request: pytest.FixtureRequest,
    seeded_session: tuple[str, str],
) -> None:
    """Root entries and an expanded folder's entries come and go without Refresh."""
    base_url, session_id = seeded_session
    root = _workspace_root(base_url, session_id)
    demo = _scratch_folder(request, root, ".auto-refresh-demo")
    (demo / "notes.md").write_text("written before the tree opened\n")
    request.addfinalizer(lambda: shutil.rmtree(root / ".auto-refresh-new", ignore_errors=True))

    page: Page = request.getfixturevalue("page")
    enable_quick_pick_palette(page, "files_tree_auto_refresh")
    rail = _open_files_tab(page, base_url, session_id)
    folder_row = rail.get_by_role("button", name=".auto-refresh-demo/", exact=True)
    expect(folder_row).to_be_visible(timeout=30_000)
    folder_row.click()
    expect(folder_row).to_have_attribute("aria-expanded", "true")
    notes = rail.get_by_text("notes.md", exact=True)
    expect(notes).to_be_visible()

    # Another process writes into the expanded folder and adds a root entry.
    (demo / "agent-output.txt").write_text("written while the tree was open\n")
    new_root_folder = root / ".auto-refresh-new"
    new_root_folder.mkdir(exist_ok=True)
    (new_root_folder / "report.md").write_text("a new root entry\n")
    expect(rail.get_by_text("agent-output.txt", exact=True)).to_be_visible(
        timeout=_REFRESHED_WITHIN_MS
    )
    expect(rail.get_by_role("button", name=".auto-refresh-new/", exact=True)).to_be_visible(
        timeout=_REFRESHED_WITHIN_MS
    )
    # The expanded folder stays open across refreshes.
    expect(folder_row).to_have_attribute("aria-expanded", "true")

    (demo / "notes.md").unlink()
    expect(notes).to_have_count(0, timeout=_REFRESHED_WITHIN_MS)
    expect(rail.get_by_text("agent-output.txt", exact=True)).to_be_visible()


def test_a_browser_turns_on_files_tree_auto_refresh_from_the_command_palette(
    request: pytest.FixtureRequest,
    seeded_session: tuple[str, str],
) -> None:
    """With the server's flag off, ⌘K's override turns auto-refresh on for this browser."""
    base_url, session_id = seeded_session
    root = _workspace_root(base_url, session_id)
    demo = _scratch_folder(request, root, ".auto-refresh-override")
    (demo / "before.md").write_text("listed when the tree opened\n")
    info = httpx.get(f"{base_url}/v1/info", timeout=30.0)
    info.raise_for_status()
    assert info.json()["features"]["files_tree_auto_refresh"] is False

    page: Page = request.getfixturevalue("page")
    enable_quick_pick_palette(page)
    rail = _open_files_tab(page, base_url, session_id)
    folder_row = rail.get_by_role("button", name=".auto-refresh-override/", exact=True)
    expect(folder_row).to_be_visible(timeout=30_000)

    override_ui_flag(page, "Files tree auto-refresh", "On")

    rail = _open_files_tab(page, base_url, session_id)
    folder_row = rail.get_by_role("button", name=".auto-refresh-override/", exact=True)
    expect(folder_row).to_be_visible(timeout=30_000)
    if folder_row.get_attribute("aria-expanded") != "true":
        folder_row.click()
    expect(rail.get_by_text("before.md", exact=True)).to_be_visible()

    (demo / "after-override.md").write_text("written after the override\n")
    expect(rail.get_by_text("after-override.md", exact=True)).to_be_visible(
        timeout=_REFRESHED_WITHIN_MS
    )
