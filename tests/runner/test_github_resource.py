"""Tests for :mod:`omnigent.runner.github_resource`.

:func:`github_file_diff` (the on-demand expand-context reader) runs ``git show``
against a real temp repo. The PR-backed :func:`github_changed_files` /
:func:`github_pr_diff` shell out to ``gh``, stubbed here via :func:`_stub_gh`.
:func:`github_info`'s availability fallbacks, its account enumeration, and its
check-summary reducer need neither ``gh`` nor the network.
"""

from __future__ import annotations

import inspect
import json
import os
import shutil
import subprocess
import threading
import time
from collections.abc import Sequence
from pathlib import Path

import pytest

from omnigent.errors import OmnigentError
from omnigent.git_providers import load_facet
from omnigent.runner import gh_call_tally, github_resource, pr_resource
from omnigent.runner.github_resource import (
    _summarize_checks,
    github_changed_files,
    github_file_diff,
    github_info,
    github_pr_diff,
)
from omnigent.runner.session_prs import PullRequestRef
from tests._helpers.polling import poll_until
from tests.budgets import budget


def _stub_gh(
    monkeypatch: pytest.MonkeyPatch,
    responses: dict[tuple[str, ...], tuple[int, str, str]],
) -> None:
    """Stub ``github_resource._gh`` to answer by the argv's leading tokens.

    :param responses: Maps a leading-argv prefix (e.g. ``("pr", "view")``) to
        the ``(returncode, stdout, stderr)`` it should return.
    """

    def fake_gh(
        argv: Sequence[str], *, cwd: str, token: str | None = None
    ) -> tuple[int, str, str]:
        for prefix, value in responses.items():
            if tuple(argv[: len(prefix)]) == prefix:
                return value
        return (1, "", "no stub")

    monkeypatch.setattr(github_resource, "_gh", fake_gh)


GH_TOKEN_NAMES = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")


# A whole synthetic environment, so a failing comparison can only print these values.
SYNTHETIC_ENVIRONMENT = {
    "PATH": "/example/bin:/usr/bin",
    "HOME": "/home/example",
    "LANG": "C.UTF-8",
    "EXAMPLE_SETTING": "example-value",
    **{name: f"synthetic-{name.lower()}" for name in GH_TOKEN_NAMES},
}


