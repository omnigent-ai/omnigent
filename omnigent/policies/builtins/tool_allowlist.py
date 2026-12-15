"""Built-in tool allowlist policy: a session calls only the tools it lists.

:func:`allow_only_tools` denies every tool call whose tool is not listed, so a
tool added to an agent later, or an MCP server nobody thought to block, stays
unusable until someone lists it. Tools are listed two ways:

- ``groups`` names sets of related tools (:data:`TOOL_GROUPS`), because each
  harness names its own shell, file and planning tools differently:

  - ``agent``: the agent's own planning, task-list, subagent, skill and
    tool-lookup tools. A harness's tools for messaging other agents on the
    machine are not in it, and neither are native Codex's tools for starting
    agents: list them by name to allow them.
  - ``files_and_shell``: file, shell and terminal tools. A harness's tools for
    reading MCP resources are not in it: they reach any configured MCP server.
  - ``web``: web search and fetch.
  - ``slack``: the Slack MCP tools (see :mod:`omnigent.policies.builtins.slack`
    for which channels they may read).
  - ``sessions``: starting a session, messaging one, and reading a session's
    information and history (see :mod:`omnigent.policies.builtins.containment`
    for which sessions).
  - ``workflow``: the session's journal (its plan, step statuses and notes),
    loading a saved workflow and asking its owner for input. A session that runs
    a saved workflow needs them to record its steps.

- ``tools`` lists tool names, each matched against the whole name as the harness
  reports it. ``*`` and ``?`` are wildcards, so ``mcp__github__*`` allows every
  tool of an MCP server named ``github``.

A listed tool is only allowed to be called: the policies that look at a call's
arguments, such as the Slack and containment policies, still apply to it.

The policy limits tool calls. A session that may run a shell can still do there
whatever its owner's credentials on that machine allow.

YAML usage::

    policies:
      only_these_tools:
        type: function
        function:
          path: omnigent.policies.builtins.tool_allowlist.allow_only_tools
          arguments:
            groups: [agent, files_and_shell]
            tools: ["mcp__github__*"]
"""

from __future__ import annotations

from collections.abc import Callable
from fnmatch import fnmatchcase
from typing import Any

from omnigent.policies.builtins._tool_calls import deny
from omnigent.policies.builtins.safety import OS_TOOLS
from omnigent.policies.builtins.slack import is_slack_tool
from omnigent.policies.schema import PolicyEvent, PolicyResponse

# The prefix a native harness puts before Omnigent's own tools.
_OMNIGENT_PREFIX = "mcp__omnigent__"
# The launch probe the runner replays through tool-call policies. A DENY on it is
# ignored, so the allowlist leaves it alone.
_AGENT_START_TOOL = "sys_agent_start"

# The agent's own planning, task-list, subagent, skill and tool-lookup tools.
_AGENT_TOOLS = frozenset(
    {
        # Claude Code
        "Agent",
        "AskUserQuestion",
        "EnterPlanMode",
        "EnterWorktree",
        "ExitPlanMode",
        "ExitWorktree",
        "Skill",
        "Task",
        "TaskCreate",
        "TaskGet",
        "TaskList",
        "TaskOutput",
        "TaskStop",
        "TaskUpdate",
        "TodoWrite",
        "ToolSearch",
        # Codex
        "update_plan",
        # Omnigent skills
        "load_skill",
        "read_skill_file",
    }
)
# File and shell tools that ``OS_TOOLS`` leaves out because nothing asks about them:
# reading a background shell's output or stopping it, and native Codex's own names
# for running a command, typing into it, and its file tools.
_MORE_FILE_AND_SHELL_TOOLS = frozenset(
    {
        "BashOutput",
        "KillShell",
        "LS",
        "NotebookRead",
        "apply_patch",
        "exec_command",
        "view_image",
        "write_stdin",
    }
)
# Tools ``OS_TOOLS`` asks about that read any configured MCP server's resources,
# under no server's tool name. They are not file or shell tools.
_MCP_RESOURCE_TOOLS = frozenset({"opencode_list_mcp_resources", "opencode_read_mcp_resource"})
_FILE_AND_SHELL_TOOLS = (OS_TOOLS | _MORE_FILE_AND_SHELL_TOOLS) - _MCP_RESOURCE_TOOLS
_WEB_TOOLS = frozenset({"WebFetch", "WebSearch", "web_fetch", "web_search"})
_SESSION_TOOLS = frozenset(
    {
        "sys_session_create",
        "sys_session_message",
        "sys_session_get_info",
        "sys_session_get_history",
        "sys_session_list",
    }
)

# What a session running a saved workflow calls: its journal, the workflow's
# definition, and a question for its owner. Saving and listing workflows are not here.
_WORKFLOW_TOOLS = frozenset(
    {
        "sys_journal_read",
        "sys_journal_write_plan",
        "sys_journal_write_status",
        "sys_journal_write_note",
        "sys_workflow_load",
        "sys_workflow_request_input",
    }
)

