"""Which GitHub account a pull request's reads and writes run as, and which logins can be chosen.

A login is saved, or used for a merge, only once gh lists it on the pull request's host, and is
saved as gh spells it. A saved login gh can't sign in as refuses every read and write rather than
run as another account; a managed sandbox always runs as its own identity instead. Every case runs
against a fake ``gh`` and an isolated config home.
"""

from __future__ import annotations

import ast
import functools
import json
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from omnigent.runner import github_resource as github
from omnigent.runner import pr_resource
from omnigent.runner.pull_request_errors import (
    InvalidPullRequestInput,
    PullRequestError,
    SandboxAccountError,
    SignedOutAccountError,
)
from omnigent.runner.session_prs import PullRequestRef, SessionPrRegistry

PR_URL = "https://github.com/example-org/example-repo/pull/17"
REPOSITORY_KEY = "github.com/example-org/example-repo"
LIST_ACCOUNTS = ["auth", "status", "--json", "hosts"]
HEAD = "a" * 40
REPO_ROOT = Path(__file__).resolve().parents[2]

GhCall = tuple[list[str], str | None]


def _account(
    login: str, *, host: str = "github.com", active: bool = False, state: str = "success"
):
    return {"login": login, "active": active, "state": state, "host": host}


class FakeGh:
    """A fake ``gh``: lists ``accounts``, has a token for each login in ``tokens``.

    :ivar listing: What ``gh auth status --json hosts`` answers: ``(exit code, stdout)``; by
        default the JSON of ``accounts``.
    :ivar unanswered: Logins whose token lookup gh can't answer, as when it times out.
    """

    def __init__(self, accounts: list[dict[str, Any]], tokens: set[str]) -> None:
        self.accounts = accounts
        self.tokens = tokens
        self.listing: tuple[int | None, str] | None = None
        self.unanswered: set[str] = set()
        self.calls: list[GhCall] = []

    def __call__(
        self, argv: list[str], *, cwd: str, token: str | None = None, **_options: Any
    ) -> tuple[int | None, str, str]:
        self.calls.append((list(argv), token))
        if argv == LIST_ACCOUNTS:
            if self.listing is not None:
                code, out = self.listing
                return code, out, ""
            hosts: dict[str, list[dict[str, Any]]] = {}
            for account in self.accounts:
                hosts.setdefault(account["host"], []).append(account)
            return 0, json.dumps({"hosts": hosts}), ""
        if argv[:3] == ["auth", "token", "--user"]:
            login = argv[3]
            if login in self.unanswered:
                return None, "", "timed out"
            if login in self.tokens:
                return 0, f"token-{login}\n", ""
            return 1, "", f"no oauth token found for github.com account {login}"
        if argv[:2] == ["auth", "token"]:
            return 0, "token-active\n", ""
        return 0, json.dumps({"number": 17, "url": PR_URL, "title": "Fix", "state": "OPEN"}), ""

    def commands(self) -> list[list[str]]:
        return [argv for argv, _token in self.calls]

    def sent(self) -> list[GhCall]:
        """The calls that weren't an account listing or token lookup."""
        return [(argv, token) for argv, token in self.calls if argv[:1] != ["auth"]]


@pytest.fixture
def config_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("IS_SANDBOX", raising=False)
    return tmp_path


@pytest.fixture
def fake(config_home: Path, monkeypatch: pytest.MonkeyPatch) -> FakeGh:
    """gh signed in to github.com as `work` (active) and `personal`, with both tokens."""
    gh = FakeGh([_account("work", active=True), _account("personal")], tokens={"work", "personal"})
    monkeypatch.setattr(github, "_gh", gh)
    monkeypatch.setattr(github, "_in_sandbox", lambda: False)
    monkeypatch.setattr(github, "_workspace_key", lambda _root: "/workspace")
    monkeypatch.setattr(github, "_workspace_host", lambda _root: "github.com")
    return gh


def _reference() -> PullRequestRef:
    return PullRequestRef.from_url(PR_URL)


def _saved() -> str | None:
    return github._config.github_account_preference(REPOSITORY_KEY)


def _check(login: str, host: str | None = "github.com") -> tuple[str, str]:
    with github._gh_deadline_scope(time.monotonic() + 30):
        return github._checked_login_token("/workspace", host, login)


# ── The allow-list ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("requested", "spelled"),
    [("personal", "personal"), ("PERSONAL", "personal"), ("mona-cat_octo", "mona-cat_octo")],
)
def test_a_listed_login_is_accepted_as_gh_spells_it(
    fake: FakeGh, requested: str, spelled: str
) -> None:
    fake.accounts.append(_account("mona-cat_octo"))
    fake.tokens.add("mona-cat_octo")

    assert _check(requested) == (spelled, f"token-{spelled}")


