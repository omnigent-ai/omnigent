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
