"""E2E: the new pull request page and list, on a host that serves the pull request methods.

The page reads only through the workspace API, so this runs its own server, with
``workspace_api_server_access``, ``workspace_sidebar_v2`` and ``pull_requests_v2`` on, and a
real host whose ``gh`` is the stand-in in ``_pull_request_page_gh.py``. A draft PR's list row
marks it ready through the host, and the list's Link a PR button and ⌘K open the link picker,
which links a pasted PR through the host. The list shows each PR's diff size and last update
from the host's stats read, newest update first, and a merged PR in the theme's merged
purple. A PR's Overview names its base branch, then its head (a fork's as ``owner:branch``),
whose name it copies, a conversation comment's time links to the comment, its Activity's Add a
comment opens the pinned comment box, and its label picker lists a label added before at once,
while the repository's labels still load. A PR opened from the list shows full width, and the
list shows beside it only once shown in that tab, which keeps it. A PR link in the chat opens a
menu that shows the
PR in a sidebar tab. A push while Changes is open keeps the previous push's changes, marked
Outdated, until the new ones load, its file filters stay across Overview and Back, and a narrow
rail gathers its toolbar's filters and view toggles into Diff options. With
``pull_requests_v2`` off, the same host's session shows the classic page in the tabs sidebar,
and a checkout with no remote says so there instead of pointing at sign-in. On a server with
sidebar v2 and Pull Requests v2 off, ⌘K's UI flag overrides turn each on, with sharp corners,
and Automatic turns them off again.

All pull requests in a PR tab opened from a chat link steps that same tab to the list.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import httpx
import pytest
from playwright.sync_api import Locator, Page, Route, expect

from tests._helpers.github_attachments import attachment_url, github_attachments
from tests._helpers.polling import poll_until
from tests._helpers.server_runner import server_runner
from tests.e2e_ui._quick_pick_palette import run_palette_command
from tests.e2e_ui.conftest import _BUILD_OUTPUT, open_right_rail
from tests.e2e_ui.files._files_page import set_rail_width
from tests.e2e_ui.github._gh_shim import gh_calls
from tests.e2e_ui.github._pull_request_page_gh import (
    HEAD,
    answer_pull_request_reads,
    fail_pull_request_reads,
    fake_state,
    pull_request_config,
    push,
    rate_limit_pull_request_reads,
    review_thread,
    slow_changes,
    slow_label_list,
    take_pull_request_off_branch,
    write_fake_gh,
)

_REPO = "acme/app"
_NUMBER = 7
_PR_URL = f"https://github.com/{_REPO}/pull/{_NUMBER}"
_TITLE = "Teach the parser to strip input"


@dataclass
class PullRequestSession:
    base_url: str
    session_id: str
    gh_binary: Path
    agent_name: str


# The PR's files and patch at its first head and after a push, as GitHub lists them.
_PUSHED_HEAD = "c" * 40


def _revision(lines: dict[str, str]) -> dict[str, object]:
    """A revision changing each path by adding its line."""
    patch = "".join(
        f"diff --git a/{path} b/{path}\n"
        "index e69de29..4b825dc 100644\n"
        f"--- a/{path}\n"
        f"+++ b/{path}\n"
        "@@ -1,1 +1,2 @@\n"
        " def split(text):\n"
        f"+    {line}\n"
        for path, line in lines.items()
    )
    files = [
        {"filename": path, "status": "modified", "additions": 1, "deletions": 0} for path in lines
    ]
    return {"files": files, "patch": patch}


_REVISIONS = {
    HEAD: _revision({"parser/split.py": "return text.split()"}),
    _PUSHED_HEAD: _revision({"parser/strip.py": "return text.strip().split()"}),
}


_UPDATED_AT = "2026-12-01T00:00:00Z"

_FEATURES = "workspace_api_server_access,workspace_sidebar_v2,pull_requests_v2"


@contextmanager
def _pull_request_stack(
    tmp_path: Path,
    *,
    draft: bool = False,
    linked: bool = True,
    features: str = _FEATURES,
    others: dict[int, str] | None = None,
    merged: frozenset[int] = frozenset(),
    stats: dict[int, dict[str, Any]] | None = None,
    login: str = "contributor",
    other_logins: list[str] | None = None,
    revisions: dict[str, dict[str, object]] = _REVISIONS,
    remote: bool = True,
    head_owner: str | None = None,
    head_ref: str | None = None,
    body: str | None = None,
    comments: list[dict[str, Any]] | None = None,
    size: dict[str, Any] | None = None,
    threads: list[dict[str, Any]] | None = None,
    overview: dict[str, Any] | None = None,
    host_env: dict[str, str] | None = None,
) -> Iterator[PullRequestSession]:
    """A session on a real host, in a checkout of the PR's branch.

    :param draft: Whether the PR starts as a draft.
    :param linked: Whether the PR starts linked to the session.
    :param features: The server's ``OMNIGENT_FEATURES``.
    :param others: Titles by number of more open PRs in the repository, linked too.
    :param merged: Numbers among ``others`` that are merged rather than open.
    :param stats: What the list's stats read answers, by PR number.
    :param login: gh's active github.com account on the host.
    :param other_logins: More github.com accounts gh is signed in to, not active.
    :param revisions: The PR's files and patch, by head.
    :param remote: Whether the checkout has its ``origin`` remote on github.com.
    :param head_owner: The owner of the fork the PR's head branch is in.
    :param head_ref: The head branch's name as GitHub reports it.
    :param body: The PR's description, in place of the stand-in's own.
    :param comments: The PR's conversation comments.
    :param threads: The PR's review conversations.
    :param size: The diff size and update time the PR's overview reports.
    :param overview: More of the PR's ``gh pr view`` fields, such as its reviews and checks.
    :param host_env: More environment for the host, such as a proxy for its HTTPS reads.
    """
    workspace = tmp_path / "workspace"
    for args in (
        ["init", "-q", "-b", "feature", str(workspace)],
        ["-C", str(workspace), "config", "core.untrackedCache", "true"],
        [
            "-C",
            str(workspace),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "--allow-empty",
            "-qm",
            "Initial",
        ],
        ["-C", str(workspace), "remote", "add", "origin", f"https://github.com/{_REPO}.git"],
    ):
        if args[2] == "remote" and not remote:
            continue
        subprocess.run(["git", *args], check=True, capture_output=True)
    binary = tmp_path / "gh-bin"
    config = pull_request_config(
        repo=_REPO,
        number=_NUMBER,
        title=_TITLE,
        login=login,
        draft=draft,
        others=others,
        merged=merged,
        stats=stats,
        other_logins=other_logins,
        head_owner=head_owner,
        head_ref=head_ref,
        body=body,
        comments=comments,
        size=size,
        threads=threads,
        overview=overview,
    )
    write_fake_gh(binary, {**config, "revisions": revisions})
    server_env = {
        "OMNIGENT_FEATURES": features,
        "OMNIGENT_WEB_UI_DIST": str(_BUILD_OUTPUT),
    }
    with (
        server_runner(tmp_path / "stack", server_env=server_env) as stack,
        httpx.Client(base_url=stack.base_url, timeout=60.0, trust_env=False) as client,
    ):
        stack.start_host(
            env={"PATH": f"{binary}{os.pathsep}{os.environ['PATH']}", **(host_env or {})}
        )
        agents = client.get("/v1/agents", params={"limit": 100})
        agents.raise_for_status()
        # An SDK agent needs no CLI on the host, and no turn runs here.
        agent = next(
            agent for agent in agents.json()["data"] if agent.get("harness") == "claude-sdk"
        )
        agent_id = agent["id"]
        created = client.post(
            "/v1/sessions",
            json={"agent_id": agent_id, "host_id": stack.host_id, "workspace": str(workspace)},
        )
        created.raise_for_status()
        session_id = created.json()["id"]
        linked_urls = [_PR_URL] if linked else []
        linked_urls += [f"https://github.com/{_REPO}/pull/{number}" for number in others or {}]
        for url in linked_urls:
            response = client.post(
                f"/v1/sessions/{session_id}/resources/github/prs",
                json={"url": url, "action": "attach"},
            )
            response.raise_for_status()
        yield PullRequestSession(stack.base_url, session_id, binary, agent["name"])


@pytest.fixture
def pull_request_session(built_spa: None, tmp_path: Path) -> Iterator[PullRequestSession]:
    """A session on a real host, in a checkout of the PR's branch, with the PR linked."""
    with _pull_request_stack(tmp_path) as session:
        yield session


@pytest.fixture
def draft_pull_request_session(built_spa: None, tmp_path: Path) -> Iterator[PullRequestSession]:
    """The same host and linked PR, as a draft."""
    with _pull_request_stack(tmp_path, draft=True) as session:
        yield session


@pytest.fixture
def unlinked_pull_request_session(built_spa: None, tmp_path: Path) -> Iterator[PullRequestSession]:
    """The same host, with no PR linked to the session yet."""
    with _pull_request_stack(tmp_path, linked=False) as session:
        yield session


_SUB_AGENT_NAME = "parser-fix"


@dataclass
class SubAgentPullRequestSession:
    parent: PullRequestSession
    sub_agent_id: str


@pytest.fixture
def sub_agent_pull_request_session(
    built_spa: None, tmp_path: Path
) -> Iterator[SubAgentPullRequestSession]:
    """A session in a folder with no PR, whose sub-agent works in the PR's checkout and
    links it."""
    with (
        _pull_request_stack(tmp_path, linked=False) as session,
        httpx.Client(base_url=session.base_url, timeout=60.0, trust_env=False) as client,
    ):
        checkout = client.get(f"/v1/sessions/{session.session_id}")
        checkout.raise_for_status()
        agent_id, host_id = checkout.json()["agent_id"], checkout.json()["host_id"]
        folder = tmp_path / "notes"
        folder.mkdir()
        parent = client.post(
            "/v1/sessions",
            json={"agent_id": agent_id, "host_id": host_id, "workspace": str(folder)},
        )
        parent.raise_for_status()
        parent_id = parent.json()["id"]
        sub_agent = client.post(
            "/v1/sessions",
            json={
                "agent_id": agent_id,
                "host_id": host_id,
                "workspace": str(tmp_path / "workspace"),
                "parent_session_id": parent_id,
                # The list names a spawned sub-agent by its title's suffix.
                "title": f"claude_code:{_SUB_AGENT_NAME}",
            },
        )
        sub_agent.raise_for_status()
        sub_agent_id = sub_agent.json()["id"]
        client.post(
            f"/v1/sessions/{sub_agent_id}/resources/github/prs",
            json={"url": _PR_URL, "action": "attach"},
        ).raise_for_status()
        yield SubAgentPullRequestSession(
            PullRequestSession(session.base_url, parent_id, session.gh_binary, session.agent_name),
            sub_agent_id,
        )


def _open_pull_requests_app(page: Page) -> Locator:
    """Open the Pull Requests app in a new tab of the session's sidebar; return the sidebar."""
    open_right_rail(page)
    sidebar = page.get_by_role("complementary", name="Workspace")
    expect(sidebar.get_by_role("group", name="Workspace history")).to_be_visible(timeout=60_000)
    sidebar.get_by_role("button", name="New tab", exact=True).click()
    picker = sidebar.get_by_role("combobox", name="Open an app in this tab")
    expect(picker).to_be_focused(timeout=10_000)
    # The app's card, not the recent-pages row for the same page.
    sidebar.get_by_role("option", name=re.compile(r"^Pull Requests Review")).click()
    return sidebar


