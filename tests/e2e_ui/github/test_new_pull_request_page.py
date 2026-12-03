"""E2E: the new pull request page and list, on a host that serves the pull request methods.

The page reads only through the workspace API, so this runs its own server, with
``workspace_api_server_access``, ``workspace_sidebar_v2`` and ``pull_requests_v2`` on, and a
real host whose ``gh`` is the stand-in in ``_pull_request_page_gh.py``. A draft PR's list row
marks it ready through the host, and the list's Link a PR button and ⌘K open the link picker,
which links a pasted PR through the host. A PR link in the chat opens a menu that shows the PR
in a sidebar tab. A push while Changes is open keeps the previous push's changes, marked
Outdated, until the new ones load. With ``pull_requests_v2`` off, the same host's session shows
the classic page in the tabs sidebar. On a server with sidebar v2 and Pull Requests v2 off,
⌘K's UI flag overrides turn each on, with floating panes, and Automatic turns them off again.
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
from playwright.sync_api import Locator, Page, Route, expect

from tests._helpers.polling import poll_until
from tests._helpers.server_runner import server_runner
from tests.e2e_ui._quick_pick_palette import run_palette_command
from tests.e2e_ui.conftest import _BUILD_OUTPUT, open_right_rail
from tests.e2e_ui.github._gh_shim import gh_calls
from tests.e2e_ui.github._pull_request_page_gh import (
    HEAD,
    fake_state,
    pull_request_config,
    push,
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


def _revision(path: str, line: str) -> dict[str, object]:
    patch = (
        f"diff --git a/{path} b/{path}\n"
        "index e69de29..4b825dc 100644\n"
        f"--- a/{path}\n"
        f"+++ b/{path}\n"
        "@@ -1,1 +1,2 @@\n"
        " def split(text):\n"
        f"+    {line}\n"
    )
    files = [{"filename": path, "status": "modified", "additions": 1, "deletions": 0}]
    return {"files": files, "patch": patch}


_REVISIONS = {
    HEAD: _revision("parser/split.py", "return text.split()"),
    _PUSHED_HEAD: _revision("parser/strip.py", "return text.strip().split()"),
}


_FEATURES = "workspace_api_server_access,workspace_sidebar_v2,pull_requests_v2"


@contextmanager
def _pull_request_stack(
    tmp_path: Path, *, draft: bool = False, linked: bool = True, features: str = _FEATURES
) -> Iterator[PullRequestSession]:
    """A session on a real host, in a checkout of the PR's branch.

    :param draft: Whether the PR starts as a draft.
    :param linked: Whether the PR starts linked to the session.
    :param features: The server's ``OMNIGENT_FEATURES``.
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
        subprocess.run(["git", *args], check=True, capture_output=True)
    binary = tmp_path / "gh-bin"
    config = pull_request_config(
        repo=_REPO, number=_NUMBER, title=_TITLE, login="contributor", draft=draft
    )
    write_fake_gh(binary, {**config, "revisions": _REVISIONS})
    server_env = {
        "OMNIGENT_FEATURES": features,
        "OMNIGENT_WEB_UI_DIST": str(_BUILD_OUTPUT),
    }
    with (
        server_runner(tmp_path / "stack", server_env=server_env) as stack,
        httpx.Client(base_url=stack.base_url, timeout=60.0, trust_env=False) as client,
    ):
        stack.start_host(env={"PATH": f"{binary}{os.pathsep}{os.environ['PATH']}"})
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
        if linked:
            response = client.post(
                f"/v1/sessions/{session_id}/resources/github/prs",
                json={"url": _PR_URL, "action": "attach"},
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
    """Open the session, then its Pull Requests app; return the sidebar."""
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(f"{session.base_url}/c/{session.session_id}")
    return _open_pull_requests_app(page)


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


def test_a_chat_pull_request_link_opens_its_menu(
    page: Page, pull_request_session: PullRequestSession
) -> None:
    """Right-clicking the agent's PR link opens the chat's menu, which shows the PR in a tab."""
    session = pull_request_session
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
    link.click(button="right")
    menu = page.get_by_test_id("chat-pull-request-link-menu")
    expect(menu).to_be_visible(timeout=30_000)
    # The session links this PR already, so linking it again is offered greyed out, with why.
    link_item = menu.get_by_role("menuitem", name=re.compile(r"^Link to this session"))
    expect(link_item).to_have_attribute("aria-disabled", "true", timeout=30_000)
    expect(link_item).to_have_accessible_description("Already linked to this session.")
    expect(menu.get_by_role("menuitem", name="Open on GitHub", exact=True)).to_be_visible()
    expect(menu.get_by_role("menuitem", name="Copy GitHub link", exact=True)).to_be_visible()
    # Shift+F10 opens the same menu from the keyboard.
    page.keyboard.press("Escape")
    expect(menu).to_have_count(0)
    link.focus()
    page.keyboard.press("Shift+F10")
    expect(menu).to_be_visible(timeout=10_000)
    # Focus starts on the greyed-out Link item, whose reason shows as a tooltip: Escape closes
    # the tooltip, then the menu, and focus returns to the link.
    expect(
        page.get_by_role("tooltip").filter(has_text="Already linked to this session.")
    ).to_be_visible(timeout=10_000)
    page.keyboard.press("Escape")
    expect(page.get_by_role("tooltip")).to_have_count(0)
    expect(menu).to_be_visible()
    page.keyboard.press("Escape")
    expect(menu).to_have_count(0)
    expect(link).to_be_focused()
    link.click(button="right")
    expect(menu).to_be_visible(timeout=10_000)
    menu.get_by_role("menuitem", name="Open in workspace sidebar", exact=True).click()
    sidebar = page.get_by_role("complementary", name="Workspace")
    expect(sidebar.locator(".pr-page-header[data-sections]")).to_be_visible(timeout=60_000)
    expect(sidebar.get_by_role("link", name=f"Open {_REPO} #{_NUMBER} on GitHub")).to_be_visible(
        timeout=60_000
    )


def test_changes_keeps_the_previous_push_until_the_new_one_loads(
    page: Page, pull_request_session: PullRequestSession, tmp_path: Path
) -> None:
    """After a push, Changes shows the previous push's files marked Outdated, then the new ones."""
    session = pull_request_session
    sidebar = _open_pull_request_list(page, session)
    row = _row_in_group(sidebar, "Open")
    expect(row).to_be_visible(timeout=60_000)
    # The title opens the PR; a click elsewhere on the row only selects it.
    row.get_by_text(_TITLE, exact=True).click()
    sidebar.get_by_role("tab", name=re.compile(r"^Changes")).click()
    expect(sidebar.get_by_text("parser/split.py").first).to_be_visible(timeout=60_000)
    # Only a push whose patch has loaded is kept, and the file list can land before the patch.
    drawn_line = sidebar.locator("diffs-container").get_by_text("return text.split()")
    expect(drawn_line.first).to_be_visible(timeout=60_000)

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


def test_a_sub_agents_pr_opens_from_the_list_through_that_sub_agent(
    page: Page, sub_agent_pull_request_session: SubAgentPullRequestSession
) -> None:
    """A sub-agent's PR in its parent's list opens to its overview, every read of it going
    through the sub-agent that links it and none through the parent, which doesn't."""
    session = sub_agent_pull_request_session
    reads: list[str] = []

    def record(request: Any) -> None:
        # The list's stats batch reads every row through the viewed session; it isn't the PR's.
        listed = request.url.endswith("/GetPullRequestListStats")
        if "/workspace/" in request.url and not listed:
            if _PR_URL.encode() in (request.post_data_buffer or b""):
                method = request.url.rsplit("/", 1)[-1]
                reads.append(f"{method} via {request.url.split('/v1/sessions/')[1].split('/')[0]}")

    page.on("request", record)
    sidebar = _open_pull_request_list(page, session.parent)
    row = _row_in_group(sidebar, "Open")
    expect(row).to_be_visible(timeout=60_000)
    row.get_by_text(_TITLE, exact=True).click()
    expect(sidebar.get_by_role("tab", name=re.compile(r"^Overview"))).to_be_visible(timeout=60_000)
    expect(sidebar.get_by_text("Strips input before splitting it into words.")).to_be_visible(
        timeout=60_000
    )
    not_linked = sidebar.get_by_text("This pull request is not associated with the session")
    expect(not_linked).to_have_count(0)
    # Changes go through the parent, which doesn't link the PR: none is offered here, and the
    # draft prompt hands off to GitHub.
    expect(sidebar.get_by_role("link", name="Convert to draft on GitHub")).to_be_visible()
    expect(sidebar.get_by_role("button", name="Convert to draft")).to_have_count(0)
    expect(sidebar.get_by_role("button", name="Review", exact=True)).to_have_count(0)
    expect(sidebar.get_by_placeholder(re.compile(r"^Add a comment"))).to_have_count(0)
    expect(sidebar.get_by_role("button", name="Edit", exact=True)).to_have_count(0)
    # The overview, its changes, commits, review threads and stack all read the PR.
    expected = {
        "GetPullRequest",
        "ListPullRequestFiles",
        "GetPullRequestDiff",
        "ListPullRequestCommits",
        "ListReviewThreads",
        "GetPullRequestNativeStack",
    }
    # Request events arrive only inside Playwright calls, so the wait steps the page's own clock.
    deadline = time.monotonic() + 60
    while not expected <= {read.split()[0] for read in reads}:
        assert time.monotonic() < deadline, sorted({read.split()[0] for read in reads})
        page.wait_for_timeout(250)
    elsewhere = [read for read in reads if not read.endswith(f"via {session.sub_agent_id}")]
    assert elsewhere == [], elsewhere


def test_the_classic_page_shows_with_pull_requests_v2_off(
    page: Page, pull_request_session: PullRequestSession
) -> None:
    """The tabs sidebar stays, but its PR tab is the classic page, even on a capable host."""

    def without_pull_requests_v2(route: Route) -> None:
        response = route.fetch()
        info = response.json()
        info["features"] = {**(info.get("features") or {}), "pull_requests_v2": False}
        route.fulfill(response=response, json=info)

    page.route("**/v1/info", without_pull_requests_v2)
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(f"{pull_request_session.base_url}/c/{pull_request_session.session_id}")
    open_right_rail(page)
    sidebar = page.get_by_role("complementary", name="Workspace")
    expect(sidebar.get_by_role("group", name="Workspace history")).to_be_visible(timeout=60_000)
    sidebar.get_by_role("button", name="New tab", exact=True).click()
    picker = sidebar.get_by_role("combobox", name="Open an app in this tab")
    expect(picker).to_be_focused(timeout=10_000)
    sidebar.get_by_role("option", name=re.compile(r"^Pull Requests Review")).click()
    # The classic list shows the PR as a button in a list; the new list shows it as a row.
    name = f"{_REPO} #{_NUMBER} — {_TITLE}"
    classic_list = sidebar.get_by_role("list", name="Pull requests")
    expect(classic_list.get_by_role("button", name=name, exact=True)).to_be_visible(timeout=60_000)
    expect(sidebar.get_by_role("row", name=name, exact=True)).to_have_count(0)
    expect(sidebar.locator(".pr-page-header[data-sections]")).to_have_count(0)
    _assert_no_gh_call_failed(pull_request_session.gh_binary)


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
    floating = page.locator("[data-floating-panes]")
    with _pull_request_stack(tmp_path, features=features) as session:
        page.set_viewport_size({"width": 1440, "height": 900})
        page.goto(f"{session.base_url}/c/{session.session_id}")
        expect(page.get_by_test_id("composer-pr-link")).to_be_visible(timeout=60_000)
        open_right_rail(page)
        expect(tabs).to_have_count(0)
        expect(floating).to_have_count(0)

        # Workspace sidebar v2 brings its floating panes; Pull Requests v2 is still off.
        _override_ui_flag(page, "Workspace sidebar v2", "On")
        sidebar = _open_pull_requests_app(page)
        expect(tabs).to_be_visible()
        expect(floating).to_have_count(1)
        classic_list = sidebar.get_by_role("list", name="Pull requests")
        expect(classic_list.get_by_role("button", name=name, exact=True)).to_be_visible(
            timeout=60_000
        )

        _override_ui_flag(page, "Pull Requests v2", "On")
        sidebar = _open_pull_requests_app(page)
        expect(sidebar.get_by_role("row", name=name, exact=True).first).to_be_visible(
            timeout=60_000
        )

        # Automatic follows the server again, with both off.
        _override_ui_flag(page, "Pull Requests v2", "Automatic")
        _override_ui_flag(page, "Workspace sidebar v2", "Automatic")
        expect(page.get_by_test_id("composer-pr-link")).to_be_visible(timeout=60_000)
        open_right_rail(page)
        expect(tabs).to_have_count(0)
        expect(floating).to_have_count(0)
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
    page.route(re.compile(r"^https://(api\.)?github\.com/"), lambda route: route.abort())
