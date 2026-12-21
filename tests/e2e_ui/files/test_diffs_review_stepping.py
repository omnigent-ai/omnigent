"""Stepping through the Diffs review's changes and files from the keyboard, and editing one.

Unit tests cover where each step goes; these check, in a real layout, that each step starts
from the change on screen and that Edit lands the file's editor on the reviewed line.
"""

from __future__ import annotations

import re
import time
from pathlib import Path

import pytest
from playwright.sync_api import Locator, Page, expect

from tests.e2e_ui.files._diffs_review import commit_then_edit, file_header, open_diffs
from tests.e2e_ui.sessions.test_workspace_sidebar_v2 import (
    git_session,  # noqa: F401 — shared real-host fixture
)


def _setting(path: str, line: int) -> str:
    return f"{Path(path).stem}_{line}"


def _changed_line(path: str, line: int) -> str:
    return f"{_setting(path, line)} = {line * 10}  # changed by the agent"


def _module(path: str, changed: tuple[int, ...]) -> tuple[str, str]:
    """Eighty settings, with ``changed`` lines edited, so each change is far from the next."""
    lines = range(1, 81)
    before = "".join(f"{_setting(path, line)} = {line}\n" for line in lines)
    unchanged = {line: f"{_setting(path, line)} = {line}" for line in lines}
    after = "".join(
        f"{_changed_line(path, line) if line in changed else unchanged[line]}\n" for line in lines
    )
    return before, after


# The first module changes twice; the others once each.
CHANGES = {"src/limits.py": (15, 60), "src/retries.py": (40,), "src/timeouts.py": (40,)}


def _set_up(tmp_path: Path) -> Path:
    repository = tmp_path / "repository"
    commit_then_edit(repository, {path: _module(path, lines) for path, lines in CHANGES.items()})
    return repository


def _listed_files(review: Locator) -> list[str]:
    """The review's files in the order it lists them, by their headers' menus."""
    headers = review.get_by_role("button", name=re.compile(r"^More actions for "))
    expect(headers).to_have_count(len(CHANGES), timeout=30_000)
    names = [header.get_attribute("aria-label") or "" for header in headers.all()]
    # Until a file's text loads, a step treats it as one stop at its header.
    for path, lines in CHANGES.items():
        expect(review.get_by_text(_changed_line(path, lines[0]), exact=True)).to_be_attached(
            timeout=30_000
        )
    return [name.removeprefix("More actions for ") for name in names]


def _stops(files: list[str]) -> list[tuple[str, int]]:
    return [(path, line) for path in files for line in CHANGES[path]]


def _expect_shown(review: Locator, stop: tuple[str, int]) -> None:
    expect(review.get_by_text(_changed_line(*stop), exact=True)).to_be_in_viewport(timeout=10_000)


def _wait_for_saved(path: Path, text: str) -> None:
    deadline = time.monotonic() + 30
    while text not in path.read_text():
        if time.monotonic() > deadline:
            pytest.fail(f"{path.name} never saved {text!r}")
        time.sleep(0.2)


def test_n_and_p_step_through_changes_and_shift_steps_through_files(
    request: pytest.FixtureRequest,
    git_session: tuple[str, str],  # noqa: F811 — pytest injects the imported fixture
    tmp_path: Path,
) -> None:
    """N and P step to each change in turn, across files and around the ends; Shift+N and
    Shift+P step by file; the toolbar's arrows do what N and P do."""
    base_url, session_id = git_session
    _set_up(tmp_path)
    page: Page = request.getfixturevalue("page")
    _sidebar, review = open_diffs(page, base_url, session_id)
    files = _listed_files(review)
    stops = _stops(files)
    # A click in the review gives it the keys.
    review.get_by_test_id("diff-review-file-count").click()

    for stop in stops:
        page.keyboard.press("n")
        _expect_shown(review, stop)
    # Past the last change, the first comes round again.
    page.keyboard.press("n")
    _expect_shown(review, stops[0])
    page.keyboard.press("p")
    _expect_shown(review, stops[-1])
    review.get_by_role("button", name="Previous change").click()
    _expect_shown(review, stops[-2])

    # By file, from the one stepped to: on to the last file, round to the first, and back.
    assert stops[-2][0] == files[1]
    page.keyboard.press("Shift+N")
    expect(file_header(review, files[2])).to_be_in_viewport()
    page.keyboard.press("Shift+N")
    expect(file_header(review, files[0])).to_be_in_viewport()
    page.keyboard.press("Shift+P")
    expect(file_header(review, files[2])).to_be_in_viewport()


def test_edit_opens_the_file_at_the_reviewed_change_and_show_changes_returns(
    request: pytest.FixtureRequest,
    git_session: tuple[str, str],  # noqa: F811 — pytest injects the imported fixture
    tmp_path: Path,
) -> None:
    """Edit in a file's header opens its editor with the cursor on the change stepped to; the
    edit saves, and Show changes brings back the review with it."""
    base_url, session_id = git_session
    repository = _set_up(tmp_path)
    page: Page = request.getfixturevalue("page")
    sidebar, review = open_diffs(page, base_url, session_id)
    stops = _stops(_listed_files(review))
    review.get_by_test_id("diff-review-file-count").click()
    # Step to the second change in the file that has two.
    for _ in range(stops.index(("src/limits.py", 60)) + 1):
        page.keyboard.press("n")
    _expect_shown(review, ("src/limits.py", 60))

    review.get_by_role("button", name="Edit src/limits.py").click()
    expect(sidebar.get_by_role("tab", name=re.compile(r"^limits\.py")).first).to_have_attribute(
        "aria-selected", "true", timeout=30_000
    )
    editor = sidebar.locator(".cm-content")
    expect(editor).to_contain_text(_changed_line("src/limits.py", 60), timeout=30_000)
    expect(sidebar.locator(".cm-activeLine")).to_have_text(_changed_line("src/limits.py", 60))
    expect(editor.get_by_text(_changed_line("src/limits.py", 60), exact=True)).to_be_in_viewport()

    # The cursor is on the reviewed line: End and typing edits it, and the edit saves.
    editor.focus()
    page.keyboard.press("End")
    page.keyboard.type(" and reviewed")
    _wait_for_saved(repository / "src/limits.py", "# changed by the agent and reviewed")

    sidebar.get_by_role("button", name="Show changes").click()
    expect(
        review.get_by_text(f"{_changed_line('src/limits.py', 60)} and reviewed", exact=True).first
    ).to_be_in_viewport(timeout=30_000)
