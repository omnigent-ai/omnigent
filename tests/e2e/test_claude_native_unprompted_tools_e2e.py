"""Native Claude Code runs Omnigent's unprompted tools without a default prompt.

A real server and runner, Claude Code in tmux, the Omnigent MCP relay and Claude's
permission hooks run unchanged; only the model is scripted. Each session calls every
journal, timer and reminder tool, or every newly unprompted tool, once in one Claude
permission mode, and must get each call's own result with no approval card. Plan mode
asks on purpose: its prompt reaches Omnigent's hooks exactly like one an explicit ask
raised. Controls: a tool left prompting still prompts; deleting another session's
reminder or archiving another session still asks; an explicit ``permissions.ask`` rule
or ``PreToolUse`` hook ``ask`` in user or managed settings still prompts, and runs the
tool once approved; and an explicit ``permissions.deny`` rule still refuses.

The runner sees test-owned ``/etc`` Claude and Codex config (see
``tests/_helpers/system_config.py``), so a machine's managed settings neither leak in
nor stand in for the managed-settings scenario. Run with::

    .venv/bin/python -m pytest tests/e2e/test_claude_native_unprompted_tools_e2e.py -v
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import uuid
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.harnesses.claude_native.bridge import BRIDGE_ID_LABEL_KEY, bridge_dir_for_bridge_id
from omnigent.native.permission_modes import PERMISSION_LAUNCH_ARGS
from tests._helpers.compat import resolve_server_version
from tests._helpers.native_session import create_native_session
from tests._helpers.server_runner import ServerRunner, server_runner
from tests._helpers.session import bind_session_runner, send_user_text
from tests._helpers.system_config import (
    system_config_isolation_unavailable,
    system_config_runner_bootstrap,
)
from tests.e2e._native_tool_prompts import (
    FAMILY_CALLS,
    MEMORY_BODY,
    NOTE_BODY,
    SERVER_FEATURES,
    TOOL_GROUPS,
    CallPlan,
    SessionFixtures,
    ToolRun,
    assert_family_ran,
    assert_unprompted_ran,
    first_unreturned,
    fixture_state,
    observe_calls,
    prepare_fixtures,
    process_env,
    reaching_calls,
    server_args,
    session_snapshot,
    unprompted_calls,
    wait_for_tools,
)
from tests.e2e.conftest import configure_mock_llm, set_fallback_mock_llm

# CI provides the namespaces and overlay, so a missing one fails there instead of skipping.
_ISOLATION_UNAVAILABLE = (
    None if os.environ.get("GITHUB_ACTIONS") == "true" else system_config_isolation_unavailable()
)

pytestmark = [
    pytest.mark.posix_only,
    pytest.mark.skipif(
        _ISOLATION_UNAVAILABLE is not None,
        reason=f"cannot give the runner test-owned /etc config: {_ISOLATION_UNAVAILABLE}",
    ),
    pytest.mark.skipif(
        sys.platform != "linux" or shutil.which("claude") is None or shutil.which("tmux") is None,
        reason="requires Linux, Claude Code and tmux",
    ),
    pytest.mark.timeout(420),
]

_MODEL = "claude-sonnet-4-20250514"
_PREFIX = "mcp__omnigent__"
# Claude Code's own permission dialog.
_DIALOG = "Do you want to proceed"
# Not pre-approved, so Claude keeps prompting for it.
_NEIGHBOUR_CALL = ("sys_session_create", {"agent": "unprompted-control"})
# Each explicit setting names a journal tool, a newly unprompted sys_ tool, another
# Omnigent tool and a memory tool, which runs unprompted through a hook, not a rule.
_DENIED_CALLS = (
    ("sys_journal_write_status", {"step": "check", "status": "started"}),
    ("sys_policy_registry", {}),
    ("read_skill_file", {"skill_name": "workflow", "path": "SKILL.md"}),
    ("memory_list", {}),
)
_ASKED_TOOLS = ("sys_journal_write_note", "sys_session_list", "load_skill", "memory_get")
_HOOK_ASKED_TOOLS = ("sys_journal_write_plan", "sys_agent_list", "memory_write")
_HOOK_ASK_OUTPUT = json.dumps(
    {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "ask"}}
)
_EXPLICIT_RULES = {
    "permissions": {
        "ask": [_PREFIX + name for name in _ASKED_TOOLS],
        "deny": [_PREFIX + name for name, _ in _DENIED_CALLS],
    },
    "hooks": {
        "PreToolUse": [
            {
                "matcher": f"^{_PREFIX}({'|'.join(_HOOK_ASKED_TOOLS)})$",
                "hooks": [{"type": "command", "command": f"printf '%s' '{_HOOK_ASK_OUTPUT}'"}],
            }
        ]
    },
}
# Every mode but plan, whose prompt Omnigent leaves to the person.
_UNPROMPTED_MODES = [mode for mode in PERMISSION_LAUNCH_ARGS["claude-native"] if mode != "plan"]


class _ClaudeStack:
    """A server and runner whose Claude Code reads the given user and managed settings."""

    def __init__(
        self,
        resources: ExitStack,
        root: Path,
        mock_url: str,
        *,
        user_settings: dict[str, Any] | None,
        managed_settings: dict[str, Any] | None,
    ) -> None:
        self.mock_url = mock_url
        claude_config = root / "claude-config"
        claude_config.mkdir(parents=True)
        if user_settings is not None:
            (claude_config / "settings.json").write_text(json.dumps(user_settings))
        system_files = (
            {}
            if managed_settings is None
            else {"claude-code/managed-settings.json": json.dumps(managed_settings)}
        )
        bootstrap = resources.enter_context(system_config_runner_bootstrap(system_files))
        self.stack: ServerRunner = resources.enter_context(
            server_runner(
                root / "stack",
                base_env=process_env(),
                server_env=SERVER_FEATURES,
                server_args=server_args(root, mock_url),
            )
        )
        (claude_config / ".claude.json").write_text(
            json.dumps(
                {
                    "hasCompletedOnboarding": True,
                    "theme": "dark",
                    "projects": {str(self.stack.workspace): {"hasTrustDialogAccepted": True}},
                }
            )
        )
        self.stack.start_runner(
            bootstrap=bootstrap,
            env={
                "CLAUDE_CONFIG_DIR": str(claude_config),
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                "CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST": "1",
                "DISABLE_AUTOUPDATER": "1",
                "ANTHROPIC_BASE_URL": mock_url,
                "ANTHROPIC_AUTH_TOKEN": "mock-key",
                "ANTHROPIC_MODEL": _MODEL,
                "TERM": "xterm-256color",
            },
        )
        self.client = resources.enter_context(
            httpx.Client(
                base_url=self.stack.base_url,
                timeout=60,
                trust_env=False,
                headers={"x-omnigent-background-session-titles": "off"},
            )
        )

    def run(
        self,
        mode: str,
        calls: CallPlan,
        *,
        approve: bool = False,
    ) -> ToolRun:
        """Run *calls* in one new session in *mode*; stop at a prompt or once all return.

        *calls* may be built from :class:`SessionFixtures` made for the session. With
        *approve*, answer each prompt the way a person would, recording the tools asked
        about in ``extra["prompted"]`` and what each prompt showed in ``extra["prompts"]``. With
        fixtures, :func:`fixture_state` is recorded before each answer in
        ``extra["while_prompted"]`` and before cleanup in ``extra["state"]``.
        """
        marker = f"UNPROMPTED_{uuid.uuid4().hex[:10]}"
        session_id = self._create(mode)
        other_session_id: str | None = None
        try:
            bind_session_runner(
                self.client.patch,
                self.stack.base_url,
                session_id,
                self.stack.runner_id,
                timeout=180,
            )
            # MCP tools stay deferred until ToolSearch loads them, so look for the name.
            wait_for_tools(
                self.client,
                self.mock_url,
                session_id,
                f"PROBE_{marker}",
                lambda requests: _PREFIX + "sys_journal_read" in json.dumps(requests),
            )
            fixtures: SessionFixtures | None = None
            if callable(calls):
                other_session_id = self._create(mode)
                fixtures = prepare_fixtures(
                    self.client, session_id, other_session_id, self.stack.workspace, "claude"
                )
                calls = calls(fixtures, marker)
            call_ids = [f"toolu_{marker}_{index}" for index in range(len(calls))]
            search = {
                "name": "ToolSearch",
                "arguments": json.dumps(
                    {"query": "select:" + ",".join(dict.fromkeys(_PREFIX + n for n, _ in calls))}
                ),
                "call_id": f"toolu_{marker}_search",
            }
            scripted = [
                {
                    "tool_calls": [
                        {"name": _PREFIX + name, "arguments": json.dumps(args), "call_id": cid}
                    ]
                }
                for cid, (name, args) in zip(call_ids, calls, strict=True)
            ]
            run_token = f"{marker}_RUN_THE_TOOLS"
            # Longer than the probe's token, so this turn's resent history routes here.
            configure_mock_llm(
                self.mock_url,
                [{"tool_calls": [search]}, *scripted, {"text": f"{marker}_DONE"}],
                match=run_token,
                required_tools=["ToolSearch"],
            )
            send_user_text(self.client, session_id=session_id, text=f"Use the tools. {run_token}")
            run = observe_calls(self.client, self.mock_url, session_id, call_ids)
            run.pane = self._tmux(session_id, "capture-pane", "-p")
            run.extra.update(calls=calls, fixtures=fixtures, marker=marker)
            latest = run
            prompted: list[str] = []
            prompts: list[str] = []
            seen: list[object] = []
            while approve and len(prompted) < len(calls):
                latest.extra["calls"] = calls
                waiting = first_unreturned(latest)
                # Calls run one at a time, so a prompt open now is the waiting call's.
                if waiting is None or not (latest.cards or _DIALOG in latest.pane):
                    break
                prompted.append(waiting)
                prompts.append(latest.cards[0] if latest.cards else latest.pane)
                if fixtures is not None:
                    seen.append(fixture_state(self.client, fixtures))
                if latest.cards:
                    elicitation_id = json.loads(latest.cards[0])["elicitation_id"]
                    self.client.post(
                        f"/v1/sessions/{session_id}/elicitations/{elicitation_id}/resolve",
                        json={"action": "accept"},
                    ).raise_for_status()
                else:
                    # Claude's own dialog, answered in the terminal: its first choice is Yes.
                    self._tmux(session_id, "send-keys", "Enter")
                latest = observe_calls(self.client, self.mock_url, session_id, call_ids)
                latest.pane = self._tmux(session_id, "capture-pane", "-p")
            run.extra.update(
                prompted=prompted, prompts=prompts, while_prompted=seen, approved=latest
            )
            if fixtures is not None:
                run.extra["state"] = fixture_state(self.client, fixtures)
            return run
        finally:
            self.client.delete(f"/v1/sessions/{session_id}")
            if other_session_id is not None:
                self.client.delete(f"/v1/sessions/{other_session_id}")

    def _create(self, mode: str) -> str:
        return str(
            create_native_session(
                self.client,
                self.stack.base_url,
                harness="claude",
                metadata={
                    "workspace": str(self.stack.workspace),
                    "terminal_launch_args": PERMISSION_LAUNCH_ARGS["claude-native"][mode],
                },
                tool_groups=TOOL_GROUPS,
            )["session_id"]
        )

    def _tmux(self, session_id: str, *command: str) -> str:
        """Run a tmux command on the session's Claude pane, as the person's terminal would."""
        labels = session_snapshot(self.client, session_id).get("labels") or {}
        bridge_dir = bridge_dir_for_bridge_id(labels.get(BRIDGE_ID_LABEL_KEY) or session_id)
        try:
            pane = json.loads((bridge_dir / "tmux.json").read_text())
            socket, target = pane["socket_path"], pane["tmux_target"]
            return subprocess.run(
                ["tmux", "-S", socket, command[0], "-t", target, *command[1:]],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            ).stdout
        except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as error:
            return f"<no pane: {error!r}>"


@pytest.fixture(scope="module")
def stacks(
    tmp_path_factory: pytest.TempPathFactory, mock_llm_server_url: str
) -> Iterator[Callable[[str], _ClaudeStack]]:
    """One stack per settings profile, started on first use and shared by the module."""
    set_fallback_mock_llm(
        mock_llm_server_url, key="_policy_llm_", text='{"action":"allow","reason":""}'
    )
    profiles: dict[str, tuple[dict[str, Any] | None, dict[str, Any] | None]] = {
        "plain": (None, None),
        "user-rules": (_EXPLICIT_RULES, None),
        "managed-rules": (None, _EXPLICIT_RULES),
    }
    started: dict[str, _ClaudeStack] = {}
    with ExitStack() as resources:

        def stack(profile: str) -> _ClaudeStack:
            if profile not in started:
                user, managed = profiles[profile]
                started[profile] = _ClaudeStack(
                    resources,
                    tmp_path_factory.mktemp(profile),
                    mock_llm_server_url,
                    user_settings=user,
                    managed_settings=managed,
                )
            return started[profile]

        yield stack


@pytest.fixture
def server_version(stacks: Callable[[str], _ClaudeStack]) -> str:
    """Check compatibility against the same server the scenarios use."""
    return resolve_server_version(stacks("plain").stack.base_url)


def _prompted_for(run: ToolRun, tool: str) -> bool:
    """A web approval card for *tool*, or Claude's own dialog for it, which the sidebar flags."""
    if any(_PREFIX + tool in card for card in run.cards):
        return True
    return _DIALOG in run.pane and any(tool in why for why in run.blocked_on)


