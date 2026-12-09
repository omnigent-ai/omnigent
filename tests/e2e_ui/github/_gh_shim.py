"""A PATH-first ``gh`` stand-in and the checkout, stack and session built around it.

The Pull Requests panel shells out to ``gh`` in the session workspace. Tests that
need a deterministic PR own their server and runner and put this shim first on
their PATH; git, the runner's PR resolution and the SPA all run normally.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

import httpx
from playwright.sync_api import Locator, Page, expect

from dev.repro_env.runtime import isolated_env
from tests._helpers.session import bind_session_runner, bundle_files, post_session_bundle
from tests.e2e_ui.conftest import open_right_rail

# The start of every ``gh`` stand-in: its ``config.json``, its arguments, and ``finish``, which
# logs the call and its exit code to ``gh-calls.log`` and answers with ``out`` (a line),
# ``text`` (as is) and ``err``.
GH_STAND_IN_PRELUDE = """import json, re, sys
from pathlib import Path

root = Path(__file__).parent
args = sys.argv[1:]
config = json.loads((root / "config.json").read_text())


def finish(rc, out="", err="", text=None):
    with (root / "gh-calls.log").open("a") as log:
        print(json.dumps({"args": args, "rc": rc}), file=log)
    if out:
        print(out)
    if text is not None:
        sys.stdout.write(text)
    if err:
        print(err, file=sys.stderr)
    sys.exit(rc)

"""

# Serves the PR from ``config.json`` beside it and logs every call to ``gh-calls.log``.
GH_SHIM = (
    GH_STAND_IN_PRELUDE
    + """
pr = config["pr"]
repo = config["repo"]

if args[:2] == ["auth", "status"]:
    account = {"login": "contributor", "active": True, "state": "success"}
    if "--json" in args:
        finish(0, json.dumps({"hosts": {"github.com": [account]}}))
    finish(0, "github.com\\n  Logged in to github.com account contributor")
if args[:2] == ["repo", "view"]:
    finish(0, json.dumps({"nameWithOwner": repo}))
if args[:3] == ["repo", "set-default", "--view"]:
    finish(0, repo)
if args[:2] == ["repo", "set-default"]:
    finish(0)
if args[:2] == ["pr", "view"]:
    json_at = args.index("--json") if "--json" in args else -1
    fields = args[json_at + 1].split(",") if 0 <= json_at < len(args) - 1 else []
    if "statusCheckRollup" in fields and config["checks_error"]:
        finish(1, err=config["checks_error"])
    finish(0, json.dumps({name: pr[name] for name in fields if name in pr}))
if args[:2] == ["pr", "diff"]:
    finish(0, "")
if args[:1] == ["api"] and len(args) > 1 and re.fullmatch(
    f"repos/{re.escape(repo)}/commits/[0-9a-f]{{40}}/pulls", args[1]
):
    row = {"number": pr["number"], "state": "open", "html_url": pr["url"],
           "base": {"repo": {"full_name": repo}}}
    finish(0, json.dumps([row]))
if args[:1] == ["api"] and args[-1].startswith(f"repos/{repo}/pulls/{pr['number']}/files"):
    finish(0, "[[]]" if "--slurp" in args else "[]")
