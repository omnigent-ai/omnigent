"""A PATH-first ``gh`` that answers a few PRs' reads for the new Pull Requests list.

On a host that serves the workspace API's pull request methods, the list's rows read
through the host, and the host runs ``gh`` for each read: the account, the PR's overview
(``gh pr view``), its comment timeline and draft state (GraphQL), the branch's PRs (a
REST ``pulls?head=`` lookup) and, with none on the branch, the commit's PRs and the repository
(``gh repo view``), and one PR's title and state by URL, for a PR link's hover card. This
stand-in answers those from ``config.json`` beside it: the
branch's PR, and any others the session links, read by URL or number. The list's batched
stats read answers each PR's diff size and update time from ``config["stats"]``.
Its writes go to ``pending.json``, which every read answers from: ``gh pr ready`` changes
whether the PR is a draft, and ``gh pr merge`` keeps each merge's flags under ``merges``.
A test pushes to the PR with :func:`push`, which moves its head in
``pending.json`` too; the PR's files and patch at each head come from ``config["revisions"]``,
and :func:`slow_changes` holds them back.

It's built on ``_gh_shim.py``'s prelude, installer and call log, so every call lands in
``gh-calls.log`` with its exit code and a call it doesn't know fails. It's a separate script
from that shim's because the classic panel's reads it answers are ``gh pr view`` and a few
REST calls, while the new list's are GraphQL queries and REST lookups of their own.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from tests.e2e_ui.github._gh_shim import GH_STAND_IN_PRELUDE, install_gh_stand_in

FAKE_GH = (
    GH_STAND_IN_PRELUDE
    + r"""
import os
import subprocess
import time

repo = config["repo"]
owner = repo.split("/")[0]
number = str(config["pr"]["number"])
state_file = root / "pending.json"
state = json.loads(state_file.read_text()) if state_file.exists() else {}
# A push moves the head; the files and patch are the ones at that head.
head = state.get("head", config["pr"]["headRefOid"])
revision = config.get("revisions", {}).get(head, {"files": [], "patch": ""})


def answer(value):
    finish(0, json.dumps(value))


# Swaps in the whole file, so a test polling it never reads a half-written one.
def save_state(value):
    written = root / f"pending.{os.getpid()}.tmp"
    written.write_text(json.dumps(value))
    written.replace(state_file)


# The repository's labels; a PR's are the ones added through the issue labels API.
repo_labels = [
    {"name": "automerge", "color": "c2e0c6", "description": "Merge once checks pass"},
    {"name": "bug", "color": "d73a4a", "description": None},
]


def is_draft():
    return state.get("draft", config["pr"]["isDraft"])


def on_branch():
    return state.get("on_branch", True)


# The PR as GitHub's REST API names it, at the current head.
def pull():
    return {**config["pull"], "draft": is_draft(), "head": {**config["pull"]["head"], "sha": head}}


# Another linked PR's REST row, as its own branch's lookup lists it.
def other_pull(pr):
    return {
        "number": pr["number"], "state": "open", "html_url": pr["url"], "draft": pr["isDraft"],
        "merge_commit_sha": None,
        "head": {"sha": pr["headRefOid"], "ref": pr["headRefName"], "repo": {"full_name": repo}},
        "base": {"sha": pr["baseRefOid"], "ref": "main", "repo": {"full_name": repo}},
    }


def graphql_body():
    if "--input" in args:
        return json.loads(Path(args[args.index("--input") + 1]).read_text())
    return {}


# One aliased ``p<i>`` per PR the list asks about, by its number ``k<i>``.
def list_stats(variables):
    data = {"viewer": {"login": config["login"]}}
    index = 0
    while f"k{index}" in variables:
        pr_number = variables[f"k{index}"]
        entry = config.get("stats", {}).get(str(pr_number))
        data[f"p{index}"] = {"pullRequest": entry and {
            "url": f"https://github.com/{repo}/pull/{pr_number}", "changedFiles": 1,
            "additions": entry["additions"], "deletions": entry["deletions"],
            "updatedAt": entry["updatedAt"], "headRefOid": head,
            "baseRefOid": config["pr"]["baseRefOid"], "state": "OPEN", "isDraft": False,
            "commits": {"nodes": [{"commit": {"oid": head, "statusCheckRollup": None}}]}}}
        index += 1
    return {"data": data}