def _open_pull_request_list(page: Page, session: PullRequestSession) -> Locator:
    """Open the session, then its Pull Requests app's list; return the sidebar.

    The app opens a session's only PR; its way back asks for the list, as a reader would.
    """
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(f"{session.base_url}/c/{session.session_id}")
    sidebar = _open_pull_requests_app(page)
    back = sidebar.get_by_role("button", name="Pull requests", exact=True).filter(visible=True)
    rows = sidebar.locator("[data-pull-request-row]").filter(visible=True)
    link = sidebar.get_by_role("button", name="Link a PR", exact=True).filter(visible=True)
    expect(back.or_(rows).or_(link).first).to_be_visible(timeout=60_000)
    if back.count():
        back.click()
        expect(back).to_have_count(0)
    return sidebar


def _open_chat_pull_request_link(page: Page, session: PullRequestSession) -> Locator:
    """Post an agent reply linking the PR, open the session; return the reply's link."""
    reply = httpx.post(
        f"{session.base_url}/v1/sessions/{session.session_id}/events",
        json={
            "type": "external_assistant_message",
            "data": {"agent": session.agent_name, "text": f"I opened [the fix]({_PR_URL})."},
        },
        timeout=10.0,
        trust_env=False,
    )
    reply.raise_for_status()
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(f"{session.base_url}/c/{session.session_id}")
    link = page.get_by_role("link", name="the fix")
    expect(link).to_be_visible(timeout=60_000)
    return link


def _row_in_group(sidebar: Locator, group: str) -> Locator:
    """The PR's row in the list's ``group``, named for its repository, number and title."""
    return sidebar.get_by_role("region", name=group, exact=True).get_by_role(
        "row", name=f"{_REPO} #{_NUMBER} — {_TITLE}", exact=True
    )


def _assert_no_gh_call_failed(binary: Path, *, branch_pull_request: bool = True) -> None:
    """Every ``gh`` call the host made was one the stand-in knows, and none failed.

    :param branch_pull_request: Whether the checkout's branch has a PR; without one, the
        host's read of the branch's PR fails with exit 1, as it does with gh.
    """

    def expected_failure(call: dict[str, Any]) -> bool:
        args = call["args"]
        branch_read = args[:3] == ["pr", "view", "--json"] and len(args) == 4
        return not branch_pull_request and branch_read and call["rc"] == 1

    failed = [
        call["args"] for call in gh_calls(binary) if call["rc"] != 0 and not expected_failure(call)
    ]
    assert failed == [], failed


def test_a_draft_list_row_is_marked_ready_through_the_host(
    page: Page, draft_pull_request_session: PullRequestSession
) -> None:
    """Ready for review on a draft's row marks it ready through the host's ``gh pr ready``."""
    session = draft_pull_request_session
    sidebar = _open_pull_request_list(page, session)
    # Grouped by status, as the list is by default: the row's own read puts it under Draft.
    draft_row = _row_in_group(sidebar, "Draft")
    expect(draft_row).to_be_visible(timeout=60_000)
    draft_row.click(button="right")
    ready = page.get_by_role("menuitem", name="Ready for review", exact=True)
    expect(ready).to_be_visible(timeout=30_000)
    ready.click()

    poll_until(
        lambda: fake_state(session.gh_binary).get("draft_changes"), timeout_s=30, interval_s=0.2
    )
    assert fake_state(session.gh_binary)["draft_changes"] == [False]
    ready_calls = [
        call["args"] for call in gh_calls(session.gh_binary) if call["args"][:2] == ["pr", "ready"]
    ]
    assert [args[:3] for args in ready_calls] == [["pr", "ready", str(_NUMBER)]], ready_calls
    expect(page.get_by_text(f"Marked #{_NUMBER} ready for review")).to_be_visible(timeout=30_000)
    # Ready now, the row moves to Open, and its menu offers the way back to a draft instead.
    open_row = _row_in_group(sidebar, "Open")
    expect(open_row).to_be_visible(timeout=60_000)
    expect(draft_row).to_have_count(0)
    open_row.click(button="right")
    expect(page.get_by_role("menuitem", name="Convert to draft", exact=True)).to_be_visible(
        timeout=30_000
    )
    expect(ready).to_have_count(0)
    _assert_no_gh_call_failed(session.gh_binary)


def _hours_ago(hours: float) -> str:
    """GitHub's form of a time ``hours`` before now."""
    moment = datetime.now(UTC) - timedelta(hours=hours)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def test_the_list_shows_and_sorts_by_the_hosts_diff_sizes_and_update_times(
    page: Page, built_spa: None, tmp_path: Path
) -> None:
    """The host's stats read fills each row's Diff and Updated, newest update first."""
    others = {12: "Split words on any whitespace", 9: "Keep blank lines out of the output"}
    stats = {
        _NUMBER: {"additions": 40, "deletions": 3, "updatedAt": _hours_ago(2)},
        12: {"additions": 1200, "deletions": 85, "updatedAt": _hours_ago(5)},
        9: {"additions": 9, "deletions": 2, "updatedAt": _hours_ago(30)},
    }
    with _pull_request_stack(tmp_path, others=others, stats=stats) as session:
        sidebar = _open_pull_request_list(page, session)
        rows = sidebar.get_by_role("region", name="Open", exact=True).locator(
            "[data-pull-request-row]"
        )
        # Update order, which differs from number order: 7 was updated last, 9 first.
        expected = [(_NUMBER, "2h"), (12, "5h"), (9, "1d")]
        for index, (number, age) in enumerate(expected):
            row = rows.nth(index)
            expect(row).to_have_attribute(
                "data-pull-request-row",
                f"https://github.com/{_REPO}/pull/{number}",
                timeout=60_000,
            )
            expect(row).to_contain_text(age)
        # The Diff column shows once the list has room for it.
        sidebar.get_by_role("button", name="Full screen").click()
        for index, diff in enumerate(["+40−3", "+1.2k−85", "+9−2"]):
            expect(rows.nth(index)).to_contain_text(re.compile(r"\s*".join(map(re.escape, diff))))
        _assert_no_gh_call_failed(session.gh_binary)


# One reviewer approved, but GitHub still requires another: the PR is blocked, its checks failing.
_ONE_OF_SEVERAL_APPROVALS = {
    "latestReviews": [
        {"author": {"login": "reviewer-a"}, "state": "APPROVED", "submittedAt": _UPDATED_AT}
    ],
    "reviewRequests": [{"__typename": "User", "login": "reviewer-b"}],
    "reviewDecision": "REVIEW_REQUIRED",
    "mergeStateStatus": "BLOCKED",
    "statusCheckRollup": [
        {
            "__typename": "CheckRun",
            "name": "unit-tests",
            "status": "COMPLETED",
            "conclusion": "FAILURE",
        }
    ],
}


def test_a_row_still_needing_approvals_does_not_say_approved(
    page: Page, built_spa: None, tmp_path: Path
) -> None:
    """A PR GitHub still requires reviews for isn't Approved, though one reviewer approved."""
    with _pull_request_stack(tmp_path, overview=_ONE_OF_SEVERAL_APPROVALS) as session:
        sidebar = _open_pull_request_list(page, session)
        row = _row_in_group(sidebar, "Open")
        # The failing checks show once the row's own read, which carries its reviews, lands.
        expect(row.locator(".pr-list-checks.failing")).to_be_visible(timeout=60_000)
        expect(row.locator('[data-status-meaning="approved"]')).to_have_count(0, timeout=5_000)
        expect(row.get_by_role("img", name="Approved", exact=True)).to_have_count(0)
        expect(row.get_by_role("img", name="Review Requested", exact=True)).to_be_visible()
        _assert_no_gh_call_failed(session.gh_binary)


@pytest.mark.parametrize(
    ("color_scheme", "purple"),
    [("light", "rgb(117, 63, 204)"), ("dark", "rgb(191, 168, 255)")],
)
def test_a_merged_pull_request_shows_in_the_themes_merged_purple(
    page: Page,
    built_spa: None,
    tmp_path: Path,
    color_scheme: Literal["light", "dark"],
    purple: str,
) -> None:
    """A merged PR's state icon, and its group's, take the theme's merged purple."""
    page.emulate_media(color_scheme=color_scheme)
    others = {12: "Split words on any whitespace"}
    with _pull_request_stack(tmp_path, others=others, merged=frozenset({12})) as session:
        sidebar = _open_pull_request_list(page, session)
        merged = sidebar.get_by_role("region", name="Merged", exact=True)
        row = merged.locator(f'[data-pull-request-row="https://github.com/{_REPO}/pull/12"]')
        icon = row.get_by_role("img", name=re.compile("merged", re.IGNORECASE))
        expect(icon).to_have_css("color", purple, timeout=60_000)
        _assert_no_gh_call_failed(session.gh_binary)


@pytest.mark.parametrize("color_scheme", ["light", "dark"])
def test_the_overview_names_base_then_head_and_copies_the_head_branch(
    page: Page, built_spa: None, tmp_path: Path, color_scheme: Literal["light", "dark"]
) -> None:
    """A fork's long head branch reads after its base; Copy branch name copies the branch alone."""
    page.emulate_media(color_scheme=color_scheme)
    branch = "teach-the-parser-to-strip-input-before-it-splits-each-line-into-words"
    with _pull_request_stack(tmp_path, head_owner="alice", head_ref=branch) as session:
        page.context.grant_permissions(
            ["clipboard-read", "clipboard-write"], origin=session.base_url
        )
        sidebar = _open_pull_request_list(page, session)
        _open_listed_pull_request(sidebar, _NUMBER)
        branches = sidebar.get_by_role("group", name=f"Merges alice:{branch} into main")
        expect(branches.filter(visible=True)).to_have_count(1, timeout=60_000)
        branches = branches.filter(visible=True)
        line = branches.locator("xpath=..")
        # The default rail is narrow: the long head truncates inside the line rather than widen it.
        assert line.evaluate("el => el.scrollWidth <= el.clientWidth")
        expect(branches.get_by_text(f"alice:{branch}", exact=True)).to_have_attribute(
            "title", f"alice:{branch}"
        )

        branches.get_by_role("button", name="Copy branch name").click()
        expect(page.get_by_text("Copied the branch name")).to_be_visible()
        assert page.evaluate("navigator.clipboard.readText()") == branch

        # With room, the branches and the change's size share one line.
        sidebar.get_by_role("button", name="Full screen").click()
        size = line.get_by_text(re.compile(r"^\+\d+$"))
        expect(size).to_be_visible()
        branches_box, size_box = branches.bounding_box(), size.bounding_box()
        assert branches_box is not None and size_box is not None
        middle = branches_box["y"] + branches_box["height"] / 2
        assert abs(middle - (size_box["y"] + size_box["height"] / 2)) < 4
        expect(line).not_to_contain_text("files")
        _assert_no_gh_call_failed(session.gh_binary)


@pytest.mark.parametrize("color_scheme", ["light", "dark"])
def test_the_overview_shows_the_size_github_reports_before_the_changes_load(
    page: Page, built_spa: None, tmp_path: Path, color_scheme: Literal["light", "dark"]
) -> None:
    """The PR's own read reports its diff size, which shows while its files and patch load."""
    page.emulate_media(color_scheme=color_scheme)
    size = {"additions": 120, "deletions": 7, "changedFiles": 4, "updatedAt": _UPDATED_AT}
    with _pull_request_stack(tmp_path, size=size) as session:
        slow_changes(session.gh_binary)
        sidebar = _open_pull_request_list(page, session)
        # The list's row shows the size and update time from the same read; with room, the
        # list lays out its Diff column.
        sidebar.get_by_role("button", name="Full screen").click()
        row = sidebar.get_by_role("row").filter(has_text=_TITLE)
        expect(row.get_by_text("+120").filter(visible=True).first).to_be_visible(timeout=60_000)
        page.screenshot(path=str(tmp_path / f"list-size-{color_scheme}.png"))
        _open_listed_pull_request(sidebar, _NUMBER)
        overview = sidebar.get_by_role("tabpanel", name="Overview").filter(visible=True)
        # The files take 20 s; the size and the Changes count show well before then.
        expect(overview.get_by_text("+120", exact=True)).to_be_visible(timeout=15_000)
        expect(overview.get_by_text("−7", exact=True)).to_be_visible()
        changes = sidebar.get_by_role("tab", name=re.compile(r"^Changes")).filter(visible=True)
        expect(changes).to_contain_text("4")
        page.screenshot(path=str(tmp_path / f"overview-size-{color_scheme}.png"))
        _assert_no_gh_call_failed(session.gh_binary)


