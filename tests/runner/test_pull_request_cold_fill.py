"""The cold fill: list fields for pull requests the web has never seen, one query per account.

Only the ``gh`` process is faked: GraphQL answers from a table by pull request URL, as the
account whose token the query ran with. No call reaches GitHub.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from omnigent.api.workspace.v1alpha1 import workspace_pb2 as pb
from omnigent.runner import github_lookup
from omnigent.runner import github_resource as github
from omnigent.runner import pull_request_cold_fill as cold_fill
from omnigent.runner import pull_request_metadata as metadata
from omnigent.runner import pull_request_revalidate as revalidate

PR = "https://github.com/example-org/example-repo/pull/7"
OTHER_PR = "https://github.com/example-org/other-repo/pull/8"
HEAD = "a" * 40
ACTIVE_TOKEN = "gho_example_active_token_value"
SAVED_TOKEN = "gho_example_saved_token_value"
LOGINS = {ACTIVE_TOKEN: "active-user", SAVED_TOKEN: "saved-user"}
ALL_FIELDS = [
    pb.PULL_REQUEST_LIST_FIELD_TITLE,
    pb.PULL_REQUEST_LIST_FIELD_AUTHOR,
    pb.PULL_REQUEST_LIST_FIELD_REVIEWERS,
    pb.PULL_REQUEST_LIST_FIELD_LABELS,
]


def node(**fields: Any) -> dict[str, Any]:
    """A pull request as the cold fill's query reads it."""
    return {
        "url": PR,
        "additions": 10,
        "deletions": 2,
        "changedFiles": 3,
        "updatedAt": "2026-01-01T00:00:00Z",
        "headRefOid": HEAD,
        "baseRefOid": "c" * 40,
        "state": "OPEN",
        "isDraft": False,
        "commits": {
            "nodes": [{"commit": {"oid": HEAD, "statusCheckRollup": {"state": "SUCCESS"}}}]
        },
        "title": "Make it faster",
        "author": {"login": "author-user"},
        "reviewRequests": {
            "totalCount": 2,
            "nodes": [
                {"requestedReviewer": {"__typename": "User", "login": "reviewer-user"}},
                {"requestedReviewer": {"__typename": "Team", "combinedSlug": "example-org/core"}},
            ],
        },
        "latestReviews": {
            "totalCount": 1,
            "nodes": [{"state": "APPROVED", "author": {"login": "approver-user"}}],
        },
        "reviewDecision": "REVIEW_REQUIRED",
        "labels": {"totalCount": 1, "nodes": [{"name": "bug", "color": "d73a4a"}]},
    } | fields


