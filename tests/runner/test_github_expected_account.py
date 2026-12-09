"""A pull request write runs only as the account the client showed, when the client says which.

The host picks a write's account when the write starts: the login saved for the repository,
else gh's active account. A client that sends ``expected_account`` gets a refusal, before any
gh call that changes GitHub, when that isn't the account the write would run as.
"""

from __future__ import annotations

import inspect
import itertools
import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

import omnigent.git_providers.github as github_provider
from omnigent.runner import (
    github_graphql,
    github_lifecycle,
    github_merge_queue,
    github_pending_reviews,
    github_review_threads,
    github_reviews,
)
from omnigent.runner import github_resource as github
from omnigent.runner.git_providers import ReviewerRef
from omnigent.runner.git_providers.github import PULL_REQUESTS, GitHubPullRequests
from omnigent.runner.pull_request_errors import AccountChangedError, InvalidPullRequestInput
from omnigent.runner.session_prs import PullRequestRef

PR_URL = "https://github.com/acme/widgets/pull/17"
HEAD = "a" * 40
SHOWN = "monacat"
SAVED = "mona-cat_octo"
_WRITE_METHODS = {"POST", "PATCH", "PUT", "DELETE"}
_WRITE_SUBCOMMANDS = {"merge", "close", "reopen", "ready", "comment", "edit"}


@dataclass
class FakeGh:
    """Every process started, with a gh signed in to two github.com accounts.

    :ivar active: gh's active login, as its listing reports it.
    :ivar listings: How many times gh's account listing ran.
    """

    active: str = SAVED
    argvs: list[list[str]] = field(default_factory=list)
    # The GraphQL document each ``api graphql`` call sent, by its index in ``argvs``.
    documents: dict[int, str] = field(default_factory=dict)
    listings: int = 0
    on_token: Callable[[str], None] | None = None
    in_merge_queue: bool = True

    def gh(self) -> list[list[str]]:
        return [argv[1:] for argv in self.argvs if argv[0] == "gh"]

    def writes(self) -> list[list[str]]:
        return [
            argv[1:]
            for index, argv in enumerate(self.argvs)
            if argv[0] == "gh" and _writes(argv[1:], self.documents.get(index))
        ]


def _writes(argv: list[str], document: str | None) -> bool:
    """Whether a gh argv changes GitHub: a mutation, another non-GET API call or a PR change.

    GraphQL reads are POSTs too, so a ``graphql`` call writes only when its document does.
    """
    if argv[:1] == ["pr"] and len(argv) > 1 and argv[1] in _WRITE_SUBCOMMANDS:
        return True
    if argv[:1] != ["api"]:
        return False
    if "graphql" in argv:
        return document is None or document.lstrip().startswith("mutation")
    for flag, value in itertools.pairwise(argv):
        if flag in {"-X", "--method"} and value.upper() in _WRITE_METHODS:
            return True
    return any(arg.startswith("--method=") and arg[9:].upper() in _WRITE_METHODS for arg in argv)


# What a GraphQL read answers: this PR at HEAD, in a merge queue, and one review thread on it.
_GRAPHQL_READ = {
    "data": {
        "repository": {
            "pullRequest": {
                "id": "PR_1",
                "headRefOid": HEAD,
                "baseRefOid": HEAD,
                "state": "OPEN",
                "isDraft": False,
                "isMergeQueueEnabled": True,
                "isInMergeQueue": True,
                "mergeQueueEntry": {"position": 1, "state": "QUEUED"},
            }
        },
        "node": {
            "id": "PRRT_1",
            "viewerCanReply": True,
            "pullRequest": {"url": PR_URL},
            "root": {"nodes": [{"fullDatabaseId": "1", "state": "SUBMITTED"}]},
            "comments": {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}},
        },
    }
}


