"""A PATH-first ``gh`` that answers the new pull request page's reads for one PR.

The new page reads through the workspace API, so its host runs ``gh`` for each read:
the overview, its comments and commit timeline, changed files, the diff, commits, review
threads, merge settings, labels, reviewers, the stack and the merge queue. This stand-in
answers them from ``config.json`` beside it and logs every call to ``gh-calls.log``; a
call it doesn't know fails, so a read the page starts making shows in the log. The
viewer's pending review lives in ``pending.json``: starting one, adding a line draft to it
and submitting it change that file, and every read answers from it. So does whether the PR
is a draft, which ``gh pr ready`` changes.
"""

from __future__ import annotations

import json
import shlex
import sys
from pathlib import Path
from typing import Any

FAKE_GH = r"""import json, sys
from pathlib import Path

root = Path(__file__).parent
args = sys.argv[1:]
config = json.loads((root / "config.json").read_text())
repo, number = config["repo"], config["number"]
pulls = f"repos/{repo}/pulls/{number}"


def finish(rc, out=None, text=None, err=""):
    with (root / "gh-calls.log").open("a") as log:
        print(json.dumps({"args": args, "rc": rc}), file=log)
    if out is not None:
        print(json.dumps(out))
    if text is not None:
        sys.stdout.write(text)
    if err:
        print(err, file=sys.stderr)
    sys.exit(rc)


def graphql_request():
    if "--input" in args:
        payload = json.loads(Path(args[args.index("--input") + 1]).read_text())
        return payload["query"], payload.get("variables") or {}
    for index, arg in enumerate(args):
        if arg == "-f" and args[index + 1].startswith("query="):
            return args[index + 1][len("query="):], {}
    return "", {}


state_file = root / "pending.json"
state = json.loads(state_file.read_text()) if state_file.exists() else {"review": None}
head = config["heads"]["headRefOid"]
pr_url = config["pr"]["url"]


def save():
    state_file.write_text(json.dumps(state))


def is_draft():
    return state.get("draft", config["pr"]["isDraft"])


def draft_comment(draft):
    return {
        "id": draft["id"], "fullDatabaseId": draft["database_id"],
        "author": {"login": config["login"]}, "body": draft["body"],
        "createdAt": "2026-11-24T09:00:00Z", "url": f"{pr_url}#discussion_r{draft['database_id']}",
        "isMinimized": False, "state": "PENDING",
        "diffHunk": "@@ -1,2 +1,3 @@\n def parse(text):\n+    text = text.strip()",
        "originalLine": draft["line"], "originalStartLine": None, "path": draft["path"],
        "line": draft["line"], "startLine": None, "outdated": False, "replyTo": None,
        "viewerCanReact": False, "viewerCanUpdate": True, "viewerCanDelete": True,
        "viewerDidAuthor": True, "reactionGroups": [],
        "pullRequestReview": {"id": state["review"]["id"]},
    }


def draft_thread(draft):
    return {
        "id": draft["thread_id"], "path": draft["path"], "diffSide": draft["side"],
        "line": draft["line"], "startLine": None, "startDiffSide": None,
        "originalLine": draft["line"], "originalStartLine": None, "subjectType": "LINE",
        "isResolved": False, "isOutdated": False, "viewerCanReply": True,
        "viewerCanResolve": False, "viewerCanUnresolve": False,
        "comments": {"nodes": [draft_comment(draft)],
                     "pageInfo": {"hasNextPage": False, "endCursor": None}},
    }


def drafts():
    return state["review"]["drafts"] if state["review"] else []


def pending_reviews():
    review = state["review"]
    if not review:
        return {"nodes": []}
    return {"nodes": [{"id": review["id"], "body": review["body"], "viewerDidAuthor": True,
                       "commit": {"oid": head}, "comments": {"totalCount": len(drafts())}}]}


if args[:2] == ["auth", "status"]:
    account = {"login": config["login"], "active": True, "state": "success"}
    if "--json" in args:
        finish(0, {"hosts": {"github.com": [account]}})
    finish(0, text=f"github.com\n  Logged in to github.com account {config['login']}\n")
# A write runs as the active account, so the host reads its token first.
if args[:2] == ["auth", "token"]:
    finish(0, text="gho_example_token\n")
if args[:2] == ["pr", "view"]:
    # A checkout whose branch has no PR: only a PR named outright resolves.
    if not config.get("branch_has_pr", True) and args[2:3] == ["--json"]:
        finish(1, err='no pull requests found for branch "feature"')
    fields = args[args.index("--json") + 1].split(",") if "--json" in args else []
    pr = {**config["pr"], "isDraft": is_draft()}
    finish(0, {name: pr[name] for name in fields if name in pr})
if args[:2] == ["pr", "ready"]:
    state["draft"] = "--undo" in args
    state.setdefault("draft_changes", []).append(state["draft"])
    save()
    finish(0, text="")
if args[:2] == ["pr", "list"]:
    finish(0, [])
if args[:2] == ["pr", "diff"]:
    finish(0, text=config["diff"])
if args[:2] == ["repo", "view"]:
    # The checkout's repository, which a branch without a PR resolves through.
    finish(0, {"nameWithOwner": repo, "url": f"https://github.com/{repo}",
               **config["merge_settings"]})
if args[:2] == ["label", "list"]:
    finish(0, [])
if args[:1] == ["api"] and args[-1].startswith(f"repos/{repo}/teams"):
    finish(0, [[]] if "--slurp" in args else [])
if args[:1] == ["api"] and args[-1] == pulls:
    finish(0, {**config["pull"], "draft": is_draft()})
if args[:1] == ["api"] and args[-1].startswith(f"{pulls}/files"):
    finish(0, [config["files"]] if "--slurp" in args else config["files"])
if args[:1] == ["api"] and args[-1].startswith(f"{pulls}/commits"):
    finish(0, [config["commits"]] if "--slurp" in args else config["commits"])
if args[:1] == ["api"] and "graphql" in args:
    query, variables = graphql_request()
    change = variables.get("input") or {}
    pull_request = None
    if "addPullRequestReviewThread(" in query:
        draft = {"id": f"PRRC_draft{len(drafts()) + 1}", "database_id": str(900 + len(drafts())),
                 "thread_id": f"PRRT_draft{len(drafts()) + 1}", "body": change["body"],
                 "path": change["path"], "line": change["line"], "side": change["side"]}
        state["review"]["drafts"].append(draft)
        save()
        finish(0, {"data": {"addPullRequestReviewThread": {"thread": draft_thread(draft)}}})
    if "addPullRequestReview(" in query and "event" not in change:
        state["review"] = {"id": "PRR_pending1", "body": "", "drafts": []}
        save()
        finish(0, {"data": {"addPullRequestReview": {"pullRequestReview": {
            "id": "PRR_pending1", "state": "PENDING", "viewerDidAuthor": True,
            "commit": {"oid": change["commitOID"]}}}}})
    if "submitPullRequestReview(" in query:
        review = state["review"]
        state["review"] = None
        state["submitted"] = {"event": change["event"], "body": change["body"],
                              "drafts": [draft["body"] for draft in review["drafts"]]}
        save()
        finish(0, {"data": {"submitPullRequestReview": {"pullRequestReview": {
            "id": review["id"], "state": "COMMENTED", "body": change["body"],
            "createdAt": "2026-11-24T09:05:00Z", "url": f"{pr_url}#pullrequestreview-1",
            "commit": {"oid": head}}}}})
    if "node(id:" in query and "viewerDidAuthor" in query and "totalCount" in query:
        review = state["review"]
        if not review or variables.get("id") != review["id"]:
            finish(0, {"data": {"node": None}})
        nodes = [draft_comment(draft) for draft in drafts()]
        finish(0, {"data": {"node": {"id": review["id"], "state": "PENDING",
            "viewerDidAuthor": True, "comments": {"totalCount": len(nodes), "nodes": nodes,
            "pageInfo": {"hasNextPage": False, "endCursor": None}}}}})
    if "reviewThreads(" in query:
        threads = config["threads"] + [draft_thread(draft) for draft in drafts()]
        pull_request = {**config["heads"], "reviewThreads": {
            "nodes": threads, "pageInfo": {"hasNextPage": False, "endCursor": None}}}
    elif "timelineItems(" in query:
        pull_request = {"comments": {"nodes": []},
                        "timelineItems": {"pageInfo": {"hasPreviousPage": False}, "nodes": []}}
    elif "isMergeQueueEnabled" in query:
        pull_request = {"id": "PR_kwDOAAAA", "headRefOid": config["heads"]["headRefOid"],
                        "baseRefName": "main", "isMergeQueueEnabled": False,
                        "isInMergeQueue": False, "mergeQueueEntry": None, "mergeQueue": None}
    elif "states: [PENDING]" in query:
        pull_request = {"id": "PR_kwDOAAAA", **config["heads"], "reviews": pending_reviews()}
    elif "isDraft" in query and "pullRequest(number" in query:
        pull_request = {"id": "PR_kwDOAAAA", "headRefOid": head, "state": "OPEN",
                        "isDraft": is_draft()}
    elif "assignableUsers(" in query:
        finish(0, {"data": {"repository": {"assignableUsers": {
            "nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}}}}})
    if pull_request is not None:
        finish(0, {"data": {"repository": {"pullRequest": pull_request}}})
finish(1, err="gh fake: unexpected command " + json.dumps(args))
"""


