"""A PR created after a same-call ``gh auth switch`` is still tracked.

Session PR tracking observes completed shell calls on the runner
(``omnigent/runner/pr_observer.py``) and surfaces created PRs in the web UI:
the composer status line's ``#<pr>`` link and the workspace rail's Pull Requests
tab. Reported bug: when the successful ``gh pr create`` call also contains
an unrelated ``gh auth switch`` (with or without an intervening ``git
push``), the observer's mixed-operation guard rejects the whole call and
the created PR is never associated with the session.

These tests drive the real journey end to end — a live server + runner
executes the agent's shell command for real (a PATH-stubbed ``gh`` prints
gh's canonical PR-create success output, so no GitHub access is needed; the
observer only ever sees the command string and its output) — and assert the
*correct* behavior: the created PR appears in the UI. The two
``auth-switch`` shapes fail on the affected build; the control shape
passes, isolating the failure to the mixed-operation guard rather than the
tracking pipeline.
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
from playwright.sync_api import Page, expect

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

_PR_URL = "https://github.com/example/project/pull/42"
_COMPOSER = "Send a message…"
_ASSISTANT = '[data-testid="message-bubble"][data-role="assistant"]'
_WORKING = '[data-testid="working-indicator"]'

# The per-fixture model gives each test an isolated mock-LLM queue.
_AGENT_YAML = """\
name: {name}
prompt: |
  You are a deterministic test assistant. When asked to open a pull request
  you run a shell command that creates it, then confirm.

executor:
  model: {model}
  harness: openai-agents

os_env:
  type: caller_process
  cwd: {cwd}
  sandbox:
    type: none
"""

# Stands in for the real gh CLI on PATH: prints gh's canonical PR-create
# success output (the standalone PR URL) and succeeds for the ``auth switch``
# setup, exactly what a real successful call shows. Any other call fails and
# is recorded, so the test sees it even where a command ignores gh's status.
# The runner's own gh reads, refused as a signed-out gh would and only when the runner process
# itself makes them: whether gh is signed in, and the linked PR's details (any ``--json``
# fields). The PR stays linked when they fail, which the tests check.
_RUNNER_GH_REFUSED = [["auth", "status"], ["auth", "status", "--json", "hosts"]]
_RUNNER_GH_REFUSED_PREFIXES = [["pr", "view", "42", "-R", "github.com/example/project", "--json"]]
_GH_ANSWERS = [
    (["auth", "switch", "--user", "example-user"], ""),
    (["pr", "create", "--title", "Example", "--body", "Example"], _PR_URL),
]

# The reported failing command shapes, plus the same command without the
# unrelated ``gh auth switch`` as the pipeline control. The leading PATH
# export only makes the stubbed gh resolvable; it adds no gh clause.
_PR_CREATE = "gh pr create --title 'Example' --body 'Example'"
_COMMANDS = {
    "control-pr-create-alone": 'export PATH="{stub}:$PATH"; cd {worktree} && ' + _PR_CREATE,
    "auth-switch-then-pr-create": (
        'export PATH="{stub}:$PATH"; gh auth switch --user example-user 2>/dev/null; '
        "cd {worktree} && " + _PR_CREATE
    ),
    "auth-switch-push-then-pr-create": (
        'export PATH="{stub}:$PATH"; gh auth switch --user example-user 2>/dev/null; '
        "cd {worktree} && git push -u origin topic && " + _PR_CREATE
    ),
}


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
    root = tmp_path_factory.mktemp("pr-auth-switch-stack")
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
    repo on branch ``topic`` with a local bare ``origin``, so the push
    shape runs offline.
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
    _git("init", "-q", "--bare", str(ws / "origin.git"))
    _git("-C", str(worktree), "remote", "add", "origin", str(ws / "origin.git"))

    name = f"pr_track_probe_{uuid.uuid4().hex[:8]}"
    model = f"pr-track-probe-{uuid.uuid4().hex[:8]}"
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


@pytest.mark.parametrize("shape", list(_COMMANDS), ids=list(_COMMANDS))
def test_created_pr_is_tracked(
    page: Page,
    pr_probe_session: tuple[str, str, str, Path, Path, Path],
    mock_llm_server_url: str,
    shape: str,
) -> None:
    """A successful ``gh pr create`` associates its PR with the session."""
    base_url, session_id, model, stub, worktree, runner_gh = pr_probe_session
    command = _COMMANDS[shape].format(stub=stub, worktree=worktree)
    # Configure both responses together because reconfiguring a queue resets it.
    configure_mock_llm(
        mock_llm_server_url,
        [
            {
                "tool_calls": [
                    {
                        "call_id": "call_create_pr",
                        "name": "sys_os_shell",
                        "arguments": json.dumps({"command": command}),
                    }
                ]
            },
            {"text": "Opened the pull request."},
        ],
        key=model,
    )
    set_fallback_mock_llm(mock_llm_server_url, model, "Done.")

    page.goto(f"{base_url}/c/{session_id}")
    composer = page.get_by_placeholder(_COMPOSER)
    expect(composer).to_be_visible(timeout=30_000)
    composer.fill("Open a pull request for this change.")
    page.get_by_role("button", name="Send", exact=True).click()
    expect(page.locator(_ASSISTANT).last).to_contain_text(
        "Opened the pull request.", timeout=60_000
    )
    expect(page.locator(_WORKING)).to_have_count(0, timeout=60_000)

    # A fresh load reads the tracked-PR state the way a returning user does.
    page.reload()
    expect(page.get_by_placeholder(_COMPOSER)).to_be_visible(timeout=30_000)
    open_right_rail(page)
    rail = page.get_by_role("complementary", name="Workspace")
    rail.get_by_role("tab", name="Pull Requests").click()
    # The created PR remains linked even when its details cannot load.
    expect(rail.get_by_role("link", name="Open the PR on GitHub")).to_have_attribute(
        "href", _PR_URL, timeout=30_000
    )
    expect(page.get_by_test_id("composer-pr-link")).to_have_accessible_name("#42")
    assert unexpected_gh_calls(stub) == []
    assert unexpected_gh_calls(runner_gh) == []
    # The runner's reads reach its own gh. The runner is the file's, so a late read for the
    # previous test's session could count here too; this checks the wiring, not this session.
    assert refused_gh_calls(runner_gh), "the runner's gh reads didn't reach its allow-listed gh"