@pytest.fixture
def fake_gh(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[FakeGh]:
    for name in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GH_HOST", "GH_REPO"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GH_CONFIG_DIR", str(tmp_path / "gh-config"))
    monkeypatch.setattr(github_provider, "_hosts_cache", None)
    monkeypatch.setattr(github, "_in_sandbox", lambda: False)
    saved: dict[str, str | None] = {"login": SAVED}
    monkeypatch.setattr(github._config, "github_account_preference", lambda _key: saved["login"])
    fake = FakeGh()
    fake.saved = saved  # type: ignore[attr-defined]

    def run(
        argv: list[str], *, cwd: str, timeout: float, env: dict[str, str] | None = None
    ) -> tuple[int | None, str, str]:
        del cwd, timeout, env
        fake.argvs.append(list(argv))
        if argv[0] != "gh":
            return 1, "", "not a git repository"
        args = argv[1:]
        if "graphql" in args and "--input" in args:
            document = json.loads(Path(args[args.index("--input") + 1]).read_text())["query"]
            fake.documents[len(fake.argvs) - 1] = document
            if not document.lstrip().startswith("mutation"):
                answer = json.loads(json.dumps(_GRAPHQL_READ))
                answer["data"]["repository"]["pullRequest"]["isInMergeQueue"] = fake.in_merge_queue
                return 0, json.dumps(answer), ""
        if args[:3] == ["auth", "status", "--json"]:
            fake.listings += 1
            hosts = {
                "github.com": [
                    {"login": login, "active": login == fake.active, "state": "success"}
                    for login in (SAVED, SHOWN)
                ]
            }
            return 0, json.dumps({"hosts": hosts}), ""
        if args[:2] == ["auth", "token"]:
            user = args[args.index("--user") + 1] if "--user" in args else fake.active
            if fake.on_token is not None:
                fake.on_token(user)
            return 0, f"token-for-{user}\n", ""
        return 0, "{}", ""

    monkeypatch.setattr(github, "_run", run)
    github._forget_gh_accounts()
    yield fake
    github._forget_gh_accounts()
    github_pending_reviews.forget_pending_review(PullRequestRef.from_url(PR_URL))


def _reference() -> PullRequestRef:
    return PullRequestRef.from_url(PR_URL)


# ── One bound lookup ─────────────────────────────────────────────────────────


def test_a_write_runs_as_the_saved_login_the_client_showed(
    fake_gh: FakeGh, tmp_path: Path
) -> None:
    with github.expected_account_scope("Mona-Cat_Octo"):
        login, token = github._write_account(str(tmp_path), _reference(), timed_out="late")

    assert (login, token) == (SAVED, f"token-for-{SAVED}")
    assert fake_gh.listings == 0


def test_a_write_as_another_saved_login_refuses_before_any_gh_call(
    fake_gh: FakeGh, tmp_path: Path
) -> None:
    with (
        github.expected_account_scope(SHOWN),
        pytest.raises(AccountChangedError, match=f"now run as @{SAVED}"),
    ):
        github._write_account(str(tmp_path), _reference(), timed_out="late")

    assert fake_gh.gh() == []


def test_a_switch_saved_during_the_token_lookup_cant_split_the_login_from_its_token(
    fake_gh: FakeGh, tmp_path: Path
) -> None:
    """The saved login is read once: a switch while its token is read changes neither."""
    fake_gh.on_token = lambda _user: fake_gh.saved.update(login=SHOWN)  # type: ignore[attr-defined]

    with github.expected_account_scope(SAVED):
        login, token = github._write_account(str(tmp_path), _reference(), timed_out="late")

    assert (login, token) == (SAVED, f"token-for-{SAVED}")
    assert [argv for argv in fake_gh.gh() if argv[:2] == ["auth", "token"]] == [
        ["auth", "token", "--user", SAVED, "-h", "github.com"]
    ]


def test_with_no_saved_login_the_active_account_is_read_now_and_its_token_bound(
    fake_gh: FakeGh, tmp_path: Path
) -> None:
    fake_gh.saved.update(login=None)  # type: ignore[attr-defined]
    # A stale cached listing names another active account; the check never uses it.
    github._list_accounts(str(tmp_path))
    fake_gh.active = SHOWN

    with github.expected_account_scope(SHOWN):
        login, token = github._write_account(str(tmp_path), _reference(), timed_out="late")

    assert (login, token) == (SHOWN, f"token-for-{SHOWN}")
    assert fake_gh.listings == 2
    # gh is told which account's token to give, so a `gh auth switch` after the listing can't
    # change who the write runs as.
    assert ["auth", "token", "--user", SHOWN, "-h", "github.com"] in fake_gh.gh()


