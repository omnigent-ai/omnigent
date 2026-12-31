"""The GitHub host gate: no ``gh`` process, and no token, for a pull request host nobody set up.

A session links pull requests it sees in an agent's ``gh`` output, so a pull request URL can
name any host. With an enterprise token in the environment, ``gh`` treats every host but
github.com as signed in, so any ``gh`` call naming that host would send the token there.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

import omnigent.git_providers.github as github_provider
from omnigent.runner import (
    github_lifecycle,
    github_merge_queue,
    github_pending_reviews,
    github_review_threads,
    github_reviews,
    github_stack,
)
from omnigent.runner import github_resource as github
from omnigent.runner.git_providers import ReviewerRef
from omnigent.runner.git_providers.github import PULL_REQUESTS
from omnigent.runner.session_prs import PullRequestRef
from tests.runner.helpers import gh_argument_hosts

UNKNOWN_HOST = "pr-host.example"
KNOWN_HOST = "ghe.example"
HEAD = "a" * 40
BASE = "b" * 40
ENVIRONMENT_TOKEN = "dummy-environment-token"


@dataclass
class GhStarts:
    """Every process the PR panel started, with a fake ``gh`` that accepts any host.

    The fake answers like a ``gh`` whose ``auth status -h`` accepts an environment
    enterprise token for any host, the setup in which the old check sent that token.
    """

    argvs: list[list[str]] = field(default_factory=list)
    answers: dict[tuple[str, ...], str] = field(default_factory=dict)

    def gh(self) -> list[list[str]]:
        return [argv[1:] for argv in self.argvs if argv[0] == "gh"]

    def naming(self, host: str) -> list[list[str]]:
        return [argv for argv in self.gh() if host in gh_argument_hosts(argv)]

    def reads(self, host: str) -> list[list[str]]:
        """The calls naming *host* that talk to GitHub, leaving out local ``auth`` lookups."""
        return [argv for argv in self.naming(host) if argv[0] != "auth"]


@pytest.fixture
def gh_starts(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[GhStarts]:
    """Record each process start, with an empty gh config dir and no ambient GitHub setup."""
    for name in (
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "GH_ENTERPRISE_TOKEN",
        "GITHUB_ENTERPRISE_TOKEN",
        "GH_HOST",
        "GH_REPO",
        "OMNIGENT_GIT_PROVIDER_GITHUB_HOSTS",
        "XDG_CONFIG_HOME",
    ):
        monkeypatch.delenv(name, raising=False)
    config_dir = tmp_path / "gh-config"
    config_dir.mkdir()
    monkeypatch.setenv("GH_CONFIG_DIR", str(config_dir))
    # The test host may lack a gh CLI; the PR info read checks PATH for one before it runs gh.
    gh_bin = tmp_path / "gh-bin"
    gh_bin.mkdir()
    (gh_bin / "gh").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    (gh_bin / "gh").chmod(0o755)
    monkeypatch.setenv("PATH", str(gh_bin), prepend=":")
    monkeypatch.setattr(github_provider, "_hosts_cache", None)
    monkeypatch.setattr(github, "_in_sandbox", lambda: False)
    monkeypatch.setattr(github._config, "github_account_preference", lambda _key: None)
    starts = GhStarts()

    def run(
        argv: list[str], *, cwd: str, timeout: float, env: dict[str, str] | None = None
    ) -> tuple[int | None, str, str]:
        del cwd, timeout, env
        starts.argvs.append(list(argv))
        if argv[0] != "gh":
            return 1, "", "not a git repository"
        args = argv[1:]
        for prefix, answer in starts.answers.items():
            if tuple(args[: len(prefix)]) == prefix:
                return 0, answer, ""
        if args[:3] == ["auth", "status", "--json"]:
            return 0, json.dumps({"hosts": {}}), ""
        if args[:2] in (["auth", "status"], ["auth", "token"]):
            return 0, f"{ENVIRONMENT_TOKEN}\n", ""
        return 0, "{}", ""

    monkeypatch.setattr(github, "_run", run)
    yield starts
    github_pending_reviews.forget_pending_review(PullRequestRef.from_url(_pr_url(UNKNOWN_HOST)))


def _pr_url(host: str) -> str:
    return f"https://{host}/acme/widgets/pull/17"


Entry = Callable[[str, PullRequestRef], Any]

# Every way the PR panel, its actions and the PR list reach a pull request's host.
ENTRY_POINTS: dict[str, Entry] = {
    "title refresh": lambda root, ref: github._pr_title_before(root, ref, time.monotonic() + 5),
    "status refresh": lambda root, ref: github._pr_status_before(root, ref, time.monotonic() + 5),
    "verify access": PULL_REQUESTS.verify_accessible,
    "pull request info": PULL_REQUESTS.reference_info,
    "changed files": github._pr_changed_files,
    "patch": github._pr_patch,
    "file diff": lambda root, ref: github._pr_file_diff(
        root, ref, "a.txt", base="main", previous_path=None, head_sha=HEAD, base_sha=BASE
    ),
    "commits": lambda root, ref: github._pr_commits(root, ref, head_sha=HEAD),
    "labels": lambda root, ref: github._repo_labels(root, ref),
    "label edit": lambda root, ref: github._edit_labels(root, ref, add=["bug"], remove=[]),
    "reviewer candidates": github._review_candidates,
    "reviewer edit": lambda root, ref: github._edit_reviewers(
        root, ref, add=[ReviewerRef(login="octocat", kind="user")], remove=[]
    ),
    "details edit": lambda root, ref: github._edit_details(root, ref, title="New", body=None),
    "comment": lambda root, ref: github._create_comment(root, ref, body="Hello"),
    "merge options": github._merge_options,
    "merge": lambda root, ref: github._merge_pr(
        root, ref, merge_method="squash", expected_head=HEAD
    ),
    "auto-merge off": github._disable_auto_merge,
    "upload": lambda root, ref: github._upload_attachment(
        root, ref, name="shot.png", content_type="image/png", content=b"png"
    ),
    "review action": lambda root, ref: github_reviews.submit_review(
        root, ref, event="COMMENT", body="Looks good", commit_oid=HEAD
    ),
    "pending review": github_reviews.get_pending_review,
    "own pending review": github_pending_reviews.own_pending_review,
    "close": lambda root, ref: github_lifecycle.set_state(root, ref, state="closed"),
    "mark draft": lambda root, ref: github_lifecycle.set_draft(root, ref, draft=True),
    "stack": github_stack.pull_request_stack,
    "review threads": github_review_threads.read_threads,
    "merge queue": github_merge_queue.get_merge_queue,
    "enqueue": lambda root, ref: github_merge_queue.enqueue(root, ref, expected_head_oid=HEAD),
}


def _call(entry: Entry, root: str, reference: PullRequestRef) -> BaseException | None:
    try:
        entry(root, reference)
    except Exception as error:
        return error
    return None


@pytest.mark.parametrize("preference", [None, "alice"], ids=["active-account", "chosen-account"])
@pytest.mark.parametrize(
    "environment",
    [
        {"GH_ENTERPRISE_TOKEN": ENVIRONMENT_TOKEN},
        {"GITHUB_ENTERPRISE_TOKEN": ENVIRONMENT_TOKEN},
        {"GH_HOST": "github.com", "GH_ENTERPRISE_TOKEN": ENVIRONMENT_TOKEN},
    ],
    ids=["gh-enterprise-token", "github-enterprise-token", "gh-host-github-com"],
)
@pytest.mark.parametrize("entry", list(ENTRY_POINTS))
def test_an_unknown_pull_request_host_starts_no_gh_process(
    monkeypatch: pytest.MonkeyPatch,
    gh_starts: GhStarts,
    tmp_path: Path,
    entry: str,
    environment: dict[str, str],
    preference: str | None,
) -> None:
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    # A chosen account makes the PR's reads look up that account's token for the PR's host.
    monkeypatch.setattr(github._config, "github_account_preference", lambda _key: preference)
    reference = PullRequestRef.from_url(_pr_url(UNKNOWN_HOST))

    error = _call(ENTRY_POINTS[entry], str(tmp_path), reference)

    assert gh_starts.gh() == []
    if error is not None and "isn't set up for GitHub" in str(error):
        assert str(error) == github.unknown_github_host_message(UNKNOWN_HOST)


@pytest.mark.parametrize(
    "entry",
    ["labels", "label edit", "reviewer edit", "merge", "upload", "review action", "close"],
)
def test_an_unknown_host_is_refused_with_a_message_that_names_no_command(
    monkeypatch: pytest.MonkeyPatch, gh_starts: GhStarts, tmp_path: Path, entry: str
) -> None:
    monkeypatch.setenv("GH_ENTERPRISE_TOKEN", ENVIRONMENT_TOKEN)
    reference = PullRequestRef.from_url(_pr_url(UNKNOWN_HOST))

    error = _call(ENTRY_POINTS[entry], str(tmp_path), reference)

    assert error is not None
    assert str(error) == github.unknown_github_host_message(UNKNOWN_HOST)
    assert "gh auth" not in str(error)
    assert gh_starts.gh() == []


@pytest.mark.parametrize(
    ("argv", "hosts"),
    [
        (["api", "--hostname", "GHE.example", "repos/o/r"], {"ghe.example"}),
        (["auth", "token", "-h", "ghe.example"], {"ghe.example"}),
        (["pr", "view", "7", "-R", "ghe.example/o/r"], {"ghe.example"}),
        (["api", "-X", "POST", "https://ghe.example/api/uploads?x=1"], {"ghe.example"}),
        # A host that only contains the one asked about is another host.
        (
            ["pr", "view", "7", "-R", "ghe.example.pr-host.example/o/r"],
            {"ghe.example.pr-host.example"},
        ),
        (["api", "repos/o/r/pulls/7"], set()),
    ],
)
def test_the_host_matcher_compares_whole_hosts(argv: list[str], hosts: set[str]) -> None:
    assert gh_argument_hosts(argv) == hosts


def _known_by(how: str, monkeypatch: pytest.MonkeyPatch) -> None:
    if how == "gh-host":
        monkeypatch.setenv("GH_HOST", KNOWN_HOST)
    elif how == "configured":
        monkeypatch.setenv("OMNIGENT_GIT_PROVIDER_GITHUB_HOSTS", KNOWN_HOST)
    else:
        hosts_file = Path(github_provider.gh_config_dir()) / "hosts.yml"
        hosts_file.write_text(f"{KNOWN_HOST}:\n    user: alice\n", encoding="utf-8")


@pytest.mark.parametrize("how", ["gh-host", "configured", "hosts-file"])
@pytest.mark.parametrize("entry", list(ENTRY_POINTS))
def test_a_known_enterprise_host_is_read_without_a_sign_in_check(
    monkeypatch: pytest.MonkeyPatch, gh_starts: GhStarts, tmp_path: Path, entry: str, how: str
) -> None:
    monkeypatch.setenv("GH_ENTERPRISE_TOKEN", ENVIRONMENT_TOKEN)
    _known_by(how, monkeypatch)
    reference = PullRequestRef.from_url(_pr_url(KNOWN_HOST))

    error = _call(ENTRY_POINTS[entry], str(tmp_path), reference)

    assert error is None or "isn't set up for GitHub" not in str(error)
    assert gh_starts.reads(KNOWN_HOST)
    assert not [argv for argv in gh_starts.gh() if argv[:3] == ["auth", "status", "-h"]]


@pytest.mark.parametrize("ambient", [None, "dummy-github-token"], ids=["no-token", "gh-token"])
@pytest.mark.parametrize("entry", list(ENTRY_POINTS))
def test_github_com_is_read_as_before(
    monkeypatch: pytest.MonkeyPatch,
    gh_starts: GhStarts,
    tmp_path: Path,
    entry: str,
    ambient: str | None,
) -> None:
    if ambient:
        monkeypatch.setenv("GH_TOKEN", ambient)
    reference = PullRequestRef.from_url(_pr_url("github.com"))

    error = _call(ENTRY_POINTS[entry], str(tmp_path), reference)

    assert error is None or "isn't set up for GitHub" not in str(error)
    assert gh_starts.reads("github.com")


def test_a_mixed_case_pull_request_host_matches_its_lowercase_setting(
    monkeypatch: pytest.MonkeyPatch, gh_starts: GhStarts, tmp_path: Path
) -> None:
    monkeypatch.setenv("GH_HOST", KNOWN_HOST)
    reference = PullRequestRef.from_url("https://GHE.Example/acme/widgets/pull/17")

    github._repo_labels(str(tmp_path), reference)

    assert gh_starts.naming(KNOWN_HOST) == gh_starts.gh() != []
    assert not [arg for argv in gh_starts.gh() for arg in argv if arg.startswith("GHE.Example")]


def test_the_upload_posts_to_the_known_hosts_own_attachments_url(
    monkeypatch: pytest.MonkeyPatch, gh_starts: GhStarts, tmp_path: Path
) -> None:
    monkeypatch.setenv("GH_HOST", KNOWN_HOST)
    gh_starts.answers[("api", "--hostname", KNOWN_HOST, "repos/acme/widgets")] = "12345\n"
    reference = PullRequestRef.from_url(_pr_url(KNOWN_HOST))

    _call(ENTRY_POINTS["upload"], str(tmp_path), reference)

    posts = [argv for argv in gh_starts.gh() if argv[:3] == ["api", "-X", "POST"]]
    assert len(posts) == 1
    assert posts[0][3].startswith(github._attachments_endpoint(KNOWN_HOST) + "?")
    assert github._attachments_endpoint(KNOWN_HOST).startswith(f"https://{KNOWN_HOST}/")


@pytest.mark.parametrize("token_lookup", ["active", "chosen"])
def test_token_lookups_refuse_an_unknown_host_without_starting_gh(
    monkeypatch: pytest.MonkeyPatch, gh_starts: GhStarts, tmp_path: Path, token_lookup: str
) -> None:
    monkeypatch.setenv("GH_ENTERPRISE_TOKEN", ENVIRONMENT_TOKEN)
    root = str(tmp_path)

    def lookup(host: str) -> str | None:
        if token_lookup == "active":
            return github._gh_active_token(root, host)
        return github._gh_auth_token(root, "alice", host)

    assert lookup(UNKNOWN_HOST) is None
    assert gh_starts.gh() == []

    monkeypatch.setenv("GH_HOST", KNOWN_HOST)
    assert lookup(KNOWN_HOST) == ENVIRONMENT_TOKEN
    assert gh_starts.naming(KNOWN_HOST)


@pytest.mark.parametrize(
    "host",
    [
        "github.com.pr-host.example",
        "api.github.com",
        "x.github.com",
        "ghe.example.pr-host.example",
        "api.ghe.example",
        "a.tenant.ghe.com",
        "xn--ghe-example-9db.example",
    ],
)
def test_lookalike_hosts_are_unknown(
    monkeypatch: pytest.MonkeyPatch, gh_starts: GhStarts, tmp_path: Path, host: str
) -> None:
    monkeypatch.setenv("GH_ENTERPRISE_TOKEN", ENVIRONMENT_TOKEN)
    monkeypatch.setenv("GH_HOST", KNOWN_HOST)
    monkeypatch.setenv("OMNIGENT_GIT_PROVIDER_GITHUB_HOSTS", "tenant.ghe.com")
    (Path(github_provider.gh_config_dir()) / "hosts.yml").write_text(
        "github.com:\n    user: alice\nghe.example:\n    user: alice\n", encoding="utf-8"
    )
    reference = PullRequestRef.from_url(_pr_url(host))

    assert not github._known_github_host(reference.host)
    with pytest.raises(ValueError, match="isn't set up for GitHub"):
        github._repo_labels(str(tmp_path), reference)
    assert gh_starts.gh() == []


@pytest.mark.parametrize(
    "url",
    [
        "https://ghe.example./acme/widgets/pull/17",
        "https://ghe.example:8443/acme/widgets/pull/17",
        "https://user:secret@ghe.example/acme/widgets/pull/17",
        "https://ghe.example@pr-host.example/acme/widgets/pull/17",
        "https://ghé.example/acme/widgets/pull/17",
        "https://192.0.2.1/acme/widgets/pull/17",
        "https://[2001:db8::1]/acme/widgets/pull/17",
        "http://ghe.example/acme/widgets/pull/17",
    ],
)
def test_pull_request_urls_that_hide_or_disguise_their_host_never_parse(url: str) -> None:
    with pytest.raises(ValueError):
        PullRequestRef.from_url(url)


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("GH_HOST", "ghe.example."),
        ("GH_HOST", "ghe.example:8443"),
        ("GH_HOST", "ghé.example"),
        ("OMNIGENT_GIT_PROVIDER_GITHUB_HOSTS", "ghe.example."),
        ("OMNIGENT_GIT_PROVIDER_GITHUB_HOSTS", "ghe.example:8443"),
        ("hosts.yml", "ghe.example."),
        ("hosts.yml", "ghe.example:8443"),
        ("hosts.yml", "[2001:db8::1]"),
    ],
)
def test_a_setting_in_another_form_never_admits_the_canonical_host(
    monkeypatch: pytest.MonkeyPatch, gh_starts: GhStarts, tmp_path: Path, setting: str, value: str
) -> None:
    monkeypatch.setenv("GH_ENTERPRISE_TOKEN", ENVIRONMENT_TOKEN)
    if setting == "hosts.yml":
        (Path(github_provider.gh_config_dir()) / "hosts.yml").write_text(
            f"{value}:\n    user: alice\n", encoding="utf-8"
        )
    else:
        monkeypatch.setenv(setting, value)
    reference = PullRequestRef.from_url(_pr_url(KNOWN_HOST))

    with pytest.raises(ValueError, match="isn't set up for GitHub"):
        github._repo_labels(str(tmp_path), reference)
    assert gh_starts.gh() == []


def test_a_pr_linked_from_an_agents_gh_host_command_is_still_refused(
    monkeypatch: pytest.MonkeyPatch, gh_starts: GhStarts, tmp_path: Path
) -> None:
    """An agent's ``GH_HOST=<host> gh pr view`` names the host only for its own command."""
    monkeypatch.setenv("GH_ENTERPRISE_TOKEN", ENVIRONMENT_TOKEN)
    reference = PullRequestRef.from_url(_pr_url(UNKNOWN_HOST))

    title, _timed_out = github._pr_title_before(str(tmp_path), reference, time.monotonic() + 5)

    assert title is None
    assert gh_starts.gh() == []


