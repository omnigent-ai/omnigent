"""E2E: Refresh file shows a file's new contents when it is too large to auto-refresh.

Covers an HTML preview in the classic Workspace panel and a Markdown preview in
the tabs sidebar's Files tab; the page is created after seeding so recordings start
at the first navigation.
"""

from __future__ import annotations

import re
from collections.abc import Iterator

import pytest
from playwright.sync_api import Page, expect

from tests.e2e_ui.conftest import open_right_rail
from tests.e2e_ui.files.test_file_autosave import (
    _cleanup_session_workdir,
    _disk_path,
    _replace_on_disk,
    _seed_file,
)
from tests.e2e_ui.sessions.test_workspace_sidebar_v2 import _open_app, _set_flag

# Above the viewer's 256 KiB poll cap and below the 1 MiB large-Markdown source cutoff.
_FILLER_BYTES = 300 * 1024
# Longer than the two-second poll, so a small file would already have refreshed.
_STALE_WAIT_MS = 5_000
_VIEWPORT = {"width": 1440, "height": 900}


def _filler(line: str) -> str:
    return line * (_FILLER_BYTES // len(line) + 1)


def _html_report(version: str) -> str:
    rows = _filler("<p>Daily totals row, unchanged between runs.</p>\n")
    # A fresh value on every load shows whether the page's scripts ran again.
    load_marker = (
        '<p>Load <span id="load-id"></span></p>'
        '<script>document.getElementById("load-id").textContent = Math.random();</script>'
    )
    return (
        f"<!DOCTYPE html>\n<html><body><h1>Build report {version}</h1>\n{load_marker}\n"
        f"{rows}</body></html>\n"
    )


def _markdown_notes(version: str) -> str:
    return f"# Release notes {version}\n\n" + _filler("Unchanged paragraph of notes.\n\n")


@pytest.fixture
def refresh_session(seeded_session: tuple[str, str]) -> Iterator[tuple[str, str]]:
    base_url, session_id = seeded_session
    try:
        yield base_url, session_id
    finally:
        _cleanup_session_workdir(session_id)


@pytest.mark.browser_context_args(viewport=_VIEWPORT, record_video_size=_VIEWPORT)
def test_refresh_reloads_a_large_html_preview(
    request: pytest.FixtureRequest, refresh_session: tuple[str, str]
) -> None:
    """The Workspace panel's HTML preview shows the rewritten report after Refresh file,
    and a Refresh of the unchanged report re-runs its scripts."""
    base_url, session_id = refresh_session
    _seed_file(base_url, session_id, "report.html", _html_report("v1"))
    page: Page = request.getfixturevalue("page")
    page.goto(f"{base_url}/c/{session_id}?file=report.html")
    viewer = page.locator('[data-testid="file-viewer"]:visible')
    preview = viewer.frame_locator('iframe[title="HTML preview"]')
    expect(preview.get_by_role("heading", name="Build report v1")).to_be_visible(timeout=30_000)

    _replace_on_disk(_disk_path(base_url, session_id, "report.html"), _html_report("v2"))
    page.wait_for_timeout(_STALE_WAIT_MS)
    expect(preview.get_by_role("heading", name="Build report v1")).to_be_visible()

    refresh = viewer.get_by_role("button", name="Refresh file")
    refresh.click()
    expect(preview.get_by_role("heading", name="Build report v2")).to_be_visible(timeout=15_000)
    expect(refresh).to_be_enabled()

    load_id = preview.locator("#load-id")
    expect(load_id).not_to_be_empty()
    first_load = load_id.inner_text()
    refresh.click()
    # Only a reloaded frame shows a new, nonempty value.
    reloaded = re.compile(rf"^(?!{re.escape(first_load)}$)0\.\d+")
    expect(load_id).to_have_text(reloaded, timeout=15_000)
    expect(preview.get_by_role("heading", name="Build report v2")).to_be_visible()


def test_refresh_updates_a_large_markdown_preview_in_the_tabs_sidebar(
    request: pytest.FixtureRequest, refresh_session: tuple[str, str]
) -> None:
    """A Files tab's Markdown preview shows the rewritten file after Refresh file."""
    base_url, session_id = refresh_session
    _seed_file(base_url, session_id, "notes.md", _markdown_notes("v1"))
    page: Page = request.getfixturevalue("page")
    _set_flag(page, True)
    page.goto(f"{base_url}/c/{session_id}")
    open_right_rail(page)
    sidebar = page.get_by_role("complementary", name="Workspace")
    expect(sidebar.get_by_role("group", name="Workspace history")).to_be_visible(timeout=60_000)
    _open_app(page, sidebar, "Files")
    file_row = sidebar.get_by_role("treeitem", name=re.compile(r"notes\.md"))
    expect(file_row).to_be_visible(timeout=30_000)
    file_row.click()
    viewer = sidebar.locator('[data-testid="file-viewer"]:visible')
    expect(viewer.get_by_role("heading", name="Release notes v1")).to_be_visible(timeout=30_000)

    _replace_on_disk(_disk_path(base_url, session_id, "notes.md"), _markdown_notes("v2"))
    page.wait_for_timeout(_STALE_WAIT_MS)
    expect(viewer.get_by_role("heading", name="Release notes v1")).to_be_visible()

    viewer.get_by_role("button", name="Refresh file").click()
    expect(viewer.get_by_role("heading", name="Release notes v2")).to_be_visible(timeout=15_000)
    expect(viewer.get_by_role("heading", name="Release notes v1")).to_have_count(0)