def test_with_no_saved_login_another_active_account_refuses(
    fake_gh: FakeGh, tmp_path: Path
) -> None:
    fake_gh.saved.update(login=None)  # type: ignore[attr-defined]

    with github.expected_account_scope(SHOWN), pytest.raises(AccountChangedError):
        github._write_account(str(tmp_path), _reference(), timed_out="late")

    assert not [argv for argv in fake_gh.gh() if argv[:2] == ["auth", "token"]]


def test_a_sandbox_compares_its_one_identity_and_runs_untokened(
    monkeypatch: pytest.MonkeyPatch, fake_gh: FakeGh, tmp_path: Path
) -> None:
    monkeypatch.setattr(github, "_in_sandbox", lambda: True)

    with github.expected_account_scope(SAVED):
        assert github._write_account(str(tmp_path), _reference(), timed_out="late") == (
            SAVED,
            None,
        )
    with github.expected_account_scope(SHOWN), pytest.raises(AccountChangedError):
        github._write_account(str(tmp_path), _reference(), timed_out="late")


def test_a_client_that_shows_no_account_keeps_todays_lookup(
    fake_gh: FakeGh, tmp_path: Path
) -> None:
    assert github._write_account(str(tmp_path), _reference(), timed_out="late") == (
        SAVED,
        f"token-for-{SAVED}",
    )
    with github.expected_account_scope(""):
        assert github._write_account(str(tmp_path), _reference(), timed_out="late")[0] == SAVED


@pytest.mark.parametrize("login", ["-octo", "octo--cat", "a" * 40, "octö", 7, "octo\n"])
def test_an_expected_account_that_isnt_a_login_is_invalid_input(login: object) -> None:
    with pytest.raises(InvalidPullRequestInput), github.expected_account_scope(login):
        pass


def test_a_bound_action_rechecks_its_login_for_each_write(fake_gh: FakeGh, tmp_path: Path) -> None:
    reference = _reference()
    with github.expected_account_scope(SAVED):
        with github._one_pr_account(str(tmp_path), reference, timed_out="late"):
            assert github._write_token(str(tmp_path), reference, timed_out="late") == (
                f"token-for-{SAVED}"
            )
            # A nested write under another expected account can't use this binding.
            with (
                github.expected_account_scope(SHOWN),
                pytest.raises(AccountChangedError),
            ):
                github._write_token(str(tmp_path), reference, timed_out="late")


# ── Every write refuses a mismatch: discovered, not listed by hand ─────────────


Call = Callable[[str, PullRequestRef], Any]
_THREAD = {"thread_id": "PRRT_1"}
_ANCHOR = {
    "path": "a.py",
    "side": "RIGHT",
    "line": 1,
    "start_line": None,
    "head_sha": HEAD,
    "base_sha": HEAD,
}

