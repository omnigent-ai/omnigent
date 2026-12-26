"""Session PR identity, evidence extraction, and durable concurrent updates."""

from __future__ import annotations

import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from filelock import FileLock

from omnigent.runner import pr_observer
from omnigent.runner.pr_observer import _shell_segments, extract_prs, observe_hook
from omnigent.runner.session_prs import PullRequestRef, SessionPrRegistry
from tests.budgets import budget

A = "https://github.com/example/one/pull/42"
B = "https://github.com/example/two/pull/42"

_MCP_CREATE_SUMMARY = (
    "=== PULL REQUEST CREATED ===\n\n"
    "✓ Successfully created PR #42\n\n"
    f"View PR: {A}\n"
    "Labels: [ai-assisted]\n\n"
    "Next steps:\n  • Assign reviewers\n  • Add labels (if needed)\n  • Monitor CI checks\n"
)

_REST_CREATE_COMMAND = (
    "cd ~/workspace && "
    "HEAD_SHA=$(git rev-parse contributor/docs-test) && "
    'echo "HEAD SHA: $HEAD_SHA" && '
    r"""gh api /repos/example/project-dev/pulls \
  --method POST \
  --field title="docs(readme): clarify repo is a monorepo" \
  --field head="contributor/docs-test" \
  --field base="master" \
  --field body="## Summary
- Adds \"Monorepo\" to the README title as a test PR.

## Test Plan
- N/A — single-word documentation change.

## Demo
N/A

## Type of change
- [x] Documentation / non-breaking change

## Test coverage
- [x] Not applicable

## Coverage notes
Single-word documentation change only.

This pull request and its description were written by an agent." \
  --jq '.html_url' 2>&1"""
)


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/example/one/issues/42",
        "file:///example/one/pull/42",
        "https://token@github.com/example/one/pull/42",
        "https://localhost/example/one/pull/42",
        "https://github.com/../one/pull/42",
        "https://github.com/example/one/pull/0",
    ],
)
def test_invalid_reference(url: str) -> None:
    with pytest.raises(ValueError):
        PullRequestRef.from_url(url)


def test_reference_normalizes_identity() -> None:
    assert (
        PullRequestRef.from_url(
            A.replace("github.com/example/one", "GITHUB.COM/EXAMPLE/ONE") + "/files#diff"
        ).url
        == A
    )


@pytest.mark.parametrize(
    "host",
    [
        "127.0.0.1",
        "git..example.com",
        "-git.example.com",
        "git-.example.com",
        "git_host.example.com",
        "github.com.",
        "gíthub.com",
        pytest.param("a" * 64 + ".example.com", id="overlong-label"),
        pytest.param(".".join(["a" * 63] * 4), id="overlong-host"),
        pytest.param("0" * 100_000, id="large-numeric-host"),
    ],
)
def test_reference_rejects_invalid_hostname(host: str) -> None:
    with pytest.raises(ValueError):
        PullRequestRef.from_url(f"https://{host}/example/one/pull/42")


@pytest.mark.parametrize(
    "host",
    [
        "github.com",
        "git-2.example.internal",
        pytest.param(".".join(["a" * 63] * 3 + ["a" * 61]), id="maximum-dns-length"),
    ],
)
def test_reference_accepts_dns_hostname(host: str) -> None:
    url = f"https://{host}/example/one/pull/42"
    assert PullRequestRef.from_url(url).url == url


@pytest.mark.parametrize(
    "name,args,result,urls",
    [
        ("Bash", {"command": "gh pr create --title test"}, {"stdout": A + "\n"}, [A]),
        ("shell", {"command": "env FOO=bar /usr/bin/gh pr create"}, A, [A]),
        ("exec_command", {"cmd": "bash -lc 'cd /repo && gh pr create'"}, {"output": A}, [A]),
        ("Bash", {"command": "gh pr create; gh pr create -R example/two"}, A + "\n" + B, [A, B]),
        ("Bash", {"command": "gh pr create"}, {"stdout": A, "exit_code": 1}, []),
        ("Bash", {"command": "gh pr create"}, A + "\n[exit code: 1]", []),
        ("Bash", {"command": f"echo '{A}'"}, A, []),
        ("Bash", {"command": "gh pr list"}, A + "\n" + B, []),
        ("Bash", {"command": "gh pr view 42"}, A, []),
        (
            "mcp__custom__create_pull_request",
            {"owner": "example", "repo": "one"},
            {"content": [{"type": "text", "text": json.dumps({"url": A, "body": B})}]},
            [A],
        ),
        (
            "mcp__plugin_my-plugin_gh__create_pull_request",
            {},
            {"structuredContent": {"html_url": B}},
            [B],
        ),
        ("mcp__gh__create_pull_request", {}, {"isError": True, "content": [{"text": A}]}, []),
        ("mcp__gh__list_pull_requests", {}, {"data": [{"url": A}]}, []),
        (
            "mcp__gh__update_pull_request",
            {"owner": "example", "repo": "one", "pullNumber": 42},
            {},
            [A],
        ),
        ("Bash", {"command": "gh pr edit 42 -R example/two --title test"}, "Updated", [B]),
        (
            "Bash",
            {"command": "gh api repos/example/one/pulls -X POST"},
            {"stdout": json.dumps({"html_url": A})},
            [A],
        ),
    ],
)
def test_extract_completed_operations(
    name: str, args: dict, result: object, urls: list[str]
) -> None:
    references, _ = extract_prs(name, args, result)
    assert [ref.url for ref in references] == urls


@pytest.mark.parametrize(
    "command",
    [
        "gh pr view 42 -R example/one --comments",
        "gh pr diff 42 -R example/one",
        "gh pr checks 42 -R example/one",
        "gh pr list --json url",
        "gh pr status --json url",
        "gh pr checkout 42 -R example/one",
        "gh pr comment 42 -R example/one --body test",
        "gh pr review 42 -R example/one --comment --body test",
        "gh pr review -c -R example/one 42 --body test",
        "gh api repos/example/one/pulls/42",
        "gh api repos/example/one/pulls --method GET -f state=open",
        "gh api repos/example/one/pulls/42 -X HEAD",
        "gh api graphql -f query='{ viewer { pullRequests(first: 10) { nodes { url } } } }'",
        "gh api repos/example/one/issues/42/comments -f body=test",
        "gh api repos/example/one/issues/comments/123 -X PATCH -f body=test",
        "gh api repos/example/one/pulls/42/comments -f body=test",
        "gh api repos/example/one/pulls/42/comments/123/replies -f body=test",
        "gh api repos/example/one/pulls/comments/123 -X DELETE",
        "gh api repos/example/one/pulls/42/reviews -f body=test -f event=COMMENT",
        "gh api repos/example/one/pulls/42/reviews/123/events -f event=COMMENT",
        "gh api repos/example/one/pulls/42/reviews -f body=test",
    ],
)
@pytest.mark.parametrize("structured", [False, True])
def test_reads_and_comments_do_not_attach_prs(command: str, structured: bool) -> None:
    result = {"html_url": A, "body": B} if structured else A + "\n" + B
    assert extract_prs("Bash", {"command": command}, result) == ([], False)


@pytest.mark.parametrize(
    "name,extra",
    [
        ("pull_request_read", {"method": "get"}),
        ("get_pull_request", {}),
        ("add_issue_comment", {}),
        ("add_comment_to_pending_review", {}),
        ("create_pull_request_review", {"event": "COMMENT"}),
        ("submit_pending_pull_request_review", {"event": "COMMENT"}),
        ("pull_request_review_write", {"method": "submit_pending", "event": "COMMENT"}),
        ("pull_request_review_write", {"method": "create"}),
    ],
)
def test_mcp_reads_and_comments_do_not_attach_prs(name: str, extra: dict) -> None:
    refs, created = extract_prs(
        f"mcp__github__{name}",
        {"owner": "example", "repo": "one", "pullNumber": 42, **extra},
        {"structuredContent": {"html_url": A}},
    )
    assert refs == []
    assert not created


@pytest.mark.parametrize(
    "ignored",
    [
        "gh pr view 42 -R example/one --json url",
        "gh pr list --json url",
        "gh pr comment 42 -R example/one --body test",
        "gh api repos/example/one/issues/42/comments -f body=test",
    ],
)
@pytest.mark.parametrize("reverse", [False, True])
def test_mixed_reads_and_writes_use_only_write_targets(ignored: str, reverse: bool) -> None:
    commands = [ignored, "gh pr edit 42 -R example/two --title test"]
    refs, created = extract_prs(
        "Bash",
        {"command": "; ".join(reversed(commands) if reverse else commands)},
        {"stdout": json.dumps({"url": A}) + "\n" + B},
    )
    assert [ref.url for ref in refs] == [B]
    assert not created


