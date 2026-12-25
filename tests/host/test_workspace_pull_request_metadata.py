"""The host's pull request methods with and without the metadata client's mark.

An unmarked call must run exactly as before: the same ``gh`` commands, as many of them, and
the same answer. A marked one reads with the named account and stamps its answer. Only the
``gh`` process is faked.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from omnigent.api.workspace.v1alpha1 import workspace_pb2 as pb
from omnigent.host import workspace_pull_requests, workspace_service
from omnigent.host.workspace_pull_requests import PullRequestCall, run_pull_request_op
from omnigent.runner import github_resource as github
from omnigent.runner import pull_request_metadata as metadata
from omnigent.runner.session_prs import PullRequestRef
from omnigent.workspace_fs import WorkspaceReader

PR = "https://github.com/example-org/example-repo/pull/7"
TOKEN = "gho_example_active_token_value"

# Every method the metadata client marks, with a request naming the PR.
MARKED_REQUESTS: dict[str, Any] = {
    "GetPullRequest": pb.GetPullRequestRequest(pr_url=PR),
    "UpdateLabels": pb.UpdateLabelsRequest(pr_url=PR, add=["bug"]),
    "UpdateReviewers": pb.UpdateReviewersRequest(pr_url=PR),
    "UpdatePullRequestDetails": pb.UpdatePullRequestDetailsRequest(pr_url=PR, title="Title"),
    "SetPullRequestState": pb.SetPullRequestStateRequest(pr_url=PR, state="closed"),
    "SetPullRequestDraft": pb.SetPullRequestDraftRequest(pr_url=PR, draft=True),
    "MergePullRequest": pb.MergePullRequestRequest(pr_url=PR, merge_method="squash"),
}


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("GH_CONFIG_DIR", str(tmp_path / "gh"))
    for name in ("GH_HOST", "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(github, "_in_sandbox", lambda: False)
    monkeypatch.setattr(github._config, "github_account_preference", lambda _key: None)
    metadata.reset_for_tests()
    metadata.set_host_id("host-1")
    yield
    metadata.reset_for_tests()
    metadata.set_host_id(None)


@pytest.fixture
def gh_calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[list[str], str | None]]:
    """Every ``gh`` the host starts, with the token it was given."""
    calls: list[tuple[list[str], str | None]] = []

    def run(
        argv: list[str], *, cwd: str, timeout: float, env: dict[str, str] | None = None
    ) -> tuple[int | None, str, str]:
        token = (env or {}).get("GH_TOKEN")
        calls.append((argv[1:], token))
        if argv[1:3] == ["auth", "token"]:
            return 0, f"{TOKEN}\n", ""
        if argv[1:3] == ["api", "--hostname"]:
            return 0, "active-user\n", ""
        return 0, json.dumps({"token": token}), ""

    monkeypatch.setattr(github, "_run", run)
    return calls


@pytest.fixture
def ops(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each marked method reads its PR once, with the token its reads would use."""

    def op(reader: WorkspaceReader, _call: PullRequestCall, request: Any) -> dict[str, Any]:
        token = github._pr_token(str(reader.root), PullRequestRef.from_url(request.pr_url))
        _rc, out, _ = github._gh(["api", "repos/x"], cwd=str(reader.root), token=token)
        return {"object": "answer", **json.loads(out)}

    for name in MARKED_REQUESTS:
        monkeypatch.setitem(workspace_pull_requests.PULL_REQUEST_OPS, name, op)


def _run(tmp_path: Path, name: str, request: Any) -> dict[str, Any]:
    return run_pull_request_op(
        name, WorkspaceReader(tmp_path), PullRequestCall(session_id="conv_1"), request
    )


@pytest.mark.parametrize("name", sorted(MARKED_REQUESTS))
def test_an_unmarked_call_runs_exactly_as_today(
    tmp_path: Path, name: str, ops: None, gh_calls: list[tuple[list[str], str | None]]
) -> None:
    answer = _run(tmp_path, name, MARKED_REQUESTS[name])

    assert answer == {"object": "answer", "token": None}
    assert gh_calls == [(["api", "repos/x"], None)]