# Each write, with arguments that reach its account lookup.
WRITES: dict[str, Call] = {
    "facet.create_comment": lambda root, ref: PULL_REQUESTS.create_comment(root, ref, body="Hi"),
    "facet.create_review_thread": lambda root, ref: PULL_REQUESTS.create_review_thread(
        root, ref, body="Hi", anchor=_ANCHOR
    ),
    "facet.disable_auto_merge": lambda root, ref: PULL_REQUESTS.disable_auto_merge(root, ref),
    "facet.edit_details": lambda root, ref: PULL_REQUESTS.edit_details(
        root, ref, title="New", body=None
    ),
    "facet.edit_labels": lambda root, ref: PULL_REQUESTS.edit_labels(
        root, ref, add=["bug"], remove=[]
    ),
    "facet.edit_reviewers": lambda root, ref: PULL_REQUESTS.edit_reviewers(
        root, ref, add=[ReviewerRef(login="octocat", kind="user")], remove=[]
    ),
    "facet.merge": lambda root, ref: PULL_REQUESTS.merge(
        root, ref, merge_method="squash", expected_head=HEAD
    ),
    "facet.merge_as": lambda root, ref: PULL_REQUESTS.merge_as(
        root, ref, merge_method="squash", expected_head=HEAD, account=SAVED
    ),
    "facet.reply_to_review_thread": lambda root, ref: PULL_REQUESTS.reply_to_review_thread(
        root, ref, body="Hi", **_THREAD
    ),
    "facet.upload_attachment": lambda root, ref: PULL_REQUESTS.upload_attachment(
        root, ref, name="a.png", content_type="image/png", content=b"png"
    ),
    "github_reviews.add_pending_review_comment": lambda root, ref: (
        github_reviews.add_pending_review_comment(
            root,
            ref,
            body="Hi",
            anchor=_ANCHOR,
            pending_review_id="PRR_1",
            expected_head=HEAD,
        )
    ),
    "github_reviews.add_pending_review_reply": lambda root, ref: (
        github_reviews.add_pending_review_reply(
            root, ref, body="Hi", pending_review_id="PRR_1", expected_head=HEAD, **_THREAD
        )
    ),
    "github_reviews.add_reaction": lambda root, ref: github_reviews.add_reaction(
        root, ref, kind="issue", comment_id=1, content="+1"
    ),
    "github_reviews.delete_comment": lambda root, ref: github_reviews.delete_comment(
        root, ref, kind="issue", comment_id=1
    ),
    "github_reviews.delete_pending_review_comment": lambda root, ref: (
        github_reviews.delete_pending_review_comment(
            root, ref, comment_node_id="PRRC_1", pending_review_id="PRR_1"
        )
    ),
    "github_reviews.discard_pending_review": lambda root, ref: (
        github_reviews.discard_pending_review(root, ref, pending_review_id="PRR_1")
    ),
    "github_reviews.edit_comment": lambda root, ref: github_reviews.edit_comment(
        root, ref, kind="issue", comment_id=1, body="Hi", expected_body_sha256="0" * 64
    ),
    "github_reviews.remove_reaction": lambda root, ref: github_reviews.remove_reaction(
        root, ref, kind="issue", comment_id=1, content="+1"
    ),
    "github_reviews.set_thread_resolved": lambda root, ref: github_reviews.set_thread_resolved(
        root, ref, resolved=True, **_THREAD
    ),
    "github_reviews.start_pending_review": lambda root, ref: github_reviews.start_pending_review(
        root, ref, commit_oid=HEAD
    ),
    "github_reviews.submit_pending_review": lambda root, ref: github_reviews.submit_pending_review(
        root, ref, event="COMMENT", body="Hi", commit_oid=HEAD, pending_review_id="PRR_1"
    ),
    "github_reviews.submit_review": lambda root, ref: github_reviews.submit_review(
        root, ref, event="COMMENT", body="Hi", commit_oid=HEAD
    ),
    "github_reviews.update_pending_review_comment": lambda root, ref: (
        github_reviews.update_pending_review_comment(
            root,
            ref,
            comment_node_id="PRRC_1",
            body="Hi",
            expected_body_sha256="0" * 64,
            pending_review_id="PRR_1",
        )
    ),
    "github_review_threads.create_thread": lambda root, ref: github_review_threads.create_thread(
        root, ref, body="Hi", anchor=_ANCHOR
    ),
    "github_review_threads.reply": lambda root, ref: github_review_threads.reply(
        root, ref, body="Hi", **_THREAD
    ),
    "github_lifecycle.enable_auto_merge": lambda root, ref: github_lifecycle.enable_auto_merge(
        root, [github_lifecycle.AutoMergeItem(ref, "squash", HEAD)]
    ),
    "github_lifecycle.set_draft": lambda root, ref: github_lifecycle.set_draft(
        root, ref, draft=True
    ),
    "github_lifecycle.set_state": lambda root, ref: github_lifecycle.set_state(
        root, ref, state="closed"
    ),
    "github_merge_queue.dequeue": lambda root, ref: github_merge_queue.dequeue(root, ref),
    "github_merge_queue.enqueue": lambda root, ref: github_merge_queue.enqueue(
        root, ref, expected_head_oid=HEAD
    ),
    "github_graphql.mutate": lambda root, ref: github_graphql.mutate(
        root, ref, "mutation { x }", "x", action="change this pull request"
    ),
}

