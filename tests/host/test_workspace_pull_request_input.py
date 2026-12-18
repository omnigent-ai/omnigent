"""The field checks the server and the host both make on a pull request call."""

from __future__ import annotations

import pytest
from connectrpc.code import Code

from omnigent.api.workspace.v1alpha1 import workspace_pb2 as pb
from omnigent.host.workspace_pull_request_input import (
    INVALID_INPUT_REASON,
    MAX_COMMENT_BODY_CHARACTERS,
    PullRequestRefused,
    refuse_unserved_request,
)
from omnigent.runner import pr_resource
from tests.host.test_workspace_pull_requests import _BODY_METHODS, _GITHUB_CHANGE_CALLS


@pytest.mark.parametrize(
    ("branch", "refusal"),
    [
        ("", "branch name must not be empty"),
        ("-x", "branch name must not start with '-'"),
        ("a..b", "branch name must not contain '..'"),
        ("a b", "branch name 'a b' contains an invalid character"),
        ("x" * 256, "The branch name is longer than 255 bytes"),
        # 128 characters, but 256 bytes: the limit is on bytes.
        ("é" * 128, "The branch name is longer than 255 bytes"),
        ("HEAD", "branch name must not be 'HEAD'"),
    ],
    ids=["empty", "flag", "dots", "space", "long", "long-in-bytes", "head"],
)
def test_a_branch_list_naming_no_branch_is_refused(branch: str, refusal: str) -> None:
    with pytest.raises(PullRequestRefused) as refused:
        refuse_unserved_request(
            "ListBranchPullRequests", pb.ListBranchPullRequestsRequest(branch=branch)
        )

    assert refused.value.code == Code.INVALID_ARGUMENT
    assert refused.value.message.startswith(refusal)
    assert refused.value.reason == INVALID_INPUT_REASON


@pytest.mark.parametrize(
    "branch",
    ["main", "x" * 255, "é" * 127 + "x", "HEADS", "release/HEAD", "feature/login"],
    ids=["main", "255-bytes", "multibyte", "heads", "nested-head", "nested"],
)
def test_a_branch_list_at_the_limits_is_allowed(branch: str) -> None:
    refuse_unserved_request(
        "ListBranchPullRequests", pb.ListBranchPullRequestsRequest(branch=branch)
    )


def test_a_native_stack_read_naming_an_overlong_url_is_refused() -> None:
    url = "https://github.com/" + "x" * 2048

    with pytest.raises(PullRequestRefused) as refused:
        refuse_unserved_request(
            "GetPullRequestNativeStack", pb.GetPullRequestNativeStackRequest(pr_url=url)
        )

    assert refused.value.code == Code.INVALID_ARGUMENT
    assert refused.value.message == "The pull request URL is longer than 2048 characters"
    assert refused.value.reason == INVALID_INPUT_REASON


def test_a_native_stack_read_at_the_url_limit_is_allowed() -> None:
    url = "https://github.com/" + "x" * (2048 - len("https://github.com/"))

    refuse_unserved_request(
        "GetPullRequestNativeStack", pb.GetPullRequestNativeStackRequest(pr_url=url)
    )