@pytest.fixture
def gh_starts(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    """Record each process ``_gh`` starts, in a synthetic environment with ambient tokens."""
    starts: list[dict[str, object]] = []

    def run(
        argv: list[str], *, cwd: str, timeout: float, env: dict[str, str] | None = None
    ) -> tuple[int | None, str, str]:
        starts.append({"argv": argv, "cwd": cwd, "timeout": timeout, "env": env})
        return 0, "answer", ""

    monkeypatch.setattr(github_resource, "_run", run)
    monkeypatch.setattr(os, "environ", dict(SYNTHETIC_ENVIRONMENT))
    return starts


def _without_tokens(environment: dict[str, str]) -> dict[str, str]:
    return {name: value for name, value in environment.items() if name not in GH_TOKEN_NAMES}


@pytest.mark.parametrize("sandbox", [False, True], ids=["local", "sandbox"])
@pytest.mark.parametrize("token", [None, "chosen-token"], ids=["ambient", "chosen-account"])
def test_gh_starts_gh_with_todays_command_and_environment(
    monkeypatch: pytest.MonkeyPatch,
    gh_starts: list[dict[str, object]],
    sandbox: bool,
    token: str | None,
) -> None:
    """Pin the process every ``gh`` call starts: command, environment, cwd and timeout."""
    monkeypatch.setattr(github_resource, "_in_sandbox", lambda: sandbox)
    # The synthetic environment, plus what pytest itself sets during the call.
    ambient = dict(os.environ)
    argv = ["pr", "view", "7", "-R", "ghe.example.test/acme/repo", "--json", "number"]

    result = github_resource._gh(argv, cwd="/workspace", token=token)

    if not sandbox and token is None:
        expected_env = None
    else:
        expected_env = _without_tokens(ambient) if sandbox else dict(ambient)
        if token is not None:
            expected_env = {
                **_without_tokens(expected_env),
                "GH_TOKEN": token,
                "GH_ENTERPRISE_TOKEN": token,
            }
    assert result == (0, "answer", "")
    assert gh_starts == [
        {
            "argv": ["gh", *argv],
            "cwd": "/workspace",
            "timeout": github_resource._DEFAULT_GH_TIMEOUT_SECONDS,
            "env": expected_env,
        }
    ]


def test_gh_keeps_a_callers_timeout_and_starts_nothing_past_its_deadline(
    monkeypatch: pytest.MonkeyPatch, gh_starts: list[dict[str, object]]
) -> None:
    monkeypatch.setattr(github_resource, "_in_sandbox", lambda: False)

    github_resource._gh(["api", "user"], cwd="/workspace", timeout=90.0)
    with github_resource._gh_deadline_scope(0.0):
        late = github_resource._gh(["api", "user"], cwd="/workspace")

    assert late == (None, "", "gh deadline exceeded")
    assert gh_starts == [
        {"argv": ["gh", "api", "user"], "cwd": "/workspace", "timeout": 90.0, "env": None}
    ]


def test_a_gh_invocation_never_shows_its_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(github_resource, "_in_sandbox", lambda: False)
    # The environment it copies is synthetic, so a failure can't print real credentials.
    monkeypatch.setattr(os, "environ", dict(SYNTHETIC_ENVIRONMENT))
    invocation = github_resource._gh_invocation(["api", "user"], token="gho_secret", host=None)

    assert invocation.env is not None and invocation.env["GH_TOKEN"] == "gho_secret"
    shown = repr(invocation)
    assert [value for value in invocation.env.values() if value in shown] == []
    assert "api" in shown


def test_concurrent_steps_keep_their_own_target_host(
    monkeypatch: pytest.MonkeyPatch, gh_starts: list[dict[str, object]]
) -> None:
    """Two steps for different hosts, overlapping in two threads, each see only their own."""
    monkeypatch.setattr(github_resource, "_in_sandbox", lambda: False)
    built = github_resource._gh_invocation
    hosts_by_thread: dict[str, list[str | None]] = {}
    both_scoped = threading.Barrier(2, timeout=budget(10))

    def recording(argv: list[str], *, token: str | None, host: str | None):
        invocation = built(argv, token=token, host=host)
        hosts_by_thread.setdefault(threading.current_thread().name, []).append(invocation.host)
        return invocation

    monkeypatch.setattr(github_resource, "_gh_invocation", recording)

    def step(host: str) -> None:
        with github_resource.gh_target_host_scope(host):
            both_scoped.wait()
            github_resource._gh(["api", "user"], cwd="/workspace")
            both_scoped.wait()
            github_resource._gh(["api", "user"], cwd="/workspace")
        github_resource._gh(["api", "user"], cwd="/workspace")

    threads = [
        threading.Thread(target=step, args=(host,), name=name)
        for name, host in (("first", "One.Example.Test"), ("second", "two.example.test"))
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(budget(10))

    assert hosts_by_thread == {
        "first": ["one.example.test", "one.example.test", None],
        "second": ["two.example.test", "two.example.test", None],
    }
    assert [start["argv"] for start in gh_starts] == [["gh", "api", "user"]] * 6


def test_the_github_facet_targets_each_steps_reference_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    facet = load_facet("github", "pull_requests")
    seen: list[str | None] = []

    def record(*_args: object, **_kwargs: object) -> dict[str, object]:
        seen.append(github_resource._gh_target_host.get())
        return {"available": False}

    monkeypatch.setattr(github_resource, "_reference_info", record)
    monkeypatch.setattr(github_resource, "_workspace_github_info", record)
    reference = PullRequestRef.from_url("https://github.com/acme/repo/pull/7")
    enterprise = reference.model_copy(update={"host": "ghe.example.test"})

    facet.reference_info("/workspace", reference)
    facet.reference_info("/workspace", reference=enterprise)
    facet.workspace_info("/workspace")
    scoped = {
        name
        for name, value in vars(type(facet)).items()
        if callable(value) and getattr(value, "__wrapped__", None) is not None
    }
    takes_reference = {
        name
        for name, value in vars(type(facet)).items()
        if not name.startswith("_")
        and callable(value)
        and "reference" in inspect.signature(value).parameters
    }

    assert seen == ["github.com", "ghe.example.test", None]
    assert github_resource._gh_target_host.get() is None
    assert scoped == takes_reference
    assert "reference_info" in scoped and "workspace_info" not in scoped


def _git_env() -> dict[str, str]:
    """Env with a dummy git identity so commits don't need a configured user."""
    return {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }


def _run(argv: list[str], cwd: Path) -> None:
    subprocess.run(argv, cwd=cwd, check=True, capture_output=True, env=_git_env())


@pytest.fixture(scope="module")
def repo_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Builds :func:`repo`'s history once; each test works on its own copy."""
    template = tmp_path_factory.mktemp("repo-template")
    _run(["git", "init"], template)
    (template / "fileA.py").write_text("A base")
    (template / "fileB.py").write_text("B base")
    (template / "fileC.py").write_text("C base")
    _run(["git", "add", "."], template)
    _run(["git", "commit", "-m", "base"], template)
    _run(["git", "branch", "-M", "main"], template)

    _run(["git", "checkout", "-b", "feature"], template)
    (template / "fileA.py").write_text("A changed")
    (template / "newfile.py").write_text("new content")
    _run(["git", "rm", "fileB.py"], template)
    _run(["git", "add", "."], template)
    _run(["git", "commit", "-m", "feature"], template)
    return template


@pytest.fixture
def repo(tmp_path: Path, repo_template: Path) -> Path:
    """A repo with a ``main`` base and a ``feature`` branch that adds/edits/deletes.

    ``main``: fileA="A base", fileB="B base", fileC="C base".
    ``feature``: fileA→"A changed", fileB deleted, newfile added, fileC untouched.
    """
    shutil.copytree(repo_template, tmp_path, symlinks=True, dirs_exist_ok=True)
    return tmp_path


@pytest.fixture
def remote_repo(repo: Path) -> Path:
    """:func:`repo` with an ``origin`` remote on github.com."""
    _run(["git", "remote", "add", "origin", "https://github.com/example/app.git"], repo)
    return repo


def test_github_info_gh_not_installed(remote_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without ``gh`` there's no PR knowable, so base/pr/repo are null.

    ``available`` still reflects "is a git repo" and reports the branch; the tab
    is a pure PR view, so ``base_ref`` is null until a PR resolves it.
    """
    monkeypatch.setattr(github_resource.shutil, "which", lambda _name: None)
    info = github_info(str(remote_repo))
    assert "reason" not in info
    assert info["available"] is True
    assert info["gh_available"] is False
    assert info["authenticated"] is False
    assert info["branch"] == "feature"
    assert info["base_ref"] is None
    assert info["pr"] is None
    assert info["repo"] is None


def test_github_info_not_a_git_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A non-git workspace reports ``not_a_git_repo`` regardless of ``gh``."""
    monkeypatch.setattr(github_resource.shutil, "which", lambda _name: "/usr/bin/gh")
    info = github_info(str(tmp_path))
    assert info["available"] is False
    assert info["reason"] == "not_a_git_repo"


def test_github_info_pr_via_pr_view(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The PR resolves in one bare ``gh pr view --json`` — fork heads included.

    With the base repo and account pinned, ``gh`` resolves the current branch's
    PR itself (fork / triangular ``alice/feature`` head and all), so there's no
    head-ref heuristic and never a ``gh pr list`` call.
    """
    pr = {
        "number": 42,
        "title": "Add thing",
        "state": "OPEN",
        "url": "https://github.com/acme/repo/pull/42",
        "isDraft": True,
        "author": {"login": "alice"},
        "baseRefName": "main",
        "headRefName": "alice/feature",
        "statusCheckRollup": [],
    }
    calls: list[tuple[str, ...]] = []

    def fake_gh(
        argv: Sequence[str], *, cwd: str, token: str | None = None
    ) -> tuple[int, str, str]:
        calls.append(tuple(argv))
        head = tuple(argv[:2])
        if head == ("auth", "status"):
            return (0, "", "")
        if head == ("repo", "view"):
            return (0, json.dumps({"nameWithOwner": "acme/repo"}), "")
        if head == ("pr", "view"):
            return (0, json.dumps(pr), "")
        return (1, "", "no stub")

    monkeypatch.setattr(github_resource, "_gh", fake_gh)
    monkeypatch.setattr(github_resource.shutil, "which", lambda _name: "/usr/bin/gh")

    info = github_info(str(repo))
    assert info["pr"]["number"] == 42
    assert info["pr"]["head_ref"] == "alice/feature"
    assert info["pr"]["is_draft"] is True
    assert info["base_ref"] == "main"
    assert info["pr"]["checks_supported"] is True
    assert sum(c[:2] == ("pr", "view") for c in calls) == 1
    assert not any(c[:2] == ("pr", "list") for c in calls)


@pytest.mark.parametrize("host", ["github.com", "ghe.example.com"])
def test_github_info_no_pr(repo: Path, monkeypatch: pytest.MonkeyPatch, host: str) -> None:
    """A branch with no PR yields ``pr``/``base_ref`` null (bare ``gh pr view`` empty).

    gh's "no pull requests" failure names no refused field, so it is not retried. The
    reachable repo is the workspace's and names its host.
    """
    calls: list[tuple[str, ...]] = []

    def fake_gh(
        argv: Sequence[str], *, cwd: str, token: str | None = None
    ) -> tuple[int, str, str]:
        calls.append(tuple(argv))
        head = tuple(argv[:2])
        if head == ("auth", "status"):
            return (0, "", "")
        if head == ("repo", "view"):
            fields = argv[argv.index("--json") + 1].split(",")
            view = {"nameWithOwner": "corp/app", "url": f"https://{host}/corp/app"}
            return (0, json.dumps({k: v for k, v in view.items() if k in fields}), "")
        if head == ("pr", "view"):
            return (1, "", "no pull requests found for branch")
        return (1, "", "no stub")

    monkeypatch.setattr(github_resource, "_gh", fake_gh)
    monkeypatch.setattr(github_resource.shutil, "which", lambda _name: "/usr/bin/gh")

    info = github_info(str(repo))
    assert info["pr"] is None
    assert info["base_ref"] is None
    assert sum(c[:2] == ("pr", "view") for c in calls) == 1
    assert info["repo"] == info["workspace_repo"] == {"name_with_owner": "corp/app", "host": host}


def test_reference_info_without_gh_reports_repo_host(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tracked PR names its host even when gh is missing and no PR loads."""
    monkeypatch.setattr(github_resource.shutil, "which", lambda _name: None)
    reference = PullRequestRef(
        host="ghe.example.com",
        repository="corp/app",
        number=7,
        url="https://ghe.example.com/corp/app/pull/7",
    )

    info = github_resource._reference_info(str(repo), reference)
    assert info["pr"] is None
    assert info["repo"] == {"name_with_owner": "corp/app", "host": "ghe.example.com"}


def test_github_info_pr_via_commit_fork_fallback(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fork PR (``git pp`` to a fork, renamed remote branch): ``gh pr view`` misses
    on the branch name, but the pushed commit resolves the PR from the FORK repo,
    and the PR is then fetched from its own base repo.
    """
    # origin is the fork the branch was pushed to; the PR's base is upstream.
    _run(["git", "remote", "add", "origin", "git@github.com:daniellok-db/repo.git"], repo)
    pr = {
        "number": 77,
        "title": "Renamed head",
        "state": "OPEN",
        "url": "https://github.com/acme/repo/pull/77",
        "isDraft": False,
        "author": {"login": "daniellok-db"},
        "baseRefName": "main",
        "headRefName": "daniellok-db/feature",
        "statusCheckRollup": [],
    }
    calls: list[tuple[str, ...]] = []

    def fake_gh(
        argv: Sequence[str], *, cwd: str, token: str | None = None
    ) -> tuple[int, str, str]:
        calls.append(tuple(argv))
        if list(argv[:4]) == ["auth", "status", "--json", "hosts"]:
            me = {"login": "daniellok-db", "active": True, "state": "success"}
            return (0, json.dumps({"hosts": {"github.com": [me]}}), "")
        if tuple(argv[:2]) == ("repo", "view"):
            return (0, json.dumps({"nameWithOwner": "acme/repo"}), "")
        # Current-branch lookup misses (gh can't name the renamed fork head).
        if tuple(argv[:2]) == ("pr", "view") and argv[2] == "--json":
            return (1, "", 'no pull requests found for branch "daniellok-db:feature"')
        # The commit lives in the fork, so only the fork's commits/pulls matches.
        if argv[0] == "api" and "repos/daniellok-db/repo/commits/" in argv[1]:
            row = {"number": 77, "state": "open", "base": {"repo": {"full_name": "acme/repo"}}}
            return (0, json.dumps([row]), "")
        # The full object is fetched from the PR's base repo via explicit -R.
        if tuple(argv[:2]) == ("pr", "view") and "-R" in argv:
            assert argv[argv.index("-R") + 1] == "acme/repo"
            assert argv[2] == "77"
            return (0, json.dumps(pr), "")
        return (1, "", "no stub")

    monkeypatch.setattr(github_resource, "_gh", fake_gh)
    monkeypatch.setattr(github_resource.shutil, "which", lambda _name: "/usr/bin/gh")

    info = github_info(str(repo))
    assert info["pr"]["number"] == 77
    assert info["pr"]["head_ref"] == "daniellok-db/feature"
    assert info["base_ref"] == "main"
    # With no default set yet, gh's default becomes the PR's base, passed after `--`.
    assert ("repo", "set-default", "--", "acme/repo") in calls
    # Resolved via the FORK's commits/{sha}/pulls, never a base-repo branch list.
    assert any(c[0] == "api" and "daniellok-db/repo/commits/" in c[1] for c in calls)


def test_github_info_no_false_positive_on_default_branch(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On master, the commit fallback must NOT surface the merged PR that
    introduced the tip: gh pr view finds nothing and the fallback returns a
    closed row, so github_info reports no PR."""
    _run(["git", "remote", "add", "origin", "git@github.com:daniellok-db/repo.git"], repo)
    calls: list[tuple[str, ...]] = []

    def fake_gh(
        argv: Sequence[str], *, cwd: str, token: str | None = None
    ) -> tuple[int, str, str]:
        calls.append(tuple(argv))
        if list(argv[:4]) == ["auth", "status", "--json", "hosts"]:
            me = {"login": "daniellok-db", "active": True, "state": "success"}
            return (0, json.dumps({"hosts": {"github.com": [me]}}), "")
        if tuple(argv[:2]) == ("repo", "view"):
            return (0, json.dumps({"nameWithOwner": "acme/repo"}), "")
        if tuple(argv[:2]) == ("pr", "view"):  # no open PR for master
            return (1, "", 'no pull requests found for branch "daniellok-db:feature"')
        if argv[0] == "api" and "/commits/" in argv[1]:
            # commits/{master-tip}/pulls → the MERGED PR that introduced the tip.
            row = {
                "number": 20050,
                "state": "closed",
                "base": {"ref": "feature", "repo": {"full_name": "acme/repo"}},
            }
            return (0, json.dumps([row]), "")
        return (1, "", "no stub")

    monkeypatch.setattr(github_resource, "_gh", fake_gh)
    monkeypatch.setattr(github_resource.shutil, "which", lambda _name: "/usr/bin/gh")

    info = github_info(str(repo))
    assert info["pr"] is None
    assert info["base_ref"] is None
    # It did consult the commit endpoint (so this proves the closed row was
    # rejected, not that the fallback was skipped) but never fetched the PR body.
    assert any(c[0] == "api" and "/commits/" in c[1] for c in calls)
    assert not any(tuple(c[:2]) == ("pr", "view") and "-R" in c for c in calls)


def test_github_info_no_pr_runs_commit_lookup_and_repo_probe_side_by_side(
    remote_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no PR, the commit lookup and ``gh repo view`` overlap; the answer is unchanged.

    Each call waits at a two-party barrier, so the read finishes only when they run at
    once: run one after another, the first would time out at the barrier.
    """
    # One SHA, so exactly two calls meet at the barrier.
    monkeypatch.setattr(github_resource, "_head_commit_shas", lambda _root: ["tip"])
    overlap = threading.Barrier(2, timeout=5)
    calls: list[tuple[str, ...]] = []

    def fake_gh(
        argv: Sequence[str], *, cwd: str, token: str | None = None
    ) -> tuple[int, str, str]:
        calls.append(tuple(argv))
        if tuple(argv[:2]) == ("pr", "view"):
            return (1, "", 'no pull requests found for branch "feature"')
        if argv[0] == "api" and argv[1].endswith("/pulls"):
            overlap.wait()
            return (0, "[]", "")
        if tuple(argv[:2]) == ("repo", "view"):
            overlap.wait()
            url = "https://github.com/example/app"
            return (0, json.dumps({"nameWithOwner": "example/app", "url": url}), "")
        return (1, "", "no stub")

    monkeypatch.setattr(github_resource, "_gh", fake_gh)
    monkeypatch.setattr(github_resource.shutil, "which", lambda _name: "/usr/bin/gh")

    info = github_info(str(remote_repo))
    assert info["pr"] is None
    assert info["base_ref"] is None
    assert info["authenticated"] is True
    assert info["repo"] == {"name_with_owner": "example/app", "host": "github.com"}
    assert info["workspace_repo"] == info["repo"]
    assert "accounts" not in info
    # Each call ran exactly once, the PR view first.
    assert calls[0][:2] == ("pr", "view")
    assert sum(c[:2] == ("repo", "view") for c in calls) == 1
    assert sum(c[0] == "api" for c in calls) == 1


def test_github_info_pr_via_commit_ignores_the_side_by_side_repo_probe(
    remote_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A PR found by commit wins over the probe that ran beside it, even a failed one."""
    pr = {
        "number": 9,
        "title": "t",
        "state": "OPEN",
        "url": "https://github.com/example/app/pull/9",
        "baseRefName": "main",
        "headRefName": "feature",
        "statusCheckRollup": [],
    }

    def fake_gh(
        argv: Sequence[str], *, cwd: str, token: str | None = None
    ) -> tuple[int, str, str]:
        if tuple(argv[:2]) == ("pr", "view") and argv[2] == "--json":
            return (1, "", "no pull requests found")
        if argv[0] == "api" and argv[1].endswith("/pulls"):
            row = {"number": 9, "state": "open", "base": {"repo": {"full_name": "example/app"}}}
            return (0, json.dumps([row]), "")
        if tuple(argv[:2]) == ("pr", "view") and "-R" in argv:
            return (0, json.dumps(pr), "")
        if tuple(argv[:2]) == ("repo", "view"):
            return (1, "", "HTTP 502")
        return (0, "", "")

    monkeypatch.setattr(github_resource, "_gh", fake_gh)
    monkeypatch.setattr(github_resource.shutil, "which", lambda _name: "/usr/bin/gh")

    info = github_info(str(remote_repo))
    assert info["pr"]["number"] == 9
    assert info["base_ref"] == "main"
    assert info["repo"] == {"name_with_owner": "example/app", "host": "github.com"}
    assert "rate_limited" not in info
    assert "accounts" not in info


def test_resolve_pr_via_commit_looks_up_every_sha_at_once_and_keeps_sha_order(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The per-SHA lookups overlap, and the ``@{push}`` SHA's PR still wins over HEAD's."""
    monkeypatch.setattr(github_resource, "_commit_lookup_repo", lambda _root: "acme/repo")
    monkeypatch.setattr(github_resource, "_head_commit_shas", lambda _root: ["pushed", "head"])
    overlap = threading.Barrier(2, timeout=5)
    head_answered = threading.Event()
    numbers = {"pushed": 1, "head": 2}

    def fake_gh(
        argv: Sequence[str], *, cwd: str, token: str | None = None
    ) -> tuple[int, str, str]:
        sha = argv[1].split("/commits/")[1].removesuffix("/pulls")
        overlap.wait()
        row = {"number": numbers[sha], "state": "open", "base": {"repo": {"full_name": "a/b"}}}
        # HEAD answers first, so a first-answer-wins bug would pick its PR.
        if sha == "head":
            head_answered.set()
        else:
            assert head_answered.wait(timeout=5)
        return (0, json.dumps([row]), "")

    monkeypatch.setattr(github_resource, "_gh", fake_gh)
    assert github_resource._resolve_pr_via_commit(str(repo)) == (1, "a/b")


def test_resolve_pr_via_commit_falls_back_to_head_when_the_pushed_sha_has_no_pr(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed or empty ``@{push}`` lookup still falls to HEAD's answer, as before."""
    monkeypatch.setattr(github_resource, "_commit_lookup_repo", lambda _root: "acme/repo")
    monkeypatch.setattr(github_resource, "_head_commit_shas", lambda _root: ["pushed", "head"])

    def fake_gh(
        argv: Sequence[str], *, cwd: str, token: str | None = None
    ) -> tuple[int, str, str]:
        if "/commits/pushed/" in argv[1]:
            return (1, "", "HTTP 404")
        row = {"number": 2, "state": "open", "base": {"repo": {"full_name": "a/b"}}}
        return (0, json.dumps([row]), "")

    monkeypatch.setattr(github_resource, "_gh", fake_gh)
    assert github_resource._resolve_pr_via_commit(str(repo)) == (2, "a/b")


def test_side_by_side_reports_a_deadline_cut_in_a_worker_and_keeps_order() -> None:
    """A deadline that cut a call short in a worker thread reads as timed out here too."""

    def cut_short() -> str:
        github_resource._gh_timed_out.set(True)
        return "cut"

    with github_resource._gh_deadline_scope(time.monotonic() + 60):
        results = github_resource._side_by_side([lambda: "ok", cut_short])
        assert results == ["ok", "cut"]
        assert github_resource._gh_timed_out.get() is True
    with github_resource._gh_deadline_scope(time.monotonic() + 60):
        assert github_resource._side_by_side([lambda: "a", lambda: "b"]) == ["a", "b"]
        assert github_resource._gh_timed_out.get() is False


def test_side_by_side_raises_after_every_call_and_still_reports_the_deadline() -> None:
    """One call raising doesn't hide a sibling's deadline cut, and the error still propagates."""
    both_started = threading.Barrier(2, timeout=5)
    finished: list[str] = []

    def fails() -> str:
        both_started.wait()
        raise RuntimeError("boom")

    def cut_short() -> str:
        both_started.wait()
        github_resource._gh_timed_out.set(True)
        finished.append("cut")
        return "cut"

    with github_resource._gh_deadline_scope(time.monotonic() + 60):
        with pytest.raises(RuntimeError, match="boom"):
            github_resource._side_by_side([fails, cut_short])
        assert github_resource._gh_timed_out.get() is True
    assert finished == ["cut"]


def test_github_info_no_pr_tally_names_the_same_callers_as_sequential_reads(
    remote_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``OMNIGENT_GH_CALL_TALLY`` names calls run on worker threads after the thread's callers.

    The keys are those the sequential no-PR read produced before its calls overlapped.
    """
    tally = gh_call_tally.GhCallTally(clock=lambda: 0.0)
    monkeypatch.setattr(gh_call_tally, "TALLY", tally)
    monkeypatch.setenv(gh_call_tally.TALLY_ENV, "1")
    monkeypatch.setattr(github_resource, "_head_commit_shas", lambda _root: ["a", "b"])
    monkeypatch.setattr(github_resource.shutil, "which", lambda _name: "/usr/bin/gh")
    monkeypatch.setattr(github_resource, "_account_token_for", lambda _root: None)
    run_for_real = github_resource._run

    def run(
        argv: list[str], *, cwd: str, timeout: float, env: dict[str, str] | None = None
    ) -> tuple[int | None, str, str]:
        if argv[0] != "gh":
            return run_for_real(argv, cwd=cwd, timeout=timeout, env=env)
        if argv[1:3] == ["repo", "view"]:
            url = "https://github.com/example/app"
            return (0, json.dumps({"nameWithOwner": "example/app", "url": url}), "")
        if argv[1] == "api":
            return (0, "[]", "")
        return (1, "", "no pull requests found")

    monkeypatch.setattr(github_resource, "_run", run)

    info = github_resource._workspace_github_info(str(remote_repo))
    assert info["pr"] is None
    assert info["repo"] == {"name_with_owner": "example/app", "host": "github.com"}
    assert tally.snapshot() == {
        ("api rest", None, "_resolve_pr_via_commit<_pr_view_json<_workspace_github_info"): 2,
        ("pr view", None, "_gh_pr_view_outcome<_pr_view_json<_workspace_github_info"): 1,
        ("repo view", None, "_workspace_github_info<read"): 1,
    }


def test_resolve_pr_via_commit_prefers_open(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """When one commit maps to several PRs (a stack), the open one is chosen, and
    the PR's own base repo is returned alongside the number."""
    monkeypatch.setattr(github_resource, "_commit_lookup_repo", lambda _root: "acme/repo")

    def fake_gh(
        argv: Sequence[str], *, cwd: str, token: str | None = None
    ) -> tuple[int, str, str]:
        if argv[0] == "api" and argv[1].endswith("/pulls"):
            rows = [
                {"number": 1, "state": "closed", "base": {"repo": {"full_name": "acme/repo"}}},
                {"number": 2, "state": "open", "base": {"repo": {"full_name": "acme/repo"}}},
            ]
            return (0, json.dumps(rows), "")
        return (1, "", "no stub")

    monkeypatch.setattr(github_resource, "_gh", fake_gh)
    assert github_resource._resolve_pr_via_commit(str(repo)) == (2, "acme/repo")


def test_resolve_pr_via_commit_rejects_closed_only(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only closed/merged rows → None. On master the endpoint returns the merged
    PR that introduced the tip; that's a false positive, not the branch's PR."""
    monkeypatch.setattr(github_resource, "_commit_lookup_repo", lambda _root: "mlflow/mlflow")

    def fake_gh(
        argv: Sequence[str], *, cwd: str, token: str | None = None
    ) -> tuple[int, str, str]:
        if argv[0] == "api" and argv[1].endswith("/pulls"):
            # A merged PR whose base is master — what /commits/{master-tip}/pulls returns.
            rows = [
                {
                    "number": 20050,
                    "state": "closed",
                    "base": {"ref": "master", "repo": {"full_name": "mlflow/mlflow"}},
                }
            ]
            return (0, json.dumps(rows), "")
        return (1, "", "no stub")

    monkeypatch.setattr(github_resource, "_gh", fake_gh)
    assert github_resource._resolve_pr_via_commit(str(repo)) is None


def test_resolve_pr_via_commit_skips_checkout_on_up_to_date_base(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fork whose default branch lags lists others' open PRs for the base tip.

    Only a branch with commits beyond the base branch has a PR of its own.
    """
    _run(["git", "remote", "add", "origin", "git@github.com:acme-dev/repo.git"], repo)
    _run(["git", "remote", "add", "upstream", "git@github.com:acme/repo.git"], repo)
    _run(["git", "update-ref", "refs/remotes/upstream/main", "main"], repo)

    def fake_gh(
        argv: Sequence[str], *, cwd: str, token: str | None = None
    ) -> tuple[int, str, str]:
        if argv[0] == "api" and argv[1].startswith("repos/acme-dev/repo/commits/"):
            row = {
                "number": 270,
                "state": "open",
                "base": {"ref": "main", "repo": {"full_name": "acme/repo"}},
            }
            return (0, json.dumps([row]), "")
        return (1, "", "no stub")

    monkeypatch.setattr(github_resource, "_gh", fake_gh)
    assert github_resource._resolve_pr_via_commit(str(repo)) == (270, "acme/repo")
    _run(["git", "checkout", "-q", "main"], repo)
    assert github_resource._resolve_pr_via_commit(str(repo)) is None


@pytest.mark.parametrize(
    ("lookup_remote", "mirror"),
    [
        pytest.param("origin", "mirror", id="origin-lookup"),
        pytest.param("fork", "origin", id="tracking-remote-lookup"),
    ],
)
def test_resolve_pr_via_commit_ignores_same_named_repo_on_another_host(
    repo: Path, monkeypatch: pytest.MonkeyPatch, lookup_remote: str, mirror: str
) -> None:
    """A same-named repo on another host is not the PR's base, so it can't hide the PR."""
    _run(["git", "remote", "add", lookup_remote, "git@github.com:acme-dev/repo.git"], repo)
    _run(["git", "remote", "add", "upstream", "git@github.com:acme/repo.git"], repo)
    _run(["git", "remote", "add", mirror, "git@gitlab.com:acme/repo.git"], repo)
    _run(["git", "remote", "add", "mirror-fork", "git@gitlab.com:acme-dev/repo.git"], repo)
    for branch in ("feature", "main"):
        _run(["git", "config", f"branch.{branch}.remote", lookup_remote], repo)
    _run(["git", "update-ref", "refs/remotes/upstream/main", "main"], repo)
    _run(["git", "update-ref", f"refs/remotes/{mirror}/main", "feature"], repo)
    row = {
        "number": 270,
        "state": "open",
        "base": {"ref": "main", "repo": {"full_name": "acme/repo"}},
    }
    _stub_gh(monkeypatch, {("api",): (0, json.dumps([row]), "")})

    assert github_resource._resolve_pr_via_commit(str(repo)) == (270, "acme/repo")
    _run(["git", "checkout", "-q", "main"], repo)
    assert github_resource._resolve_pr_via_commit(str(repo)) is None


@pytest.mark.parametrize(
    ("base_remote", "lookalike_ref"),
    [
        pytest.param(None, None, id="no-base-remote"),
        pytest.param("upstream", None, id="no-tracking-ref"),
        pytest.param("upstream", "refs/heads/refs/remotes/upstream/main", id="lookalike-branch"),
    ],
)
def test_resolve_pr_via_commit_keeps_open_pr_without_base_tracking_ref(
    repo: Path, monkeypatch: pytest.MonkeyPatch, base_remote: str | None, lookalike_ref: str | None
) -> None:
    """Without a local tracking ref of the PR's base branch, an open row is still accepted."""
    _run(["git", "remote", "add", "origin", "git@github.com:acme-dev/repo.git"], repo)
    if base_remote:
        _run(["git", "remote", "add", base_remote, "git@github.com:acme/repo.git"], repo)
    if lookalike_ref:
        _run(["git", "update-ref", lookalike_ref, "main"], repo)
    _run(["git", "checkout", "-q", "main"], repo)
    row = {
        "number": 270,
        "state": "open",
        "base": {"ref": "main", "repo": {"full_name": "acme/repo"}},
    }
    _stub_gh(monkeypatch, {("api",): (0, json.dumps([row]), "")})

    assert github_resource._resolve_pr_via_commit(str(repo)) == (270, "acme/repo")


def test_resolve_pr_via_commit_picks_later_open_pr_after_skipping_one(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row skipped because its base branch has the commit doesn't stop a later row matching."""
    _run(["git", "remote", "add", "origin", "git@github.com:acme-dev/repo.git"], repo)
    _run(["git", "remote", "add", "upstream", "git@github.com:acme/repo.git"], repo)
    _run(["git", "update-ref", "refs/remotes/upstream/main", "feature"], repo)
    rows = [
        {
            "number": 270,
            "state": "open",
            "base": {"ref": "main", "repo": {"full_name": "acme/repo"}},
        },
        {
            "number": 271,
            "state": "open",
            "base": {"ref": "release", "repo": {"full_name": "acme/repo"}},
        },
    ]
    _stub_gh(monkeypatch, {("api",): (0, json.dumps(rows), "")})

    assert github_resource._resolve_pr_via_commit(str(repo)) == (271, "acme/repo")


def test_resolve_pr_via_commit_none_without_repo(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No push-target repo (no remote) → returns None without an API call."""
    monkeypatch.setattr(github_resource, "_commit_lookup_repo", lambda _root: None)
    called: list[tuple[str, ...]] = []

    def fake_gh(
        argv: Sequence[str], *, cwd: str, token: str | None = None
    ) -> tuple[int, str, str]:
        called.append(tuple(argv))
        return (1, "", "no stub")

    monkeypatch.setattr(github_resource, "_gh", fake_gh)
    assert github_resource._resolve_pr_via_commit(str(repo)) is None
    assert not any(c[0] == "api" for c in called)


def test_commit_lookup_repo_prefers_tracking_remote(repo: Path) -> None:
    """The single push target is the branch's tracking remote (the fork), not the
    base — and just `origin` when no tracking remote is configured."""
    _run(["git", "remote", "add", "origin", "git@github.com:daniellok-db/repo.git"], repo)
    _run(["git", "remote", "add", "upstream", "git@github.com:acme/repo.git"], repo)
    # No branch.feature.remote yet → falls back to origin.
    assert github_resource._commit_lookup_repo(str(repo)) == "daniellok-db/repo"
    # With a tracking remote set, that wins.
    _run(["git", "config", "branch.feature.remote", "upstream"], repo)
    assert github_resource._commit_lookup_repo(str(repo)) == "acme/repo"


def test_head_commit_shas_includes_head(repo: Path) -> None:
    """HEAD is always a candidate SHA (a fresh branch has no @{push})."""
    import subprocess as _sp

    head = _sp.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.strip()
    assert head in github_resource._head_commit_shas(str(repo))


def test_github_info_enumerates_accounts_only_when_repo_unreachable(
    remote_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Accounts (for the selector) are enumerated only when the repo can't be
    reached — no PR resolves AND `gh repo view` fails."""
    hosts = {
        "hosts": {
            "github.com": [
                {"login": "alice", "active": True, "state": "success"},
                {"login": "bob", "active": False, "state": "success"},
            ]
        }
    }
    monkeypatch.setattr(github_resource, "_workspace_key", lambda _root: "/ws/x")
    monkeypatch.setattr(github_resource._config, "github_account_preference", lambda _key: None)

    def fake_gh(
        argv: Sequence[str], *, cwd: str, token: str | None = None
    ) -> tuple[int, str, str]:
        if list(argv[:4]) == ["auth", "status", "--json", "hosts"]:
            return (0, json.dumps(hosts), "")
        # No PR, and the repo can't be reached → repo-unresolved.
        return (1, "", "no access")

    monkeypatch.setattr(github_resource, "_gh", fake_gh)
    monkeypatch.setattr(github_resource.shutil, "which", lambda _name: "/usr/bin/gh")

    info = github_info(str(remote_repo))
    assert {a["login"] for a in info["accounts"]} == {"alice", "bob"}
    # No stored preference → the active account is selected. No `remotes` field.
    assert info["selected_account"] == "alice"
    assert "remotes" not in info and "default_remote" not in info
    assert "reason" not in info


def test_github_info_without_a_remote_says_so_instead_of_offering_accounts(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A checkout with no remote has no repo to reach, so no account could help."""
    calls: list[tuple[str, ...]] = []

    def fake_gh(
        argv: Sequence[str], *, cwd: str, token: str | None = None
    ) -> tuple[int, str, str]:
        calls.append(tuple(argv[:2]))
        return (1, "", "no git remotes found")

    monkeypatch.setattr(github_resource, "_gh", fake_gh)
    monkeypatch.setattr(github_resource.shutil, "which", lambda _name: "/usr/bin/gh")

    info = github_info(str(repo))

    assert info["available"] is True
    assert info["reason"] == "no_remote"
    assert info["branch"] == "feature"
    assert info["repo"] is None and info["pr"] is None
    assert "accounts" not in info
    # gh's sign-in check goes over the network and can't change the answer.
    assert ("auth", "status") not in calls


def test_github_info_without_a_remote_or_gh_says_there_is_no_remote(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Installing gh wouldn't help a checkout with no remote, so the info names the remote."""
    monkeypatch.setattr(github_resource.shutil, "which", lambda _name: None)

    info = github_info(str(repo))

    assert info["available"] is True
    assert info["gh_available"] is False
    assert info["reason"] == "no_remote"
    assert info["branch"] == "feature"


def test_github_info_without_a_remote_keeps_the_repo_gh_resolves(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gh can name a repo with no remote, e.g. from ``GH_REPO``; that answer stands."""

    def fake_gh(
        argv: Sequence[str], *, cwd: str, token: str | None = None
    ) -> tuple[int, str, str]:
        if tuple(argv[:2]) == ("repo", "view"):
            view = {"nameWithOwner": "example/app", "url": "https://github.com/example/app"}
            return (0, json.dumps(view), "")
        return (1, "", "no pull requests found")

    monkeypatch.setattr(github_resource, "_gh", fake_gh)
    monkeypatch.setattr(github_resource.shutil, "which", lambda _name: "/usr/bin/gh")

    info = github_info(str(repo))

    assert info["repo"]["name_with_owner"] == "example/app"
    assert "reason" not in info


def _two_accounts_unreachable_repo(monkeypatch: pytest.MonkeyPatch, *, saved: str | None) -> None:
    """gh signed in as alice (active) and bob, a saved login, and a repo that can't be reached."""
    hosts = {
        "hosts": {
            "github.com": [
                {"login": "alice", "active": True, "state": "success"},
                {"login": "bob", "active": False, "state": "success"},
            ]
        }
    }
    monkeypatch.setattr(github_resource, "_workspace_key", lambda _root: "/ws/x")
    monkeypatch.setattr(github_resource._config, "github_account_preference", lambda _key: saved)

    def fake_gh(
        argv: Sequence[str], *, cwd: str, token: str | None = None
    ) -> tuple[int, str, str]:
        if list(argv[:4]) == ["auth", "status", "--json", "hosts"]:
            return (0, json.dumps(hosts), "")
        return (1, "", "no access")

    monkeypatch.setattr(github_resource, "_gh", fake_gh)
    monkeypatch.setattr(github_resource.shutil, "which", lambda _name: "/usr/bin/gh")


def test_github_info_in_a_sandbox_names_only_the_account_its_writes_use(
    remote_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sandbox writes as gh's active account whatever is saved, so the info names only it."""
    _two_accounts_unreachable_repo(monkeypatch, saved="bob")
    monkeypatch.setattr(github_resource, "_in_sandbox", lambda: True)

    info = github_info(str(remote_repo))

    assert [a["login"] for a in info["accounts"]] == ["alice"]
    assert info["selected_account"] == "alice"


def test_github_info_outside_a_sandbox_names_the_saved_account(
    remote_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _two_accounts_unreachable_repo(monkeypatch, saved="bob")
    monkeypatch.setattr(github_resource, "_in_sandbox", lambda: False)

    info = github_info(str(remote_repo))

    assert {a["login"] for a in info["accounts"]} == {"alice", "bob"}
    assert info["selected_account"] == "bob"


def test_reference_info_in_a_sandbox_names_only_the_account_its_writes_use(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _two_accounts_unreachable_repo(monkeypatch, saved="bob")
    monkeypatch.setattr(github_resource, "_in_sandbox", lambda: True)
    reference = PullRequestRef.from_url("https://github.com/example/app/pull/7")

    info = github_resource._reference_info(str(repo), reference)

    assert [a["login"] for a in info["accounts"]] == ["alice"]
    assert info["selected_account"] == "alice"


def test_github_info_skips_account_enumeration_on_happy_path(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When a PR resolves, github_info skips `gh auth status` and `gh repo view`
    entirely (deriving the repo from the PR URL)."""
    monkeypatch.setattr(github_resource, "_workspace_key", lambda _root: "/ws/x")
    monkeypatch.setattr(github_resource._config, "github_account_preference", lambda _key: None)
    pr = {
        "number": 42,
        "title": "t",
        "state": "OPEN",
        "url": "https://github.com/acme/repo/pull/42",
        "isDraft": False,
        "author": {"login": "a"},
        "baseRefName": "main",
        "headRefName": "feature",
        "statusCheckRollup": [],
    }
    calls: list[tuple[str, ...]] = []

    def fake_gh(
        argv: Sequence[str], *, cwd: str, token: str | None = None
    ) -> tuple[int, str, str]:
        calls.append(tuple(argv))
        if tuple(argv[:2]) == ("pr", "view"):
            return (0, json.dumps(pr), "")
        return (1, "", "no stub")

    monkeypatch.setattr(github_resource, "_gh", fake_gh)
    monkeypatch.setattr(github_resource.shutil, "which", lambda _name: "/usr/bin/gh")

    info = github_info(str(repo))
    assert info["pr"]["number"] == 42
    assert info["repo"] == {"name_with_owner": "acme/repo", "host": "github.com"}  # from pr.url
    assert info["workspace_repo"] == info["repo"]
    assert info["authenticated"] is True
    # The two per-poll network calls are gone on the happy path.
    assert not any(c[:4] == ("auth", "status", "--json", "hosts") for c in calls)
    assert not any(c[:2] == ("repo", "view") for c in calls)
    assert "accounts" not in info


def test_github_info_pr_without_url_names_the_workspace_repo_from_its_remote(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A PR reply without a URL can't name the repo, so the remote still does."""
    _run(["git", "remote", "add", "origin", "https://github.com/acme/repo.git"], repo)
    monkeypatch.setattr(github_resource, "_workspace_key", lambda _root: "/ws/x")
    monkeypatch.setattr(github_resource._config, "github_account_preference", lambda _key: None)
    pr = {"number": 42, "title": "t", "state": "OPEN", "statusCheckRollup": []}

    def fake_gh(
        argv: Sequence[str], *, cwd: str, token: str | None = None
    ) -> tuple[int, str, str]:
        if tuple(argv[:2]) == ("pr", "view"):
            return (0, json.dumps(pr), "")
        return (1, "", "no stub")

    monkeypatch.setattr(github_resource, "_gh", fake_gh)
    monkeypatch.setattr(github_resource.shutil, "which", lambda _name: "/usr/bin/gh")

    info = github_info(str(repo))
    assert info["pr"]["number"] == 42
    assert info["workspace_repo"] == {"name_with_owner": "acme/repo", "host": "github.com"}


def test_github_info_runs_gh_as_preferred_account(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The workspace's stored account is applied as GH_TOKEN on the API calls."""
    monkeypatch.delenv("IS_SANDBOX", raising=False)
    monkeypatch.setattr(github_resource, "_workspace_key", lambda _root: "/ws/omnigent")
    monkeypatch.setattr(
        github_resource._config,
        "github_account_preference",
        lambda key: "bob" if key == "/ws/omnigent" else None,
    )
    monkeypatch.setattr(github_resource, "_gh_auth_token", lambda _root, login: f"tok-{login}")
    seen: dict[str, str | None] = {}

    def fake_gh(
        argv: Sequence[str], *, cwd: str, token: str | None = None
    ) -> tuple[int, str, str]:
        if tuple(argv[:2]) == ("repo", "view"):
            seen["repo_view"] = token
            return (0, json.dumps({"nameWithOwner": "acme/repo"}), "")
        if tuple(argv[:2]) == ("pr", "view"):
            seen["pr_view"] = token
            return (1, "", "no pr")
        return (1, "", "no stub")

    monkeypatch.setattr(github_resource, "_gh", fake_gh)
    monkeypatch.setattr(github_resource.shutil, "which", lambda _name: "/usr/bin/gh")

    # No PR (pr view fails) → falls to the repo-view reachability probe; both run
    # as the preferred account's token.
    github_info(str(repo))
    assert seen["pr_view"] == "tok-bob"
    assert seen["repo_view"] == "tok-bob"


def test_github_changed_files_via_pr_view(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The changed-files list resolves the PR number via bare ``gh pr view``, then fetches."""
    files = [{"filename": "a.py", "status": "added", "additions": 1, "deletions": 0}]

    def fake_gh(
        argv: Sequence[str], *, cwd: str, token: str | None = None
    ) -> tuple[int, str, str]:
        if tuple(argv[:2]) == ("pr", "view"):
            return (0, json.dumps({"number": 9}), "")
        if argv and argv[0] == "api":
            return (0, json.dumps(files), "")
        return (1, "", "no stub")

    monkeypatch.setattr(github_resource, "_gh", fake_gh)
    result = github_changed_files(str(repo))
    assert [entry["path"] for entry in result["data"]] == ["a.py"]


def test_github_changed_files_maps_pr_file_statuses(monkeypatch: pytest.MonkeyPatch) -> None:
    """The list comes from ``gh api pulls/<n>/files``, mapping GitHub statuses."""
    files = [
        {"filename": "newfile.py", "status": "added", "additions": 1, "deletions": 0},
        {"filename": "src/fileA.py", "status": "modified", "additions": 2, "deletions": 1},
        {"filename": "fileB.py", "status": "removed", "additions": 0, "deletions": 3},
        {
            "filename": "new/name.py",
            "status": "renamed",
            "additions": 0,
            "deletions": 0,
            "previous_filename": "old/name.py",
        },
    ]
    _stub_gh(
        monkeypatch,
        {
            ("pr", "view"): (0, json.dumps({"number": 7}), ""),
            ("api",): (0, json.dumps(files), ""),
        },
    )
    result = github_changed_files("/root")
    by_path = {entry["path"]: entry for entry in result["data"]}
    assert by_path["newfile.py"]["status"] == "created"
    assert by_path["src/fileA.py"]["status"] == "modified"
    assert by_path["fileB.py"]["status"] == "deleted"
    assert by_path["new/name.py"]["status"] == "renamed"
    assert by_path["new/name.py"]["previous_path"] == "old/name.py"
    assert by_path["src/fileA.py"]["previous_path"] is None
    # Line counts and the display name come straight from the PR file entry.
    assert by_path["newfile.py"]["lines_added"] == 1
    assert by_path["src/fileA.py"]["name"] == "fileA.py"


def test_github_file_diff_added(repo: Path) -> None:
    """An added file has no base content but the new HEAD content."""
    diff = github_file_diff(str(repo), "main", "newfile.py")
    assert diff["before"] is None
    assert diff["after"] == "new content"


def test_github_file_diff_modified(repo: Path) -> None:
    """A modified file shows base content as before and HEAD content as after."""
    diff = github_file_diff(str(repo), "main", "fileA.py")
    assert diff["before"] == "A base"
    assert diff["after"] == "A changed"


def test_github_file_diff_deleted(repo: Path) -> None:
    """A deleted file shows base content as before and None as after."""
    diff = github_file_diff(str(repo), "main", "fileB.py")
    assert diff["before"] == "B base"
    assert diff["after"] is None


@pytest.fixture(scope="module")
def diverged_repo_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Builds :func:`diverged_repo`'s history once; each test works on its own copy."""
    source = tmp_path_factory.mktemp("diverged-template")
    _run(["git", "init", "-b", "main"], source)
    for content in ("A old", "A base"):
        (source / "fileA.py").write_text(content)
        _run(["git", "add", "fileA.py"], source)
        _run(["git", "commit", "-m", content], source)
    _run(["git", "checkout", "-b", "feature"], source)
    (source / "fileA.py").write_text("A changed")
    _run(["git", "commit", "-am", "feature"], source)
    _run(["git", "checkout", "main"], source)
    (source / "fileA.py").write_text("A main advanced")
    _run(["git", "commit", "-am", "main advanced"], source)
    _run(["git", "checkout", "feature"], source)
    return source


@pytest.fixture
def diverged_repo(tmp_path: Path, diverged_repo_template: Path) -> Path:
    """Two branch tips share a base with an older parent for shallow-clone tests."""
    source = tmp_path / "source"
    shutil.copytree(diverged_repo_template, source, symlinks=True)
    return source


@pytest.mark.parametrize("recovery", ["--deepen=1", "--unshallow"])
def test_github_file_diff_shallow_missing_merge_base(
    diverged_repo: Path, tmp_path: Path, recovery: str
) -> None:
    """Missing shallow ancestry raises with recovery advice instead of comparing tips."""
    clone = tmp_path / "clone"
    _run(
        [
            "git",
            "clone",
            "--depth=1",
            "--no-single-branch",
            diverged_repo.as_uri(),
            str(clone),
        ],
        tmp_path,
    )

    with pytest.raises(OmnigentError, match="shallow") as exc:
        github_file_diff(str(clone), "main", "fileA.py")
    assert "origin/main" in str(exc.value)
    assert "git fetch --deepen=" in str(exc.value)
    assert "git fetch --unshallow" in str(exc.value)

    _run(["git", "fetch", recovery, "origin"], clone)
    diff = github_file_diff(str(clone), "main", "fileA.py")
    assert diff["before"] == "A base"
    assert diff["after"] == "A changed"


def test_github_file_diff_shallow_with_merge_base(diverged_repo: Path, tmp_path: Path) -> None:
    """A shallow clone with the shared ancestor available still gives the correct diff."""
    clone = tmp_path / "clone"
    _run(
        [
            "git",
            "clone",
            "--depth=2",
            "--no-single-branch",
            diverged_repo.as_uri(),
            str(clone),
        ],
        tmp_path,
    )
    assert (
        github_resource._git(["rev-parse", "--is-shallow-repository"], cwd=str(clone))[1].strip()
        == "true"
    )

    diff = github_file_diff(str(clone), "main", "fileA.py")
    assert diff["before"] == "A base"
    assert diff["after"] == "A changed"


def test_github_file_diff_full_history_without_merge_base(repo: Path) -> None:
    """Unrelated full-history branches retain the existing base-tip fallback."""
    _run(["git", "checkout", "--orphan", "unrelated"], repo)
    _run(["git", "rm", "-rf", "."], repo)
    (repo / "fileA.py").write_text("A unrelated")
    _run(["git", "add", "fileA.py"], repo)
    _run(["git", "commit", "-m", "unrelated root"], repo)
    _run(["git", "checkout", "feature"], repo)

    diff = github_file_diff(str(repo), "unrelated", "fileA.py")
    assert diff["before"] == "A unrelated"
    assert diff["after"] == "A changed"


@pytest.mark.parametrize("shallow", [False, True])
def test_github_file_diff_missing_base_in_single_branch_clone(
    diverged_repo: Path, tmp_path: Path, shallow: bool
) -> None:
    """An unfetched base is not an absent file, with or without shallow history."""
    clone = tmp_path / "clone"
    _run(
        [
            "git",
            "clone",
            "--single-branch",
            "--branch=feature",
            *(["--depth=1"] if shallow else []),
            diverged_repo.as_uri(),
            str(clone),
        ],
        tmp_path,
    )
    with pytest.raises(OmnigentError, match=r"base.*not available locally") as exc:
        github_file_diff(str(clone), "main", "fileA.py")
    assert "fetch" in str(exc.value)
    assert "main" in str(exc.value)

    _run(
        [
            "git",
            "fetch",
            *(["--unshallow"] if shallow else []),
            "origin",
            "refs/heads/main:refs/remotes/origin/main",
            "refs/heads/feature:refs/remotes/origin/feature",
        ],
        clone,
    )
    diff = github_file_diff(str(clone), "main", "fileA.py")
    assert diff["before"] == "A base"
    assert diff["after"] == "A changed"


def test_github_file_diff_partial_blob_fetch_failure(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unavailable promised blob must not turn a modification into an addition."""
    # Panel reads fetch missing blobs only when the operator opts in; this test covers that path.
    monkeypatch.setenv("OMNIGENT_GIT_READS_ALLOW_FETCH", "1")
    _run(["git", "config", "uploadpack.allowFilter", "true"], repo)
    clone = repo / "partial-clone"
    _run(["git", "clone", "--filter=blob:none", repo.as_uri(), str(clone)], repo)
    old_blob = github_resource._git(["rev-parse", "origin/main:fileA.py"], cwd=str(clone))[
        1
    ].strip()
    missing = github_resource._git(
        ["rev-list", "--objects", "--all", "--missing=print"], cwd=str(clone)
    )[1].splitlines()
    assert f"?{old_blob}" in missing
    _run(["git", "remote", "set-url", "origin", (repo / "unavailable").as_uri()], clone)

    with pytest.raises(OmnigentError, match="content") as exc:
        github_file_diff(str(clone), "main", "fileA.py")
    assert "partial clone" in str(exc.value)
    assert "access" in str(exc.value)
    # A genuinely absent base path remains valid even while the remote is unavailable.
    added = github_file_diff(str(clone), "main", "newfile.py")
    assert added["before"] is None
    assert added["after"] == "new content"

    _run(["git", "remote", "set-url", "origin", repo.as_uri()], clone)
    diff = github_file_diff(str(clone), "main", "fileA.py")
    assert diff["before"] == "A base"
    assert diff["after"] == "A changed"


@pytest.mark.parametrize("side", ["before", "after"])
@pytest.mark.parametrize("returncode", [None, 128], ids=["timeout", "git-error"])
def test_github_file_diff_content_failure(
    repo: Path, monkeypatch: pytest.MonkeyPatch, side: str, returncode: int | None
) -> None:
    """Timeouts and read failures on either side cannot masquerade as absent paths."""
    git = github_resource._git
    ref = git(["rev-parse", "main"], cwd=str(repo))[1].strip() if side == "before" else "HEAD"

    def fail_show(args: list[str], *, cwd: str) -> tuple[int | None, str, str]:
        if args == ["show", f"{ref}:fileA.py"]:
            return returncode, "", "timed out" if returncode is None else "authentication failed"
        return git(args, cwd=cwd)

    monkeypatch.setattr(github_resource, "_git", fail_show)
    with pytest.raises(OmnigentError, match="content"):
        github_file_diff(str(repo), "main", "fileA.py")


def test_github_file_diff_missing_path(repo: Path) -> None:
    """A path absent from both trees remains a valid empty diff."""
    diff = github_file_diff(str(repo), "main", "missing.py")
    assert diff["before"] is None
    assert diff["after"] is None


def test_github_changed_files_no_pr(monkeypatch: pytest.MonkeyPatch) -> None:
    """With no PR for the branch, the list is empty (no local git fallback)."""
    _stub_gh(monkeypatch, {("pr", "view"): (1, "", "no pull requests found")})
    assert github_changed_files("/root") == {"object": "list", "data": [], "has_more": False}


def test_github_pr_diff_returns_gh_patch(monkeypatch: pytest.MonkeyPatch) -> None:
    """The whole-PR patch is ``gh pr diff <number>`` verbatim (GitHub-computed)."""
    patch = "diff --git a/fileA.py b/fileA.py\n@@ -1 +1 @@\n-A base\n+A changed\n"
    _stub_gh(
        monkeypatch,
        {
            ("pr", "view"): (0, json.dumps({"number": 7}), ""),
            ("pr", "diff"): (0, patch, ""),
        },
    )
    assert github_pr_diff("/root") == {"object": "session.github.pr_diff", "patch": patch}


def test_github_pr_diff_no_pr(monkeypatch: pytest.MonkeyPatch) -> None:
    """With no PR for the branch, the patch is empty rather than an error."""
    _stub_gh(monkeypatch, {("pr", "view"): (1, "", "no pull requests found")})
    assert github_pr_diff("/root") == {"object": "session.github.pr_diff", "patch": ""}


@pytest.mark.parametrize(
    ("command", "response", "load", "message"),
    [
        (("pr", "diff"), (1, "", "timeout"), github_pr_diff, "could not load the PR diff"),
        (
            ("api",),
            (1, "", "denied"),
            github_changed_files,
            "could not load the PR's changed files",
        ),
        (("api",), (0, "invalid", ""), github_changed_files, "invalid changed-file list"),
        (("api",), (0, "{}", ""), github_changed_files, "invalid changed-file list"),
    ],
)
def test_github_diff_failures_are_not_empty_successes(
    monkeypatch: pytest.MonkeyPatch, command, response, load, message: str
) -> None:
    _stub_gh(monkeypatch, {("pr", "view"): (0, '{"number":7}', ""), command: response})
    with pytest.raises(ValueError, match=message):
        load("/root")


def test_github_pr_diff_resolves_number_then_diffs(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The whole-PR diff resolves the number via ``gh pr view``, then ``gh pr diff <n>``."""
    patch = "diff --git a/a.py b/a.py\n@@ -1 +1 @@\n-x\n+y\n"
    calls: list[tuple[str, ...]] = []

    def fake_gh(
        argv: Sequence[str], *, cwd: str, token: str | None = None
    ) -> tuple[int, str, str]:
        calls.append(tuple(argv))
        head = tuple(argv[:2])
        if head == ("pr", "view"):
            return (0, json.dumps({"number": 9}), "")
        if head == ("pr", "diff"):
            return (0, patch, "")
        return (1, "", "no stub")

    monkeypatch.setattr(github_resource, "_gh", fake_gh)
    result = github_pr_diff(str(repo))
    assert result == {"object": "session.github.pr_diff", "patch": patch}
    # The diff was fetched by the resolved number, never a bare 'gh pr diff'.
    assert [c for c in calls if c[:2] == ("pr", "diff")] == [("pr", "diff", "9")]


# ── Pull request commits ─────────────────────────────────────────────────────

_PR = PullRequestRef.from_url("https://github.com/example/two/pull/42")
_HEAD, _BASE = "a" * 40, "b" * 40
_COMMIT_ONE, _COMMIT_TWO = "1" * 40, "2" * 40


def _commit_entry(sha: str, message: str) -> dict[str, object]:
    return {
        "sha": sha,
        "commit": {"message": message, "author": {"name": "Ada", "date": "2026-11-01T10:00:00Z"}},
    }


def _stub_pr_commits(
    monkeypatch: pytest.MonkeyPatch, *, head: str, total: int, pages: list[object]
) -> list[list[str]]:
    """Answer the PR's REST payload and its commit pages; returns the recorded gh argv."""
    calls: list[list[str]] = []

    def fake_gh(
        argv: Sequence[str], *, cwd: str, token: str | None = None
    ) -> tuple[int, str, str]:
        calls.append(list(argv))
        if argv[-1] == "repos/example/two/pulls/42":
            pr = {"head": {"sha": head}, "base": {"sha": _BASE}, "commits": total}
            return 0, json.dumps(pr), ""
        return 0, json.dumps(pages), ""

    monkeypatch.setattr(github_resource, "_gh", fake_gh)
    monkeypatch.setattr(github_resource, "_pr_token", lambda *_args: None)
    return calls


def test_github_pr_commits_list_oldest_first_with_title_and_author(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pages = [
        [_commit_entry(_COMMIT_ONE, "  Add the feature \n\nLonger body")],
        [_commit_entry(_COMMIT_TWO, "Fix typo")],
    ]
    calls = _stub_pr_commits(monkeypatch, head=_HEAD, total=2, pages=pages)

    result = github_resource._pr_commits("/root", _PR, head_sha=_HEAD)

    assert result == {
        "object": "list",
        "has_more": False,
        "data": [
            {
                "object": "session.github.commit",
                "sha": _COMMIT_ONE,
                "title": "Add the feature",
                "author": "Ada",
                "date": "2026-11-01T10:00:00Z",
            },
            {
                "object": "session.github.commit",
                "sha": _COMMIT_TWO,
                "title": "Fix typo",
                "author": "Ada",
                "date": "2026-11-01T10:00:00Z",
            },
        ],
    }
    listing = next(call for call in calls if "--paginate" in call)
    assert listing[-1] == "repos/example/two/pulls/42/commits?per_page=100"
    assert "--slurp" in listing


def test_github_pr_commits_cap_at_250_keeping_the_first_in_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entries = [_commit_entry(f"{index:040x}", f"Commit {index}") for index in range(255)]
    _stub_pr_commits(monkeypatch, head=_HEAD, total=255, pages=[entries[:100], entries[100:]])

    result = github_resource._pr_commits("/root", _PR, head_sha=_HEAD)

    assert [item["sha"] for item in result["data"]] == [f"{index:040x}" for index in range(250)]
    assert result["has_more"] is True


def test_github_pr_commits_refuse_a_moved_head_before_listing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _stub_pr_commits(monkeypatch, head="c" * 40, total=1, pages=[])

    with pytest.raises(ValueError, match="pull request changed"):
        github_resource._pr_commits("/root", _PR, head_sha=_HEAD)
    assert not any(call[-1].endswith("/commits?per_page=100") for call in calls)


def test_github_pr_commits_refuse_a_head_that_moves_while_listing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    heads = iter([_HEAD, "c" * 40])
    calls: list[list[str]] = []

    def fake_gh(
        argv: Sequence[str], *, cwd: str, token: str | None = None
    ) -> tuple[int, str, str]:
        calls.append(list(argv))
        if argv[-1] == "repos/example/two/pulls/42":
            pr = {"head": {"sha": next(heads)}, "base": {"sha": _BASE}, "commits": 1}
            return 0, json.dumps(pr), ""
        return 0, json.dumps([[_commit_entry(_COMMIT_ONE, "Add")]]), ""

    monkeypatch.setattr(github_resource, "_gh", fake_gh)
    monkeypatch.setattr(github_resource, "_pr_token", lambda *_args: None)

    with pytest.raises(ValueError, match="pull request changed"):
        github_resource._pr_commits("/root", _PR, head_sha=_HEAD)
    assert any(call[-1].endswith("/commits?per_page=100") for call in calls)


@pytest.mark.parametrize(
    ("response", "message"),
    [
        ((1, "", "timeout"), "could not load the PR's commits"),
        ((0, "not json", ""), "invalid commit list"),
        ((0, json.dumps({"object": "list"}), ""), "invalid commit list"),
    ],
)
def test_github_pr_commits_listing_failures_are_not_empty_successes(
    monkeypatch: pytest.MonkeyPatch, response: tuple[int, str, str], message: str
) -> None:
    def fake_gh(
        argv: Sequence[str], *, cwd: str, token: str | None = None
    ) -> tuple[int, str, str]:
        if argv[-1] == "repos/example/two/pulls/42":
            return 0, json.dumps({"head": {"sha": _HEAD}, "base": {"sha": _BASE}}), ""
        return response

    monkeypatch.setattr(github_resource, "_gh", fake_gh)
    monkeypatch.setattr(github_resource, "_pr_token", lambda *_args: None)

    with pytest.raises(ValueError, match=message):
        github_resource._pr_commits("/root", _PR, head_sha=_HEAD)


def _stub_commits_with_heads(
    monkeypatch: pytest.MonkeyPatch, graphql: tuple[int, str, str]
) -> list[list[str]]:
    """Answer a PR by ``ada``, two commits, and the author-PR search with ``graphql``."""
    calls: list[list[str]] = []

    def fake_gh(
        argv: Sequence[str], *, cwd: str, token: str | None = None, timeout: float | None = None
    ) -> tuple[int, str, str]:
        calls.append(list(argv))
        if argv[-1] == "repos/example/two/pulls/42":
            pr = {"head": {"sha": _HEAD}, "base": {"sha": _BASE}, "commits": 2}
            return 0, json.dumps({**pr, "user": {"login": "ada"}}), ""
        if "graphql" in argv:
            # A slow search must not cost the commit list its deadline.
            assert timeout is not None and timeout <= 5
            return graphql
        entries = [_commit_entry(_COMMIT_ONE, "Parent work"), _commit_entry(_HEAD, "Own work")]
        return 0, json.dumps([entries]), ""

    monkeypatch.setattr(github_resource, "_gh", fake_gh)
    monkeypatch.setattr(github_resource, "_pr_token", lambda *_args: None)
    return calls


def test_github_pr_commits_mark_commits_that_head_another_pr_by_the_author(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    nodes = [
        {"number": 41, "url": "u41", "state": "OPEN", "headRefOid": _COMMIT_ONE},
        # This PR itself and PRs whose heads aren't in this PR are not marks.
        {"number": 42, "url": "u42", "state": "OPEN", "headRefOid": _HEAD},
        {"number": 43, "url": "u43", "state": "MERGED", "headRefOid": "f" * 40},
    ]
    calls = _stub_commits_with_heads(
        monkeypatch, (0, json.dumps({"data": {"search": {"nodes": nodes}}}), "")
    )

    result = github_resource._pr_commits("/root", _PR, head_sha=_HEAD)

    assert result["data"][0]["head_of"] == [{"number": 41, "url": "u41", "state": "OPEN"}]
    assert "head_of" not in result["data"][1]
    search = next(call for call in calls if "graphql" in call)
    assert "search=repo:example/two is:pr author:ada sort:updated-desc" in search


def test_github_pr_commits_list_without_marks_when_the_lookup_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_commits_with_heads(monkeypatch, (1, "", "HTTP 502"))

    result = github_resource._pr_commits("/root", _PR, head_sha=_HEAD)

    assert [commit["sha"] for commit in result["data"]] == [_COMMIT_ONE, _HEAD]
    assert all("head_of" not in commit for commit in result["data"])


def _stub_commit_patch(
    monkeypatch: pytest.MonkeyPatch,
    *,
    listed: list[str],
    patch_response: tuple[int, str, str],
) -> list[list[str]]:
    """Answer the commit listing with ``listed`` shas and the diff with ``patch_response``."""
    calls: list[list[str]] = []

    def fake_gh(
        argv: Sequence[str], *, cwd: str, token: str | None = None
    ) -> tuple[int, str, str]:
        calls.append(list(argv))
        if argv[-1].endswith("/commits?per_page=100"):
            return 0, json.dumps([[_commit_entry(sha, "Commit") for sha in listed]]), ""
        return patch_response

    monkeypatch.setattr(github_resource, "_gh", fake_gh)
    monkeypatch.setattr(github_resource, "_pr_token", lambda *_args: None)
    return calls


def test_github_commit_patch_reads_one_commit_as_a_diff(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _stub_commit_patch(
        monkeypatch, listed=[_COMMIT_ONE], patch_response=(0, "diff --git a/x b/x\n", "")
    )

    result = github_resource._pr_commit_patch("/root", _PR, commit_sha=_COMMIT_ONE)

    assert result == {"object": "session.github.pr_diff", "patch": "diff --git a/x b/x\n"}
    assert calls[-1] == [
        "api",
        "--hostname",
        "github.com",
        "-H",
        "Accept: application/vnd.github.diff",
        f"repos/example/two/commits/{_COMMIT_ONE}",
    ]


def test_github_commit_patch_refuses_a_commit_outside_the_pull_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _stub_commit_patch(
        monkeypatch, listed=[_COMMIT_ONE], patch_response=(0, "other repo commit", "")
    )

    with pytest.raises(ValueError, match="not part of the selected pull request"):
        github_resource._pr_commit_patch("/root", _PR, commit_sha=_COMMIT_TWO)
    assert not any("/commits/" in call[-1] for call in calls)


def test_github_commit_patch_failure_is_not_an_empty_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_commit_patch(monkeypatch, listed=[_COMMIT_ONE], patch_response=(1, "", "not found"))

    with pytest.raises(ValueError, match="could not load the commit's diff"):
        github_resource._pr_commit_patch("/root", _PR, commit_sha=_COMMIT_ONE)


def _stub_compare(
    monkeypatch: pytest.MonkeyPatch,
    *,
    heads: Sequence[str] = (_HEAD,),
    listed: Sequence[str] = (_COMMIT_ONE, _HEAD),
    compare_rc: int = 0,
) -> list[list[str]]:
    """Answer the PR, its commit listing, the picked commit and the compare diff."""
    calls: list[list[str]] = []
    head_answers = iter(heads)
    last_head = heads[-1]

    def fake_gh(
        argv: Sequence[str], *, cwd: str, token: str | None = None
    ) -> tuple[int, str, str]:
        nonlocal last_head
        calls.append(list(argv))
        endpoint = argv[-1]
        if endpoint == "repos/example/two/pulls/42":
            last_head = next(head_answers, last_head)
            return 0, json.dumps({"head": {"sha": last_head}, "base": {"sha": _BASE}}), ""
        if endpoint.endswith("/commits?per_page=100"):
            return 0, json.dumps([[_commit_entry(sha, "Commit") for sha in listed]]), ""
        if "/compare/" in endpoint:
            return compare_rc, "" if compare_rc else "diff --git a/x b/x\n", ""
        raise AssertionError(f"unexpected gh call: {argv}")

    monkeypatch.setattr(github_resource, "_gh", fake_gh)
    monkeypatch.setattr(github_resource, "_pr_token", lambda *_args: None)
    return calls


def test_github_compare_reads_the_changes_after_a_pr_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _stub_compare(monkeypatch)

    result = github_resource._pr_compare("/root", _PR, head_sha=_HEAD, from_sha=_COMMIT_ONE)

    assert result == {"object": "session.github.pr_diff", "patch": "diff --git a/x b/x\n"}
    assert [call for call in calls if "/compare/" in call[-1]] == [
        [
            "api",
            "--hostname",
            "github.com",
            "-H",
            "Accept: application/vnd.github.diff",
            f"repos/example/two/compare/{_COMMIT_ONE}...{_HEAD}",
        ]
    ]


def test_github_compare_refuses_a_commit_outside_the_pull_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _stub_compare(monkeypatch, listed=[_HEAD])

    with pytest.raises(ValueError, match="not part of the selected pull request"):
        github_resource._pr_compare("/root", _PR, head_sha=_HEAD, from_sha=_COMMIT_ONE)
    assert not any("/compare/" in call[-1] for call in calls)


@pytest.mark.parametrize("heads", [("c" * 40,), (_HEAD, "c" * 40)])
def test_github_compare_refuses_a_moved_head(
    monkeypatch: pytest.MonkeyPatch, heads: tuple[str, ...]
) -> None:
    _stub_compare(monkeypatch, heads=heads)

    with pytest.raises(ValueError, match="pull request changed"):
        github_resource._pr_compare("/root", _PR, head_sha=_HEAD, from_sha=_COMMIT_ONE)


def test_github_compare_failure_is_not_an_empty_success(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_compare(monkeypatch, compare_rc=1)

    with pytest.raises(ValueError, match="could not load the changes since that commit"):
        github_resource._pr_compare("/root", _PR, head_sha=_HEAD, from_sha=_COMMIT_ONE)


# ── Account selection ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://github.com/acme/repo.git", "acme/repo"),
        ("https://github.com/acme/repo", "acme/repo"),
        ("https://user@github.com/acme/repo.git", "acme/repo"),
        ("git@github.com:alice/repo.git", "alice/repo"),
        ("ssh://git@github.com/acme/repo.git", "acme/repo"),
        ("not a url", None),
        ("", None),
        (None, None),
    ],
)
def test_owner_repo_from_url(url: str | None, expected: str | None) -> None:
    """Owner/repo parsing handles HTTPS / SSH / scp forms and rejects junk."""
    assert github_resource._owner_repo_from_url(url) == expected


def test_list_accounts_parses_hosts_json(monkeypatch: pytest.MonkeyPatch) -> None:
    """`gh auth status --json hosts` yields the accounts and the authed boolean."""
    hosts = {
        "hosts": {
            "github.com": [
                {"login": "alice", "active": True, "state": "success"},
                {"login": "bob", "active": False, "state": "success"},
            ]
        }
    }

    def fake_gh(
        argv: Sequence[str], *, cwd: str, token: str | None = None
    ) -> tuple[int, str, str]:
        if list(argv[:4]) == ["auth", "status", "--json", "hosts"]:
            return (0, json.dumps(hosts), "")
        return (1, "", "")

    monkeypatch.setattr(github_resource, "_gh", fake_gh)
    authed, accounts = github_resource._list_accounts("/root")
    assert authed is True
    assert [a["login"] for a in accounts] == ["alice", "bob"]
    assert accounts[0]["active"] is True


def test_list_accounts_falls_back_on_old_gh(
    monkeypatch: pytest.MonkeyPatch, accounts_clock: list[float]
) -> None:
    """An old gh without ``--json hosts`` → plain ``gh auth status`` decides the bool by its
    exit code alone, and that answer is never kept through a later failed check."""
    plain_status: list[tuple[int | None, str, str]] = [(0, "", "")]

    def fake_gh(
        argv: Sequence[str], *, cwd: str, token: str | None = None
    ) -> tuple[int | None, str, str]:
        if "--json" in argv:
            return (1, "", "unknown flag: --json")
        if tuple(argv[:2]) == ("auth", "status"):
            return plain_status[0]
        return (1, "", "")

    monkeypatch.setattr(github_resource, "_gh", fake_gh)
    authed, accounts = github_resource._list_accounts("/root")
    assert authed is True
    assert accounts == []

    # Whatever it prints, the plain check's exit code is its answer, and nothing is kept:
    # an old gh never gave a structured listing to keep. A check that never finished, or
    # that a rate-limiting wrapper refused (EX_TEMPFAIL, an exit gh never uses), is no answer.
    for status, signed_in, unanswered in [
        ((None, "", ""), False, True),
        ((1, "", "X Timeout trying to log in to github.com account octo (keyring)"), False, False),
        ((0, "", "✓ Logged in to timeout.example.com account rate-limit (keyring)"), True, False),
        ((75, "", "[command_timer] Rate limit reached for gh auth; retry in 1sec."), False, True),
        ((4, "", "To get started with GitHub CLI, please run:  gh auth login"), False, False),
    ]:
        plain_status[0] = status
        accounts_clock[0] += github_resource._ACCOUNTS_FRESH_SECONDS + 1
        with github_resource.accounts_check_scope() as check:
            assert github_resource._list_accounts("/root") == (signed_in, [])
        assert check.unanswered is unanswered


class _ScriptedAuthGh:
    """A ``gh`` whose account checks answer in turn, then keep answering the last."""

    def __init__(self, *listings: tuple[int | None, str, str]) -> None:
        self.listings = list(listings)
        self.calls: list[list[str]] = []

    def __call__(
        self, argv: Sequence[str], *, cwd: str, token: str | None = None
    ) -> tuple[int, str, str]:
        del cwd, token
        self.calls.append(list(argv))
        if list(argv[:2]) != ["auth", "status"]:
            return (1, "", "")
        if "--json" not in argv:
            return (1, "", "")
        return self.listings.pop(0) if len(self.listings) > 1 else self.listings[0]

    def account_checks(self) -> int:
        return sum(1 for call in self.calls if call[:2] == ["auth", "status"])


def _hosts_json(*accounts: dict[str, object], host: str = "github.com") -> str:
    return json.dumps({"hosts": {host: list(accounts)}} if accounts else {"hosts": {}})


def _listing(*logins: str, host: str = "github.com") -> tuple[int, str, str]:
    entries = [
        {"login": login, "active": i == 0, "state": "success", "host": host}
        for i, login in enumerate(logins)
    ]
    return 0, _hosts_json(*entries, host=host), ""


# A rate-limited or timed-out gh: a failed exit with no answer on stdout.
_NO_ANSWER = (75, "", "[command_timer] Rate limit reached for gh auth; retry in 1sec.")


@pytest.fixture
def accounts_clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    now = [1000.0]
    monkeypatch.setattr(github_resource, "_accounts_clock", lambda: now[0])
    return now


def test_every_read_within_a_listings_freshness_shares_it(
    monkeypatch: pytest.MonkeyPatch, accounts_clock: list[float]
) -> None:
    gh = _ScriptedAuthGh(_listing("octo"), _listing("octo", "hubot"))
    monkeypatch.setattr(github_resource, "_gh", gh)

    for _ in range(14):
        assert github_resource._list_accounts("/root")[1][0]["login"] == "octo"
    assert gh.account_checks() == 1

    accounts_clock[0] += github_resource._ACCOUNTS_FRESH_SECONDS + 1
    assert [a["login"] for a in github_resource._list_accounts("/root")[1]] == ["octo", "hubot"]
    assert gh.account_checks() == 2


def test_a_check_with_no_answer_keeps_the_last_listing_until_it_is_too_old(
    monkeypatch: pytest.MonkeyPatch, accounts_clock: list[float]
) -> None:
    gh = _ScriptedAuthGh(_listing("octo"), _NO_ANSWER)
    monkeypatch.setattr(github_resource, "_gh", gh)
    assert github_resource._list_accounts("/root") == (
        True,
        [{"login": "octo", "active": True, "state": "success", "host": "github.com"}],
    )

    accounts_clock[0] += github_resource._ACCOUNTS_FRESH_SECONDS + 1
    authenticated, accounts = github_resource._list_accounts("/root")
    assert authenticated is True
    assert [a["login"] for a in accounts] == ["octo"]

    accounts_clock[0] += github_resource._ACCOUNTS_LAST_GOOD_SECONDS
    assert github_resource._list_accounts("/root") == (False, [])


def test_an_answered_listing_always_replaces_the_last_even_with_no_accounts(
    monkeypatch: pytest.MonkeyPatch, accounts_clock: list[float]
) -> None:
    gh = _ScriptedAuthGh(_listing("octo"), _listing())
    monkeypatch.setattr(github_resource, "_gh", gh)
    github_resource._list_accounts("/root")

    accounts_clock[0] += github_resource._ACCOUNTS_FRESH_SECONDS + 1

    assert github_resource._list_accounts("/root") == (False, [])


def test_a_listed_account_keeps_only_its_login_host_and_state(
    monkeypatch: pytest.MonkeyPatch, accounts_clock: list[float]
) -> None:
    del accounts_clock
    listing = {
        "hosts": {
            "github.com": [
                {
                    "login": "octo",
                    "active": True,
                    "state": "success",
                    "host": "github.com",
                    "token": "not-a-real-token",
                    "tokenSource": "keyring",
                    "scopes": "repo",
                }
            ]
        }
    }
    monkeypatch.setattr(github_resource, "_gh", _ScriptedAuthGh((0, json.dumps(listing), "")))

    github_resource._list_accounts("/root")

    assert github_resource._accounts_listed is not None
    assert github_resource._accounts_listed[2] == [
        {"login": "octo", "active": True, "state": "success", "host": "github.com"}
    ]


_OCTO = {"login": "octo", "active": True, "state": "success", "host": "github.com"}
# Whatever gh, GitHub or a wrapper prints on stderr, none of it is read.
_ANY_STDERR = {
    "none": "",
    "github-rate-limit": "API rate limit exceeded for user ID 1.",
    "gh-timeout": "X Timeout trying to log in to github.com account limit (keyring)",
    "signed-out": "You are not logged into any GitHub hosts. To log in, run: gh auth login",
}


@pytest.mark.parametrize("stderr", list(_ANY_STDERR.values()), ids=list(_ANY_STDERR))
@pytest.mark.parametrize(
    ("rc", "stdout", "answer"),
    [
        (0, _hosts_json(_OCTO), (True, ["octo"])),
        (0, _hosts_json(), (False, [])),
        (0, _hosts_json({**_OCTO, "state": "error"}), (False, ["octo"])),
        (1, _hosts_json(_OCTO), (True, ["octo"])),
        (0, "", None),
        (0, "{", None),
        (0, "[]", None),
        (0, "{}", None),
        (0, '{"hosts": []}', None),
        (1, "", None),
        (75, "", None),
        (None, "", None),
    ],
    ids=[
        "rc0-signed-in",
        "rc0-signed-out",
        "rc0-failing-token",
        "rc1-with-json",
        "rc0-no-json",
        "rc0-invalid-json",
        "rc0-json-list",
        "rc0-no-hosts",
        "rc0-hosts-not-an-object",
        "rc1-no-json",
        "wrapper-rate-limit",
        "timed-out",
    ],
)
def test_a_listing_is_read_by_its_json_alone(
    monkeypatch: pytest.MonkeyPatch,
    accounts_clock: list[float],
    rc: int | None,
    stdout: str,
    stderr: str,
    answer: tuple[bool, list[str]] | None,
) -> None:
    """JSON on stdout is gh's answer, whatever the exit code; no JSON is no answer, which
    keeps the last listing, marked failed. stderr never changes either."""
    # The last good listing names a login, ``limit``, that appears inside gh's own wording.
    last_good = (0, _hosts_json({**_OCTO, "login": "limit"}), "")
    gh = _ScriptedAuthGh(last_good, (rc, stdout, stderr))
    monkeypatch.setattr(github_resource, "_gh", gh)
    github_resource._list_accounts("/root")
    accounts_clock[0] += github_resource._ACCOUNTS_FRESH_SECONDS + 1

    with github_resource.accounts_check_scope() as reported:
        authenticated, accounts = github_resource._list_accounts("/root")

    if answer is None:
        assert (authenticated, [a["login"] for a in accounts]) == (True, ["limit"])
        assert reported.unanswered is True
        # No old-gh fallback runs while there's a structured listing to keep.
        assert ["auth", "status"] not in gh.calls
    else:
        assert (authenticated, [a["login"] for a in accounts]) == answer
        assert reported.unanswered is False


def test_a_sign_out_gh_answers_in_json_holds_through_a_later_check_with_no_answer(
    monkeypatch: pytest.MonkeyPatch, accounts_clock: list[float]
) -> None:
    # gh 2.99 signed out of every host: exit 0, an empty listing, and English on stderr.
    signed_out = (0, _hosts_json(), "You are not logged into any GitHub hosts.")
    gh = _ScriptedAuthGh(_listing("octo"), signed_out, _NO_ANSWER)
    monkeypatch.setattr(github_resource, "_gh", gh)
    github_resource._list_accounts("/root")
    accounts_clock[0] += github_resource._ACCOUNTS_FRESH_SECONDS + 1

    assert github_resource._list_accounts("/root") == (False, [])

    accounts_clock[0] += github_resource._ACCOUNTS_FRESH_SECONDS + 1
    with github_resource.accounts_check_scope() as reported:
        assert github_resource._list_accounts("/root") == (False, [])
    assert reported.unanswered is True


def test_a_refresh_with_no_answer_isnt_retried_until_the_freshness_window_passes(
    monkeypatch: pytest.MonkeyPatch, accounts_clock: list[float]
) -> None:
    gh = _ScriptedAuthGh(_listing("octo"), _NO_ANSWER)
    monkeypatch.setattr(github_resource, "_gh", gh)
    with github_resource.accounts_check_scope() as first:
        github_resource._list_accounts("/root")
    accounts_clock[0] += github_resource._ACCOUNTS_FRESH_SECONDS + 1
    github_resource._list_accounts("/root")
    checks = gh.account_checks()

    # Reads one after another within the window take that refresh's outcome without gh.
    for _ in range(5):
        accounts_clock[0] += 5
        with github_resource.accounts_check_scope() as kept:
            assert [a["login"] for a in github_resource._list_accounts("/root")[1]] == ["octo"]
        assert kept.unanswered is True
        assert kept.listed_at == first.listed_at
    assert gh.account_checks() == checks

    accounts_clock[0] += github_resource._ACCOUNTS_FRESH_SECONDS
    github_resource._list_accounts("/root")
    assert gh.account_checks() == checks + 1

    # The last good listing still expires 10 minutes after it was listed, not after a retry.
    accounts_clock[0] = 1000.0 + github_resource._ACCOUNTS_LAST_GOOD_SECONDS + 1
    assert github_resource._list_accounts("/root") == (False, [])
    accounts_clock[0] += 1
    assert github_resource._list_accounts("/root") == (False, [])


def test_the_sandbox_merge_guard_reads_the_active_login_now(
    monkeypatch: pytest.MonkeyPatch, accounts_clock: list[float]
) -> None:
    del accounts_clock
    gh = _ScriptedAuthGh(_listing("octo"), _listing("hubot"), _NO_ANSWER)
    monkeypatch.setattr(github_resource, "_gh", gh)
    github_resource._list_accounts("/root")

    # The cached listing still names octo, but gh's active account is now hubot.
    assert github_resource._active_login("/root", "github.com") == "hubot"
    # A listing with no answer names no one, so the guard refuses.
    assert github_resource._active_login("/root", "github.com") is None


def _read_pr_info(
    monkeypatch: pytest.MonkeyPatch, gh: _ScriptedAuthGh, host: str = "github.com"
) -> dict[str, object]:
    monkeypatch.setattr(github_resource, "_gh", gh)
    monkeypatch.setattr(github_resource.shutil, "which", lambda _name: "/bin/gh")
    monkeypatch.setattr(github_resource._config, "github_account_preference", lambda _key: None)
    reference = PullRequestRef.from_url(f"https://{host}/example/repo/pull/7")
    return github_resource._reference_info("/root", reference)


def test_a_pr_read_reports_a_check_with_no_answer_and_when_its_accounts_were_listed(
    monkeypatch: pytest.MonkeyPatch, accounts_clock: list[float]
) -> None:
    gh = _ScriptedAuthGh(_listing("octo"), _NO_ANSWER)
    first = _read_pr_info(monkeypatch, gh)
    assert "accounts_check" not in first
    listed_at = first["accounts_checked_at"]
    assert isinstance(listed_at, float)

    accounts_clock[0] += github_resource._ACCOUNTS_FRESH_SECONDS + 1
    kept = _read_pr_info(monkeypatch, gh)

    assert kept["accounts_check"] == "failed"
    assert kept["accounts_checked_at"] == listed_at
    assert kept["selected_account"] == "octo"


def test_a_pr_read_on_a_known_host_shares_the_listing_and_one_on_an_unknown_host_runs_no_gh(
    monkeypatch: pytest.MonkeyPatch, accounts_clock: list[float], tmp_path: Path
) -> None:
    monkeypatch.setenv("GH_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("GH_HOST", raising=False)
    monkeypatch.setenv("OMNIGENT_GIT_PROVIDER_GITHUB_HOSTS", "github.example.com")
    gh = _ScriptedAuthGh(_listing("octo", host="github.example.com"), _NO_ANSWER)
    _read_pr_info(monkeypatch, gh, host="github.example.com")
    accounts_clock[0] += github_resource._ACCOUNTS_FRESH_SECONDS + 1

    kept = _read_pr_info(monkeypatch, gh, host="github.example.com")
    assert kept["accounts_check"] == "failed"
    assert kept["selected_account"] == "octo"
    checks = gh.account_checks()

    unknown = _read_pr_info(monkeypatch, gh, host="unknown.example.com")
    assert unknown["accounts"] == []
    assert "accounts_check" not in unknown
    assert gh.account_checks() == checks


def test_a_pr_read_reports_a_sign_out_as_an_answer(
    monkeypatch: pytest.MonkeyPatch, accounts_clock: list[float]
) -> None:
    gh = _ScriptedAuthGh(_listing("octo"), _listing())
    _read_pr_info(monkeypatch, gh)
    accounts_clock[0] += github_resource._ACCOUNTS_FRESH_SECONDS + 1

    signed_out = _read_pr_info(monkeypatch, gh)

    assert "accounts_check" not in signed_out
    assert signed_out["accounts"] == []
    assert signed_out["selected_account"] is None


class _CountingLock:
    """A lock that counts the callers who started waiting for it."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.waiting = 0

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        if blocking:
            self.waiting += 1
        return self._lock.acquire(blocking, timeout)

    def release(self) -> None:
        self._lock.release()


class _HeldAuthGh:
    """A gh whose account listing gives no answer, and the first one only once released."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.calls: list[list[str]] = []
        self._lock = threading.Lock()

    def __call__(
        self, argv: Sequence[str], *, cwd: str, token: str | None = None
    ) -> tuple[int, str, str]:
        del cwd, token
        with self._lock:
            self.calls.append(list(argv))
            first = len(self.calls) == 1
        if first:
            assert self.release.wait(budget(10))
        return _NO_ANSWER


def test_reads_waiting_on_a_failed_refresh_share_its_outcome(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gh = _HeldAuthGh()
    lock = _CountingLock()
    monkeypatch.setattr(github_resource, "_gh", gh)
    monkeypatch.setattr(github_resource, "_accounts_refresh_lock", lock)
    results: list[tuple[bool, list[dict[str, object]]]] = []

    def read() -> None:
        results.append(github_resource._list_accounts("/root"))

    readers = [threading.Thread(target=read) for _ in range(6)]
    try:
        for reader in readers:
            reader.start()
        # One reader holds the refresh; the other five wait on it.
        poll_until(lambda: lock.waiting == 5, timeout_s=budget(5))
    finally:
        gh.release.set()
        for reader in readers:
            if reader.is_alive():
                reader.join(budget(10))

    # One listing and its old-gh fallback answered all six readers.
    assert [call[:3] for call in gh.calls] == [
        ["auth", "status", "--json"],
        ["auth", "status"],
    ]
    assert results == [(False, [])] * 6


def test_a_read_that_misses_the_cache_as_a_refresh_finishes_takes_that_refresh(
    monkeypatch: pytest.MonkeyPatch, accounts_clock: list[float]
) -> None:
    gh = _ScriptedAuthGh(_listing("octo"), _listing("hubot"), _listing("never-listed"))
    monkeypatch.setattr(github_resource, "_gh", gh)
    github_resource._list_accounts("/root")
    accounts_clock[0] += github_resource._ACCOUNTS_FRESH_SECONDS + 1
    cached_accounts = github_resource._cached_accounts
    looks: list[float] = []

    def another_read_refreshes_after_the_first_look(max_age: float) -> object:
        looks.append(max_age)
        answer = cached_accounts(max_age)
        if len(looks) == 1:
            # Another read runs a whole refresh after this one found the listing stale.
            worker = threading.Thread(target=github_resource._list_accounts, args=("/root",))
            worker.start()
            worker.join(budget(10))
        return answer

    monkeypatch.setattr(
        github_resource, "_cached_accounts", another_read_refreshes_after_the_first_look
    )

    assert [a["login"] for a in github_resource._list_accounts("/root")[1]] == ["hubot"]
    assert gh.account_checks() == 2


def test_a_read_waiting_on_a_refresh_stops_at_its_own_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gh = _HeldAuthGh()
    monkeypatch.setattr(github_resource, "_gh", gh)
    holder = threading.Thread(target=github_resource._list_accounts, args=("/root",))
    holder.start()
    poll_until(lambda: len(gh.calls) == 1, timeout_s=budget(5))
    timed_out: list[bool] = []

    try:
        with github_resource._gh_deadline_scope(time.monotonic() + 0.2):
            started = time.monotonic()
            assert github_resource._list_accounts("/root") == (False, [])
            waited = time.monotonic() - started
            timed_out.append(github_resource._gh_timed_out.get())
    finally:
        gh.release.set()
        holder.join(budget(10))

    assert waited < budget(2)
    assert timed_out == [True]
    # Only the holder's listing and its fallback ran; the waiting read ran no gh call.
    assert [call[:3] for call in gh.calls] == [["auth", "status", "--json"], ["auth", "status"]]


def test_account_token_for_none_in_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    """A sandbox keeps its single broker identity — never a per-workspace override."""
    monkeypatch.setenv("IS_SANDBOX", "1")
    monkeypatch.setattr(github_resource, "_workspace_key", lambda _root: "/ws/omnigent")
    monkeypatch.setattr(github_resource._config, "github_account_preference", lambda _key: "bob")
    assert github_resource._account_token_for("/root") is None


def test_account_token_for_none_without_preference(monkeypatch: pytest.MonkeyPatch) -> None:
    """No stored preference → no override (gh's active account is used)."""
    monkeypatch.delenv("IS_SANDBOX", raising=False)
    monkeypatch.setattr(github_resource, "_workspace_key", lambda _root: "/ws/omnigent")
    monkeypatch.setattr(github_resource._config, "github_account_preference", lambda _key: None)
    assert github_resource._account_token_for("/root") is None


@pytest.mark.parametrize("remote", ["fork", "-fork"])
def test_set_github_preference_sets_default_and_account(
    repo: Path, monkeypatch: pytest.MonkeyPatch, remote: str
) -> None:
    """A selection runs ``gh repo set-default`` (remote) and stores the account pref
    keyed by the workspace, not the base repo."""
    calls: list[tuple[str, ...]] = []
    saved: dict[str, str | None] = {}
    monkeypatch.setattr(github_resource, "_workspace_key", lambda _root: "/ws/omnigent")
    monkeypatch.setattr(
        github_resource._config,
        "set_github_account_preference",
        lambda key, login, *a, **k: saved.update({"key": key, "login": login}),
    )
    monkeypatch.setattr(pr_resource, "pr_info", lambda _root, **_kwargs: {"stub": True})

    def fake_gh(
        argv: Sequence[str], *, cwd: str, token: str | None = None
    ) -> tuple[int, str, str]:
        calls.append(tuple(argv))
        return (0, "", "")

    monkeypatch.setattr(github_resource, "_gh", fake_gh)
    out = github_resource.set_github_preference(str(repo), account="bob", remote=remote)
    # After `--`, a remote named like a flag still reaches gh as the remote.
    assert ("repo", "set-default", "--", remote) in calls
    assert saved == {"key": "/ws/omnigent", "login": "bob"}
    assert out == {"stub": True}


def test_workspace_key_shared_across_worktrees(repo: Path) -> None:
    """The key is the main worktree path, so a linked worktree resolves to it too."""
    import os

    key_main = github_resource._workspace_key(str(repo))
    assert key_main is not None
    # Points at the main worktree (realpath-compared: git resolves symlinks).
    assert os.path.realpath(key_main) == os.path.realpath(str(repo))
    # A linked worktree of the same repo yields the SAME key (shared .git).
    wt = repo.parent / f"{repo.name}-wt"
    _run(["git", "worktree", "add", "-b", "wt-feature", str(wt)], repo)
    assert github_resource._workspace_key(str(wt)) == key_main


# ── _gh environment handling ─────────────────────────────────────────────────


def test_summarize_checks_mixed() -> None:
    """The reducer classifies CheckRun (status/conclusion) and StatusContext (state)."""
    rollup = [
        {"name": "unit", "status": "COMPLETED", "conclusion": "SUCCESS", "detailsUrl": "u"},
        {"name": "e2e", "status": "COMPLETED", "conclusion": "FAILURE"},
        {"workflowName": "bench", "status": "IN_PROGRESS", "conclusion": None},
        {"context": "legacy-ok", "state": "SUCCESS", "targetUrl": "t"},
        {"context": "legacy-wait", "state": "PENDING"},
        {"context": "legacy-err", "state": "ERROR"},
        {"name": "cancelled job", "status": "COMPLETED", "conclusion": "CANCELLED"},
        {"name": "skipped job", "status": "COMPLETED", "conclusion": "SKIPPED"},
    ]
    result = _summarize_checks(rollup)
    assert result["passing"] == 2
    assert result["failing"] == 2
    assert result["pending"] == 2
    assert result["cancelled"] == 1
    assert result["skipped"] == 1
    assert result["total"] == 8
    # Per-check details carry the job name, bucket, and link (name falls back to
    # context / workflowName; url falls back to targetUrl).
    assert {"name": "unit", "bucket": "passing", "url": "u"} in result["runs"]
    assert {"name": "e2e", "bucket": "failing", "url": None} in result["runs"]
    assert {"name": "bench", "bucket": "pending", "url": None} in result["runs"]
    assert {"name": "legacy-ok", "bucket": "passing", "url": "t"} in result["runs"]
    assert {"name": "cancelled job", "bucket": "cancelled", "url": None} in result["runs"]
    assert {"name": "skipped job", "bucket": "skipped", "url": None} in result["runs"]


def test_summarize_checks_keeps_latest_run_per_check() -> None:
    """A workflow re-run on the same commit counts each job once, from its newest run."""
    rollup = [
        {
            "workflowName": "Maintainer Approval",
            "name": "Maintainer Approval",
            "status": "COMPLETED",
            "conclusion": "FAILURE",
            "startedAt": "2026-12-11T17:59:46Z",
            "detailsUrl": "new",
        },
        {
            "workflowName": "Maintainer Approval",
            "name": "Maintainer Approval",
            "status": "COMPLETED",
            "conclusion": "FAILURE",
            "startedAt": "2026-12-11T17:45:41Z",
            "detailsUrl": "old",
        },
        {
            "workflowName": "Backwards-Compat",
            "name": "Compat smoke",
            "status": "COMPLETED",
            "conclusion": "FAILURE",
            "startedAt": "2026-12-11T17:45:56Z",
        },
        {
            "workflowName": "Backwards-Compat",
            "name": "Compat smoke",
            "status": "QUEUED",
            "conclusion": "",
            "startedAt": "0001-01-01T00:00:00Z",
        },
        # A same-named job from another workflow is a distinct check.
        {
            "workflowName": "Nightly",
            "name": "Compat smoke",
            "status": "COMPLETED",
            "conclusion": "SUCCESS",
            "startedAt": "2026-12-11T17:00:00Z",
        },
    ]
    result = _summarize_checks(rollup)
    assert result["failing"] == 1
    assert result["pending"] == 1
    assert result["passing"] == 1
    assert result["total"] == 3
    assert result["runs"] == [
        {"name": "Maintainer Approval", "bucket": "failing", "url": "new"},
        {"name": "Compat smoke", "bucket": "pending", "url": None},
        {"name": "Compat smoke", "bucket": "passing", "url": None},
    ]


def test_summarize_checks_empty() -> None:
    """A missing/empty rollup summarizes to all zeros with no runs."""
    assert _summarize_checks(None) == {
        "passing": 0,
        "failing": 0,
        "pending": 0,
        "cancelled": 0,
        "skipped": 0,
        "total": 0,
        "runs": [],
    }


@pytest.mark.parametrize("lookup", ["workspace", "reference"])
def test_github_info_includes_body_and_comments(
    repo: Path, monkeypatch: pytest.MonkeyPatch, lookup: str
) -> None:
    """Both PR paths include comments, reviews, commits and actual force-push times."""
    view = {
        "number": 8,
        "title": "t",
        "state": "OPEN",
        "url": "https://github.com/o/r/pull/8",
        "isDraft": False,
        "author": {"login": "a"},
        "baseRefName": "main",
        "headRefName": "feature",
        "statusCheckRollup": [],
        "body": "## Summary\nDoes things.",
        "reviews": [
            {
                "author": {"login": "other-reviewer"},
                "body": "Looks good overall",
                "submittedAt": "2026-09-05T07:45:00Z",
                "state": "COMMENTED",
            },
            {"author": {"login": "silent-reviewer"}, "body": ""},
            {"author": {"login": "draft-reviewer"}, "body": "not submitted"},
        ],
        "comments": [
            {
                "author": {"login": "reviewer"},
                "body": "nice",
                "createdAt": "2026-09-05T07:32:02Z",
                "url": "https://example.com/c/1",
                "isMinimized": False,
            },
            {
                "author": {"login": "spammer"},
                "body": "hidden",
                "createdAt": "2026-09-05T08:00:00Z",
                "url": "https://example.com/c/2",
                "isMinimized": True,
            },
        ],
    }
    timeline = {
        "nodes": [
            {
                "__typename": "HeadRefForcePushedEvent",
                "id": "force-push",
                "actor": {"login": "pusher"},
                "createdAt": "2026-09-05T08:00:00Z",
                "beforeCommit": {"oid": "a" * 40},
                "afterCommit": {
                    "oid": "b" * 40,
                    "url": "https://github.com/o/r/commit/" + "b" * 40,
                },
            },
            {
                "__typename": "PullRequestCommit",
                "id": "commit",
                "url": "https://github.com/o/r/pull/8/commits/b",
                "commit": {
                    "oid": "b" * 40,
                    "messageHeadline": "Update implementation",
                    "committedDate": "2026-09-05T07:40:00Z",
                    "author": {"name": "Commit Author", "user": {"login": "author"}},
                },
            },
        ],
        "pageInfo": {"hasPreviousPage": False},
    }

    def fake_gh(
        argv: Sequence[str], *, cwd: str, token: str | None = None
    ) -> tuple[int, str, str]:
        head = tuple(argv[:2])
        if head == ("auth", "status"):
            return (0, "", "")
        if head == ("repo", "view"):
            return (0, json.dumps({"nameWithOwner": "o/r"}), "")
        if head == ("pr", "view"):
            return (0, json.dumps(view), "")
        if argv[:4] == ["api", "--hostname", "github.com", "graphql"]:
            query = next(arg for arg in argv if arg.startswith("query="))
            assert "PULL_REQUEST_COMMIT, HEAD_REF_FORCE_PUSHED_EVENT" in query
            assert "pushedDate" not in query
            assert "afterCommit { oid url }" in query
            assert argv[argv.index("--cache") + 1] == "30s"
            assert "viewerCanUpdate viewerCanDelete viewerDidAuthor" in query
            return (
                0,
                json.dumps({"data": {"repository": {"pullRequest": {"timelineItems": timeline}}}}),
                "",
            )
        return (1, "", "no stub")

    monkeypatch.setattr(github_resource, "_gh", fake_gh)
    monkeypatch.setattr(github_resource.shutil, "which", lambda _name: "/usr/bin/gh")

    info = (
        github_info(str(repo))
        if lookup == "workspace"
        else github_resource._reference_info(str(repo), PullRequestRef.from_url(view["url"]))
    )
    assert info["pr"]["body"] == "## Summary\nDoes things."
    assert info["pr"]["comments"] == [
        {
            "author": "reviewer",
            "body": "nice",
            "created_at": "2026-09-05T07:32:02Z",
            "url": "https://example.com/c/1",
        },
        {
            "author": "other-reviewer",
            "body": "Looks good overall",
            "created_at": "2026-09-05T07:45:00Z",
            "url": "https://github.com/o/r/pull/8",
        },
    ]
    assert not info["pr"].get("comments_partial")
    assert info["pr"]["timeline_events"] == [
        {
            "id": "commit",
            "kind": "commit",
            "author": "author",
            "created_at": "2026-09-05T07:40:00Z",
            "url": "https://github.com/o/r/pull/8/commits/b",
            "sha": "b" * 40,
            "message": "Update implementation",
        },
        {
            "id": "force-push",
            "kind": "force_push",
            "author": "pusher",
            "created_at": "2026-09-05T08:00:00Z",
            "url": "https://github.com/o/r/commit/" + "b" * 40,
            "sha": "b" * 40,
            "previous_sha": "a" * 40,
        },
    ]
    assert info["pr"]["timeline_partial"] is False


def test_github_info_empty_body_is_null(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A blank PR body becomes null so the UI shows its 'no description' state."""
    view = {
        "number": 8,
        "title": "t",
        "state": "OPEN",
        "url": "u",
        "isDraft": False,
        "author": {"login": "a"},
        "baseRefName": "main",
        "headRefName": "feature",
        "statusCheckRollup": [],
        "body": "   ",
        "comments": [],
    }

    def fake_gh(
        argv: Sequence[str], *, cwd: str, token: str | None = None
    ) -> tuple[int, str, str]:
        head = tuple(argv[:2])
        if head == ("auth", "status"):
            return (0, "", "")
        if head == ("repo", "view"):
            return (0, json.dumps({"nameWithOwner": "o/r"}), "")
        if head == ("pr", "view"):
            return (0, json.dumps(view), "")
        return (1, "", "no stub")

    monkeypatch.setattr(github_resource, "_gh", fake_gh)
    monkeypatch.setattr(github_resource.shutil, "which", lambda _name: "/usr/bin/gh")

    info = github_info(str(repo))
    assert info["pr"]["body"] is None
    assert info["pr"]["comments"] == []


def test_shape_comments_filters_minimized_and_caps() -> None:
    """Minimized comments drop out and the merged list caps at ``_MAX_COMMENTS``."""
    raw: list[dict[str, object]] = [
        {"author": {"login": "min"}, "body": "x", "isMinimized": True},
    ]
    raw += [
        {"author": {"login": f"u{i}"}, "body": f"c{i}", "createdAt": "t", "url": None}
        for i in range(github_resource._MAX_COMMENTS + 5)
    ]
    shaped = github_resource._shape_comments(raw)
    assert len(shaped) == github_resource._MAX_COMMENTS
    assert all(c["author"] != "min" for c in shaped)
    # A missing author flattens to None; a non-list input is an empty list.
    assert github_resource._shape_comments([{"body": "hi"}]) == [
        {"author": None, "body": "hi", "created_at": None, "url": None}
    ]
    assert github_resource._shape_comments(None) == []
    assert github_resource._shape_comments(
        raw[:1] + raw[1 : github_resource._MAX_COMMENTS],
        [{"author": {"login": "early"}, "body": "review", "submittedAt": "a"}],
        pr_url="https://github.com/o/r/pull/8",
    )[0] == {
        "author": "early",
        "body": "review",
        "created_at": "a",
        "url": "https://github.com/o/r/pull/8",
    }
    assert github_resource._comments_payload({"comments": [], "url": "u"}) == {
        "comments": [],
        "comments_partial": True,
        "timeline_events": [],
        "timeline_partial": True,
    }
    payload = github_resource._comments_payload({"comments": raw, "reviews": []})
    assert len(payload["comments"]) == github_resource._MAX_COMMENTS
    assert payload["comments_partial"] is True

    visible = [{"body": f"comment {i}"} for i in range(60)]
    empty_reviews = [{"body": "", "submittedAt": "2026-01-01"} for _ in range(41)]
    payload = github_resource._comments_payload({"comments": visible, "reviews": empty_reviews})
    assert len(payload["comments"]) == 60
    assert "comments_partial" not in payload


@pytest.mark.parametrize("missing", [None, "malformed"])
def test_timeline_handles_deleted_users_and_commits(missing) -> None:
    payload = github_resource._timeline_payload(
        {
            "nodes": [
                None,
                {"__typename": "PullRequestCommit", "id": "missing", "commit": None},
                {
                    "__typename": "PullRequestCommit",
                    "id": "commit",
                    "commit": {"author": {"name": "Git Author", "user": missing}},
                },
                {
                    "__typename": "PullRequestCommit",
                    "id": "no-author",
                    "commit": {"author": missing},
                },
                {
                    "__typename": "HeadRefForcePushedEvent",
                    "id": "force-push",
                    "actor": missing,
                    "beforeCommit": missing,
                    "afterCommit": missing,
                },
            ],
            "pageInfo": {"hasPreviousPage": False},
        },
    )
    commit, no_author, force_push = payload["timeline_events"]
    assert commit["author"] == "Git Author"
    assert no_author["author"] is None
    assert force_push["author"] is None
    assert force_push["sha"] is None and force_push["previous_sha"] is None
    assert force_push["url"] is None
    assert payload["timeline_partial"] is True


def test_gh_scrubs_env_tokens_in_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    # In a sandbox the panel's gh must authenticate as the connected owner via
    # hosts.yml, never an ambient GH_TOKEN/GITHUB_TOKEN (gh ranks those above
    # hosts.yml) — so they're scrubbed from gh's env, restoring the fail-closed
    # property and preventing a stray token from making the panel a shared identity.
    monkeypatch.setenv("IS_SANDBOX", "1")
    monkeypatch.setenv("GH_TOKEN", "shared-tok")
    monkeypatch.setenv("GITHUB_TOKEN", "shared-tok")
    captured: dict[str, object] = {}

    def fake_run(argv: Sequence[str], *, cwd: str, timeout: float, env=None):
        captured["argv"] = list(argv)
        captured["env"] = env
        return 0, "", ""

    monkeypatch.setattr(github_resource, "_run", fake_run)
    github_resource._gh(["api", "user"], cwd="/tmp")
    assert captured["argv"] == ["gh", "api", "user"]
    env = captured["env"]
    assert isinstance(env, dict)
    assert "GH_TOKEN" not in env
    assert "GITHUB_TOKEN" not in env


def test_gh_inherits_env_outside_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    # Local dev (not a sandbox): env is inherited untouched (env=None), so the
    # developer's own gh auth / GH_TOKEN keeps working — no regression.
    monkeypatch.delenv("IS_SANDBOX", raising=False)
    captured: dict[str, object] = {}

    def fake_run(argv: Sequence[str], *, cwd: str, timeout: float, env=None):
        captured["env"] = env
        return 0, "", ""

    monkeypatch.setattr(github_resource, "_run", fake_run)
    github_resource._gh(["pr", "diff"], cwd="/tmp")
    assert captured["env"] is None


def test_gh_applies_account_token(monkeypatch: pytest.MonkeyPatch) -> None:
    # An explicit token runs this one call as the selected account: GH_TOKEN is
    # set to it and any stray GITHUB_TOKEN is dropped so it can't win.
    monkeypatch.delenv("IS_SANDBOX", raising=False)
    monkeypatch.setenv("GITHUB_TOKEN", "stray")
    captured: dict[str, object] = {}

    def fake_run(argv: Sequence[str], *, cwd: str, timeout: float, env=None):
        captured["env"] = env
        return 0, "", ""

    monkeypatch.setattr(github_resource, "_run", fake_run)
    github_resource._gh(["pr", "view"], cwd="/tmp", token="chosen-tok")
    env = captured["env"]
    assert isinstance(env, dict)
    assert env["GH_TOKEN"] == "chosen-tok"
    assert "GITHUB_TOKEN" not in env


_CHECKS_FORBIDDEN = (
    "GraphQL: Resource not accessible by personal access token "
    "(repository.pullRequests.nodes.0.statusCheckRollup.nodes.0.commit.statusCheckRollup)"
)

_PR_WITHOUT_CHECKS = {
    "number": 42,
    "title": "Add thing",
    "state": "OPEN",
    "url": "https://github.com/acme/repo/pull/42",
    "isDraft": False,
    "author": {"login": "contributor"},
    "baseRefName": "main",
    "headRefName": "feature",
    "headRefOid": "a" * 40,
    "baseRefOid": "b" * 40,
    "headRepository": {"id": "R_1", "name": "repo"},
    "headRepositoryOwner": {"id": "U_1", "login": "contributor"},
    "body": "Description",
    "comments": [],
    "reviews": [
        {
            "author": {"login": "second-reviewer"},
            "body": "Please update the docs",
            "submittedAt": "2026-10-16T17:30:38Z",
        }
    ],
}


def _gh_without_checks_permission(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    """Stub ``gh`` signed in with a fine-grained PAT.

    GitHub refuses ``statusCheckRollup`` to such a token, so only a ``pr view``
    that asks for it fails; every other read succeeds.
    """
    calls: list[tuple[str, ...]] = []

    def fake_gh(
        argv: Sequence[str], *, cwd: str, token: str | None = None
    ) -> tuple[int, str, str]:
        calls.append(tuple(argv))
        if list(argv[:2]) == ["auth", "status"]:
            me = {"login": "contributor", "active": True, "state": "success"}
            return (0, json.dumps({"hosts": {"github.com": [me]}}), "")
        if list(argv[:2]) == ["repo", "view"]:
            return (0, json.dumps({"nameWithOwner": "acme/repo"}), "")
        if list(argv[:3]) == ["repo", "set-default", "--view"]:
            return (0, "acme/repo\n", "")
        if list(argv[:2]) == ["pr", "view"]:
            fields = argv[argv.index("--json") + 1].split(",")
            if "statusCheckRollup" in fields:
                return (1, "", _CHECKS_FORBIDDEN)
            data = {
                name: _PR_WITHOUT_CHECKS[name] for name in fields if name in _PR_WITHOUT_CHECKS
            }
            return (0, json.dumps(data), "")
        if argv[0] == "api" and "/commits/" in argv[1] and argv[1].endswith("/pulls"):
            row = {"number": 42, "state": "open", "base": {"repo": {"full_name": "acme/repo"}}}
            return (0, json.dumps([row]), "")
        return (1, "", "no stub")

    monkeypatch.setattr(github_resource, "_gh", fake_gh)
    monkeypatch.setattr(github_resource.shutil, "which", lambda _name: "/usr/bin/gh")
    monkeypatch.delenv("IS_SANDBOX", raising=False)
    return calls


def test_github_info_resolves_pr_when_checks_field_is_forbidden(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The branch's PR still resolves when only its check runs are unreadable."""
    _run(["git", "remote", "add", "origin", "https://github.com/acme/repo.git"], repo)
    calls = _gh_without_checks_permission(monkeypatch)

    info = github_info(str(repo))
    assert info["authenticated"] is True
    assert info["pr"] is not None, calls
    assert info["pr"]["number"] == 42
    assert info["pr"]["title"] == "Add thing"
    assert info["base_ref"] == "main"
    assert not (info["pr"].get("checks") or {}).get("total")
    assert info["pr"]["checks_supported"] is False
    # The refused call is retried once without the field; no commit fallback runs.
    assert [c[-1] for c in calls if c[:2] == ("pr", "view")] == [
        github_resource._PR_VIEW_FIELDS,
        github_resource._PR_VIEW_FIELDS.replace("statusCheckRollup,", ""),
    ]
    assert not any(c[0] == "api" and "/commits/" in c[1] for c in calls)


def test_reference_info_keeps_auth_when_checks_field_is_forbidden(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A linked PR whose checks are unreadable renders instead of reporting a sign-in problem."""
    monkeypatch.setattr(github_resource._config, "github_account_preference", lambda _key: None)
    calls = _gh_without_checks_permission(monkeypatch)
    reference = PullRequestRef.from_url("https://github.com/acme/repo/pull/42")

    info = github_resource._reference_info(str(repo), reference)
    assert info["authenticated"] is True
    assert info["pr"] is not None, calls
    assert info["pr"]["title"] == "Add thing"
    assert info["pr"]["head_sha"] == "a" * 40
    assert info["pr"]["head_repository_url"] == "https://github.com/contributor/repo"
    assert not (info["pr"].get("checks") or {}).get("total")
    assert info["pr"]["checks_supported"] is False
    assert info["pr"]["body"] == "Description"
    assert info["pr"]["comments"] == [
        {
            "author": "second-reviewer",
            "body": "Please update the docs",
            "created_at": "2026-10-16T17:30:38Z",
            "url": "https://github.com/acme/repo/pull/42",
        }
    ]


def test_review_field_unavailable_keeps_issue_comments(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An older gh still shows issue comments and marks the feed incomplete."""

    def fake_gh(
        argv: Sequence[str], *, cwd: str, token: str | None = None
    ) -> tuple[int, str, str]:
        if argv[:2] != ["pr", "view"]:
            return (1, "", "no stub")
        fields = argv[argv.index("--json") + 1].split(",")
        if "reviews" in fields:
            return (1, "", 'Unknown JSON field: "reviews"')
        data = dict(_PR_WITHOUT_CHECKS)
        data.pop("reviews")
        data["comments"] = [{"author": {"login": "owner"}, "body": "hello"}]
        return (0, json.dumps(data), "")

    monkeypatch.setattr(github_resource, "_gh", fake_gh)
    monkeypatch.setattr(github_resource.shutil, "which", lambda _name: "/usr/bin/gh")
    reference = PullRequestRef.from_url("https://github.com/acme/repo/pull/42")
    info = github_resource._reference_info(str(repo), reference)
    assert info["pr"]["comments"][0]["body"] == "hello"
    assert info["pr"]["comments_partial"] is True


def test_commit_fallback_fetch_retries_without_forbidden_checks_field(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The explicit ``-R`` fetch after a commit lookup gets the same retry."""
    _run(["git", "remote", "add", "origin", "https://github.com/acme/repo.git"], repo)
    calls = _gh_without_checks_permission(monkeypatch)
    gh = github_resource._gh

    def branch_lookup_misses(
        argv: Sequence[str], *, cwd: str, token: str | None = None
    ) -> tuple[int, str, str]:
        if list(argv[:3]) == ["pr", "view", "--json"]:
            calls.append(tuple(argv))
            return (1, "", 'no pull requests found for branch "feature"')
        return gh(argv, cwd=cwd, token=token)

    monkeypatch.setattr(github_resource, "_gh", branch_lookup_misses)

    info = github_info(str(repo))
    assert info["pr"]["number"] == 42
    assert info["pr"]["checks_supported"] is False
    assert [c[-1] for c in calls if c[:3] == ("pr", "view", "42")] == [
        github_resource._PR_VIEW_FIELDS,
        github_resource._PR_VIEW_FIELDS.replace("statusCheckRollup,", ""),
    ]


@pytest.mark.parametrize("failure", [None, "api", "enterprise_host", "invalid_json"])
def test_busy_pr_reads_latest_comments_without_losing_feed_on_failure(monkeypatch, failure):
    old = [{"body": f"old-{i}", "createdAt": "2026-01-01"} for i in range(100)]
    latest = [
        {"id": f"IC_{i}", "body": f"new-{i}", "createdAt": "2026-10-26", **_RIGHTS}
        for i in range(100)
    ]
    calls = []
    host = "ghe.example.com" if failure == "enterprise_host" else "github.com"
    monkeypatch.setattr(github_resource, "_list_accounts", lambda _root: (False, []))

    def gh(argv, **kwargs):
        calls.append((argv, kwargs))
        if argv[:2] == ["pr", "view"]:
            return (
                0,
                json.dumps(
                    {
                        "url": f"https://{host}/acme/widgets/pull/17",
                        "comments": old,
                        "reviews": [],
                    }
                ),
                "",
            )
        if failure == "invalid_json":
            return 0, "{", ""
        if failure:
            return 1, "", "rate limited"
        return (
            0,
            json.dumps(
                {
                    "data": {
                        "repository": {
                            "pullRequest": {
                                "comments": {"nodes": latest},
                                "timelineItems": {
                                    "nodes": [],
                                    "pageInfo": {"hasPreviousPage": True},
                                },
                            }
                        }
                    }
                }
            ),
            "",
        )

    monkeypatch.setattr(github_resource, "_gh", gh)
    data = github_resource._gh_pr_view(
        ["17", "-R", "acme/widgets"],
        "url,comments,reviews",
        cwd="/workspace",
        token="selected-token",
    )
    assert data is not None
    assert data["comments"] == (old if failure else latest)
    payload = github_resource._comments_payload(data)
    assert payload["timeline_events"] == []
    assert payload["timeline_partial"] is True
    if failure == "enterprise_host":
        # gh named another host than the chosen github.com account's, so nothing more is read.
        assert len(calls) == 1
        return
    assert len(calls) == 2
    assert calls[1][0][:4] == ["api", "--hostname", "github.com", "graphql"]
    assert "--cache" not in calls[1][0]
    assert "number=17" in calls[1][0]
    assert calls[1][1]["token"] == "selected-token"
    assert github_resource._comments_payload(data)["comments_partial"] is True
    shaped = github_resource._shape_comments(old + latest)
    assert len(shaped) == 100
    assert shaped[-1]["body"] == "new-99"
    # The busy tail's IDs and the account's rights come from the same read.
    assert shaped[-1]["id"] == "IC_99"
    assert shaped[-1]["can_update"] is True


@pytest.mark.parametrize("fields", ["title,url", "reviewRequests,latestReviews"])
def test_metadata_only_reads_do_not_load_timeline(monkeypatch, fields):
    calls = []

    def gh(argv, **_kwargs):
        calls.append(argv)
        return 0, json.dumps({"url": "https://github.com/o/r/pull/8", "title": "title"}), ""

    monkeypatch.setattr(github_resource, "_gh", gh)
    assert github_resource._gh_pr_view([], fields, cwd="/workspace") is not None
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("pr_url", "head", "owner", "expected"),
    [
        (
            "https://github.com/acme/repo/pull/1",
            {"id": "R_1", "name": "repo"},
            {"id": "U_1", "login": "acme"},
            "https://github.com/acme/repo",
        ),
        (
            "https://github.com/acme/repo/pull/1",
            {"id": "R_2", "name": "repo-fork"},
            {"id": "U_2", "login": "contributor"},
            "https://github.com/contributor/repo-fork",
        ),
        (
            "https://ghe.example.com/acme/repo/pull/1",
            {"id": "R_2", "name": "repo"},
            {"id": "U_2", "login": "contributor"},
            "https://ghe.example.com/contributor/repo",
        ),
        # gh reports a deleted fork as null.
        ("https://github.com/acme/repo/pull/1", None, None, None),
        ("https://github.com/acme/repo/pull/1", {"id": "R_2", "name": "repo"}, None, None),
    ],
)
def test_head_repository_url(
    pr_url: str, head: object, owner: object, expected: str | None
) -> None:
    reference = PullRequestRef.from_url(pr_url)
    assert github_resource._head_repository_url(reference, head, owner) == expected


def _conversation_read(
    monkeypatch: pytest.MonkeyPatch, *, listed: list[dict], latest: list[dict]
) -> dict:
    """The overview's comments for a PR whose ``gh`` view lists ``listed`` and whose GraphQL
    conversation read answers ``latest``."""
    url = "https://github.com/o/r/pull/8"
    queries: list[list[str]] = []

    def gh(argv: Sequence[str], **_kwargs: object) -> tuple[int, str, str]:
        if list(argv[:2]) == ["pr", "view"]:
            return 0, json.dumps({"url": url, "comments": listed, "reviews": []}), ""
        if "graphql" in argv:
            queries.append(list(argv))
            pull_request = {
                "comments": {"nodes": latest},
                "timelineItems": {"nodes": [], "pageInfo": {"hasPreviousPage": False}},
            }
            return 0, json.dumps({"data": {"repository": {"pullRequest": pull_request}}}), ""
        return 1, "", "no stub"

    monkeypatch.setattr(github_resource, "_gh", gh)
    monkeypatch.setattr(github_resource, "_list_accounts", lambda _root: (False, []))
    data = github_resource._gh_pr_view(["8"], "url,comments,reviews", cwd="/workspace", token=None)
    assert data is not None
    assert len(queries) == 1
    return {"query": queries[0], "comments": github_resource._comments_payload(data)["comments"]}


def test_a_changed_conversation_is_read_past_ghs_cache_until_its_copy_expires(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After a comment or reaction change, gh's cached read would undo it for up to 30s."""
    url = "https://github.com/o/r/pull/8"
    now = [1000.0]
    monkeypatch.setattr(github_resource, "_CHANGED_CONVERSATIONS", {})
    monkeypatch.setattr(github_resource.time, "monotonic", lambda: now[0])

    def read() -> list[str]:
        return _conversation_read(monkeypatch, listed=[], latest=[])["query"]

    assert "--cache" in read()
    github_resource.conversation_changed(url)
    github_resource.conversation_changed("https://github.com/o/r/pull/9")
    assert "--cache" not in read()
    now[0] += 29.9
    assert "--cache" not in read()
    now[0] += 0.2
    assert "--cache" in read()
    # An expired mark is dropped once read, so marks don't pile up.
    assert list(github_resource._CHANGED_CONVERSATIONS) == ["https://github.com/o/r/pull/9"]


def test_marking_a_changed_conversation_drops_the_expired_marks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The table stays bounded by what changed in the last 30s, even when nothing reads it."""
    now = [1000.0]
    monkeypatch.setattr(github_resource, "_CHANGED_CONVERSATIONS", {})
    monkeypatch.setattr(github_resource.time, "monotonic", lambda: now[0])
    github_resource.conversation_changed("https://github.com/o/r/pull/1")
    now[0] += 10
    github_resource.conversation_changed("https://github.com/o/r/pull/2")
    now[0] += 25
    github_resource.conversation_changed("https://github.com/o/r/pull/3")
    assert list(github_resource._CHANGED_CONVERSATIONS) == [
        "https://github.com/o/r/pull/2",
        "https://github.com/o/r/pull/3",
    ]


_RIGHTS = {
    "viewerCanReact": True,
    "viewerCanUpdate": True,
    "viewerCanDelete": False,
    "viewerDidAuthor": True,
    "reactionGroups": [
        {"content": "THUMBS_UP", "viewerHasReacted": True, "reactors": {"totalCount": 2}},
        {"content": "EYES", "viewerHasReacted": False, "reactors": {"totalCount": 0}},
    ],
}


def test_conversation_comments_carry_their_ids_reactions_and_the_accounts_rights(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each listed comment keeps gh's fresher text, and gains what GitHub's read says of it."""
    anchor = "https://github.com/o/r/pull/8#issuecomment-"
    listed = [
        {
            "id": "IC_1",
            "author": {"login": "amy"},
            "body": "edited just now",
            "createdAt": "2026-11-01T00:00:00Z",
            "url": anchor + "501",
            "isMinimized": False,
        },
        # Posted after the cached conversation read: it has an ID, but nothing GitHub says of it.
        {
            "id": "IC_2",
            "author": {"login": "bo"},
            "body": "new",
            "createdAt": "2026-11-02T00:00:00Z",
            "url": anchor + "502",
            "isMinimized": False,
        },
    ]
    latest = [{**listed[0], "body": "before the edit", **_RIGHTS}]
    read = _conversation_read(monkeypatch, listed=listed, latest=latest)
    assert "--cache" in read["query"]
    assert read["comments"] == [
        {
            "author": "amy",
            "body": "edited just now",
            "created_at": "2026-11-01T00:00:00Z",
            "url": anchor + "501",
            "id": "IC_1",
            "database_id": 501,
            "reactions": [{"content": "THUMBS_UP", "count": 2, "viewer_reacted": True}],
            "can_react": True,
            "can_update": True,
            "can_delete": False,
            "viewer_did_author": True,
        },
        {
            "author": "bo",
            "body": "new",
            "created_at": "2026-11-02T00:00:00Z",
            "url": anchor + "502",
            "id": "IC_2",
            "database_id": 502,
        },
    ]


@pytest.mark.parametrize(
    ("anchor", "expected"),
    [
        ("1", 1),
        ("9007199254740991", 9007199254740991),
        ("9" * 19, None),
        ("1" * 20, None),
        ("0", None),
        ("12a", None),
    ],
)
def test_a_conversation_comments_number_comes_only_from_a_bounded_anchor(
    anchor: str, expected: int | None
) -> None:
    """An anchor too long or too large for an exact ID names no comment."""
    url = f"https://github.com/o/r/pull/8#issuecomment-{anchor}"
    assert github_resource._issue_comment_number(url) == expected


@pytest.mark.parametrize("url", [None, 5, "https://github.com/o/r/pull/8"])
def test_a_conversation_comment_without_an_anchor_has_no_number(url: object) -> None:
    assert github_resource._issue_comment_number(url) is None


class _PrReadGh(_ScriptedAuthGh):
    """A signed-in ``gh`` whose ``gh pr view`` calls answer in turn, then keep the last."""

    def __init__(self, *views: tuple[int | None, str, str]) -> None:
        super().__init__(_listing("octo"))
        self.views = list(views)

    def __call__(
        self, argv: Sequence[str], *, cwd: str, token: str | None = None
    ) -> tuple[int, str, str]:
        if list(argv[:2]) != ["pr", "view"]:
            return super().__call__(argv, cwd=cwd, token=token)
        self.calls.append(list(argv))
        return self.views.pop(0) if len(self.views) > 1 else self.views[0]

    def pr_views(self) -> int:
        return sum(1 for call in self.calls if call[:2] == ["pr", "view"])


_GH_SIGN_IN_PROMPT = (
    "To get started with GitHub CLI, please run:  gh auth login\n"
    "Alternatively, populate the GH_TOKEN environment variable with a GitHub API "
    "authentication token."
)


_API = "(https://api.github.com/graphql)"
_POST = 'Post "https://api.github.com/graphql":'
# Each ``gh pr view`` exit and output, and the outcome and reason the host reports for it.
_PR_READ_CASES = [
    ((None, "", "timed out"), "no_answer", "timed_out"),
    (
        (75, "", "[command_timer] Rate limit reached for gh; retry in 1sec."),
        "no_answer",
        "rate_limited",
    ),
    ((1, "", "GraphQL: API rate limit exceeded for user ID 1."), "no_answer", "rate_limited"),
    (
        (1, "", f"HTTP 403: API rate limit exceeded for user ID 1. {_API}"),
        "no_answer",
        "rate_limited",
    ),
    ((1, "", "HTTP 403: You have exceeded a secondary rate limit."), "no_answer", "rate_limited"),
    ((0, "not json", ""), "no_answer", "unavailable"),
    ((0, "[]", ""), "no_answer", "unavailable"),
    ((1, "", f"HTTP 502: Bad Gateway {_API}"), "no_answer", "unavailable"),
    (
        (1, "", f"{_POST} dial tcp: lookup api.github.com: no such host"),
        "no_answer",
        "unavailable",
    ),
    ((1, "", f"{_POST} net/http: TLS handshake timeout"), "no_answer", "unavailable"),
    (
        (1, "", "error connecting to api.github.com\ncheck your connection"),
        "no_answer",
        "unavailable",
    ),
    ((4, "", _GH_SIGN_IN_PROMPT), "failed", "auth_required"),
    ((1, "", _GH_SIGN_IN_PROMPT), "failed", "auth_required"),
    (
        (1, "", f"HTTP 401: Bad credentials {_API}\nTry authenticating with:  gh auth login"),
        "failed",
        "bad_credentials",
    ),
    (
        (
            1,
            "",
            "GraphQL: Resource protected by organization SAML enforcement. You must grant your "
            "Personal Access token access to this organization.",
        ),
        "failed",
        "sso_required",
    ),
    (
        (
            1,
            "",
            "GraphQL: Although you appear to have the correct authorization credentials, "
            "the `sso` organization has an IP allow list enabled, and your IP address is not "
            "permitted to access this resource.",
        ),
        "failed",
        "ip_allow_list",
    ),
    (
        (
            1,
            "",
            "GraphQL: Your token has not been granted the required scopes to execute this query. "
            "The 'login' field requires one of the following scopes: ['read:org'], but your "
            "token has only been granted the: ['repo'] scopes.",
        ),
        "failed",
        "token_scopes",
    ),
    (
        (1, "", "GraphQL: Could not resolve to a PullRequest with the number of 7. (repository)"),
        "failed",
        "not_found",
    ),
    (
        (1, "", "GraphQL: Could not resolve to a Repository with the name 'example/repo'."),
        "failed",
        "not_found",
    ),
    (
        (1, "", "HTTP 404: Not Found (https://api.github.com/repos/example/repo/pulls/7)"),
        "failed",
        "not_found",
    ),
    ((1, "", f"HTTP 403: Must have admin rights to Repository. {_API}"), "failed", "forbidden"),
    (
        (1, "", "GraphQL: Resource not accessible by integration (repository)"),
        "failed",
        "forbidden",
    ),
    ((1, "", "something else went wrong"), "failed", "other"),
    ((2, "", ""), "failed", "other"),
    # Only gh's own error lines count: these words elsewhere in stderr pick nothing.
    (
        (1, "", "warning: last run saw HTTP 401: Bad credentials\nhint: gh auth login"),
        "failed",
        "other",
    ),
    (
        (1, "", "note: To get started with GitHub CLI, please run:  gh auth login"),
        "failed",
        "other",
    ),
    (
        (1, "", "HTTP 403: SSO is mentioned nowhere near the word that matters"),
        "failed",
        "forbidden",
    ),
]


@pytest.mark.parametrize(("view", "read", "reason"), _PR_READ_CASES)
def test_a_pr_read_that_gives_no_pr_reports_a_closed_reason(
    monkeypatch: pytest.MonkeyPatch,
    accounts_clock: list[float],
    view: tuple[int | None, str, str],
    read: str,
    reason: str,
) -> None:
    del accounts_clock
    info = _read_pr_info(monkeypatch, _PrReadGh(view))

    assert (info["pr_read"], info["pr_read_reason"]) == (read, reason)
    allowed = {
        "no_answer": github_resource.PR_READ_NO_ANSWER_REASONS,
        "failed": github_resource.PR_READ_FAILED_REASONS,
    }[read]
    assert info["pr_read_reason"] in allowed
    assert info["pr"] is None
    assert info["authenticated"] is False
    assert info["selected_account"] == "octo"


def test_a_pr_read_that_answers_reports_only_that_it_answered(
    monkeypatch: pytest.MonkeyPatch, accounts_clock: list[float]
) -> None:
    del accounts_clock
    pr = {"number": 7, "title": "t", "state": "OPEN", "headRefName": "f", "baseRefName": "main"}
    info = _read_pr_info(monkeypatch, _PrReadGh((0, json.dumps(pr), "")))

    assert info["pr_read"] == "answered"
    assert "pr_read_reason" not in info
    assert info["authenticated"] is True
    assert info["pr"]["title"] == "t"


def test_a_pr_read_reports_the_outcome_of_its_last_field_retry(
    monkeypatch: pytest.MonkeyPatch, accounts_clock: list[float]
) -> None:
    del accounts_clock
    gh = _PrReadGh(
        (1, "", "GraphQL: Resource not accessible by personal access token (statusCheckRollup)"),
        (1, "", "GraphQL: Could not resolve to a PullRequest with the number of 7."),
    )
    info = _read_pr_info(monkeypatch, gh)

    assert gh.pr_views() == 2
    assert (info["pr_read"], info["pr_read_reason"]) == ("failed", "not_found")


def test_a_pr_read_on_an_unknown_host_reports_other_with_no_gh_run(
    monkeypatch: pytest.MonkeyPatch, accounts_clock: list[float], tmp_path: Path
) -> None:
    del accounts_clock
    monkeypatch.setenv("GH_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("GH_HOST", raising=False)
    gh = _PrReadGh((0, "{}", ""))
    info = _read_pr_info(monkeypatch, gh, host="unknown.example.com")

    assert (info["pr_read"], info["pr_read_reason"]) == ("failed", "other")
    assert gh.calls == []


# GitHub's error text can name an API host, the owner's SSO request, the host's address,
# the token's scopes, or a credential. None of it may reach the payload.
_LEAKING_STDERR = {
    "HTTP 404: Not Found "
    "(https://api.ghe.example.com/api/v3/repos/acme/app/pulls/7?per_page=99)": (
        "ghe.example.com",
        "per_page",
    ),
    "GraphQL: Resource protected by organization SAML enforcement. Visit "
    "https://github.com/orgs/acme/sso?authorization_request=REQ1234567890 to grant access.": (
        "authorization_request",
        "REQ1234567890",
        "acme",
    ),
    "GraphQL: Although you appear to have the correct authorization credentials, the `acme` "
    "organization has an IP allow list enabled, and your IP address (203.0.113.7) is not "
    "permitted to access this resource.": ("203.0.113.7", "acme"),
    "GraphQL: Your token has not been granted the required scopes to execute this query. The "
    "'login' field requires one of the following scopes: ['read:org'], but your token has only "
    "been granted the: ['gist', 'workflow'] scopes.": ("read:org", "gist", "workflow"),
    "HTTP 401: Bad credentials (https://api.github.com/graphql)\n"
    "token 0123456789abcdef0123456789abcdef01234567": ("0123456789abcdef",),
    "HTTP 403: Forbidden\nAuthorization: Basic ZXhhbXBsZTpleGFtcGxl": ("ZXhhbXBsZTpleGFtcGxl",),
    'Post "https://api.github.com/graphql?access_token=example-secret-value": '
    "dial tcp: i/o timeout": (
        "access_token",
        "example-secret-value",
    ),
}


@pytest.mark.parametrize("stderr", list(_LEAKING_STDERR))
def test_a_failed_pr_read_puts_none_of_ghs_text_on_the_wire(
    monkeypatch: pytest.MonkeyPatch, accounts_clock: list[float], stderr: str
) -> None:
    del accounts_clock
    info = _read_pr_info(monkeypatch, _PrReadGh((1, "", stderr)))
    payload = json.dumps(info)

    for leaked in _LEAKING_STDERR[stderr]:
        assert leaked not in payload
    assert info["pr_read_reason"] in (
        github_resource.PR_READ_NO_ANSWER_REASONS | github_resource.PR_READ_FAILED_REASONS
    )