# Public callables that make no change, each with why.
NOT_WRITES: dict[str, str] = {
    "github_reviews.get_pending_review": "a read of the viewer's pending review",
    "github_pending_reviews.forget_pending_review": "drops a cached read",
    "github_pending_reviews.get_pending_review": "a read",
    "github_pending_reviews.new_draft_reply": "shapes a read's node",
    "github_pending_reviews.new_draft_thread": "shapes a read's node",
    "github_pending_reviews.own_pending_node": "shapes a read's node",
    "github_pending_reviews.own_pending_review": "a read",
    "github_review_threads.read_comments": "a read",
    "github_review_threads.read_threads": "a read",
    "github_merge_queue.get_merge_queue": "a read",
    "github_graphql.pull_request_node": "a read",
    "github_graphql.refusal_or_moved_head": "a read after a refused write",
    "github_graphql.require_head": "a read",
    **{
        f"facet.{name}": "a read, or the host's own choice of account or remote"
        for name in (
            "changed_files",
            "commit_diff",
            "commits",
            "compare_diff",
            "file_diff",
            "mcp_prs",
            "merge_options",
            "on_inferred_pr",
            "pinned_changed_files",
            "pinned_diff",
            "pr_diff",
            "pr_from_object",
            "pr_status",
            "pr_title",
            "reference_info",
            "repo_labels",
            "review_candidates",
            "review_thread_comments",
            "review_threads",
            "set_preference",
            "shell_pr_operations",
            "titles_available",
            "verify_accessible",
            "workspace_info",
        )
    },
}

_MODULES: tuple[ModuleType, ...] = (
    github_reviews,
    github_pending_reviews,
    github_review_threads,
    github_lifecycle,
    github_merge_queue,
    github_graphql,
)


def _discovered() -> set[str]:
    names = {
        f"{module.__name__.rsplit('.', 1)[-1]}.{name}"
        for module in _MODULES
        for name, value in inspect.getmembers(module, inspect.isfunction)
        if not name.startswith("_") and value.__module__ == module.__name__
    }
    names |= {
        f"facet.{name}"
        for name, _ in inspect.getmembers(GitHubPullRequests, inspect.isfunction)
        if not name.startswith("_")
    }
    return names


def test_every_public_pull_request_callable_is_classified() -> None:
    discovered = _discovered()

    assert discovered - set(WRITES) - set(NOT_WRITES) == set(), "classify each new callable"
    assert set(WRITES) | set(NOT_WRITES) <= discovered | set(), "drop callables that are gone"


@pytest.mark.parametrize("write", ["facet.merge", "facet.disable_auto_merge", "facet.merge_as"])
def test_a_sandbox_merge_as_the_account_the_client_showed_runs_untokened(
    monkeypatch: pytest.MonkeyPatch, fake_gh: FakeGh, tmp_path: Path, write: str
) -> None:
    """A sandbox's one identity has no token of its own, which isn't a signed-out account."""
    monkeypatch.setattr(github, "_in_sandbox", lambda: True)

    with github.expected_account_scope(SAVED):
        WRITES[write](str(tmp_path), _reference())

    assert [argv[:2] for argv in fake_gh.writes()] == [["pr", "merge"]]
    assert not [argv for argv in fake_gh.gh() if argv[:2] == ["auth", "token"]]


@pytest.mark.parametrize("write", sorted(WRITES))
def test_every_write_refuses_an_account_the_client_didnt_show(
    fake_gh: FakeGh, tmp_path: Path, write: str
) -> None:
    # Each write's own preconditions hold, so it reaches its account lookup.
    fake_gh.in_merge_queue = write != "github_merge_queue.enqueue"
    with github.expected_account_scope(SHOWN):
        try:
            result: Any = WRITES[write](str(tmp_path), _reference())
        except AccountChangedError:
            result = None

    assert fake_gh.writes() == []
    if result is not None:
        # A batch answers per item instead of raising; it names the account it would run as.
        assert f"@{SAVED}" in json.dumps(result)
