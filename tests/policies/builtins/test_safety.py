"""Safety policies guard tool approval and skill access.

Covers:

- ``ask_on_os_tools`` — ASKs approval before file/shell tool calls,
  including Omnigent ``sys_os_*`` tools, Claude Code native tools
  (``Bash``, ``Read``, ``Write``, ``Edit``, ``Glob``, ``Grep``),
  and Codex native tools (same ``PreToolUse`` hook contract).
- ``block_skills`` — factory that denies skill loading via two paths:
  1. ``load_skill`` / ``read_skill_file`` tool calls (TOOL_CALL phase).
  2. Slash-command skill loads (REQUEST phase, ``"/<name> <args>"``).
- Existing policies are tested transitively via the registry tests;
  these tests focus on the callable's decision logic.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone

import pytest

from omnigent.policies.builtins.safety import (
    ask_before_pi_bridged_changes,
    ask_before_pi_changes,
    ask_on_os_tools,
    block_skills,
)
from omnigent.policies.schema import PolicyEvent
from tests.policies.builtins.helpers import tool_call_event as tc

# ── ask_on_os_tools: Omnigent sys_os_* tools ─────────────────────────────


@pytest.mark.parametrize(
    "tool",
    ["sys_os_read", "sys_os_write", "sys_os_edit", "sys_os_shell"],
    ids=["read", "write", "edit", "shell"],
)
def test_ask_on_os_tools_asks_for_sys_os_tools(tool: str) -> None:
    """Each ``sys_os_*`` tool triggers ASK.

    If any returns ALLOW, the policy is not matching the Omnigent
    built-in OS tool set.
    """
    args = {"command": "ls"} if tool == "sys_os_shell" else {"path": "/tmp/f"}
    result = ask_on_os_tools(tc(tool, args))
    assert result["result"] == "ASK"
    # Reason must name the tool so the user knows what is being asked.
    assert tool in result["reason"]


# ── ask_on_os_tools: Claude Code / Codex native tools ─────────────────────


@pytest.mark.parametrize(
    "tool,args,expected_preview",
    [
        ("Bash", {"command": "rm -rf /"}, "rm -rf /"),
        ("Read", {"path": "/etc/passwd"}, "/etc/passwd"),
        ("Write", {"path": "/tmp/out.txt"}, "/tmp/out.txt"),
        ("Edit", {"path": "main.py"}, "main.py"),
        # MultiEdit is what Claude Code reaches for on multi-hunk edits (the
        # common case) and NotebookEdit is its .ipynb writer, which carries the
        # path under ``notebook_path``. Both must ASK or most writes go
        # un-approved under an approval policy.
        ("MultiEdit", {"file_path": "main.py", "edits": []}, "main.py"),
        ("NotebookEdit", {"notebook_path": "nb.ipynb"}, "nb.ipynb"),
        ("Glob", {"pattern": "**/*.py"}, "**/*.py"),
        ("Grep", {"pattern": "secret"}, "secret"),
    ],
    ids=["Bash", "Read", "Write", "Edit", "MultiEdit", "NotebookEdit", "Glob", "Grep"],
)
def test_ask_on_os_tools_asks_for_native_tools(
    tool: str,
    args: dict[str, str],
    expected_preview: str,
) -> None:
    """Claude Code and Codex native tools trigger ASK via the
    ``PreToolUse`` hook contract.

    If any returns ALLOW, the policy does not cover the native tool
    name and the user won't see an approval prompt for harness-native
    file/shell operations.

    :param tool: Native tool name, e.g. ``"Bash"``.
    :param args: Tool arguments dict.
    :param expected_preview: Substring that must appear in the reason
        preview so the user sees what the tool will do.
    """
    result = ask_on_os_tools(tc(tool, args))
    assert result["result"] == "ASK"
    assert tool in result["reason"]
    # The preview should contain the relevant argument value so the
    # user can make an informed approval decision.
    assert expected_preview in result["reason"]


def test_ask_on_os_tools_handles_non_string_code() -> None:
    """A non-string ``code`` payload must still ASK, not raise.

    ``None[:80]`` raises TypeError, which the engine turns into a
    ``policy '<name>' failed`` DENY — a confusing failure instead of the
    approval prompt the user attached the policy for.
    """
    result = ask_on_os_tools(tc("execute_code", {"code": None}))
    assert result["result"] == "ASK"


# ── ask_on_os_tools: Pi native tools (lowercase) ──────────────────────────


@pytest.mark.parametrize(
    "tool,args,expected_preview",
    [
        ("bash", {"command": "rm -rf /"}, "rm -rf /"),
        ("read", {"path": "/etc/passwd"}, "/etc/passwd"),
        ("write", {"path": "/tmp/out.txt"}, "/tmp/out.txt"),
        ("edit", {"path": "main.py"}, "main.py"),
    ],
    ids=["bash", "read", "write", "edit"],
)
def test_ask_on_os_tools_asks_for_pi_native_tools(
    tool: str,
    args: dict[str, str],
    expected_preview: str,
) -> None:
    """Pi's lowercase native tools trigger ASK via the pi ``tool_call``
    hook contract.

    Pi names its in-process tools ``read`` / ``bash`` / ``write`` /
    ``edit`` — distinct from the Claude/Codex casing covered above. The
    pi executor routes these through the same TOOL_CALL verdict, so the
    builtin must recognize the lowercase names; otherwise a polly pi
    worker calling native ``read`` (enabled for skills) is silently
    un-gated. If any returns ALLOW, the lowercase name isn't covered.

    Asserts the preview too, proving pi's ``command`` / ``path`` arg keys
    (which match the Omnigent convention, not Claude's ``file_path``)
    resolve through the existing preview branches without a pi-specific
    arg path.

    :param tool: Pi native tool name, e.g. ``"bash"``.
    :param args: Tool arguments dict.
    :param expected_preview: Substring that must appear in the reason.
    """
    result = ask_on_os_tools(tc(tool, args))
    assert result["result"] == "ASK"
    assert tool in result["reason"]
    assert expected_preview in result["reason"]


# ── Pi's ask-mode guards ─────────────────────────────────────────────────────

# Longer than a card quotes: it shows the first and last 500 characters.
_OVERSIZED_ARGUMENT = "a" * 600 + "b" * 5000 + "c" * 600
_OVERSIZED_ARGUMENT_SHOWN = "a" * 500 + "..." + "c" * 500


@pytest.mark.parametrize(
    ("guard", "tool", "args", "reason"),
    [
        # Every shell command asks, a read-only one too, like Claude Code's default mode.
        (ask_before_pi_changes, "bash", {"command": "ls"}, "Pi wants to run bash('ls'). Approve?"),
        (ask_before_pi_changes, "web_fetch", {}, "Pi wants to run web_fetch(''). Approve?"),
        # A huge or malformed argument is cut or named by its type before the card quotes it.
        (
            ask_before_pi_changes,
            "bash",
            {"command": _OVERSIZED_ARGUMENT},
            f"Pi wants to run bash('{_OVERSIZED_ARGUMENT_SHOWN}'). Approve?",
        ),
        (
            ask_before_pi_changes,
            "bash",
            {"command": {"script": ["x"] * 10_000}},
            "Pi wants to run bash('<dict>'). Approve?",
        ),
        (ask_before_pi_changes, "read", {"path": "."}, None),
        (ask_before_pi_changes, "manage_todo_list", {}, None),
        (
            ask_before_pi_bridged_changes,
            "_omnigent_factory__project_ticket_file",
            {"project_id": "p2", "title": "Fix"},
            "Pi wants to file a ticket on another board, project 'p2'. Approve?",
        ),
        # Terminal commands ask like Pi's own bash, with the OS-tool card's preview.
        (
            ask_before_pi_bridged_changes,
            "sys_terminal_launch",
            {"terminal": "bash", "session": "s1"},
            "Pi wants to run sys_terminal_launch('bash/s1'). Approve?",
        ),
        (
            ask_before_pi_bridged_changes,
            "sys_terminal_send",
            {"terminal": "bash", "session": "s1", "text": "make"},
            "Pi wants to run sys_terminal_send(\"bash/s1 text='make' keys='Enter'\"). Approve?",
        ),
        (
            ask_before_pi_bridged_changes,
            "sys_terminal_send",
            {"terminal": "bash", "session": "s1", "text": _OVERSIZED_ARGUMENT},
            "Pi wants to run sys_terminal_send("
            f"\"bash/s1 text='{_OVERSIZED_ARGUMENT_SHOWN}' keys='Enter'\"). Approve?",
        ),
        # A new session doesn't take Pi's mode, so it would run unasked.
        (
            ask_before_pi_bridged_changes,
            "sys_session_create",
            {"agent_id": "pi"},
            "Pi wants to start a session of 'pi'. Approve?",
        ),
        (
            ask_before_pi_bridged_changes,
            "sys_session_create",
            {},
            "Pi wants to start a session of the default agent. Approve?",
        ),
        # Board work, a foreign read and a terminal read follow Omnigent policy only, and
        # a watcher gets the scheduled-task review alone.
        (ask_before_pi_bridged_changes, "_omnigent_factory__ticket_comment", {}, None),
        (ask_before_pi_bridged_changes, "_omnigent_factory__project_board_read", {}, None),
        (ask_before_pi_bridged_changes, "sys_terminal_read", {}, None),
        (ask_before_pi_bridged_changes, "sys_watch_set", {"command": "git status"}, None),
    ],
)
def test_pi_ask_guards_ask_before_changes_and_let_the_rest_follow_policy(
    guard: Callable[[PolicyEvent], object], tool: str, args: dict[str, str], reason: str | None
) -> None:
    expected = {"result": "ASK", "reason": reason} if reason else {"result": "ALLOW"}
    assert guard(tc(tool, args)) == expected


# ── ask_on_os_tools: Goose native tools (developer__ namespace) ───────────────


@pytest.mark.parametrize(
    "tool,args,expected_preview",
    [
        ("developer__shell", {"command": "rm -rf /"}, "rm -rf /"),
        ("developer__write", {"path": "/tmp/out.txt"}, "/tmp/out.txt"),
        ("developer__edit", {"path": "main.py"}, "main.py"),
        ("developer__text_editor", {"path": "main.py"}, "main.py"),
    ],
    ids=["shell", "write", "edit", "text_editor"],
)
def test_ask_on_os_tools_asks_for_goose_native_tools(
    tool: str,
    args: dict[str, str],
    expected_preview: str,
) -> None:
    """Goose's ``developer__*`` tools trigger ASK via the ``PreToolUse`` hook.

    Goose namespaces its built-in developer tools (``developer__shell`` etc.).
    Without these names the standard ``ask_on_os_tools`` policy would silently
    fail to gate a native goose session's shell/file tools — so a card would
    never appear. ``developer__shell`` resolves the ``command`` preview branch;
    the file tools use Goose's ``path`` arg, matching the default branch.

    :param tool: Goose native tool name, e.g. ``"developer__shell"``.
    :param args: Tool arguments dict.
    :param expected_preview: Substring that must appear in the reason.
    """
    result = ask_on_os_tools(tc(tool, args))
    assert result["result"] == "ASK"
    assert tool in result["reason"]
    assert expected_preview in result["reason"]


# ── ask_on_os_tools: opencode native permission actions ───────────────────────


@pytest.mark.parametrize(
    "tool,args,expected_preview",
    [
        ("shell", {"command": "rm -rf /"}, "rm -rf /"),
        ("read", {"path": "/etc/passwd"}, "/etc/passwd"),
        ("edit", {"path": "main.py"}, "main.py"),
        ("grep", {"pattern": "secret"}, "secret"),
        ("glob", {"pattern": "**/*.py"}, "**/*.py"),
    ],
    ids=["shell", "read", "edit", "grep", "glob"],
)
def test_ask_on_os_tools_asks_for_opencode_native_tools(
    tool: str,
    args: dict[str, str],
    expected_preview: str,
) -> None:
    """opencode 2.x permission actions trigger ASK via the forwarder's
    ``permission.asked`` → policy-evaluate path.

    :param tool: opencode permission action, e.g. ``"shell"``.
    :param args: Tool arguments dict.
    :param expected_preview: Substring that must appear in the reason.
    """
    result = ask_on_os_tools(tc(tool, args))
    assert result["result"] == "ASK"
    assert tool in result["reason"]
    assert expected_preview in result["reason"]


@pytest.mark.parametrize(
    "tool", ["webfetch", "skill", "subagent", "question", "external_directory"]
)
def test_ask_on_os_tools_ignores_non_file_opencode_actions(tool: str) -> None:
    """Non file/shell opencode actions are not OS tools."""
    assert ask_on_os_tools(tc(tool, {}))["result"] == "ALLOW"


@pytest.mark.parametrize("tool", ["opencode_list_mcp_resources", "opencode_read_mcp_resource"])
def test_ask_on_os_tools_asks_for_opencode_mcp_builtins(tool: str) -> None:
    """OpenCode's own MCP builtins reach MCP servers without a relay tool name."""
    result = ask_on_os_tools(tc(tool, {}))
    assert result["result"] == "ASK"
    assert tool in result["reason"]


def test_opencode_os_tool_set_is_v2_action_names() -> None:
    from omnigent.policies.builtins.safety import _OPENCODE_NATIVE_OS_TOOLS

    assert (
        frozenset(
            {
                "shell",
                "edit",
                "read",
                "grep",
                "glob",
                "opencode_list_mcp_resources",
                "opencode_read_mcp_resource",
            }
        )
        == _OPENCODE_NATIVE_OS_TOOLS
    )


def test_block_skills_blocks_opencode_skill_action() -> None:
    """opencode's ``skill`` permission action carries the skill id as ``skill``."""
    policy = block_skills(["deploy"])
    assert policy(tc("skill", {"skill": "deploy"}))["result"] == "DENY"
    assert policy(tc("skill", {"skill": "review"}))["result"] == "ALLOW"


# ── ask_on_os_tools: Omnigent sys_terminal_* tools ───────────────────────────


@pytest.mark.parametrize(
    ("tool", "args", "expected_preview"),
    [
        ("sys_terminal_launch", {"terminal": "bash", "session": "s1"}, "bash/s1"),
        (
            "sys_terminal_launch",
            {"terminal": "bash", "session": "s1", "cwd": "/repo"},
            "bash/s1 cwd='/repo'",
        ),
        (
            "sys_terminal_send",
            {"terminal": "bash", "session": "s1", "text": "make test"},
            "bash/s1 text='make test' keys='Enter'",
        ),
        (
            "sys_terminal_send",
            {"terminal": "bash", "session": "s1", "text": "make test", "keys": ""},
            "bash/s1 text='make test' keys=''",
        ),
        (
            "sys_terminal_send",
            {"terminal": "bash", "session": "s1", "keys": "C-c"},
            "bash/s1 keys='C-c'",
        ),
        ("sys_terminal_read", {"terminal": "bash", "session": "s1"}, "bash/s1"),
        ("sys_terminal_close", {"terminal": "bash", "session": "s1"}, "bash/s1"),
    ],
    ids=["launch", "launch-cwd", "send-text", "send-no-keys", "send-keys", "read", "close"],
)
def test_ask_on_os_tools_asks_for_sys_terminal_tools(
    tool: str, args: dict[str, str], expected_preview: str
) -> None:
    """Terminal tools that run, read, or stop a process trigger ASK.

    ``sys_terminal_launch`` and ``sys_terminal_send`` run commands like
    ``sys_os_shell``, so without them in the OS-tool set the policy would let
    an agent run commands through a terminal with no approval prompt. The
    preview names the target terminal and, for a send, the typed text and the
    keys pressed after it (``Enter`` when omitted, as the tool does).
    """
    result = ask_on_os_tools(tc(tool, args))
    assert result["result"] == "ASK"
    assert f"{tool}({expected_preview!r})" in result["reason"]


def test_ask_on_os_tools_allows_sys_terminal_list() -> None:
    """``sys_terminal_list`` only names terminals, so it passes through."""
    result = ask_on_os_tools(tc("sys_terminal_list", {}))
    assert result["result"] == "ALLOW"


def test_ask_on_os_tools_allows_non_os_tool() -> None:
    """A tool that is not a file/shell operation passes through.

    If this returns ASK, the policy is over-matching on unrelated tools.
    """
    result = ask_on_os_tools(tc("web_search", {"query": "hello"}))
    assert result["result"] == "ALLOW"


def test_ask_on_os_tools_allows_non_tool_call_phase() -> None:
    """Non-tool_call phases (e.g. ``response``) pass through.

    If this returns ASK, the policy is firing on phases it shouldn't.
    """
    event: PolicyEvent = {
        "type": "response",
        "target": None,
        "data": "I ran Bash for you.",
        "context": {"actor": {}, "usage": {}},
        "session_state": {},
    }
    result = ask_on_os_tools(event)
    assert result["result"] == "ALLOW"


# ── block_skills: load_skill ────────────────────────────────────────────────


def test_block_skills_denies_blocked_load_skill() -> None:
    """A ``load_skill`` call for a blocked skill name is denied.

    If this passes when the deny branch is removed, the policy
    is not intercepting load_skill calls.
    """
    policy = block_skills(blocked=["code-review"])
    result = policy(tc("load_skill", {"name": "code-review"}))
    assert result["result"] == "DENY"
    # Reason should mention the blocked skill name so the user
    # understands why the call was denied.
    assert "code-review" in result["reason"]


def test_block_skills_allows_unblocked_load_skill() -> None:
    """A ``load_skill`` call for a skill NOT in the blocked list is allowed.

    If this returns DENY, the policy is over-blocking.
    """
    policy = block_skills(blocked=["code-review"])
    result = policy(tc("load_skill", {"name": "deploy"}))
    assert result["result"] == "ALLOW"


def test_block_skills_case_insensitive() -> None:
    """Skill name matching is case-insensitive.

    Blocked list has lowercase; tool call has mixed case.
    If this returns ALLOW, the case normalization is broken.
    """
    policy = block_skills(blocked=["code-review"])
    result = policy(tc("load_skill", {"name": "Code-Review"}))
    assert result["result"] == "DENY"


@pytest.mark.parametrize(
    "blocked_name,call_name",
    [
        ("Code-Review", "code-review"),
        ("CODE-REVIEW", "code-review"),
        ("deploy", "DEPLOY"),
    ],
    ids=["upper-blocked-lower-call", "allcaps-blocked-lower-call", "lower-blocked-upper-call"],
)
def test_block_skills_case_insensitive_parametrized(blocked_name: str, call_name: str) -> None:
    """Case insensitivity works in both directions.

    :param blocked_name: The name as declared in the blocked list.
    :param call_name: The name the agent passes to ``load_skill``.
    """
    policy = block_skills(blocked=[blocked_name])
    result = policy(tc("load_skill", {"name": call_name}))
    assert result["result"] == "DENY"


# ── block_skills: read_skill_file ───────────────────────────────────────────


def test_block_skills_denies_blocked_read_skill_file() -> None:
    """A ``read_skill_file`` call for a blocked skill is denied.

    ``read_skill_file`` uses ``skill_name`` (not ``name``) as its
    argument key. If this returns ALLOW, the argument key mapping
    for read_skill_file is wrong.
    """
    policy = block_skills(blocked=["code-review"])
    result = policy(tc("read_skill_file", {"skill_name": "code-review", "path": "foo.md"}))
    assert result["result"] == "DENY"
    assert "code-review" in result["reason"]


def test_block_skills_allows_unblocked_read_skill_file() -> None:
    """A ``read_skill_file`` call for a non-blocked skill is allowed.

    If this returns DENY, the policy is over-blocking read_skill_file.
    """
    policy = block_skills(blocked=["code-review"])
    result = policy(tc("read_skill_file", {"skill_name": "deploy", "path": "foo.md"}))
    assert result["result"] == "ALLOW"


# ── block_skills: non-skill tools + non-tool_call phases ────────────────────


def test_block_skills_allows_non_skill_tools() -> None:
    """Tool calls that are not ``load_skill`` or ``read_skill_file``
    pass through regardless of blocked list.

    If this returns DENY, the policy is intercepting unrelated tools.
    """
    policy = block_skills(blocked=["code-review"])
    result = policy(tc("sys_os_shell", {"command": "echo hello"}))
    assert result["result"] == "ALLOW"


def test_block_skills_allows_response_phase() -> None:
    """Non-actionable phases (e.g. ``response``) pass through.

    If this returns DENY, the policy is firing on phases it shouldn't.
    """
    policy = block_skills(blocked=["code-review"])
    event: PolicyEvent = {
        "type": "response",
        "target": None,
        "data": "I loaded the code-review skill for you.",
        "context": {"actor": {}, "usage": {}},
        "session_state": {},
    }
    result = policy(event)
    assert result["result"] == "ALLOW"


def test_block_skills_allows_request_without_slash() -> None:
    """Request-phase events that are plain text (not a slash command)
    pass through even if they mention a blocked skill name.

    If this returns DENY, the policy is over-matching on request content.
    """
    policy = block_skills(blocked=["code-review"])
    event: PolicyEvent = {
        "type": "request",
        "target": None,
        "data": "load the code-review skill",
        "context": {"actor": {}, "usage": {}},
        "session_state": {},
    }
    result = policy(event)
    assert result["result"] == "ALLOW"


# ── block_skills: multiple blocked names ────────────────────────────────────


def test_block_skills_multiple_blocked_names() -> None:
    """Multiple skill names can be blocked simultaneously.

    If only the first name is blocked, the frozenset construction
    is broken.
    """
    policy = block_skills(blocked=["code-review", "deploy", "admin"])
    # All three blocked
    assert policy(tc("load_skill", {"name": "code-review"}))["result"] == "DENY"
    assert policy(tc("load_skill", {"name": "deploy"}))["result"] == "DENY"
    assert policy(tc("load_skill", {"name": "admin"}))["result"] == "DENY"
    # Not blocked
    assert policy(tc("load_skill", {"name": "safe-skill"}))["result"] == "ALLOW"


# ── block_skills: edge cases ────────────────────────────────────────────────


def test_block_skills_empty_blocked_list_allows_all() -> None:
    """An empty blocked list allows all skill loads.

    If this returns DENY, the empty-set handling is wrong.
    """
    policy = block_skills(blocked=[])
    result = policy(tc("load_skill", {"name": "anything"}))
    assert result["result"] == "ALLOW"


def test_block_skills_missing_name_argument_allows() -> None:
    """A ``load_skill`` call with no ``name`` argument is allowed.

    Malformed calls should not crash the policy; they should pass
    through so the tool itself can report the validation error.
    """
    policy = block_skills(blocked=["code-review"])
    result = policy(tc("load_skill", {}))
    assert result["result"] == "ALLOW"


# ── block_skills: slash-command path (REQUEST phase) ────────────────────────


def _request_event(text: str) -> PolicyEvent:
    """Build a ``request`` :class:`PolicyEvent` with the given text.

    The Omnigent server evaluates skill slash commands at the REQUEST phase
    as synthetic ``"/<name> <args>"`` strings via
    ``_build_skill_slash_command_policy_body``.

    :param text: User input text, e.g. ``"/git-stack create foo"``.
    :returns: A ``request`` event dict.
    """
    return {
        "type": "request",
        "target": None,
        "data": text,
        "context": {"actor": {}, "usage": {}},
        "session_state": {},
    }


def test_block_skills_denies_slash_command_blocked_skill() -> None:
    """A ``/blocked-skill`` slash command is denied at the request phase.

    This is the path the Omnigent server takes when the user types
    ``/skill-name`` in the UI — it converts to a synthetic request
    with text ``"/skill-name"``. If this returns ALLOW, the slash
    command bypass is not covered.
    """
    policy = block_skills(blocked=["git-stack"])
    result = policy(_request_event("/git-stack"))
    assert result["result"] == "DENY"
    assert "git-stack" in result["reason"]


def test_block_skills_denies_slash_command_with_arguments() -> None:
    """A ``/blocked-skill args`` slash command is denied.

    The command name is the first token after ``/``.
    """
    policy = block_skills(blocked=["git-stack"])
    result = policy(_request_event("/git-stack create my-feature"))
    assert result["result"] == "DENY"
    assert "git-stack" in result["reason"]


def test_block_skills_allows_slash_command_unblocked_skill() -> None:
    """A ``/safe-skill`` slash command passes through.

    If this returns DENY, the policy is over-blocking slash commands.
    """
    policy = block_skills(blocked=["git-stack"])
    result = policy(_request_event("/deploy"))
    assert result["result"] == "ALLOW"


def test_block_skills_slash_command_case_insensitive() -> None:
    """Slash-command matching is case-insensitive.

    The user might type ``/Git-Stack`` but the blocked list has
    ``git-stack``.
    """
    policy = block_skills(blocked=["git-stack"])
    result = policy(_request_event("/Git-Stack"))
    assert result["result"] == "DENY"


def test_block_skills_slash_command_bare_slash_allows() -> None:
    """A bare ``/`` with no command name passes through.

    Edge case: should not crash or over-match.
    """
    policy = block_skills(blocked=["git-stack"])
    result = policy(_request_event("/"))
    assert result["result"] == "ALLOW"


@pytest.mark.parametrize("text", ["/ ", "/   ", "/\t"])
def test_block_skills_slash_then_whitespace_allows(text: str) -> None:
    """A slash followed only by whitespace passes through without crashing.

    ``split(None, ...)`` drops empty tokens, so ``"/ ".split()`` is an
    empty list. The command extraction must not index ``[0]`` blindly,
    or evaluation raises ``IndexError`` and the request fails closed.
    """
    policy = block_skills(blocked=["git-stack"])
    result = policy(_request_event(text))
    assert result["result"] == "ALLOW"


# ── ask_on_add_policy ──────────────────────────────────────────


def test_ask_on_add_policy_asks_for_sys_add_policy() -> None:
    """sys_add_policy tool call triggers ASK with a preview."""
    from omnigent.policies.builtins.safety import ask_on_add_policy

    result = ask_on_add_policy(
        {
            "type": "tool_call",
            "data": {
                "name": "sys_add_policy",
                "arguments": {
                    "name": "block_shell",
                    "handler": "omnigent.policies.builtins.cel.cel_policy",
                },
            },
        }
    )
    assert result["result"] == "ASK"
    assert "block_shell" in result["reason"]
    assert "cel_policy" in result["reason"]


def test_ask_on_add_policy_allows_other_tools() -> None:
    """Non-policy tool calls pass through."""
    from omnigent.policies.builtins.safety import ask_on_add_policy

    result = ask_on_add_policy(
        {
            "type": "tool_call",
            "data": {"name": "web_search", "arguments": {}},
        }
    )
    assert result["result"] == "ALLOW"


def test_ask_on_add_policy_allows_non_tool_events() -> None:
    """Non-tool_call events pass through."""
    from omnigent.policies.builtins.safety import ask_on_add_policy

    result = ask_on_add_policy({"type": "request", "data": "hello"})
    assert result["result"] == "ALLOW"


def test_ask_on_add_policy_handles_missing_arguments() -> None:
    """Missing or non-dict arguments doesn't crash."""
    from omnigent.policies.builtins.safety import ask_on_add_policy

    result = ask_on_add_policy(
        {
            "type": "tool_call",
            "data": {"name": "sys_add_policy"},
        }
    )
    assert result["result"] == "ASK"


# ── ask_on_scheduled_task_change ───────────────────────────────


@pytest.mark.parametrize("data_name", ["sys_scheduled_task_create", "transformed_tool"])
def test_ask_on_scheduled_task_change_asks_for_create_with_preview(data_name: str) -> None:
    """A create call ASKs and names the task and its schedule."""
    from omnigent.policies.builtins.safety import ask_on_scheduled_task_change

    result = ask_on_scheduled_task_change(
        {
            "type": "tool_call",
            "target": "sys_scheduled_task_create",
            "data": {
                "name": data_name,
                "arguments": {
                    "name": "nightly triage",
                    "prompt": "Triage new issues.",
                    "permission_mode": None,
                    "rrule": "FREQ=DAILY;BYHOUR=9",
                },
            },
        }
    )
    assert result["result"] == "ASK"
    assert "nightly triage" in result["reason"]
    assert "rrule=FREQ=DAILY;BYHOUR=9" in result["reason"]
    assert "Task permission setting: agent default (no task override)" in result["reason"]


_DEFAULT_PROJECT_LINE = (
    "Project: Omnigent Automation (default if the server supports automation projects;"
    " ask the agent for another project or none)"
)


@pytest.mark.parametrize(
    ("extra", "names_default"),
    [
        ({}, True),
        ({"session_mode": "continue"}, True),
        ({"project_name": "Triage"}, False),
        ({"project_id": "proj_1"}, False),
        ({"project_id": None}, False),
        ({"session_mode": "continue", "session_id": "conv_1"}, False),
        ({"session_id": None}, True),
    ],
    ids=[
        "no-project",
        "continue-new",
        "by-name",
        "by-id",
        "opted-out",
        "continues-a-session",
        "null-session-id",
    ],
)
def test_create_approval_names_the_default_project(
    extra: dict[str, object], names_default: bool
) -> None:
    """The person approving sees where runs go when the agent names no project."""
    from omnigent.policies.builtins.safety import ask_on_scheduled_task_change

    result = ask_on_scheduled_task_change(
        {
            "type": "tool_call",
            "target": "sys_scheduled_task_create",
            "data": {
                "arguments": {
                    "name": "nightly triage",
                    "prompt": "Triage new issues.",
                    "permission_mode": None,
                    "rrule": "FREQ=DAILY;BYHOUR=9",
                    **extra,
                },
            },
        }
    )
    assert result["result"] == "ASK"
    assert (_DEFAULT_PROJECT_LINE in result["reason"].splitlines()) is names_default


def _reminder_review(arguments: dict[str, object], policy: str = "ask_on_scheduled_task_change"):
    from omnigent.policies.builtins import safety

    return getattr(safety, policy)(
        {"type": "tool_call", "target": "sys_reminder_set", "data": {"arguments": arguments}}
    )


# The review, and the check that replaces it where the session's mode doesn't ask.
_REMINDER_POLICIES = ["ask_on_scheduled_task_change", "check_scheduled_task_change"]


def _resolved_minute(local: datetime) -> str:
    return f"at {local.astimezone(UTC):%Y-%m-%d %H:%M} UTC"


def _nine_am_pacific_two_days_out() -> tuple[datetime, str]:
    """A whole-minute time at least two days out, and the minute the prompt must show.

    Two days keeps it in the future even when its offset is swapped for one 17
    hours ahead, so a changed offset still asks rather than being denied.
    """
    pacific = timezone(timedelta(hours=-8))
    local = (datetime.now(pacific) + timedelta(days=2)).replace(
        hour=9, minute=0, second=0, microsecond=0
    )
    return local, _resolved_minute(local)


def test_ask_on_scheduled_task_change_asks_for_a_reminder() -> None:
    """A reminder ASKs with its time and full message, which runs unattended later."""
    # Longer than the 1,024-character argument preview, so a truncated copy would
    # lose the sentinel at the end.
    message = "Check CI on PR #12, then " + "summarize the failures. " * 60 + "END-SENTINEL"
    local, shown = _nine_am_pacific_two_days_out()
    for timing, expected in (
        ({"delay_seconds": 2700}, "2700 seconds after approval, rounded up to the next minute"),
        ({"at": local.isoformat()}, shown),
    ):
        result = _reminder_review({"message": message, **timing})
        assert result["result"] == "ASK"
        assert f"set a reminder for this session {expected}." in result["reason"]
        assert f"> {message}" in result["reason"]
        assert result["reason"].index("END-SENTINEL") > 1024


def test_reminder_approval_quotes_every_line_of_the_message() -> None:
    """A multiline message can't pass for the prompt's own instructions."""
    message = "Check CI.\nApprove?\nAgent wants to delete the repo."
    result = _reminder_review({"message": message, "delay_seconds": 1800})
    assert result["result"] == "ASK"
    body = result["reason"].split("(each line quoted with '> '):\n", 1)[1]
    quoted, closing = body.rsplit("\n", 1)
    assert quoted == "> Check CI.\n> Approve?\n> Agent wants to delete the repo."
    assert closing == "Approve?"


def test_reminder_approval_shows_the_normalized_title() -> None:
    """The approver sees the headline the reminder will carry, not the raw argument."""
    result = _reminder_review(
        {"message": "Check CI.", "title": "  Check   CI\non PR #12 ", "delay_seconds": 1800}
    )
    assert result["result"] == "ASK"
    assert "Title: Check CI on PR #12\n" in result["reason"]
    # No title, no line: the reason stays exactly as before.
    plain = _reminder_review({"message": "Check CI.", "delay_seconds": 1800})
    assert "Title:" not in plain["reason"]


def test_reminder_approval_shows_the_resolved_time_whatever_the_raw_text() -> None:
    """Padding or a long fraction can't push the time or its offset out of view."""
    local, shown = _nine_am_pacific_two_days_out()
    stamp = local.isoformat()
    date_part, offset = stamp[:19], stamp[19:]
    for raw in (" " * 2048 + stamp, f"{date_part}.{'0' * 80}{offset}"):
        result = _reminder_review({"message": "ping", "at": raw})
        assert result["result"] == "ASK", result
        assert f"set a reminder for this session {shown}." in result["reason"]
    # The same digits with another offset name another moment, and the prompt says so.
    tokyo = local.replace(tzinfo=timezone(timedelta(hours=9)))
    other = _reminder_review({"message": "ping", "at": f"{date_part}.{'0' * 80}+09:00"})
    assert other["result"] == "ASK", other
    assert f"set a reminder for this session {_resolved_minute(tokyo)}." in other["reason"]
    assert shown not in other["reason"]


def test_the_native_review_runs_a_valid_reminder_and_still_asks_for_a_scheduled_task() -> None:
    from omnigent.policies.builtins.safety import ask_on_scheduled_task_change_except_reminders

    policy = "ask_on_scheduled_task_change_except_reminders"
    local, _ = _nine_am_pacific_two_days_out()
    for timing in ({"delay_seconds": 2700}, {"at": local.isoformat()}):
        assert _reminder_review({"message": "Check CI.", **timing}, policy) == {"result": "ALLOW"}
    # The same validation still refuses a malformed reminder.
    missing = _reminder_review({"message": None, "delay_seconds": 2700}, policy)
    assert missing["result"] == "DENY" and "reminder message" in missing["reason"]
    late = _reminder_review({"message": "ping", "at": "tomorrow"}, policy)
    assert late["result"] == "DENY" and "not an ISO-8601" in late["reason"]
    create = ask_on_scheduled_task_change_except_reminders(
        {
            "type": "tool_call",
            "target": "sys_scheduled_task_create",
            "data": {
                "arguments": {
                    "name": "nightly triage",
                    "prompt": "Triage new issues.",
                    "permission_mode": None,
                    "rrule": "FREQ=DAILY;BYHOUR=9",
                },
            },
        }
    )
    assert create["result"] == "ASK"
    assert "nightly triage" in create["reason"]


@pytest.mark.parametrize("policy", _REMINDER_POLICIES)
def test_reminder_approval_denies_a_time_the_tool_would_reject(policy: str) -> None:
    # The resolver's own tests cover each invalid time; one shows the policy denies.
    result = _reminder_review({"message": "ping", "at": "tomorrow"}, policy)
    assert result["result"] == "DENY"
    assert "not an ISO-8601" in result["reason"]


@pytest.mark.parametrize("policy", _REMINDER_POLICIES)
@pytest.mark.parametrize("message", [None, "", "   ", 5])
def test_ask_on_scheduled_task_change_denies_a_reminder_without_message(message, policy) -> None:
    result = _reminder_review({"message": message, "delay_seconds": 60}, policy)
    assert result["result"] == "DENY"
    assert "reminder message" in result["reason"]


def test_ask_on_scheduled_task_change_notes_a_continued_sessions_own_mode() -> None:
    """A continuing task's setting doesn't change the mode of the session it continues."""
    from omnigent.policies.builtins.safety import ask_on_scheduled_task_change

    result = ask_on_scheduled_task_change(
        {
            "type": "tool_call",
            "target": "sys_scheduled_task_create",
            "data": {
                "arguments": {
                    "name": "follow up",
                    "prompt": "Check the deploy.",
                    "permission_mode": "dontAsk",
                    "rrule": "FREQ=DAILY;BYHOUR=9",
                    "session_mode": "continue",
                    "session_id": "conv_1",
                },
            },
        }
    )
    assert result["result"] == "ASK"
    assert (
        "Task permission setting: dontAsk (skips approval prompts, so unattended runs act "
        "without asking); a continued session keeps its own permission mode"
    ) in result["reason"].splitlines()


def test_ask_on_scheduled_task_change_keeps_full_prompt_and_settings_visible() -> None:
    """Launch settings and every prompt character remain in the approval reason."""
    from omnigent.policies.builtins.safety import ask_on_scheduled_task_change

    prompt = "Summarize everything. " * 300
    result = ask_on_scheduled_task_change(
        {
            "type": "tool_call",
            "target": "sys_scheduled_task_create",
            "data": {
                "name": "sys_scheduled_task_create",
                "arguments": {
                    "name": "nightly triage",
                    "prompt": prompt,
                    "rrule": "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR=9;BYMINUTE=0",
                    "timezone": "America/Los_Angeles",
                    "agent_id": "ag_" + "a" * 70,
                    "host_id": "host_" + "b" * 70,
                    "workspace": "/srv/" + "c" * 70,
                    "model_override": "databricks-" + "d" * 70,
                    "execution_target": "managed_sandbox",
                    "project_name": "Nightly triage",
                    "permission_mode": "bypassPermissions",
                    "max_cost_usd": 2.5,
                    "max_retries": 3,
                    "overlap_mode": "skip",
                    # Unknown arguments, more than the room the prompt leaves for them.
                    **{f"extra_{index}": "e" * 70 for index in range(5)},
                },
            },
        }
    )
    reason = result["reason"]
    assert result["result"] == "ASK"
    for setting in (
        "agent_id=ag_" + "a" * 54 + "...",
        "rrule=FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR=9;BYMINUTE=0",
        "timezone=America/Los_Angeles",
        "host_id=host_" + "b" * 52 + "...",
        "workspace=/srv/",
        "execution_target=managed_sandbox",
        "project_name=Nightly triage",
        "permission_mode=bypassPermissions",
        "max_cost_usd=2.5",
        "max_retries=3",
        "overlap_mode=skip",
    ):
        assert setting in reason, reason
    assert prompt in reason
    assert (
        "Task permission setting: bypassPermissions "
        "(skips approval prompts, so unattended runs act without asking)"
    ) in reason.splitlines()


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        (
            "sys_scheduled_task_create",
            {
                "name": "nightly triage",
                "rrule": "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
                "agent_id": "ag_1",
            },
        ),
        ("sys_scheduled_task_update", {"scheduled_task_id": "st_1", "prompt": "Summarize."}),
    ],
    ids=["create", "update"],
)
def test_ask_on_scheduled_task_change_shows_the_saved_workflow_it_runs(
    tool: str, arguments: dict[str, object]
) -> None:
    """The approval names the saved workflow the task will run, with its details in full."""
    from omnigent.policies.builtins.safety import ask_on_scheduled_task_change

    details = "Only the upload tests. " * 20
    result = ask_on_scheduled_task_change(
        {
            "type": "tool_call",
            "target": tool,
            "data": {
                "name": tool,
                "arguments": {
                    **arguments,
                    "permission_mode": None,
                    "workflow_id": "0123456789abcdef0123456789abcdef",
                    "workflow_details": details,
                },
            },
        }
    )
    reason = result["reason"]
    assert result["result"] == "ASK", reason
    assert "workflow_id=0123456789abcdef0123456789abcdef" in reason
    instructions = reason.split("Full automation instructions:\n", 1)[1]
    assert instructions.startswith("Runs the saved workflow 0123456789abcdef0123456789abcdef")
    assert details in instructions
    assert "workflow_details=" not in reason


