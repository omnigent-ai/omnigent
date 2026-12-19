"""Revalidating the web's kept pull request metadata with conditional REST reads.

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
from omnigent.runner import github_resource as github
from omnigent.runner import pull_request_ci
from omnigent.runner import pull_request_metadata as metadata
from omnigent.runner import pull_request_revalidate as revalidate
from tests.runner.pull_request_ci_fixtures import CI_CASES, CiCase, run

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


def reviews_endpoint(repo: str = REPO, number: int = 7) -> str:
    return f"{repo}/pulls/{number}/reviews?per_page=100"


def check_runs_endpoint(head: str = HEAD, page: int = 1) -> str:
    return f"{REPO}/commits/{head}/check-runs?per_page=100&page={page}"


def status_endpoint(head: str = HEAD) -> str:
    return f"{REPO}/commits/{head}/status?per_page=100"


RULES = f"{REPO}/rules/branches/main?per_page=100"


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
        self.calls: list[tuple[list[str], str | None]] = []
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
        self.etags[endpoint] = f'W/"{endpoint}-{len(self.calls)}-{len(self.resources)}"'

    def put_checks(
        self,
        head: str = HEAD,
        check_runs: list[dict[str, Any]] | None = None,
        statuses: list[dict[str, Any]] | None = None,
        *,
        total_count: int | None = None,
    ) -> None:
        runs = check_runs if check_runs is not None else [run("build")]
        count = len(runs) if total_count is None else total_count
        self.put(check_runs_endpoint(head), {"total_count": count, "check_runs": runs})
        self.put(status_endpoint(head), {"state": "success", "statuses": statuses or []})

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
    fake.put(reviews_endpoint(), [])
    fake.put_checks()
    fake.put(RULES, [])
    return fake


def known(gh: FakeGitHub, **fields: Any) -> pb.PullRequestValidators:
    """The validators the web would hold after reading every group of PR in full."""
    values: dict[str, Any] = {
        "pull": gh.etags[pull_endpoint()],
        "reviews": gh.etags[reviews_endpoint()],
        "head_sha": HEAD,
        "check_runs": [gh.etags[check_runs_endpoint()]],
        "status": gh.etags[status_endpoint()],
        "required_checks_known": True,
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


def test_every_304_answers_unchanged_and_reads_nothing(tmp_path: Path, gh: FakeGitHub) -> None:
    validators = known(gh, probe_checks=True, probe_reviews=True)

    answer = ask(tmp_path, {PR: validators})

    item = row(answer)
    assert item["status"] == "found"
    assert (item["login"], item["account"]) == ("active-user", "active")
    for group in ("pull", "reviews", "checks"):
        assert item[group]["unchanged"] is True, group
        assert "fields" not in item[group] and "etag" not in item[group]
    # Each endpoint asked once with its ETag, and no GraphQL ran.
    assert sorted(gh.requests()) == sorted(
        [
            (pull_endpoint(), validators.pull),
            (reviews_endpoint(), validators.reviews),
            (check_runs_endpoint(), validators.check_runs[0]),
            (status_endpoint(), validators.status),
        ]
    )
    assert gh.graphql_calls() == 0
    assert answer[metadata.STAMP_KEY]["host_id"] == "host-1"


def test_an_unchanged_pull_probes_nothing_else_unless_asked(
    tmp_path: Path, gh: FakeGitHub
) -> None:
    item = row(ask(tmp_path, {PR: known(gh)}))

    assert item["pull"]["unchanged"] is True
    assert "reviews" not in item and "checks" not in item
    assert [endpoint for endpoint, _ in gh.requests()] == [pull_endpoint()]


def test_a_200_carries_the_groups_fields_and_its_new_etag(tmp_path: Path, gh: FakeGitHub) -> None:
    validators = known(gh)
    gh.put(pull_endpoint(), pull_body() | {"title": "Renamed", "draft": True})
    gh.put(
        reviews_endpoint(),
        [
            {"id": 1, "state": "COMMENTED", "user": {"login": "reviewer-user"}},
            {"id": 2, "state": "APPROVED", "user": {"login": "reviewer-user"}},
            {"id": 3, "state": "COMMENTED", "user": {"login": "reviewer-user"}},
            {"id": 4, "state": "COMMENTED", "user": {"login": "other-user"}},
            {"id": 5, "state": "PENDING", "user": {"login": "draft-user"}},
        ],
    )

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
    # A changed pull confirms its reviews in the same pass.
    assert item["reviews"]["etag"] == gh.etags[reviews_endpoint()]
    assert item["reviews"]["reviews"] == [
        {"login": "reviewer-user", "state": "APPROVED"},
        {"login": "other-user", "state": "COMMENTED"},
    ]
    assert item["reviews"]["truncated"] is False
    # The head didn't move and checks weren't asked for.
    assert "checks" not in item


def test_a_merged_pull_request_reads_as_merged(tmp_path: Path, gh: FakeGitHub) -> None:
    gh.put(pull_endpoint(), pull_body() | {"state": "closed", "merged": True})

    assert row(ask(tmp_path))["pull"]["fields"]["state"] == "MERGED"


def test_a_moved_head_reads_its_checks_in_a_second_wave_without_validators(
    tmp_path: Path, gh: FakeGitHub
) -> None:
    validators = known(gh)
    gh.put(pull_endpoint(), pull_body(NEW_HEAD))
    gh.put_checks(NEW_HEAD, [run("build"), run("test", status="in_progress", conclusion=None)])

    item = row(ask(tmp_path, {PR: validators}))

    checks = item["checks"]
    assert checks["head_sha"] == NEW_HEAD
    assert checks["ci"] == {"state": "pending", "source": "rest", "head_sha": NEW_HEAD}
    assert checks["etags"] == {
        "check_runs": [gh.etags[check_runs_endpoint(NEW_HEAD)]],
        "status": gh.etags[status_endpoint(NEW_HEAD)],
    }
    sent = dict(gh.requests())
    # The old head's ETags say nothing about the new one.
    assert sent[check_runs_endpoint(NEW_HEAD)] is None
    assert sent[status_endpoint(NEW_HEAD)] is None
    assert check_runs_endpoint(HEAD) not in sent
    # The group's read_at is taken before its first request, after the pull's.
    assert item["pull"]["read_at"] < checks["read_at"]


def test_a_changed_check_group_is_read_in_full_within_the_call(
    tmp_path: Path, gh: FakeGitHub
) -> None:
    validators = known(gh, probe_checks=True)
    gh.put_checks(HEAD, [run("build", conclusion="failure")])
    gh.put(status_endpoint(), {"state": "success", "statuses": []})
    status_etag = gh.etags[status_endpoint()]
    # The status answers 304 for its ETag; its body is read again for the rollup.
    validators.status = status_etag

    checks = row(ask(tmp_path, {PR: validators}))["checks"]

    assert checks["ci"]["state"] == "failing"
    assert [request for request in gh.requests() if request[0] == status_endpoint()] == [
        (status_endpoint(), status_etag),
        (status_endpoint(), None),
    ]


def test_more_check_run_pages_are_read_and_too_many_go_to_graphql(
    tmp_path: Path, gh: FakeGitHub
) -> None:
    gh.put_checks(HEAD, [run("build")], total_count=150)
    gh.put(
        check_runs_endpoint(page=2), {"total_count": 150, "check_runs": [run("test", run_id=2)]}
    )
    checks = row(ask(tmp_path, {PR: known(gh, probe_checks=True, check_runs=[])}))["checks"]
    assert checks["ci"]["source"] == "rest"
    assert len(checks["etags"]["check_runs"]) == 2

    gh.put_checks(HEAD, [run("build")], total_count=600)
    gh.graphql[PR] = ("SUCCESS", HEAD)
    checks = row(ask(tmp_path, {PR: known(gh, probe_checks=True, check_runs=[])}))["checks"]
    assert checks["ci"] == {
        "source": "graphql",
        "head_sha": HEAD,
        "reason": "too_many_checks",
        "state": "passing",
    }

    # Only a check past page 1 fails. Page 1's 304 can't vouch for the rest, so the next probe
    # with the first answer's validators still asks GraphQL and gets the new rollup.
    gh.put(
        check_runs_endpoint(page=6),
        {"total_count": 600, "check_runs": [run("lint", run_id=6, conclusion="failure")]},
    )
    gh.graphql[PR] = ("FAILURE", HEAD)
    reused = known(
        gh,
        probe_checks=True,
        check_runs=checks["etags"]["check_runs"],
        status=checks["etags"]["status"] or "",
    )
    graphql_calls = gh.graphql_calls()
    again = row(ask(tmp_path, {PR: reused}))["checks"]
    assert "unchanged" not in again
    assert again["ci"]["reason"] == "too_many_checks"
    assert again["ci"]["state"] == "failing"
    assert gh.graphql_calls() == graphql_calls + 1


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

    item = row(ask(tmp_path, {PR: known(gh, probe_checks=True, probe_reviews=True)}))

    assert item["status"] == expected
    assert "pull" not in item and "reviews" not in item and "checks" not in item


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


@pytest.mark.parametrize(
    "case",
    CI_CASES,
    ids=lambda case: f"{case.name} (estimated)" if case.graphql_estimated else case.name,
)
def test_the_rest_rollup_agrees_with_graphql_on_the_shared_fixtures(case: CiCase) -> None:
    expected = pull_request_ci.GRAPHQL_STATES.get(case.graphql or "")
    assert pull_request_ci.rest_rollup(case.check_runs, case.statuses, case.required) == expected


def test_ruleset_required_checks_are_read_with_the_branch_protection_ones(
    tmp_path: Path, gh: FakeGitHub
) -> None:
    gh.put(
        RULES,
        [
            {"type": "pull_request", "parameters": {}},
            {
                "type": "required_status_checks",
                "parameters": {"required_status_checks": [{"context": "integration"}]},
            },
        ],
    )
    gh.put_checks(HEAD, [run("build")])

    checks = row(
        ask(tmp_path, {PR: known(gh, probe_checks=True, check_runs=[], required_checks=["build"])})
    )["checks"]

    # The ruleset's check hasn't reported, so the head stays pending.
    assert checks["ci"] == {"state": "pending", "source": "rest", "head_sha": HEAD}
    assert gh.graphql_calls() == 0

    # Retargeted from main to release on the same head, with check and status ETags that
    # still match: the rule's checks the web holds are main's, so GraphQL decides until it
    # learns release's, whether or not the web asked to probe the checks.
    before_retarget = gh.etags[pull_endpoint()]
    gh.put(pull_endpoint(), pull_body() | {"base": {"sha": BASE, "ref": "release"}})
    gh.put(f"{REPO}/rules/branches/release?per_page=100", [])
    gh.graphql[PR] = ("SUCCESS", HEAD)
    for probe_checks in (True, False):
        validators = known(
            gh, pull=before_retarget, probe_checks=probe_checks, required_checks=["build"]
        )
        retargeted = row(ask(tmp_path, {PR: validators}))
        assert retargeted["pull"]["fields"]["base_ref"] == "release"
        assert retargeted["checks"]["ci"]["source"] == "graphql"
        assert retargeted["checks"]["ci"]["reason"] == "base_changed"
        assert retargeted["checks"]["ci"]["state"] == "passing"

    # Validators that don't name the branch their checks belong to can't decide either.
    unnamed = known(gh, probe_checks=True, check_runs=[], required_checks=["build"], base_ref="")
    assert row(ask(tmp_path, {PR: unnamed}))["checks"]["ci"]["reason"] == "base_unknown"


@pytest.mark.parametrize(
    ("validators", "rules", "reason"),
    [
        ({"required_checks_known": False}, (200, []), "required_checks_unknown"),
        ({}, (404, {"message": "Not Found"}), "rulesets_unreadable"),
        ({"ci_graphql_only": True}, (200, []), "graphql_only"),
    ],
)
def test_graphql_decides_ci_when_the_required_checks_cant_be_read(
    tmp_path: Path,
    gh: FakeGitHub,
    validators: dict[str, Any],
    rules: tuple[int, Any],
    reason: str,
) -> None:
    gh.put(RULES, rules[1], code=rules[0])
    gh.put_checks(HEAD, [run("build", conclusion="failure")])
    gh.graphql[PR] = ("FAILURE", HEAD)

    checks = row(ask(tmp_path, {PR: known(gh, probe_checks=True, check_runs=[], **validators)}))[
        "checks"
    ]

    assert checks["ci"] == {
        "source": "graphql",
        "head_sha": HEAD,
        "reason": reason,
        "state": "failing",
        "rest_state": "failing",
        "agrees": True,
    }
    assert gh.graphql_calls() == 1


def test_a_graphql_head_whose_checks_are_unchanged_reads_no_graphql(
    tmp_path: Path, gh: FakeGitHub
) -> None:
    checks = row(ask(tmp_path, {PR: known(gh, probe_checks=True, required_checks_known=False)}))[
        "checks"
    ]

    assert checks["unchanged"] is True
    assert gh.graphql_calls() == 0


def test_a_disagreement_within_one_call_is_named(tmp_path: Path, gh: FakeGitHub) -> None:
    gh.put_checks(HEAD, [run("build")])
    gh.graphql[PR] = ("FAILURE", HEAD)

    ci = row(
        ask(
            tmp_path,
            {PR: known(gh, probe_checks=True, check_runs=[], required_checks_known=False)},
        )
    )["checks"]["ci"]

    assert (ci["state"], ci["rest_state"], ci["agrees"]) == ("failing", "passing", False)


def test_a_graphql_answer_for_another_head_isnt_taken(tmp_path: Path, gh: FakeGitHub) -> None:
    gh.put_checks(HEAD, [run("build")])
    gh.graphql[PR] = ("SUCCESS", NEW_HEAD)

    ci = row(
        ask(
            tmp_path,
            {PR: known(gh, probe_checks=True, check_runs=[], required_checks_known=False)},
        )
    )["checks"]["ci"]

    assert ci["failed"] is True and "state" not in ci


def test_graphql_rereads_are_one_query_per_account(tmp_path: Path, gh: FakeGitHub) -> None:
    other_repo = "repos/example-org/other-repo"
    gh.put(pull_endpoint(other_repo, 8), pull_body(url=OTHER_PR, number=8))
    gh.put(
        f"{other_repo}/commits/{HEAD}/check-runs?per_page=100&page=1",
        {"total_count": 0, "check_runs": []},
    )
    gh.put(
        f"{other_repo}/commits/{HEAD}/status?per_page=100", {"state": "pending", "statuses": []}
    )
    gh.put_checks(HEAD, [run("build")])
    gh.graphql |= {PR: ("SUCCESS", HEAD), OTHER_PR: ("PENDING", HEAD)}
    unknown = {"probe_checks": True, "head_sha": HEAD, "required_checks_known": False}

    answer = ask(
        tmp_path,
        {PR: pb.PullRequestValidators(**unknown), OTHER_PR: pb.PullRequestValidators(**unknown)},
        urls=[PR, OTHER_PR],
    )

    assert row(answer)["checks"]["ci"]["state"] == "passing"
    assert row(answer, OTHER_PR)["checks"]["ci"]["state"] == "pending"
    assert gh.graphql_calls() == 1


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
    monkeypatch.setattr(
        github._config,
        "github_pull_request_metadata_limits",
        lambda: {"rest_requests_per_minute": 2},
    )
    validators = known(gh, probe_checks=True, probe_reviews=True)

    item = row(ask(tmp_path, {PR: validators}))

    assert item["pull"]["unchanged"] is True
    answered = [item["reviews"], item["checks"]]
    assert {"deferred": True} in answered
    assert len(gh.requests()) == 2
    # The window is per account and per minute: the next call is deferred outright.
    assert row(ask(tmp_path, {PR: validators}))["status"] == "deferred"


def test_over_the_graphql_cap_a_graphql_head_is_deferred(
    tmp_path: Path, gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        github._config,
        "github_pull_request_metadata_limits",
        lambda: {"graphql_queries_per_minute": 1},
    )
    gh.graphql[PR] = ("SUCCESS", HEAD)
    unknown = known(gh, probe_checks=True, check_runs=[], required_checks_known=False)

    assert row(ask(tmp_path, {PR: unknown}))["checks"]["ci"]["state"] == "passing"
    ci = row(ask(tmp_path, {PR: unknown}))["checks"]["ci"]
    assert ci["deferred"] is True and "state" not in ci
    assert gh.graphql_calls() == 1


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

    answer = ask(tmp_path, {PR: known(gh, probe_checks=True)})

    assert row(answer)["status"] == "failed" and row(answer)["rate_limited"] is True
    assert answer["rate_limited"] is True
    assert answer["rate_limit"]["core"] == {"remaining": 0, "limit": 5000, "reset": 1767225600}
    assert len(gh.requests()) == 1


def test_a_row_queued_behind_a_rate_limit_is_deferred_not_sent(
    tmp_path: Path, gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        github._config, "github_pull_request_metadata_limits", lambda: {"gh_processes": 1}
    )
    limited = {"X-RateLimit-Remaining": "0", "X-RateLimit-Limit": "5000"}
    gh.put(pull_endpoint(), {"message": "API rate limit exceeded"}, code=403, headers=limited)
    gh.put(
        pull_endpoint(number=8), {"message": "API rate limit exceeded"}, code=403, headers=limited
    )
    second = "https://github.com/example-org/example-repo/pull/8"
    # The first row holds the only gh slot long enough for the second to queue behind it.
    gh.delay = 0.1

    answer = ask(tmp_path, urls=[PR, second])

    assert len(gh.requests()) == 1
    statuses = sorted(
        (row(answer, url)["status"], row(answer, url).get("rate_limited")) for url in (PR, second)
    )
    assert statuses == [("deferred", None), ("failed", True)]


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
    gh.put_checks(NEW_HEAD)

    answer = ask(tmp_path, {PR: known(gh, probe_reviews=True)})

    text = json.dumps(answer)
    assert ACTIVE_TOKEN not in text and SAVED_TOKEN not in text


def test_more_than_a_page_of_reviews_is_marked_truncated(tmp_path: Path, gh: FakeGitHub) -> None:
    gh.put(
        reviews_endpoint(),
        [
            {"id": index, "state": "COMMENTED", "user": {"login": f"user-{index}"}}
            for index in range(100)
        ],
    )

    assert (
        row(ask(tmp_path, {PR: known(gh, probe_reviews=True, reviews="")}))["reviews"]["truncated"]
        is True
    )


def test_the_slots_are_released_after_a_call(tmp_path: Path, gh: FakeGitHub) -> None:
    ask(tmp_path, {PR: known(gh, probe_checks=True, probe_reviews=True)})

    assert revalidate._in_flight == {}


def test_rulesets_are_read_once_per_call_for_a_repository_and_branch(
    tmp_path: Path, gh: FakeGitHub
) -> None:
    urls = [f"https://github.com/example-org/example-repo/pull/{number}" for number in (1, 2, 3)]
    for number, url in zip((1, 2, 3), urls, strict=True):
        gh.put(pull_endpoint(number=number), pull_body(number=number, url=url))
    gh.put_checks(HEAD, [run("build")])
    gh.delay = 0.02
    validators = pb.PullRequestValidators(
        probe_checks=True, head_sha=HEAD, required_checks_known=True, base_ref="main"
    )

    answer = ask(tmp_path, dict.fromkeys(urls, validators), urls=urls)

    assert [item["checks"]["ci"]["source"] for item in answer["data"]] == ["rest"] * 3
    assert [endpoint for endpoint, _ in gh.requests()].count(RULES) == 1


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