@pytest.mark.parametrize(
    "read",
    [
        "gh pr diff 42 -R example/one",
        "gh pr view 42 -R example/one",
        "gh pr comment 42 -R example/one --body test",
        "gh api repos/example/one/pulls/42",
    ],
)
@pytest.mark.parametrize("truncated", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
def test_mixed_creation_uses_native_metadata(read: str, truncated: bool, reverse: bool) -> None:
    commands = [read, "gh pr create --title test --body test"]
    stdout = f"diff --git a/README b/README\n@@ -1 +1,2 @@\n {A}\n+fixture = '[exit code: 1]'\n"
    if not truncated:
        stdout += B + "\n"
    refs, created = extract_prs(
        "Bash",
        {
            "command": "cd /workspace && "
            + " && ".join(reversed(commands) if reverse else commands)
        },
        {
            "stdout": stdout,
            "stderr": "",
            "interrupted": False,
            "gitOperation": {"pr": {"number": 42, "url": B, "action": "created"}},
        },
    )
    assert [ref.url for ref in refs] == [B]
    assert created


@pytest.mark.parametrize(
    "metadata",
    [
        None,
        "created",
        {"pr": None},
        {"pr": [B]},
        {"pr": {"url": B}},
        {"pr": {"url": B, "action": "updated"}},
        {"pr": {"url": "not-a-pr", "action": "created"}},
    ],
)
def test_mixed_creation_requires_explicit_metadata(metadata: object) -> None:
    refs, _ = extract_prs(
        "Bash",
        {"command": "gh pr diff 42 && gh pr create"},
        {"stdout": A + "\n" + B, "gitOperation": metadata},
    )
    assert refs == []


@pytest.mark.parametrize("command", ["gh pr view 42", "gh pr comment 42 --body test"])
def test_creation_metadata_does_not_enable_excluded_commands(command: str) -> None:
    refs, created = extract_prs(
        "Bash",
        {"command": command},
        {"gitOperation": {"pr": {"url": A, "action": "created"}}},
    )
    assert refs == []
    assert not created


def test_creation_metadata_requires_a_creation_command() -> None:
    refs, created = extract_prs(
        "Bash",
        {"command": "gh pr edit 42 -R example/two --title test"},
        {"gitOperation": {"pr": {"url": A, "action": "created"}}},
    )
    assert [ref.url for ref in refs] == [B]
    assert not created


def test_mixed_creation_metadata_preserves_explicit_write_targets() -> None:
    refs, created = extract_prs(
        "Bash",
        {"command": "gh pr diff 7; gh pr edit 42 -R example/one; gh pr create"},
        {"gitOperation": {"pr": {"url": B, "action": "created"}}},
    )
    assert {ref.url for ref in refs} == {A, B}
    assert not created


@pytest.mark.parametrize("as_text", [False, True])
def test_creation_metadata_in_stdout_is_not_tool_metadata(as_text: bool) -> None:
    stdout = json.dumps({"gitOperation": {"pr": {"url": A, "action": "created"}}})
    refs, _ = extract_prs(
        "Bash",
        {"command": "gh pr diff 42 && gh pr create"},
        stdout if as_text else {"stdout": stdout},
    )
    assert refs == []


@pytest.mark.parametrize(
    "status",
    [
        {"exit_code": 1},
        {"exitCode": -9},
        {"interrupted": True},
        {"isError": True},
        {"cancelled": True},
        {"session_id": 12, "exit_code": None},
    ],
)
def test_creation_metadata_does_not_override_failed_or_unfinished_calls(status: dict) -> None:
    assert extract_prs(
        "Bash",
        {"command": "gh pr diff 42 && gh pr create"},
        {"gitOperation": {"pr": {"url": A, "action": "created"}}, **status},
    ) == ([], False)


@pytest.mark.parametrize(
    "marker", ["[exit code: 1]", "Process exited with code 2", "[exit code: -9]"]
)
@pytest.mark.parametrize("footer", [False, True])
def test_shell_exit_markers_must_be_footers(marker: str, footer: bool) -> None:
    stdout = f"{B}\n{marker}\n" if footer else f"fixture = '{marker}'\n{B}\n"
    refs, _ = extract_prs("Bash", {"command": "gh pr create"}, {"stdout": stdout})
    assert [ref.url for ref in refs] == ([] if footer else [B])


def test_creation_metadata_preserves_other_write_identities() -> None:
    refs, created = extract_prs(
        "Bash",
        {"command": "gh pr create -R example/one; gh pr create -R example/two"},
        {"stdout": A + "\n" + B, "gitOperation": {"pr": {"url": B, "action": "created"}}},
    )
    assert {ref.url for ref in refs} == {A, B}
    assert created


def test_single_creation_ignores_other_printed_prs() -> None:
    """A printed old PR URL stays out until the deferred lookup verifies it."""
    refs, created = extract_prs(
        "Bash",
        {"command": f"printf '%s\\n' {A} && gh pr create --fill"},
        {"stdout": f"{A}\n{B}\n", "gitOperation": {"pr": {"url": B, "action": "created"}}},
    )
    assert [ref.url for ref in refs] == [B]
    assert created


@pytest.mark.parametrize(
    "command",
    [
        "gh pr close 42 -R example/one",
        "gh pr reopen 42 -R example/one",
        "gh pr ready 42 -R example/one",
        "gh pr merge 42 -R example/one --squash",
        "gh pr update-branch 42 -R example/one",
        "gh pr review 42 -R example/one --approve",
        "gh pr review 42 -R example/one -r --body test",
        "gh api repos/example/one/pulls/42 -X PATCH -f title=test",
        "gh api repos/example/one/pulls/42/merge -X PUT",
        "gh api repos/example/one/pulls/42/reviews -f body=test -f event=APPROVE",
        "gh api repos/example/one/pulls/42/reviews "
        + "--raw-field=body=test --field=event=REQUEST_CHANGES",
        "gh api repos/example/one/pulls/42/reviews/123/events -fevent=APPROVE",
    ],
)
def test_pr_changes_still_use_command_targets(command: str) -> None:
    refs, created = extract_prs("Bash", {"command": command}, "Done.")
    assert [ref.url for ref in refs] == [A]
    assert not created


@pytest.mark.parametrize("redirection", ["2>errors.log", "2>>errors.log", "2>&1", "3<input.txt"])
@pytest.mark.parametrize("target", ["", "2", "42"])
def test_shell_redirection_descriptors_are_not_pr_targets(redirection: str, target: str) -> None:
    refs, created = extract_prs(
        "Bash",
        {"command": f"gh pr merge {target} -R example/one --squash {redirection}"},
        {"exit_code": 0, "stdout": "Done."},
    )
    expected = [f"https://github.com/example/one/pull/{target}"] if target else []
    assert [ref.url for ref in refs] == expected
    assert not created


@pytest.mark.parametrize(
    "command,target",
    [
        ("gh pr ready -R example/one 2>&1", None),
        ("gh pr edit -R example/one 2 >out", "2"),
    ],
)
def test_shell_redirections_preserve_positional_arguments(
    command: str, target: str | None
) -> None:
    refs, created = extract_prs(
        "Bash", {"command": command}, {"exit_code": 0, "stdout": "Updated"}
    )
    expected = [f"https://github.com/example/one/pull/{target}"] if target else []
    assert [ref.url for ref in refs] == expected
    assert not created


@pytest.mark.parametrize("repo", ["comments", "reviews"])
def test_repository_name_does_not_classify_rest_operation(repo: str) -> None:
    url = f"https://github.com/example/{repo}/pull/42"
    refs, created = extract_prs(
        "Bash", {"command": f"gh api repos/example/{repo}/pulls --input request.json"}, url
    )
    assert [ref.url for ref in refs] == [url]
    assert created


@pytest.mark.parametrize(
    "name",
    [
        "create_pull_request_review",
        "submit_pending_pull_request_review",
        "pull_request_review_write",
    ],
)
@pytest.mark.parametrize("event", ["APPROVE", "REQUEST_CHANGES"])
def test_mcp_review_state_changes_still_attach_prs(name: str, event: str) -> None:
    refs, created = extract_prs(
        f"mcp__github__{name}",
        {"owner": "example", "repo": "one", "pullNumber": 42, "event": event},
        "Done.",
    )
    assert [ref.url for ref in refs] == [A]
    assert not created


def test_reads_and_comments_do_not_refresh_existing_associations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    store = SessionPrRegistry("conv_ignored")
    store.record([PullRequestRef.from_url(A)], relationship="created", source="test", timestamp=10)
    original = store.list()
    for index, command in enumerate((f"gh pr view {A}", f"gh pr comment {A} --body test")):
        observe_hook(
            "conv_ignored",
            {
                "hook_event_name": "PostToolUse",
                "tool_name": "Bash",
                "tool_input": {"command": command},
                "tool_response": {"stdout": A + "\n" + B, "exit_code": 0},
                "tool_use_id": f"ignored-{index}",
            },
        )
    assert store.list() == original


def test_independent_repos_and_restart(tmp_path: Path) -> None:
    store = SessionPrRegistry("conv_a", root=tmp_path)
    store.record(
        [PullRequestRef.from_url(A), PullRequestRef.from_url(B)],
        relationship="created",
        source="test",
        observation_id="call1",
        timestamp=10,
    )
    restored = SessionPrRegistry("conv_a", root=tmp_path)
    assert {entry.url for entry in restored.list()} == {A, B}
    restored.record(
        [PullRequestRef.from_url(A)],
        relationship="worked_on",
        source="replay",
        observation_id="call1",
        timestamp=99,
    )
    assert all(entry.last_seen_at == 10 for entry in restored.list())
    assert SessionPrRegistry("conv_b", root=tmp_path).list() == []
    assert store.path.stat().st_mode & 0o777 == 0o600


def test_removal_survives_replay_and_inference(tmp_path: Path) -> None:
    store = SessionPrRegistry("conv_a", root=tmp_path)
    reference = PullRequestRef.from_url(A)
    store.record([reference], relationship="created", source="test")
    store.remove(A)
    store.record([reference], relationship="inferred", source="branch")
    assert store.list() == []
    store.record([reference], relationship="attached", source="user")
    assert [entry.url for entry in store.list()] == [A]


def test_associations_stay_unreported_until_acknowledged(tmp_path: Path) -> None:
    store = SessionPrRegistry("conv_a", root=tmp_path)
    store.record([PullRequestRef.from_url(A)], relationship="created", source="test")
    revision, pending = store.pending_reports()
    assert [entry.url for entry in pending] == [A]
    # A change recorded while that report was in flight survives its acknowledgement.
    store.record([PullRequestRef.from_url(B)], relationship="worked_on", source="test")
    store.mark_reported(revision, [A])
    revision, pending = store.pending_reports()
    assert [entry.url for entry in pending] == [B]
    store.mark_reported(revision, [B])
    assert store.pending_reports()[1] == []
    store.record([PullRequestRef.from_url(A)], relationship="worked_on", source="test")
    store.remove(A)
    assert store.pending_reports()[1] == []


def test_files_from_before_reporting_are_reported_once(tmp_path: Path) -> None:
    store = SessionPrRegistry("conv_a", root=tmp_path)
    store.record([PullRequestRef.from_url(A)], relationship="created", source="test")
    legacy = json.loads(store.path.read_text())
    del legacy["unreported"], legacy["revision"]
    store.path.write_text(json.dumps(legacy))
    revision, pending = store.pending_reports()
    assert [entry.url for entry in pending] == [A]
    store.mark_reported(revision, [A])
    assert store.pending_reports()[1] == []


@pytest.mark.parametrize(
    "cached_title",
    [{}, {"title": "Last known title", "title_checked_at": 20}],
)
def test_title_cache_is_backward_compatible(
    tmp_path: Path, cached_title: dict[str, object]
) -> None:
    store = SessionPrRegistry("conv_a", root=tmp_path)
    store.path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "prs": [
                    {
                        **PullRequestRef.from_url(A).model_dump(),
                        "relationship": "created",
                        "source": "test",
                        "first_seen_at": 10,
                        "last_seen_at": 10,
                        **cached_title,
                    }
                ],
            }
        )
    )
    entry = store.list()[0]
    assert entry.title == cached_title.get("title")
    assert entry.title_checked_at == cached_title.get("title_checked_at", 0)
    assert entry.title_lookup_timed_out is False


