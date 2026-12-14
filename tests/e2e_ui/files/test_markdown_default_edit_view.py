"""E2E: Markdown opens in the rich editor on every visit, whatever view an earlier file used."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests.e2e_ui.conftest import switch_markdown_view_mode

_FIRST = "first_note.md"
_SECOND = "second_note.md"
_LARGE = "large_note.md"
# Just past the rich editor's 256 KiB limit, so the file opens in Preview.
_LARGE_CONTENT = "# Large note\n\n" + "A paragraph of synthetic prose.\n\n" * 9_000


@pytest.fixture
def seeded_markdown_files(seeded_session: tuple[str, str]) -> Iterator[tuple[str, str]]:
    """Seed two small and one large Markdown file in the session workspace."""
    base_url, session_id = seeded_session
    files = {
        _FIRST: "# First note\n\nSome **synthetic** text.\n",
        _SECOND: "# Second note\n\nOther synthetic text.\n",
        _LARGE: _LARGE_CONTENT,
    }
    urls = {
        name: (
            f"{base_url}/v1/sessions/{session_id}/resources/environments/default/filesystem/{name}"
        )
        for name in files
    }
    for name, content in files.items():
        httpx.put(
            urls[name], json={"content": content, "encoding": "utf-8"}, timeout=10.0
        ).raise_for_status()
    try:
        yield base_url, session_id
    finally:
        for url in urls.values():
            with contextlib.suppress(httpx.HTTPError):
                httpx.delete(url, timeout=10.0).raise_for_status()


@pytest.mark.browser_context_args(viewport={"width": 1280, "height": 720})
def test_markdown_opens_in_editor_after_choosing_source_elsewhere(
    page: Page, seeded_markdown_files: tuple[str, str]
) -> None:
    """Source chosen on one Markdown file does not carry over to the next one opened."""
    base_url, session_id = seeded_markdown_files
    viewer = page.locator('[data-testid="file-viewer"]:visible')
    source_mode = viewer.get_by_role("button", name="View mode: Source")

    def open_file(name: str) -> None:
        # A reload keeps the stored view preferences, like opening the file in a later session.
        page.goto(f"{base_url}/c/{session_id}?file={name}")

    open_file(_FIRST)
    expect(viewer.locator(".ProseMirror")).to_be_visible(timeout=30_000)
    switch_markdown_view_mode(page, viewer, "Source")
    expect(source_mode).to_be_visible(timeout=30_000)
    expect(viewer.locator(".ProseMirror")).to_have_count(0)

    open_file(_SECOND)
    expect(viewer.locator(".ProseMirror")).to_be_visible(timeout=30_000)
    expect(source_mode).to_have_count(0)
    # The choice still works for the rest of this visit.
    switch_markdown_view_mode(page, viewer, "Source")
    expect(source_mode).to_be_visible(timeout=30_000)

    open_file(_LARGE)
    expect(viewer.get_by_role("heading", name="Large note")).to_be_visible(timeout=30_000)
    expect(source_mode).to_have_count(0)
    expect(viewer.locator(".ProseMirror")).to_have_count(0)