@pytest.mark.parametrize("color_scheme", ["light", "dark"])
def test_the_header_refreshes_the_pull_request_from_its_own_button(
    page: Page, built_spa: None, tmp_path: Path, color_scheme: Literal["light", "dark"]
) -> None:
    """Refresh pull request sits in the header beside its menu, which no longer holds it; its
    click runs the refresh, which waits on the page's reads and then shows the new push."""
    page.emulate_media(color_scheme=color_scheme)
    with _pull_request_stack(tmp_path) as session:
        sidebar = _open_pull_request_list(page, session)
        _open_listed_pull_request(sidebar, _NUMBER)
        # With room, the sections show as tabs, with the header's actions at the row's end.
        sidebar.get_by_role("button", name="Full screen").click()
        actions = sidebar.get_by_role("button", name="Pull request actions").filter(visible=True)
        expect(actions).to_be_enabled(timeout=60_000)
        page.screenshot(path=str(tmp_path / f"header-refresh-{color_scheme}.png"))
        refresh = sidebar.get_by_role("button", name="Refresh pull request").filter(visible=True)
        expect(refresh).to_be_enabled()
        actions.click()
        menu = page.get_by_role("menu")
        expect(menu.get_by_role("menuitem", name="Open on GitHub")).to_be_visible()
        expect(menu.get_by_role("menuitem", name="Refresh pull request")).to_have_count(0)
        page.keyboard.press("Escape")

        # The page's reads wait while the button is clicked, so only the click can start the
        # refresh the header then shows as running; the page's own polling shows nothing.
        held: list[Route] = []
        holding = True

        def hold_reads(route: Route) -> None:
            if holding:
                held.append(route)
            else:
                route.continue_()

        reads = re.compile(r"WorkspaceService/")
        page.route(reads, hold_reads)
        push(session.gh_binary, _PUSHED_HEAD)
        refresh.click()
        status = sidebar.get_by_role("status").filter(has_text="Refreshing…")
        expect(status).to_have_count(1)
        expect(refresh).to_be_disabled()
        holding = False
        for route in held:
            route.continue_()
        expect(status).to_have_count(0, timeout=60_000)
        expect(refresh).to_be_enabled()
        changes = sidebar.get_by_role("tab", name=re.compile(r"^Changes"))
        changes.click()
        expect(sidebar.get_by_text("parser/strip.py").first).to_be_visible(timeout=60_000)
        _assert_no_gh_call_failed(session.gh_binary)


_COMMENT_URL = f"{_PR_URL}#issuecomment-1001"


_WATCH_LINK = """link => {
  const started = performance.now();
  const log = (window.__moves = []);
  let mouse = null, last = null, lastHeights = null;
  document.addEventListener("mousemove", (event) => {
    mouse = [event.clientX, event.clientY];
    log.push(["mouse", Math.round(performance.now() - started), ...mouse]);
  }, true);
  const name = (node) => node.tagName + "." + String(node.className).slice(0, 50) + "|" + node.textContent.slice(0, 50) + "~" + node.textContent.slice(-60);
  const heights = () => {
    const found = new Map();
    for (let node = link; node && node !== document.body; node = node.parentElement) {
      if (node.scrollTop) found.set("scrollTop " + name(node), node.scrollTop);
      for (let before = node.previousElementSibling; before; before = before.previousElementSibling)
        found.set(name(before), Math.round(before.getBoundingClientRect().height));
    }
    return found;
  };
  const sample = () => {
    const box = link.getBoundingClientRect();
    const at = [Math.round(box.left), Math.round(box.top), Math.round(box.width), link.isConnected, link.matches(":hover")].join(",");
    if (at !== last) {
      const now = heights(), changed = [];
      if (lastHeights) {
        for (const [key, value] of now) if (lastHeights.get(key) !== value) changed.push([key, lastHeights.get(key) ?? null, value]);
        for (const [key, value] of lastHeights) if (!now.has(key)) changed.push([key, value, null]);
      }
      const under = mouse && document.elementFromPoint(...mouse);
      log.push(["link", Math.round(performance.now() - started), at, under && name(under), changed.slice(0, 8)]);
      last = at; lastHeights = now;
    }
    requestAnimationFrame(sample);
  };
  sample();
}"""  # noqa: E501


@pytest.mark.parametrize("attempt", range(6))
def test_a_conversation_comments_time_links_to_the_comment(
    page: Page, built_spa: None, tmp_path: Path, attempt: int
) -> None:
    """A comment's time links to it on GitHub, so the browser can copy it or open it."""
    posted = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 2 * 3600))
    comment = {
        "id": "IC_kwDOAAAAAAAAA1001",
        "author": {"login": "reviewer"},
        "body": "Looks right to me.",
        "createdAt": posted,
        "url": _COMMENT_URL,
        "isMinimized": False,
    }
    with _pull_request_stack(tmp_path, comments=[comment]) as session:
        # The comment opens in a new tab; GitHub itself isn't reached.
        page.context.route(
            "https://github.com/**", lambda route: route.fulfill(status=200, body="")
        )
        sidebar = _open_pull_request_list(page, session)
        _open_listed_pull_request(sidebar, _NUMBER)
        card = sidebar.get_by_role("article", name="Comment by reviewer").filter(visible=True)
        expect(card).to_have_count(1, timeout=60_000)
        link = card.get_by_role("link", name="2h ago")
        expect(link).to_have_attribute("href", _COMMENT_URL)
        link.evaluate(_WATCH_LINK)
        link.hover()
        page.wait_for_timeout(2_000)
        if attempt >= 3:
            link.evaluate(
                "node => { node.closest('[data-pull-request-details], [role=tabpanel]')"
                ".querySelector('.scroll-mt-4.space-y-4').style.paddingBottom = '49px'; }"
            )
        page.wait_for_timeout(9_000)
        for move in page.evaluate("window.__moves"):
            print("MOVE", attempt, json.dumps(move))
        expect(link).to_have_css("text-decoration-line", "underline", timeout=1_000)
        card.screenshot(path=str(tmp_path / "comment-time-link.png"))

        with page.expect_popup() as popup:
            link.click()
        assert popup.value.url == _COMMENT_URL
        _assert_no_gh_call_failed(session.gh_binary)


@pytest.mark.parametrize("color_scheme", ["light", "dark"])
def test_activity_add_a_comment_opens_the_pinned_comment_box(
    page: Page, built_spa: None, tmp_path: Path, color_scheme: Literal["light", "dark"]
) -> None:
    """Activity opens with Add a comment, which opens the page's one comment box, pinned below."""
    page.emulate_media(color_scheme=color_scheme)
    with _pull_request_stack(tmp_path) as session:
        sidebar = _open_pull_request_list(page, session)
        _open_listed_pull_request(sidebar, _NUMBER)
        overview = sidebar.get_by_role("tabpanel", name="Overview").filter(visible=True)
        activity = overview.get_by_role("region", name="Activity")
        expect(activity).to_be_visible(timeout=60_000)
        add_comment = activity.get_by_role("button", name="Add a comment")
        expect(add_comment).to_be_enabled()
        expect(overview.get_by_role("button", name="Add a comment…")).to_have_count(1)
        activity.scroll_into_view_if_needed()
        page.screenshot(path=str(tmp_path / f"activity-add-comment-{color_scheme}.png"))

        add_comment.click()
        box = overview.get_by_role("textbox", name="New PR comment")
        expect(box).to_have_count(1)
        expect(box).to_be_focused()
        expect(box).to_be_in_viewport()
        # The page keeps one comment box: the pinned one opened, not one inside Activity.
        expect(activity.get_by_role("textbox", name="New PR comment")).to_have_count(0)
        page.keyboard.type("Ship it once CI passes")
        expect(box).to_have_value("Ship it once CI passes")
        page.screenshot(path=str(tmp_path / f"activity-add-comment-open-{color_scheme}.png"))
        # `:` and an emoji's name list GitHub's emoji; after Escape, Control+Space lists again.
        page.keyboard.type(" :thinkin")
        emoji = page.get_by_role("listbox", name="Emoji")
        expect(emoji.get_by_role("option").first).to_have_text("🤔:thinking:")
        page.keyboard.press("Escape")
        expect(emoji).to_have_count(0)
        page.keyboard.press("Control+Space")
        expect(emoji.get_by_role("option").first).to_have_text("🤔:thinking:")
        page.screenshot(path=str(tmp_path / f"emoji-completion-{color_scheme}.png"))
        page.keyboard.press("Enter")
        expect(box).to_have_value("Ship it once CI passes :thinking: ")
        _assert_no_gh_call_failed(session.gh_binary)


def test_a_read_gh_fails_after_the_page_loads_keeps_the_pull_request_and_the_draft(
    page: Page, built_spa: None, tmp_path: Path
) -> None:
    """Once the page shows the PR, a read that gh fails (rate limited) keeps the PR, the comment
    being written and its box, and says the refresh failed, not a full-page sign-in state."""
    with _pull_request_stack(tmp_path) as session:
        sidebar = _open_pull_request_list(page, session)
        _open_listed_pull_request(sidebar, _NUMBER)
        overview = sidebar.get_by_role("tabpanel", name="Overview").filter(visible=True)
        activity = overview.get_by_role("region", name="Activity")
        expect(activity).to_be_visible(timeout=60_000)
        activity.get_by_role("button", name="Add a comment").click()
        box = overview.get_by_role("textbox", name="New PR comment")
        expect(box).to_be_focused()
        page.keyboard.type("Ship it once CI passes")

        rate_limit_pull_request_reads(session.gh_binary)
        sidebar.get_by_role("button", name="Refresh pull request").filter(visible=True).click()

        # A manual refresh settles on its own note, with Try again, not the poll's update banner.
        refresh_failed = sidebar.get_by_role("alert").filter(
            has_text="Couldn’t refresh this pull request:"
        )
        expect(refresh_failed).to_be_visible(timeout=60_000)
        expect(refresh_failed.get_by_role("button", name="Try again")).to_be_visible()
        expect(sidebar.get_by_text("Couldn’t open this repository")).to_have_count(0)
        expect(sidebar.get_by_text(_TITLE).first).to_be_visible()
        expect(box).to_have_value("Ship it once CI passes")
        page.screenshot(path=str(tmp_path / "read-failed-keeps-pr.png"))
        assert any(
            call["args"][:2] == ["pr", "view"] and call["rc"] == 1
            for call in gh_calls(session.gh_binary)
        )