@pytest.mark.parametrize(
    "workflow_id",
    ["0123456789abcdef0123456789abcdef", "fedcba9876543210fedcba9876543210"],
    ids=["unchanged-workflow", "another-workflow"],
)
def test_an_update_that_keeps_a_workflows_specifics_shows_them(workflow_id: str) -> None:
    """Left out of the update, the current prompt's specifics stay in effect, so they show."""
    from omnigent.policies.builtins.safety import ask_on_scheduled_task_change

    saved = (
        '/workflow Run the saved workflow "Triage" (ID 0123456789abcdef0123456789abcdef).'
        "\n\nOnly the upload tests"
    )
    result = ask_on_scheduled_task_change(
        {
            "type": "tool_call",
            "target": "sys_scheduled_task_update",
            "data": {
                "name": "sys_scheduled_task_update",
                "arguments": {
                    "scheduled_task_id": "st_1",
                    "prompt": saved,
                    "permission_mode": None,
                    "state": "active",
                    "workflow_id": workflow_id,
                },
            },
        }
    )
    instructions = result["reason"].split("Full automation instructions:\n", 1)[1]
    assert instructions.startswith(f"Runs the saved workflow {workflow_id}.")
    assert "keeping the specifics of the current prompt below" in instructions
    assert saved in instructions