def test_title_cache_preserves_order_and_survives_new_observations(tmp_path: Path) -> None:
    store = SessionPrRegistry("conv_a", root=tmp_path)
    store.record([PullRequestRef.from_url(A)], relationship="created", source="test", timestamp=10)
    store.record([PullRequestRef.from_url(B)], relationship="created", source="test", timestamp=20)
    store.update_titles({A: "First", B: "Second"}, timestamp=30)
    assert [entry.url for entry in store.list()] == [B, A]
    assert [entry.last_seen_at for entry in store.list()] == [20, 10]
    store.record(
        [PullRequestRef.from_url(A)], relationship="worked_on", source="test", timestamp=40
    )
    entry = store.list()[0]
    assert entry.url == A
    assert entry.title == "First"
    assert entry.title_checked_at == 30
    assert entry.first_seen_at == 10
    assert entry.relationship == "created"


def test_title_cache_preserves_newer_updates_and_removed_prs(tmp_path: Path) -> None:
    store = SessionPrRegistry("conv_a", root=tmp_path)
    store.record(
        [PullRequestRef.from_url(A), PullRequestRef.from_url(B)],
        relationship="created",
        source="test",
    )
    store.update_titles({A: "New title", B: "Second"}, timestamp=30)
    store.remove(B)
    store.update_titles({A: "Old title", B: "Removed title"}, timestamp=20)
    assert [(entry.url, entry.title) for entry in store.list()] == [(A, "New title")]
    store.update_titles({A: None, B: "Removed title"}, timestamp=40)
    assert [(entry.url, entry.title) for entry in store.list()] == [(A, "New title")]
    assert store.list()[0].title_checked_at == 40
    store.record([PullRequestRef.from_url(B)], relationship="inferred", source="branch")
    assert [entry.url for entry in store.list()] == [A]


def test_title_timeout_preserves_cached_title_and_survives_observations(tmp_path: Path) -> None:
    store = SessionPrRegistry("conv_a", root=tmp_path)
    reference = PullRequestRef.from_url(A)
    store.record([reference], relationship="created", source="test", timestamp=10)
    store.update_titles({A: "Last known title"}, timestamp=20)
    store.update_titles({A: None}, timestamp=30, timed_out_urls={A})

    restored = SessionPrRegistry("conv_a", root=tmp_path)
    entry = restored.list()[0]
    assert entry.title == "Last known title"
    assert entry.title_checked_at == 30
    assert entry.title_lookup_timed_out is True

    restored.record([reference], relationship="worked_on", source="test", timestamp=40)
    entry = restored.list()[0]
    assert entry.title == "Last known title"
    assert entry.title_checked_at == 30
    assert entry.title_lookup_timed_out is True
    assert entry.last_seen_at == 40


@pytest.mark.parametrize(
    "title,timed_out_urls,expected_title",
    [
        ("Fetched title", (), "Fetched title"),
        (None, (), "Last known title"),
        ("Fetched title", (A,), "Fetched title"),
    ],
)
def test_completed_title_lookup_clears_timeout_marker(
    tmp_path: Path, title: str | None, timed_out_urls: tuple[str, ...], expected_title: str
) -> None:
    store = SessionPrRegistry("conv_a", root=tmp_path)
    store.record([PullRequestRef.from_url(A)], relationship="created", source="test", timestamp=10)
    store.update_titles({A: "Last known title"}, timestamp=20)
    store.update_titles({A: None}, timestamp=30, timed_out_urls={A})

    store.update_titles({A: title}, timestamp=40, timed_out_urls=timed_out_urls)

    entry = store.list()[0]
    assert entry.title == expected_title
    assert entry.title_checked_at == 40
    assert entry.title_lookup_timed_out is False


@pytest.mark.parametrize(
    "newer_title,newer_timeouts,older_title,older_timeouts",
    [
        ("Newest title", (), None, (A,)),
        (None, (A,), "Older title", ()),
    ],
)
def test_title_cache_preserves_newer_timeout_marker(
    tmp_path: Path,
    newer_title: str | None,
    newer_timeouts: tuple[str, ...],
    older_title: str | None,
    older_timeouts: tuple[str, ...],
) -> None:
    store = SessionPrRegistry("conv_a", root=tmp_path)
    store.record([PullRequestRef.from_url(A)], relationship="created", source="test", timestamp=10)
    store.update_titles({A: "Last known title"}, timestamp=20)
    store.update_titles({A: newer_title}, timestamp=40, timed_out_urls=newer_timeouts)
    latest = store.list()

    store.update_titles({A: older_title}, timestamp=30, timed_out_urls=older_timeouts)

    assert store.list() == latest


def test_concurrent_writers_preserve_all_prs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Allow serialized durable writes to finish even on a busy CI filesystem.
    monkeypatch.setattr(
        "omnigent.runner.session_prs.FileLock",
        lambda path, **_kwargs: FileLock(path, timeout=budget(10)),
    )

    def write(number: int) -> None:
        store = SessionPrRegistry("conv_a", root=tmp_path)
        store.record(
            [PullRequestRef.from_url(f"https://github.com/example/one/pull/{number}")],
            relationship="created",
            source="test",
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(write, range(1, 17)))
    prs = SessionPrRegistry("conv_a", root=tmp_path).list()
    assert len(prs) == 16
    assert {pr.url for pr in prs} == {
        f"https://github.com/example/one/pull/{number}" for number in range(1, 17)
    }


def test_corruption_is_not_overwritten(tmp_path: Path) -> None:
    store = SessionPrRegistry("conv_a", root=tmp_path)
    store.path.write_text("broken")
    with pytest.raises(ValueError):
        store.record([PullRequestRef.from_url(A)], relationship="created", source="test")
    assert store.path.read_text() == "broken"


def test_hook_uses_bound_omnigent_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    observe_hook(
        "conv_owned",
        {
            "session_id": "provider-session",
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": "gh pr create"},
            "tool_response": {"stdout": A},
            "tool_use_id": "tool_123",
        },
    )
    assert [entry.url for entry in SessionPrRegistry("conv_owned").list()] == [A]
    assert SessionPrRegistry("provider-session").list() == []


@pytest.mark.parametrize(
    "status,exit_code,output_name,tool_use_id,fifo,urls",
    [
        ("completed", 0, "job-1.output", "tool_bg", False, [A]),
        ("failed", 1, "job-1.output", "tool_bg", False, []),
        ("completed", 0, "other-job.output", "tool_bg", False, []),
        ("completed", 0, "job-1.output", "tool_never_backgrounded", False, []),
        ("completed", 0, "job-1.output", "tool_bg", True, []),
    ],
)
def test_a_background_shell_call_is_observed_once_claude_reports_it_finished(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    exit_code: int,
    output_name: str,
    tool_use_id: str,
    fifo: bool,
    urls: list[str],
) -> None:
    """The PR is in the task's output file, which Claude names when the task ends."""
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    output = tmp_path / output_name
    if fifo:
        os.mkfifo(output)
    else:
        output.write_text(f"{A}\n")
    with ThreadPoolExecutor(max_workers=1) as pool:
        monkeypatch.setattr(pr_observer, "_lookup_pool", pool)
        observe_hook(
            "conv_bg",
            {
                "hook_event_name": "PostToolUse",
                "tool_name": "Bash",
                "tool_input": {"command": "gh pr create --fill", "run_in_background": True},
                "tool_response": {"stdout": "", "interrupted": False, "backgroundTaskId": "job-1"},
                "tool_use_id": "tool_bg",
            },
        )
        assert SessionPrRegistry("conv_bg").list() == []
        pr_observer.observe_task_notification(
            "conv_bg",
            f"<task-notification>\n<task-id>job-1</task-id>\n<tool-use-id>{tool_use_id}</tool-use-id>\n"
            f"<output-file>{output}</output-file>\n<status>{status}</status>\n"
            f'<summary>Background command "Open PR" {status} (exit code {exit_code})</summary>\n'
            "</task-notification>",
        )
        pool.submit(lambda: None).result(timeout=budget(5))
    assert [entry.url for entry in SessionPrRegistry("conv_bg").list()] == urls