@pytest.mark.parametrize("color_scheme", ["light", "dark"])
def test_a_first_read_github_refuses_says_why_and_a_later_rate_limit_keeps_the_pull_request(
    page: Page, built_spa: None, tmp_path: Path, color_scheme: Literal["light", "dark"]
) -> None:
    """A first read gh fails as not found shows GitHub's reason and the account picker, not a
    guess; once the PR shows, a rate-limited read keeps it and says GitHub is rate limiting."""
    page.emulate_media(color_scheme=color_scheme)
    with _pull_request_stack(tmp_path, other_logins=["second-account"]) as session:
        fail_pull_request_reads(
            session.gh_binary,
            1,
            "GraphQL: Could not resolve to a PullRequest with the number of 7. "
            "(repository.pullRequest)",
        )
        sidebar = _open_pull_request_list(page, session)
        row = sidebar.locator(f'[data-pull-request-row="{_PR_URL}"]').filter(visible=True)
        row.locator("a").first.click(timeout=60_000)

        check_again = sidebar.get_by_role("button", name="Check again").filter(visible=True)
        expect(check_again).to_be_visible(timeout=60_000)
        page.screenshot(path=str(tmp_path / f"first-read-not-found-{color_scheme}.png"))
        expect(sidebar.get_by_text("Couldn’t open this pull request")).to_be_visible()
        expect(
            sidebar.get_by_text(
                "GitHub says this pull request doesn’t exist, or the account can’t see it."
            )
        ).to_be_visible()
        expect(sidebar.get_by_role("combobox", name="GitHub account")).to_be_visible()
        expect(sidebar.get_by_text("Couldn’t open this repository")).to_have_count(0)
        expect(sidebar.get_by_text(re.compile("may not have access"))).to_have_count(0)

        answer_pull_request_reads(session.gh_binary)
        check_again.click()
        header_link = sidebar.get_by_role("link", name=f"Open {_REPO} #{_NUMBER} on GitHub")
        expect(header_link.filter(visible=True)).to_have_count(1, timeout=60_000)

        rate_limit_pull_request_reads(session.gh_binary)
        sidebar.get_by_role("button", name="Refresh pull request").filter(visible=True).click()
        refresh_failed = sidebar.get_by_role("alert").filter(
            has_text="Couldn’t refresh this pull request:"
        )
        expect(refresh_failed).to_be_visible(timeout=60_000)
        page.screenshot(path=str(tmp_path / f"later-read-rate-limited-{color_scheme}.png"))
        # With the read budget on, the page names the limit; GitHub's own states no reset time.
        expect(refresh_failed).to_contain_text(
            "GitHub is rate limiting the session’s host on github.com. Reads resume shortly."
        )
        expect(sidebar.get_by_text(_TITLE).first).to_be_visible()


def _visible_rings(box_shadow: str) -> list[tuple[float, int]]:
    """Each visible layer of a computed ``box-shadow``: its color's alpha and its spread in px.

    Chromium reports each layer as ``<color> 0px 0px 0px <spread>px``, the color as ``rgba(…)``,
    ``rgb(…)`` or a function with ``/ <alpha>``, such as ``oklab(0.94 -0.002 -0.006 / 0.5)``.
    """
    rings = []
    for layer in re.split(r"(?<=px),\s*", box_shadow):
        color, _, offsets = layer.rpartition(")")
        spread = int(offsets.split()[-1].removesuffix("px"))
        if "/" in color:
            alpha = float(color.rsplit("/", 1)[1])
        elif color.startswith("rgba("):
            alpha = float(color.rsplit(",", 1)[1])
        else:
            alpha = 1.0
        if alpha > 0 and spread > 0:
            rings.append((alpha, spread))
    return rings


@pytest.mark.parametrize("color_scheme", ["light", "dark"])
def test_a_section_tab_shows_keyboard_focus_as_a_soft_ring_alone(
    page: Page, built_spa: None, tmp_path: Path, color_scheme: Literal["light", "dark"]
) -> None:
    """A section tab with keyboard focus, after full screen's shortcut, shows it as a soft ring,
    without the solid border and outline that framed it."""
    page.emulate_media(color_scheme=color_scheme)
    with _pull_request_stack(tmp_path) as session:
        sidebar = _open_pull_request_list(page, session)
        _open_listed_pull_request(sidebar, _NUMBER)
        # A rail wide enough for the sections to show as tabs.
        set_rail_width(page, sidebar, 620)
        changes = sidebar.get_by_role("tab", name=re.compile(r"^Changes")).filter(visible=True)
        changes.click()
        expect(changes).to_have_attribute("aria-selected", "true")
        # The reader then takes the workspace full screen with its shortcut.
        page.keyboard.press("ControlOrMeta+Shift+F")
        expect(sidebar.get_by_role("button", name="Exit full screen")).to_be_visible()
        expect(changes).to_be_focused()
        # The arrow keys move between tabs, which marks the focus as the keyboard's.
        commits = sidebar.get_by_role("tab", name=re.compile(r"^Commits")).filter(visible=True)
        page.keyboard.press("ArrowLeft")
        expect(commits).to_be_focused()
        page.keyboard.press("ArrowRight")
        expect(changes).to_be_focused()
        expect(changes).to_have_attribute("aria-selected", "true")
        page.screenshot(
            path=str(tmp_path / f"section-tab-focus-{color_scheme}.png"), animations="disabled"
        )
        focus = changes.evaluate(
            """tab => {
                const style = getComputedStyle(tab);
                return {
                    focusVisible: tab.matches(":focus-visible"),
                    outline: style.outlineStyle,
                    border: style.borderTopColor,
                    ring: style.boxShadow,
                };
            }"""
        )
        assert focus["focusVisible"], focus
        assert focus["outline"] == "none", focus
        assert focus["border"] == "rgba(0, 0, 0, 0)", focus
        # One visible ring, 3 px wide, in a translucent color: soft, not a heavy frame.
        rings = _visible_rings(focus["ring"])
        assert len(rings) == 1, focus
        alpha, spread = rings[0]
        assert spread == 3 and 0 < alpha < 1, focus
        _assert_no_gh_call_failed(session.gh_binary)


# A revision that adds a file and a binary file and deletes another, as GitHub lists them.
_ADDED_AND_DELETED = {
    HEAD: {
        "files": [
            {"filename": "parser/strip.py", "status": "added", "additions": 2, "deletions": 0},
            {"filename": "parser/old.py", "status": "removed", "additions": 0, "deletions": 1},
            {"filename": "assets/logo.png", "status": "added", "additions": 0, "deletions": 0},
        ],
        "patch": (
            "diff --git a/parser/strip.py b/parser/strip.py\n"
            "new file mode 100644\n"
            "index 0000000..4b825dc\n"
            "--- /dev/null\n"
            "+++ b/parser/strip.py\n"
            "@@ -0,0 +1,2 @@\n"
            "+def strip(text):\n"
            "+    return text.strip()\n"
            "diff --git a/parser/old.py b/parser/old.py\n"
            "deleted file mode 100644\n"
            "index e69de29..0000000\n"
            "--- a/parser/old.py\n"
            "+++ /dev/null\n"
            "@@ -1,1 +0,0 @@\n"
            "-OLD = True\n"
            "diff --git a/assets/logo.png b/assets/logo.png\n"
            "new file mode 100644\n"
            "index 0000000..1b2c3d4\n"
            "Binary files /dev/null and b/assets/logo.png differ\n"
        ),
    }
}


def test_changes_marks_added_and_deleted_files_by_their_icon_alone(
    page: Page, built_spa: None, tmp_path: Path
) -> None:
    """An added or deleted file's header shows its change by icon, with no label beside its line
    counts, and so does an added binary file's, whose header has no diff to draw."""
    with _pull_request_stack(tmp_path, revisions=_ADDED_AND_DELETED) as session:
        sidebar = _open_pull_request_list(page, session)
        _open_listed_pull_request(sidebar, _NUMBER)
        sidebar.get_by_role("button", name="Full screen").click()
        sidebar.get_by_role("tab", name=re.compile(r"^Changes")).click()
        review = sidebar.get_by_test_id("diff-review")
        for path in ("parser/strip.py", "parser/old.py", "assets/logo.png"):
            expect(review.get_by_role("button", name=f"More actions for {path}")).to_be_visible(
                timeout=60_000
            )
        # The diffs' own header icons mark the text files.
        expect(review.locator('[data-change-icon="new"]')).to_have_count(1)
        expect(review.locator('[data-change-icon="deleted"]')).to_have_count(1)
        # The binary file's header marks it in the chevron's place.
        binary = review.locator('[data-github-file="assets/logo.png"]')
        expect(binary.get_by_role("img", name="Added")).to_be_visible()
        page.screenshot(path=str(tmp_path / "added-deleted.png"), animations="disabled")
        expect(review.get_by_text("Added", exact=True)).to_have_count(0)
        expect(review.get_by_text("Deleted", exact=True)).to_have_count(0)
        _assert_no_gh_call_failed(session.gh_binary)


_REMEMBERS_A_RECENT_LABEL = (
    "() => Object.keys(localStorage).some((key) => key.startsWith('omnigent:recent-labels'))"
)


@pytest.mark.parametrize("color_scheme", ["light", "dark"])
def test_a_label_added_once_shows_first_while_the_label_list_loads(
    page: Page, built_spa: None, tmp_path: Path, color_scheme: Literal["light", "dark"]
) -> None:
    """The label picker lists a label added before at once, while GitHub's list still loads."""
    page.emulate_media(color_scheme=color_scheme)
    with _pull_request_stack(tmp_path) as session:
        sidebar = _open_pull_request_list(page, session)
        _open_listed_pull_request(sidebar, _NUMBER)
        labels = sidebar.get_by_role("button", name="Edit labels").filter(visible=True)
        labels.click()
        page.get_by_role("option", name=re.compile("^automerge")).click()
        page.keyboard.press("Escape")
        expect(page.get_by_role("option", name=re.compile("^automerge"))).to_have_count(0)
        # The add is remembered once the host makes it.
        page.wait_for_function(_REMEMBERS_A_RECENT_LABEL, timeout=30_000)

        # A fresh page has no label list yet, and this one takes a while to answer.
        slow_label_list(session.gh_binary)
        page.reload()
        # The sidebar reopens on the PR's tab.
        edit_labels = sidebar.get_by_role("button", name="Edit labels").filter(visible=True)
        expect(edit_labels).to_be_visible(timeout=60_000)
        edit_labels.click()
        recent = page.get_by_role("group", name="Recent")
        expect(recent.get_by_role("option", name=re.compile("^automerge"))).to_be_visible(
            timeout=10_000
        )
        expect(page.get_by_text("Loading the rest of the labels…")).to_be_visible()
        expect(recent.get_by_role("option", name=re.compile("^automerge"))).to_have_attribute(
            "aria-checked", "true"
        )
        page.screenshot(path=str(tmp_path / f"recent-labels-{color_scheme}.png"))


def test_a_files_conversation_count_comes_before_its_line_counts(
    page: Page, built_spa: None, tmp_path: Path
) -> None:
    """A file's conversation count sits before its line counts, so the counts line up."""
    files = {"parser/split.py": "return text.split()", "parser/strip.py": "return text.strip()"}
    threads = [
        review_thread("T1", "parser/split.py", 2, "Why split here?"),
        review_thread("T2", "parser/split.py", 2, "And on empty input?"),
    ]
    revisions = {HEAD: _revision(files)}
    with _pull_request_stack(tmp_path, revisions=revisions, threads=threads) as session:
        sidebar = _open_pull_request_list(page, session)
        _open_listed_pull_request(sidebar, _NUMBER)
        sidebar.get_by_role("button", name="Full screen").click()
        sidebar.get_by_role("tab", name=re.compile(r"^Changes")).click()
        review = sidebar.get_by_test_id("diff-review")
        count = review.get_by_title("2 conversations")
        expect(count).to_be_visible(timeout=60_000)
        # The files' own line counts, in the diffs' headers, in file order.
        additions = review.locator("[data-additions-count]")
        expect(additions).to_have_count(2)
        page.screenshot(path=str(tmp_path / "conversation-count.png"))
        count_box = count.bounding_box()
        split_box, strip_box = additions.nth(0).bounding_box(), additions.nth(1).bounding_box()
        assert count_box and split_box and strip_box
        assert count_box["x"] + count_box["width"] <= split_box["x"]
        # With the count before them, both files' line counts end at the same place.
        split_end = split_box["x"] + split_box["width"]
        assert abs(split_end - (strip_box["x"] + strip_box["width"])) < 1
        _assert_no_gh_call_failed(session.gh_binary)