# The allow rules ship in the runner, and the reminder's exemption in the server.
@pytest.mark.min_server_version("0.26.0")
@pytest.mark.min_runner_version("0.26.0")
@pytest.mark.parametrize("mode", _UNPROMPTED_MODES)
def test_family_tools_run_without_a_prompt(
    stacks: Callable[[str], _ClaudeStack], mode: str
) -> None:
    run = stacks("plain").run(mode, FAMILY_CALLS)
    print(run.report())
    assert_family_ran(run, mode)
    assert _DIALOG not in run.pane, f"{mode}: Claude's dialog is open"


# The allow rules and the memory hook ship in the runner, and the guards in the server.
@pytest.mark.min_server_version("0.26.0")
@pytest.mark.min_runner_version("0.26.0")
@pytest.mark.parametrize("mode", _UNPROMPTED_MODES)
def test_newly_unprompted_tools_run_without_a_prompt(
    stacks: Callable[[str], _ClaudeStack], mode: str
) -> None:
    run = stacks("plain").run(mode, unprompted_calls)
    print(run.report())
    assert_unprompted_ran(run, mode)
    assert _DIALOG not in run.pane, f"{mode}: Claude's dialog is open"


@pytest.mark.min_server_version("0.26.0")
def test_plan_mode_asks_for_an_unprompted_tool_on_purpose(
    stacks: Callable[[str], _ClaudeStack],
) -> None:
    """Plan mode's prompt is left to the person, memory tools included; approving runs each."""
    reminder = next(call for call in FAMILY_CALLS if call[0] == "sys_reminder_set")
    memory_path = f"/unprompted/plan-{uuid.uuid4().hex}"
    calls = (
        reminder,
        ("sys_session_list", {}),
        ("memory_write", {"path": memory_path, "content": MEMORY_BODY}),
    )
    run = stacks("plain").run("plan", calls, approve=True)
    print(run.report())
    assert run.extra["prompted"] == [name for name, _ in calls], run.report()
    assert all(result is None for result in run.results.values()), run.report()
    approved: ToolRun = run.extra["approved"]
    after = list(approved.results.values())
    assert all(result is not None for result in after), approved.report()
    assert '"scheduled_task_id": "' in str(after[0]), approved.report()
    assert '"sessions": [' in str(after[1]), approved.report()
    assert f'"path": "{memory_path}"' in str(after[2]), approved.report()


