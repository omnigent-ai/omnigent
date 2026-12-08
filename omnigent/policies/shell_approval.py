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

import json
import unicodedata
from collections.abc import Mapping

from omnigent.policies.builtins._shell import SHELL_TOOLS

# Prefix the Claude SDK puts on Omnigent's own MCP tools, e.g. ``mcp__omnigent__sys_os_shell``.
_OMNIGENT_MCP_PREFIX = "mcp__omnigent__"
# Key of the structured extra on ``response.elicitation_request`` params.
SHELL_APPROVAL_PARAM = "shell_command"
# One readable line on the card; longer statements are cut with an ellipsis.
AGENT_PURPOSE_MAX_CHARS = 240
# Arguments the card shows in their own slots rather than in the argument list.
_SHOWN_ARGUMENTS = frozenset({"command", "description"})
# Bounds on the other arguments listed on the card: how many, and each value's length.
_OTHER_ARGUMENTS_MAX_COUNT = 20
_OTHER_ARGUMENT_MAX_CHARS = 1_000
# Bounds the event size; a longer command is cut and flagged as truncated.
SHELL_COMMAND_MAX_CHARS = 16_000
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
) -> dict[str, object] | None:
    """
    Build the ``shell_command`` elicitation extra for a gated shell call.

    :param tool_name: The gated tool, e.g. ``"sys_os_shell"``,
        ``"mcp__omnigent__sys_os_shell"``, or ``"Bash"``.
    :param arguments: The arguments that will run, e.g.
        ``{"command": "git push origin main", "description": "Publish"}``.
    :param cwd: Working directory supplied by the trusted caller, e.g.
        ``"/work/repo"``; omitted from the card when not a non-empty string.
    :param agent_arguments: The arguments the agent sent, when a policy
        rewrote them into *arguments*; the purpose is read from these.
    :returns: ``{"command", "command_truncated", "purpose", "cwd",
        "other_arguments"}``, where ``other_arguments`` holds every argument
        but the command and purpose (e.g. ``{"timeout": 30}``); ``None`` when
        the call is not a shell tool with a string command.
    """
    if isinstance(tool_name, str):
        tool_name = tool_name.removeprefix(_OMNIGENT_MCP_PREFIX)
    if tool_name not in SHELL_TOOLS or not isinstance(arguments, Mapping):
        return None
    command = arguments.get("command")
    if not isinstance(command, str) or not command:
        return None
    purpose_source = agent_arguments if isinstance(agent_arguments, Mapping) else arguments
    truncated = len(command) > SHELL_COMMAND_MAX_CHARS
    return {
        "command": command[:SHELL_COMMAND_MAX_CHARS] if truncated else command,
        "command_truncated": truncated,
        "purpose": sanitize_agent_purpose(purpose_source.get("description")),
        "cwd": cwd if isinstance(cwd, str) and cwd else None,
        # Settings such as a timeout, workdir, or sandbox override change how the
        # command runs, so the card lists them alongside it.
        "other_arguments": _bounded_other_arguments(arguments),
    }


def _bounded_other_arguments(arguments: Mapping[object, object]) -> dict[str, object]:
    """
    Keep a bounded copy of a shell call's arguments besides the command and purpose.

    :param arguments: The call's arguments, e.g. ``{"command": "ls", "timeout": 30}``.
    :returns: e.g. ``{"timeout": 30}``; at most :data:`_OTHER_ARGUMENTS_MAX_COUNT`
        entries, and a value whose JSON form is longer than
        :data:`_OTHER_ARGUMENT_MAX_CHARS` becomes that JSON cut short with ``"…"``.
    """
    bounded: dict[str, object] = {}
    for key, value in arguments.items():
        if key in _SHOWN_ARGUMENTS:
            continue
        if len(bounded) == _OTHER_ARGUMENTS_MAX_COUNT:
            break
        try:
            encoded = json.dumps(value, ensure_ascii=False, default=str)
        except ValueError:  # e.g. a circular structure from a non-JSON caller
            encoded = value = repr(value)
        if len(encoded) > _OTHER_ARGUMENT_MAX_CHARS:
            value = encoded[: _OTHER_ARGUMENT_MAX_CHARS - 1] + "…"
        bounded[str(key)[:_OTHER_ARGUMENT_MAX_CHARS]] = value
    return bounded


__all__ = [
    "AGENT_PURPOSE_MAX_CHARS",
    "SHELL_APPROVAL_PARAM",
    "SHELL_COMMAND_MAX_CHARS",
    "sanitize_agent_purpose",
    "shell_approval_details",
]