def graphql_query():
    if "--input" in args:
        return graphql_body()["query"]
    for index, arg in enumerate(args):
        if arg == "-f" and args[index + 1].startswith("query="):
            return args[index + 1][len("query="):]
    return ""


if args[:2] == ["auth", "status"]:
    account = {"login": config["login"], "active": True, "state": "success"}
    # More accounts gh is signed in to on github.com, none of them active.
    inactive = [
        {"login": login, "active": False, "state": "success"}
        for login in config.get("other_logins", [])
    ]
    if "--json" in args:
        answer({"hosts": {"github.com": [account, *inactive]}})
    finish(0, text=f"github.com\n  Logged in to github.com account {config['login']}\n")
# A write runs as the active account, so the host reads its token first.
if args[:2] == ["auth", "token"]:
    finish(0, text="gho_example_token\n")
# The host reads the branch's PR as ``gh pr view --json <fields>``; gh fails it without one.
branch_view = args[:3] == ["pr", "view", "--json"] and len(args) == 4
# Like gh, a checkout with no remote names no repository for the branch's PR to be in.
repo_lookup = branch_view or args == ["repo", "view", "--json", "nameWithOwner,url"]
if repo_lookup and not subprocess.run(["git", "remote"], capture_output=True, text=True).stdout:
    finish(1, err="no git remotes found")
if branch_view and not on_branch():
    finish(1, err="no pull requests found for branch")
# A failing `gh pr view`, with the exit code and stderr a test chose.
if args[:2] == ["pr", "view"] and state.get("pr_view_failure"):
    finish(state["pr_view_failure"]["rc"], err=state["pr_view_failure"]["err"])
if args[:2] == ["pr", "view"]:
    fields = args[args.index("--json") + 1].split(",") if "--json" in args else []
    named = [pr for pr in config.get("others", []) if {pr["url"], str(pr["number"])} & set(args)]
    pr = named[0] if named else {**config["pr"], "isDraft": is_draft(), "headRefOid": head}
    if not named and state.get("labels"):
        pr["labels"] = [label for label in repo_labels if label["name"] in state["labels"]]
    answer({name: pr[name] for name in fields if name in pr})
# With no PR on the branch, the host looks for one by the checkout's commit, and checks it
# can reach the repository at all.
commit_pulls = rf"repos/{repo}/commits/[0-9a-f]{{40}}/pulls"
commit_lookup = len(args) == 2 and re.fullmatch(commit_pulls, args[1])
if args[:1] == ["api"] and commit_lookup and not on_branch():
    answer([])
if args == ["repo", "view", "--json", "nameWithOwner,url"] and not on_branch():
    answer({"nameWithOwner": repo, "url": f"https://github.com/{repo}"})
# The merge methods Merge offers, read once a PR's overview shows; squash is the default.
if args[:2] == ["repo", "view"] and "viewerDefaultMergeMethod" in args[-1]:
    answer({"viewerDefaultMergeMethod": "SQUASH", "mergeCommitAllowed": True,
            "squashMergeAllowed": True, "rebaseMergeAllowed": True})
# A slow GitHub keeps the PR's files and patch back, though its overview answers at once.
slow_changes = state.get("slow_changes", False)
if args[:2] == ["pr", "diff"] and number in args:
    if slow_changes:
        time.sleep(20)
    finish(0, text=revision["patch"])
# The merge, which keeps its flags for the test to read.
if args[:2] == ["pr", "merge"] and number in args:
    state.setdefault("merges", []).append(args[args.index(number) + 1:])
    state_file.write_text(json.dumps(state))
    finish(0, text="")
if args[:2] == ["pr", "ready"]:
    state["draft"] = "--undo" in args
    state.setdefault("draft_changes", []).append(state["draft"])
    save_state(state)
    finish(0, text="")
# The checkout's branch has this one PR, from its fork's owner when it has one.
head_label = f"head={config['pr']['headRepositoryOwner']['login']}:{config['pr']['headRefName']}"
if args[:1] == ["api"] and f"repos/{repo}/pulls" in args and head_label in args:
    answer([pull()] if on_branch() else [])