def _open_listed_pull_request(
    sidebar: Locator, number: int, list_root: Locator | None = None
) -> None:
    """Open ``number`` from the list on screen, or the one in ``list_root``; wait for its page."""
    url = f"https://github.com/{_REPO}/pull/{number}"
    row = (list_root or sidebar).locator(f'[data-pull-request-row="{url}"]')
    # A hidden tab keeps its list mounted, so only the row on screen opens here.
    row.filter(visible=True).locator("a").first.click()
    header_link = sidebar.get_by_role("link", name=f"Open {_REPO} #{number} on GitHub")
    expect(header_link.filter(visible=True)).to_have_count(1, timeout=60_000)


def test_a_pull_request_opened_from_the_list_shows_full_width_until_its_tab_shows_the_list(
    page: Page, built_spa: None, tmp_path: Path
) -> None:
    """The list folds on open; shown in one tab, it stays beside that tab's PRs, not another's."""
    others = {12: "Split words on any whitespace", 9: "Keep blank lines out of the output"}
    beside = page.get_by_test_id("workspace-pull-request-list-beside")
    with _pull_request_stack(tmp_path, others=others) as session:
        sidebar = _open_pull_request_list(page, session)
        expect(sidebar.locator("[data-pull-request-row]")).to_have_count(3, timeout=60_000)
        # Room for the list beside a pull request, so folding it is the tab's choice.
        sidebar.get_by_role("button", name="Full screen").click()
        _open_listed_pull_request(sidebar, 12)
        expect(beside.filter(visible=True)).to_have_count(0)
        show_list = sidebar.get_by_role("button", name="Show the pull request list")
        expect(show_list).to_have_attribute("aria-pressed", "false")

        show_list.click()
        expect(beside).to_be_visible()
        _open_listed_pull_request(sidebar, 9, beside)
        expect(beside).to_be_visible()

        # Another tab's list opens its pull request full width.
        sidebar = _open_pull_requests_app(page)
        _open_listed_pull_request(sidebar, _NUMBER)
        expect(beside.filter(visible=True)).to_have_count(0)

        # The first tab, named by its pull request's title, still shows its list.
        sidebar.get_by_role("tab", name=re.compile(rf"^{re.escape(others[9])}")).click()
        expect(beside).to_be_visible()
        _assert_no_gh_call_failed(session.gh_binary)


def test_a_long_pull_request_titles_tab_menu_keeps_a_menus_width(
    page: Page, built_spa: None, tmp_path: Path
) -> None:
    """A tab's menu cuts a long PR title short in its Close row, and names it in full on hover."""
    long_title = (
        "fix(web): drop the Find button from a pull request's Changes toolbar,"
        " as on the Diffs page"
    )
    with _pull_request_stack(tmp_path, others={12: long_title}) as session:
        sidebar = _open_pull_request_list(page, session)
        _open_listed_pull_request(sidebar, 12)
        tab = sidebar.get_by_role("tab", name=re.compile(rf"^{re.escape(long_title[:20])}"))
        tab.click(button="right")
        menu = page.get_by_role("menu")
        close = menu.get_by_role("menuitem", name=re.compile(r"^Close fix\(web\)"))
        expect(close).to_be_visible(timeout=10_000)
        page.screenshot(path=str(tmp_path / "tab-menu-light.png"))
        page.emulate_media(color_scheme="dark")
        page.screenshot(path=str(tmp_path / "tab-menu-dark.png"))
        # The menu's width stays a menu's, and the title is cut with an ellipsis.
        menu_box = menu.bounding_box()
        assert menu_box and menu_box["width"] <= 320, menu_box
        label = close.get_by_title(re.compile(r"^Close fix\(web\)"))
        expect(label).to_have_attribute("title", re.compile(re.escape(long_title)))
        assert label.evaluate("element => element.scrollWidth > element.clientWidth")
        assert label.evaluate("element => getComputedStyle(element).textOverflow") == "ellipsis"
        _assert_no_gh_call_failed(session.gh_binary)


def test_the_pull_requests_app_opens_the_sessions_only_pull_request(
    page: Page, built_spa: None, tmp_path: Path
) -> None:
    """The app opens the session's one PR, here its branch's, until the list is asked for."""
    with _pull_request_stack(tmp_path, linked=False) as session:
        # Import the branch's PR first: the app keeps its list when the list isn't imported yet.
        httpx.get(
            f"{session.base_url}/v1/sessions/{session.session_id}/resources/github",
            timeout=60.0,
            trust_env=False,
        ).raise_for_status()
        page.set_viewport_size({"width": 1440, "height": 900})
        page.goto(f"{session.base_url}/c/{session.session_id}")
        sidebar = _open_pull_requests_app(page)
        header_link = sidebar.get_by_role("link", name=f"Open {_REPO} #{_NUMBER} on GitHub")
        rows = sidebar.locator("[data-pull-request-row]").filter(visible=True)
        expect(header_link.filter(visible=True).or_(rows).first).to_be_visible(timeout=60_000)
        page.screenshot(path=str(tmp_path / "only-pull-request-light.png"))
        page.emulate_media(color_scheme="dark")
        page.screenshot(path=str(tmp_path / "only-pull-request-dark.png"))
        page.emulate_media(color_scheme="light")
        expect(header_link.filter(visible=True)).to_have_count(1)
        # Still the app: opening it again selects this tab rather than adding one.
        strip_tabs = sidebar.get_by_role("tablist", name="Workspace tabs").get_by_role("tab")
        tab_count = strip_tabs.count()
        assert tab_count > 0
        _open_pull_requests_app(page)
        expect(strip_tabs).to_have_count(tab_count)
        expect(header_link.filter(visible=True)).to_have_count(1)
        # Asked for, the list stays the list, and still after a reload.
        sidebar.get_by_role("button", name="Pull requests", exact=True).click()
        expect(rows).to_have_count(1, timeout=30_000)
        page.wait_for_timeout(3_000)
        expect(header_link.filter(visible=True)).to_have_count(0)
        page.reload()
        open_right_rail(page)
        expect(rows).to_have_count(1, timeout=60_000)
        page.wait_for_timeout(3_000)
        expect(header_link.filter(visible=True)).to_have_count(0)
        _assert_no_gh_call_failed(session.gh_binary)


def test_link_a_pr_and_the_command_palette_open_the_link_picker(
    page: Page, unlinked_pull_request_session: PullRequestSession
) -> None:
    """The list's Link a PR button and ⌘K both open the picker, which links a pasted PR."""
    session = unlinked_pull_request_session
    sidebar = _open_pull_request_list(page, session)
    link_button = sidebar.get_by_role("button", name="Link a PR", exact=True).first
    expect(link_button).to_be_enabled(timeout=60_000)
    link_button.click()
    picker = page.get_by_role("combobox", name="Link a pull request")
    expect(picker).to_be_focused(timeout=10_000)
    picker.press("Escape")
    expect(picker).to_have_count(0)
    expect(link_button).to_be_focused(timeout=10_000)

    page.keyboard.press("ControlOrMeta+k")
    palette = page.get_by_test_id("command-palette-input")
    expect(palette).to_be_focused(timeout=10_000)
    palette.fill("link a pull")
    page.get_by_role("option", name=re.compile(r"Link a pull request…")).click()
    expect(picker).to_be_focused(timeout=10_000)
    picker.fill(_PR_URL)
    picker.press("Enter")
    expect(picker).to_have_count(0, timeout=30_000)
    expect(_row_in_group(sidebar, "Open")).to_be_visible(timeout=60_000)
    _assert_no_gh_call_failed(session.gh_binary)


def test_a_row_rested_on_opens_its_changes_without_reading_them_again(
    page: Page, built_spa: None, tmp_path: Path
) -> None:
    """Resting on a list row reads its Changes ahead, so opening it shows them at once."""
    # A second PR keeps the app on its list, so nothing reads this PR's changes before the rest.
    with _pull_request_stack(tmp_path, others={12: "Split words on any whitespace"}) as session:
        _rest_on_a_row_then_open_it(page, session)


def _rest_on_a_row_then_open_it(page: Page, session: PullRequestSession) -> None:
    sidebar = _open_pull_request_list(page, session)
    row = _row_in_group(sidebar, "Open")
    expect(row).to_be_visible(timeout=60_000)
    full_screen = sidebar.get_by_role("button", name=re.compile(r"full screen$", re.IGNORECASE))
    full_screen.click()
    expect(full_screen).to_have_attribute("aria-pressed", "true")

    def changes_reads() -> list[list[str]]:
        files = f"repos/{_REPO}/pulls/{_NUMBER}/files?per_page=100"
        return [
            call["args"]
            for call in gh_calls(session.gh_binary)
            if (call["args"][:1] == ["api"] and files in call["args"])
            or (call["args"][:2] == ["pr", "diff"] and str(_NUMBER) in call["args"])
        ]

    assert changes_reads() == []
    row.get_by_text(_TITLE, exact=True).hover()
    # The row's files and patch, read through the host while the pointer rests on it.
    poll_until(lambda: len(changes_reads()) >= 2, timeout_s=30, interval_s=0.2)
    read_ahead = changes_reads()

    row.get_by_text(_TITLE, exact=True).click()
    changes = sidebar.get_by_role("tab", name=re.compile(r"^Changes"))
    changes.click()
    expect(changes).to_have_attribute("aria-selected", "true")
    drawn_line = sidebar.locator("diffs-container").get_by_text("return text.split()")
    expect(drawn_line.first).to_be_visible(timeout=5_000)
    expect(sidebar.get_by_text("parser/split.py").first).to_be_visible()
    # What it shows is what was read ahead: opening it asked the host for neither again.
    assert changes_reads() == read_ahead
    _assert_no_gh_call_failed(session.gh_binary)


def test_a_chat_pull_request_link_opens_its_menu(
    page: Page, pull_request_session: PullRequestSession
) -> None:
    """Right-clicking the agent's PR link opens the chat's menu: it leads with GitHub, as a click
    already shows the PR in a tab, and removes it from the session."""
    session = pull_request_session
    link = _open_chat_pull_request_link(page, session)
    link.click(button="right")
    menu = page.get_by_test_id("chat-pull-request-link-menu")
    expect(menu).to_be_visible(timeout=30_000)
    # The session links this PR already, so the menu offers removing it, and not linking it.
    remove = menu.get_by_role("menuitem", name="Remove from this session", exact=True)
    expect(menu.get_by_role("menuitem").last).to_have_accessible_name(
        "Remove from this session", timeout=30_000
    )
    link_item = menu.get_by_role("menuitem", name=re.compile(r"^Link to this session"))
    expect(link_item).to_have_count(0)
    # A click shows the PR in a sidebar tab, so the menu leads with GitHub and doesn't repeat it.
    expect(menu.get_by_role("menuitem").first).to_have_accessible_name("Open on GitHub")
    expect(menu.get_by_role("menuitem", name="Open in workspace sidebar")).to_have_count(0)
    expect(menu.get_by_role("menuitem", name="Copy GitHub link", exact=True)).to_be_visible()
    # Shift+F10 opens the same menu from the keyboard; Escape closes it and focus returns.
    page.keyboard.press("Escape")
    expect(menu).to_have_count(0)
    link.focus()
    page.keyboard.press("Shift+F10")
    expect(menu).to_be_visible(timeout=10_000)
    page.keyboard.press("Escape")
    expect(menu).to_have_count(0)
    expect(link).to_be_focused()
    # Removing the linked PR from the session unlinks it.
    link.click(button="right")
    expect(menu).to_be_visible(timeout=10_000)
    remove.click()
    expect(page.get_by_text(f"Removed {_REPO}#{_NUMBER} from this session")).to_be_visible(
        timeout=30_000
    )

    def linked_urls() -> list[str]:
        listed = httpx.get(
            f"{session.base_url}/v1/sessions/{session.session_id}/pull-requests",
            timeout=10.0,
            trust_env=False,
        )
        listed.raise_for_status()
        return [entry["url"] for entry in listed.json()["data"]]

    poll_until(lambda: linked_urls() == [], timeout_s=30, interval_s=0.2)
    # No longer linked, the menu offers linking it again and no removal.
    link.click(button="right")
    expect(menu).to_be_visible(timeout=30_000)
    link_item = menu.get_by_role("menuitem", name=re.compile(r"^Link to this session"))
    expect(link_item).to_be_visible(timeout=30_000)
    expect(link_item).not_to_have_attribute("aria-disabled", "true")
    expect(remove).to_have_count(0)
    _assert_no_gh_call_failed(session.gh_binary)


