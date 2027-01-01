"""Diagnosis only, never merged: a tree pick while the file above it is still loading."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from playwright.sync_api import Page, Route, expect

from tests.e2e_ui.files._diffs_review import choose_in_tree, commit_then_edit, open_diffs
from tests.e2e_ui.files.test_markdown_rich_diff_layout import (
    _AROUND_THE_GUIDE,
    _MARKDOWN_AFTER,
    _MARKDOWN_BEFORE,
    _WINDOW,
)
from tests.e2e_ui.sessions.test_workspace_sidebar_v2 import git_session  # noqa: F401


@pytest.mark.parametrize("attempt", [1, 2])
@pytest.mark.parametrize("case", ["hide-then-load", "load-then-hide", "load-no-hide", "no-hold"])
def test_pick_while_loading(
    page: Page,
    git_session: tuple[str, str],  # noqa: F811
    tmp_path: Path,
    case: str,
    attempt: int,
) -> None:
    base_url, session_id = git_session
    commit_then_edit(
        tmp_path / "repository",
        {
            "app/above.py": ("", _AROUND_THE_GUIDE),
            "docs/guide.md": (_MARKDOWN_BEFORE, _MARKDOWN_AFTER),
            "tools/below.py": ("", _AROUND_THE_GUIDE),
        },
    )
    held: list[Route] = []
    holding = [case != "no-hold"]

    def hold(route: Route) -> None:
        if holding[0]:
            held.append(route)
        else:
            route.continue_()

    page.route(re.compile(r"/diff/app(/|%2F)above\.py"), hold)
    sidebar, review = open_diffs(page, base_url, session_id, _WINDOW)
    sidebar.get_by_role("button", name="Full screen", exact=True).click()
    expect(review.get_by_test_id("diff-review-file-count")).to_have_text(
        "0 / 3 viewed", timeout=60_000
    )
    log = [f"case={case} held_at_count={len(held)}"]

    def release() -> None:
        holding[0] = False
        for route in held:
            route.continue_()
        log.append(f"released={len(held)}")

    def hide() -> None:
        sidebar.get_by_role("button", name="Hide changed files").click()
        expect(sidebar.get_by_role("button", name="Show changed files")).to_be_visible()

    toggle = review.get_by_role("button", name="Rich diff of docs/guide.md")
    choose_in_tree(page, sidebar, "docs/guide.md")
    page.wait_for_timeout(300)
    log.append(f"toggle_after_pick={toggle.count()}")
    if case == "hide-then-load":
        hide()
        release()
    elif case == "load-then-hide":
        release()
        page.wait_for_timeout(2_000)
        log.append(f"toggle_after_load={toggle.count()}")
        hide()
    elif case == "load-no-hide":
        release()
    else:
        hide()
    page.wait_for_timeout(5_000)
    collapse = review.get_by_role("button", name=re.compile(r"^Collapse .*\.(py|md)$"))
    shown = [item.get_attribute("aria-label") for item in collapse.all()]
    log.append(f"toggle_at_end={toggle.count()} files={shown}")
    raise AssertionError("PICKLOG " + " | ".join(log))