@pytest.mark.parametrize("name", sorted(MARKED_REQUESTS))
def test_a_marked_call_reads_with_the_named_accounts_token_and_stamps_its_answer(
    tmp_path: Path, name: str, ops: None, gh_calls: list[tuple[list[str], str | None]]
) -> None:
    request = type(MARKED_REQUESTS[name])()
    request.CopyFrom(MARKED_REQUESTS[name])
    request.pull_request_metadata_sdk = True

    answer = _run(tmp_path, name, request)

    stamp = answer.pop(metadata.STAMP_KEY)
    assert answer == {"object": "answer", "token": TOKEN}
    assert (stamp["login"], stamp["account"], stamp["host_id"]) == (
        "active-user",
        "active",
        "host-1",
    )
    assert gh_calls[-1] == (["api", "repos/x"], TOKEN)


def test_the_capability_is_listed_with_pull_requests_where_logins_can_be_named(
    monkeypatch: pytest.MonkeyPatch, gh_calls: list[tuple[list[str], str | None]]
) -> None:
    monkeypatch.setattr("shutil.which", lambda tool: f"/usr/bin/{tool}")
    metadata.reset_for_tests(token_user_flag=True)

    assert metadata.CAPABILITY in workspace_service.capabilities(pull_requests=True)
    assert metadata.REVALIDATE_CAPABILITY in workspace_service.capabilities(pull_requests=True)
    assert metadata.COLD_FILL_CAPABILITY in workspace_service.capabilities(pull_requests=True)
    assert metadata.CAPABILITY not in workspace_service.capabilities(pull_requests=False)
    monkeypatch.setattr(github, "_in_sandbox", lambda: True)
    assert metadata.CAPABILITY not in workspace_service.capabilities(pull_requests=True)
    assert "GetPullRequestListStats" in workspace_service.capabilities(pull_requests=True)


def test_listing_capabilities_without_a_host_id_starts_no_gh(
    monkeypatch: pytest.MonkeyPatch, gh_calls: list[tuple[list[str], str | None]]
) -> None:
    monkeypatch.setattr("shutil.which", lambda tool: f"/usr/bin/{tool}")
    metadata.set_host_id(None)

    assert metadata.CAPABILITY not in workspace_service.capabilities(pull_requests=True)
    assert gh_calls == []


async def test_listing_capabilities_before_the_check_answers_lists_nothing_and_runs_no_gh(
    monkeypatch: pytest.MonkeyPatch, gh_calls: list[tuple[list[str], str | None]]
) -> None:
    """The check runs on its own thread: the event loop never waits on gh for capabilities."""
    monkeypatch.setattr("shutil.which", lambda tool: f"/usr/bin/{tool}")
    started: list[object] = []
    monkeypatch.setattr(metadata, "start_capability_check", lambda: started.append(1))

    assert metadata.CAPABILITY not in workspace_service.capabilities(pull_requests=True)
    assert gh_calls == []
    assert started == [1]


def test_a_marked_list_read_revalidates_or_cold_fills_and_an_unmarked_one_reads_as_today(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.runner import github_lookup, pull_request_cold_fill, pull_request_revalidate

    calls: list[str] = []
    monkeypatch.setattr(
        pull_request_revalidate,
        "revalidate",
        lambda root, request: calls.append("revalidate") or {"object": "list", "data": []},
    )
    monkeypatch.setattr(
        pull_request_cold_fill,
        "cold_fill",
        lambda root, request: calls.append("cold fill") or {"object": "list", "data": []},
    )
    monkeypatch.setattr(
        github_lookup,
        "pull_request_list_stats",
        lambda root, *, pr_urls: calls.append("list") or {"object": "list", "data": []},
    )
    reader, call = WorkspaceReader(tmp_path), PullRequestCall(session_id="conv_1")

    run_pull_request_op(
        "GetPullRequestListStats",
        reader,
        call,
        pb.GetPullRequestListStatsRequest(
            pr_urls=[PR], pull_request_metadata_sdk=True, revalidate=True
        ),
    )
    run_pull_request_op(
        "GetPullRequestListStats",
        reader,
        call,
        pb.GetPullRequestListStatsRequest(
            pr_urls=[PR], pull_request_metadata_sdk=True, fields=[pb.PULL_REQUEST_LIST_FIELD_TITLE]
        ),
    )
    unmarked = run_pull_request_op(
        "GetPullRequestListStats", reader, call, pb.GetPullRequestListStatsRequest(pr_urls=[PR])
    )

    assert calls == ["revalidate", "cold fill", "list"]
    assert unmarked == {"object": "list", "data": []}