# Each other PR is the one PR on its own branch, with one commit and no changed files.
for other in config.get("others", []):
    if args[:1] == ["api"] and f"head={owner}:{other['headRefName']}" in args:
        answer([other_pull(other)])
    other_number = str(other["number"])
    if args[:1] == ["api"] and f"repos/{repo}/pulls/{other_number}" in args:
        answer({**other_pull(other), "changed_files": 0})
    if args[:1] == ["api"] and f"repos/{repo}/pulls/{other_number}/files?per_page=100" in args:
        answer([[]] if "--slurp" in args else [])
    if args[:1] == ["api"] and f"repos/{repo}/pulls/{other_number}/commits?per_page=100" in args:
        commit = {"sha": other["headRefOid"], "commit": {"message": other["title"],
                  "author": {"name": "octo", "date": "2026-12-01T00:00:00Z"}}}
        answer([[commit]] if "--slurp" in args else [commit])
    if args[:2] == ["pr", "diff"] and other_number in args:
        finish(0, text="")
# Any other branch has no PRs, as GitHub answers, such as a fork's branch looked up in ``repo``.
if args[:1] == ["api"] and f"repos/{repo}/pulls" in args and any(
    arg.startswith("head=") for arg in args
):
    answer([])
# The PR's REST read, which a pinned read checks its head and base against.
if args[:1] == ["api"] and f"repos/{repo}/pulls/{number}" in args:
    answer({**pull(), "changed_files": len(revision["files"])})
if args[:1] == ["api"] and f"repos/{repo}/pulls/{number}/files?per_page=100" in args:
    if slow_changes:
        time.sleep(20)
    # ``--slurp`` answers a list of pages.
    answer([revision["files"]] if "--slurp" in args else revision["files"])
if args[:1] == ["api"] and f"repos/{repo}/pulls/{number}/commits?per_page=100" in args:
    commit = {"sha": head, "commit": {"message": config["pr"]["title"],
                                      "author": {"name": "octo", "date": "2026-12-01T00:00:00Z"}}}
    answer([[commit]] if "--slurp" in args else [commit])
if args[:1] == ["api"] and "graphql" in args:
    query = graphql_query()
    heads = {"headRefOid": head, "baseRefOid": config["pr"]["baseRefOid"]}
    # The list's stats read; it also names isDraft, so it's matched before the draft read.
    if "changedFiles" in query and "viewer { login }" in query:
        answer(list_stats(graphql_body().get("variables", {})))
    # The PR is in no GitHub stack, so it merges here rather than on GitHub.
    if "stackEntry" in query:
        answer({"data": {"viewer": {"login": config["login"]}, "repository": {"pullRequest": {
            "number": int(number), "stackEntry": None, "stack": None}}}})
    # The base has no merge queue, so its Merge button merges.
    if "isMergeQueueEnabled" in query:
        answer({"data": {"repository": {"pullRequest": {
            "id": "PR_kwDOAAAA", "headRefOid": head, "isMergeQueueEnabled": False,
            "isInMergeQueue": False, "mergeQueueEntry": None}}}})
    # GitHub's default merge and squash commit messages, as its merge box starts from.
    if "viewerMergeHeadlineText" in query:
        title, branch = config["pr"]["title"], config["pr"]["headRefName"]
        answer({"data": {"repository": {"pullRequest": {
            "mergeTitle": f"Merge pull request #{number} from {owner}/{branch}",
            "mergeBody": title,
            "squashTitle": f"{title} (#{number})",
            "squashBody": "* " + title}}}})
    # No review conversations, and no pending review of the viewer's.
    if "reviewThreads(" in query:
        answer({"data": {"repository": {"pullRequest": {**heads, "reviewThreads": {
            "nodes": config.get("threads", []),
            "pageInfo": {"hasNextPage": False, "endCursor": None}}}}}})
    if "states: [PENDING]" in query:
        answer({"data": {"repository": {"pullRequest": {
            "id": "PR_kwDOAAAA", **heads, "reviews": {"nodes": []}}}}})
    if "timelineItems(" in query:
        answer({"data": {"repository": {"pullRequest": {
            "comments": {"nodes": config["pr"]["comments"]},
            "timelineItems": {"pageInfo": {"hasPreviousPage": False}, "nodes": []}}}}})
    # One PR's title and state by URL, as a chat link's hover card reads it; it names isDraft
    # too, so it's matched before the draft read.
    if "url number title state isDraft updatedAt" in query:
        answer({"data": {"repository": {"pullRequest": {
            "url": config["pr"]["url"], "number": config["pr"]["number"],
            "title": config["pr"]["title"], "state": "OPEN", "isDraft": is_draft(),
            "updatedAt": "2026-12-01T00:00:00Z"}}}})
    if "isDraft" in query and "pullRequest(number" in query:
        answer({"data": {"repository": {"pullRequest": {
            "id": "PR_kwDOAAAA", "headRefOid": head, "state": "OPEN", "isDraft": is_draft()}}}})