@pytest.mark.parametrize(
    "command,result,urls",
    [
        (f'gh pr edit -R example/two 42 --body "{A}"', "Updated", [B]),
        (f'gh pr edit --body "{A}"', "Updated", []),
        ("gh pr view || gh pr create", A, []),
        ("gh pr create", {"stdout": A, "metadata": {"exit_code": 1}}, []),
        ("gh pr create", {"output": A, "session_id": 12, "exit_code": None}, []),
        ("gh pr comment -R example/one 42 -b test", "Posted", []),
    ],
)
def test_ambiguous_and_nonterminal_commands(command: str, result: object, urls: list[str]) -> None:
    refs, _ = extract_prs("Bash", {"command": command}, result)
    assert [ref.url for ref in refs] == urls


def test_mixed_operations_do_not_claim_creation() -> None:
    refs, created = extract_prs("Bash", {"command": "gh pr create; gh pr edit 42"}, A)
    assert [ref.url for ref in refs] == [A]
    assert not created


_CREATED_A = {"stdout": A, "gitOperation": {"pr": {"url": A, "action": "created"}}}


@pytest.mark.parametrize(
    "command,result,urls,created",
    [
        pytest.param(
            "cd /worktree && GH_TOKEN=$(gh auth token --user example-user) gh pr create --title t",
            {"stdout": A},
            [A],
            True,
            id="unquoted-substitution-assignment",
        ),
        pytest.param(
            "cat > /tmp/body.md <<'EOF'\n## Summary\nWe don't wait (anymore.\ngh pr view 7\nEOF\n"
            "gh pr create --title t --body-file /tmp/body.md",
            _CREATED_A,
            [A],
            True,
            id="heredoc-body-then-create",
        ),
        pytest.param(
            "cat > /tmp/body.md <<-EOF\n\tIt's done.\n\tEOF\ngh pr create --body-file body.md",
            _CREATED_A,
            [A],
            True,
            id="tab-stripped-heredoc",
        ),
        pytest.param(
            "cat > notes.md <<'EOF'\ngh pr create\nEOF\ngh pr view 42",
            A,
            [],
            False,
            id="heredoc-body-is-not-run",
        ),
        pytest.param(
            f'TOKEN=$(printf token # ) ; gh pr create\n)\nprintf "%s\\n" {A}',
            {"stdout": A},
            [],
            False,
            id="comment-inside-substitution",
        ),
        pytest.param(
            f"cat <<EOF\nwe're not done\\\nEOF\ngh pr create\n{A}\nEOF",
            {"stdout": A},
            [],
            False,
            id="unquoted-heredoc-joins-continued-line",
        ),
        pytest.param(
            "cat <<'EOF'\nwe're not done\\\nEOF\ngh pr create",
            {"stdout": A},
            [A],
            True,
            id="quoted-heredoc-keeps-continued-line",
        ),
        pytest.param(
            # Read as a heredoc, ``shift`` would close a body holding the create.
            "(( count = 8 << shift ))\ngh pr create --title t\nshift",
            {"stdout": A},
            [A],
            True,
            id="arithmetic-shift",
        ),
        pytest.param(
            # Read as a heredoc, the closing ``EOF`` would swallow the create.
            ": ${BODY:-<<EOF }\ngh pr create --title t\nEOF",
            {"stdout": A},
            [A],
            True,
            id="heredoc-text-in-parameter-expansion",
        ),
        pytest.param(
            "cat <<\\\nEOF\ngh pr view 7\nEOF\ngh pr create --title t",
            {"stdout": A},
            [A],
            True,
            id="continued-heredoc-delimiter",
        ),
        pytest.param(
            "cat <<\\\n-EOF\n\tgh pr view 7\n\tEOF\ngh pr create --title t",
            {"stdout": A},
            [A],
            True,
            id="continued-tab-stripping-operator",
        ),
        pytest.param(
            "cat <<EOF\r\ngh pr create\r\nEOF\r\ngh pr view 7",
            {"stdout": A},
            [],
            False,
            id="crlf-heredoc",
        ),
        pytest.param(
            "cat <<'EOF' # PR body\ntext\nEOF\ngh pr create --title t",
            {"stdout": A},
            [A],
            True,
            id="comment-after-heredoc-operator",
        ),
        pytest.param(
            "cat > body.md <<'EOF' # PR body\ntext\nEOF\ngh pr create --body-file body.md",
            _CREATED_A,
            [A],
            True,
            id="comment-after-heredoc-operator-with-metadata",
        ),
        pytest.param(
            # Escapes in a delimiter are not modelled, so the command is lexed as before.
            'cat <<"E\\$OF"\nbody\nE$OF\ngh pr create --title t',
            {"stdout": A},
            [A],
            True,
            id="unsupported-delimiter-uses-plain-lexing",
        ),
    ],
)
def test_create_beside_substitution_and_heredoc(
    command: str, result: object, urls: list[str], created: bool
) -> None:
    refs, was_created = extract_prs("Bash", {"command": command}, result)
    assert [ref.url for ref in refs] == urls
    assert was_created is created


def test_unquoted_substitution_stays_one_exact_token() -> None:
    segments = _shell_segments("GH_TOKEN=$(gh auth token --user me) gh pr create")
    assert [segment.raw_tokens for segment in segments] == [
        ("GH_TOKEN=$(gh auth token --user me)", "gh", "pr", "create")
    ]


def test_heredoc_operator_reads_a_bounded_window(monkeypatch: pytest.MonkeyPatch) -> None:
    scanned: list[int] = []

    class CountingSlices(str):
        def __getitem__(self, key: object) -> str:
            text = str.__getitem__(self, key)  # type: ignore[call-overload]
            scanned.append(len(text))
            return text

    calls: list[int] = []
    original = pr_observer._heredoc_operator_text

    def counting(command: str, start: int) -> tuple[str, bool]:
        calls.append(start)
        return original(CountingSlices(command), start)

    monkeypatch.setattr(pr_observer, "_heredoc_operator_text", counting)
    operators = 500
    # Continuations between operators would make an unbounded reader rescan the line.
    _shell_segments("cat " + ("<<A " + "\\\n" * 50) * operators + "\n")
    assert 0 < len(calls) <= operators
    assert sum(scanned) <= pr_observer._HEREDOC_OPERATOR_LIMIT * len(calls)


@pytest.mark.parametrize("tool_name", ["Bash", "exec_command"])
@pytest.mark.parametrize("structured", [False, True])
def test_auth_switch_before_creating_two_prs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool_name: str, structured: bool
) -> None:
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    for index, url in enumerate((A, B)):
        push = "git push -u origin topic && " if index else ""
        command = (
            "gh auth switch --user example-user 2>/dev/null; cd /worktree && "
            + push
            + '''gh pr create \\
  --title 'README wording' \\
  --body "$(cat <<'EOF'
## Summary
Update `README.md` wording.
EOF
)"'''
        )
        stdout = (
            "remote: https://github.com/example/two/pull/new/topic\nPushed topic\n"
            if index
            else ""
        ) + url
        result = (
            {
                "stdout": stdout,
                "stderr": "Shell cwd was reset to /workspace",
                "interrupted": False,
                "gitOperation": {"pr": {"number": 42, "url": url, "action": "created"}},
            }
            if structured
            else {"content": stdout + "\nShell cwd was reset to /workspace", "is_error": False}
        )
        observe_hook(
            "conv_auth_switch",
            {
                "hook_event_name": "PostToolUse",
                "tool_name": tool_name,
                "tool_input": {"command": command},
                "tool_response": result,
                "tool_use_id": f"create-{index}",
            },
        )
    entries = SessionPrRegistry("conv_auth_switch").list()
    assert {entry.url for entry in entries} == {A, B}
    assert all(entry.relationship == "created" for entry in entries)


@pytest.mark.parametrize(
    "command,result,urls,created",
    [
        ("gh auth status; gh pr create", A, [A], True),
        ("gh auth setup-git && gh pr edit 42 -R example/one", "Updated", [A], False),
        (
            "gh auth switch --user example-user; "
            "gh api repos/example/one/pulls -X POST --jq .html_url",
            A,
            [A],
            True,
        ),
        ("gh auth status", A, [], False),
        ("gh auth switch --user example-user; gh pr list", A, [], False),
        ("gh auth switch --user example-user; gh pr view; gh pr create", A, [], True),
        (
            "gh auth switch --user example-user; gh api repos/example/one/pulls/42; gh pr create",
            A,
            [],
            True,
        ),
        ("gh auth switch --user example-user; gh pr create || true", A, [], False),
        (
            "gh auth switch --user example-user; gh pr create",
            {"stdout": A, "exit_code": 1},
            [],
            False,
        ),
        (
            "gh auth switch --user example-user; gh pr create",
            {"stdout": A, "backgroundTaskId": "pending"},
            [],
            False,
        ),
    ],
)
def test_auth_commands_do_not_supply_pr_evidence(
    command: str, result: object, urls: list[str], created: bool
) -> None:
    refs, was_created = extract_prs("Bash", {"command": command}, result)
    assert [ref.url for ref in refs] == urls
    assert was_created is created


