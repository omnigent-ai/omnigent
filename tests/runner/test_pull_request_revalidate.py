"""Revalidating the web's kept pull request metadata: a conditional pulls/<n> read, and CI
read with GraphQL where it may have changed.

Only the ``gh`` process is faked: it answers as GitHub's REST API would, with ``304`` for an
``If-None-Match`` that matches, and GraphQL from a table. No call reaches GitHub.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from omnigent.api.workspace.v1alpha1 import workspace_pb2 as pb
from omnigent.runner import github_lookup
from omnigent.runner import github_resource as github
from omnigent.runner import pull_request_metadata as metadata
from omnigent.runner import pull_request_revalidate as revalidate
from omnigent.runner.pull_request_errors import PullRequestError

PR = "https://github.com/example-org/example-repo/pull/7"
OTHER_PR = "https://github.com/example-org/other-repo/pull/8"
REPO = "repos/example-org/example-repo"
HEAD = "a" * 40
NEW_HEAD = "b" * 40
BASE = "c" * 40
ACTIVE_TOKEN = "gho_example_active_token_value"
SAVED_TOKEN = "gho_example_saved_token_value"
LOGINS = {ACTIVE_TOKEN: "active-user", SAVED_TOKEN: "saved-user"}


def pull_endpoint(repo: str = REPO, number: int = 7) -> str:
    return f"{repo}/pulls/{number}"


def pull_body(head: str = HEAD, *, url: str = PR, number: int = 7) -> dict[str, Any]:
    return {
        "number": number,
        "state": "open",
        "merged": False,
        "draft": False,
        "title": "Make it faster",
        "updated_at": "2026-01-01T00:00:00Z",
        "additions": 10,
        "deletions": 2,
        "changed_files": 3,
        "html_url": url,
        "user": {"login": "author-user"},
        "head": {"sha": head},
        "base": {"sha": BASE, "ref": "main"},
        "labels": [{"name": "bug", "color": "d73a4a"}],
        "requested_reviewers": [{"login": "reviewer-user"}],
        "requested_teams": [{"slug": "core"}],
    }


class FakeGitHub:
    """GitHub's REST API by endpoint, and GraphQL CI by pull request URL, behind ``gh``."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.resources: dict[str, tuple[int, Any, dict[str, str]]] = {}
        self.etags: dict[str, str] = {}
        self.graphql: dict[str, tuple[str | None, str]] = {}
        # What gh says for a REST endpoint instead of an HTTP answer, as a local wrapper may.
        self.raw: dict[str, tuple[int | None, str, str]] = {}
        # What gh says for every GraphQL query instead, as a rate-limited account's does.
        self.graphql_limit: tuple[int, str, str] | None = None
        self.calls: list[tuple[list[str], str | None]] = []
        self.puts = 0
        self.delay = 0.0
        self.running = 0
        self.most_running = 0
        self._lock = threading.Lock()

        def fake_run(
            argv: list[str], *, cwd: str, timeout: float, env: dict[str, str] | None = None
        ) -> tuple[int | None, str, str]:
            token = (env or {}).get("GH_TOKEN")
            with self._lock:
                self.calls.append((argv[1:], token))
                self.running += 1
                self.most_running = max(self.most_running, self.running)
            try:
                if self.delay:
                    time.sleep(self.delay)
                return self._answer(argv[1:], token)
            finally:
                with self._lock:
                    self.running -= 1

        monkeypatch.setattr(github, "_run", fake_run)

    def put(
        self,
        endpoint: str,
        body: Any,
        *,
        code: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.resources[endpoint] = (code, body, headers or {})
        self.puts += 1
        self.etags[endpoint] = f'W/"{endpoint}-{self.puts}"'

    def requests(self) -> list[tuple[str, str | None]]:
        """Each REST request, with the ETag it sent."""
        sent = []
        for argv, _token in self.calls:
            if "--include" not in argv:
                continue
            endpoint = next(word for word in argv if word.startswith("repos/"))
            header = next((argv[i + 1] for i, word in enumerate(argv) if word == "-H"), None)
            sent.append((endpoint, header.removeprefix("If-None-Match: ") if header else None))
        return sent

    def graphql_calls(self) -> int:
        return sum(1 for argv, _ in self.calls if "graphql" in argv)

    def _answer(self, args: list[str], token: str | None) -> tuple[int | None, str, str]:
        if args[:3] == ["auth", "token", "--user"]:
            return 0, f"{SAVED_TOKEN}\n", ""
        if args[:2] == ["auth", "token"]:
            return 0, f"{ACTIVE_TOKEN}\n", ""
        if args[:2] == ["api", "--hostname"] and args[3] == "user":
            return 0, f"{LOGINS[token or '']}\n", ""
        if "graphql" in args:
            return self._graphql(args)
        assert "--include" in args, args
        endpoint = next(word for word in args if word.startswith("repos/"))
        if endpoint in self.raw:
            return self.raw[endpoint]
        code, body, headers = self.resources.get(endpoint, (404, {"message": "Not Found"}, {}))
        etag = self.etags.get(endpoint)
        sent = next((args[i + 1] for i, word in enumerate(args) if word == "-H"), "")
        lines = [f"{name}: {value}" for name, value in headers.items()]
        if code == 200 and etag and sent == f"If-None-Match: {etag}":
            return (
                1,
                "HTTP/2.0 304 Not Modified\r\n"
                + "".join(f"{line}\r\n" for line in lines)
                + "\r\n",
                "",
            )
        if code == 200 and etag:
            lines.append(f"ETag: {etag}")
        head = f"HTTP/2.0 {code} X\r\n" + "".join(f"{line}\r\n" for line in lines)
        return (0 if code == 200 else 1), f"{head}\r\n{json.dumps(body)}", ""

    def _graphql(self, args: list[str]) -> tuple[int | None, str, str]:
        with open(args[args.index("--input") + 1], encoding="utf-8") as payload:
            sent = json.load(payload)
        variables = sent["variables"]
        if self.graphql_limit is not None:
            return self.graphql_limit
        data: dict[str, Any] = {}
        index = 0
        while f"o{index}" in variables:
            url = (
                f"https://github.com/{variables[f'o{index}']}/{variables[f'n{index}']}"
                f"/pull/{variables[f'k{index}']}"
            )
            if url in self.graphql:
                state, oid = self.graphql[url]
                rollup = {"state": state} if state else None
                commit = {"oid": oid, "statusCheckRollup": rollup}
                data[f"p{index}"] = {"pullRequest": {"commits": {"nodes": [{"commit": commit}]}}}
            index += 1
        return 0, json.dumps({"data": data}), ""


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    monkeypatch.setenv("GH_CONFIG_DIR", str(tmp_path / "gh"))
    for name in ("GH_HOST", "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(github, "_in_sandbox", lambda: False)
    monkeypatch.setattr(github._config, "github_account_preference", lambda _key: None)
    monkeypatch.setattr(github._config, "github_pull_request_metadata_limits", dict)
    metadata.reset_for_tests(token_user_flag=True)
    metadata.set_host_id("host-1")
    revalidate.reset_for_tests()
    yield
    revalidate.reset_for_tests()
    metadata.reset_for_tests()
    metadata.set_host_id(None)


@pytest.fixture
def gh(monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    fake = FakeGitHub(monkeypatch)
    fake.put(pull_endpoint(), pull_body())
    return fake


def known(gh: FakeGitHub, **fields: Any) -> pb.PullRequestValidators:
    """The validators the web would hold after reading PR in full."""
    values: dict[str, Any] = {
        "pull": gh.etags[pull_endpoint()],
        "head_sha": HEAD,
        "base_ref": "main",
    }
    return pb.PullRequestValidators(**(values | fields))


def ask(
    root: Path,
    validators: dict[str, pb.PullRequestValidators] | None = None,
    urls: list[str] | None = None,
) -> dict[str, Any]:
    request = pb.GetPullRequestListStatsRequest(
        pr_urls=urls or [PR],
        pull_request_metadata_sdk=True,
        revalidate=True,
        validators=validators or {},
    )

    def today() -> dict[str, Any]:
        raise AssertionError("a revalidation never runs the list query")

    return metadata.run_marked("GetPullRequestListStats", str(root), request, today)


def row(answer: dict[str, Any], url: str = PR) -> dict[str, Any]:
    return next(item for item in answer["data"] if item["url"] == url)


def test_a_304_answers_unchanged_and_reads_nothing_else(tmp_path: Path, gh: FakeGitHub) -> None:
    validators = known(gh)

    answer = ask(tmp_path, {PR: validators})

    item = row(answer)
    assert item == {
        "url": PR,
        "login": "active-user",
        "account": "active",
        "status": "found",
        "pull": {"read_at": item["pull"]["read_at"], "unchanged": True},
    }
    assert gh.requests() == [(pull_endpoint(), validators.pull)]
    assert gh.graphql_calls() == 0
    assert answer[metadata.STAMP_KEY]["host_id"] == "host-1"


def test_a_200_carries_the_pulls_fields_and_its_new_etag(tmp_path: Path, gh: FakeGitHub) -> None:
    validators = known(gh)
    gh.put(pull_endpoint(), pull_body() | {"title": "Renamed", "draft": True})

    item = row(ask(tmp_path, {PR: validators}))

    pull = item["pull"]
    assert pull["etag"] == gh.etags[pull_endpoint()] != validators.pull
    assert pull["fields"] == {
        "url": PR,
        "title": "Renamed",
        "state": "OPEN",
        "is_draft": True,
        "author": "author-user",
        "additions": 10,
        "deletions": 2,
        "changed_files": 3,
        "updated_at": "2026-01-01T00:00:00Z",
        "head_sha": HEAD,
        "base_sha": BASE,
        "base_ref": "main",
        "labels": [{"name": "bug", "color": "d73a4a"}],
        "labels_truncated": False,
        "requested_reviewers": ["reviewer-user"],
        "requested_teams": ["example-org/core"],
        "reviewers_truncated": False,
    }
    # Same head and base, and CI wasn't asked for: only pulls/<n> was read.
    assert "ci" not in item
    assert [endpoint for endpoint, _ in gh.requests()] == [pull_endpoint()]
    assert gh.graphql_calls() == 0


def test_a_merged_pull_request_reads_as_merged(tmp_path: Path, gh: FakeGitHub) -> None:
    gh.put(pull_endpoint(), pull_body() | {"state": "closed", "merged": True})

    assert row(ask(tmp_path))["pull"]["fields"]["state"] == "MERGED"


def test_a_moved_head_reads_its_ci_with_graphql(tmp_path: Path, gh: FakeGitHub) -> None:
    validators = known(gh)
    gh.put(pull_endpoint(), pull_body(NEW_HEAD))
    gh.graphql[PR] = ("PENDING", NEW_HEAD)

    item = row(ask(tmp_path, {PR: validators}))

    ci = item["ci"]
    assert ci == {
        "head_sha": NEW_HEAD,
        "reason": "head_changed",
        "read_at": ci["read_at"],
        "state": "pending",
    }
    # Taken after the pull's, which named the head it's for.
    assert item["pull"]["read_at"] < ci["read_at"]
    assert [endpoint for endpoint, _ in gh.requests()] == [pull_endpoint()]
    assert gh.graphql_calls() == 1


def test_a_retarget_reads_ci_again_on_the_same_head(tmp_path: Path, gh: FakeGitHub) -> None:
    validators = known(gh)
    gh.put(pull_endpoint(), pull_body() | {"base": {"sha": BASE, "ref": "release"}})
    gh.graphql[PR] = ("PENDING", HEAD)

    retargeted = row(ask(tmp_path, {PR: validators}))

    assert retargeted["pull"]["fields"]["base_ref"] == "release"
    assert retargeted["ci"]["reason"] == "base_changed"
    assert retargeted["ci"]["state"] == "pending"

    # The web records the new base and ETag. The next probe's pull answers 304, so CI is read
    # only when the web asks, and is GraphQL's whichever branch's checks it requires.
    after = known(gh, base_ref="release")
    assert "ci" not in row(ask(tmp_path, {PR: after}))
    gh.graphql[PR] = ("FAILURE", HEAD)
    asked = row(ask(tmp_path, {PR: known(gh, base_ref="release", read_ci=True)}))
    assert asked["pull"]["unchanged"] is True
    assert (asked["ci"]["reason"], asked["ci"]["state"]) == ("asked", "failing")
    assert gh.graphql_calls() == 2


def test_the_web_asking_reads_ci_behind_a_304(tmp_path: Path, gh: FakeGitHub) -> None:
    gh.graphql[PR] = ("SUCCESS", HEAD)

    item = row(ask(tmp_path, {PR: known(gh, read_ci=True)}))

    assert item["pull"]["unchanged"] is True
    assert item["ci"] == {
        "head_sha": HEAD,
        "reason": "asked",
        "read_at": item["ci"]["read_at"],
        "state": "passing",
    }

    # Asked with an ETag but no head, a 304 couldn't say which head CI is for: the pull is
    # read in full, and CI is read for the head it names.
    headless = row(ask(tmp_path, {PR: known(gh, head_sha="", read_ci=True)}))

    assert "fields" in headless["pull"]
    assert (headless["ci"]["head_sha"], headless["ci"]["state"]) == (HEAD, "passing")
    assert gh.requests()[-1] == (pull_endpoint(), None)


def test_a_graphql_answer_for_another_head_is_failed_never_taken(
    tmp_path: Path, gh: FakeGitHub
) -> None:
    gh.graphql[PR] = ("SUCCESS", NEW_HEAD)

    ci = row(ask(tmp_path, {PR: known(gh, read_ci=True)}))["ci"]

    assert ci == {"head_sha": HEAD, "reason": "asked", "failed": True}


def test_ci_reads_are_one_query_per_account(tmp_path: Path, gh: FakeGitHub) -> None:
    other_repo = "repos/example-org/other-repo"
    gh.put(pull_endpoint(other_repo, 8), pull_body(url=OTHER_PR, number=8))
    gh.graphql |= {PR: ("SUCCESS", HEAD), OTHER_PR: ("PENDING", HEAD)}
    asked = pb.PullRequestValidators(head_sha=HEAD, base_ref="main", read_ci=True)

    answer = ask(tmp_path, {PR: asked, OTHER_PR: asked}, urls=[PR, OTHER_PR])

    assert row(answer)["ci"]["state"] == "passing"
    assert row(answer, OTHER_PR)["ci"]["state"] == "pending"
    assert gh.graphql_calls() == 1


def test_over_the_graphql_cap_ci_is_deferred_and_never_reads_as_unchanged(
    tmp_path: Path, gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        github._config,
        "github_pull_request_metadata_limits",
        lambda: {"graphql_queries_per_minute": 1},
    )
    gh.graphql[PR] = ("SUCCESS", HEAD)
    asked = known(gh, read_ci=True)
    assert row(ask(tmp_path, {PR: asked}))["ci"]["state"] == "passing"

    # The pull is unchanged, but the CI the web asked for is held back: it says so, with no
    # state and nothing that reads as unchanged, so the web keeps asking.
    held = row(ask(tmp_path, {PR: asked}))

    assert held["pull"]["unchanged"] is True
    assert held["ci"] == {"head_sha": HEAD, "reason": "asked", "deferred": True}
    assert gh.graphql_calls() == 1


_GRAPHQL_LIMITS = {
    "http 403": (
        1,
        '{"message": "API rate limit exceeded for user ID 1."}',
        "gh: API rate limit exceeded for user ID 1. (HTTP 403)",
    ),
    "http 429": (1, '{"message": "Too many requests"}', "gh: Too many requests (HTTP 429)"),
    "RATE_LIMITED": (
        1,
        '{"data": null, "errors": [{"type": "RATE_LIMITED", "message": "API rate limit '
        'exceeded"}]}',
        "gh: API rate limit exceeded",
    ),
}


@pytest.mark.parametrize("limit", ["pull", *_GRAPHQL_LIMITS])
def test_a_rate_limited_account_defers_its_ci_read(
    tmp_path: Path, gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch, limit: str
) -> None:
    # One request at a time, so PR's pull answers before the other's limit is hit.
    monkeypatch.setattr(
        github._config, "github_pull_request_metadata_limits", lambda: {"concurrent_requests": 1}
    )
    second = "https://github.com/example-org/example-repo/pull/8"
    gh.put(pull_endpoint(number=8), pull_body(url=second, number=8))
    if limit == "pull":
        limited = {"X-RateLimit-Remaining": "0", "X-RateLimit-Limit": "5000"}
        gh.put(
            pull_endpoint(number=8),
            {"message": "API rate limit exceeded"},
            code=403,
            headers=limited,
        )
    else:
        gh.graphql_limit = _GRAPHQL_LIMITS[limit]
    gh.graphql[PR] = ("SUCCESS", HEAD)

    answer = ask(tmp_path, {PR: known(gh, read_ci=True)}, urls=[PR, second])

    assert row(answer)["pull"]["unchanged"] is True
    assert row(answer)["ci"] == {
        "head_sha": HEAD,
        "reason": "asked",
        "deferred": True,
        "rate_limited": True,
    }
    # The web cools the login down, and no state reads as unchanged.
    assert answer["rate_limited"] is True
    assert gh.graphql_calls() == (0 if limit == "pull" else 1)


def test_a_rate_limited_graphql_answer_leaves_the_unmarked_list_stats_as_they_were(
    tmp_path: Path, gh: FakeGitHub
) -> None:
    gh.graphql_limit = _GRAPHQL_LIMITS["RATE_LIMITED"]

    with pytest.raises(PullRequestError) as raised:
        github_lookup.pull_request_list_stats(str(tmp_path), pr_urls=[PR])

    assert type(raised.value) is PullRequestError


def test_validators_sent_under_another_spelling_of_the_url_are_used(
    tmp_path: Path, gh: FakeGitHub
) -> None:
    spelled = "https://GitHub.com/example-org/example-repo/pull/7/files"

    answer = row(ask(tmp_path, {spelled: known(gh)}, urls=[spelled]))

    assert answer["pull"] == {"read_at": answer["pull"]["read_at"], "unchanged": True}
    assert gh.requests() == [(pull_endpoint(), gh.etags[pull_endpoint()])]


@pytest.mark.parametrize(
    ("code", "headers", "expected"),
    [
        (404, {}, "missing"),
        (
            403,
            {"X-GitHub-SSO": "required; url=https://github.com/orgs/example-org/sso"},
            "missing",
        ),
        (403, {}, "failed"),
        (500, {}, "failed"),
    ],
)
def test_row_status_follows_the_pull_answer(
    tmp_path: Path, gh: FakeGitHub, code: int, headers: dict[str, str], expected: str
) -> None:
    gh.put(pull_endpoint(), {"message": "no"}, code=code, headers=headers)

    item = row(ask(tmp_path, {PR: known(gh, read_ci=True)}))

    assert item["status"] == expected
    assert "pull" not in item and "ci" not in item
    assert gh.graphql_calls() == 0


def test_a_saved_account_reads_only_its_own_repository(
    tmp_path: Path, gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    saved = {"github.com/example-org/example-repo": "saved-user"}
    monkeypatch.setattr(github._config, "github_account_preference", saved.get)
    gh.put(pull_endpoint("repos/example-org/other-repo", 8), pull_body(url=OTHER_PR, number=8))

    answer = ask(tmp_path, urls=[PR, OTHER_PR])

    assert (row(answer)["login"], row(answer)["account"]) == ("saved-user", "saved")
    assert (row(answer, OTHER_PR)["login"], row(answer, OTHER_PR)["account"]) == (
        "active-user",
        "active",
    )
    tokens = {
        next(word for word in argv if word.startswith("repos/")): token
        for argv, token in gh.calls
        if "--include" in argv
    }
    assert tokens[pull_endpoint()] == SAVED_TOKEN
    assert tokens[pull_endpoint("repos/example-org/other-repo", 8)] == ACTIVE_TOKEN
    # One token lookup per account, not per pull request.
    assert sum(1 for argv, _ in gh.calls if argv[:2] == ["auth", "token"]) == 2


def test_the_host_wide_gh_process_cap_holds_across_accounts(
    tmp_path: Path, gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        github._config, "github_pull_request_metadata_limits", lambda: {"gh_processes": 2}
    )
    urls = [f"https://github.com/example-org/example-repo/pull/{number}" for number in range(1, 9)]
    for number in range(1, 9):
        gh.put(pull_endpoint(number=number), pull_body(number=number, url=urls[number - 1]))
    gh.delay = 0.05

    answer = ask(tmp_path, urls=urls)

    assert all(item["status"] == "found" for item in answer["data"])
    assert gh.most_running <= 2


def test_account_lookups_take_the_host_wide_gh_process_cap_too(
    tmp_path: Path, gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Calls resolving different accounts at once still run one gh process at a time."""
    monkeypatch.setattr(
        github._config, "github_pull_request_metadata_limits", lambda: {"gh_processes": 1}
    )
    repositories = ["repo-a", "repo-b", "repo-c"]
    saved = {f"github.com/example-org/{name}": f"saved-{name}" for name in repositories}
    monkeypatch.setattr(github._config, "github_account_preference", saved.get)
    urls = {name: f"https://github.com/example-org/{name}/pull/1" for name in repositories}
    for name, url in urls.items():
        gh.put(pull_endpoint(f"repos/example-org/{name}", 1), pull_body(url=url, number=1))
    gh.delay = 0.05
    answers: dict[str, dict[str, Any]] = {}

    def call(name: str) -> None:
        answers[name] = ask(tmp_path, urls=[urls[name]])

    threads = [threading.Thread(target=call, args=(name,)) for name in repositories]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)

    lookups = [argv for argv, _ in gh.calls if argv[:3] == ["auth", "token", "--user"]]
    assert len(lookups) == 3
    assert gh.most_running == 1
    for name in repositories:
        assert row(answers[name], urls[name])["status"] == "found"
        assert row(answers[name], urls[name])["login"] == f"saved-{name}"


def test_the_per_account_concurrency_cap_holds(
    tmp_path: Path, gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        github._config, "github_pull_request_metadata_limits", lambda: {"concurrent_requests": 3}
    )
    urls = [f"https://github.com/example-org/example-repo/pull/{number}" for number in range(1, 9)]
    for number in range(1, 9):
        gh.put(pull_endpoint(number=number), pull_body(number=number, url=urls[number - 1]))
    gh.delay = 0.05

    ask(tmp_path, urls=urls)

    assert 1 < gh.most_running <= 3


def test_over_the_minutes_cap_the_rest_is_deferred_and_the_cap_is_configurable(
    tmp_path: Path, gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    # One request at a time, so which row is sent first is fixed.
    caps = {"rest_requests_per_minute": 1, "concurrent_requests": 1}
    monkeypatch.setattr(github._config, "github_pull_request_metadata_limits", lambda: caps)
    second = "https://github.com/example-org/example-repo/pull/8"
    gh.put(pull_endpoint(number=8), pull_body(number=8, url=second))

    answer = ask(tmp_path, {PR: known(gh)}, urls=[PR, second])

    assert row(answer)["pull"]["unchanged"] is True
    assert row(answer, second)["status"] == "deferred"
    assert len(gh.requests()) == 1
    # The window is per account and per minute: the next call is deferred outright.
    assert row(ask(tmp_path, {PR: known(gh)}))["status"] == "deferred"


def test_a_rate_limit_stops_the_accounts_requests_and_says_so(
    tmp_path: Path, gh: FakeGitHub
) -> None:
    gh.put(
        pull_endpoint(),
        {"message": "API rate limit exceeded"},
        code=403,
        headers={
            "X-RateLimit-Remaining": "0",
            "X-RateLimit-Limit": "5000",
            "X-RateLimit-Reset": "1767225600",
        },
    )

    answer = ask(tmp_path, {PR: known(gh, read_ci=True)})

    assert row(answer)["status"] == "failed" and row(answer)["rate_limited"] is True
    assert answer["rate_limited"] is True
    assert answer["rate_limit"]["core"] == {"remaining": 0, "limit": 5000, "reset": 1767225600}
    assert len(gh.requests()) == 1
    assert "ci" not in row(answer) and gh.graphql_calls() == 0


@pytest.mark.parametrize("limit", ["http 403", "secondary 403", "wrapper exit 75"])
def test_a_row_queued_behind_a_rate_limit_is_deferred_not_sent(
    tmp_path: Path, gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch, limit: str
) -> None:
    # One request at a time, so the rows run in order: PR answers, 8 hits the limit, 9 queues.
    monkeypatch.setattr(
        github._config, "github_pull_request_metadata_limits", lambda: {"concurrent_requests": 1}
    )
    second = "https://github.com/example-org/example-repo/pull/8"
    third = "https://github.com/example-org/example-repo/pull/9"
    gh.put(pull_endpoint(number=9), pull_body(url=third, number=9))
    if limit == "http 403":
        limited = {"X-RateLimit-Remaining": "0", "X-RateLimit-Limit": "5000"}
        gh.put(
            pull_endpoint(number=8),
            {"message": "API rate limit exceeded"},
            code=403,
            headers=limited,
        )
    elif limit == "secondary 403":
        # Quota left and no Retry-After: only gh's message names the secondary limit.
        secondary = "You have exceeded a secondary rate limit. Please wait a few minutes."
        gh.raw[pull_endpoint(number=8)] = (
            1,
            "HTTP/2.0 403 Forbidden\r\nX-RateLimit-Remaining: 4999\r\nX-RateLimit-Limit: 5000"
            f'\r\n\r\n{{"message": "{secondary}"}}',
            f"gh: {secondary} (HTTP 403)",
        )
    else:
        # A rate-limiting gh wrapper on the host: no HTTP answer, only an exit code and stderr.
        gh.raw[pull_endpoint(number=8)] = (75, "", "gh: rate limit reached, retry in 30s")
    gh.graphql[PR] = ("SUCCESS", HEAD)

    answer = ask(tmp_path, {PR: known(gh, read_ci=True)}, urls=[PR, second, third])

    assert [endpoint for endpoint, _ in gh.requests()] == [
        pull_endpoint(),
        pull_endpoint(number=8),
    ]
    assert (row(answer, second)["status"], row(answer, second)["rate_limited"]) == (
        "failed",
        True,
    )
    assert row(answer, third)["status"] == "deferred"
    assert row(answer)["ci"] == {
        "head_sha": HEAD,
        "reason": "asked",
        "deferred": True,
        "rate_limited": True,
    }
    assert answer["rate_limited"] is True
    assert gh.graphql_calls() == 0


def test_a_login_that_cant_be_named_reads_nothing(
    tmp_path: Path, gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(github, "_gh_active_token", lambda _root, _host: None)

    item = row(ask(tmp_path))

    assert item == {"url": PR, "status": "failed", "login_unresolved": "active_token_unavailable"}
    assert gh.requests() == []


def test_a_sandbox_reads_nothing(
    tmp_path: Path, gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(github, "_in_sandbox", lambda: True)

    assert row(ask(tmp_path)) == {"url": PR, "status": "failed", "login_unresolved": "sandbox"}
    assert gh.calls == []


def test_no_token_appears_in_the_answer(tmp_path: Path, gh: FakeGitHub) -> None:
    gh.put(pull_endpoint(), pull_body(NEW_HEAD))
    gh.graphql[PR] = ("SUCCESS", NEW_HEAD)

    answer = ask(tmp_path, {PR: known(gh)})

    text = json.dumps(answer)
    assert ACTIVE_TOKEN not in text and SAVED_TOKEN not in text


def test_the_slots_are_released_after_a_call(tmp_path: Path, gh: FakeGitHub) -> None:
    gh.graphql[PR] = ("SUCCESS", HEAD)

    ask(tmp_path, {PR: known(gh, read_ci=True)})

    assert revalidate._in_flight == {}


def test_a_pulls_fields_are_capped_on_the_host(tmp_path: Path, gh: FakeGitHub) -> None:
    gh.put(
        pull_endpoint(),
        pull_body()
        | {
            "title": "x" * 600,
            "labels": [{"name": f"label-{index}", "color": "zzzzzz"} for index in range(12)],
            "requested_reviewers": [{"login": f"user-{index}"} for index in range(25)]
            + [{"login": "not a login"}],
            "requested_teams": [{"slug": "core"}, {"slug": "-bad"}],
            "user": {"login": "dependabot[bot]"},
        },
    )

    fields = row(ask(tmp_path))["pull"]["fields"]

    assert fields["title"] == "x" * 512
    assert [label["name"] for label in fields["labels"]] == [
        f"label-{index}" for index in range(10)
    ]
    # A color that isn't six hex digits is dropped, never passed on.
    assert {label["color"] for label in fields["labels"]} == {None}
    assert fields["labels_truncated"] is True
    assert fields["requested_reviewers"] == [f"user-{index}" for index in range(20)]
    assert fields["reviewers_truncated"] is True
    assert fields["requested_teams"] == ["example-org/core"]
    assert fields["author"] == "dependabot[bot]"


class FakeClock:
    """``time`` as the revalidation reads it: ``monotonic()`` moves only when a test says so.

    It starts at the real clock, so deadlines ``gh`` itself checks are never already past.
    """

    def __init__(self) -> None:
        self.now = time.monotonic()

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    fake = FakeClock()
    monkeypatch.setattr(revalidate, "time", fake)
    return fake


def test_an_expired_request_is_deferred_without_using_capacity_or_budget(
    clock: FakeClock,
) -> None:
    caps = revalidate.DEFAULT_LIMITS
    account = ("github.com", "active-user")

    # Every slot is free, but the deadline has passed.
    with pytest.raises(revalidate.Deferred):
        with revalidate.request_slot(account, "graphql", caps, clock.now):
            raise AssertionError("an expired request got a slot")

    assert (*account, "graphql") not in revalidate._sent
    assert revalidate._in_flight == {}


def test_ci_is_deferred_when_the_call_runs_out_of_time_before_graphql(
    tmp_path: Path, gh: FakeGitHub, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh.graphql[PR] = ("SUCCESS", HEAD)
    answer_rest = gh._answer

    def slow_pull(args: list[str], token: str | None) -> tuple[int | None, str, str]:
        result = answer_rest(args, token)
        if pull_endpoint() in args:
            # The pull's answer took the rest of the call's time.
            clock.now += revalidate._CALL_SECONDS + 1
        return result

    monkeypatch.setattr(gh, "_answer", slow_pull)

    item = row(ask(tmp_path, {PR: known(gh, read_ci=True)}))

    assert item["pull"]["unchanged"] is True
    # Deferred, never failed, so the web asks again; and no query counted toward the minute.
    assert item["ci"] == {"head_sha": HEAD, "reason": "asked", "deferred": True}
    assert gh.graphql_calls() == 0
    assert ("github.com", "active-user", "graphql") not in revalidate._sent


def test_a_request_waiting_for_a_slot_is_deferred_once_the_holder_stops_the_account() -> None:
    """A stop recorded before the slot is released defers the request waiting for it."""
    caps = revalidate.DEFAULT_LIMITS | {"concurrent_requests": 1}
    account = ("github.com", "active-user")
    deadline = time.monotonic() + 5
    stopped = threading.Event()
    outcomes: list[str] = []

    def waiter() -> None:
        try:
            with revalidate.request_slot(account, "rest", caps, deadline, stopped=stopped.is_set):
                outcomes.append("sent")
        except revalidate.Deferred:
            outcomes.append("deferred")

    with revalidate.request_slot(account, "rest", caps, deadline):
        thread = threading.Thread(target=waiter)
        thread.start()
        waiting_until = time.monotonic() + 5
        while len(revalidate._slots._waiters) < 1:  # type: ignore[attr-defined]
            assert time.monotonic() < waiting_until, "the waiter never reached the condition"
            time.sleep(0.01)
        # The holder hit a rate limit: it records the stop, then releases the slot.
        stopped.set()
    thread.join(5)

    assert outcomes == ["deferred"]
    # Only the holder's request counted toward the minute.
    assert len(revalidate._sent[(*account, "rest")]) == 1


def test_waiters_at_the_concurrency_cap_never_overshoot_the_minutes_cap() -> None:
    """Requests waiting for a slot recheck the minute's window once they get one."""
    caps = revalidate.DEFAULT_LIMITS | {"concurrent_requests": 1, "rest_requests_per_minute": 2}
    account = ("github.com", "active-user")
    deadline = time.monotonic() + 5
    outcomes: list[str] = []
    lock = threading.Lock()

    def waiter() -> None:
        try:
            with revalidate.request_slot(account, "rest", caps, deadline):
                outcome = "sent"
        except revalidate.Deferred:
            outcome = "deferred"
        with lock:
            outcomes.append(outcome)

    # One request holds the only slot; the window has room for one more.
    with revalidate.request_slot(account, "rest", caps, deadline):
        threads = [threading.Thread(target=waiter) for _ in range(3)]
        for thread in threads:
            thread.start()
        # All three are waiting on the condition before the slot frees.
        waiting_until = time.monotonic() + 5
        while len(revalidate._slots._waiters) < 3:  # type: ignore[attr-defined]
            assert time.monotonic() < waiting_until, "the waiters never reached the condition"
            time.sleep(0.01)
    for thread in threads:
        thread.join(5)

    assert sorted(outcomes) == ["deferred", "deferred", "sent"]
    assert len(revalidate._sent[(*account, "rest")]) == 2