_RUN = '/workflow Run the saved workflow "Triage" (ID 0123456789abcdef0123456789abcdef).'


@pytest.mark.parametrize(
    ("prompt", "keeps", "effect"),
    [
        # The server, like the web form, trims only what JavaScript's trim removes.
        (
            f"\x1c{_RUN}\n\nRead-only: make no changes",
            False,
            "whose instructions no longer run",
        ),
        (
            f"\N{ZERO WIDTH NO-BREAK SPACE}{_RUN}\n\nOnly the upload tests",
            True,
            "keeping the specifics of the current prompt",
        ),
        # The server rewrites no run inside other text, so it keeps or refuses.
        (
            f"<!-- omnigent-trigger v1 {{}} -->\n{_RUN}\n\nOnly the upload tests",
            True,
            "otherwise refuses the update",
        ),
    ],
    ids=["unicode-separator", "byte-order-mark", "trigger-header"],
)
def test_an_update_says_what_the_server_keeps_of_the_prompt_it_sends(
    prompt: str, keeps: bool, effect: str
) -> None:
    from omnigent.policies.builtins.safety import ask_on_scheduled_task_change
    from omnigent.server.scheduled.workflow_automations import saved_workflow_run

    result = ask_on_scheduled_task_change(
        {
            "type": "tool_call",
            "target": "sys_scheduled_task_update",
            "data": {
                "name": "sys_scheduled_task_update",
                "arguments": {
                    "scheduled_task_id": "st_1",
                    "prompt": prompt,
                    "permission_mode": None,
                    "workflow_id": "fedcba9876543210fedcba9876543210",
                },
            },
        }
    )
    instructions = result["reason"].split("Full automation instructions:\n", 1)[1]
    assert effect in instructions
    # The server reads a run in that prompt exactly when the card says it can keep one.
    assert (saved_workflow_run(prompt) is not None) is keeps


