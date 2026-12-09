"""PR reads and comments must not create session PR associations.

Session PR tracking observes completed shell calls on the runner
(``omnigent/runner/pr_observer.py``) and surfaces associated PRs in the
web UI: the workspace rail's Pull Requests tab shows a "Session pull request"
picker and the composer status line links the selected PR. Reported bug:
tool completions that merely *read* a pull request (``gh pr view``, a
``gh api`` GET) or *comment* on one (``gh pr comment``) associate that PR
with the session, so unrelated review activity pollutes the session's PR
selector. Only creation, edits, merges, and approvals should be tracked.

These tests drive the real journey end to end — a live server + runner
executes the agent's shell command for real (a PATH-stubbed ``gh`` prints
gh's canonical output for each subcommand, so no GitHub access is needed;
the observer only ever sees the command string and its output) — and
assert the *correct* behavior: a session that only reads or comments on a
PR has no PR associations afterwards. The three read/comment shapes fail
on the affected build (the picker lists ``example/one #42``); the
``gh pr create`` control passes, pinning that the fix must suppress
reads/comments without also suppressing creation tracking.
"""

from __future__ import annotations

import gzip
import io
import json
import shutil
import subprocess
import tarfile
import uuid
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import Locator, Page, expect

from tests._helpers.server_runner import ServerRunner, server_runner
from tests._helpers.session import bind_session_runner, post_session_bundle
from tests.e2e_ui.conftest import (
    configure_mock_llm,
    open_right_rail,
    set_fallback_mock_llm,
)
from tests.e2e_ui.github._gh_shim import (
    clear_gh_logs,
    refuse_gh_calls_from,
    refused_gh_calls,
    stack_env,
    unexpected_gh_calls,
    write_allowlisted_gh,
)

_PR_URL = "https://github.com/example/one/pull/42"
_COMPOSER = "Send a message…"
_ASSISTANT = '[data-testid="message-bubble"][data-role="assistant"]'
_WORKING = '[data-testid="working-indicator"]'

# The per-fixture model gives each test an isolated mock-LLM queue.
_AGENT_YAML = """\
name: {name}
prompt: |
  You are a deterministic test assistant. When asked about a pull request
  you run a shell command against it, then confirm.

executor:
  model: {model}
  harness: openai-agents

os_env:
  type: caller_process
  cwd: {cwd}
  sandbox:
    type: none
"""

# Stands in for the real gh CLI on PATH: prints gh's canonical output for
# each command the tests run — the PR URL for ``pr view`` and ``pr create``,
# the comment permalink for ``pr comment``, and the pull request JSON for an
# ``api`` read — and succeeds, exactly what a real successful call shows.
# Any other call fails and is recorded, so the test sees it.
_PR_API_JSON = json.dumps(
    {
        "url": "https://api.github.com/repos/example/one/pulls/42",
        "html_url": _PR_URL,
        "number": 42,
        "state": "open",
    }
)
# The runner's own gh reads, refused as a signed-out gh would and only when the runner process
# itself makes them: whether gh is signed in, and the linked PR's details (any ``--json``
# fields). The PR stays linked when they fail, which the tests check.
_RUNNER_GH_REFUSED = [["auth", "status"], ["auth", "status", "--json", "hosts"]]
_RUNNER_GH_REFUSED_PREFIXES = [["pr", "view", "42", "-R", "github.com/example/one", "--json"]]
_GH_ANSWERS = [
    (["pr", "view", "42", "-R", "example/one"], _PR_URL),
    (
        ["pr", "comment", "42", "-R", "example/one", "--body", "Looks good"],
        f"{_PR_URL}#issuecomment-1",
    ),
    (["api", "repos/example/one/pulls/42"], _PR_API_JSON),
    (["pr", "create", "--title", "Example", "--body", "Example"], _PR_URL),
]

# The reported read/comment shapes that must not associate the PR, plus the
# creation shape that must keep associating it. The leading PATH export only
# makes the stubbed gh resolvable; it adds no gh clause.
_PREFIX = 'export PATH="{stub}:$PATH"; cd {worktree} && '
_READ_COMMENT_COMMANDS = {
    "read-pr-view": _PREFIX + "gh pr view 42 -R example/one",
    "comment-pr-comment": _PREFIX + "gh pr comment 42 -R example/one --body 'Looks good'",
    "read-rest-api-get": _PREFIX + "gh api repos/example/one/pulls/42",
}
_CREATE_COMMAND = _PREFIX + "gh pr create --title 'Example' --body 'Example'"


