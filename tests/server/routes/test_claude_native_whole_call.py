"""Tests for the whole-call extras on Claude native permission prompts."""

from __future__ import annotations

import json

from omnigent.policies.shell_approval import (
    SHELL_CALL_TOO_LONG_TO_REVIEW_MESSAGE,
    SHELL_COMMAND_MAX_CHARS,
)
from omnigent.server.routes._approval_call_details import (
    TOOL_CALL_TOO_LONG_TO_REVIEW_MESSAGE,
    TOOL_INPUT_MAX_CHARS,
)
from omnigent.server.routes.sessions.routes_hooks import _claude_native_whole_call

LONG_COMMAND = "echo " + "x" * 2000


def test_a_long_bash_command_carries_its_whole_shell_command() -> None:
    tool_input = {"command": LONG_COMMAND, "description": "Print a\nlong line", "timeout": 30}

    extras, denial = _claude_native_whole_call("Bash", {"tool_name": "Bash"}, tool_input, "/repo")

    assert denial is None
    assert extras == {
        "shell_command": {
            "command": LONG_COMMAND,
            "command_truncated": False,
            "purpose": "Print a long line",
            "cwd": "/repo",
            "other_arguments": {"timeout": 30},
        }
    }


def test_a_bash_command_too_long_to_show_is_refused() -> None:
    tool_input = {"command": "x" * (SHELL_COMMAND_MAX_CHARS + 1)}

    extras, denial = _claude_native_whole_call("Bash", {"tool_name": "Bash"}, tool_input, None)

    assert extras == {}
    assert denial == SHELL_CALL_TOO_LONG_TO_REVIEW_MESSAGE


def test_a_bash_argument_too_long_to_show_is_refused() -> None:
    tool_input = {"command": "ls", "note": "x" * 2000}

    _extras, denial = _claude_native_whole_call("Bash", {"tool_name": "Bash"}, tool_input, None)

    assert denial == SHELL_CALL_TOO_LONG_TO_REVIEW_MESSAGE


def test_another_tool_carries_its_whole_input() -> None:
    tool_input = {"query": "SELECT " + "x" * 2000}

    extras, denial = _claude_native_whole_call(
        "mcp__sql__run", {"tool_name": "mcp__sql__run"}, tool_input, None
    )

    assert denial is None
    assert extras == {"tool_input": tool_input}


def test_another_tool_too_long_to_show_is_refused() -> None:
    tool_input = {"query": "x" * TOOL_INPUT_MAX_CHARS}
    assert len(json.dumps(tool_input)) > TOOL_INPUT_MAX_CHARS

    extras, denial = _claude_native_whole_call(
        "mcp__sql__run", {"tool_name": "mcp__sql__run"}, tool_input, None
    )

    assert extras == {}
    assert denial == TOOL_CALL_TOO_LONG_TO_REVIEW_MESSAGE


def test_a_structured_extra_keeps_the_input_out() -> None:
    edit = {"file_path": "/repo/app.py", "content": "x" * 20_000}
    extras = {"tool_name": "Write", "file_edit": {"tool_name": "Write", "tool_input": edit}}

    assert _claude_native_whole_call("Write", extras, edit, None) == ({}, None)
    assert _claude_native_whole_call("ExitPlanMode", {"exit_plan_mode": {}}, edit, None) == (
        {},
        None,
    )
    assert _claude_native_whole_call("AskUserQuestion", {"ask_user_question": {}}, edit, None) == (
        {},
        None,
    )


def test_an_empty_input_adds_nothing() -> None:
    assert _claude_native_whole_call("Bash", {"tool_name": "Bash"}, {}, None) == ({}, None)
    assert _claude_native_whole_call("Bash", {"tool_name": "Bash"}, None, None) == ({}, None)