def test_a_chat_pull_request_link_shows_its_hover_card(
    page: Page, pull_request_session: PullRequestSession
) -> None:
    """Hovering the agent's PR link shows the PR's title and state, read through the host.

    The link takes the PR's state, and the card's action shows the PR in a sidebar tab.
    """
    session = pull_request_session
    # A link-only table column beside wide prose, which used to collapse a short link's column.
    prose = "Teaches the parser to strip input before splitting it into words for every caller"
    table = f"| PR | What |\n| --- | --- |\n| [#{_NUMBER}]({_PR_URL}) | {prose} |"
    httpx.post(
        f"{session.base_url}/v1/sessions/{session.session_id}/events",
        json={
            "type": "external_assistant_message",
            "data": {"agent": session.agent_name, "text": table},
        },
        timeout=10.0,
        trust_env=False,
    ).raise_for_status()
    link = _open_chat_pull_request_link(page, session)
    # The chat draws a plain link until the server's flags arrive, then the PR's; a hover on
    # the plain one would be lost with it, so the hover waits for the PR's state.
    expect(link).to_have_attribute("data-pull-request-state", "open", timeout=30_000)

    # In the table, the PR's link keeps one line in a column as wide as it, in its state's color.
    cell_link = page.locator('[data-streamdown="table-cell"] a[data-pull-request-state]').first
    expect(cell_link).to_have_attribute("data-pull-request-state", "open", timeout=30_000)
    assert cell_link.evaluate("el => el.getClientRects().length") == 1
    cell_width = cell_link.evaluate(
        'el => el.closest("[data-streamdown=\\"table-cell\\"]").clientWidth'
    )
    assert cell_width >= cell_link.evaluate("el => el.getBoundingClientRect().width")
    color = "el => getComputedStyle(el).color"
    assert cell_link.evaluate(color) == link.evaluate(color)
    link.hover()
    card = page.get_by_test_id("pull-request-reference-card")
    expect(card).to_be_visible(timeout=30_000)
    expect(card.get_by_test_id("pull-request-reference-card-title")).to_have_text(_TITLE)
    expect(card.get_by_test_id("pull-request-reference-card-state")).to_have_text("Open")
    # A click on the link opens the sidebar, so the card offers the PR's other place.
    expect(card.get_by_test_id("pull-request-reference-open-on-provider")).to_have_text(
        "Open on GitHub"
    )
    _assert_no_gh_call_failed(session.gh_binary)


def test_a_plain_click_on_a_chat_pull_request_link_shows_it_in_the_sidebar(
    page: Page, pull_request_session: PullRequestSession
) -> None:
    """A plain click on the agent's PR link shows the PR in a sidebar tab, not on GitHub.

    Choosing GitHub in Settings › General › Open pull requests in makes the same click open
    GitHub, and the hover card then offers the sidebar instead.
    """
    session = pull_request_session
    link = _open_chat_pull_request_link(page, session)
    expect(link).to_have_attribute("data-pull-request-state", "open", timeout=30_000)
    pages_before = len(page.context.pages)
    link.click()
    sidebar = page.get_by_role("complementary", name="Workspace")
    expect(sidebar.locator(".pr-page-header[data-sections]")).to_be_visible(timeout=60_000)
    expect(sidebar.get_by_role("link", name=f"Open {_REPO} #{_NUMBER} on GitHub")).to_be_visible(
        timeout=60_000
    )
    assert len(page.context.pages) == pages_before

    page.goto(f"{session.base_url}/settings/general#pull-request-open-destination")
    select = page.get_by_test_id("pull-request-open-destination-select")
    expect(select).to_have_text("Automatic (Omnigent)", timeout=30_000)
    select.click()
    page.get_by_test_id("pull-request-open-destination-github").click()
    expect(select).to_have_text("GitHub")

    page.goto(f"{session.base_url}/c/{session.session_id}")
    link = page.get_by_role("link", name="the fix")
    expect(link).to_have_attribute("data-pull-request-state", "open", timeout=60_000)
    page.context.route(
        _PR_URL,
        lambda route: route.fulfill(content_type="text/html", body=f"<title>{_TITLE}</title>"),
    )
    with page.context.expect_page(timeout=30_000) as opened:
        link.click()
    expect(opened.value).to_have_url(_PR_URL)
    expect(opened.value).to_have_title(_TITLE)
    opened.value.close()
    link.hover()
    card = page.get_by_test_id("pull-request-reference-card")
    card.get_by_test_id("pull-request-reference-open-in-sidebar").click()
    sidebar = page.get_by_role("complementary", name="Workspace")
    expect(sidebar.get_by_role("link", name=f"Open {_REPO} #{_NUMBER} on GitHub")).to_be_visible(
        timeout=60_000
    )
    _assert_no_gh_call_failed(session.gh_binary)


@pytest.mark.parametrize("color_scheme", ["light", "dark"])
def test_a_description_image_loads_through_the_host(
    page: Page, built_spa: None, tmp_path: Path, color_scheme: Literal["light", "dark"]
) -> None:
    """An image uploaded to the PR's description loads through the session's host, which
    follows github.com's redirect to its user-asset bucket, sending the token to github.com
    alone."""
    asset = "0f1e2d3c-aaaa-bbbb-cccc-000000000001"
    body = f"Before and after:\n\n![The new layout]({attachment_url(asset)})"
    page.emulate_media(color_scheme=color_scheme)
    with (
        github_attachments(tmp_path / "attachments") as attachments,
        _pull_request_stack(tmp_path, body=body, host_env=attachments.env) as session,
    ):
        # The app opens the session's only PR, so its description loads once.
        page.set_viewport_size({"width": 1440, "height": 900})
        page.goto(f"{session.base_url}/c/{session.session_id}")
        sidebar = _open_pull_requests_app(page)
        image = sidebar.get_by_role("img", name="The new layout").filter(visible=True)
        expect(image).to_have_attribute("src", re.compile(r"^blob:"), timeout=60_000)
        expect(sidebar.get_by_text("Couldn't load this image.")).to_have_count(0)
        assert image.evaluate("(element) => element.naturalWidth") == 240
        assert attachments.requests == [
            ("github.com", f"/user-attachments/assets/{asset}", True),
            ("github-production-user-asset-6210df.s3.amazonaws.com", f"/1/{asset}.png", False),
        ]
        if shots := os.environ.get("SHOTS_DIR"):
            image.scroll_into_view_if_needed()
            sidebar.screenshot(
                path=f"{shots}/description-image-{os.environ.get('SHOTS_LABEL', 'after')}"
                f"-{color_scheme}.png",
                animations="disabled",
            )
        _assert_no_gh_call_failed(session.gh_binary)


def test_a_link_to_another_pr_in_a_description_opens_it_in_its_own_tab(
    page: Page, built_spa: None, tmp_path: Path
) -> None:
    """A plain click on a description's link to another PR shows that PR in a sidebar tab of
    its own, not on GitHub; clicking it again from the first PR selects that same tab, and a
    link to its Files moves that tab to Changes."""
    other = 12
    others = {other: "Split words on any whitespace"}
    other_url = f"https://github.com/{_REPO}/pull/{other}"
    body = f"Follows up on [the split fix]({other_url}), see [its files]({other_url}/files)."
    with _pull_request_stack(tmp_path, others=others, body=body) as session:
        sidebar = _open_pull_request_list(page, session)
        _open_listed_pull_request(sidebar, _NUMBER)
        tabs = sidebar.locator("[data-workspace-tab-id]")
        selected = sidebar.locator('[data-workspace-tab-id][aria-selected="true"]')
        first_tab = selected.get_attribute("data-workspace-tab-id")
        tab_count = tabs.count()
        link = sidebar.get_by_role("link", name=re.compile("^the split fix"))
        link = link.filter(visible=True)
        expect(link).to_have_accessible_description(
            "Opens in the workspace sidebar", timeout=60_000
        )
        pages_before = len(page.context.pages)

        link.click()
        other_header = sidebar.get_by_role("link", name=f"Open {_REPO} #{other} on GitHub")
        expect(other_header.filter(visible=True)).to_have_count(1, timeout=60_000)
        expect(tabs).to_have_count(tab_count + 1)
        other_tab = selected.get_attribute("data-workspace-tab-id")
        assert other_tab not in (None, first_tab)
        # The link's hover card doesn't open over the new tab, which hides the link.
        page.wait_for_timeout(600)
        expect(page.get_by_test_id("pull-request-reference-card")).to_have_count(0)
        page.screenshot(path=str(tmp_path / "description-link-own-tab.png"), animations="disabled")

        sidebar.locator(f'[data-workspace-tab-id="{first_tab}"]').click()
        expect(selected).to_have_attribute("data-workspace-tab-id", first_tab or "")
        link.click()
        expect(selected).to_have_attribute("data-workspace-tab-id", other_tab or "")
        expect(tabs).to_have_count(tab_count + 1)

        # Its tab is open on Overview; a link to its Files moves that same tab to Changes.
        sidebar.locator(f'[data-workspace-tab-id="{first_tab}"]').click()
        sidebar.get_by_role("link", name=re.compile("^its files")).filter(visible=True).click()
        expect(selected).to_have_attribute("data-workspace-tab-id", other_tab or "")
        expect(tabs).to_have_count(tab_count + 1)
        # The header may fold its sections into a picker, so this checks the section shown.
        changes = sidebar.get_by_role("tabpanel", name=re.compile(r"^Changes"))
        expect(changes.filter(visible=True)).to_have_count(1, timeout=30_000)
        assert len(page.context.pages) == pages_before
        _assert_no_gh_call_failed(session.gh_binary)


def test_all_pull_requests_from_a_linked_pr_tab_stays_in_that_tab(
    page: Page, pull_request_session: PullRequestSession, tmp_path: Path
) -> None:
    """A PR tab opened from a chat link, with no list beside it, steps to all pull requests in
    the same tab rather than opening another; Back returns to the PR."""
    link = _open_chat_pull_request_link(page, pull_request_session)
    # A plain click shows the PR in a sidebar tab.
    link.click()
    sidebar = page.get_by_role("complementary", name="Workspace")
    header = sidebar.locator(".pr-page-header[data-sections]")
    expect(header).to_be_visible(timeout=60_000)
    tabs = sidebar.locator("[data-workspace-tab-id]")
    selected = sidebar.locator('[data-workspace-tab-id][aria-selected="true"]')
    expect(selected).to_have_count(1)
    tab_count = tabs.count()
    pull_tab = selected.get_attribute("data-workspace-tab-id")
    page.screenshot(path=str(tmp_path / "linked-pr-tab.png"), animations="disabled")

    header.get_by_role("button", name="Pull requests", exact=True).click()
    expect(_row_in_group(sidebar, "Open")).to_be_visible(timeout=60_000)
    expect(tabs).to_have_count(tab_count)
    expect(selected).to_have_attribute("data-workspace-tab-id", pull_tab or "")
    page.screenshot(path=str(tmp_path / "all-pull-requests-same-tab.png"), animations="disabled")

    sidebar.get_by_role("group", name="Workspace history").get_by_role(
        "button", name=re.compile("^Back")
    ).click()
    expect(header).to_be_visible(timeout=30_000)
    expect(selected).to_have_attribute("data-workspace-tab-id", pull_tab or "")
    expect(tabs).to_have_count(tab_count)
    _assert_no_gh_call_failed(pull_request_session.gh_binary)