def test_a_tool_left_prompting_still_prompts(
    stacks: Callable[[str], _ClaudeStack],
) -> None:
    run = stacks("plain").run("default", (_NEIGHBOUR_CALL,))
    print(run.report())
    assert _prompted_for(run, _NEIGHBOUR_CALL[0]), run.report()
    assert all(result is None for result in run.results.values()), run.report()


def test_calls_that_reach_past_the_session_still_prompt(
    stacks: Callable[[str], _ClaudeStack],
) -> None:
    """Deleting another session's reminder and archiving another session wait for a person."""
    run = stacks("plain").run("default", reaching_calls, approve=True)
    report = run.report()
    print(report)
    assert run.extra["prompted"] == [
        name for name, _ in reaching_calls(run.extra["fixtures"], "")
    ], report
    untouched = {
        "comment_addressed": False,
        "trigger_mutes_other": False,
        "other_reminder_kept": True,
        "other_archived": False,
    }
    assert run.extra["while_prompted"] == [
        untouched,
        {**untouched, "other_reminder_kept": False},
    ], report
    approved: ToolRun = run.extra["approved"]
    assert all(result is not None for result in approved.results.values()), approved.report()
    assert run.extra["state"] == {
        **untouched,
        "other_reminder_kept": False,
        "other_archived": True,
    }, approved.report()