class FakeGitHub:
    """gh, as a host with an active and a saved account, answering GraphQL from a table."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # By URL: a pull request node, or an error ``(type, message)`` for its alias.
        self.pulls: dict[str, dict[str, Any] | tuple[str, str] | None] = {}
        self.viewers = dict(LOGINS)
        self.top_errors: list[dict[str, Any]] = []
        # An answer GitHub sent in place of the table's, such as a refusal with no data.
        self.raw: dict[str, Any] | None = None
        self.queries: list[tuple[str, dict[str, Any], str | None]] = []
        self.calls: list[list[str]] = []

        def fake_run(
            argv: list[str], *, cwd: str, timeout: float, env: dict[str, str] | None = None
        ) -> tuple[int | None, str, str]:
            token = (env or {}).get("GH_TOKEN")
            args = argv[1:]
            self.calls.append(args)
            if args[:3] == ["auth", "token", "--user"]:
                return 0, f"{SAVED_TOKEN}\n", ""
            if args[:2] == ["auth", "token"]:
                return 0, f"{ACTIVE_TOKEN}\n", ""
            if args[:2] == ["api", "--hostname"] and args[3] == "user":
                return 0, f"{LOGINS[token or '']}\n", ""
            assert "graphql" in args, args
            with open(args[args.index("--input") + 1], encoding="utf-8") as payload:
                sent = json.load(payload)
            self.queries.append((sent["query"], sent["variables"], token))
            if self.raw is not None:
                return 1, json.dumps(self.raw), "gh: HTTP 403"
            return 0, json.dumps(self._answer(sent["variables"], token)), ""

        monkeypatch.setattr(github, "_run", fake_run)

    def _answer(self, variables: dict[str, Any], token: str | None) -> dict[str, Any]:
        data: dict[str, Any] = {"viewer": {"login": self.viewers.get(token or "")}}
        errors = list(self.top_errors)
        index = 0
        while f"o{index}" in variables:
            alias = f"p{index}"
            url = (
                f"https://github.com/{variables[f'o{index}']}/{variables[f'n{index}']}"
                f"/pull/{variables[f'k{index}']}"
            )
            found = self.pulls.get(url, node(url=url))
            if isinstance(found, dict):
                data[alias] = {"pullRequest": found}
            elif isinstance(found, tuple):
                data[alias] = None
                errors.append(
                    {"type": found[0], "message": found[1], "path": [alias, "pullRequest"]}
                )
            else:
                data[alias] = None
            index += 1
        return {"data": data, **({"errors": errors} if errors else {})}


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
    return FakeGitHub(monkeypatch)


def ask(
    root: Path, urls: list[str] | None = None, fields: list[int] | None = None
) -> dict[str, Any]:
    request = pb.GetPullRequestListStatsRequest(
        pr_urls=urls or [PR], pull_request_metadata_sdk=True, fields=fields or []
    )

    def today() -> dict[str, Any]:
        raise AssertionError("a cold fill never runs the unmarked list query")

    return metadata.run_marked("GetPullRequestListStats", str(root), request, today)


def row(answer: dict[str, Any], url: str = PR) -> dict[str, Any]:
    return next(item for item in answer["data"] if item["url"] == url)


def urls(count: int) -> list[str]:
    return [
        f"https://github.com/example-org/example-repo/pull/{number}"
        for number in range(1, count + 1)
    ]


def test_no_fields_reads_todays_stats_in_one_query_named_by_its_viewer(
    tmp_path: Path, gh: FakeGitHub
) -> None:
    answer = ask(tmp_path)

    assert len(gh.queries) == 1
    query, _variables, token = gh.queries[0]
    assert token == ACTIVE_TOKEN
    assert "viewer { login }" in query
    assert f"{{ {github_lookup.STATS_FIELDS} }}" in query
    item = row(answer)
    assert (item["status"], item["login"], item["account"]) == ("found", "active-user", "active")
    assert isinstance(item["read_at"], int)
    assert item["fields"]["ci"] == "passing"
    assert item["fields"]["head_sha"] == HEAD
    assert "title" not in item["fields"]
    assert answer["mode"] == "cold_fill"
    assert answer[metadata.STAMP_KEY]["per_row"] is True


def test_each_field_adds_only_its_own_selection(tmp_path: Path, gh: FakeGitHub) -> None:
    ask(tmp_path, fields=[pb.PULL_REQUEST_LIST_FIELD_TITLE])
    ask(tmp_path, fields=[pb.PULL_REQUEST_LIST_FIELD_LABELS, pb.PULL_REQUEST_LIST_FIELD_AUTHOR])

    title_only, labels_and_author = gh.queries[0][0], gh.queries[1][0]
    assert "title" in title_only and "author" not in title_only and "labels" not in title_only
    assert "labels(first: 10)" in labels_and_author and "author { login }" in labels_and_author
    assert "reviewRequests" not in labels_and_author
    assert "branchProtectionRule" not in labels_and_author


def test_every_field_is_read_within_the_caps(tmp_path: Path, gh: FakeGitHub) -> None:
    fields = row(ask(tmp_path, fields=ALL_FIELDS))["fields"]

    assert fields["title"] == "Make it faster"
    assert fields["author"] == "author-user"
    assert fields["requested_reviewers"] == ["reviewer-user"]
    assert fields["requested_teams"] == ["example-org/core"]
    assert fields["reviewers_truncated"] is False
    assert fields["reviews"] == [{"login": "approver-user", "state": "APPROVED"}]
    assert fields["reviews_truncated"] is False
    # One approval where the rules need more: GitHub's decision travels with the reviews.
    assert fields["review_decision"] == "REVIEW_REQUIRED"
    assert fields["labels"] == [{"name": "bug", "color": "d73a4a"}]
    assert fields["labels_truncated"] is False
    assert "required_checks" not in fields


def test_the_review_decision_is_read_only_with_the_reviews(tmp_path: Path, gh: FakeGitHub) -> None:
    ask(tmp_path, fields=[pb.PULL_REQUEST_LIST_FIELD_REVIEWERS])
    no_reviews = row(ask(tmp_path, fields=[pb.PULL_REQUEST_LIST_FIELD_TITLE]))["fields"]

    assert "reviewDecision" in gh.queries[0][0]
    assert "reviewDecision" not in gh.queries[1][0]
    assert "reviewDecision" not in github_lookup.STATS_FIELDS
    assert "review_decision" not in no_reviews


@pytest.mark.parametrize(
    ("answered", "recorded"),
    [
        ("APPROVED", "APPROVED"),
        ("CHANGES_REQUESTED", "CHANGES_REQUESTED"),
        # No review rule applies.
        (None, None),
        ("SOMETHING_NEW", None),
        (7, None),
    ],
)
def test_the_review_decision_is_one_github_names_or_null(
    tmp_path: Path, gh: FakeGitHub, answered: object, recorded: str | None
) -> None:
    gh.pulls[PR] = node(reviewDecision=answered)

    fields = row(ask(tmp_path, fields=[pb.PULL_REQUEST_LIST_FIELD_REVIEWERS]))["fields"]

    assert fields["review_decision"] == recorded


def test_long_values_and_lists_are_capped_and_bad_names_dropped(
    tmp_path: Path, gh: FakeGitHub
) -> None:
    gh.pulls[PR] = node(
        title="x" * 600,
        author={"login": "dependabot[bot]"},
        reviewRequests={
            "totalCount": 30,
            "nodes": [
                {"requestedReviewer": {"__typename": "User", "login": f"user-{index}"}}
                for index in range(25)
            ]
            + [
                {"requestedReviewer": {"__typename": "User", "login": "not a login"}},
                {"requestedReviewer": {"__typename": "Team", "combinedSlug": "core"}},
                {"requestedReviewer": {"__typename": "Team", "combinedSlug": "example-org/-bad"}},
                {"requestedReviewer": {"__typename": "Team", "combinedSlug": "example-org/core"}},
            ],
        },
        labels={
            "totalCount": 12,
            "nodes": [{"name": f"label-{index}", "color": "zzzzzz"} for index in range(12)],
        },
    )

    fields = row(ask(tmp_path, fields=ALL_FIELDS))["fields"]

    assert fields["title"] == "x" * 512
    assert fields["author"] == "dependabot[bot]"
    assert fields["requested_reviewers"] == [f"user-{index}" for index in range(20)]
    # A team is ``org/team``; anything else is dropped.
    assert fields["requested_teams"] == ["example-org/core"]
    assert fields["reviewers_truncated"] is True
    assert [label["name"] for label in fields["labels"]] == [
        f"label-{index}" for index in range(10)
    ]
    assert {label["color"] for label in fields["labels"]} == {None}
    assert fields["labels_truncated"] is True


def test_urls_are_grouped_by_account_with_one_query_each(
    tmp_path: Path, gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    saved = {"github.com/example-org/example-repo": "saved-user"}
    monkeypatch.setattr(github._config, "github_account_preference", saved.get)

    answer = ask(tmp_path, urls=[PR, OTHER_PR])

    assert sorted(token for _query, _variables, token in gh.queries) == sorted(
        [ACTIVE_TOKEN, SAVED_TOKEN]
    )
    assert (row(answer)["login"], row(answer)["account"]) == ("saved-user", "saved")
    assert (row(answer, OTHER_PR)["login"], row(answer, OTHER_PR)["account"]) == (
        "active-user",
        "active",
    )
    for _query, variables, token in gh.queries:
        repositories = {variables[key] for key in variables if key.startswith("n")}
        assert repositories == ({"example-repo"} if token == SAVED_TOKEN else {"other-repo"})


@pytest.mark.parametrize(
    ("count", "sizes"), [(1, [1]), (25, [25]), (26, [13, 13]), (30, [15, 15]), (50, [25, 25])]
)
def test_batches_hold_at_most_25_split_evenly(count: int, sizes: list[int]) -> None:
    assert [len(batch) for batch in cold_fill.batches(list(range(count)))] == sizes


def test_a_group_over_25_is_read_in_even_batches(tmp_path: Path, gh: FakeGitHub) -> None:
    answer = ask(tmp_path, urls=urls(30))

    assert [
        len([key for key in variables if key.startswith("o")]) for _q, variables, _t in gh.queries
    ] == [15, 15]
    assert all(item["status"] == "found" for item in answer["data"])


@pytest.mark.parametrize(
    ("answered", "status"),
    [
        (("NOT_FOUND", "Could not resolve to a PullRequest with the number of 7."), "missing"),
        (
            (
                "FORBIDDEN",
                "Resource protected by organization SAML enforcement. You must grant your "
                "Personal Access token access to this organization.",
            ),
            "missing",
        ),
        (("FORBIDDEN", "Although you appear to have the correct authorization..."), "failed"),
        (("SOMETHING_ELSE", "Something went wrong"), "failed"),
        (None, "failed"),
    ],
)
def test_a_row_is_missing_only_for_not_found_or_sso_forbidden(
    tmp_path: Path, gh: FakeGitHub, answered: tuple[str, str] | None, status: str
) -> None:
    gh.pulls[OTHER_PR] = answered

    answer = ask(tmp_path, urls=[PR, OTHER_PR])

    assert row(answer)["status"] == "found"
    assert row(answer, OTHER_PR)["status"] == status
    assert "fields" not in row(answer, OTHER_PR)


def test_a_rate_limited_query_fails_its_rows_and_says_so(tmp_path: Path, gh: FakeGitHub) -> None:
    gh.top_errors = [{"type": "RATE_LIMITED", "message": "API rate limit exceeded"}]

    answer = ask(tmp_path)

    assert row(answer)["status"] == "failed" and row(answer)["rate_limited"] is True
    assert answer["rate_limited"] is True


@pytest.mark.parametrize(
    ("viewer", "reason"), [(None, "viewer_unknown"), ("someone-else", "viewer_mismatch")]
)
def test_rows_are_named_only_by_the_querys_own_viewer(
    tmp_path: Path, gh: FakeGitHub, viewer: str | None, reason: str
) -> None:
    gh.viewers[ACTIVE_TOKEN] = viewer  # type: ignore[assignment]

    item = row(ask(tmp_path))

    assert item["status"] == "failed"
    assert item["login_unresolved"] == reason
    assert "login" not in item and "fields" not in item


def test_over_the_graphql_cap_a_batch_is_deferred(
    tmp_path: Path, gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        github._config,
        "github_pull_request_metadata_limits",
        lambda: {"graphql_queries_per_minute": 1},
    )

    answer = ask(tmp_path, urls=urls(30))

    assert sorted(item["status"] for item in answer["data"]) == ["deferred"] * 15 + ["found"] * 15
    assert len(gh.queries) == 1


def test_a_login_that_cant_be_named_reads_nothing(
    tmp_path: Path, gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(github, "_gh_active_token", lambda _root, _host: None)

    assert row(ask(tmp_path)) == {
        "url": PR,
        "status": "failed",
        "login_unresolved": "active_token_unavailable",
    }
    assert gh.queries == []


def test_a_sandbox_keeps_todays_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(github, "_in_sandbox", lambda: True)
    request = pb.GetPullRequestListStatsRequest(pr_urls=[PR], pull_request_metadata_sdk=True)

    answer = metadata.run_marked(
        "GetPullRequestListStats", str(tmp_path), request, lambda: {"object": "list", "data": []}
    )

    assert answer["data"] == []
    assert answer[metadata.STAMP_KEY]["login_unresolved"] == "sandbox"


def test_no_token_appears_in_the_answer(
    tmp_path: Path, gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    saved = {"github.com/example-org/example-repo": "saved-user"}
    monkeypatch.setattr(github._config, "github_account_preference", saved.get)

    text = json.dumps(ask(tmp_path, urls=[PR, OTHER_PR], fields=ALL_FIELDS))

    assert ACTIVE_TOKEN not in text and SAVED_TOKEN not in text


def test_an_unmarked_list_read_sends_todays_exact_query(tmp_path: Path, gh: FakeGitHub) -> None:
    github_lookup.pull_request_list_stats(str(tmp_path), pr_urls=[PR])

    query, variables, token = gh.queries[0]
    assert token is None
    assert query == (
        "query($o0: String!, $n0: String!, $k0: Int!) { viewer { login } "
        "p0: repository(owner: $o0, name: $n0) { pullRequest(number: $k0) { "
        f"{github_lookup.STATS_FIELDS} }} }} }}"
    )
    assert variables == {"o0": "example-org", "n0": "example-repo", "k0": 7}


def test_a_managed_users_login_is_named_by_the_viewer(
    tmp_path: Path, gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(LOGINS, ACTIVE_TOKEN, "dev-user_example")
    gh.viewers[ACTIVE_TOKEN] = "dev-user_example"

    item = row(ask(tmp_path))

    assert (item["status"], item["login"], item["account"]) == (
        "found",
        "dev-user_example",
        "active",
    )


def test_a_secondary_rate_limit_with_no_data_is_rate_limited(
    tmp_path: Path, gh: FakeGitHub
) -> None:
    gh.raw = {
        "message": "You have exceeded a secondary rate limit. Please wait a few minutes "
        "before you try again."
    }

    answer = ask(tmp_path)

    item = row(answer)
    assert (item["status"], item["rate_limited"]) == ("failed", True)
    assert "login_unresolved" not in item
    assert answer["rate_limited"] is True


@pytest.mark.parametrize(
    "raw",
    [{"message": "Bad credentials"}, {"errors": [{"message": "Something went wrong"}]}, {}],
)
def test_any_other_answer_with_no_data_is_plainly_failed(
    tmp_path: Path, gh: FakeGitHub, raw: dict[str, Any]
) -> None:
    gh.raw = raw

    answer = ask(tmp_path)

    item = row(answer)
    assert item["status"] == "failed"
    assert "rate_limited" not in item and "login_unresolved" not in item
    assert answer["rate_limited"] is False