# Two-byte and four-byte characters: 65,536 of them are 196,608 bytes in UTF-8.
_MULTIBYTE = "é😀" * (MAX_COMMENT_BODY_CHARACTERS // 2)


def _with_body(method: str, body: str) -> object:
    valid, _function, _kwargs = _GITHUB_CHANGE_CALLS[method]
    request = type(valid)()
    request.CopyFrom(valid)
    request.body = body
    return request


@pytest.mark.parametrize("method", _BODY_METHODS)
def test_a_body_at_githubs_limit_in_characters_is_allowed_however_many_bytes(method: str) -> None:
    assert len(_MULTIBYTE) == MAX_COMMENT_BODY_CHARACTERS == 65_536
    assert len(_MULTIBYTE.encode()) == 196_608

    refuse_unserved_request(method, _with_body(method, _MULTIBYTE))
    # The host counts the same way.
    assert pr_resource._comment_body(_MULTIBYTE) == _MULTIBYTE


@pytest.mark.parametrize("method", _BODY_METHODS)
def test_a_body_one_character_over_githubs_limit_is_refused(method: str) -> None:
    body = _MULTIBYTE + "é"

    with pytest.raises(PullRequestRefused) as refused:
        refuse_unserved_request(method, _with_body(method, body))

    assert refused.value.code == Code.INVALID_ARGUMENT
    assert refused.value.message == "A comment can be at most 65536 characters"
    assert refused.value.reason == INVALID_INPUT_REASON
    with pytest.raises(ValueError, match="at most 65536 characters"):
        pr_resource._comment_body(body)


_PR = "https://github.com/example-org/example-repo/pull/7"
_ETAG = 'W/"abc"'


def _revalidation(validators: pb.PullRequestValidators | None = None, **fields: object) -> object:
    request: dict[str, object] = {
        "pr_urls": [_PR],
        "pull_request_metadata_sdk": True,
        "revalidate": True,
        "validators": {_PR: validators} if validators is not None else {},
    }
    return pb.GetPullRequestListStatsRequest(**(request | fields))


@pytest.mark.parametrize(
    ("request_message", "refusal"),
    [
        (
            _revalidation(pull_request_metadata_sdk=False),
            "Revalidation is only for the pull request metadata client",
        ),
        (
            pb.GetPullRequestListStatsRequest(
                pr_urls=[_PR],
                pull_request_metadata_sdk=True,
                validators={_PR: pb.PullRequestValidators(pull=_ETAG)},
            ),
            "Validators need revalidate",
        ),
        (
            pb.GetPullRequestListStatsRequest(
                pr_urls=[_PR],
                pull_request_metadata_sdk=True,
                revalidate=True,
                validators={_PR.replace("/pull/7", "/pull/8"): pb.PullRequestValidators()},
            ),
            "Each validator must name a pull request the call asks about",
        ),
        (
            _revalidation(pb.PullRequestValidators(pull="abc")),
            "Expected each ETag to be an entity tag of at most 512 characters",
        ),
        (
            _revalidation(pb.PullRequestValidators(status=f'"{"a" * 511}"')),
            "Expected each ETag to be an entity tag of at most 512 characters",
        ),
        (
            _revalidation(pb.PullRequestValidators(head_sha="a" * 39)),
            "Expected head_sha to be a full commit SHA",
        ),
        (
            _revalidation(pb.PullRequestValidators(head_sha="A" * 40)),
            "Expected head_sha to be a full commit SHA",
        ),
        (
            _revalidation(pb.PullRequestValidators(head_sha="a" * 40, check_runs=[_ETAG] * 6)),
            "Expected at most 5 check-run ETags",
        ),
        (
            _revalidation(pb.PullRequestValidators(check_runs=[_ETAG])),
            "Check-run ETags need the head they belong to",
        ),
        (
            _revalidation(pb.PullRequestValidators(required_checks=["build"] * 51)),
            "Expected at most 50 required checks",
        ),
        (
            _revalidation(pb.PullRequestValidators(required_checks=["x" * 256])),
            "Expected each required check to be 1 to 255 characters, with no control characters",
        ),
        (
            _revalidation(pb.PullRequestValidators(required_checks=["build\n"])),
            "Expected each required check to be 1 to 255 characters, with no control characters",
        ),
        (
            _revalidation(pb.PullRequestValidators(base_ref="a..b")),
            "branch name must not contain '..': 'a..b'",
        ),
    ],
)
def test_a_malformed_revalidation_is_refused(request_message: object, refusal: str) -> None:
    with pytest.raises(PullRequestRefused) as refused:
        refuse_unserved_request("GetPullRequestListStats", request_message)

    assert refused.value.code == Code.INVALID_ARGUMENT
    assert refused.value.message == refusal


def test_a_revalidation_at_the_limits_is_allowed() -> None:
    validators = pb.PullRequestValidators(
        pull=f'"{"a" * 510}"',
        reviews=_ETAG,
        head_sha="a" * 64,
        check_runs=[_ETAG] * 5,
        status=_ETAG,
        required_checks=["x" * 255] * 50,
        required_checks_known=True,
        base_ref="release/1.0",
    )

    refuse_unserved_request("GetPullRequestListStats", _revalidation(validators))
    # Today's list read, unmarked and without validators, is unchanged.
    refuse_unserved_request(
        "GetPullRequestListStats", pb.GetPullRequestListStatsRequest(pr_urls=[_PR])
    )


@pytest.mark.parametrize(
    ("fields", "marked", "revalidate", "refusal"),
    [
        (
            [pb.PULL_REQUEST_LIST_FIELD_TITLE],
            False,
            False,
            "List fields are only for the pull request metadata client",
        ),
        (
            [pb.PULL_REQUEST_LIST_FIELD_TITLE],
            True,
            True,
            "Ask for list fields or revalidate, not both",
        ),
        (
            [pb.PULL_REQUEST_LIST_FIELD_UNSPECIFIED],
            True,
            False,
            "Expected each list field to be title, author, reviewers, labels or required checks",
        ),
        (
            [99],
            True,
            False,
            "Expected each list field to be title, author, reviewers, labels or required checks",
        ),
        (
            [pb.PULL_REQUEST_LIST_FIELD_TITLE, pb.PULL_REQUEST_LIST_FIELD_TITLE],
            True,
            False,
            "Ask for each list field once",
        ),
    ],
)
def test_malformed_list_fields_are_refused(
    fields: list[int], marked: bool, revalidate: bool, refusal: str
) -> None:
    request = pb.GetPullRequestListStatsRequest(
        pr_urls=[_PR], pull_request_metadata_sdk=marked, revalidate=revalidate, fields=fields
    )

    with pytest.raises(PullRequestRefused) as refused:
        refuse_unserved_request("GetPullRequestListStats", request)

    assert refused.value.code == Code.INVALID_ARGUMENT
    assert refused.value.message == refusal


def test_every_list_field_once_is_allowed() -> None:
    fields = [
        pb.PULL_REQUEST_LIST_FIELD_TITLE,
        pb.PULL_REQUEST_LIST_FIELD_AUTHOR,
        pb.PULL_REQUEST_LIST_FIELD_REVIEWERS,
        pb.PULL_REQUEST_LIST_FIELD_LABELS,
        pb.PULL_REQUEST_LIST_FIELD_REQUIRED_CHECKS,
    ]

    refuse_unserved_request(
        "GetPullRequestListStats",
        pb.GetPullRequestListStatsRequest(
            pr_urls=[_PR], pull_request_metadata_sdk=True, fields=fields
        ),
    )