@pytest.mark.parametrize(
    "other",
    [
        "gh repo set-default example/one",
        "gh config set pager cat",
        "gh arbitrary-extension --option value",
        "git push -u origin topic",
        "printf '%s' 'gh pr list'",
    ],
)
@pytest.mark.parametrize("before", [False, True])
@pytest.mark.parametrize(
    "write", ["gh pr create", "gh api repos/example/one/pulls -X POST --jq .html_url"]
)
def test_unrelated_commands_do_not_hide_pr_write(other: str, before: bool, write: str) -> None:
    command = f"{other}; {write}" if before else f"{write}; {other}"
    refs, created = extract_prs("Bash", {"command": command}, {"stdout": A, "exit_code": 0})
    assert [ref.url for ref in refs] == [A]
    assert created


def test_rest_proxy_wrapper() -> None:
    refs, created = extract_prs(
        "mcp__custom__github_write_api_call",
        {"endpoint": "pull_requests.create", "params": {"org": "example", "repo": "one"}},
        {"result": {"html_url": A, "body": B}},
    )
    assert [ref.url for ref in refs] == [A]
    assert created


@pytest.mark.parametrize(
    "result",
    [
        json.dumps({"result": _MCP_CREATE_SUMMARY}),
        {"result": _MCP_CREATE_SUMMARY},
        {"structuredContent": {"result": _MCP_CREATE_SUMMARY}},
        {
            "content": [{"type": "text", "text": json.dumps({"result": _MCP_CREATE_SUMMARY})}],
            "structuredContent": {"result": _MCP_CREATE_SUMMARY},
        },
        A,
        {"result": f"Draft ready: [open pull request]({A})."},
        {"content": [{"type": "text", "text": f"Brouillon disponible : <{A}>"}]},
        {"result": f"Related repository: {B}\nYour pull request: {A}"},
        {"result": {"number": 42}},
        json.dumps({"result": json.dumps({"number": 42, "body": B})}),
    ],
)
def test_write_proxy_create_identity_is_independent_of_wording(result: object) -> None:
    refs, created = extract_prs(
        "mcp__github__github_write_api_call",
        {
            "endpoint": "pull_requests.create",
            "params": {"org": "example", "repo": "one", "branch": "user/topic", "draft": True},
        },
        result,
    )
    assert [ref.url for ref in refs] == [A]
    assert created


@pytest.mark.parametrize(
    "result",
    [
        {"result": _MCP_CREATE_SUMMARY.replace(A, B)},
        {"result": f"Could not create PR. Related PR: {A}", "isError": True},
        {"result": _MCP_CREATE_SUMMARY, "isError": True},
        {"result": _MCP_CREATE_SUMMARY, "success": False},
        {"body": _MCP_CREATE_SUMMARY},
        {"result": {"body": _MCP_CREATE_SUMMARY}},
        {"result": json.dumps({"body": A})},
        {"result": f"Two PRs: {A} and {A.replace('/42', '/99')}"},
        {"result": "https://github.com/example/one/issues/42"},
    ],
)
def test_write_proxy_rejects_failed_or_ambiguous_results(result: object) -> None:
    refs, _ = extract_prs(
        "mcp__github__github_write_api_call",
        {"endpoint": "pull_requests.create", "params": {"org": "example", "repo": "one"}},
        result,
    )
    assert refs == []


@pytest.mark.parametrize("endpoint", ["pull_requests.list", "issues.create", "unknown"])
def test_write_proxy_requires_recognized_pr_operation(endpoint: str) -> None:
    refs, _ = extract_prs(
        "mcp__github__github_write_api_call",
        {"endpoint": endpoint, "params": {"org": "example", "repo": "one"}},
        {"result": _MCP_CREATE_SUMMARY},
    )
    assert refs == []


@pytest.mark.parametrize(
    "name,args,result,urls,created",
    [
        (
            "mcp__github__github_write_api_call",
            {
                "endpoint": "pull_requests.update",
                "params": {"org": "example", "repo": "one", "pull_number": 42},
            },
            "Done.",
            [A],
            False,
        ),
        (
            "mcp__custom__update_pull_request",
            {"owner": "example", "repo": "one", "pullNumber": 42},
            {"url": B, "result": f"Related: {B}"},
            [A],
            False,
        ),
        (
            "mcp__custom__update_pull_request",
            {"owner": "example", "repo": "one", "pullNumber": 42},
            {"isError": True},
            [],
            False,
        ),
        (
            "mcp__custom__update_pull_request",
            {"owner": "example", "repo": "one", "pullNumber": 42},
            {"html_url": A.replace("github.com", "github.example.org")},
            [A.replace("github.com", "github.example.org")],
            False,
        ),
        (
            "mcp__custom__create_pull_request",
            {"owner": "example", "repo": "one"},
            {"content": [{"type": "text", "text": f"Ready! {A}"}]},
            [A],
            True,
        ),
        (
            "mcp__custom__create_pull_request",
            {"owner": "example", "repo": "one"},
            {"html_url": A, "result": f"Based on {A.replace('/42', '/99')}"},
            [A],
            True,
        ),
        (
            "mcp__custom__create_pull_request",
            {"owner": "example", "repo": "one", "body": A},
            "Done.",
            [],
            True,
        ),
        (
            "mcp__custom__list_pull_requests",
            {"owner": "example", "repo": "one"},
            f"Found: {A}",
            [],
            False,
        ),
    ],
)
def test_mcp_structured_identity_and_url_fallback(
    name: str, args: dict, result: object, urls: list[str], created: bool
) -> None:
    refs, was_created = extract_prs(name, args, result)
    assert [ref.url for ref in refs] == urls
    assert was_created is created


@pytest.mark.parametrize("already_created", [False, True])
def test_mcp_update_recovers_missed_pr_without_duplicates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, already_created: bool
) -> None:
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    registry = SessionPrRegistry("conv_recovery")
    if already_created:
        registry.record([PullRequestRef.from_url(A)], relationship="created", source="test")

    def update(repo: str, call_id: str) -> None:
        observe_hook(
            "conv_recovery",
            {
                "hook_event_name": "PostToolUse",
                "tool_name": "mcp__github__github_write_api_call",
                "tool_input": {
                    "endpoint": "pull_requests.update",
                    "params": {"org": "example", "repo": repo, "pull_number": 42},
                },
                "tool_response": {"result": "Done."},
                "tool_use_id": call_id,
            },
        )

    for call_id in ("update-1", "update-1", "update-2"):
        update("one", call_id)
    entries = registry.list()
    assert [entry.url for entry in entries] == [A]
    assert entries[0].relationship == ("created" if already_created else "worked_on")

    update("two", "update-3")
    assert {entry.url for entry in registry.list()} == {A, B}


@pytest.mark.parametrize("failed", [False, True])
async def test_runner_shell_dispatch_records_only_success(tmp_path, monkeypatch, failed) -> None:
    from omnigent.runner import tool_dispatch

    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    output = A + ("\n[exit code: 1]" if failed else "\n")

    async def shell(*_args, **_kwargs):
        return output

    monkeypatch.setattr(tool_dispatch, "_execute_os_env_tool", shell)
    result = await tool_dispatch.execute_tool(
        tool_name="sys_os_shell",
        arguments=json.dumps({"command": "gh pr create"}),
        conversation_id="conv_dispatch",
        agent_spec=None,
    )
    assert result == output
    assert [pr.url for pr in SessionPrRegistry("conv_dispatch").list()] == ([] if failed else [A])


@pytest.mark.parametrize(
    "command,urls",
    [
        ("gh issue create --title pr edit --body ignored", []),
        ("gh -R example/two pr edit 42 --title new", [B]),
        (
            "GH_HOST=github.example.org gh pr edit 42 -R example/one",
            [A.replace("github.com", "github.example.org")],
        ),
        ("gh pr create || true", []),
    ],
)
def test_gh_subcommand_and_host(command: str, urls: list[str]) -> None:
    refs, _ = extract_prs("Bash", {"command": command}, A if not urls else "Updated")
    assert [pr.url for pr in refs] == urls


@pytest.mark.parametrize(
    "result,graphql",
    [
        ({"backgroundTaskId": "job-1"}, False),
        ({"status": "running"}, False),
        ({"interrupted": True}, False),
        ({"exit_code": 1}, False),
        ({"exit_code": None, "session_id": "still-running"}, False),
        ({"exit_code": 1}, True),
    ],
)
def test_unsuccessful_shell_does_not_attach_target(result: dict, graphql: bool) -> None:
    command, output = (
        (
            "gh api graphql -f 'query=mutation { createPullRequest(input: {}) "
            "{ pullRequest { url } } }'",
            json.dumps({"data": {"createPullRequest": {"pullRequest": {"url": A}}}}),
        )
        if graphql
        else (f"gh pr edit {A} --title new", A)
    )
    refs, _ = extract_prs("exec_command", {"cmd": command}, {**result, "stdout": output})
    assert refs == []


@pytest.mark.parametrize(
    "commands,urls,created",
    [
        (["gh api repos/example/one/pulls/42 --jq .html_url", "gh pr create"], [], True),
        (["gh pr view 42 --repo example/one", "gh pr create"], [], True),
        (["gh api repos/example/one/pulls -X POST", "gh pr edit 42"], [A, B], False),
        (
            ["gh api repos/example/one/pulls -X POST", "gh api repos/example/two/pulls/42"],
            [],
            True,
        ),
        (
            ["gh api repos/example/one/pulls -X POST", "gh api repos/example/two/pulls -X POST"],
            [A, B],
            True,
        ),
        (["gh api repos/example/one/pulls -X POST", "gh pr create"], [A, B], True),
        (["gh api repos/example/one/pulls -X POST --jq .body", "gh pr create"], [], True),
    ],
)
@pytest.mark.parametrize("reverse", [False, True])
def test_combined_operations_keep_prs_without_misattributing_creation(
    commands: list[str], urls: list[str], created: bool, reverse: bool
) -> None:
    refs, was_created = extract_prs(
        "Bash",
        {"command": "; ".join(reversed(commands) if reverse else commands)},
        A + "\n" + B,
    )
    assert {ref.url for ref in refs} == set(urls)
    assert was_created is created