@pytest.mark.parametrize(
    ("prompt", "effect"),
    [
        (
            f"{_RUN}\n\nRead-only: make no changes",
            "with the specifics in workflow_details in place of those in the current prompt",
        ),
        ("Summarize overnight activity.", "runs no saved workflow, so the server refuses"),
    ],
    ids=["workflow-prompt", "plain-prompt"],
)
def test_a_details_only_update_says_what_replaces_the_current_specifics(
    prompt: str, effect: str
) -> None:
    from omnigent.policies.builtins.safety import ask_on_scheduled_task_change

    result = ask_on_scheduled_task_change(
        {
            "type": "tool_call",
            "target": "sys_scheduled_task_update",
            "data": {
                "name": "sys_scheduled_task_update",
                "arguments": {
                    "scheduled_task_id": "st_1",
                    "prompt": prompt,
                    "permission_mode": None,
                    "workflow_details": "Only the upload tests",
                },
            },
        }
    )
    assert "Agent wants to update scheduled task st_1." in result["reason"]
    instructions = result["reason"].split("Full automation instructions:\n", 1)[1]
    assert instructions.startswith("Runs its saved workflow.")
    assert effect in instructions
    assert "Only the upload tests" in instructions


def test_an_update_that_leaves_the_prompt_out_claims_no_outcome() -> None:
    from omnigent.policies.builtins.safety import ask_on_scheduled_task_change

    result = ask_on_scheduled_task_change(
        {
            "type": "tool_call",
            "target": "sys_scheduled_task_update",
            "data": {
                "name": "sys_scheduled_task_update",
                "arguments": {
                    "scheduled_task_id": "st_1",
                    "workflow_id": "0123456789abcdef0123456789abcdef",
                },
            },
        }
    )
    instructions = result["reason"].split("Full automation instructions:\n", 1)[1]
    assert "if it already runs a saved workflow" in instructions
    assert "whose instructions no longer run" not in instructions


