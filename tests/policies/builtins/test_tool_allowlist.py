"""
Tests for the tool allowlist policy
(:mod:`omnigent.policies.builtins.tool_allowlist`).

- The decision tables run the callable directly: which tools each group and each
  listed name lets through, and that everything else is denied.
- The registry case covers discovery and schema validation.
"""

from __future__ import annotations

from typing import Any

import pytest

from omnigent.policies.builtins.tool_allowlist import (
    AUTOMATION_DEFAULT_GROUPS,
    TOOL_GROUPS,
    allow_only_tools,
)
from omnigent.policies.registry import get_entry, load_registry, validate_factory_params
from tests.policies.builtins.helpers import tool_call_event, tool_result_event

_HANDLER = "omnigent.policies.builtins.tool_allowlist.allow_only_tools"


def _decision(tool: str, **policy_arguments: Any) -> str:
    """The policy's verdict on a call to ``tool``: ``"DENY"``, or ``"abstain"`` when listed."""
    response = allow_only_tools(**policy_arguments)(tool_call_event(tool, {}))
    return "abstain" if response is None else response["result"]


@pytest.mark.parametrize(
    ("group", "tool"),
    [
        ("agent", "TodoWrite"),
        ("agent", "ToolSearch"),
        ("agent", "mcp__omnigent__load_skill"),
        ("files_and_shell", "Bash"),
        ("files_and_shell", "sys_os_shell"),
        ("files_and_shell", "mcp__omnigent__sys_os_read"),
        ("files_and_shell", "apply_patch"),
        # What native Codex's hook reports for its shell.
        ("files_and_shell", "exec_command"),
        ("files_and_shell", "write_stdin"),
        # The file write goose and qwen delegate to Omnigent over ACP.
        ("files_and_shell", "write_text_file"),
        ("web", "WebFetch"),
        ("web", "web_search"),
        ("slack", "mcp__slack__slack_read_api_call"),
        ("slack", "slack__slack_write_api_call"),
        ("slack", "slack_batch_read_api_call"),
        ("slack", "mcp__slack__slack_get_api_info"),
        ("sessions", "sys_session_create"),
        ("sessions", "mcp__omnigent__sys_session_message"),
        ("workflow", "sys_workflow_load"),
        ("workflow", "sys_journal_read"),
        ("workflow", "mcp__omnigent__sys_journal_write_status"),
    ],
)
def test_a_group_allows_its_tools_and_no_other_group_does(group: str, tool: str) -> None:
    assert _decision(tool, groups=[group]) == "abstain"
    others = [other for other in TOOL_GROUPS if other != group]
    assert _decision(tool, groups=others) == "DENY"


@pytest.mark.parametrize(
    "tool",
    [
        "mcp__google__gmail_search",
        "mcp__google__google_read_api_call",
        "mcp__glean__search",
        "mcp__omnigent__browser_navigate",
        "mcp__omnigent__memory_search",
        "sys_scheduled_task_create",
        # A workflow is run, not saved or browsed, by default.
        "sys_workflow_save",
        "sys_workflow_list",
        "ReadMcpResourceTool",
        # A server that names a tool like an allowed one is still another tool.
        "mcp__other__Bash",
        "mcp__other__slack_read_api_call",
        # So is another server whose own name starts like a Slack tool's.
        "slack_export__arbitrary",
        "mcp__slack__slack_export",
        # Native tools that message other agents on the machine, which containment
        # does not see, and readers of any configured MCP server's resources.
        "SendMessage",
        "ListAgents",
        "spawn_agent",
        "mcp__other__exec_command",
        "opencode_read_mcp_resource",
        "opencode_list_mcp_resources",
        "a_tool_added_next_year",
    ],
)
def test_the_automation_default_denies_every_tool_outside_its_groups(tool: str) -> None:
    assert _decision(tool, groups=AUTOMATION_DEFAULT_GROUPS) == "DENY"


def test_listed_names_are_matched_whole_with_wildcards() -> None:
    listed = ["mcp__github__*", "sys_user_inbox_post", "mcp__jira__jira_read_?pi_call"]

    for allowed in (
        "mcp__github__create_pull_request",
        "sys_user_inbox_post",
        "mcp__omnigent__sys_user_inbox_post",
        "mcp__jira__jira_read_api_call",
    ):
        assert _decision(allowed, tools=listed) == "abstain"
    for denied in (
        "mcp__gitlab__create_merge_request",
        "sys_user_inbox_list",
        "mcp__other__sys_user_inbox_post",
        "mcp__jira__jira_write_api_call",
        "MCP__GITHUB__create_pull_request",
    ):
        assert _decision(denied, tools=listed) == "DENY"
    # A tool no group holds is allowed by naming it.
    assert _decision("SendMessage", tools=["SendMessage"]) == "abstain"
    assert _decision("opencode_read_mcp_resource", tools=["opencode_*"]) == "abstain"
    # Groups and names add up; a policy that lists nothing allows nothing.
    assert _decision("Bash", groups=["files_and_shell"], tools=listed) == "abstain"
    assert _decision("Bash") == "DENY"
    assert _decision("Bash", groups=[], tools=[]) == "DENY"


def test_the_denial_names_the_tool_and_only_tool_calls_are_decided() -> None:
    policy = allow_only_tools(groups=["agent"], deny_reason="Not for this automation.")

    denied = policy(tool_call_event("mcp__google__gmail_search", {"query": "payroll"}))
    assert denied == {
        "result": "DENY",
        "reason": (
            "Not for this automation. Tool 'mcp__google__gmail_search' is not one of "
            "this session's allowed tools."
        ),
    }
    # A result is not a call, and a DENY on the launch probe would be ignored anyway.
    assert policy(tool_result_event("mcp__google__gmail_search", "{}")) is None
    assert policy(tool_call_event("sys_agent_start", {"sandbox": {}})) is None
    assert policy({"type": "tool_call", "data": {"arguments": {}}}) is None


def test_an_unknown_group_is_refused_when_the_policy_is_built() -> None:
    with pytest.raises(ValueError, match=r"Unknown tool group\(s\) \['everything'\]"):
        allow_only_tools(groups=["agent", "everything"])


def test_the_registry_offers_the_policy() -> None:
    load_registry()
    entry = get_entry(_HANDLER)

    assert entry is not None and entry.kind == "factory"
    assert validate_factory_params(_HANDLER, {"groups": ["agent"], "tools": ["mcp__x__*"]}) is None
    assert validate_factory_params(_HANDLER, {"groups": ["everything"]}) is not None
    assert validate_factory_params(_HANDLER, {"tools": "Bash"}) is not None