def test_gitlab_identity_jq_compound_output_remains_unattributed() -> None:
    refs, created = extract_prs(
        "Bash",
        {
            "command": "glab api projects/example%2Fone/merge_requests -X POST "
            "--hostname gitlab.com --jq .web_url; gh pr create"
        },
        "https://gitlab.com/example/one/-/merge_requests/7\n" + A,
    )
    assert refs == []
    assert created


@pytest.mark.parametrize(
    "content_command,target,created",
    [
        (
            "glab api projects/example%2Fone/merge_requests -X POST "
            "--hostname gitlab.com --jq .description",
            None,
            True,
        ),
        (
            "glab api projects/example%2Fone/merge_requests/7 -X PUT "
            "--hostname gitlab.com --jq .description",
            "https://gitlab.com/example/one/-/merge_requests/7",
            False,
        ),
        (
            "az repos pr create --org https://dev.azure.com/example "
            "-p project -r repo --query description",
            None,
            True,
        ),
        (
            "az repos pr update --id 7 --org https://dev.azure.com/example "
            "-p project -r repo --query description",
            "https://dev.azure.com/example/project/_git/repo/pullrequest/7",
            False,
        ),
    ],
)
@pytest.mark.parametrize("reverse", [False, True])
def test_graphql_with_other_providers_content_preserves_only_explicit_targets(
    content_command: str, target: str | None, created: bool, reverse: bool
) -> None:
    graphql = (
        "gh api graphql -f 'query=mutation { createPullRequest(input: {}) "
        "{ pullRequest { url } } }' --jq .data.createPullRequest.pullRequest.url"
    )
    commands = [graphql, content_command]
    refs, was_created = extract_prs(
        "Bash",
        {"command": "; ".join(reversed(commands) if reverse else commands)},
        A + "\n" + B,
    )
    assert [ref.url for ref in refs] == ([target] if target else [])
    assert was_created is created


@pytest.mark.parametrize(
    "result",
    [
        {"html_url": A + "#issuecomment-123", "body": B},
        {"stdout": json.dumps({"html_url": A + "#issuecomment-123", "body": B})},
        A + "#issuecomment-123",
        f"Comment posted: [view]({A}#issuecomment-123)",
        {"body": B},
        {"html_url": A.replace("/pull/", "/issues/") + "#issuecomment-123"},
        {"stdout": A, "exit_code": 1},
        {"stdout": A, "interrupted": True},
        {"stdout": A, "backgroundTaskId": "pending"},
    ],
)
def test_rest_comment_ignores_pr_identity(result: object) -> None:
    refs, created = extract_prs(
        "Bash",
        {"command": f"gh api repos/example/one/issues/42/comments -f body='{B}'"},
        result,
    )
    assert refs == []
    assert not created


@pytest.mark.parametrize(
    "command",
    ["gh pr view 42 --json url,body", "gh api repos/example/one/pulls/42"],
)
def test_pr_reads_ignore_structured_identity(command: str) -> None:
    refs, created = extract_prs(
        "Bash", {"command": command}, {"stdout": json.dumps({"url": A, "body": B})}
    )
    assert refs == []
    assert not created


@pytest.mark.parametrize(
    "result,urls",
    [
        (f"Fix typo\n\nSupersedes {B}.\nView this pull request on GitHub: {A}", []),
        (f"posted: [view]({A}#issuecomment-9)", []),
        (f"See {B} for background\n{A}", [A]),
    ],
)
def test_rendered_output_requires_complete_url_line(result: str, urls: list[str]) -> None:
    refs, created = extract_prs("Bash", {"command": "gh pr edit 42 --title test"}, result)
    assert [ref.url for ref in refs] == urls
    assert not created


@pytest.mark.parametrize(
    "command",
    [
        "gh pr edit 42 -R example/one --title test",
        f"gh pr merge {A} --squash",
        "gh auth status; gh pr edit -R example/one 42 --title test; gh config set pager cat",
        "gh pr review 42 -R example/one --approve",
        "gh api repos/example/one/pulls/42 -X PATCH --jq .body",
        "gh api repos/example/one/pulls/42/reviews -f event=APPROVE",
    ],
)
def test_known_target_excludes_prs_mentioned_in_output(command: str) -> None:
    refs, created = extract_prs(
        "Bash",
        {"command": command},
        {"stdout": f"Supersedes {B}\n{B}\nView this pull request on GitHub: {A}"},
    )
    assert [ref.url for ref in refs] == [A]
    assert not created


@pytest.mark.parametrize(
    "command",
    [
        "gh pr diff",
        "gh pr diff 42",
        "gh api repos/example/one/pulls -X POST --jq .body",
        "gh api repos/example/one/pulls --jq '.[].body'",
        "gh api repos/example/one/issues/42/comments --jq .body",
        "gh pr view 42 --json body --jq .body",
        "gh pr list --json body --jq '.[] | .body'",
    ],
)
@pytest.mark.parametrize("output", [B, json.dumps({"url": B})])
def test_content_only_output_does_not_supply_pr_identity(command: str, output: str) -> None:
    refs, _ = extract_prs("Bash", {"command": command}, {"stdout": output})
    assert refs == []


def test_single_operation_prefers_structured_identity_over_text() -> None:
    refs, created = extract_prs(
        "Bash",
        {"command": "gh pr create"},
        {"structuredContent": {"html_url": A}, "stdout": B},
    )
    assert [ref.url for ref in refs] == [A]
    assert created


def test_plain_text_fallback_accepts_only_complete_url_lines() -> None:
    refs, _ = extract_prs(
        "Bash",
        {"command": "gh pr edit 42 --title test; gh pr create"},
        {
            "stdout": (
                f"Supersedes {A}\n+{A}\n[view]({A})\n"
                f'42{A}\n"{A}" is mentioned\n{A}#comment is mentioned\n{B}\n'
            )
        },
    )
    assert [ref.url for ref in refs] == [B]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("second_json", [False, True])
def test_compound_output_preserves_json_identities_and_url_lines(
    reverse: bool, second_json: bool
) -> None:
    other = "https://github.com/unrelated/repo/pull/7"
    commands = ["gh api repos/example/one/pulls -X POST", "gh pr create -R example/two"]
    outputs = [json.dumps({"html_url": A, "body": other}, indent=2), B]
    if second_json:
        commands[1] = "gh api repos/example/two/pulls -X POST"
        outputs[1] = json.dumps({"html_url": B, "body": other})
    if reverse:
        commands.reverse()
        outputs.reverse()
    refs, created = extract_prs(
        "Bash",
        {"command": "; ".join(commands)},
        {"stdout": "Preparing PRs\n" + "\n".join(outputs) + "\nShell cwd was reset"},
    )
    assert {ref.url for ref in refs} == {A, B}
    assert created


@pytest.mark.parametrize("envelope", [False, True])
def test_rest_create_with_jq_and_multiline_shell(envelope: bool) -> None:
    url = "https://github.com/example/project-dev/pull/123"
    output = f"HEAD SHA: {'a' * 40}\n{url}\n"
    result = {"stdout": output, "exit_code": 0} if envelope else output
    refs, created = extract_prs("Bash", {"command": _REST_CREATE_COMMAND}, result)
    assert [pr.url for pr in refs] == [url]
    assert created


@pytest.mark.parametrize(
    "command,result,urls,created",
    [
        ("gh api /repos/example/one/pulls -X POST --jq .html_url", A, [A], True),
        (
            "gh api /repos/example/one/pulls -X POST --jq .html_url",
            {"stdout": A, "output": A, "exit_code": 0},
            [A],
            True,
        ),
        ("gh api -XPOST --jq=.html_url repos/example/one/pulls", A, [A], True),
        ("gh api /repos/example/one/pulls -f title=test -q .html_url", A, [A], True),
        (
            "gh api /repos/example/one/pulls --method POST",
            {"stdout": json.dumps({"html_url": A})},
            [A],
            True,
        ),
        ("gh api /repos/example/one/pulls/42 -X PATCH --jq .html_url", A, [A], False),
        ("gh api /repos/example/one/pulls/42 --jq .html_url", A, [], False),
        ("gh api /repos/example/one/pulls -X GET -f title=test --jq .html_url", A, [], False),
        ("gh api /repos/example/one/pulls --jq '.[].html_url'", A + "\n" + B, [], False),
        (
            "gh api /repos/example/one/pulls/99 -X PATCH --jq .body",
            A,
            [A.replace("/42", "/99")],
            False,
        ),
        (
            "gh api --input /repos/example/one/pulls -X POST "
            "/repos/example/one/issues --jq .html_url",
            A,
            [A],
            False,
        ),
        (
            "gh api /repos/example/one/pulls -X POST --jq .html_url",
            {"stdout": A, "exit_code": 1},
            [],
            False,
        ),
    ],
)
def test_rest_url_projection(command: str, result: object, urls: list[str], created: bool) -> None:
    refs, was_created = extract_prs("Bash", {"command": command}, result)
    assert [pr.url for pr in refs] == urls
    if urls:
        assert was_created is created


@pytest.mark.parametrize("quote,created", [('"', True), ("'", False)])
def test_shell_continuation_respects_quoting(quote: str, created: bool) -> None:
    command = f"gh api {quote}/repos/example/one/pul\\\nls{quote} -X POST --jq .html_url"
    refs, was_created = extract_prs("Bash", {"command": command}, A)
    assert [pr.url for pr in refs] == [A]
    assert was_created is created