# ── A host named in gh's answer ──────────────────────────────────────────────


def _pr_view_answer(url: str) -> str:
    return json.dumps({"url": url, "comments": [{"body": "x"}] * 100})


def _conversation_reads(starts: GhStarts) -> list[list[str]]:
    return [argv for argv in starts.gh() if argv[:1] == ["api"] and "graphql" in argv]


def test_a_conversation_refresh_never_follows_gh_to_another_host(
    monkeypatch: pytest.MonkeyPatch, gh_starts: GhStarts, tmp_path: Path
) -> None:
    monkeypatch.setenv("OMNIGENT_GIT_PROVIDER_GITHUB_HOSTS", "ghe-a.example,ghe-b.example")
    monkeypatch.setattr(github._config, "github_account_preference", lambda _key: "alice")
    gh_starts.answers[("pr", "view")] = _pr_view_answer(_pr_url("ghe-b.example"))
    reference = PullRequestRef.from_url(_pr_url("ghe-a.example"))

    data = github._pr_json(str(tmp_path), reference, "url,comments")

    assert data is not None
    assert len(data["comments"]) == 100
    assert gh_starts.naming("ghe-b.example") == []
    assert _conversation_reads(gh_starts) == []


def test_a_workspace_conversation_refresh_keeps_a_chosen_github_com_token_on_github_com(
    monkeypatch: pytest.MonkeyPatch, gh_starts: GhStarts, tmp_path: Path
) -> None:
    monkeypatch.setenv("GH_HOST", KNOWN_HOST)
    gh_starts.answers[("pr", "view")] = _pr_view_answer(_pr_url(KNOWN_HOST))

    github._gh_pr_view([], "url,comments", cwd=str(tmp_path), token="chosen-github-com-token")
    assert _conversation_reads(gh_starts) == []

    github._gh_pr_view([], "url,comments", cwd=str(tmp_path), token=None)
    assert [argv[:3] for argv in _conversation_reads(gh_starts)] == [
        ["api", "--hostname", KNOWN_HOST]
    ]


def test_a_conversation_refresh_on_the_requested_host_still_runs(
    monkeypatch: pytest.MonkeyPatch, gh_starts: GhStarts, tmp_path: Path
) -> None:
    monkeypatch.setenv("GH_HOST", KNOWN_HOST)
    gh_starts.answers[("pr", "view")] = _pr_view_answer(_pr_url(KNOWN_HOST))
    reference = PullRequestRef.from_url(_pr_url(KNOWN_HOST))

    github._pr_json(str(tmp_path), reference, "url,comments")

    assert [argv[:3] for argv in _conversation_reads(gh_starts)] == [
        ["api", "--hostname", KNOWN_HOST]
    ]