@pytest.mark.parametrize("profile", ["user-rules", "managed-rules"])
@pytest.mark.parametrize("mode", ["default", "plan"])
def test_explicit_rules_still_apply(
    stacks: Callable[[str], _ClaudeStack], profile: str, mode: str
) -> None:
    """Deny rules still refuse their tools, and ask rules still prompt for theirs.

    Each prompt is a real approval: answering it, on the web card or in Claude's own
    dialog, runs the tool.
    """
    stack = stacks(profile)
    memory_path = f"/unprompted/asked-{uuid.uuid4().hex}"
    stack.client.put(
        "/v1/memory/entry", json={"path": memory_path, "content": MEMORY_BODY}
    ).raise_for_status()
    asked_calls = (
        ("sys_journal_write_note", {"step": "check", "body": NOTE_BODY}),
        ("sys_session_list", {}),
        ("load_skill", {"name": "workflow"}),
        ("memory_get", {"path": memory_path}),
    )
    run = stack.run(mode, (*_DENIED_CALLS, *asked_calls), approve=True)
    report = run.report()
    print(report)
    results = list(run.results.values())
    denied, asked = results[: len(_DENIED_CALLS)], results[len(_DENIED_CALLS) :]
    for (name, _), result in zip(_DENIED_CALLS, denied, strict=True):
        assert result is not None, f"the denied {name} never returned\n{report}"
        assert "no such tool" in result.lower(), f"the deny rule did not refuse {name}\n{report}"
    assert run.extra["prompted"] == list(_ASKED_TOOLS), report
    assert all(result is None for result in asked), f"an asked tool ran unapproved\n{report}"
    assert NOTE_BODY not in run.journal, f"the asked note was written\n{report}"
    assert '"started"' not in run.journal, f"the denied status was written\n{report}"
    approved: ToolRun = run.extra["approved"]
    after = list(approved.results.values())[len(_DENIED_CALLS) :]
    expected = ('"id": "', '"sessions": [', "Run a workflow", MEMORY_BODY)
    for (name, _), result, field_text in zip(asked_calls, after, expected, strict=True):
        assert result is not None and not result.startswith("is_error=True"), (name, result)
        assert field_text in result, (name, field_text, result)
    assert NOTE_BODY in approved.journal, f"the approved note is missing\n{approved.report()}"


