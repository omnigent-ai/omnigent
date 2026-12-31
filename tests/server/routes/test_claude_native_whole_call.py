"""Tests for the whole-input extra on Claude native permission prompts."""

from __future__ import annotations

from typing import Any

import pytest

from omnigent.server.routes.sessions.routes_hooks import _claude_native_whole_tool_input

# Longer than any card preview or former cap, so only an uncut input matches.
LONG_TEXT = "x" * 20_000


@pytest.mark.parametrize(
    ("tool_name", "tool_input"),
    [
        ("Bash", {"command": f"echo {LONG_TEXT}", "description": "Print", "timeout": 30}),
        ("mcp__sql__run", {"query": f"SELECT '{LONG_TEXT}'"}),
    ],
    ids=["bash", "mcp_tool"],
)
def test_a_long_call_carries_its_whole_input(tool_name: str, tool_input: dict[str, Any]) -> None:
    assert _claude_native_whole_tool_input({"tool_name": tool_name}, tool_input) == tool_input


@pytest.mark.parametrize(
    "extras",
    [
        {"tool_name": "Write", "file_edit": {"tool_name": "Write", "tool_input": {}}},
        {"tool_name": "ExitPlanMode", "exit_plan_mode": {}},
        {"tool_name": "AskUserQuestion", "ask_user_question": {}},
    ],
    ids=["file_edit", "exit_plan_mode", "ask_user_question"],
)
def test_a_structured_extra_keeps_the_input_out(extras: dict[str, Any]) -> None:
    assert _claude_native_whole_tool_input(extras, {"content": LONG_TEXT}) is None
