"""Diagnosis only, never merged: a tree pick while the file above it is still loading."""

from __future__ import annotations

import re
import time
from pathlib import Path

import pytest
from playwright.sync_api import Page, Route, expect

from tests.e2e_ui.files._diffs_review import choose_in_tree, commit_then_edit, open_diffs
from tests.e2e_ui.files.test_markdown_rich_diff_layout import (
    _AROUND_THE_GUIDE,
    _MARK_REVIEW_SCROLLER,
    _MARKDOWN_AFTER,
    _MARKDOWN_BEFORE,
    _WINDOW,
)
from tests.e2e_ui.sessions.test_workspace_sidebar_v2 import git_session  # noqa: F401

_RECORD = """() => {
  const seen = (window.__seen = []);
  const start = performance.now();
  const note = (text) => seen.push(`${Math.round(performance.now() - start)}:${text}`);
  document.addEventListener("pointerdown", (event) => {
    const button = event.target.closest?.("button, [role=treeitem]");
    const name = button?.getAttribute("aria-label") ?? button?.textContent ?? "?";
    note(`press ${name.slice(0, 24)}`);
  }, true);
  let last = "";
  const tick = () => {
    const view = document.querySelector("[data-perf-scroller]");
    const files = document.querySelectorAll('[data-testid="diff-review"] diffs-container').length;
    const now = view
      ? `top=${Math.round(view.scrollTop)} h=${view.scrollHeight} w=${view.clientWidth} n=${files}`
      : "no view";
    if (now !== last) note(now);
    last = now;
    requestAnimationFrame(tick);
  };
  tick();
}"""


@pytest.mark.parametrize("attempt", [1, 2, 3])
@pytest.mark.parametrize("slow", [1, 6])
@pytest.mark.parametrize("held_files", ["none", "above", "all"])
def test_pick_while_loading(
    page: Page,
    git_session: tuple[str, str],  # noqa: F811
    tmp_path: Path,
    held_files: str,
    slow: int,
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
    holding = [True]

    def hold(route: Route) -> None:
        if holding[0]:
            held.append(route)
        else:
            route.continue_()

    pattern = {"none": None, "above": r"/diff/app(/|%2F)above", "all": r"/diff/(app|docs|tools)"}
    if pattern[held_files]:
        page.route(re.compile(pattern[held_files]), hold)
    sidebar, review = open_diffs(page, base_url, session_id, _WINDOW)
    page.context.new_cdp_session(page).send("Emulation.setCPUThrottlingRate", {"rate": slow})
    sidebar.get_by_role("button", name="Full screen", exact=True).click()
    expect(review.get_by_test_id("diff-review-file-count")).to_have_text(
        "0 / 3 viewed", timeout=60_000
    )
    page.evaluate(_MARK_REVIEW_SCROLLER)
    page.evaluate(_RECORD)
    started = time.monotonic()
    choose_in_tree(page, sidebar, "docs/guide.md")
    sidebar.get_by_role("button", name="Hide changed files").click()
    clicked = round((time.monotonic() - started) * 1000)
    holding[0] = False
    for route in held:
        route.continue_()
    page.wait_for_timeout(6_000)
    toggle = review.get_by_role("button", name="Rich diff of docs/guide.md")
    seen = page.evaluate("() => window.__seen")
    raise AssertionError(
        f"PICKLOG end={toggle.count()} held={held_files}/{len(held)} slow={slow} "
        f"clicked={clicked} {' ; '.join(seen)[:1500]}"
    )