def test_changes_keeps_the_previous_push_until_the_new_one_loads(
    page: Page, pull_request_session: PullRequestSession, tmp_path: Path
) -> None:
    """Changes' file count is a ring of the files marked viewed; after a push, Changes shows
    the previous push's files marked Outdated, then the new ones."""
    session = pull_request_session
    sidebar = _open_pull_request_list(page, session)
    row = _row_in_group(sidebar, "Open")
    expect(row).to_be_visible(timeout=60_000)
    # Full screen gives the header room for its tabs, so Changes isn't folded into a picker,
    # or moving as the header fits, when it's clicked.
    full_screen = sidebar.get_by_role("button", name=re.compile(r"full screen$", re.IGNORECASE))
    full_screen.click()
    expect(full_screen).to_have_attribute("aria-pressed", "true")
    # The title opens the PR; a click elsewhere on the row only selects it.
    row.get_by_text(_TITLE, exact=True).click()
    changes = sidebar.get_by_role("tab", name=re.compile(r"^Changes"))
    changes.click()
    expect(changes).to_have_attribute("aria-selected", "true")
    expect(sidebar.get_by_text("parser/split.py").first).to_be_visible(timeout=60_000)
    # Only a push whose patch has loaded is kept, and the file list can land before the patch.
    drawn_line = sidebar.locator("diffs-container").get_by_text("return text.split()")
    expect(drawn_line.first).to_be_visible(timeout=60_000)

    # The toolbar leads with its filters; the file count after them is a ring of the PR's files
    # marked viewed, and counts down once a mark is cleared.
    toolbar = sidebar.get_by_role("toolbar", name="Diff review")
    expect(toolbar.locator(":scope > :first-child")).to_have_accessible_name(
        "Filter changed files"
    )
    expect(toolbar.locator('[data-slot="separator"] + *')).to_have_attribute(
        "data-testid", "diff-review-file-count"
    )
    viewed_count = toolbar.get_by_test_id("diff-review-file-count").get_by_role("progressbar")
    progress = toolbar.get_by_test_id("diff-review-viewed-progress")
    expect(toolbar.get_by_role("progressbar")).to_have_count(1)
    expect(viewed_count).to_have_accessible_name("0 of 1 file viewed")
    viewed = sidebar.get_by_role("button", name="Viewed parser/split.py")
    viewed.click()
    expect(viewed_count).to_have_accessible_name("1 of 1 file viewed")
    expect(progress).to_have_text("1 / 1 viewed")
    viewed.click()
    expect(viewed_count).to_have_accessible_name("0 of 1 file viewed")
    expect(drawn_line.first).to_be_visible()

    # The new push's files and patch wait in the browser until the test lets them through.
    parked: list[Route] = []

    def park_the_new_push(route: Route) -> None:
        if _PUSHED_HEAD.encode() in (route.request.post_data_buffer or b""):
            parked.append(route)
        else:
            route.continue_()

    page.route(
        re.compile(r"WorkspaceService/(ListPullRequestFiles|GetPullRequestDiff)$"),
        park_the_new_push,
    )
    # The page's own polling finds the new head and reads its files and patch. Route handlers
    # run only inside Playwright calls, so the wait steps through the page's own timer.
    push(session.gh_binary, _PUSHED_HEAD)
    deadline = time.monotonic() + 90
    while len(parked) < 2:
        assert time.monotonic() < deadline, "the new push's files and patch were never read"
        page.wait_for_timeout(200)

    expect(sidebar.get_by_text("Updating to the latest push…")).to_be_visible(timeout=30_000)
    expect(sidebar.get_by_text("Outdated", exact=True)).to_be_visible()
    expect(sidebar.get_by_text("parser/split.py").first).to_be_visible()
    expect(drawn_line.first).to_be_visible()
    expect(sidebar.get_by_text("Loading changes…")).to_have_count(0)
    page.screenshot(
        path=str(tmp_path / "changes-previous-push-outdated.png"), animations="disabled"
    )

    for route in parked:
        route.continue_()
    expect(sidebar.get_by_text("parser/strip.py").first).to_be_visible(timeout=60_000)
    expect(sidebar.get_by_text("parser/split.py")).to_have_count(0)
    expect(sidebar.get_by_text("Outdated", exact=True)).to_have_count(0)
    expect(sidebar.get_by_text("Updating to the latest push…")).to_have_count(0)
    page.screenshot(path=str(tmp_path / "changes-latest-push.png"), animations="disabled")
    _assert_no_gh_call_failed(session.gh_binary)


_NEW_GUIDE = "docs/GUIDE.md"
# A PR that adds a Markdown file: its patch is the whole file, and the base has no such file.
_ADDS_A_GUIDE = {
    HEAD: {
        "files": [{"filename": _NEW_GUIDE, "status": "added", "additions": 3, "deletions": 0}],
        "patch": (
            f"diff --git a/{_NEW_GUIDE} b/{_NEW_GUIDE}\n"
            "new file mode 100644\n"
            "index 0000000..3b18e51\n"
            "--- /dev/null\n"
            f"+++ b/{_NEW_GUIDE}\n"
            "@@ -0,0 +1,3 @@\n"
            "+# Splitting guide\n"
            "+\n"
            "+Strip the input before splitting it.\n"
        ),
    }
}


def test_an_added_markdown_files_rich_diff_shows_the_whole_file(
    page: Page, built_spa: None, tmp_path: Path
) -> None:
    """A file the PR adds shows as a rich diff from its patch, which holds all of it."""
    with _pull_request_stack(tmp_path, revisions=_ADDS_A_GUIDE) as session:
        sidebar = _open_pull_request_list(page, session)
        row = _row_in_group(sidebar, "Open")
        expect(row).to_be_visible(timeout=60_000)
        sidebar.get_by_role("button", name=re.compile(r"full screen$", re.IGNORECASE)).click()
        row.get_by_text(_TITLE, exact=True).click()
        changes = sidebar.get_by_role("tab", name=re.compile(r"^Changes"))
        changes.click()
        expect(changes).to_have_attribute("aria-selected", "true")
        sidebar.get_by_role("button", name=f"Rich diff of {_NEW_GUIDE}").click(timeout=60_000)

        preview = sidebar.get_by_test_id("markdown-diff-preview")
        expect(preview.locator("[data-markdown-diff-complete]")).to_have_count(1, timeout=60_000)
        expect(preview.get_by_role("heading", name="Splitting guide")).to_be_visible()
        expect(preview.get_by_text("Strip the input before splitting it.")).to_be_visible()
        expect(sidebar.get_by_text("Couldn't load this file's full text")).to_have_count(0)
        expect(sidebar.get_by_role("button", name=re.compile(r"^Retry loading"))).to_have_count(0)
        page.screenshot(path=str(tmp_path / "added-markdown-rich-diff.png"), animations="disabled")
        # The file's text came from its patch: the host never read the PR's revisions for it.
        reads = [call["args"] for call in gh_calls(session.gh_binary)]
        assert not [
            args
            for args in reads
            if any("/compare/" in arg or "/contents/" in arg for arg in args)
        ]
        _assert_no_gh_call_failed(session.gh_binary)


def test_a_narrow_changes_toolbar_gathers_its_filters_and_views_into_diff_options(
    page: Page, pull_request_session: PullRequestSession, tmp_path: Path
) -> None:
    """In a narrow rail, Changes' toolbar keeps the counts and the tree, and its filters and
    view toggles move into Diff options. Find has no button there; ⌘F opens it."""
    session = pull_request_session
    sidebar = _open_pull_request_list(page, session)
    row = _row_in_group(sidebar, "Open")
    expect(row).to_be_visible(timeout=60_000)
    row.get_by_text(_TITLE, exact=True).click()
    set_rail_width(page, sidebar, 360)
    sections = sidebar.get_by_role("combobox", name=re.compile("section", re.IGNORECASE))
    changes_tab = sidebar.get_by_role("tab", name=re.compile(r"^Changes"))
    # The header shows its tabs, or at this width folds them into a picker, once the PR loads.
    expect(changes_tab.or_(sections)).to_be_visible(timeout=60_000)
    if changes_tab.is_visible():
        changes_tab.click()
    else:
        sections.click()
        page.get_by_role("option", name=re.compile(r"^Changes")).click()
    toolbar = sidebar.get_by_role("toolbar", name="Diff review")
    expect(toolbar.get_by_test_id("diff-review-viewed-progress")).to_have_text(
        "0 / 1 viewed", timeout=60_000
    )
    toolbar.screenshot(path=str(tmp_path / "pull-request-toolbar-360.png"), animations="disabled")
    for gathered in ("Filter changed files", "Hide whitespace changes", "More view options"):
        expect(toolbar.get_by_role("button", name=gathered)).to_have_count(0)
    expect(toolbar.get_by_role("button", name="Find in changes")).to_have_count(0)
    # With the toolbar's button gone, ⌘F opens find while the reader works in the diff.
    sidebar.get_by_test_id("diff-review").get_by_text("return text.split()").first.click()
    page.keyboard.press("ControlOrMeta+f")
    find = page.get_by_test_id("diff-review-find-input")
    expect(find).to_be_focused()
    find.press("Escape")
    expect(find).to_be_hidden()

    options = toolbar.get_by_role("button", name="Diff options")
    options.click()
    menu = page.get_by_role("menu", name="Diff options")
    skip_tests = menu.get_by_role("menuitemradio", name="Skip test files")
    skip_tests.click()
    # The menu stays open to show the choice, as the filter menu does on a wide review.
    expect(skip_tests).to_have_attribute("aria-checked", "true")
    expect(menu).to_be_visible()
    page.screenshot(path=str(tmp_path / "pull-request-diff-options.png"), animations="disabled")
    page.keyboard.press("Escape")
    expect(menu).to_have_count(0)
    # The filter shows on the button that now holds it.
    expect(options).to_have_attribute("data-state", "on")
    _assert_no_gh_call_failed(session.gh_binary)


_TEST_FILE = "tests/test_split.py"


@pytest.fixture
def tested_pull_request_session(built_spa: None, tmp_path: Path) -> Iterator[PullRequestSession]:
    """The same host and linked PR, changing a source file and its test."""
    revisions = {
        HEAD: _revision(
            {"parser/split.py": "return text.split()", _TEST_FILE: "assert split('a b')"}
        )
    }
    with _pull_request_stack(tmp_path, revisions=revisions) as session:
        yield session


def test_changes_keeps_its_file_filters_across_overview_and_history(
    page: Page, tested_pull_request_session: PullRequestSession, tmp_path: Path
) -> None:
    """Changes filtered to test files still shows only them after Overview, and after Back."""
    session = tested_pull_request_session
    sidebar = _open_pull_request_list(page, session)
    row = _row_in_group(sidebar, "Open")
    expect(row).to_be_visible(timeout=60_000)
    # Full screen gives the header room for its tabs, so they aren't folded into a picker.
    full_screen = sidebar.get_by_role("button", name=re.compile(r"full screen$", re.IGNORECASE))
    full_screen.click()
    expect(full_screen).to_have_attribute("aria-pressed", "true")
    row.get_by_text(_TITLE, exact=True).click()
    overview = sidebar.get_by_role("tab", name="Overview")
    changes = sidebar.get_by_role("tab", name=re.compile(r"^Changes"))
    changes.click()
    source = sidebar.get_by_text("parser/split.py")
    test_file = sidebar.get_by_text(_TEST_FILE)
    expect(source.first).to_be_visible(timeout=60_000)
    expect(test_file.first).to_be_visible()

    sidebar.get_by_role("button", name="Filter changed files").click()
    page.get_by_role("menuitemradio", name="Show only test files").click()
    page.keyboard.press("Escape")
    expect(source).to_have_count(0)
    expect(test_file.first).to_be_visible()

    def expect_only_the_test_file() -> None:
        expect(changes).to_have_attribute("aria-selected", "true")
        expect(test_file.first).to_be_visible(timeout=30_000)
        expect(source).to_have_count(0)

    overview.click()
    expect(overview).to_have_attribute("aria-selected", "true")
    expect(test_file).to_have_count(0)
    changes.click()
    expect_only_the_test_file()
    page.screenshot(path=str(tmp_path / "changes-after-overview.png"), animations="disabled")

    overview.click()
    expect(overview).to_have_attribute("aria-selected", "true")
    sidebar.get_by_role("group", name="Workspace history").get_by_role(
        "button", name="Back"
    ).click()
    expect_only_the_test_file()
    page.screenshot(path=str(tmp_path / "changes-after-back.png"), animations="disabled")
    _assert_no_gh_call_failed(session.gh_binary)


