"""A PATH-first ``gh`` that answers one PR's reads for the new Pull Requests list.

On a host that serves the workspace API's pull request methods, the list's rows read
through the host, and the host runs ``gh`` for each read: the account, the PR's overview
(``gh pr view``), its comment timeline and draft state (GraphQL), the branch's PRs (a
REST ``pulls?head=`` lookup) and, with none on the branch, the commit's PRs and the repository
(``gh repo view``). This stand-in answers those from ``config.json`` beside it.
Its one write, ``gh pr ready``, changes whether the PR is a draft in ``pending.json``, which
every read answers from.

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
repo = config["repo"]
owner = repo.split("/")[0]
head = config["pr"]["headRefOid"]
state_file = root / "pending.json"
state = json.loads(state_file.read_text()) if state_file.exists() else {}


def answer(value):
    finish(0, json.dumps(value))


def is_draft():
    return state.get("draft", config["pr"]["isDraft"])


def on_branch():
    return state.get("on_branch", True)


def graphql_query():
    if "--input" in args:
        return json.loads(Path(args[args.index("--input") + 1]).read_text())["query"]
    for index, arg in enumerate(args):
        if arg == "-f" and args[index + 1].startswith("query="):
            return args[index + 1][len("query="):]
    return ""


if args[:2] == ["auth", "status"]:
    account = {"login": config["login"], "active": True, "state": "success"}
    if "--json" in args:
        answer({"hosts": {"github.com": [account]}})
    finish(0, text=f"github.com\n  Logged in to github.com account {config['login']}\n")
# A write runs as the active account, so the host reads its token first.
if args[:2] == ["auth", "token"]:
    finish(0, text="gho_example_token\n")
# The host reads the branch's PR as ``gh pr view --json <fields>``; gh fails it without one.
branch_view = args[:3] == ["pr", "view", "--json"] and len(args) == 4
if branch_view and not on_branch():
    finish(1, err="no pull requests found for branch")
if args[:2] == ["pr", "view"]:
    fields = args[args.index("--json") + 1].split(",") if "--json" in args else []
    pr = {**config["pr"], "isDraft": is_draft()}
    answer({name: pr[name] for name in fields if name in pr})
# With no PR on the branch, the host looks for one by the checkout's commit, and checks it
# can reach the repository at all.
commit_pulls = rf"repos/{repo}/commits/[0-9a-f]{{40}}/pulls"
commit_lookup = len(args) == 2 and re.fullmatch(commit_pulls, args[1])
if args[:1] == ["api"] and commit_lookup and not on_branch():
    answer([])
if args == ["repo", "view", "--json", "nameWithOwner,url"] and not on_branch():
    answer({"nameWithOwner": repo, "url": f"https://github.com/{repo}"})
if args[:2] == ["pr", "ready"]:
    state["draft"] = "--undo" in args
    state.setdefault("draft_changes", []).append(state["draft"])
    state_file.write_text(json.dumps(state))
    finish(0, text="")
# The checkout's branch has this one PR.
if args[:1] == ["api"] and f"repos/{repo}/pulls" in args and f"head={owner}:feature" in args:
    answer([{**config["pull"], "draft": is_draft()}] if on_branch() else [])
if args[:1] == ["api"] and "graphql" in args:
    query = graphql_query()
    if "timelineItems(" in query:
        answer({"data": {"repository": {"pullRequest": {
            "comments": {"nodes": []},
            "timelineItems": {"pageInfo": {"hasPreviousPage": False}, "nodes": []}}}}})
    if "isDraft" in query and "pullRequest(number" in query:
        answer({"data": {"repository": {"pullRequest": {
            "id": "PR_kwDOAAAA", "headRefOid": head, "state": "OPEN", "isDraft": is_draft()}}}})
finish(1, err="gh fake: unexpected command " + json.dumps(args))
"""
)


def write_fake_gh(binary: Path, config: dict[str, Any]) -> Path:
    """Install the stand-in into ``binary``, answering from ``config``; return its path."""
    return install_gh_stand_in(binary, FAKE_GH, config)


def fake_state(binary: Path) -> dict[str, Any]:
    """What the stand-in's writes changed so far, such as ``draft_changes``."""
    state = binary / "pending.json"
    return json.loads(state.read_text()) if state.exists() else {}


def take_pull_request_off_branch(binary: Path) -> None:
    """From now on, the checkout's branch has no PR; it can still be read by number."""
    state = fake_state(binary)
    (binary / "pending.json").write_text(json.dumps({**state, "on_branch": False}))


HEAD = "a" * 40
BASE = "b" * 40


def pull_request_config(
    *, repo: str, number: int, title: str, login: str, draft: bool = False
) -> dict[str, Any]:
    """One open PR on the checkout's ``feature`` branch, signed in as ``login``.

    :param draft: Whether the PR starts as a draft.
    """
    url = f"https://github.com/{repo}/pull/{number}"
    owner, name = repo.split("/")
    return {
        "repo": repo,
        "login": login,
        "pr": {
            "number": number,
            "title": title,
            "state": "OPEN",
            "url": url,
            "isDraft": draft,
            "author": {"login": "octo"},
            "baseRefName": "main",
            "headRefName": "feature",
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
        },
        "pull": {
            "number": number,
            "state": "open",
            "html_url": url,
            "merge_commit_sha": None,
            "head": {"sha": HEAD, "ref": "feature", "repo": {"full_name": repo}},
            "base": {"sha": BASE, "ref": "main", "repo": {"full_name": repo}},
        },
    }
