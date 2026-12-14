"""E2E: Refresh file shows a file's new contents when it is too large to auto-refresh.

Covers an HTML preview in the classic Workspace panel and a Markdown preview in
the tabs sidebar's Files tab; the page is created after seeding so recordings start
at the first navigation.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests.e2e_ui.conftest import open_right_rail
from tests.e2e_ui.files.test_file_autosave import _cleanup_session_workdir, _seed_file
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
    return f"<!DOCTYPE html>\n<html><body><h1>Build report {version}</h1>\n{rows}</body></html>\n"


def _markdown_notes(version: str) -> str:
    return f"# Release notes {version}\n\n" + _filler("Unchanged paragraph of notes.\n\n")


def _replace_on_disk(base_url: str, session_id: str, path: str, content: str) -> None:
    """Rewrite ``path`` outside the app, as an agent's tool would."""
    listing = httpx.get(
        f"{base_url}/v1/sessions/{session_id}/resources/environments/default/filesystem",
        timeout=10.0,
    )
    listing.raise_for_status()
    disk_path = Path(listing.json()["base"]) / path
    staged = disk_path.with_name(f".{path}.tmp")
    staged.write_text(content)
    os.replace(staged, disk_path)


@pytest.fixture
def refresh_session(seeded_session: tuple[str, str]) -> Iterator[tuple[str, str]]:
    base_url, session_id = seeded_session
    _seed_file(base_url, session_id, "report.html", _html_report("v1"))
    _seed_file(base_url, session_id, "notes.md", _markdown_notes("v1"))
    try:
        yield base_url, session_id
    finally:
        _cleanup_session_workdir(session_id)


@pytest.mark.browser_context_args(viewport=_VIEWPORT, record_video_size=_VIEWPORT)
def test_refresh_reloads_a_large_html_preview(
    request: pytest.FixtureRequest, refresh_session: tuple[str, str]
) -> None:
    """The Workspace panel's HTML preview shows the rewritten report after Refresh file."""
    base_url, session_id = refresh_session
    page: Page = request.getfixturevalue("page")
    page.goto(f"{base_url}/c/{session_id}?file=report.html")
    viewer = page.locator('[data-testid="file-viewer"]:visible')
    preview = viewer.frame_locator('iframe[title="HTML preview"]')
    expect(preview.get_by_role("heading", name="Build report v1")).to_be_visible(timeout=30_000)

    _replace_on_disk(base_url, session_id, "report.html", _html_report("v2"))
    page.wait_for_timeout(_STALE_WAIT_MS)
    expect(preview.get_by_role("heading", name="Build report v1")).to_be_visible()

    viewer.get_by_role("button", name="Refresh file").click()
    expect(preview.get_by_role("heading", name="Build report v2")).to_be_visible(timeout=15_000)
    expect(viewer.get_by_role("button", name="Refresh file")).to_be_enabled()
    page.wait_for_timeout(1_500)


@pytest.mark.browser_context_args(viewport=_VIEWPORT, record_video_size=_VIEWPORT)
def test_refresh_updates_a_large_markdown_preview_in_the_tabs_sidebar(
    request: pytest.FixtureRequest, refresh_session: tuple[str, str]
) -> None:
    """A Files tab's Markdown preview shows the rewritten file after Refresh file."""
    base_url, session_id = refresh_session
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

    _replace_on_disk(base_url, session_id, "notes.md", _markdown_notes("v2"))
    page.wait_for_timeout(_STALE_WAIT_MS)
    expect(viewer.get_by_role("heading", name="Release notes v1")).to_be_visible()

    viewer.get_by_role("button", name="Refresh file").click()
    expect(viewer.get_by_role("heading", name="Release notes v2")).to_be_visible(timeout=15_000)
    expect(viewer.get_by_role("heading", name="Release notes v1")).to_have_count(0)
    page.wait_for_timeout(1_500)