# The repository's labels, and adding them to the PR through the issue labels API. A slow list
# answers after a wait, as a large repository's can.
if args[:2] == ["label", "list"]:
    if state.get("slow_labels"):
        import time
        time.sleep(20)
    answer(repo_labels)
if args[:1] == ["api"] and "POST" in args and f"repos/{repo}/issues/{number}/labels" in args:
    added = {arg.split("=", 1)[1] for arg in args if arg.startswith("labels[]=")}
    now = [label for label in repo_labels if label["name"] in added | set(state.get("labels", []))]
    save_state({**state, "labels": [label["name"] for label in now]})
    answer(now)
finish(1, err="gh fake: unexpected command " + json.dumps(args))
"""
)


def write_fake_gh(binary: Path, config: dict[str, Any]) -> Path:
    """Install the stand-in into ``binary``, answering from ``config``; return its path."""
    return install_gh_stand_in(binary, FAKE_GH, config)


def push(binary: Path, head: str) -> None:
    """Push to the PR: every later read answers for ``head``."""
    state = fake_state(binary)
    (binary / "pending.json").write_text(json.dumps({**state, "head": head}))


def fake_state(binary: Path) -> dict[str, Any]:
    """What the stand-in's writes changed so far, such as ``draft_changes``."""
    state = binary / "pending.json"
    return json.loads(state.read_text()) if state.exists() else {}


def slow_changes(binary: Path) -> None:
    """From now on, the PR's files and patch take 20 s to answer; its overview doesn't wait."""
    state = fake_state(binary)
    (binary / "pending.json").write_text(json.dumps({**state, "slow_changes": True}))


def take_pull_request_off_branch(binary: Path) -> None:
    """From now on, the checkout's branch has no PR; it can still be read by number."""
    state = fake_state(binary)
    (binary / "pending.json").write_text(json.dumps({**state, "on_branch": False}))


def fail_pull_request_reads(binary: Path, rc: int, err: str) -> None:
    """From now on, every ``gh pr view`` exits ``rc`` with ``err`` on stderr."""
    state = fake_state(binary)
    failure = {"rc": rc, "err": err}
    (binary / "pending.json").write_text(json.dumps({**state, "pr_view_failure": failure}))


def answer_pull_request_reads(binary: Path) -> None:
    """From now on, ``gh pr view`` answers again."""
    state = fake_state(binary)
    state.pop("pr_view_failure", None)
    (binary / "pending.json").write_text(json.dumps(state))


def rate_limit_pull_request_reads(binary: Path) -> None:
    """From now on, every ``gh pr view`` fails as GitHub's rate limit makes it fail."""
    # GitHub's own rate limit, as `gh pr view` reports it once the account's budget is spent.
    fail_pull_request_reads(binary, 1, "GraphQL: API rate limit exceeded for user ID 1.")


def slow_label_list(binary: Path) -> None:
    """From now on, the repository's label list answers only after a long wait."""
    state = fake_state(binary)
    (binary / "pending.json").write_text(json.dumps({**state, "slow_labels": True}))


def review_thread(thread_id: str, path: str, line: int, body: str) -> dict[str, Any]:
    """One open review conversation on ``path``'s new ``line``, as GraphQL names it."""
    comment = {
        "id": f"{thread_id}-comment",
        "fullDatabaseId": "1",
        "author": {"login": "reviewer"},
        "body": body,
        "createdAt": "2026-12-01T00:00:00Z",
        "url": f"https://github.com/acme/app/pull/7#discussion_r{thread_id}",
        "isMinimized": False,
        "state": "SUBMITTED",
        "diffHunk": "",
        "originalLine": line,
        "originalStartLine": None,
        "viewerCanReact": True,
        "viewerCanUpdate": False,
        "viewerCanDelete": False,
        "viewerDidAuthor": False,
        "reactionGroups": [],
    }
    return {
        "id": thread_id,
        "path": path,
        "diffSide": "RIGHT",
        "line": line,
        "startLine": None,
        "startDiffSide": None,
        "originalLine": line,
        "originalStartLine": None,
        "subjectType": "LINE",
        "isResolved": False,
        "isOutdated": False,
        "viewerCanReply": True,
        "viewerCanResolve": True,
        "viewerCanUnresolve": False,
        "comments": {"nodes": [comment], "pageInfo": {"hasNextPage": False, "endCursor": None}},
    }