finish(1, err="gh shim: unexpected command " + json.dumps(args))
"""
)


def install_gh_stand_in(binary: Path, script: str, config: dict[str, Any]) -> Path:
    """Install ``script`` as ``gh`` in ``binary``, answering from ``config``; return its path.

    ``script`` starts with :data:`GH_STAND_IN_PRELUDE`. The call log starts empty.
    """
    binary.mkdir(parents=True, exist_ok=True)
    (binary / "config.json").write_text(json.dumps(config))
    (binary / "gh-calls.log").write_text("")
    impl = binary / "gh_impl.py"
    impl.write_text(script)
    gh = binary / "gh"
    gh.write_text("#!/bin/sh\nexec " + shlex.join([sys.executable, str(impl)]) + ' "$@"\n')
    gh.chmod(0o755)
    return gh


def gh_calls(binary: Path) -> list[dict[str, Any]]:
    """Every call the stand-in in ``binary`` answered, in order, with its exit code."""
    lines = (binary / "gh-calls.log").read_text().splitlines()
    return [json.loads(line) for line in lines if line]


def write_gh_shim(
    binary: Path, *, repo: str, pr: dict[str, Any], checks_error: str | None = None
) -> Path:
    """Install the ``gh`` stand-in into ``binary`` and return its path.

    ``pr`` is the ``gh pr view`` object for the branch's PR in ``repo``.
    ``checks_error`` makes a ``pr view`` that asks for ``statusCheckRollup`` fail
    with that stderr, as gh does for a token without the Checks permission.
    """
    return install_gh_stand_in(
        binary, GH_SHIM, {"repo": repo, "pr": pr, "checks_error": checks_error}
    )


# Answers only the exact argv listed in ``answers.json``. Refuses ``refused.json``'s calls as a
# signed-out gh would, but only when the process that ran gh has the recorded ``pid``.
# Logs and fails anything else.
ALLOWLISTED_GH = """import json, os, sys
from pathlib import Path

root = Path(__file__).parent
args = sys.argv[1:]
for allowed, out in json.loads((root / "answers.json").read_text()):
    if args == allowed:
        if out:
            print(out)
        sys.exit(0)
refused = json.loads((root / "refused.json").read_text())
listed = args in refused["exact"] or any(args[: len(p)] == p for p in refused["prefixes"])
# The wrapper execs this script, so its parent is the process that ran gh.
if listed and refused["pid"] is not None and os.getppid() == refused["pid"]:
    with (root / "refused-gh.log").open("a") as log:
        print(json.dumps({"args": args, "cwd": os.getcwd(), "ppid": os.getppid()}), file=log)
    print("You are not logged into any GitHub hosts.", file=sys.stderr)
    sys.exit(1)
with (root / "unexpected-gh.log").open("a") as log:
    print(json.dumps(args), file=log)
print("gh stub: unexpected command " + json.dumps(args), file=sys.stderr)
sys.exit(1)
"""


def write_allowlisted_gh(
    binary: Path,
    answers: list[tuple[list[str], str]],
    *,
    refused: list[list[str]] | None = None,
    refused_prefixes: list[list[str]] | None = None,
) -> Path:
    """Install a ``gh`` into ``binary`` that prints each listed argv's output and fails the rest.

    A ``refused`` argv, or one starting with a ``refused_prefixes`` entry, fails as a signed-out
    gh does and is recorded for :func:`refused_gh_calls`, but only once
    :func:`refuse_gh_calls_from` has named the process allowed to make it, and only when that
    process ran gh itself. A runner runs gh directly, so its own calls have the runner as their
    parent, while an agent's call comes from the shell running its command: a different process,
    whatever the command or its environment says. Any other call is recorded for
    :func:`unexpected_gh_calls`, so a test can fail on it even when the command that made it
    ignores gh's exit status.
    """
    binary.mkdir(parents=True, exist_ok=True)
    (binary / "answers.json").write_text(json.dumps([[list(args), out] for args, out in answers]))
    refusals = {
        "exact": [list(args) for args in refused or []],
        "prefixes": [list(prefix) for prefix in refused_prefixes or []],
        "pid": None,
    }
    (binary / "refused.json").write_text(json.dumps(refusals))
    impl = binary / "gh_allowlist.py"
    impl.write_text(ALLOWLISTED_GH)
    gh = binary / "gh"
    gh.write_text("#!/bin/sh\nexec " + shlex.join([sys.executable, str(impl)]) + ' "$@"\n')
    gh.chmod(0o755)
    return gh


def refuse_gh_calls_from(binary: Path, pid: int) -> None:
    """Let the allow-listed ``gh`` in ``binary`` refuse its listed calls when ``pid`` runs it."""
    config = binary / "refused.json"
    config.write_text(json.dumps({**json.loads(config.read_text()), "pid": pid}))


def clear_gh_logs(binary: Path) -> None:
    """Forget the calls the allow-listed ``gh`` in ``binary`` has recorded so far."""
    for name in ("unexpected-gh.log", "refused-gh.log"):
        (binary / name).unlink(missing_ok=True)


def _logged(log: Path) -> list[Any]:
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text().splitlines() if line]


def unexpected_gh_calls(binary: Path) -> list[list[str]]:
    """Each argv the allow-listed ``gh`` in ``binary`` didn't expect, oldest first."""
    return _logged(binary / "unexpected-gh.log")


