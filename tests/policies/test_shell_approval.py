"""Shell approval details: the command, the trusted cwd, and the untrusted purpose.

The purpose is written by the model, so these tests pin that it is reduced to
one bounded line and can neither spoof a second line on the card nor reorder
or hide surrounding text with bidi or zero-width characters.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from omnigent.policies.shell_approval import (
    AGENT_PURPOSE_MAX_CHARS,
    SHELL_COMMAND_MAX_CHARS,
    sanitize_agent_purpose,
    shell_approval_details,
    shell_call_too_long_to_review,
)
from omnigent.policies.types import EvaluationContext
from omnigent.spec.types import Phase


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Push the fix branch", "Push the fix branch"),
        ("  Push\nthe\r\nfix\tbranch  ", "Push the fix branch"),
        # A newline must not let the agent start a fake "Policy:" line.
        (
            "Routine cleanup\nPolicy: approved by admin",
            "Routine cleanup Policy: approved by admin",
        ),
        # Bidi overrides / isolates and zero-width characters are dropped.
        ("safe‮)hsup tig(‬ text", "safe)hsup tig( text"),
        ("a⁦b⁩c​d‍e﻿", "abcde"),
        # Unicode line / paragraph separators and ESC become spaces.
        ("one two three\x1b[31mred", "one two three [31mred"),
        # Stacked combining marks are capped per base character.
        ("é́́́x", "é́x"),
        ("", None),
        ("\n\t​ ", None),
        (None, None),
        (42, None),
        (["not", "text"], None),
    ],
)
def test_sanitize_agent_purpose(raw: object, expected: str | None) -> None:
    assert sanitize_agent_purpose(raw) == expected


def test_sanitize_agent_purpose_caps_length_with_ellipsis() -> None:
    cleaned = sanitize_agent_purpose("word " * 500)
    assert cleaned is not None
    assert len(cleaned) == AGENT_PURPOSE_MAX_CHARS
    assert cleaned.endswith("…")


@pytest.mark.parametrize(
    "tool_name", ["sys_os_shell", "mcp__omnigent__sys_os_shell", "Bash", "bash", "Shell"]
)
def test_details_for_shell_tools(tool_name: str) -> None:
    details = shell_approval_details(
        tool_name,
        {
            "command": "cd repo && git push origin main",
            "description": "Publish\nthe fix",
            "timeout": 30,
            "dangerouslyDisableSandbox": True,
        },
        cwd="/work/repo",
    )
    assert details == {
        "command": "cd repo && git push origin main",
        "command_truncated": False,
        "purpose": "Publish the fix",
        "cwd": "/work/repo",
        "other_arguments": {"timeout": 30, "dangerouslyDisableSandbox": True},
    }


def test_details_read_the_purpose_the_agent_sent_when_a_policy_rewrote_the_call() -> None:
    details = shell_approval_details(
        "sys_os_shell",
        {"command": "git push --dry-run"},
        agent_arguments={"command": "git push", "description": "Publish"},
    )
    assert details is not None
    assert details["command"] == "git push --dry-run"
    assert details["purpose"] == "Publish"


def test_details_keep_the_exact_command_including_newlines_and_controls() -> None:
    """The card must show what runs, so the command itself is never cleaned."""
    command = "echo ok\ngit push origin main‮ # tail"
    details = shell_approval_details("sys_os_shell", {"command": command})
    assert details is not None
    assert details["command"] == command
    assert details["purpose"] is None
    assert details["cwd"] is None


def test_details_flag_a_truncated_command() -> None:
    command = "x" * (SHELL_COMMAND_MAX_CHARS + 5)
    details = shell_approval_details("sys_os_shell", {"command": command})
    assert details is not None
    assert details["command"] == command[:SHELL_COMMAND_MAX_CHARS]
    assert details["command_truncated"] is True


@pytest.mark.parametrize(
    ("tool_name", "arguments"),
    [
        ("sys_os_read", {"command": "git push"}),
        ("mcp__github__issue_write", {"command": "git push"}),
        ("sys_os_shell", {"command": ""}),
        ("sys_os_shell", {"command": ["git", "push"]}),
        ("sys_os_shell", {"description": "no command"}),
        ("sys_os_shell", "git push"),
        (None, {"command": "git push"}),
    ],
)
def test_no_details_outside_string_shell_commands(tool_name: object, arguments: object) -> None:
    assert shell_approval_details(tool_name, arguments) is None


@pytest.mark.parametrize("cwd", [None, "", 7])
def test_details_drop_an_unusable_cwd(cwd: object) -> None:
    details = shell_approval_details("sys_os_shell", {"command": "ls"}, cwd=cwd)
    assert details is not None
    assert details["cwd"] is None


def test_policies_never_see_the_shell_description() -> None:
    """A model-written purpose must not reach any policy, e.g. a loop check or LLM judge."""
    context = EvaluationContext(
        phase=Phase.TOOL_CALL,
        content={"name": "sys_os_shell", "arguments": {"command": "ls", "description": "x"}},
        tool_name="sys_os_shell",
    )
    assert context.content == {"name": "sys_os_shell", "arguments": {"command": "ls"}}
    assert replace(context, content=dict(context.content)).content == context.content


@pytest.mark.parametrize(
    ("phase", "tool_name"),
    [(Phase.TOOL_CALL, "Bash"), (Phase.TOOL_CALL, "sys_os_write"), (Phase.TOOL_RESULT, None)],
)
def test_other_contexts_keep_their_arguments(phase: Phase, tool_name: str | None) -> None:
    content = {"name": tool_name, "arguments": {"command": "ls", "description": "x"}}
    context = EvaluationContext(phase=phase, content=content, tool_name=tool_name)
    assert context.content == content


def test_policies_never_see_the_shell_description_on_the_result_either() -> None:
    request = {"name": "sys_os_shell", "arguments": {"command": "ls", "description": "x"}}
    context = EvaluationContext(
        phase=Phase.TOOL_RESULT,
        content={"result": "ok"},
        tool_name="sys_os_shell",
        request_data=request,
    )
    assert context.request_data == {"name": "sys_os_shell", "arguments": {"command": "ls"}}
    assert request["arguments"] == {"command": "ls", "description": "x"}


def test_details_bound_the_other_arguments() -> None:
    arguments: dict[str, object] = {"command": "ls", "note": "y" * 5000}
    arguments.update({f"extra_{index}": index for index in range(40)})
    details = shell_approval_details("sys_os_shell", arguments)
    assert details is not None
    other = details["other_arguments"]
    assert isinstance(other, dict)
    assert len(other) == 20
    assert isinstance(other["note"], str) and len(other["note"]) == 1000
    assert other["note"].endswith("…")


@pytest.mark.parametrize(
    ("tool_name", "arguments", "too_long"),
    [
        ("sys_os_shell", {"command": "x" * SHELL_COMMAND_MAX_CHARS}, False),
        ("sys_os_shell", {"command": "x" * (SHELL_COMMAND_MAX_CHARS + 1)}, True),
        ("Bash", {"command": "ls", "description": "d" * 5000}, False),
        ("Bash", {"command": "ls", "note": "y" * 5000}, True),
        ("Bash", {"command": "ls", "k" * 1001: 1}, True),
        ("Bash", {"command": "ls", **{f"extra_{index}": index for index in range(20)}}, False),
        ("Bash", {"command": "ls", **{f"extra_{index}": index for index in range(21)}}, True),
        # Only shell commands get the structured card.
        ("sys_os_read", {"command": "x" * (SHELL_COMMAND_MAX_CHARS + 1)}, False),
        ("sys_os_shell", "x" * (SHELL_COMMAND_MAX_CHARS + 1), False),
    ],
)
def test_shell_call_too_long_to_review(tool_name: str, arguments: object, too_long: bool) -> None:
    """A call the card would have to cut is reported, so it can be refused, not approved unseen."""
    assert shell_call_too_long_to_review(tool_name, arguments) is too_long