def _agent_bundle(name: str, model: str, cwd: str) -> bytes:
    """Gzip-tar the agent YAML for multipart upload."""
    yaml_text = _AGENT_YAML.format(name=name, model=model, cwd=cwd)
    buf = io.BytesIO()
    with (
        gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w") as tar,
    ):
        data = yaml_text.encode()
        info = tarfile.TarInfo(name=f"{name}.yaml")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _git(*args: str) -> None:
    subprocess.run(["git", *args], check=True, capture_output=True)


@pytest.fixture(scope="module")
def pr_probe_stack(
    built_spa: None, mock_llm_server_url: str, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[tuple[ServerRunner, Path]]:
    """One server and runner for this file, with the runner's own allow-listed gh first on PATH.

    The runner's gh reads then meet the allow-list too, never the gh of the machine running the
    tests. Each test clears the runner gh's logs and works in its own workspace under the
    runner's, where the runner runs gh for that test's session.
    """
    root = tmp_path_factory.mktemp("pr-read-comment-stack")
    # The runner's own gh, apart from the agent's, so it can refuse only the runner's reads.
    runner_gh = root / "runner-bin"
    write_allowlisted_gh(
        runner_gh,
        [],
        refused=_RUNNER_GH_REFUSED,
        refused_prefixes=_RUNNER_GH_REFUSED_PREFIXES,
    )
    runtime = root / "runtime"
    runtime.mkdir()
    workspaces = root / "workspaces"
    workspaces.mkdir()
    env = stack_env(runner_gh, runtime, mock_llm_server_url)
    with server_runner(runtime, base_env=env, workspace=workspaces) as stack:
        stack.start_runner()
        assert stack.runner is not None
        refuse_gh_calls_from(runner_gh, stack.runner.pid)
        yield stack, runner_gh


@pytest.fixture
def pr_probe_session(
    pr_probe_stack: tuple[ServerRunner, Path],
) -> Iterator[tuple[str, str, str, Path, Path, Path]]:
    """An isolated runner-bound session whose workspace can run the commands.

    The workspace holds a ``stub-bin/gh`` for PATH and a ``worktree`` git
    repo, so the agent's command runs from a realistic checkout without any
    GitHub access.
    """
    stack, runner_gh = pr_probe_stack
    clear_gh_logs(runner_gh)
    ws = stack.workspace / uuid.uuid4().hex[:8]
    ws.mkdir()
    stub = ws / "stub-bin"
    stub.mkdir()
    write_allowlisted_gh(stub, _GH_ANSWERS)
    worktree = ws / "worktree"
    _git("init", "-q", "-b", "topic", str(worktree))
    _git(
        "-C",
        str(worktree),
        "-c",
        "user.email=e2e@example.com",
        "-c",
        "user.name=e2e",
        "commit",
        "--allow-empty",
        "-q",
        "-m",
        "init",
    )

    name = f"pr_assoc_probe_{uuid.uuid4().hex[:8]}"
    model = f"pr-assoc-probe-{uuid.uuid4().hex[:8]}"
    create_resp = post_session_bundle(
        httpx.post,
        f"{stack.base_url}/v1/sessions",
        _agent_bundle(name, model, "."),
        metadata={"workspace": str(ws)},
        timeout=30.0,
    )
    create_resp.raise_for_status()
    session_id = create_resp.json()["session_id"]
    try:
        bind_session_runner(httpx.patch, stack.base_url, session_id, stack.runner_id, timeout=30.0)
        yield (stack.base_url, session_id, model, stub, worktree, runner_gh)
    finally:
        httpx.delete(f"{stack.base_url}/v1/sessions/{session_id}", timeout=10.0)
        shutil.rmtree(ws, ignore_errors=True)


def _drive_shell_turn(
    page: Page,
    base_url: str,
    session_id: str,
    model: str,
    mock_url: str,
    command: str,
    prompt: str,
    reply: str,
) -> None:
    """Run one agent turn whose only tool call executes *command* for real."""
    # Configure both responses together because reconfiguring a queue resets it.
    configure_mock_llm(
        mock_url,
        [
            {
                "tool_calls": [
                    {
                        "call_id": "call_gh",
                        "name": "sys_os_shell",
                        "arguments": json.dumps({"command": command}),
                    }
                ]
            },
            {"text": reply},
        ],
        key=model,
    )
    set_fallback_mock_llm(mock_url, model, "Done.")

    page.goto(f"{base_url}/c/{session_id}")
    composer = page.get_by_placeholder(_COMPOSER)
    expect(composer).to_be_visible(timeout=30_000)
    composer.fill(prompt)
    page.get_by_role("button", name="Send", exact=True).click()
    expect(page.locator(_ASSISTANT).last).to_contain_text(reply, timeout=60_000)
    expect(page.locator(_WORKING)).to_have_count(0, timeout=60_000)


def _open_github_panel(page: Page) -> Locator:
    """Reload like a returning user, open the rail, and select the Pull Requests tab."""
    page.reload()
    expect(page.get_by_placeholder(_COMPOSER)).to_be_visible(timeout=30_000)
    open_right_rail(page)
    rail = page.get_by_role("complementary", name="Workspace")
    rail.get_by_role("tab", name="Pull Requests").click()
    # The "Link a PR" affordance renders once the panel's info request has
    # settled (with or without tracked PRs), so waiting on it keeps negative
    # assertions from passing vacuously against a still-loading panel.
    expect(rail.get_by_role("button", name="Link a PR").first).to_be_visible(timeout=30_000)
    return rail


@pytest.mark.parametrize("shape", list(_READ_COMMENT_COMMANDS), ids=list(_READ_COMMENT_COMMANDS))
def test_read_or_comment_does_not_associate_pr(
    page: Page,
    pr_probe_session: tuple[str, str, str, Path, Path, Path],
    mock_llm_server_url: str,
    shape: str,
) -> None:
    """Reading or commenting on a PR leaves the session without associations."""
    base_url, session_id, model, stub, worktree, runner_gh = pr_probe_session
    command = _READ_COMMENT_COMMANDS[shape].format(stub=stub, worktree=worktree)
    _drive_shell_turn(
        page,
        base_url,
        session_id,
        model,
        mock_llm_server_url,
        command,
        "Take a look at PR 42 in example/one.",
        "Reviewed the pull request.",
    )

    rail = _open_github_panel(page)
    # A read/comment must leave the session unassociated: no session-PR
    # picker in the Pull Requests tab and no composer status-line PR link.
    expect(rail.get_by_role("list", name="Pull requests")).to_have_count(0)
    expect(page.get_by_test_id("composer-pr-link")).to_have_count(0)
    # The registry itself must stay empty — a hidden association would still
    # resurface in pickers and defaults later.
    info = httpx.get(
        f"{base_url}/v1/sessions/{session_id}/resources/github",
        timeout=30.0,
    )
    info.raise_for_status()
    prs = info.json().get("prs", [])
    assert prs == [], f"read/comment associated PRs: {[pr['url'] for pr in prs]}"
    assert unexpected_gh_calls(stub) == []
    assert unexpected_gh_calls(runner_gh) == []


def test_created_pr_remains_tracked(
    page: Page,
    pr_probe_session: tuple[str, str, str, Path, Path, Path],
    mock_llm_server_url: str,
) -> None:
    """Control: ``gh pr create`` still associates its PR with the session."""
    base_url, session_id, model, stub, worktree, runner_gh = pr_probe_session
    command = _CREATE_COMMAND.format(stub=stub, worktree=worktree)
    _drive_shell_turn(
        page,
        base_url,
        session_id,
        model,
        mock_llm_server_url,
        command,
        "Open a pull request for this change.",
        "Opened the pull request.",
    )

    rail = _open_github_panel(page)
    expect(rail.get_by_role("link", name="Open the PR on GitHub")).to_have_attribute(
        "href", _PR_URL, timeout=30_000
    )
    expect(page.get_by_test_id("composer-pr-link")).to_have_accessible_name("#42")
    assert unexpected_gh_calls(stub) == []
    assert unexpected_gh_calls(runner_gh) == []
    # The runner's reads reach its own gh. The runner is the file's, so a late read for the
    # previous test's session could count here too; this checks the wiring, not this session.
    assert refused_gh_calls(runner_gh), "the runner's gh reads didn't reach its allow-listed gh"
