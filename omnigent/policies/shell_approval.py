"""Structured details for a policy approval prompt on a shell command.

A policy ASK on a shell tool call carries a ``shell_command`` extra in the
elicitation params so the approval card can show the exact command, the
policy's reason, and the agent's stated purpose as separate, clearly labelled
parts instead of one opaque JSON preview.

The purpose (the tool call's ``description`` argument) is written by the model,
so it is untrusted display text: it never reaches a policy decision, and it is
reduced to one bounded line with control, format (bidi / zero-width) and
stacked combining characters removed before anyone sees it.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Mapping

from omnigent.policies.builtins._shell import SHELL_TOOLS
from omnigent.policies.builtins.orchestration import (
    DELETE_TARGETS_MAX_COUNT,
    blast_radius_trigger_span,
    resolve_delete_targets,
)

# Prefix the Claude SDK puts on Omnigent's own MCP tools, e.g. ``mcp__omnigent__sys_os_shell``.
_OMNIGENT_MCP_PREFIX = "mcp__omnigent__"
# Key of the structured extra on ``response.elicitation_request`` params.
SHELL_APPROVAL_PARAM = "shell_command"
# One readable line on the card; longer statements are cut with an ellipsis.
AGENT_PURPOSE_MAX_CHARS = 240
# Arguments the card shows in their own slots rather than in the argument list.
_SHOWN_ARGUMENTS = frozenset({"command", "description"})
# Combining marks kept per base character, so stacked marks can't draw over
# neighbouring lines of the card.
_MAX_COMBINING_MARKS = 2
# Categories dropped outright: format (bidi overrides, isolates, zero-width),
# private use, surrogates, and unassigned code points.
_DROPPED_CATEGORIES = frozenset({"Cf", "Co", "Cs", "Cn"})
# Categories that break a line: controls (newline, tab, ESC) and the Unicode
# line / paragraph separators. Each becomes a single space.
_SPACE_CATEGORIES = frozenset({"Cc", "Zl", "Zp"})


def sanitize_agent_purpose(value: object) -> str | None:
    """
    Reduce a model-written purpose to one bounded line of plain text.

    :param value: The raw ``description`` argument, e.g.
        ``"Push the fix\\nbranch"``. Non-strings are ignored.
    :returns: The cleaned text, e.g. ``"Push the fix branch"``, cut to
        :data:`AGENT_PURPOSE_MAX_CHARS` with a trailing ``"…"``; ``None``
        when nothing readable remains.
    """
    if not isinstance(value, str):
        return None
    kept: list[str] = []
    combining_run = 0
    for char in value:
        category = unicodedata.category(char)
        if category in _DROPPED_CATEGORIES:
            continue
        if category in _SPACE_CATEGORIES:
            kept.append(" ")
            combining_run = 0
            continue
        if category in ("Mn", "Me"):
            combining_run += 1
            if combining_run > _MAX_COMBINING_MARKS:
                continue
        else:
            combining_run = 0
        kept.append(char)
    text = " ".join("".join(kept).split())
    if len(text) > AGENT_PURPOSE_MAX_CHARS:
        text = text[: AGENT_PURPOSE_MAX_CHARS - 1].rstrip() + "…"
    return text or None


def shell_approval_details(
    tool_name: object,
    arguments: object,
    *,
    cwd: object = None,
    agent_arguments: object = None,
    reason: object = None,
) -> dict[str, object] | None:
    """
    Build the ``shell_command`` elicitation extra for a gated shell call.

    The whole call is sent, however long, so an approval never covers text the
    card could not show. ``targets`` and ``trigger`` are display-only readings
    of the command, built after the policy decided; they never change it.

    :param tool_name: The gated tool, e.g. ``"sys_os_shell"``,
        ``"mcp__omnigent__sys_os_shell"``, or ``"Bash"``.
    :param arguments: The arguments that will run, e.g.
        ``{"command": "git push origin main", "description": "Publish"}``.
    :param cwd: Working directory supplied by the trusted caller, e.g.
        ``"/work/repo"``; omitted from the card when not a non-empty string.
    :param agent_arguments: The arguments the agent sent, when a policy
        rewrote them into *arguments*; the purpose is read from these.
    :param reason: The decision's reason; ``trigger`` marks the statement it
        names, e.g. ``"... Triggered by statement 2 of 2: 'git push'."``.
    :returns: ``{"command", "purpose", "cwd", "other_arguments", "targets",
        "targets_omitted", "trigger"}``, where ``other_arguments`` holds every
        argument but the command and purpose (e.g. ``{"timeout": 30}``),
        ``targets`` lists the paths its ``rm`` statements delete (e.g.
        ``[{"path": "/work/repo/build", "resolved": True}]``), and ``trigger``
        is the risky statement's ``{"start", "end"}`` code-point offsets in
        the command, or ``None``; ``None`` when the call is not a shell tool
        with a string command.
    """
    command = shell_command(tool_name, arguments)
    if command is None or not isinstance(arguments, Mapping):
        return None
    purpose_source = agent_arguments if isinstance(agent_arguments, Mapping) else arguments
    shown_cwd = cwd if isinstance(cwd, str) and cwd else None
    # The same path deleted twice is listed once.
    targets = list(dict.fromkeys(resolve_delete_targets(command, shown_cwd)))
    trigger = blast_radius_trigger_span(command, reason)
    return {
        "command": command,
        "purpose": sanitize_agent_purpose(purpose_source.get("description")),
        "cwd": shown_cwd,
        # Settings such as a timeout, workdir, or sandbox override change how the
        # command runs, so the card lists them alongside it.
        "other_arguments": {
            str(key): value for key, value in arguments.items() if key not in _SHOWN_ARGUMENTS
        },
        "targets": [
            {"path": target.path, "resolved": target.resolved}
            for target in targets[:DELETE_TARGETS_MAX_COUNT]
        ],
        "targets_omitted": max(0, len(targets) - DELETE_TARGETS_MAX_COUNT),
        "trigger": {"start": trigger[0], "end": trigger[1]} if trigger is not None else None,
    }


def is_shell_tool(tool_name: object) -> bool:
    """
    Whether *tool_name* names a shell tool whose ASK card shows its command.

    :param tool_name: e.g. ``"mcp__omnigent__sys_os_shell"`` or ``"Bash"``.
    :returns: ``True`` for these; ``False`` for e.g. ``"sys_os_read"``.
    """
    if isinstance(tool_name, str):
        tool_name = tool_name.removeprefix(_OMNIGENT_MCP_PREFIX)
    return tool_name in SHELL_TOOLS


def shell_command(tool_name: object, arguments: object) -> str | None:
    """
    Return the command of a shell tool call.

    :param tool_name: e.g. ``"mcp__omnigent__sys_os_shell"`` or ``"Bash"``.
    :param arguments: e.g. ``{"command": "git push"}``.
    :returns: e.g. ``"git push"``; ``None`` when the call is not a shell tool
        with a non-empty string command.
    """
    if not is_shell_tool(tool_name) or not isinstance(arguments, Mapping):
        return None
    command = arguments.get("command")
    return command if isinstance(command, str) and command else None


__all__ = [
    "AGENT_PURPOSE_MAX_CHARS",
    "SHELL_APPROVAL_PARAM",
    "is_shell_tool",
    "sanitize_agent_purpose",
    "shell_approval_details",
    "shell_command",
]