# gh's active account, a managed user's, and the user's own account beside it.
_MANAGED_LOGIN = "mona-cat_octo"
_OTHER_LOGIN = "monacat"


@pytest.fixture
def managed_user_pull_request_session(
    built_spa: None, tmp_path: Path
) -> Iterator[PullRequestSession]:
    """The linked PR, on a host whose gh is signed in to two accounts, a managed user's active."""
    with _pull_request_stack(
        tmp_path, login=_MANAGED_LOGIN, other_logins=[_OTHER_LOGIN]
    ) as session:
        yield session


def test_the_header_names_a_managed_users_account_and_offers_the_other(
    page: Page, managed_user_pull_request_session: PullRequestSession
) -> None:
    """The PR page's header names gh's active account, a managed user's login, and its menu
    offers the host's other account."""
    session = managed_user_pull_request_session
    sidebar = _open_pull_request_list(page, session)
    row = _row_in_group(sidebar, "Open")
    expect(row).to_be_visible(timeout=60_000)
    row.get_by_text(_TITLE, exact=True).click()
    account = sidebar.get_by_role("button", name=f"Changes as @{_MANAGED_LOGIN}. Change")
    expect(account).to_be_visible(timeout=60_000)
    expect(sidebar.get_by_text("Account unknown")).to_have_count(0)
    account.click()
    menu = page.get_by_role("menu")
    expect(
        menu.get_by_role("menuitemradio", name=re.compile(rf"@{_MANAGED_LOGIN}"))
    ).to_be_visible(timeout=10_000)
    expect(
        menu.get_by_role("menuitemradio", name=re.compile(rf"@{_OTHER_LOGIN}\b"))
    ).to_be_visible()
    page.keyboard.press("Escape")
    _assert_no_gh_call_failed(session.gh_binary)


def test_the_header_says_why_it_offers_no_switch_with_one_account(
    page: Page, pull_request_session: PullRequestSession
) -> None:
    """Through a real host whose gh lists one account: the header names it as the only one."""
    session = pull_request_session
    sidebar = _open_pull_request_list(page, session)
    row = _row_in_group(sidebar, "Open")
    expect(row).to_be_visible(timeout=60_000)
    row.get_by_text(_TITLE, exact=True).click()
    label = sidebar.get_by_label("Changes as @contributor", exact=True)
    expect(label).to_be_visible(timeout=60_000)
    expect(label).to_have_attribute(
        "aria-description", "The only GitHub account this session's host offers"
    )
    expect(sidebar.get_by_role("button", name=re.compile(r"^Changes as"))).to_have_count(0)
    _assert_no_gh_call_failed(session.gh_binary)


def test_a_sub_agents_pr_points_to_the_sub_agent_that_linked_it(
    page: Page, sub_agent_pull_request_session: SubAgentPullRequestSession
) -> None:
    """A PR only a sub-agent links says so in its parent's panel, with a way to open that
    sub-agent's session and the PR on GitHub, instead of an error."""
    session = sub_agent_pull_request_session
    sidebar = _open_pull_request_list(page, session.parent)
    row = _row_in_group(sidebar, "Open")
    expect(row).to_be_visible(timeout=60_000)
    row.get_by_text(_TITLE, exact=True).click()
    state = sidebar.get_by_role("status").filter(
        has_text=f"{_SUB_AGENT_NAME} linked this pull request."
    )
    expect(state).to_be_visible(timeout=60_000)
    expect(state.get_by_role("link", name="Open on GitHub")).to_have_attribute("href", _PR_URL)
    not_linked = page.get_by_text("This pull request is not associated with the session")
    expect(not_linked).to_have_count(0)
    state.get_by_role("button", name=f"Open {_SUB_AGENT_NAME}").click()
    expect(page).to_have_url(re.compile(rf"/c/{session.sub_agent_id}(?:[/?#]|$)"), timeout=30_000)


def _without_pull_requests_v2(route: Route) -> None:
    """Answer ``/v1/info`` as a server with ``pull_requests_v2`` off."""
    response = route.fetch()
    info = response.json()
    info["features"] = {**(info.get("features") or {}), "pull_requests_v2": False}
    route.fulfill(response=response, json=info)


def _open_classic_pull_requests_app(page: Page) -> Locator:
    """Open the Pull Requests app in a new sidebar tab of the session on screen; return it."""
    open_right_rail(page)
    sidebar = page.get_by_role("complementary", name="Workspace")
    expect(sidebar.get_by_role("group", name="Workspace history")).to_be_visible(timeout=60_000)
    sidebar.get_by_role("button", name="New tab", exact=True).click()
    picker = sidebar.get_by_role("combobox", name="Open an app in this tab")
    expect(picker).to_be_focused(timeout=10_000)
    sidebar.get_by_role("option", name=re.compile(r"^Pull Requests Review")).click()
    return sidebar


def test_the_classic_page_shows_with_pull_requests_v2_off(
    page: Page, pull_request_session: PullRequestSession
) -> None:
    """The tabs sidebar stays, but its PR tab is the classic page, even on a capable host."""
    page.route("**/v1/info", _without_pull_requests_v2)
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(f"{pull_request_session.base_url}/c/{pull_request_session.session_id}")
    sidebar = _open_classic_pull_requests_app(page)
    # The classic list shows the PR as a button in a list; the new list shows it as a row.
    name = f"{_REPO} #{_NUMBER} — {_TITLE}"
    classic_list = sidebar.get_by_role("list", name="Pull requests")
    expect(classic_list.get_by_role("button", name=name, exact=True)).to_be_visible(timeout=60_000)
    expect(sidebar.get_by_role("row", name=name, exact=True)).to_have_count(0)
    expect(sidebar.locator(".pr-page-header[data-sections]")).to_have_count(0)
    _assert_no_gh_call_failed(pull_request_session.gh_binary)


def test_a_checkout_without_a_remote_says_so_instead_of_pointing_at_sign_in(
    page: Page, built_spa: None, tmp_path: Path
) -> None:
    """With no remote there's no repository to look up, so the panel says that, not sign-in."""
    page.route("**/v1/info", _without_pull_requests_v2)
    with _pull_request_stack(tmp_path, linked=False, remote=False) as session:
        page.set_viewport_size({"width": 1440, "height": 900})
        page.goto(f"{session.base_url}/c/{session.session_id}")
        sidebar = _open_classic_pull_requests_app(page)
        expect(sidebar.get_by_text("This checkout has no remote", exact=True)).to_be_visible(
            timeout=60_000
        )
        expect(sidebar.get_by_text("git remote add origin <url>", exact=True)).to_be_visible()
        expect(sidebar.get_by_role("combobox", name=re.compile("GitHub account"))).to_have_count(0)
        # The host skipped gh's sign-in check, which no account choice could change.
        calls = gh_calls(session.gh_binary)
        assert not [call for call in calls if call["args"][:2] == ["auth", "status"]]


def _override_ui_flag(page: Page, label: str, choice: str) -> None:
    """Choose ``choice`` for ``label`` in ⌘K's UI flag picker, and wait for the page to reload."""
    run_palette_command(page, "Override UI feature flag", "Override UI feature flag")
    flags = page.get_by_role("combobox", name="UI feature flags")
    expect(flags).to_be_visible(timeout=10_000)
    flags.fill(label)
    page.get_by_role("option", name=re.compile(rf"^{re.escape(label)}")).click()
    expect(page.get_by_role("combobox", name="Choose a value")).to_be_visible()
    with page.expect_navigation(timeout=30_000):
        page.get_by_role("option", name=re.compile(rf"^{re.escape(choice)}\b")).click()


def test_ui_flag_overrides_turn_on_the_tabs_sidebar_and_the_new_pull_request_page(
    page: Page, built_spa: None, tmp_path: Path
) -> None:
    """On a server with both off, ⌘K's overrides turn each on, survive a reload, and go back."""
    features = "workspace_api_server_access,quick_pick_palette"
    name = f"{_REPO} #{_NUMBER} — {_TITLE}"
    # The tabs sidebar's Back and Forward; the classic rail has no history.
    tabs = page.get_by_role("group", name="Workspace history")
    with _pull_request_stack(tmp_path, features=features) as session:
        page.set_viewport_size({"width": 1440, "height": 900})
        page.goto(f"{session.base_url}/c/{session.session_id}")
        expect(page.get_by_test_id("composer-pr-link")).to_be_visible(timeout=60_000)
        open_right_rail(page)
        expect(tabs).to_have_count(0)

        # Pull Requests v2 is still off.
        _override_ui_flag(page, "Workspace sidebar v2", "On")
        sidebar = _open_pull_requests_app(page)
        expect(tabs).to_be_visible()
        classic_list = sidebar.get_by_role("list", name="Pull requests")
        expect(classic_list.get_by_role("button", name=name, exact=True)).to_be_visible(
            timeout=60_000
        )

        # The new page opens the session's only pull request, as the classic panel does.
        _override_ui_flag(page, "Pull Requests v2", "On")
        sidebar = _open_pull_requests_app(page)
        header_link = sidebar.get_by_role("link", name=f"Open {_REPO} #{_NUMBER} on GitHub")
        expect(header_link.filter(visible=True)).to_have_count(1, timeout=60_000)

        # Automatic follows the server again, with both off.
        _override_ui_flag(page, "Pull Requests v2", "Automatic")
        _override_ui_flag(page, "Workspace sidebar v2", "Automatic")
        expect(page.get_by_test_id("composer-pr-link")).to_be_visible(timeout=60_000)
        open_right_rail(page)
        expect(tabs).to_have_count(0)
        _assert_no_gh_call_failed(session.gh_binary)


def test_an_empty_list_links_a_pasted_pr_in_place(
    page: Page, unlinked_pull_request_session: PullRequestSession
) -> None:
    """With no PR linked or on the branch, Link a PR opens a field in place, Escape inside the
    sidebar closes it, and a pasted link links the PR through the host."""
    session = unlinked_pull_request_session
    take_pull_request_off_branch(session.gh_binary)
    sidebar = _open_pull_request_list(page, session)
    link_button = sidebar.get_by_role("button", name="Link a PR", exact=True).last
    link_button.click()
    field = sidebar.get_by_role("textbox", name="Pull request link or number")
    expect(field).to_be_focused(timeout=10_000)
    # Escape closes the field and gives the keyboard back to the button.
    field.press("Escape")
    expect(link_button).to_be_focused(timeout=10_000)
    link_button.click()
    expect(field).to_be_focused(timeout=10_000)
    field.fill(_PR_URL)
    field.press("Enter")
    expect(_row_in_group(sidebar, "Open")).to_be_visible(timeout=60_000)
    expect(field).to_have_count(0)
    _assert_no_gh_call_failed(session.gh_binary, branch_pull_request=False)


@pytest.fixture(autouse=True)
def _no_live_github(page: Page) -> None:
    """Nothing in these journeys may reach github.com from the browser."""
    page.context.route(re.compile(r"^https://(api\.)?github\.com/"), lambda route: route.abort())