def write_fake_gh(binary: Path, config: dict[str, Any]) -> Path:
    """Install the stand-in into ``binary``, answering from ``config``; return its path."""
    binary.mkdir(parents=True, exist_ok=True)
    (binary / "config.json").write_text(json.dumps(config))
    (binary / "gh-calls.log").write_text("")
    impl = binary / "gh_impl.py"
    impl.write_text(FAKE_GH)
    gh = binary / "gh"
    gh.write_text("#!/bin/sh\nexec " + shlex.join([sys.executable, str(impl)]) + ' "$@"\n')
    gh.chmod(0o755)
    return gh


def pending_state(binary: Path) -> dict[str, Any]:
    """The stand-in's pending review now, and the last review submitted from it."""
    state = binary / "pending.json"
    return json.loads(state.read_text()) if state.exists() else {"review": None}


def gh_calls(binary: Path) -> list[dict[str, Any]]:
    """Every call the stand-in answered, in order, with its exit code."""
    lines = (binary / "gh-calls.log").read_text().splitlines()
    return [json.loads(line) for line in lines if line]


HEAD = "a" * 40
BASE = "b" * 40
PARSER_DIFF = """diff --git a/src/parser.py b/src/parser.py
index 1111111..2222222 100644
--- a/src/parser.py
+++ b/src/parser.py
@@ -1,2 +1,3 @@
 def parse(text):
+    text = text.strip()
     return text.split()
"""
README_DIFF = """diff --git a/README.md b/README.md
index 3333333..4444444 100644
--- a/README.md
+++ b/README.md
@@ -1 +1,2 @@
 # App
+Parses words.
"""


