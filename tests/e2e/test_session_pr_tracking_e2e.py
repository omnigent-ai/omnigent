"""Exercise native hook subprocesses → local relay → durable PRs → host resources.

GitHub is replaced by a small CLI fixture; no remote repositories are modified.
The harness payloads follow the documented PostToolUse contract.
"""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from omnigent.harnesses.claude_native import bridge
from omnigent.native.tool_observer_hook import hook_settings
from omnigent.runner.session_prs import SessionPrRegistry
from omnigent.workspace_fs import WorkspaceReader
from tests._helpers.polling import poll_until_async


@pytest.mark.parametrize("harness", ["claude_native", "codex_native"])
async def test_native_session_tracks_prs_across_repositories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, harness: str
) -> None:
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", tmp_path / "bridges")
    binary = tmp_path / "bin"
    binary.mkdir()
    gh = binary / "gh"
    gh.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "args = sys.argv[1:]\n"
        "if args[0] not in {'pr', 'api'}: sys.exit(0)\n"
        "if args[:2] == ['api', 'graphql']:\n"
        "    if not any(arg.startswith('query=') and 'createPullRequest(' in arg "
        "for arg in args):\n"
        "        sys.exit(1)\n"
        "    print(json.dumps({'data': {'createPullRequest': {'pullRequest': "
        "{'url': 'https://github.com/example/six/pull/42', 'number': 42}}}}))\n"
        "    sys.exit(0)\n"
        "if args[0] == 'api' and '/commits/' in args[-1]:\n"
        "    repo = '/'.join(args[-1].split('/')[1:3])\n"
        "    print(json.dumps([{'state': 'open', "
        "'html_url': f'https://github.com/{repo}/pull/42', "
        "'head': {'ref': 'topic', 'repo': {'full_name': repo}}}]))\n"
        "    sys.exit(0)\n"
        "repo = ('/'.join(args[1].strip('/').split('/')[1:3])\n"
        "        if args[0] == 'api' else "
        "args[args.index('-R') + 1].removeprefix('github.com/'))\n"
        "url = f'https://github.com/{repo}/pull/42'\n"
        "if args[:2] == ['pr', 'create'] or args[0] == 'api': print(url)\n"
        "elif args[:2] == ['pr', 'view'] and '--comments' in args:\n"
        "    print('Supersedes https://github.com/unrelated/repo/pull/7')\n"
        "    print('https://github.com/unrelated/repo/pull/7')\n"
        "    print('View this pull request on GitHub: ' + url)\n"
        "elif args[:2] == ['pr', 'view']: "
        "print(json.dumps({'number': 42, 'url': url, 'title': repo, 'state': 'OPEN'}))\n"
        "elif args[:2] == ['pr', 'diff']: print('patch for ' + repo)\n"
        "else: sys.exit(1)\n"
    )
    gh.chmod(0o755)
    git = binary / "git"
    git.write_text(
        f"#!{sys.executable}\n"
        "import pathlib, sys\n"
        "args = sys.argv[1:]\n"
        "if 'push' not in args: sys.exit(1)\n"
        "repo = (pathlib.Path(args[args.index('-C') + 1]).name "
        "if '-C' in args else pathlib.Path.cwd().name)\n"
        "sys.stderr.write(f'To https://github.com/example/{repo}.git\\n' "
        "+ '   abc1234..def5678  topic -> topic\\n')\n"
    )
    git.chmod(0o755)
    monkeypatch.setenv("PATH", f"{binary}{os.pathsep}{os.environ['PATH']}")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    # A Claude launch names the relay's session in bridge.json; the relay refuses
    # to record for a session the bridge does not name.
    bridge_dir = bridge.prepare_bridge_dir("conv_owned", bridge_id="tracking", workspace=workspace)
    relay = bridge.start_tool_relay(
        bridge_dir=bridge_dir,
        tools=[],
        tool_executor=None,
        loop=asyncio.get_running_loop(),
        session_id="conv_owned",
    )
    hook = hook_settings(bridge_dir, sys.executable, f"omnigent.harnesses.{harness}.hook")
    command = ["/bin/sh", "-c", str(hook["command"])]
    try:
        shell_command = (
            "gh auth switch --user example-user; gh repo set-default example/one && "
            + ("gh pr diff 42 -R example/read && " if harness == "claude_native" else "")
            + "gh pr create -R example/one; gh config set pager cat"
        )
        output = subprocess.check_output(
            ["/bin/sh", "-c", shell_command], text=True, cwd=workspace
        )
        shell_response: dict[str, object] = {"stdout": output, "exit_code": 0}
        if harness == "claude_native":
            # Claude retains creation metadata when a long diff truncates stdout.
            url = "https://github.com/example/one/pull/42"
            shell_response = {
                "stdout": output[: output.index(url)],
                "interrupted": False,
                "gitOperation": {"pr": {"number": 42, "url": url, "action": "created"}},
            }
        rest_command = (
            "gh auth switch --user example-user; "
            "printf 'HEAD SHA: fixture\\n' && gh api /repos/example/three/pulls \\\n"
            "  --method POST \\\n"
            "  --field title='fixture PR' \\\n"
            "  --field body='Summary\nA fixture PR.' \\\n"
            "  --jq '.html_url' 2>&1"
        )
        rest_output = subprocess.check_output(
            ["/bin/sh", "-c", rest_command], text=True, cwd=workspace
        )
        mixed_command = (
            "gh api /repos/example/commented/issues/42/comments -f body=fixture; "
            "gh pr view 42 -R example/read --json url"
        )
        mixed_output = subprocess.check_output(
            ["/bin/sh", "-c", mixed_command], text=True, cwd=workspace
        )
        view_command = "gh pr view 42 -R example/one --comments"
        view_output = subprocess.check_output(
            ["/bin/sh", "-c", view_command], text=True, cwd=workspace
        )
        graphql_command = shlex.join(
            [
                "gh",
                "api",
                "graphql",
                "-f",
                'query=mutation { createPullRequest(input: {repositoryId: "base", '
                'headRepositoryId: "fork", baseRefName: "main", headRefName: "user/topic", '
                'title: "A change"}) { pullRequest { number url } } }',
            ]
        )
        graphql_output = subprocess.check_output(
            ["/bin/sh", "-c", graphql_command], text=True, cwd=workspace
        )
        push_payloads = []
        for repository, push_command in (
            ("pushed-one", "cd pushed-one && git push origin topic"),
            ("pushed-two", "git -C pushed-two push origin topic"),
        ):
            (workspace / repository).mkdir()
            pushed = subprocess.run(
                ["/bin/sh", "-c", push_command],
                capture_output=True,
                text=True,
                check=True,
                cwd=workspace,
            )
            push_payloads.append(
                {
                    "cwd": str(workspace),
                    "tool_name": "Bash" if harness == "claude_native" else "exec_command",
                    "tool_input": {
                        "command" if harness == "claude_native" else "cmd": push_command
                    },
                    "tool_response": (
                        {
                            "stdout": pushed.stdout + pushed.stderr,
                            "stderr": "",
                            "interrupted": False,
                            "isImage": False,
                            "noOutputExpected": False,
                        }
                        if harness == "claude_native"
                        else {
                            "stdout": pushed.stdout,
                            "stderr": pushed.stderr,
                            "exit_code": pushed.returncode,
                        }
                    ),
                }
            )
        payloads = [
            *push_payloads,
            {
                "tool_name": "exec_command",
                "tool_input": {"cmd": graphql_command},
                "tool_response": {"output": graphql_output, "exit_code": 0},
            },
            {
                "tool_name": "Bash",
                "tool_input": {"command": shell_command},
                "tool_response": shell_response,
            },
            {
                "tool_name": "Bash",
                "tool_input": {"command": rest_command},
                "tool_response": {"stdout": rest_output, "exit_code": 0},
            },
            {
                "tool_name": "mcp__custom__create_pull_request",
                "tool_input": {},
                "tool_response": {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                {"html_url": "https://github.com/example/two/pull/42"}
                            ),
                        }
                    ]
                },
            },
            {
                "tool_name": "mcp__github__github_write_api_call",
                "tool_input": {
                    "endpoint": "pull_requests.create",
                    "params": {
                        "org": "example",
                        "repo": "four",
                        "branch": "user/topic",
                        "base_ref_name": "main",
                        "draft": True,
                    },
                },
                "tool_response": json.dumps(
                    {
                        "result": "=== PULL REQUEST CREATED ===\n\n"
                        "✓ Successfully created PR #42\n\n"
                        "View PR: https://github.com/example/four/pull/42\n"
                        "Labels: [ai-assisted]\n\n"
                        "Next steps:\n  • Assign reviewers\n  • Monitor CI checks\n"
                    }
                ),
            },
            {
                "tool_name": "Bash",
                "tool_input": {"command": view_command},
                "tool_response": {"stdout": view_output, "exit_code": 0},
            },
            {
                "tool_name": "Bash",
                "tool_input": {"command": mixed_command},
                "tool_response": {"stdout": mixed_output, "exit_code": 0},
            },
            {
                "tool_name": "mcp__custom__create_pull_request_review",
                "tool_input": {
                    "owner": "example",
                    "repo": "commented",
                    "pullNumber": 42,
                    "event": "COMMENT",
                },
                "tool_response": {"html_url": "https://github.com/example/commented/pull/42"},
            },
            {
                "tool_name": "mcp__custom__update_pull_request",
                "tool_input": {"owner": "example", "repo": "five", "pullNumber": 42},
                "tool_response": {"html_url": "https://github.com/example/five/pull/42"},
            },
        ]
        for index, payload in enumerate(payloads):
            payload.update(
                hook_event_name="PostToolUse",
                session_id="provider-session",
                tool_use_id=f"call-{index}",
            )
            for _ in range(2):
                completed = await asyncio.to_thread(
                    subprocess.run,
                    command,
                    input=json.dumps(payload),
                    text=True,
                    capture_output=True,
                    timeout=10,
                )
                assert completed.returncode == 0, completed.stderr
                assert completed.stdout == ""
        registry = SessionPrRegistry("conv_owned")
        await poll_until_async(lambda: len(registry.list()) == 8, timeout_s=10)
        entries = registry.list()
        assert len(entries) == 8
        assert {entry.repository: entry.relationship for entry in entries} == {
            "example/one": "created",
            "example/two": "created",
            "example/three": "created",
            "example/four": "created",
            "example/five": "worked_on",
            "example/six": "created",
            "example/pushed-one": "worked_on",
            "example/pushed-two": "worked_on",
        }
        registry.remove("https://github.com/example/five/pull/42")
        # A new observation, as well as hook replay, must respect explicit unlinking.
        for call_id in (payloads[-1]["tool_use_id"], "new-update"):
            completed = await asyncio.to_thread(
                subprocess.run,
                command,
                input=json.dumps({**payloads[-1], "tool_use_id": call_id}),
                text=True,
                capture_output=True,
                timeout=10,
            )
            assert completed.returncode == 0, completed.stderr
            assert completed.stdout == ""
        info = json.loads((bridge_dir / "tool_relay.json").read_text())
        async with httpx.AsyncClient() as client:
            denied = await client.post(info["url"] + "/hook/observe-tool", json=payloads[0])
        assert denied.status_code == 401
    finally:
        relay.close()
    # Closing the relay and using a fresh reader models the parked-runner host path.
    entries = SessionPrRegistry("conv_owned").list()
    assert len(entries) == 7
    assert {entry.repository for entry in entries if entry.relationship == "worked_on"} == {
        "example/pushed-one",
        "example/pushed-two",
    }
    assert SessionPrRegistry("provider-session").list() == []
    reader = WorkspaceReader(workspace)
    for entry in entries:
        result = reader.github_info(session_id="conv_owned", pr_url=entry.url)
        assert result["pr"]["title"] == entry.repository
        assert len(result["prs"]) == 7
        assert (
            reader.github_pr_diff(session_id="conv_owned", pr_url=entry.url)["patch"].strip()
            == f"patch for {entry.repository}"
        )