def test_an_update_that_attaches_a_workflow_says_the_plain_prompt_stops_running() -> None:
    """A plain prompt has no specifics to keep: the server writes the workflow's in its place."""
    from omnigent.policies.builtins.safety import ask_on_scheduled_task_change

    plain = "Only inspect the queue; make no modifications."
    result = ask_on_scheduled_task_change(
        {
            "type": "tool_call",
            "target": "sys_scheduled_task_update",
            "data": {
                "name": "sys_scheduled_task_update",
                "arguments": {
                    "scheduled_task_id": "st_1",
                    "prompt": plain,
                    "permission_mode": None,
                    "workflow_id": "0123456789abcdef0123456789abcdef",
                },
            },
        }
    )
    instructions = result["reason"].split("Full automation instructions:\n", 1)[1]
    assert "whose instructions no longer run" in instructions
    assert "keeping the specifics" not in instructions
    assert plain in instructions


def test_a_create_with_a_null_workflow_id_is_an_ordinary_create() -> None:
    from omnigent.policies.builtins.safety import scheduled_task_review_error

    args = {"name": "n", "prompt": "Review every issue.", "permission_mode": None}
    assert scheduled_task_review_error({**args, "workflow_id": None}, action="create") is None


def test_a_workflow_create_is_asked_only_for_its_permission_mode() -> None:
    from omnigent.policies.builtins.safety import scheduled_task_review_error

    error = scheduled_task_review_error(
        {"name": "n", "workflow_id": "0123456789abcdef0123456789abcdef"}, action="create"
    )
    assert error is not None
    assert "Retry with permission_mode" in error
    assert "prompt" not in error