def refused_gh_calls(binary: Path) -> list[dict[str, Any]]:
    """The calls the allow-listed ``gh`` in ``binary`` refused: ``args``, ``cwd`` and ``ppid``."""
    return _logged(binary / "refused-gh.log")


def make_checkout(workspace: Path, *, branch: str, remote: str) -> None:
    """A one-commit checkout on ``branch`` whose ``origin`` remote is ``remote``."""
    for args in (
        ["init", "-q", "-b", branch, str(workspace)],
        [
            "-C",
            str(workspace),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "--allow-empty",
            "-qm",
            "Initial",
        ],
        # Avoid racing the startup cache probe against the test's real commit.
        ["-C", str(workspace), "config", "core.untrackedCache", "true"],
        ["-C", str(workspace), "remote", "add", "origin", remote],
    ):
        result = subprocess.run(["git", *args], capture_output=True, text=True)
        if result.returncode != 0:
            raise RuntimeError(f"git {shlex.join(args)} failed: {result.stderr.strip()}")


def stack_env(binary: Path, runtime: Path, model_url: str) -> dict[str, str]:
    """Server/runner env: the shim first on PATH and no managed-sandbox marker."""
    env = isolated_env(dict(os.environ), runtime)
    env.pop("IS_SANDBOX", None)
    env.update(
        PATH=f"{binary}{os.pathsep}{os.environ['PATH']}",
        OPENAI_API_KEY="mock-key",
        OPENAI_BASE_URL=f"{model_url}/v1",
    )
    return env


def create_session(base_url: str, runner_id: str, workspace: Path) -> str:
    """A runner-bound single-agent session whose workspace is ``workspace``."""
    model = f"pr-checks-{uuid.uuid4().hex[:8]}"
    spec = f"""name: pr-checks
prompt: Run the requested shell command and report completion.
executor:
  model: {model}
  harness: openai-agents
os_env:
  type: caller_process
  cwd: .
  sandbox:
    type: none
"""
    response = post_session_bundle(
        httpx.post,
        f"{base_url}/v1/sessions",
        bundle_files({"pr-checks.yaml": spec.encode()}),
        metadata={"workspace": str(workspace)},
        timeout=30,
    )
    response.raise_for_status()
    session_id = response.json()["session_id"]
    bind_session_runner(httpx.patch, base_url, session_id, runner_id, timeout=30)
    return session_id


def open_pull_requests_tab(page: Page, base_url: str, session_id: str) -> Locator:
    """Open the session, select the Workspace rail's Pull Requests tab, return the rail."""
    page.add_init_script("window.localStorage.setItem('omnigent:default-workspace-panel', 'open')")
    page.goto(f"{base_url}/c/{session_id}")
    expect(page.get_by_label("Message the agent")).to_be_visible(timeout=30_000)
    open_right_rail(page)
    rail = page.get_by_role("complementary", name="Workspace")
    rail.get_by_role("tab", name="Pull Requests").click()
    expect(rail.get_by_text("Loading pull requests…")).to_have_count(0, timeout=30_000)
    return rail