HEAD = "a" * 40
BASE = "b" * 40


def pull_request_config(
    *,
    repo: str,
    number: int,
    title: str,
    login: str,
    draft: bool = False,
    others: dict[int, str] | None = None,
    merged: frozenset[int] = frozenset(),
    stats: dict[int, dict[str, Any]] | None = None,
    other_logins: list[str] | None = None,
    head_owner: str | None = None,
    head_ref: str | None = None,
    body: str | None = None,
    comments: list[dict[str, Any]] | None = None,
    threads: list[dict[str, Any]] | None = None,
    size: dict[str, Any] | None = None,
    overview: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """One open PR on the checkout's ``feature`` branch, signed in as ``login``.

    :param draft: Whether the PR starts as a draft.
    :param others: Titles by number of more open PRs in ``repo``, each on a branch of its own.
    :param merged: Numbers among ``others`` that are merged rather than open.
    :param stats: By number, the ``additions``, ``deletions`` and ``updatedAt`` the list's
        stats read answers; a PR without an entry is one GitHub doesn't answer for.
    :param other_logins: More github.com accounts gh is signed in to, after the active ``login``.
    :param head_owner: The owner of the fork the PR's head branch is in; ``repo``'s own by default.
    :param head_ref: The head branch's name as GitHub reports it; ``feature`` by default.
    :param body: The PR's description, in place of the stand-in's own.
    :param comments: The PR's conversation comments, as ``gh pr view`` and GraphQL read them.
    :param threads: The PR's review conversations, as GraphQL's ``reviewThreads`` nodes.
    :param size: The ``additions``, ``deletions``, ``changedFiles`` and ``updatedAt`` the PR's
        overview reports, as newer hosts read them; absent, the overview has none.
    :param overview: More of the PR's ``gh pr view`` fields, such as its reviews and checks.
    """
    pr = _overview(repo, number, title, draft=draft, branch=head_ref or "feature")
    pr.update(size or {})
    pr.update(overview or {})
    if head_owner is not None:
        pr["headRepositoryOwner"] = {"login": head_owner}
    if body is not None:
        pr["body"] = body
    if comments is not None:
        pr["comments"] = comments
    return {
        "threads": list(threads or []),
        "repo": repo,
        "login": login,
        "other_logins": list(other_logins or []),
        "pr": pr,
        "others": [
            {
                **_overview(repo, other, other_title, draft=False, branch=f"topic-{other}"),
                **({"state": "MERGED"} if other in merged else {}),
            }
            for other, other_title in (others or {}).items()
        ],
        "stats": {str(pr_number): entry for pr_number, entry in (stats or {}).items()},
        "pull": {
            "number": number,
            "state": "open",
            "html_url": pr["url"],
            "merge_commit_sha": None,
            "head": {
                "sha": HEAD,
                "ref": pr["headRefName"],
                "repo": {
                    "full_name": f"{pr['headRepositoryOwner']['login']}/{repo.split('/')[1]}"
                },
            },
            "base": {"sha": BASE, "ref": "main", "repo": {"full_name": repo}},
        },
    }


def _overview(repo: str, number: int, title: str, *, draft: bool, branch: str) -> dict[str, Any]:
    """An open PR's ``gh pr view`` fields."""
    owner, name = repo.split("/")
    return {
        "number": number,
        "title": title,
        "state": "OPEN",
        "url": f"https://github.com/{repo}/pull/{number}",
        "isDraft": draft,
        "author": {"login": "octo"},
        "baseRefName": "main",
        "headRefName": branch,
        "statusCheckRollup": [],
        "body": "Strips input before splitting it into words.",
        "comments": [],
        "reviews": [],
        "reviewRequests": [],
        "latestReviews": [],
        "labels": [],
        "mergeStateStatus": "CLEAN",
        "autoMergeRequest": None,
        "headRefOid": HEAD,
        "baseRefOid": BASE,
        "headRepository": {"name": name},
        "headRepositoryOwner": {"login": owner},
    }