@pytest.mark.parametrize(
    "requested",
    ["a" * 40, "personäl", "personal\n", "pers\x00onal", "per sonal", " personal", ""],
    ids=["40-characters", "non-ascii", "newline", "control", "space", "leading-space", "empty"],
)
def test_a_login_of_the_wrong_shape_is_refused_before_any_gh_call(
    fake: FakeGh, requested: str
) -> None:
    with pytest.raises(InvalidPullRequestInput, match="Choose an account gh is signed in to"):
        _check(requested)

    assert fake.calls == []


@pytest.mark.parametrize(
    "accounts",
    [
        [_account("work", active=True)],
        [_account("personal", host="git.example.com")],
        [_account("personal", state="error")],
    ],
    ids=["unlisted", "listed-for-another-host", "listed-but-failing"],
)
def test_a_login_gh_doesnt_list_on_the_host_is_refused_with_no_token_read(
    fake: FakeGh, accounts: list[dict[str, Any]]
) -> None:
    fake.accounts = accounts

    with pytest.raises(InvalidPullRequestInput, match="Choose an account gh is signed in to"):
        _check("personal")

    assert fake.commands() == [LIST_ACCOUNTS]


def test_a_host_is_compared_in_any_case(fake: FakeGh) -> None:
    fake.accounts = [_account("personal", host="GitHub.com")]

    assert _check("personal", host="github.com")[0] == "personal"


@pytest.mark.parametrize(
    "listing",
    [(None, ""), (1, ""), (0, ""), (0, "not json"), (1, "Unknown flag: --json"), (0, "{}")],
    ids=["timed-out", "failed", "empty", "not-json", "older-gh", "no-hosts"],
)
def test_an_unreadable_account_list_refuses_the_choice(
    fake: FakeGh, listing: tuple[int | None, str]
) -> None:
    fake.listing = listing

    with pytest.raises(PullRequestError, match="Couldn't read the host's GitHub sign-in"):
        _check("personal")

    assert fake.commands() == [LIST_ACCOUNTS]


def test_a_listed_login_without_a_token_is_refused(fake: FakeGh) -> None:
    fake.tokens = {"work"}

    with pytest.raises(SignedOutAccountError, match="account personal isn't signed in"):
        _check("personal")


def test_a_workspace_on_an_unknown_host_refuses_a_choice(fake: FakeGh) -> None:
    with pytest.raises(PullRequestError, match="which GitHub host"):
        _check("personal", host=None)

    assert fake.calls == []


# ── Every way a choice arrives goes through the allow-list ───────────────────