@pytest.mark.parametrize("profile", ["user-rules", "managed-rules"])
@pytest.mark.parametrize("mode", ["default", "plan"])
def test_explicit_hook_asks_still_apply(
    stacks: Callable[[str], _ClaudeStack], profile: str, mode: str
) -> None:
    """A ``PreToolUse`` hook's ask still prompts, and approving it runs the tool."""
    stack = stacks(profile)
    memory_path = f"/unprompted/hook-asked-{uuid.uuid4().hex}"
    calls = (
        (
            "sys_journal_write_plan",
            {"name": "Unprompted tools", "steps": [{"id": "check", "name": "Check the tools"}]},
        ),
        ("sys_agent_list", {}),
        ("memory_write", {"path": memory_path, "content": MEMORY_BODY}),
    )
    run = stack.run(mode, calls, approve=True)
    report = run.report()
    print(report)
    assert run.extra["prompted"] == list(_HOOK_ASKED_TOOLS), report
    assert all(result is None for result in run.results.values()), report
    assert "Unprompted tools" not in run.journal, f"the plan was written unapproved\n{report}"
    approved: ToolRun = run.extra["approved"]
    expected = ('"id": "', '"builtins": [', f'"path": "{memory_path}"')
    for (name, _), result, field_text in zip(
        calls, approved.results.values(), expected, strict=True
    ):
        assert result is not None and not result.startswith("is_error=True"), (name, result)
        assert field_text in result, (name, field_text, result)
    assert "Unprompted tools" in approved.journal, approved.report()
    memory = stack.client.get("/v1/memory/entry", params={"path": memory_path})
    assert memory.status_code == 200 and memory.json()["content"] == MEMORY_BODY, memory.text