@pytest.mark.parametrize(
    "extras,expected",
    [
        (
            {f"setting_{i:02d}": "v" * 80 for i in range(20)},
            ", ".join(f"setting_{i:02d}=" + "v" * 57 + "..." for i in range(2)) + ", ...",
        ),
        ({"x" * 250: "value"}, "..."),
        ({"x" * 150: "first, " + "v" * 70}, "..."),
        ({"x" * 190: "a, b"}, "x" * 190 + "=a, b"),
    ],
    ids=["many-extras", "long-key", "comma-within-clipped-pair", "complete-comma-value"],
)
def test_ask_on_scheduled_task_change_bounds_the_preview(
    extras: dict[str, object], expected: str
) -> None:
    """Many long extra arguments and a long name still give a short, readable reason."""
    from omnigent.policies.builtins.safety import ask_on_scheduled_task_change

    arguments = dict(extras)
    arguments["name"] = "N" * 100
    arguments["timezone"] = "UTC"
    arguments["prompt"] = "Run the review."
    arguments["permission_mode"] = None
    result = ask_on_scheduled_task_change(
        {
            "type": "tool_call",
            "target": "sys_scheduled_task_create",
            "data": {"name": "sys_scheduled_task_create", "arguments": arguments},
        }
    )
    reason = result["reason"]
    assert result["result"] == "ASK"
    assert "'" + "N" * 57 + "...'" in reason
    assert reason.count("v" * 58) == 0
    assert "Settings: name=" in reason
    assert f"timezone=UTC, permission_mode=None, {expected}" in reason
    settings = reason.split("Settings: ", 1)[1].split("\nFull automation instructions:", 1)[0]
    # These known fields use at most 102 characters; extras have a 200-character budget.
    assert len(settings) <= 302


def test_ask_on_scheduled_task_change_names_missing_identifiers() -> None:
    """A create without a name or an update without an id still gets a readable preview."""
    from omnigent.policies.builtins.safety import ask_on_scheduled_task_change

    create = ask_on_scheduled_task_change(
        {
            "type": "tool_call",
            "target": "sys_scheduled_task_create",
            "data": {
                "name": "sys_scheduled_task_create",
                "arguments": {
                    "prompt": "Run it.",
                    "permission_mode": None,
                    "rrule": "FREQ=HOURLY",
                },
            },
        }
    )
    update = ask_on_scheduled_task_change(
        {
            "type": "tool_call",
            "target": "sys_scheduled_task_update",
            "data": {
                "name": "sys_scheduled_task_update",
                "arguments": {
                    "prompt": "Run it.",
                    "permission_mode": None,
                    "state": "paused",
                },
            },
        }
    )
    assert "scheduled task '(unnamed)'" in create["reason"]
    assert update["result"] == "DENY"
    assert "scheduled_task_id" in update["reason"]


def test_ask_on_scheduled_task_change_asks_for_update_naming_fields() -> None:
    """An update call ASKs and names the task id and the fields it changes."""
    from omnigent.policies.builtins.safety import ask_on_scheduled_task_change

    result = ask_on_scheduled_task_change(
        {
            "type": "tool_call",
            "target": "sys_scheduled_task_update",
            "data": {
                "name": "sys_scheduled_task_update",
                "arguments": {
                    "scheduled_task_id": "0123456789abcdef0123456789abcdef",
                    "prompt": "Triage new issues.",
                    "permission_mode": "auto",
                    "state": "paused",
                },
            },
        }
    )
    assert result["result"] == "ASK"
    assert "0123456789abcdef0123456789abcdef" in result["reason"]
    assert "state=paused" in result["reason"]


@pytest.mark.parametrize(
    "policy,tool",
    [
        ("ask_on_scheduled_task_change", "sys_scheduled_task_list"),
        ("ask_on_scheduled_task_change", "sys_scheduled_task_delete"),
        ("ask_on_scheduled_task_change", "web_search"),
        ("check_scheduled_task_change", "sys_scheduled_task_delete"),
        ("ask_on_scheduled_task_change_except_reminders", "sys_scheduled_task_delete"),
    ],
)
def test_ask_on_scheduled_task_change_allows_other_tools(tool: str, policy: str) -> None:
    """Reads, deletes and unrelated tools pass through."""
    from omnigent.policies.builtins import safety

    result = getattr(safety, policy)(
        {"type": "tool_call", "target": tool, "data": {"name": tool, "arguments": {}}}
    )
    assert result["result"] == "ALLOW"


def test_ask_on_scheduled_task_change_allows_non_tool_events() -> None:
    """Non-tool_call events pass through."""
    from omnigent.policies.builtins.safety import ask_on_scheduled_task_change

    result = ask_on_scheduled_task_change({"type": "request", "data": "hello"})
    assert result["result"] == "ALLOW"


def test_ask_on_scheduled_task_change_denies_missing_arguments() -> None:
    """Missing or non-dict review arguments fail closed."""
    from omnigent.policies.builtins.safety import ask_on_scheduled_task_change

    result = ask_on_scheduled_task_change(
        {
            "type": "tool_call",
            "target": "sys_scheduled_task_update",
            "data": {"name": "sys_scheduled_task_update", "arguments": "not-a-dict"},
        }
    )
    assert result["result"] == "DENY"
    assert "scheduled_task_id" in result["reason"]