@pytest.fixture
def tracked(fake: FakeGh, config_home: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """The PR tracked by `session`; reads after a choice are stubbed."""
    SessionPrRegistry("session").record([_reference()], relationship="created", source="test")
    monkeypatch.setattr(pr_resource, "pr_info", lambda _root, **_kwargs: {"stub": True})
    return str(config_home)


def test_choosing_a_listed_account_for_a_pull_request_saves_gh_s_spelling(
    tracked: str, fake: FakeGh
) -> None:
    pr_resource.set_pr_preference(tracked, account="Personal", session_id="session", pr_url=PR_URL)

    assert _saved() == "personal"


@pytest.mark.parametrize("account", ["someone-else", "a" * 40, "per\nsonal"])
def test_choosing_an_unlisted_account_for_a_pull_request_saves_nothing(
    tracked: str, fake: FakeGh, account: str
) -> None:
    github._config.set_github_account_preference(REPOSITORY_KEY, "work")

    with pytest.raises(InvalidPullRequestInput):
        pr_resource.set_pr_preference(
            tracked, account=account, session_id="session", pr_url=PR_URL
        )

    assert _saved() == "work"


def test_choosing_an_unlisted_account_for_the_workspace_saves_nothing_and_sets_no_remote(
    fake: FakeGh, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(github, "_proposed_remote_host", lambda _root, _remote: "github.com")

    with pytest.raises(InvalidPullRequestInput):
        github._set_preference("/workspace", None, account="someone-else", remote="upstream")

    assert github._config.github_account_preference("/workspace") is None
    assert fake.sent() == []


def test_clearing_a_choice_needs_no_listing(fake: FakeGh) -> None:
    github._config.set_github_account_preference(REPOSITORY_KEY, "personal")

    github._set_preference("/workspace", _reference(), account="", remote=None)

    assert _saved() is None
    assert fake.calls == []


def test_a_remote_is_passed_after_dashes(fake: FakeGh) -> None:
    github._set_preference("/workspace", None, account=None, remote="--upload-pack=evil")

    assert fake.commands() == [["repo", "set-default", "--", "--upload-pack=evil"]]


def test_a_sandbox_refuses_a_choice_before_reading_anything(
    tracked: str, fake: FakeGh, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pr_resource, "in_managed_sandbox", lambda: True)

    with pytest.raises(SandboxAccountError):
        pr_resource.set_pr_preference(
            tracked, account="personal", session_id="session", pr_url=PR_URL
        )

    assert fake.calls == []
    assert _saved() is None


# ── Merging as a confirmed account ──────────────────────────────────────────


def _merge_as(root: str, account: str) -> None:
    pr_resource.merge_pr_as(
        root,
        session_id="session",
        pr_url=PR_URL,
        merge_method="squash",
        expected_head=HEAD,
        account=account,
    )


def test_merging_as_an_unlisted_account_saves_nothing_and_sends_nothing(
    tracked: str, fake: FakeGh
) -> None:
    github._config.set_github_account_preference(REPOSITORY_KEY, "work")

    with pytest.raises(InvalidPullRequestInput):
        _merge_as(tracked, "someone-else")

    assert _saved() == "work"
    assert fake.sent() == []


def test_merging_as_a_listed_account_without_a_token_saves_nothing(
    tracked: str, fake: FakeGh
) -> None:
    fake.tokens = {"work"}

    with pytest.raises(SignedOutAccountError, match="account personal isn't signed in"):
        _merge_as(tracked, "personal")

    assert _saved() is None
    assert fake.sent() == []


def test_merging_as_a_listed_account_saves_it_and_runs_as_it(tracked: str, fake: FakeGh) -> None:
    _merge_as(tracked, "PERSONAL")

    assert _saved() == "personal"
    merges = [(argv, token) for argv, token in fake.sent() if argv[:2] == ["pr", "merge"]]
    assert [token for _argv, token in merges] == ["token-personal"]


def test_a_sandbox_merge_as_its_own_account_saves_nothing(
    tracked: str, fake: FakeGh, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(github, "_in_sandbox", lambda: True)
    monkeypatch.setattr(pr_resource, "in_managed_sandbox", lambda: True)
    fake.accounts = [_account("work", active=True)]

    _merge_as(tracked, "work")

    assert _saved() is None
    assert [argv[:2] for argv, _token in fake.sent()] == [["pr", "merge"]]


# ── A saved login gh can't sign in as ──────────────────────────────────────


@pytest.fixture
def stale(fake: FakeGh) -> FakeGh:
    """`gone` is saved for the repository and the workspace, but gh has no token for it."""
    github._config.set_github_account_preference(REPOSITORY_KEY, "gone")
    github._config.set_github_account_preference("/workspace", "gone")
    return fake


def test_the_report_names_a_signed_out_choice_and_offers_gh_s_accounts(stale: FakeGh) -> None:
    info = github._reference_info("/workspace", _reference())

    assert info["selected_account"] == "gone"
    assert info["selected_account_signed_in"] is False
    assert [account["login"] for account in info["accounts"]] == ["work", "personal"]
    assert info["pr"] is None
    assert stale.sent() == []


def test_the_workspace_report_names_a_signed_out_choice(
    stale: FakeGh, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(github, "_git", lambda _argv, **_kwargs: (0, "feature\n", ""))
    monkeypatch.setattr(github.shutil, "which", lambda _name: "/usr/bin/gh")

    info = github._workspace_github_info("/workspace")

    assert info["selected_account"] == "gone"
    assert info["selected_account_signed_in"] is False
    assert stale.sent() == []


READS: dict[str, Callable[[], object]] = {
    "the PR's read": lambda: github._pr_json("/workspace", _reference(), "number"),
    "its changed files": lambda: github._pr_changed_files("/workspace", _reference()),
    "the workspace branch's changed files": lambda: github._pr_changed_files("/workspace", None),
    "the workspace branch's patch": lambda: github._pr_patch("/workspace", None),
}


@pytest.mark.parametrize("read", READS.values(), ids=READS.keys())
def test_every_read_refuses_rather_than_run_as_another_account(
    stale: FakeGh, read: Callable[[], object]
) -> None:
    with pytest.raises(SignedOutAccountError, match="account gone isn't signed in"):
        with github._gh_deadline_scope(time.monotonic() + 30):
            read()

    assert stale.sent() == []


def test_a_token_lookup_gh_can_t_answer_isn_t_reported_as_signed_out(
    fake: FakeGh, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Outside any deadline, a lookup that times out refuses; it doesn't offer recovery."""
    monkeypatch.setattr(github, "_git", lambda _argv, **_kwargs: (0, "feature\n", ""))
    monkeypatch.setattr(github.shutil, "which", lambda _name: "/usr/bin/gh")
    github._config.set_github_account_preference(REPOSITORY_KEY, "personal")
    github._config.set_github_account_preference("/workspace", "personal")
    fake.unanswered = {"personal"}

    for report in (
        lambda: github._reference_info("/workspace", _reference()),
        lambda: github._workspace_github_info("/workspace"),
    ):
        with pytest.raises(PullRequestError, match="didn't answer in time") as refused:
            report()
        assert not isinstance(refused.value, SignedOutAccountError)
    assert fake.sent() == []


def test_a_signed_out_workspace_choice_isn_t_copied_to_a_pull_request(stale: FakeGh) -> None:
    github._config.set_github_account_preference(REPOSITORY_KEY, None)

    github._adopt_workspace_account("/workspace", _reference())

    assert _saved() is None


def test_a_signed_in_workspace_choice_is_copied_only_once_checked(fake: FakeGh) -> None:
    github._config.set_github_account_preference("/workspace", "personal")

    github._adopt_workspace_account("/workspace", _reference())

    assert _saved() == "personal"
    assert LIST_ACCOUNTS in fake.commands()


def test_a_sandbox_runs_as_its_own_identity_whatever_is_saved(
    stale: FakeGh, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(github, "_in_sandbox", lambda: True)

    info = github._reference_info("/workspace", _reference())

    assert "selected_account_signed_in" not in info
    assert info["selected_account"] == "work"
    assert github._pr_token("/workspace", _reference()) is None
    assert github._account_token_for("/workspace") is None
    assert not [argv for argv in stale.commands() if argv[:3] == ["auth", "token", "--user"]]


# ── Tokens in diagnostics ────────────────────────────────────────────────


def test_a_gh_invocation_never_shows_its_token() -> None:
    invocation = github._gh_invocation(["pr", "view"], token="secret-token", host="github.com")

    assert invocation.env is not None and invocation.env["GH_TOKEN"] == "secret-token"
    assert "secret-token" not in repr(invocation)
    assert "secret-token" not in str(invocation)


def test_a_chosen_account_never_shows_its_token() -> None:
    assert "secret-token" not in repr(github.ChosenAccount(login="work", token="secret-token"))


# ── One path from a saved login to a token ──────────────────────────────


@functools.cache
def _calls() -> frozenset[tuple[str, str, str]]:
    """``(called name, module, innermost function)`` of each call in ``omnigent/``, parsed once."""
    found: set[tuple[str, str, str]] = set()

    class Calls(ast.NodeVisitor):
        def __init__(self, module: str) -> None:
            self.module = module
            self.functions: list[str] = []

        def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
            self.functions.append(node.name)
            self.generic_visit(node)
            self.functions.pop()

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_Call(self, node: ast.Call) -> None:
            called = node.func
            named = (
                called.attr if isinstance(called, ast.Attribute) else getattr(called, "id", None)
            )
            if isinstance(named, str):
                function = self.functions[-1] if self.functions else "<module>"
                found.add((named, self.module, function))
            self.generic_visit(node)

    for path in (REPO_ROOT / "omnigent").rglob("*.py"):
        module = path.relative_to(REPO_ROOT).as_posix()
        Calls(module).visit(ast.parse(path.read_text(encoding="utf-8")))
    return frozenset(found)


def _callers(name: str) -> set[tuple[str, str]]:
    """``(module, innermost function)`` of every call to ``name`` in ``omnigent/``."""
    return {(module, function) for called, module, function in _calls() if called == name}


def test_only_the_account_rule_reads_a_saved_login() -> None:
    assert _callers("github_account_preference") == {
        ("omnigent/runner/github_resource.py", "_saved_login"),
    }


def test_only_the_account_rule_and_the_created_pr_lookup_read_a_login_s_token() -> None:
    assert _callers("_login_token") == {
        ("omnigent/runner/github_resource.py", "_chosen_account"),
        ("omnigent/runner/github_resource.py", "_checked_login_token"),
        ("omnigent/runner/github_resource.py", "_gh_auth_token"),
    }
    # Exempt: it tries every account gh lists to find PRs the user created, choosing none.
    assert _callers("_gh_auth_token") == {
        ("omnigent/runner/git_providers/github_created.py", "lookup"),
    }


@pytest.fixture(autouse=True)
def _no_deadline_left_over() -> Iterator[None]:
    yield
    assert github._gh_deadline.get() is None