def test_an_array_literal_is_not_a_command_for_pr_attribution() -> None:
    refs, was_created = extract_prs(
        "Bash",
        {"command": "cmd=(gh pr create --fill)\necho https://github.com/example/one/pull/41"},
        "https://github.com/example/one/pull/41\n",
    )
    assert refs == []
    assert was_created is False
    # An escaped quote inside an array element does not end its quoted region.
    segments = _shell_segments('msg=("say \\"hi\\"") && gh pr view 41')
    assert [segment.invocation_tokens for segment in segments] == [("gh", "pr", "view", "41")]
    # A line continuation inside the array or the definition does not change what runs.
    url_output = "https://github.com/example/one/pull/41\n"
    for command in ("cmd=\\\n(gh pr create --fill)\necho https://github.com/example/one/pull/41",):
        refs, was_created = extract_prs("Bash", {"command": command}, url_output)
        assert refs == []
        assert was_created is False


def test_an_uncalled_function_body_is_not_a_command_for_pr_attribution() -> None:
    refs, was_created = extract_prs(
        "Bash",
        {"command": "f() (gh pr create --fill)\necho https://github.com/example/one/pull/41"},
        "https://github.com/example/one/pull/41\n",
    )
    assert refs == []
    assert was_created is False
    # A continuation inside the name's parentheses does not change what runs.
    refs, was_created = extract_prs(
        "Bash",
        {"command": "f(\\\n) (gh pr create --fill)\necho https://github.com/example/one/pull/41"},
        "https://github.com/example/one/pull/41\n",
    )
    assert refs == []
    assert was_created is False
    # Escaping hides the definition from the outer text, but the decoded shell still defines it.
    refs, was_created = extract_prs(
        "Bash",
        {
            "command": "bash -c f\\(\\)\\ \\(gh\\ pr\\ create\\); echo https://github.com/example/one/pull/41"
        },
        "https://github.com/example/one/pull/41\n",
    )
    assert refs == []
    assert was_created is False


def test_a_function_called_before_its_definition_is_not_run() -> None:
    refs, was_created = extract_prs(
        "Bash",
        {
            "command": "f; f() { gh pr create --fill; }; "
            "echo https://github.com/example/one/pull/41"
        },
        "https://github.com/example/one/pull/41\n",
    )
    assert refs == []
    assert was_created is False


@pytest.mark.parametrize("operator", ["&&", "||", "|"])
def test_a_newline_after_an_operator_continues_the_command(operator: str) -> None:
    # A newline after an operator gives the same checkouts as a space.
    inline = f"true {operator} cd b; git status"
    continued = f"true {operator}\n  cd b\ngit status"
    expected = pr_observer._git_checkouts("Bash", {"command": inline}, {}, "/repo")
    assert pr_observer._git_checkouts("Bash", {"command": continued}, {}, "/repo") == expected


def test_a_pipeline_stage_cd_does_not_affect_the_parent_when_continued() -> None:
    assert pr_observer._git_checkouts("Bash", {"command": "cd b |\n git push"}, {}, "/repo") == [
        "/repo"
    ]


def test_a_process_substitution_keeps_the_explicit_repository() -> None:
    refs, was_created = extract_prs(
        "Bash",
        {"command": "gh pr edit 41 --body-file <(printf x) -R example/other"},
        "",
    )
    assert [ref.url for ref in refs] == ["https://github.com/example/other/pull/41"]
    assert was_created is False


def test_a_nested_substitution_quote_is_not_a_command_for_pr_attribution() -> None:
    refs, was_created = extract_prs(
        "Bash",
        {"command": "printf '%s\\n' \"$(printf '\"(gh pr create)\"')\""},
        "https://github.com/example/one/pull/41\n",
    )
    assert refs == []
    assert was_created is False


def test_a_pattern_with_parentheses_is_not_a_command_for_pr_attribution() -> None:
    # An extended glob is a pattern for printf, not a command that runs.
    refs, was_created = extract_prs(
        "Bash",
        {
            "command": "bash -O extglob -c \"printf '%s\\n' @(gh pr create)\"; "
            "echo https://github.com/example/one/pull/41"
        },
        "https://github.com/example/one/pull/41\n",
    )
    assert refs == []
    assert was_created is False


def test_a_long_operator_free_command_lexes_in_bounded_time() -> None:
    # The lexer rebuilt its prefix per character before, which took about 20 seconds here.
    command = "echo " * 19_999 + "x"
    start = time.perf_counter()
    items = pr_observer._shell_items(command)
    assert items is not None and len(items) == 1
    assert time.perf_counter() - start < 5
    # Continuation whitespace after an operator must not rescan the chunk.
    continued = "true && " + " \n" * 49_990 + "true"
    start = time.perf_counter()
    assert pr_observer._shell_items(continued) is not None
    assert time.perf_counter() - start < 5


def test_redirect_ampersand_stays_in_its_word_and_the_pipeline_still_splits() -> None:
    segments = _shell_segments("gh pr create --title x 2>&1 | tail -2")
    assert [segment.invocation_tokens for segment in segments] == [
        ("gh", "pr", "create", "--title", "x", "2>&1"),
        ("tail", "-2"),
    ]
    # An escaped ``>`` is a literal, so the ``&`` after it still separates commands.
    escaped = _shell_segments("printf \\>& gh pr view 41")
    assert [segment.invocation_tokens for segment in escaped] == [
        ("printf", ">"),
        ("gh", "pr", "view", "41"),
    ]


@pytest.mark.parametrize(
    "command,words",
    [
        pytest.param(
            "printf '%s' '(' gh pr view 41",
            ["printf", "%s", "(", "gh", "pr", "view", "41"],
            id="quoted-parenthesis",
        ),
        pytest.param(
            "printf '%s' ';' '|' '&&' '||' gh pr view 41",
            ["printf", "%s", ";", "|", "&&", "||", "gh", "pr", "view", "41"],
            id="quoted-separators",
        ),
        pytest.param(
            "printf \\( gh pr view 41",
            ["printf", "(", "gh", "pr", "view", "41"],
            id="escaped-parenthesis",
        ),
    ],
)
def test_quoted_operator_characters_do_not_split_a_simple_command(
    command: str, words: list[str]
) -> None:
    assert [segment.invocation_tokens for segment in _shell_segments(command)] == [tuple(words)]