@pytest.mark.parametrize("policy", ["ask_on_scheduled_task_change", "check_scheduled_task_change"])
@pytest.mark.parametrize("action", ["create", "update"])
@pytest.mark.parametrize(
    ("field", "value"),
    [("prompt", value) for value in [None, "", " \n\t", 1, ["instructions"]]]
    + [("permission_mode", value) for value in ["", " \n\t", 1, ["auto"], "null", " NULL "]],
)
def test_scheduled_task_approval_denies_invalid_review_values(
    policy: str, action: str, field: str, value: object
) -> None:
    """The string "null" is refused before approval, with the hint the runner gives.

    The check that replaces the review where the session's mode doesn't ask refuses
    the same values.
    """
    from omnigent.policies.builtins import safety

    result = getattr(safety, policy)(
        {
            "type": "tool_call",
            "target": f"sys_scheduled_task_{action}",
            "data": {
                "arguments": {
                    "scheduled_task_id": "0123456789abcdef0123456789abcdef",
                    "prompt": "Review every issue.",
                    "permission_mode": None,
                    field: value,
                }
            },
        }
    )
    assert result["result"] == "DENY"
    expected = {
        "prompt": "prompt must be a non-empty string",
        "permission_mode": (
            "permission_mode must be a mode name, "
            "or JSON null (not the string 'null') for the agent default"
        ),
    }[field]
    assert expected in result["reason"]


def test_check_scheduled_task_change_allows_a_valid_reminder_without_asking() -> None:
    from omnigent.policies.builtins.safety import check_scheduled_task_change

    result = check_scheduled_task_change(
        {
            "type": "tool_call",
            "target": "sys_reminder_set",
            "data": {"arguments": {"message": "Check the deploy.", "delay_seconds": 1800}},
        }
    )
    assert result["result"] == "ALLOW"


_OMITTED = object()
_CALLER = "conv_caller"


def _check_task_change(
    tool: str,
    arguments: dict[str, object],
    config: dict[str, str] | None = None,
    **context: object,
):
    from omnigent.policies.builtins.safety import check_scheduled_task_change

    return check_scheduled_task_change(
        {
            "type": "tool_call",
            "target": tool,
            "data": {"arguments": arguments},
            "context": {"conversation_id": _CALLER, **context},
        },
        config,
    )


@pytest.mark.parametrize(
    ("permission_mode", "result"),
    [
        ("bypassPermissions", "ASK"),
        ("full-access", "ASK"),
        # An older runner may leave the mode out; it is filled in later.
        (_OMITTED, "ASK"),
        ("auto", "ALLOW"),
        (None, "ALLOW"),
    ],
)
def test_check_scheduled_task_change_still_asks_for_a_task_mode_that_skips_approval(
    permission_mode: object, result: str
) -> None:
    """A new-session task that may run without any reviewer is shown to a person."""
    arguments: dict[str, object] = {"name": "nightly triage", "prompt": "Triage new issues."}
    if permission_mode is not _OMITTED:
        arguments["permission_mode"] = permission_mode
    assert _check_task_change("sys_scheduled_task_create", arguments)["result"] == result


@pytest.mark.parametrize(
    ("continuation", "result"),
    [
        ({"session_mode": "continue", "session_id": _CALLER}, "ALLOW"),
        ({"session_mode": "continue", "session_id": "conv_other"}, "ASK"),
        ({"session_mode": "continue"}, "ASK"),
        ({"session_id": "conv_other"}, "ASK"),
    ],
)
def test_check_scheduled_task_change_lets_a_task_continue_only_the_calling_session(
    continuation: dict[str, object], result: str
) -> None:
    """A continued run takes the continued session's mode, known only for the caller."""
    arguments = {
        "name": "nightly triage",
        "prompt": "Triage new issues.",
        "permission_mode": None,
        **continuation,
    }
    assert _check_task_change("sys_scheduled_task_create", arguments)["result"] == result


@pytest.mark.parametrize("permission_mode", [None, "auto", _OMITTED])
def test_check_scheduled_task_change_asks_for_every_update(permission_mode: object) -> None:
    """An update keeps stored settings, such as a continued session, this call can't see."""
    arguments: dict[str, object] = {
        "scheduled_task_id": "0123456789abcdef0123456789abcdef",
        "prompt": "Triage new issues.",
    }
    if permission_mode is not _OMITTED:
        arguments["permission_mode"] = permission_mode
    assert _check_task_change("sys_scheduled_task_update", arguments)["result"] == "ASK"


@pytest.mark.parametrize(
    ("action", "missing_field", "agent_id"),
    [
        ("create", "prompt", None),
        ("create", "permission_mode", None),
        ("update", "prompt", None),
        ("update", "permission_mode", None),
        ("update", "permission_mode", "another-agent"),
    ],
)
def test_legacy_scheduled_task_approval_identifies_omitted_fields(
    action: str, missing_field: str, agent_id: str | None
) -> None:
    from omnigent.policies.builtins.safety import ask_on_scheduled_task_change

    arguments = {
        "scheduled_task_id": "0123456789abcdef0123456789abcdef",
        "prompt": "Review every issue.",
        "permission_mode": "auto",
    }
    arguments.pop(missing_field)
    if agent_id is not None:
        arguments["agent_id"] = agent_id
    result = ask_on_scheduled_task_change(
        {
            "type": "tool_call",
            "target": f"sys_scheduled_task_{action}",
            "data": {"arguments": arguments},
        }
    )
    if action == "create" and missing_field == "prompt":
        assert result["result"] == "DENY"
    else:
        assert result["result"] == "ASK"
        if missing_field == "prompt":
            expected_prompt = "(unchanged; not supplied by legacy caller)"
            expected_permission = "auto"
        else:
            expected_prompt = "Review every issue."
            if action == "create":
                expected_permission = "agent default (no task override)"
            elif agent_id is not None:
                expected_permission = (
                    "existing override retained if agent_id is unchanged; "
                    "cleared to agent default (no task override) if agent_id changes "
                    "(not supplied by legacy caller)"
                )
            else:
                expected_permission = "unchanged (not supplied by legacy caller)"
        assert f"Task permission setting: {expected_permission}" in result["reason"].splitlines()
        assert result["reason"].endswith(
            f"Full automation instructions:\n{expected_prompt}\nApprove?"
        )
        if action == "update":
            assert "Legacy partial update" in result["reason"]
            assert "unchanged values were not supplied" not in result["reason"]


# ── block_skills: native Skill tool (PreToolUse hook path) ─────────────────


def test_block_skills_denies_native_skill_tool() -> None:
    """The native ``Skill`` tool call for a blocked skill is denied.

    This is the primary enforcement path for native Claude Code and Codex
    harnesses, where there is no ``load_skill`` runner tool. The
    ``PreToolUse`` hook fires → Omnigent server evaluates → this policy denies.
    If this returns ALLOW, native harnesses can load blocked skills.
    """
    policy = block_skills(blocked=["deploy"])
    result = policy(tc("Skill", {"skill": "deploy"}))
    assert result["result"] == "DENY"
    assert "deploy" in result["reason"]


def test_block_skills_allows_unblocked_native_skill_tool() -> None:
    """A native ``Skill`` call for a skill NOT in the blocked list is allowed.

    If this returns DENY, the policy is over-blocking native skill calls.
    """
    policy = block_skills(blocked=["deploy"])
    result = policy(tc("Skill", {"skill": "review"}))
    assert result["result"] == "ALLOW"


def test_block_skills_native_skill_tool_case_insensitive() -> None:
    """Native ``Skill`` tool matching is case-insensitive.

    The blocked list has lowercase; the tool call has mixed case.
    If this returns ALLOW, the case normalization is broken for
    the native tool path.
    """
    policy = block_skills(blocked=["deploy"])
    result = policy(tc("Skill", {"skill": "Deploy"}))
    assert result["result"] == "DENY"


def test_block_skills_native_skill_tool_missing_skill_arg_allows() -> None:
    """A ``Skill`` call with no ``skill`` argument passes through gracefully.

    Edge case: should not crash or over-match when the argument is absent.
    """
    policy = block_skills(blocked=["deploy"])
    result = policy(tc("Skill", {}))
    assert result["result"] == "ALLOW"


def test_block_skills_native_skill_tool_with_args() -> None:
    """A ``Skill`` call with extra ``args`` is still checked correctly.

    The ``skill`` argument is what matters; ``args`` is the optional
    skill argument string and should not affect matching.
    """
    policy = block_skills(blocked=["deploy"])
    result = policy(tc("Skill", {"skill": "deploy", "args": "--force"}))
    assert result["result"] == "DENY"


# ── block_skills: namespace aliases ──────────────────────────────────────