def pull_request_config(
    *,
    repo: str,
    number: int,
    title: str,
    login: str,
    thread_comment: str,
    branch_has_pr: bool = True,
    draft: bool = False,
) -> dict[str, Any]:
    """One open PR with two changed files, two commits and one review thread.

    :param branch_has_pr: False for a checkout whose branch has no PR of its own, so only a
        PR named by URL or number resolves.
    :param draft: Whether the PR starts as a draft.
    """
    url = f"https://github.com/{repo}/pull/{number}"
    owner, name = repo.split("/")
    files = [
        {
            "filename": "src/parser.py",
            "status": "modified",
            "additions": 1,
            "deletions": 0,
            "changes": 1,
            "sha": "2" * 40,
            "patch": PARSER_DIFF.split("\n", 4)[4],
        },
        {
            "filename": "README.md",
            "status": "modified",
            "additions": 1,
            "deletions": 0,
            "changes": 1,
            "sha": "4" * 40,
            "patch": README_DIFF.split("\n", 4)[4],
        },
    ]
    commits = [
        {
            "sha": sha,
            "html_url": f"https://github.com/{repo}/commit/{sha}",
            "author": {"login": "octo"},
            "commit": {
                "message": message,
                "author": {"name": "Octo", "date": date},
                "committer": {"name": "Octo", "date": date},
            },
        }
        for sha, message, date in (
            ("c" * 40, "Strip input before parsing", "2026-11-20T09:00:00Z"),
            (HEAD, "Describe the parser in the README", "2026-11-20T10:00:00Z"),
        )
    ]
    thread = {
        "id": "PRRT_kwDOAAAB",
        "path": "src/parser.py",
        "diffSide": "RIGHT",
        "line": 2,
        "startLine": None,
        "startDiffSide": None,
        "originalLine": 2,
        "originalStartLine": None,
        "subjectType": "LINE",
        "isResolved": False,
        "isOutdated": False,
        "viewerCanReply": True,
        "viewerCanResolve": True,
        "viewerCanUnresolve": False,
        "comments": {
            "nodes": [
                {
                    "id": "PRRC_kwDOAAAC",
                    "fullDatabaseId": "101",
                    "author": {"login": "reviewer"},
                    "body": thread_comment,
                    "createdAt": "2026-11-20T11:00:00Z",
                    "url": f"{url}#discussion_r101",
                    "isMinimized": False,
                    "state": "SUBMITTED",
                    "diffHunk": "@@ -1,2 +1,3 @@\n def parse(text):\n+    text = text.strip()",
                    "originalLine": 2,
                    "originalStartLine": None,
                    "viewerCanReact": True,
                    "viewerCanUpdate": False,
                    "viewerCanDelete": False,
                    "viewerDidAuthor": False,
                    "reactionGroups": [],
                }
            ],
            "pageInfo": {"hasNextPage": False, "endCursor": None},
        },
    }
    return {
        "repo": repo,
        "number": number,
        "login": login,
        "branch_has_pr": branch_has_pr,
        "heads": {"headRefOid": HEAD, "baseRefOid": BASE},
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
        "files": files,
        "commits": commits,
        "diff": PARSER_DIFF + README_DIFF,
        "threads": [thread],
        "merge_settings": {
            "viewerDefaultMergeMethod": "SQUASH",
            "mergeCommitAllowed": True,
            "squashMergeAllowed": True,
            "rebaseMergeAllowed": True,
        },
    }