@pytest.mark.parametrize(
    "tool_name,tool_input,cwd,result,checkouts",
    [
        pytest.param(
            "Bash",
            {"command": "cd ~/w/topic && git pp 2>&1 | tail -3"},
            "/repo",
            {},
            [str(Path("~/w/topic").expanduser())],
            id="claude-cd-to-worktree",
        ),
        pytest.param(
            "Bash",
            {"command": "cd sub && git push -q"},
            "/repo",
            {},
            ["/repo/sub"],
            id="relative-cd",
        ),
        pytest.param(
            "Bash", {"command": "git -C /w/topic pp"}, None, {}, ["/w/topic"], id="git-dash-C"
        ),
        pytest.param(
            "exec_command",
            {"cmd": "git push", "workdir": "topic"},
            "/w",
            {},
            ["/w/topic"],
            id="codex-workdir",
        ),
        pytest.param(
            "sys_os_shell",
            {"command": "cd /elsewhere && git pp"},
            None,
            {"stdout": "", "stderr": "", "exit_code": 0, "cwd": "/workspace"},
            ["/workspace"],
            id="runner-shell-uses-its-reported-cwd",
        ),
        pytest.param("Bash", {"command": "cd /w/topic && make"}, "/repo", {}, [], id="no-git"),
        pytest.param("Bash", {"command": "git pp"}, None, {}, [], id="no-known-directory"),
        pytest.param(
            "Bash",
            {"command": "cd /w/topic || exit 1\ngit pp"},
            "/repo",
            {},
            ["/w/topic"],
            id="or-exit-fallback-keeps-the-cd-directory",
        ),
        pytest.param(
            "Bash",
            {"command": "false || cd /w/topic; git pp"},
            "/repo",
            {},
            ["/repo", "/w/topic"],
            id="or-fallback-that-continues-may-run-in-either-directory",
        ),
        pytest.param(
            "Bash",
            {"command": 'cd "$HOME/w" || exit 1\ngit pp'},
            "/repo",
            {},
            [],
            id="or-with-dynamic-directory-is-unknown",
        ),
        pytest.param(
            "Bash",
            {"command": "(cd /w/topic && git pp)"},
            "/repo",
            {},
            ["/w/topic"],
            id="subshell-cd-applies-inside-the-subshell",
        ),
        pytest.param(
            "Bash",
            {"command": "(cd /w/topic); git pp"},
            "/repo",
            {},
            ["/repo"],
            id="subshell-cd-does-not-leak-out",
        ),
        pytest.param(
            "Bash",
            {"command": 'bash -c "cd /w/topic"; git pp'},
            "/repo",
            {},
            ["/repo"],
            id="nested-shell-cd-does-not-leak-out",
        ),
        pytest.param(
            "Bash",
            {"command": 'eval "cd /w/topic"; git pp'},
            "/repo",
            {},
            ["/w/topic"],
            id="eval-cd-stays-in-this-shell",
        ),
        pytest.param(
            "Bash",
            {"command": "cd /w/topic || exit 1 && git pp"},
            "/repo",
            {},
            ["/w/topic"],
            id="or-exit-then-and-keeps-the-success-path",
        ),
        pytest.param(
            "Bash",
            {"command": "false && exit 1; git pp"},
            "/repo",
            {},
            ["/repo"],
            id="skipped-and-exit-keeps-the-failure-path",
        ),
        pytest.param(
            "Bash",
            {"command": "exit 0 | cat; git pp"},
            "/repo",
            {},
            ["/repo"],
            id="exit-in-a-pipeline-does-not-end-the-parent-shell",
        ),
        pytest.param(
            "Bash",
            {"command": "cd /w/topic | cat; git pp"},
            "/repo",
            {},
            ["/repo"],
            id="cd-in-a-pipeline-does-not-reach-the-parent-shell",
        ),
        pytest.param(
            "Bash",
            {"command": 'printf "%s\\n" "(" git pp'},
            "/repo",
            {},
            [],
            id="quoted-parenthesis-is-a-word-not-a-subshell",
        ),
        pytest.param(
            "Bash",
            {"command": 'printf "(" && git pp'},
            "/repo",
            {},
            ["/repo"],
            id="quoted-parenthesis-before-a-real-git-call",
        ),
        pytest.param(
            "Bash",
            {"command": "false || cd a; false || cd b; false || cd c; git pp"},
            "/repo",
            {},
            ["/repo", "/repo/a", "/repo/b", "/repo/a/b"],
            id="eight-possible-directories-are-tracked",
        ),
        pytest.param(
            "Bash",
            {"command": "false || cd a; false || cd b; false || cd c; false || cd d; git pp"},
            "/repo",
            {},
            [],
            id="more-than-eight-possible-directories-give-up",
        ),
        pytest.param(
            "Bash",
            {
                "command": "git pp; false || cd a; false || cd b; false || cd c; "
                "false || cd d; git pp"
            },
            "/repo",
            {},
            ["/repo"],
            id="checkouts-found-before-the-cap-are-kept",
        ),
        pytest.param(
            "Bash",
            {"command": " || ".join(f"cd d{index}" for index in range(14)) + "; git pp"},
            "/repo",
            {},
            ["/repo/d0"],
            id="chained-or-cd-stays-linear",
        ),
        pytest.param(
            "Bash",
            {"command": "if false; then exit 1; fi; cd /w/a; git pp"},
            "/repo",
            {},
            ["/w/a"],
            id="exit-in-an-unexecuted-branch-does-not-end-tracking",
        ),
        pytest.param(
            "Bash",
            {"command": 'x=("a\\"b") && cd /w/a && git pp'},
            "/repo",
            {},
            ["/w/a"],
            id="escaped-quote-inside-an-array-keeps-the-cd",
        ),
        pytest.param(
            "Bash",
            {"command": "cd /work/repo >| /tmp/output && git pp"},
            "/start",
            {},
            ["/work/repo"],
            id="noclobber-redirect-keeps-the-cd",
        ),
        pytest.param(
            "Bash",
            {"command": "(case x in x) cd /a;; esac); git status"},
            "/start",
            {},
            ["/start"],
            id="case-pattern-paren-does-not-close-the-subshell",
        ),
        pytest.param(
            "Bash",
            {"command": "printf \\>& git -C /b status"},
            "/start",
            {},
            ["/b"],
            id="escaped-greater-then-ampersand-is-a-separator",
        ),
        pytest.param(
            "Bash",
            {"command": "printf \\>| git -C /b status"},
            "/start",
            {},
            ["/b"],
            id="escaped-greater-then-pipe-is-a-separator",
        ),
        pytest.param(
            "Bash",
            {"command": "(cd /tmp && echo a\\ #)\ngit status"},
            "/",
            {},
            ["/"],
            id="literal-hash-does-not-end-the-subshell",
        ),
        pytest.param(
            "Bash",
            {"command": "(cd /tmp && echo $(echo x)#)\ngit status"},
            "/",
            {},
            ["/"],
            id="literal-hash-after-a-substitution-does-not-end-the-subshell",
        ),
        pytest.param(
            "Bash",
            {"command": "[[ git =~ (git) ]]"},
            "/repo",
            {},
            [],
            id="double-bracket-pattern-parentheses-are-not-a-subshell",
        ),
        pytest.param(
            "Bash",
            {"command": "cd /w/topic && git pp |& tail -3; git status"},
            "/repo",
            {},
            ["/w/topic"],
            id="bash-pipe-ampersand-does-not-restore-the-directory",
        ),
        pytest.param(
            "Bash",
            {"command": "! cd / || git status"},
            "/tmp",
            {},
            [],
            id="negated-cd-is-not-tracked",
        ),
        pytest.param(
            "Bash",
            {"command": "printf '%s\\n' \"$(printf '\"(git -C /wrong status)\"')\""},
            "/start",
            {},
            [],
            id="nested-substitution-quotes-are-not-a-git-call",
        ),
        pytest.param(
            "Bash",
            {"command": "e'v'al \"cd /w/topic\"; git pp"},
            "/start",
            {},
            ["/w/topic"],
            id="quoted-eval-stays-in-this-shell",
        ),
        pytest.param(
            "Bash",
            {"command": "e\\val 'cd /w/topic'; git pp"},
            "/start",
            {},
            ["/w/topic"],
            id="escaped-eval-stays-in-this-shell",
        ),
        pytest.param(
            "Bash",
            {"command": "echo $[ (git) ]"},
            "/tmp",
            {},
            [],
            id="legacy-arithmetic-is-not-a-git-call",
        ),
        pytest.param(
            "Bash",
            {"command": "(case x in\n x) cd /a ;;\nesac\n); git status"},
            "/start",
            {},
            ["/start"],
            id="multiline-case-pattern-paren-does-not-close-the-subshell",
        ),
        pytest.param(
            "Bash",
            {"command": "f() (cd /other && git status); git status"},
            "/start",
            {},
            ["/start"],
            id="uncalled-function-body-runs-nothing",
        ),
        pytest.param(
            "Bash",
            {"command": "f() { cd /other && git status; }; git status"},
            "/start",
            {},
            ["/start"],
            id="uncalled-brace-function-body-runs-nothing",
        ),
        pytest.param(
            "Bash",
            {"command": "f() (cd /other); f; git status"},
            "/start",
            {},
            ["/start"],
            id="called-subshell-function-keeps-its-boundary",
        ),
        pytest.param(
            "Bash",
            {"command": "f() { cd /w; git push; }; cd /other || f"},
            "/start",
            {},
            [],
            id="skipped-function-body-runs-nothing",
        ),
        pytest.param(
            "Bash",
            {"command": "f() { cd /w; }; f | cat; git status"},
            "/start",
            {},
            ["/start"],
            id="function-in-a-pipeline-stays-in-its-child",
        ),
        pytest.param(
            "Bash",
            {"command": "case $x in a) cd /a;; git) echo;; esac"},
            "/start",
            {},
            [],
            id="case-pattern-words-are-not-commands",
        ),
        pytest.param(
            "Bash",
            {"command": "(if true; then case $x in a) cd /a;; esac; fi); git status"},
            "/start",
            {},
            ["/start"],
            id="case-after-then-keeps-the-subshell",
        ),
        pytest.param(
            "Bash",
            {"command": "(( git = 1 ))"},
            "/start",
            {},
            [],
            id="arithmetic-command-is-not-a-git-call",
        ),
        pytest.param(
            "Bash",
            {"command": "cd /w/topic 2>&1 && git pp"},
            "/repo",
            {},
            ["/w/topic"],
            id="stream-redirect-before-and-keeps-the-cd",
        ),
        pytest.param(
            "Bash",
            {"command": "cd /w/topic && make 2>&1; git pp"},
            "/repo",
            {},
            ["/w/topic"],
            id="stream-redirect-in-a-command-keeps-the-cd",
        ),
        pytest.param(
            "Bash",
            {"command": "cd /w/topic &>/dev/null; git pp"},
            "/repo",
            {},
            ["/w/topic"],
            id="ampersand-redirect-keeps-the-cd",
        ),
        pytest.param(
            "Bash",
            {"command": "cd /w/topic && git pp 2>&1 | tail -3"},
            "/repo",
            {},
            ["/w/topic"],
            id="pipeline-after-a-redirect-keeps-the-cd",
        ),
        pytest.param(
            "Bash",
            {"command": "M=/w/topic; cd $M && git pp 2>&1 | tail -15"},
            "/repo",
            {},
            ["/w/topic"],
            id="cd-to-a-variable-assigned-a-literal-path",
        ),
        pytest.param(
            "Bash",
            {"command": 'export M="/w/topic"; cd "${M}" && git pp'},
            "/repo",
            {},
            ["/w/topic"],
            id="cd-to-an-exported-quoted-variable",
        ),
        pytest.param(
            "Bash",
            {"command": "M=/w/one; M=/w/two; cd $M && git pp"},
            "/repo",
            {},
            [],
            id="variable-given-two-values-is-unknown",
        ),
        pytest.param(
            "Bash",
            {"command": "M=/w/topic git -C $M pp"},
            "/repo",
            {},
            [],
            id="assignment-prefix-does-not-expand-in-its-own-command",
        ),
    ],
)
def test_shell_calls_infer_the_pr_of_each_checkout_they_ran_git_in(
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    tool_input: dict[str, object],
    cwd: str | None,
    result: dict[str, str],
    checkouts: list[str],
) -> None:
    from omnigent.runner import pr_resource

    inferred: list[tuple[str, str]] = []
    # Records requests only; pr_resource's own tests cover what inference does with them.
    monkeypatch.setattr(pr_resource, "infer_checkout_pr", lambda *call: inferred.append(call))
    with ThreadPoolExecutor(max_workers=1) as pool:
        monkeypatch.setattr(pr_observer, "_lookup_pool", pool)
        pr_observer.observe_tool_completion(
            "conv_infer",
            tool_name=tool_name,
            arguments=tool_input,
            result=json.dumps(result) if tool_name == "sys_os_shell" else result,
            cwd=cwd,
        )
    assert inferred == [("conv_infer", checkout) for checkout in checkouts]