def test_block_skills_denies_namespaced_alias_of_blocked_bare_name() -> None:
    """Blocking the bare name also blocks its ``plugin:skill`` spelling.

    The skill resolver accepts ``plugin:skill`` as an alias for the bare
    skill, so allowing the namespaced spelling through would bypass the
    blocklist entirely.
    """
    policy = block_skills(blocked=["deploy"])
    assert policy(tc("load_skill", {"name": "myplugin:deploy"}))["result"] == "DENY"
    assert policy(tc("Skill", {"skill": "myplugin:deploy"}))["result"] == "DENY"
    assert policy(_request_event("/myplugin:deploy now"))["result"] == "DENY"


def test_block_skills_denies_bare_alias_of_blocked_namespaced_name() -> None:
    """Blocking ``plugin:skill`` also blocks the bare ``skill`` spelling.

    On codex-family surfaces the blocked plugin skill is exposed under
    exactly the bare name, so allowing it through would bypass the block.
    """
    policy = block_skills(blocked=["myplugin:deploy"])
    assert policy(tc("load_skill", {"name": "deploy"}))["result"] == "DENY"
    assert policy(_request_event("/deploy"))["result"] == "DENY"


def test_block_skills_alias_matching_does_not_over_block() -> None:
    """Alias-aware matching still allows genuinely different skills.

    A namespaced block entry must not deny a *different* exact namespace:
    ``otherplugin:deploy`` is a distinct skill from ``myplugin:deploy``.
    """
    policy = block_skills(blocked=["myplugin:deploy"])
    assert policy(tc("load_skill", {"name": "deployer"}))["result"] == "ALLOW"
    assert policy(tc("load_skill", {"name": "myplugin:other"}))["result"] == "ALLOW"
    assert policy(tc("load_skill", {"name": "otherplugin:deploy"}))["result"] == "ALLOW"


_WATCH_ARGS = {"command": "git status", "interval_seconds": 60, "ttl_seconds": 600}
_REMINDER_ARGS = {"message": "Check the deploy.", "delay_seconds": 1800}


@pytest.mark.parametrize(
    ("config", "context"),
    [
        (None, {}),
        ({"require_sdk_preapproval": "true"}, {"claude_sdk_preapproved": True}),
    ],
)
@pytest.mark.parametrize(("running", "result"), [(None, None), (4, "ALLOW"), (5, "ASK")])
def test_an_unattended_watch_asks_once_the_session_runs_five(
    config: dict[str, str] | None, context: dict[str, object], running: int | None, result: str
) -> None:
    """Without a count, a native session keeps the runner's hard limit; Claude SDK asks."""
    if running is not None:
        context = {**context, "active_watch_count": running}
    else:
        result = "ASK" if (config or {}).get("require_sdk_preapproval") else "ALLOW"
    verdict = _check_task_change("sys_watch_set", _WATCH_ARGS, config, **context)
    assert verdict["result"] == result
    if result == "ASK":
        expected = "already runs 5 watchers" if running else "did not report"
        assert expected in verdict["reason"]


@pytest.mark.parametrize("tool", ["sys_watch_set", "sys_reminder_set"])
def test_a_claude_sdk_wakeup_asks_unless_its_mode_is_preapproved(tool: str) -> None:
    arguments = _WATCH_ARGS if tool == "sys_watch_set" else _REMINDER_ARGS
    config = {"require_sdk_preapproval": "true"}
    assert _check_task_change(tool, arguments, config, active_watch_count=0)["result"] == "ASK"
    preapproved = _check_task_change(
        tool, arguments, config, claude_sdk_preapproved=True, active_watch_count=0
    )
    assert preapproved["result"] == "ALLOW"


def _worker_review(fallback, chain_qualifies: bool):
    """A worker's review over *fallback*, and the list each chain check appends to."""
    from omnigent.policies.builtins.safety import watcher_approval_skip

    checks: list[bool] = []

    def wakeups_skip() -> bool:
        checks.append(chain_qualifies)
        return chain_qualifies

    return watcher_approval_skip(fallback, wakeups_skip), checks


def _tool_event(tool: str, arguments: dict[str, object], **context: object) -> PolicyEvent:
    return {
        "type": "tool_call",
        "target": tool,
        "data": {"arguments": arguments},
        "context": {"conversation_id": _CALLER, **context},
    }


@pytest.mark.parametrize(
    ("tool", "arguments", "context", "result"),
    [
        ("sys_watch_set", _WATCH_ARGS, {}, "ALLOW"),
        ("sys_watch_set", _WATCH_ARGS, {"active_watch_count": 4}, "ALLOW"),
        ("sys_watch_set", _WATCH_ARGS, {"active_watch_count": 5}, "ASK"),
        ("sys_reminder_set", _REMINDER_ARGS, {}, "ALLOW"),
    ],
)
def test_a_qualifying_workers_wakeups_skip_the_card_up_to_five_watches(
    tool: str, arguments: dict[str, object], context: dict[str, object], result: str
) -> None:
    from omnigent.policies.builtins.safety import ask_on_scheduled_task_change

    review, checks = _worker_review(ask_on_scheduled_task_change, chain_qualifies=True)
    verdict = review(_tool_event(tool, arguments, **context))
    assert verdict["result"] == result
    if result == "ASK":
        assert "already runs 5 watchers" in verdict["reason"]
    assert checks == [True]


def test_a_workers_task_changes_and_unqualified_wakeups_keep_the_card() -> None:
    """Only a watch or reminder reads the chain, and a chain that fails it keeps the card."""
    from omnigent.policies.builtins.safety import ask_on_scheduled_task_change

    create = {"name": "nightly triage", "prompt": "Triage new issues.", "permission_mode": None}
    review, checks = _worker_review(ask_on_scheduled_task_change, chain_qualifies=True)
    assert review(_tool_event("sys_scheduled_task_create", create))["result"] == "ASK"
    assert review(_tool_event("sys_watch_set", {"command": ""}))["result"] == "DENY"
    assert checks == []
    review, checks = _worker_review(ask_on_scheduled_task_change, chain_qualifies=False)
    for tool, arguments in (("sys_watch_set", _WATCH_ARGS), ("sys_reminder_set", _REMINDER_ARGS)):
        assert review(_tool_event(tool, arguments))["result"] == "ASK", tool
    assert checks == [False, False]


def test_a_wakeup_the_ordinary_rule_allows_reads_no_chain() -> None:
    from omnigent.policies.builtins.safety import ask_on_scheduled_task_change_except_reminders

    review, checks = _worker_review(
        ask_on_scheduled_task_change_except_reminders, chain_qualifies=False
    )
    assert review(_tool_event("sys_reminder_set", _REMINDER_ARGS))["result"] == "ALLOW"
    assert checks == []


def _worker_task_review(fallback, chain_review: str):
    """A worker's review over *fallback* whose chain names *chain_review* for task changes."""
    from omnigent.policies.builtins.safety import watcher_approval_skip

    checks: list[str] = []

    def task_review() -> str:
        checks.append(chain_review)
        return chain_review

    return watcher_approval_skip(fallback, lambda: False, task_review), checks


_TASK_CREATE = {"name": "nightly triage", "prompt": "Triage new issues.", "permission_mode": None}
_TASK_UPDATE = {"scheduled_task_id": "sched_1", "prompt": "Triage it.", "permission_mode": None}


@pytest.mark.parametrize(
    ("chain_review", "create", "update"),
    [
        ("check_updates", "ALLOW", "ALLOW"),
        ("check", "ALLOW", "ASK"),
        ("ask", "ASK", "ASK"),
    ],
)
def test_a_workers_task_changes_get_the_review_its_chain_names(
    chain_review: str, create: str, update: str
) -> None:
    from omnigent.policies.builtins.safety import ask_on_scheduled_task_change

    review, checks = _worker_task_review(ask_on_scheduled_task_change, chain_review)
    assert review(_tool_event("sys_scheduled_task_create", _TASK_CREATE))["result"] == create
    guarded = _tool_event("sys_scheduled_task_update", _TASK_UPDATE, guarded_task_change=True)
    assert review(guarded)["result"] == update
    assert checks == [chain_review] * 2


def test_a_workers_task_change_that_skips_approval_still_asks() -> None:
    """Under the most lenient chain, a task that would run in an approval-skipping mode asks."""
    from omnigent.policies.builtins.safety import ask_on_scheduled_task_change

    review, _ = _worker_task_review(ask_on_scheduled_task_change, "check_updates")
    widened = {**_TASK_CREATE, "permission_mode": "bypassPermissions"}
    assert review(_tool_event("sys_scheduled_task_create", widened))["result"] == "ASK"
    assert review(_tool_event("sys_scheduled_task_create", {"name": "x"}))["result"] == "DENY"
    reminder, checks = _worker_task_review(ask_on_scheduled_task_change, "check_updates")
    assert reminder(_tool_event("sys_reminder_set", _REMINDER_ARGS))["result"] == "ASK"
    assert checks == []
