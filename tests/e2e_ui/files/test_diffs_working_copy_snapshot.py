"""The Diffs page with working-copy snapshots on: the host captures the uncommitted work,
untracked files included, as a commit, and the page shows it from there."""

from __future__ import annotations

import shutil
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from playwright.sync_api import Page, expect

from tests.e2e_ui.files._diffs_review import commit_then_edit, open_diffs
from tests.e2e_ui.sessions.test_workspace_sidebar_v2 import git_session_on_host

_MODULE = {"src/module.py": ("one = 1\n", "one = 2\n")}


@pytest.fixture
def snapshot_session(built_spa: None) -> Iterator[tuple[str, str, Path]]:
    """A git session whose host captures snapshots, and its repository.

    The host refuses a store a sandbox could write, such as one under the temporary
    directory pytest works in, so the stack, and with it the host's data dir, lies outside it.
    """
    base = Path(tempfile.mkdtemp(prefix="omnigent-e2e-snapshots-", dir=Path.home()))
    try:
        host_env = {"OMNIGENT_FEATURES": "working_copy_snapshot"}
        with git_session_on_host(base, host_env) as (base_url, session_id):
            yield base_url, session_id, base / "repository"
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_uncommitted_and_untracked_changes_come_from_the_hosts_snapshot(
    page: Page, snapshot_session: tuple[str, str, Path], tmp_path: Path
) -> None:
    """An edit and a new file → the Commits tab lists them as Uncommitted changes above the
    branch's commits → choosing it shows both files in Changes."""
    base_url, session_id, repository = snapshot_session
    commit_then_edit(repository, _MODULE)
    (repository / "notes" / "draft.md").parent.mkdir(parents=True)
    (repository / "notes" / "draft.md").write_text("# Draft\n")

    sidebar, _review = open_diffs(page, base_url, session_id)
    review = sidebar.get_by_test_id("changes-review")
    review.get_by_role("tab", name="Commits").click()
    commits = review.get_by_test_id("changes-review-commits")
    row = commits.locator("[data-working-copy-snapshot]")
    # The first answer comes before the capture: the row follows once the page asks again.
    expect(row).to_be_visible(timeout=60_000)
    expect(row).to_contain_text("Uncommitted changes")
    expect(commits.get_by_role("option", name="Add the last feature file")).to_be_visible()
    page.screenshot(path=str(tmp_path / "snapshot-commits.png"), animations="disabled")

    row.click()
    expect(commits).to_have_count(0)
    diff = sidebar.get_by_test_id("diff-review")
    expect(diff).to_contain_text("module.py", timeout=30_000)
    expect(diff).to_contain_text("draft.md")
    page.screenshot(path=str(tmp_path / "snapshot-changes.png"), animations="disabled")
    # A diff read from the snapshot's patch has no current text for the line-number actions.
    number = diff.locator("[data-column-number][data-line-type='change-addition']").first
    expect(number).to_be_visible()
    expect(number).not_to_have_css("cursor", "pointer")