# Each group's name with the test for whether a tool belongs to it. The tool is
# given as the harness reports it and without Omnigent's own server prefix.
TOOL_GROUPS: dict[str, Callable[[tuple[str, ...]], bool]] = {
    "agent": lambda names: not _AGENT_TOOLS.isdisjoint(names),
    "files_and_shell": lambda names: not _FILE_AND_SHELL_TOOLS.isdisjoint(names),
    "web": lambda names: not _WEB_TOOLS.isdisjoint(names),
    "slack": lambda names: is_slack_tool(names[0]),
    "sessions": lambda names: not _SESSION_TOOLS.isdisjoint(names),
    "workflow": lambda names: not _WORKFLOW_TOOLS.isdisjoint(names),
}

# The policy an automation gets by default: enough to answer in Slack, work in a
# checkout and hand work to sessions it starts, and no other MCP server.
AUTOMATION_DEFAULT_NAME = "allowed_tools"
AUTOMATION_DEFAULT_GROUPS = ["agent", "files_and_shell", "web", "slack", "sessions", "workflow"]


def _unknown_groups(groups: object) -> str | None:
    """
    Say which listed groups do not exist.

    :param groups: The ``groups`` argument, e.g. ``["agent", "everything"]``.
    :returns: An error message naming the unknown groups, or ``None``.
    """
    listed = (
        [group for group in groups if isinstance(group, str)] if isinstance(groups, list) else []
    )
    unknown = sorted(set(listed).difference(TOOL_GROUPS))
    if not unknown:
        return None
    return f"Unknown tool group(s) {unknown}. Known groups: {sorted(TOOL_GROUPS)}."


def validate_allowed_tools_params(factory_params: dict[str, object]) -> str | None:
    """
    Reject a group name that does not exist when the policy is saved.

    :param factory_params: The policy's arguments, e.g. ``{"groups": ["agent"]}``.
    :returns: An error message, or ``None`` when the groups all exist.
    """
    return _unknown_groups(factory_params.get("groups"))


def allow_only_tools(
    *,
    groups: list[str] | None = None,
    tools: list[str] | None = None,
    deny_reason: str = "Blocked by the tool allowlist policy.",
) -> Callable[[PolicyEvent], PolicyResponse | None]:
    """
    Build a tool allowlist policy callable.

    :param groups: Names of the tool groups to allow, e.g.
        ``["agent", "files_and_shell"]``. ``None`` or empty allows no group.
    :param tools: Tool names to allow, with ``*`` and ``?`` as wildcards, e.g.
        ``["mcp__github__*", "sys_user_inbox_post"]``. ``None`` or empty adds none.
    :param deny_reason: Reason text attached to DENY decisions.
    :returns: A one-argument policy callable.
    :raises ValueError: If ``groups`` names a group that does not exist.
    """
    unknown = _unknown_groups(groups)
    if unknown is not None:
        raise ValueError(unknown)
    in_groups = [TOOL_GROUPS[group] for group in dict.fromkeys(groups or [])]
    patterns = [pattern for pattern in tools or [] if isinstance(pattern, str) and pattern]

    def _evaluate(event: PolicyEvent) -> PolicyResponse | None:
        """
        Deny a call to a tool that is not listed.

        :param event: The policy event.
        :returns: A DENY response, or ``None`` to abstain.
        """
        if event.get("type") != "tool_call":
            return None
        data = event.get("data")
        raw_tool = data.get("name") if isinstance(data, dict) else None
        if not isinstance(raw_tool, str) or raw_tool == _AGENT_START_TOOL:
            return None
        names = tuple(dict.fromkeys((raw_tool, raw_tool.removeprefix(_OMNIGENT_PREFIX))))
        if any(in_group(names) for in_group in in_groups):
            return None
        if any(fnmatchcase(name, pattern) for name in names for pattern in patterns):
            return None
        return deny(f"{deny_reason} Tool {raw_tool!r} is not one of this session's allowed tools.")

    return _evaluate


POLICY_REGISTRY: list[dict[str, Any]] = [  # type: ignore[explicit-any]
    {
        "handler": "omnigent.policies.builtins.tool_allowlist.allow_only_tools",
        "kind": "factory",
        "name": "Allowed Tools",
        "description": (
            "Denies every tool that is not listed, by group or by name. Groups cover "
            "the agent's own planning tools, files and shell, web search and fetch, "
            "Slack, starting and messaging sessions, and a workflow's journal. A name "
            "may use * as a "
            "wildcard, such as mcp__github__* for one MCP server's tools. It limits "
            "tool calls, not what a shell the session may run can reach."
        ),
        "params_schema": {
            "type": "object",
            "properties": {
                "groups": {
                    "type": "array",
                    "items": {"type": "string", "enum": list(TOOL_GROUPS)},
                    "description": "Tool groups to allow.",
                },
                "tools": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Tool names to allow, as the harness reports them. * and ? are wildcards."
                    ),
                },
                "deny_reason": {
                    "type": "string",
                    "description": "Reason text attached to DENY decisions.",
                },
            },
        },
        "params_validator": validate_allowed_tools_params,
        "automation_default": {
            "name": AUTOMATION_DEFAULT_NAME,
            "factory_params": {"groups": AUTOMATION_DEFAULT_GROUPS},
        },
    },
]
